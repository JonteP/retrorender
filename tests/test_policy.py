"""Play-time policy and album.toml playback edits (python3 tests/test_policy.py)."""
import sys
import tempfile
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from engines.base import TrackInfo  # noqa: E402
from policy import defaults, kind, plan, settings_for  # noqa: E402
from meta import MetaStore  # noqa: E402

loop = TrackInfo(index=0, title="", intro_s=5.0, loop_s=30.0)
faded = TrackInfo(index=0, title="", length_s=70.0, extra={"fade_at_end": True, "fade_s": 10.0})
jingle = TrackInfo(index=0, title="", length_s=4.0)
unknown = TrackInfo(index=0, title="")
assert [kind(t) for t in (loop, faded, jingle, unknown)] == ["loop", "fade", "fixed", "unknown"]

s = settings_for({}, "gme", ".nsf", {})
assert plan(loop, s).seconds == 65 and plan(jingle, s).seconds == 4
# fixed length: looping music and unknown lengths play that long, jingles stay as they are
s = settings_for({}, "gme", ".nsf", {}, user={"fixed_s": 120, "fade_s": 6})
assert [plan(t, s).seconds for t in (loop, faded, jingle, unknown)] == [120, 120, 4, 120]
assert plan(loop, s).fade_s == 6
# the Settings page sits after config.toml's [defaults], before engine/ext/album/track
cfg = {"defaults": {"loops": 3}, "engine": {"gme": {"loops": 1}}}
assert settings_for(cfg, "gme", ".nsf", {}, user={"loops": 4})["loops"] == 1
assert settings_for(cfg, "x", ".y", {}, user={"loops": 4})["loops"] == 4
assert settings_for(cfg, "x", ".y", {}, layers=[{"fixed_s": 90}, {"fixed_s": 0}], user={})["fixed_s"] == 0
assert defaults(cfg, {"fade_s": 3}) == {"loops": 3, "fixed_s": 0, "min_s": 30, "max_s": 600,
                                         "default_s": 180, "fade_s": 3}

with tempfile.TemporaryDirectory() as tmp:
    ms = MetaStore(Path(tmp), Path(tmp))
    p = ms.path_for("dir:g")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('[album]\ntitle = "Game"\n\n[[track]]\nfile = "a.nsf"\nsub = 1\ntitle = "One"\n'
                 'fade_s = 10\n', "utf-8")
    assert ms.set_album_values("dir:g", {"fixed_s": 90, "fade_s": 5})
    assert ms.set_track_values("dir:g", [("a.nsf", 1, 2, {"loops": 3, "fade_s": None})], edited=True)
    d = tomllib.loads(p.read_text("utf-8"))
    assert d["album"] == {"title": "Game", "fixed_s": 90, "fade_s": 5}, d
    assert d["track"][0] == {"file": "a.nsf", "sub": 1, "title": "One", "loops": 3}, d
    assert ms.set_album_values("dir:g", {"fixed_s": None, "fade_s": None})
    assert tomllib.loads(p.read_text("utf-8"))["album"] == {"title": "Game"}
print("ok")

# seeking in a looping track: a start in a later pass is taken in the first one
from policy import loop_lead  # noqa: E402
assert loop_lead(5 * 100, 10.0, 60.0, 100) == 500               # in the intro
assert loop_lead(65 * 100, 10.0, 60.0, 100) == 6500             # in the first pass
assert loop_lead(77 * 100, 10.0, 60.0, 100) == 1700             # second pass: 17 s in
assert loop_lead(197 * 100, 10.0, 60.0, 100) == 1700            # fourth pass
assert loop_lead(77 * 100, 10.0, None, 100) == 7700             # no loop
print("loop seek: ok")
