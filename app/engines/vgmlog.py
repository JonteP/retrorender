"""What a VGM file plays, per channel, for the studio view.

A VGM is a log of writes to the sound chips with waits between them, so the music can
be read straight from the file: walk the commands (following the loop), keep each chip's
registers, and turn them into notes per channel. One decoder per chip family; this one
knows the SN76489 PSG (Master System, Game Gear, Mega Drive's PSG part).

Channel ids are "<chip>.<instance>.<channel>" (e.g. "SN76496.0.2"); libvgm takes the
same numbering for its mute masks (see LibvgmEngine).
"""
from __future__ import annotations

import gzip
import math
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
        if op == 0x67:                                  # data block: (type, size) for the DAC
            size = u32(pos + 3) & 0x7FFFFFFF
            yield t / VGM_RATE, 0x67, (d[pos + 2] if pos + 2 < len(d) else 0, size)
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
        self.insts: list[dict] = []
        self.inst_ix: dict[str, int] = {}
        self.states: dict[int, list] = {}     # channel -> [(t, key or None, vel, inst, strike)]
        self.explicit: set[int] = set()       # channels whose chip says when notes start

    def inst(self, name: str) -> int:
        if name not in self.inst_ix:
            self.inst_ix[name] = len(self.insts)
            self.insts.append({"name": name, "source": ""})
        return self.inst_ix[name]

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
        segs = []
        for i, (t, key, vel, inst, strike) in enumerate(st):
            end = st[i + 1][0] if i + 1 < len(st) else seconds
            if key is None or end - t <= 0.001:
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

    def result(self, seconds: float) -> dict:
        order = sorted(range(len(self.channels)), key=lambda i: self.channels[i]["id"])
        remap = {old: new for new, old in enumerate(order)}
        notes = []
        for ch, st in self.states.items():
            notes += self._notes(remap[ch], self._segments(st, seconds), ch in self.explicit)
        notes.sort(key=lambda n: (n[1], n[0]))
        return {"channels": [self.channels[i] for i in order], "notes": notes,
                "instruments": self.insts, "seconds": seconds}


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


class YM2612:
    """The Mega Drive's FM chip: six channels of four operators, or five plus the DAC
    (8-bit samples, register 0x2A, on when 0x2B bit 7 is set).
    - A note is the chip's key on (register 0x28: channel, operators on).
    - Pitch: F-number and block (0xA4 latched, then 0xA0): f = fnum * clock / 144 / 2^(21-block).
    - Level: the carriers' envelopes plus their total level (0x40-0x4F), the loudest
      carrier; which operators are carriers depends on the channel's algorithm (0xB0).
      The envelopes (attack, decay, sustain, release, with key scaling) are run as the
      chip runs them, in steps of EG_STEP; a note lasts through its release.
    - Instrument: the channel's patch (algorithm, feedback, the operators' settings and
      the modulators' levels), numbered as they appear.
    - DAC: a note per sample: a seek in the data bank (0xE0) or a DAC stream started
      (0x93/0x95), until the next one, the stream's end, or 25 ms without samples."""

    EG_STEP = 1 / 120                   # how finely the envelopes are followed (s)
    SILENT = 960                        # attenuation (of 1023, 0.094 dB steps) that is silence

    def __init__(self, notes: Notes, clock: int, inst: int):
        self.n, self.clock, self.inst = notes, clock or 7670453, inst
        self.eg_rate = self.clock / 144 / 3            # envelope generator ticks per second
        self.reg = [bytearray(256), bytearray(256)]
        self.on = [False] * 6
        # per channel and operator slot: [phase a/d/s/r/off, attenuation 0-1023]
        self.eg = [[["off", 1023.0] for _ in range(4)] for _ in range(6)]
        self.eg_t = [0.0] * 6
        self.tick_t = 0.0
        self.rates: list = [None] * 6              # per channel: the operators' _rates, cached
        self.sounding = [False] * 6
        self.last_vel = [-1] * 6
        self.patch = [""] * 6
        self.patches: dict = {}
        self.dac_on = False
        self.dac_key = None             # (sample id, start) of the sounding sample
        self.dac_last = -1.0
        self.dac_end_at = None
        self.samples: dict = {}

    def _ch(self, c: int):
        """port, register offset of channel c (0-5)"""
        return (0, c) if c < 3 else (1, c - 3)

    def _key(self, c: int):
        port, o = self._ch(c)
        r = self.reg[port]
        fnum = ((r[0xA4 + o] & 7) << 8) | r[0xA0 + o]
        block = (r[0xA4 + o] >> 3) & 7
        if not fnum:
            return None
        return key_of(fnum * self.clock / 144.0 / (1 << (21 - block)))

    def _kc(self, c: int) -> int:
        """Key code (block and the top F-number bits), for the envelopes' key scaling."""
        port, o = self._ch(c)
        r = self.reg[port]
        fnum = ((r[0xA4 + o] & 7) << 8) | r[0xA0 + o]
        block = (r[0xA4 + o] >> 3) & 7
        b10, b9, b8, b7 = (fnum >> 10) & 1, (fnum >> 9) & 1, (fnum >> 8) & 1, (fnum >> 7) & 1
        n3 = (b10 & (b9 | b8 | b7)) | ((1 - b10) & b9 & b8 & b7)
        return (block << 2) | (b10 << 1) | n3

    def _speed(self, rate: int) -> float:
        """Envelope steps per second at an effective rate 0-63: the chip updates every
        2^(11 - rate/4) ticks by 1-1.75 steps, and by more at the top rates."""
        if rate <= 0:
            return 0.0
        r4, frac = rate >> 2, (4 + (rate & 3)) / 4
        return self.eg_rate * frac * (2.0 ** (r4 - 11))

    def _rates(self, c: int, slot: int):
        """Effective attack, decay, sustain and release rates, and the sustain level."""
        port, o = self._ch(c)
        r = self.reg[port]
        i = 4 * slot + o
        ks = r[0x50 + i] >> 6
        kc = self._kc(c) >> (3 - ks)
        eff = lambda v: min(63, 2 * v + kc) if v else 0          # noqa: E731
        sl = r[0x80 + i] >> 4
        return (eff(r[0x50 + i] & 0x1F), eff(r[0x60 + i] & 0x1F), eff(r[0x70 + i] & 0x1F),
                eff(((r[0x80 + i] & 0x0F) << 1) | 1), 1023.0 if sl == 15 else sl * 32.0)

    def _eg_run(self, c: int, dt: float):
        rates = self.rates[c]
        if rates is None:
            rates = self.rates[c] = [self._rates(c, slot) for slot in range(4)]
        for slot in range(4):
            op = self.eg[c][slot]
            if op[0] == "off":
                continue
            ar, d1r, d2r, rr, sl = rates[slot]
            if op[0] == "a":
                if ar >= 62:
                    op[1] = 0.0
                else:
                    # attack: each update takes 1/16 of what is left per step
                    op[1] *= math.exp(-self._speed(ar) / 16.0 * dt)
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

    def _level(self, c: int) -> int:
        """The loudest carrier: its envelope plus its total level, as a level 0-127."""
        port, o = self._ch(c)
        r = self.reg[port]
        alg = r[0xB0 + o] & 7
        att = [self.eg[c][slot][1] + (r[0x40 + 4 * slot + o] & 0x7F) * 8
               for slot in range(4) if SLOT_OP[slot] in CARRIERS[alg]]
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

    def _emit(self, c: int, t: float, strike: bool = False):
        cid, name = self._cid(c)
        vel = self._level(c)
        if vel <= 0 and not self.on[c]:
            if self.sounding[c]:
                self.n.set(cid, name, t, None, 0, "", strike=False)
            self.sounding[c] = False
            self.last_vel[c] = -1
            return
        if strike or abs(vel - self.last_vel[c]) >= 2:
            self.n.set(cid, name, t, self._key(c), max(1, vel), self.patch[c], strike=strike)
            self.last_vel[c] = vel

    def _patch(self, c: int) -> str:
        port, o = self._ch(c)
        r = self.reg[port]
        alg = r[0xB0 + o] & 7
        sig = [r[0xB0 + o] & 0x3F]
        for slot in range(4):
            for base in (0x30, 0x50, 0x60, 0x70, 0x80, 0x90):
                sig.append(r[base + 4 * slot + o])
            if SLOT_OP[slot] not in CARRIERS[alg]:
                sig.append(r[0x40 + 4 * slot + o] & 0x7F)   # modulators' levels shape the sound
        sig = bytes(sig)
        if sig not in self.patches:
            self.patches[sig] = f"FM patch {len(self.patches) + 1} (alg {alg})"
        return self.patches[sig]

    def _cid(self, c: int):
        suffix = f" ({self.inst + 1})" if self.inst else ""
        return f"YM2612.{self.inst}.{c}", (f"FM {c + 1}" if c < 6 else "DAC") + suffix

    def _update(self, t: float, c: int, strike: bool = False):
        """The channel's pitch or level changed at t (a register write)."""
        if c == 5 and self.dac_on:
            return                                      # channel 6 is the DAC
        if self.sounding[c] or strike:
            cid, name = self._cid(c)
            if strike:
                self.sounding[c] = True
                self._emit(c, t, strike=True)
            elif self._level(c) > 0 or self.on[c]:
                self.n.set(cid, name, t, self._key(c), max(1, self._level(c)), self.patch[c])
                self.last_vel[c] = self._level(c)
            else:
                self._emit(c, t)

    def write(self, t: float, port: int, a: int, v: int):
        if 0x50 <= a <= 0x8F or 0xA0 <= a <= 0xA6:     # envelope rates or key scaling change
            o = a & 3
            if o < 3:
                c = o + 3 * port
                self._advance(c, t)                     # run up to now with the old rates
                self.rates[c] = None
        self.reg[port][a] = v
        if port == 0 and a == 0x28:                     # key on/off
            c = v & 7
            c = c if c < 3 else c - 1 if c in (4, 5, 6) else None
            if c is None:
                return
            self._advance(c, t)
            was, now = self.on[c], bool(v & 0xF0)
            self.on[c] = now
            if now and not was:
                self.patch[c] = self._patch(c)
                for op in self.eg[c]:
                    op[0] = "a"                     # the attack starts from where it is
                self._eg_run(c, 0.0)                # (the fastest attacks are instant)
                self._update(t, c, strike=True)
            elif was and not now:
                for op in self.eg[c]:
                    if op[0] != "off":
                        op[0] = "r"
                self._emit(c, t)
        elif port == 0 and a == 0x2B:
            self.dac_on = bool(v & 0x80)
            if not self.dac_on:
                self._dac_end(t)
        elif port == 0 and a == 0x2A:
            self.dac_sample(t)
        elif 0xA0 <= a <= 0xA2 or 0x40 <= a <= 0x4F or 0xB0 <= a <= 0xB2:
            o = a & 3
            if o < 3:
                c = o + 3 * port
                self._advance(c, t)
                if self.sounding[c]:
                    self._update(t, c)

    # --- DAC ---
    def _dac_start(self, t: float, sample, length_s: float | None = None):
        if not self.dac_on:
            return
        self._dac_end(t)
        if sample not in self.samples:
            self.samples[sample] = len(self.samples)
        k = self.samples[sample]
        cid, name = self._cid(6)
        # each sample its own row, so drums read like a drum map
        self.n.set(cid, name, t, 36 + (k % 48), 110, f"Sample {k + 1}", strike=True)
        self.dac_key = (sample, t)
        self.dac_last = t
        self.dac_end_at = t + length_s if length_s else None

    def _dac_end(self, t: float):
        if self.dac_key is not None:
            end = t if self.dac_end_at is None else min(t, self.dac_end_at)
            cid, name = self._cid(6)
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
        """Moves the envelopes on (at most every EG_STEP) and ends a DAC sample that
        stopped (stream length passed, or no bytes for a while). Silent channels catch
        up at their next write."""
        if t - self.tick_t >= self.EG_STEP:
            self.tick_t = t
            for c in range(6):
                if self.sounding[c]:
                    self._advance(c, t)
        if self.dac_key is not None:
            if self.dac_end_at is not None and t >= self.dac_end_at:
                self._dac_end(self.dac_end_at)
            elif self.dac_end_at is None and t - self.dac_last > 0.025:
                self._dac_end(self.dac_last + 0.001)


def analyse(path: Path, seconds: float) -> dict | None:
    """Channels and notes for the chips we can read; None if the file has none of them."""
    d = read(path)
    if d[:4] != b"Vgm ":
        return None
    u32 = lambda o: struct.unpack_from("<I", d, o)[0] if o + 4 <= len(d) else 0   # noqa: E731
    sn_clock, ym_clock = u32(0x0C), u32(0x2C) if u32(0x08) >= 0x110 else 0
    if not sn_clock & 0x3FFFFFFF and not ym_clock & 0x3FFFFFFF:
        return None
    notes = Notes()
    psg, fm = [], []
    if sn_clock & 0x3FFFFFFF:
        psg = [SN76489(notes, sn_clock & 0x3FFFFFFF, i) for i in range(2 if sn_clock & 0x40000000 else 1)]
    if ym_clock & 0x3FFFFFFF:
        fm = [YM2612(notes, ym_clock & 0x3FFFFFFF, i) for i in range(2 if ym_clock & 0x40000000 else 1)]
    blocks: list[int] = []                  # sizes of the YM2612 PCM data blocks, in order
    stream_rate: dict = {}                  # DAC stream id -> sample rate
    for t, op, a in commands(d, seconds):
        if fm:
            fm[0].tick(t)
        if op == 0x50 and psg:
            psg[0].write(t, a[0])
        elif op == 0x30 and len(psg) > 1:
            psg[1].write(t, a[0])
        elif op in (0x52, 0x53) and fm:
            fm[0].write(t, op - 0x52, a[0], a[1])
        elif op in (0xA2, 0xA3) and len(fm) > 1:
            fm[1].write(t, op - 0xA2, a[0], a[1])
        elif op == 0x80 and fm:
            fm[0].dac_sample(t, a[0])
        elif op == 0xE0 and fm:
            fm[0].dac_seek(t, struct.unpack_from("<I", a)[0])
        elif op == 0x67 and a[0] == 0x00:
            blocks.append(a[1])
        elif op == 0x92 and fm:
            stream_rate[a[0]] = struct.unpack_from("<I", a, 1)[0]
        elif op == 0x95 and fm:                     # start stream: block id
            sid, blk = a[0], a[1] | a[2] << 8
            rate = stream_rate.get(sid) or 0
            length = blocks[blk] / rate if rate and blk < len(blocks) else None
            fm[0].dac_stream(t, ("block", blk), length)
        elif op == 0x93 and fm:                     # start stream: offset, length mode
            sid, off, mode, ln = a[0], struct.unpack_from("<I", a, 1)[0], a[5], struct.unpack_from("<I", a, 6)[0]
            rate = stream_rate.get(sid) or 0
            length = (ln / rate if (mode & 3) == 1 and rate else ln / 1000 if (mode & 3) == 2 else None)
            fm[0].dac_stream(t, ("bank", off), length)
        elif op == 0x94 and fm:
            fm[0]._dac_end(t)
    for y in fm:
        y.tick(seconds)
        y._dac_end(seconds)
    return notes.result(seconds)
