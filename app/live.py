"""Live control of a stream that is playing (the studio view).

A muted channel reaches the emulator that is already running, through a small file it
reads again whenever it changes (engine.mute_spec() says what goes in it). For that to
be heard soon, the stream is sent at the pace the listener plays it, plus `lead`
seconds: what the browser has buffered is what plays before the change.

The first `first` seconds go out at once (a browser wants about 1.5 s before it starts to
play). The player reports where it is (pos, playing) when it starts, pauses or plays on;
until the first report the stream counts as playing from `start_delay` seconds on.
"""
from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path
from typing import Callable, Iterator, Optional

SID = re.compile(r"[A-Za-z0-9_-]{1,40}")


class Session:
    def __init__(self, sid: str, file: Path, eng, start_delay: float = 2.0):
        self.sid, self.file, self.eng = sid, file, eng
        self.pos, self.wall, self.playing = 0.0, time.monotonic() + start_delay, True

    def played(self, now: float) -> float:
        """Seconds of the stream the player has played by `now`."""
        return self.pos + (max(0.0, now - self.wall) if self.playing else 0.0)

    def at(self, pos: float, playing: bool):
        self.pos, self.wall, self.playing = max(0.0, pos), time.monotonic(), playing

    def write(self, spec: str):
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(spec)
        os.replace(tmp, self.file)               # whole, never half-written


class Live:
    def __init__(self, root: Path, lead: float = 1.0, first: float = 2.5):
        self.root, self.lead, self.first = Path(root), lead, first
        self.sessions: dict[str, list[Session]] = {}
        self.lock = threading.Lock()
        self.n = 0

    def open(self, sid: str, eng, ids) -> Optional[Session]:
        """A session for a stream that starts now with `ids` muted; None if the sid is
        malformed or the engine cannot change its mutes while playing."""
        spec = eng.mute_spec(ids or []) if SID.fullmatch(sid or "") else None
        if spec is None:
            return None
        self.root.mkdir(parents=True, exist_ok=True)
        with self.lock:
            self.n += 1
            s = Session(sid, self.root / f"{sid}.{self.n}", eng)
            self.sessions.setdefault(sid, []).append(s)
        s.write(spec)
        return s

    def close(self, s: Session):
        with self.lock:
            lst = self.sessions.get(s.sid, [])
            if s in lst:
                lst.remove(s)
            if not lst:
                self.sessions.pop(s.sid, None)
        for f in (s.file, s.file.with_suffix(".tmp")):
            try:
                f.unlink()
            except OSError:
                pass

    def control(self, sid: str, mute=None, pos: Optional[float] = None,
                playing: Optional[bool] = None) -> bool:
        """New mutes (channel ids) and/or the player's position; False if no stream
        with that sid is playing."""
        with self.lock:
            lst = list(self.sessions.get(sid, []))
        for s in lst:
            if pos is not None:
                s.at(pos, s.playing if playing is None else playing)
            if mute is not None:
                s.write(s.eng.mute_spec(mute))
        return bool(lst)

    def pace(self, chunks: Iterator[bytes], s: Session, rate: int,
             alive: Callable[[], bool] = lambda: True) -> Iterator[bytes]:
        """The chunks (s16le stereo), each held back until the player is within `lead`
        seconds of its end (the first `first` seconds not)."""
        sent = 0.0
        for c in chunks:
            end = sent + len(c) / (4 * rate)
            while True:
                wait = end - max(self.lead + s.played(time.monotonic()), self.first)
                if wait <= 0:
                    break
                time.sleep(min(wait, 0.25))
                if not alive():
                    return
            yield c
            sent = end
