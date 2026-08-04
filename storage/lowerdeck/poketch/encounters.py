#!/usr/bin/env python3
"""Poketch area encounters -- what lives in THIS route's grass/water.

Reads encounters.json out of the per-ROM skin cache (written by
tools/poketch_extract_gen3.py from the user's own ROM -- the encounter
tables are discovered structurally, so ROM hacks show their OWN edited
wild lists for free). Aggregates the fixed gen3 slot machine into
per-species odds the deck can draw:

  land slots (12):  20 20 10 10 10 10 5 5 4 4 1 1  (%)
  water/rock (5):   60 30 5 4 1
  fishing (10):     old 70/30 - good 60/20/20 - super 40/40/15/4/1

Species in the JSON are INTERNAL ids; the cache manifest's internal_to_dex
maps them to national dex for art + names. No cache / no map entry -> None,
and the deck just says there's nothing to show. Pure info, read-only.
"""
import json
import os

LAND_PCT = (20, 20, 10, 10, 10, 10, 5, 5, 4, 4, 1, 1)
WATER_PCT = (60, 30, 5, 4, 1)
ROCK_PCT = (60, 30, 5, 4, 1)
# fishing slots 0-1 old rod / 2-4 good rod / 5-9 super rod. The three rods are
# separate 100% machines, so summing across them double-counts -- each rod is
# aggregated on its own; "mons" stays the SUPER rod (complete endgame list)
# so existing consumers keep working, and "rods" carries all three tiers.
FISH_RODS = (("old", 0, (70, 30)),
             ("good", 2, (60, 20, 20)),
             ("super", 5, (40, 40, 15, 4, 1)))

KIND_PCT = {"land": LAND_PCT, "water": WATER_PCT, "rock": ROCK_PCT}


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


class AreaIndex:
    """One ROM's encounter tables, aggregated + cached per map."""

    def __init__(self, cache_dir):
        self.ok = False
        self._maps = {}
        self._int2dex = {}
        self._agg = {}                   # "g.n" -> aggregated dict | None
        if not cache_dir:
            return
        enc = _load_json(os.path.join(cache_dir, "encounters.json"))
        man = _load_json(os.path.join(cache_dir, "manifest.json")) or {}
        if not enc or not enc.get("maps"):
            return
        self._maps = enc["maps"]
        for k, v in (man.get("internal_to_dex") or {}).items():
            self._int2dex[int(k)] = int(v)
        self.ok = True

    def _dex(self, internal):
        # vanilla gen3 internal 1..251 == national dex; the manifest map covers
        # the shuffled 252+ block (and hack dex edits) when it's present
        d = self._int2dex.get(int(internal))
        if d:
            return d
        return int(internal) if 1 <= int(internal) <= 251 else None

    def _agg_slots(self, slots, pct, info):
        """One slot machine -> per-species list sorted by odds desc:
        {"rate": r, "mons": [{"dex","min","max","pct"}]}."""
        by = {}
        for i, slot in enumerate(slots):
            if i >= len(pct):
                break
            try:
                mn, mx, species = int(slot[0]), int(slot[1]), int(slot[2])
            except (TypeError, ValueError, IndexError):
                continue
            dex = self._dex(species)
            if dex is None:
                continue
            e = by.get(dex)
            if e is None:
                by[dex] = {"dex": dex, "min": mn, "max": mx, "pct": pct[i]}
            else:
                e["min"] = min(e["min"], mn)
                e["max"] = max(e["max"], mx)
                e["pct"] += pct[i]
        mons = sorted(by.values(), key=lambda e: (-e["pct"], e["dex"]))
        return {"rate": int(info.get("rate", 0)), "mons": mons} if mons else None

    def _aggregate(self, kind, info):
        """{"rate": r, "slots": [[min,max,species],...]} -> aggregated dict.
        Fishing splits into the three rod machines (each its own 100%)."""
        slots = info.get("slots") or []
        if kind == "fish":
            rods = {}
            for name, s0, pct in FISH_RODS:
                agg = self._agg_slots(slots[s0:s0 + len(pct)], pct, info)
                if agg:
                    rods[name] = agg
            if not rods:
                return None
            out = dict(rods.get("super") or next(iter(rods.values())))
            out["rods"] = rods
            return out
        return self._agg_slots(slots, KIND_PCT[kind], info)

    def for_map(self, group, num):
        """Aggregated encounters for a map, or None (cached). Renderers list
        the roster via roster_sections() so fishing shows per-rod tiers."""
        if not self.ok or group is None or num is None:
            return None
        key = "%d.%d" % (group, num)
        if key in self._agg:
            return self._agg[key]
        raw = self._maps.get(key)
        out = None
        if raw:
            out = {"map": key}
            for kind in ("land", "water", "rock", "fish"):
                info = raw.get(kind)
                agg = self._aggregate(kind, info) if info else None
                if agg:
                    out[kind] = agg
            if len(out) == 1:            # nothing but the key
                out = None
        self._agg[key] = out
        return out


ROD_LABEL = (("old", "OLD ROD"), ("good", "GOOD ROD"), ("super", "SUPER ROD"))


def roster_sections(area):
    """The accordion section list both renderers draw: [(key, label, mons)].
    Keys are stable ("land", "water", "rock", "fish.old"...) so expand state
    survives redraws; fishing expands to one section per rod (separate 100%
    machines)."""
    secs = []
    for k, lab in (("land", "GRASS"), ("water", "SURF"),
                   ("fish", "FISH"), ("rock", "ROCK")):
        info = area.get(k)
        if not info:
            continue
        rods = info.get("rods") if k == "fish" else None
        if rods:
            for rn, rlab in ROD_LABEL:
                if rods.get(rn):
                    secs.append(("fish." + rn, rlab, rods[rn]["mons"]))
        else:
            secs.append((k, lab, info["mons"]))
    return secs
