# SPDX-License-Identifier: GPL-2.0-or-later
# dlplay/ident.py - the "drop anything" identification cascade.
#
# Given a staged upload (any file a person might drag onto the page), decide WHAT it is
# and WHERE it belongs, without asking unless genuinely ambiguous:
#
#   1. extension  -> es_systems.cfg is the authoritative ext->system map (ES's own <extension>
#                    lists, parsed at startup -- no hardcoded table to drift out of date)
#   2. zip peek   -> zipfile lists members without extracting; the ROM inside decides, junk
#                    (nfo/txt/jpg) is ignored
#   3. header sniff -> magic bytes break ties for .bin/.iso/no-ext (GBA/NDS/SEGA/NES/N64/PSP)
#   4. still ambiguous -> return the ranked candidates; the UI shows a picker (never guess wrong
#                    silently)
#
# Also classifies non-ROM drops people WILL make: save files (.srm/.dsv/.sav/.state*) route to
# the save-restore flow, BIOS files (exact filename match against MANIFEST) route to the BIOS
# flow with hash validation, and everything else is rejected with a human reason.

import os
import re
import struct
import zipfile

# Systems whose emulators want a BARE file (no zip): standalone emus + disc systems.
# Everything else keeps the zip as-is (RetroArch cores read zips natively).
EXTRACT_SYSTEMS = {"nds", "n3ds", "3ds", "psp", "psx", "dreamcast", "segacd", "saturn", "pcenginecd"}

# Junk that rides inside release zips -- never "the ROM".
_JUNK_EXT = {".txt", ".nfo", ".diz", ".jpg", ".jpeg", ".png", ".gif", ".url", ".htm", ".html",
             ".doc", ".pdf", ".sfv", ".md5", ".dat", ".xml", ".ini"}

# Save-shaped files route to the restore flow, not the ROM flow.
_SAVE_EXT_RE = re.compile(r"\.(srm|sav|dsv|mcr|mc|ppst|rtc)$|\.state\d*(\.auto)?$", re.I)

# BIOS manifest: exact filename -> (md5, human system label). Facts only -- we never ship or
# fetch the bytes. Hashes verified against the standard No-Intro BIOS references.
BIOS_MANIFEST = {
    "gba_bios.bin": ("a860e8c0b6d573d191e4ec7db1b1e4f6", "Game Boy Advance"),
    "gb_bios.bin":  ("32fbbd84168d3482956eb3c5051637f5", "Game Boy"),
    "gbc_bios.bin": ("dbfce9db9deaa2567f6a84fde55f9680", "Game Boy Color"),
    "sgb_bios.bin": ("d574d4f9c12f305074798f54c091a8b4", "Super Game Boy"),
    "scph5500.bin": ("8dd7d5296a650fac7319bce665a6a53c", "PlayStation (JP)"),
    "scph5501.bin": ("490f666e1afb15b7362b406ed1cea246", "PlayStation (US)"),
    "scph5502.bin": ("32736f17079d0b2b7024407c39bd3050", "PlayStation (EU)"),
    # Nintendo DS (DraStic). ONE universal ARM7/ARM9 pair worldwide -- mask ROM, region-free
    # (only the Chinese iQue unit differs). Without these DraStic silently falls back to its
    # clean-room "free BIOS" (author's words: "rushed out the door") -- documented bugs:
    # Chrono Trigger audio pitch (DraStic changelog 2.4.0.0a), a class of encrypted games
    # that won't boot, ~1-in-10 misc failure reports. Real BIOS has no known downside.
    "nds_bios_arm7.bin": ("df692a80a5b1bc90728bc3dfc76cd948", "Nintendo DS ARM7 BIOS"),
    "nds_bios_arm9.bin": ("a392174eb3e572fed6447e956bde4b25", "Nintendo DS ARM9 BIOS"),
}

# Common alternate filenames dumps arrive under (melonDS/RetroArch convention) -> the
# canonical name DraStic expects. Folded before manifest lookup, and place_bios stores
# under the CANONICAL name, so a dropped bios7.bin lands as nds_bios_arm7.bin.
BIOS_ALIASES = {
    "bios7.bin": "nds_bios_arm7.bin",
    "bios9.bin": "nds_bios_arm9.bin",
}

# Size-validated BIOS-page entries: files with NO canonical md5, checked by exact size.
# filename -> (exact_size, label). EMPTY on purpose: nds_firmware.bin was offered here for
# ~30 min on 2026-07-11 and REVOKED -- real DS firmware dumps carry the donor console's
# touchscreen calibration, and DraStic applies it, so every stylus tap lands offset
# (verified live: Brain Age touch dead with firmware, perfect without). DraStic's built-in
# firmware defaults are the correct choice; only the two BIOS files above matter for audio.
BIOS_SIZED = {}


def bios_lookup(name):
    """Fold aliases; return the canonical BIOS filename if this is a BIOS drop, else None."""
    n = BIOS_ALIASES.get(name.lower(), name.lower())
    return n if (n in BIOS_MANIFEST or n in BIOS_SIZED) else None

# Extensions so generic that extension alone must NOT decide (sniff first, then picker).
_AMBIGUOUS_EXT = {".bin", ".iso", ".chd", ".img", ".zip", ".7z", ".cue"}

# PORT_MANIFEST: the "bring your own file" ports and the recipe for each.
# Twin of BIOS_MANIFEST -- facts only, we never ship the copyrighted bytes. For each port we
# know: which file(s) it needs, how to recognize them, WHERE they go, and any post-place step
# the port's own build needs. server.place_port() executes the recipe; the "Ports" tab and the
# auto-router (a dropped ROM whose md5 matches a waiting port) both read this.
#
# need fields:
#   slot/label  -- id + human name of the required file
#   system      -- what a bare copy sniffs as (gates the md5 auto-router so we only hash
#                  files that COULD be this asset -- e.g. only n64-sniffed drops hit SoH)
#   dest_dir/dest_name -- placed at <roms>/<portdir>/<dest_dir>/<dest_name>
#   clear_exts  -- other roms in dest_dir wiped (backed up) first, so the port's build sees
#                  exactly one source rom (SoH's otrgen renames baseroms/*.*64 -> rom1.z64;
#                  a stray rom1.z64 would make it mv-onto-itself and fail)
#   ready_file  -- exists under portdir => the port is built and playable
#   post        -- named post-processor in server.POST_PROCESSORS
#   md5         -- known-good dumps -> label (verified badge + auto-router; unknown dumps are
#                  still placed on an explicit drop, the port validates at build time)
PORT_MANIFEST = {
    "soh": {
        "title": "Ship of Harkinian",
        "portdir": "ports/soh",
        "launch": "ports/Ship of Harkinian.sh",
        "needs": [{
            "slot": "oot",
            "label": "Ocarina of Time ROM",
            "system": "n64",
            "dest_dir": "baseroms",
            "dest_name": "oot.z64",
            "clear_exts": (".z64", ".n64", ".v64"),
            "ready_file": "oot.o2r",
            "post": "soh_otr",
            "hint": "Drop your Ocarina of Time ROM (.z64). One-time ~2 min build on first launch.",
            "md5": {
                "57a9719ad547c516342e1a15d5c28c3d": "Ocarina of Time (USA, known-good)",
            },
        }],
    },
    # --- no-build, single-file N64 ports: the engine reads/relocates the dropped ROM at launch,
    # so there is no headless build. `ready_file` is what the port writes on first launch, so a
    # fresh drop shows "launch once to finish" and flips to "ready" after the first run. Both
    # verified live on RG DS 2026-07-09 (top-screen placement + gameplay). ---
    "perfectdark": {
        "title": "Perfect Dark",
        "portdir": "ports/perfectdark",
        "needs": [{
            "slot": "rom",
            "label": "Perfect Dark N64 ROM",
            "system": "n64",
            "dest_dir": "",                       # port root: the launcher find-md5-moves it itself
            "dest_name": "perfect-dark.z64",
            "clear_exts": (".z64", ".n64", ".v64"),
            "ready_file": "conf/data/pd.ntsc-final.z64",   # launcher relocates the matched ROM here
            "post": None,
            "hint": "Drop your Perfect Dark N64 ROM -- must be USA Rev 1 / NTSC-final (.z64). "
                    "Launch once to finish setup.",
            "md5": {"e03b088b6ac9e0080440efed07c1e40f": "Perfect Dark (USA) (Rev 1) NTSC-final"},
        }],
    },
    "spaghettikart": {
        "title": "SpaghettiKart (Mario Kart 64)",
        "portdir": "ports/spaghettikart",
        "needs": [{
            "slot": "rom",
            "label": "Mario Kart 64 ROM",
            "system": "n64",
            "dest_dir": "",                       # port root: launcher globs *.z64, builds .o2r
            "dest_name": "mario-kart-64.z64",
            "clear_exts": (".z64", ".n64", ".v64"),
            "ready_file": "spaghetti.o2r",        # torch o2r build product (made on first launch)
            "post": None,
            "hint": "Drop your Mario Kart 64 ROM (USA, .z64). Launch once to build; then it just works.",
            "md5": {"3a67d9986f54eb282924fca4cd5f6dff": "Mario Kart 64 (USA)"},
        }],
    },
    # --- disc-image port: the launcher scans its folder for any GC disc extension, so keep the
    # dropped file's own name (dest_keep_ext) and gate presence on the extension glob. No build. ---
    "dusklight": {
        "title": "The Legend of Zelda: Twilight Princess (Dusklight)",
        "portdir": "ports/zelda-dusklight",
        "needs": [{
            "slot": "disc",
            "label": "Twilight Princess GameCube disc (USA)",
            "system": None,                       # GC disc: explicit Ports-tab drop, no auto-route
            "dest_dir": "",
            "dest_name": "twilight-princess.rvz",  # fallback only; dest_keep_ext keeps the real name
            "dest_keep_ext": True,
            "clear_exts": (".rvz", ".iso", ".ciso", ".gcm", ".nkit.iso"),
            "present_glob": ["*.rvz", "*.iso", "*.ciso", "*.gcm", "*.nkit.iso"],
            "ready_file": None,                    # no build: disc is read at launch, present==ready
            "post": None,
            "hint": "Drop your Twilight Princess GameCube USA disc "
                    "(.rvz/.iso/.ciso/.gcm/.nkit.iso). Requires a Vulkan-capable GPU.",
            "md5": {},
        }],
    },
    # --- folder-data ports: the user zips (or tars) the game folder; `unzip_gamedata` extracts it
    # into `unzip_into`, stripping a single wrapper dir (`unzip_strip_top`). No hash (folders have
    # no stable md5); presence gated on an extracted marker file. ---
    "halflife": {
        "title": "Half-Life",
        "portdir": "ports/Half-Life",
        "needs": [{
            "slot": "valve",
            "label": "Half-Life 'valve' game folder",
            "system": None,
            "dest_dir": "",
            "dest_name": "valve-upload.archive",
            "whole_archive": True,
            "unzip_into": "valve",
            "unzip_strip_top": True,
            "present_file": "valve/liblist.gam",
            "ready_file": "valve/liblist.gam",
            "post": "unzip_gamedata",
            "hint": "Zip (or tar) your Steam Half-Life 'valve' folder and drop it here.",
            "md5": {},
        }],
    },
    "morrowind": {
        "title": "Morrowind (OpenMW)",
        "portdir": "ports/openmw",
        "needs": [{
            "slot": "data",
            "label": "Morrowind 'Data Files'",
            "system": None,
            "dest_dir": "",
            "dest_name": "morrowind-data.archive",
            "whole_archive": True,
            "unzip_into": "data",
            "unzip_strip_top": True,
            "present_file": "data/Morrowind.esm",
            "ready_file": "data/Morrowind.esm",
            "post": "unzip_gamedata",
            "hint": "Zip (or tar) your Morrowind 'Data Files' folder and drop it here. "
                    "NOTE: OpenMW needs a Panfrost/Mesa GL driver -- it will NOT run on libMali.",
            "md5": {},
        }],
    },
    "gta3": {
        "title": "Grand Theft Auto III",
        "portdir": "ports/gta3",
        "needs": [{
            "slot": "gamedata",
            "label": "GTA III game files (classic 2001)",
            "system": None,
            "dest_dir": "",
            "dest_name": "gta3-upload.archive",
            "whole_archive": True,
            "unzip_into": "",                     # game files sit at the port root
            "unzip_strip_top": True,
            "present_file": "data/gta.dat",
            "ready_file": "data/gta.dat",
            "post": "unzip_gamedata",
            "hint": "Zip your GTA III game files (the CLASSIC 2001 release, not Definitive) "
                    "and drop them here.",
            "md5": {},
        }],
    },
    "gtavc": {
        "title": "Grand Theft Auto: Vice City",
        "portdir": "ports/gtavc",
        "needs": [{
            "slot": "gamedata",
            "label": "GTA Vice City game files (classic 2002)",
            "system": None,
            "dest_dir": "",
            "dest_name": "gtavc-upload.archive",
            "whole_archive": True,
            "unzip_into": "",
            "unzip_strip_top": True,
            "present_file": "data/gta_vc.dat",
            "ready_file": "data/gta_vc.dat",
            "post": "unzip_gamedata",
            "hint": "Zip your GTA Vice City game files (the CLASSIC 2002 release, not Definitive) "
                    "and drop them here.",
            "md5": {},
        }],
    },
    # --- Jedi Academy: the required assets*.pk3 are THEMSELVES zip containers, so they must be
    # placed whole (dest_keep_ext -> land under their own name in base/), never peeked-into. The
    # user drops each of assets0/1/2.pk3; presence gated on assets0.pk3. ---
    "jediacademy": {
        "title": "Star Wars Jedi Knight: Jedi Academy",
        "portdir": "ports/JediAcademy",
        "needs": [{
            "slot": "pk3",
            "label": "Jedi Academy base pak (assets0/1/2.pk3)",
            "system": None,
            "dest_dir": "base",
            "dest_name": "assets0.pk3",            # fallback; dest_keep_ext keeps the real pk3 name
            "dest_keep_ext": True,
            "clear_exts": (),                      # keep siblings: all three pk3s are needed
            "present_file": "base/assets0.pk3",
            "ready_file": "base/assets0.pk3",
            "post": None,
            "hint": "Drop your Jedi Academy base pak files one at a time: "
                    "assets0.pk3, assets1.pk3, assets2.pk3.",
            "md5": {},
        }],
    },
}


def match_port_md5(md5hex, system):
    """Pure: does this md5 (of a `system`-sniffed file) match a known port asset?
    -> (port_key, slot_idx) or None. Lets a plain dropped ROM auto-route to a waiting port."""
    for key, rec in PORT_MANIFEST.items():
        for i, need in enumerate(rec.get("needs", [])):
            if need.get("system") == system and md5hex in (need.get("md5") or {}):
                return key, i
    return None

# No-Intro/GoodTools filename tags -> display title ("Mario Kart DS (USA) (Rev 1).nds" -> "Mario Kart DS")
_TAG_RE = re.compile(r"[\(\[][^\)\]]*[\)\]]")


class SystemDef:
    __slots__ = ("name", "fullname", "path", "exts")

    def __init__(self, name, fullname, path, exts):
        self.name = name          # es short name ("gba")
        self.fullname = fullname  # display name ("Game Boy Advance")
        self.path = path          # /storage/roms/gba
        self.exts = exts          # {".gba", ".zip", ...} lowercased with dot


def load_system_defs(es_cfg_path):
    """Parse es_systems.cfg -> {name: SystemDef}. Unlike library.load_systems() this keeps
    EMPTY systems too (you must be able to drop the FIRST rom of a system) and reads the
    <extension> lists ES itself launches by."""
    import xml.etree.ElementTree as ET
    defs = {}
    try:
        root = ET.parse(es_cfg_path).getroot()
    except (ET.ParseError, OSError):
        return defs
    for s in root.findall("system"):
        name = (s.findtext("name") or "").strip()
        path = (s.findtext("path") or "").strip()
        full = (s.findtext("fullname") or name).strip()
        raw = (s.findtext("extension") or "").strip()
        if not name or not path or name == "tools":
            continue
        exts = {e.lower() if e.startswith(".") else "." + e.lower()
                for e in raw.split() if e}
        defs[name] = SystemDef(name, full, path, exts)
    return defs


def ext_index(defs):
    """{".gba": ["gba"], ".zip": [40 systems...]} -- the ambiguity structure itself."""
    idx = {}
    for d in defs.values():
        for e in d.exts:
            idx.setdefault(e, []).append(d.name)
    return idx


def clean_title(filename):
    """Filename -> human title: drop extension, strip (USA)(Rev 1)[!] tags, underscores,
    collapse spaces. 'Legend_of_Zelda, The (Europe).zip' -> 'Legend of Zelda, The'."""
    stem = os.path.splitext(os.path.basename(filename))[0]
    stem = _TAG_RE.sub("", stem).replace("_", " ")
    return re.sub(r"\s{2,}", " ", stem).strip(" -.") or stem


def is_save_file(name):
    return bool(_SAVE_EXT_RE.search(name))


def _read(path, off, n):
    try:
        with open(path, "rb") as f:
            f.seek(off)
            return f.read(n)
    except OSError:
        return b""


def sniff_header(path):
    """Magic-byte sniff of a file on disk -> es system name or None."""
    got = sniff_bytes(_read(path, 0, 0x200))
    if got:
        return got
    # Disc images: ISO9660 volume descriptor, then look for the PSP marker
    if _read(path, 0x8000, 6) == b"\x01CD001":
        probe = _read(path, 0x8000, 0x40000)
        if b"PSP_GAME" in probe or b"UMD_DATA" in probe:
            return "psp"
    return None


def sniff_bytes(head):
    """Magic-byte sniff of a header buffer -> es system name or None. Only rules with
    real discriminating power -- a wrong sniff is worse than a picker. Also runs on
    zip MEMBER heads (z.open reads the first bytes without extracting), which is how
    'game.zip containing game.gb' skips the gb-vs-gbc-vs-hacks picker."""
    if len(head) < 0x150:
        return None
    # NES: iNES magic
    if head[:4] == b"NES\x1a":
        return "nes"
    # GBA: fixed value 0x96 at 0xB2 + printable game code
    if head[0xB2] == 0x96 and all(0x20 <= c < 0x7F for c in head[0xAC:0xB0]):
        return "gba"
    # GB/GBC: Nintendo logo bitmap at 0x104 (same bytes for both; CGB flag splits them)
    if head[0x104:0x108] == b"\xCE\xED\x66\x66":
        return "gbc" if head[0x143] & 0x80 else "gb"
    # NDS: printable game code at 0x0C + unit code at 0x12 in {0,2,3} + sane header size
    if (all(0x20 <= c < 0x7F for c in head[0x0C:0x10]) and head[0x12] in (0, 2, 3)
            and struct.unpack("<I", head[0x84:0x88])[0] < 0x8000):
        return "nds"
    # N64: big/little/byteswapped magic
    if head[:4] in (b"\x80\x37\x12\x40", b"\x37\x80\x40\x12", b"\x40\x12\x37\x80"):
        return "n64"
    # Mega Drive: "SEGA" at 0x100
    if head[0x100:0x104] == b"SEGA":
        return "megadrive"
    return None


def peek_zip(path):
    """List a zip's members and return (rom_member_name, inner_ext) for the most
    ROM-looking entry, or (None, None). Junk-aware; biggest candidate wins."""
    try:
        with zipfile.ZipFile(path) as z:
            best, best_size = None, -1
            for info in z.infolist():
                if info.is_dir():
                    continue
                base = os.path.basename(info.filename)
                ext = os.path.splitext(base)[1].lower()
                if not base or base.startswith(".") or ext in _JUNK_EXT:
                    continue
                if info.file_size > best_size:
                    best, best_size = info.filename, info.file_size
            return (best, os.path.splitext(best)[1].lower()) if best else (None, None)
    except (zipfile.BadZipFile, OSError):
        return (None, None)


class Verdict:
    """What identify() decided. kind is one of:
    rom      -> system set, place it (extract tells the placer to unzip first)
    choice   -> candidates list set, UI must ask
    save     -> save-restore flow
    bios     -> bios_name set, hash-validate then place
    reject   -> reason set, tell the human why"""
    __slots__ = ("kind", "system", "title", "candidates", "extract", "inner", "reason", "bios_name")

    def __init__(self, kind, system=None, title="", candidates=(), extract=False,
                 inner=None, reason="", bios_name=""):
        self.kind = kind
        self.system = system
        self.title = title
        self.candidates = list(candidates)
        self.extract = extract
        self.inner = inner          # member inside the zip that is the actual ROM
        self.reason = reason
        self.bios_name = bios_name


def identify(path, orig_name, defs, idx):
    """The cascade. `path` is the staged file on disk, `orig_name` the browser's filename."""
    name = os.path.basename(orig_name or path)
    ext = os.path.splitext(name)[1].lower()
    title = clean_title(name)

    # -- non-ROM routes first ------------------------------------------------
    b = bios_lookup(name)
    if b:
        return Verdict("bios", bios_name=b, title=name)
    if is_save_file(name):
        return Verdict("save", title=name)
    if ext == ".7z":
        return Verdict("reject", reason="7z archives need an extractor this device doesn't "
                                        "have -- send a .zip or the bare file instead")

    # -- zips: the member inside decides -------------------------------------
    if ext == ".zip":
        inner, inner_ext = peek_zip(path)
        if not inner:
            return Verdict("reject", reason="Couldn't find a game file inside that zip")
        b = bios_lookup(os.path.basename(inner))
        if b:  # zipped bios: rare but easy
            return Verdict("bios", bios_name=b, title=name,
                           extract=True, inner=inner)
        cands = idx.get(inner_ext, [])
        if len(cands) == 1:  # one candidate = no real ambiguity, even for .bin/.iso
            sysname = cands[0]
            return Verdict("rom", system=defs[sysname], title=clean_title(inner),
                           extract=sysname in EXTRACT_SYSTEMS, inner=inner)
        if len(cands) > 1:
            # several claimants (gb/gbc/hack folders share exts): sniff the member's
            # own header without extracting -- resolves the common case silently
            try:
                with zipfile.ZipFile(path) as z, z.open(inner) as src:
                    sniffed = sniff_bytes(src.read(0x200))
            except (zipfile.BadZipFile, OSError):
                sniffed = None
            if sniffed and sniffed in cands:
                return Verdict("rom", system=defs[sniffed], title=clean_title(inner),
                               extract=sniffed in EXTRACT_SYSTEMS, inner=inner)
            return Verdict("choice", title=clean_title(inner), inner=inner,
                           candidates=_ranked(cands, defs))
        return Verdict("reject", reason=f"'{os.path.basename(inner)}' inside the zip isn't "
                                        "a file type this device knows")

    # -- bare files: extension, then sniff, then picker -----------------------
    cands = idx.get(ext, [])
    if len(cands) == 1:  # unique home -- ambiguous-ext caution only matters with >1 claimant
        sysname = cands[0]
        return Verdict("rom", system=defs[sysname], title=title,
                       extract=False)
    sniffed = sniff_header(path)
    if sniffed and sniffed in defs and (not cands or sniffed in cands):
        return Verdict("rom", system=defs[sniffed], title=title)
    if cands:
        return Verdict("choice", title=title, candidates=_ranked(cands, defs))
    if sniffed and sniffed in defs:
        return Verdict("rom", system=defs[sniffed], title=title)
    return Verdict("reject", reason=f"'{ext or 'no extension'}' isn't a file type this "
                                    "device knows -- is it a ROM?")


def _ranked(names, defs):
    """Candidate list for the picker, common-first: systems that already have games on this
    device rank above empty ones (people usually add to systems they use)."""
    def key(n):
        d = defs[n]
        gl = os.path.join(d.path, "gamelist.xml")
        populated = os.path.isfile(gl)
        return (not populated, d.fullname.lower())
    return [{"name": n, "fullname": defs[n].fullname} for n in sorted(set(names), key=key)]
