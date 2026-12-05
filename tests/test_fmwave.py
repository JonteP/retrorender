"""The computed FM waveforms (engines/fmwave.py): python3 tests/test_fmwave.py"""
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from engines.fmwave import op_out, run, shape  # noqa: E402

# an operator alone is a sine: full level at a quarter period, silent at full attenuation
assert op_out(0, 256, 0) == max(op_out(0, p, 0) for p in range(1024)) and op_out(0, 768, 0) < 0
assert op_out(0, 256, 1023) < 10
# OPL waveforms: half sine is silent in the second half, |sin| never negative
assert op_out(1, 768, 0) == 0 and min(op_out(2, p, 0) for p in range(1024)) >= 0

# OPN algorithm 7 with only operator 4 sounding: a sine at the note's frequency
w, alike = shape("opn", 7, 0, [(1, 1023, 0), (1, 1023, 0), (1, 1023, 0), (1, 0, 0)], 440.0, 53267.0)
# (two periods in 64 points: nearly all of it at 2 cycles; the phase it starts at varies)
mag = [abs(sum(v * complex(math.cos(2 * math.pi * f * k / 63), -math.sin(2 * math.pi * f * k / 63))
               for k, v in enumerate(w[:63]))) for f in range(1, 8)]
assert alike > 0.99 and mag.index(max(mag)) == 1 and mag[1] > 5 * max(mag[2:]), (alike, mag)

# a modulated tone repeats; a modulator at full level and full feedback is noise (an FM
# drum, as in the Title Demo VGM's channels 1-2)
assert shape("opl", 0, 3, [(2, 120, 0), (1, 0, 0)], 220.0, 49716.0)[1] > 0.95
assert shape("opl", 0, 7, [(3, 11, 0), (5, 179, 0)], 49.0, 55556.0)[1] < 0.6
# feedback runs sample by sample, the rest on arrays: same as a plain loop would give
x = run("opn", 0, 5, [(1, 0, 0), (2, 100, 0), (1, 200, 0), (1, 0, 0)], 300.0, 53267.0, 2000)
assert len(x) == 2000 and max(abs(v) for v in x) > 1000
print("fmwave: ok")
