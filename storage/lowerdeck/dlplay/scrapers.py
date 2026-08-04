# SPDX-License-Identifier: GPL-2.0-or-later
# dlplay/scrapers.py - provider framework + the one-button bulk scrape job.
#
# Art Studio phase "common scrapers" (plan: 2026-07-07-rgos-art-studio-scraping).
# How people actually use these things: enter their ScreenScraper account once, press
# SCRAPE, walk away. So: no review queue -- only identity-confident matches (CRC, exact
# stem) are auto-applied; everything else is counted as "not matched" and skipped.
#
#   * Providers fill artstore SLOTS + gamelist metadata; the frontend never knows which
#     provider ran. libretro-thumbnails = the zero-account default (cover/screenshot/
#     title, name-keyed). ScreenScraper = the login tier (all five slots + rich
#     metadata, CRC-keyed -- the same match logic as tools/screenscraper/ss_scrape.py,
#     which dodged the NDS filename-404 bug).
#   * Credentials live in /storage/.config/lowerdeck/scrape.json (0600). devid/
#     devpassword identify the APP -- rgOS builds must ship their OWN registered devid,
#     never Knulli's -- that is a release blocker, tracked in ROADMAP.md.
#     ssid/sspassword are the USER's own account.
#   * Resumable by construction: per-system attempted-sets under <roms>/.dlplay/
#     artstudio/ mean a quota stop or reboot loses nothing -- press SCRAPE again and it
#     continues. Locked slots (human picks) are never touched.
#   * Fetched images go through artstore.set_slot -> normalizer, so a 2MB ScreenScraper
#     PNG lands as the same slot-ceiling PNG a user upload would.

import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib

from dlplay import artstore, gamelists

CONFIG_PATH = "/storage/.config/lowerdeck/scrape.json"
SS_API = "https://api.screenscraper.fr/api2"
CRC_MAX_BYTES = 256 * 1024 * 1024

# es system name -> ScreenScraper systemeid (sharpens name+size fallback for huge ROMs)
SS_SYSTEMEID = {
    "32x": 19, "atari2600": 26, "atari5200": 40, "atari7800": 41, "atarilynx": 28, "lynx": 28,
    "colecovision": 48, "dreamcast": 23, "fds": 106, "gamegear": 21, "gb": 9, "gba": 12,
    "gbc": 10, "gc": 13, "gamecube": 13, "intellivision": 115, "mame": 75, "arcade": 75,
    "mastersystem": 2, "megadrive": 1, "genesis": 1, "n3ds": 17, "3ds": 17, "n64": 14,
    "nds": 15, "neogeopocket": 25, "ngp": 25, "ngpc": 82, "nes": 3, "odyssey2": 104,
    "pc": 135, "pcengine": 31, "pcenginecd": 114, "ps2": 58, "psp": 61, "psx": 57,
    "saturn": 22, "segacd": 20, "snes": 4, "supergrafx": 105, "vectrex": 102,
    "virtualboy": 11, "wonderswan": 45, "wonderswancolor": 46,
}

# ScreenScraper media type -> artstore slot
SS_MEDIA_SLOT = {"box-2D": "cover", "mixrbv2": "splash", "wheel": "logo",
                 "ss": "screenshot", "sstitle": "title"}

_REGION_ORDER = {
    "us": ["us", "wor", "eu", "ss", "jp", "fr"],
    "eu": ["eu", "wor", "us", "ss", "jp", "fr"],
    "jp": ["jp", "wor", "us", "eu", "ss", "fr"],
}
_LANG_PREF = ["en", "wor", "fr"]

ROM_EXTS = {".zip", ".7z", ".chd", ".cue", ".iso", ".cso", ".pbp", ".nds", ".gba", ".gb",
            ".gbc", ".sfc", ".smc", ".nes", ".md", ".gen", ".sms", ".gg", ".n64", ".z64",
            ".v64", ".ngp", ".ngc", ".ws", ".wsc", ".vb", ".col", ".int", ".a26", ".a78",
            ".lnx", ".pce", ".sgx", ".32x", ".fds", ".bin", ".m3u", ".rvz", ".3ds", ".cia"}


class QuotaExceeded(Exception):
    pass


# ---------------------------------------------------------------- config

_DEFAULTS = {"region": "us",
             "screenscraper": {"ssid": "", "sspassword": "",
                               "devid": "", "devpassword": "", "softname": "rgOS"}}


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}
    out = json.loads(json.dumps(_DEFAULTS))  # deep copy
    out.update({k: v for k, v in cfg.items() if k != "screenscraper"})
    out["screenscraper"].update(cfg.get("screenscraper") or {})
    return out


def save_config(cfg):
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=1)
    os.replace(tmp, CONFIG_PATH)
    try:
        os.chmod(CONFIG_PATH, 0o600)   # it holds the user's ScreenScraper password
    except OSError:
        pass


# ---------------------------------------------------------------- shared bits

def crc32_of(path):
    """CRC32 identity: zip -> the biggest inner member's stored CRC (no decompress);
    bare file -> hash the bytes (skip >256MB)."""
    try:
        if path.lower().endswith(".zip"):
            with zipfile.ZipFile(path) as z:
                cand = [i for i in z.infolist() if not i.is_dir()]
                if not cand:
                    return None
                cand.sort(key=lambda i: i.file_size, reverse=True)
                return f"{cand[0].CRC & 0xFFFFFFFF:08X}"
        if os.path.getsize(path) > CRC_MAX_BYTES:
            return None
        crc = 0
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                crc = zlib.crc32(chunk, crc)
        return f"{crc & 0xFFFFFFFF:08X}"
    except (OSError, zipfile.BadZipFile, zlib.error):
        return None


def _best(items, key, prefs):
    if not items:
        return None
    by = {}
    for it in items:
        by.setdefault((it.get(key) or "").lower(), it)
    for p in prefs:
        if p in by:
            return by[p]
    return items[0]


def _fetch(url, timeout=60, ua="rgOS-artstudio/1.0"):
    """GET returning bytes; None on 404; QuotaExceeded on the SS quota/thread errors."""
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        try:
            text = e.read().decode("utf-8", "replace").lower()
        except Exception:
            text = ""
        if e.code in (429, 430, 431) or "quota" in text or "maximum threads" in text:
            raise QuotaExceeded(f"HTTP {e.code}")
        if e.code == 404:
            return None
        raise


# ---------------------------------------------------------------- ScreenScraper

class ScreenScraperProvider:
    """The login tier. CRC-first identity via jeuInfos.php; fills all five slots +
    gamelist metadata. Free tier = 1 thread + a daily request cap; QuotaExceeded stops
    the job cleanly (the attempted-set makes tomorrow's run resume for free)."""
    key = "screenscraper"
    label = "ScreenScraper"

    def __init__(self, cfg):
        ss = cfg.get("screenscraper") or {}
        self.ssid = ss.get("ssid", "")
        self.sspassword = ss.get("sspassword", "")
        self.devid = ss.get("devid", "")
        self.devpassword = ss.get("devpassword", "")
        self.softname = ss.get("softname") or "rgOS"
        self.regions = _REGION_ORDER.get(cfg.get("region", "us"), _REGION_ORDER["us"])

    def configured(self):
        return bool(self.ssid and self.sspassword and self.devid and self.devpassword)

    def _params(self):
        return {"devid": self.devid, "devpassword": self.devpassword,
                "softname": self.softname, "output": "json",
                "ssid": self.ssid, "sspassword": self.sspassword}

    def test(self):
        """Auth check via ssuserInfos.php -> {ok, user, requests_today, max_per_day} or
        {ok: False, error}. This is the Settings 'Test' button."""
        if not self.configured():
            return {"ok": False, "error": "Fill in all four ScreenScraper fields first"}
        url = SS_API + "/ssuserInfos.php?" + urllib.parse.urlencode(self._params())
        try:
            raw = _fetch(url, timeout=30)
            if not raw:
                return {"ok": False, "error": "No response from ScreenScraper"}
            u = json.loads(raw).get("response", {}).get("ssuser") or {}
            if not u.get("id"):
                return {"ok": False, "error": "Login rejected -- check username/password"}
            return {"ok": True, "user": u.get("id"),
                    "requests_today": int(u.get("requeststoday") or 0),
                    "max_per_day": int(u.get("maxrequestsperday") or 0)}
        except QuotaExceeded:
            return {"ok": False, "error": "Daily quota already used up (login itself is fine)"}
        except Exception as e:
            return {"ok": False, "error": f"Couldn't reach ScreenScraper: {e}"}

    def lookup(self, system_name, rom_path):
        """jeuInfos by CRC (+name/size fallback). Returns the jeu dict or None."""
        p = self._params()
        p["romtype"] = "rom"
        p["romnom"] = os.path.basename(rom_path)
        try:
            p["romtaille"] = str(os.path.getsize(rom_path))
        except OSError:
            pass
        crc = crc32_of(rom_path)
        if crc:
            p["crc"] = crc
        sysid = SS_SYSTEMEID.get(system_name)
        if sysid:
            p["systemeid"] = str(sysid)
        raw = _fetch(SS_API + "/jeuInfos.php?" + urllib.parse.urlencode(p))
        if not raw:
            return None
        try:
            return json.loads(raw).get("response", {}).get("jeu")
        except (ValueError, AttributeError):
            return None

    def media_url(self, jeu, slot):
        want = {v: k for k, v in SS_MEDIA_SLOT.items()}[slot]
        medias = [m for m in (jeu.get("medias") or []) if (m.get("type") or "") == want]
        m = _best(medias, "region", self.regions)
        if not m or not m.get("url"):
            return None
        sep = "&" if "?" in m["url"] else "?"
        return m["url"] + sep + urllib.parse.urlencode(self._params())

    def metadata(self, jeu):
        """gamelist-shaped metadata dict (ES tag -> text). Only real values included."""
        out = {}
        noms = jeu.get("noms") or []
        n = _best(noms, "region", self.regions)
        if n and n.get("text"):
            out["name"] = n["text"]
        syn = _best(jeu.get("synopsis") or [], "langue", _LANG_PREF)
        if syn and syn.get("text"):
            out["desc"] = syn["text"]
        genres = []
        for g in (jeu.get("genres") or []):
            gn = _best(g.get("noms") or [], "langue", _LANG_PREF)
            if gn and gn.get("text"):
                genres.append(gn["text"])
        if genres:
            out["genre"] = ", ".join(genres[:2])
        for src, tag in (("developpeur", "developer"), ("editeur", "publisher"),
                         ("joueurs", "players")):
            v = (jeu.get(src) or {}).get("text")
            if v:
                out[tag] = v
        note = (jeu.get("note") or {}).get("text")
        try:
            if note:
                out["rating"] = f"{float(note) / 20.0:.2f}"   # SS is /20, ES wants 0..1
        except ValueError:
            pass
        d = _best(jeu.get("dates") or [], "region", self.regions)
        if d and d.get("text"):
            t = d["text"].replace("-", "")
            if len(t) == 4:
                t += "0101"
            if len(t) == 8:
                out["releasedate"] = t + "T000000"
        return out


# ---------------------------------------------------------------- libretro

class LibretroProvider:
    """The zero-account default. Name-keyed against the real directory listings
    (gamelists._art_index); covers + screenshots + title screens only."""
    key = "libretro"
    label = "Libretro Thumbnails"
    SLOT_DIR = {"cover": "Named_Boxarts", "screenshot": "Named_Snaps", "title": "Named_Titles"}

    def __init__(self, roms_root):
        self.cache = os.path.join(roms_root, ".dlplay", "artindex")
        self._indexes = {}   # (repo, dir) -> names

    def _index(self, repo, subdir):
        key = (repo, subdir)
        if key in self._indexes:
            return self._indexes[key]
        names = []
        disk = os.path.join(self.cache,
                            re.sub(r"[^A-Za-z0-9]+", "_", repo + "_" + subdir) + ".txt")
        try:
            with open(disk, encoding="utf-8") as f:
                names = f.read().splitlines()
        except OSError:
            pass
        if not names:
            url = ("https://thumbnails.libretro.com/" + urllib.parse.quote(repo)
                   + "/" + subdir + "/")
            try:
                html = (_fetch(url, timeout=15) or b"").decode("utf-8", "replace")
                names = [urllib.parse.unquote(m) for m in
                         re.findall(r'href="([^"]+\.png)"', html)]
                if names:
                    os.makedirs(self.cache, exist_ok=True)
                    fd, tmp = tempfile.mkstemp(dir=self.cache, suffix=".idx.tmp")
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        f.write("\n".join(names))
                    os.replace(tmp, disk)
            except (OSError, ValueError, QuotaExceeded):
                names = []
        self._indexes[key] = names
        return names

    def media_url(self, system_name, rom_filename, title, slot):
        repo = gamelists.LIBRETRO_REPO.get(system_name)
        subdir = self.SLOT_DIR.get(slot)
        if not repo or not subdir:
            return None
        index = self._index(repo, subdir)
        if not index:
            return None
        stems = [os.path.splitext(rom_filename)[0], title]
        hit = gamelists._pick_art(index, stems[:1], stems[-1])
        if not hit:
            return None
        return ("https://thumbnails.libretro.com/" + urllib.parse.quote(repo)
                + "/" + subdir + "/" + urllib.parse.quote(hit))


# ---------------------------------------------------------------- the bulk job

JOB_SLOTS = ("cover", "splash", "logo", "screenshot", "title")


def on_charger():
    """True when external power is present (a full pack still reads online=1).
    The bulk scrape is gated on this: the 2026-07-08 overnight pass kept the device
    awake all night on battery and drained it flat."""
    try:
        return open("/sys/class/power_supply/charger/online").read().strip() == "1"
    except OSError:
        return True   # no charger node (dev box) -> never block


class ScrapeJob:
    """One background fill pass over the whole device library. Fill-only semantics:
    a slot that exists (or is locked) is never touched; metadata only fills EMPTY
    gamelist fields. Stop/quota-safe at game granularity."""

    def __init__(self, app, systems, cfg):
        self.app = app                     # needs .roms .hub .touch() .poke_catalog()
        self.systems = systems             # library.System list snapshot
        self.cfg = cfg
        self.ss = ScreenScraperProvider(cfg)
        self.lr = LibretroProvider(app.roms)
        self.stop_flag = False
        self.state = {"running": True, "system": "", "sys_done": 0, "sys_total": 0,
                      "done": 0, "total": 0, "art": 0, "matched": 0, "nomatch": 0,
                      "skipped": 0, "stopped": "", "provider":
                      "screenscraper+libretro" if self.ss.configured() else "libretro"}
        self.thread = threading.Thread(target=self._run, daemon=True)

    # -- state files: <roms>/.dlplay/artstudio/<sys>.attempted.json
    def _att_path(self, sysname):
        return os.path.join(self.app.roms, ".dlplay", "artstudio", sysname + ".attempted.json")

    def _load_att(self, sysname):
        try:
            return set(json.load(open(self._att_path(sysname))))
        except (OSError, ValueError):
            return set()

    def _save_att(self, sysname, att):
        p = self._att_path(sysname)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        try:
            json.dump(sorted(att), open(p + ".tmp", "w"))
            os.replace(p + ".tmp", p)
        except OSError:
            pass

    def _emit(self):
        self.app.hub.send(ev="scrape", **self.state)

    def start(self):
        self.thread.start()

    def _run(self):
        try:
            games = [(s, g) for s in self.systems for g in s.games()]
            self.state["total"] = len(games)
            cur_sys, att, dirty = None, set(), 0
            for s, g in games:
                if self.stop_flag:
                    self.state["stopped"] = "stopped"
                    break
                if not on_charger():
                    # charger yanked mid-pass: stop clean at game granularity rather
                    # than churn the battery down (the 2026-07-08 drain lesson)
                    self.state["stopped"] = "battery"
                    break
                if s.name != (cur_sys and cur_sys.name):
                    if cur_sys:
                        self._save_att(cur_sys.name, att)
                    cur_sys, att = s, self._load_att(s.name)
                    self.state["system"] = s.fullname
                    self.state["sys_total"] = len(s.games())
                    self.state["sys_done"] = 0
                self.state["done"] += 1
                self.state["sys_done"] += 1
                self.app.touch()           # a running job must inhibit the idle self-stop
                try:
                    r = self._one_game(s, g, att)
                except QuotaExceeded:
                    self.state["stopped"] = "quota"
                    break
                except Exception:
                    # transient network blip (this device's wifi drops for a minute
                    # under load) -- game stays un-attempted, next run retries it
                    r = "nomatch"
                    time.sleep(1)
                self.state[r] = self.state.get(r, 0) + 1
                dirty += 1
                if dirty >= 20:
                    self._save_att(cur_sys.name, att)
                    dirty = 0
                    self._emit()
            if cur_sys:
                self._save_att(cur_sys.name, att)
        finally:
            self.state["running"] = False
            self._emit()
            self.app.poke_catalog()

    def _one_game(self, system, game, att):
        """Returns 'skipped' | 'matched' | 'nomatch'. Adds to att once queried."""
        rom = os.path.basename(game.rom)
        stem = os.path.splitext(rom)[0]
        sysdir = os.path.dirname(game.rom)
        # A game that already HAS primary art -- ANY provenance: dlplay's own -thumb,
        # the legacy ScreenScraper/ES corpus' -image, or whatever file the gamelist
        # points at -- is DONE for the bulk pass: no lookup, no downloads. Presence used
        # to be judged per-slot against dlplay's canonical -thumb path only, so on
        # 2026-07-08 ~5k games with perfectly good -image art each burned a
        # ScreenScraper lookup (+ sibling-slot downloads) and the pass ran all night.
        # Slot-level fill + metadata enrichment for arted games stays available in the
        # per-game Art Studio editor.
        base = os.path.join(sysdir, "images", stem)
        if (os.path.isfile(base + "-thumb.png") or os.path.isfile(base + "-image.png")
                or (game.image and os.path.isfile(game.image))):
            return "skipped"
        missing = [sl for sl in JOB_SLOTS
                   if not os.path.isfile(artstore.slot_dest(sysdir, rom, sl))
                   and not artstore.is_locked(sysdir, rom, sl)]
        # skip without an API call when we've queried this game before (some games
        # legitimately lack a media type upstream -- without the attempted-set we'd
        # re-query them forever and never converge), or when nothing is missing
        if stem in att:
            return "skipped"
        if not missing and not self._needs_meta(game):
            return "skipped"

        got_any = False
        jeu = None
        if self.ss.configured():
            jeu = self.ss.lookup(system.name, game.rom)     # may raise QuotaExceeded
        if jeu:
            for slot in missing:
                url = self.ss.media_url(jeu, slot)
                if url and self._grab(url, sysdir, rom, slot, "screenscraper"):
                    got_any = True
                    time.sleep(0.4)                          # polite free-tier pacing
            meta = self.ss.metadata(jeu)   # merge_fields fills EMPTY tags only
            if meta:
                gamelists.merge_fields(sysdir, rom, meta)
                got_any = True
        # libretro fills whatever ScreenScraper couldn't (or everything, account-free)
        for slot in ("cover", "screenshot", "title"):
            if slot in missing and not os.path.isfile(artstore.slot_dest(sysdir, rom, slot)):
                url = self.lr.media_url(system.name, rom, game.name, slot)
                if url and self._grab(url, sysdir, rom, slot, "libretro"):
                    got_any = True
        if got_any:
            self.state["art"] = self.state.get("art", 0) + 1
            self.app.poke_catalog()
        # only NOW is the game "attempted" -- a network blip that raised above leaves it
        # unmarked, so the next run retries it instead of skipping it forever
        att.add(stem)
        return "matched" if (jeu or got_any) else "nomatch"

    def _needs_meta(self, game):
        """True when any enrichment field is empty on the parsed Game. desc isn't on
        the Game object, so it rides along whenever anything else is missing
        (merge_fields only ever fills empty tags, so over-asking is harmless)."""
        return any(not getattr(game, tag, None)
                   for tag in ("genre", "developer", "publisher", "players",
                               "rating", "releasedate"))

    def _grab(self, url, sysdir, rom, slot, provider):
        """Download -> normalize -> slot file -> gamelist tag. False on any miss."""
        try:
            data = _fetch(url, timeout=120,
                          ua="rgOS-artstudio/1.0" if provider != "libretro" else "dlplay/1.0")
        except QuotaExceeded:
            raise
        except Exception:
            return False
        if not data or len(data) < 256:
            return False
        fd, tmp = tempfile.mkstemp(dir=os.path.join(self.app.roms, ".dlplay", "staging"),
                              suffix=".scrape")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            res = artstore.set_slot(sysdir, rom, slot, tmp, provider, False)
        except (ValueError, OSError):
            return False
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        tag = artstore.SLOTS[slot][1]
        if tag:
            fields = {tag: res["rel"]}
            if slot == "cover" and not os.path.isfile(
                    artstore.slot_dest(sysdir, rom, "splash")):
                fields["image"] = res["rel"]
            gamelists.set_fields(sysdir, rom, fields)
        return True
