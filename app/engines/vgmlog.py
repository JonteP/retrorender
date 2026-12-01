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
        if op == 0x67:                                  # data block
            size = u32(pos + 3) & 0x7FFFFFFF
            pos += 7 + size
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
        elif 0x80 <= op <= 0x8F:
            t += op & 0x0F
            waited = waited or (op & 0x0F) > 0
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

    def __init__(self, raw: bool = False):
        self.raw = raw                  # no note finding: one bar per sounding stretch
        self.channels: list[dict] = []
        self.index: dict[str, int] = {}
        self.insts: list[dict] = []
        self.inst_ix: dict[str, int] = {}
        self.states: dict[int, list] = {}     # channel -> [(t, key or None, vel, inst)]

    def inst(self, name: str) -> int:
        if name not in self.inst_ix:
            self.inst_ix[name] = len(self.insts)
            self.insts.append({"name": name, "source": ""})
        return self.inst_ix[name]

    def set(self, cid: str, name: str, t: float, key: float | None, vel: int, inst: str):
        """The channel's state from time t: key None = silent."""
        if cid not in self.index:
            if key is None:
                return
            self.index[cid] = len(self.channels)
            self.channels.append({"id": cid, "name": name, "muted": False})
        if key is None or not 0 <= key <= 127 or vel <= 0:
            key, vel = None, 0
        st = self.states.setdefault(self.index[cid], [])
        if st and st[-1][0] == t:
            st[-1] = (t, key, vel, self.inst(inst))       # same moment: the last write wins
        else:
            st.append((t, key, vel, self.inst(inst)))

    def _segments(self, st, seconds):
        """[(start, end, key, vel, inst)] of the sounding states, merged where nothing
        changed, short glitches dropped."""
        segs = []
        for i, (t, key, vel, inst) in enumerate(st):
            end = st[i + 1][0] if i + 1 < len(st) else seconds
            if key is None or end - t <= 0.001:
                continue
            if segs and segs[-1][1] == t and segs[-1][2] == key and segs[-1][3] == vel and segs[-1][4] == inst:
                segs[-1][1] = end
            else:
                segs.append([t, end, key, vel, inst])
        return segs

    def _modulation(self, segs, i, center, swinging) -> bool:
        """Is the pitch at segs[i] a swing around `center` rather than a new note? Yes if
        it comes back to the centre within MOD_BACK_S. A note that already swings may also
        end on a swing (the last one of a vibrato, then silence or the next note); in a
        note that does not swing, a step that does not come back is a melody: a new note."""
        t0, end = segs[i][0], segs[i][1]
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

    def _notes(self, ch, segs):
        out, cur = [], None     # cur = [ch, start, end, key, vel, inst, centre, last vel, swings]
        for i, (t0, t1, key, vel, inst) in enumerate(segs):
            joined = (cur is not None and abs(t0 - cur[2]) < 1e-6 and inst == cur[5]
                      and (self.raw or vel <= cur[7] + self.REATTACK or t0 - cur[1] < self.ATTACK_S))
            if joined and not self.raw and abs(key - cur[6]) >= 0.5:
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
            notes += self._notes(remap[ch], self._segments(st, seconds))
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


def analyse(path: Path, seconds: float, raw: bool = False) -> dict | None:
    """Channels and notes for the chips we can read; None if the file has none of them.
    raw: no note finding, a bar per stretch the channel sounds (pitch and level in its line)."""
    d = read(path)
    if d[:4] != b"Vgm ":
        return None
    sn_clock = struct.unpack_from("<I", d, 0x0C)[0]
    if not sn_clock & 0x3FFFFFFF:
        return None
    notes = Notes(raw)
    psg = [SN76489(notes, sn_clock & 0x3FFFFFFF, 0)]
    if sn_clock & 0x40000000:                         # two chips
        psg.append(SN76489(notes, sn_clock & 0x3FFFFFFF, 1))
    for t, op, a in commands(d, seconds):
        if op == 0x50:
            psg[0].write(t, a[0])
        elif op == 0x30 and len(psg) > 1:
            psg[1].write(t, a[0])
    return notes.result(seconds)
