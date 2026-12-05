"""The SNES S-DSP register-log decoder (studio view) on hand-written spc2wav logs, and
spc2wav itself if it is installed (python3 tests/test_spclog.py)."""
import math
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from engines.spclog import CLOCK, analyse, brr_decode, mask  # noqa: E402
from engines.vgmlog import pitch_period  # noqa: E402

A4 = 1802                       # pitch: a 32-sample period at 14080 Hz = 440 Hz


def brr(period=32, periods=2, loop=True, amp=0.8):
    """A sine as BRR blocks (filter 0, range 12), looping on itself or not."""
    xs = [amp * math.sin(2 * math.pi * i / period) for i in range(period * periods)]
    out = bytearray()
    blocks = len(xs) // 16
    for b in range(blocks):
        out.append(12 << 4 | ((3 if loop else 1) if b == blocks - 1 else 0))
        nib = [max(-8, min(7, round(x * 32767 / 2048 / 2))) for x in xs[b * 16:b * 16 + 16]]
        out += bytes((nib[i] & 15) << 4 | nib[i + 1] & 15 for i in range(0, 16, 2))
    return bytes(out)


def spc(steps=(), samples=(brr(),), regs=None) -> Path:
    """An SPC file: samples at 0x400 on (DIR 3), and a program at 0x1000 that runs
    steps: ("w", reg, value) writes a DSP register, ("d", n) waits n * ~1.5 ms."""
    h = bytearray(0x10200)
    h[0:33] = b"SNES-SPC700 Sound File Data v0.30"
    h[33:35], h[0x23] = b"\x1a\x1a", 27
    struct.pack_into("<H", h, 0x25, 0x1000)
    h[0x2B] = 0xEF
    ram = bytearray(0x10000)
    at = 0x400
    for i, s in enumerate(samples):
        ram[at:at + len(s)] = s
        ram[0x300 + 4 * i:0x304 + 4 * i] = struct.pack("<HH", at, at)
        at += len(s)
    prog = []
    for kind, *a in steps:
        if kind == "w":
            prog += [0x8F, a[0], 0xF2, 0x8F, a[1], 0xF3]       # MOV $F2,#reg; MOV $F3,#val
        else:
            n = a[0]
            while n > 0:                                     # MOV X,#k; MOV Y,#0; DEC Y;
                k = min(255, n)                              # BNE; DEC X; BNE
                prog += [0xCD, k, 0x8D, 0x00, 0xDC, 0xD0, 0xFD, 0x1D, 0xD0, 0xF8]
                n -= k
    prog += [0x2F, 0xFE]                                     # BRA $
    ram[0x1000:0x1000 + len(prog)] = bytes(prog)
    h[0x100:0x10100] = ram
    r = bytearray(128)
    r[0x5D] = 3
    for a, v in (regs or {}).items():
        r[a] = v
    h[0x10100:0x10180] = r
    p = Path(tempfile.mkdtemp()) / "t.spc"
    p.write_bytes(bytes(h))
    return p


def log(writes):
    """writes: [(seconds, reg, value)]"""
    return "\n".join(f"{round(t * CLOCK)} {a:02x} {v:02x}" for t, a, v in writes)


def voice(v=0, pitch=A4, adsr=(0xFF, 0xE0), srcn=0, at=0.0):
    b = v * 16
    return [(at, b, 0x7F), (at, b + 1, 0x7F), (at, b + 4, srcn), (at, b + 5, adsr[0]),
            (at, b + 6, adsr[1]), (at, b + 2, pitch & 255), (at, b + 3, pitch >> 8)]


# BRR: the looping sine decodes to its period; a one-shot sample has a length
pcm, length = brr_decode(spc().read_bytes()[0x100:0x10100], 0x400, 0x400, 4096)
assert length is None and len(pcm) == 4096 and abs(pitch_period(pcm) - 32) < 0.05
s = brr(loop=False)
ram = bytearray(0x10000)
ram[0x400:0x400 + len(s)] = s
assert brr_decode(bytes(ram), 0x400, 0x400, 4096)[1] == 64



def brr_filtered(filt, period=48, periods=40, amp=0.6):
    """A sine as BRR with one IIR filter (1-3) throughout: each nibble picked against the
    decoder's own prediction (the S-DSP's integer filters), so it only decodes right if
    the filters are right."""
    xs = [amp * 16384 * math.sin(2 * math.pi * i / period) for i in range(period * periods)]
    out, p1, p2, shift = bytearray(), 0, 0, 9
    for b in range(len(xs) // 16):
        out.append(shift << 4 | filt << 2 | (3 if b == len(xs) // 16 - 1 else 0))
        nibs = []
        for x in xs[b * 16:b * 16 + 16]:
            best = None
            for nib in range(-8, 8):                 # the nibble that decodes closest
                s = (nib << shift) >> 1
                q2 = p2 >> 1
                if filt >= 2:
                    s += p1 - q2
                    s += (q2 >> 4) + ((p1 * -3) >> 6) if filt == 2 else ((p1 * -13) >> 7) + ((q2 * 3) >> 4)
                else:
                    s += (p1 >> 1) + ((-p1) >> 5)
                s = max(-32768, min(32767, s))
                s = ((s * 2) & 0xFFFF) - (0x10000 if (s * 2) & 0x8000 else 0)
                if best is None or abs(s - 2 * x) < abs(best[1] - 2 * x):
                    best = (nib, s)
            nibs.append(best[0])
            p2, p1 = p1, best[1]
        out += bytes((nibs[i] & 15) << 4 | nibs[i + 1] & 15 for i in range(0, 16, 2))
    return bytes(out)


# BRR filters 1-3: the decoded sine has its period (48 samples) and its size
for filt in (1, 2, 3):
    ram = bytearray(0x10000)
    s = brr_filtered(filt)
    ram[0x400:0x400 + len(s)] = s
    pcm, _ = brr_decode(bytes(ram), 0x400, 0x400, 1920)
    assert abs(pitch_period(pcm) - 48) < 0.05, filt
    assert 0.5 < max(abs(x) for x in pcm[200:]) / (0.6 * 32768) < 1.1, (filt, max(pcm))

p = spc()
# key on: A4; key off releases it (8 a sample: 0x7FF in 8 ms); an octave up after that
d = analyse(log(voice() + [(0.01, 0x4C, 1), (0.5, 0x5C, 1), (0.6, 0x5C, 0),
                           (0.6, 2, (2 * A4) & 255), (0.6, 3, (2 * A4) >> 8), (0.6, 0x4C, 1)]), p, 1.0)
assert [c["id"] for c in d["channels"]] == ["S-DSP.0.0"] and d["channels"][0]["group"] == "S-DSP"
n = d["notes"]
assert [x[3] for x in n] == [69, 81] and n[0][4] == 127, n
assert abs(n[0][1] - 0.01) < 1e-3 and abs(n[0][1] + n[0][2] - 0.508) < 2e-3, n[0]
assert abs(n[1][1] - 0.6) < 1e-3 and n[1][1] + n[1][2] == 1.0
assert d["instruments"][n[0][5]]["name"] == "Sample 0"
assert d["instruments"][n[0][5]].get("pitched", True)            # a tone: drawn as one

# a sample with no pitch of its own (noise): its instrument says so (the view outlines it)
import random  # noqa: E402
random.seed(1)
noise = bytearray()
for b in range(64):
    noise.append(10 << 4 | (1 if b == 63 else 0))     # no loop: it would repeat
    noise += bytes(random.randrange(256) for _ in range(8))
d = analyse(log(voice() + [(0.0, 0x4C, 1)]), spc(samples=(bytes(noise),)), 0.5)
assert d["instruments"][d["notes"][0][5]].get("pitched") is False, d["instruments"]

# a key on while the voice's key-off bit is still set does not start it, unless the driver
# clears it right after (N-SPC: KON, then KOFF = 0 in the same tick)
d = analyse(log(voice() + [(0.0, 0x5C, 1), (0.01, 0x4C, 1)]), p, 0.5)
assert d["notes"] == []
d = analyse(log(voice() + [(0.0, 0x5C, 1), (0.01, 0x4C, 1), (0.01 + 20e-6, 0x5C, 0)]), p, 0.5)
assert len(d["notes"]) == 1 and abs(d["notes"][0][1] - 0.01) < 1e-3, d["notes"]

# ADSR: instant attack, decay to sustain level 3 (0x400, -6 dB) at rate 16 (64 samples a
# step), then sustain at rate 10 (256 samples a step); the line falls the whole time
d = analyse(log(voice(adsr=(0x8F, 3 << 5 | 10)) + [(0.0, 0x4C, 1)]), p, 2.0)
(note,) = d["notes"]
line = note[6]
lv = {round(t, 2): v for t, _, v in line}
assert note[4] == 127 and all(b[2] <= a[2] for a, b in zip(line, line[1:]))
# 0.35 s: about at the sustain level (6 dB down = 16 steps of 127/48 dB); 1.8 s: 7.8 dB
# below 0.3 s (as measured in spc2wav's output)
near = lambda t: lv[min(lv, key=lambda k: abs(k - t))]   # noqa: E731
assert abs(near(0.35) - (127 - 16)) <= 2 and abs((near(0.3) - near(1.8)) - 7.8 * 127 / 48) <= 2

# GAIN, direct: the level follows it; 0 is silence (the note ends)
d = analyse(log(voice(adsr=(0x00, 0)) + [(0.0, 7, 0x7F), (0.0, 0x4C, 1), (0.3, 7, 0x20),
                                         (0.6, 7, 0x00)]), p, 1.0)
(note,) = d["notes"]
assert note[4] == 127 and abs(note[2] - 0.6) < 1e-3 and note[6][-1][2] < 127 - 30, note

# a one-shot sample ends by itself: 1280 samples at 32 kHz * 0x0800 / 0x1000 = 80 ms; its
# pitch is still found (32 samples a period at 16 kHz = 500 Hz)
p1 = spc(samples=(brr(periods=40, loop=False),))
d = analyse(log(voice(pitch=0x800) + [(0.1, 0x4C, 1)]), p1, 0.5)
assert abs(d["notes"][0][2] - 0.08) < 1e-3 and d["notes"][0][3] == 71, d["notes"]

# noise on voice 2; soft reset (FLG bit 7) stops everything
d = analyse(log(voice() + voice(1) + [(0.0, 0x3D, 2), (0.0, 0x6C, 0x1F), (0.0, 0x4C, 3),
                                       (0.4, 0x6C, 0x80)]), p, 1.0)
names = {d["instruments"][x[5]]["name"] for x in d["notes"]}
assert names == {"Sample 0", "Noise"} and all(abs(x[1] + x[2] - 0.4) < 1e-3 for x in d["notes"])

# a snapshot as the emulator loads it: the saved ENVX values are stale (voice 2: no note),
# and a key on left in KON plays from the start (voice 1)
d = analyse("", spc(regs={0x00: 0x7F, 0x02: A4 & 255, 0x03: A4 >> 8, 0x05: 0xFF, 0x06: 0xE0,
                          0x18: 0x7F, 0x4C: 0x01}), 0.5)
assert len(d["notes"]) == 1 and d["notes"][0][1] < 1e-3 and d["notes"][0][3] == 69, d["notes"]
assert d["channels"][0]["id"] == "S-DSP.0.0"

# settings: pan from the voice's volumes, echo from its EON bit (with the echo volume on)
d = analyse(log(voice() + [(0.0, 0x4C, 1), (0.2, 0x00, 0x00), (0.3, 0x4D, 1), (0.3, 0x2C, 0x40)]), p, 0.5)
assert d["fx"]["pan"] == [[0, 0.0, 0.0], [0, 0.2, 1.0]], d["fx"]
assert d["fx"]["echo"] == [[0, 0.0, 0], [0, 0.3, 1]], d["fx"]

assert mask(["S-DSP.0.0", "S-DSP.0.7", "bad"]) == 0x81

# spc2wav (built from tools/spc2wav), if installed: its log and its audio agree
cli = shutil.which("spc2wav")
if cli:
    steps = [("w", 0x6C, 0x20), ("w", 0x0C, 0x7F), ("w", 0x1C, 0x7F)] + \
        [("w", a, v) for _, a, v in voice()] + \
        [("w", 0x4C, 1), ("d", 300), ("w", 0x5C, 1), ("d", 50), ("w", 0x5C, 0),
         ("w", 2, (2 * A4) & 255), ("w", 3, (2 * A4) >> 8), ("w", 0x4C, 1), ("d", 300)]
    p = spc(steps)
    tmp = Path(tempfile.mkdtemp())
    subprocess.run([cli, f"--log={tmp / 'l'}", "--seconds=2", str(p)], check=True)
    d = analyse((tmp / "l").read_text(), p, 2.0)
    assert [x[3] for x in d["notes"]] == [69, 81]
    import numpy as np
    for m in (0, 1):
        subprocess.run([cli, "--seconds=1.2", f"--mask={m}", str(p), str(tmp / "o.wav")], check=True)
        x = np.frombuffer((tmp / "o.wav").read_bytes()[44:], np.int16).reshape(-1, 2)[:, 0].astype(float)
        for note in d["notes"]:
            seg = x[int((note[1] + 0.1) * 44100):][:8192]
            if m:
                assert not seg.any(), (np.abs(seg).max(), np.nonzero(seg)[0][:5], len(x))  # voice 1 muted: silence
            else:
                f = np.abs(np.fft.rfft(seg * np.hanning(len(seg))))
                hz = np.argmax(f) * 44100 / len(seg)
                assert abs(12 * math.log2(hz / 440) + 69 - note[3]) < 0.2, (hz, note)
    # the music keeps time with its notes at 44.1 kHz (the S-DSP runs at 32 kHz; gme's own
    # resampling ran 0.2 % fast): a key on every ~0.65 s for 60 s
    steps = [("w", 0x6C, 0x20), ("w", 0x0C, 0x7F), ("w", 0x1C, 0x7F)] + [("w", a, v) for _, a, v in voice()]
    for _ in range(90):
        steps += [("w", 0x5C, 0), ("w", 0x4C, 1), ("d", 200), ("w", 0x5C, 1), ("d", 220)]
    p = spc(steps)
    subprocess.run([cli, f"--log={tmp / 'l'}", "--seconds=60", str(p)], check=True)
    kon = [int(ln.split()[0]) / CLOCK for ln in (tmp / "l").read_text().splitlines() if ln.split()[1] == "4c"]
    subprocess.run([cli, "--seconds=60", str(p), str(tmp / "o.wav")], check=True)
    x = np.abs(np.frombuffer((tmp / "o.wav").read_bytes()[44:], np.int16).reshape(-1, 2)[:, 0].astype(float))
    loud = np.nonzero(x > 8000)[0]
    onsets = [i / 44100 for k, i in enumerate(loud) if k == 0 or i - loud[k - 1] > 44100 * 0.1]
    assert len(onsets) >= 80 and abs(onsets[-1] - kon[len(onsets) - 1]) < 0.003, (onsets[-1], kon[len(onsets) - 1])
else:
    print("spc2wav missing: skipped its part")
print("spclog: ok")
