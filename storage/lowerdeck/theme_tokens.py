# SPDX-License-Identifier: GPL-2.0-or-later
"""theme_tokens.py -- the lowerdeck design tokens + deck-theme loader, SDL-free.

Split out of theme.py so the cairo one-shot processes (osd_toast.py, ra_toast.py)
can share the SAME palette -- and follow the active deck -- without paying the
SDL/ctypes import that theme.py's rendering half needs. theme.py re-exports
everything here, so SDL consumers keep writing theme.T / theme.SYS_ACCENT.

Deck model: themes/<name>/deck.json holds PARTIAL overrides ("palette" -> T,
"accents" -> SYS_ACCENT, "type" -> TYPE, "params" -> PARAM). Every value is
validated; ANY failure leaves the stock look untouched -- a bad theme can never
brick the UI. themes/active names the applied deck; missing/empty/"lowerdeck"
= stock. Themes recolor tokens only: layout, chrome grammar and motion are not
theirs to change (that is what keeps every deck looking like firmware).
"""

from __future__ import annotations

import json
import os

# ---------------------------------------------------------------- tokens
# Colors are (r, g, b).

T = {
    # background ramp -- LIGHT chrome (browse/lists)
    "bg.edge":     (218, 214, 228),
    "bg.base":     (232, 228, 240),   # canvas (unchanged from the old BG)
    "bg.center":   (242, 240, 248),
    "header.bg":   (245, 243, 250),
    # background ramp -- DARK chrome (in-game hero)
    "ink.bg":      (15, 13, 20),
    "ink.bar":     (10, 9, 15),
    "ink.scrim":   (8, 7, 12),
    # surfaces
    "surface":     (255, 255, 255),
    "surface.dim": (214, 210, 224),
    "surface.ink": (36, 33, 47),
    "surface.ink.dim": (22, 20, 30),
    # ink (text) -- light chrome
    "ink0": (51, 51, 51),
    "ink1": (120, 120, 120),
    "ink2": (154, 148, 168),
    "ink.inv": (245, 243, 250),
    # ink -- dark chrome
    "dink0": (245, 243, 250),
    "dink1": (235, 232, 244),
    "dink2": (150, 146, 164),
    "dink3": (110, 105, 126),
    # accent (cyan -- the RESERVED focus/selection signal)
    "accent":      (68, 170, 238),
    "accent.deep": (42, 127, 184),
    "accent.lite": (143, 208, 247),
    "accent.glow": (113, 218, 255),
    # gold (earned / selected value)
    "gold.core": (255, 210, 59),
    "gold0": (200, 140, 30),
    "gold1": (245, 196, 90),
    "gold2": (255, 236, 170),
    "gold.pip": (212, 160, 36),
    # semantic
    "focus":   (68, 170, 238),
    "success": (120, 205, 130),
    "warn":    (240, 200, 120),
    "danger":  (226, 96, 96),
    "hairline": (62, 54, 48),      # paper-grammar ruled lines (palpark ledger/manifest rows)
    # dark-chrome furniture (keyboards, status strip, in-game chrome)
    "line.dark":  (61, 61, 76),    # hairline frames / meter tracks on dark chrome
    "field":      (26, 24, 36),    # input wells (prompt + guide-FIND query boxes)
    "key":        (40, 37, 54),    # keyboard key, special (space/delete/done)
    "key.dim":    (30, 28, 42),    # keyboard key, normal
    "key.ink":    (225, 222, 236), # key labels
    "dink1.dim":  (190, 186, 204), # bright-secondary on dark (identity chip, clock)
    "shadow.ink": (10, 8, 16),     # 1px text shadow under labels on colored bodies
    "shade":      (0, 0, 0),       # alpha scrims and hairline separators
    # semantic, LIGHT-chrome depth (voice result banner needs darker fills)
    "success.deep": (38, 140, 70),
    "danger.deep":  (150, 60, 60),
}

# console-mix bar palette (per-system segments in the activity calendar;
# single source shared by catalog._draw_system_mix and menu_splash)
MIX_BARS = [(196, 30, 30), (68, 170, 238), (120, 180, 90), (230, 170, 60),
            (160, 110, 200), (90, 170, 170), (200, 120, 160)]

# typography scale (dsi_font px; mono = LiberationMono for tabular numerals)
TYPE = {"title": 21, "header": 17, "body": 15, "label": 13, "meta": 11,
        "clock": 34, "stat": 13, "drop": 74, "rip": 150}

# spacing / radius scales
SP = {"xs": 4, "sm": 8, "md": 12, "lg": 16, "xl": 20, "xxl": 24, "page": 14}
R = {"sm": 6, "md": 12, "lg": 16, "xl": 24}

# per-system signature accents, keyed by the DEVICE's real es_systems slugs
# (design-doc table remapped: genesis->megadrive, sms->mastersystem,
#  pcecd->pcenginecd, atari->atari2600; +device-only systems added)
SYS_ACCENT = {
    "nes":          (226, 68, 68),    # #E24444 famicom red
    "snes":         (124, 95, 192),   # #7C5FC0 SFC purple
    "n64":          (47, 168, 79),    # #2FA84F N64 green
    "gb":           (139, 172, 15),   # #8BAC0F DMG pea green
    "gbc":          (26, 158, 152),   # teal (GBC shell family)
    "gba":          (91, 79, 199),    # #5B4FC7 AGB indigo
    "nds":          (63, 169, 224),   # #3FA9E0 DS blue
    "3ds":          (209, 75, 75),    # #D14B4B 3DS red
    "gamecube":     (107, 95, 168),   # #6B5FA8 GC indigo
    "psx":          (67, 88, 173),    # PS blue-indigo (lifted from #2B3A8F for tint headroom)
    "ps2":          (27, 111, 196),   # #1B6FC4 PS2 blue
    "psp":          (58, 110, 165),   # #3A6EA5 PSP steel blue
    "megadrive":    (30, 111, 196),   # #1E6FC4 sega blue
    "mastersystem": (192, 57, 43),    # #C0392B SMS red
    "dreamcast":    (232, 121, 43),   # #E8792B DC swirl orange
    "gamegear":     (42, 107, 176),   # #2A6BB0 GG blue
    "pcenginecd":   (232, 106, 28),   # #E86A1C PCE orange
    "ports":        (232, 144, 42),   # #E8902A ports amber
    "atari2600":    (200, 16, 46),    # #C8102E atari red
    "vectrex":      (64, 178, 230),   # vector cyan
    "virtualboy":   (223, 32, 46),    # VB red (obviously)
    "moonlight":    (129, 108, 232),  # moonlight purple
    "pc":           (72, 100, 214),   # DOS blue
    "dos":          (72, 100, 214),
    "arcade":       (209, 75, 122),   # #D14B7A
    "neogeo":       (224, 160, 32),   # #E0A020
    "segacd":       (30, 111, 196),
    "saturn":       (74, 74, 138),
    "wonderswan":   (30, 90, 168),
}

# Short display marks for the monogram tiles / cart-label stamps (the 2026-07-10
# identity redesign: contained corner-anchored marks instead of colored bars).
# Only exceptions live here -- anything unmapped falls back to UPPER()[:4], which
# already reads right for gb/gba/nes/n64/psx/ps2/mame/fds/ports/pico-8/...
SYS_MARK = {
    "atari2600":       "2600",
    "atari5200":       "5200",
    "atari7800":       "7800",
    "atarilynx":       "LYNX",
    "arcade":          "ARC",
    "coleco":          "CV",
    "colecovision":    "CV",
    "dreamcast":       "DC",
    "gamecube":        "GC",
    "gamegear":        "GG",
    "genesis":         "GEN",
    "intellivision":   "INTV",
    "mastersystem":    "SMS",
    "megadrive":       "MD",
    "moonlight":       "MOON",
    "neogeo":          "NEO",
    "odyssey":         "ODY",
    "pcengine":        "PCE",
    "pcenginecd":      "PCCD",
    "saturn":          "SAT",
    "sega32x":         "32X",
    "segacd":          "SCD",
    "supervision":     "SV",
    "vectrex":         "VEC",
    "virtualboy":      "VB",
    "wonderswan":      "WS",
    "wonderswancolor": "WSC",
}


def sys_mark(name):
    """The stamped 2-4 char console mark for a system's monogram tile / cart label."""
    return SYS_MARK.get(name) or (name or "?").upper()[:4]


def mix(a, b, t):
    """Linear blend of two rgb tuples."""
    return (int(a[0] + (b[0] - a[0]) * t),
            int(a[1] + (b[1] - a[1]) * t),
            int(a[2] + (b[2] - a[2]) * t))


def deep(c):
    """Gradient far corner: the accent pulled toward black."""
    return mix(c, (8, 6, 14), 0.30)


def lite(c):
    """Gradient near corner: the accent lifted toward white."""
    return mix(c, (255, 255, 255), 0.32)


# ---------------------------------------------------------------- deck themes

THEME_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "themes")
ACTIVE_DECK = "lowerdeck"
WALLPAPER = ""              # abs path to the active deck's wallpaper.png ("" = none)
WALLPAPER_TOP = ""          # top-screen wall: wallpaper-top.png, else wallpaper.png
LOGO_STYLE = "color"        # "color" | "bw" -- which logo variant set decks want

# scalar tunables a deck can override via deck.json "params" (floats, clamped 0..1).
# The default look keeps chrome QUIET so per-system color / wallpapers do the talking.
PARAM = {
    "channel.mute": 0.82,   # 0 = full-color channel cards, 1 = fully neutral mats
    "wallpaper.dim": 0.35,  # bg-colored scrim over a wallpaper (readability guard)
    "flood.mute": 0.45,     # softens the top-screen app-color flood (1 = no flood)
}


def _luma(c):
    """Rec.601 luminance 0..1 -- guard math, not colorimetry."""
    return (0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]) / 255.0


def on_color(c):
    """Ink that reads on an arbitrary fill: near-black on bright fills, bright on dark.
    Badge/chip text sitting ON an accent or scrim fill must use this, NOT ink.inv --
    decks flip ink.inv with their CHROME (dark deck -> dark ink.inv), not with the fill
    the text happens to sit on (dark accent + dark ink.inv = unreadable badges)."""
    return T["ink.bg"] if _luma(c) > 0.6 else T["dink0"]


def _rgb(v):
    """One deck color: [r, g, b] -> clamped tuple, anything else -> None."""
    if isinstance(v, (list, tuple)) and len(v) == 3:
        try:
            return tuple(max(0, min(255, int(x))) for x in v)
        except (TypeError, ValueError):
            return None
    return None


def apply_deck(name):
    """Merge themes/<name>/deck.json over T / SYS_ACCENT / TYPE / PARAM, in place.
    Raises on unreadable deck.json (callers decide); bad VALUES are skipped."""
    global ACTIVE_DECK
    with open(os.path.join(THEME_ROOT, name, "deck.json"), "rb") as f:
        deck = json.load(f)
    pal = deck.get("palette") or {}
    for k, v in pal.items():
        c = _rgb(v)
        if k in T and c is not None:
            T[k] = c
    for k, v in (deck.get("accents") or {}).items():
        c = _rgb(v)
        if k in SYS_ACCENT and c is not None:
            SYS_ACCENT[k] = c
    for k, v in (deck.get("type") or {}).items():
        if k in TYPE and isinstance(v, int) and 8 <= v <= 200:
            TYPE[k] = v
    for k, v in (deck.get("params") or {}).items():
        if k in PARAM and isinstance(v, (int, float)) and not isinstance(v, bool):
            PARAM[k] = max(0.0, min(1.0, float(v)))
    # contrast guard: a deck that darkens the light chrome without re-inking it
    # would render dark-on-dark -- flip the ink ramp to the dark-chrome set so
    # text stays readable no matter what the palette does. (Stock ink is already
    # dark-on-light, so only the darkened case needs the flip.)
    touched_ink = any(k.startswith(("ink", "dink")) for k in pal)
    if any(k.startswith("bg.") for k in pal) and not touched_ink \
            and _luma(T["bg.base"]) < 0.5:
        T["ink0"], T["ink1"], T["ink2"] = T["dink0"], T["dink2"], T["dink3"]
        T["ink.inv"] = (28, 26, 38)
    global LOGO_STYLE
    if deck.get("logos") in ("color", "bw"):
        LOGO_STYLE = deck["logos"]
    global WALLPAPER, WALLPAPER_TOP
    wp = os.path.join(THEME_ROOT, name, "wallpaper.png")
    WALLPAPER = wp if os.path.exists(wp) else ""
    wt = os.path.join(THEME_ROOT, name, "wallpaper-top.png")
    WALLPAPER_TOP = wt if os.path.exists(wt) else WALLPAPER
    ACTIVE_DECK = name


STOCK_DECK = "lowerdeck"    # the reserved name for the built-in look (no deck.json)

# Pristine copies of every deck-overridable table, captured BEFORE any deck merges
# over them. set_deck() restores these first, so switching deck A -> deck B never
# leaves A's keys behind (apply_deck merges partial overrides in place).
_STOCK_T = dict(T)
_STOCK_ACCENT = dict(SYS_ACCENT)
_STOCK_TYPE = dict(TYPE)
_STOCK_PARAM = dict(PARAM)


def reset_deck():
    """Restore the stock look in place (same dict objects -- live theme.T refs follow)."""
    global ACTIVE_DECK, WALLPAPER, WALLPAPER_TOP, LOGO_STYLE
    T.clear(); T.update(_STOCK_T)
    SYS_ACCENT.clear(); SYS_ACCENT.update(_STOCK_ACCENT)
    TYPE.clear(); TYPE.update(_STOCK_TYPE)
    PARAM.clear(); PARAM.update(_STOCK_PARAM)
    ACTIVE_DECK = STOCK_DECK
    WALLPAPER = WALLPAPER_TOP = ""
    LOGO_STYLE = "color"


def set_deck(name):
    """Switch the live tokens to `name` AND persist it as themes/active. Stock-reset
    first so decks never stack; a bad deck raises AFTER the reset (caller keeps stock,
    nothing is persisted). Atomic write so a concurrent reader never sees a torn file."""
    reset_deck()
    if name and name != STOCK_DECK:
        apply_deck(name)                 # raises on unreadable deck.json -> stock kept
    tmp = os.path.join(THEME_ROOT, ".active.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write((name or STOCK_DECK) + "\n")
    os.replace(tmp, os.path.join(THEME_ROOT, "active"))


def deck_label(name):
    """Human label for a deck value ('gb-dot' -> 'GB Dot', stock -> 'Stock')."""
    if not name or name == STOCK_DECK:
        return "Stock"
    words = name.replace("-", " ").replace("_", " ").split()
    return " ".join(w.upper() if len(w) <= 2 else w.capitalize() for w in words)


def list_decks():
    """[(value, label)] of every installed deck: Stock first, then themes/<dir>/deck.json
    dirs alphabetically. Enumerated live so a newly copied theme shows without a restart."""
    out = [(STOCK_DECK, deck_label(STOCK_DECK))]
    try:
        names = sorted(os.listdir(THEME_ROOT))
    except OSError:
        names = []
    for n in names:
        if n == STOCK_DECK:
            continue
        if os.path.isfile(os.path.join(THEME_ROOT, n, "deck.json")):
            out.append((n, deck_label(n)))
    return out


_SWATCH_KEYS = ("bg.base", "surface", "accent", "ink0")


def deck_swatch(name):
    """Preview chips for the picker: (bg, surface, accent, ink) WITHOUT applying the deck.
    Reads the deck.json fresh (rare + tiny); every miss falls back to the stock color."""
    base = [_STOCK_T[k] for k in _SWATCH_KEYS]
    if not name or name == STOCK_DECK:
        return base
    try:
        with open(os.path.join(THEME_ROOT, name, "deck.json"), "rb") as f:
            pal = (json.load(f).get("palette") or {})
    except Exception:
        return base
    return [(_rgb(pal[k]) or base[i]) if k in pal else base[i]
            for i, k in enumerate(_SWATCH_KEYS)]


def _boot_deck():
    """Apply the deck named in themes/active. Every failure = stock look."""
    try:
        with open(os.path.join(THEME_ROOT, "active"), "r", encoding="utf-8") as f:
            name = f.read().strip()
        if not name or name == STOCK_DECK or "/" in name or os.sep in name:
            return
        apply_deck(name)
    except FileNotFoundError:
        pass                # no themes/active = stock look, not an error
    except Exception as e:  # by design: never let a theme take down the frontend
        print("theme: deck load failed, stock look kept:", e)


_boot_deck()
