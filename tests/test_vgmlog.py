"""Notes from VGM logs for the studio view (python3 tests/test_vgmlog.py)."""
import gzip
import struct
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from engines.vgmlog import analyse  # noqa: E402
from engines.libvgm import mute_env  # noqa: E402

CLOCK = 3579545


def vgm(body: bytes, clock=CLOCK, loop_at=None) -> bytes:
    h = bytearray(0x40)
    h[0:4] = b"Vgm "
    struct.pack_into("<II", h, 4, 0x3C + len(body), 0x150)
    struct.pack_into("<I", h, 0x0C, clock)
    struct.pack_into("<I", h, 0x34, 0x0C)
    if loop_at is not None:
        struct.pack_into("<I", h, 0x1C, 0x40 + loop_at - 0x1C)
    return bytes(h) + body


def psg(ch, period, att, cmd=0x50):
    return bytes([cmd, 0x80 | ch << 5 | (period & 0xF), cmd, period >> 4, cmd, 0x90 | ch << 5 | att])


def wait(samples):
    return bytes([0x61]) + struct.pack("<H", samples)


A4, A5 = 254, 127                     # periods for 440 Hz (key 69) and 880 Hz (key 81)
body = (psg(0, A4, 0) + psg(1, A5, 2) + wait(44100)
        + psg(0, 138, 0) + bytes([0x50, 0xBF]) + wait(22050)       # PSG1 to key 80, PSG2 off
        + bytes([0x50, 0x9F]) + wait(22050) + b"\x66")
with tempfile.TemporaryDirectory() as tmp:
    f = Path(tmp) / "a.vgm"
    f.write_bytes(vgm(body))
    d = analyse(f, 10.0)
    assert [c["name"] for c in d["channels"]] == ["PSG 1", "PSG 2"], d["channels"]
    # the half-written period between the two data bytes leaves no note behind
    assert [(n[0], n[1], n[2], n[3], n[4]) for n in d["notes"]] == [
        (0, 0.0, 1.0, 69, 127), (1, 0.0, 1.0, 81, 110), (0, 1.0, 0.5, 80, 127)], d["notes"]
    # gzip (.vgz) reads the same
    f.write_bytes(gzip.compress(vgm(body)))
    assert analyse(f, 10.0)["notes"] == d["notes"]
    # a loop is followed up to the play time
    loop = psg(0, A4, 0) + wait(22050) + bytes([0x50, 0x9F]) + wait(22050) + b"\x66"
    f.write_bytes(vgm(loop, loop_at=0))
    assert [n[1] for n in analyse(f, 3.0)["notes"]] == [0.0, 1.0, 2.0]
    # a second chip (bit 30 of the clock, command 0x30) gets its own channels
    f.write_bytes(vgm(psg(0, A4, 0) + psg(2, A5, 0, cmd=0x30) + wait(44100) + b"\x66", clock=CLOCK | 0x40000000))
    assert [c["id"] for c in analyse(f, 2.0)["channels"]] == ["SN76496.0.0", "SN76496.1.2"]
    # no PSG in the file: nothing to show (yet)
    f.write_bytes(vgm(wait(100) + b"\x66", clock=0))
    assert analyse(f, 1.0) is None

assert mute_env(["SN76496.0.0", "SN76496.0.3", "SN76496.1.2", "junk"]) == "SN76496.0=9,SN76496.1=4"
assert mute_env([]) == ""
print("ok")
