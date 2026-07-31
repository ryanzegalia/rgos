# SPDX-License-Identifier: GPL-2.0-or-later
# poketch_chrome.py -- NATIVE-asset renderers for the pkmn deck page.
#
# Draws with the running game's OWN art, extracted into the per-ROM skin
# cache by tools/poketch_extract_gen3.py (chrome/ subdir -- nothing shipped):
#   BitmapFont -- the game's text font. Atlas cell index == gen3 char code,
#                 so the existing charmaps.json gen3 table maps text directly.
#   NinePatch  -- a message-box frame (24x24 sheet of 3x3 8px tiles), tiled
#                 like the game tiles it (never stretched).
# Both render at integer GBA-pixel scale (default 2x on the 640x480 deck).
#
# Missing chrome (R/S, rebuilt hacks) => callers hold None and fall back to
# the theme engine -- skins are costumes, never capability tiers.

import ctypes
import json
import os

import sdl2 as sdl

CELL = 16          # atlas glyph cell (px)
TILE = 8           # frame tile (px)


def _load_tex(renderer, path):
    surf = sdl.IMG_Load(path.encode("utf-8"))
    if not surf:
        return None
    try:
        tex = sdl.CreateTextureFromSurface(renderer, surf)
    finally:
        sdl.FreeSurface(surf)
    return tex


def _load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None


class BitmapFont:
    """The game's own proportional font, blitted from the extracted atlas."""

    def __init__(self, renderer, atlas_path, widths, charmap):
        self.renderer = renderer
        self.tex = _load_tex(renderer, atlas_path)
        self.widths = widths                    # u8[512], indexed by char code
        self.map = charmap                      # char -> gen3 code
        self._q = charmap.get("?", 0xAC)

    @property
    def ok(self):
        return self.tex is not None

    def measure(self, text, scale=2):
        return sum(self.widths[self.map.get(c, self._q)] for c in text) * scale

    def draw(self, text, x, y, scale=2):
        """Blit text at (x, y); returns the end x. Height = 16 * scale."""
        if not self.tex:
            return x
        src = sdl.Rect(0, 0, CELL, CELL)
        dst = sdl.Rect(0, int(y), CELL * scale, CELL * scale)
        for c in text:
            gi = self.map.get(c, self._q)
            src.x = (gi % 16) * CELL
            src.y = (gi // 16) * CELL
            dst.x = int(x)
            sdl.RenderCopy(self.renderer, self.tex, ctypes.byref(src),
                           ctypes.byref(dst))
            x += self.widths[gi] * scale
        return x


class NinePatch:
    """A gen3 message-box frame. Edges are TILED (as the game does), center
    is the frame's own fill tile."""

    def __init__(self, renderer, sheet_path):
        self.renderer = renderer
        self.tex = _load_tex(renderer, sheet_path)

    @property
    def ok(self):
        return self.tex is not None

    def draw(self, x, y, w, h, scale=2):
        if not self.tex:
            return
        t = TILE * scale
        src = sdl.Rect(0, 0, TILE, TILE)
        dst = sdl.Rect(0, 0, t, t)

        def blit(cx, cy, px, py, pw=TILE, ph=TILE):
            """Blit a (possibly clipped) tile cell -- non-multiple panel sizes
            get a partial last tile instead of an unpainted gap."""
            src.x, src.y, src.w, src.h = cx * TILE, cy * TILE, pw, ph
            dst.x, dst.y, dst.w, dst.h = int(px), int(py), pw * scale, ph * scale
            sdl.RenderCopy(self.renderer, self.tex, ctypes.byref(src),
                           ctypes.byref(dst))

        def spans(total):
            """Interior spans between the two border tiles: (offset, size)."""
            out = []
            p = t
            while p < total - t:
                out.append((p, min(TILE, (total - t - p) // scale)))
                p += t
            return [(o, sz) for o, sz in out if sz > 0]

        xs = spans(w)
        ys = spans(h)
        for oy, sh in ys:                                    # center fill
            for ox, sw in xs:
                blit(1, 1, x + ox, y + oy, sw, sh)
        for ox, sw in xs:                                    # top/bottom edges
            blit(1, 0, x + ox, y, sw)
            blit(1, 2, x + ox, y + h - t, sw)
        for oy, sh in ys:                                    # left/right edges
            blit(0, 1, x, y + oy, TILE, sh)
            blit(2, 1, x + w - t, y + oy, TILE, sh)
        blit(0, 0, x, y)                                     # corners
        blit(2, 0, x + w - t, y)
        blit(0, 2, x, y + h - t)
        blit(2, 2, x + w - t, y + h - t)


class ChromeSet:
    """All native chrome for one skin cache dir; None-safe accessors."""

    def __init__(self, renderer, cache_dir, charmap):
        self.ok = False
        self.font_dark = None
        self.font_white = None
        self.frames = []                 # NinePatch list, frame 1..N
        self.frame_pals = {}
        self.healthbox = {}              # name -> texture
        chrome = os.path.join(cache_dir or "", "chrome")
        man = _load_json(os.path.join(chrome, "manifest.json"))
        if not man:
            return
        widths = _load_json(os.path.join(chrome, "font_widths.json"))
        if man.get("font") and widths:
            self.font_dark = BitmapFont(
                renderer, os.path.join(chrome, "font_dark.png"), widths, charmap)
            self.font_white = BitmapFont(
                renderer, os.path.join(chrome, "font_white.png"), widths, charmap)
        fj = _load_json(os.path.join(chrome, "frames.json")) or {}
        self.frame_pals = fj.get("palettes", {})
        for fi in range(1, int(man.get("frames") or 0) + 1):
            self.frames.append(NinePatch(
                renderer, os.path.join(chrome, "frames", "frame%02d.png" % fi)))
        if man.get("healthbox"):
            for name in ("player", "opponent"):
                tex = _load_tex(
                    renderer, os.path.join(chrome, "healthbox_%s.png" % name))
                if tex:
                    self.healthbox[name] = tex
        self.ok = bool(self.font_dark and self.font_dark.ok)

    def frame(self, idx):
        """1-based user-frame pick (OPTIONS-style); clamps into range."""
        if not self.frames:
            return None
        return self.frames[max(0, min(len(self.frames) - 1, idx - 1))]


def load_charmap_gen3(data_dir):
    """Invert poketch/data/charmaps.json gen3 (code->char) into char->code."""
    cm = _load_json(os.path.join(data_dir, "charmaps.json")) or {}
    out = {}
    for k, v in (cm.get("gen3") or {}).items():
        out.setdefault(v, int(k))
    return out
