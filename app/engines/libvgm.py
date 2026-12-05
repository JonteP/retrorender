"""libvgm via the vgm2wav tool: VGM/VGZ/S98/DRO with almost every sound chip.

vgm2wav runs as a subprocess. Its arguments are a template in config.toml
([engines] vgm2wav_args) so they can be adjusted without a rebuild. Placeholders:
{in} input file, {loops} number of loops, {rate} sample rate.
The output (WAV on stdout) is read as it comes: 16-bit stereo at our rate. (Through ffmpeg it
ran some seconds ahead of what was sent, so a live mute came late.)
"""
from __future__ import annotations

import math
import os
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path
from typing import Iterator

from . import vgmfile
from .base import Engine, EngineError, TrackInfo, small_pipe

DEFAULT_ARGS = ["--loops={loops}", "--samplerate={rate}", "{in}", "-"]
# The most exact core per chip (passed to our patched vgm2wav as VGM2WAV_CORES): Nuked
# OPN2 (YM2612 as in the first Mega Drive, with its DAC distortion), Nuked OPM, OPLL, OPL3.
# Game Boy (SameBoy) and NES (NSFPlay) are already libvgm's defaults.
DEFAULT_CORES = "YM2612=NUKE,YM2151=NUKE,YM2413=NUKE,YM3812=NUKE,YMF262=NUKE"


def wav_format(f):
    """Read a WAV header up to its sound: (channels, rate, bits), or None if it is not one."""
    head = f.read(12)
    if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return None
    fmt = None
    while True:
        ch = f.read(8)
        if len(ch) < 8:
            return None
        cid, size = ch[:4], struct.unpack("<I", ch[4:])[0]
        if cid == b"data":
            return fmt
        body = f.read(size + (size & 1))
        if cid == b"fmt " and len(body) >= 16:
            _, chans, rate, _, _, bits = struct.unpack("<HHIIHH", body[:16])
            fmt = (chans, rate, bits)


def mute_env(ids, cores: str = "") -> str:
    """Studio channel ids ("SN76496.0.2": chip, instance, channel) -> our vgm2wav's
    VGM2WAV_MUTE ("SN76496.0=4"), one bit mask per chip. Channels of a chip's linked
    SSG ("YM2203.0.S1") go in a second mask after a slash ("YM2203.0=0/2"). An OPL's
    rhythm sounds ("YM3812.0.R0"-"R4") sit after its channels: from bit 18 in the OPL3
    cores (YMF262, and the YM3812 on Nuked OPL3), from bit 9 in the others."""
    masks: dict = {}
    for cid in ids or []:
        try:
            chip, inst, ch = str(cid).rsplit(".", 2)
            k = f"{chip}.{int(inst)}"
            m = masks.setdefault(k, [0, 0])
            if ch[:1] == "S":
                m[1] |= 1 << int(ch[1:])
            elif ch[:1] == "R":
                opl3 = chip == "YMF262" or (chip == "YM3812" and "YM3812=NUKE" in cores.upper())
                m[0] |= 1 << ((18 if opl3 else 9) + int(ch[1:]))
            else:
                m[0] |= 1 << int(ch)
        except ValueError:
            continue
    return ",".join(f"{k}={a}/{b}" if b else f"{k}={a}" for k, (a, b) in masks.items())


class LibvgmEngine(Engine):
    name = "libvgm"
    extensions = (".vgm", ".vgz", ".s98", ".dro")
    loop_seek = True                # a loop plays the same data again (server: seeking)

    def __init__(self, sample_rate: int = 44100, cli: str = "vgm2wav",
                 args: list[str] | None = None,
                 cores: str | None = None, meta_dir: str | None = None):
        self.sample_rate = sample_rate
        # sample ROMs a chip needs and no VGM carries (the OPL4's yrw801.rom): vgm2wav
        # opens them from its working folder, which is the first of these that exists
        self.rom_dirs = [Path(meta_dir) / "roms", Path(meta_dir) / "bios"] if meta_dir else []
        self.cores = DEFAULT_CORES if cores is None else cores
        self.cli = shutil.which(cli)
        self.args = args or DEFAULT_ARGS

    insight = "registers"

    def available(self) -> bool:
        return bool(self.cli)

    def voices(self, path: Path, track: TrackInfo | None = None) -> list[str]:
        """The sound chips (vgm2wav gives no per-voice access)."""
        if path.suffix.lower() not in (".vgm", ".vgz"):
            return []
        return list(vgmfile.parse(path).chips)

    def selftest(self) -> str:
        """First lines of vgm2wav's help text, so the flags can be checked via /health."""
        try:
            r = subprocess.run([self.cli, "--help"], capture_output=True, text=True, timeout=5)
            txt = (r.stdout + r.stderr).strip().splitlines()
            return "\n".join(txt[:25])
        except Exception as e:
            return f"could not run vgm2wav: {e}"

    def probe(self, path: Path) -> list[TrackInfo]:
        if path.suffix.lower() not in (".vgm", ".vgz"):
            # S98/DRO: no header parser of our own yet, length left unknown
            return [TrackInfo(index=0, title=path.stem, sample_rate=self.sample_rate)]
        h = vgmfile.parse(path)
        t = h.tags
        return [TrackInfo(
            index=0, title=t.get("title") or path.stem, author=t.get("author", ""),
            game=t.get("game", ""), system=t.get("system", ""),
            length_s=None if h.loop_s else (h.total_s or None),
            intro_s=h.intro_s, loop_s=h.loop_s, sample_rate=self.sample_rate,
            extra={"chips": h.chips, "date": t.get("date", "")})]

    def analyse(self, path: Path, track: TrackInfo, seconds: float):
        """Channels and notes read from the VGM log (engines/vgmlog.py); None for chips
        without a decoder yet."""
        from .vgmlog import analyse
        return analyse(path, seconds, self.rom_dirs)

    def mute_spec(self, ids) -> str:
        return mute_env(ids, self.cores)

    def render(self, path: Path, track: TrackInfo, frames: int) -> Iterator[bytes]:
        want = frames / self.sample_rate
        loops = 1
        if track.loop_s:
            loops = max(1, math.ceil((want - (track.intro_s or 0)) / track.loop_s) + 1)
        args = [a.format(**{"in": str(Path(path).resolve()), "loops": loops, "rate": self.sample_rate})
                for a in self.args]
        cwd = next((str(d) for d in self.rom_dirs if d.is_dir()), None)
        env = dict(os.environ, VGM2WAV_CORES=self.cores)
        mute = mute_env((track.extra or {}).get("mute"), self.cores)
        if mute:
            env["VGM2WAV_MUTE"] = mute
        if (track.extra or {}).get("mute_file"):
            env["VGM2WAV_MUTE_FILE"] = track.extra["mute_file"]     # changed while playing
        # stderr to a file: vgm2wav notes every mute change there, a pipe could fill up
        err = tempfile.TemporaryFile()
        p = subprocess.Popen([self.cli, *args], stdout=subprocess.PIPE, stderr=err, env=env, cwd=cwd)
        if (track.extra or {}).get("mute_file"):
            small_pipe(p.stdout)
        try:
            fmt = wav_format(p.stdout)
            if fmt is None:
                err.seek(0)
                raise EngineError(f"vgm2wav produced no audio: {err.read().decode('utf-8', 'replace').strip()[:300]}")
            if fmt != (2, self.sample_rate, 16):
                raise EngineError(f"vgm2wav gave {fmt} (channels, rate, bits), not 16-bit stereo "
                                  f"at {self.sample_rate} Hz: check vgm2wav_args")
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
            err.close()
