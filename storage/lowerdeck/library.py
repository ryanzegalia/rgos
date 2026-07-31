# SPDX-License-Identifier: GPL-2.0-or-later
# library.py - read ES's data layer so lowerdeck can render the catalog itself.
#
# ES stays the data OWNER (scraping, gamelists) and the launch BACKEND (:1234 IPC / runemu).
# We only READ: es_systems.cfg (the system list) + each system's gamelist.xml (the games + art).
# This is the foundation of the "lowerdeck as touch frontend" build (option A).

import hashlib
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ES_CFG = "/storage/.config/emulationstation/es_systems.cfg"
_SKIP_SYSTEMS = {"tools"}   # "tools" = ROCKNIX utilities; "ports" (PortMaster) now SHOWN as a system
THEME_SYSTEMS = Path(
    "/storage/.config/emulationstation/themes/dii-ess-aye/assets/images/systems"
)
# Theme-pass logos: the dii-ess-aye system logos with their baked light-gray
# background keyed out (tools/prep_system_logos.py), so they composite cleanly
# onto the tinted channel cards. Preferred over the raw theme PNGs when present.
LOWERDECK_SYSTEMS = Path("/storage/lowerdeck/assets/theme/systems")
LOWERDECK_SYSTEMS_DARK = Path("/storage/lowerdeck/assets/theme/systems-dark")

# Downscaled box-art cache. The scraped "-thumb" covers are actually full ~640px ~480KB PNGs that
# read ~80ms each off the SD; a 256px JPG of the same cover is ~27KB and reads ~1ms. The catalog
# and the batch generator (gen_thumbs.py) share thumb_path() so their cache keys always agree.
THUMB_DIR = "/storage/thumbnails/lowerdeck"
THUMB_PX = 256


def thumb_path(src):
    """Cache path for a downscaled JPG of box-art `src`, keyed by the source's absolute path.
    Freshness is decided by mtime at read time (a re-scrape regenerates); the name carries no
    mtime, so a stale thumb is overwritten in place rather than orphaned."""
    if not src:
        return ""
    h = hashlib.sha1(src.encode("utf-8")).hexdigest()
    return os.path.join(THUMB_DIR, h[:2], h + ".jpg")


class Game:
    __slots__ = ("name", "rom", "image", "genre", "developer", "publisher",
                 "rating", "players", "releasedate")

    def __init__(self, name, rom, image, genre="", developer="", publisher="",
                 rating=None, players="", releasedate=None):
        self.name = name              # display name
        self.rom = rom                # absolute rom path
        self.image = image            # absolute art path ("" if none)
        self.genre = genre            # "" if unscraped (interned - heavy duplication)
        self.developer = developer
        self.publisher = publisher
        self.rating = rating          # float 0..1 or None
        self.players = players        # ES string like "1-2" ("" if none)
        self.releasedate = releasedate  # release YEAR int or None (full date not kept)


def players_max(players):
    """Max simultaneous players from an ES <players> string.

    >>> players_max("1-2")
    2
    >>> players_max("4")
    4
    >>> players_max("1")
    1
    >>> players_max("")
    1
    """
    ns = re.findall(r"\d+", players or "")
    return max((int(n) for n in ns), default=1)


_ROMAN_RE = re.compile(r"^x{0,3}(ix|iv|v?i{0,3})$")   # ii..xxxix; single letters excluded below


def series_key(name):
    """Normalized FRANCHISE key: lowercase, parenthetical/bracket groups dropped, the
    trailing subtitle (after ':' or ' - ') dropped, then trailing sequel markers stripped -
    whole-word arabic numbers, multi-char roman numerals, and digits glued to a word
    ('X3' -> 'x'). Single letters are NEVER stripped, so 'Mega Man X' and 'Mega Man X3'
    share a key (the cost: 'Final Fantasy X' keeps its 'x').

    >>> series_key("Mega Man X3")
    'mega man x'
    >>> series_key("Mega Man X (USA)")
    'mega man x'
    >>> series_key("Final Fantasy VI")
    'final fantasy'
    >>> series_key("The Legend of Zelda: A Link to the Past")
    'the legend of zelda'
    >>> series_key("Street Fighter II - Special Champion Edition [!]")
    'street fighter'
    >>> series_key("Super Mario Bros. 3")
    'super mario bros.'
    """
    s = re.sub(r"[\(\[].*?[\)\]]", " ", name.lower())
    s = re.split(r"\s*:\s+|\s+-\s+", s, maxsplit=1)[0]      # drop trailing subtitle
    words = s.split()
    while words:
        w = words[-1].strip("'!,")
        if w.isdigit():
            words.pop()
            continue
        if len(w) >= 2 and _ROMAN_RE.match(w):
            words.pop()
            continue
        m = re.match(r"^(.*[a-z])(\d+)$", w)                # glued sequel digits: x3 -> x
        if m:
            words[-1] = m.group(1)
            break                                           # keep the letter (mega man x)
        break
    return re.sub(r"\s+", " ", " ".join(words)).strip()


class System:
    __slots__ = ("name", "fullname", "path", "count", "_games", "_icon")

    def __init__(self, name, fullname, path, count):
        self.name = name          # es short name, e.g. "gba"
        self.fullname = fullname  # display name, e.g. "Nintendo Game Boy Advance"
        self.path = path          # /storage/roms/<name>
        self.count = count        # game count (cheap pre-count)
        self._games = None
        self._icon = None

    def icon(self):
        """System art, mirroring the splash/theme resolution order. Keyed (transparent-bg)
        lowerdeck logos win over the raw theme PNGs so the channel cards stay clean."""
        if self._icon is None:
            self._icon = ""
            alias = {"recent": "auto-lastplayed", "favorites": "auto-favorites"}
            import theme_tokens as _tk
            dark = _tk._luma(_tk.T["surface"]) < 0.5   # deck made the mats dark
            sub = "systems-bw" if _tk.LOGO_STYLE == "bw" else "systems"
            root = LOWERDECK_SYSTEMS.parent
            pick = root / (sub + ("-dark" if dark else ""))
            # deck-preferred variant first, then color fallbacks (moonlight/ports
            # only exist in the hand-made color set), then the raw ES theme art
            bases = tuple(dict.fromkeys(
                (pick, LOWERDECK_SYSTEMS_DARK if dark else LOWERDECK_SYSTEMS,
                 LOWERDECK_SYSTEMS, THEME_SYSTEMS)))
            for stem in (self.name, alias.get(self.name, ""), f"auto-{self.name}", "default"):
                if not stem:
                    continue
                for base in bases:
                    p = base / f"{stem}.png"
                    if p.is_file():
                        self._icon = str(p)
                        break
                if self._icon:
                    break
        return self._icon

    def games(self):
        """Lazy-parse this system's gamelist.xml -> [Game], sorted by name."""
        if self._games is None:
            self._games = _load_games(self.path)
        return self._games


def _load_games(sys_path):
    gl = os.path.join(sys_path, "gamelist.xml")
    out = []
    try:
        root = ET.parse(gl).getroot()
    except (ET.ParseError, OSError):
        return out
    for g in root.findall("game"):
        name = (g.findtext("name") or "").strip()
        rom = (g.findtext("path") or "").strip()
        img = (g.findtext("image") or "").strip()
        thumb = (g.findtext("thumbnail") or "").strip()
        if not name or not rom:
            continue
        rom_abs = os.path.normpath(os.path.join(sys_path, rom))
        # Prefer the CLEAN 2D box cover (-thumb) over ScreenScraper's busy mix (-image): the
        # grid + now-playing card are sized for portrait covers. Use the <thumbnail> field if
        # present, else swap an -image path to its -thumb sibling on disk; fall back to the mix
        # if a chosen box file is missing. (The top splash loads its own -image - unaffected.)
        art_rel = thumb or img
        img_abs = os.path.normpath(os.path.join(sys_path, art_rel)) if art_rel else ""
        if img_abs.endswith("-image.png"):
            box = img_abs[:-len("-image.png")] + "-thumb.png"
            if os.path.isfile(box):
                img_abs = box
        elif img_abs.endswith("-thumb.png") and not os.path.isfile(img_abs) and img:
            alt = os.path.normpath(os.path.join(sys_path, img))
            if os.path.isfile(alt):
                img_abs = alt
        # discovery metadata (same parse pass; missing -> cheap defaults). Strings are
        # interned: genre/developer/publisher/players repeat massively across a library.
        genre = sys.intern((g.findtext("genre") or "").strip())
        dev = sys.intern((g.findtext("developer") or "").strip())
        pub = sys.intern((g.findtext("publisher") or "").strip())
        players = sys.intern((g.findtext("players") or "").strip())
        rating = None
        rv = (g.findtext("rating") or "").strip()
        if rv:
            try:
                rating = min(1.0, max(0.0, float(rv)))
            except ValueError:
                rating = None
        rd = (g.findtext("releasedate") or "").strip()   # ES format %Y%m%dT%H%M%S
        release = int(rd[:4]) if len(rd) >= 4 and rd[:4].isdigit() else None
        out.append(Game(name, rom_abs, img_abs, genre, dev, pub, rating, players, release))
    out.sort(key=lambda x: x.name.lower())
    return out


_COUNT_CACHE = {}   # gl_path -> (mtime, count); avoids re-reading unchanged gamelists

def _game_count(gl):
    """Count <game entries, cached by gamelist mtime. Called for EVERY system on every
    load_systems() -- and dlplay pokes load_systems() on each art/placement. Reading every
    (multi-MB) gamelist.xml per poke melted the device during a full-library scrape
    (2026-07-08 overnight-drain post-mortem); now unchanged gamelists cost one stat()."""
    try:
        mt = os.path.getmtime(gl)
    except OSError:
        return 0
    cached = _COUNT_CACHE.get(gl)
    if cached is not None and cached[0] == mt:
        return cached[1]
    try:
        with open(gl, "r", errors="ignore") as f:
            n = f.read().count("<game")
    except OSError:
        return 0
    _COUNT_CACHE[gl] = (mt, n)
    return n


def load_systems(only_populated=True):
    """Parse es_systems.cfg -> [System], sorted by display name. Only systems with >=1 game
    by default (skip the 110 empty placeholders out of 132 defined)."""
    systems = []
    try:
        root = ET.parse(ES_CFG).getroot()
    except (ET.ParseError, OSError):
        return systems
    for s in root.findall("system"):
        name = (s.findtext("name") or "").strip()
        full = (s.findtext("fullname") or name).strip()
        path = (s.findtext("path") or "").strip()
        if not name or not path:
            continue
        if name in _SKIP_SYSTEMS:
            continue
        gl = os.path.join(path, "gamelist.xml")
        count = _game_count(gl) if os.path.isfile(gl) else 0
        if only_populated and count <= 0:
            continue
        systems.append(System(name, full, path, count))
    systems.sort(key=lambda x: x.fullname.lower())
    return systems


if __name__ == "__main__":
    systems = load_systems()
    total = sum(s.count for s in systems)
    print(f"{len(systems)} populated systems, {total} games total")
    for s in systems:
        gs = s.games()
        sample = gs[0].name[:34] if gs else "-"
        art = "Y" if (gs and gs[0].image and os.path.isfile(gs[0].image)) else "-"
        print(f"  {s.name:13} {len(gs):5} games  icon={'Y' if s.icon() else '-'}  art={art}  e.g. {sample}")
