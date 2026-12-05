"""Sequenced Nintendo GameCube/Wii music (JAudio).

Our own engine, written from the decompiled game code (zeldaret/tp, zeldaret/tww,
SMGCommunity/Petari):
- JAudio2 (Super Mario Galaxy, Twilight Princess): loose .bms files + a .baa bank archive
  (seq.py, banks.py)
- JAudio 1 (Wind Waker): sequences packed in a RARC archive (JaiSeqs.arc) + JaiInit.aaf
  with banks, samples in Banks/*.aw (seq1.py, banks1.py, rarc.py)
- JAudio 1 (Super Mario Sunshine): sequences in a raw Seqs/sequence.arc, indexed by a BARC
  chunk in mSound.aaf (shipped inside /data/nintendo.szs, a Yaz0 RARC)
render.py mixes the voices for both. The bank file is looked up next to the sequence, in
the parent folder and in sibling folders such as "Waves".
"""
from __future__ import annotations

import logging
import threading
from functools import lru_cache
from pathlib import Path
from typing import Iterator, Optional

from ..base import Engine, EngineError, TrackInfo

log = logging.getLogger("retrorender.jaudio")

try:
    import numpy  # noqa: F401
    _HAVE_NUMPY = True
except ImportError:          # pragma: no cover
    _HAVE_NUMPY = False

_bank_lock = threading.Lock()


@lru_cache(maxsize=4)
def _yoshi_tracks(path: str, mtime: float, size: int, banks_id: int, banks) -> frozenset:
    """Sunshine: sequence indexes whose track 15 is Yoshi's bongo layer (see _held_mute)."""
    from .banks1 import YOSHI_PERCUSSION
    from .render import _seq
    bits = getattr(banks, "seq_swbits", None) or []
    raw = Path(path).read_bytes()
    progs = {}
    for i, (_, off, n) in enumerate(banks.barc[1]):
        if not (0 < n and off + n <= len(raw)):
            continue
        try:
            seq = _seq(raw[off:off + n], 1, max_seconds=5, loops=1)
            seq.run()
        except Exception:                   # noqa: BLE001 - e.g. sound-effect programs
            continue
        # the instruments track 15 plays (program changes to 240+ are not instruments)
        progs[i] = {e.a for e in seq.events if e.track == "root.15" and e.kind == "prog"
                    and e.a[1] < 240}
    marked = {i for i in progs if i < len(bits) and bits[i] & YOSHI_PERCUSSION}
    bongo = set().union(*(progs[i] for i in marked)) if marked else set()
    return frozenset(i for i, p in progs.items() if i in marked or (p and p <= bongo))


def _iglob(d: Path, name: str) -> Optional[Path]:
    """A file in d whose name matches without regard to case."""
    if not d.is_dir():
        return None
    low = name.lower()
    return next((c for c in sorted(d.iterdir()) if c.name.lower() == low and c.is_file()), None)


def _aw_dir(bankfile: Path, seq: Path) -> Path:
    """Banks/ with the .aw wave archives: next to the init file, else next to the
    sequence's folder (Sunshine keeps mSound.aaf in /data/nintendo.arc, away from AudioRes)."""
    for d in (bankfile.parent, seq.parent, seq.parent.parent):
        hit = next((c for c in d.iterdir() if c.is_dir() and c.name.lower() == "banks"), None) \
            if d.is_dir() else None
        if hit:
            return hit
    return bankfile.parent / "Banks"


@lru_cache(maxsize=4)
def _bankset(bankfile: str, aw_dir: str = ""):
    p = Path(bankfile)
    aw = Path(aw_dir) if aw_dir else None
    if p.suffix.lower() == ".aaf":
        from .banks1 import BankSet1
        return BankSet1(p, aw)
    if p.suffix.lower() in (".arc", ".szs"):        # Sunshine: mSound.aaf inside nintendo.szs
        from .banks1 import BankSet1
        from .rarc import read_rarc
        files = read_rarc(p.read_bytes())
        aaf = next(d for n, d in files.items() if n.lower().rsplit("/", 1)[-1] == "msound.aaf")
        return BankSet1(aaf, aw or p.parent / "Banks")
    from .banks import BankSet
    return BankSet(p)


@lru_cache(maxsize=4)
def _archive(path: str, mtime: float):
    """Sequences in a RARC archive, in archive order: [(name, data)]."""
    from .rarc import read_rarc
    files = read_rarc(Path(path).read_bytes())
    return [(n, d) for n, d in files.items() if n.lower().endswith(".bms")]


def find_banks(seq: Path) -> Optional[Path]:
    """The bank file for a sequence (.baa, or JaiInit.aaf / mSound.aaf for JAudio 1): same
    folder, parent, or a sibling folder. Super Mario Sunshine keeps mSound.aaf inside
    /data/nintendo.szs (the game code asks for nintendo.arc), which is also accepted, next
    to AudioRes or in a data/ folder."""
    seen = []
    for d in (seq.parent, seq.parent.parent):
        seen.append(d)
        if d.is_dir():
            seen += [c for c in sorted(d.iterdir()) if c.is_dir()]
    for pattern in ("*.baa", "*.aaf"):
        for d in seen:
            hits = sorted(d.glob(pattern)) if d.is_dir() else []
            if hits:
                return hits[0]
    for d in (seq.parent, seq.parent.parent, seq.parent.parent.parent):
        for sub in (d, _iglob_dir(d, "data")):
            for name in ("nintendo.szs", "nintendo.arc"):     # .szs on the retail disc
                hit = _iglob(sub, name) if sub else None
                if hit and hit != seq:
                    return hit
    return None


def _dir_stamp(seq: Path) -> tuple:
    """mtimes of the folders find_banks looks in, so a cached answer goes stale when a
    bank file is added (Galaxy has hundreds of sequences in one folder)."""
    out = []
    for d in (seq.parent, seq.parent.parent, seq.parent.parent.parent):
        for sub in (d, _iglob_dir(d, "data")):
            try:
                out.append(sub.stat().st_mtime_ns if sub else 0)
            except OSError:
                out.append(0)
    return tuple(out)


@lru_cache(maxsize=256)
def _find_banks_cached(folder: str, stamp: tuple) -> Optional[Path]:
    return find_banks(Path(folder) / "_")


def _iglob_dir(d: Path, name: str) -> Optional[Path]:
    if not d.is_dir():
        return None
    return next((c for c in d.iterdir() if c.is_dir() and c.name.lower() == name), None)


find_baa = find_banks


STREAM_EXT = (".ast", ".brstm", ".bfstm", ".bcstm", ".dsp", ".adx", ".hca", ".txtp", ".bwav")


def streamed_twin(bms: Path) -> Optional[Path]:
    """Galaxy ships sequences next to orchestral recordings of the same piece: the
    sequence ('smg_boss07_midi_cnv') then only carries beat markers and layers the game
    plays on top of the recording ('SMG_boss07_strm.ast'). Such a sequence is not a
    track of its own."""
    import re
    base = re.sub(r"(_midi)?_cnv$", "", bms.stem.lower())
    for d in {bms.parent, bms.parent.parent}:
        if not d.is_dir():
            continue
        for f in d.iterdir():
            name = f.name.lower()
            if not name.endswith(STREAM_EXT):
                continue
            stem = name.split(".")[0]
            if stem == base or stem.startswith(base + "_"):
                return f
    return None


class JAudioEngine(Engine):
    name = "jaudio"
    extensions = (".bms", ".arc")
    insight = "sequence"

    @property
    def controls(self):
        return ({"key": "fx_send", "label": "Reverb send", "min": 0.0, "max": 1.0,
                 "step": 0.05, "default": self.fx_send},)

    def voices(self, path: Path, track: TrackInfo | None = None) -> list[str]:
        """The sequence's tracks that play notes (markers and silent tracks left out)."""
        from .render import track_names
        idx = track.index if track else 0
        data = next((d for i, _, d in self._sequences(path) if i == idx), None)
        if data is None:
            return []
        _, version = self._banks(path)
        return track_names(data, version=version, held_mute=self._held_mute(path, idx))

    probe_version = 2               # Sunshine sequence.arc (was reported empty before v0.22)

    def probe_deps(self, path: Path) -> list:
        b = _find_banks_cached(str(path.parent), _dir_stamp(path))
        return [b] if b else []

    def __init__(self, sample_rate: int = 44100, fx_send: float = 0.35):
        self.sample_rate = sample_rate
        self.fx_send = fx_send

    fast_seek = True                # render() takes track.extra["start_s"] (see stream)

    def available(self) -> bool:
        return _HAVE_NUMPY

    def _banks(self, path: Path):
        bankfile = find_banks(path)
        if bankfile is None:
            raise EngineError("no instrument banks (.baa, JaiInit.aaf, mSound.aaf or nintendo.szs) found near the sequence")
        v1 = bankfile.suffix.lower() in (".aaf", ".arc", ".szs")
        with _bank_lock:
            return _bankset(str(bankfile), str(_aw_dir(bankfile, path)) if v1 else ""), (1 if v1 else 2)

    def _held_mute(self, path: Path, index: int) -> tuple:
        """Tracks the game keeps muted at the start. Sunshine: Yoshi's bongos sit on track 15,
        unmuted only while riding Yoshi (MSBgm::setStageBgmYoshiPercussion, for music with
        the Yoshi-percussion bit). A few songs without the bit (the secret courses, the
        casino, the hot spring) carry the same bongo layer, so track 15 also stays muted
        wherever it plays an instrument that track 15 plays in the marked songs."""
        if path.suffix.lower() != ".arc":
            return ()
        try:
            banks, _ = self._banks(path)
            if not getattr(banks, "barc", None):
                return ()
            st = path.stat()
            yoshi = _yoshi_tracks(str(path), st.st_mtime, st.st_size, id(banks), banks)
        except Exception as e:
            log.debug("%s: %s", path, e)
            return ()
        return ("root.15",) if index in yoshi else ()

    def _barc(self, path: Path):
        """Sunshine: Seqs/sequence.arc is a raw blob, indexed by the BARC chunk in mSound.aaf.
        [(index, name, data)], sound-effect programs (se.*) left out."""
        try:
            banks, _ = self._banks(path)
        except Exception as e:
            log.debug("%s: %s", path, e)
            return []
        barc = getattr(banks, "barc", None)
        if not barc or barc[0].lower() != path.name.lower():
            return []
        raw = path.read_bytes()
        return [(i, n, raw[o:o + n_])
                for i, (n, o, n_) in enumerate(barc[1])
                if not n.lower().startswith("se.") and o + n_ <= len(raw)]

    def _sequences(self, path: Path):
        """[(index, name, data)] for a .bms or a sequence archive."""
        if path.suffix.lower() == ".arc":
            with open(path, "rb") as fh:
                magic = fh.read(4)
            if magic == b"RARC":
                return [(i, n, d) for i, (n, d) in enumerate(_archive(str(path), path.stat().st_mtime))]
            if magic in (b"Yaz0",):                 # e.g. nintendo.arc: not a sequence archive
                return []
            return self._barc(path)
        return [(0, path.name, path.read_bytes())]

    def probe(self, path: Path) -> list[TrackInfo]:
        from .render import analyse
        seqs = self._sequences(path)
        if not seqs:
            return []                           # some other kind of .arc
        _, version = self._banks(path)          # fail early if the banks are missing
        if path.suffix.lower() == ".bms" and streamed_twin(path):
            return []
        out = []
        for i, name, data in seqs:
            try:
                loop, end, audible = analyse(data, version=version)
            except Exception as e:              # one broken sequence must not hide the rest
                log.warning("%s/%s: %s", path.name, name, e)
                continue
            if not audible:
                # beat markers only (Galaxy *_midi_cnv) or sound-effect programs
                continue
            t = TrackInfo(index=i, title=Path(name).stem if len(seqs) > 1 else "",
                          sample_rate=self.sample_rate, extra={"jaudio": version})
            if loop and loop[1] > loop[0]:
                t.intro_s, t.loop_s = round(loop[0], 3), round(loop[1] - loop[0], 3)
            else:
                t.length_s = round(end + 1.5, 3)    # let the last notes ring out
            out.append(t)
        return out

    def _mute(self, path: Path, track: TrackInfo) -> tuple:
        """Muted tracks: the listener's choice from the studio view (track.extra['mute'],
        which then replaces the game's defaults), else the game's held mutes."""
        m = (track.extra or {}).get("mute")
        return tuple(m) if m is not None else self._held_mute(path, track.index)

    def analyse(self, path: Path, track: TrackInfo, seconds: float) -> dict:
        from .render import notes
        banks, version = self._banks(path)
        data = next((d for i, _, d in self._sequences(path) if i == track.index), None)
        if data is None:
            raise EngineError(f"sequence {track.index} not found in {path.name}")
        return notes(data, version=version, seconds=seconds, bankset=banks,
                     held_mute=self._held_mute(path, track.index))

    def mute_spec(self, ids) -> str:
        return ",".join(str(i) for i in ids or [])

    def render(self, path: Path, track: TrackInfo, frames: int) -> Iterator[bytes]:
        import numpy as np
        from ..base import MuteFile
        from .render import stream
        banks, version = self._banks(path)
        data = next((d for i, _, d in self._sequences(path) if i == track.index), None)
        if data is None:
            raise EngineError(f"sequence {track.index} not found in {path.name}")
        left = frames
        start = float((track.extra or {}).get("start_s", 0.0))
        # muted tracks: a list the stream reads at each note, changed in place while playing
        held = list(self._mute(path, track))
        live = MuteFile((track.extra or {}).get("mute_file"))
        for chunk in stream(data, banks, self.sample_rate, start + frames / self.sample_rate + 0.05,
                            fx_send=self.fx_send, version=version,
                            held_mute=held, start_s=start):
            if (m := live.changed()) is not None:
                held[:] = m
            pcm = (np.clip(chunk, -1, 1) * 32767).astype("<i2")[:left]
            left -= len(pcm)
            yield pcm.tobytes()
            if left <= 0:
                break
