#!/usr/bin/env python3
"""Poketch static data + game math (era-aware, pure functions, no I/O past load).

Data files (baked by tools/pokedeck_bake_data.py):
  data/species.json data/typechart.json data/moves.json data/learnsets.json
"""
import json
import os

_DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
_cache = {}

NATURES = ["Hardy", "Lonely", "Brave", "Adamant", "Naughty", "Bold", "Docile",
           "Relaxed", "Impish", "Lax", "Timid", "Hasty", "Serious", "Jolly",
           "Naive", "Modest", "Mild", "Quiet", "Bashful", "Rash", "Calm",
           "Gentle", "Sassy", "Careful", "Quirky"]
# nature -> (+stat, -stat) indexes into [atk, def, spe, spa, spd] (gen3+ order)
HP_TYPES = ["fighting", "flying", "poison", "ground", "rock", "bug", "ghost",
            "steel", "fire", "water", "grass", "electric", "psychic", "ice",
            "dragon", "dark"]


def _load(name):
    if name not in _cache:
        with open(os.path.join(_DATA, name + ".json"), encoding="utf-8") as f:
            _cache[name] = json.load(f)
    return _cache[name]


def fmt_ago(seconds):
    """Compact relative time for LOG rows -> "12s"/"5m"/"3h"/"2d". The log
    persists per ROM now, so entries can be hours or days old."""
    s = max(0, int(seconds))
    if s < 90:
        return "%ds" % s
    if s < 5400:
        return "%dm" % (s // 60)
    if s < 129600:
        return "%dh" % (s // 3600)
    return "%dd" % (s // 86400)


def species(dex):
    return _load("species").get(str(dex))


def species_name(dex):
    s = species(dex)
    return s["name"] if s else f"#{dex}"


def dex_state(dex, owned_bits, seen_bits):
    """-> 'caught' | 'seen' | 'new' | None for a national-dex number, from the
    save's raw dex bitfields (bit (dex-1); gen3 dex flags are national-indexed).
    None when we have no dex data at all (don't draw a marker then)."""
    if not dex or dex < 1 or (not owned_bits and not seen_bits):
        return None
    i, bit = (dex - 1) >> 3, (dex - 1) & 7
    if owned_bits and i < len(owned_bits) and owned_bits[i] & (1 << bit):
        return "caught"
    if seen_bits and i < len(seen_bits) and seen_bits[i] & (1 << bit):
        return "seen"
    return "new"


def species_types(dex, era):
    s = species(dex)
    if not s:
        return []
    if era == 1:
        return s.get("types_gen1", s.get("types_pre6", s["types"]))
    if era < 6:
        return s.get("types_pre6", s["types"])
    return s["types"]


def move(mid):
    return _load("moves").get(str(mid))


def move_name(mid):
    m = move(mid)
    return m["name"] if m else (f"Move {mid}" if mid else "--")


def learnset(dex, era):
    return _load("learnsets").get(str(era), {}).get(str(dex), [])


def next_moves(dex, era, level, count=3):
    """Upcoming level-up moves after `level` -> [(lvl, move_id)]."""
    return [(l, m) for l, m in learnset(dex, era) if l > level][:count]


def type_multiplier(attack_type, defender_types, era):
    chart = _load("typechart")["1" if era == 1 else ("2-5" if era < 6 else "6+")]
    row = chart.get(attack_type)
    if not row:
        return 1.0
    mult = 1.0
    for t in defender_types:
        mult *= row.get(t, 1.0)
    return mult


# --- identity math ----------------------------------------------------------

def shiny_gen2(dvs16):
    """dvs16 = the 2-byte DV word (atk<<12 | def<<8 | spe<<4 | spc)."""
    atk = (dvs16 >> 12) & 0xF
    dfn = (dvs16 >> 8) & 0xF
    spe = (dvs16 >> 4) & 0xF
    spc = dvs16 & 0xF
    return dfn == 10 and spe == 10 and spc == 10 and atk in (2, 3, 6, 7, 10, 11, 14, 15)


def shiny_gen3plus(pid, tid, sid):
    return (tid ^ sid ^ (pid >> 16) ^ (pid & 0xFFFF)) < 8


def gender_gen2(dvs16, gender_rate):
    """gender_rate: veekun female-eighths (-1 genderless, 0 male-only, 8 female-only)."""
    if gender_rate < 0:
        return ""
    if gender_rate == 0:
        return "M"
    if gender_rate == 8:
        return "F"
    atk = (dvs16 >> 12) & 0xF
    thresh = {1: 2, 2: 4, 4: 8, 6: 12}.get(gender_rate, 8)
    return "F" if atk < thresh else "M"


def gender_gen3plus(pid, gender_rate):
    if gender_rate < 0:
        return ""
    if gender_rate == 0:
        return "M"
    if gender_rate == 8:
        return "F"
    thresh = {1: 31, 2: 63, 4: 127, 6: 191}.get(gender_rate, 127)
    return "F" if (pid & 0xFF) < thresh else "M"


def nature_of(pid):
    return NATURES[pid % 25]


def dvs_unpack(dvs16):
    """gen1/2 DV word -> dict incl. derived HP DV."""
    atk = (dvs16 >> 12) & 0xF
    dfn = (dvs16 >> 8) & 0xF
    spe = (dvs16 >> 4) & 0xF
    spc = dvs16 & 0xF
    hp = ((atk & 1) << 3) | ((dfn & 1) << 2) | ((spe & 1) << 1) | (spc & 1)
    return {"hp": hp, "atk": atk, "def": dfn, "spe": spe, "spa": spc, "spd": spc}


def ivs_unpack(iv32):
    """gen3+ packed IV word (5 bits each: hp,atk,def,spe,spa,spd)."""
    return {"hp": iv32 & 31, "atk": (iv32 >> 5) & 31, "def": (iv32 >> 10) & 31,
            "spe": (iv32 >> 15) & 31, "spa": (iv32 >> 20) & 31,
            "spd": (iv32 >> 25) & 31,
            "egg": bool(iv32 & (1 << 30)), "ability_bit": (iv32 >> 31) & 1}


def hidden_power_gen2(dvs16):
    atk = (dvs16 >> 12) & 0xF
    dfn = (dvs16 >> 8) & 0xF
    spe = (dvs16 >> 4) & 0xF
    spc = dvs16 & 0xF
    type_idx = 4 * (atk & 3) + (dfn & 3)
    power = (5 * ((spc >> 3) + 2 * (spe >> 3) + 4 * (dfn >> 3) + 8 * (atk >> 3))
             + (spc & 3)) // 2 + 31
    return HP_TYPES[type_idx], power


def hidden_power_gen3plus(ivs):
    order = ["hp", "atk", "def", "spe", "spa", "spd"]
    t = sum(((ivs[k] & 1) << i) for i, k in enumerate(order))
    p = sum((((ivs[k] >> 1) & 1) << i) for i, k in enumerate(order))
    return HP_TYPES[t * 15 // 63], p * 40 // 63 + 30


def iv_judge(total, era):
    """Judge-style verdict for a DV/IV total. era<3 max=60 (4x15), else 186."""
    mx = 60 if era < 3 else 186
    pct = total / mx
    if pct >= 0.90:
        return "Outstanding"
    if pct >= 0.75:
        return "Very good"
    if pct >= 0.55:
        return "Above average"
    if pct >= 0.35:
        return "Decent"
    return "Rough"


# --- catch odds -------------------------------------------------------------

_STATUS_G12 = {"slp": 25, "frz": 25, "par": 12, "brn": 12, "psn": 12}
_STATUS_G3 = {"slp": 2.0, "frz": 2.0, "par": 1.5, "brn": 1.5, "psn": 1.5}
_STATUS_G5 = {"slp": 2.5, "frz": 2.5, "par": 1.5, "brn": 1.5, "psn": 1.5}


def catch_chance(era, rate, max_hp, cur_hp, status="", ball=1.0):
    """Approximate catch probability (0..1) for a plain ball_mult throw.

    era 1: RBY algorithm approximated (ball=poke ball).
    era 2: GSC simplified (status bonus flat adds).
    era 3/4: standard modified catch rate + 4-shake check.
    era 5: same shape with 2.5x sleep and >=1 floor kept.
    """
    max_hp = max(1, max_hp)
    cur_hp = max(1, min(cur_hp, max_hp))
    if era == 1:
        # P(catch) ~ (status term) + rate window; classic RBY approximation
        s = {"slp": 25, "frz": 25, "par": 12, "brn": 12, "psn": 12}.get(status, 0)
        p_status = s / 256.0
        f = min(255, (max_hp * 255 // 12) // max(1, cur_hp // 4))
        p_rate = max(0.0, (min(rate, 255) + 1) / 256.0) * ((f + 1) / 256.0)
        return min(1.0, p_status + (1 - p_status) * p_rate)
    if era == 2:
        s = _STATUS_G12.get(status, 0)
        a = max(1, min(255, (3 * max_hp - 2 * cur_hp) * rate * int(ball) //
                       max(1, 3 * max_hp)) + s)
        return min(1.0, a / 256.0)
    bonus = (_STATUS_G5 if era >= 5 else _STATUS_G3).get(status, 1.0)
    a = (3 * max_hp - 2 * cur_hp) * rate * ball / (3 * max_hp) * bonus
    if a >= 255:
        return 1.0
    if a <= 0:
        return 0.0
    b = 1048560 / (int((16711680 / a) ** 0.5) ** 0.5 or 1)
    return min(1.0, (b / 65536.0) ** 4)


def catch_pct(era, dex, max_hp, cur_hp, status=""):
    s = species(dex)
    if not s:
        return None
    return round(100 * catch_chance(era, s.get("capture_rate", 45),
                                    max_hp, cur_hp, status), 1)


# --- gen 1 / gen 3 internal species index maps (loaded from data) -----------

def gen1_to_dex(internal):
    m = _load("species_maps").get("gen1_to_dex", {})
    return m.get(str(internal), 0)


def gen3_to_dex(internal):
    """Gen 3 internal ids: 1-251 match national; 277+ are Hoenn (offset 25 gap)."""
    if internal <= 251:
        return internal
    m = _load("species_maps").get("gen3_to_dex", {})
    return m.get(str(internal), 0)
