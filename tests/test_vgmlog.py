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

# --- other Yamaha chips: OPN (YM2203/2608/2610), OPM (YM2151) and the AY PSG ---


def vgm171(clocks: dict, body: bytes) -> bytes:
    h = bytearray(0x100)
    h[0:4] = b"Vgm "
    struct.pack_into("<II", h, 4, 0xFC + len(body), 0x171)
    for off, clk in clocks.items():
        struct.pack_into("<I", h, off, clk)
    struct.pack_into("<I", h, 0x34, 0x100 - 0x34)
    return bytes(h) + body + b"\x66"


def run(clocks, body, secs=3.0):
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "x.vgm"
        p.write_bytes(vgm171(clocks, body))
        return analyse(p, secs)


def opn_voice(cmd, c=0, port=0):
    """an instant, all-carrier patch on channel c, keyed at A4"""
    w = lambda a, v: bytes([cmd + port, a, v])          # noqa: E731
    b = w(0xB0 + c, 0x07)
    for slot in range(4):
        b += w(0x40 + 4 * slot + c, 0x00 if slot == 0 else 0x7F) + w(0x50 + 4 * slot + c, 0x1F) + w(0x80 + 4 * slot + c, 0x0F)
    return b


# YM2203 at 3.9936 MHz: fs = clock / 72; and its SSG (clock / 2) on channel A
clk = 3993600
fn = round(440 * 72 * (1 << (21 - 4)) / clk)
w = lambda a, v: bytes([0x55, a, v])                    # noqa: E731
p = 1993600 // (16 * 220)                                # SSG period for ~A3 (clock / 2)
body = (opn_voice(0x55) + w(0xA4, (4 << 3) | (fn >> 8)) + w(0xA0, fn & 0xFF) + w(0x28, 0xF0)
        + w(0x00, p & 0xFF) + w(0x01, p >> 8) + w(0x07, 0x3E) + w(0x08, 0x0F)
        + wait(44100) + w(0x28, 0x00) + w(0x08, 0x00) + wait(4410))
d = run({0x44: clk}, body)
assert [(c["id"], c["name"]) for c in d["channels"]] == [("YM2203.0.0", "FM 1"), ("YM2203.0.S0", "SSG A")], d["channels"]
fmn, ssg = [n for n in d["notes"] if n[0] == 0], [n for n in d["notes"] if n[0] == 1]
assert len(fmn) == 1 and fmn[0][3] == 69 and fmn[0][4] == 127, fmn
assert len(ssg) == 1 and ssg[0][3] == 57 and abs(ssg[0][2] - 1.0) < 0.01, ssg
assert mute_env(["YM2203.0.0", "YM2203.0.S0", "YM2203.0.S2"]) == "YM2203.0=1/5"

# YM2608: FM channel 4 (port 1), a rhythm hit (bass drum), an ADPCM sample
clk = 7987200
fn = round(440 * 144 * (1 << (21 - 4)) / clk)
w0 = lambda a, v: bytes([0x56, a, v])                   # noqa: E731
w1 = lambda a, v: bytes([0x57, a, v])                   # noqa: E731
body = (opn_voice(0x56, 0, 1) + w1(0xA4, (4 << 3) | (fn >> 8)) + w1(0xA0, fn & 0xFF) + w0(0x28, 0xF4)
        + w0(0x11, 0x3F) + w0(0x18, 0x1F) + w0(0x10, 0x01)
        + w1(0x01, 0x02) + w1(0x02, 0) + w1(0x03, 0) + w1(0x04, 0xFF) + w1(0x05, 0)
        + w1(0x09, 0xBA) + w1(0x0A, 0x49) + w1(0x0B, 0xFF) + w1(0x00, 0xA0)
        + wait(44100) + w0(0x28, 0x04) + wait(4410))
d = run({0x48: clk}, body)
ids = [c["id"] for c in d["channels"]]
assert ids == ["YM2608.0.3", "YM2608.0.6", "YM2608.0.12"], ids
by = {c["id"]: [n for n in d["notes"] if n[0] == i] for i, c in enumerate(d["channels"])}
assert by["YM2608.0.3"][0][3] == 69, by
(bd,) = by["YM2608.0.6"]
assert bd[3] == 36 and bd[4] == 127 and abs(bd[2] - 0.3) < 0.01, bd
assert d["instruments"][bd[5]]["name"] == "Bass drum"
# no pitch of their own (drawn outlined): the rhythm hit; the FM note and the ADPCM sample
# (a pitch is found in it) are tones
assert d["instruments"][bd[5]].get("pitched") is False
assert d["instruments"][by["YM2608.0.3"][0][5]].get("pitched", True)
(pcm,) = by["YM2608.0.12"]                     # 256 x 32 bytes, 2 samples a byte, ~16 kHz
assert abs(pcm[3] - 60) < 0.1 and abs(pcm[2] - 256 * 32 * 2 / (0x49BA / 65536 * clk / 144)) < 0.01, pcm

# YM2610: an ADPCM-A sample (16 x 256 bytes at 18.5 kHz), then a key off
clk = 8000000
w1 = lambda a, v: bytes([0x59, a, v])                   # noqa: E731
body = (w1(0x01, 0x3F) + w1(0x08, 0x1F) + w1(0x10, 0x00) + w1(0x18, 0x01) + w1(0x20, 0x0F) + w1(0x28, 0x01)
        + w1(0x00, 0x01) + wait(44100) + w1(0x10, 0x00) + w1(0x00, 0x01) + wait(2205) + w1(0x00, 0x81) + wait(4410))
d = run({0x4C: clk}, body)
a = d["notes"]
assert [c["name"] for c in d["channels"]] == ["ADPCM-A 1"], d["channels"]
assert len(a) == 2 and a[0][3] == a[1][3] == 36 and abs(a[0][2] - 16 * 512 / (clk / 432)) < 0.01, a
assert abs(a[1][2] - 0.05) < 0.01, a          # cut by the key off

# YM2151: key code A4 (octave 4, note 10), algorithm 7, key on all operators
w = lambda a, v: bytes([0x54, a, v])                    # noqa: E731
body = w(0x20, 0xC7) + w(0x28, 0x4A)
for slot in range(4):
    body += w(0x60 + 8 * slot, 0x00 if slot == 0 else 0x7F) + w(0x80 + 8 * slot, 0x1F) + w(0xE0 + 8 * slot, 0x0F)
body += w(0x08, 0x78) + wait(22050) + w(0x30, 0x80) + wait(22050) + w(0x08, 0x00) + wait(4410)
d = run({0x30: 3579545}, body)
(n,) = d["notes"]
assert d["channels"][0]["id"] == "YM2151.0.0" and n[3] == 69 and n[4] == 127, n
assert [p[1] for p in n[6]][-1] == 0.5, n          # key fraction 32/64: half a semitone up

# AY8910 (YM2149 with pin 26 low halves the clock): noise only on channel B
body = bytes([0xA0, 0x07, 0x2F, 0xA0, 0x06, 0x10, 0xA0, 0x09, 0x0C]) + wait(22050)
d = run({0x74: 1789772}, body)
assert [(c["id"], c["name"]) for c in d["channels"]] == [("AY8910.0.1", "PSG B")], d["channels"]
assert d["instruments"][d["notes"][0][5]]["name"] == "Noise" and d["notes"][0][4] == round(12 * 127 / 15)
assert d["instruments"][d["notes"][0][5]].get("pitched") is False
print("ok: yamaha")

# ADPCM-B pitch from the sample data: a 440 Hz tone recorded at 16 kHz, played at 16 and
# at 32 kHz, shows as A4 and A5; a noise sample falls back on the rate
from engines.vgmlog import DELTA_SCALE, adpcm_b_decode   # noqa: E402


def adpcm_b_encode(pcm):
    out, acc, step, nib = bytearray(), 0, 127, []
    for x in pcm:
        diff = x - acc
        code = min(7, int(abs(diff) * 4 / step))
        code |= 8 if diff < 0 else 0
        d = ((2 * (code & 7) + 1) * step) >> 3
        acc = max(-32768, min(32767, acc - d if code & 8 else acc + d))
        step = max(127, min(24576, (step * DELTA_SCALE[code & 7]) >> 6))
        nib.append(code)
    for i in range(0, len(nib) - 1, 2):
        out.append(nib[i] << 4 | nib[i + 1])
    return bytes(out)


import math, random   # noqa: E401,E402
random.seed(1)
tone = adpcm_b_encode([round(8000 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(8192)])
noise = adpcm_b_encode([random.randint(-8000, 8000) for _ in range(8192)])
assert abs(max(adpcm_b_decode(tone, 4000)) - 8000) < 800
rom = tone + noise                                       # 16 + 16 units of 256 bytes
blk = bytes([0x67, 0x66, 0x83]) + struct.pack("<III", 8 + len(rom), len(rom), 0) + rom
w0 = lambda a, v: bytes([0x58, a, v])                   # noqa: E731
fs = 8000000 / 144


def play(start, end, rate):
    dn = round(rate / fs * 65536)
    return (w0(0x12, start) + w0(0x13, 0) + w0(0x14, end) + w0(0x15, 0) + w0(0x19, dn & 0xFF)
            + w0(0x1A, dn >> 8) + w0(0x1B, 0xFF) + w0(0x10, 0x80) + wait(4410))


d = run({0x4C: 8000000}, blk + play(0, 15, 16000) + play(0, 15, 32000) + play(16, 31, 16000))
keys = [round(n[3]) for n in d["notes"]]
assert keys == [69, 81, 60], d["notes"]
assert [d["instruments"][n[5]].get("pitched", True) for n in d["notes"]] == [True, True, False]
print("ok: adpcm pitch")

# a state of under a millisecond (period written in two halves) does not split a held
# note: the sound before it goes on through it
ay = lambda a, v: bytes([0xA0, a, v])                   # noqa: E731
body = (ay(0x07, 0x3E) + ay(0x00, 0xFE) + ay(0x01, 0x00) + ay(0x08, 0x0C) + wait(22050)
        + ay(0x00, 0x00) + wait(20) + ay(0x00, 0xFE) + wait(22050) + ay(0x08, 0x00) + wait(100))
d = run({0x74: 1789772}, body)
assert len(d["notes"]) == 1 and abs(d["notes"][0][2] - 1.0) < 0.01, d["notes"]
print("ok: glitch")

# --- the OPL family: YM2413 (OPLL), YM3812 (OPL2), YMF262 (OPL3) ---
# YM2413: Piano (instrument 3) at A4 on channel 1, then the rhythm's bass drum
clk = 3579545
fn = round(440 * (1 << (19 - 4)) * 72 / clk)
w = lambda a, v: bytes([0x51, a, v])                    # noqa: E731
body = (w(0x30, 0x30) + w(0x10, fn & 0xFF) + w(0x20, 0x10 | (4 << 1) | (fn >> 8)) + wait(22050)
        + w(0x20, (4 << 1) | (fn >> 8)) + w(0x36, 0x00) + w(0x0E, 0x30) + wait(44100))
d = run({0x10: clk}, body)
assert [(c["id"], c["name"]) for c in d["channels"]] == [("YM2413.0.0", "FM 1"), ("YM2413.0.9", "Rhythm")], d["channels"]
(n,), (bd,) = [x for x in d["notes"] if x[0] == 0], [x for x in d["notes"] if x[0] == 1]
assert n[3] == 69 and d["instruments"][n[5]]["name"] == "Piano", n
lv = [p[2] for p in n[6]]
assert max(lv) == 127 and lv.index(127) <= 2, lv  # the piano's attack: under 10 ms
assert 2.0 < n[2] < 3.5, n                    # percussive: decays out over ~3 s
assert bd[3] == 36 and d["instruments"][bd[5]]["name"] == "Bass drum" and bd[4] == 127, bd

# YM3812: an additive (both carriers) voice, sustained, keyed for 1 s with a quick
# release; then rhythm mode's hi-hat
clk = 3579545
fn = round(440 * (1 << (20 - 4)) * 72 / clk)
w = lambda a, v: bytes([0x5A, a, v])                    # noqa: E731
body = (w(0x20, 0x21) + w(0x23, 0x21) + w(0x40, 0x3F) + w(0x43, 0x00) + w(0x60, 0xF0) + w(0x63, 0xF0)
        + w(0x80, 0x0F) + w(0x83, 0x0F) + w(0xC0, 0x00)
        + w(0xA0, fn & 0xFF) + w(0xB0, 0x20 | (4 << 2) | (fn >> 8)) + wait(44100) + w(0xB0, (4 << 2) | (fn >> 8))
        + w(0x51, 0x00) + w(0xBD, 0x21) + wait(22050))
d = run({0x50: clk}, body)
assert [c["id"] for c in d["channels"]] == ["YM3812.0.0", "YM3812.0.R4"], d["channels"]
(n,) = [x for x in d["notes"] if x[0] == 0]
assert n[3] == 69 and n[4] == 127 and 1.0 < n[2] < 1.1, n
assert d["instruments"][[x for x in d["notes"] if x[0] == 1][0][5]]["name"] == "Hi-hat"
assert mute_env(["YM3812.0.1", "YM3812.0.R0"], "YM3812=NUKE") == f"YM3812.0={2 | 1 << 18}"
assert mute_env(["YM3812.0.R4"], "") == f"YM3812.0={1 << 13}"
assert mute_env(["YMF262.0.17", "YMF262.0.R1"]) == f"YMF262.0={1 << 17 | 1 << 19}"

# YMF262: a four-operator voice on channels 1+4 (FM-FM: only operator 4 sounds), keyed
# on channel 1; channel 4's own key on does nothing
clk = 14318180
w0 = lambda a, v: bytes([0x5E, a, v])                   # noqa: E731
w1 = lambda a, v: bytes([0x5F, a, v])                   # noqa: E731
body = w1(0x05, 0x01) + w1(0x04, 0x01)
for o in (0x00, 0x03, 0x08, 0x0B):                      # ch 1 ops 1, 2; ch 4 ops 3, 4
    body += w0(0x20 + o, 0x21) + w0(0x40 + o, 0x3F if o != 0x0B else 0x00) + w0(0x60 + o, 0xF0) + w0(0x80 + o, 0x0F)
body += (w0(0xA0, fn & 0xFF) + w0(0xB0, 0x20 | (4 << 2) | (fn >> 8)) + w0(0xB3, 0x20 | (4 << 2) | (fn >> 8))
         + wait(44100) + w0(0xB0, 0x10))
d = run({0x5C: clk}, body)
assert [c["id"] for c in d["channels"]] == ["YMF262.0.0"], d["channels"]
(n,) = d["notes"]
assert n[3] == 69 and n[4] == 127, n
print("ok: opl")

# a key off that also parks the channel at block 0 (Phantasy Star's driver), or a retune
# during the release, ends the note there: the tail at the new pitch is not drawn
clk = 3579545
fn = round(440 * (1 << (19 - 4)) * 72 / clk)
w = lambda a, v: bytes([0x51, a, v])                    # noqa: E731
body = w(0x30, 0x10) + w(0x10, fn & 0xFF) + w(0x20, 0x10 | (4 << 1) | (fn >> 8)) + wait(22050) + w(0x20, 0x00) + wait(22050)
d = run({0x10: clk}, body)
(n,) = d["notes"]
assert n[3] == 69 and abs(n[2] - 0.5) < 0.005 and all(abs(p[1]) < 0.1 for p in n[6]), n
body = (w(0x30, 0x10) + w(0x10, fn & 0xFF) + w(0x20, 0x10 | (4 << 1) | (fn >> 8)) + wait(22050)
        + w(0x20, (4 << 1) | (fn >> 8)) + wait(441) + w(0x10, 0x40) + wait(22050))
(n,) = run({0x10: clk}, body)["notes"]
assert abs(n[2] - 0.51) < 0.005 and all(abs(p[1]) < 0.1 for p in n[6]), n
print("ok: retune in release")

# channels grouped by chip, in the order the chips are read, numbers in order; each with
# its chip's name as its group
ay = lambda a, v: bytes([0xA0, a, v])                   # noqa: E731
w = lambda a, v: bytes([0x51, a, v])                    # noqa: E731
body = ay(0x07, 0x3E) + ay(0x00, 0xFE) + ay(0x08, 0x0C)
for c in (0, 2, 1):
    body += w(0x30 + c, 0x10) + w(0x10 + c, 0xAD) + w(0x20 + c, 0x18)
body += w(0x16, 0x20) + w(0x26, 0x05) + w(0x0E, 0x30) + wait(4410)
d = run({0x10: 3579545, 0x74: 1789772}, body)
assert [(c["id"], c["group"]) for c in d["channels"]] == [
    ("AY8910.0.0", "AY-3-8910"), ("YM2413.0.0", "YM2413"), ("YM2413.0.1", "YM2413"), ("YM2413.0.2", "YM2413"),
    ("YM2413.0.9", "YM2413")], d["channels"]
print("ok: groups")

# --- wavetable and PSG chips: Game Boy, NES APU, HuC6280, SCC, OPL4's FM (pitches checked
# against libvgm's rendering of the same writes) ---
gb = lambda a, v: bytes([0xB3, a, v])                   # noqa: E731
x = 2048 - round(131072 / 440)
d = run({0x80: 4194304}, gb(0x16, 0x80) + gb(0x14, 0x77) + gb(0x15, 0xFF) + gb(0x06, 0x80) + gb(0x07, 0xF0)
        + gb(0x08, x & 255) + gb(0x09, 0x80 | (x >> 8)) + wait(22050), 0.5)
assert [(c["id"], c["group"]) for c in d["channels"]] == [("GB_DMG.0.1", "Game Boy")], d["channels"]
assert round(d["notes"][0][3]) == 69 and d["instruments"][d["notes"][0][5]]["name"] == "Square 50%"
# square 1's sweep (period 7, up, shift 7) from 110 Hz: up to ~48 by 1.5 s, as libvgm plays it
x = 856
d = run({0x80: 4194304}, gb(0x16, 0x80) + gb(0x00, 0x77) + gb(0x01, 0x80) + gb(0x02, 0xF0) + gb(0x03, x & 255)
        + gb(0x04, 0x80 | (x >> 8)) + wait(44100) + wait(44100), 2.0)
k = [n[3] + n[6][-1][1] if len(n) > 6 else n[3] for n in d["notes"] if n[1] <= 1.5][-1]
assert abs(k - 48) < 0.6, d["notes"]
# ... and one that overflows (shift 3: 856 + 107 ... past 2047) stops at ~0.4 s
d = run({0x80: 4194304}, gb(0x16, 0x80) + gb(0x00, 0x73) + gb(0x01, 0x80) + gb(0x02, 0xF0) + gb(0x03, x & 255)
        + gb(0x04, 0x80 | (x >> 8)) + wait(44100), 1.0)
assert 0.35 < max(n[1] + n[2] for n in d["notes"]) < 0.42, d["notes"]

nes = lambda a, v: bytes([0xB4, a, v])                  # noqa: E731
d = run({0x84: 1789773}, nes(0x15, 0x0F) + nes(0x00, 0xBF) + nes(0x02, 0xFD) + nes(0x03, 0x08) + wait(22050), 0.5)
assert [(c["id"], c["group"]) for c in d["channels"]] == [("NES_APU.0.0", "2A03")] and round(d["notes"][0][3]) == 69

pce = lambda a, v: bytes([0xB9, a, v])                  # noqa: E731
fq = round(3579545 / (32 * 440))
d = run({0xA4: 3579545}, pce(1, 0xFF) + pce(0, 0) + pce(4, 0x40) + pce(4, 0x00)
        + b"".join(pce(6, 31 if i < 16 else 0) for i in range(32)) + pce(5, 0xFF) + pce(2, fq & 255)
        + pce(3, fq >> 8) + pce(4, 0x9F) + wait(22050), 0.5)
assert d["channels"][0]["id"] == "HuC6280.0.0" and round(d["notes"][0][3]) == 69 and d["notes"][0][4] == 127
assert d["instruments"][d["notes"][0][5]]["name"] == "Wave 1"

scc = lambda p, a, v: bytes([0xD2, p, a, v])            # noqa: E731
fs = round(1789772 / (16 * 440)) - 1
d = run({0x9C: 1789772}, b"".join(scc(0, i, 0x7F if i < 16 else 0x80) for i in range(32)) + scc(1, 0, fs & 255)
        + scc(1, 1, fs >> 8) + scc(2, 0, 15) + scc(3, 0, 1) + wait(22050), 0.5)
assert [(c["id"], c["group"]) for c in d["channels"]] == [("K051649.0.0", "SCC")] and round(d["notes"][0][3]) == 69

o4 = lambda p, a, v: bytes([0xD0, p, a, v])             # noqa: E731
fn = round(440 * (1 << 16) * 684 / 33868800)
d = run({0x60: 33868800}, o4(1, 5, 1) + o4(0, 0x20, 0x21) + o4(0, 0x23, 0x21) + o4(0, 0x40, 0x3F) + o4(0, 0x43, 0)
        + o4(0, 0x60, 0xF0) + o4(0, 0x63, 0xF0) + o4(0, 0x83, 0x0F) + o4(0, 0xC0, 0x30) + o4(0, 0xA0, fn & 255)
        + o4(0, 0xB0, 0x20 | 16 | (fn >> 8)) + wait(22050), 0.5)
assert [(c["id"], c["group"]) for c in d["channels"]] == [("YMF278B.0.S0", "OPL4")] and round(d["notes"][0][3]) == 69
assert mute_env(["YMF278B.0.S0", "YMF278B.0.S18"]) == f"YMF278B.0=0/{1 | 1 << 18}"
print("ok: wave chips")

# OPL4 wavetable: a RAM sample (an 8-bit sine, 100 samples a period) played at octave/F-
# number pairs; libvgm plays them at 44100 * 2^(oct-1) * (1024+F)/1024: keys measured there
import math   # noqa: E402
o4 = lambda p, a, v: bytes([0xD0, p, a, v])             # noqa: E731
n_s = 10000
smp = bytes((round(100 * math.sin(2 * math.pi * i / 100))) & 0xFF for i in range(n_s))


def opl4(d1r=0, oct_=1, fn=0):
    hdr = bytes([0x20, 0x01, 0x00, 0, 0, ((0x10000 - n_s) >> 8) & 255, (0x10000 - n_s) & 255,
                 0x00, 0xF0 | d1r, 0xF0, 0xFF, 0x00])
    ram = hdr + bytes(0x100 - len(hdr)) + smp
    rom = bytes([0x67, 0x66, 0x84]) + struct.pack("<III", 9, 0x200000, 0) + b"\0"
    blk = rom + bytes([0x67, 0x66, 0x87]) + struct.pack("<III", 8 + len(ram), 0x40000, 0) + ram
    return (blk + o4(1, 5, 3) + o4(2, 2, 0x10) + o4(2, 0x50, 1) + o4(2, 0x20, 0x01 | ((fn & 0x7F) << 1))
            + o4(2, 0x38, ((oct_ & 15) << 4) | (fn >> 7)) + o4(2, 0x08, 128) + o4(2, 0x68, 0x80))


for (oc, fn), want in {(0, 0): 57.06, (1, 0): 69.03, (0, 512): 64.08, (-1, 0): 45.06}.items():
    d = run({0x60: 33868800}, opl4(0, oc, fn) + wait(22050), 0.5)
    (n,) = d["notes"]
    assert d["channels"][0]["id"] == "YMF278B.0.0" and abs(n[3] - want) < 0.1, (oc, fn, n)
    assert d["instruments"][n[5]]["name"] == "RAM wave 0"
# decay 1 at rate 3 (no rate correction) to -24 dB in ~5.95 s, as libvgm plays it
d = run({0x60: 33868800}, opl4(3) + b"".join(wait(44100) for _ in range(7)), 7.0)
t24 = next(p[0] for p in d["notes"][0][6] if p[2] <= 127 // 2)
assert 5.6 < t24 < 6.3, t24
assert mute_env(["YMF278B.0.0", "YMF278B.0.23", "YMF278B.0.S1"]) == f"YMF278B.0={1 | 1 << 23}/2"
print("ok: opl4 wave")

# --- sample chips (pitches, lengths and mutes checked against libvgm's rendering) ---
import random   # noqa: E402
sine = [math.sin(2 * math.pi * i / 100) for i in range(16384)]


def run_hdr(clocks, body, secs, extra=None):
    h = bytearray(vgm171(clocks, body))
    for o, b in (extra or {}).items():
        h[o] = b
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "x.vgm"
        p.write_bytes(bytes(h))
        return analyse(p, secs)


def notes_of(d):
    return [(d["channels"][n[0]]["id"], n[3] + (n[6][-1][1] if len(n) > 6 else 0), round(n[1], 3), round(n[2], 3),
             d["instruments"][n[5]]["name"]) for n in d["notes"]]


# SegaPCM: an 8-bit sine (100 samples a period) at step 0x80, i.e. 15625 samples/s: 156 Hz
rom = bytes(int(128 + 100 * x) & 255 for x in sine)
sp = lambda a, v: bytes([0xC0, a & 255, a >> 8, v])     # noqa: E731
body = (bytes([0x67, 0x66, 0x80]) + struct.pack("<III", 8 + len(rom), 0x80000, 0) + rom + sp(0x86, 0x03)
        + sp(0x02, 0x7F) + sp(0x03, 0x7F) + sp(0x06, 0x3F) + sp(0x07, 0x80) + sp(0x84, 0) + sp(0x85, 0)
        + sp(0x86, 0x02) + wait(44100) + wait(22050))
(n,) = notes_of(run_hdr({0x38: 4000000}, body, 1.5))
assert n[0] == "SegaPCM.0.0" and abs(n[1] - 51.06) < 0.1 and abs(n[3] - 1.049) < 0.01, n

# RF5C68: a sign-magnitude sine at 0x1000 (to 0xFF, looping), step 0x800: 325.5 Hz, off at 1 s
ram = bytes((0x80 | min(126, int(100 * x))) if x >= 0 else min(126, int(-100 * x)) for x in sine[:10000]) + b"\xFF"
rf = lambda a, v: bytes([0xB0, a, v])                   # noqa: E731
body = (bytes([0x67, 0x66, 0xC0]) + struct.pack("<I", 2 + len(ram)) + struct.pack("<H", 0x1000) + ram
        + rf(7, 0xC0) + rf(0, 0xFF) + rf(1, 0xFF) + rf(3, 0x08) + rf(5, 0x10) + rf(6, 0x10) + rf(8, 0xFE)
        + wait(44100) + rf(8, 0xFF) + wait(4410))
(n,) = notes_of(run_hdr({0x40: 12500000}, body, 1.1))
assert n[0] == "RF5C68.0.0" and abs(n[1] - 63.79) < 0.1 and abs(n[3] - 1.0) < 0.01, n

# channel settings (pan): kept per channel as they change, a left-then-right write at
# once counts once, only channels that play are reported
from engines.vgmlog import Notes, lr_pan, vol_pan  # noqa: E402
assert (lr_pan(1, 1), lr_pan(1, 0), lr_pan(0, 1), lr_pan(0, 0)) == (0, -1, 1, None)
assert vol_pan(10, 30) == 0.5 and vol_pan(0, 0) is None
nn = Notes()
nn.set("X.0.0", "A", 0.0, 60, 100, "i", strike=True)
nn.fx("X.0.0", 0.0, "pan", 0)
nn.fx("X.0.0", 1.0, "pan", -1)
nn.fx("X.0.0", 1.0002, "pan", 0)                 # the right side follows at once
nn.fx("X.0.1", 0.5, "pan", 1)                    # never plays
assert nn.result(2.0)["fx"] == {"pan": [[0, 0.0, 0]]}, nn.result(2.0)["fx"]

# instruments' looks for the view: pulse widths by name, wavetables, samples
from engines.vgmlog import named_shape, table_shape, wave_shape  # noqa: E402
assert named_shape("Pulse 25%")["wave"][:9] == [100] * 8 + [-100]
assert named_shape("Square")["wave"].count(100) == 32 and named_shape("Noise") == {}
assert table_shape([0, 15])["wave"][:2] == [-100, -100] and len(table_shape([0, 15])["wave"]) == 64
sine50 = [math.sin(2 * math.pi * i / 50) for i in range(2000)]
assert max(wave_shape(sine50, 50)["wave"]) == 100 and "env" in wave_shape(sine50)

# the chips' own LFOs, as lamps: vibrato and tremolo per channel at its key on
from engines.vgmlog import OPL, YM2151  # noqa: E402
opm = YM2151(Notes(), 3579545, 0)
opm.write(0.0, 0x19, 0x80 | 40)                  # PMD (bit 7): vibrato depth
opm.write(0.0, 0x38, 0x31)                       # channel 1: PMS 3, AMS 1
assert opm.lfo_state(0) == (1, 0)                # (no AMD, no operator with AM on)
opm.write(0.0, 0x19, 20)                         # AMD
opm.write(0.0, 0xA0, 0x80)                       # an operator with AM on
assert opm.lfo_state(0) == (1, 1) and opm.lfo_state(1) == (0, 0)
opl = OPL(Notes(), 3579545, 0)                   # (the YM3812)
opl.write(0.0, 0, 0x23, 0x40)                    # channel 1's carrier: vibrato bit
assert opl.lfo_state(0) == (1, 0) and opl.lfo_state(1) == (0, 0)

# a tom: a tone whose pitch falls 12 % as it plays has no pitch of its own (a drum); a
# steady tone, even one read an octave off in places, keeps its pitch
from engines.vgmlog import pitch_glides  # noqa: E402
ph, tom = 0.0, []
for i in range(6000):
    ph += 2 * math.pi / (100 * (1 + 0.12 * i / 6000))
    tom.append(100 * math.sin(ph))
steady = [100 * math.sin(2 * math.pi * i / 100) + 60 * math.sin(4 * math.pi * i / 100) for i in range(6000)]
assert pitch_glides(tom, 512) and not pitch_glides(steady, 512)

# QSound: a signed sine, rate 0x1000 (24038 samples/s: 240 Hz), 16000 samples, no loop
rom = bytes(int(100 * x) & 255 for x in sine)
qs = lambda r, v: bytes([0xC4, v >> 8, v & 255, r])     # noqa: E731
body = (bytes([0x67, 0x66, 0x8F]) + struct.pack("<III", 8 + len(rom), 0x10000, 0) + rom + qs(15 * 8, 0x8000)
        + qs(2, 0x1000) + qs(5, 16000) + qs(6, 0x2000) + qs(1, 0) + wait(44100))
(n,) = notes_of(run_hdr({0xB4: 60000000}, body, 1.0))
assert n[0] == "QSound.0.0" and abs(n[1] - 58.52) < 0.1 and abs(n[3] - 16000 / 24038) < 0.01, n
# the same in an older VGM (4 MHz clock, as libvgm: x15): the start address is held and
# keys the voice on when the pitch goes from 0 to something
body = (bytes([0x67, 0x66, 0x8F]) + struct.pack("<III", 8 + len(rom), 0x10000, 0) + rom + qs(15 * 8, 0x8000)
        + qs(1, 0) + qs(5, 16000) + qs(6, 0x2000) + wait(441) + qs(2, 0x1000) + wait(44100))
(n,) = notes_of(run_hdr({0xB4: 4000000}, body, 1.0))
assert abs(n[1] - 58.52) < 0.1 and abs(n[3] - 16000 / 24038) < 0.01, n

# OKIM6295: phrase 1 (4000 bytes of ADPCM: 8000 nibbles at 1 MHz / 165) on voices 1 and 2;
# a stop for voice 4 leaves them
random.seed(2)
rom = bytearray(0x400) + bytes(random.randint(0, 255) for _ in range(4000))
rom[8:14] = bytes([0, 0x04, 0x00, 0x00, 0x13, 0x9F])
ok = lambda a, v: bytes([0xB8, a, v])                   # noqa: E731
body = (bytes([0x67, 0x66, 0x8B]) + struct.pack("<III", 8 + len(rom), 0x40000, 0) + bytes(rom)
        + ok(0, 0x81) + ok(0, 0x10) + wait(22050) + ok(0, 0x81) + ok(0, 0x20) + wait(44100) + ok(0, 0x40) + wait(22050))
ns = notes_of(run_hdr({0x98: 1000000}, body, 2.0))
assert [(x[0], x[2], x[3], x[4]) for x in ns] == [("OKIM6295.0.0", 0.0, 1.32, "Phrase 1"),
                                                  ("OKIM6295.0.1", 0.5, 1.32, "Phrase 1")], ns
assert mute_env(["SegaPCM.0.15", "QSound.0.3", "RF5C164.0.2", "OKIM6295.0.1"]) == \
    f"SegaPCM.0={1 << 15},QSound.0=8,RF5C164.0=4,OKIM6295.0=2"
print("ok: sample chips")
