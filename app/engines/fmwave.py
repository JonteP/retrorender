"""What a Yamaha FM channel sounds like, computed from its registers: the waveform of a
note at a given moment (its operators' envelopes at that point), for the studio view.

The operators are run as the chips run them (after ymfm): a 10-bit phase indexes a
log-sine table (attenuation, 4.8 fixed point), the operator's attenuation (envelope plus
total level, 10 bits, << 2) is added, and an exp table turns that into a 13-bit signed
output. A modulator adds its output >> 1 to the next operator's phase; operator 1 feeds
itself back with (its last two outputs) >> (10 - feedback). Detune and LFOs are left
out, so a note repeats exactly when it repeats at all.

Families: "opn" (OPN, OPNA, OPNB, OPN2, OPM: 4 operators, 8 algorithms), "opl" (2
operators, FM or AM connection, the OPL2/OPL3 waveforms), "opll" (2 operators, FM,
half-sine waves by the DM/DC bits)."""
from __future__ import annotations

import math

import numpy as np

SIN_LOG = [round(-math.log2(math.sin((2 * i + 1) * math.pi / 1024)) * 256) for i in range(256)]
POW = [round(2048 * 2.0 ** (-(i + 1) / 256)) for i in range(256)]
ZERO = 0x1FFF                                   # an attenuation that is silence
_SIN = np.array(SIN_LOG, dtype=np.int64)
_POW = np.array(POW, dtype=np.int64)


def sine_att(p: int) -> int:
    """Attenuation of |sin| at phase p (10 bits; the sign is p's bit 9)."""
    i = p & 0xFF
    return SIN_LOG[(~i & 0xFF) if p & 0x100 else i]


def wave_att(wave: int, p: int):
    """(attenuation, negative) for an OPL waveform 0-7 at phase p."""
    p &= 0x3FF
    half = bool(p & 0x200)
    if wave == 0:
        return sine_att(p), half
    if wave == 1:                               # half sine
        return (ZERO, False) if half else (sine_att(p), False)
    if wave == 2:                               # |sin|
        return sine_att(p), False
    if wave == 3:                               # quarter sines
        return (ZERO, False) if p & 0x100 else (sine_att(p), False)
    if wave == 4:                               # sine at twice the rate, every other half
        return (ZERO, False) if half else (sine_att(p << 1), bool(p & 0x100))
    if wave == 5:                               # |that|
        return (ZERO, False) if half else (sine_att(p << 1), False)
    if wave == 6:                               # square
        return 0, half
    return ((p & 0x1FF) << 3 if not half else (~p & 0x1FF) << 3), half   # 7: log sawtooth


def volume(att: int) -> int:
    if att >= ZERO:
        return 0
    return ((POW[att & 0xFF]) << 2) >> (att >> 8)


def op_out(wave: int, phase: int, att10: int) -> int:
    a, neg = wave_att(wave, phase)
    v = volume(a + (min(1023, att10) << 2))
    return -v if neg else v


# OPN/OPM algorithms: for operators 2-4, which operators modulate them; and the carriers
OPN_MOD = (((1,), (2,), (3,)), ((), (1, 2), (3,)), ((), (2,), (1, 3)), ((1,), (), (2, 3)),
           ((1,), (), (3,)), ((1,), (1,), (1,)), ((1,), (), ()), ((), (), ()))
OPN_OUT = ((4,), (4,), (4,), (4,), (2, 4), (2, 3, 4), (2, 3, 4), (1, 2, 3, 4))


def _att_np(wave: int, p):
    """wave_att for an array of phases: (attenuations, negative)."""
    p = p & 0x3FF
    half = (p & 0x200) != 0
    def sine(q):
        i = q & 0xFF
        return _SIN[np.where(q & 0x100, ~i & 0xFF, i)]
    if wave == 0:
        return sine(p), half
    if wave == 1:
        return np.where(half, ZERO, sine(p)), np.zeros_like(half)
    if wave == 2:
        return sine(p), np.zeros_like(half)
    if wave == 3:
        return np.where(p & 0x100, ZERO, sine(p)), np.zeros_like(half)
    if wave == 4:
        return np.where(half, ZERO, sine(p << 1)), ~half & ((p & 0x100) != 0)
    if wave == 5:
        return np.where(half, ZERO, sine(p << 1)), np.zeros_like(half)
    if wave == 6:
        return np.zeros_like(p), half
    return np.where(half, (~p & 0x1FF) << 3, (p & 0x1FF) << 3), half


def _out_np(wave: int, phase, att10: int):
    a, neg = _att_np(wave, phase)
    a = a + (min(1023, att10) << 2)
    v = np.where(a >= ZERO, 0, (_POW[a & 0xFF] << 2) >> np.minimum(a >> 8, 31))
    return np.where(neg, -v, v)


def run(family: str, alg: int, fb: int, ops: list, f0: float, fs: float, n: int):
    """n output samples of a channel at fs. ops: per operator (1-4, or 1-2) a tuple
    (multiple, attenuation 0-1023, waveform). f0: the note's frequency (multiple 1).
    Operator 1 (feedback) runs sample by sample; the others on whole arrays."""
    t = np.arange(n, dtype=np.int64)
    ph = [((t * round(m * f0 * (1 << 20) / fs)) & 0xFFFFF) >> 10 for m, _, _ in ops]
    w1, a1 = ops[0][2], ops[0][1]
    if fb:
        o1 = np.zeros(n, dtype=np.int64)
        f1 = f2 = 0
        p1 = ph[0].tolist()
        sh = 10 - fb
        for i in range(n):
            v = op_out(w1, p1[i] + ((f1 + f2) >> sh), a1)
            f1, f2 = f2, v
            o1[i] = v
    else:
        o1 = _out_np(w1, ph[0], a1)
    o = {1: o1}
    if family == "opn":
        for k in (2, 3, 4):
            m = sum((o[j] for j in OPN_MOD[alg][k - 2]), np.zeros(n, dtype=np.int64))
            o[k] = _out_np(0, ph[k - 1] + (m >> 1), ops[k - 1][1])
        return sum(o[k] for k in OPN_OUT[alg])
    am = family == "opl" and alg & 1               # OPL's AM connection: both sound
    o2 = _out_np(ops[1][2], ph[1] + (0 if am else o1 >> 1), ops[1][1])
    return o2 + (o1 if am else 0)


def shape(family: str, alg: int, fb: int, ops: list, f0: float, fs: float, points: int = 64):
    """Two periods of the channel's waveform (resampled to `points`, -100..100), and how
    alike its periods are (1: it repeats; low: noise). The period is the note's own, or
    twice it when an operator runs at half its frequency."""
    if not f0 or f0 <= 0:
        return None, 0.0
    per = fs / f0 * (2 if any(m == 0.5 for m, _, _ in ops) else 1)
    warm = int(2 * per) + 32
    total = min(warm + int(5 * per) + 2, 40000)
    x = run(family, alg, fb, ops, f0, fs, total)[warm:].astype(float)
    if len(x) < 2 * per + 2:
        return None, 0.0
    idx = np.arange(len(x))
    m = 128
    nper = int((len(x) - 2) / per)
    alike = []
    for j in range(max(0, nper - 1)):
        a = np.interp(j * per + per * np.arange(m) / m, idx, x)
        b = np.interp((j + 1) * per + per * np.arange(m) / m, idx, x)
        ea, eb = float(a @ a), float(b @ b)
        if ea and eb:
            alike.append(float(a @ b) / math.sqrt(ea * eb))
    pts = np.interp(2 * per * np.arange(points) / (points - 1), idx, x)
    top = float(np.abs(pts).max())
    if not top:
        return None, 0.0
    return [int(round(100 * v / top)) for v in pts], (sum(alike) / len(alike) if alike else 0.0)
