"""Loop and play-time policy.

Settings are merged in this order (last wins):
  [defaults] -> Settings page -> [engine.<engine>] -> [ext.<extension>]
  -> album.toml (album, track) -> query

loops    how many times the loop part plays (intro + loops * loop)
fixed_s  when > 0: looping music and tracks of unknown length play this long instead
min_s    minimum play time for looping tracks (more loops if needed)
max_s    maximum play time for any track
default_s play time when the engine knows nothing about the length
fade_s   fade-out at the end when a track is cut
"""
from __future__ import annotations

from array import array
from dataclasses import dataclass
from typing import Iterator, Optional

from engines.base import TrackInfo

KEYS = ("loops", "fixed_s", "min_s", "max_s", "default_s", "fade_s")
BUILTIN = {"loops": 2, "fixed_s": 0, "min_s": 30, "max_s": 600, "default_s": 180, "fade_s": 8}


def defaults(cfg: dict, user: dict | None = None) -> dict:
    """The library-wide values: built-in, config.toml's [defaults], the Settings page."""
    s = dict(BUILTIN)
    for layer in (cfg.get("defaults", {}), user or {}):
        for k in KEYS:
            if k in layer and layer[k] not in (None, ""):
                s[k] = float(layer[k])
    return s


def settings_for(cfg: dict, engine: str, ext: str, query: dict, layers=(), user=None) -> dict:
    """layers = extra layers between extension and query, e.g. [album, track] from album.toml;
    user = the Settings page's values (after config.toml's [defaults])."""
    s = dict(BUILTIN)
    for layer in (cfg.get("defaults", {}), user or {},
                  cfg.get("engine", {}).get(engine, {}),
                  cfg.get("ext", {}).get(ext.lstrip(".").lower(), {}),
                  *layers,
                  {k: v for k, v in query.items() if k in KEYS}):
        for k in KEYS:
            if k in layer and layer[k] not in (None, ""):
                s[k] = float(layer[k])
    return s


@dataclass
class Plan:
    seconds: float
    fade_s: float
    reason: str


def kind(track: TrackInfo) -> str:
    """loop: known loop points; fade: a set length with a fade (looping music cut by the
    ripper); fixed: a set length that simply ends; unknown."""
    if track.loop_s and track.loop_s > 0:
        return "loop"
    if track.length_s and track.length_s > 0:
        return "fade" if (track.extra or {}).get("fade_at_end") else "fixed"
    return "unknown"


def plan(track: TrackInfo, s: dict) -> Plan:
    mx, mn = s["max_s"], s["min_s"]
    fixed = s.get("fixed_s", 0) or 0
    if fixed > 0 and kind(track) in ("loop", "fade", "unknown"):
        return Plan(fixed, min(s["fade_s"], fixed / 2), f"fixed length {fixed:g}s")
    if track.loop_s and track.loop_s > 0:
        intro = track.intro_s or 0.0
        t = intro + max(1.0, s["loops"]) * track.loop_s
        reason = f"intro {intro:.1f}s + {s['loops']:g} x loop {track.loop_s:.1f}s"
        if t < mn:
            t, reason = mn, reason + f", extended to min {mn:g}s"
        if t > mx:
            t, reason = mx, reason + f", cut to max {mx:g}s"
        return Plan(t, min(s["fade_s"], t / 2), reason)
    if track.length_s and track.length_s > 0:
        if track.length_s > mx:
            return Plan(mx, min(s["fade_s"], mx / 2), f"fixed length cut to max {mx:g}s")
        if (track.extra or {}).get("fade_at_end"):
            # the file's own fade (xSF tags, album.toml) wins over the general setting
            fade = float(track.extra.get("fade_s", s["fade_s"]))
            return Plan(track.length_s, min(fade, track.length_s / 2),
                        "fixed length with a fade at the end")
        return Plan(track.length_s, 0.0, "fixed length")
    t = min(max(s["default_s"], 0), mx) if mx > 0 else s["default_s"]
    return Plan(t, min(s["fade_s"], t / 2), "unknown length, default time")


def loop_lead(skip: int, intro_s: Optional[float], loop_s: Optional[float], rate: int) -> int:
    """Where to start a looping track's audio for a start `skip` frames in: a start in a
    later pass of the loop is taken at the same place in the first one (the loop plays
    the same data again), so less has to be rendered first."""
    if not loop_s or loop_s <= 0:
        return skip
    intro, loop = int((intro_s or 0) * rate), int(round(loop_s * rate))
    if loop <= 0 or skip < intro + loop:
        return skip
    return skip - (skip - intro) // loop * loop


def skip_frames(chunks: Iterator[bytes], frames: int) -> Iterator[bytes]:
    """Drops the first `frames` s16le stereo frames (seeking)."""
    left = frames * 4
    for c in chunks:
        if left >= len(c):
            left -= len(c)
            continue
        yield c[left:] if left else c
        left = 0


def shape(chunks: Iterator[bytes], frames: int, fade_frames: int) -> Iterator[bytes]:
    """Exactly `frames` s16le stereo frames out: cuts, pads with silence, fades out."""
    total = frames * 4
    fade_start = (frames - fade_frames) * 4
    pos = 0
    rest = b""

    def fade(b: bytes, at: int) -> bytes:
        if fade_frames <= 0 or at + len(b) <= fade_start:
            return b
        a = array("h")
        a.frombytes(b)
        f0 = at // 4
        for i in range(len(a)):
            fr = f0 + i // 2
            k = fr - (frames - fade_frames)
            if k > 0:
                a[i] = int(a[i] * (1.0 - k / fade_frames))
        return a.tobytes()

    for c in chunks:
        if pos >= total:
            break
        c = rest + c
        cut = len(c) - len(c) % 4
        c, rest = c[:cut], c[cut:]
        c = c[: total - pos]
        if c:
            yield fade(c, pos)
            pos += len(c)
    while pos < total:
        n = min(65536, total - pos)
        yield bytes(n)
        pos += n
