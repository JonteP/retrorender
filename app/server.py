"""Retrorender: renders retro and chiptune files in real time over HTTP.

GET / (or /ui)                          web UI (login required)
GET /api/...                            web UI API (login required)
GET /health
GET /browse?path=<folder>               folders and playable files
GET /info?path=<file>[&policy params]   subtracks, metadata and planned play time
GET /render?path=<file>&sub=<n>[&fmt=wav|flac|mp3][&loops=&min_s=&max_s=&default_s=&fade_s=]
GET /art/<album id>                     album cover (no login; for network players)
GET /live?sid=<id>[&mute=<ids>][&pos=<s>&playing=0|1]  a stream started with &live=<id>
                                        (studio view): change its mutes while it plays,
                                        and say where the player is (the stream keeps pace)
GET /m3u?path=<folder or file>          playlist of render URLs (for VLC etc.)
GET /rescan                             re-index the library now
GET /catalog                            catalog status: duplicates (identical files), game keys
GET /meta/show?path=<folder or file>    show album.toml (generated if missing)
GET /meta/regenerate?path=<folder/file> regenerate one album.toml (an edited one is backed up)
GET /meta/regenerate-all[?path=<folder>] forced regeneration: first shows a warning,
                                        runs only with &confirm=yes (everything backed up)
GET /rest/...                           Subsonic API (Music Assistant, Subsonic apps)
"""
from __future__ import annotations

import itertools
import dataclasses
import json
import logging
import os
import re
import select
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from engines import EngineError, Registry
from catalog import Catalog, chips_for
from online import Online
from library import Library
from meta import MetaStore
from policy import loop_lead, plan, settings_for, shape, skip_frames
from subsonic import Subsonic
from web import WebUI

VERSION = "0.46.0"
BUILD = {"commit": os.environ.get("RETRO_BUILD_COMMIT", "local")[:7],
         "date": os.environ.get("RETRO_BUILD_DATE", "")}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")

CONFIG_PATH = os.environ.get("RETRO_CONFIG", "/config/config.toml")
CFG: dict = tomllib.loads(Path(CONFIG_PATH).read_text()) if Path(CONFIG_PATH).is_file() else {}
LIBRARY = Path(os.environ.get("RETRO_LIBRARY", CFG.get("library", "/library"))).resolve()
SAMPLE_RATE = int(CFG.get("sample_rate", 44100))
REG = Registry(CFG)


@lru_cache(maxsize=8192)
def _probe(path: str, mtime: float, size: int):
    """Probe a file, using the SQLite catalog as a persistent cache."""
    P = Path(path)
    eng = REG.for_path(P)
    if eng is None:
        return None, []
    try:
        rel = str(P.relative_to(LIBRARY))
    except ValueError:
        rel = None
    # an engine that changes what probe() reports bumps probe_version, so the stored
    # results of the older version are measured again
    key = eng.name if getattr(eng, "probe_version", 1) == 1 else f"{eng.name}@{eng.probe_version}"
    try:
        deps = eng.probe_deps(P)
    except Exception:
        deps = []
    if deps:
        # files the result depends on (banks next to a sequence): adding or changing one
        # gives a new key, so the file is measured again
        import hashlib
        stamp = "|".join(f"{d}:{d.stat().st_mtime_ns}:{d.stat().st_size}" for d in deps)
        key += "#" + hashlib.sha1(stamp.encode()).hexdigest()[:12]
    tracks = CAT.get_probe(rel, size, mtime, key) if rel else None
    if tracks is None:
        tracks = eng.probe(P)
        if rel:
            CAT.put_probe(rel, size, mtime, key, tracks, chips_for(P, tracks))
    return eng, tracks


def probe(p: Path):
    st = p.stat()
    return _probe(str(p), st.st_mtime, st.st_size)


_meta_dir = os.environ.get("RETRO_META", CFG.get("meta_dir", "/meta"))
META = MetaStore(Path(_meta_dir).resolve() if _meta_dir else None, LIBRARY)
CAT = Catalog(META.root / "catalog.sqlite" if META.writable else None)
LIB = Library(LIBRARY, REG, CFG, probe, SAMPLE_RATE, META, CAT)
SUB = Subsonic(LIB, CFG)
from settings import Settings  # noqa: E402
SETTINGS = Settings(META.root if META.enabled else None, META.writable)
JOSHW = Online(CFG, CAT, LIBRARY, settings=SETTINGS,
               on_change=lambda: threading.Thread(target=LIB.scan, daemon=True).start())
LIB.synced_platform = JOSHW.platform
JOSHW.playable_exts = {e for eng in REG.engines for e in eng.extensions}
SUB.on_star = JOSHW.pin_dir


def health() -> dict:
    return {"ok": True, "version": VERSION, "build": BUILD, "update": UPD.status(),
            "library": str(LIBRARY),
            "meta": {"dir": str(META.root) if META.enabled else None,
                     "writable": META.writable},
            "catalog": CAT.stats(),
            "index": {"scanning": LIB.scanning, "hashing": LIB._hashing,
                      "artists": len(LIB.index.artists),
                      "albums": len(LIB.index.albums),
                      "genres": len(LIB.index.genres),
                      "songs": len(LIB.index.songs),
                      "built": LIB.index.built},
            "engines": [e.name for e in REG.engines],
            "missing": REG.missing,
            "online": {"enabled": JOSHW.enabled, "systems": JOSHW.active()},
            "studio": STUDIO.status,
            "diagnostics": REG.diagnostics()}


from updates import UpdateCheck  # noqa: E402
UPD = UpdateCheck(CFG, BUILD)
from playlists import Playlists  # noqa: E402
PLAYLISTS = Playlists(META.root if META.enabled else None, META.writable, lambda: LIB.index)
SUB.playlists = PLAYLISTS
from covers import CoverFetcher, ShapeCache  # noqa: E402
LIB.settings = SETTINGS
LIB.shaper = ShapeCache(META.root / "_cache" / "covers" if META.writable else None)
COVERS = CoverFetcher(LIB, SETTINGS)
LIB.after_scan = [COVERS.start]               # fetch covers for new albums


def _settings_changed(section, old, new):
    if section == "online":
        JOSHW.refresh_all()                       # lists of newly switched-on systems
        JOSHW.evict()                             # a smaller cache limit applies at once
        return
    if section != "covers":
        return
    WEB._rcovers = {}
    for al in list(LIB.index.albums.values()):   # a new order or source applies at once
        LIB.apply_covers(al)
    COVERS.start()


SETTINGS.listeners.append(_settings_changed)
WEB = WebUI(CFG, LIB, META, CAT, health, probe, JOSHW, playlists=PLAYLISTS, registry=REG,
            settings=SETTINGS, fetcher=COVERS)


def song_pcm(song):
    """A song rendered as it is played (length, loops, fade), for measuring loudness."""
    p = LIBRARY / song.rel
    eng, t, s, _, _ = LIB.resolve(p, song.sub, {})
    pl = plan(t, s)
    total = int(pl.seconds * SAMPLE_RATE)
    return shape(iter(eng.render(p, t, total)), total, min(total, int(pl.fade_s * SAMPLE_RATE)))


from gain import Gain, apply as apply_gain  # noqa: E402
GAIN = Gain(CAT, LIB, song_pcm, SAMPLE_RATE,
            lambda: SETTINGS.get("replaygain").get("mode", "album"))
WEB.gain = GAIN
JOSHW.on_import = lambda rel: (GAIN.enqueue_dir(rel)
                               if SETTINGS.get("replaygain").get("auto_import", True) else None)


_STUDIO: dict = {}                      # (path, index, mtime, size, seconds) -> analysis
from studiocache import StudioCache  # noqa: E402
STUDIO = StudioCache(META.root if META.writable else None, VERSION)   # ... and on disk
_STUDIO_LOCK = threading.Lock()
from live import Live  # noqa: E402
LIVE = Live(Path(tempfile.gettempdir()) / "retrorender-live",
            float(CFG.get("studio", {}).get("live_lead", 1.0)))
_STUDIO_BUSY: dict = {}                 # key -> lock while it is being read


def _studio_cached(path: str, index: int, mtime: float, size: int, seconds: float, eng, t):
    """One analysis per track version; a request for one already being read (the view
    reads the next track ahead) waits for it instead of reading it again."""
    key = (path, index, mtime, size, seconds)
    with _STUDIO_LOCK:
        lock = _STUDIO_BUSY.setdefault(key, threading.Lock())
    try:
        with lock:
            with _STUDIO_LOCK:
                if key in _STUDIO:
                    return _STUDIO[key]
            d = STUDIO.get(*key)                    # made ahead of time (or played before)
            if d is None:
                d = eng.analyse(Path(path), t, seconds)
                STUDIO.put(*key, d)
            with _STUDIO_LOCK:
                if len(_STUDIO) >= 16:
                    _STUDIO.pop(next(iter(_STUDIO)))
                _STUDIO[key] = d
            return d
    finally:
        with _STUDIO_LOCK:
            if _STUDIO_BUSY.get(key) is lock and not lock.locked():
                _STUDIO_BUSY.pop(key, None)


def _studio_jobs():
    """Every track in the library whose engine can analyse it, for the studio prescan."""
    for s in list(LIB.index.songs.values()):
        p = LIBRARY / s.rel
        try:
            eng, t, st, _, _ = LIB.resolve(p, s.sub, {})
        except Exception:                       # noqa: BLE001 - e.g. gone since the scan
            continue
        if getattr(eng, "analyse", None):
            yield eng.name, str(p), t, round(plan(t, st).seconds, 2)


LIB.after_scan.append(lambda: STUDIO.prescan(
    CFG, _studio_jobs, int(CFG.get("studio", {}).get("prescan_workers", 4))))


def _song_id(p: Path, sub: int) -> str:
    from library import _id
    try:
        return _id("tr-", f"{p.relative_to(LIBRARY)}#{sub}")
    except ValueError:
        return ""


def wav_header(frames: int, rate: int) -> bytes:
    data = frames * 4
    return (b"RIFF" + struct.pack("<I", 36 + data) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 2, rate, rate * 4, 4, 16)
            + b"data" + struct.pack("<I", data))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = f"retrorender/{VERSION}"

    # --- helpers --------------------------------------------------------
    def _q(self) -> dict:
        query = urlparse(self.path).query
        multi = parse_qs(query)
        q = {k: v[-1] for k, v in multi.items()}
        if "mute" not in q and "mute" in parse_qs(query, keep_blank_values=True):
            q["mute"] = ""              # an empty mute list (all on) is not the game's default
        if self.command == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            if n and "form-urlencoded" in (self.headers.get("Content-Type") or ""):
                self._raw_body = self.rfile.read(n)       # kept for handlers that want the body
                form = parse_qs(self._raw_body.decode("utf-8", "replace"))
                for k, v in form.items():
                    q.setdefault(k, v[-1])     # query parameters win
                    multi.setdefault(k, v)
        # repeated parameters (Subsonic's songId=…&songId=…) as lists under "key[]"
        q.update({k + "[]": v for k, v in multi.items() if not k.endswith("[]")})
        return q

    def _resolve(self, rel: str) -> Path:
        p = (LIBRARY / rel.lstrip("/")).resolve()
        if p != LIBRARY and not p.is_relative_to(LIBRARY):
            raise PermissionError("outside the library")
        if not p.exists():
            raise FileNotFoundError(rel)
        return p

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _base(self) -> str:
        host = self.headers.get("Host") or f"localhost:{self.server.server_port}"
        return f"http://{host}"

    def log_message(self, fmt, *args):
        msg = fmt % args
        if "/rest/" in msg:            # keep credentials out of the log
            msg = re.sub(r"\?[^ ]*", "", msg, count=1)
        sys.stderr.write("%s %s\n" % (self.address_string(), msg))

    # --- routing ----------------------------------------------------------
    def do_GET(self):
        route = urlparse(self.path).path.rstrip("/") or "/"
        q = self._q()
        if route.startswith("/rest/"):
            try:
                return SUB.handle(self, route[len("/rest/"):], q)
            except (BrokenPipeError, ConnectionResetError):
                return
        try:
            if WEB.handle(self, route, q):
                return
            if route in ("/rescan", "/meta/regenerate", "/meta/regenerate-all") \
                    and not WEB.authorized(self):
                return WEB.challenge(self)              # changes require login
            if route == "/health":
                return self._json(health())
            if route == "/browse":
                return self.browse(q)
            if route == "/info":
                return self.info(q)
            if route == "/render":
                return self.render(q)
            if route == "/studio":
                return self.studio(q)
            if route == "/live":
                return self.live(q)
            if route.startswith("/art/"):
                return self.art(route[5:])
            if route == "/m3u":
                return self.m3u(q)
            if route == "/rescan":
                threading.Thread(target=LIB.scan, daemon=True).start()
                return self._json({"ok": True, "message": "re-indexing started"})
            if route == "/catalog":
                return self._json(LIB.catalog_report())
            if route == "/meta/show":
                return self.meta_show(q, regenerate=False)
            if route == "/meta/regenerate":
                return self.meta_show(q, regenerate=True)
            if route == "/meta/regenerate-all":
                return self.meta_regenerate_all(q)
            return self._json({"error": "unknown route", "routes": __doc__}, 404)
        except FileNotFoundError as e:
            return self._json({"error": f"not found: {e}"}, 404)
        except PermissionError as e:
            return self._json({"error": str(e)}, 403)
        except (EngineError, ValueError, IndexError) as e:
            return self._json({"error": str(e)}, 422)
        except (BrokenPipeError, ConnectionResetError):
            pass   # the client (e.g. a Chromecast) closed the stream

    do_POST = do_GET

    def browse(self, q):
        d = self._resolve(q.get("path", ""))
        if not d.is_dir():
            raise ValueError("not a folder")
        dirs, files = [], []
        for e in sorted(d.iterdir(), key=lambda x: x.name.lower()):
            rel = str(e.relative_to(LIBRARY))
            if e.is_dir():
                dirs.append(rel)
            elif (hint := REG.engine_hint(e)):
                files.append({"path": rel, "engine": hint})
        return self._json({"path": str(d.relative_to(LIBRARY)), "dirs": dirs, "files": files})

    def info(self, q):
        p = self._resolve(q["path"])
        eng, tracks = probe(p)
        if eng is None:
            raise ValueError("format not supported")
        out = []
        for t0 in tracks:
            _, t, s, entry, _ = LIB.resolve(p, t0.index, q)
            pl = plan(t, s)
            d = t.to_dict()
            d.update(planned_s=round(pl.seconds, 3), fade_s=pl.fade_s, reason=pl.reason,
                     settings=s, meta=entry or None,
                     url=f"{self._base()}/render?path={quote(q['path'])}&sub={t.index}")
            out.append(d)
        return self._json({"path": q["path"], "engine": eng.name,
                           "album_key": LIB.album_key(p, len(tracks)), "tracks": out})

    def _dlna_headers(self):
        # DLNA renderers (e.g. LG TVs) want these on media responses
        self.send_header("transferMode.dlna.org", "Streaming")
        self.send_header("contentFeatures.dlna.org",
                         "DLNA.ORG_OP=00;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000")
        self.send_header("Accept-Ranges", "none")

    def do_HEAD(self):
        route = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if route == "/render":
                return self.render(self._q(), head=True)
            if route.startswith("/art/"):
                return self.art(route[5:], head=True)
        except Exception:               # noqa: BLE001
            pass
        self.send_response(404)
        self.end_headers()

    def art(self, album_id: str, head: bool = False):
        """Album cover without login, for network players (album ids are not guessable
        paths and only the album's own cover image is served)."""
        al = LIB.index.albums.get(album_id)
        img = LIB.cover_image(al) if al else None
        if img is None:
            return self._json({"error": "no cover"}, 404)
        data, ctype, _ = img
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if not head:
            self.wfile.write(data)

    def studio(self, q):
        """What a track plays, per channel, for the studio view (None if the engine
        cannot tell). Cached per file version and play time."""
        p = self._resolve(q["path"])
        eng, t, s, _, _ = LIB.resolve(p, int(q.get("sub", 0)), {})
        pl = plan(t, s)
        if not getattr(eng, "analyse", None):
            return self._json({"engine": eng.name, "supported": False})
        st = p.stat()
        d = _studio_cached(str(p), t.index, st.st_mtime, st.st_size, round(pl.seconds, 2), eng, t)
        if d is None:                               # e.g. a VGM whose chips have no decoder yet
            return self._json({"engine": eng.name, "supported": False})
        return self._json(dict(d, engine=eng.name, supported=True))

    def live(self, q):
        """Mutes and/or the player's position for a live stream (see live.py)."""
        mute = [m for m in q["mute"].split(",") if m] if "mute" in q else None
        pos = float(q["pos"]) if "pos" in q else None
        playing = q["playing"] not in ("0", "false") if "playing" in q else None
        return self._json({"ok": LIVE.control(q.get("sid", ""), mute, pos, playing)})

    def _peer_open(self) -> bool:
        """False once the client has closed the connection (a paced stream waits long)."""
        try:
            r, _, _ = select.select([self.connection], [], [], 0)
            return not r or self.connection.recv(1, socket.MSG_PEEK) != b""
        except OSError:
            return False

    def render(self, q, head: bool = False):
        self._live = None
        try:
            return self._render(q, head)
        finally:
            if self._live:
                LIVE.close(self._live)

    def _render(self, q, head: bool):
        p = self._resolve(q["path"])
        eng, t, s, _, _ = LIB.resolve(p, int(q.get("sub", 0)), q)
        if "mute" in q:                         # channels muted in the studio view
            t = dataclasses.replace(t, extra=dict(t.extra or {}, mute=[m for m in q["mute"].split(",") if m]))
        JOSHW.played(str(p.relative_to(LIBRARY)))
        pl = plan(t, s)
        total = int(pl.seconds * SAMPLE_RATE)
        # start=<seconds>: seeking. The track is rendered from the start and the part before
        # is thrown away (emulators cannot jump), so a late start takes a moment; engines
        # with fast_seek run the part before the start without making sound, and in those
        # with loop_seek a start in a later loop is taken in the first one.
        try:
            skip = min(max(0, int(float(q.get("start", 0)) * SAMPLE_RATE)), max(0, total - SAMPLE_RATE))
        except ValueError:
            skip = 0
        frames = total - skip
        fmt = q.get("fmt", "wav")
        if q.get("live") and fmt == "wav" and not head:
            # live=<id> (studio view): mutes can change while it plays (GET /live)
            self._live = LIVE.open(q["live"], eng, (t.extra or {}).get("mute"))
            if self._live:
                t = dataclasses.replace(t, extra=dict(t.extra or {}, mute_file=str(self._live.file)))
        title = (t.title or p.stem).encode("ascii", "replace").decode()
        if not head:
            # start the engine before any header goes out, so that a failure (missing BIOS,
            # a broken rip ...) becomes an error response and not an empty stream
            if skip and getattr(eng, "fast_seek", False):
                # the engine starts in the middle itself (JAudio: no sound before the start)
                chunks = iter(eng.render(p, dataclasses.replace(
                    t, extra=dict(t.extra or {}, start_s=skip / SAMPLE_RATE)), frames))
                lead = 0
            else:
                # a looping track repeats itself after its intro, so a start in a later
                # pass is played from the same place in the first one: less to run first
                lead = loop_lead(skip, t.intro_s, t.loop_s, SAMPLE_RATE) \
                    if getattr(eng, "loop_seek", False) else skip
                run = total if lead == skip else lead + frames
                chunks = iter(eng.render(p, t, run))
            first = next(chunks, b"")
            pcm = shape(skip_frames(itertools.chain([first], chunks), lead), frames,
                        min(frames, int(pl.fade_s * SAMPLE_RATE)))
            song = LIB.index.songs.get(_song_id(p, t.index))
            db = GAIN.song_gain(song) if song else 0.0
            if db:
                pcm = apply_gain(pcm, db)
        if head:
            self.send_response(200)
            self.send_header("Content-Type", {"flac": "audio/flac", "mp3": "audio/mpeg"}.get(fmt, "audio/wav"))
            if fmt == "wav":
                self.send_header("Content-Length", str(44 + frames * 4))
            self._dlna_headers()
            self.end_headers()
            return
        if fmt in ("flac", "mp3"):
            ff = shutil.which("ffmpeg")
            if not ff:
                raise ValueError("ffmpeg is missing, so no FLAC/MP3")
            codec = ["-f", "flac"] if fmt == "flac" else ["-f", "mp3", "-b:a", "320k"]
            proc = subprocess.Popen(
                [ff, "-v", "error", "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "2",
                 "-i", "pipe:0", "-metadata", f"title={t.title}", *codec, "pipe:1"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE)

            def feed():
                try:
                    for c in pcm:
                        proc.stdin.write(c)
                except (BrokenPipeError, OSError):
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
            threading.Thread(target=feed, daemon=True).start()
            self.send_response(200)
            self.send_header("Content-Type", "audio/flac" if fmt == "flac" else "audio/mpeg")
            self.send_header("X-Title", title)
            self._dlna_headers()
            self.end_headers()
            try:
                while b := proc.stdout.read(65536):
                    self.wfile.write(b)
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
            return

        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(44 + frames * 4))
        self.send_header("X-Title", title)
        self._dlna_headers()
        self.end_headers()
        self.wfile.write(wav_header(frames, SAMPLE_RATE))
        if self._live:
            pcm = LIVE.pace(pcm, self._live, SAMPLE_RATE, self._peer_open)
        for c in pcm:
            self.wfile.write(c)

    def meta_show(self, q, regenerate: bool):
        """Show (and optionally regenerate) album.toml for a folder or file."""
        p = self._resolve(q.get("path", ""))
        if p.is_dir():
            files = sorted(f for f in p.iterdir() if f.is_file() and REG.engine_hint(f)
                           not in (None, "missing"))
            if not files:
                raise ValueError("no playable files in the folder")
            singles = [f for f in files if len(probe(f)[1]) == 1]
            if not singles:
                raise ValueError("the folder only has files with subtracks; give a file instead")
            f = singles[0]
        else:
            f = p
        eng, tracks = probe(f)
        key = LIB.album_key(f, len(tracks))
        if not META.enabled:
            raise ValueError("no meta folder configured")
        if regenerate:
            if not META.writable:
                raise PermissionError("the meta folder is not writable")
            META.delete(key)
        LIB.ensure_meta(key, f, eng, tracks)
        mp = META.path_for(key)
        text = mp.read_text("utf-8") if mp and mp.is_file() else ""
        if regenerate:
            threading.Thread(target=LIB.scan, daemon=True).start()
        body = (f"# {mp}\n" + text).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def meta_regenerate_all(self, q):
        """Forced regeneration. Without confirm=yes: only a warning listing what is affected."""
        if not META.writable:
            raise PermissionError("the meta folder is not writable")
        under = q.get("path", "").strip("/")
        files = META.all_files(under)
        groups = META.classify(files)
        if q.get("confirm", "").lower() not in ("yes", "ja"):
            scope = f"under '{under}'" if under else "in the whole library"
            url = (f"{self._base()}/meta/regenerate-all?"
                   + (f"path={quote(under)}&" if under else "") + "confirm=yes")
            return self._json({
                "warning": (f"This removes ALL {len(files)} album.toml {scope} and generates "
                            f"new ones. {len(groups['edited'])} files were edited by hand and "
                            f"{len(groups['legacy'])} have no checksum (older version, may be "
                            "edited). Your edits leave the library, but every file is first "
                            "moved to a backup folder in /meta/.backup/."),
                "affected": {k: len(v) for k, v in groups.items()},
                "edited": groups["edited"],
                "legacy": groups["legacy"][:50],
                "confirm": url,
            })
        dest = META.backup_and_remove(files)
        threading.Thread(target=LIB.scan, daemon=True).start()
        return self._json({"ok": True, "moved": len(files), "backup": str(dest),
                           "message": "re-indexing started; new album.toml files are generated"})

    def m3u(self, q):
        p = self._resolve(q.get("path", ""))
        files = sorted((f for f in (p.rglob("*") if p.is_dir() else [p])
                        if f.is_file() and REG.engine_hint(f) not in (None, "missing")),
                       key=lambda f: str(f).lower())
        lines = ["#EXTM3U"]
        for f in files:
            try:
                eng, tracks = probe(f)
            except Exception:
                continue
            rel = str(f.relative_to(LIBRARY))
            for t0 in tracks:
                _, t, s, entry, _ = LIB.resolve(f, t0.index, q)
                if entry.get("skip"):
                    continue
                name = " - ".join(x for x in (t.author, t.title or f.stem) if x)
                lines.append(f"#EXTINF:{int(plan(t, s).seconds)},{name}")
                lines.append(f"{self._base()}/render?path={quote(rel)}&sub={t.index}")
        body = ("\n".join(lines) + "\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "audio/x-mpegurl; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    port = int(os.environ.get("RETRO_PORT", CFG.get("port", 8090)))
    print(f"retrorender: {LIBRARY} on :{port}; engines: "
          f"{[e.name for e in REG.engines]}, missing: {REG.missing}", flush=True)
    if CFG.get("subsonic", {}).get("enabled", True):
        LIB.start(float(CFG.get("subsonic", {}).get("rescan_minutes", 60)))
    def refresh_loop():
        while True:
            JOSHW.refresh_all()                   # each system at most once per refresh_hours
            time.sleep(3600)
    threading.Thread(target=refresh_loop, daemon=True, name="online-refresh").start()
    UPD.start()                               # "new version available" in the web UI
    from outputs import Outputs
    WEB.outputs = Outputs(CFG, LIB, port)     # Cast/DLNA players in the network
    WEB.outputs.start()
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
