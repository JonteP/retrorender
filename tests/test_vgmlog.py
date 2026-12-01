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

# vibrato: the pitch swings a semitone around A4 every two frames, then a new note that
# stays: two notes, not a zigzag of short ones
B4b = 240                             # ~466 Hz, a semitone above A4
vib = psg(0, A4, 0)
for i in range(30):
    vib += wait(1470) + bytes([0x50, 0x80 | ((B4b if i % 2 == 0 else A4) & 0xF), 0x50, (B4b if i % 2 == 0 else A4) >> 4])
vib += bytes([0x50, 0x80 | (A5 & 0xF), 0x50, A5 >> 4]) + wait(44100) + bytes([0x50, 0x9F]) + wait(100) + b"\x66"
with tempfile.TemporaryDirectory() as tmp:
    f = Path(tmp) / "v.vgm"
    f.write_bytes(vgm(vib))
    notes = analyse(f, 5.0)["notes"]
    assert [(n[3], round(n[2], 1)) for n in notes] == [(69, 1.0), (81, 1.0)], notes
    # the vibrato is in the note's pitch line: swinging between 0 and +1 semitone
    assert {round(o) for _, o, _ in notes[0][6]} == {0, 1} and len(notes[0][6]) > 20, notes[0]
    assert len(notes[1]) == 6                     # a steady note has no line

# a note fading out carries its level in the line
fade = psg(0, A4, 0)
for a in range(1, 15):
    fade += wait(735) + bytes([0x50, 0x90 | a])
fade += wait(735) + bytes([0x50, 0x9F]) + wait(10) + b"\x66"
with tempfile.TemporaryDirectory() as tmp:
    f = Path(tmp) / "f.vgm"
    f.write_bytes(vgm(fade))
    (n,) = analyse(f, 2.0)["notes"]
    assert [p[2] for p in n[6]] == [round((15 - a) * 127 / 15) for a in range(15)], n

# a quick run C-D-E-G (100 ms each): every step is a note, though D is near C
run = b""
for per in (428, 381, 339, 285):          # ~C5, D5, E5, G5
    run += bytes([0x50, 0x80 | (per & 0xF), 0x50, per >> 4, 0x50, 0x90]) + wait(4410)
run += bytes([0x50, 0x9F]) + wait(100) + b"\x66"
with tempfile.TemporaryDirectory() as tmp:
    f = Path(tmp) / "r.vgm"
    f.write_bytes(vgm(run))
    assert [n[3] for n in analyse(f, 2.0)["notes"]] == [60, 62, 64, 67], analyse(f, 2.0)["notes"]

# a driver's attack: the level rises in steps over three frames, then a real re-strike
att = b""
for a in (12, 6, 0):
    att += bytes([0x50, 0x80 | (A4 & 0xF), 0x50, A4 >> 4, 0x50, 0x90 | a]) + wait(735)
att += bytes([0x50, 0x98]) + wait(22050) + bytes([0x50, 0x90]) + wait(22050) + bytes([0x50, 0x9F]) + wait(10) + b"\x66"
with tempfile.TemporaryDirectory() as tmp:
    f = Path(tmp) / "a.vgm"
    f.write_bytes(vgm(att))
    got = analyse(f, 3.0)["notes"]
    assert [round(n[1], 2) for n in got] == [0.0, 0.55], got

assert mute_env(["SN76496.0.0", "SN76496.0.3", "SN76496.1.2", "junk"]) == "SN76496.0=9,SN76496.1=4"
assert mute_env([]) == ""
print("ok")

# --- YM2612 (Mega Drive FM) ---
YMCLK = 7670453


def ymvgm(body: bytes) -> bytes:
    h = bytearray(0x40)
    h[0:4] = b"Vgm "
    struct.pack_into("<II", h, 4, 0x3C + len(body), 0x150)
    struct.pack_into("<I", h, 0x2C, YMCLK)
    struct.pack_into("<I", h, 0x34, 0x0C)
    return bytes(h) + body


def ym(a, v, port=0):
    return bytes([0x52 + port, a, v])


def fnum(freq, block=4):
    return round(freq * 144 * (1 << (21 - block)) / YMCLK)


f = fnum(440)
patch = ym(0xB0, 0x07)                                   # algorithm 7: all four heard
for slot in range(4):
    patch += (ym(0x30 + 4 * slot, 0x01) + ym(0x40 + 4 * slot, 0x7F if slot else 0x00)
              + ym(0x50 + 4 * slot, 0x1F) + ym(0x80 + 4 * slot, 0x0F))   # instant attack, fast release
body = (patch + ym(0xA4, (4 << 3) | (f >> 8)) + ym(0xA0, f & 0xFF) + ym(0x28, 0xF0) + wait(22050)
        + ym(0x40, 16) + wait(22050)                     # the carrier 12 dB down
        + ym(0x28, 0x00) + ym(0x28, 0xF0) + wait(22050)   # key off and on at once: a new note
        + ym(0x28, 0x00) + wait(100)
        # DAC: on, a sample from the bank (seek, bytes), then quiet
        + ym(0x2B, 0x80) + bytes([0x67, 0x66, 0x00]) + struct.pack("<I", 100) + bytes(100)
        + bytes([0xE0]) + struct.pack("<I", 0) + bytes([0x8F] * 100) + wait(22050) + b"\x66")
with tempfile.TemporaryDirectory() as tmp:
    f2 = Path(tmp) / "fm.vgm"
    f2.write_bytes(ymvgm(body))
    d = analyse(f2, 3.0)
    assert [c["name"] for c in d["channels"]] == ["FM 1", "DAC"], d["channels"]
    fmn = [n for n in d["notes"] if n[0] == 0]
    # the second note lasts through its (fast) release after the key off
    assert [(round(n[1], 2), round(n[2], 1), n[3]) for n in fmn] == [(0.0, 1.0, 69), (1.0, 0.5, 69)], fmn
    # the carrier's level: full, then 12 dB down (a quarter of the 48 dB range)
    assert [p[2] for p in fmn[0][6]] == [127, 95], fmn[0]
    assert d["instruments"][fmn[0][5]]["name"] == "FM patch 1 (alg 7)"
    dac = [n for n in d["notes"] if n[0] == 1]
    assert len(dac) == 1 and d["instruments"][dac[0][5]]["name"] == "Sample 1", dac
    assert 0.01 < dac[0][2] < 0.06, dac          # ~34 ms of bytes, then it stops

# the envelope: a slow decay to the sustain level shows as the bar thinning while held,
# a slow release as the note going on after the key off
f = fnum(440)
env = ym(0xB0, 0x07) + ym(0x40, 0x00) + ym(0x50, 0x1F) + ym(0x60, 0x0A) + ym(0x80, 0x84)
for slot in (1, 2, 3):
    env += ym(0x40 + 4 * slot, 0x7F)
env += (ym(0xA4, (4 << 3) | (f >> 8)) + ym(0xA0, f & 0xFF) + ym(0x28, 0xF0) + wait(44100)
        + ym(0x28, 0x00) + wait(44100) + b"\x66")
with tempfile.TemporaryDirectory() as tmp:
    f3 = Path(tmp) / "env.vgm"
    f3.write_bytes(ymvgm(env))
    (n,) = analyse(f3, 3.0)["notes"]
    lv = [q[2] for q in n[6]]
    assert lv[0] == 127 and lv == sorted(lv, reverse=True) and lv[-1] < 40, lv
    # sustain level 8 = 24 dB down: the decay stops at half the bar
    held = [q[2] for q in n[6] if q[0] < 1.0]
    assert abs(held[-1] - round(127 * (1 - 24 / 48))) <= 3, held
    assert 1.05 < n[2] < 2.0, n[2]                   # sounding on after the key off at 1 s

assert mute_env(["YM2612.0.0", "YM2612.0.6"]) == "YM2612.0=65"
print("ok: ym2612")
