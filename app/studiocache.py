"""The studio view's analyses, kept on disk, and a background job that makes them for
the whole library ahead of time, so the view (and the music, which waits for it) is
ready at once.

On disk: <meta>/_cache/studio/<hash of path and track>.json.gz, holding the analysis
and what it was made from (file size and time, play time, the app's version). A file
that changed, a new play time or a new version of the app makes it stale; it is then
made again (by the job, or when the track is played).

The job runs after each library scan: every track whose engine can analyse and that has
no current analysis, in worker processes at low priority (config: [studio]
prescan_workers, default 4; 0 turns it off). Playback and the view itself go first: a
track asked for by the view is analysed there and then, not queued."""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import pickle
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

log = logging.getLogger("studio")

class StudioCache:
    def __init__(self, root: Path | None, version: str):
        self.root = root / "_cache" / "studio" if root else None
        self.version = version
        if self.root:
            self.root.mkdir(parents=True, exist_ok=True)
        self.status = {"queued": 0, "done": 0, "errors": 0, "running": False}

    def _file(self, path: str, index: int) -> Path:
        h = hashlib.sha1(f"{path}#{index}".encode()).hexdigest()
        return self.root / h[:2] / f"{h}.json.gz"

    def _stamp(self, mtime: float, size: int, seconds: float) -> dict:
        return {"size": size, "mtime": round(mtime, 3), "seconds": seconds, "version": self.version}

    def get(self, path: str, index: int, mtime: float, size: int, seconds: float):
        """The stored analysis if it is current; None otherwise."""
        if not self.root:
            return None
        f = self._file(path, index)
        try:
            with gzip.open(f, "rt") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            return None
        if d.get("stamp") != self._stamp(mtime, size, seconds):
            return None
        return d.get("analysis")

    def has(self, path: str, index: int, mtime: float, size: int, seconds: float) -> bool:
        return self.get(path, index, mtime, size, seconds) is not None

    def put(self, path: str, index: int, mtime: float, size: int, seconds: float, analysis):
        if not self.root or analysis is None:
            return
        f = self._file(path, index)
        tmp = f.with_suffix(".tmp")
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            with gzip.open(tmp, "wt", compresslevel=5) as fh:
                json.dump({"stamp": self._stamp(mtime, size, seconds), "analysis": analysis}, fh,
                          separators=(",", ":"))
            tmp.replace(f)
        except OSError as e:
            log.debug("studio cache %s: %s", f, e)

    # --- the background job ---------------------------------------------------------
    def prescan(self, cfg: dict, jobs, workers: int):
        """Analyse every track `jobs()` yields that has no current analysis: jobs() gives
        (engine name, path, TrackInfo, play seconds) per track. In the background."""
        if not self.root or workers <= 0 or self.status["running"]:
            return
        threading.Thread(target=self._run, args=(cfg, jobs, workers), daemon=True,
                         name="studio-prescan").start()

    def _run(self, cfg, jobs, workers):
        self.status.update(running=True, done=0, errors=0, queued=0)
        t0 = time.time()
        try:
            todo = []
            for engine, path, t, seconds in jobs():
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                key = (path, t.index, st.st_mtime, st.st_size, seconds)
                if not self.has(*key):
                    todo.append((engine, t, key))
            self.status["queued"] = len(todo)
            if not todo:
                return
            log.info("analysing %d tracks ahead (%d workers)", len(todo), workers)
            # worker processes of their own (python3 studiocache.py <jobs>): the server's
            # threads are not forked, and the analyses do not hold up its requests
            procs = []
            with tempfile.TemporaryDirectory() as tmp:
                for w in range(workers):
                    part = todo[w::workers]
                    if not part:
                        continue
                    f = Path(tmp) / f"jobs{w}.pickle"
                    f.write_bytes(pickle.dumps((cfg, str(self.root.parent.parent), self.version, part)))
                    procs.append(subprocess.Popen(
                        [sys.executable, str(Path(__file__).resolve()), str(f)],
                        cwd=str(Path(__file__).resolve().parent), stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL, text=True,
                        preexec_fn=lambda: os.nice(15)))
                readers = [threading.Thread(target=self._follow, args=(p,), daemon=True) for p in procs]
                for r in readers:
                    r.start()
                for r in readers:
                    r.join()
                for p in procs:
                    p.wait()
            log.info("%d tracks analysed in %.0f s (%d failed)", self.status["done"],
                     time.time() - t0, self.status["errors"])
        except Exception as e:                  # noqa: BLE001
            log.warning("prescan: %s", e)
        finally:
            self.status["running"] = False

    def _follow(self, proc):
        for line in proc.stdout:
            if line.startswith("ok"):
                self.status["done"] += 1
            elif line.startswith("error"):
                self.status["done"] += 1
                self.status["errors"] += 1


def _worker(jobfile: str):
    """A worker process: analyses its share of the tracks and stores them, one line of
    progress ("ok" / "error") per track."""
    cfg, root, version, jobs = pickle.loads(Path(jobfile).read_bytes())
    from engines import Registry
    reg = Registry(cfg)
    cache = StudioCache(Path(root), version)
    engines = {e.name: e for e in reg.engines}
    for engine, t, key in jobs:
        try:
            eng = engines.get(engine)
            d = eng.analyse(Path(key[0]), t, key[4]) if eng and getattr(eng, "analyse", None) else None
            if d is not None:
                cache.put(*key, d)
            print("ok", flush=True)
        except Exception:                       # noqa: BLE001 - the next one
            print("error", flush=True)


if __name__ == "__main__":
    _worker(sys.argv[1])
