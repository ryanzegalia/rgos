#!/usr/bin/env python3
"""Bake Poketch static data from veekun pokedex CSVs.

Inputs:  a directory of veekun CSVs (pokemon.csv, pokemon_species.csv,
         pokemon_types.csv, pokemon_stats.csv, type_efficacy.csv, types.csv,
         moves.csv, pokemon_moves.csv, version_groups.csv)
Outputs: storage/lowerdeck/pokedeck/data/species.json     (dex 1..905)
         storage/lowerdeck/pokedeck/data/typechart.json   (per-era matrices)
         storage/lowerdeck/pokedeck/data/moves.json       (id -> name/type/power/pp)
         storage/lowerdeck/pokedeck/data/learnsets.json   (per era: dex -> [[lvl, move_id], ...])

Era model: era keys "1","2","3","4","5" (game generations we read live).
Types are era-corrected: fairy did not exist before gen 6 (retcon list below),
steel/dark did not exist in gen 1 (Magnemite line was pure electric).

Usage: python tools/poketch_bake_data.py <veekun_csv_dir>
"""
import csv
import json
import os
import sys

MAX_DEX = 905          # palpark art bundle coverage (icons/<kind>/<dex>.png)
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                       "storage", "lowerdeck", "poketch", "data")

# version_group id -> era (veekun version_groups.csv ids are stable)
VG_ERA = {1: "1", 2: "1",            # red-blue, yellow
          3: "2", 4: "2",            # gold-silver, crystal
          5: "3", 6: "3", 7: "3",    # ruby-sapphire, emerald, firered-leafgreen
          8: "4", 9: "4", 10: "4",   # diamond-pearl, platinum, heartgold-soulsilver
          11: "5", 14: "5"}          # black-white, black2-white2
LEVEL_UP_METHOD = 1

# Pre-gen-6 fairy retcons: dex -> types as they were in gen 1-5.
PRE_FAIRY = {
    35: ["normal"], 36: ["normal"], 39: ["normal"], 40: ["normal"],
    122: ["psychic"], 173: ["normal"], 174: ["normal"], 175: ["normal"],
    176: ["normal", "flying"], 183: ["water"], 184: ["water"],
    209: ["normal"], 210: ["normal"], 280: ["psychic"], 281: ["psychic"],
    282: ["psychic"], 298: ["normal"], 303: ["steel", "psychic"],
    439: ["psychic"], 468: ["normal", "flying"], 546: ["grass"],
    547: ["grass"], 594: ["water"], 682: [], 683: [],
}
# Gen 1: steel/dark don't exist. Species whose gen-1 types differ from gen-2-5.
GEN1_OVERRIDE = {81: ["electric"], 82: ["electric"]}


def read_csv(d, name):
    with open(os.path.join(d, name), newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def title(ident):
    """veekun identifier -> display name (nidoran-f -> Nidoran F, mr-mime -> Mr. Mime)."""
    special = {"nidoran-f": "Nidoran♀", "nidoran-m": "Nidoran♂",
               "mr-mime": "Mr. Mime", "mime-jr": "Mime Jr.",
               "farfetchd": "Farfetch'd", "ho-oh": "Ho-Oh",
               "porygon-z": "Porygon-Z", "type-null": "Type: Null",
               "jangmo-o": "Jangmo-o", "hakamo-o": "Hakamo-o", "kommo-o": "Kommo-o",
               "tapu-koko": "Tapu Koko", "tapu-lele": "Tapu Lele",
               "tapu-bulu": "Tapu Bulu", "tapu-fini": "Tapu Fini",
               "mr-rime": "Mr. Rime", "sirfetchd": "Sirfetch'd",
               "great-tusk": "Great Tusk", "flutter-mane": "Flutter Mane"}
    if ident in special:
        return special[ident]
    return " ".join(w.capitalize() for w in ident.split("-"))


def main():
    if len(sys.argv) < 2:
        sys.exit("usage: poketch_bake_data.py <veekun_csv_dir>")
    d = sys.argv[1]
    os.makedirs(OUT_DIR, exist_ok=True)

    types_rows = read_csv(d, "types.csv")
    type_name = {int(r["id"]): r["identifier"] for r in types_rows
                 if int(r["id"]) < 100}   # 100xx = shadow/unknown
    growth_names = {1: "slow", 2: "medium", 3: "fast", 4: "medium-slow",
                    5: "erratic", 6: "fluctuating"}

    # --- species ---------------------------------------------------------
    species_meta = {}
    for r in read_csv(d, "pokemon_species.csv"):
        sid = int(r["id"])
        if sid > MAX_DEX:
            continue
        species_meta[sid] = {
            "name": title(r["identifier"]),
            "capture_rate": int(r["capture_rate"] or 0),
            "growth": growth_names.get(int(r["growth_rate_id"] or 2), "medium"),
            "gender_rate": int(r["gender_rate"] or -1),   # -1 genderless, else female eighths
            "hatch_counter": int(r["hatch_counter"] or 0),
        }
    default_pokemon = {}   # species_id -> pokemon_id of the default form
    for r in read_csv(d, "pokemon.csv"):
        if r["is_default"] == "1":
            sid = int(r["species_id"])
            if sid in species_meta:
                default_pokemon[sid] = int(r["id"])
                species_meta[sid]["base_exp"] = int(r["base_experience"] or 0)
    pid_to_sid = {v: k for k, v in default_pokemon.items()}

    ptypes = {}
    for r in read_csv(d, "pokemon_types.csv"):
        pid = int(r["pokemon_id"])
        if pid in pid_to_sid:
            ptypes.setdefault(pid_to_sid[pid], []).append(
                (int(r["slot"]), type_name[int(r["type_id"])]))
    stats_order = {1: "hp", 2: "atk", 3: "def", 4: "spa", 5: "spd", 6: "spe"}
    pstats = {}
    for r in read_csv(d, "pokemon_stats.csv"):
        pid = int(r["pokemon_id"])
        if pid in pid_to_sid and int(r["stat_id"]) in stats_order:
            pstats.setdefault(pid_to_sid[pid], {})[stats_order[int(r["stat_id"])]] = \
                int(r["base_stat"])

    species = {}
    for sid, meta in sorted(species_meta.items()):
        cur = [t for _, t in sorted(ptypes.get(sid, []))]
        e25 = PRE_FAIRY.get(sid, cur)
        e1 = GEN1_OVERRIDE.get(sid, e25)
        entry = dict(meta)
        entry["types"] = cur
        if e25 != cur:
            entry["types_pre6"] = e25
        if e1 != e25:
            entry["types_gen1"] = e1
        entry["stats"] = pstats.get(sid, {})
        species[str(sid)] = entry

    # --- type chart -------------------------------------------------------
    # veekun matrix is current-gen; derive eras backwards.
    eff = {}
    for r in read_csv(d, "type_efficacy.csv"):
        a, b = int(r["damage_type_id"]), int(r["target_type_id"])
        if a in type_name and b in type_name:
            eff[(type_name[a], type_name[b])] = int(r["damage_factor"]) / 100.0

    def chart_for(era):
        gone = {"fairy"} if era < 6 else set()
        if era == 1:
            gone |= {"dark", "steel"}
        c = {}
        for (a, b), f in eff.items():
            if a in gone or b in gone:
                continue
            c.setdefault(a, {})[b] = f
        if era == 1:
            c["bug"]["poison"] = 2.0
            c["poison"]["bug"] = 2.0
            c["ghost"]["psychic"] = 0.0
            c["ice"]["fire"] = 1.0
        elif era < 6:
            c["ghost"]["steel"] = 0.5
            c["dark"]["steel"] = 0.5
        return c

    typechart = {"1": chart_for(1), "2-5": chart_for(2), "6+": chart_for(6)}

    # --- moves ------------------------------------------------------------
    moves = {}
    for r in read_csv(d, "moves.csv"):
        mid = int(r["id"])
        if mid >= 10000:
            continue
        moves[str(mid)] = {
            "name": title(r["identifier"]),
            "type": type_name.get(int(r["type_id"] or 1), "normal"),
            "power": int(r["power"]) if r["power"] else 0,
            "pp": int(r["pp"]) if r["pp"] else 0,
            "class": {1: "status", 2: "phys", 3: "spec"}.get(
                int(r["damage_class_id"] or 1), "status"),
        }

    # --- learnsets (level-up only, eras 1-5) ------------------------------
    learn = {e: {} for e in ("1", "2", "3", "4", "5")}
    for r in read_csv(d, "pokemon_moves.csv"):
        vg = int(r["version_group_id"])
        era = VG_ERA.get(vg)
        if era is None or int(r["pokemon_move_method_id"]) != LEVEL_UP_METHOD:
            continue
        pid = int(r["pokemon_id"])
        if pid not in pid_to_sid:
            continue
        sid = str(pid_to_sid[pid])
        lvl = int(r["level"] or 0)
        mid = int(r["move_id"])
        learn[era].setdefault(sid, [])
        if [lvl, mid] not in learn[era][sid]:
            learn[era][sid].append([lvl, mid])
    for era in learn:
        for sid in learn[era]:
            learn[era][sid].sort()

    def dump(name, obj):
        p = os.path.join(OUT_DIR, name)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(obj, f, separators=(",", ":"))
        print(f"{name}: {os.path.getsize(p):,} bytes")

    dump("species.json", species)
    dump("typechart.json", typechart)
    dump("moves.json", moves)
    dump("learnsets.json", learn)
    print(f"species: {len(species)}  moves: {len(moves)}  "
          f"learnset species per era: "
          + ", ".join(f"g{e}={len(v)}" for e, v in learn.items()))


if __name__ == "__main__":
    main()
