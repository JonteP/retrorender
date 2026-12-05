"""The studio analyses kept on disk: python3 tests/test_studiocache.py"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from studiocache import StudioCache  # noqa: E402

root = Path(tempfile.mkdtemp())
c = StudioCache(root, "1.0")
key = ("/lib/a.vgm", 0, 1700000000.123456, 1234, 90.0)
assert c.get(*key) is None
c.put(*key, {"notes": [[0, 0.5, 1.0, 60, 100, 0]]})
assert c.get(*key) == {"notes": [[0, 0.5, 1.0, 60, 100, 0]]}
assert c.get("/lib/a.vgm", 1, *key[2:]) is None                      # another track
assert c.get("/lib/a.vgm", 0, key[2] + 5, 1234, 90.0) is None         # the file changed
assert c.get("/lib/a.vgm", 0, key[2], 1234, 120.0) is None            # another play time
assert StudioCache(root, "1.1").get(*key) is None                     # a newer app
assert StudioCache(None, "1.0").get(*key) is None                     # no meta folder
print("studio cache: ok")
