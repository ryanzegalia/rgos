# SPDX-License-Identifier: GPL-2.0-or-later
# POKETCH skin engine -- era-authentic "device" chrome for the pkmn deck page.
#
# Principle (2026-07-16): ALL games get ALL features. Skins are costumes,
# never capability tiers, and are user-selectable (default "auto" = the era's
# own device). Sprite art comes from a per-ROM cache built by
# tools/poketch_extract_gen3.py from the USER'S OWN ROM -- nothing shipped.
#
# Cache layout (built on device, keyed gamecode-crc32 so hacks never clobber
# the vanilla game's cache):
#   /storage/poketch/skins/<GAME>-<crc8>/manifest.json   (internal_to_dex, ids)
#   /storage/poketch/skins/<GAME>-<crc8>/front/<internal>.png   64x64 RGBA
#   /storage/poketch/skins/<GAME>-<crc8>/shiny/<internal>.png
#   /storage/poketch/skins/<GAME>-<crc8>/palettes.json   (16-color lists)
# Pref file: /storage/poketch/skin.json {"mode": "auto" | "deck"}

import ctypes
import json
import os

import sdl2 as sdl

SKINS_ROOT = "/storage/poketch/skins"
PREF_PATH = "/storage/poketch/skin.json"
_E = chr(0xE9)

# Era device chrome. bezel = outer ring, plate = button/label chrome,
# accent = active elements, screen = content backdrop behind the views.
ERA_STYLES = {
    1: {"label": "POK" + _E + "DEX", "bezel": (168, 28, 36),
        "plate": (120, 18, 26), "accent": (196, 30, 30),
        "screen": (26, 30, 26), "lit": (250, 210, 60)},
    2: {"label": "POK" + _E + "GEAR", "bezel": (192, 60, 40),
        "plate": (140, 40, 28), "accent": (222, 120, 40),
        "screen": (24, 28, 32), "lit": (120, 220, 180)},
    3: {"label": "POK" + _E + "NAV", "bezel": (176, 40, 32),
        "plate": (126, 26, 22), "accent": (230, 150, 40),
        "screen": (18, 24, 34), "lit": (110, 200, 230)},
    4: {"label": "POK" + _E + "TCH", "bezel": (60, 66, 78),
        "plate": (40, 44, 54), "accent": (196, 30, 30),
        "screen": (150, 185, 140), "lit": (44, 56, 44),
        "lcd": True},   # mint LCD: dark ink on light screen accents
    5: {"label": "C-GEAR", "bezel": (28, 30, 36),
        "plate": (44, 48, 58), "accent": (60, 180, 220),
        "screen": (16, 18, 24), "lit": (60, 180, 220)},
}

BEZEL_T = 14        # ring thickness
RAIL_W = 46         # right-hand physical-button rail (Poketch pattern)


def _load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None


class Skin:
    """One resolved costume: era chrome + optional per-ROM sprite cache."""

    def __init__(self, era, cache_dir=None):
        self.era = era
        self.style = ERA_STYLES.get(era) or ERA_STYLES[4]
        self.cache_dir = cache_dir
        self._dex2int = {}
        if cache_dir:
            man = _load_json(os.path.join(cache_dir, "manifest.json")) or {}
            for internal, dex in (man.get("internal_to_dex") or {}).items():
                self._dex2int.setdefault(int(dex), int(internal))

    @property
    def has_sprites(self):
        return bool(self._dex2int)

    def sprite_path(self, dex, shiny=False):
        internal = self._dex2int.get(int(dex))
        if internal is None or not self.cache_dir:
            return None
        p = os.path.join(self.cache_dir, "shiny" if shiny else "front",
                         "%d.png" % internal)
        return p if os.path.isfile(p) else None


class SkinManager:
    """Indexes extracted caches, resolves the active skin, owns sprite textures."""

    def __init__(self, renderer):
        self.renderer = renderer
        self._index = None            # [{dir, gamecode, crc32}]
        # ALWAYS "auto": the skin IS the running game's own device/assets
        # (2026-07-18 -- the SKIN toggle button was removed; the old pref
        # file is ignored so a stale "deck" pref can't strip the costume)
        self._pref = "auto"
        self._resolved = {}           # (romkey, era, pref) -> Skin
        self._sprite_tex = {}         # (cache_dir, dex, shiny) -> tex entry|None

    # ------------------------------------------------------------- prefs ---

    @property
    def mode(self):
        return self._pref

    def cycle_mode(self):
        """auto (era device) <-> deck (plain). Persisted."""
        self._pref = "deck" if self._pref == "auto" else "auto"
        try:
            os.makedirs(os.path.dirname(PREF_PATH), exist_ok=True)
            with open(PREF_PATH, "w") as f:
                json.dump({"mode": self._pref}, f)
        except OSError:
            pass
        return self._pref

    # ------------------------------------------------------------ resolve --

    def _scan(self):
        # mtime-aware: a cache extracted AFTER the catalog started must still
        # be discovered (extraction runs on-device, possibly mid-session)
        try:
            mtime = os.stat(SKINS_ROOT).st_mtime
        except OSError:
            mtime = 0
        if self._index is not None and mtime == getattr(self, "_scan_mtime", -1):
            return self._index
        idx = []
        try:
            for d in os.listdir(SKINS_ROOT):
                man = _load_json(os.path.join(SKINS_ROOT, d, "manifest.json"))
                if man:
                    idx.append({"dir": os.path.join(SKINS_ROOT, d),
                                "gamecode": (man.get("gamecode") or "").upper(),
                                "crc32": (man.get("crc32") or "").lower()})
        except OSError:
            pass
        if idx != (self._index or []):
            self._resolved = {}
        self._index = idx
        self._scan_mtime = mtime
        return idx

    def resolve(self, era, rom_key):
        """rom_key = {"crc": <8 hex or ''>, "gamecode": <4 chars or ''>}."""
        rk = (rom_key or {}).get("crc", ""), (rom_key or {}).get("gamecode", "")
        idx = self._scan()          # first: mtime check may invalidate _resolved
        key = (rk, era, self._pref)
        skin = self._resolved.get(key)
        if skin is not None:
            return skin
        cache = None
        if self._pref != "deck":
            crc, gamecode = rk
            for ent in idx:
                if crc and ent["crc32"] == crc:
                    cache = ent["dir"]
                    break
            if cache is None and gamecode:
                for ent in idx:
                    if ent["gamecode"] == gamecode.upper():
                        cache = ent["dir"]
                        break
        skin = Skin(era, cache)
        self._resolved[key] = skin
        return skin

    def invalidate(self):
        self._index = None
        self._resolved = {}

    # ------------------------------------------------------------ sprites --

    def sprite(self, skin, dex, shiny=False):
        """SDL texture entry (tex, w, h) from the per-ROM cache, or None."""
        if not skin or not skin.cache_dir:
            return None
        key = (skin.cache_dir, int(dex), bool(shiny))
        if key in self._sprite_tex:
            return self._sprite_tex[key]
        ent = None
        path = skin.sprite_path(dex, shiny)
        if path:
            surf = sdl.IMG_Load(path.encode("utf-8"))
            if surf:
                try:
                    tex = sdl.CreateTextureFromSurface(self.renderer, surf)
                    if tex:
                        ent = (tex, surf.contents.w, surf.contents.h)
                finally:
                    sdl.FreeSurface(surf)
        self._sprite_tex[key] = ent
        return ent

    # -------------------------------------------------------------- chrome --

    def draw_bezel(self, th, renderer, rect, skin, blit_c, size_meta,
                   btn_actions=None):
        """Device ring + label plate + two physical side buttons (Poketch
        pattern: top cycles back, bottom cycles forward). Returns
        (inner_rect, hit_list). hit_list entries: (x, y, w, h, action)."""
        x0, y0, w, h = rect
        st = skin.style
        hits = []

        def fill(x, y, fw, fh, color, alpha=255):
            sdl.SetRenderDrawColor(renderer, color[0], color[1], color[2], alpha)
            r = sdl.Rect(int(x), int(y), int(fw), int(fh))
            sdl.RenderFillRect(renderer, ctypes.byref(r))

        # ring
        fill(x0, y0, w, BEZEL_T, st["bezel"])
        fill(x0, y0 + h - BEZEL_T, w, BEZEL_T, st["bezel"])
        fill(x0, y0, BEZEL_T, h, st["bezel"])
        fill(x0 + w - BEZEL_T - RAIL_W, y0, BEZEL_T + RAIL_W, h, st["bezel"])
        # button rail
        rail_x = x0 + w - RAIL_W - BEZEL_T // 2
        by = y0 + h // 2 - 64
        for i, (glyph, action) in enumerate(
                (("-", ("viewstep", -1)), ("+", ("viewstep", 1)))):
            byy = by + i * 72
            th.pill(rail_x, byy, RAIL_W - 8, 56, fill=st["plate"], alpha=255,
                    gloss=True)
            blit_c(glyph, size_meta + 6, st["lit"], rail_x + (RAIL_W - 8) // 2,
                   byy + 16)
            hits.append((rail_x, byy, RAIL_W - 8, 56,
                         action if btn_actions is None else btn_actions[i]))
        inner = (x0 + BEZEL_T, y0 + BEZEL_T,
                 w - BEZEL_T * 2 - RAIL_W, h - BEZEL_T * 2)
        fill(inner[0], inner[1], inner[2], inner[3], st["screen"])
        return inner, hits
