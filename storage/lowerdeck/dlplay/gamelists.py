# SPDX-License-Identifier: GPL-2.0-or-later
# dlplay/gamelists.py - make a dropped ROM APPEAR, not just exist on disk.
#
# lowerdeck's catalog renders from ES gamelist.xml (library.py), so a file landing in
# /storage/roms/<sys>/ is invisible until it has a <game> entry -- the known "sideloaded
# ROMs don't appear" gap. This module closes it: after placement we append a minimal
# entry (atomic tmp+rename, ES-compatible), and best-effort fetch box art from the
# libretro-thumbnails mirror so the game lands on the shelf WITH a cover.

import os
import re
import tempfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

# es system name -> libretro-thumbnails repo name (only systems this device realistically
# sees; misses just mean "no art yet", never an error).
LIBRETRO_REPO = {
    "nes": "Nintendo - Nintendo Entertainment System",
    "snes": "Nintendo - Super Nintendo Entertainment System",
    "n64": "Nintendo - Nintendo 64",
    "gb": "Nintendo - Game Boy",
    "gbc": "Nintendo - Game Boy Color",
    "gba": "Nintendo - Game Boy Advance",
    "nds": "Nintendo - Nintendo DS",
    "n3ds": "Nintendo - Nintendo 3DS",
    "3ds": "Nintendo - Nintendo 3DS",
    "virtualboy": "Nintendo - Virtual Boy",
    "megadrive": "Sega - Mega Drive - Genesis",
    "genesis": "Sega - Mega Drive - Genesis",
    "mastersystem": "Sega - Master System - Mark III",
    "gamegear": "Sega - Game Gear",
    "segacd": "Sega - Mega-CD - Sega CD",
    "saturn": "Sega - Saturn",
    "dreamcast": "Sega - Dreamcast",
    "psx": "Sony - PlayStation",
    "psp": "Sony - PlayStation Portable",
    "pcengine": "NEC - PC Engine - TurboGrafx 16",
    "atari2600": "Atari - 2600",
    "atari7800": "Atari - 7800",
    "lynx": "Atari - Lynx",
    "wonderswan": "Bandai - WonderSwan",
    "wonderswancolor": "Bandai - WonderSwan Color",
    "ngp": "SNK - Neo Geo Pocket",
    "ngpc": "SNK - Neo Geo Pocket Color",
    "neogeo": "SNK - Neo Geo",
    "arcade": "MAME",
    "mame": "MAME",
    "fbneo": "FBNeo - Arcade Games",
}

# thumbnail server sanitization: these characters are replaced with '_' in repo filenames
_THUMB_BAD = re.compile(r"[&*/:`<>?\\|\"]")


def add_entry(system_path, rom_filename, title):
    """Append a <game> entry to <system_path>/gamelist.xml (created if absent) unless the
    path is already listed. Atomic tmp+rename on the same filesystem. Returns True if added."""
    gl = os.path.join(system_path, "gamelist.xml")
    rel = "./" + rom_filename
    try:
        root = ET.parse(gl).getroot()
    except (ET.ParseError, OSError):
        root = ET.Element("gameList")
    for g in root.findall("game"):
        if (g.findtext("path") or "").strip() in (rel, rom_filename):
            return False  # already listed (re-upload / duplicate)
    game = ET.SubElement(root, "game")
    ET.SubElement(game, "path").text = rel
    ET.SubElement(game, "name").text = title
    _write_atomic(gl, root)
    return True


def set_art(system_path, rom_filename, image_rel):
    """Point an existing entry's <image>+<thumbnail> at fetched art (both fields: library.py
    prefers <thumbnail>, ES uses <image>)."""
    return set_fields(system_path, rom_filename,
                      {"image": image_rel, "thumbnail": image_rel})


def set_fields(system_path, rom_filename, fields):
    """Set arbitrary tag->text pairs on an existing entry (art slots write per-tag:
    cover -> <thumbnail>, splash -> <image>, logo -> <marquee>). Atomic; returns True
    if the entry was found."""
    gl = os.path.join(system_path, "gamelist.xml")
    rel = "./" + rom_filename
    try:
        root = ET.parse(gl).getroot()
    except (ET.ParseError, OSError):
        return False
    for g in root.findall("game"):
        if (g.findtext("path") or "").strip() in (rel, rom_filename):
            for tag, text in fields.items():
                el = g.find(tag)
                if el is None:
                    el = ET.SubElement(g, tag)
                el.text = text
            _write_atomic(gl, root)
            return True
    return False


def merge_fields(system_path, rom_filename, fields):
    """Fill-only cousin of set_fields: writes a tag ONLY when it's missing or empty.
    The scrape job uses this for metadata so it can never clobber hand-edited or
    genome-era values. Returns True if anything was written."""
    gl = os.path.join(system_path, "gamelist.xml")
    rel = "./" + rom_filename
    try:
        root = ET.parse(gl).getroot()
    except (ET.ParseError, OSError):
        return False
    for g in root.findall("game"):
        if (g.findtext("path") or "").strip() in (rel, rom_filename):
            wrote = False
            for tag, text in fields.items():
                if (g.findtext(tag) or "").strip():
                    continue
                el = g.find(tag)
                if el is None:
                    el = ET.SubElement(g, tag)
                el.text = text
                wrote = True
            if wrote:
                _write_atomic(gl, root)
            return wrote
    return False


def _write_atomic(gl, root):
    ET.indent(root)  # keep the file human-diffable, like ES writes it
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(gl), suffix=".gamelist.tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(b'<?xml version="1.0"?>\n')
            f.write(ET.tostring(root, encoding="utf-8"))
        os.replace(tmp, gl)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


_REGION_RANK = ("(usa", "(world", "(europe", "(japan")
_INDEX_CACHE = {}   # repo name -> list of png names (one server round-trip per system)


def _art_index(repo, cache_dir, timeout=10.0):
    """The Named_Boxarts/ directory listing for a system, as a list of filenames.
    Exact-stem guessing misses real repo names ('Fire Emblem (USA, Australia).png'),
    so we match against the REAL list instead. Cached in memory + on disk (survives
    daemon restarts; a stale index only costs a fresh 404, never wrong art)."""
    if repo in _INDEX_CACHE:
        return _INDEX_CACHE[repo]
    names = []
    disk = os.path.join(cache_dir, re.sub(r"[^A-Za-z0-9]+", "_", repo) + ".txt")
    try:
        with open(disk, encoding="utf-8") as f:
            names = f.read().splitlines()
    except OSError:
        pass
    if not names:
        url = ("https://thumbnails.libretro.com/" + urllib.parse.quote(repo)
               + "/Named_Boxarts/")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "dlplay/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                html = r.read(8 * 1024 * 1024).decode("utf-8", "replace")
            names = [urllib.parse.unquote(m) for m in
                     re.findall(r'href="([^"]+\.png)"', html)]
            if names:
                os.makedirs(cache_dir, exist_ok=True)
                fd, tmp = tempfile.mkstemp(dir=cache_dir, suffix=".idx.tmp")
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write("\n".join(names))
                os.replace(tmp, disk)
        except (OSError, ValueError):
            names = []
    _INDEX_CACHE[repo] = names
    return names


def _pick_art(index, stems, title):
    """Choose a repo filename: exact stem match, else 'Title (' prefix with region
    preference. Deliberately conservative -- wrong art is worse than no art."""
    byfold = {n.casefold(): n for n in index}
    for s in stems:
        hit = byfold.get((_THUMB_BAD.sub("_", s) + ".png").casefold())
        if hit:
            return hit
    prefix = (_THUMB_BAD.sub("_", title) + " (").casefold()
    matches = [n for n in index if n.casefold().startswith(prefix)]
    if matches:
        for tag in _REGION_RANK:
            for n in matches:
                if tag in n.casefold():
                    return n
        return matches[0]
    return None


def fetch_art(system_name, system_path, rom_filename, name_candidates, timeout=6.0):
    """Best-effort box art from thumbnails.libretro.com, matched against the system's
    real art index (see _art_index). `name_candidates` = raw stems first (placed file,
    zip inner member), cleaned title last. Saves as images/<stem>-thumb.png, rewires
    the gamelist entry. Returns image_rel or None -- never raises (art is a bonus,
    not a step that can fail the upload)."""
    repo = LIBRETRO_REPO.get(system_name)
    if not repo:
        return None
    cands = list(dict.fromkeys(c for c in name_candidates if c))  # ordered dedupe
    if not cands:
        return None
    stem = os.path.splitext(rom_filename)[0]
    img_dir = os.path.join(system_path, "images")
    image_rel = f"./images/{stem}-thumb.png"
    dest = os.path.join(img_dir, f"{stem}-thumb.png")

    cache_dir = os.path.join(os.path.dirname(system_path.rstrip("/\\")), ".dlplay", "artindex")
    index = _art_index(repo, cache_dir)
    picks = []
    if index:
        hit = _pick_art(index, cands[:-1] or cands, cands[-1])
        if hit:
            picks = [hit]
    else:  # offline / listing blocked: fall back to direct guesses
        picks = [_THUMB_BAD.sub("_", c) + ".png" for c in cands]

    data = None
    for fname in picks:
        url = ("https://thumbnails.libretro.com/"
               + urllib.parse.quote(repo) + "/Named_Boxarts/" + urllib.parse.quote(fname))
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "dlplay/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                blob = r.read(8 * 1024 * 1024)
            if blob.startswith(b"\x89PNG"):
                data = blob
                break
        except (OSError, ValueError):
            continue
    if data is None:
        return None
    try:
        os.makedirs(img_dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=img_dir, suffix=".art.tmp")
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
    except OSError:
        return None
    if set_art(system_path, rom_filename, image_rel):
        return image_rel
    return None
