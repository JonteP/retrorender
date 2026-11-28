"""'Update ready' logic without network (python3 tests/test_updates.py)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from updates import UpdateCheck  # noqa: E402

u = UpdateCheck({}, {"commit": "abc1234"})
assert u.enabled and not u.status()["available"]
u.latest = {"commit": "abc1234", "title": "", "date": ""}
assert not u.status()["available"]                  # running the latest build
u.latest = {"commit": "def5678", "title": "Merge pull request #14", "date": ""}
assert u.status()["available"]
assert not UpdateCheck({}, {"commit": "local"}).enabled          # local runs never check
assert not UpdateCheck({"updates": {"check": False}}, {"commit": "abc1234"}).enabled
# runs, newest first: a running build after the last success means "building"
run = lambda sha, st, c=None: {"head_sha": sha + "000000", "status": st, "conclusion": c,
                               "display_title": "t", "updated_at": ""}
u = UpdateCheck({}, {"commit": "aaa1111"})
u.read_runs([run("bbb2222", "in_progress"), run("aaa1111", "completed", "success")])
st = u.status()
assert not st["available"] and st["building"]["commit"] == "bbb2222", st
u.read_runs([run("bbb2222", "completed", "success"), run("aaa1111", "completed", "success")])
st = u.status()
assert st["available"] and st["latest"]["commit"] == "bbb2222" and not st["building"], st
u.read_runs([run("ccc3333", "completed", "failure"), run("bbb2222", "completed", "success")])
assert u.status()["latest"]["commit"] == "bbb2222" and not u.status()["building"]
print("ok")
