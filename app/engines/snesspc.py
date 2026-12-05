"""SNES music (SPC) through blargg's SPC emulator: our spc2wav (tools/spc2wav), built from
Game_Music_Emu's sources at a pinned commit. The same emulation libgme uses, but run by
us: the SNES's output filter can be switched on (gme's "accuracy" mode for SPC), voices
muted, and the S-DSP's register writes logged for the studio view (engines/spclog.py).
Track info (ID666 tags, lengths, fades) still comes from libgme's reading of the file.
"""
from __future__ import annotations

import math
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Iterator, Optional

from .base import Engine, EngineError, TrackInfo, small_pipe


class SpcEngine(Engine):
    name = "snes_spc"
    extensions = (".spc",)
    insight = "voices"
    probe_version = 2               # as libgme's: tagged lengths include their fade

    def __init__(self, sample_rate: int = 44100, cli: str = "spc2wav", prober: Optional[Engine] = None,
                 filter: bool = True):
        self.sample_rate = sample_rate
        self.cli = shutil.which(cli) or (cli if Path(cli).is_file() else None)
        self.prober = prober            # libgme: tags and lengths
        self.filter = filter

    def available(self) -> bool:
        return bool(self.cli and self.prober and self.prober.available())

    def probe(self, path: Path) -> list[TrackInfo]:
        return self.prober.probe(path)

    def voices(self, path: Path, track: TrackInfo | None = None) -> list[str]:
        return [f"Voice {v + 1}" for v in range(8)]

    def analyse(self, path: Path, track: TrackInfo, seconds: float):
        """Channels and notes for the studio view: spc2wav runs the SPC (no audio) and
        logs the S-DSP's register writes, which engines/spclog.py reads."""
        from .spclog import analyse
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "writes.log"
            r = subprocess.run([self.cli, f"--log={log}", f"--seconds={math.ceil(seconds)}", str(path)],
                               capture_output=True, timeout=120)
            if r.returncode or not log.is_file():
                raise EngineError(f"spc2wav: {r.stderr.decode('utf-8', 'replace').strip()[:300] or 'no register log'}")
            return analyse(log.read_text(errors="replace"), path, seconds)

    def mute_spec(self, ids) -> str:
        from .spclog import mask
        return str(mask(ids))

    def render(self, path: Path, track: TrackInfo, frames: int) -> Iterator[bytes]:
        from .spclog import mask
        args = [self.cli, f"--seconds={frames / self.sample_rate + 0.05:.3f}", f"--rate={self.sample_rate}"]
        m = mask((track.extra or {}).get("mute"))
        if m:
            args.append(f"--mask={m}")              # voices muted in the studio view
        if (track.extra or {}).get("mute_file"):
            args.append(f"--mute-file={track.extra['mute_file']}")     # changed while playing
        if self.filter:
            args.append("--filter")
        p = subprocess.Popen(args + [str(path), "-"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if (track.extra or {}).get("mute_file"):
            small_pipe(p.stdout)
        try:
            head = p.stdout.read(44)
            if len(head) < 44 or head[:4] != b"RIFF":
                err = p.stderr.read().decode("utf-8", "replace").strip()
                raise EngineError(f"spc2wav: {err[:300] or 'no audio'}")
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
