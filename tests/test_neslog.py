"""The NES register-log decoder (studio view) on hand-written NSFPlay logs."""
import struct
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from engines.neslog import analyse, mask, nsf_timing   # noqa: E402


def nsf(chips=0, pal=False) -> Path:
    h = bytearray(0x80)
    h[0:5] = b"NESM\x1a"
    struct.pack_into("<H", h, 0x6E, 16639)
    struct.pack_into("<H", h, 0x78, 19997)
    h[0x7A], h[0x7B] = int(pal), chips
    p = Path(tempfile.mkdtemp()) / "t.nsf"
    p.write_bytes(bytes(h) + bytes(16))
    return p


def log(init, frames):
    """init: writes before the first play call; frames: {frame: writes}, up to the last"""
    out = ["BEGIN(\"t\")", "INIT(00,00)"] + [f"WRITE({a:04X},{v:02X})" for a, v in init]
    for n in range(max(frames) + 1):
        out.append(f"PLAY({n})")
        out += [f"WRITE({a:04X},{v:02X})" for a, v in frames.get(n, [])]
    return "\n".join(out)


assert nsf_timing(nsf()) == (0.016639, 1789773)
assert nsf_timing(nsf(pal=True)) == (0.019997, 1662607)

# pulse 1: constant volume, A4 (timer 253), held (halt bit); an octave up at frame 60;
# off ($4015) at frame 120
p = nsf()
d = analyse(log([(0x4015, 0x0F), (0x4000, 0xBF), (0x4002, 0xFD), (0x4003, 0x08)],
                {60: [(0x4002, 0x7E)], 120: [(0x4015, 0x00)], 130: []}), p, 3.0)
assert [c["id"] for c in d["channels"]] == ["2A03.0.0"] and d["channels"][0]["group"] == "2A03"
n = d["notes"]
assert [round(x[3]) for x in n] == [69, 81] and abs(n[0][1]) < 1e-9 and abs(n[1][1] - 60 * 0.016639) < 1e-3, n
assert abs(n[1][1] + n[1][2] - 120 * 0.016639) < 1e-3 and d["instruments"][n[0][5]]["name"] == "Pulse 50%"

# the envelope (not constant volume, period 3): decays from 15 by one every 4/240 s, to
# silence after ~0.25 s; the length counter (index 1: 254 half frames) does not end it first
d = analyse(log([(0x4015, 0x01), (0x4000, 0x83), (0x4002, 0xFD), (0x4003, 0x08)], {40: []}), p, 1.0)
(n,) = d["notes"]
assert 0.2 < n[2] < 0.3, n
# the length counter (index 3: 2 half frames) ends a held-volume note after one frame
d = analyse(log([(0x4015, 0x01), (0x4000, 0x9F), (0x4002, 0xFD), (0x4003, 0x18)], {10: []}), p, 1.0)
(n,) = d["notes"]
assert n[2] < 0.03, n

# triangle: the linear counter (control set, reload 127) holds it; reload 0 silences it
d = analyse(log([(0x4015, 0x04), (0x4008, 0xFF), (0x400A, 0x7E), (0x400B, 0x08)],
                {30: [(0x4008, 0x80)], 40: []}), p, 1.0)
(n,) = d["notes"]
assert round(n[3]) == 69 and abs(n[2] - 31 * 0.016639) < 0.02, n

# DMC: a sample started by $4015 bit 4, length from $4013 and the rate; another start
# while it plays does nothing; the same sample again later is the same row
d = analyse(log([(0x4010, 0x0F), (0x4012, 0x00), (0x4013, 0x10), (0x4015, 0x10)],
                {2: [(0x4015, 0x10)], 30: [(0x4015, 0x00), (0x4015, 0x10)], 40: []}), p, 1.0)
dm = d["notes"]
assert len(dm) == 2 and dm[0][3] == dm[1][3], dm
assert abs(dm[0][2] - 257 * 8 / (1789773 / 54)) < 0.002, dm

# expansions: VRC6 pulse and saw, VRC7, 5B, N163 and FDS, as their own groups
p = nsf(chips=0x3F)
d = analyse(log([(0x9000, 0x3F), (0x9001, 0xFD), (0x9002, 0x80),
                 (0xB000, 0x20), (0xB001, 0x21), (0xB002, 0x81),
                 (0x9010, 0x30), (0x9030, 0x30), (0x9010, 0x10), (0x9030, 0xAD), (0x9010, 0x20), (0x9030, 0x19),
                 (0xC000, 7), (0xE000, 0x3E), (0xC000, 0), (0xE000, 0xFD), (0xC000, 8), (0xE000, 0x0F),
                 (0xF800, 0x7C), (0x4800, 0xE1), (0xF800, 0x78), (0x4800, 0x00), (0xF800, 0x7A), (0x4800, 0x20),
                 (0xF800, 0x7F), (0x4800, 0x0F),
                 (0x4080, 0xA0), (0x4082, 0x00), (0x4083, 0x04)], {30: []}), p, 0.6)
ids = [c["id"] for c in d["channels"]]
assert ids == ["VRC6.0.12", "VRC6.0.14", "VRC7.0.15", "FDS.0.5", "N163.0.21", "5B.0.9"], ids
key = {d["channels"][x[0]]["id"]: round(x[3]) for x in d["notes"]}
# the pitches measured from NSFPlay's own output for these writes
assert key == {"VRC6.0.12": 69, "VRC6.0.14": 69, "VRC7.0.15": 76, "FDS.0.5": 69, "N163.0.21": 108, "5B.0.9": 57}, key
assert d["instruments"][[x for x in d["notes"] if d["channels"][x[0]]["id"] == "VRC7.0.15"][0][5]]["name"] == "Instrument 3"

# the sweep: pulse 1 swept up (negate, shift 3, divider 3) rises to silence by ~0.9 s,
# as NSFPlay plays it (pitch at 0.3 s and 0.5 s measured there: 78.0 and 92.4)
p = nsf()
d = analyse(log([(0x4015, 0x01), (0x4000, 0xBF), (0x4001, 0xBB), (0x4002, 0xFD), (0x4003, 0x09)],
                {n: [] for n in range(72)}), p, 1.2)


def key_at(t):
    return [x[3] for x in d["notes"] if x[1] - 1e-6 <= t < x[1] + x[2]][0]


assert abs(key_at(0.3) - 78.0) < 0.5 and abs(key_at(0.5) - 92.4) < 0.5, d["notes"][:4]
end = max(x[1] + x[2] for x in d["notes"])
assert 0.88 < end < 0.94, end
# ... and a period of $500 with the sweep off still mutes (its target, $A00, is past $7FF)
d = analyse(log([(0x4015, 0x01), (0x4000, 0xBF), (0x4001, 0x00), (0x4002, 0x00), (0x4003, 0x0D)], {10: []}), p, 0.3)
assert d["notes"] == [], d["notes"]

# FDS envelope: gain 32 set directly, then down at speed 2 (with $408A = $E8): one step
# every 8 * 3 * 232 CPU cycles, silent after ~0.1 s (NSFPlay: about 60% at 0.05 s)
p = nsf(chips=0x04)
d = analyse(log([(0x4080, 0xA0), (0x4082, 0x00), (0x4083, 0x04), (0x4080, 0x02)], {n: [] for n in range(20)}), p, 0.3)
(n,) = d["notes"]
lv = {round(q[0], 3): q[2] for q in n[6]}
assert 0.08 < n[2] < 0.12 and 55 < [v for t, v in lv.items() if t <= 0.05][-1] < 75, n

# FDS: each waveform its own instrument, numbered as they appear (the same one again is
# the same instrument)
p = nsf(chips=0x04)
sq = [(0x4040 + i, 63 if i < 32 else 0) for i in range(64)]
saw = [(0x4040 + i, i) for i in range(64)]
d = analyse(log([(0x4089, 0x80)] + sq + [(0x4089, 0x00), (0x4080, 0xA0), (0x4082, 0x00), (0x4083, 0x04)],
                {5: [(0x4083, 0x80), (0x4089, 0x80)] + saw + [(0x4089, 0x00), (0x4083, 0x04)],
                 10: [(0x4083, 0x80), (0x4089, 0x80)] + sq + [(0x4089, 0x00), (0x4083, 0x04)], 15: []}), p, 0.3)
assert [d["instruments"][x[5]]["name"] for x in d["notes"]] == ["Wave 1", "Wave 2", "Wave 1"], d["instruments"]

# no $4015 write at all (Dr. Mario): the NSF player has enabled the channels before init
p = nsf()
d = analyse(log([(0x4000, 0xBF), (0x4002, 0xFD), (0x4003, 0x08)], {10: []}), p, 0.3)
assert len(d["notes"]) == 1, d["notes"]

assert mask(["2A03.0.0", "VRC6.0.14", "N163.0.21", "x"]) == 1 | 1 << 14 | 1 << 21
print("ok: nes")
