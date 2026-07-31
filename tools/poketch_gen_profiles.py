#!/usr/bin/env python3
"""Generate storage/lowerdeck/poketch/data/profiles.json from the sourced RAM
research JSONs (ramdata-gen12.json / ramdata-gen3.json / ramdata-gen45.json).

Programmatic extraction only -- no hand-typed addresses. Anything the research
marked unverified stays out of the profile (features degrade gracefully).

Usage: python tools/poketch_gen_profiles.py <scratchpad_dir_with_ramdata_jsons>
"""
import json
import os
import re
import sys

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                   "storage", "lowerdeck", "poketch", "data", "profiles.json")


def hx(v):
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        m = re.search(r"0x[0-9A-Fa-f]+", v)
        if m:
            return int(m.group(0), 16)
        if v.isdigit():
            return int(v)
    raise ValueError(f"no hex in {v!r}")


def addr_of(node):
    if isinstance(node, dict):
        for k in ("address", "bus", "mainram_offset", "offset"):
            if k in node:
                return hx(node[k])
    return hx(node)


# ---------------------------------------------------------------- gen 3 ----

def gen3_profiles(d):
    out = {}
    orders_raw = d["structs"]["block_permutations"]
    if isinstance(orders_raw, dict):
        # the table itself is the first list-valued entry (24 rows)
        orders = None
        for v in orders_raw.values():
            if isinstance(v, list) and len(v) == 24:
                orders = v
                break
        if orders is None:
            raise ValueError("no 24-row table in block_permutations")
    else:
        orders = orders_raw

    # normalize each row to a 4-letter slot string like "GAEM":
    # row[i] = which logical substruct (0=Growth,1=Attacks,2=EVs,3=Misc)
    # occupies on-disk slot i.
    def norm(o):
        if isinstance(o, str):
            return o
        if isinstance(o, list):
            if o and isinstance(o[0], str):
                return "".join(x[0].upper() for x in o)
            # numeric rows are (Growth_pos, Attacks_pos, EVs_pos, Misc_pos) --
            # the POSITION of each logical substruct, i.e. the INVERSE of the
            # slot->substruct string. Treating them as direct slot contents
            # broke every non-self-inverse row: species (G-first) decoded fine
            # while moves/IVs read the wrong blocks (live FireRed 2026-07-16).
            base = 0 if 0 in o else 1             # 0- or 1-indexed rows
            slots = [None] * 4
            for j, pos in enumerate(o):
                slots[pos - base] = "GAEM"[j]
            if None in slots:
                raise ValueError(o)
            return "".join(slots)
        raise ValueError(o)
    g3_orders = [norm(o) for o in orders]
    _CANON = ["GAEM", "GAME", "GEAM", "GEMA", "GMAE", "GMEA",
              "AGEM", "AGME", "AEGM", "AEMG", "AMGE", "AMEG",
              "EGAM", "EGMA", "EAGM", "EAMG", "EMGA", "EMAG",
              "MGAE", "MGEA", "MAGE", "MAEG", "MEGA", "MEAG"]
    if g3_orders != _CANON:
        raise ValueError("g3_orders does not match the canonical Bulbapedia "
                         "table -- refusing to bake a corrupt permutation")

    box = d["structs"]["boxmon100"]
    ext = box.get("party_only_extension_bytes_0x50_to_0x63", {})
    pf = {}
    for name, keys in (("status", ("status_condition", "status")),
                       ("level", ("level",)),
                       ("hp", ("current_hp", "currentHP")),
                       ("max_hp", ("max_hp", "maxHP"))):
        node = None
        for k in keys:
            if k in ext:
                node = ext[k]
                break
        pf[name] = addr_of(node)
    monspec = {"size": 100, "data_off": 32, "checksum": 28,
               "g3_orders": g3_orders, "party_fields": pf}

    for gname, g in d["games"].items():
        prof = {"era": 3, "decoder": "gen3", "monspec": monspec, "addrs": {},
                "sb_offsets": {}}
        A = prof["addrs"]
        SB = prof["sb_offsets"]
        party = g["party"]
        A["party_count"] = addr_of(party["gPlayerPartyCount"])
        A["party_mons"] = addr_of(party["gPlayerParty"])
        A["enemy_party"] = addr_of(party["gEnemyParty"])
        A["battle_flags"] = addr_of(g["battle"]["gBattleTypeFlags"])
        if "in_battle_bit" in g.get("battle", {}):
            ib = g["battle"]["in_battle_bit"]
            A["in_battle"] = addr_of(ib)
            A["in_battle_mask"] = ib.get("mask", 2)
        sb = g["save_blocks"]
        if "gSaveBlock1Ptr" in sb:
            A["saveblock1_ptr"] = addr_of(sb["gSaveBlock1Ptr"])
            A["saveblock2_ptr"] = addr_of(sb["gSaveBlock2Ptr"])
        else:
            for k in ("gSaveBlock1", "gSaveBlock2"):
                if k in sb:
                    A[k.replace("gS", "s").lower()] = addr_of(sb[k])
        sb1 = g["saveblock1_offsets"]
        SB["coords"] = addr_of(sb1["pos_coords16"])
        SB["map"] = addr_of(sb1["location_warpdata"])
        SB["money"] = addr_of(sb1["money"])
        if sb1["money"].get("encrypted"):
            SB["money_key"] = hx(sb1["money"]["xor_key_saveblock2_offset"])
        if "coins" in sb1:
            SB["coins"] = addr_of(sb1["coins"])
        SB["flags_base"] = addr_of(sb1["flags_base"])
        if "vars_base" in sb1:
            SB["vars_base"] = addr_of(sb1["vars_base"])
        sb2 = g["saveblock2_offsets"]
        SB["player_name"] = addr_of(sb2["playerName"])
        SB["trainer_id"] = addr_of(sb2["trainerId"])
        SB["playtime_h"] = addr_of(sb2["playTimeHours"])
        pdx = sb2.get("pokedex_struct")
        if pdx:
            base = hx(pdx["offset"])
            SB["dex_owned"] = base + hx(pdx["owned_bitfield_offset_within"])
            SB["dex_seen"] = base + hx(pdx["seen_bitfield_offset_within"])
            SB["dex_flag_bytes"] = 52
        badges = g.get("badges")
        if isinstance(badges, list) and badges:
            bits = []
            for b in badges:
                if isinstance(b, dict) and "saveblock1_byte_offset" in b:
                    bits.append([hx(b["saveblock1_byte_offset"]), hx(b["bit"])])
            if bits:
                prof["badge_bits"] = bits
        rep = g.get("repel_step_count_var")
        if isinstance(rep, dict) and "saveblock1_offset" in rep:
            SB["repel"] = hx(rep["saveblock1_offset"])
        # touch conversion anchors (tools/poketch_sym_touch.py writes the
        # touch_menus research block from pret .sym files) -- optional: games
        # without it simply never activate touchconv.
        tm = g.get("touch_menus")
        if isinstance(tm, dict):
            T = {}
            for src, dst in (("gWindows", "windows"),
                             ("gBattle_BG0_Y", "bg0_y"),
                             ("gBattleCommunication", "battle_comm"),
                             ("gActionSelectionCursor", "action_cursor"),
                             ("gMoveSelectionCursor", "move_cursor"),
                             ("gBattlerInMenuId", "battler_in_menu"),
                             ("gBattlerControllerFuncs", "controller_funcs"),
                             ("gNumberOfMovesToChoose", "num_moves"),
                             ("gActiveBattler", "active_battler"),
                             ("sTextPrinters", "text_printers"),
                             ("handler_choose_action", "h_choose_action"),
                             ("handler_choose_move", "h_choose_move")):
                if src in tm:
                    T[dst] = addr_of(tm[src])
            bw = tm.get("battle_windows")
            if isinstance(bw, dict):
                T["win_action_menu"] = bw["action_menu"]
                T["win_move_slots"] = list(bw["move_slots"])
                T["win_msg"] = bw.get("msg", 0)
            # P2 dialog tap-to-advance: TextPrinter decode params ride along
            # only when the printer array address itself made it in.
            tps = tm.get("text_printer_struct")
            if isinstance(tps, dict) and "text_printers" in T:
                T["printer"] = {k: tps[k] for k in
                                ("count", "stride", "active_off",
                                 "state_off", "wait_states")}
            # P3 start menu: self-locating (its own windowId + row count +
            # cursor). Copied wholesale so touchconv arms only when the full
            # set is present.
            sm = tm.get("start_menu")
            if isinstance(sm, dict):
                sk = {"start_cursor", "start_num", "start_order", "start_win"}
                if sk <= set(sm):
                    T["start_menu"] = {k: addr_of(sm[k]) for k in sk}
                    # detector-guard addrs (FR/LG only); when absent the
                    # start-menu context stays dark (fail-closed) for that game.
                    for opt in ("start_cb", "start_cb_input"):
                        if opt in sm:
                            T["start_menu"][opt] = addr_of(sm[opt])
            # P3 yes-no + generic sMenu: struct Menu base + field offsets +
            # the yes/no window id. Only when the struct block survived its
            # size gate (menu_struct dropped otherwise).
            ms = tm.get("menu_struct")
            if isinstance(ms, dict) and "menu" in ms and "cursor_off" in ms:
                T["menu"] = {
                    "base": addr_of(ms["menu"]),
                    "yesno_win": addr_of(ms["yesno_win"]),
                    "off": {k: ms[k] for k in
                            ("cursor_off", "min_off", "max_off",
                             "windowid_off", "columns_off", "rows_off")},
                }
            prof["touch"] = T
            # battle-live truth for the DECODER (not just touch): callback2 ==
            # BattleMainCB2 while the battle engine runs. gBattleTypeFlags +
            # the enemy party linger after a battle, so in_battle cross-checks
            # this when present (mirrored into addrs, where decode_gen3 reads).
            if "gMain" in tm and "battle_main_cb2" in tm:
                prof["addrs"]["main_cb2"] = (addr_of(tm["gMain"])
                                             + tm.get("main_callback2_off", 4))
                prof["addrs"]["battle_cb2"] = addr_of(tm["battle_main_cb2"])
            # trainer battles: u16[4] party slot each battler has OUT; the
            # deck's enemy card follows [1] (left opponent), so a mid-battle
            # switch tracks the real mon, not "first non-fainted".
            if "gBattlerPartyIndexes" in tm:
                prof["addrs"]["battler_party_indexes"] = \
                    addr_of(tm["gBattlerPartyIndexes"])
            # tile encounter-zone chase (FR/LG): backup map grid -> metatile ->
            # tileset attribute -> encounter-type field. Absent (Emerald) the
            # deck fails open and shows the route table everywhere.
            tenc = tm.get("tile_encounter")
            if isinstance(tenc, dict) and "gMapHeader" in tm \
                    and "gBackupMapLayout" in tm:
                prof["addrs"]["tile_enc"] = {
                    "map_header": addr_of(tm["gMapHeader"]),
                    "backup_layout": addr_of(tm["gBackupMapLayout"]),
                    "primary_count": tenc["primary_count"],
                    "enc_shift": tenc["enc_shift"],
                    "enc_mask": tenc["enc_mask"],
                }
            # AREA header map name (FR/LG): gMapHeader+0x14 = regionMapSectionId,
            # sMapNames[secid - 0x58] is a ROM ptr to the gen3-encoded name.
            # The decoder reads it LIVE from ROM via READ_CORE_MEMORY (mGBA maps
            # ROM at 0x08000000) -- no baked name file, so a hack's renamed maps
            # come straight from the user's ROM. base 0x58 = MAPSEC_PALLET_TOWN
            # (FRLG), device-verified: secid 0x65 -> idx 13 -> "ROUTE 1".
            # Emerald uses gRegionMapEntries (different) -> no block -> no header.
            if gname == "firered_leafgreen" and "gMapHeader" in tm \
                    and "sMapNames" in tm:
                prof["addrs"]["map_names"] = {
                    "header": addr_of(tm["gMapHeader"]),
                    "secid_off": 0x14,
                    "table": addr_of(tm["sMapNames"]),
                    "base": 0x58,
                    "count": tm["sMapNames"].get("size_bytes", 0) // 4,
                }
            # MAP overlay REAL SPRITES (FR/LG): the two ROM table addresses the
            # runtime OW-sprite decoder needs -- the graphics-info pointer array
            # (indexed by graphicsId) + the sprite-palette table. Absent (Emerald
            # / a sym without them) the overlay draws its colored-marker fallback.
            if gname == "firered_leafgreen" \
                    and "gObjectEventGraphicsInfoPointers" in tm \
                    and "sObjectEventSpritePalettes" in tm:
                prof["addrs"]["ow_sprites"] = {
                    "gfx_ptrs": addr_of(tm["gObjectEventGraphicsInfoPointers"]),
                    "palettes": addr_of(tm["sObjectEventSpritePalettes"]),
                }
        code = g.get("rom_identification", {}).get("game_code", "")
        prof["gba_code"] = code
        out[gname + "_us"] = prof
    return out


# --------------------------------------------------------------- gen 4/5 ---

def _formula(spec):
    """'anchor + 0xE' / 'foe_anchor - 0x2B74' / dict with bus/mainram_offset."""
    if isinstance(spec, dict):
        if "formula" in spec:
            return _formula(spec["formula"])
        if "mainram_offset" in spec or "bus" in spec:
            off = hx(spec.get("mainram_offset", spec.get("bus")))
            return ["static", off & 0x3FFFFF]
        if "mainram_offset_usa" in spec:
            return ["static", hx(spec["mainram_offset_usa"]) & 0x3FFFFF]
        raise ValueError(f"unparseable spec {spec}")
    m = re.match(r"(?:u32 @ \()?\s*(anchor|foe_anchor)\s*([+-])\s*(0x[0-9A-Fa-f]+)",
                 str(spec))
    if not m:
        raise ValueError(f"unparseable formula {spec!r}")
    base = "anchor" if m.group(1) == "anchor" else "foe"
    val = int(m.group(3), 16)
    if m.group(2) == "-":
        val = -val
    return [base, val]


def gen45_profiles(d):
    out = {}
    fam_era = {"diamond_pearl": 4, "platinum": 4, "hgss": 4,
               "black_white": 5, "b2w2": 5}
    for fam, g in d["games"].items():
        era = fam_era[fam]
        F = g["fields"]
        pc = g.get("pointer_chain", {})
        base_addrs = {}
        anchor = pc.get("anchor")
        if anchor and "mainram_offset_usa" in anchor:
            base_addrs["anchor"] = hx(anchor["mainram_offset_usa"])
        if "foe_anchor" in pc:
            base_addrs["foe_anchor"] = _formula(pc["foe_anchor"])

        def field(*names):
            for n in names:
                if n in F:
                    try:
                        return _formula(F[n])
                    except ValueError:
                        return None
            return None

        common = {
            "party_count": field("party_count"),
            "party": field("party_data"),
            "foe_count": field("foe_count"),
            "foe": field("current_foe", "foe_data"),
            "map": field("map_header", "map_id"),
            "trainer_x": field("trainer_x"),
            "trainer_y": field("trainer_y"),
            "daycare_egg": field("daycare_egg"),
            "repel": field("step_counter", "repel_steps"),
        }
        versions = g.get("versions") or {}
        if not versions and isinstance(g.get("version"), dict):
            versions = {fam: g["version"]}
        for vname, v in versions.items():
            prof = {"era": era, "decoder": "gen45",
                    "mon_len": g.get("mon_byte_length", 236 if era == 4 else 220),
                    "addrs": {}}
            rom_off = hx(v.get("rom_offset_usa", "0x0"))
            A = prof["addrs"]
            if "anchor" in base_addrs:
                A["anchor"] = base_addrs["anchor"] + rom_off
            if "foe_anchor" in base_addrs:
                A["foe_anchor"] = base_addrs["foe_anchor"]
            for k, spec in common.items():
                if spec is None:
                    continue
                kind, val = spec
                A[k] = ["static", (val + rom_off) & 0x3FFFFF] \
                    if kind == "static" else [kind, val]
            gc = v.get("gamecode_usa")
            prof["nds_gamecode"] = gc
            out[f"{vname}_us"] = prof
    return out


# --------------------------------------------------------------- gen 1/2 ---

def gen12_profiles(d):
    """Schema handled after the gen12 research lands; tolerant best-effort."""
    out = {}
    structs = d.get("structs", {})

    def monspec(era, game):
        key = "partymon_gen1" if era == 1 else "partymon_gen2"
        st = structs.get(key, {})
        fields = {}
        for name, keys in (("species", ("species",)),
                           ("level", ("level",)),
                           ("hp", ("hp", "current_hp", "currentHP")),
                           ("max_hp", ("max_hp", "maxHP")),
                           ("status", ("status",)),
                           ("moves", ("moves",)), ("pp", ("pp",)),
                           ("dvs", ("dvs", "dv", "iv", "ivs")),
                           ("exp", ("exp", "experience")),
                           ("item", ("held_item", "item", "heldItem")),
                           ("friendship", ("friendship", "happiness"))):
            fnode = None
            for k in keys:
                if k in st.get("fields", {}):
                    fnode = st["fields"][k]
                    break
            if fnode is not None:
                try:
                    fields[name] = addr_of(fnode)
                except ValueError:
                    pass
        bt = structs.get("battlemon_gen1" if era == 1 else "battlemon_gen2", {})
        bfields = {}
        for name, keys in (("species", ("species",)), ("level", ("level",)),
                           ("hp", ("hp", "current_hp")),
                           ("max_hp", ("max_hp", "maxHP")),
                           ("status", ("status",)),
                           ("moves", ("moves",)),
                           ("dvs", ("dvs", "dv")),
                           ("item", ("held_item", "item"))):
            fnode = None
            for k in keys:
                if k in bt.get("fields", {}):
                    fnode = bt["fields"][k]
                    break
            if fnode is not None:
                try:
                    bfields[name] = addr_of(fnode)
                except ValueError:
                    pass
        return {"size": hx(st.get("size", 44 if era == 1 else 48)),
                "battle_size": hx(bt.get("size", 0x40)),
                "fields": fields, "battle_fields": bfields}

    def linear(entry):
        if isinstance(entry, dict) and "linear" in entry:
            return hx(entry["linear"])
        return addr_of(entry)

    for gname, g in d.get("games", {}).items():
        era = 1 if gname in ("red_blue", "yellow") else 2
        prof = {"era": era, "decoder": f"gen{era}", "addrs": {},
                "monspec": monspec(era, gname)}
        A = prof["addrs"]
        amap = {
            "party_count": ("party_count", "wPartyCount"),
            "party_species": ("party_species", "wPartySpecies"),
            "party_mons": ("party_mons", "wPartyMons", "party_data"),
            "party_nicks": ("party_nicks", "wPartyMonNicks", "party_nicknames"),
            "party_ots": ("party_ots", "wPartyMonOT", "party_ot_names"),
            "in_battle": ("in_battle", "wIsInBattle", "battle_mode",
                          "wBattleMode"),
            "enemy_mon": ("enemy_mon", "wEnemyMon", "enemy_mon_data"),
            "player_name": ("player_name", "wPlayerName"),
            "trainer_id": ("trainer_id", "wPlayerID"),
            "money": ("money", "wMoney", "wPlayerMoney"),
            "coins": ("coins", "wCoins"),
            "badges": ("badges", "wObtainedBadges", "wJohtoBadges"),
            "map_no": ("map_no", "wCurMap", "map_number", "wMapNumber"),
            "map_group": ("map_group", "wMapGroup"),
            "coords_xy": ("coords", "coords_xy", "wYCoord", "player_coords"),
            "repel": ("repel", "wRepelRemainingSteps", "repel_steps"),
            "time_of_day": ("time_of_day", "wTimeOfDay"),
            "dex_seen": ("dex_seen", "wPokedexSeen"),
            "dex_owned": ("dex_owned", "wPokedexOwned", "dex_caught"),
            "egg_flag": ("egg_flag", "wDaycareEggMon", "egg_ready"),
        }
        for our, keys in amap.items():
            for k in keys:
                if k in g:
                    try:
                        A[our] = linear(g[k])
                        break
                    except ValueError:
                        pass
        for extra in ("badges_len", "dex_flag_bytes"):
            if extra in g:
                prof[extra] = hx(g[extra])
        if era == 1:
            prof["money_bcd"] = True
            prof["coins_bcd"] = True
        out[f"{gname}_us"] = prof
    return out


def main():
    src = sys.argv[1]
    profiles = {}
    meta = {"sources": {}}
    for name, fn in (("gen12", gen12_profiles), ("gen3", gen3_profiles),
                     ("gen45", gen45_profiles)):
        p = os.path.join(src, f"ramdata-{name}.json")
        if not os.path.exists(p):
            print(f"SKIP {name}: {p} missing")
            continue
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        got = fn(d)
        profiles.update(got)
        meta["sources"][name] = d.get("sources", [])
        print(f"{name}: {len(got)} profiles: {', '.join(got)}")

    # gen1 internal index map rides into species_maps.json
    g12p = os.path.join(src, "ramdata-gen12.json")
    g3p = os.path.join(src, "ramdata-gen3.json")
    smaps = {}
    if os.path.exists(g12p):
        with open(g12p, encoding="utf-8") as f:
            d = json.load(f)
        m = d.get("gen1_index_to_dex")
        if isinstance(m, list):
            smaps["gen1_to_dex"] = {str(i + 1): v for i, v in enumerate(m)}
        elif isinstance(m, dict):
            smaps["gen1_to_dex"] = m
    if os.path.exists(g3p):
        with open(g3p, encoding="utf-8") as f:
            d = json.load(f)
        m = d["structs"].get("species_internal_to_national_dex_map")
        if isinstance(m, dict):
            tbl = m.get("map_internal_id_to_national_dex")
            if isinstance(tbl, list):
                smaps["gen3_to_dex"] = {str(i): v for i, v in enumerate(tbl)
                                        if i > 0 and v}
            else:
                smaps["gen3_to_dex"] = {str(k): v for k, v in m.items()
                                        if str(k).isdigit()}
    if smaps:
        sp = os.path.join(os.path.dirname(OUT), "species_maps.json")
        with open(sp, "w", encoding="utf-8") as f:
            json.dump(smaps, f, separators=(",", ":"))
        print(f"species_maps.json: gen1={len(smaps.get('gen1_to_dex', {}))} "
              f"gen3={len(smaps.get('gen3_to_dex', {}))}")

    reg = {
        "meta": meta,
        "profiles": profiles,
        "ra_crc32": {},
        "ra_name": [
            ["pokemon - red", "red_blue_us"], ["pokemon - blue", "red_blue_us"],
            ["pokemon - yellow", "yellow_us"],
            ["pokemon - gold", "gold_silver_us"],
            ["pokemon - silver", "gold_silver_us"],
            ["pokemon - crystal", "crystal_us"],
            ["pokemon - ruby", "ruby_sapphire_us"],
            ["pokemon - sapphire", "ruby_sapphire_us"],
            ["pokemon - emerald", "emerald_us"],
            ["pokemon - firered", "firered_leafgreen_us"],
            ["pokemon - leafgreen", "firered_leafgreen_us"],
        ],
        "ds_gamecode": {},
        "ds_name": [
            ["diamond", "diamond_us"], ["pearl", "pearl_us"],
            ["platinum", "platinum_us"], ["heartgold", "heartgold_us"],
            ["soulsilver", "soulsilver_us"], ["black 2", "black2_us"],
            ["white 2", "white2_us"], ["black", "black_us"],
            ["white", "white_us"],
        ],
    }
    # alias family profiles to per-name ids used by ra_name/scanner
    alias = {"ruby_us": "ruby_sapphire_us", "sapphire_us": "ruby_sapphire_us",
             "firered_us": "firered_leafgreen_us",
             "leafgreen_us": "firered_leafgreen_us"}
    for a, real in alias.items():
        if real in profiles and a not in profiles:
            profiles[a] = dict(profiles[real])
    for pid, prof in profiles.items():
        gc = prof.pop("nds_gamecode", None)
        if gc:
            reg["ds_gamecode"][gc] = pid
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(reg, f, indent=1)
    print(f"wrote {OUT} ({os.path.getsize(OUT):,} bytes, "
          f"{len(profiles)} profiles)")


if __name__ == "__main__":
    main()
