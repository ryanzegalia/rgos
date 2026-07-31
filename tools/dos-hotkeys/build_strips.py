#!/usr/bin/env python3
"""build_strips.py -- offline per-game hotkey strip generator for the DOS surface.

Pipeline (run on the workstation; nothing here runs on-device):

  1. Parse keyb2joypad.yml (DOSBox Pure's gamepad-mapping DB: 3,549 games,
     each with identifier_N `FILENAME,BYTESIZE` pairs + input_pad_* bindings).
  2. Match each ROM's zip listing (name+size of every file inside the
     .dosz/.zip) against the identifier index -- same evidence DBP's own
     auto-mapping hashes, done offline.
  3. PLACE the matched bindings per the 2026-07-10 grip doctrine (mockup:
     tools/lowerdeck-uimock/dos-strip-layouts.html, locked in the mockup round):
       - ESC pinned top-left; between-action (meta) keys on the top row
       - mid-action keys on the bottom row; numbered sets in numeric order
       - spacer seams between groups; capslock toggles sit apart top-right
       - big label = what muscle memory presses (key/digit for meta, action
         word for letters), sub = the other half
  4. Merge hand-written strips for mouse-heavy classics (left-hugged: the
     right thumb owns the pad, the left thumb owns the strip).
  5. Seed the POPULAR classics list by DB-name match as normalized-substring
     patterns, so games get a real strip the day they land on the device.
  6. Emit strips.json -> ship to /storage/lowerdeck/dos-hotkey-strips.json.

Row entry format (consumed by dos_surface._strip_rects):
  [label, keyname, weight, sub]  (weight/sub optional; keyname null = spacer)

Usage:
  python build_strips.py <device-listing.json> [-o strips.json]

  <device-listing.json> = {"rom-basename": [["path/inside/zip", size], ...]}
  Produce it on the device with:
    python3 -c "import zipfile,glob,json; print(json.dumps({p.rsplit('/',1)[-1]:
      [[i.filename,i.file_size] for i in zipfile.ZipFile(p).infolist()
       if not i.is_dir()] for p in glob.glob('/storage/roms/pc/*.dosz')+
       glob.glob('/storage/roms/pc/*.zip')}))"
"""
import argparse
import json
import os
import re
import sys


def _load_keys():
    """dos_input.KEYS is the single source of truth for emittable keynames,
    but dos_input imports fcntl (Linux-only) -- lift the literal via ast."""
    import ast
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "..", "..", "storage", "lowerdeck", "dos_input.py")
    with open(src, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    for node in tree.body:
        if (isinstance(node, ast.Assign) and
                any(getattr(t, "id", "") == "KEYS" for t in node.targets)):
            return ast.literal_eval(node.value)
    raise RuntimeError("KEYS dict not found in dos_input.py")


KEYS = _load_keys()

YML = os.path.join(os.path.dirname(os.path.abspath(__file__)), "keyb2joypad.yml")

# --- YAML key spec -> dos_input.KEYS name ----------------------------------
KEYMAP = {
    "ESC": "esc", "TAB": "tab", "BACKSPACE": "backspace", "ENTER": "enter",
    "SPACE": "space", "CAPSLOCK": "capslock",
    "LEFTALT": "alt", "RIGHTALT": "alt",
    "LEFTCTRL": "ctrl", "RIGHTCTRL": "ctrl",
    "LEFTSHIFT": "shift", "RIGHTSHIFT": "shift",
    "UP": "up", "DOWN": "down", "LEFT": "left", "RIGHT": "right",
    "HOME": "home", "END": "end", "PAGEUP": "pgup", "PAGEDOWN": "pgdn",
    "INSERT": "insert", "DELETE": "delete",
    "COMMA": "comma", "PERIOD": "dot", "MINUS": "minus", "EQUALS": "equal",
    "SLASH": "slash", "BACKSLASH": "backslash", "SEMICOLON": "semicolon",
    "QUOTE": "apostrophe", "BACKQUOTE": "grave", "GRAVE": "grave",
    "LEFTBRACKET": "lbracket", "RIGHTBRACKET": "rbracket",
}
KEYMAP.update({"F%d" % i: "f%d" % i for i in range(1, 13)})

# Movement the physical dpad/stick already covers -- never worth a strip slot.
_MOVEMENT = {"up", "down", "left", "right"}

# dos_surface._press LATCHES ctrl/shift/alt instead of tapping them, so a
# strip key bound to a bare modifier (DOOM Fire=CTRL, Run=SHIFT) would just
# arm a latch and confuse everyone. The physical pad covers those actions.
_BARE_MODIFIERS = {"ctrl", "shift", "alt"}

# Between-action keys: menus, confirms, advisors -- top row material.
_META = {"enter", "tab", "space", "backspace", "home", "end", "pgup",
         "pgdn", "insert", "delete"} | {"f%d" % i for i in range(1, 13)}

# Binding-source priority: menu-ish first, then DBP's key WHEEL entries
# (keys NOT on the physical pad -- the juiciest touch targets), then
# face/shoulder actions.
_PAD_ORDER = ("select", "start", "b", "a", "x", "y", "l", "r", "l2", "r2",
              "l3", "r3")

LABEL_MAX = 10


def norm(s):
    """Shared rom/pattern normalizer -- MUST stay in lockstep with
    dos_surface._norm on the device. '&' expands to 'and' so 'Command &
    Conquer' and 'Command and Conquer' collide."""
    return re.sub(r"[^a-z0-9]+", " ", s.lower().replace("&", " and ")).strip()


def map_key(spec):
    """YAML key spec -> dos_input keyname, or None if unemittable (combos,
    numpad, PAUSE...)."""
    if "+" in spec:
        return None
    s = spec.strip()
    if len(s) == 1 and (s.isalpha() or s.isdigit()):
        return s.lower()
    return KEYMAP.get(s.upper())


_LABEL_FIX = {"Quit to Title": "Quit", "In-Game Menu": "Menu",
              "Enter Key": "Enter"}


def shorten(label, cap=LABEL_MAX):
    """Fit a label into `cap` chars at word boundaries -- never mid-word
    ('Fists Chainsaw' -> 'Fists', not 'Fists Chai')."""
    label = _LABEL_FIX.get(label, label)
    if len(label) <= cap:
        return label
    out = ""
    for w in label.split():
        cand = (out + " " + w).strip()
        if len(cand) > cap:
            break
        out = cand
    return out or label[:cap]


def parse_yml(path):
    """The file is pseudo-YAML ('-' block delimiters, flat key: value pairs) --
    parse by hand. Returns entries: {name, identifiers:[(NAME_UPPER, size)],
    pad:[(slot, rawkey, label)], wheel:[(rawkey, label)]}."""
    entries, cur = [], None
    with open(path, encoding="utf-8", errors="replace") as f:
        for ln in f:
            s = ln.rstrip("\n")
            if s.strip() == "-":
                cur = {"name": "", "identifiers": [], "pad": [], "wheel": []}
                entries.append(cur)
                continue
            if cur is None or ":" not in s:
                continue
            key, _, val = s.strip().partition(":")
            val = val.strip()
            if key == "name":
                cur["name"] = val.strip('"')
            elif key.startswith("identifier_"):
                fname, _, size = val.rpartition(",")
                if fname and size.isdigit():
                    cur["identifiers"].append((fname.upper(), int(size)))
            elif key.startswith("input_pad_") or key.startswith("input_wheel_"):
                if val == "wheel" or not val:
                    continue  # pad button that OPENS the wheel, not a key
                raw, _, label = val.partition(" ")
                label = label.strip() or raw
                if key.startswith("input_pad_"):
                    cur["pad"].append((key[len("input_pad_"):], raw, label))
                else:
                    cur["wheel"].append((raw, label))
    return entries


def collect(entry):
    """DB bindings -> ordered, deduped (keyname, label) picks."""
    picks, seen = [], set()

    def add(raw, label):
        key = map_key(raw)
        if (key is None or key in seen or key in _MOVEMENT
                or key in _BARE_MODIFIERS):
            return
        seen.add(key)
        picks.append((key, label))

    pad = {slot: (raw, label) for slot, raw, label in entry["pad"]
           if not slot.startswith(("lstick", "rstick"))}
    for slot in _PAD_ORDER:
        if slot in pad:
            add(*pad[slot])
    for raw, label in entry["wheel"]:
        add(raw, label)
    return picks


def place(picks):
    """Grip-doctrine placement -> row list, or None if too thin.

    Top row: ESC pinned left + meta keys (big=ACTION, sub=key), spacer seam,
    capslock toggle (if any) apart on the right. Bottom row: digits in
    numeric order (big=digit, sub=action) then letter actions (big=ACTION,
    sub=key), stretched full width -- mid-action keys stay big."""
    esc_sub, toggle = "menu", None
    digits, meta, letters = [], [], []
    for key, label in picks:
        if key == "esc":
            esc_sub = shorten(label).lower()
        elif key == "capslock":
            toggle = shorten(label).upper()
        elif key.isdigit():
            digits.append((key, label))
        elif key in _META:
            meta.append((key, label))
        else:
            letters.append((key, label))

    top = [["ESC", "esc", 1, esc_sub]]
    for key, label in meta[:4]:
        top.append([shorten(label).upper(), key, 1, key])

    bottom = []
    for key, label in sorted(digits, key=lambda d: (d[0] == "0", int(d[0])))[:7]:
        bottom.append([key, key, 1, shorten(label).lower()])
    for key, label in letters[:7 - len(bottom)]:
        bottom.append([shorten(label).upper(), key, 1, key])

    if len(top) + len(bottom) < 3:   # ESC alone isn't a strip
        return None

    # spacer seam: size the top row against the bottom row's grid so meta
    # keys don't balloon; toggle sits apart at the right end.
    span = max(len(bottom), 5)
    used = len(top) + (1.5 if toggle else 0)
    if span > used:
        top.append(["", None, round(span - used, 2)])
    if toggle:
        top.append([toggle, "capslock", 1.5, "caps toggle"])

    return [top, bottom] if bottom else [top]


def match(entries, index, listing):
    """listing = [[path, size], ...] for one ROM. Score every DB entry: 1.0
    per exact (basename, size) identifier hit, 0.35 per name-only hit on a
    distinctive name. Returns (entry, score) or (None, 0)."""
    files = {(p.rsplit("/", 1)[-1].upper(), sz) for p, sz in listing}
    names = {n for n, _ in files}
    scores = {}
    for (fname, size), idxs in index.items():
        if (fname, size) in files:
            for i in idxs:
                scores[i] = scores.get(i, 0) + 1.0
        elif fname in names and len(fname) >= 8 and fname not in _COMMON:
            for i in idxs:
                scores[i] = scores.get(i, 0) + 0.35
    if not scores:
        return None, 0
    best = max(scores, key=lambda i: scores[i])
    return entries[best], scores[best]


_COMMON = {"SETUP.EXE", "INSTALL.EXE", "README.TXT", "FILE_ID.DIZ",
           "ORDER.FRM", "DEFAULT.CFG", "CONFIG.EXE", "SETSOUND.EXE"}

# --- hand-written strips: mouse-heavy classics, laid out per the approved
# mockup -- LEFT-hugged (right thumb owns the pad; the left thumb runs the
# click buttons and these keys in one vertical lane). Substring patterns
# against the NORMALIZED rom basename; longest pattern wins on device.
# rows=None inherits the previous entry's rows (aliases).
HAND = [
    ("x-com", "X-COM", [
        [["ESC", "esc", 1, "menu"], ["OK", "enter", 1, "enter"],
         ["", None, 3]],
        [["YES", "y", 1, "y"], ["NO", "n", 1, "n"], ["MAP", "m", 1, "m"],
         ["", None, 2]]]),
    ("xcom", "X-COM", None),
    ("ufo", "X-COM", None),
    ("terror from the deep", "X-COM TFTD", None),
    ("dune ii", "Dune II", [
        [["ESC", "esc", 1, "menu"], ["MENTAT", "f1", 1, "f1"],
         ["OPTIONS", "f2", 1, "f2"], ["", None, 2.5]],
        [["ATTACK", "a", 1, "a"], ["MOVE", "m", 1, "m"],
         ["RETREAT", "r", 1, "r"], ["GUARD", "g", 1, "g"],
         ["HARVEST", "h", 1, "h"], ["", None, 1]]]),
    ("dune 2", "Dune II", None),
    ("dune2", "Dune II", None),
    ("warcraft ii", "Warcraft II", [
        [["ESC", "esc", 1, "menu"], ["OK", "enter", 1, "enter"],
         ["HELP", "f1", 1, "f1"], ["", None, 3]],
        [["ATTACK", "a", 1, "a"], ["MOVE", "m", 1, "m"],
         ["STOP", "s", 1, "s"], ["PATROL", "p", 1, "p"],
         ["HARVEST", "h", 1, "h"], ["REPAIR", "r", 1, "r"],
         ["", None, 0.75]]]),
    ("warcraft 2", "Warcraft II", None),
    ("warcraft", "Warcraft", [
        [["ESC", "esc", 1, "menu"], ["OK", "enter", 1, "enter"],
         ["HELP", "f1", 1, "f1"], ["", None, 3]],
        [["ATTACK", "a", 1, "a"], ["MOVE", "m", 1, "m"],
         ["STOP", "s", 1, "s"], ["HARVEST", "h", 1, "h"],
         ["REPAIR", "r", 1, "r"], ["BUILD", "b", 1, "b"],
         ["", None, 0.75]]]),
    ("civilization", "Civilization", [
        [["ESC", "esc", 1, "menu"], ["CITY", "f1", 1, "f1"],
         ["MILITARY", "f2", 1, "f2"], ["SCIENCE", "f6", 1, "f6"],
         ["", None, 0.5], ["SKIP", "space", 1, "space"]],
        [["BUILD", "b", 1, "b"], ["FORTIFY", "f", 1, "f"],
         ["SENTRY", "s", 1, "s"], ["GOTO", "g", 1, "g"],
         ["", None, 0.5], ["END TURN", "enter", 2, "enter"]]]),
    ("master of orion", "Master of Orion", [
        [["ESC", "esc", 1, "menu"], ["OK", "enter", 1, "enter"],
         ["", None, 3]],
        [["YES", "y", 1, "y"], ["NO", "n", 1, "n"], ["", None, 3]]]),
    ("orion", "Master of Orion", None),
    ("simcity 2000", "SimCity 2000", [
        [["ESC", "esc", 1, "menu"], ["OK", "enter", 1, "enter"],
         ["PAUSE", "space", 1, "space"], ["", None, 2.5]],
        [["ZOOM-", "minus", 1, "minus"], ["ZOOM+", "equal", 1, "equal"],
         ["", None, 3]]]),
    ("sc2k", "SimCity 2000", None),
    # big titles keyb2joypad simply lacks -- hand-written from knowledge.
    ("doom ii", "DOOM II", [
        [["ESC", "esc", 1, "menu"], ["MAP", "tab", 1, "tab"],
         ["START", "enter", 1, "enter"], ["", None, 4]],
        [["1", "1", 1, "fists"], ["2", "2", 1, "pistol"],
         ["3", "3", 1, "shotgun"], ["4", "4", 1, "chaingun"],
         ["5", "5", 1, "rocket"], ["6", "6", 1, "plasma"],
         ["7", "7", 1, "bfg"]]]),
    ("doom 2", "DOOM II", None),
    ("final doom", "Final DOOM", None),
    ("doom", "DOOM", None),         # catch-all for any DOOM-family rom
    ("command and conquer", "Command & Conquer", [
        [["ESC", "esc", 1, "menu"], ["OK", "enter", 1, "enter"],
         ["", None, 3.5]],
        [["STOP", "s", 1, "s"], ["GUARD", "g", 1, "g"],
         ["1", "1", 1, "team"], ["2", "2", 1, "team"],
         ["3", "3", 1, "team"], ["", None, 1.5]]]),
    ("red alert", "Red Alert", None),
    ("syndicate", "Syndicate", [
        [["ESC", "esc", 1, "menu"], ["PAUSE", "space", 1, "space"],
         ["", None, 3.5]],
        [["1", "1", 1, "agent"], ["2", "2", 1, "agent"],
         ["3", "3", 1, "agent"], ["4", "4", 1, "agent"],
         ["ALL", "0", 1, "0"], ["", None, 1.5]]]),
]

# --- the popular-classics seed list. Matched against DB names (normalized
# exact, then containment); a match becomes a normalized-substring pattern
# so the strip is ready the day the ROM lands. Edit freely.
POPULAR = [
    # shooters
    "Doom", "Doom II", "Final Doom", "Heretic", "Hexen", "Quake",
    "Wolfenstein 3D", "Spear of Destiny", "Duke Nukem 3D", "Blood",
    "Shadow Warrior", "Rise of the Triad", "Descent", "Descent II",
    "System Shock", "Dark Forces", "Strife", "Redneck Rampage",
    "Magic Carpet", "Terra Nova", "Corridor 7", "Future Shock",
    # strategy / god / management
    "Command & Conquer", "Red Alert", "Warlords II", "Lords of the Realm II",
    "The Settlers", "The Settlers II", "Caesar", "Caesar II", "Colonization",
    "Railroad Tycoon", "Transport Tycoon", "Pirates! Gold", "Covert Action",
    "Panzer General", "Allied General", "Fantasy General", "Steel Panthers",
    "Battle Isle 2", "SimCity", "SimEarth", "SimAnt", "SimFarm",
    "Theme Park", "Theme Hospital", "Dungeon Keeper", "Populous",
    "Populous II", "Powermonger", "Mega lo Mania", "Cannon Fodder",
    "Cannon Fodder 2", "Lemmings", "Lemmings 2", "Worms", "Scorched Earth",
    "The Incredible Machine", "Ascendancy", "Outpost", "Star Control",
    "Star Control II", "Master of Magic", "Heroes of Might and Magic",
    "Heroes of Might and Magic II", "X-COM Apocalypse", "Jagged Alliance",
    "Deadly Games", "Dune",
    # rpg
    "Ultima IV", "Ultima V", "Ultima VI", "Ultima VII", "Ultima VIII",
    "Ultima Underworld", "Ultima Underworld II", "Wizardry VI",
    "Wizardry VII", "Might and Magic III", "World of Xeen", "Arena",
    "Daggerfall", "Betrayal at Krondor", "Lands of Lore",
    "Eye of the Beholder", "Eye of the Beholder II", "Eye of the Beholder III",
    "Dungeon Master", "Stonekeep", "Anvil of Dawn", "Albion", "Ravenloft",
    "Dark Sun", "Menzoberranzan", "Pool of Radiance",
    "Curse of the Azure Bonds", "Blade of Destiny", "Star Trail", "Ishar",
    # adventure
    "Secret of Monkey Island", "Monkey Island 2", "Fate of Atlantis",
    "Last Crusade", "Day of the Tentacle", "Maniac Mansion",
    "Sam & Max", "Full Throttle", "The Dig", "Loom", "Zak McKracken",
    "King's Quest", "King's Quest II", "King's Quest III", "King's Quest IV",
    "King's Quest V", "King's Quest VI", "Space Quest", "Space Quest II",
    "Space Quest III", "Space Quest IV", "Space Quest V", "Police Quest",
    "Police Quest II", "Police Quest III", "Quest for Glory",
    "Quest for Glory II", "Quest for Glory III", "Quest for Glory IV",
    "Leisure Suit Larry", "Leisure Suit Larry 2", "Leisure Suit Larry 3",
    "Leisure Suit Larry 5", "Leisure Suit Larry 6", "Gabriel Knight",
    "Beneath a Steel Sky", "Simon the Sorcerer", "Simon the Sorcerer II",
    "Legend of Kyrandia", "Hand of Fate", "Malcolm's Revenge", "Gobliiins",
    "Discworld", "Flight of the Amazon Queen", "The 7th Guest",
    "Under a Killing Moon", "Return to Zork", "Alone in the Dark",
    "Alone in the Dark 2", "Alone in the Dark 3", "Ecstatica",
    "Little Big Adventure", "Fade to Black", "Bioforge", "Cyberia",
    "I Have No Mouth", "Normality", "Toonstruck",
    # platform / action / arcade
    "Commander Keen 1", "Commander Keen 4", "Commander Keen 5",
    "Commander Keen 6", "Duke Nukem", "Duke Nukem II",
    "Cosmo's Cosmic Adventure", "Bio Menace", "Crystal Caves",
    "Secret Agent", "Jill of the Jungle", "Jazz Jackrabbit",
    "Earthworm Jim", "Prince of Persia", "Prince of Persia 2",
    "Another World", "Flashback", "Blackthorne", "Abuse", "Raptor",
    "Tyrian", "One Must Fall", "Mortal Kombat", "Mortal Kombat II",
    "Mortal Kombat 3", "Epic Pinball", "Pinball Fantasies",
    "Pinball Dreams", "Titus the Fox", "Prehistorik 2", "The Lion King",
    "Aladdin", "Gods", "Xargon", "Hocus Pocus", "Skyroads", "Supaplex",
    "Jetpack", "Dangerous Dave", "Wacky Wheels", "Death Rally", "Stunts",
    "The Need for Speed", "Screamer", "NASCAR Racing", "IndyCar Racing",
    "Formula One Grand Prix", "Grand Prix 2", "Carmageddon",
    "Micro Machines", "Micro Machines 2", "Grand Theft Auto", "Tomb Raider",
    "Crusader No Remorse", "Crusader No Regret", "MechWarrior",
    "MechWarrior 2", "Earthsiege",
    # sims / flight / space
    "Wing Commander", "Wing Commander II", "Wing Commander III",
    "Wing Commander IV", "Privateer", "X-Wing", "TIE Fighter",
    "Frontier Elite II", "Elite Plus", "F-15 Strike Eagle III",
    "F-19 Stealth Fighter", "Falcon 3.0", "Comanche", "Gunship 2000",
    "Red Baron", "Aces of the Pacific", "Strike Commander",
    "Silent Service II", "688 Attack Sub", "LHX Attack Chopper",
    "A-10 Tank Killer", "Stunt Island",
    # sports / misc
    "FIFA International Soccer", "Sensible World of Soccer", "NHL 96",
    "NBA Live 96", "PGA Tour Golf", "Links 386", "Front Page Sports",
    "Oregon Trail", "Carmen Sandiego", "Tetris Classic", "California Games",
]


def hand_patterns():
    out, last = [], None
    for pat, name, rows in HAND:
        if rows is not None:
            last = rows
        out.append({"match": norm(pat), "name": name, "rows": last})
    return out


def seed_popular(entries, hand_pats):
    """POPULAR names -> DB entries -> placed strips as normalized-substring
    patterns. Hand-covered titles are skipped (hand curation wins)."""
    by_norm = {}
    for i, e in enumerate(entries):
        n = norm(e["name"])
        if n:
            by_norm.setdefault(n, i)
    hand_marks = [p["match"] for p in hand_pats]
    seeds, unmatched, thin = [], [], []
    for q in POPULAR:
        nq = norm(q)
        if len(nq) < 4:
            unmatched.append(q + " (too short)")
            continue
        if any(h in nq or nq in h for h in hand_marks):
            continue  # hand strip covers it
        idx = by_norm.get(nq)
        if idx is None:
            # containment either way; reverse (db-name inside the query)
            # needs >=2 words or single generic names ('Heroes', 'Fighter',
            # 'Attack') hijack big titles the DB doesn't actually have.
            cands = [(len(n), i) for n, i in by_norm.items()
                     if nq in n or (n in nq and len(n) >= 6 and " " in n)]
            if cands:
                idx = min(cands)[1]   # shortest containing name = base game
        if idx is None:
            unmatched.append(q)
            continue
        rows = place(collect(entries[idx]))
        if rows is None:
            thin.append("%s -> %r" % (q, entries[idx]["name"]))
            continue
        seeds.append({"match": nq, "name": entries[idx]["name"], "rows": rows})
    return seeds, unmatched, thin


def validate(rows):
    for row in rows:
        for k in row:
            assert len(k) >= 2, "short entry %r" % (k,)
            assert not k[1] or k[1] in KEYS, "bad keyname %r" % (k,)
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("listing", help="device zip-listing JSON")
    ap.add_argument("-o", "--out", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "strips.json"))
    args = ap.parse_args()

    entries = parse_yml(YML)
    index = {}
    for i, e in enumerate(entries):
        for ident in e["identifiers"]:
            index.setdefault(ident, []).append(i)
    print("DB: %d games, %d identifiers" % (len(entries), len(index)))

    with open(args.listing) as f:
        listing = json.load(f)

    exact = {}
    for rom, files in sorted(listing.items()):
        if not isinstance(files, list):
            print("  SKIP %s: %s" % (rom, files))
            continue
        entry, score = match(entries, index, files)
        if entry is None or score < 0.7:
            print("  no match: %s (score %.2f)" % (rom, score))
            continue
        rows = place(collect(entry))
        if rows is None:
            print("  matched %s -> %r but too thin" % (rom, entry["name"]))
            continue
        exact[rom] = {"name": entry["name"], "rows": validate(rows)}
        print("  %s -> %r (%.2f): %s" % (
            rom, entry["name"], score,
            " | ".join(",".join(k[0] for k in row if k[1]) for row in rows)))

    hand = hand_patterns()
    for p in hand:
        validate(p["rows"])
    seeds, unmatched, thin = seed_popular(entries, hand)
    for p in seeds:
        validate(p["rows"])
    # longest pattern first so 'doom ii' beats 'doom' on device
    patterns = sorted(hand + seeds, key=lambda p: -len(p["match"]))

    out = {"exact": exact, "patterns": patterns}
    with open(args.out, "w") as f:
        json.dump(out, f, indent=1)
    print("wrote %s: %d exact, %d hand + %d seeded patterns" % (
        args.out, len(exact), len(hand), len(seeds)))
    if thin:
        print("thin (matched, no usable strip): %d" % len(thin))
        for t in thin:
            print("   ", t)
    if unmatched:
        print("unmatched (%d): %s" % (len(unmatched), ", ".join(unmatched)))


if __name__ == "__main__":
    main()
