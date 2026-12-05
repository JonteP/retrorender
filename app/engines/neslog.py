"""NES sound for the studio view: the register writes NSFPlay logs while it plays an NSF
(our nsf2wav, NSF2WAV_LOG; a PLAY(n) line at each call of the play routine), turned into
notes per channel with vgmlog's Notes.

Channel ids are "<chip>.0.<bit>", the bit being the channel's bit in NSFPlay's MASK
(NSF2WAV_MASK mutes them): 2A03 0-4 (pulse 1, pulse 2, triangle, noise, DMC), FDS 5,
MMC5 6-8, Sunsoft 5B 9-11, VRC6 12-14, VRC7 15-20, N163 21-28.

The APU's own clocks (envelopes, length counters, the triangle's linear counter) run at
240 Hz; they are stepped per play call (4 steps at 60 Hz). Writes inside a play call
count at its start. The 2A03 pulses' sweep units run at their half frames: they move
the pitch, and they silence a channel whose period is under 8 or would sweep past $7FF
(even with the sweep off, which keeps most games out of the pulses' lowest octave).
"""
from __future__ import annotations

import math
import struct
from pathlib import Path

from .vgmlog import AY, Notes, Shots, YM2413, key_of, table_shape

CPU_NTSC, CPU_PAL = 1789773, 1662607
CHIPS = ("2A03", "VRC6", "VRC7", "FDS", "MMC5", "N163", "5B")

LENGTHS = (10, 254, 20, 2, 40, 4, 80, 6, 160, 8, 60, 10, 14, 12, 26, 14,
           12, 16, 24, 18, 48, 20, 96, 22, 192, 24, 72, 26, 16, 28, 32, 30)
DMC_RATES = (428, 380, 340, 320, 286, 254, 226, 214, 190, 160, 142, 128, 106, 84, 72, 54)


def nsf_timing(path: Path) -> tuple[float, int]:
    """(seconds per play call, CPU clock) from an NSF or NSFe header, as NSFPlay picks
    them (PAL only for PAL-only files)."""
    d = path.read_bytes()[:4096] if path.stat().st_size < 1 << 22 else open(path, "rb").read(4096)
    ntsc, pal, region = 16639, 19997, 0
    if d[:5] == b"NESM\x1a" and len(d) >= 0x80:
        ntsc, pal = struct.unpack_from("<H", d, 0x6E)[0] or 16639, struct.unpack_from("<H", d, 0x78)[0] or 19997
        region = d[0x7A]
    elif d[:4] == b"NSFE":
        pos = 4
        while pos + 8 <= len(d):
            size, tag = struct.unpack_from("<I4s", d, pos)
            body = d[pos + 8:pos + 8 + size]
            if tag == b"INFO" and len(body) >= 7:
                region = body[6]
            elif tag == b"RATE" and len(body) >= 2:
                ntsc = struct.unpack_from("<H", body, 0)[0] or ntsc
                if len(body) >= 4:
                    pal = struct.unpack_from("<H", body, 2)[0] or pal
            elif tag == b"DATA":
                break
            pos += 8 + size
    is_pal = bool(region & 1) and not region & 2
    return ((pal if is_pal else ntsc) / 1e6, CPU_PAL if is_pal else CPU_NTSC)


def log_events(text: str, period: float):
    """(time, address, value) from NSFPlay's log: writes before the first PLAY are the
    init's (time 0); those after PLAY(n) at n play calls."""
    t = 0.0
    for line in text.splitlines():
        if line.startswith("WRITE("):
            a, v = line[6:-1].split(",")
            yield t, int(a, 16), int(v, 16)
        elif line.startswith("PLAY("):
            t = int(line[5:-1]) * period
            yield t, -1, 0                          # a frame: the APU's clocks move on


class Pulse:
    """A 2A03 or MMC5 pulse: duty/envelope (reg 0), sweep (1: enable, divider period,
    negate, shift; the MMC5's have none), timer (2, and 3's low bits, with the length
    counter). f = cpu / (16 * (timer + 1)). Pulse 1's sweep negates in ones' complement
    (one lower than pulse 2's)."""
    DUTY = ("12.5%", "25%", "50%", "75%")

    def __init__(self, n: Notes, cpu: int, cid: str, name: str, sweep: int = 0):
        self.n, self.cpu, self.cid, self.name = n, cpu, cid, name
        self.sweep = sweep                  # 0 none (MMC5), 1 pulse 1, 2 pulse 2
        self.r = bytearray(4)
        self.enabled, self.length = False, 0
        self.env_start, self.env_vol, self.env_div = False, 0, 0
        self.period = 0                     # the timer, as the sweep has moved it
        self.sw_div, self.sw_reload = 0, False
        self.last = None

    def write(self, t, reg, v):
        self.r[reg] = v
        if reg == 1:
            self.sw_reload = True
        elif reg == 2:
            self.period = (self.period & 0x700) | v
        elif reg == 3:
            self.period = (self.period & 0xFF) | (v & 7) << 8
            if self.enabled:
                self.length = LENGTHS[v >> 3]
            self.env_start = True
        self.update(t)

    def _target(self):
        change = self.period >> (self.r[1] & 7)
        if self.r[1] & 0x08:
            return self.period - change - (1 if self.sweep == 1 else 0)
        return self.period + change

    def muted(self):
        return self.period < 8 or (self.sweep and self._target() > 0x7FF)

    def enable(self, t, on):
        self.enabled = on
        if not on:
            self.length = 0
        self.update(t)

    def quarter(self):
        p = self.r[0] & 15
        if self.env_start:
            self.env_start, self.env_vol, self.env_div = False, 15, p
        elif self.env_div > 0:
            self.env_div -= 1
        else:
            self.env_div = p
            if self.env_vol:
                self.env_vol -= 1
            elif self.r[0] & 0x20:
                self.env_vol = 15

    def half(self):
        if self.length and not self.r[0] & 0x20:
            self.length -= 1
        if self.sweep:
            sw = self.r[1]
            if self.sw_div == 0 and sw & 0x80 and sw & 7 and not self.muted():
                self.period = max(0, self._target())
            if self.sw_div == 0 or self.sw_reload:
                self.sw_div, self.sw_reload = (sw >> 4) & 7, False
            else:
                self.sw_div -= 1

    def state(self):
        vol = self.r[0] & 15 if self.r[0] & 0x10 else self.env_vol
        if not self.length or self.muted() or not vol:
            return None, 0, ""
        return key_of(self.cpu / (16 * (self.period + 1))), round(vol * 127 / 15), "Pulse " + self.DUTY[self.r[0] >> 6]

    def update(self, t):
        s = self.state()
        if s != self.last:
            self.last = s
            self.n.set(self.cid, self.name, t, *s)


class Triangle(Pulse):
    """Linear counter (reg 0: control/halt bit 7, reload value), timer (2, 3);
    f = cpu / (32 * (timer + 1)); no volume."""

    def __init__(self, *a):
        super().__init__(*a)
        self.lin, self.reload = 0, False

    def write(self, t, reg, v):
        self.r[reg] = v
        if reg == 3:
            if self.enabled:
                self.length = LENGTHS[v >> 3]
            self.reload = True
        self.update(t)

    def quarter(self):
        if self.reload:
            self.lin = self.r[0] & 0x7F
        elif self.lin:
            self.lin -= 1
        if not self.r[0] & 0x80:
            self.reload = False

    def half(self):
        if self.length and not self.r[0] & 0x80:
            self.length -= 1

    def state(self):
        timer = self.r[2] | (self.r[3] & 7) << 8
        lin = self.r[0] & 0x7F if self.reload else self.lin    # (reloaded at the next clock)
        if not self.length or not lin or timer < 2:
            return None, 0, ""
        return key_of(self.cpu / (32 * (timer + 1))), 127, "Triangle"


class Noise(Pulse):
    """Envelope as the pulses (reg 0), period index and mode (2), length (3). Each period
    gets its own row (higher index, lower)."""

    def state(self):
        vol = self.r[0] & 15 if self.r[0] & 0x10 else self.env_vol
        if not self.length or not vol:
            return None, 0, ""
        return 84 - 3 * (self.r[2] & 15), round(vol * 127 / 15), "Noise (metallic)" if self.r[2] & 0x80 else "Noise"


class APU:
    """The 2A03 ($4000-$4017), and the MMC5's pulses ($5000-$5015) which work the same."""

    def __init__(self, n: Notes, cpu: int, shots: Shots, chip: str = "2A03"):
        self.n, self.cpu, self.shots = n, cpu, shots
        self.chip = chip                    # the ids' chip: "2A03" (NSF), "NES_APU" (VGM)
        self.qn = 0                         # quarter frames so far (every second: a half)
        self.ch = [Pulse(n, cpu, f"{chip}.0.0", "Pulse 1", 1), Pulse(n, cpu, f"{chip}.0.1", "Pulse 2", 2),
                   Triangle(n, cpu, f"{chip}.0.2", "Triangle"), Noise(n, cpu, f"{chip}.0.3", "Noise")]
        self.mmc5 = [Pulse(n, cpu, "MMC5.0.6", "Pulse 1"), Pulse(n, cpu, "MMC5.0.7", "Pulse 2")]
        for c in self.ch:                   # an NSF player writes $4015 = $0F before init
            c.enabled = True
        self.dmc = bytearray(4)
        self.dmc_end = -1.0                 # when the sounding DMC sample ends (inf: loops)
        self.samples: dict = {}

    def write(self, t, a, v):
        if 0x4000 <= a <= 0x400F:
            self.ch[(a - 0x4000) >> 2].write(t, a & 3, v)
        elif 0x4010 <= a <= 0x4013:
            self.dmc[a - 0x4010] = v
        elif a == 0x4015:
            for i, c in enumerate(self.ch):
                c.enable(t, bool(v >> i & 1))
            if not v & 0x10:
                if t < self.dmc_end:
                    self.shots.stop(f"{self.chip}.0.4", t)
                self.dmc_end = -1.0
            elif t >= self.dmc_end:                     # (a sounding sample goes on)
                self._dmc(t)
        elif 0x5000 <= a <= 0x5007:
            self.mmc5[(a - 0x5000) >> 2].write(t, a & 3, v)
        elif a == 0x5015:
            for i, c in enumerate(self.mmc5):
                c.enable(t, bool(v >> i & 1))

    def _dmc(self, t):
        addr, size = 0xC000 + self.dmc[2] * 64, self.dmc[3] * 16 + 1
        rate = self.cpu / DMC_RATES[self.dmc[0] & 15]          # bits a second
        loop = bool(self.dmc[0] & 0x40)
        length = None if loop else size * 8 / rate
        k = self.samples.setdefault((addr, size), len(self.samples))
        # each sample its own row (a drum map), at a key for its rate within the row
        self.shots.hit(f"{self.chip}.0.4", "DMC", t, 36 + k % 48, 110, f"Sample {k + 1}", length)
        self.dmc_end = math.inf if loop else t + length

    def frame(self, t, quarters):
        for _ in range(quarters):
            self.qn += 1
            for c in self.ch + self.mmc5:
                c.quarter()
                if self.qn % 2 == 0:
                    c.half()
        for c in self.ch + self.mmc5:
            c.update(t)


class VRC6:
    """Konami VRC6: two pulses ($9000-$9002, $A000-$A002: mode/duty/volume, period low,
    enable/period high; f = cpu / (16 * (p + 1))) and a sawtooth ($B000: accumulator rate,
    $B001-$B002; f = cpu / (14 * (p + 1)))."""

    def __init__(self, n: Notes, cpu: int):
        self.n, self.cpu = n, cpu
        self.r = [bytearray(3) for _ in range(3)]
        self.last = [None] * 3

    def write(self, t, a, v):
        k = (a >> 12) - 9
        if 0 <= k < 3 and (a & 0x0FFF) < 3:
            self.r[k][a & 3] = v
            self.update(t, k)

    def update(self, t, k):
        r = self.r[k]
        p = r[1] | (r[2] & 15) << 8
        if not r[2] & 0x80:
            s = (None, 0, "")
        elif k < 2:
            vol = r[0] & 15
            s = ((key_of(self.cpu / (16 * (p + 1))), round(vol * 127 / 15), f"Pulse {((r[0] >> 4) & 7) + 1}/16")
                 if vol and not r[0] & 0x80 else (None, 0, ""))
        else:
            rate = r[0] & 0x3F
            s = (key_of(self.cpu / (14 * (p + 1))), min(127, round(rate * 127 / 42)), "Sawtooth") if rate else (None, 0, "")
        if s != self.last[k]:
            self.last[k] = s
            self.n.set(f"VRC6.0.{12 + k}", ("Pulse 1", "Pulse 2", "Sawtooth")[k], t, *s)


# VRC7's built-in instruments (as YM2413 registers 0-7); Nuke.YKT's dump, as in NSFPlay
VRC7_TONES = bytes.fromhex(
    "0000000000000000" "03210506e8814227" "1341140dd8f62312" "11110808fab22012"
    "31610c07a8646127" "32211e06e1760128" "02010600a3e2f4f4" "21611d0782811107"
    "23212217a2720117" "3511250040737201" "b5010f0fa8a55102" "17c12407f8f82212"
    "7123110665741816" "0102d305c9950302" "61630c0094c033f6" "21720d00c1d55606")


class VRC7(YM2413):
    """Konami VRC7: six YM2413 channels with their own built-in instruments (unnamed), no
    rhythm; register select $9010, data $9030."""
    CHIP = "VRC7"

    def __init__(self, notes, clock, inst):
        super().__init__(notes, clock, inst)
        self.sel = 0

    def tone(self, c):
        i = self.r[0x30 + c] >> 4
        return bytes(self.r[0:8]) if i == 0 else VRC7_TONES[8 * i:8 * i + 8]

    def _patch(self, c):
        i = self.r[0x30 + c] >> 4
        return f"Instrument {i}" if i else super()._patch(c)

    def cid(self, c):
        return f"VRC7.0.{15 + c}", f"FM {c + 1}"

    def quiet(self, c):
        return False

    def _rhythm(self, t, v):
        pass

    def bus(self, t, a, v):
        if a == 0x9010:
            self.sel = v & 0x3F
        elif a == 0x9030:
            self.write(t, self.sel, v)


class FDS:
    """The Famicom Disk System's wave channel: $4082-$4083 frequency (12 bits; $4083 bit
    7 halts, bit 6 stops the envelopes), $4089 master volume (bits 0-1); f = cpu * freq /
    2^22 (64-step wave). Volume: $4080 bit 7 sets the gain (bits 0-5) directly, else an
    envelope moves it by one (bit 6: up) every 8 * (speed + 1) * $408A CPU cycles, between
    0 and 32. Instrument: the waveform ($4040-$407F, 64 steps), numbered as they appear."""
    MASTER = (1.0, 2 / 3, 1 / 2, 2 / 5)

    def __init__(self, n: Notes, cpu: int, cid: str = "FDS.0.5"):
        self.n, self.cpu, self.last, self.cid = n, cpu, None, cid
        self.r = {0x408A: 0xE8}             # the BIOS's envelope speed
        self.gain, self.acc = 0, 0.0
        self.wave = bytearray(64)
        self.waves: dict = {}

    def write(self, t, a, v):
        if 0x4040 <= a <= 0x407F:
            self.wave[a - 0x4040] = v & 0x3F
            return
        if a in (0x4080, 0x4082, 0x4083, 0x4089, 0x408A):
            self.r[a] = v
            if a == 0x4080 and v & 0x80:
                self.gain = v & 0x3F
            self.update(t)

    def frame(self, t, dt):
        """The envelope over dt seconds (a play call)."""
        vol, hi, master = self.r.get(0x4080, 0), self.r.get(0x4083, 0), self.r[0x408A]
        if vol & 0x80 or hi & 0x40 or not master:
            self.acc = 0.0
            return
        self.acc += dt * self.cpu / (8 * ((vol & 0x3F) + 1) * master)
        steps = int(self.acc)
        if steps:
            self.acc -= steps
            self.gain = min(32, self.gain + steps) if vol & 0x40 else max(0, self.gain - steps)
            self.update(t)

    def update(self, t):
        hi = self.r.get(0x4083, 0)
        freq = self.r.get(0x4082, 0) | (hi & 15) << 8
        gain = min(32, self.gain) / 32 * self.MASTER[self.r.get(0x4089, 0) & 3]
        s = (None, 0, "")
        if freq and not hi & 0x80 and gain > 0:
            w = self.waves.setdefault(bytes(self.wave), len(self.waves) + 1)   # (when it sounds)
            s = (key_of(self.cpu * freq / (1 << 22)), max(1, round(127 * gain)), f"Wave {w}")
            self.n.shape(f"Wave {w}", lambda: table_shape(self.wave))
        if s != self.last:
            self.last = s
            self.n.set(self.cid, "Wave", t, *s)


class N163:
    """Namco 163: up to eight wavetable channels in its internal RAM ($F800 address with
    bit 7 auto-increment, $4800 data). The last channel's registers are at $78-$7F
    ($7F bits 4-6: channels in use - 1), the others 8 bytes down each. Per channel:
    frequency (18 bits at +0, +2, +4), wave length (256 - (+4 & 0xFC)), volume (+7 bits
    0-3); f = freq * cpu / (15 * 65536 * channels * length)."""

    def __init__(self, n: Notes, cpu: int):
        self.n, self.cpu = n, cpu
        self.ram = bytearray(128)
        self.addr, self.inc = 0, False
        self.last = [None] * 8

    def write(self, t, a, v):
        if a == 0xF800:
            self.addr, self.inc = v & 0x7F, bool(v & 0x80)
        elif a == 0x4800:
            self.ram[self.addr] = v
            at = self.addr
            if self.inc:
                self.addr = (self.addr + 1) & 0x7F
            if at >= 0x40:
                self.update(t)

    def update(self, t):
        count = ((self.ram[0x7F] >> 4) & 7) + 1
        for k in range(8):
            b = 0x78 - 8 * k
            s = (None, 0, "")
            if k < count:
                freq = self.ram[b] | self.ram[b + 2] << 8 | (self.ram[b + 4] & 3) << 16
                length = 256 - (self.ram[b + 4] & 0xFC)
                vol = self.ram[b + 7] & 15
                if freq and vol:
                    s = (key_of(freq * self.cpu / (15 * 65536 * count * length)), round(vol * 127 / 15),
                         f"Wave {self.ram[b + 6]:02X}/{length}")
                    off = self.ram[b + 6]                   # 4-bit samples, low nibble first
                    self.n.shape(s[2], lambda: table_shape(
                        [(self.ram[((off + i) >> 1) & 0x7F] >> (4 * ((off + i) & 1))) & 15 for i in range(length)]))
            if s != self.last[k]:
                self.last[k] = s
                self.n.set(f"N163.0.{21 + k}", f"Wave {k + 1}", t, *s)


class Sunsoft5B(AY):
    """Sunsoft 5B (FME-7): an AY-3-8910 at half the CPU clock, as channels 9-11; register
    select $C000, data $E000."""

    def __init__(self, n: Notes, cpu: int):
        super().__init__(n, cpu / 2, "5B", 0, label="5B", base=9)
        self.sel = 0

    def bus(self, t, a, v):
        if a == 0xC000:
            self.sel = v & 15
        elif a == 0xE000:
            self.write(t, self.sel, v)


def analyse(log_text: str, path: Path, seconds: float) -> dict:
    """The studio view's channels and notes from nsf2wav's register log."""
    period, cpu = nsf_timing(path)
    quarters = max(1, round(240 * period)) if cpu == CPU_NTSC else max(1, round(200 * period))
    notes = Notes()
    shots = Shots(notes)
    apu = APU(notes, cpu, shots)
    vrc6, vrc7, fds, n163, fme7 = VRC6(notes, cpu), VRC7(notes, 3579545, 0), FDS(notes, cpu), N163(notes, cpu), Sunsoft5B(notes, cpu)
    last = 0.0
    for t, a, v in log_events(log_text, period):
        if t > seconds:
            break
        last = t
        if a < 0:
            if t > 0:                       # the clocks since the last play call
                apu.frame(t, quarters)
                fds.frame(t, period)
            vrc7.tick(t)
            shots.tick(t)
        elif 0x4000 <= a <= 0x4017 or 0x5000 <= a <= 0x5015:
            apu.write(t, a, v)
        elif 0x9000 <= a <= 0xB002 and a not in (0x9010, 0x9030):
            vrc6.write(t, a, v)
        elif a in (0x9010, 0x9030):
            vrc7.bus(t, a, v)
        elif 0x4040 <= a <= 0x408A:
            fds.write(t, a, v)
        elif a in (0x4800, 0xF800):
            n163.write(t, a, v)
        elif a in (0xC000, 0xE000):
            fme7.bus(t, a, v)
    vrc7.finish(min(seconds, last + period))
    for cid in list(shots.open):
        shots.stop(cid, seconds)
    return notes.result(seconds, CHIPS)


def mask(ids) -> int:
    """Studio channel ids -> NSFPlay's MASK (a set bit mutes the channel)."""
    m = 0
    for cid in ids or []:
        try:
            m |= 1 << int(str(cid).rsplit(".", 1)[1])
        except (ValueError, IndexError):
            continue
    return m
