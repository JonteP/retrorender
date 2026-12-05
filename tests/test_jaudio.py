"""JAudio2 sequence interpreter on a hand-made BMS (python3 tests/test_jaudio.py)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from engines.jaudio.render import FxLine, analyse, sync_tracks  # noqa: E402
from engines.jaudio.seq import Sequence  # noqa: E402

import numpy as np  # noqa: E402

# tempo 120, program 5, two 48-tick notes, jump back to the first note (a loop)
data = bytes([
    0xE0, 0x00, 0x78,              # tempo 120
    0xE3, 0x05,                    # program 5
    0x3C, 0x00, 0x64, 0x30,        # gate note at 0x05: key 60, vel 100, 48 ticks
    0x40, 0x00, 0x64, 0x30,        # gate note: key 64
    0xC7, 0x00, 0x00, 0x05,        # jump to 0x05
])
s = Sequence(data, max_seconds=10, loops=2)
assert s.run() == "looped", s.loop
gates = [e for e in s.events if e.kind == "gate"]
assert [g.a[0] for g in gates[:3]] == [60, 64, 60], gates[:3]
assert all(g.track == "root" for g in gates)
# 48 ticks at tempo 120 / timebase 48 = 0.5 s per note
assert abs(gates[1].time - 0.5) < 0.02 and abs(gates[0].a[2] - 0.5) < 0.01
assert abs((s.loop[1] - s.loop[0]) - 1.0) < 0.02, s.loop
assert ("prog" in {e.kind for e in s.events})

# a marker track (only keys 24-31, bar counter in bank/program) is muted
m = bytearray([0xE0, 0x00, 0x98, 0xC1, 0x00, 0x00, 0x00, 0x0C, 0xF1, 0xFF, 0xFF, 0xFF])
body = bytearray()
for bar in range(5):
    body += bytes([0xE1, bar, bar])                 # bank/program = bar number
    body += bytes([0x18, 0x01, 0x6E, 0x80, 0x18])   # note-on key 24 id 1
    body += bytes([0xF1, 0x30, 0x81])               # wait 48, note off id 1
body += bytes([0xFF])
seq = Sequence(bytes(m) + bytes(body), max_seconds=10)
seq.run()
assert sync_tracks(seq.events) == {"root.0"}, sync_tracks(seq.events)
assert analyse(bytes(m) + bytes(body))[2] is False

# FX line: an impulse comes back after the delay through the filter taps
fx = FxLine(100)
x = np.zeros(400, np.float32); x[0] = 1.0
y = np.concatenate([fx.process(x[:150]), fx.process(x[150:])])
assert abs(y[99] - 0x1000 / 32768) < 1e-6 and abs(y[94] - 0x3FFF / 32768) < 1e-6, np.nonzero(y)[0][:4]
print("ok")

# --- JAudio 1 (Wind Waker) encoding: tempo, two gate notes, unconditional jump back ---
from engines.jaudio.seq1 import Sequence1  # noqa: E402
from engines.jaudio.rarc import read_rarc  # noqa: E402

ww = bytes([
    0xFD, 0x00, 0x78,              # tempo 120
    0x3C, 0x08, 0x64, 0x64, 0x60,  # at 0x03: key 60, 1 duration byte, vel 100, gate 100 %, 96 ticks
    0x40, 0x08, 0x64, 0x32, 0x60,  # key 64, gate 50 %
    0xC8, 0x00, 0x00, 0x00, 0x03,  # jump (always) to 0x03
])
s1 = Sequence1(ww, max_seconds=10, loops=2)
assert s1.run() == "looped"
g1 = [e for e in s1.events if e.kind == "gate"]
assert [g.a[0] for g in g1[:3]] == [60, 64, 60], g1[:3]
assert abs(g1[0].a[2] - 1.0) < 0.01 and abs(g1[1].a[2] - 0.5) < 0.01       # gate percentage
assert abs((s1.loop[1] - s1.loop[0]) - 2.0) < 0.02, s1.loop

# --- RARC: one folder with one file ---
def rarc(files):
    names = b"\0".join([b".", b".."] + [n for n, _ in files]) + b"\0"
    data = b"".join(d for _, d in files)
    entries = b""
    off = 0
    name_off = 5
    for n, d in files:
        entries += struct.pack(">HHBBHIII", 0, 0, 0x11, 0, name_off, off, len(d), 0)
        name_off += len(n) + 1
        off += len(d)
    nodes = struct.pack(">4sIHHI", b"ROOT", 0, 0, len(files), 0)
    info = struct.pack(">6I", 1, 0x20, len(files), 0x20 + len(nodes), len(names), 0x20 + len(nodes) + len(entries))
    info += b"\0" * 8
    body = info + nodes + entries + names
    header = struct.pack(">4sIIIIII", b"RARC", 0, 0x20, len(body), len(data), len(data), 0) + b"\0" * 4
    return header + body + data

import struct  # noqa: E402
arc = read_rarc(rarc([(b"song.bms", ww), (b"jingle.bms", b"\xff")]))
assert arc == {"song.bms": ww, "jingle.bms": b"\xff"}, list(arc)
print("ok: jaudio 1")

# --- Yaz0: literals plus an overlapping back-reference ---
from engines.jaudio.rarc import yaz0, read_barc  # noqa: E402
# flags 0b11000000: 'a', 'b', then run of 6 from distance 2 -> "abababab"
z = b"Yaz0" + struct.pack(">I", 8) + b"\0" * 8 + bytes([0xC0]) + b"ab" + bytes([0x40, 0x01])
assert yaz0(z) == b"abababab", yaz0(z)


def yaz0_literal(d):
    out = bytearray(b"Yaz0" + struct.pack(">I", len(d)) + b"\0" * 8)
    for i in range(0, len(d), 8):
        out += b"\xff" + d[i:i + 8]
    return bytes(out)


# --- Super Mario Sunshine layout: mSound.aaf (in a Yaz0 nintendo.szs) indexes Seqs/sequence.arc ---
import tempfile  # noqa: E402
from engines.jaudio import JAudioEngine  # noqa: E402


def barc(archive, entries):
    out = b"BARC----" + struct.pack(">II", 0, len(entries)) + archive.ljust(16, b"\0")
    for name, off, size in entries:
        out += name.ljust(14, b"\0") + struct.pack(">HIIII", 0, 0, 0, off, size)
    return out


raw = b"\xff" * 16 + ww + ww        # se.scom (silence), then two songs
idx = barc(b"sequence.arc", [(b"se.scom", 0, 16), (b"k_bianco.com", 16, len(ww)),
                             (b"t_title.com", 16 + len(ww), len(ww))])
assert read_barc(idx) == ("sequence.arc", [("se.scom", 0, 16), ("k_bianco.com", 16, len(ww)),
                                          ("t_title.com", 16 + len(ww), len(ww))])
aaf = struct.pack(">IIII", 4, 0x20, len(idx), 0) + struct.pack(">I", 0) + b"\0" * 12 + idx

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    (root / "AudioRes" / "Seqs").mkdir(parents=True)
    (root / "AudioRes" / "Banks").mkdir()
    (root / "data").mkdir()
    seqarc = root / "AudioRes" / "Seqs" / "sequence.arc"
    seqarc.write_bytes(raw)
    eng = JAudioEngine()
    assert eng.probe(seqarc) == []                  # no mSound.aaf anywhere yet
    assert eng.probe_deps(seqarc) == []
    nin = root / "data" / "nintendo.szs"
    nin.write_bytes(yaz0_literal(rarc([(b"mSound.aaf", aaf), (b"font.bfn", b"x")])))
    from engines.jaudio import _bankset  # noqa: E402
    _bankset.cache_clear()
    assert eng.probe_deps(seqarc) == [nin]          # a new cache key: measured again
    tracks = eng.probe(seqarc)
    assert [(t.index, t.title) for t in tracks] == [(1, "k_bianco"), (2, "t_title")], tracks
    assert tracks[0].loop_s and abs(tracks[0].loop_s - 2.0) < 0.05, tracks[0]

# --- Sunshine Yoshi drums: track 15 of music marked in the sound table stays muted ---
from engines.jaudio.render import track_names  # noqa: E402
from engines.jaudio.banks1 import parse_seq_swbits, YOSHI_PERCUSSION  # noqa: E402
def with15(prog):
    """root note + child track 15 (program `prog`) note"""
    return bytes([0xFD, 0x00, 0x78, 0xC1, 0x0F, 0, 0, 0x0F, 0x3C, 0x08, 0x64, 0x64, 0x30, 0xFF, 0xFF,
                  0xA4, 0x21, prog, 0x40, 0x08, 0x64, 0x64, 0x30, 0xFF])


yoshi, ex, other = with15(120), with15(120), with15(5)
assert track_names(yoshi, version=1) == ["root", "root.15"]
assert track_names(yoshi, version=1, held_mute=("root.15",)) == ["root"]
table = bytearray(0x50 + 0x10 * 5)
struct.pack_into(">HH", table, 6 + 4 * 16, 5, 0)         # category 16: 5 sequences from 0
struct.pack_into(">I", table, 0x50 + 0x10 * 2, YOSHI_PERCUSSION)
assert parse_seq_swbits(bytes(table), 0) == [0, 0, YOSHI_PERCUSSION, 0, 0]
raw2 = b"\xff" * 16 + ww + yoshi + ex + other
o = 16 + len(ww)
idx2 = barc(b"sequence.arc", [(b"se.scom", 0, 16), (b"k_bianco.com", 16, len(ww)),
                              (b"k_mare.com", o, len(yoshi)), (b"k_ex.com", o + len(yoshi), len(ex)),
                              (b"t_boss.com", o + 2 * len(yoshi), len(other))])
head = 0x30
aaf2 = (struct.pack(">IIII", 1, head, len(table), 0) + struct.pack(">IIII", 4, head + len(table), len(idx2), 0)
        + struct.pack(">I", 0)).ljust(head, b"\0") + bytes(table) + idx2
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp) / "AudioRes"
    (root / "Seqs").mkdir(parents=True)
    (root / "mSound.aaf").write_bytes(aaf2)
    seqarc = root / "Seqs" / "sequence.arc"
    seqarc.write_bytes(raw2)
    eng = JAudioEngine()
    tr = {t.index: t for t in eng.probe(seqarc)}
    assert sorted(tr) == [1, 2, 3, 4], tr
    # marked: muted; unmarked with the marked songs' track-15 instrument: muted too;
    # unmarked with another instrument on track 15, or no track 15: left alone
    assert [eng._held_mute(seqarc, i) for i in (1, 2, 3, 4)] == [(), ("root.15",), ("root.15",), ()]
    assert eng.voices(seqarc, tr[2]) == ["root"], eng.voices(seqarc, tr[2])
    assert len(b"".join(eng.render(seqarc, tr[2], 4410))) == 4410 * 4
    # studio view: channels with notes, the held-muted one flagged; the listener's mute
    # list (track.extra["mute"]) replaces the game's
    st = eng.analyse(seqarc, tr[2], 10.0)
    assert [(c["id"], c["name"], c["muted"]) for c in st["channels"]] == [
        ("root", "Main", False), ("root.15", "Track 15", True)], st["channels"]
    assert [(n[0], n[3]) for n in st["notes"]] == [(0, 0x3C), (1, 0x40)], st["notes"]
    assert st["instruments"][st["notes"][1][5]]["name"] == "Bank 0 · Prog 120"
    from engines.base import TrackInfo as TI  # noqa: E402
    assert eng._mute(seqarc, tr[2]) == ("root.15",)
    assert eng._mute(seqarc, TI(index=2, title="", extra={"mute": []})) == ()
    assert eng._mute(seqarc, TI(index=2, title="", extra={"mute": ["root"]})) == ("root",)
    # live: a mute file changed while it plays (studio view) is taken between chunks
    mf = Path(tmp) / "mute"
    mf.write_text("")
    gen = eng.render(seqarc, TI(index=2, title="", extra={"mute_file": str(mf)}), 44100)
    first = next(gen)
    import os as _os
    mf.write_text("root,root.15")
    _os.utime(mf, ns=(1, 1))
    assert len(first + b"".join(gen)) == 44100 * 4
print("ok: sunshine")

# --- a late start (seeking, muting in the studio) sounds the same as playing up to there ---
import numpy as np  # noqa: E402
from types import SimpleNamespace as NS  # noqa: E402
import engines.jaudio.render as jr  # noqa: E402

wave = NS(rate=32000, loop=True, loop_start=0, loop_end=320, base_key=60, aw="x.aw")
jr_decode = jr.decode
jr.decode = lambda w: np.sin(np.arange(400) * 2 * np.pi / 32).astype(np.float32)
bank = NS(lookup=lambda b, p, k, v: (NS(perc=None, volume=1.0, pitch=1.0, oscs=[]),
                                     NS(volume=1.0, pitch=1.0), wave, {}), fx=None)
try:
    seq = with15(120)                       # notes on root and child track 15
    full = np.concatenate(list(jr.stream(seq, bank, 22050, 1.0, fx_send=0, version=1, chunk_s=0.1)))
    late = np.concatenate(list(jr.stream(seq, bank, 22050, 1.0, fx_send=0, version=1, chunk_s=0.1,
                                         start_s=0.33)))       # whole chunks skipped, one cut
    k = int(0.33 * 22050)
    assert len(late) == len(full) - k, (len(late), len(full))
    assert np.allclose(late, full[k:], atol=1e-5), np.abs(late - full[k:]).max()
    assert np.abs(full[k:]).max() > 0.01
finally:
    jr.decode = jr_decode
print("ok: late start")

# --- studio view: a voice's envelope and release are followed ---
wave = NS(rate=32000, loop=True, loop_start=0, loop_end=320, base_key=60, aw="x.aw", count=400, fmt=3, length=800)
osc = NS(target=0, rate=1.0, table=[(0, 300, 32767), (0xE, 0, 0)], rel=[(0, 300, 0), (0xF, 0, 0)],
         scale=1.0, vertex=0.0)                 # attack 0.5 s, hold, release 0.5 s (600 units/s)
bank = NS(lookup=lambda b, p, k, v: (NS(perc=None, volume=1.0, pitch=1.0, oscs=[osc]),
                                     NS(volume=1.0, pitch=1.0), wave, {}))
st = jr.notes(ww, version=1, seconds=2.6, bankset=bank)
n1, n2 = st["notes"][0], st["notes"][1]
assert (n1[3], n2[3]) == (60, 64) and abs(n2[1] - 1.0) < 0.01, st["notes"][:2]
levels = [p[2] for p in n1[6]]
assert levels[0] == 0 and max(levels) >= 114 and n1[4] == max(levels), levels   # velocity 100: -4 dB
peak = next(p[0] for p in n1[6] if p[2] == max(levels))
assert 0.4 < peak < 0.6, n1[6]                  # the attack takes half a second
assert 1.4 < n1[2] < 1.55, n1                   # held 1 s, then the release
print("ok: studio levels")
