# SPDX-License-Identifier: GPL-2.0-or-later
# genome_lanes.py - mood lanes for the HOME (lanes) view, fed by a server-generated
# game-genome TSV dropped at /storage/lowerdeck/genome.tsv.
#
# The genome is keyed by (system, normalized title) using the SAME norm_title logic as
# guides.py, and will eventually describe FAR more games than this device owns (it is a
# universal catalog). So the contract here is: build the genome dict ONCE on load, then
# match the device's OWNED games INTO it - never iterate the genome per game or per frame.
# File absent / unreadable / malformed => load() returns None and the caller skips the
# lanes silently. Isolated in this module so the format can evolve without touching
# catalog.py.

import random
import re

GENOME_PATH = "/storage/lowerdeck/genome.tsv"

try:
    from guides import norm_title
except Exception:                                    # keep this module import-safe anywhere
    def norm_title(s):
        s = re.sub(r"[\(\[].*?[\)\]]", " ", s.lower())
        s = re.sub(r"[^a-z0-9]+", " ", s).strip()
        s = re.sub(r"^(the|a) ", "", s)
        return re.sub(r" (the|a) ", " ", s)

# mood_primary -> lane title; unmapped moods fall back to "<MOOD> PICKS"
MOOD_TITLES = {
    "cozy": "COZY TONIGHT",
    "chill": "CHILL OUT",
    "intense": "ADRENALINE HITS",
    "spooky": "SOMETHING SPOOKY",
    "epic": "EPIC QUESTS",
    "competitive": "BRING A RIVAL",
}


def load(path=GENOME_PATH):
    """Parse the genome file -> {(system, norm_title): row}, or None if absent/empty.
    The server may drop either a TSV or a SQLite db at this path (sniffed by MAGIC
    BYTES, not extension). Column-driven and tolerant either way: system/name/
    mood_primary required, genome_id/session_fit/difficulty optional, unknown
    columns ignored, bad rows skipped. Never raises."""
    try:
        with open(path, "rb") as f:
            magic = f.read(16)
    except OSError:
        return None
    if magic.startswith(b"SQLite format 3"):
        return _load_sqlite(path)
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    if not lines:
        return None
    hdr = [h.strip().lower() for h in lines[0].split("\t")]
    col = {name: (hdr.index(name) if name in hdr else -1)
           for name in ("system", "name", "mood_primary",
                        "genome_id", "session_fit", "difficulty", "acclaim",
                        "subgenres", "series")}
    if col["system"] < 0 or col["name"] < 0 or col["mood_primary"] < 0:
        return None
    out = {}
    need = max(col["system"], col["name"], col["mood_primary"])
    for ln in lines[1:]:
        if not ln.strip():
            continue
        p = ln.split("\t")
        if len(p) <= need:
            continue
        system = p[col["system"]].strip()
        name = p[col["name"]].strip()
        mood = p[col["mood_primary"]].strip().lower()
        if not system or not name or not mood:
            continue
        row = {"system": system, "name": name, "mood": mood}
        for opt in ("genome_id", "session_fit", "difficulty", "acclaim", "subgenres",
                    "series"):
            c = col[opt]
            if 0 <= c < len(p) and p[c].strip():
                row[opt] = p[c].strip()
        out[(system, norm_title(name))] = row
    return out or None


# ----- facets (genre / mood browse off the genome) -----
_FACET_SPLIT = re.compile(r"[;,/|]")

# subgenre -> display lane title; unmapped fall back to the tag upper-cased with dashes->spaces
GENRE_TITLES = {
    "platformer": "PLATFORMERS",
    "action-adventure": "ACTION-ADVENTURE",
    "puzzle": "PUZZLERS",
    "shooter": "SHOOTERS",
    "shmup": "SHMUPS",
    "beat-em-up": "BEAT 'EM UPS",
    "run-and-gun": "RUN & GUN",
    "racing": "RACERS",
    "kart-racer": "KART RACERS",
    "jrpg": "JRPGS",
    "action-rpg": "ACTION RPGS",
    "dungeon-crawler": "DUNGEON CRAWLERS",
    "fighting": "FIGHTERS",
    "sports": "SPORTS",
    "simulation": "SIMULATIONS",
    "turn-based-strategy": "STRATEGY",
    "metroidvania": "METROIDVANIAS",
    "twin-stick": "TWIN-STICK",
    "rhythm": "RHYTHM",
    "stealth": "STEALTH",
    "tower-defense": "TOWER DEFENSE",
    "adventure": "ADVENTURES",
}


def genre_title(sg):
    return GENRE_TITLES.get(sg, sg.upper().replace("-", " "))


def row_facets(row):
    """The (kind, value) facets a genome row belongs to: its subgenres + its mood.
    kind is 'genre' or 'mood'; value is a lowercased tag. Empty when the row is None."""
    if not row:
        return []
    out = [("genre", sg.strip().lower())
           for sg in _FACET_SPLIT.split(row.get("subgenres") or "") if sg.strip()]
    m = (row.get("mood") or "").strip().lower()
    if m:
        out.append(("mood", m))
    return out


def genre_lanes(genome, owned, cap=15, max_lanes=4, seed=None, min_count=4):
    """Bucket OWNED games by genome subgenre -> up to max_lanes (title, items, facet).
    A game rides in every subgenre it carries. Biggest bucket first (subgenre tie-break),
    each bucket seeded-shuffled. `facet` is ('genre', subgenre) so the caller can wire a
    tap-the-title drill-down to a filtered grid. Mirrors mood_lanes' item shape:
    items are [(payload, row)]. Tiny buckets (<min_count) are skipped."""
    rng = random.Random(seed)
    buckets = {}
    for key, payload in owned.items():
        row = genome.get(key)
        if row is None:
            continue
        for _kind, sg in row_facets(row):
            if _kind == "genre":
                buckets.setdefault(sg, []).append((payload, row))
    lanes = []
    for sg in sorted(buckets, key=lambda s: (-len(buckets[s]), s)):
        items = buckets[sg]
        if len(items) < min_count:
            continue
        rng.shuffle(items)
        lanes.append((genre_title(sg), items[:cap], ("genre", sg), len(items)))
        if len(lanes) >= max_lanes:
            break
    return lanes


def facet_keys(genome, owned, kind, value):
    """The set of owned keys whose genome row carries the (kind, value) facet -- the filter
    membership set a drill-down grid intersects against. One cheap pass over owned."""
    want = (kind, value)
    return {key for key in owned if want in row_facets(genome.get(key))}


def _load_sqlite(path):
    """SQLite flavor: pick the first table carrying the required columns (the server
    owns naming; we discover). Read-only URI open so a live re-sync can't corrupt."""
    import sqlite3
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            tables = [r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")]
            out = {}
            for t in tables:
                cols = {r[1].lower() for r in con.execute(f'PRAGMA table_info("{t}")')}
                if not {"system", "name", "mood_primary"} <= cols:
                    continue
                opts = [c for c in ("genome_id", "session_fit", "difficulty", "acclaim",
                                    "subgenres", "series") if c in cols]
                sel = ", ".join(["system", "name", "mood_primary"] + opts)
                for r in con.execute(f'SELECT {sel} FROM "{t}"'):
                    system = (r[0] or "").strip()
                    name = (r[1] or "").strip()
                    mood = (r[2] or "").strip().lower()
                    if not system or not name or not mood:
                        continue
                    row = {"system": system, "name": name, "mood": mood}
                    for i, opt in enumerate(opts):
                        v = r[3 + i]
                        if v is not None and str(v).strip():
                            row[opt] = str(v).strip()
                    out[(system, norm_title(name))] = row
                break                            # first matching table wins
            return out or None
        finally:
            con.close()
    except Exception:
        return None


def mood_lanes(genome, owned, cap=15, max_lanes=3, seed=None):
    """Intersect OWNED games with the genome and bucket by mood_primary.
    owned: {(system, norm_title): payload} - payloads pass through untouched, so the
    caller decides what a lane item is (catalog uses (system_name, Game) pairs).
    Returns up to max_lanes (title, [(payload, genome_row)]) pairs - the row rides
    along so the caller can stamp WHY a card is here (session_fit / mood). Lane
    ORDER stays stable (biggest bucket first, mood-name tie-break) but each bucket
    is SHUFFLED by a SEEDED RNG: the caller folds (day, reshuffle_n) into `seed` so
    the hand is stable within a day yet re-deals on a manual reshuffle. seed=None ->
    time-seeded (fresh every call)."""
    rng = random.Random(seed)
    buckets = {}
    for key, payload in owned.items():
        row = genome.get(key)
        if row is not None:
            buckets.setdefault(row["mood"], []).append((payload, row))
    lanes = []
    for mood in sorted(buckets, key=lambda m: (-len(buckets[m]), m)):
        items = buckets[mood]
        rng.shuffle(items)
        items = items[:cap]
        if items:
            lanes.append((MOOD_TITLES.get(mood, mood.upper() + " PICKS"), items))
            if len(lanes) >= max_lanes:
                break
    return lanes