# SPDX-License-Identifier: GPL-2.0-or-later
# dlplay/server.py - "Download Play": the on-demand transfer portal daemon.
#
# A pure-stdlib HTTP server (the device has no pip) started from Settings -> Download Play
# and self-stopping after idle. Serves the dual-screen web UI (static/index.html) plus a
# small JSON API. Design contract with the rest of lowerdeck:
#
#   * library.py is REUSED for systems/games (ES stays the data owner); we only ADD
#     gamelist entries via gamelists.add_entry after a placement.
#   * A placement touches <roms>/.dlplay/refresh -- catalog.py polls that sentinel's mtime
#     and hot-reloads the shelf (never signals: SIGUSR1's default disposition would KILL a
#     catalog that predates the handler).
#   * Saves are served from the mesh-canonical savestates/ tree only (saves.py docstring);
#     anything we overwrite is first copied into <roms>/.dlplay/trash/<date>/ -- restore is
#     never destructive.
#   * Uploads stream to <roms>/.dlplay/staging (same filesystem -> os.replace is atomic).
#
# Endpoints: GET  /                    the UI
#            GET  /api/state           device + systems + storage (page load)
#            GET  /api/games?system=   one system's shelf
#            GET  /api/saves           saves grouped by game
#            GET  /api/bios            manifest + present/valid per file
#            GET  /api/art?p=          box art (whitelisted roots)
#            GET  /api/download?p=     rom/save download (whitelisted roots)
#            GET  /api/saves.zip       every save, one zip, streamed
#            GET  /api/events          SSE: progress / placements / toasts
#            GET  /api/art/slots?system=&rom=  one game's art slots + provenance
#            POST /api/art/upload      image body (X-DLP-System/-Rom/-Slot) -> art slot
#            POST /api/upload          one file, raw body (X-DLP-Name, X-DLP-Id headers)
#            POST /api/resolve         {"id":..,"system":..} place an ambiguous upload

import argparse
import hashlib
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import time
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import library                                    # noqa: E402  (lowerdeck's ES reader)
from dlplay import artstore, gamelists, ident, saves, scrapers   # noqa: E402

CHUNK = 256 * 1024
VERSION = "0.3.0"


class Hub:
    """SSE fan-out. Every connected browser gets every event; the top screen of the UI is
    driven entirely by this stream, so multiple viewers stay in sync for free."""

    def __init__(self):
        self._clients = []
        self._lock = threading.Lock()

    def attach(self):
        q = queue.Queue(maxsize=256)
        with self._lock:
            self._clients.append(q)
        return q

    def detach(self, q):
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)

    def count(self):
        with self._lock:
            return len(self._clients)

    def send(self, **ev):
        ev.setdefault("t", round(time.time(), 3))
        with self._lock:
            for q in self._clients:
                try:
                    q.put_nowait(ev)
                except queue.Full:
                    pass


class App:
    """Shared state: config, system defs, pending ambiguous uploads, idle tracking."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.hub = Hub()
        self.defs = ident.load_system_defs(cfg["es_cfg"])
        self.idx = ident.ext_index(self.defs)
        self.pending = {}            # id -> dict(staged, name, verdict)
        self.plock = threading.Lock()
        self.scrape_job = None       # live scrapers.ScrapeJob (or a finished one)
        self.last_activity = time.time()
        os.makedirs(self.staging, exist_ok=True)

    @property
    def roms(self):
        return self.cfg["roms"]

    @property
    def staging(self):
        return os.path.join(self.roms, ".dlplay", "staging")

    @property
    def trash(self):
        return os.path.join(self.roms, ".dlplay", "trash", time.strftime("%Y-%m-%d"))

    @property
    def saves_root(self):
        return os.path.join(self.roms, "savestates")

    def touch(self):
        self.last_activity = time.time()

    def systems(self):
        return library.load_systems()

    def poke_catalog(self):
        """Sentinel-touch: catalog.py polls this mtime and hot-reloads the shelf."""
        p = os.path.join(self.roms, ".dlplay", "refresh")
        try:
            with open(p, "a"):
                os.utime(p, None)
        except OSError:
            pass

    def backup(self, path):
        """Copy an about-to-be-replaced file into today's trash. Best effort, never blocks
        the operation; returns the backup path or ''. 7-day sweep runs at startup."""
        if not os.path.exists(path):
            return ""
        try:
            os.makedirs(self.trash, exist_ok=True)
            dest = os.path.join(self.trash, os.path.basename(path))
            n = 1
            while os.path.exists(dest):
                stem, ext = os.path.splitext(os.path.basename(path))
                dest = os.path.join(self.trash, f"{stem}.{n}{ext}")
                n += 1
            shutil.copy2(path, dest)
            return dest
        except OSError:
            return ""

    def sweep_trash(self, days=7):
        root = os.path.join(self.roms, ".dlplay", "trash")
        if not os.path.isdir(root):
            return
        cutoff = time.time() - days * 86400
        for d in os.listdir(root):
            p = os.path.join(root, d)
            try:
                if os.path.isdir(p) and os.path.getmtime(p) < cutoff:
                    shutil.rmtree(p, ignore_errors=True)
            except OSError:
                pass


# ---------------------------------------------------------------- placement

def place_rom(app, staged, orig_name, verdict, system_name=None):
    """Move a staged upload into its system folder, honoring the extract policy, then
    make it visible (gamelist + art + catalog poke). Returns the event dict sent to SSE."""
    d = app.defs.get(system_name) if system_name else verdict.system
    if d is None:
        raise ValueError("unknown system")
    os.makedirs(d.path, exist_ok=True)

    extract = verdict.inner is not None and (verdict.extract or system_name in ident.EXTRACT_SYSTEMS
                                             if system_name else verdict.extract)
    if extract:
        member = verdict.inner
        fname = _safe_name(os.path.basename(member))
        dest = os.path.join(d.path, fname)
        dup = _dup_check(app, staged, dest, zipped_member=member)
        if dup:
            return dup
        with zipfile.ZipFile(staged) as z, open(dest + ".part", "wb") as out:
            with z.open(member) as src:
                shutil.copyfileobj(src, out, CHUNK)
        os.replace(dest + ".part", dest)
        os.unlink(staged)
    else:
        fname = _safe_name(os.path.basename(orig_name))
        dest = os.path.join(d.path, fname)
        dup = _dup_check(app, staged, dest)
        if dup:
            return dup
        os.replace(staged, dest)

    title = verdict.title or ident.clean_title(fname)
    gamelists.add_entry(d.path, fname, title)
    app.poke_catalog()
    # RA offline cache: seed the newcomer NOW while we're obviously online (the upload
    # just arrived over wifi) instead of waiting for the daily sweep. Fire-and-forget
    # oneshot; the sweeper no-ops if a game is running and self-heals on the timer.
    try:
        subprocess.Popen(["systemctl", "start", "--no-block", "ra-seed-sweep"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass

    ev = {"ev": "placed", "title": title, "system": d.name, "fullname": d.fullname,
          "file": fname, "size": os.path.getsize(dest)}
    app.hub.send(**ev)

    def art_job():
        if artstore.is_locked(d.path, fname, "cover"):
            return  # a human picked this game's cover; scrapers keep their hands off
        cands = [os.path.splitext(fname)[0]]
        if verdict.inner:
            cands.append(os.path.splitext(os.path.basename(verdict.inner))[0])
        cands.append(title)
        rel = gamelists.fetch_art(d.name, d.path, fname, cands)
        if rel:
            artstore.record(d.path, fname, "cover", "libretro", False)
            app.poke_catalog()
            app.hub.send(ev="art", title=title, system=d.name,
                         art="/api/art?p=" + urllib.parse.quote(os.path.join(d.path, rel[2:])))
    threading.Thread(target=art_job, daemon=True).start()
    return ev


def _dup_check(app, staged, dest, zipped_member=None):
    """Same filename already on the shelf: identical bytes -> friendly 'already have it'
    (staged file dropped); different bytes -> back the old copy up and let the new one land."""
    if not os.path.exists(dest):
        return None
    def md5(p):
        h = hashlib.md5()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(CHUNK), b""):
                h.update(chunk)
        return h.hexdigest()
    same = False
    if zipped_member is None and os.path.getsize(dest) == os.path.getsize(staged):
        same = md5(dest) == md5(staged)
    if same:
        os.unlink(staged)
        ev = {"ev": "dup", "file": os.path.basename(dest),
              "msg": "You already have this game -- nothing copied"}
        app.hub.send(**ev)
        return ev
    app.backup(dest)
    return None


def place_bios(app, staged, verdict):
    name = verdict.bios_name
    if verdict.inner:  # zipped bios: pull the member out first
        with zipfile.ZipFile(staged) as z, z.open(verdict.inner) as src:
            data = src.read()
        os.unlink(staged)
    else:
        with open(staged, "rb") as f:
            data = f.read()
        os.unlink(staged)
    if name in ident.BIOS_SIZED:
        # per-unit files (DS firmware bakes in MAC + touch calibration): no canonical md5
        # exists, so exact size is the only universal check.
        want_size, label = ident.BIOS_SIZED[name]
        if len(data) != want_size:
            if len(data) == 131072:
                why = "that's a DSi/3DS DS-mode dump (128 KB) -- need a 256 KB DS/DS Lite dump"
            elif len(data) == 524288:
                why = "that's an iQue DS dump (512 KB) -- need a 256 KB DS/DS Lite dump"
            else:
                why = f"wrong size ({len(data)} bytes, expected {want_size}) -- not placed"
            ev = {"ev": "bios_bad", "file": name, "msg": f"{label}: {why}"}
            app.hub.send(**ev)
            return ev
    else:
        want_md5, label = ident.BIOS_MANIFEST[name]
        got = hashlib.md5(data).hexdigest()
        if got != want_md5:
            ev = {"ev": "bios_bad", "file": name, "msg":
                  f"That {label} BIOS doesn't match the known-good hash -- wrong dump, not placed"}
            app.hub.send(**ev)
            return ev
    bios_dir = os.path.join(app.roms, "bios")
    os.makedirs(bios_dir, exist_ok=True)
    dest = os.path.join(bios_dir, name)
    app.backup(dest)
    with open(dest + ".part", "wb") as f:
        f.write(data)
    os.replace(dest + ".part", dest)
    ev = {"ev": "bios_ok", "file": name, "msg": f"{label} BIOS verified and installed"}
    app.hub.send(**ev)
    return ev


def _md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def _post_soh_otr(app, rec, portdir):
    """Ship of Harkinian: kill the re-extract-every-launch loop. The port's otr_check rebuilds
    unless BOTH oot.o2r AND oot-mq.o2r exist, but Master Quest needs a ROM nobody has -- so it
    loops forever. (1) if the vanilla archive is already built, mirror it to the MQ name;
    (2) patch the launch script so MQ is never required. Both idempotent."""
    oot = os.path.join(portdir, "oot.o2r")
    mq = os.path.join(portdir, "oot-mq.o2r")
    try:
        if os.path.isfile(oot) and not os.path.isfile(mq):
            shutil.copy2(oot, mq)
    except OSError:
        pass
    launch = os.path.join(app.roms, rec.get("launch", ""))
    needle = '[ ! -f "oot.o2r" ] || [ ! -f "oot-mq.o2r" ]'
    repl = '[ ! -f "oot.o2r" ]'   # dlplay: build only when the real archive is missing
    try:
        if launch and os.path.isfile(launch):
            with open(launch) as f:
                txt = f.read()
            if needle in txt:
                app.backup(launch)
                with open(launch, "w") as f:
                    f.write(txt.replace(needle, repl))
    except OSError:
        pass


def _untar(t, into):
    """extractall() that refuses entries pointing outside `into`."""
    if hasattr(tarfile, "data_filter"):
        return t.extractall(into, filter="data")
    base = os.path.realpath(into) + os.sep
    for m in t.getmembers():
        if not (m.isfile() or m.isdir()) or \
                not (os.path.realpath(os.path.join(into, m.name)) + os.sep).startswith(base):
            raise tarfile.TarError("unsafe entry %s" % m.name)
    t.extractall(into)


def _post_unzip_gamedata(app, rec, portdir):
    """Folder/disc-data ports (Half-Life valve/, Morrowind Data Files/, GTA game files): the user
    zips or tars the game folder and drops the archive. place_port left the WHOLE archive at
    dest_name (raw, no ROM-in-zip unwrap). Extract it into `unzip_into` (default = dest_dir), then
    delete the archive. If the archive wraps everything in ONE top-level directory and the need sets
    `unzip_strip_top`, strip that wrapper so a "valve/..." zip lands as valve/... (not valve/valve/).
    Overwrites collisions (backed up? no -- game data is the user's own, re-droppable); idempotent."""
    need = rec["needs"][0]
    arc = os.path.join(portdir, need["dest_dir"], need["dest_name"])
    target = os.path.join(portdir, need.get("unzip_into", need["dest_dir"]))
    tmp = arc + ".d"
    try:
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp, exist_ok=True)
        if zipfile.is_zipfile(arc):
            with zipfile.ZipFile(arc) as z:
                z.extractall(tmp)
        elif tarfile.is_tarfile(arc):
            with tarfile.open(arc) as t:
                _untar(t, tmp)
        else:
            return                       # not an archive we can open -> leave as-placed
        entries = [e for e in os.listdir(tmp) if not e.startswith(".")]
        src_root = tmp
        if need.get("unzip_strip_top") and len(entries) == 1 \
                and os.path.isdir(os.path.join(tmp, entries[0])):
            src_root = os.path.join(tmp, entries[0])
        os.makedirs(target, exist_ok=True)
        for e in os.listdir(src_root):
            s = os.path.join(src_root, e)
            d = os.path.join(target, e)
            if os.path.isdir(d):
                shutil.rmtree(d, ignore_errors=True)
            elif os.path.exists(d):
                try:
                    os.unlink(d)
                except OSError:
                    pass
            shutil.move(s, d)
    except (zipfile.BadZipFile, tarfile.TarError, OSError) as e:
        print(f"[dlplay] unzip_gamedata failed: {e}", file=sys.stderr, flush=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            os.unlink(arc)
        except OSError:
            pass


POST_PROCESSORS = {"soh_otr": _post_soh_otr, "unzip_gamedata": _post_unzip_gamedata}


def place_port(app, staged, orig_name, port_key, slot_idx):
    """Install a bring-your-own-file port asset per PORT_MANIFEST: validate/recognize, place at
    the exact path the port expects, run any post-step, tell the human what's left. Consumes the
    staged file. Mirrors place_bios but with a placement path + post-processor per recipe."""
    rec = ident.PORT_MANIFEST.get(port_key)
    if not rec or not (0 <= slot_idx < len(rec.get("needs", []))):
        os.unlink(staged)
        ev = {"ev": "port_bad", "file": os.path.basename(orig_name), "msg": "Unknown port target"}
        app.hub.send(**ev)
        return ev
    need = rec["needs"][slot_idx]
    portdir = os.path.join(app.roms, rec["portdir"])
    if not os.path.isdir(portdir):
        os.unlink(staged)
        ev = {"ev": "port_bad", "file": os.path.basename(orig_name),
              "msg": rec["title"] + " isn't installed on this device"}
        app.hub.send(**ev)
        return ev

    # RAW ports keep the dropped file WHOLE: folder-data archives the unzip post extracts
    # (`unzip_gamedata`), and keep-ext files whose own container IS a zip (a .pk3, a GC .rvz) that
    # must NOT be peeked-into. Everything else = a ROM someone zipped -> unwrap the single member.
    raw = bool(need.get("dest_keep_ext") or need.get("whole_archive")
               or need.get("post") == "unzip_gamedata")
    src, tmp, inner = staged, None, None
    if not raw:
        try:
            if orig_name.lower().endswith(".zip") or zipfile.is_zipfile(staged):
                inner, _ = ident.peek_zip(staged)
                if inner:
                    tmp = staged + ".x"
                    with zipfile.ZipFile(staged) as z, z.open(inner) as s, open(tmp, "wb") as o:
                        shutil.copyfileobj(s, o, CHUNK)
                    src = tmp
        except (zipfile.BadZipFile, OSError):
            pass

    md5 = _md5_file(src)
    verified = md5 in (need.get("md5") or {})

    dest_dir = os.path.join(portdir, need["dest_dir"])
    os.makedirs(dest_dir, exist_ok=True)
    for f in list(os.listdir(dest_dir)):        # one clean source rom only
        if f.lower().endswith(need.get("clear_exts", ())):
            full = os.path.join(dest_dir, f)
            app.backup(full)
            try:
                os.unlink(full)
            except OSError:
                pass
    # keep-ext ports (disc images, .pk3) land under the dropped file's OWN name so the launcher's
    # extension glob finds it; everything else lands at the fixed dest_name.
    if need.get("dest_keep_ext"):
        dest = os.path.join(dest_dir, os.path.basename(orig_name))
    else:
        dest = os.path.join(dest_dir, need["dest_name"])
    with open(dest + ".part", "wb") as out, open(src, "rb") as s:
        shutil.copyfileobj(s, out, CHUNK)
    os.replace(dest + ".part", dest)
    for p in (staged, tmp):
        if p and os.path.exists(p):
            try:
                os.unlink(p)
            except OSError:
                pass

    post = need.get("post")
    if post in POST_PROCESSORS:
        POST_PROCESSORS[post](app, rec, portdir)
    app.poke_catalog()

    rf = need.get("ready_file")
    ready = os.path.isfile(os.path.join(portdir, rf)) if rf else True
    if ready:
        msg = f"{need['label']} installed -- {rec['title']} is ready to play."
    else:
        msg = (f"{need['label']} installed into {rec['title']}. Launch it once to finish "
               "setup (~2 min, one time) -- then it just works.")
    ev = {"ev": "port_ok", "port": port_key, "title": rec["title"],
          "verified": verified, "ready": ready, "msg": msg}
    app.hub.send(**ev)
    return ev


def _need_present(portdir, need):
    """Is this need's data installed? Ports that place a file at a fixed dest_name check it
    directly; ports whose launcher relocates/renames the drop declare the marker instead:
    `present_glob` (any match under dest_dir -> disc-image / keep-ext ports) or `present_file`
    (an extracted marker under portdir -> unzip folder ports)."""
    pg = need.get("present_glob")
    if pg:
        import glob
        base = os.path.join(portdir, need["dest_dir"])
        return any(glob.glob(os.path.join(base, pat)) for pat in pg)
    pf = need.get("present_file")
    if pf:
        return os.path.exists(os.path.join(portdir, pf))
    return os.path.isfile(os.path.join(portdir, need["dest_dir"], need["dest_name"]))


def port_status(app):
    """Installed manifest ports and what each still needs. Drives the Ports tab + the auto-router
    gate. Only ports actually present on this device are listed."""
    out = []
    for key, rec in ident.PORT_MANIFEST.items():
        portdir = os.path.join(app.roms, rec["portdir"])
        if not os.path.isdir(portdir):
            continue
        needs, all_present = [], True
        for i, need in enumerate(rec.get("needs", [])):
            present = _need_present(portdir, need)
            all_present = all_present and present
            needs.append({"slot": i, "label": need["label"], "hint": need.get("hint", ""),
                          "present": present})
        rf = rec.get("needs", [{}])[0].get("ready_file")
        ready = os.path.isfile(os.path.join(portdir, rf)) if rf else all_present
        state = "ready" if ready else ("build-pending" if all_present else "needs-files")
        out.append({"key": key, "title": rec["title"], "state": state, "needs": needs})
    return out


def _port_waiting_systems(app):
    """{sniff-system: True} for installed ports still missing a file -- gates the md5 auto-router
    so we only hash a dropped ROM when it could actually belong to a waiting port."""
    waiting = {}
    for st in port_status(app):
        if st["state"] == "needs-files":
            for need in ident.PORT_MANIFEST[st["key"]].get("needs", []):
                if need.get("system"):
                    waiting[need["system"]] = True
    return waiting


# ---------------------------------------------------------------- scraping

def scrape_state(app):
    """Everything the Scrape tab needs on load. Passwords never leave the device --
    only 'configured' booleans and the (harmless) username echo back."""
    cfg = scrapers.load_config()
    ss_cfg = cfg.get("screenscraper") or {}
    ss = scrapers.ScreenScraperProvider(cfg)
    job = app.scrape_job
    return {"region": cfg.get("region", "us"),
            "screenscraper": {"configured": ss.configured(),
                              "ssid": ss_cfg.get("ssid", ""),
                              "dev_set": bool(ss_cfg.get("devid") and ss_cfg.get("devpassword"))},
            "job": dict(job.state) if job else {"running": False}}


def scrape_save_config(body):
    """Merge posted fields into scrape.json. Blank strings mean 'keep what I had' so
    the UI never has to round-trip a password."""
    cfg = scrapers.load_config()
    if body.get("region") in ("us", "eu", "jp"):
        cfg["region"] = body["region"]
    ss = body.get("screenscraper") or {}
    for k in ("ssid", "sspassword", "devid", "devpassword"):
        v = (ss.get(k) or "").strip()
        if v:
            cfg["screenscraper"][k] = v
    scrapers.save_config(cfg)
    return cfg


def scrape_start(app):
    if app.scrape_job and app.scrape_job.state.get("running"):
        return {"err": "already running"}, 409
    if not scrapers.on_charger():
        return {"err": "on battery -- plug in first: a full-library pass can run for "
                       "hours (the 2026-07-08 overnight pass drained the device flat)"}, 409
    cfg = scrapers.load_config()
    job = scrapers.ScrapeJob(app, app.systems(), cfg)
    app.scrape_job = job
    job.start()
    app.hub.send(ev="scrape", **job.state)
    return dict(job.state), 200


# ---------------------------------------------------------------- art studio

ART_EDIT_SLOTS = ("cover", "splash", "logo")   # what the portal's editor exposes today


def _art_url(path):
    """Cache-busted art URL: browsers cache /api/art for 5 min, so a replaced cover must
    change its URL or the old pixels linger in the editor/shelf."""
    try:
        return ("/api/art?p=" + urllib.parse.quote(path)
                + "&v=" + str(int(os.path.getmtime(path))))
    except OSError:
        return ""


def _art_target(app, sysname, rom):
    """Resolve + validate an (installed system, on-disk rom) pair, or raise ValueError."""
    d = app.defs.get(sysname)
    if d is None:
        raise ValueError("unknown system")
    fname = _safe_name(rom)
    if not os.path.isfile(os.path.join(d.path, fname)):
        raise ValueError("no such game on the device")
    return d, fname


def art_slots(app, sysname, rom):
    """Editor state for one game: each slot's current image, provenance and lock."""
    d, fname = _art_target(app, sysname, rom)
    meta = artstore.load_meta(d.path).get(fname, {})
    out = []
    for slot in ART_EDIT_SLOTS:
        dest = artstore.slot_dest(d.path, fname, slot)
        present = os.path.isfile(dest)
        info = meta.get(slot) or {}
        out.append({"slot": slot, "label": artstore.SLOT_LABEL[slot], "present": present,
                    "url": _art_url(dest) if present else "",
                    "provider": info.get("provider") or ("scraped" if present else ""),
                    "locked": bool(info.get("locked"))})
    return {"system": d.name, "rom": fname, "slots": out}


def place_art(app, staged, sysname, rom, slot):
    """A user-chosen image becomes this game's art: normalize into the slot file, mark it
    LOCKED (a human decision no scraper may overwrite), point the gamelist at it, refresh
    the shelf. Consumes the staged file."""
    try:
        d, fname = _art_target(app, sysname, rom)
        if slot not in artstore.SLOTS:
            raise ValueError("unknown art slot")
        res = artstore.set_slot(d.path, fname, slot, staged, "user", True, backup=app.backup)
    finally:
        try:
            os.unlink(staged)
        except OSError:
            pass
    tag = artstore.SLOTS[slot][1]
    if tag:
        fields = {tag: res["rel"]}
        # a fresh cover also drives the ES-era <image> unless a real splash file exists
        if slot == "cover" and not os.path.isfile(artstore.slot_dest(d.path, fname, "splash")):
            fields["image"] = res["rel"]
        if not gamelists.set_fields(d.path, fname, fields):
            # rom on disk but never listed (hand-copied): give it an entry, then the art
            gamelists.add_entry(d.path, fname, ident.clean_title(fname))
            gamelists.set_fields(d.path, fname, fields)
    app.poke_catalog()
    ev = {"ev": "art_set", "system": d.name, "rom": fname, "slot": slot,
          "url": _art_url(res["dest"]),
          "msg": artstore.SLOT_LABEL[slot] + " updated for " + ident.clean_title(fname),
          "warnings": res["warnings"]}
    app.hub.send(**ev)
    return ev


def place_save(app, staged, orig_name):
    fname = _safe_name(os.path.basename(orig_name))
    dest, why = saves.restore_target(app.saves_root, app.systems(), fname)
    if not dest:
        os.unlink(staged)
        ev = {"ev": "reject", "file": fname, "msg": why}
        app.hub.send(**ev)
        return ev
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    backed = app.backup(dest)
    shutil.move(staged, dest)  # move: staging + savestates may differ only in dir, same fs
    ev = {"ev": "save_ok", "file": fname, "game": why if dest else "",
          "msg": f"Save restored for {why}" + (" (previous copy kept 7 days)" if backed else "")}
    app.hub.send(**ev)
    return ev


def _safe_name(name):
    name = os.path.basename(name.replace("\\", "/")).strip()
    if not name or name.startswith("."):
        raise ValueError("bad filename")
    return name


def bios_status(app):
    out = []
    for name, (want, label) in sorted(ident.BIOS_MANIFEST.items()):
        p = os.path.join(app.roms, "bios", name)
        state = "missing"
        if os.path.isfile(p):
            h = hashlib.md5()
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(CHUNK), b""):
                    h.update(chunk)
            state = "ok" if h.hexdigest() == want else "bad"
        out.append({"file": name, "label": label, "state": state})
    for name, (want_size, label) in sorted(ident.BIOS_SIZED.items()):
        p = os.path.join(app.roms, "bios", name)
        state = "missing"
        if os.path.isfile(p):
            state = "ok" if os.path.getsize(p) == want_size else "bad"
        out.append({"file": name, "label": label, "state": state})
    return out


# ---------------------------------------------------------------- http

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "dlplay/" + VERSION
    app = None  # class-level, set at boot

    # ---- plumbing
    def log_message(self, fmt, *args):  # quiet; SSE + journald don't need access logs
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path, ctype, download=False):
        try:
            size = os.path.getsize(path)
            f = open(path, "rb")
        except OSError:
            return self._json({"err": "not found"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        if download:
            q = urllib.parse.quote(os.path.basename(path))
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{q}")
        else:
            self.send_header("Cache-Control", "max-age=300")
        self.end_headers()
        try:
            with f:
                shutil.copyfileobj(f, self.wfile, CHUNK)
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True

    def _allowed(self, path):
        """Path-traversal guard: real path must live under an allowed root."""
        real = os.path.realpath(path)
        roots = [os.path.realpath(self.app.roms), "/storage/thumbnails",
                 str(library.THEME_SYSTEMS)]
        return any(real == r or real.startswith(r.rstrip(os.sep) + os.sep)
                   for r in map(os.path.realpath, roots))

    # ---- GET
    def do_GET(self):
        app = self.app
        app.touch()
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        route = url.path

        if route == "/" or route == "/index.html":
            return self._file(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                           "static", "index.html"),
                              "text/html; charset=utf-8")

        if route == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if route == "/api/state":
            systems = app.systems()
            du = shutil.disk_usage(app.roms)
            return self._json({
                "device": app.cfg["device_name"], "host": socket.gethostname(),
                "version": VERSION, "ip": _lan_ip(),
                "storage": {"total": du.total, "free": du.free},
                # len(games()) not .count: the cheap pre-count matches "<gameList" too
                "systems": [{"name": s.name, "fullname": s.fullname, "count": len(s.games())}
                            for s in systems]})

        if route == "/api/games":
            name = (q.get("system") or [""])[0]
            for s in app.systems():
                if s.name == name:
                    return self._json({"games": [
                        {"name": g.name,
                         "file": os.path.basename(g.rom),
                         "size": os.path.getsize(g.rom) if os.path.isfile(g.rom) else 0,
                         "rom": "/api/download?p=" + urllib.parse.quote(g.rom),
                         "art": _art_url(g.image) if g.image else ""}
                        for g in s.games()]})
            return self._json({"games": []})

        if route == "/api/saves":
            return self._json({"systems": saves.collect(app.saves_root, app.systems())})

        if route == "/api/bios":
            return self._json({"bios": bios_status(app)})

        if route == "/api/ports":
            return self._json({"ports": port_status(app)})

        if route == "/api/scrape/state":
            return self._json(scrape_state(app))

        if route == "/api/art/slots":
            try:
                return self._json(art_slots(app, (q.get("system") or [""])[0],
                                            (q.get("rom") or [""])[0]))
            except ValueError as e:
                return self._json({"err": str(e)}, 404)

        if route == "/api/art":
            p = (q.get("p") or [""])[0]
            if not p or not self._allowed(p):
                return self._json({"err": "denied"}, 403)
            ctype = "image/jpeg" if p.lower().endswith((".jpg", ".jpeg")) else "image/png"
            return self._file(p, ctype)

        if route == "/api/download":
            p = (q.get("p") or [""])[0]
            if not p:
                return self._json({"err": "missing p"}, 400)
            if not os.path.isabs(p):  # save rows pass rel-to-savestates paths
                p = os.path.join(app.saves_root, p)
            if not self._allowed(p):
                return self._json({"err": "denied"}, 403)
            if os.path.isdir(p):  # PSP SAVEDATA dir -> zip it on the fly
                return self._zipdir(p, os.path.basename(p) + ".zip")
            return self._file(p, "application/octet-stream", download=True)

        if route == "/api/saves.zip":
            return self._zipdir(app.saves_root, "%s-saves-%s.zip"
                                % (socket.gethostname(), time.strftime("%Y-%m-%d")))

        if route == "/api/events":
            return self._sse()

        return self._json({"err": "no route"}, 404)

    def _zipdir(self, root, download_name):
        """Stream a directory as a zip. Length unknown -> Connection: close terminates the
        body (works in every browser; zipfile happily writes to the unseekable socket)."""
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition",
                         "attachment; filename*=UTF-8''" + urllib.parse.quote(download_name))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        skip = (".stfolder", ".stversions", ".dlplay")
        try:
            with zipfile.ZipFile(self.wfile, "w", zipfile.ZIP_DEFLATED) as z:
                for dp, dns, fns in os.walk(root):
                    dns[:] = [d for d in dns if d not in skip]
                    for fn in fns:
                        if fn.startswith(".sync-conflict"):
                            continue
                        full = os.path.join(dp, fn)
                        z.write(full, os.path.relpath(full, root))
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _sse(self):
        app = self.app
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        qq = app.hub.attach()
        app.hub.send(ev="hello", clients=app.hub.count())
        try:
            while True:
                try:
                    ev = qq.get(timeout=20)
                    self.wfile.write(b"data: " + json.dumps(ev).encode() + b"\n\n")
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            app.hub.detach(qq)

    # ---- POST
    def do_POST(self):
        app = self.app
        app.touch()
        route = urllib.parse.urlparse(self.path).path

        if route == "/api/upload":
            return self._upload()

        if route == "/api/art/upload":
            return self._upload_art()

        if route in ("/api/scrape/config", "/api/scrape/test",
                     "/api/scrape/start", "/api/scrape/stop"):
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                body = {}
            if route == "/api/scrape/config":
                scrape_save_config(body)
                return self._json(scrape_state(app))
            if route == "/api/scrape/test":
                cfg = scrapers.load_config()
                return self._json(scrapers.ScreenScraperProvider(cfg).test())
            if route == "/api/scrape/start":
                out, code = scrape_start(app)
                return self._json(out, code)
            if route == "/api/scrape/stop":
                if app.scrape_job:
                    app.scrape_job.stop_flag = True
                return self._json({"ok": True})

        if route == "/api/resolve":
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            with app.plock:
                p = app.pending.pop(body.get("id", ""), None)
            if not p:
                return self._json({"err": "unknown upload"}, 404)
            try:
                ev = place_rom(app, p["staged"], p["name"], p["verdict"],
                               system_name=body.get("system"))
            except (OSError, ValueError) as e:
                return self._json({"err": str(e)}, 500)
            return self._json(ev)

        return self._json({"err": "no route"}, 404)

    def _upload(self):
        app = self.app
        name = urllib.parse.unquote(self.headers.get("X-DLP-Name") or "")
        tid = re.sub(r"[^A-Za-z0-9._-]", "_", (self.headers.get("X-DLP-Id") or "").strip()[:40]
                     ).lstrip(".") or str(time.time())   # it becomes part of a file name
        port_hdr = (self.headers.get("X-DLP-Port") or "").strip()[:40]  # "key:slot" -> place_port
        length = int(self.headers.get("Content-Length") or 0)
        if not name or length <= 0:
            self.close_connection = True  # body unread -- don't let keep-alive reuse this pipe
            return self._json({"err": "missing name/length"}, 400)
        try:
            fname = _safe_name(name)
        except ValueError:
            self.close_connection = True
            return self._json({"err": "bad filename"}, 400)

        du = shutil.disk_usage(app.roms)
        if length > du.free - 256 * 1024 * 1024:  # keep a 256MB floor
            self.close_connection = True
            return self._json({"ev": "reject", "file": fname,
                               "msg": "Not enough free space on the device for that file"})

        staged = os.path.join(app.staging, f"{tid}-{fname}")
        got, last = 0, 0.0
        app.hub.send(ev="recv", id=tid, file=fname, done=0, total=length)
        try:
            with open(staged, "wb") as out:
                while got < length:
                    chunk = self.rfile.read(min(CHUNK, length - got))
                    if not chunk:
                        raise ConnectionResetError
                    out.write(chunk)
                    got += len(chunk)
                    app.touch()
                    now = time.time()
                    if now - last > 0.25 or got == length:
                        last = now
                        app.hub.send(ev="recv", id=tid, file=fname, done=got, total=length)
        except (ConnectionResetError, BrokenPipeError, OSError):
            try:
                os.unlink(staged)
            except OSError:
                pass
            app.hub.send(ev="abort", id=tid, file=fname)
            return

        # explicit port-install target (Ports tab drop/pick) skips identification entirely
        if port_hdr:
            pk, _, si = port_hdr.partition(":")
            try:
                slot = int(si) if si else 0
            except ValueError:
                slot = 0
            try:
                return self._json(place_port(app, staged, fname, pk, slot))
            except (OSError, ValueError, zipfile.BadZipFile) as e:
                try:
                    os.unlink(staged)
                except OSError:
                    pass
                ev = {"ev": "port_bad", "file": fname, "msg": f"Couldn't install that: {e}"}
                app.hub.send(**ev)
                return self._json(ev)

        verdict = ident.identify(staged, fname, app.defs, app.idx)
        # a bare ROM whose md5 matches a waiting port auto-routes there (drop OoT -> SoH)
        if (verdict.kind == "rom" and verdict.inner is None and verdict.system is not None
                and verdict.system.name in _port_waiting_systems(app)):
            m = ident.match_port_md5(_md5_file(staged), verdict.system.name)
            if m:
                try:
                    return self._json(place_port(app, staged, fname, m[0], m[1]))
                except (OSError, ValueError, zipfile.BadZipFile):
                    pass   # fall through to normal ROM placement
        try:
            if verdict.kind == "rom":
                return self._json(place_rom(app, staged, fname, verdict))
            if verdict.kind == "bios":
                return self._json(place_bios(app, staged, verdict))
            if verdict.kind == "save":
                return self._json(place_save(app, staged, fname))
            if verdict.kind == "choice":
                with app.plock:
                    app.pending[tid] = {"staged": staged, "name": fname, "verdict": verdict}
                ev = {"ev": "choice", "id": tid, "file": fname, "title": verdict.title,
                      "candidates": verdict.candidates}
                app.hub.send(**ev)
                return self._json(ev)
            os.unlink(staged)
            ev = {"ev": "reject", "file": fname, "msg": verdict.reason}
            app.hub.send(**ev)
            return self._json(ev)
        except (OSError, ValueError, zipfile.BadZipFile) as e:
            try:
                os.unlink(staged)
            except OSError:
                pass
            ev = {"ev": "reject", "file": fname, "msg": f"Couldn't place that: {e}"}
            app.hub.send(**ev)
            return self._json(ev)


    def _upload_art(self):
        """Small cousin of _upload for the Art Studio: the body is an image, the headers
        say which game+slot it belongs to. No identification cascade -- the human already
        decided what this picture is."""
        app = self.app
        sysname = (self.headers.get("X-DLP-System") or "").strip()
        rom = urllib.parse.unquote(self.headers.get("X-DLP-Rom") or "")
        slot = (self.headers.get("X-DLP-Slot") or "cover").strip()
        length = int(self.headers.get("Content-Length") or 0)
        if not sysname or not rom or length <= 0:
            self.close_connection = True
            return self._json({"err": "missing system/rom/length"}, 400)
        if length > artstore.MAX_BYTES:
            self.close_connection = True
            return self._json({"ev": "reject", "file": rom,
                               "msg": "Image is over 25MB -- too big for game art"})
        staged = os.path.join(app.staging, "art-%d-%s" % (time.time_ns(), slot))
        got = 0
        try:
            with open(staged, "wb") as out:
                while got < length:
                    chunk = self.rfile.read(min(CHUNK, length - got))
                    if not chunk:
                        raise ConnectionResetError
                    out.write(chunk)
                    got += len(chunk)
                    app.touch()
        except (ConnectionResetError, BrokenPipeError, OSError):
            try:
                os.unlink(staged)
            except OSError:
                pass
            return
        try:
            return self._json(place_art(app, staged, sysname, rom, slot))
        except (OSError, ValueError) as e:
            ev = {"ev": "reject", "file": rom, "msg": str(e)}
            app.hub.send(**ev)
            return self._json(ev)


def _lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.1.1", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "?"


def idle_watch(app, server, minutes):
    """Self-stop: no requests AND no connected viewers for `minutes` -> clean exit.
    Started from Settings, gone when forgotten -- never an always-on daemon."""
    while True:
        time.sleep(30)
        if app.hub.count() == 0 and time.time() - app.last_activity > minutes * 60:
            server.shutdown()
            return


def main():
    ap = argparse.ArgumentParser(description="lowerdeck Download Play portal")
    ap.add_argument("--port", type=int, default=8480)
    ap.add_argument("--roms", default="/storage/roms")
    ap.add_argument("--es-cfg", default=library.ES_CFG)
    ap.add_argument("--device-name", default="RG DS")
    ap.add_argument("--idle-min", type=float, default=15)
    args = ap.parse_args()

    library.ES_CFG = args.es_cfg  # dev harness points this at a fake tree
    app = App({"roms": args.roms, "es_cfg": args.es_cfg, "device_name": args.device_name})
    app.sweep_trash()
    Handler.app = app

    srv = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    srv.daemon_threads = True
    threading.Thread(target=idle_watch, args=(app, srv, args.idle_min), daemon=True).start()
    print(f"dlplay {VERSION} serving {args.roms} on http://{_lan_ip()}:{args.port}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()