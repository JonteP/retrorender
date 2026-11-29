"""Loudness normalisation (ReplayGain 2 style).

Tracks are measured on request (an album, or the whole library), never on their own:
each track is rendered once as it is played (same length, loops and fade) and fed to
ffmpeg's EBU R128 meter (integrated loudness, true peak). The results live in the
catalog, keyed by file, subtrack, size and mtime. Playback then applies a fixed gain
towards REFERENCE_LUFS, per track or per album, held low enough that the true peak stays
under PEAK_CEILING_DB, so no limiter is needed and the dynamics are left alone.
"""
from __future__ import annotations

import logging
import math
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from typing import Callable, Iterator, Optional

log = logging.getLogger("gain")

REFERENCE_LUFS = -18.0          # ReplayGain 2 reference level
PEAK_CEILING_DB = -1.0          # true peak after the gain stays below this
SILENT_LUFS = -69.0             # ebur128 reports -70 for silence: no gain then
MODES = ("off", "track", "album")

SCHEMA = """
CREATE TABLE IF NOT EXISTS loudness (
    path   TEXT NOT NULL,
    sub    INTEGER NOT NULL,
    size   INTEGER NOT NULL,
    mtime  REAL NOT NULL,
    lufs   REAL NOT NULL,        -- integrated loudness
    peak   REAL NOT NULL,        -- true peak, dBTP
    secs   REAL NOT NULL,        -- measured length (weights the album value)
    PRIMARY KEY (path, sub)
);
"""


def measure(pcm: Iterator[bytes], rate: int, ffmpeg: Optional[str] = None) -> tuple[float, float]:
    """(integrated LUFS, true peak dBTP) of s16le stereo PCM."""
    ff = ffmpeg or shutil.which("ffmpeg")
    if not ff:
        raise RuntimeError("ffmpeg is missing")
    proc = subprocess.Popen(
        [ff, "-nostats", "-hide_banner", "-f", "s16le", "-ar", str(rate), "-ac", "2", "-i", "pipe:0",
         "-af", "ebur128=peak=true", "-f", "null", "-"],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    err = []
    reader = threading.Thread(target=lambda: err.append(proc.stderr.read()), daemon=True)
    reader.start()
    try:
        for c in pcm:
            proc.stdin.write(c)
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        proc.wait()
        reader.join()
    return parse_ebur128((err[0] if err else b"").decode("utf-8", "replace"))


def parse_ebur128(text: str) -> tuple[float, float]:
    """The summary at the end of ffmpeg's ebur128 output."""
    summary = text[text.rfind("Summary:"):] if "Summary:" in text else text
    i = re.search(r"\bI:\s*(-?[\d.]+|-inf)\s*LUFS", summary)
    p = re.search(r"Peak:\s*(-?[\d.]+|-inf)\s*dBFS", summary)
    if not i:
        raise RuntimeError("no loudness in ffmpeg's output")
    val = lambda m: -math.inf if m.group(1) == "-inf" else float(m.group(1))   # noqa: E731
    return val(i), (val(p) if p else 0.0)


def gain_db(lufs: float, peak: float) -> float:
    """The gain for a measured loudness: towards the reference, capped by the peak."""
    if lufs <= SILENT_LUFS:
        return 0.0
    return round(min(REFERENCE_LUFS - lufs, PEAK_CEILING_DB - peak), 2)


def album_value(rows: list[tuple[float, float, float]]) -> Optional[tuple[float, float]]:
    """Album loudness from its tracks [(lufs, peak, secs)]: the energy mean weighted by
    length (silent tracks left out), and the highest peak."""
    rows = [r for r in rows if r[0] > SILENT_LUFS and r[2] > 0]
    if not rows:
        return None
    tot = sum(s for _, _, s in rows)
    energy = sum(s * 10 ** (lufs / 10) for lufs, _, s in rows) / tot
    return 10 * math.log10(energy), max(p for _, p, _ in rows)


def apply(chunks: Iterator[bytes], db: float) -> Iterator[bytes]:
    """s16le PCM scaled by a fixed gain (clipped at full scale, which the peak cap keeps
    from happening)."""
    if abs(db) < 0.01:
        yield from chunks
        return
    import numpy as np
    k = 10 ** (db / 20)
    rest = b""
    for c in chunks:
        c = rest + c
        cut = len(c) - len(c) % 2
        c, rest = c[:cut], c[cut:]
        if c:
            a = np.frombuffer(c, "<i2").astype(np.float32) * k
            yield np.clip(np.rint(a), -32768, 32767).astype("<i2").tobytes()
    if rest:
        yield rest


class Gain:
    """Measured loudness and the queue of albums to measure."""

    def __init__(self, cat, lib, render_pcm: Callable, rate: int, mode: Callable[[], str]):
        """render_pcm(song) -> iterator of s16le stereo chunks, as the song is played."""
        self.cat, self.lib, self.render_pcm, self.rate, self.mode = cat, lib, render_pcm, rate, mode
        self.enabled = bool(cat and cat.enabled)
        self._lock = threading.Lock()
        self._queue: deque = deque()
        self._wake = threading.Event()
        self.current = None             # {"album": id, "name", "done", "total"}
        self.errors = 0
        self.last_error = ""
        self.cancel = False
        self._dirs: dict = {}           # imported folder -> give up after this time
        if self.enabled:
            with cat._lock:
                cat.db.executescript(SCHEMA)
                cat.db.commit()
            threading.Thread(target=self._worker, daemon=True, name="gain").start()

    # --- stored values ----------------------------------------------------------------
    def _rows(self, songs) -> dict:
        """{song id: (lufs, peak, secs)} for songs measured in their current version."""
        if not self.enabled or not songs:
            return {}
        out = {}
        with self.cat._lock:
            for s in songs:
                r = self.cat.db.execute(
                    "SELECT size, mtime, lufs, peak, secs FROM loudness WHERE path=? AND sub=?",
                    (s.rel, s.sub)).fetchone()
                if r and self._current(s, r[0], r[1]):
                    out[s.id] = (r[2], r[3], r[4])
        return out

    def _stat(self, s):
        try:
            st = (self.lib.root / s.rel).stat()
            return st.st_size, st.st_mtime
        except OSError:
            return None

    def _current(self, s, size, mtime) -> bool:
        st = self._stat(s)
        return bool(st) and st[0] == size and abs(st[1] - mtime) < 1e-3

    def _songs(self, al) -> list:
        ix = self.lib.index
        return [ix.songs[i] for i in al.songs if i in ix.songs]

    def album_state(self, al) -> dict:
        songs = self._songs(al)
        rows = self._rows(songs)
        busy = any(x[0] == al.id for x in list(self._queue)) or (self.current or {}).get("album") == al.id
        d = {"measured": len(rows), "tracks": len(songs), "busy": busy,
             "progress": self.current if busy and self.current and self.current["album"] == al.id else None}
        av = album_value(list(rows.values())) if rows and len(rows) == len(songs) else None
        if av:
            d["album_gain_db"] = gain_db(*av)
            d["album_lufs"] = round(av[0], 1)
        return d

    def song_gain(self, song) -> float:
        """The gain to play a song with under the current mode (0 if not measured)."""
        mode = self.mode()
        if mode not in ("track", "album") or not self.enabled:
            return 0.0
        if mode == "album":
            al = self.lib.index.albums.get(song.album_id)
            if al:
                songs = self._songs(al)
                rows = self._rows(songs)
                if songs and len(rows) == len(songs):
                    av = album_value(list(rows.values()))
                    if av:
                        return gain_db(*av)
        r = self._rows([song]).get(song.id)
        return gain_db(r[0], r[1]) if r else 0.0

    # --- measuring --------------------------------------------------------------------
    def enqueue(self, album_ids: list[str], again: bool = False):
        with self._lock:
            for a in album_ids:
                if all(x[0] != a for x in self._queue) and (self.current or {}).get("album") != a:
                    self._queue.append((a, again))
            self.cancel = False
        self._wake.set()

    def enqueue_all(self):
        """Every album that has tracks without a current measurement."""
        todo = []
        for al in list(self.lib.index.albums.values()):
            songs = self._songs(al)
            if len(self._rows(songs)) < len(songs):
                todo.append(al.id)
        self.enqueue(todo)
        return len(todo)

    def enqueue_dir(self, rel: str):
        """Measure the albums in a folder just added to the library, once the scan has
        found them (tried for ten minutes)."""
        with self._lock:
            self._dirs[rel.rstrip("/")] = time.time() + 600
        self._wake.set()

    def _take_dirs(self):
        with self._lock:
            dirs = dict(self._dirs)
        if not dirs:
            return
        ix = self.lib.index
        found: dict = {d: [] for d in dirs}
        for al in list(ix.albums.values()):
            s = ix.songs.get(al.songs[0]) if al.songs else None
            for d in dirs:
                if s and s.rel.startswith(d + "/"):
                    found[d].append(al.id)
        now = time.time()
        with self._lock:
            for d, ids in found.items():
                if ids or dirs[d] < now:
                    self._dirs.pop(d, None)
        ids = sorted({a for v in found.values() for a in v})
        if ids:
            self.enqueue(ids)

    def stop(self):
        with self._lock:
            self._queue.clear()
            self.cancel = True

    def status(self) -> dict:
        return {"enabled": self.enabled, "mode": self.mode(), "queued": len(self._queue),
                "current": self.current, "errors": self.errors, "last_error": self.last_error,
                "reference_lufs": REFERENCE_LUFS}

    def _worker(self):
        while True:
            self._wake.wait(5)
            self._wake.clear()
            try:
                self._take_dirs()
            except Exception as e:          # noqa: BLE001
                log.debug("imported folders: %s", e)
            while True:
                with self._lock:
                    if not self._queue:
                        break
                    aid, again = self._queue.popleft()
                    # busy from the moment it leaves the queue
                    self.current = {"album": aid, "name": "", "done": 0, "total": 0}
                al = self.lib.index.albums.get(aid)
                if al is None:
                    self.current = None
                    continue
                try:
                    self._measure_album(al, again)
                except Exception as e:      # noqa: BLE001 - one album must not stop the rest
                    log.warning("measuring %s: %s", al.name, e)
                finally:
                    self.current = None

    def _measure_album(self, al, again: bool):
        songs = self._songs(al)
        have = {} if again else self._rows(songs)
        todo = [s for s in songs if s.id not in have]
        self.current = {"album": al.id, "name": al.name, "done": len(songs) - len(todo),
                        "total": len(songs)}
        for s in todo:
            if self.cancel:
                return
            st = self._stat(s)
            if not st:
                continue
            t0 = time.time()
            try:
                lufs, peak = measure(self.render_pcm(s), self.rate)
            except Exception as e:          # noqa: BLE001 - e.g. a missing BIOS
                self.errors += 1
                self.last_error = f"{s.title}: {e}"
                log.warning("loudness of %s/%d: %s", s.rel, s.sub, e)
                continue
            if self.cancel:
                return
            with self.cat._lock:
                self.cat.db.execute(
                    "INSERT OR REPLACE INTO loudness VALUES (?,?,?,?,?,?,?)",
                    (s.rel, s.sub, st[0], st[1], lufs if lufs > -math.inf else -70.0,
                     peak if peak > -math.inf else -70.0, float(s.duration or 0)))
                self.cat.db.commit()
            self.current = dict(self.current, done=self.current["done"] + 1)
            log.info("loudness %s: %.1f LUFS, peak %.1f dBTP (%.0f s)", s.title, lufs, peak,
                     time.time() - t0)
