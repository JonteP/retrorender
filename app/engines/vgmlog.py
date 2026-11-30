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
    """Collects notes: per channel at most one sounding note, opened and closed by the
    decoders. A note is re-struck when the pitch moves by half a semitone or more or the
    level jumps up; smaller moves (vibrato, slides) and fading stay in the note."""

    def __init__(self):
        self.channels: list[dict] = []
        self.index: dict[str, int] = {}
        self.insts: list[dict] = []
        self.inst_ix: dict[str, int] = {}
        self.out: list[list] = []
        self.cur: dict[str, list] = {}

    def inst(self, name: str) -> int:
        if name not in self.inst_ix:
            self.inst_ix[name] = len(self.insts)
            self.insts.append({"name": name, "source": ""})
        return self.inst_ix[name]

    def set(self, cid: str, name: str, t: float, key: float | None, vel: int, inst: str):
        """The channel's state from time t: key None = silent."""
        n = self.cur.get(cid)
        if key is None or not 0 <= key <= 127 or vel <= 0:
            self.close(cid, t)
            return
        if n is not None and abs(key - n[6]) < 0.5 and vel <= n[7] + 16 and n[5] == self.inst(inst):
            n[7] = vel
            return
        self.close(cid, t)
        if cid not in self.index:
            self.index[cid] = len(self.channels)
            self.channels.append({"id": cid, "name": name, "muted": False})
        n = [self.index[cid], round(t, 4), None, int(round(key)), vel, self.inst(inst), key, vel]
        self.out.append(n)
        self.cur[cid] = n

    def close(self, cid: str, t: float):
        n = self.cur.pop(cid, None)
        if n is not None:
            # a note gone at the moment it came is a register half-written (period low
            # bits, then high bits): no note
            n[2] = max(0.01, round(t - n[1], 4)) if t - n[1] > 0.001 else 0

    def result(self, seconds: float) -> dict:
        for cid in list(self.cur):
            self.close(cid, seconds)
        order = sorted(range(len(self.channels)), key=lambda i: self.channels[i]["id"])
        remap = {old: new for new, old in enumerate(order)}
        notes = [[remap[n[0]], n[1], n[2], n[3], n[4], n[5]] for n in self.out if n[2]]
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


def analyse(path: Path, seconds: float) -> dict | None:
    """Channels and notes for the chips we can read; None if the file has none of them."""
    d = read(path)
    if d[:4] != b"Vgm ":
        return None
    sn_clock = struct.unpack_from("<I", d, 0x0C)[0]
    if not sn_clock & 0x3FFFFFFF:
        return None
    notes = Notes()
    psg = [SN76489(notes, sn_clock & 0x3FFFFFFF, 0)]
    if sn_clock & 0x40000000:                         # two chips
        psg.append(SN76489(notes, sn_clock & 0x3FFFFFFF, 1))
    for t, op, a in commands(d, seconds):
        if op == 0x50:
            psg[0].write(t, a[0])
        elif op == 0x30 and len(psg) > 1:
            psg[1].write(t, a[0])
    return notes.result(seconds)
