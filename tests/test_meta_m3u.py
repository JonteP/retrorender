"""NEZplug playlists next to a rip (python3 tests/test_meta_m3u.py)."""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from meta import parse_sidecars, split_credit_title  # noqa: E402

assert split_credit_title("Boss - Hirokazu Tanaka - Super Mario Land - ©1989-04-21 Nintendo") \
    == ("Boss", "Hirokazu Tanaka")
assert split_credit_title("Stage 1 - Forest") == ("Stage 1 - Forest", "")

with tempfile.TemporaryDirectory() as tmp:
    d = Path(tmp)
    # GBS rip: 0-based decimal numbers, a main playlist in its own order, and one
    # Windows-1252 playlist per song with credits in the title
    (d / "DMG-MLA.m3u").write_text(
        "# @TITLE       Super Mario Land\r\n# @COMPOSER    Hirokazu Tanaka\r\n\r\n"
        "DMG-MLA.gbs::GBS,0,World Music 1,0:0:50.016,,0:0:10\r\n"
        "DMG-MLA.gbs::GBS,1,World Music 2,0:0:47.993,,0:0:10\r\n"
        "DMG-MLA.gbs::GBS,6,Pipe Room,0:0:09.002,,0:0:10\r\n"
        "DMG-MLA.gbs::GBS,5,Ending & Credits,0:1:33.003,,0:0:10\r\n", "ascii")
    for n, (num, title) in enumerate([(0, "World Music 1"), (1, "World Music 2"), (6, "Pipe Room"),
                                      (5, "Ending & Credits"), (17, "Game Over")], 1):
        (d / f"{n:02d} {title}.m3u").write_bytes(
            f"DMG-MLA.gbs::GBS,{num},{title} - Hirokazu Tanaka - Super Mario Land - "
            f"©1989-04-21 Nintendo,0:0:05,,0:0:0".encode("cp1252"))
    album, _, nez = parse_sidecars(d)
    gbs = nez["DMG-MLA.gbs"]
    assert [(e["sub"], e["title"]) for e in gbs] == [
        (0, "World Music 1"), (1, "World Music 2"), (6, "Pipe Room"), (5, "Ending & Credits"),
        (17, "Game Over")], gbs
    assert gbs[0]["length_s"] == 50.016 and gbs[-1]["artist"] == "Hirokazu Tanaka"
    assert album["composer"] == "Hirokazu Tanaka"

with tempfile.TemporaryDirectory() as tmp:
    d = Path(tmp)
    # NSF rip: 1-based decimal numbers (no 0 anywhere), and hex ones (0-based)
    (d / "game.m3u").write_text("game.nsf::NSF,1,Title,2:30,,10\ngame.nsf::NSF,3,Stage,1:00,,\n"
                                "other.nsf::NSF,$02,Hex,1:00,,\n", "utf-8")
    _, _, nez = parse_sidecars(d)
    assert [(e["sub"], e["title"]) for e in nez["game.nsf"]] == [(0, "Title"), (2, "Stage")]
    assert nez["other.nsf"][0]["sub"] == 2
print("ok")
