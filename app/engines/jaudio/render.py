"""Streaming JAudio2 mixer.

Follows JASChannel / JASOscillator / JASDsp from the Twilight Princess and Super Mario
Galaxy decompilations:
- voices are updated once per DSP subframe (80 samples at 32 kHz = 2.5 ms),
- envelopes count 600 units per second (48000 / 32000 * 400 subframes),
- volume = (velocity/127)^2 * instrument * key region * track volume^2 * envelope,
- sine pan law, pitch = 2^((key - base key)/12 + bend) * instrument pitch,
- the FX send goes through the game's FX lines: circular buffers with an 8-tap filter
  whose output is fed back and returned to the mix (Galaxy: AudEffector::mFxLine; Wind
  Waker: FX scene 0 in JaiInit.aaf).
How the DSP microcode feeds the FX buffer back is not in the decompilation; the feedback
loop here is our best reading of it.
"""
from __future__ import annotations

import math
from typing import Iterator, Optional

from pathlib import Path

import numpy as np

from .banks import BankSet, decode
from .seq import Sequence
from .seq1 import Sequence1
from ..vgmlog import wave_shape

GAME_RATE = 32000.0
SUBFRAMES_PER_S = 400.0               # 80 samples at 32 kHz
ENV_UNITS_PER_S = 600.0               # 48000 / 32000 per subframe
# FX line pairs (left/right): (buffer length in subframes, 8 filter taps, return level).
# Galaxy: AudEffector::mFxLine in the Petari decompilation. Wind Waker reads its own from
# JaiInit.aaf (see banks1.BankSet1.fx).
GALAXY_FX = [(64, (0, 0x1000, 0, 0, 0, 0, 0x3FFF, 0), 0x7000)]
MASTER = {2: 0.35, 1: 0.7}            # fixed gain per JAudio version (WW mixes ~6 dB lower)


def _curves() -> list[list[float]]:
    """Envelope shapes, 17 points from start (1.0) to target (0.0) in equal time steps:
    0 linear, 1 square root (fast start), 2 squared (slow start), 3 "exponential": about
    -3 dB per step after a soft start, the way a decay sounds natural."""
    xs = [(16 - i) / 16 for i in range(17)]

    def expo(i: int) -> float:
        if i == 16:
            return 0.0
        a, c, w = 3.08, 0.2, 2.05            # dB per step, start of the bend, its softness
        db = -a * (math.hypot(i - c, w) - math.hypot(c, w))
        return 10 ** (db / 20)
    return [xs, [math.sqrt(x) for x in xs], [x * x for x in xs], [expo(i) for i in range(17)]]


CURVES = _curves()


class Env:
    """JASOscillator for the volume target. States: 0 stop, 1 attack table, 2 hold,
    3 release table, 4 direct release."""

    def __init__(self, osc, direct_release=0, units_per_update=1.5):
        self.osc, self.direct, self.inc_by = osc, direct_release, units_per_update
        self.t = self.val = self.start = self.target = 0.0
        self.point = self.mode = 0
        if osc is None or not osc.table:
            self.state, self.val, self.rate = 2, 1.0, 1.0
            return
        self.rate = osc.rate
        self.target = osc.table[0][2] / 32768.0
        self.mode = osc.table[0][0] & 3
        self.state = 1

    def value(self):
        return self.val if self.osc is None else self.val * self.osc.scale + self.osc.vertex

    def _curve(self, length):
        tbl = CURVES[self.mode]
        f = 16.0 * (self.t / length) if length else 16.0
        i = min(int(f), 15)
        fr = f - i
        c = (1 - fr) * tbl[i] + fr * tbl[i + 1]
        self.val = self.start * c + self.target * (1 - c)

    def update(self):
        if self.state == 4:
            x = self.direct & 0x3FFF
            if self.t < x:
                self._curve(x)
            else:
                self.val, self.state = self.target, 0
            return
        if self.state in (0, 2):
            return
        tbl = self.osc.table if self.state == 1 else self.osc.rel
        if not tbl:
            self.state = 2
            return
        while self.point < len(tbl) and self.t >= tbl[self.point][1]:
            self.t -= tbl[self.point][1]
            self.val = self.target
            self.point += 1
            self.start = self.val
            if self.point >= len(tbl):
                self.state = 0
                return
            mode, _, v = tbl[self.point]
            if mode == 0xF:
                self.state = 0
                return
            if mode == 0xE:
                self.state = 2
                return
            if mode == 0xD:
                self.point = v
                continue
            self.mode = mode & 3
            self.target = v / 32768.0
        if self.point < len(tbl):
            self._curve(tbl[self.point][1])

    def inc(self):
        if self.state in (1, 3, 4):
            self.t += self.inc_by * (self.rate if self.state != 4 else 1.0)
            self.update()

    def release(self):
        if not self.direct and (self.osc is None or not self.osc.rel):
            self.state = 0          # no release table and no direct release: stop
            return
        if self.direct:
            self.t, self.start, self.target, self.point = 0.0, self.val, 0.0, 0
            self.mode, self.state = (self.direct >> 14) & 3, 4
            self.update()
            return
        if self.osc.rel and self.osc.rel is not self.osc.table:
            self.t, self.start, self.point = 0.0, self.val, 0
            self.target = self.osc.rel[0][2] / 32768.0
            self.mode = self.osc.rel[0][0] & 3
        self.state = 3
        self.update()

    @property
    def stopped(self):
        return self.state == 0


def wave_samples(w) -> int:
    """A wave's length in samples, without decoding it."""
    if w.count:
        return w.count
    if w.fmt in (0, 1):
        return w.length // (9 if w.fmt == 0 else 5) * 16
    return w.length // (1 if w.fmt == 2 else 2)


class Voice:
    def __init__(self, hit, key, vel, track, release_at, rate, env_inc, sound=True):
        ins, reg, w, extra = hit
        # sound=False: followed only (envelope, pitch, position), for the studio view
        self.pcm = decode(w) if sound else None
        self.n_samples = len(self.pcm) if sound else wave_samples(w)
        self.w, self.rate = w, rate
        drum = ins.perc is not None
        self.key = 0.0 if drum else key - w.base_key
        self.sweep = self.sweep_target = 0.0
        self.sweep_left = 0
        if drum:
            self.vol = extra["vol"] * reg.volume
            self.pitch = extra["pitch"] * reg.pitch
            self.pan_off = extra["pan"] - 0.5
            self.env = Env(None, extra["release"], env_inc)
        else:
            self.vol = ins.volume * reg.volume
            self.pitch = ins.pitch * reg.pitch
            self.pan_off = 0.0
            self.env = Env(next((o for o in ins.oscs if o.target == 0), None), 0, env_inc)
        self.vel, self.track = vel, track
        self.pos = 0.0
        self.release_at = release_at
        self.released = False

    def release(self):
        if not self.released:
            self.released = True
            self.env.release()

    def advance(self, n, state) -> bool:
        """render() without making sound: envelope, pitch sweep and sample position move
        on exactly as when rendering (for a fast start in the middle). False = ended."""
        self.env.inc()
        if self.env.stopped:
            return False
        if self.sweep_left:
            self.sweep += (self.sweep_target - self.sweep) / self.sweep_left
            self.sweep_left -= 1
        w = self.w
        step = (2.0 ** (state[2] + (self.key + self.sweep) / 12.0)) * self.pitch * (w.rate / self.rate)
        looped = w.loop and w.loop_end > w.loop_start
        if not looped and self.pos >= self.n_samples - 1:
            return False
        self.pos += step * n
        if looped and self.pos >= w.loop_end:
            self.pos = w.loop_start + (self.pos - w.loop_start) % (w.loop_end - w.loop_start)
        return True

    def render(self, n, state, fx):
        vol, pan, bend = state
        self.env.inc()
        if self.env.stopped:
            return None
        if self.sweep_left:
            self.sweep += (self.sweep_target - self.sweep) / self.sweep_left
            self.sweep_left -= 1
        w, pcm = self.w, self.pcm
        step = (2.0 ** (bend + (self.key + self.sweep) / 12.0)) * self.pitch * (w.rate / self.rate)
        g = (self.vel / 127.0) ** 2 * self.vol * vol * max(self.env.value(), 0.0)
        idx = self.pos + step * np.arange(n)
        looped = w.loop and w.loop_end > w.loop_start
        if looped:
            ln = w.loop_end - w.loop_start
            idx = np.where(idx >= w.loop_end, w.loop_start + np.mod(idx - w.loop_start, ln), idx)
        elif idx[0] >= len(pcm) - 1:
            return None
        i0 = np.minimum(idx.astype(np.int64), len(pcm) - 1)
        i1 = np.minimum(i0 + 1, len(pcm) - 1)
        if looped:
            i1 = np.where(i1 >= w.loop_end, w.loop_start, i1)
        fr = (idx - i0).astype(np.float32)
        out = pcm[i0] * (1 - fr) + pcm[i1] * fr
        if not looped:
            out[idx >= len(pcm) - 1] = 0
        self.pos += step * n
        if looped and self.pos >= w.loop_end:
            self.pos = w.loop_start + (self.pos - w.loop_start) % (w.loop_end - w.loop_start)
        p = min(max(pan + self.pan_off, 0.0), 1.0)
        gl, gr = g * math.sin((1 - p) * math.pi / 2), g * math.sin(p * math.pi / 2)
        return out * gl, out * gr, out * (gl * fx), out * (gr * fx)


class FxLine:
    """Streaming version of the FX line: y[n] = sum_k h[k] * d[n - D + k], d = x + y."""

    def __init__(self, delay, taps=GALAXY_FX[0][1]):
        self.D = delay
        self.taps = np.array(taps, np.float32) / 32768.0
        self.hist = np.zeros(delay + len(self.taps), np.float32)   # last D+8 samples of d

    def process(self, x):
        n = len(x)
        out = np.empty(n, np.float32)
        a = 0
        while a < n:
            b = min(n, a + self.D - len(self.taps))
            m = b - a
            acc = np.zeros(m, np.float32)
            T = len(self.taps)
            # hist[i] holds d[n - (D + T) + i]; d[n + j - D + k] is hist[j + k + T]
            for k, h in enumerate(self.taps):
                if h:
                    acc += h * self.hist[T + k: T + k + m]
            out[a:b] = acc
            self.hist = np.concatenate([self.hist[m:], x[a:b] + acc])
            a = b
        return out


def sync_tracks(events):
    """Beat/bar marker tracks play only keys 24-31 and step bank/program as a bar
    counter; the game keeps them silent."""
    progs, keys = {}, {}
    for e in events:
        if e.kind == "prog":
            progs[e.track] = progs.get(e.track, 0) + 1
        elif e.kind in ("on", "gate"):
            keys.setdefault(e.track, set()).add(e.a[1] if e.kind == "on" else e.a[0])
    counts = {}
    for e in events:
        if e.kind in ("on", "gate"):
            counts[e.track] = counts.get(e.track, 0) + 1
    return {t for t, k in keys.items()
            if max(k) <= 31 and (progs.get(t, 0) >= 3 or counts.get(t, 0) >= 32)}


def _seq(data, version, **kw):
    return (Sequence1 if version == 1 else Sequence)(data, **kw)


def analyse(data: bytes, max_seconds=600.0, version=2):
    """-> (loop (start, end) or None, end time, has audible notes). Stops at the first
    loop; a program with no notes in its first two minutes (sound effects) is given up on."""
    seq = _seq(data, version, max_seconds=120.0, loops=1)
    result = seq.run()
    if result == "timeout" and not any(e.kind in ("on", "gate") for e in seq.events):
        return None, seq.time, False
    if result == "timeout":
        seq = _seq(data, version, max_seconds=max_seconds, loops=1)
        seq.run()
    mute = sync_tracks(seq.events)
    audible = any(e.kind in ("on", "gate") and e.track not in mute for e in seq.events)
    return seq.loop, seq.time, audible


def _muted(track: str, mute: set, held: tuple) -> bool:
    """A track is silent if it is a marker track, or it or a parent is held muted
    (the game's TTrack mute, e.g. Sunshine's Yoshi drums on track 15)."""
    return track in mute or any(track == h or track.startswith(h + ".") for h in held)


def channel_label(track: str) -> str:
    """'root' -> 'Main', 'root.15' -> 'Track 15', 'root.3.1' -> 'Track 3.1'."""
    return "Main" if track == "root" else "Track " + track.split(".", 1)[1] if track.startswith("root.") else track


LINE_DT = 1 / 60                       # how finely the studio view follows a voice (s)
RELEASE_MAX_S = 6.0                    # a release that holds on is cut after this


def level_of(gain: float) -> int:
    """A voice's gain as a level 0-127, linear in dB over 48 dB (as the chip decoders)."""
    if gain <= 0:
        return 0
    return max(0, min(127, round(127 * (1 + 20 * math.log10(gain) / 48))))


def notes(data: bytes, version=2, seconds=180.0, bankset=None, held_mute=()) -> dict:
    """What the sequence plays, for the studio view: channels (tracks with notes, marker
    tracks left out; held-muted ones flagged), notes [channel, start s, length s, key,
    level, instrument, line] and instruments (bank/program, with the wave archive).

    Each note's voice is followed as the mixer runs it (without sound): its level
    (velocity, instrument, track volume, envelope; see level_of) and its pitch (bend,
    portamento) go into the line, and the note lasts through its release. A note whose
    instrument is not in the banks keeps the sequence's own length and no line."""
    seq = _seq(data, version, max_seconds=seconds + 1.0, loops=10 ** 9)
    seq.run()
    events = sorted(seq.events, key=lambda e: e.tick)
    marker = sync_tracks(events)
    chans, inst_ix, insts, out = {}, {}, [], []
    prog, state, slots, live = {}, {}, {}, []
    rate = GAME_RATE
    env_inc = ENV_UNITS_PER_S * LINE_DT

    def inst(track):
        bp = prog.get(track, (0, 0xF0))
        if bp not in inst_ix:
            src, drum, shape = "", False, {}
            if bankset is not None:
                try:
                    hit = bankset.lookup(bp[0], bp[1], 60, 100)
                    src = Path(hit[2].aw).name if hit and getattr(hit[2], "aw", None) else ""
                    drum = bool(hit) and getattr(hit[0], "perc", None) is not None
                    if hit:                 # its sample's look (a period from its base key)
                        w = hit[2]
                        period = None if drum else w.rate / (440 * 2 ** ((w.base_key - 69) / 12))
                        shape = wave_shape(decode(w)[:12000].tolist(), period)
                except Exception:           # noqa: BLE001 - only a label
                    pass
            inst_ix[bp] = len(insts)
            insts.append({"name": f"Bank {bp[0]} · Prog {bp[1]}", "source": src, **shape})
            if drum:                        # a percussion map: keys pick drums
                insts[-1]["pitched"] = False
        return inst_ix[bp]

    def new_note(track, t, key, vel):
        if track not in chans:
            chans[track] = len(chans)
        n = [chans[track], round(t, 4), None, key, vel, inst(track)]
        out.append(n)
        return n

    def end(rec, t):
        n = rec["note"]
        if n[2] is None:
            n[2] = max(0.01, round(t - n[1], 4))

    def point(rec, t, force=False):
        """The voice's level and pitch now, into its note's line when they moved."""
        v, n = rec["voice"], rec["note"]
        vol, _, bend = state.get(v.track, (1.0, 0.5, 0.0))
        lev = level_of((v.vel / 127.0) ** 2 * v.vol * vol * max(v.env.value(), 0.0))
        semi = round(12 * bend + v.sweep, 2)
        last = rec["last"]
        if force or last is None or abs(lev - last[0]) >= 2 or abs(semi - last[1]) >= 0.05:
            rec["line"].append([round(t - n[1], 4), semi, lev])
            rec["last"] = (lev, semi)
            n[4] = max(n[4] if rec["line"][1:] else 0, lev, 1)
        return lev

    def step(t):
        """Moves the sounding voices on by LINE_DT, up to time t."""
        nonlocal live
        keep = []
        for rec in live:
            v = rec["voice"]
            if v.release_at is not None and not v.released and t >= v.release_at:
                v.release()
                rec["rel_t"] = t
            if v.released and rec["rel_t"] is None:
                rec["rel_t"] = t
            on = v.advance(LINE_DT * rate, state.get(v.track, (1.0, 0.5, 0.0)))
            lev = point(rec, t) if on else 0
            if not on or (v.released and (lev <= 0 or t - rec["rel_t"] > RELEASE_MAX_S)):
                end(rec, t)
                for k in [k for k, x in slots.items() if x is rec]:
                    del slots[k]
                continue
            keep.append(rec)
        live = keep

    def release(rec, t, direct=0):
        if rec["voice"] is None:
            end(rec, t)
        else:
            if direct:
                rec["voice"].env.direct = direct      # note-off with its own release time
            rec["voice"].release()

    def start(e, slot, key, vel, dur, sweep=None):
        old = slots.pop((e.track, slot), None)
        if old:
            release(old, e.time)
        n = new_note(e.track, e.time, key, vel)
        hit = None
        if bankset is not None:
            bank, prg = prog.get(e.track, (0, 0xF0))
            try:
                hit = bankset.lookup(bank, prg, key, vel)
            except Exception:                   # noqa: BLE001 - the note without a line
                hit = None
        rec = {"note": n, "voice": None, "line": [], "last": None, "rel_t": None}
        if hit:
            rel = e.time + dur if dur is not None else None
            v = Voice(hit, key, vel, e.track, rel, rate, env_inc, sound=False)
            if sweep is not None:                                       # portamento
                v.sweep_target = sweep[0] - key
                v.sweep_left = max(1, int(sweep[1] / LINE_DT))
            rec["voice"] = v
            n.append(rec["line"])
            point(rec, e.time, force=True)
            live.append(rec)
        elif dur is not None:
            n[2] = max(0.01, round(dur, 4))
        slots[(e.track, slot)] = rec

    t = 0.0
    for e in events:
        if e.time > seconds:
            break
        while t + LINE_DT <= e.time:
            t += LINE_DT
            step(t)
        if e.kind == "state":
            state[e.track] = e.a
        elif e.kind == "prog":
            prog[e.track] = e.a
        elif e.track in marker:
            continue
        elif e.kind == "on":
            start(e, e.a[0], e.a[1], e.a[2], None)
        elif e.kind == "gate":
            start(e, 0, e.a[0], e.a[1], e.a[2], (e.a[3], e.a[4]) if e.a[3] is not None else None)
        elif e.kind == "tie" and (e.track, 0) in slots:
            rec = slots[(e.track, 0)]
            v = rec["voice"]
            if v is None:
                start(e, 0, e.a[0], e.a[1], e.a[2])
                continue
            # legato: the same voice retuned; the line goes on in a new note
            end(rec, e.time)
            v.key, v.vel = e.a[0] - v.w.base_key, e.a[1]
            v.release_at = e.time + e.a[2] if e.a[2] is not None else None
            if e.a[3] is not None:
                v.sweep, v.sweep_target = 0.0, e.a[3] - e.a[0]
                v.sweep_left = max(1, int(e.a[4] / LINE_DT))
            n = new_note(e.track, e.time, e.a[0], e.a[1])
            rec.update(note=n, line=[], last=None)
            n.append(rec["line"])
            point(rec, e.time, force=True)
        elif e.kind == "off":
            rec = slots.pop((e.track, e.a[0]), None)
            if rec:
                release(rec, e.time, e.a[1] if len(e.a) > 1 else 0)
        elif e.kind == "detach":                   # JAudio 1: slot freed, note rings on
            rec = slots.pop((e.track, e.a[0]), None)
            if rec and rec["voice"] is None:
                end(rec, e.time)
    stop = min(seq.time, seconds)
    while live and t + LINE_DT <= seconds:
        t += LINE_DT
        step(t)
    for rec in list(slots.values()) + live:
        end(rec, stop if rec["voice"] is None else max(t, rec["note"][1]))
    for n in out:
        if n[2] is None:
            n[2] = 0.01
        if len(n) > 6 and len(n[6]) <= 1 and (not n[6] or abs(n[6][0][1]) < 0.05):
            n.pop()                                 # nothing moved: no line
    order = sorted(chans, key=lambda t: [int(x) if x.isdigit() else -1 for x in t.split(".")[1:]])
    remap = {chans[t]: i for i, t in enumerate(order)}
    for n in out:
        n[0] = remap[n[0]]
    return {
        "channels": [{"id": t, "name": channel_label(t),
                      "muted": _muted(t, set(), tuple(held_mute))} for t in order],
        "notes": out, "instruments": insts, "seconds": seconds,
    }


def track_names(data: bytes, version=2, max_seconds=120.0, held_mute=()) -> list[str]:
    """The sequence's tracks that play notes, in order of first note (markers left out)."""
    seq = _seq(data, version, max_seconds=max_seconds, loops=1)
    seq.run()
    mute = sync_tracks(seq.events)
    out = []
    for e in sorted(seq.events, key=lambda e: e.tick):
        if e.kind in ("on", "gate") and not _muted(e.track, mute, held_mute) and e.track not in out:
            out.append(e.track)
    return out


def stream(data: bytes, bankset, rate: int, seconds: float, fx_send=0.35,
           chunk_s=0.5, version=2, held_mute=(), start_s=0.0) -> Iterator[np.ndarray]:
    """Yield float32 stereo chunks (n, 2) covering `seconds` of audio. version 1 = JAudio 1
    (Wind Waker), 2 = JAudio2 (Twilight Princess, Galaxy). start_s: begin that far in;
    the part before is run without making sound (voices, envelopes and positions exact,
    only the reverb starts empty), so a late start costs little."""
    seq = _seq(data, version, max_seconds=seconds + 1.0, loops=10 ** 9)
    seq.run()
    events = sorted(seq.events, key=lambda e: e.tick)
    mute = sync_tracks(events)
    sub = max(1, round(rate / SUBFRAMES_PER_S))
    env_inc = ENV_UNITS_PER_S * sub / rate
    fx_pairs = []
    for size, taps, ret in getattr(bankset, "fx", None) or GALAXY_FX:
        delay = round(size * 80 / GAME_RATE * rate)
        fx_pairs.append((FxLine(delay, taps), FxLine(delay, taps), ret / 32768.0))
    total = int(seconds * rate)
    state, prog, slots, voices = {}, {}, {}, []
    ei, pos = 0, 0
    per_chunk = max(1, int(chunk_s * rate) // sub)
    skip_n = int(start_s * rate)
    while pos < total:
        nsub = min(per_chunk, (total - pos + sub - 1) // sub)
        fast = pos + nsub * sub <= skip_n               # wholly before the start: no sound
        buf = None if fast else np.zeros((4, nsub * sub), np.float32)
        # a track muted while it plays (held_mute changed between chunks) lets go of its notes
        for v in voices:
            if not v.released and _muted(v.track, mute, held_mute):
                v.release()
        for s in range(nsub):
            t = (pos + s * sub) / rate
            while ei < len(events) and events[ei].time <= t:
                e = events[ei]
                ei += 1
                if e.kind == "state":
                    state[e.track] = e.a
                    continue
                if e.kind == "prog":
                    prog[e.track] = e.a
                    continue
                # a muted track starts no notes; its note-offs still go through
                if e.kind in ("gate", "on") and _muted(e.track, mute, held_mute):
                    continue
                bank, prg = prog.get(e.track, (0, 0xF0))
                if e.kind in ("gate", "on"):
                    nid = 0 if e.kind == "gate" else e.a[0]
                    key, vel = (e.a[0], e.a[1]) if e.kind == "gate" else (e.a[1], e.a[2])
                    old = slots.pop((e.track, nid), None)
                    if old:
                        old.release()
                    hit = bankset.lookup(bank, prg, key, vel)
                    if not hit:
                        continue
                    rel = e.time + e.a[2] if e.kind == "gate" and e.a[2] is not None else None
                    v = Voice(hit, key, vel, e.track, rel, rate, env_inc)
                    if e.kind == "gate" and e.a[3] is not None:          # portamento
                        v.sweep_target = e.a[3] - key
                        v.sweep_left = max(1, int(e.a[4] * SUBFRAMES_PER_S))
                    voices.append(v)
                    slots[(e.track, nid)] = v
                elif e.kind == "tie":                                     # legato: retune
                    v = slots.get((e.track, 0))
                    if v:
                        v.key, v.vel = e.a[0] - v.w.base_key, e.a[1]
                        v.release_at = e.time + e.a[2] if e.a[2] is not None else None
                        if e.a[3] is not None:
                            v.sweep, v.sweep_target = 0.0, e.a[3] - e.a[0]
                            v.sweep_left = max(1, int(e.a[4] * SUBFRAMES_PER_S))
                elif e.kind == "off":
                    v = slots.pop((e.track, e.a[0]), None)
                    if v:
                        if len(e.a) > 1 and e.a[1]:
                            v.env.direct = e.a[1]          # note-off with its own release time
                        v.release()
                elif e.kind == "detach":                   # JAudio 1: slot freed, note rings on
                    slots.pop((e.track, e.a[0]), None)
            a, b = s * sub, s * sub + sub
            alive = []
            for v in voices:
                if v.release_at is not None and not v.released and t >= v.release_at:
                    v.release()
                if fast:
                    if v.advance(sub, state.get(v.track, (1.0, 0.5, 0.0))):
                        alive.append(v)
                    else:
                        for k in [k for k, x in slots.items() if x is v]:
                            del slots[k]
                    continue
                res = v.render(sub, state.get(v.track, (1.0, 0.5, 0.0)), fx_send)
                if res is None:
                    for k in [k for k, x in slots.items() if x is v]:
                        del slots[k]
                    continue
                buf[0, a:b] += res[0]
                buf[1, a:b] += res[1]
                buf[2, a:b] += res[2]
                buf[3, a:b] += res[3]
                alive.append(v)
            voices = alive
        if fast:
            pos += nsub * sub
            continue
        L, R = buf[0], buf[1]
        if fx_send:
            for fxl, fxr, ret in fx_pairs:
                L = L + ret * fxl.process(buf[2])
                R = R + ret * fxr.process(buf[3])
        out = np.stack([L, R], 1) * MASTER[version]
        out = np.where(np.abs(out) > 0.9, np.sign(out) * (0.9 + 0.1 * np.tanh((np.abs(out) - 0.9) / 0.1)), out)
        n = min(len(out), total - pos)
        lead = max(0, skip_n - pos)                     # the part of this chunk before the start
        if n > lead:
            yield out[lead:n]
        pos += n
