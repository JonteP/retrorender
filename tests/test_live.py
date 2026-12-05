"""Live mutes and the paced stream (python3 tests/test_live.py)."""
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from engines.base import Engine, MuteFile  # noqa: E402
from engines.libvgm import LibvgmEngine  # noqa: E402
from engines.nsfplay import NsfplayEngine  # noqa: E402
from engines.snesspc import SpcEngine  # noqa: E402
from live import Live  # noqa: E402


class Fake(Engine):
    name = "fake"

    def mute_spec(self, ids):
        return ",".join(ids or [])


with tempfile.TemporaryDirectory() as tmp:
    live = Live(Path(tmp) / "live", lead=0.2, first=0.0)

    # engines without live muting, and malformed ids, get no session
    assert live.open("abc", Engine(), ["x"]) is None
    assert live.open("../x", Fake(), []) is None

    s = live.open("abc", Fake(), ["A.0.1"])
    assert s and s.file.read_text() == "A.0.1"
    mf = MuteFile(str(s.file))
    assert mf.changed() is None                  # the start's mutes are the render's own
    time.sleep(0.01)
    assert live.control("abc", mute=["A.0.2", "A.0.3"])
    assert mf.changed() == ["A.0.2", "A.0.3"] and mf.changed() is None
    assert live.control("abc", mute=[]) and mf.changed() == []
    assert not live.control("nope", mute=[])
    assert MuteFile(None).changed() is None

    # pace: 0.1 s chunks at 1000 Hz, the player says it plays from 0 now: each chunk goes
    # out once the player is within 0.2 s of its end
    live.control("abc", pos=0.0, playing=True)
    t0 = time.monotonic()
    out = []
    for c in live.pace(iter([b"\0" * 400] * 6), s, 1000):
        out.append(time.monotonic() - t0)
    assert out[0] < 0.05 and out[1] < 0.05, out           # the lead goes at once
    assert 0.08 < out[2] < 0.2 and 0.38 < out[5] < 0.5, out

    # paused: nothing past the lead until it plays again
    live.control("abc", pos=0.0, playing=False)
    t0 = time.monotonic()
    gen = live.pace(iter([b"\0" * 400] * 4), s, 1000, alive=lambda: time.monotonic() - t0 < 0.4)
    got = list(gen)
    assert len(got) == 2, len(got)                         # the client went away meanwhile

    # the first seconds go out at once, whatever the player says
    live.first = 0.4
    t0 = time.monotonic()
    got = list(live.pace(iter([b"\0" * 400] * 6), s, 1000, alive=lambda: time.monotonic() - t0 < 0.3))
    assert len(got) == 4, len(got)

    live.close(s)
    assert not s.file.exists() and not live.control("abc", mute=[])

# what each engine writes for the emulator to read
assert LibvgmEngine(cores="").mute_spec(["YM2612.0.1", "YM2203.0.S0"]) == "YM2612.0=2,YM2203.0=0/1"
assert LibvgmEngine(cores="").mute_spec([]) == ""
assert SpcEngine.mute_spec(None, ["S-DSP.0.0", "S-DSP.0.7"]) == "129"
assert NsfplayEngine.mute_spec(None, ["2A03.0.4"]) == "16"
print("ok")
