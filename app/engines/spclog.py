"""SNES sound for the studio view: the S-DSP register writes that spc2wav logs while it
plays an SPC (--log: "clock register value", 1024000 clocks a second), turned into notes
per voice with vgmlog's Notes.

The S-DSP has 8 voices, each playing a BRR sample from the sound RAM (the SPC file holds
all 64 KB of it, and the DSP's registers at the moment it was saved). Per voice v (at
0x10 * v): +0/+1 volume left/right (signed), +2/+3 pitch (14 bits; 0x1000 plays the
sample at 32 kHz), +4 the sample number (an entry in the table at DIR * 0x100: start and
loop address), +5/+6 ADSR, +7 GAIN. Global: 0x4C key on, 0x5C key off (bits = voices),
0x6C flags (bit 7 reset, bit 6 mute, bits 0-4 noise rate), 0x3D noise (bits = voices),
0x5D DIR.

A key on is a note. Its key is the playing rate over the sample's own pitch period (found
in the decoded sample; a sample with no clear pitch, like a drum, gets 0x1000 = C4), its
level the envelope (ADSR or GAIN, as the DSP runs it) times the voice's volume. It ends
when the envelope reaches 0 (a key off releases it in about 8 ms) or a sample without a
loop ends. Channel ids are "S-DSP.0.<voice>"; spc2wav --mask mutes them by that bit.
"""
from __future__ import annotations

import math
from pathlib import Path

from .vgmlog import Notes, PitchCache, _lin_level, key_of, vol_pan, wave_shape

CHIP = "S-DSP"
CLOCK = 1024000                 # SPC700 clocks a second (the log's time unit)
FS = 32000                      # the S-DSP's sample rate
TICK = 1 / 60                   # how finely the view follows an envelope (s)
KON_DELAY = 5 / 32000           # a key on starts this much later; a key-off bit still set
                                # then stops it (a driver may clear KOFF right after KON)
ENV_MAX = 0x7FF
# how many samples between envelope steps, per rate (0 = never)
RATES = (0, 2048, 1536, 1280, 1024, 768, 640, 512, 384, 320, 256, 192, 160, 128, 96, 80,
         64, 48, 40, 32, 24, 20, 16, 12, 10, 8, 6, 5, 4, 3, 2, 1)
PITCH_REF = FS                  # rate shown as C4 when a sample has no pitch of its own
SPC_RAM, SPC_DSP = 0x100, 0x10100


def brr_decode(ram: bytes, start: int, loop: int, limit: int):
    """A BRR sample: (pcm up to `limit` samples, played through its loop; length of one
    pass through it in samples, or None if it loops). 9-byte blocks: a header (range,
    filter, loop and end flags) and 16 4-bit samples, each filtered with the two before."""
    out, p1, p2 = [], 0, 0
    addr, length, blocks = start, None, 0
    while len(out) < limit and blocks < 8192:
        hdr = ram[addr & 0xFFFF]
        shift, filt = hdr >> 4, (hdr >> 2) & 3
        for i in range(8):
            byte = ram[(addr + 1 + i) & 0xFFFF]
            for nib in (byte >> 4, byte & 0x0F):
                s = nib - 16 if nib & 8 else nib
                s = (s << shift) >> 1 if shift <= 12 else (-2048 if s < 0 else 0)
                # the filters as the S-DSP has them (snes_spc): p1, p2 are the stored
                # (doubled) samples before this one
                q2 = p2 >> 1
                if filt >= 2:
                    s += p1 - q2
                    if filt == 2:
                        s += (q2 >> 4) + ((p1 * -3) >> 6)
                    else:
                        s += ((p1 * -13) >> 7) + ((q2 * 3) >> 4)
                elif filt == 1:
                    s += (p1 >> 1) + ((-p1) >> 5)
                s = max(-32768, min(32767, s))
                s = ((s * 2) & 0xFFFF) - (0x10000 if (s * 2) & 0x8000 else 0)
                p2, p1 = p1, s
                out.append(s)
        blocks += 1
        if hdr & 1:                                # the last block
            if length is None and not hdr & 2:
                return out, len(out)               # ends here: no loop
            if length is None:
                length = -1                        # loops
            addr = loop
        else:
            addr += 9
    return out[:limit], None


class Envelope:
    """One voice's envelope as the S-DSP runs it (11 bits): ADSR (attack +32 a step, or
    +1024 at the fastest rate; decay and sustain exponential, decay down to the sustain
    level), or GAIN (a direct level, or linear/exponential/bent slides); a key off
    releases it by 8 every sample. Steps are taken in bulk, per stretch of time."""

    def __init__(self):
        self.env = 0.0
        self.phase = "release"

    def start(self):
        self.env, self.phase = 0.0, "attack"

    def release(self):
        self.phase = "release"

    # an exponential step: env -= 1, env -= env >> 8; on average e' = A e - EXP_C, which in
    # closed form is e_n = A^n (e + EXP_K) - EXP_K
    A = 255 / 256
    EXP_K = (0.5 - 1 / 256) * 256

    @classmethod
    def _exp(cls, env, steps):
        return max(0.0, cls.A ** steps * (env + cls.EXP_K) - cls.EXP_K)

    def run(self, dt: float, adsr1: int, adsr2: int, gain: int):
        samples = dt * FS
        if self.phase == "release":
            self.env = max(0.0, self.env - 8 * samples)
            return
        if adsr1 & 0x80:
            ar, dr, sl, sr = adsr1 & 15, (adsr1 >> 4) & 7, adsr2 >> 5, adsr2 & 31
            if self.phase == "attack":
                rate = ar * 2 + 1
                step = 1024 if rate == 31 else 32
                need = max(0.0, ENV_MAX - self.env) / step       # steps to the top
                steps = samples / RATES[rate]
                if steps < need:
                    self.env += steps * step
                    return
                self.env, self.phase = float(ENV_MAX), "decay"
                samples -= need * RATES[rate]
            if self.phase == "decay":
                floor = (sl + 1) * 0x100                         # decay while env >> 8 > sl
                rate = dr * 2 + 16
                if self.env >= floor:
                    # steps until it gets below the sustain level
                    need = math.log((floor - 1 + self.EXP_K) / (self.env + self.EXP_K)) / math.log(self.A)
                    steps = samples / RATES[rate]
                    if steps < need:
                        self.env = self._exp(self.env, steps)
                        return
                    self.env = self._exp(self.env, need)
                    samples -= need * RATES[rate]
                self.phase = "sustain"
            if RATES[sr]:
                self.env = self._exp(self.env, samples / RATES[sr])
            return
        if not gain & 0x80:
            self.env = float((gain & 0x7F) * 16)
            return
        rate = gain & 31
        if not RATES[rate]:
            return
        steps = samples / RATES[rate]
        mode = (gain >> 5) & 3
        if mode == 0:
            self.env = max(0.0, self.env - 32 * steps)
        elif mode == 1:
            self.env = self._exp(self.env, steps)
        elif mode == 2:
            self.env = min(float(ENV_MAX), self.env + 32 * steps)
        else:
            below = max(0.0, min(steps, (0x600 - self.env) / 32))
            self.env = min(float(ENV_MAX), self.env + 32 * below + 8 * (steps - below))


class SDSP:
    def __init__(self, notes: Notes, ram: bytes, regs: bytes):
        self.n = notes
        self.ram = ram
        self.r = bytearray(regs[:128].ljust(128, b"\0"))
        self.env = [Envelope() for _ in range(8)]
        self.playing = [False] * 8
        self.pos = [0.0] * 8                       # samples played (for one-shot samples)
        self.length = [None] * 8                   # the sample's length (None = loops)
        self.sample = [0] * 8
        self.shown = [None] * 8                    # what the view last got (key, vel)
        self.pitches = PitchCache()
        self.samples: dict = {}                    # (start, loop) -> (pcm, length)
        self.t = 0.0
        self.pending: dict = {}                    # voice -> when its key on takes effect
        # As the emulator loads a snapshot: every voice silent (the saved ENVX values are
        # stale), and a key on still in KON takes effect at the start.
        for v in range(8):
            if (self.r[0x4C] >> v) & 1:
                self.pending[v] = KON_DELAY
            self._fx(0.0, v)

    def _fx(self, t, v):
        """The voice's pan (its left and right volumes) and whether it feeds the echo
        (its EON bit, with the echo's own volume not 0)."""
        cid = self._id(v)[0]
        self.n.fx(cid, t, "pan", vol_pan(self._s8(self.r[v * 16]), self._s8(self.r[v * 16 + 1])))
        echo = (self.r[0x4D] >> v) & 1 and (self.r[0x2C] or self.r[0x3C])
        self.n.fx(cid, t, "echo", 1 if echo else 0)

    def _id(self, v):
        return f"{CHIP}.0.{v}", f"Voice {v + 1}"

    def _rate(self, v) -> float:
        p = (self.r[v * 16 + 2] | self.r[v * 16 + 3] << 8) & 0x3FFF
        return FS * p / 0x1000

    def _entry(self, srcn):
        d = self.r[0x5D] * 0x100 + srcn * 4
        m = self.ram
        return m[d & 0xFFFF] | m[(d + 1) & 0xFFFF] << 8, m[(d + 2) & 0xFFFF] | m[(d + 3) & 0xFFFF] << 8

    def _brr(self, sid):
        if sid not in self.samples:
            self.samples[sid] = brr_decode(self.ram, sid[0], sid[1], 8192)
        return self.samples[sid]

    def _key_on(self, t, v):
        srcn = self.r[v * 16 + 4]
        sid = self._entry(srcn)
        self.sample[v] = (srcn, sid)
        self.length[v] = self._brr(sid)[1]
        self.pos[v] = 0.0
        self.env[v].start()
        self.playing[v] = True
        self.shown[v] = None
        self._show(t, v, strike=True)

    def _stop(self, t, v):
        if self.playing[v]:
            cid, name = self._id(v)
            self.n.set(cid, name, t, None, 0, "", strike=False)
        self.playing[v] = False

    def _show(self, t, v, strike=False):
        """Tell the view the voice's key and level, if they changed."""
        e = self.env[v]
        if e.phase == "release" and e.env <= 0 or (
                self.length[v] is not None and self.pos[v] >= self.length[v]):
            self._stop(t, v)
            return
        base = v * 16
        vol = max(abs(self._s8(self.r[base])), abs(self._s8(self.r[base + 1]))) / 128
        if self.r[0x6C] & 0x40:                    # output muted
            vol = 0.0
        env = e.env
        if strike:                                 # a key on: the level its attack reaches
            ahead = Envelope()                     # first (within a TICK)
            ahead.env, ahead.phase = e.env, e.phase
            a1 = self.r[base + 5]
            if a1 & 0x80 and e.phase == "attack":
                rate = (a1 & 15) * 2 + 1
                steps = (ENV_MAX - e.env) / (1024 if rate == 31 else 32)
                if steps * RATES[rate] <= TICK * FS:
                    ahead.env = ENV_MAX
            if ahead.env < ENV_MAX:
                ahead.run(TICK, a1, self.r[base + 6], self.r[base + 7])
            env = max(env, ahead.env)
        vel = _lin_level(env / ENV_MAX * vol)
        srcn, sid = self.sample[v]
        if (self.r[0x3D] >> v) & 1:
            key, inst = 24.0 + 3 * (self.r[0x6C] & 31), "Noise"
        else:
            rate = self._rate(v)
            key = self.pitches.key(sid, rate, lambda: self._brr(sid)[0], PITCH_REF) if rate else None
            inst = f"Sample {srcn}"
            if sid in self.pitches.unpitched:
                self.n.unpitched(inst)
            self.n.shape(inst, lambda: wave_shape(self._brr(sid)[0], self.pitches.periods.get(sid)))
        if key is None:
            vel = 0
        else:
            key = max(0.0, min(127.0, key))
        now = (None if key is None else round(key, 2), vel)
        if now == self.shown[v] and not strike:
            return
        self.shown[v] = now
        cid, name = self._id(v)
        self.n.set(cid, name, t, key, vel, inst, strike=strike)

    @staticmethod
    def _s8(x):
        return x - 256 if x & 0x80 else x

    def advance(self, t):
        """Run the envelopes (and sample positions) to t, showing them every TICK."""
        while self.t < t:
            step = min(t, (math.floor(self.t / TICK + 1e-9) + 1) * TICK) - self.t
            self.t += step
            for v in range(8):
                if not self.playing[v]:
                    continue
                base = v * 16
                e, rate = self.env[v], self._rate(v)
                # the exact end, if it comes in this step: a release reaching 0, a sample's end
                ends = []
                if e.phase == "release":
                    ends.append(e.env / (8 * FS))
                if self.length[v] is not None and rate:
                    ends.append((self.length[v] - self.pos[v]) / rate)
                end = min(ends, default=step)
                if end < step:
                    self._stop(self.t - step + max(0.0, end), v)
                    continue
                e.run(step, self.r[base + 5], self.r[base + 6], self.r[base + 7])
                self.pos[v] += step * rate
                if abs(self.t / TICK - round(self.t / TICK)) < 1e-6:
                    self._show(self.t, v)

    def _start_due(self, t):
        """Key ons due by t: they start unless their key-off bit is set by then."""
        for v, due in sorted(self.pending.items(), key=lambda x: x[1]):
            if due <= t:
                del self.pending[v]
                self.advance(due)
                if not (self.r[0x5C] >> v) & 1:
                    self._key_on(due, v)

    def write(self, t, a, val):
        if self.pending:
            self._start_due(t)
        self.advance(t)
        if a == 0x4C:
            for v in range(8):
                if (val >> v) & 1:
                    self.pending[v] = t + KON_DELAY
            return
        self.r[a] = val
        if a == 0x5C:
            for v in range(8):
                if (val >> v) & 1 and self.playing[v]:
                    self.env[v].release()
        elif a == 0x6C:
            if val & 0x80:                         # soft reset: every voice off, silent
                for v in range(8):
                    self.env[v].env = 0.0
                    self.env[v].release()
                    self._stop(t, v)
            else:
                for v in range(8):
                    if self.playing[v]:
                        self._show(t, v)
        elif a < 0x80 and (a & 15) in (0, 1, 2, 3, 5, 7) and self.playing[a >> 4]:
            v = a >> 4
            if a & 15 in (5, 7):                   # a direct GAIN takes effect at once
                self.env[v].run(0.0, self.r[v * 16 + 5], self.r[v * 16 + 6], self.r[v * 16 + 7])
            self._show(t, v)                       # volume, pitch, GAIN
        elif a == 0x3D:
            for v in range(8):
                if self.playing[v]:
                    self._show(t, v)
        if a < 0x80 and (a & 15) in (0, 1):
            self._fx(t, a >> 4)
        elif a in (0x4D, 0x2C, 0x3C):
            for v in range(8):
                self._fx(t, v)

    def finish(self, t):
        self._start_due(t)
        self.advance(t)
        for v in range(8):
            self._stop(t, v)


def read_spc(path: Path):
    """(sound RAM, DSP registers) from an SPC file."""
    d = Path(path).read_bytes()
    if len(d) < SPC_DSP + 128 or not d.startswith(b"SNES-SPC700"):
        raise ValueError("not an SPC file")
    return d[SPC_RAM:SPC_RAM + 0x10000], d[SPC_DSP:SPC_DSP + 128]


def log_events(text: str):
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 3:
            try:
                yield int(parts[0]) / CLOCK, int(parts[1], 16), int(parts[2], 16)
            except ValueError:
                continue


def analyse(log_text: str, path: Path, seconds: float) -> dict:
    """The studio view's channels and notes from spc2wav's register log."""
    ram, regs = read_spc(path)
    notes = Notes()
    dsp = SDSP(notes, ram, regs)
    for t, a, v in log_events(log_text):
        if t > seconds:
            break
        dsp.write(t, a, v)
    dsp.finish(seconds)
    return notes.result(seconds, (CHIP,))


def mask(ids) -> int:
    """Studio channel ids -> spc2wav's --mask (a set bit mutes the voice)."""
    m = 0
    for cid in ids or []:
        try:
            m |= 1 << int(str(cid).rsplit(".", 1)[1])
        except (ValueError, IndexError):
            continue
    return m & 0xFF
