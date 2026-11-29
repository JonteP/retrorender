"""Loudness measuring and gain (python3 tests/test_gain.py; needs ffmpeg and numpy)."""
import math
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import numpy as np  # noqa: E402
from gain import Gain, album_value, apply, gain_db, measure, parse_ebur128  # noqa: E402
from catalog import Catalog  # noqa: E402

RATE = 44100


def sine(amp, secs=3.0, hz=1000):
    t = np.arange(int(secs * RATE)) / RATE
    x = np.rint(amp * 32767 * np.sin(2 * np.pi * hz * t)).astype("<i2")
    return np.repeat(x, 2).tobytes()                 # stereo, both channels


summary = """[Parsed_ebur128_0 @ 0x1] Summary:

  Integrated loudness:
    I:         -16.3 LUFS
    Threshold: -26.5 LUFS

  True peak:
    Peak:       -0.4 dBFS
"""
assert parse_ebur128(summary) == (-16.3, -0.4)

# a 1 kHz sine at -20 dBFS peak in both channels: -20 LUFS (BS.1770), true peak -20 dBTP
lufs, peak = measure(iter([sine(0.1)]), RATE)
assert abs(lufs - -20.0) < 0.3 and abs(peak - -20.0) < 0.3, (lufs, peak)

assert gain_db(-14.0, -0.5) == -4.0                   # loud: down to the reference
assert gain_db(-30.0, -6.0) == 5.0                    # quiet: up, but the peak caps it at -1 dBTP
assert gain_db(-70.0, -70.0) == 0.0                   # silence: left alone
# album: energy mean weighted by length, highest peak
lv, pk = album_value([(-20.0, -3.0, 10.0), (-10.0, -1.0, 10.0), (-70.0, -70.0, 5.0)])
assert abs(lv - (10 * math.log10((10 ** -2 + 10 ** -1) / 2))) < 1e-9 and pk == -1.0

out = b"".join(apply(iter([sine(0.1)[:1001], sine(0.1)[1001:4000]]), -6.0206))
a, b = np.frombuffer(sine(0.1)[:4000], "<i2"), np.frombuffer(out, "<i2")
assert len(out) == 4000 and np.max(np.abs(b.astype(int) - a / 2)) <= 1

# the queue: an album is measured on request and gives one gain for all its tracks
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    for n in ("a.vgm", "b.vgm"):
        (root / n).write_bytes(b"x")
    songs = {f"s{i}": SimpleNamespace(id=f"s{i}", rel=n, sub=0, title=n, duration=3.0, album_id="al")
             for i, n in enumerate(("a.vgm", "b.vgm"))}
    al = SimpleNamespace(id="al", name="Album", songs=list(songs))
    lib = SimpleNamespace(root=root, index=SimpleNamespace(songs=songs, albums={"al": al}))
    levels = {"a.vgm": 0.1, "b.vgm": 0.4}
    mode = ["album"]
    g = Gain(Catalog(root / "cat.sqlite"), lib, lambda s: iter([sine(levels[s.rel])]), RATE,
             lambda: mode[0])
    assert g.album_state(al)["measured"] == 0 and g.song_gain(songs["s0"]) == 0.0
    assert g.enqueue_all() == 1
    t0 = time.time()
    while g.album_state(al)["measured"] < 2:
        assert time.time() - t0 < 20, g.status()
        time.sleep(0.1)
    st = g.album_state(al)
    assert not st["busy"] and "album_gain_db" in st, st
    assert g.song_gain(songs["s0"]) == g.song_gain(songs["s1"]) == st["album_gain_db"]
    mode[0] = "track"
    assert g.song_gain(songs["s0"]) > g.song_gain(songs["s1"])          # the quieter one goes up more
    mode[0] = "off"
    assert g.song_gain(songs["s0"]) == 0.0
    assert g.enqueue_all() == 0
    (root / "a.vgm").write_bytes(b"changed")                             # a changed file is unmeasured
    assert g.album_state(al)["measured"] == 1

# an album added to the library is measured once the scan has found it
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    (root / "_synced" / "x").mkdir(parents=True)
    (root / "_synced" / "x" / "a.vgm").write_bytes(b"x")
    song = SimpleNamespace(id="n0", rel="_synced/x/a.vgm", sub=0, title="a", duration=3.0, album_id="new")
    ix = SimpleNamespace(songs={}, albums={})
    lib = SimpleNamespace(root=root, index=ix)
    g = Gain(Catalog(root / "cat.sqlite"), lib, lambda s: iter([sine(0.2)]), RATE, lambda: "album")
    g.enqueue_dir("_synced/x")
    time.sleep(0.3)
    ix.songs["n0"] = song                                    # the scan finds it later
    ix.albums["new"] = SimpleNamespace(id="new", name="New", songs=["n0"])
    g._wake.set()
    t0 = time.time()
    while g.album_state(ix.albums["new"])["measured"] < 1:
        assert time.time() - t0 < 20, g.status()
        time.sleep(0.1)
    assert not g._dirs
print("ok")
