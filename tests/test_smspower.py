"""SMS Power!: the one-page pack list, systems, downloads (python3 tests/test_smspower.py).
The HTML follows the markup of www.smspower.org/Music/VGMs, cut down."""
import io
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from catalog import Catalog  # noqa: E402
from online import Online, parse_smspower_vgms  # noqa: E402
from settings import Settings  # noqa: E402


def item(slug, text):
    return f"""<div class='item' >
<div class='img'><a class='wikilink' href='/Music/{slug}'><img src='https://www.smspower.org/uploads/Music/{slug}.png' alt='' /></a></div>
<div class='text' >
<p>{text}
</p></div>
</div>"""


PAGE = "<div class='fpltemplate'><div class='vgms' >" + "".join([
    item("AlexKiddInMiracleWorld-SMS", "<a class='wikilink' href='/Music/AlexKiddInMiracleWorld-SMS'>Alex Kidd in Miracle World</a>\n<br clear='all' />\nSMS\n/ PSG"),
    item("BubbleBobble-SMS-50Hz", "<a class='wikilink' href='/Music/BubbleBobble-SMS-50Hz'>Bubble Bobble</a>\n(50Hz)\n<br clear='all' />\nSMS\n/ PSG"),
    item("BIOS-SMS", "SMS\n/ PSG / YM2413"),
    item("Zoop-GG", "<a class='wikilink' href='/Music/Zoop-GG'>Zoop</a>\n<br clear='all' />\nGG\n/ PSG"),
    item("007JamesBond-SG", "<a class='wikilink' href='/Music/007JamesBond-SG'>007 James Bond</a>\n<br clear='all' />\nOMV\n/ PSG"),
]) + "</div></div>"

packs = parse_smspower_vgms(PAGE)
assert [(p["slug"], p["title"], p["system"], p["chips"]) for p in packs] == [
    ("AlexKiddInMiracleWorld-SMS", "Alex Kidd in Miracle World", "SMS", ["PSG"]),
    ("BubbleBobble-SMS-50Hz", "Bubble Bobble (50Hz)", "SMS", ["PSG"]),
    ("BIOS-SMS", "BIOS", "SMS", ["PSG", "YM2413"]),
    ("Zoop-GG", "Zoop", "GG", ["PSG"]),
    ("007JamesBond-SG", "007 James Bond", "OMV", ["PSG"])], packs

requests = []


def fake_get(url, dest=None):
    requests.append(url)
    if dest is None:
        if url == "https://www.smspower.org/Music/VGMs":
            return PAGE
        raise OSError("404 " + url)
    assert url == "https://www.smspower.org/uploads/Music/AlexKiddInMiracleWorld-SMS.zip", url
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("01 Title Screen.vgz", b"V" * 100)
    dest.write_bytes(buf.getvalue())


tmp = Path(tempfile.mkdtemp())
lib, meta = tmp / "lib", tmp / "meta"
lib.mkdir(), meta.mkdir()
settings = Settings(meta, True)
o = Online({"joshw": {"delay_s": 0}}, Catalog(meta / "catalog.sqlite"), lib, on_change=lambda: None,
           settings=settings, worker=False)
o._http = fake_get
d = o.describe_sources()["smspower"]
assert d["known"]["gg"] == "Sega Game Gear" and d["systems"] == ["sms", "gg"] and not d["enabled"]
settings.update("online", {"sources": {"smspower": {"enabled": True, "systems": ["sms", "gg"]}}})
o._refresh("smspower", "sms", force=True)
o._refresh("smspower", "gg", force=True)
assert requests.count("https://www.smspower.org/Music/VGMs") == 1        # one page for all systems
assert o.search(platform="Sega Master System")[0] == 3
assert o.search(platform="Sega Game Gear")[1][0]["title"] == "Zoop"
assert o.search(q="James")[0] == 0                                         # OMV is not switched on
rid = o.search(q="Alex Kidd")[1][0]["id"]
o.fetch(rid, pin=False)
o._fetch(*o.fetches.get()[1:])
r = o.get(rid)
assert r["state"] == "temporary" and (lib / r["local_dir"] / "01 Title Screen.vgz").is_file(), r
assert r["tags"] == "PSG"
print("smspower: ok")

# SMS Power's FM versions use the YM2413, which libgme only stubs: they go to libvgm
import struct  # noqa: E402
import tempfile  # noqa: E402
from engines.vgmfile import parse as parse_vgm  # noqa: E402


def vgm(clocks: dict) -> bytes:
    h = bytearray(0x40)
    h[0:4] = b"Vgm "
    struct.pack_into("<II", h, 4, 0x3C + 1, 0x150)
    for off, clk in clocks.items():
        struct.pack_into("<I", h, off, clk)
    struct.pack_into("<I", h, 0x34, 0x0C)
    return bytes(h) + b"\x66"


with tempfile.TemporaryDirectory() as tmp:
    psg, fm = Path(tmp) / "psg.vgm", Path(tmp) / "fm.vgm"
    psg.write_bytes(vgm({0x0C: 3579545}))
    fm.write_bytes(vgm({0x0C: 3579545, 0x10: 3579545}))
    assert parse_vgm(psg).gme_compatible and not parse_vgm(fm).gme_compatible
print("ok: ym2413 to libvgm")

# VGM routing: libvgm (exact cores) whenever vgm2wav is there, libgme only without it
from engines import Registry  # noqa: E402
with tempfile.TemporaryDirectory() as tmp:
    psg = Path(tmp) / "psg.vgm"
    psg.write_bytes(vgm({0x0C: 3579545}))
    reg = Registry({"engines": {"vgm2wav_cli": "/bin/true"}})
    reg.libvgm.cli, reg.libvgm.ffmpeg = "/bin/true", "/bin/true"
    assert reg.for_path(psg) is reg.libvgm
    reg.libvgm.cli = None
    assert reg.for_path(psg) is reg.gme
    assert reg.libvgm.cores.startswith("YM2612=NUKE")
print("ok: vgm routing")
