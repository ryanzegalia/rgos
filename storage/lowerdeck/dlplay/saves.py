# SPDX-License-Identifier: GPL-2.0-or-later
# dlplay/saves.py - saves organized the way a person thinks: by GAME, not by file.
#
# Discovery walks the mesh-canonical layouts only (the flat /storage/roms/nds/*.dsv
# copies are the sync bridge's territory; we read the canonical copy under savestates/
# so we never race it):
#
#   RetroArch   savestates/<system>/<stem>.srm|.state*[.auto]      (+ .png state thumbs)
#   DraStic     savestates/nds/advanced_drastic/saves/*.dsv
#               savestates/nds/advanced_drastic/savestates/*.ds*
#   PPSSPP      savestates/psp/PSP/SAVEDATA/<GAMEID>/              (dir per save)
#
# Grouping joins file stems to gamelist titles (library.py's parse), so the UI shows
# "Pokemon HeartGold -- battery save + 3 states", with art, instead of POKEMON_HG.dsv.

import os
import re

_STATE_RE = re.compile(r"\.state(\d*|\.auto)$|\.ds\d$|\.dss$", re.I)  # RA + DraStic states

KIND_LABEL = {"battery": "In-game save", "state": "Save state", "auto": "Auto save state"}


def _kind(fname):
    low = fname.lower()
    if low.endswith(".state.auto"):
        return "auto"
    if _STATE_RE.search(low):
        return "state"
    return "battery"


def _entry(root, path):
    st = os.stat(path)
    return {"rel": os.path.relpath(path, root).replace(os.sep, "/"),
            "name": os.path.basename(path),
            "kind": _kind(path), "size": st.st_size, "mtime": int(st.st_mtime)}


def _stem(fname):
    """Strip save/state suffixes down to the ROM stem the file belongs to."""
    base = os.path.basename(fname)
    base = _STATE_RE.sub("", base)
    return os.path.splitext(base)[0]


def collect(saves_root, systems):
    """-> [{system, fullname, games:[{title, art, files:[...]}], other:[...]}] using the
    loaded library systems for title/art joins. Systems with no save files are omitted."""
    by_name = {s.name: s for s in systems}
    out = []
    if not os.path.isdir(saves_root):
        return out
    for sysname in sorted(os.listdir(saves_root)):
        sys_dir = os.path.join(saves_root, sysname)
        if not os.path.isdir(sys_dir) or sysname.startswith((".", "_")):
            continue  # dotdirs + maintenance dirs (_orphan-quarantine-*) aren't systems
        files = []
        # flat retroarch layout
        for f in sorted(os.listdir(sys_dir)):
            p = os.path.join(sys_dir, f)
            if not os.path.isfile(p) or f.startswith(".") or f.lower().endswith((".png", ".jpg")):
                continue
            files.append(_entry(saves_root, p))
        # drastic canonical subtree
        for sub in ("advanced_drastic/saves", "advanced_drastic/savestates"):
            d = os.path.join(sys_dir, sub)
            if os.path.isdir(d):
                for f in sorted(os.listdir(d)):
                    p = os.path.join(d, f)
                    if os.path.isfile(p) and not f.startswith("."):
                        files.append(_entry(saves_root, p))
        # PSP SAVEDATA dirs (one save = one directory; expose as a unit)
        savedata = os.path.join(sys_dir, "PSP", "SAVEDATA")
        psp_dirs = []
        if os.path.isdir(savedata):
            for d in sorted(os.listdir(savedata)):
                p = os.path.join(savedata, d)
                if os.path.isdir(p):
                    size = sum(os.path.getsize(os.path.join(dp, f))
                               for dp, _, fs in os.walk(p) for f in fs)
                    psp_dirs.append({"rel": os.path.relpath(p, saves_root).replace(os.sep, "/"),
                                     "name": d, "kind": "savedata", "size": size,
                                     "mtime": int(os.path.getmtime(p)), "dir": True})
        if not files and not psp_dirs:
            continue

        # join to gamelist titles
        lib = by_name.get(sysname)
        stem_to_game = {}
        if lib:
            for g in lib.games():
                stem_to_game[os.path.splitext(os.path.basename(g.rom))[0]] = g
        games, other = {}, list(psp_dirs)
        for e in files:
            g = stem_to_game.get(_stem(e["name"]))
            if g:
                slot = games.setdefault(g.name, {"title": g.name, "art": g.image, "files": []})
                slot["files"].append(e)
            else:
                other.append(e)
        out.append({"system": sysname,
                    "fullname": lib.fullname if lib else sysname,
                    "games": sorted(games.values(), key=lambda x: x["title"].lower()),
                    "other": other})
    return out


def restore_target(saves_root, systems, filename):
    """Where does an UPLOADED save file belong? Match its stem against every system's
    gamelist stems. -> (dest_path, matched_game_title) or (None, reason)."""
    stem = _stem(filename)
    low = filename.lower()
    for s in systems:
        for g in s.games():
            if os.path.splitext(os.path.basename(g.rom))[0] == stem:
                if low.endswith(".dsv"):  # DraStic battery save -> canonical mesh dir
                    dest = os.path.join(saves_root, "nds", "advanced_drastic", "saves", filename)
                else:
                    dest = os.path.join(saves_root, s.name, filename)
                return dest, g.name
    return None, ("No game on this device matches '%s' -- the save's filename must match "
                  "the ROM's filename exactly" % stem)