"""VGMRips: the systems page, pack lists over several pages, Mega Drive/Genesis shown once,
arcade boards as "Arcade", downloads (python3 tests/test_vgmrips.py). The HTML below
follows the markup of vgmrips.net's pages, cut down."""
import io
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from catalog import Catalog  # noqa: E402
from online import Online, parse_vgmrips_packs, parse_vgmrips_systems  # noqa: E402
from settings import Settings  # noqa: E402

B = "https://vgmrips.net"


def system(ref, name, n):
    return f'''<div class="system col-md-3"><a href="{B}/packs/system/{ref}"><img src="{B}/packs/icons/systems/{ref}.png" alt=""></a>
    <div class="name"><a href="{B}/packs/system/{ref}">{name}</a> <span class="badge">{n} packs</span></div></div>'''


def pack(slug, title, zpath, songs, size, systems, chips=("YM2612",), composer="Masato Nakamura"):
    sys_links = "".join(f'<a class="badge" href="{B}/packs/system/{r}">{n}</a>' for r, n in systems)
    chip_links = "".join(f'<a class="badge" href="{B}/packs/chip/{c.lower()}">{c}</a>' for c in chips)
    return f'''<div class="result row" id="pack-1">
    <div class="image hidden-xs col-sm-3 col-md-2"><a href="{B}/packs/pack/{slug}"><img src="{B}/packs/images/small/x.png" alt="{title}"></a></div>
    <div class="details col-xs-12 col-sm-9 col-md-10">
    <h2 class="clearfix title">
      <a href="{B}/packs/pack/{slug}#autoplay"><span class="icon-play"> </span></a>
      <a href="{B}/packs/pack/{slug}">{title}</a>
      <a class="download" href="{B}/files/{zpath}"><small>{songs} songs &bull;
{size}</small> <span class="icon icon-download"></span></a>
    </h2>
    <table class="info clearfix">
      <tr class="chips"><th>Chips:</th><td>{chip_links}</td></tr>
      <tr class="developers"><th>Developer:</th><td><a class="badge" title="Sega" href="{B}/packs/company/sega">Sega</a></td></tr>
      <tr class="publishers"><th>Publisher:</th><td><a class="badge" title="Sega" href="{B}/packs/company/sega">Sega</a></td></tr>
      <tr class="systems"><th>Systems:</th><td>{sys_links}</td></tr>
      <tr class="composers"><th>Composer:</th><td><a class="badge" title="{composer}" href="{B}/packs/composer/x">{composer}</a></td></tr>
    </table>
    <small>39 downloads &bull; 142732 views &bull; released 10.12.2005 &bull; updated 19.12.2021</small>
    </div></div>'''


MD = [("sega/mega-drive", "Mega Drive"), ("sega/genesis", "Genesis")]
SONIC2 = pack("sonic-2", "Sonic the Hedgehog 2", "MegaDrive/Sonic_the_Hedgehog_2_%28Sega_Mega_Drive%29.zip",
              25, "848.96 KB", MD)
SOR = pack("sor", "Streets of Rage &amp; Friends", "MegaDrive/Streets_of_Rage_%28Sega_Mega_Drive%29.zip",
           19, "1.2 MB", MD, composer="Yuzo Koshiro")
SF2 = pack("sf2-cps", "Street Fighter II", "Arcade/Capcom/Street_Fighter_II_%28CP_System%29.zip",
           40, "2.01 MB", [("capcom/cp-system", "CP System")], chips=("YM2151", "OKIM6295"),
           composer="Yoko Shimomura")
SITE = {
    f"{B}/packs/systems/": "<html>" + system("sega/mega-drive", "Mega Drive", 2) + system("sega/genesis", "Genesis", 2)
                           + system("capcom/cp-system", "CP System", 1) + "</html>",
    f"{B}/packs/system/sega/mega-drive?p=0": "Packs 1 to 1 of 2 total" + SONIC2,
    f"{B}/packs/system/sega/mega-drive?p=1": "Packs 2 to 2 of 2 total" + SOR,
    f"{B}/packs/system/sega/genesis?p=0": "Packs 1 to 2 of 2 total" + SONIC2 + SOR,
    f"{B}/packs/system/capcom/cp-system?p=0": "Packs 1 to 1 of 1 total" + SF2,
}

systems = parse_vgmrips_systems(SITE[f"{B}/packs/systems/"])
# the count in a link of its own before the name, the name only as the icon's alt: still found
odd = parse_vgmrips_systems(
    f'<div class="system"><a href="{B}/packs/system/nec/pc-9801"><span class="badge">12 packs</span></a>'
    f'<a href="{B}/packs/system/nec/pc-9801">PC-9801</a></div>'
    f'<div class="system"><a href="{B}/packs/system/sega/pico"><img src="x.png" alt="Pico"></a>'
    f'<a href="{B}/packs/system/sega/pico">1 pack</a></div>')
assert [(x["name"], x["packs"]) for x in odd] == [("PC-9801", 12), ("Pico", 1)], odd
from online import VgmripsSource  # noqa: E402
names = [{"ref": "konami/arcade", "name": "Arcade"}, {"ref": "snk/arcade", "name": "Arcade"},
         {"ref": "atari/400", "name": "400"}, {"ref": "sega/genesis", "name": "Genesis"}]
VgmripsSource.display_names(names)
assert [x["name"] for x in names] == ["Arcade (Konami)", "Arcade (SNK)", "400 (Atari)", "Genesis (Sega)"], names
assert names[2]["platform"] == "Atari 400"
assert [(x["ref"], x["name"], x["packs"]) for x in systems] == \
    [("sega/mega-drive", "Mega Drive", 2), ("sega/genesis", "Genesis", 2), ("capcom/cp-system", "CP System", 1)], systems
packs, total = parse_vgmrips_packs(SITE[f"{B}/packs/system/sega/genesis?p=0"])
assert total == 2 and len(packs) == 2
p = packs[0]
assert (p["title"], p["name"], p["size"], p["songs"], p["modified"]) == \
    ("Sonic the Hedgehog 2", "Sonic_the_Hedgehog_2_(Sega_Mega_Drive).zip", "849K", 25, "2021-12-19"), p
assert p["chips"] == ["YM2612"] and p["composers"] == ["Masato Nakamura"] and p["developer"] == "Sega"
assert p["systems"] == ["sega/mega-drive", "sega/genesis"] and not p["arcade"]
assert packs[1]["title"] == "Streets of Rage & Friends"


def fake_get(url, dest=None):
    if dest is None:
        if url in SITE:
            return SITE[url]
        raise OSError("404 " + url)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("01 Title.vgz", b"V" * 1000)
        z.writestr("Sonic.png", b"P")
    dest.write_bytes(buf.getvalue())


tmp = Path(tempfile.mkdtemp())
lib, meta = tmp / "lib", tmp / "meta"
lib.mkdir(), meta.mkdir()
settings = Settings(meta, True)
cat = Catalog(meta / "catalog.sqlite")
changes = []
o = Online({"joshw": {"delay_s": 0}}, cat, lib, on_change=lambda: changes.append(1),
           settings=settings, worker=False)
o._http = fake_get
assert o.describe_sources()["vgmrips"]["dynamic"] and o.describe_sources()["vgmrips"]["known"] == {}
settings.update("online", {"sources": {"vgmrips": {"enabled": True, "systems": []}}})
o.refresh_all()
assert o.jobs.get()[:2] == ("known", "vgmrips")
o._refresh_known("vgmrips", False)
known = o.describe_sources()["vgmrips"]["known"]
assert known == {"capcom-cp-system": "CP System (Capcom)", "sega-genesis": "Genesis (Sega)",
                 "sega-mega-drive": "Mega Drive (Sega)"}, known
assert o.platform("sega-genesis", "vgmrips") == "Sega Mega Drive"

settings.update("online", {"sources": {"vgmrips": {"enabled": True,
                                                    "systems": ["sega-mega-drive", "sega-genesis", "capcom-cp-system"]}}})
for s in ("sega-mega-drive", "sega-genesis", "capcom-cp-system"):
    o._refresh("vgmrips", s, force=True)
total, rows = o.search(source="vgmrips")
assert total == 3, rows                               # Mega Drive and Genesis: each pack once
assert o.search(platform="Sega Mega Drive")[0] == 2
assert o.platform("capcom-cp-system", "vgmrips") == "Arcade"      # learnt from files/Arcade/
assert o.search(platform="Arcade")[1][0]["title"] == "Street Fighter II"
assert o.search(q="koshiro")[1][0]["title"] == "Streets of Rage & Friends"   # composers are searched
assert o.search(q="Mario")[0] == 0

rid = o.search(q="Sonic")[1][0]["id"]
o.fetch(rid, pin=True)
o._fetch(*o.fetches.get()[1:])
r = o.get(rid)
assert r["state"] == "pinned", r
d = lib / r["local_dir"]
assert d.parts[-3:-1] == ("vgmrips", "sega-mega-drive") and (d / "01 Title.vgz").is_file(), d
assert '"platform": "Sega Mega Drive"' in (d / ".source.json").read_text()
assert dict(o.synced_dirs()) == {d.parent: "Sega Mega Drive"}
print("vgmrips: ok")
