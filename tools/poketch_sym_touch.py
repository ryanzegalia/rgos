#!/usr/bin/env python3
"""Extract the touch-conversion RAM anchors from pret .sym files into
tools/poketch-ramdata/ramdata-gen3.json (a "touch_menus" block per game).

Programmatic only -- no hand-typed addresses. The .sym files are the pret
symbols-branch build artifacts fetched next to the ramdata JSONs:
  pokefirered_rev1.sym  -> games.firered_leafgreen
  pokeemerald.sym       -> games.emerald

Disambiguation: several HandleInputChooseAction instances exist (safari /
old-man / pokedude controllers). The battle player controller's is the one
that sits nearest BELOW HandleInputChooseMove's battle instance -- both live
in battle_controller_player.o, laid out consecutively (verified FR rev1 +
emerald 2026-07-16).

Usage: python tools/poketch_sym_touch.py            # updates ramdata in place
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
RD = os.path.join(HERE, "poketch-ramdata")
RAMDATA = os.path.join(RD, "ramdata-gen3.json")

# symbol -> (ramdata key, required)
WANT = {
    "gWindows": ("gWindows", True),
    "gBattle_BG0_Y": ("gBattle_BG0_Y", True),
    "gBattleCommunication": ("gBattleCommunication", True),
    "gActionSelectionCursor": ("gActionSelectionCursor", True),
    "gMoveSelectionCursor": ("gMoveSelectionCursor", True),
    "gBattlerInMenuId": ("gBattlerInMenuId", True),
    "gBattlerControllerFuncs": ("gBattlerControllerFuncs", True),
    "gNumberOfMovesToChoose": ("gNumberOfMovesToChoose", True),
    "gActiveBattler": ("gActiveBattler", False),
    "sTextPrinters": ("sTextPrinters", False),   # P2 (dialog tap-to-advance)
    "gMain": ("gMain", False),                   # battle truth: callback2 @ +4
    "gMapHeader": ("gMapHeader", False),         # tile encounter-zone chase
    "sMapNames": ("sMapNames", False),           # AREA header: map name (FR/LG)
    # trainer battles: u16[4] party slot of the mon each battler has OUT --
    # the deck's enemy card follows gBattlerPartyIndexes[1] (opponent),
    # not "first non-fainted" (wrong after a mid-battle switch)
    "gBattlerPartyIndexes": ("gBattlerPartyIndexes", False),
    # MAP overlay REAL SPRITES: gObjectEventGraphicsInfoPointers is the array
    # (indexed by an event's graphicsId) of ObjectEventGraphicsInfo*, whose
    # frame-0 images + paletteTag give the object's own overworld sprite (the
    # item ball, each trainer's graphic, cut/rock/boulder). sObjectEventSprite-
    # Palettes is the {u16* data, u16 tag} palette table those paletteTags index.
    # UNCOMPRESSED + symbol-located, so the mon LZ77-blob scan can't find them.
    # FR/LG only (mirrored to addrs.ow_sprites); the map overlay is FR/LG-gated.
    "gObjectEventGraphicsInfoPointers": ("gObjectEventGraphicsInfoPointers",
                                         False),
    "sObjectEventSpritePalettes": ("sObjectEventSpritePalettes", False),
}

SYMS = {
    "firered_leafgreen": ("pokefirered_rev1.sym",
                          "pret/pokefirered symbols branch, pokefirered_rev1.sym (FireRed Rev1 / BPRE r1)"),
    "emerald": ("pokeemerald.sym",
                "pret/pokeemerald symbols branch, pokeemerald.sym (BPEE)"),
}

# P3 (start menu / yes-no / generic sMenu). Each field names an ALIAS GROUP --
# the same datum is spelled differently across the two decomps (FireRed keeps
# sStartMenuOrder + sNumStartMenuItems; Emerald renamed them to
# sCurrentStartMenuActions + sNumStartMenuActions). First present alias wins.
# want_size disambiguates a name that resolves to several symbols: the shared
# `struct Menu` sMenu is the 12-byte instance (there are also unrelated 4/8-byte
# statics called sMenu / sYesNo in both roms). All optional -- a game missing a
# datum simply won't arm that P3 sub-context (fail-closed, like the printer).
P3_START = {
    "start_cursor":  (("sStartMenuCursorPos",), None),
    "start_num":     (("sNumStartMenuItems", "sNumStartMenuActions"), None),
    "start_order":   (("sStartMenuOrder", "sCurrentStartMenuActions"), None),
    "start_win":     (("sStartMenuWindowId",), None),
    # DETECTOR GUARD (device-derived 2026-07-17): sStartMenuWindowId lingers at
    # a live window while a sub-screen opened FROM the start menu (party/bag) is
    # up, so window-existence alone false-fires there. sStartMenuCallback holds
    # StartCB_HandleInput ONLY while the start menu is actually polling dpad
    # (it flips to StartMenu<X>Callback the instant you pick a row) -- the game's
    # own "start menu is taking input now" pointer, the exact analogue of the
    # battle controller-func detector. FR/LG only: Emerald has no callback
    # indirection (HandleStartMenuInput is called directly), so without these
    # the start-menu context stays dark on Emerald -- fail-closed by design.
    "start_cb":       (("sStartMenuCallback",), None),
    "start_cb_input": (("StartCB_HandleInput",), None),
}
P3_MENU = {
    "menu":       (("sMenu",), 0x0C),          # the struct Menu instance (12B)
    "yesno_win":  (("sYesNoWindowId",), None),
}
# struct Menu byte layout (pret pokefirered/pokeemerald src/menu.c, verified vs
# the .sym size 0x0C 2026-07-17): left,top,cursorPos(s8),minCursorPos(s8),
# maxCursorPos(s8),windowId,fontId,optionWidth,optionHeight,columns,rows,
# APressMuted. cursorPos IS the live selection; windowId points at the drawn
# window (gWindows index); maxCursorPos+columns give the grid shape for the
# walk. Baked ONLY when sMenu's .sym size == 0x0C (fail-closed on a mismatch,
# exactly like the TextPrinter struct gate).
MENU_STRUCT_OFF = {
    "cursor_off": 2, "min_off": 3, "max_off": 4,
    "windowid_off": 5, "columns_off": 9, "rows_off": 10, "struct_size": 0x0C,
}

LINE = re.compile(r"^([0-9a-f]{8})\s+[lg]\s+([0-9a-f]{8})\s+(\S+)$", re.I)


def parse_sym(path):
    """-> dict name -> list of (addr, size) in file order."""
    out = {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for ln in f:
            m = LINE.match(ln.strip())
            if not m:
                continue
            addr, size, name = int(m.group(1), 16), int(m.group(2), 16), m.group(3)
            out.setdefault(name, []).append((addr, size))
    return out


def pick_handlers(syms):
    """Battle player controller's (choose_action, choose_move) ROM addrs."""
    moves = [a for a, _ in syms.get("HandleInputChooseMove", [])]
    actions = [a for a, _ in syms.get("HandleInputChooseAction", [])]
    if not moves or not actions:
        raise SystemExit("HandleInputChoose{Action,Move} missing from sym")
    best = None
    for mv in moves:
        below = [a for a in actions if a < mv]
        if not below:
            continue
        act = max(below)
        gap = mv - act
        if best is None or gap < best[0]:
            best = (gap, act, mv)
    if best is None or best[0] > 0x4000:   # same-object neighbours, not a coincidence
        raise SystemExit(f"no adjacent action/move handler pair (best={best})")
    return best[1], best[2]


def pick_alias(syms, names, want_size, game, label):
    """First-present alias -> {address,size} dict, or None if none present.
    If a name resolves to several symbols, want_size selects the matching one;
    still-ambiguous is fatal (never guess between same-size same-name statics)."""
    for name in names:
        hits = syms.get(name, [])
        if not hits:
            continue
        if want_size is not None:
            hits = [h for h in hits if h[1] == want_size]
        if not hits:
            continue
        if len(hits) > 1:
            raise SystemExit(f"{game}: ambiguous {label} symbol {name}: {hits}")
        addr, size = hits[0]
        return {"address": f"0x{addr:08X}", "size_bytes": size, "symbol": name}
    return None


def p3_blocks(syms, game):
    """Build the start_menu + menu_struct research blocks (P3). Best-effort:
    a missing datum drops out and its sub-context stays dark on that game."""
    start = {}
    for key, (names, sz) in P3_START.items():
        got = pick_alias(syms, names, sz, game, "start_menu")
        if got is not None:
            start[key] = got
    if start:
        start["source"] = ("pret start_menu.c statics (FireRed sStartMenu* / "
                           "Emerald sCurrentStartMenuActions+sNumStartMenuActions); "
                           "sStartMenuWindowId is the gWindows index of the drawn "
                           "list, sNum* the row count, cursor the highlighted row")
        start["confidence"] = ("addresses sym-verified; live detector + row "
                               "geometry NOT yet device-verified (P3, unarmed)")
    menu = {}
    for key, (names, sz) in P3_MENU.items():
        got = pick_alias(syms, names, sz, game, "menu_struct")
        if got is not None:
            menu[key] = got
    if "menu" in menu and menu["menu"]["size_bytes"] == MENU_STRUCT_OFF["struct_size"]:
        menu.update({k: v for k, v in MENU_STRUCT_OFF.items() if k != "struct_size"})
        menu["source"] = ("pret src/menu.c struct Menu offset layout, gated on the "
                          ".sym size == 0x0C (fail-closed on mismatch). Shared 2D "
                          "menu behind yes/no + multichoice; yesno_win names the "
                          "yes/no window specifically")
        menu["confidence"] = ("struct offsets from decomp source, size-cross-checked; "
                              "live detector NOT yet device-verified (P3, unarmed)")
    elif "menu" in menu:
        menu = {}   # size gate failed -> drop the whole block (fail-closed)
    return start, menu


def main():
    d = json.load(open(RAMDATA, encoding="utf-8"))
    for game, (fname, cite) in SYMS.items():
        path = os.path.join(RD, fname)
        if not os.path.exists(path):
            print(f"!! {fname} missing -- skipping {game} (degrades gracefully)")
            continue
        syms = parse_sym(path)
        block = {
            "source": cite,
            "confidence": "verified" if game == "firered_leafgreen" else "sym-extracted",
            "note": ("Touch conversion anchors. gWindows = 32 x 12B window structs "
                     "(bg,tilemapLeft,tilemapTop,width,height,palette in TILES; battle "
                     "menus draw in 20-row tilemap banks -- screen_y_tiles = tilemapTop % 20, "
                     "bank selected by gBattle_BG0_Y: 0=msg 160=action 320=moves; verified "
                     "live FR rev1 2026-07-16). gBattlerControllerFuncs holds THUMB pointers "
                     "(bit0 set) -- mask before comparing to handler addrs."),
        }
        for name, (key, required) in WANT.items():
            hits = syms.get(name, [])
            if not hits:
                if required:
                    raise SystemExit(f"{game}: required symbol {name} missing")
                continue
            # data symbols are unique in practice; refuse silent ambiguity
            if len(hits) > 1:
                raise SystemExit(f"{game}: ambiguous symbol {name}: {hits}")
            addr, size = hits[0]
            block[key] = {"address": f"0x{addr:08X}", "size_bytes": size}
        act, mv = pick_handlers(syms)
        block["handler_choose_action"] = {
            "address": f"0x{act:08X}",
            "note": "battle player controller instance (nearest below choose_move)"}
        block["handler_choose_move"] = {"address": f"0x{mv:08X}"}
        # Battle-live truth signal: gMain.callback2 == BattleMainCB2 while the
        # battle engine owns the frame. gBattleTypeFlags + the enemy party both
        # linger AFTER a battle (seen live FR rev1 2026-07-18: overworld with
        # the deck stuck on the last wild card), so the decoder cross-checks
        # this. struct Main: callback1 @ +0, callback2 @ +4 (pret
        # include/main.h, identical in pokefirered + pokeemerald).
        bmc = pick_alias(syms, ("BattleMainCB2",), None, game, "battle_main_cb2")
        if bmc is not None and "gMain" in block:
            block["battle_main_cb2"] = bmc
            block["main_callback2_off"] = 4
        # Tile encounter-zone truth (FR/LG only): FRLG metatile attributes are
        # u32 with an ENCOUNTER TYPE field (bits 24-26: 0 none / 1 land /
        # 2 water) -- the exact field StandardWildEncounter itself checks, so
        # grass/cave/surf zones come from the game's own data with no behavior
        # enum tables. Emerald's u16 attributes have no such field -> no block
        # -> the deck fails open (shows the route table everywhere, as before).
        # FireRed's decomp names the backup layout VMap; Emerald keeps
        # gBackupMapLayout. Same 12-byte {s32 w, s32 h, u16* map} struct.
        bml = pick_alias(syms, ("gBackupMapLayout", "VMap"), 0x0C, game,
                         "backup_map_layout")
        if bml is not None:
            block["gBackupMapLayout"] = bml
        if game == "firered_leafgreen" and "gMapHeader" in block \
                and "gBackupMapLayout" in block:
            block["tile_encounter"] = {
                "primary_count": 640,      # NUM_METATILES_IN_PRIMARY (FRLG)
                "attr_size": 4, "enc_shift": 24, "enc_mask": 0x7,
                "source": ("pret pokefirered fieldmap.h metatile attribute "
                           "layout (behavior 0-8, encounter type 24-26) + "
                           "wild_encounter.c TILE_ENCOUNTER_LAND/WATER"),
            }
        # struct TextPrinter decode constants (P2 dialog tap-to-advance).
        # NOT hand-typed addresses: the pret include/text.h headers pin the
        # layout with their OWN offset comments (callback 0x10 / state 0x1C /
        # minLetterSpacing 0x20 -> active 0x1B), identical in pokefirered and
        # pokeemerald (both headers checked 2026-07-17), and the .sym's own
        # size field must equal 32 (WINDOWS_MAX) x 0x24 or we refuse to emit
        # the block (dialog conversion stays dark for that game -- fail-closed
        # exactly like a missing symbol). THREE render states poll
        # JOY_NEW(A|B): 1 = PAUSE_UNTIL_PRESS (no arrow), 2 = \p prompt-clear,
        # 3 = \l prompt-scroll (2/3 bounce the down arrow). 4/5/6 (scroll
        # anim / sound / timer) must never convert a tap -- A is dead there.
        # LIVE-DERIVED 2026-07-17 (FR rev1): the naive reading of the enum
        # said WAIT=1 was the only button wait; the on-device dump showed
        # "Got away safely!" parked at state=2 with the arrow bytes animating
        # at +0x15, and one injected A cleared it. Derive live, then bake.
        tp = block.get("sTextPrinters")
        if tp and tp.get("size_bytes") == 32 * 0x24:
            block["text_printer_struct"] = {
                "count": 32, "stride": 0x24,
                "active_off": 0x1B, "state_off": 0x1C,
                "wait_states": [1, 2, 3],
                "source": ("pret include/text.h struct TextPrinter offset "
                           "comments + RenderText state machine; stride "
                           "cross-checked against the sym size (1152/32)"),
                "confidence": ("verified live FR rev1 2026-07-17: wait parked "
                               "at active=1 state=2, down-arrow anim at "
                               "+0x15, one injected A cleared it"
                               if game == "firered_leafgreen" else
                               "sym-extracted; struct constants shared with "
                               "the FR-live-verified layout"),
            }
        # window INDICES in gWindows during battle -- shared gen3 battle engine
        # layout (msg / action prompt / action grid / one window per move slot),
        # confirmed by live gWindows dump on FR rev1 2026-07-16.
        block["battle_windows"] = {
            "msg": 0, "action_prompt": 1, "action_menu": 2,
            "move_slots": [3, 4, 5, 6],
            "source": "live gWindows dump FR rev1 2026-07-16; pret battle window templates",
        }
        # P3 overworld menus (start menu / yes-no / generic sMenu). Optional;
        # each drops out cleanly if its symbols are absent for this rom.
        start, menu = p3_blocks(syms, game)
        if start:
            block["start_menu"] = start
        if menu:
            block["menu_struct"] = menu
        d["games"][game]["touch_menus"] = block
        p3n = f" start_menu={'y' if start else '-'} menu_struct={'y' if menu else '-'}"
        print(f"{game}: touch_menus <- {fname} "
              f"(action=0x{act:08X} move=0x{mv:08X}){p3n}")
    with open(RAMDATA, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1)
        f.write("\n")
    print(f"wrote {RAMDATA}")


if __name__ == "__main__":
    main()
