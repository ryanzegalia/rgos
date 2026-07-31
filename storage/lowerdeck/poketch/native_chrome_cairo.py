# SPDX-License-Identifier: GPL-2.0-or-later
# native_chrome_cairo.py -- cairo port of poketch_chrome's BitmapFont + NinePatch so the
# top-screen border strip renders with the RUNNING GAME'S OWN extracted font + window frame
# (the lower deck's native look) straight into the wl_shm layer buffer. poketch_chrome renders
# via SDL (needs the catalog's renderer); this is the cairo equivalent for the standalone strip.
# Assets come from the per-ROM skin cache written by tools/poketch_extract_gen3.py -- nothing
# shipped. NEAREST filtering keeps the pixel art crisp at integer scale.

import ctypes
import json
import os

from ra_toast import _cairo

CELL = 16          # font atlas glyph cell (px)
TILE = 8           # frame tile (px)
_NEAREST = 3       # cairo_filter_t: NEAREST


def _ext_cairo(c):
    """Bind the two extra cairo calls ra_toast._cairo doesn't (pattern filter control)."""
    P = ctypes.c_void_p
    for name, res, args in (
        ("cairo_get_source", P, [P]),
        ("cairo_pattern_set_filter", None, [P, ctypes.c_int]),
    ):
        fn = getattr(c, name)
        fn.restype = res
        fn.argtypes = args
    return c


def _png(c, path):
    if not os.path.exists(path):
        return None
    surf = c.cairo_image_surface_create_from_png(path.encode("utf-8"))
    if not surf or c.cairo_surface_status(surf) != 0:
        return None
    return surf


def load_charmap_gen3(data_dir):
    """Invert poketch/data/charmaps.json gen3 (code->char) into char->code."""
    try:
        with open(os.path.join(data_dir, "charmaps.json")) as f:
            cm = json.load(f)
    except OSError:
        return {}
    out = {}
    for k, v in (cm.get("gen3") or {}).items():
        out.setdefault(v, int(k))
    return out


class BitmapFont:
    def __init__(self, c, atlas_path, widths, charmap):
        self.c = c
        self.surf = _png(c, atlas_path)
        self.widths = widths
        self.map = charmap
        self._q = charmap.get("?", 0xAC)

    @property
    def ok(self):
        return self.surf is not None

    def _w(self, gi):
        return self.widths[gi] if gi < len(self.widths) else 6

    def measure(self, text, scale=2):
        return sum(self._w(self.map.get(ch, self._q)) for ch in text) * scale

    def draw(self, cr, text, x, y, scale=2):
        """Blit text; top-left at (x, y), glyph height = CELL*scale. Returns end x."""
        c = self.c
        if not self.surf:
            return x
        for ch in text:
            gi = self.map.get(ch, self._q)
            sx, sy = (gi % 16) * CELL, (gi // 16) * CELL
            c.cairo_save(cr)
            c.cairo_translate(cr, x, y)
            c.cairo_scale(cr, scale, scale)
            c.cairo_set_source_surface(cr, self.surf, -sx, -sy)
            c.cairo_pattern_set_filter(c.cairo_get_source(cr), _NEAREST)
            c.cairo_rectangle(cr, 0, 0, CELL, CELL)
            c.cairo_clip(cr)
            c.cairo_paint(cr)
            c.cairo_restore(cr)
            x += self._w(gi) * scale
        return x


class NinePatch:
    def __init__(self, c, sheet_path):
        self.c = c
        self.surf = _png(c, sheet_path)

    @property
    def ok(self):
        return self.surf is not None

    def _blit(self, cr, cx, cy, px, py, pw, ph, scale):
        c = self.c
        c.cairo_save(cr)
        c.cairo_translate(cr, px, py)
        c.cairo_scale(cr, scale, scale)
        c.cairo_set_source_surface(cr, self.surf, -cx * TILE, -cy * TILE)
        c.cairo_pattern_set_filter(c.cairo_get_source(cr), _NEAREST)
        c.cairo_rectangle(cr, 0, 0, pw, ph)
        c.cairo_clip(cr)
        c.cairo_paint(cr)
        c.cairo_restore(cr)

    def draw(self, cr, x, y, w, h, scale=2):
        if not self.surf:
            return
        t = TILE * scale

        def spans(total):
            out = []
            p = t
            while p < total - t:
                out.append((p, min(TILE, (total - t - p) // scale)))
                p += t
            return [(o, sz) for o, sz in out if sz > 0]

        xs, ys = spans(w), spans(h)
        for oy, sh in ys:                                # center
            for ox, sw in xs:
                self._blit(cr, 1, 1, x + ox, y + oy, sw, sh, scale)
        for ox, sw in xs:                                # top / bottom edges
            self._blit(cr, 1, 0, x + ox, y, sw, TILE, scale)
            self._blit(cr, 1, 2, x + ox, y + h - t, sw, TILE, scale)
        for oy, sh in ys:                                # left / right edges
            self._blit(cr, 0, 1, x, y + oy, TILE, sh, scale)
            self._blit(cr, 2, 1, x + w - t, y + oy, TILE, sh, scale)
        self._blit(cr, 0, 0, x, y, TILE, TILE, scale)    # corners
        self._blit(cr, 2, 0, x + w - t, y, TILE, TILE, scale)
        self._blit(cr, 0, 2, x, y + h - t, TILE, TILE, scale)
        self._blit(cr, 2, 2, x + w - t, y + h - t, TILE, TILE, scale)


class ChromeSet:
    """Native chrome for one skin-cache dir, rendered via cairo. None-safe."""

    def __init__(self, c, cache_dir, data_dir):
        self.ok = False
        self.font_dark = None
        self.font_white = None
        self.frames = []
        chrome = os.path.join(cache_dir or "", "chrome")
        try:
            with open(os.path.join(chrome, "manifest.json")) as f:
                man = json.load(f)
        except OSError:
            return
        charmap = load_charmap_gen3(data_dir)
        widths = None
        try:
            with open(os.path.join(chrome, "font_widths.json")) as f:
                widths = json.load(f)
        except OSError:
            pass
        if man.get("font") and widths and charmap:
            self.font_dark = BitmapFont(c, os.path.join(chrome, "font_dark.png"), widths, charmap)
            self.font_white = BitmapFont(c, os.path.join(chrome, "font_white.png"), widths, charmap)
        for fi in range(1, int(man.get("frames") or 0) + 1):
            self.frames.append(NinePatch(c, os.path.join(chrome, "frames", "frame%02d.png" % fi)))
        self.ok = bool(self.font_dark and self.font_dark.ok)

    def frame(self, idx):
        if not self.frames:
            return None
        return self.frames[max(0, min(len(self.frames) - 1, idx - 1))]
