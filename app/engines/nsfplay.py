"""NES music (NSF/NSFe) through NSFPlay's emulation (nsf2wav from NSFPlay's contrib).

NSFPlay is the reference NES player: the APU's non-linear mixing, the triangle/noise/DMC
quirks and the expansion chips (VRC6, VRC7, FDS, MMC5, N163, Sunsoft 5B) as measured on
hardware. Track lists, titles and lengths still come from libgme's reading of the file
(and the playlists next to it), which uses the same numbering (NSFe playlist order).
"""
from __future__ import annotations

import math
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Iterator, Optional

from .base import Engine, EngineError, TrackInfo, small_pipe


class NsfplayEngine(Engine):
    name = "nsfplay"
    extensions = (".nsf", ".nsfe")
    insight = "audio"

    def __init__(self, sample_rate: int = 44100, cli: str = "nsf2wav", prober: Optional[Engine] = None):
        self.sample_rate = sample_rate
        self.cli = shutil.which(cli) or (cli if Path(cli).is_file() else None)
        self.prober = prober            # libgme: track list and tags

    def available(self) -> bool:
        return bool(self.cli and self.prober and self.prober.available())

    def probe(self, path: Path) -> list[TrackInfo]:
        return self.prober.probe(path)

    def analyse(self, path: Path, track: TrackInfo, seconds: float):
        """Channels and notes for the studio view: nsf2wav plays the track (at a low
        sample rate, without keeping the sound) and logs the sound chips' register
        writes, which engines/neslog.py reads."""
        from .neslog import analyse
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "writes.log"
            env = dict(os.environ, NSF2WAV_LOG=str(log))
            r = subprocess.run(
                [self.cli, "--quiet", f"--track={track.index + 1}", f"--length_ms={math.ceil(seconds * 1000)}",
                 "--fade_ms=0", "--samplerate=2000", "--channels=1", str(path), "/dev/null"],
                capture_output=True, env=env, timeout=120)
            if not log.is_file():
                raise EngineError(f"nsf2wav: {r.stderr.decode('utf-8', 'replace').strip()[:300] or 'no register log'}")
            return analyse(log.read_text(errors="replace"), path, seconds)

    def mute_spec(self, ids) -> str:
        from .neslog import mask
        return str(mask(ids))

    def render(self, path: Path, track: TrackInfo, frames: int) -> Iterator[bytes]:
        ms = math.ceil(frames * 1000 / self.sample_rate) + 50
        env = dict(os.environ)
        from .neslog import mask
        m = mask((track.extra or {}).get("mute"))
        if m:
            env["NSF2WAV_MASK"] = str(m)             # channels muted in the studio view
        if (track.extra or {}).get("mute_file"):
            env["NSF2WAV_MASK_FILE"] = track.extra["mute_file"]     # changed while playing
        p = subprocess.Popen(
            [self.cli, "--quiet", f"--track={track.index + 1}", f"--length_ms={ms}", "--fade_ms=0",
             f"--samplerate={self.sample_rate}", "--channels=2", str(path), "/dev/stdout"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        if (track.extra or {}).get("mute_file"):
            small_pipe(p.stdout)
        try:
            head = p.stdout.read(44)                # nsf2wav writes a plain 44-byte header
            if len(head) < 44 or head[:4] != b"RIFF":
                err = p.stderr.read().decode("utf-8", "replace").strip()
                raise EngineError(f"nsf2wav: {err[:300] or 'no audio'}")
            left = frames * 4
            while left > 0:
                b = p.stdout.read(min(16384, left))
                if not b:
                    break
                yield b
                left -= len(b)
        finally:
            if p.poll() is None:
                p.kill()
            p.wait()
