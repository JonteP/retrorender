"""NSF through NSFPlay (python3 tests/test_nsfplay.py; renders only where nsf2wav is)."""
import shutil
import struct
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from engines import Registry  # noqa: E402
from engines.base import TrackInfo  # noqa: E402
from engines.nsfplay import NsfplayEngine  # noqa: E402


def nsf() -> bytes:
    """Two songs; init starts a square wave on pulse 1, play does nothing."""
    code = bytearray(0x40)
    init = bytes([0xA9, 0x0F, 0x8D, 0x15, 0x40, 0xA9, 0xBF, 0x8D, 0x00, 0x40,
                  0xA9, 0xFD, 0x8D, 0x02, 0x40, 0xA9, 0x00, 0x8D, 0x03, 0x40, 0x60])
    code[:len(init)] = init
    code[0x20] = 0x60
    h = bytearray(0x80)
    h[0:5], h[5], h[6], h[7] = b"NESM\x1a", 1, 2, 1
    struct.pack_into("<HHH", h, 8, 0x8000, 0x8000, 0x8020)
    struct.pack_into("<H", h, 0x6E, 16639)
    struct.pack_into("<H", h, 0x78, 19997)
    return bytes(h) + bytes(code)


with tempfile.TemporaryDirectory() as tmp:
    f = Path(tmp) / "t.nsf"
    f.write_bytes(nsf())
    reg = Registry({})
    eng = NsfplayEngine(44100, cli=shutil.which("nsf2wav") or "nsf2wav-missing", prober=reg.gme)
    if eng.available():
        out = b"".join(eng.render(f, TrackInfo(index=0, title=""), 44100))
        assert len(out) == 44100 * 4, len(out)
        assert max(abs(x) for x in struct.unpack(f"<{len(out) // 2}h", out)) > 1000
        print("ok: nsfplay renders")
    # without nsf2wav, NSF stays with libgme
    if not shutil.which("nsf2wav") and reg.gme.available():
        assert reg.for_path(f) is reg.by_ext[".nsf"] and reg.by_ext[".nsf"].name in ("gme",)
print("ok")
