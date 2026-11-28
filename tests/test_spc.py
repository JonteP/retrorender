"""SPC length + fade from the ID666 tag, and seeking (python3 tests/test_spc.py)."""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from engines.gme import GmeEngine, _spc_fade  # noqa: E402
from policy import BUILTIN, plan, shape, skip_frames  # noqa: E402


def spc(length: bytes, fade: bytes) -> bytes:
    d = bytearray(0x10200)
    d[0:33] = b"SNES-SPC700 Sound File Data v0.30"
    d[0x21:0x23], d[0x23], d[0x24] = b"\x1a\x1a", 26, 30
    d[0x2E:0x33], d[0x4E:0x52] = b"Song1", b"Game"
    d[0xA9:0xAC], d[0xAC:0xAC + len(fade)] = length, fade
    return bytes(d)


tmp = Path(tempfile.mkdtemp())
(tmp / "a.spc").write_bytes(spc(b"060", b"10000"))
(tmp / "b.spc").write_bytes(spc(b"060", b""))
assert _spc_fade(tmp / "a.spc") == 10.0 and _spc_fade(tmp / "b.spc") is None
eng = GmeEngine(44100)
if eng.available():
    t = eng.probe(tmp / "a.spc")[0]
    p = plan(t, dict(BUILTIN))
    assert (p.seconds, p.fade_s) == (70.0, 10.0), p          # play 60 s, then fade over 10
    t = eng.probe(tmp / "b.spc")[0]
    assert plan(t, dict(BUILTIN)).fade_s == 8.0               # no fade in the tag: 8 s
else:
    print("libgme missing: skipped the engine part")

# seeking drops frames before shaping; the result is still exactly the asked length
chunks = [bytes([i]) * 4 * 100 for i in range(10)]           # 1000 frames, 100 per chunk
out = b"".join(shape(skip_frames(iter(chunks), 250), 750, 0))
assert len(out) == 3000 and out[:4] == bytes([2]) * 4 and out[200:204] == bytes([3]) * 4
# results stored before the fade was added are measured again: the cache key carries the
# engine's probe_version
from catalog import Catalog  # noqa: E402
assert GmeEngine.probe_version >= 2
cat = Catalog(tmp / "c.sqlite")
cat.put_probe("a.spc", 1, 1.0, "gme", [], [])
assert cat.get_probe("a.spc", 1, 1.0, "gme") == [] and cat.get_probe("a.spc", 1, 1.0, "gme@2") is None
print("spc: ok")
