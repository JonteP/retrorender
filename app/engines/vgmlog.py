"""What a VGM file plays, per channel, for the studio view.

A VGM is a log of writes to the sound chips with waits between them, so the music can
be read straight from the file: walk the commands (following the loop), keep each chip's
registers, and turn them into notes per channel. One decoder per chip family: the
SN76489 PSG, the AY-3-8910/YM2149 PSG, Yamaha's OPN family (YM2612; YM2203, YM2608 and
YM2610 with their SSG, rhythm and ADPCM parts), OPM (YM2151), the OPL family (YM2413,
YM3526, YM3812, Y8950, YMF262, and the YMF278B's FM part), the Game Boy, the NES APU (with
engines/neslog.py), the HuC6280, Konami's SCC, and the sample players: the OPL4's
wavetable, OKI MSM6295, Sega PCM, Ricoh RF5C68/RF5C164 and Capcom QSound.

Channel ids are "<chip>.<instance>.<channel>" (e.g. "SN76496.0.2"), numbered as libvgm
numbers them for its mute masks (see mute_env); "S<n>" is a channel of an OPN chip's
SSG, which libvgm mutes as a linked device, and "R<n>" an OPL rhythm sound, whose bit
depends on the core.
"""
from __future__ import annotations

import gzip
import math
import re
import struct
from pathlib import Path

VGM_RATE = 44100

# operand bytes after the command byte (VGM 1.71 spec), for skipping what we do not read
_LEN = {0x4F: 1, 0x50: 1, 0x61: 2, 0x62: 0, 0x63: 0, 0x66: 0, 0x68: 11,
        0x90: 4, 0x91: 4, 0x92: 5, 0x93: 10, 0x94: 1, 0x95: 4}


def _oplen(op: int) -> int | None:
    if op in _LEN:
        return _LEN[op]
    if 0x30 <= op <= 0x3F:
        return 1
    if 0x40 <= op <= 0x4E or 0x51 <= op <= 0x5F or 0xA0 <= op <= 0xBF:
        return 2
    if 0x70 <= op <= 0x8F:
        return 0
    if 0xC0 <= op <= 0xDF:
        return 3
    if 0xE0 <= op <= 0xFF:
        return 4
    return None


def read(path: Path) -> bytes:
    d = path.read_bytes()
    return gzip.decompress(d) if d[:2] == b"\x1f\x8b" else d


def commands(d: bytes, seconds: float):
    """Yield (time s, command, operands) up to `seconds`, going round the loop."""
    u32 = lambda o: struct.unpack_from("<I", d, o)[0] if o + 4 <= len(d) else 0   # noqa: E731
    ver = u32(0x08)
    start = 0x34 + u32(0x34) if ver >= 0x150 and u32(0x34) else 0x40
    loop = 0x1C + u32(0x1C) if u32(0x1C) else 0
    limit = int(seconds * VGM_RATE)
    pos, t, waited = start, 0, False
    while t < limit:
        if pos >= len(d):
            break
        op = d[pos]
        if op == 0x66:                                  # end: round the loop, if any
            if not loop or not waited:
                break
            pos, waited = loop, False
            continue
        if op == 0x67:                                  # data block: (type, size, where)
            size = u32(pos + 3)
            yield t / VGM_RATE, 0x67, (d[pos + 2] if pos + 2 < len(d) else 0, size & 0x7FFFFFFF,
                                       pos + 7, bool(size & 0x80000000))
            size &= 0x7FFFFFFF
            pos += 7 + size
            continue
        if 0x80 <= op <= 0x8F:                          # YM2612 DAC samples from the bank:
            t0 = t                                      # a run of them is one event, (start, last)
            while pos < len(d) and 0x80 <= d[pos] <= 0x8F and t < limit:
                last = t
                t += d[pos] & 0x0F
                waited = waited or (d[pos] & 0x0F) > 0
                pos += 1
            yield t0 / VGM_RATE, 0x80, (last / VGM_RATE,)
            continue
        n = _oplen(op)
        if n is None:
            break
        args = d[pos + 1:pos + 1 + n]
        pos += 1 + n
        if op == 0x61:
            t += args[0] | args[1] << 8
            waited = True
        elif op == 0x62:
            t += 735
            waited = True
        elif op == 0x63:
            t += 882
            waited = True
        elif 0x70 <= op <= 0x7F:
            t += (op & 0x0F) + 1
            waited = True
        else:
            yield t / VGM_RATE, op, args


def key_of(freq: float) -> float:
    return 69 + 12 * math.log2(freq / 440.0) if freq > 0 else -1.0


def lr_pan(left, right):
    """A channel's output switches (left, right) as a pan: -1, 0, 1, or None (neither)."""
    return (1 if right else None) if not left else (-1 if not right else 0)


def vol_pan(left, right):
    """A pan from left and right volumes: -1 .. 1, None when both are 0."""
    left, right = abs(left), abs(right)
    return round((right - left) / (left + right), 2) if left + right else None


WAVE_POINTS = 64                    # an instrument's waveform for the view, in points


def _scale(xs, signed=True, centre=True):
    """Points to whole numbers -100..100 (signed; centred on their mean) or 0..100."""
    if signed and centre:
        m = sum(xs) / len(xs)
        xs = [x - m for x in xs]
    top = max((abs(x) for x in xs), default=0) or 1
    return [round(100 * x / top) for x in xs]


def wave_shape(pcm, period=None) -> dict:
    """An instrument's look for the view: with a period, two of them ("wave", taken
    after the attack, resampled to WAVE_POINTS); without, the sample's outline ("env",
    its peak level along it)."""
    x = list(pcm)
    if not x:
        return {}
    if period and period >= 2 and len(x) >= 2 * period:
        start = min(int(len(x) * 0.2), len(x) - int(2 * period) - 1)
        span = 2 * period
        pts = []
        for i in range(WAVE_POINTS):
            f = start + span * i / (WAVE_POINTS - 1)
            k = min(int(f), len(x) - 2)
            pts.append(x[k] + (x[k + 1] - x[k]) * (f - k))
        return {"wave": _scale(pts)}
    m = sum(x) / len(x)
    step = max(1, len(x) // WAVE_POINTS)
    return {"env": _scale([max(abs(v - m) for v in x[i:i + step]) for i in range(0, step * WAVE_POINTS, step)
                           if i < len(x)], signed=False)}


def table_shape(values, centre=True) -> dict:
    """A wavetable (one period of steps) as two periods."""
    v = list(values)
    return {"wave": _scale([v[int(i * 2 * len(v) / WAVE_POINTS) % len(v)] for i in range(WAVE_POINTS)],
                           centre=centre)} if v else {}


def named_shape(name: str) -> dict:
    """Shapes known from an instrument's name: pulse widths, square, triangle, sawtooth."""
    m = re.search(r"(\d+(?:\.\d+)?)%", name)
    duty = float(m.group(1)) / 100 if m else None
    m = re.search(r"(\d+)/16", name)
    if m:
        duty = int(m.group(1)) / 16
    if duty is None and name.startswith("Square"):
        duty = 0.5
    if duty is not None:
        return table_shape([1 if i < duty * 32 else -1 for i in range(32)], centre=False)
    if name == "Triangle":                      # the NES's: 32 steps of 4 bits
        return table_shape([15 - i if i < 16 else i - 16 for i in range(32)])
    if name == "Sawtooth":
        return table_shape([i // 4 for i in range(28)])
    return {}


# instruments that are noise by name (any chip); "Periodic noise" is a tone (bass)
UNPITCHED_PREFIXES = ("Noise", "White noise")


class Notes:
    """Collects what each channel sounds like over time (set() by the decoders) and turns
    it into notes at the end (result()).

    A chip has no notes, only a pitch and a level that the game's driver keeps changing,
    so notes are found afterwards:
    - silence, an instrument change or the level jumping up starts a new note (not
      within the first ATTACK_S of a note: drivers raise the level in steps there);
    - a pitch within half a semitone of the note's own stays in it;
    - a pitch further off that comes back within MOD_BACK_S (vibrato, trills on one note)
      stays in it too, up to MOD_DEPTH semitones;
    - anything else (a new pitch that stays) starts a new note.
    A state that lasts under a millisecond (a register half-written) is skipped."""
    MOD_DEPTH = 2.0
    MOD_BACK_S = 0.25
    REATTACK = 16                   # level steps up (0-127) that count as a new note
    ATTACK_S = 0.06                 # ... except while a note is still rising (its attack)

    def __init__(self):
        self.channels: list[dict] = []
        self.index: dict[str, int] = {}
        self.fxs: dict = {}                 # (channel id, kind) -> [(t, value)]
        self.insts: list[dict] = []
        self.inst_ix: dict[str, int] = {}
        self.states: dict[int, list] = {}     # channel -> [(t, key or None, vel, inst, strike)]
        self.explicit: set[int] = set()       # channels whose chip says when notes start

    def inst(self, name: str) -> int:
        if name not in self.inst_ix:
            self.inst_ix[name] = len(self.insts)
            self.insts.append({"name": name, "source": ""})
            if name.startswith(UNPITCHED_PREFIXES):
                self.insts[-1]["pitched"] = False
            self.insts[-1].update(named_shape(name))
        return self.inst_ix[name]

    def fx(self, cid: str, t: float, kind: str, value):
        """A channel setting that shapes its sound but not its notes, as it changes:
        "pan" (-1 left .. 1 right, None: neither side), "echo" (1 on, 0 off)."""
        lst = self.fxs.setdefault((cid, kind), [])
        if not lst or lst[-1][1] != value:
            if lst and abs(lst[-1][0] - t) < 1e-3:
                lst.pop()                       # set twice at once (left, then right): the last counts
                if lst and lst[-1][1] == value:
                    return
            lst.append((round(t, 4), value))

    def shape(self, name: str, make):
        """An instrument's waveform for the view (see wave_shape), made once: make() is
        called only the first time."""
        inst = self.insts[self.inst(name)]
        if "wave" not in inst and "env" not in inst:
            inst.update(make())

    def unpitched(self, name: str):
        """An instrument with no pitch of its own (a drum, noise, a sample with no clear
        period): its "key" says which sound, or how bright, not a note. The view draws
        it apart (outlined; in the roll, a band of its own)."""
        self.insts[self.inst(name)]["pitched"] = False

    def set(self, cid: str, name: str, t: float, key: float | None, vel: int, inst: str,
            strike: bool | None = None):
        """The channel's state from time t: key None = silent. strike: None = the notes
        are found from the states (PSG); True/False = the chip says it (key on: FM, DAC)."""
        if cid not in self.index:
            if key is None:
                return
            self.index[cid] = len(self.channels)
            self.channels.append({"id": cid, "name": name, "muted": False})
        ch = self.index[cid]
        if strike is not None:
            self.explicit.add(ch)
        if key is None or not 0 <= key <= 127 or vel <= 0:
            key, vel = None, 0
        ix = self.inst(inst) if key is not None else -1
        st = self.states.setdefault(ch, [])
        if st and st[-1][0] == t:                          # same moment: the last write wins,
            strike = bool(strike) or st[-1][4]             # a key on in it stays
            st[-1] = (t, key, vel, ix, strike)
        else:
            st.append((t, key, vel, ix, bool(strike)))

    def _segments(self, st, seconds):
        """[(start, end, key, vel, inst)] of the sounding states, merged where nothing
        changed, short glitches dropped."""
        segs, carry = [], False
        for i, (t, key, vel, inst, strike) in enumerate(st):
            end = st[i + 1][0] if i + 1 < len(st) else seconds
            if end - t <= 0.001:
                # a glitch (registers half-written): the sound before it goes on through
                # it; a key on in it counts for what follows
                if segs and abs(segs[-1][1] - t) < 1e-9:
                    segs[-1][1] = end
                carry = carry or strike
                continue
            strike, carry = strike or carry, False
            if key is None:
                continue
            if (segs and segs[-1][1] == t and segs[-1][2] == key and segs[-1][3] == vel
                    and segs[-1][4] == inst and not strike):
                segs[-1][1] = end
            else:
                segs.append([t, end, key, vel, inst, strike])
        return segs

    def _modulation(self, segs, i, center, swinging) -> bool:
        """Is the pitch at segs[i] a swing around `center` rather than a new note? Yes if
        it comes back to the centre within MOD_BACK_S. A note that already swings may also
        end on a swing (the last one of a vibrato, then silence or the next note); in a
        note that does not swing, a step that does not come back is a melody: a new note."""
        t0, end = segs[i][:2]
        j = i + 1
        while j < len(segs) and segs[j][0] - t0 <= self.MOD_BACK_S:
            if abs(segs[j][0] - end) > 1e-6:
                return swinging                 # silence after it
            if abs(segs[j][2] - center) < 0.5:
                return True
            if abs(segs[j][2] - center) > self.MOD_DEPTH:
                return swinging                 # a jump: the last swing, or a melody step
            end = segs[j][1]
            j += 1
        if j >= len(segs) or abs(segs[j][0] - end) > 1e-6:
            return swinging and end - t0 < self.MOD_BACK_S
        return False

    def _notes(self, ch, segs, explicit=False):
        out, cur = [], None     # cur = [ch, start, end, key, vel, inst, centre, last vel, swings]
        for i, (t0, t1, key, vel, inst, strike) in enumerate(segs):
            joined = cur is not None and abs(t0 - cur[2]) < 1e-6
            if explicit:
                joined = joined and not strike         # the chip's key on is the note
            else:
                joined = joined and inst == cur[5] and (
                    vel <= cur[7] + self.REATTACK or t0 - cur[1] < self.ATTACK_S)
            if joined and not explicit and abs(key - cur[6]) >= 0.5:
                joined = abs(key - cur[6]) <= self.MOD_DEPTH and self._modulation(segs, i, cur[6], cur[8])
                if joined:
                    cur[8] = True
            if joined:
                cur[2], cur[7] = t1, vel
                cur[9].append((t0, key, vel))
                continue
            cur = [ch, t0, t1, int(round(key)), vel, inst, key, vel, False, [(t0, key, vel)]]
            out.append(cur)
        res = []
        for n in out:
            r = [n[0], round(n[1], 4), max(0.01, round(n[2] - n[1], 4)), n[3], n[4], n[5]]
            # how the note moved inside: [[seconds from the start, semitones from the
            # note's key, level 0-127]], only where something moves (vibrato, slides, fades)
            line, last = [], None
            for t, k, v in n[9]:
                pt = (round(k - n[3], 2), v)
                if pt != last:
                    line.append([round(t - n[1], 4), pt[0], pt[1]])
                    last = pt
            if len(line) > 1 or (line and abs(line[0][1]) >= 0.05):
                r.append(line)
            res.append(r)
        return res

    def result(self, seconds: float, chips: tuple = ()) -> dict:
        """Channels grouped by chip (in the order given, then by name), each chip's own
        channels first, then its SSG ("S") and rhythm ("R") ones; each gets its chip as
        "group" ("YM2413", "AY-3-8910 #2")."""
        def key(i):
            chip, inst, ch = self.channels[i]["id"].rsplit(".", 2)
            kind = {"S": 1, "R": 2}.get(ch[:1], 0)
            num = int(ch[1:] if kind else ch) if (ch[1:] if kind else ch).isdigit() else 0
            rank = chips.index(chip) if chip in chips else len(chips)
            return rank, chip, int(inst) if inst.isdigit() else 0, kind, num
        order = sorted(range(len(self.channels)), key=key)
        for ch in self.channels:
            chip, inst, _ = ch["id"].rsplit(".", 2)
            ch["group"] = CHIP_LABEL.get(chip, chip) + (f" #{int(inst) + 1}" if inst not in ("", "0") else "")
        remap = {old: new for new, old in enumerate(order)}
        notes = []
        for ch, st in self.states.items():
            notes += self._notes(remap[ch], self._segments(st, seconds), ch in self.explicit)
        notes.sort(key=lambda n: (n[1], n[0]))
        fx: dict = {}
        for (cid, kind), lst in self.fxs.items():
            if cid in self.index:                       # only channels that play
                fx.setdefault(kind, []).extend([remap[self.index[cid]], t, v] for t, v in lst)
        for lst in fx.values():
            lst.sort(key=lambda x: (x[0], x[1]))
        return {"channels": [self.channels[i] for i in order], "notes": notes,
                "instruments": self.insts, "seconds": seconds, "fx": fx}


class SN76489:
    """3 square channels and a noise channel. Writes: a latch byte (bit 7 set: channel,
    tone or volume, low 4 bits) or a data byte (the upper 6 bits of the latched tone
    period). Frequency = clock / (32 * period); volume = 4-bit attenuation (15 = off)."""
    NAMES = ("PSG 1", "PSG 2", "PSG 3", "Noise")

    def __init__(self, notes: Notes, clock: int, inst: int):
        self.n, self.clock, self.inst = notes, clock or 3579545, inst
        self.period = [0x3FF, 0x3FF, 0x3FF, 0]
        self.att = [15, 15, 15, 15]
        self.latch = (0, 0)

    def stereo(self, t: float, v: int):
        """Game Gear stereo (VGM 0x4F dd): bits 0-3 right, 4-7 left, per channel."""
        for ch in range(4):
            self.n.fx(f"SN76496.{self.inst}.{ch}", t, "pan", lr_pan(v >> (ch + 4) & 1, v >> ch & 1))

    def write(self, t: float, v: int):
        if v & 0x80:
            ch, typ = (v >> 5) & 3, (v >> 4) & 1
            self.latch = (ch, typ)
            if typ:
                self.att[ch] = v & 0x0F
            elif ch < 3:
                self.period[ch] = (self.period[ch] & 0x3F0) | (v & 0x0F)
            else:
                self.period[3] = v & 0x07
        else:
            ch, typ = self.latch
            if typ:
                self.att[ch] = v & 0x0F
            elif ch < 3:
                self.period[ch] = (self.period[ch] & 0x00F) | ((v & 0x3F) << 4)
            else:
                self.period[3] = v & 0x07
        self.update(t, ch)
        if ch == 2 and (self.period[3] & 3) == 3:
            self.update(t, 3)                       # noise clocked by channel 3's period

    def update(self, t: float, ch: int):
        suffix = f" ({self.inst + 1})" if self.inst else ""
        cid, name = f"SN76496.{self.inst}.{ch}", self.NAMES[ch] + suffix
        vel = round((15 - self.att[ch]) * 127 / 15)
        if ch < 3:
            p = self.period[ch] or 0x400
            # very short periods are not notes: games park the tone there for sample playback
            key = key_of(self.clock / (32 * p)) if p >= 8 else None
            self.n.set(cid, name, t, key, vel, "Square")
        else:
            nf = self.period[3]
            rate = (0x10, 0x20, 0x40)[nf & 3] if (nf & 3) < 3 else (self.period[2] or 0x400)
            periodic = not (nf & 4)
            # periodic noise is a 1/16-duty pulse at clock/(32*N*16): games use it for bass
            key = key_of(self.clock / (32 * rate * (16 if periodic else 1)))
            self.n.set(cid, name, t, max(0.0, min(127.0, key)), vel,
                       "Periodic noise" if periodic else "White noise")


# the operators that are heard (carriers) per FM algorithm; the others only shape the sound
CARRIERS = ({4}, {4}, {4}, {4}, {2, 4}, {2, 3, 4}, {2, 3, 4}, {1, 2, 3, 4})
# register slot order within 0x30-0x9F: operator 1, 3, 2, 4
SLOT_OP = (1, 3, 2, 4)


def fm_level(tl_db: float) -> int:
    """An attenuation in dB as a level 0-127, linear in dB over 48 dB (like the PSG's
    2 dB steps over 30 dB, so both read alike)."""
    return round(127 * max(0.0, 1.0 - tl_db / 48.0))


class FM:
    """A Yamaha 4-operator FM chip (OPN and OPM families): channels of four operators.
    - A note is the chip's key on (the subclass reads which register says it).
    - Level: the carriers' envelopes plus their total level, the loudest carrier; which
      operators are carriers depends on the channel's algorithm. The envelopes (attack,
      decay, sustain, release, with key scaling) are run as the chip runs them, in steps
      of EG_STEP; a note lasts through its release.
    - Instrument: the channel's patch (algorithm, feedback, the operators' settings and
      the modulators' levels), numbered as they appear.
    Subclasses give the registers: op(c, slot, name) for an operator's settings (OPN
    names: "dt" detune/multiple, "tl", "ar" key scaling/attack, "d1r", "d2r", "rr"
    sustain level/release), alg_fb(c), key(c) (MIDI key), kc(c) (key code, 5 bits)."""

    EG_STEP = 1 / 120                   # how finely the envelopes are followed (s)
    SILENT = 960                        # attenuation (of 1023, 0.094 dB steps) that is silence
    CHIP = ""
    NCH = 6
    SLOTS = 4                           # operators per channel
    ATTACK_DIV = 16.0                   # the attack's exponential speed: rate speed / this
    INSTANT_AR = 62                     # effective attack rates from here on are instant

    def __init__(self, notes: Notes, inst: int, eg_rate: float):
        self.n, self.inst = notes, inst
        self.eg_rate = eg_rate                         # envelope generator ticks per second
        n = self.NCH
        self.on = [False] * n
        # per channel and operator slot: [phase a/d/s/r/off, attenuation 0-1023]
        self.eg = [[["off", 1023.0] for _ in range(self.SLOTS)] for _ in range(n)]
        self.eg_t = [0.0] * n
        self.tick_t = 0.0
        self.rates: list = [None] * n              # per channel: the operators' _rates, cached
        self.sounding = [False] * n
        self.last_vel = [-1] * n
        self.last_key: list = [None] * n           # the pitch last noted per channel
        self.off_key: list = [None] * n            # ... and when it was keyed off
        self.patch = [""] * n
        self.patches: dict = {}

    # --- per chip ---
    def op(self, c: int, slot: int, name: str) -> int:
        raise NotImplementedError

    def alg_fb(self, c: int) -> int:
        raise NotImplementedError

    def key(self, c: int) -> float | None:
        raise NotImplementedError

    def kc(self, c: int) -> int:
        raise NotImplementedError

    def cid(self, c: int):
        suffix = f" ({self.inst + 1})" if self.inst else ""
        return f"{self.CHIP}.{self.inst}.{c}", f"FM {c + 1}{suffix}"

    def quiet(self, c: int) -> bool:
        """The channel is used for something else now (the YM2612's DAC)."""
        return False

    # --- envelopes ---
    def _speed(self, rate: int) -> float:
        """Envelope steps per second at an effective rate 0-63: the chip updates every
        2^(11 - rate/4) ticks by 1-1.75 steps, and by more at the top rates."""
        if rate <= 0:
            return 0.0
        r4, frac = rate >> 2, (4 + (rate & 3)) / 4
        return self.eg_rate * frac * (2.0 ** (r4 - 11))

    def _rates(self, c: int, slot: int):
        """Effective attack, decay, sustain and release rates, and the sustain level."""
        ks_ar, rr = self.op(c, slot, "ar"), self.op(c, slot, "rr")
        kc = self.kc(c) >> (3 - (ks_ar >> 6))
        eff = lambda v: min(63, 2 * v + kc) if v else 0          # noqa: E731
        sl = rr >> 4
        return (eff(ks_ar & 0x1F), eff(self.op(c, slot, "d1r") & 0x1F),
                eff(self.op(c, slot, "d2r") & 0x1F), eff(((rr & 0x0F) << 1) | 1),
                1023.0 if sl == 15 else sl * 32.0)

    def _eg_run(self, c: int, dt: float):
        rates = self.rates[c]
        if rates is None:
            rates = self.rates[c] = [self._rates(c, slot) for slot in range(self.SLOTS)]
        for slot in range(self.SLOTS):
            op = self.eg[c][slot]
            if op[0] == "off":
                continue
            ar, d1r, d2r, rr, sl = rates[slot]
            if op[0] == "a":
                if ar >= self.INSTANT_AR:
                    op[1] = 0.0
                else:
                    # attack: each update takes a fraction of what is left (OPN: 1/16)
                    op[1] *= math.exp(-self._speed(ar) / self.ATTACK_DIV * dt)
                if op[1] < 1.0:
                    op[0], op[1] = "d", 0.0
            elif op[0] == "d":
                op[1] += self._speed(d1r) * dt
                if op[1] >= sl:
                    op[0], op[1] = "s", sl
            elif op[0] == "s":
                op[1] = min(1023.0, op[1] + self._speed(d2r) * dt)
            elif op[0] == "r":
                op[1] += self._speed(rr) * dt
                if op[1] >= 1023:
                    op[0], op[1] = "off", 1023.0

    def carrier_att(self, c: int) -> list:
        """The carriers' attenuations (envelope plus total level, 1023 = silent)."""
        alg = self.alg_fb(c) & 7
        return [self.eg[c][slot][1] + (self.op(c, slot, "tl") & 0x7F) * 8
                for slot in range(4) if SLOT_OP[slot] in CARRIERS[alg]]

    def _level(self, c: int) -> int:
        """The loudest carrier: its envelope plus its total level, as a level 0-127."""
        att = self.carrier_att(c)
        best = min(att) if att else 1023
        return 0 if best >= self.SILENT else fm_level(best * 0.09375)

    def _advance(self, c: int, t: float):
        """Runs channel c's envelopes up to t, noting the level as it moves."""
        while self.eg_t[c] < t - 1e-9:
            step = min(self.EG_STEP, t - self.eg_t[c])
            self._eg_run(c, step)
            self.eg_t[c] += step
            if self.sounding[c]:
                self._emit(c, self.eg_t[c])
        self.eg_t[c] = t

    def _retuned(self, c: int, t: float) -> bool:
        """Retuned in its release (a driver readying the next note, or parking the channel
        at block 0, often in the key off's own write): what is left of the tail is not
        this note, which ends there."""
        if self.on[c] or self.key(c) == self.off_key[c]:
            return False
        cid, name = self.cid(c)
        self.n.set(cid, name, t, None, 0, "", strike=False)
        self.sounding[c], self.last_vel[c] = False, -1
        return True

    def _note(self, c, t, vel, strike=None):
        cid, name = self.cid(c)
        self.last_key[c] = self.key(c)
        self.n.set(cid, name, t, self.last_key[c], max(1, vel), self.patch[c], strike=strike)
        self.last_vel[c] = vel

    def _emit(self, c: int, t: float, strike: bool = False):
        if not (self.sounding[c] or strike):
            return
        if not strike and self._retuned(c, t):
            return
        cid, name = self.cid(c)
        vel = self._level(c)
        if vel <= 0 and not self.on[c]:
            if self.sounding[c]:
                self.n.set(cid, name, t, None, 0, "", strike=False)
            self.sounding[c] = False
            self.last_vel[c] = -1
            return
        if strike or abs(vel - self.last_vel[c]) >= 2:
            self._note(c, t, vel, strike)

    def _patch(self, c: int) -> str:
        af = self.alg_fb(c)
        alg = af & 7
        sig = [af & 0x3F]
        for slot in range(4):
            for name in ("dt", "ar", "d1r", "d2r", "rr", "ssg"):
                sig.append(self.op(c, slot, name))
            if SLOT_OP[slot] not in CARRIERS[alg]:
                sig.append(self.op(c, slot, "tl") & 0x7F)   # modulators' levels shape the sound
        sig = bytes(sig)
        if sig not in self.patches:
            self.patches[sig] = f"FM patch {len(self.patches) + 1} (alg {alg})"
        return self.patches[sig]

    # --- the computed waveform (engines/fmwave.py) ---
    SHAPE_AT = (0.01, 0.1, 0.5)         # moments of a note shown (s after the key on)
    NOISE_BELOW = 0.6                   # periods less alike than this at the attack: noise

    def fm_def(self, c: int):
        """(family, algorithm, feedback, [(multiple, total level in envelope units,
        waveform) per operator 1..n], note frequency, sample rate); None if unknown."""
        af = self.alg_fb(c)
        ops = [None] * 4
        for slot in range(4):
            m = self.op(c, slot, "dt") & 15
            ops[SLOT_OP[slot] - 1] = (0.5 if m == 0 else m, (self.op(c, slot, "tl") & 0x7F) * 8, 0)
        key = self.key(c)
        if key is None:
            return None
        return "opn", af & 7, (af >> 3) & 7, ops, 440 * 2 ** ((key - 69) / 12), self.fm_fs()

    def fm_fs(self) -> float:
        return self.clock / self.fs_div

    def lfo_state(self, c: int):
        """(vibrato, tremolo) from the chip's own LFO on channel c: 1 on, 0 off."""
        return 0, 0

    def _eg_curve(self, c: int, times) -> list:
        """The operators' envelope attenuations at moments after a key on (from silence),
        run on a copy: the channel's own envelopes are left as they are."""
        saved = [list(op) for op in self.eg[c]]
        for op in self.eg[c]:
            op[0], op[1] = "a", 1023.0
        self._eg_run(c, 0.0)
        out, now = [], 0.0
        for t in times:
            while now < t - 1e-9:
                step = min(self.EG_STEP / 4, t - now)
                self._eg_run(c, step)
                now += step
            out.append([op[1] for op in self.eg[c]])
        self.eg[c] = saved
        return out

    def _shape_patch(self, c: int):
        """A new patch: its waveform at a few moments of a note ("frames"), and, if it does
        not repeat at the attack (feedback noise: FM drums), no pitch of its own."""
        name = self.patch[c]
        inst = self.n.insts[self.n.inst(name)]
        if "frames" in inst:
            return
        try:
            from .fmwave import shape
            spec = self.fm_def(c)
            if spec is None:
                return
            family, alg, fb, ops, f0, fs = spec
            if self.rates[c] is None:
                self.rates[c] = [self._rates(c, slot) for slot in range(self.SLOTS)]
            frames, first = [], None
            curve = self._eg_curve(c, self.SHAPE_AT)
            for t, att in zip(self.SHAPE_AT, curve):
                # (slot order -> operator order, as fm_def gives them)
                by_op = self._att_by_op(att)
                w, alike = shape(family, alg, fb, [(m, int(min(1023, tl + a)), wv)
                                                   for (m, tl, wv), a in zip(ops, by_op)], f0, fs)
                if first is None:
                    first = alike
                if w:
                    frames.append([t, w])
        except Exception:                       # noqa: BLE001 - only a picture
            return
        if frames:
            inst["frames"] = frames
            if first is not None and first < self.NOISE_BELOW:
                self.n.unpitched(name)

    def _att_by_op(self, att: list) -> list:
        out = [0.0] * len(att)
        for slot, a in enumerate(att):
            out[SLOT_OP[slot] - 1] = a
        return out

    # --- what the register writes mean ---
    def rates_change(self, c: int, t: float):
        """An envelope rate or the key scaling of channel c is about to change."""
        self._advance(c, t)                             # run up to now with the old rates
        self.rates[c] = None

    def key_onoff(self, t: float, c: int, now: bool):
        self._advance(c, t)
        was = self.on[c]
        self.on[c] = now
        if now and not was:
            self.patch[c] = self._patch(c)
            self._shape_patch(c)
            vib, trem = self.lfo_state(c)                 # the chip's LFO on this note
            cid = self.cid(c)[0]
            self.n.fx(cid, t, "vib", vib)
            self.n.fx(cid, t, "trem", trem)
            for op in self.eg[c]:
                op[0] = "a"                     # the attack starts from where it is
            self._eg_run(c, 0.0)                # (the fastest attacks are instant)
            self.update(t, c, strike=True)
        elif was and not now:
            self.off_key[c] = self.last_key[c]
            for op in self.eg[c]:
                if op[0] != "off":
                    op[0] = "r"
            self._emit(c, t)

    def changed(self, t: float, c: int):
        """Channel c's pitch, level or algorithm was written."""
        self._advance(c, t)
        if self.sounding[c]:
            self.update(t, c)

    def update(self, t: float, c: int, strike: bool = False):
        """The channel's pitch or level changed at t (a register write)."""
        if self.quiet(c):
            return
        if self.sounding[c] or strike:
            cid, name = self.cid(c)
            if not strike and self._retuned(c, t):
                return
            if strike:
                self.sounding[c] = True
                self._emit(c, t, strike=True)
            elif self._level(c) > 0 or self.on[c]:
                self._note(c, t, self._level(c))
            else:
                self._emit(c, t)

    def tick(self, t: float):
        """Moves the envelopes on (at most every EG_STEP). Silent channels catch up at
        their next write."""
        if t - self.tick_t >= self.EG_STEP:
            self.tick_t = t
            for c in range(self.NCH):
                if self.sounding[c]:
                    self._advance(c, t)

    def finish(self, t: float):
        self.tick(t)


class OPN(FM):
    """The OPN family (YM2203, YM2608, YM2610, YM2612): channels 1-3 on port 0, 4-6 on
    port 1; key on in register 0x28 (channel, operators on); pitch from F-number and
    block (0xA4 latched, then 0xA0): f = fnum * fs / 2^(21-block), fs = clock / FS_DIV."""
    STEREO = True                       # 0xB4+: bit 7 left, bit 6 right
    OPREG = {"dt": 0x30, "tl": 0x40, "ar": 0x50, "d1r": 0x60, "d2r": 0x70, "rr": 0x80, "ssg": 0x90}
    FS_DIV = 144                        # the FM sample rate is clock / FS_DIV
    PRESCALE = {}                       # register -> FS_DIV it sets (0x2D-0x2F)

    def __init__(self, notes: Notes, clock: int, inst: int):
        self.clock = clock
        self.fs_div = self.FS_DIV
        self.reg = [bytearray(256), bytearray(256)]
        super().__init__(notes, inst, clock / self.fs_div / 3)

    def _ch(self, c: int):
        """port, register offset of channel c"""
        return (0, c) if c < 3 else (1, c - 3)

    def lfo_state(self, c):
        """OPN2/OPNA/OPNB: the LFO on (0x22 bit 3), the channel's PMS (vibrato) and AMS
        (tremolo, for operators with their AM bit, 0x60+ bit 7) in 0xB4+."""
        if not self.STEREO or not self.reg[0][0x22] & 8:
            return 0, 0
        port, o = self._ch(c)
        b4 = self.reg[port][0xB4 + o]
        am = any(self.op(c, slot, "d1r") & 0x80 for slot in range(4))
        return int(bool(b4 & 7)), int(bool(b4 & 0x30) and am)

    def op(self, c, slot, name):
        port, o = self._ch(c)
        return self.reg[port][self.OPREG[name] + 4 * slot + o]

    def alg_fb(self, c):
        port, o = self._ch(c)
        return self.reg[port][0xB0 + o]

    def _fnum(self, c):
        port, o = self._ch(c)
        r = self.reg[port]
        return ((r[0xA4 + o] & 7) << 8) | r[0xA0 + o], (r[0xA4 + o] >> 3) & 7

    def key(self, c):
        fnum, block = self._fnum(c)
        if not fnum:
            return None
        return key_of(fnum * self.clock / self.fs_div / (1 << (21 - block)))

    def kc(self, c):
        """Key code (block and the top F-number bits), for the envelopes' key scaling."""
        fnum, block = self._fnum(c)
        b10, b9, b8, b7 = (fnum >> 10) & 1, (fnum >> 9) & 1, (fnum >> 8) & 1, (fnum >> 7) & 1
        n3 = (b10 & (b9 | b8 | b7)) | ((1 - b10) & b9 & b8 & b7)
        return (block << 2) | (b10 << 1) | n3

    def write(self, t: float, port: int, a: int, v: int):
        if 0x50 <= a <= 0x8F or 0xA0 <= a <= 0xA6:     # envelope rates or key scaling change
            o = a & 3
            if o < 3 and o + 3 * port < self.NCH:
                self.rates_change(o + 3 * port, t)
        self.reg[port][a] = v
        if port == 0 and a == 0x28:                     # key on/off
            c = v & 7
            c = c if c < 3 else c - 1 if c in (4, 5, 6) else None
            if c is not None and c < self.NCH:
                self.key_onoff(t, c, bool(v & 0xF0))
        elif port == 0 and a in self.PRESCALE:
            self.fs_div = self.PRESCALE[a]
            self.eg_rate = self.clock / self.fs_div / 3
            self.rates = [None] * self.NCH
        elif 0xA0 <= a <= 0xA2 or 0x40 <= a <= 0x4F or 0xB0 <= a <= 0xB2:
            o = a & 3
            if o < 3 and o + 3 * port < self.NCH:
                self.changed(t, o + 3 * port)
        elif 0xB4 <= a <= 0xB6 and a - 0xB4 + 3 * port < self.NCH and self.STEREO:
            self.n.fx(self.cid(a - 0xB4 + 3 * port)[0], t, "pan", lr_pan(v & 0x80, v & 0x40))


class AY:
    """The AY-3-8910 / YM2149 PSG, alone or as the SSG part of the YM2203/2608/2610: three
    square channels, each with the noise mixed in or not (register 7, bits off = on).
    Tone period: registers 0-5 (12 bits), f = clock / (16 * period); noise period:
    register 6; volume: registers 8-10 (bit 4: the envelope generator sets it, shown at
    full). A channel with neither tone nor noise (sample playback by volume) is silent."""

    def __init__(self, notes: Notes, clock: float, chip: str, inst: int, prefix: str = "",
                 label: str = "PSG", base: int = 0):
        self.n, self.clock, self.chip, self.inst = notes, clock or 1789772, chip, inst
        self.prefix, self.label, self.base = prefix, label, base     # base: first channel number
        self.r = bytearray(16)
        self.r[7] = 0x3F

    def write(self, t: float, a: int, v: int):
        if a > 15:
            return
        self.r[a] = v
        if a <= 5:
            self.update(t, a >> 1)
        elif a in (6, 7):
            for c in range(3):
                self.update(t, c)
        elif 8 <= a <= 10:
            self.update(t, a - 8)

    def update(self, t: float, c: int):
        suffix = f" ({self.inst + 1})" if self.inst else ""
        cid = f"{self.chip}.{self.inst}.{self.prefix}{c + self.base}"
        name = f"{self.label} {'ABC'[c]}{suffix}"
        tone, noise = not (self.r[7] >> c) & 1, not (self.r[7] >> (c + 3)) & 1
        amp = self.r[8 + c]
        env = bool(amp & 0x10)
        vel = 127 if env else round((amp & 0x0F) * 127 / 15)
        if not (tone or noise) or vel <= 0:
            self.n.set(cid, name, t, None, 0, "")
            return
        if tone:
            p = self.r[2 * c] | (self.r[2 * c + 1] & 0x0F) << 8
            # very short periods are not notes (a carrier for samples)
            key = key_of(self.clock / (16 * p)) if p >= 8 else None
            inst = "Square + noise" if noise else "Square"
        else:
            p = (self.r[6] & 0x1F) or 1
            key = max(0.0, min(127.0, key_of(self.clock / (16 * p))))
            inst = "Noise"
        if env:
            inst += " (envelope)"
        self.n.set(cid, name, t, key, vel, inst)


class Shots:
    """One-shot notes (drums, samples): a hit lasts its length or until the next hit
    on the channel, or a key off."""

    def __init__(self, notes: Notes):
        self.n = notes
        self.open: dict = {}                # cid -> (name, start, end or None)

    def hit(self, cid: str, name: str, t: float, key: float, vel: int, inst: str,
            length_s: float | None, pitched: bool = False):
        self.stop(cid, t)
        if not pitched:
            self.n.unpitched(inst)                  # drums, drum samples: a drum map
        self.n.set(cid, name, t, key, max(1, vel), inst, strike=True)
        self.open[cid] = (name, t, t + length_s if length_s else None)

    def stop(self, cid: str, t: float):
        if cid in self.open:
            name, t0, end = self.open.pop(cid)
            end = t if end is None else min(t, end)
            self.n.set(cid, name, max(end, t0 + 0.002), None, 0, "", strike=False)

    def tick(self, t: float):
        for cid, (_, _, end) in list(self.open.items()):
            if end is not None and t >= end:
                self.stop(cid, end)


def _db_level(att_db: float) -> int:
    return fm_level(max(0.0, att_db))


def adpcm_b_decode(data: bytes, limit: int):
    """The first `limit` samples of delta-T ADPCM (YM2608 ADPCM, YM2610 ADPCM-B, Y8950):
    4-bit codes, high nibble first, each a step up or down that grows or shrinks."""
    out = []
    acc, step = 0, 127
    for byte in data:
        for x in (byte >> 4, byte & 0x0F):
            d = ((2 * (x & 7) + 1) * step) >> 3
            acc = max(-32768, min(32767, acc - d if x & 8 else acc + d))
            step = max(127, min(24576, (step * DELTA_SCALE[x & 7]) >> 6))
            out.append(acc)
        if len(out) >= limit:
            break
    return out[:limit]


DELTA_SCALE = (57, 57, 57, 57, 77, 102, 128, 153)


def pitch_period(pcm) -> float | None:
    """A sample's pitch period in samples (autocorrelation), or None if it has no clear
    pitch (drums, noise). The attack is skipped; the first lag nearly as strong as the
    best one is taken, so the octave below is not picked."""
    import numpy as np
    x = np.asarray(pcm, dtype=np.float64)
    skip = min(len(x) // 10, 1000)
    x = x[skip:skip + 4096]
    n = len(x)
    if n < 256:
        return None
    x = x - x.mean()
    if not x.any():
        return None
    f = np.fft.rfft(x, 2 * n)
    r = np.fft.irfft(f * np.conj(f))[:n]
    r = r / r[0] * (n / (n - np.arange(n)))          # normalised, unbiased
    hi = min(n // 2, 2000)
    lag = 4
    while lag < hi and r[lag] > 0:                   # past the first peak (lag 0)
        lag += 1
    if lag >= hi:
        return None
    seg = r[lag:hi]
    best = seg.max()
    if best < 0.5:
        return None
    k = lag + int(np.argmax(seg >= 0.9 * best))
    while k + 1 < hi and r[k + 1] > r[k]:            # to the top of that peak
        k += 1
    a, b, c = r[k - 1], r[k], r[k + 1] if k + 1 < n else r[k]
    den = a - 2 * b + c
    return k + (0.5 * (a - c) / den if den else 0.0)


class ADPCM:
    """The OPNA/OPNB delta-T ADPCM channel (YM2608's "ADPCM", YM2610's "ADPCM-B"): one
    sample voice played at a pitch. Registers from `base`: +0 control (bit 7 start, bit 4
    repeat, bit 0 reset), +1 control 2, +2/+3 start, +4/+5 end (address units), +9/+10
    delta-N (rate = delta-N / 65536 * fs), +11 level (linear). A sample is a note. Its key
    is the sample's own pitch (found in the sample data the VGM carries, see pitch_period)
    at the rate it plays at; for a sample without a clear pitch, or without its data,
    the rate (C4 = 16 kHz)."""

    def __init__(self, shots: Shots, cid: str, name: str, fs: float, base: int, unit_shift):
        self.s, self.cid, self.name, self.fs, self.base = shots, cid, name, fs, base
        self.unit_shift = unit_shift        # int, or a function of control 2
        self.r = bytearray(16)
        self.samples: dict = {}
        self.periods: dict = {}             # (start, end) -> pitch period in samples, or None
        self.rom = bytearray()
        self.playing = None                 # (instrument, start) of the sounding sample

    def load(self, start: int, data: bytes):
        """Sample memory from a VGM data block."""
        if len(self.rom) < start + len(data):
            self.rom.extend(bytes(start + len(data) - len(self.rom)))
        self.rom[start:start + len(data)] = data

    def _span(self):
        r = self.r
        shift = self.unit_shift(r[1]) if callable(self.unit_shift) else self.unit_shift
        start, end = r[2] | r[3] << 8, r[4] | r[5] << 8
        return start << shift, (end + 1) << shift

    def _key(self, rate: float) -> float:
        if not rate:
            return 60.0
        span = self._span()
        if span not in self.periods:
            a, b = span
            data = bytes(self.rom[a:min(b, len(self.rom))])
            self.periods[span] = pitch_period(adpcm_b_decode(data, 6000)) if data else None
        period = self.periods[span]
        key = key_of(rate / period) if period else 60 + 12 * math.log2(rate / 16000)
        return max(0.0, min(127.0, key))

    def _rate(self) -> float:
        return (self.r[9] | self.r[10] << 8) / 65536 * self.fs

    def write(self, t: float, a: int, v: int):
        a -= self.base
        if not 0 <= a < 16:
            return
        self.r[a] = v
        r = self.r
        if a == 0:
            if v & 0x80 and not v & 0x01:
                start = r[2] | r[3] << 8
                if start not in self.samples:
                    self.samples[start] = len(self.samples)
                rate = self._rate()
                a0, b0 = self._span()
                length = None if v & 0x10 or not rate else 2 * (b0 - a0) / rate
                inst = f"{self.name} sample {self.samples[start] + 1}"
                key = self._key(rate)
                self.s.hit(self.cid, self.name, t, key, self._vel(), inst, length,
                           pitched=self.periods.get(self._span()) is not None)
                span = self._span()
                self.s.n.shape(inst, lambda: wave_shape(adpcm_b_decode(
                    bytes(self.rom[span[0]:min(span[1], len(self.rom))]), 6000), self.periods.get(span)))
                self.playing = inst
            elif self.playing:
                self.s.stop(self.cid, t)
                self.playing = None
        elif a in (9, 10, 11) and self.playing and self.cid in self.s.open:
            # the pitch or level changed while it plays: the note goes on, moved
            self.s.n.set(self.cid, self.name, t, self._key(self._rate()), max(1, self._vel()),
                         self.playing, strike=False)

    def _vel(self) -> int:
        lv = self.r[11]
        return _db_level(-20 * math.log10(lv / 255)) if lv else 0


class YM2612(OPN):
    """The Mega Drive's FM chip: six channels, or five plus the DAC (8-bit samples,
    register 0x2A, on when 0x2B bit 7 is set).
    - DAC: a note per sample: a seek in the data bank (0xE0) or a DAC stream started
      (0x93/0x95), until the next one, the stream's end, or 25 ms without samples."""
    CHIP = "YM2612"

    def __init__(self, notes: Notes, clock: int, inst: int):
        super().__init__(notes, clock or 7670453, inst)
        self.dac_on = False
        self.dac_key = None             # (sample id, start) of the sounding sample
        self.dac_last = -1.0
        self.dac_end_at = None
        self.samples: dict = {}

    def cid(self, c):
        if c == 6:
            suffix = f" ({self.inst + 1})" if self.inst else ""
            return f"YM2612.{self.inst}.6", "DAC" + suffix
        return super().cid(c)

    def quiet(self, c):
        return c == 5 and self.dac_on                   # channel 6 is the DAC

    def write(self, t, port, a, v):
        super().write(t, port, a, v)
        if port == 0 and a == 0x2B:
            self.dac_on = bool(v & 0x80)
            if not self.dac_on:
                self._dac_end(t)
        elif port == 0 and a == 0x2A:
            self.dac_sample(t)

    def _dac_start(self, t: float, sample, length_s: float | None = None):
        if not self.dac_on:
            return
        self._dac_end(t)
        if sample not in self.samples:
            self.samples[sample] = len(self.samples)
        k = self.samples[sample]
        cid, name = self.cid(6)
        # each sample its own row, so drums read like a drum map
        self.n.unpitched(f"Sample {k + 1}")
        self.n.set(cid, name, t, 36 + (k % 48), 110, f"Sample {k + 1}", strike=True)
        self.dac_key = (sample, t)
        self.dac_last = t
        self.dac_end_at = t + length_s if length_s else None

    def _dac_end(self, t: float):
        if self.dac_key is not None:
            end = t if self.dac_end_at is None else min(t, self.dac_end_at)
            cid, name = self.cid(6)
            self.n.set(cid, name, max(end, self.dac_key[1] + 0.002), None, 0, "", strike=False)
            self.dac_key = None

    def dac_seek(self, t: float, offset: int):
        self._dac_start(t, ("bank", offset))

    def dac_stream(self, t: float, sample, length_s: float | None):
        self._dac_start(t, sample, length_s)

    def dac_sample(self, t: float, last: float | None = None):
        """Sample bytes written from t to `last`: keep the sounding sample going, or start
        one after a gap."""
        if not self.dac_on:
            return
        if self.dac_key is None or t - self.dac_last > 0.025:
            if self.dac_key is not None:
                self._dac_end(self.dac_last)
            self._dac_start(t, ("bank", "?") if self.dac_key is None else self.dac_key[0])
        self.dac_last = t if last is None else max(t, last)

    def tick(self, t: float):
        """Also ends a DAC sample that stopped (stream length passed, or no bytes for a
        while)."""
        super().tick(t)
        if self.dac_key is not None:
            if self.dac_end_at is not None and t >= self.dac_end_at:
                self._dac_end(self.dac_end_at)
            elif self.dac_end_at is None and t - self.dac_last > 0.025:
                self._dac_end(self.dac_last + 0.001)

    def finish(self, t):
        self.tick(t)
        self._dac_end(t)


class YM2203(OPN):
    """OPN (PC-88/98, arcade): three FM channels and an SSG (registers 0x00-0x0F)."""
    CHIP, NCH, FS_DIV = "YM2203", 3, 72
    STEREO = False                      # mono: no left/right bits
    PRESCALE = {0x2D: 72, 0x2E: 36, 0x2F: 24}
    SSG_DIV = 2                         # the SSG runs at clock / SSG_DIV (AY terms)

    def __init__(self, notes: Notes, clock: int, inst: int):
        super().__init__(notes, clock or 3993600, inst)
        self.ssg = AY(notes, self.clock / self.SSG_DIV, self.CHIP, inst, "S", "SSG")
        self.shots = Shots(notes)

    def write(self, t, port, a, v):
        if port == 0 and a < 0x10:
            self.ssg.write(t, a, v)
        else:
            super().write(t, port, a, v)

    def tick(self, t):
        super().tick(t)
        self.shots.tick(t)

    def finish(self, t):
        super().finish(t)
        for cid in list(self.shots.open):
            self.shots.stop(cid, t)


class YM2608(YM2203):
    """OPNA (PC-98): six FM channels, the SSG, six rhythm sounds from its ROM (port 0,
    0x10: key on bits 0-5, bit 7 = off; 0x11 total level, 0x18-0x1D each one's level)
    and a delta-T ADPCM channel (port 1, 0x00-0x0F)."""
    STEREO = True
    CHIP, NCH, FS_DIV = "YM2608", 6, 144
    PRESCALE = {0x2D: 144, 0x2E: 72, 0x2F: 48}
    SSG_DIV = 4
    RHYTHM = (("Bass drum", 36, 0.3), ("Snare", 38, 0.2), ("Top cymbal", 49, 0.6),
              ("Hi-hat", 42, 0.15), ("Tom", 45, 0.3), ("Rim shot", 37, 0.1))

    def __init__(self, notes, clock, inst):
        super().__init__(notes, clock or 7987200, inst)
        suffix = f" ({inst + 1})" if inst else ""
        self.adpcm = ADPCM(self.shots, f"{self.CHIP}.{inst}.12", "ADPCM" + suffix,
                           self.clock / 144, 0x00, lambda c2: 5 if c2 & 2 else 2)

    def write(self, t, port, a, v):
        if port == 0 and 0x10 <= a <= 0x1D:
            self.reg[0][a] = v
            if a == 0x10:
                suffix = f" ({self.inst + 1})" if self.inst else ""
                for k, (name, key, length) in enumerate(self.RHYTHM):
                    if not (v >> k) & 1:
                        continue
                    cid = f"{self.CHIP}.{self.inst}.{6 + k}"
                    if v & 0x80:
                        self.shots.stop(cid, t)
                    else:
                        att = (63 - (self.reg[0][0x11] & 0x3F)) * 0.75 + (31 - (self.reg[0][0x18 + k] & 0x1F)) * 0.75
                        self.shots.hit(cid, f"Rhythm{suffix}", t, key, _db_level(att), name, length)
        elif port == 1 and a < 0x10:
            self.adpcm.write(t, a, v)
        else:
            super().write(t, port, a, v)


class YM2610(YM2203):
    """OPNB (Neo Geo): four FM channels (six on the YM2610B), the SSG, six ADPCM-A
    sample channels (port 1: 0x00 key on bits 0-5, bit 7 = off; 0x01 total level, 0x08-
    0x0D levels, 0x10-0x2D start and end in 256-byte units, 18.5 kHz) and ADPCM-B (port 0,
    0x10-0x1F)."""
    STEREO = True
    CHIP, NCH, FS_DIV = "YM2610", 6, 144
    SSG_DIV = 4

    def __init__(self, notes, clock, inst):
        super().__init__(notes, clock or 8000000, inst)
        suffix = f" ({inst + 1})" if inst else ""
        self.adpcm = ADPCM(self.shots, f"{self.CHIP}.{inst}.12", "ADPCM-B" + suffix,
                           self.clock / 144, 0x10, 8)
        self.pcm = bytearray(0x30)
        self.samples: dict = {}

    def write(self, t, port, a, v):
        if port == 0 and 0x10 <= a <= 0x1F:
            self.adpcm.write(t, a, v)
        elif port == 1 and a < 0x30:
            self.pcm[a] = v
            if a == 0x00:
                suffix = f" ({self.inst + 1})" if self.inst else ""
                r = self.pcm
                for k in range(6):
                    if not (v >> k) & 1:
                        continue
                    cid, name = f"{self.CHIP}.{self.inst}.{6 + k}", f"ADPCM-A {k + 1}{suffix}"
                    if v & 0x80:
                        self.shots.stop(cid, t)
                        continue
                    start, end = r[0x10 + k] | r[0x18 + k] << 8, r[0x20 + k] | r[0x28 + k] << 8
                    if start not in self.samples:
                        self.samples[start] = len(self.samples)
                    ix = self.samples[start]
                    length = max(1, end - start + 1) * 256 * 2 / (self.clock / 432)
                    att = (63 - (r[0x01] & 0x3F)) * 0.75 + (31 - (r[0x08 + k] & 0x1F)) * 0.75
                    # each sample its own row, as the YM2612's DAC
                    self.shots.hit(cid, name, t, 36 + ix % 48, _db_level(att),
                                   f"ADPCM-A sample {ix + 1}", length)
        else:
            super().write(t, port, a, v)


class YM2151(FM):
    """OPM (arcade, X68000, Sharp X1): eight channels. Key on: register 0x08 (channel,
    operators on in bits 3-6). Pitch: key code 0x28+ch (octave, note of 16 with every
    fourth unused, C# first) and key fraction 0x30+ch (64ths of a semitone); A4 = 440 Hz
    at 3.579545 MHz. Operators at 0x40-0xFF in OPN order (op 1, 3, 2, 4)."""
    CHIP, NCH = "YM2151", 8
    OPREG = {"dt": 0x40, "tl": 0x60, "ar": 0x80, "d1r": 0xA0, "d2r": 0xC0, "rr": 0xE0}
    pmd = amd = 0                                     # the LFO's depths (0x19)

    def fm_fs(self):
        return self.clock / 64

    def lfo_state(self, c):
        """OPM: the LFO's depths (0x19: PMD with bit 7, AMD without), the channel's PMS and
        AMS (0x38+), the operators' AM enable (0xA0+ bit 7)."""
        pms, ams = (self.reg[0x38 + c] >> 4) & 7, self.reg[0x38 + c] & 3
        am = any(self.op(c, slot, "d1r") & 0x80 for slot in range(4))
        return int(bool(self.pmd and pms)), int(bool(self.amd and ams and am))

    def __init__(self, notes, clock, inst):
        self.clock = clock or 3579545
        self.reg = bytearray(256)
        super().__init__(notes, inst, self.clock / 64 / 3)

    def op(self, c, slot, name):
        if name == "ssg":
            return 0
        return self.reg[self.OPREG[name] + 8 * slot + c]

    def alg_fb(self, c):
        return self.reg[0x20 + c] & 0x3F

    def key(self, c):
        kc = self.reg[0x28 + c]
        octv, note = (kc >> 4) & 7, kc & 0x0F
        semi = note - note // 4                  # 0 = C#, ... 11 = C (an octave up)
        return (13 + 12 * octv + semi + (self.reg[0x30 + c] >> 2) / 64
                + 12 * math.log2(self.clock / 3579545))

    def kc(self, c):
        return (self.reg[0x28 + c] >> 2) & 0x1F

    def write(self, t, a, v):
        if 0x80 <= a or 0x28 <= a <= 0x2F:            # envelope rates or key scaling change
            c = a & 7
            self.rates_change(c, t)
        self.reg[a] = v
        if a == 0x19:                                 # the LFO's depths share a register
            if v & 0x80:
                self.pmd = v & 0x7F
            else:
                self.amd = v & 0x7F
        if a == 0x08:
            self.key_onoff(t, v & 7, bool(v & 0x78))
        elif 0x20 <= a <= 0x37 or 0x60 <= a <= 0x7F:
            self.changed(t, a & 7)
        if 0x20 <= a <= 0x27:                         # bit 6 left, bit 7 right
            self.n.fx(self.cid(a & 7)[0], t, "pan", lr_pan(v & 0x40, v & 0x80))


OPL_OP = (0, 1, 2, 8, 9, 10, 16, 17, 18)     # channel -> its modulator's operator offset
OPL_OP_CH = {o + 3 * slot: (c, slot) for c, o in enumerate(OPL_OP) for slot in (0, 1)}
# OPL rhythm sounds (0xBD bits 4..0): name, MIDI key, how long a hit shows (s), the
# operator that sounds it (channel, slot)
OPL_RHYTHM = (("Bass drum", 36, 0.3, (6, 1)), ("Snare", 38, 0.2, (7, 1)),
              ("Tom", 45, 0.3, (8, 0)), ("Top cymbal", 49, 0.6, (8, 1)),
              ("Hi-hat", 42, 0.15, (7, 0)))


class OPL(FM):
    """The OPL family (YM3526, YM3812/OPL2, Y8950, YMF262/OPL3): channels of two operators
    (OPL3: 18 on two ports, and pairs of them joined into four-operator voices).
    - Key on: 0xB0+ch bit 5; pitch: F-number (0xA0+ch, 0xB0+ch bits 0-1) and block
      (bits 2-4), f = fnum * fs / 2^(20-block), fs = clock / 72 (OPL3: / 288).
    - Operators (0x20 multiple/key scaling/sustain, 0x40 level, 0x60 attack/decay, 0x80
      sustain level/release): 4-bit rates; the carrier is the second operator, or both
      in additive mode (0xC0 bit 0). Without the sustain bit a note decays at its release
      rate after the decay (percussive).
    - Rhythm mode (0xBD bit 5): channels 7-9 become five drums (bits 4-0), shown as hits
      on their own rows ("R0"-"R4": bass drum, snare, tom, cymbal, hi-hat)."""
    CHIP, NCH, SLOTS, FS_DIV = "YM3812", 9, 2, 72
    ATTACK_DIV, INSTANT_AR = 10.6, 60
    REG = {"mul": 0x20, "tl": 0x40, "ar": 0x60, "rr": 0x80, "wave": 0xE0}

    # the operators' multiples (register 0x20 bits 0-3)
    MULS = (0.5, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 10, 12, 12, 15, 15)

    def fm_def(self, c):
        af, key = self.alg_fb(c), self.key(c)
        if key is None:
            return None
        if self.NCH == 18:                              # OPL3: 8 waveforms in its own mode
            waves = 7 if self.reg[1][5] & 1 else 3
        else:                                           # OPL2: 4, when enabled; OPL: sine
            waves = 3 if self.CHIP == "YM3812" and self.reg[0][1] & 0x20 else 0
        ops = [(self.MULS[self.op(c, s, "mul") & 15], (self.op(c, s, "tl") & 0x3F) * 8,
                self.op(c, s, "wave") & waves) for s in (0, 1)]
        return "opl", af & 1, (af >> 1) & 7, ops, 440 * 2 ** ((key - 69) / 12), self.fm_fs()

    def fm_fs(self):
        return self.fs

    def lfo_state(self, c):
        """OPL/OPLL: an operator's vibrato and tremolo bits (0x20+ bits 6 and 7)."""
        bits = [self.op(c, s, "mul") for s in (0, 1)]
        return int(any(b & 0x40 for b in bits)), int(any(b & 0x80 for b in bits))

    def _att_by_op(self, att):
        return list(att)                                # slot 0: modulator, 1: carrier

    def __init__(self, notes: Notes, clock: int, inst: int):
        self.clock = clock or 3579545
        self.fs = self.clock / self.FS_DIV
        self.reg = [bytearray(256), bytearray(256)]
        super().__init__(notes, inst, 0.0)
        self.shots = Shots(notes)

    def _speed(self, rate):
        """At effective rate 4 (rate 1) a decay over the 96 dB takes about 43.5 s (measured
        on libvgm's Nuked OPL3; the datasheets say 39.3); each rate step halves it, the
        two key scaling bits in between add quarters."""
        if rate <= 0:
            return 0.0
        return 1023 / 43.5 * 2.0 ** ((rate >> 2) - 1) * (4 + (rate & 3)) / 4 * self.fs / 49716

    def _chreg(self, c, base):
        port, cc = divmod(c, 9)
        return self.reg[port][base + cc]

    def op(self, c, slot, name):
        port, cc = divmod(c, 9)
        return self.reg[port][self.REG[name] + OPL_OP[cc] + 3 * slot]

    def alg_fb(self, c):
        return self._chreg(c, 0xC0)

    def _fnum(self, c):
        b0 = self._chreg(c, 0xB0)
        return self._chreg(c, 0xA0) | (b0 & 3) << 8, (b0 >> 2) & 7

    def key(self, c):
        fnum, block = self._fnum(c)
        return key_of(fnum * self.fs / (1 << (20 - block))) if fnum else None

    def kc(self, c):
        fnum, block = self._fnum(c)
        return (block << 1) | ((fnum >> 9) & 1)

    def _rates(self, c, slot):
        m, ad, sr = self.op(c, slot, "mul"), self.op(c, slot, "ar"), self.op(c, slot, "rr")
        rof = self.kc(c) if m & 0x10 else self.kc(c) >> 2
        eff = lambda v: min(63, 4 * v + rof) if v else 0           # noqa: E731
        rr, sl = eff(sr & 0x0F), sr >> 4
        return (eff(ad >> 4), eff(ad & 0x0F), 0 if m & 0x20 else rr, rr,
                1023.0 if sl == 15 else sl * 32.0)

    # --- four-operator voices (OPL3) ---
    def partner(self, c):
        """The channel joined to c in a four-operator voice, if c leads one."""
        if not (self.reg[1][0x05] & 1):
            return None
        for bit, (a, b) in enumerate(((0, 3), (1, 4), (2, 5), (9, 12), (10, 13), (11, 14))):
            if self.reg[1][0x04] >> bit & 1:
                if c == a:
                    return b
        return None

    def is_partner(self, c):
        return c in (3, 4, 5, 12, 13, 14) and self.partner(c - 3) == c

    def _eg_run(self, c, dt):
        super()._eg_run(c, dt)
        p = self.partner(c)
        if p is not None:
            super()._eg_run(p, dt)

    def carrier_att(self, c):
        tl = lambda ch, slot: self.eg[ch][slot][1] + (self.op(ch, slot, "tl") & 0x3F) * 8  # noqa: E731
        p = self.partner(c)
        if p is None:
            return [tl(c, 1)] + ([tl(c, 0)] if self.alg_fb(c) & 1 else [])
        mode = (self.alg_fb(c) & 1, self.alg_fb(p) & 1)
        return {(0, 0): [tl(p, 1)], (1, 0): [tl(c, 0), tl(p, 1)], (0, 1): [tl(c, 1), tl(p, 1)],
                (1, 1): [tl(c, 0), tl(p, 0), tl(p, 1)]}[mode]

    def key_onoff(self, t, c, now):
        p = self.partner(c)
        if p is not None and now != self.on[c]:
            self._advance(c, t)
            for op in self.eg[p]:
                if now:
                    op[0] = "a"
                elif op[0] != "off":
                    op[0] = "r"
        super().key_onoff(t, c, now)

    def _patch(self, c):
        sig = []
        for ch in (c,) if self.partner(c) is None else (c, self.partner(c)):
            sig.append(self.alg_fb(ch) & 0x0F)
            for slot in (0, 1):
                sig += [self.op(ch, slot, n) for n in ("mul", "ar", "rr", "wave")]
            sig.append(self.op(ch, 0, "tl") & 0x3F)        # the modulator's level shapes it
        sig = bytes(sig)
        if sig not in self.patches:
            self.patches[sig] = f"FM patch {len(self.patches) + 1}"
        return self.patches[sig]

    def quiet(self, c):
        return (c in (6, 7, 8) and self.reg[0][0xBD] & 0x20) or self.is_partner(c)

    def cid(self, c):
        suffix = f" ({self.inst + 1})" if self.inst else ""
        return f"{self.CHIP}.{self.inst}.{c}", f"FM {c + 1}{suffix}"

    def write(self, t, port, a, v):
        if port and self.NCH < 18:
            return
        c = None
        if 0x20 <= a <= 0x95 or 0xE0 <= a <= 0xF5:        # an operator
            hit = OPL_OP_CH.get(a & 0x1F) if (a & 0x1F) < 0x16 else None
            if hit:
                c = hit[0] + 9 * port
        elif 0xA0 <= a <= 0xC8 and (a & 0x0F) < 9:
            c = (a & 0x0F) + 9 * port
        lead = c - 3 if c is not None and self.is_partner(c) else c
        if c is not None and (a < 0x40 or 0x60 <= a <= 0x95 or 0xA0 <= a <= 0xB8):
            self.rates_change(lead, t)
            self.rates[c] = None
        self.reg[port][a] = v
        if port == 0 and a == 0xBD:
            self._rhythm(t, v)
        elif c is not None and 0xB0 <= a <= 0xB8 and not self.is_partner(c):
            self.key_onoff(t, c, bool(v & 0x20))
            self.changed(t, c)
        elif c is not None and (0x40 <= a <= 0x55 or 0xA0 <= a <= 0xC8):
            self.changed(t, lead)
        if c is not None and 0xC0 <= a <= 0xC8 and self.NCH == 18 and not self.is_partner(c):
            # OPL3 (in its own mode): bit 4 the left output (A), bit 5 the right (B)
            self.n.fx(self.cid(c)[0], t, "pan", lr_pan(v & 0x10, v & 0x20) if self.reg[1][5] & 1 else 0)

    def _rhythm(self, t, v):
        if not v & 0x20:
            return
        was = getattr(self, "_rh", 0)
        self._rh = v & 0x1F
        suffix = f" ({self.inst + 1})" if self.inst else ""
        for k, (name, key, length, (ch, slot)) in enumerate(OPL_RHYTHM):
            bit = 1 << (4 - k)
            if v & bit and not was & bit:
                att = (self.op(ch, slot, "tl") & 0x3F) * 0.75
                self.shots.hit(f"{self.CHIP}.{self.inst}.R{k}", f"Rhythm{suffix}", t, key,
                               fm_level(att), name, length)

    def tick(self, t):
        super().tick(t)
        self.shots.tick(t)

    def finish(self, t):
        super().finish(t)
        for cid in list(self.shots.open):
            self.shots.stop(cid, t)


class YM3526(OPL):
    CHIP = "YM3526"


class YMF262(OPL):
    CHIP, NCH, FS_DIV = "YMF262", 18, 288

    def __init__(self, notes, clock, inst):
        super().__init__(notes, clock or 14318180, inst)


class Y8950(OPL):
    """The MSX-AUDIO: an OPL with a delta-T ADPCM channel (registers 0x07-0x12)."""
    CHIP = "Y8950"

    def __init__(self, notes, clock, inst):
        super().__init__(notes, clock, inst)
        suffix = f" ({inst + 1})" if inst else ""
        self.adpcm = ADPCM(self.shots, f"{self.CHIP}.{inst}.14", "ADPCM" + suffix,
                           self.clock / 72, 0x07, 5)

    def write(self, t, port, a, v):
        if port == 0 and 0x07 <= a <= 0x12:
            self.adpcm.write(t, a, v)
        else:
            super().write(t, port, a, v)


# the YM2413's instruments 1-15 (and its rhythm sounds), as its ROM has them; register
# layout as the custom instrument's (0x00-0x07). Values: Mitsutaka Okazaki's emu2413.
OPLL_TONES = bytes.fromhex(
    "0000000000000000" "71611e17d0780017" "13411a0dd8f72313" "130199 00f2d42123".replace(" ", "")
    + "11610e078d647027" "32211e06e1760128" "31221605e0710018" "21611d0782811107"
    + "33212d13b0700007" "61611b0664651017" "41610b1885f08107" "33018311eaef1004"
    + "17c12407f8f82212" "61500c05d2f54042" "01015503e4900302" "41418903f1e4c013")
OPLL_NAMES = ("", "Violin", "Guitar", "Piano", "Flute", "Clarinet", "Oboe", "Trumpet",
              "Organ", "Horn", "Synthesizer", "Harpsichord", "Vibraphone", "Synth bass",
              "Acoustic bass", "Electric guitar")


class YM2413(OPL):
    """OPLL (MSX-MUSIC, Master System FM, arcade): nine two-operator channels, each
    playing one of 15 instruments in ROM or the one custom instrument (0x00-0x07).
    - 0x10+ch F-number low, 0x20+ch: bit 4 key on, bit 5 sustain, block (bits 1-3), F-number
      bit 8; f = fnum * fs / 2^(19-block), fs = clock / 72. 0x30+ch: instrument (high
      bits), volume (low bits, 3 dB steps).
    - After a key off the release rate is 5 with sustain on, else the instrument's.
    - Rhythm (0x0E bit 5, keys in bits 4-0): channels 7-9 become five drums, shown as
      hits (channels 9-13: bass drum, snare, tom, cymbal, hi-hat), volumes 0x36-0x38."""
    CHIP, NCH, FS_DIV = "YM2413", 9, 72

    def fm_def(self, c):
        """OPLL: FM only; the DM/DC bits make an operator's wave a half sine."""
        key = self.key(c)
        if key is None:
            return None
        b = self.tone(c)
        ops = [(self.MULS[self.op(c, s, "mul") & 15], self.op(c, s, "tl") * 8,
                1 if b[3] & (0x08 << s) else 0) for s in (0, 1)]
        return "opll", 0, b[3] & 7, ops, 440 * 2 ** ((key - 69) / 12), self.fm_fs()

    def __init__(self, notes, clock, inst):
        super().__init__(notes, (clock or 3579545) & 0x7FFFFFFF, inst)
        self.r = bytearray(64)

    def tone(self, c):
        i = self.r[0x30 + c] >> 4
        return bytes(self.r[0:8]) if i == 0 else OPLL_TONES[8 * i:8 * i + 8]

    def op(self, c, slot, name):
        b = self.tone(c)
        return {"mul": b[slot], "ar": b[4 + slot], "rr": b[6 + slot],
                "tl": b[2] & 0x3F if slot == 0 else (self.r[0x30 + c] & 0x0F) * 4}[name]

    def alg_fb(self, c):
        return 0                                     # the carrier alone sounds

    def _fnum(self, c):
        return self.r[0x10 + c] | (self.r[0x20 + c] & 1) << 8, (self.r[0x20 + c] >> 1) & 7

    def key(self, c):
        fnum, block = self._fnum(c)
        return key_of(fnum * self.fs / (1 << (19 - block))) if fnum else None

    def kc(self, c):
        fnum, block = self._fnum(c)
        return (block << 1) | ((fnum >> 8) & 1)

    def _rates(self, c, slot):
        ar, d1r, d2r, rr, sl = super()._rates(c, slot)
        if self.r[0x20 + c] & 0x20 and not self.on[c]:     # sustain on: release at rate 5
            rof = self.kc(c) if self.op(c, slot, "mul") & 0x10 else self.kc(c) >> 2
            rr = min(63, 20 + rof)
        return ar, d1r, d2r, rr, sl

    def partner(self, c):
        return None

    def is_partner(self, c):
        return False

    def quiet(self, c):
        return c in (6, 7, 8) and self.r[0x0E] & 0x20

    def _patch(self, c):
        i = self.r[0x30 + c] >> 4
        if i:
            return OPLL_NAMES[i]
        sig = bytes(self.r[0:8])
        if sig not in self.patches:
            self.patches[sig] = f"Custom patch {len(self.patches) + 1}"
        return self.patches[sig]

    def write(self, t, a, v):
        c = a & 0x0F
        if a <= 0x07:                               # the custom instrument
            for ch in range(9):
                if self.r[0x30 + ch] >> 4 == 0:
                    self.rates_change(ch, t)
        elif 0x10 <= a <= 0x38 and c < 9:
            self.rates_change(c, t)
        self.r[a & 0x3F] = v
        if a == 0x0E:
            self._rhythm(t, v)
        elif 0x20 <= a <= 0x28 and c < 9:
            self.key_onoff(t, c, bool(v & 0x10))
            self.rates[c] = None                    # sustain may have changed the release
            self.changed(t, c)
        elif (0x10 <= a <= 0x18 or 0x30 <= a <= 0x38) and c < 9:
            if 0x30 <= a and self.on[c]:
                self.patch[c] = self._patch(c)
            self.changed(t, c)

    def _rhythm(self, t, v):
        if not v & 0x20:
            return
        was = getattr(self, "_rh", 0)
        self._rh = v & 0x1F
        suffix = f" ({self.inst + 1})" if self.inst else ""
        vols = (self.r[0x36] & 15, self.r[0x37] & 15, self.r[0x38] >> 4, self.r[0x38] & 15,
                self.r[0x37] >> 4)
        for k, (name, key, length, _) in enumerate(OPL_RHYTHM):
            bit = 1 << (4 - k)
            if v & bit and not was & bit:
                self.shots.hit(f"{self.CHIP}.{self.inst}.{9 + k}", f"Rhythm{suffix}", t, key,
                               fm_level(vols[k] * 3.0), name, length)


class Timed:
    """Hardware clocks at a fixed rate (Hz), stepped up to each command's time."""

    def __init__(self, rate: float):
        self.rate, self.next = rate, 1.0 / rate

    def due(self, t: float):
        """The times of the clocks up to t."""
        while self.next <= t:
            yield self.next
            self.next += 1.0 / self.rate


class GBDMG:
    """The Game Boy's sound (VGM command 0xB3, register = $FF10 + n): two squares (the
    first with a sweep), a wave channel and noise. Frequency x (11 bits): squares f =
    131072 / (2048 - x), wave 65536 / (2048 - x). A trigger (NRx4 bit 7) starts a note;
    the frame sequencer (512 Hz) runs the length counters (256 Hz), the sweep (128 Hz)
    and the volume envelopes (64 Hz). Instruments: the squares' duty, the wave channel's
    waveform (wave RAM, numbered), the noise's width."""
    CHIP = "GB_DMG"
    NAMES = ("Square 1", "Square 2", "Wave", "Noise")
    DUTY = ("12.5%", "25%", "50%", "75%")

    def __init__(self, notes: Notes, clock: int, inst: int):
        self.n, self.inst = notes, inst
        self.r = bytearray(0x30)
        self.on = [False] * 4
        self.vol = [0] * 4
        self.env = [0] * 4                  # envelope timer
        self.length = [0] * 4
        self.freq = [0] * 3
        self.sw_timer, self.sw_on = 0, False
        self.waves: dict = {}
        self.clock = Timed(512)
        self.step = 0
        self.last = [None] * 4

    def _reg(self, c, k):                   # NRc0..NRc4 -> register index
        return 5 * c + k

    def write(self, t, a, v):
        if a >= 0x30:
            return
        self.r[a] = v
        if a == 0x16 and not v & 0x80:       # power off
            self.on = [False] * 4
        if a == 0x15:                        # NR51: bits 0-3 right, 4-7 left, per channel
            for c in range(4):
                self.n.fx(f"{self.CHIP}.{self.inst}.{c}", t, "pan", lr_pan(v >> (c + 4) & 1, v >> c & 1))
        c, k = divmod(a, 5)
        if c < 4 and a < 0x14:
            if k == 1:
                self.length[c] = (256 if c == 2 else 64) - (v if c == 2 else v & 0x3F)
            elif k == 2 and c != 2 and not v & 0xF8:
                self.on[c] = False           # the DAC off
            elif c == 2 and k == 0 and not v & 0x80:
                self.on[c] = False
            if c < 3 and k in (3, 4):
                self.freq[c] = self.r[self._reg(c, 3)] | (self.r[self._reg(c, 4)] & 7) << 8
            if k == 4 and v & 0x80:
                self._trigger(c)
        self.update(t)

    def _trigger(self, c):
        dac = self.r[0x0A] & 0x80 if c == 2 else self.r[self._reg(c, 2)] & 0xF8
        self.on[c] = bool(dac)
        if not self.length[c]:
            self.length[c] = 256 if c == 2 else 64
        if c != 2:
            self.vol[c] = self.r[self._reg(c, 2)] >> 4
            self.env[c] = self.r[self._reg(c, 2)] & 7
        if c == 0:
            p = (self.r[0] >> 4) & 7
            self.sw_timer, self.sw_on = p or 8, bool(p or self.r[0] & 7)
            if self.r[0] & 7 and self._sweep_target() > 2047:
                self.on[0] = False

    def _sweep_target(self):
        f = self.freq[0]
        d = f >> (self.r[0] & 7)
        return f - d if self.r[0] & 8 else f + d

    def tick(self, t):
        for tt in self.clock.due(t):
            self.step = (self.step + 1) & 7
            if self.step % 2 == 0:                       # length: 256 Hz
                for c in range(4):
                    if self.r[self._reg(c, 4)] & 0x40 and self.length[c]:
                        self.length[c] -= 1
                        if not self.length[c]:
                            self.on[c] = False
            if self.step in (2, 6) and self.sw_on:       # sweep: 128 Hz
                self.sw_timer -= 1
                if self.sw_timer <= 0:
                    p = (self.r[0] >> 4) & 7
                    self.sw_timer = p or 8
                    if p:
                        new = self._sweep_target()
                        if new > 2047:
                            self.on[0] = False
                        elif self.r[0] & 7:
                            self.freq[0] = new
                            if self._sweep_target() > 2047:
                                self.on[0] = False
            if self.step == 7:                           # envelopes: 64 Hz
                for c in (0, 1, 3):
                    nrx2 = self.r[self._reg(c, 2)]
                    period = nrx2 & 7
                    if period:
                        self.env[c] -= 1
                        if self.env[c] <= 0:
                            self.env[c] = period
                            if nrx2 & 8 and self.vol[c] < 15:
                                self.vol[c] += 1
                            elif not nrx2 & 8 and self.vol[c] > 0:
                                self.vol[c] -= 1
            self.update(tt)

    def update(self, t):
        for c in range(4):
            s = (None, 0, "")
            if self.on[c] and self.r[0x16] & 0x80:
                if c < 2:
                    x = self.freq[c]
                    if self.vol[c] and x < 2047:
                        s = (key_of(131072 / (2048 - x)), round(self.vol[c] * 127 / 15),
                             "Square " + self.DUTY[self.r[self._reg(c, 1)] >> 6])
                elif c == 2:
                    level = (0, 1.0, 0.5, 0.25)[(self.r[0x0C] >> 5) & 3]
                    x = self.freq[2]
                    if level and x < 2047:
                        w = self.waves.setdefault(bytes(self.r[0x20:0x30]), len(self.waves) + 1)
                        s = (key_of(65536 / (2048 - x)), round(127 * level), f"Wave {w}")
                        self.n.shape(f"Wave {w}", lambda: table_shape(
                            [n for b in self.r[0x20:0x30] for n in (b >> 4, b & 15)]))
                else:
                    nr43 = self.r[0x12]
                    div = (nr43 & 7) or 0.5
                    f = 524288 / div / 2 ** ((nr43 >> 4) + 1)
                    if self.vol[c]:
                        # a row per noise rate, low to high
                        key = 30 + (math.log2(max(f, 2.0)) - 1) * 80 / 19
                        s = (round(key, 1), round(self.vol[c] * 127 / 15), "Noise (short)" if nr43 & 8 else "Noise")
            if s != self.last[c]:
                self.last[c] = s
                suffix = f" ({self.inst + 1})" if self.inst else ""
                self.n.set(f"{self.CHIP}.{self.inst}.{c}", self.NAMES[c] + suffix, t, *s)

    def finish(self, t):
        self.tick(t)


class HuC6280:
    """The PC Engine's sound (VGM 0xB9): six wavetable channels (32 steps of 5 bits).
    Register 0 selects the channel; per channel: 2/3 frequency (12 bits), f = clock / (32 *
    freq); 4 on (bit 7), DDA (bit 6, direct sample output: not shown), volume (bits 0-4,
    1.5 dB steps); 5 balance (left/right nibbles, 3 dB steps); 6 waveform data; 7 noise
    (channels 5-6: bit 7 on, bits 0-4 rate). Register 1: the main balance. Instruments:
    the waveforms, numbered."""
    CHIP = "HuC6280"

    def __init__(self, notes: Notes, clock: int, inst: int):
        self.n, self.inst, self.clock = notes, inst, clock or 3579545
        self.sel = 0
        self.ch = [dict(freq=0, ctrl=0, bal=0xFF, noise=0, wave=bytearray(32), wi=0) for _ in range(6)]
        self.main = 0xFF
        self.waves: dict = {}
        self.last = [None] * 6

    def write(self, t, a, v):
        if a == 0:
            self.sel = v & 7
            return
        if a == 1:
            self.main = v
            for c in range(6):
                self.update(t, c)
            return
        if self.sel > 5:
            return
        ch = self.ch[self.sel]
        if a == 2:
            ch["freq"] = (ch["freq"] & 0xF00) | v
        elif a == 3:
            ch["freq"] = (ch["freq"] & 0xFF) | (v & 15) << 8
        elif a == 4:
            if ch["ctrl"] & 0x40 and not v & 0x80:
                ch["wi"] = 0                       # (the write index resets)
            ch["ctrl"] = v
        elif a == 5:
            ch["bal"] = v
            self.n.fx(f"{self.CHIP}.{self.inst}.{self.sel}", t, "pan", vol_pan(v >> 4, v & 15))
        elif a == 6:
            if not ch["ctrl"] & 0x40:
                ch["wave"][ch["wi"]] = v & 31
                ch["wi"] = (ch["wi"] + 1) & 31
        elif a == 7:
            ch["noise"] = v
        self.update(t, self.sel)

    def update(self, t, c):
        ch = self.ch[c]
        s = (None, 0, "")
        ctrl = ch["ctrl"]
        if ctrl & 0x80 and not ctrl & 0x40 and ctrl & 31:
            side = lambda x: max(x >> 4, x & 15)            # noqa: E731
            att = (31 - (ctrl & 31)) * 1.5 + (15 - side(ch["bal"])) * 3 + (15 - side(self.main)) * 3
            vel = fm_level(att)
            if c >= 4 and ch["noise"] & 0x80:
                nf = ch["noise"] & 31
                s = (36 + nf * 2, max(1, vel), "Noise") if vel else s
            elif ch["freq"] and vel:
                w = self.waves.setdefault(bytes(ch["wave"]), len(self.waves) + 1)
                s = (key_of(self.clock / (32 * ch["freq"])), vel, f"Wave {w}")
                self.n.shape(f"Wave {w}", lambda: table_shape(ch["wave"]))
        if s != self.last[c]:
            self.last[c] = s
            suffix = f" ({self.inst + 1})" if self.inst else ""
            self.n.set(f"{self.CHIP}.{self.inst}.{c}", f"Channel {c + 1}{suffix}", t, *s)


class SCC:
    """Konami's SCC (K051649; SCC+ K052539: bit 31 of the clock), MSX: five wavetable
    channels of 32 signed steps (the SCC's 4th and 5th share one). VGM 0xD2 pp aa dd:
    port 0 waveform, 1 frequency (channel aa/2, low byte / high 4 bits), f = clock / (16 *
    (freq + 1)) (the VGM's clock is half the MSX's 3.58 MHz), silent at 8 and below; 2 volume (4 bits); 3 keys on (bits 0-4); 4 the
    SCC+'s 5th waveform. Instruments: the waveforms, numbered."""
    CHIP = "K051649"
    FLAG31 = True

    def __init__(self, notes: Notes, clock: int, inst: int):
        self.n, self.inst = notes, inst
        self.plus = bool(clock & 0x80000000)
        self.clock = (clock & 0x7FFFFFFF) or 1789772
        self.wave = [bytearray(32) for _ in range(5)]
        self.freq, self.vol, self.keys = [0] * 5, [0] * 5, 0
        self.waves: dict = {}
        self.last = [None] * 5

    def write(self, t, port, a, v):
        if port == 0 and a < 0x80:
            c = a >> 5
            self.wave[c][a & 31] = v
            if c == 3 and not self.plus:
                self.wave[4][a & 31] = v
        elif port == 4 and a < 0x20:
            self.wave[4][a] = v
        elif port == 1 and a < 10:
            c = a >> 1
            self.freq[c] = (self.freq[c] & 0xF00) | v if not a & 1 else (self.freq[c] & 0xFF) | (v & 15) << 8
        elif port == 2 and a < 5:
            self.vol[a] = v & 15
        elif port == 3:
            self.keys = v & 31
        else:
            return
        for c in range(5):
            self.update(t, c)

    def update(self, t, c):
        s = (None, 0, "")
        if self.keys >> c & 1 and self.vol[c] and self.freq[c] > 8:
            w = self.waves.setdefault(bytes(self.wave[c]), len(self.waves) + 1)
            s = (key_of(self.clock / (16 * (self.freq[c] + 1))), round(self.vol[c] * 127 / 15), f"Wave {w}")
            self.n.shape(f"Wave {w}", lambda: table_shape([b - 256 if b & 0x80 else b for b in self.wave[c]]))
        if s != self.last[c]:
            self.last[c] = s
            suffix = f" ({self.inst + 1})" if self.inst else ""
            self.n.set(f"{self.CHIP}.{self.inst}.{c}", f"Channel {c + 1}{suffix}", t, *s)


class NESAPU:
    """The NES APU in a VGM (0xB4 aa dd: $4000 + aa for 00-1F, the FDS's $4080 + aa - 20
    for 20-3E, $4023 for 3F, its wave RAM $4040 + aa - 40 for 40-7F), decoded as the NSF
    view does (engines/neslog.py); the frame counter's clocks run at 240 Hz (PAL 200)."""
    CHIP = "NES_APU"
    FLAG31 = True

    def __init__(self, notes: Notes, clock: int, inst: int):
        from .neslog import APU, FDS
        cpu = (clock & 0x7FFFFFFF) or 1789773
        self.n, self.inst = notes, inst
        self.shots = Shots(notes)
        self.apu = APU(notes, cpu, self.shots, chip=self.CHIP)
        for c in self.apu.ch:                   # (a VGM logs $4015 as written)
            c.enabled = False
        self.fds = FDS(notes, cpu, f"{self.CHIP}.0.5") if clock & 0x80000000 else None
        self.clock = Timed(200 if cpu < 1700000 else 240)

    def write(self, t, a, v):
        if a < 0x20:
            self.apu.write(t, 0x4000 + a, v)
        elif self.fds is not None:
            addr = 0x4023 if a == 0x3F else 0x4080 + a - 0x20 if a < 0x3F else 0x4040 + a - 0x40
            self.fds.write(t, addr, v)

    def tick(self, t):
        for tt in self.clock.due(t):
            self.apu.frame(tt, 1)
            if self.fds is not None:
                self.fds.frame(tt, 1.0 / self.clock.rate)
        self.shots.tick(t)

    def finish(self, t):
        self.tick(t)
        for cid in list(self.shots.open):
            self.shots.stop(cid, t)


class OPL4FM(YMF262):
    """The YMF278B's (OPL4's) FM part: an OPL3, linked in libvgm (so muted by the second
    mask: ids "S<n>", its rhythm sounds "S18"-"S22"). FM runs at clock / 684."""
    CHIP = "YMF278B"

    def __init__(self, notes, clock, inst):
        super().__init__(notes, round((clock or 33868800) * 288 / 684), inst)

    def cid(self, c):
        suffix = f" ({self.inst + 1})" if self.inst else ""
        return f"{self.CHIP}.{self.inst}.S{c}", f"FM {c + 1}{suffix}"

    def _rhythm(self, t, v):
        if not v & 0x20:
            return
        was = getattr(self, "_rh", 0)
        self._rh = v & 0x1F
        suffix = f" ({self.inst + 1})" if self.inst else ""
        for k, (name, key, length, (ch, slot)) in enumerate(OPL_RHYTHM):
            bit = 1 << (4 - k)
            if v & bit and not was & bit:
                att = (self.op(ch, slot, "tl") & 0x3F) * 0.75
                self.shots.hit(f"{self.CHIP}.{self.inst}.S{18 + k}", f"Rhythm{suffix}", t, key,
                               fm_level(att), name, length)

    def write(self, t, port, a, v):
        if port < 2:                            # port 2 is the wavetable (not read yet)
            super().write(t, port, a, v)


def opl4_samples(mem, bits: int, start: int, length: int, loop: int, limit: int = 6000) -> list:
    """An OPL4 sample as numbers: 8-bit, 12-bit (two in three bytes) or 16-bit (big-endian),
    from memory address `start`, `length` samples, looping from `loop` (enough of the loop
    repeated to fill `limit`)."""
    def one(pos):
        if bits == 0:
            b = mem[(start + pos) & 0x3FFFFF]
            return (b - 256 if b & 0x80 else b) << 8
        if bits == 1:
            a = (start + (pos >> 1) * 3) & 0x3FFFFF
            v = (mem[a + 2] << 8) | ((mem[a + 1] & 0xF0)) if pos & 1 else (mem[a] << 8) | ((mem[a + 1] & 0x0F) << 4)
        else:
            a = (start + pos * 2) & 0x3FFFFF
            v = (mem[a] << 8) | mem[a + 1]
        return v - 65536 if v & 0x8000 else v
    out, pos = [], 0
    if length <= 0:
        return out
    while len(out) < limit:
        out.append(one(pos))
        pos += 1
        if pos >= length:
            if loop >= length:
                break
            pos = loop
    return out


class OPL4Wave(FM):
    """The YMF278B's (OPL4's) wavetable part (VGM port 2): 24 sample voices. Writing a
    voice's wave number (0x08+n, bit 8 in 0x20+n) loads the sample's 12-byte header from
    memory (waves 0-383 from the ROM, the YRW801, from address 0; others from the RAM's table
    at (register 2 bits 2-4) * 512 kB): its format, start, loop and end, and its envelope.
    Pitch: octave (signed, 0x38+n bits 4-7) and F-number (10 bits); the sample plays at
    44100 * 2^(oct - 1) * (1024 + F) / 1024 samples a second (as libvgm's openMSX core). A
    note's key is that rate over the sample's own pitch period (found in its data, see
    pitch_period), or relative (rate 44.1 kHz = C4) when the data has no clear pitch or is
    missing (a ROM sample without the ROM). Level: total level (0x50+n, 0.375 dB steps)
    and the envelope (attack, decay 1 to the decay level, decay 2, release: 4-bit rates
    with a rate correction by octave, as the OPL's). Key on: 0x68+n bit 7 (bit 6: damp).
    Memory comes from the VGM's data blocks (RAM; ROM if the file has it), the voices'
    register uploads (3-6), and the ROM file if one is given."""
    CHIP, NCH, SLOTS = "YMF278B", 24, 1
    ATTACK_DIV, INSTANT_AR = 10.6, 60

    def __init__(self, notes: Notes, inst: int, rom: bytes | None = None):
        super().__init__(notes, inst, 0.0)
        self.mem = bytearray(0x400000)          # 2 MB ROM, then the RAM
        if rom:
            self.mem[:min(len(rom), 0x200000)] = rom[:0x200000]
        self.have_rom = bool(rom)
        self.r = bytearray(256)
        self.wave = [0] * 24
        self.hdr: list = [None] * 24            # (bits, start, loop, length) of each voice's sample
        self.periods: dict = {}
        self.memadr = 0

    def load(self, start: int, data: bytes, rom: bool):
        """A VGM data block: the ROM (0x84) or RAM (0x87) image."""
        base = 0 if rom else 0x200000
        a = base + start
        self.mem[a:a + len(data)] = data[:max(0, 0x400000 - a)]
        if rom and data:
            self.have_rom = True

    def _speed(self, rate):
        """As the OPL's, but at effective rate 4 a decay over the 96 dB takes about 94.9 s
        (measured on libvgm's openMSX core, with and without rate correction)."""
        if rate <= 0:
            return 0.0
        return 1023 / 94.9 * 2.0 ** ((rate >> 2) - 1) * (4 + (rate & 3)) / 4

    def _oct_fn(self, c):
        o = self.r[0x38 + c] >> 4
        return (o - 16 if o & 8 else o), ((self.r[0x38 + c] & 7) << 7) | (self.r[0x20 + c] >> 1)

    def _rates(self, c, slot):
        o, fn = self._oct_fn(c)
        rc = self.r[0xC8 + c] >> 4

        def eff(v):
            if not v:
                return 0
            if v == 15:
                return 63
            res = v * 4 + ((o + rc) * 2 + (1 if fn & 0x200 else 0) if rc != 15 else 0)
            return max(0, min(63, res))
        dl = self.r[0xB0 + c] >> 4
        rr = eff(self.r[0xC8 + c] & 15)
        if self.r[0x68 + c] & 0x40:                     # damp: a fast release
            rr = 56
        return (eff(self.r[0x98 + c] >> 4), eff(self.r[0x98 + c] & 15), eff(self.r[0xB0 + c] & 15),
                rr, 1023.0 if dl == 15 else dl * 32.0)

    def carrier_att(self, c):
        return [self.eg[c][0][1] + (self.r[0x50 + c] >> 1) * 4]

    def alg_fb(self, c):
        return 0

    def kc(self, c):
        return 0

    def _period(self, c):
        h = self.hdr[c]
        if h is None:
            return None
        if h not in self.periods:
            bits, start, loop, length = h
            if self.wave[c] < 384 and not self.have_rom:
                self.periods[h] = None
            else:
                pcm = opl4_samples(self.mem, bits, start, length, loop)
                self.periods[h] = pitch_period(pcm) if len(pcm) >= 256 else None
        return self.periods[h]

    def key(self, c):
        o, fn = self._oct_fn(c)
        if o == -8:
            return None
        rate = 44100 * 2.0 ** (o - 1) * (1024 + fn) / 1024
        p = self._period(c)
        if not p and self.hdr[c] is not None:
            self.n.unpitched(self._patch(c))       # a drum wave: no pitch of its own
        if self.hdr[c] is not None and (self.wave[c] >= 384 or self.have_rom):
            bits, start, loop, length = self.hdr[c]
            self.n.shape(self._patch(c), lambda: wave_shape(opl4_samples(self.mem, bits, start, length, loop), p))
        k = key_of(rate / p) if p else 60 + 12 * math.log2(rate / 44100)
        return max(0.0, min(127.0, k))

    def _patch(self, c):
        w = self.wave[c]
        return f"ROM wave {w}" if w < 384 else f"RAM wave {w - 384}"

    def cid(self, c):
        suffix = f" ({self.inst + 1})" if self.inst else ""
        return f"{self.CHIP}.{self.inst}.{c}", f"Wave {c + 1}{suffix}"

    def _load_header(self, c):
        w = self.wave[c]
        hb = (self.r[2] >> 2) & 7
        base = w * 12 if w < 384 or not hb else hb * 0x80000 + (w - 384) * 12
        b = self.mem[base:base + 12]
        start = ((b[0] & 0x3F) << 16) | (b[1] << 8) | b[2]
        loop, end = (b[3] << 8) | b[4], (b[5] << 8) | b[6]
        self.hdr[c] = (b[0] >> 6, start, loop, (0x10000 - end) & 0xFFFF or 0x10000)
        for i, reg in zip(range(7, 12), (0x80, 0x98, 0xB0, 0xC8, 0xE0)):
            self.r[reg + c] = b[i]                      # the header sets these registers
        self.rates[c] = None

    def write(self, t, a, v):
        if a < 8:
            self.r[a] = v
            if a == 5:
                self.memadr = ((self.r[3] & 0x3F) << 16) | (self.r[4] << 8) | v
            elif a == 6:                                # memory upload
                self.mem[self.memadr & 0x3FFFFF] = v
                self.memadr += 1
            return
        if a >= 0xF8:
            return
        c, g = (a - 8) % 24, (a - 8) // 24
        if g in (1, 2, 4, 6, 7, 8):                     # pitch (rate correction), damp, rates
            self.rates_change(c, t)
        self.r[a] = v
        if g == 0:
            self.wave[c] = (self.wave[c] & 0x100) | v
            self._advance(c, t)
            self._load_header(c)
            if self.on[c]:                              # a new sample on a sounding voice
                self.key_onoff(t, c, False)
                self.key_onoff(t, c, True)
        elif g == 1:
            self.wave[c] = (self.wave[c] & 0xFF) | (v & 1) << 8
            self.changed(t, c)
        elif g == 4:
            self.key_onoff(t, c, bool(v & 0x80))
        elif g in (2, 3):
            self.changed(t, c)


class OPL4:
    """The YMF278B (OPL4, MoonSound): FM part (ports 0-1, OPL4FM) and wavetable (port 2,
    OPL4Wave), as one chip."""
    CHIP = "YMF278B"

    def __init__(self, notes: Notes, clock: int, inst: int, rom: bytes | None = None):
        self.fm = OPL4FM(notes, clock, inst)
        self.wave = OPL4Wave(notes, inst, rom)
        self.inst = inst

    def write(self, t, port, a, v):
        if port < 2:
            self.fm.write(t, port, a, v)
        elif port == 2:
            self.wave.write(t, a, v)

    def tick(self, t):
        self.fm.tick(t)
        self.wave.tick(t)

    def finish(self, t):
        self.fm.finish(t)
        self.wave.finish(t)


class SampleVoices:
    """Voices that play samples, as notes: started (a strike), moved (pitch or level
    while it plays), stopped, or ended by themselves at a time (a sample's end)."""

    def __init__(self, notes: Notes, chip: str, inst: int, n: int, name: str):
        self.n, self.chip, self.inst, self.name = notes, chip, inst, name
        self.end_at: list = [None] * n          # when each playing voice ends by itself
        self.playing = [False] * n

    def _id(self, v):
        suffix = f" ({self.inst + 1})" if self.inst else ""
        return f"{self.chip}.{self.inst}.{v}", f"{self.name} {v + 1}{suffix}"

    def start(self, t, v, key, vel, inst, length=None):
        cid, name = self._id(v)
        if vel <= 0 or key is None:
            self.stop(t, v)
            return
        self.n.set(cid, name, t, max(0.0, min(127.0, key)), max(1, vel), inst, strike=True)
        self.playing[v] = True
        self.end_at[v] = t + length if length else None

    def move(self, t, v, key, vel, inst):
        if not self.playing[v]:
            return
        if vel <= 0 or key is None:
            self.stop(t, v)
            return
        cid, name = self._id(v)
        self.n.set(cid, name, t, max(0.0, min(127.0, key)), max(1, vel), inst, strike=False)

    def stop(self, t, v):
        if self.playing[v]:
            cid, name = self._id(v)
            end = self.end_at[v]
            self.n.set(cid, name, t if end is None else min(t, end), None, 0, "", strike=False)
        self.playing[v], self.end_at[v] = False, None

    def tick(self, t):
        for v, end in enumerate(self.end_at):
            if end is not None and t >= end:
                self.stop(end, v)

    def finish(self, t):
        for v in range(len(self.playing)):
            self.stop(t, v)


def _lin_level(x: float) -> int:
    """A linear amplitude (1 = full) as a level 0-127 (48 dB)."""
    return fm_level(-20 * math.log10(x)) if x > 0 else 0


def pitch_glides(pcm, window: int) -> bool:
    """Whether a sample's pitch slides as it plays (more than 4 % between stretches of
    it): a tom or a kick drum, whose body sounds like a tone but falls. A drum, then,
    not a note. Stretches with no clear pitch (the decay into noise) don't count; each is
    `window` samples (a few periods)."""
    x = list(pcm)
    start = min(len(x) // 10, 1000)
    found = [p for i in range(start, len(x) - window + 1, window // 2)
             if (p := pitch_period(x[i:i + window]))]
    if len(found) < 2:
        return False
    mid = sorted(found)[len(found) // 2]
    # a stretch read an octave off (a strong overtone) is folded back, not a slide
    found = [p / 2 if p > 1.8 * mid else p * 2 if p < 0.55 * mid else p for p in found]
    return max(found) / min(found) > 1.04


class PitchCache:
    """Sample pitch periods, found once per sample (see pitch_period)."""

    def __init__(self):
        self.periods: dict = {}
        self.unpitched: set = set()          # samples with no period found

    def key(self, sid, rate: float, pcm, ref: float) -> float:
        """The key a sample plays at `rate` samples/s: its pitch, or relative (`ref` = C4)."""
        if sid not in self.periods:
            data = pcm()
            p = pitch_period(data) if len(data) >= 256 else None
            self.periods[sid] = None if p and pitch_glides(data, max(512, int(4 * p))) else p
        p = self.periods[sid]
        if not p:
            self.unpitched.add(sid)
        if not rate:
            return 60.0
        return key_of(rate / p) if p else 60 + 12 * math.log2(rate / ref)


class OKIM6295:
    """OKI MSM6295 (arcade): four ADPCM voices playing phrases from a ROM (VGM 0xB8
    register 0: a phrase number (bit 7 set), then the voices to start (bits 4-7) and
    their attenuation (bits 0-3); a byte without bit 7 stops voices (bits 3-6)).
    The phrase table: 8 bytes a phrase (18-bit start and end). All play at one rate,
    clock / 165 (or / 132 with pin 7, bit 31 of the clock), so each phrase gets its own
    row (a drum map); register 0x0F and the NMK112 registers bank the ROM."""
    CHIP = "OKIM6295"
    FLAG31 = True
    ATTEN = (0, 3.2, 6.0, 9.2, 12.0, 14.5, 18.0, 20.5, 24.0)

    def __init__(self, notes: Notes, clock: int, inst: int):
        self.clock = (clock & 0x7FFFFFFF) or 1000000
        self.pin7 = bool(clock & 0x80000000)
        self.v = SampleVoices(notes, self.CHIP, inst, 4, "Voice")
        self.rom = bytearray()
        self.command = -1
        self.bank, self.nmk_mode, self.nmk = 0, 0, [0, 0, 0, 0]
        self.clk_buf = bytearray(4)

    def block(self, typ, start, data):
        if len(self.rom) < start + len(data):
            self.rom.extend(b"\xFF" * (start + len(data) - len(self.rom)))
        self.rom[start:start + len(data)] = data

    def _byte(self, off):
        if not self.nmk_mode:
            a = self.bank | off
        elif off < 0x400 and self.nmk_mode & 0x80:
            a = (off & 0x3FF) | self.nmk[(off >> 8) & 3] << 16
        else:
            a = (off & 0xFFFF) | self.nmk[(off >> 16) & 3] << 16
        return self.rom[a] if a < len(self.rom) else 0

    def write(self, t, a, v):
        if a == 0:
            self._command(t, v)
        elif 0x08 <= a <= 0x0B:
            self.clk_buf[a & 3] = v
            if a == 0x0B:
                self.clock = int.from_bytes(self.clk_buf, "little") or self.clock
        elif a == 0x0C:
            self.pin7 = bool(v)
        elif a == 0x0E:
            self.nmk_mode = v
        elif a == 0x0F:
            self.bank = v << 18
        elif 0x10 <= a <= 0x13:
            self.nmk[a & 3] = v

    def _command(self, t, v):
        self.v.tick(t)
        if self.command >= 0:
            p = self.command * 8
            start = (self._byte(p) << 16 | self._byte(p + 1) << 8 | self._byte(p + 2)) & 0x3FFFF
            stop = (self._byte(p + 3) << 16 | self._byte(p + 4) << 8 | self._byte(p + 5)) & 0x3FFFF
            rate = self.clock / (132 if self.pin7 else 165)
            for k in range(4):
                if v >> (4 + k) & 1 and not self.v.playing[k] and start < stop:
                    att = self.ATTEN[v & 15] if (v & 15) < 9 else None
                    vel = fm_level(att) if att is not None else 0
                    self.v.n.unpitched(f"Phrase {self.command}")       # each phrase a row
                    self.v.start(t, k, 24 + self.command % 96, vel, f"Phrase {self.command}",
                                 2 * (stop - start + 1) / rate)
            self.command = -1
        elif v & 0x80:
            self.command = v & 0x7F
        else:
            for k in range(4):
                if v >> (3 + k) & 1:
                    self.v.stop(t, k)

    def tick(self, t):
        self.v.tick(t)

    def finish(self, t):
        self.v.tick(t)
        self.v.finish(t)


class SegaPCM:
    """Sega PCM (Sega's arcade boards: OutRun, Space Harrier ...): 16 voices of 8-bit
    unsigned samples (VGM 0xC0 aaaa dd into its registers). Per voice v (at 8 * v): +2/+3
    volume left/right (7 bits), +4/+5 loop address, +6 end (high byte), +7 step; at
    0x80 + 8 * v: +4/+5 the address, +6 control (bit 0 stops it, bit 1 no loop, the rest a
    bank, shifted and masked as the header's interface register says). A voice plays at
    clock / 128 * step / 256 samples a second; its key is that over the sample's pitch
    period (the ROM is in the VGM)."""
    CHIP = "SegaPCM"

    def __init__(self, notes: Notes, clock: int, inst: int, shift: int = 0, mask: int = 0):
        self.clock = clock or 4000000
        self.ram = bytearray(0x800)
        for v in range(16):
            self.ram[0x86 + 8 * v] = 1
        self.v = SampleVoices(notes, self.CHIP, inst, 16, "Voice")
        self.rom = bytearray()
        self.shift = shift
        self.mask = (mask or 0x70) & (0x1FFFFF >> shift)
        self.pitch = PitchCache()

    def block(self, typ, start, data):
        if len(self.rom) < start + len(data):
            self.rom.extend(bytes(start + len(data) - len(self.rom)))
        self.rom[start:start + len(data)] = data

    def _state(self, v):
        r = self.ram
        off = (r[0x86 + 8 * v] & self.mask) << self.shift
        start = (r[0x85 + 8 * v] << 8) | r[0x84 + 8 * v]
        end = (r[0x06 + 8 * v] + 1) << 8
        loop = (r[0x05 + 8 * v] << 8) | r[0x04 + 8 * v]
        rate = self.clock / 128 * r[0x07 + 8 * v] / 256
        vel = _lin_level(((r[0x02 + 8 * v] & 0x7F) + (r[0x03 + 8 * v] & 0x7F)) / 2 / 127)

        def pcm():
            a, out = start, []
            while len(out) < 6000 and a < end:
                b = self.rom[(off | a) % len(self.rom)] if self.rom else 0x80
                out.append(b - 0x80)
                a += 1
            return out
        key = self.pitch.key((off, start, end), rate, pcm, self.clock / 128)
        if (off, start, end) in self.pitch.unpitched:
            self.v.n.unpitched(f"Sample {off + start:06X}")
        self.v.n.shape(f"Sample {off + start:06X}", lambda: wave_shape(pcm(), self.pitch.periods.get((off, start, end))))
        return key, vel, f"Sample {off + start:06X}", (None if not r[0x86 + 8 * v] & 2 else
                                                         (end - start) / rate if rate else None)

    def cmd(self, t, op, a):
        addr, v = a[0] | (a[1] & 0x7F) << 8, a[2]
        if addr >= 0x800:
            return
        self.v.tick(t)
        old = self.ram[addr]
        self.ram[addr] = v
        if addr >= 0x100:
            return
        ch, reg = (addr & 0x7F) >> 3, addr & 7
        if addr & 0x80 and reg == 6:
            if old & 1 and not v & 1 or (not v & 1 and not self.v.playing[ch]):
                key, vel, inst, length = self._state(ch)
                self.v.start(t, ch, key, vel, inst, length)
            elif v & 1:
                self.v.stop(t, ch)
        elif not addr & 0x80 and reg in (2, 3, 7) and addr < 0x80:
            key, vel, inst, _ = self._state(ch)
            self.v.move(t, ch, key, vel, inst)
        if not addr & 0x80 and reg in (2, 3):
            self.v.n.fx(self.v._id(ch)[0], t, "pan",
                        vol_pan(self.ram[8 * ch + 2] & 0x7F, self.ram[8 * ch + 3] & 0x7F))

    def tick(self, t):
        self.v.tick(t)

    def finish(self, t):
        self.v.tick(t)
        self.v.finish(t)


class RF5C68:
    """Ricoh RF5C68 / RF5C164 (Mega CD, FM Towns, Sega System 18): eight voices of 8-bit
    sign-magnitude samples in 64 kB of RAM (VGM 0xB0/0xB1 registers, 0xC1/0xC2 memory,
    data blocks 0xC0/0xC1). Register 7: bit 6 set picks the voice (bits 0-2) for registers
    0-6, else the memory bank for writes; bit 7 turns the chip on. Per voice: 0 volume, 1
    pan (nibbles), 2/3 step (11 fraction bits), 4/5 loop start, 6 start (high byte).
    Register 8: the voices on (bit clear). A voice plays at clock / 384 * step / 2048
    samples a second until 0xFF, where it loops."""
    CHIP = "RF5C68"
    OPS = (0xB0, 0xC1)

    def __init__(self, notes: Notes, clock: int, inst: int):
        self.clock = clock or 12500000
        self.mem = bytearray(0x10000)
        self.v = SampleVoices(notes, self.CHIP, inst, 8, "Voice")
        self.regs = [bytearray(7) for _ in range(8)]
        self.sel, self.bank, self.on = 0, 0, False
        self.enabled = 0
        self.pitch = PitchCache()

    def block(self, typ, start, data):
        self.mem[start:start + len(data)] = data[:max(0, 0x10000 - start)]

    def _state(self, ch):
        r = self.regs[ch]
        step = r[2] | r[3] << 8
        rate = self.clock / 384 * step / 2048
        start = r[6] << 8
        pan = max(r[1] >> 4, r[1] & 15) / 15
        vel = _lin_level(r[0] / 255 * pan)

        def pcm():
            a, out = start, []
            while len(out) < 6000:
                b = self.mem[a & 0xFFFF]
                if b == 0xFF:
                    loop = r[4] | r[5] << 8
                    if loop >= a or self.mem[loop] == 0xFF:
                        break
                    a = loop
                    continue
                out.append(b & 0x7F if b & 0x80 else -(b & 0x7F))
                a += 1
            return out
        key = self.pitch.key(start, rate, pcm, self.clock / 384)
        if start in self.pitch.unpitched:
            self.v.n.unpitched(f"Sample {start:04X}")
        self.v.n.shape(f"Sample {start:04X}", lambda: wave_shape(pcm(), self.pitch.periods.get(start)))
        return key, vel, f"Sample {start:04X}"

    def cmd(self, t, op, a):
        if op == self.OPS[1]:                           # memory write
            self.mem[(self.bank * 0x1000) | ((a[0] | a[1] << 8) & 0x0FFF)] = a[2]
            return
        reg, v = a[0], a[1]
        if reg < 7:
            self.regs[self.sel][reg] = v
            if self.v.playing[self.sel] and reg < 4:
                self.v.move(t, self.sel, *self._state(self.sel))
            if reg == 1:                                # pan: low nibble left, high right
                self.v.n.fx(self.v._id(self.sel)[0], t, "pan", vol_pan(v & 15, v >> 4))
        elif reg == 7:
            self.on = bool(v & 0x80)
            if v & 0x40:
                self.sel = v & 7
            else:
                self.bank = v & 15
            if not self.on:
                for ch in range(8):
                    self.v.stop(t, ch)
        elif reg == 8:
            new = ~v & 0xFF
            for ch in range(8):
                if new >> ch & 1 and not self.enabled >> ch & 1 and self.on:
                    self.v.start(t, ch, *self._state(ch))
                elif not new >> ch & 1:
                    self.v.stop(t, ch)
            self.enabled = new

    def finish(self, t):
        self.v.finish(t)


class RF5C164(RF5C68):
    CHIP = "RF5C164"
    OPS = (0xB1, 0xC2)

    def __init__(self, notes, clock, inst):
        super().__init__(notes, clock, inst)


class QSound:
    """Capcom QSound (CPS-2): 16 voices of 8-bit samples (VGM 0xC4 mmll rr: a 16-bit
    value to register rr). Per voice v (at 8 * v): +0 the next voice's bank, +1 the
    address (writing it starts a sample), +2 rate (4.12 fixed point), +4 loop length,
    +5 end address, +6 volume (0 is off). It plays at clock / 2496 * rate / 4096 samples
    a second; its key is that over the sample's pitch period (the ROM is in the VGM)."""
    CHIP = "QSound"

    def __init__(self, notes: Notes, clock: int, inst: int):
        # older VGMs give 4 MHz: libvgm runs them at 60 MHz (x15), with its fix-ups for
        # how they key notes on (see cmd)
        self.old = 0 < clock < 5000000
        self.clock = clock * 15 if self.old else (clock or 60000000)
        self.fs = self.clock / 2496
        self.addr = [0] * 16                   # old VGMs: the start address written last
        self.keyed = [False] * 16
        self.r = [0] * 256
        self.bank = [0x8000] * 16
        self.v = SampleVoices(notes, self.CHIP, inst, 16, "Voice")
        self.rom = bytearray()
        self.start = [0] * 16
        self.pitch = PitchCache()

    def block(self, typ, start, data):
        if len(self.rom) < start + len(data):
            self.rom.extend(bytes(start + len(data) - len(self.rom)))
        self.rom[start:start + len(data)] = data

    def _state(self, v):
        rate = self.fs * self.r[8 * v + 2] / 4096
        vol = self.r[8 * v + 6]
        vel = _lin_level(min(1.0, vol / 0x2000)) if vol < 0x8000 else 0
        bank = (self.bank[v] & 0x7FFF) << 16
        start, end = self.start[v], self.r[8 * v + 5]
        loop = self.r[8 * v + 4]

        def pcm():
            out, a = [], start
            while len(out) < 6000 and self.rom:
                if a >= end:
                    if not loop:
                        break
                    a -= loop
                b = self.rom[(bank | (a & 0xFFFF)) % len(self.rom)]
                out.append(b - 256 if b & 0x80 else b)
                a += 1
            return out
        key = self.pitch.key((bank, start, end), rate, pcm, self.fs)
        if (bank, start, end) in self.pitch.unpitched:
            self.v.n.unpitched(f"Sample {bank | start:06X}")
        self.v.n.shape(f"Sample {bank | start:06X}",
                       lambda: wave_shape(pcm(), self.pitch.periods.get((bank, start, end))))
        length = None if loop else ((end - start) / rate if rate and end > start else None)
        return key, vel, f"Sample {bank | start:06X}", length

    def cmd(self, t, op, a):
        value, reg = a[0] << 8 | a[1], a[2]
        self.v.tick(t)
        if self.old and reg < 0x80:
            # as libvgm plays old VGMs: a start address is held, and written (keying the
            # voice on) when the pitch goes from 0 to something, or the phase is written
            v, k = reg >> 3, reg & 7
            if k == 1:
                self.addr[v] = value
            elif k == 2 and not self.r[reg] and value or k == 3:
                self._write(t, (v << 3) | 1, self.addr[v])
        self._write(t, reg, value)

    def _write(self, t, reg, value):
        self.r[reg] = value
        if 0x80 <= reg <= 0x8F:                 # pan: 0x110 left, 0x120 centre, 0x130 right
            pan = max(0, min(32, (value & 0x3F) - 0x10))
            self.v.n.fx(self.v._id(reg - 0x80)[0], t, "pan", round((pan - 16) / 16, 2))
        if reg >= 0x80:
            return
        v, k = reg >> 3, reg & 7
        if k == 0:
            self.bank[(v + 1) % 16] = value
        elif k == 1:                            # the start address: (re)starts the voice
            self.start[v] = value
            self.keyed[v] = True
            self._update(t, v, restart=True)
        elif k in (2, 6):                       # rate, volume
            self._update(t, v)

    def _update(self, t, v, restart=False):
        """A voice sounds once started, with a volume and a rate (at rate 0 it stands)."""
        on = self.keyed[v] and self.r[8 * v + 6] and self.r[8 * v + 2]
        key, vel, inst, length = self._state(v) if on else (None, 0, "", None)
        if restart or not on:
            self.v.stop(t, v)
        if on and not self.v.playing[v]:
            self.v.start(t, v, key, vel, inst, length)
        elif on:
            self.v.move(t, v, key, vel, inst)

    def tick(self, t):
        self.v.tick(t)

    def finish(self, t):
        self.v.tick(t)
        self.v.finish(t)


# how a chip is named in the studio's channel groups (the ids keep libvgm's names)
CHIP_LABEL = {"SN76496": "SN76489", "AY8910": "AY-3-8910", "NES_APU": "2A03", "GB_DMG": "Game Boy",
              "K051649": "SCC", "YMF278B": "OPL4"}

# chips read here: header clock offset, class, (command -> port) for the first chip and
# for the second (dual chips: bit 30 of the clock)
CHIPS = (
    (0x0C, SN76489, {0x50: 0}, {0x30: 0}),
    (0x2C, YM2612, {0x52: 0, 0x53: 1}, {0xA2: 0, 0xA3: 1}),
    (0x30, YM2151, {0x54: 0}, {0xA4: 0}),
    (0x44, YM2203, {0x55: 0}, {0xA5: 0}),
    (0x48, YM2608, {0x56: 0, 0x57: 1}, {0xA6: 0, 0xA7: 1}),
    (0x4C, YM2610, {0x58: 0, 0x59: 1}, {0xA8: 0, 0xA9: 1}),
    (0x74, "AY8910", {0xA0: 0}, {}),
    (0x10, YM2413, {0x51: 0}, {0xA1: 0}),
    (0x50, OPL, {0x5A: 0}, {0xAA: 0}),
    (0x54, YM3526, {0x5B: 0}, {0xAB: 0}),
    (0x58, Y8950, {0x5C: 0}, {0xAC: 0}),
    (0x5C, YMF262, {0x5E: 0, 0x5F: 1}, {0xAE: 0, 0xAF: 1}),
    # these name the chip by bit 7 of the register (or port): (command, "bit7")
    (0x80, GBDMG, {0xB3: "bit7"}, {}),
    (0x84, NESAPU, {0xB4: "bit7"}, {}),
    (0xA4, HuC6280, {0xB9: "bit7"}, {}),
    (0x9C, SCC, {0xD2: "bit7p"}, {}),
    (0x60, OPL4, {0xD0: "bit7p"}, {}),
    # sample chips: their own commands ("cmd") and data blocks
    (0x98, OKIM6295, {0xB8: "bit7"}, {}),
    (0x38, SegaPCM, {0xC0: "cmd"}, {}),
    (0x40, RF5C68, {0xB0: "cmd", 0xC1: "cmd"}, {}),
    (0x6C, RF5C164, {0xB1: "cmd", 0xC2: "cmd"}, {}),
    (0xB4, QSound, {0xC4: "cmd"}, {}),
)
# VGM data block types -> chip class: ROM images (size, start, data) and RAM writes
# (16-bit start, data)
SAMPLE_ROMS = {0x80: SegaPCM, 0x8B: OKIM6295, 0x8F: QSound}
SAMPLE_RAMS = {0xC0: RF5C68, 0xC1: RF5C164}


# VGM data block types with the delta-T ADPCM's sample memory
ROM_BLOCKS = {0x81: YM2608, 0x83: YM2610, 0x88: Y8950}
OPL4_BLOCKS = {0x84: True, 0x87: False}             # OPL4 ROM image / RAM image


def analyse(path: Path, seconds: float, rom_dirs=()) -> dict | None:
    """Channels and notes for the chips we can read; None if the file has none of them."""
    d = read(path)
    if d[:4] != b"Vgm ":
        return None
    u32 = lambda o: struct.unpack_from("<I", d, o)[0] if o + 4 <= len(d) else 0   # noqa: E731
    ver = u32(0x08)
    head_end = 0x34 + u32(0x34) if ver >= 0x150 and u32(0x34) else 0x40
    notes = Notes()
    route: dict = {}                       # command -> (chip, port)
    chips: list = []
    fm = None                              # the YM2612, for the DAC commands
    for off, cls, first, second in CHIPS:
        clock = u32(off) if off + 4 <= head_end else 0
        if not clock & 0x3FFFFFFF:
            continue
        n = 2 if clock & 0x40000000 else 1
        for i in range(n):
            if cls == "AY8910":
                ay_clock = clock & 0x3FFFFFFF
                if 0x7A <= head_end and d[0x79] & 0x10:        # YM2149 with pin 26 low
                    ay_clock /= 2
                chip = AY(notes, ay_clock, "AY8910", i)
            elif cls is SegaPCM:
                chip = SegaPCM(notes, clock & 0x3FFFFFFF, i, d[0x3C] if 0x3D <= head_end else 0,
                               d[0x3E] if 0x3F <= head_end else 0)
            elif cls is OPL4:
                # the OPL4's sample ROM, if the user has it (vgm2wav plays with it too)
                rom = next((f.read_bytes() for d in rom_dirs for f in [Path(d) / "yrw801.rom"]
                            if f.is_file()), None)
                chip = OPL4(notes, clock & 0x3FFFFFFF, i, rom)
            else:
                # bit 31 is a variant flag (YM3438, YM2610B ...); NES APU (FDS) and SCC (SCC+)
                # take it, the others not
                chip = cls(notes, clock & (0xBFFFFFFF if getattr(cls, "FLAG31", False) else 0x3FFFFFFF), i)
            chip.inst_no = i
            chips.append(chip)
            if cls is YM2612 and i == 0:
                fm = chip
            for op, port in (first if i == 0 else second).items():
                route[op] = (chip, port)
            if cls == "AY8910" and i == 1:
                route[0xA0] = ("ay2", route[0xA0][0], chip)
            for op, port in first.items():
                if port == "cmd" and i == 0:
                    route[op] = ("cmd", chip)
                if port in ("bit7", "bit7p"):
                    prev = route.get(op)
                    pair = prev[1] if prev and prev[0] in ("bit7", "bit7p") else []
                    route[op] = (port, pair + [chip])
    if not chips:
        return None
    ticking = [c for c in chips if hasattr(c, "tick")]
    blocks: list[int] = []                  # sizes of the YM2612 PCM data blocks, in order
    stream_rate: dict = {}                  # DAC stream id -> sample rate
    for t, op, a in commands(d, seconds):
        for c in ticking:
            c.tick(t)
        r = route.get(op)
        if r is not None:
            if r[0] == "ay2":                           # AY8910: bit 7 of the register = chip 2
                (r[2] if a[0] & 0x80 else r[1]).write(t, a[0] & 0x7F, a[1])
            elif r[0] == "cmd":
                r[1].cmd(t, op, a)
            elif r[0] == "bit7":                        # aa dd, bit 7 of aa: chip 2
                c = r[1][1 if a[0] & 0x80 and len(r[1]) > 1 else 0]
                if not (a[0] & 0x80 and len(r[1]) < 2):
                    c.write(t, a[0] & 0x7F, a[1])
            elif r[0] == "bit7p":                       # pp aa dd, bit 7 of pp: chip 2
                c = r[1][1 if a[0] & 0x80 and len(r[1]) > 1 else 0]
                if not (a[0] & 0x80 and len(r[1]) < 2):
                    c.write(t, a[0] & 0x7F, a[1], a[2])
            elif isinstance(r[0], SN76489):
                r[0].write(t, a[0])
            elif isinstance(r[0], (AY, YM2151, YM2413)):
                r[0].write(t, a[0], a[1])
            else:
                r[0].write(t, r[1], a[0], a[1])
        elif op in (0x4F, 0x3F) and isinstance(route.get(0x50 if op == 0x4F else 0x30, (None,))[0], SN76489):
            route[0x50 if op == 0x4F else 0x30][0].stereo(t, a[0])
        elif op == 0x80 and fm:
            fm.dac_sample(t, a[0])
        elif op == 0xE0 and fm:
            fm.dac_seek(t, struct.unpack_from("<I", a)[0])
        elif op == 0x67 and a[0] == 0x00:
            blocks.append(a[1])
        elif op == 0x67 and (a[0] in SAMPLE_ROMS and a[1] >= 8 or a[0] in SAMPLE_RAMS and a[1] >= 2):
            for c in chips:
                if type(c) is (SAMPLE_ROMS.get(a[0]) or SAMPLE_RAMS.get(a[0])) and c.inst_no == int(a[3]):
                    if a[0] in SAMPLE_ROMS:
                        c.block(a[0], struct.unpack_from("<I", d, a[2] + 4)[0], d[a[2] + 8:a[2] + a[1]])
                    else:
                        c.block(a[0], struct.unpack_from("<H", d, a[2])[0], d[a[2] + 2:a[2] + a[1]])
        elif op == 0x67 and a[0] in OPL4_BLOCKS and a[1] >= 8:
            for c in chips:
                if isinstance(c, OPL4) and c.inst == int(a[3]):
                    start = struct.unpack_from("<I", d, a[2] + 4)[0]
                    c.wave.load(start, d[a[2] + 8:a[2] + a[1]], OPL4_BLOCKS[a[0]])
        elif op == 0x67 and a[0] in ROM_BLOCKS and a[1] >= 8:
            cls, second = ROM_BLOCKS[a[0]], a[3]
            for c in chips:
                if type(c) is cls and c.inst == int(second) and hasattr(c, "adpcm"):
                    start = struct.unpack_from("<I", d, a[2] + 4)[0]
                    c.adpcm.load(start, d[a[2] + 8:a[2] + a[1]])
        elif op == 0x92 and fm:
            stream_rate[a[0]] = struct.unpack_from("<I", a, 1)[0]
        elif op == 0x95 and fm:                     # start stream: block id
            sid, blk = a[0], a[1] | a[2] << 8
            rate = stream_rate.get(sid) or 0
            length = blocks[blk] / rate if rate and blk < len(blocks) else None
            fm.dac_stream(t, ("block", blk), length)
        elif op == 0x93 and fm:                     # start stream: offset, length mode
            sid, off, mode, ln = a[0], struct.unpack_from("<I", a, 1)[0], a[5], struct.unpack_from("<I", a, 6)[0]
            rate = stream_rate.get(sid) or 0
            length = (ln / rate if (mode & 3) == 1 and rate else ln / 1000 if (mode & 3) == 2 else None)
            fm.dac_stream(t, ("bank", off), length)
        elif op == 0x94 and fm:
            fm._dac_end(t)
    for c in chips:
        if hasattr(c, "finish"):
            c.finish(seconds)
    chip_order = tuple(dict.fromkeys(c.CHIP if hasattr(c, "CHIP") else getattr(c, "chip", "SN76496")
                                     for c in chips))
    return notes.result(seconds, chip_order)
