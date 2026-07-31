# SPDX-License-Identifier: GPL-2.0-or-later
# POKETCH -- live in-game Pokemon companion page for the lowerdeck in-game deck.
#
# The bottom screen becomes the era's own companion device while a Pokemon game
# runs: POKeDEX (gen1) / POKeGEAR (gen2) / POKeNAV (gen3) / POKeTCH (gen4) /
# C-GEAR (gen5). Live data comes from poketch.poller (RetroArch netcmds for
# GB/GBC/GBA, the DraStic /proc gate for DS) -- nothing is written to game RAM.
#
# Integration contract with catalog.py (dos_surface.py pattern, all additive):
#   _page_kinds()          appends "pkmn" when poketch_page.available(cat)
#   fmap["pkmn"]           -> cat._draw_pkmn_page -> draw_page(cat, with_strip)
#   _ig_touch release      zone "pkmn" + no axis lock -> tap(cat, x, y)
#   _tick_ingame           -> tick(cat)   (poller lifecycle + battle auto-view)
#   _end_game              -> end_game(cat)
# All state lives in cat._poketch (created lazily); catalog gains no new fields.

import ctypes
import os
import sys
import time

import sdl2 as sdl
import theme as _theme
import theme_tokens as _tk
from scroll import Scroll1D

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "poketch"))

import encounters
import pokemath
import poketch_native
import poketch_skin
import autoview
from mapview import CELL as MAP_CELL
from mapview import MapView
from poller import PoketchPoller

ART_DIR = "/storage/palpark/art"
_E = chr(0xE9)

STATUS_LABEL = {"slp": "SLP", "frz": "FRZ", "par": "PAR", "brn": "BRN",
                "psn": "PSN", "": ""}
STATUS_COLOR = {"slp": (150, 140, 210), "frz": (120, 180, 220),
                "par": (210, 180, 90), "brn": (220, 120, 80),
                "psn": (170, 110, 190)}

TYPE_COLOR = {
    "normal": (168, 168, 120), "fire": (240, 128, 48), "water": (104, 144, 240),
    "electric": (248, 208, 48), "grass": (120, 200, 80), "ice": (152, 216, 216),
    "fighting": (192, 48, 40), "poison": (160, 64, 160), "ground": (224, 192, 104),
    "flying": (168, 144, 240), "psychic": (248, 88, 136), "bug": (168, 184, 32),
    "rock": (184, 160, 56), "ghost": (112, 88, 152), "dragon": (112, 56, 248),
    "dark": (112, 88, 72), "steel": (184, 184, 208), "fairy": (238, 153, 172),
}


def _t(name, fb):
    return _tk.T.get(name, fb)


class PoketchView:
    TEXT_CACHE_MAX = 192

    def __init__(self, renderer, font_provider, haptic=None):
        self.renderer = renderer
        self._font = font_provider
        self._haptic = haptic
        self._th = _theme.Theme(renderer)
        self._text_tex = {}
        self._icon_tex = {}
        self.rect = None                   # (x, y, w, h) set by configure
        self.size_title = 20
        self.size_body = 16
        self.size_meta = 12
        self.view = "party"                # wild | party | trainer | log
        self._auto_view = True             # deck follows the game's live context
        self._rest_view = "party"          # overworld resting view = last manual pick
        self._ctx = None                   # last game context (edge-trigger)
        self.party_sel = 0
        self._hits = []                    # (x, y, w, h, action) refreshed per draw
        # kinetic scroll per list view (party/trainer always fit -> no entry).
        # max is set by whichever renderer drew last (theme or native), so the
        # gesture side never needs to know which path is live.
        self._scr = {"wild": Scroll1D(), "log": Scroll1D()}
        self._area_key = None              # (map_group, map_id) -> reset on move
        self._tick_t = None
        self.area_open = {}                # accordion: section key -> expanded
        self._area_focus = None            # just-expanded key -> scroll to it
        self._map_tex = {}                 # png path -> (tex, w, h) | None
        self._mapview = MapView()          # MAP page pan/zoom/follow state
        self._map_panel = None             # pannable map rect (catalog gesture)
        self.poller = PoketchPoller(haptic=haptic)
        self._skin_mgr = poketch_skin.SkinManager(renderer)
        self._skin = None                  # resolved Skin while drawing
        # Pillar-2 nav bar: taps on the top-screen border band land here
        self.poller.set_nav_cb(self._border_nav_tap)

    def configure(self, rect, size_label=18, size_meta=12):
        self.rect = rect
        self.size_title = max(16, size_label + 2)
        self.size_body = max(12, int(size_label * 0.85))
        self.size_meta = size_meta

    # ------------------------------------------------------------- text ----

    def _text(self, text, size, color):
        if not text:
            return None
        key = (text, size, tuple(color))
        cached = self._text_tex.get(key)
        if cached is not None:
            return cached
        font = self._font(size)
        if not font:
            return None
        surf = sdl.TTF_RenderUTF8_Blended(font, str(text).encode("utf-8"),
                                          sdl.Color(color[0], color[1], color[2]))
        if not surf:
            return None
        try:
            tex = sdl.CreateTextureFromSurface(self.renderer, surf)
            if not tex:
                return None
            entry = (tex, surf.contents.w, surf.contents.h)
            self._text_tex[key] = entry
            if len(self._text_tex) > self.TEXT_CACHE_MAX:
                k, (t, _, _) = next(iter(self._text_tex.items()))
                sdl.DestroyTexture(t)
                del self._text_tex[k]
            return entry
        finally:
            sdl.FreeSurface(surf)

    def _blit(self, text, size, color, x, y, max_w=None):
        ent = self._text(text, size, color)
        if ent is None:
            return 0
        tex, w, h = ent
        if max_w is not None and w > max_w:
            src = sdl.Rect(0, 0, int(max_w), h)
            dst = sdl.Rect(int(x), int(y), int(max_w), h)
            sdl.RenderCopy(self.renderer, tex, ctypes.byref(src),
                           ctypes.byref(dst))
            return max_w
        dst = sdl.Rect(int(x), int(y), w, h)
        sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))
        return w

    def _blit_c(self, text, size, color, cx, y, max_w=None):
        ent = self._text(text, size, color)
        if ent is None:
            return
        tex, w, h = ent
        w2 = min(w, max_w) if max_w else w
        dst = sdl.Rect(int(cx - w2 // 2), int(y), w2, h)
        src = sdl.Rect(0, 0, w2, h) if w2 != w else None
        sdl.RenderCopy(self.renderer, tex,
                       ctypes.byref(src) if src else None, ctypes.byref(dst))

    def _fill(self, x, y, w, h, color, alpha=255):
        sdl.SetRenderDrawColor(self.renderer, color[0], color[1], color[2],
                               alpha)
        rect = sdl.Rect(int(x), int(y), int(w), int(h))
        sdl.RenderFillRect(self.renderer, ctypes.byref(rect))

    def _clip(self, x, y, w, h):
        r = sdl.Rect(int(x), int(y), int(w), int(h))
        sdl.RenderSetClipRect(self.renderer, ctypes.byref(r))

    def _unclip(self):
        sdl.RenderSetClipRect(self.renderer, None)

    def map_texture(self, path):
        """SDL texture for a baked map PNG, cached by path (loaded like an
        icon). None if the file won't load -- caller falls back to blocks."""
        ent = self._map_tex.get(path, 0)
        if ent != 0:
            return ent
        ent = None
        surf = sdl.IMG_Load(path.encode("utf-8"))
        if surf:
            tex = sdl.CreateTextureFromSurface(self.renderer, surf)
            if tex:
                # NEAREST (default) -- it's pixel art; zoomed in it must stay
                # crisp, not blurred. (Was linear, which softened the tiles.)
                ent = (tex, surf.contents.w, surf.contents.h)
            sdl.FreeSurface(surf)
        self._map_tex[path] = ent
        return ent

    # ---- navigable MAP surface (pan / zoom / follow, shared by both skins) --

    MAP_TOOLBAR_H = 92          # one menu frame, two rows of cells (2x font)
    # block-mode cell classes from decoders.map_grid_gen3
    _MAP_CELL_COLORS = {0: (52, 48, 44), 1: (214, 206, 188),
                        2: (110, 186, 100), 3: (96, 138, 224)}

    def _draw_map_body(self, bx, by, bw, bh, snap, chrome=None):
        """The MAP page body: a maps-style pan/zoom/follow surface (real-tile
        PNG in pixel mode, collision blocks in block mode) plus a toolbar
        (mode / follow / zoom / fit / locate). Shared verbatim by the native
        skin and the theme fallback, so both feel identical and tap() needs no
        per-skin branch. Registers its toolbar hits into self._hits."""
        mv = self._mapview
        mx, my = bx, by
        mw, mh = bw, max(40, bh)          # toolbar is now a separate frame below
        self._map_panel = (mx, my, mw, mh)

        ow = snap.get("overworld") or {}
        png = snap.get("map_png")
        grid = snap.get("map_grid")
        want_block = mv.mode == "block"
        tex = self.map_texture(png) if (png and not want_block) else None

        surface = src_w = src_h = None
        if tex is not None:
            surface = ("png", tex)
            src_w, src_h = tex[1], tex[2]
        elif grid:
            surface = ("block", grid)
            src_w, src_h = grid["w"] * MAP_CELL, grid["h"] * MAP_CELL

        if surface is None:                       # nothing baked/read yet
            te = ((self.poller.profile or {}).get("addrs") or {}).get("tile_enc")
            msg = "Building map..." if te else "No map data for this game."
            self._blit_c(msg, self.size_body, _t("dink1", (170, 160, 140)),
                         mx + mw // 2, my + mh // 2 - 10)
            return

        gw, gh = src_w // MAP_CELL, src_h // MAP_CELL
        px, py = ow.get("x"), ow.get("y")
        player = None
        if isinstance(px, int) and isinstance(py, int) \
                and 0 <= px < gw and 0 <= py < gh:
            player = ((px + 0.5) * MAP_CELL, (py + 0.5) * MAP_CELL)

        mv.configure(src_w, src_h, mw, mh, player,
                     (ow.get("map_group"), ow.get("map_id"), gw, gh))
        scale, ox, oy, iw, ih = mv.layout()

        self._clip(mx, my, mw, mh)
        if surface[0] == "png":
            # draw ONLY the visible sub-rect of the texture (src crop), never a
            # giant off-panel quad -- keeps the dest ~panel-sized (cheap + no
            # GLES precision artifacts at high zoom).
            s = scale
            sx0 = 0.0 if ox >= 0 else -ox / s
            sy0 = 0.0 if oy >= 0 else -oy / s
            sx1 = min(float(src_w), (mw - ox) / s)
            sy1 = min(float(src_h), (mh - oy) / s)
            if sx1 > sx0 and sy1 > sy0:
                ix0, iy0 = int(sx0), int(sy0)
                ix1 = min(src_w, int(sx1) + 1)
                iy1 = min(src_h, int(sy1) + 1)
                srcr = sdl.Rect(ix0, iy0, ix1 - ix0, iy1 - iy0)
                dstr = sdl.Rect(int(round(mx + ox + ix0 * s)),
                                int(round(my + oy + iy0 * s)),
                                int(round((ix1 - ix0) * s)),
                                int(round((iy1 - iy0) * s)))
                sdl.RenderCopy(self.renderer, surface[1][0],
                               ctypes.byref(srcr), ctypes.byref(dstr))
        else:
            self._draw_block_surface(mx, my, mw, mh, ox, oy, scale, grid)
        # live overlays (trainers / items / warps) on the same transform
        ev = snap.get("map_events")
        if ev:
            self._draw_map_overlays(mx, my, mw, mh, ox, oy, scale, ev, mv,
                                    snap.get("ow_sprites"))
        # blinking player marker
        mk = mv.player_marker()
        if mk is not None:
            mkx, mky, ms = mk
            cx, cy = mx + mkx - ms // 2, my + mky - ms // 2
            col = (250, 245, 235) if int(time.time() * 2) & 1 \
                else _t("accent", (196, 30, 30))
            self._fill(cx - 1, cy - 1, ms + 2, ms + 2, (20, 16, 12))
            self._fill(cx, cy, ms, ms, col)
        self._unclip()

        if want_block:                            # legend overlay, block only
            self._draw_map_legend(mx + 8, my + mh - 20)

    def _draw_block_surface(self, mx, my, mw, mh, ox, oy, scale, grid):
        """Block grid painted at the current pan/zoom (RLE runs, off-panel
        cells culled). Cell = MAP_CELL source px, drawn at MAP_CELL*scale."""
        gw, gh, cells = grid["w"], grid["h"], grid["cells"]
        cpx = MAP_CELL * scale                    # cell size in screen px
        if cpx <= 0:
            return
        c0 = max(0, int((-ox) / cpx))
        c1 = min(gw - 1, int((mw - ox) / cpx))
        r0 = max(0, int((-oy) / cpx))
        r1 = min(gh - 1, int((mh - oy) / cpx))
        for yy in range(r0, r1 + 1):
            row = cells[yy * gw:(yy + 1) * gw]
            ypx = my + oy + yy * cpx
            xx = c0
            while xx <= c1:
                c = row[xx]
                x2 = xx + 1
                while x2 <= c1 and row[x2] == c:
                    x2 += 1
                self._fill(mx + ox + xx * cpx, ypx,
                           (x2 - xx) * cpx + 1, cpx + 1,
                           self._MAP_CELL_COLORS.get(c, (120, 120, 120)))
                xx = x2

    # overlay marker colors -- (rgb, done_rgb) for the FALLBACK box when a real
    # ROM sprite isn't cached yet. "done" (collected/beaten) draws a hollow center.
    _OV_COLORS = {"warps": ((86, 190, 214), None),
                  "items": ((226, 190, 70), (150, 140, 110)),
                  "hm": ((120, 200, 130), None),
                  "trainers": ((212, 62, 52), (128, 122, 112))}

    def _draw_map_overlays(self, mx, my, mw, mh, ox, oy, scale, ev, mv,
                           sprites=None):
        """Draw the enabled live overlays on the SAME scale+ox+oy transform the
        tiles use, so a marker sits on its tile at any zoom. When the event's own
        overworld ROM sprite is cached (item ball / trainer / HM object) draw
        THAT -- the game's own asset, dimmed when done (collected / beaten); a
        colored box is the fallback for a hidden item, a warp, or a sprite not
        yet baked. Each layer culls to the panel rect. Draw order warps -> items
        -> hm -> trainers so trainers (tallest) land on top."""
        ov = mv.overlays
        sprites = sprites or {}
        MK = 9
        for kind in ("warps", "items", "hm", "trainers"):
            if not ov.get(kind):
                continue
            base, donecol = self._OV_COLORS[kind]
            for e in ev.get(kind) or []:
                ex, ey = e.get("x"), e.get("y")
                if not isinstance(ex, int) or not isinstance(ey, int):
                    continue
                sx = mx + ox + (ex + 0.5) * MAP_CELL * scale
                sy = my + oy + (ey + 0.5) * MAP_CELL * scale
                if sx < mx - 40 or sx > mx + mw + 40 \
                        or sy < my - 40 or sy > my + mh + 40:
                    continue
                done = e.get("got") is True or e.get("beaten") is True
                spr = sprites.get(e.get("gfx"))
                if spr and self._draw_ow_sprite(spr, sx, sy, done):
                    continue
                col = donecol if (done and donecol) else base
                cx, cy = int(sx - MK // 2), int(sy - MK // 2)
                # a HIDDEN item is invisible in-game (buried) -- draw it hollow so
                # it never reads as a visible Poke Ball that isn't on the screen.
                hollow = done or (kind == "items" and e.get("hidden"))
                self._fill(cx - 1, cy - 1, MK + 2, MK + 2, (18, 14, 10))
                self._fill(cx, cy, MK, MK, col)
                if hollow:
                    self._fill(cx + 2, cy + 2, MK - 4, MK - 4, (18, 14, 10))

    def _draw_ow_sprite(self, path, sx, sy, done):
        """Blit a cached overworld sprite PNG at a FIXED screen size (readable at
        any map zoom), lower-center anchored so it 'stands' on its tile. Dimmed
        when done (collected / beaten). -> True if drawn, False if the texture
        won't load (caller falls back to the colored marker)."""
        ent = self.map_texture(path)
        if not ent:
            return False
        tex, w, h = ent
        if not w or not h:
            return False
        th = 22 if h <= 16 else 30           # ~1 tile for a ball, ~2 for a person
        tw = max(1, int(round(w * th / float(h))))
        dst = sdl.Rect(int(sx - tw / 2), int(sy - th * 0.62), tw, th)
        if done:
            sdl.SetTextureAlphaMod(tex, 130)
        sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))
        if done:
            sdl.SetTextureAlphaMod(tex, 255)     # cache-shared texture: restore
        return True

    def _draw_map_legend(self, lx, ly):
        self._fill(lx - 4, ly - 2, 250, 18, (12, 10, 8), 150)
        for c, lab in ((2, "grass"), (3, "water"), (1, "path"), (0, "wall")):
            self._fill(lx, ly, 10, 10, self._MAP_CELL_COLORS[c])
            self._blit(lab, self.size_meta, _t("dink1", (190, 180, 160)),
                       lx + 14, ly - 3)
            lx += 14 + 8 * len(lab) + 16

    def _draw_map_toolbar(self, tx, ty, tw, th, mv, chrome=None):
        """The MAP controls as ONE menu box -- NOT per-button frames (those
        collided at their corners). Native skin: a single game window frame with
        two rows of text cells inside, thin dividers between cells, the FRLG red
        cursor on an ON toggle, and a menu-white wash over an OFF toggle (how the
        game greys an inactive row). Themeless fallback: one dark panel + deck
        keys. Registers ('map', cmd) hits (chip cmds are 'ov:<key>')."""
        ov = mv.overlays
        ctrls = [("PIXEL" if mv.mode == "pixel" else "BLOCK", "mode", None),
                 ("-", "zout", None), ("+", "zin", None),
                 ("FIT", "fit", None), ("ME", "me", None),
                 ("FOLLOW", "follow", "on" if mv.follow else "off")]
        chips = [("TRAINERS", "ov:trainers", "on" if ov.get("trainers")
                  else "off"),
                 ("ITEMS", "ov:items", "on" if ov.get("items") else "off"),
                 ("HMS", "ov:hm", "on" if ov.get("hm") else "off"),
                 ("WARPS", "ov:warps", "on" if ov.get("warps") else "off")]
        if chrome is not None:
            frame = chrome.frame(getattr(self, "_native_frame", 1))
            if frame:
                frame.draw(int(tx), int(ty), int(tw), int(th), scale=2)
            pad, gap = 10, 4
            ix, iw = tx + pad, tw - 2 * pad
            rh = (th - 2 * pad - gap) // 2
            self._game_cells(chrome, ix, ty + pad, iw, rh, ctrls)
            self._game_cells(chrome, ix, ty + pad + rh + gap, iw, rh, chips)
        else:
            self._th.pill(tx, ty, tw, th,
                          fill=_t("surface.ink.dim", (22, 20, 30)), alpha=235)
            pad, gap = 8, 6
            rh = (th - 2 * pad - gap) // 2
            self._map_toolbar_row(tx + pad, ty + pad, tw - 2 * pad, rh, gap,
                                  [(l, c, s == "on") for l, c, s in ctrls])
            self._map_toolbar_row(tx + pad, ty + pad + rh + gap, tw - 2 * pad,
                                  rh, gap, [(l, c, s == "on") for l, c, s in chips])

    def _game_cells(self, chrome, ix, iy, iw, rh, cells):
        """One row of GAME-NATIVE text cells INSIDE the shared toolbar frame: the
        game's font, a thin divider between cells, the FRLG red cursor on an ON
        toggle, a menu-white wash over an OFF one. No per-cell frame, so nothing
        collides or clips."""
        f = chrome.font_dark
        s = 2
        n = len(cells)
        cw = iw / float(n)
        for i, (lab, cmd, state) in enumerate(cells):
            cx = ix + i * cw
            if i:                                    # divider hairline
                self._fill(int(cx), int(iy + 3), 1, int(rh - 6), (170, 170, 162))
            on = state == "on"
            lw = f.measure(lab, s)
            lx = cx + (cw - lw + (20 if on else 0)) / 2
            if on:
                self._native_cursor(int(lx - 18), int(iy + rh // 2))
            f.draw(lab, int(lx), int(iy + (rh - 16 * s) // 2 + 2), s)
            if state == "off":                       # grey an inactive toggle
                self._fill(int(cx + 2), int(iy + 2), int(cw - 4), int(rh - 4),
                           (248, 248, 248), 150)
            self._hits.append((int(cx), int(iy), int(cw), int(rh), ("map", cmd)))

    def _native_cursor(self, x, cy):
        """The FRLG red right-pointing menu cursor (drawn geometrically so the
        MAP toolbar marks its active toggle exactly like the tab strip)."""
        for i in range(8):
            hh = max(2, 14 - 2 * i)
            self._fill(x + i, cy - hh // 2, 1, hh, (200, 64, 48))

    def _map_toolbar_row(self, tx, ty, tw, th, gap, btns):
        """One row of deck-grammar touch keys: dark-chrome keys (key.dim bg +
        key.ink labels + line.dark hairline), lit in the deck accent when active
        with on_color() ink so the label stays legible on any deck palette. This
        is the same furniture the on-screen keyboard uses -- NOT the light-chrome
        ink tokens (ink0 is dark grey, which read dark-on-dark here)."""
        line = _t("line.dark", (61, 61, 76))
        n = len(btns)
        bw = (tw - gap * (n - 1)) / float(n)
        for i, (lab, cmd, active) in enumerate(btns):
            bx = tx + i * (bw + gap)
            if active:
                fill = _t("accent", (68, 170, 238))
                ink = _tk.on_color(fill)
            else:
                fill = _t("key.dim", (30, 28, 42))
                ink = _t("key.ink", (225, 222, 236))
            self._fill(bx, ty, bw, th, fill)
            self._fill(bx, ty, bw, 1, line)              # hairline top + bottom
            self._fill(bx, ty + th - 1, bw, 1, line)
            self._blit_c(lab, self.size_meta, ink, bx + bw / 2,
                         ty + (th - 16) // 2 + 1)
            self._hits.append((int(bx), int(ty), int(bw), int(th),
                               ("map", cmd)))

    # ---- catalog gesture entry points (2D pan; view coords == panel coords) -
    def map_grab(self, x, y):
        """True when a down at (x,y) should own the gesture as a map pan
        (MAP view + inside the pannable surface, NOT the toolbar band)."""
        if self.view != "map":
            return False
        r = self._map_panel
        return bool(r and r[0] <= x <= r[0] + r[2] and r[1] <= y <= r[1] + r[3])

    def map_press(self, x, y):
        r = self._map_panel
        if r:
            self._mapview.press(x - r[0], y - r[1])

    def map_drag(self, x, y):
        r = self._map_panel
        if r:
            self._mapview.drag(x - r[0], y - r[1])

    def map_release(self, x, y):
        r = self._map_panel
        was_tap = self._mapview.release()
        if was_tap and r:
            if self._mapview.tap(x - r[0], y - r[1], time.monotonic() * 1000.0) \
                    and self._haptic:
                try:
                    self._haptic("tap")
                except Exception:
                    pass

    def map_cancel(self):
        self._mapview.cancel()

    def is_animating(self):
        """Catalog render-on-demand gate: True while any poketch surface is
        mid-animation (a map pan drag/fling, or a WILD/LOG list scroll fling).
        The catalog idles at ~2 FPS while a game runs unless a frame reports
        active -- without this the pan/scroll judders at that idle floor."""
        if self.view == "map" and self._mapview.is_animating():
            return True
        sc = self._scroll()
        return bool(sc is not None and (sc.dragging or sc.v != 0.0
                    or sc.offset < 0.0 or sc.offset > sc.max))

    def _clear_map_tex(self):
        for ent in self._map_tex.values():
            if ent is not None:
                sdl.DestroyTexture(ent[0])
        self._map_tex = {}

    def _scrollbar(self, sc, x, y, h, track, thumb):
        """Thin right-edge indicator; only appears when the list overflows."""
        if sc is None or sc.max <= 0:
            return
        self._fill(x, y, 4, h, track, 140)
        th = max(24, int(h * h / float(h + sc.max)))
        off = max(0.0, min(sc.max, sc.offset))
        self._fill(x, y + int((h - th) * (off / sc.max)), 4, th, thumb)

    def _icon(self, dex, shiny=False):
        key = (dex, bool(shiny))
        if key in self._icon_tex:
            return self._icon_tex[key]
        ent = None
        path = "%s/icons/%s/%s.png" % (ART_DIR, "shiny" if shiny else "regular",
                                       dex)
        if os.path.isfile(path):
            surf = sdl.IMG_Load(path.encode("utf-8"))
            if surf:
                try:
                    tex = sdl.CreateTextureFromSurface(self.renderer, surf)
                    if tex:
                        _theme.set_linear(tex)
                        ent = (tex, surf.contents.w, surf.contents.h)
                finally:
                    sdl.FreeSurface(surf)
        self._icon_tex[key] = ent
        return ent

    def _draw_icon(self, dex, shiny, x, y, scale=1.0):
        # the running ROM's own extracted sprite wins (authentic art, and hacks
        # show their modified sprites); Pal Park icon bundle is the fallback
        ent = self._skin_mgr.sprite(self._skin, dex, shiny) or \
            self._icon(dex, shiny)
        if not ent:
            self._blit_c("#%d" % dex, self.size_meta, _t("dink2", (150, 140, 120)),
                         x + 34, y + 20)
            return
        tex, w, h = ent
        dst = sdl.Rect(int(x), int(y), int(w * scale), int(h * scale))
        sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))

    # ------------------------------------------------------------ pieces ---

    def _accent(self):
        """Accent color follows the active skin (era device chrome)."""
        if self._skin is not None:
            return self._skin.style["accent"]
        return _t("accent", (196, 30, 30))

    def _hp_color(self, frac):
        if frac > 0.5:
            return (92, 190, 110)
        if frac > 0.2:
            return (222, 186, 70)
        return _t("danger", (208, 70, 60))

    def _hp_bar(self, x, y, w, h, cur, mx):
        frac = 0.0 if mx <= 0 else max(0.0, min(1.0, cur / mx))
        self._th.pill(x, y, w, h, fill=_t("surface.ink", (40, 36, 32)), alpha=235)
        if frac > 0:
            self._th.pill(x + 2, y + 2, max(6, int((w - 4) * frac)), h - 4,
                          fill=self._hp_color(frac), alpha=255)

    def _type_pills(self, types, x, y):
        for tname in types or []:
            col = TYPE_COLOR.get(tname, (120, 120, 120))
            label = tname.upper()
            ent = self._text(label, self.size_meta, (250, 250, 245))
            w = (ent[1] if ent else 40) + 14
            self._th.pill(x, y, w, 20, fill=col, alpha=245)
            self._blit(label, self.size_meta, (250, 250, 245), x + 7, y + 3)
            x += w + 6
        return x

    def _pill_button(self, label, x, y, w, h, active, action, ink_on=None):
        fill = self._accent() if active else _t("surface.ink", (44, 40, 36))
        ink = ink_on or (_t("ink.inv", (250, 245, 235)) if active
                         else _t("dink1", (170, 160, 140)))
        self._th.pill(x, y, w, h, fill=fill, alpha=245, gloss=active)
        self._blit_c(label, self.size_meta, ink, x + w // 2, y + (h - 16) // 2 + 1)
        self._hits.append((x, y, w, h, action))

    # -------------------------------------------------------------- draw ---

    def draw(self, with_strip=True):
        self._hits = []
        r = self.rect
        if r is None:
            return
        x0, y0, w, h = r
        full_rect = r                     # native skin paints edge to edge
        if with_strip:
            h -= 46                       # leave the shared bottom strip alone
        snap = self.poller.snapshot

        # skin chrome: the era's own device wraps the page (user-toggleable)
        # (skin follows the RUNNING GAME, always -- no user toggle; design
        # rule 2026-07-18: it should feel like part of the game, not an add-on)
        self._skin = None
        if snap is not None:
            self._skin = self._skin_mgr.resolve(snap.get("era", 4),
                                                self.poller.rom_key)
            # NATIVE path (approved 2026-07-16): if the skin cache carries
            # extracted chrome (font/frames/healthbox), the page is drawn
            # entirely with the game's own assets, fullscreen, no bezel.
            # FULLSCREEN by design (2026-07-16): paint the whole panel --
            # no black bar where the shared strip would sit; the strip simply
            # overlays on top whenever the deck shows it.
            chrome = poketch_native.chrome_for(self, self._skin)
            if chrome is not None:
                poketch_native.draw(self, chrome, full_rect, snap,
                                    with_strip=with_strip)
                return
            inner, hits = self._skin_mgr.draw_bezel(
                self._th, self.renderer, (x0, y0, w, h), self._skin,
                self._blit_c, self.size_meta)
            self._hits.extend(hits)
            x0, y0, w, h = inner
        prof_dev = (snap or {}).get("device") or "POK" + _E + "TCH"
        accent = self._accent()

        # header: device brand + game + verified + session count + skin toggle
        self._th.pill(x0 + 12, y0 + 8, 150, 30, fill=accent, alpha=255,
                      gloss=True)
        self._blit_c(prof_dev, self.size_body, _t("ink.inv", (250, 245, 235)),
                     x0 + 12 + 75, y0 + 14)
        label = (snap or {}).get("label") or ""
        if label:
            self._blit(label, self.size_meta, _t("dink1", (170, 160, 140)),
                       x0 + 174, y0 + 16, max_w=w - 386)
        if snap and not snap.get("verified", True):
            ent = self._text("UNVERIFIED", self.size_meta, (30, 26, 22))
            pw = (ent[1] if ent else 70) + 12
            self._th.pill(x0 + w - pw - 156, y0 + 12, pw, 22,
                          fill=_t("warn", (222, 170, 60)), alpha=245)
            self._blit("UNVERIFIED", self.size_meta,
                       (30, 26, 22), x0 + w - pw - 150, y0 + 15)
        s = self.poller.session
        self._blit("%d enc" % s["encounters"], self.size_meta,
                   _t("dink2", (150, 140, 120)), x0 + w - 88, y0 + 16)

        # tab pills removed 2026-07-19: the top-screen border nav owns view
        # switching, so the deck reclaims this row as content height.
        cy = y0 + 50
        ch = h - 50
        if snap is None:
            self._blit_c("Reading game data...", self.size_body,
                         _t("dink1", (170, 160, 140)), x0 + w // 2,
                         cy + ch // 2 - 10)
            return
        if self.view == "wild":
            self._draw_wild(x0, cy, w, ch, snap)
        elif self.view == "party":
            self._draw_party(x0, cy, w, ch, snap)
        elif self.view == "trainer":
            self._draw_trainer(x0, cy, w, ch, snap)
        elif self.view == "map":
            self._draw_map(x0, cy, w, ch, snap)
        else:
            self._draw_log(x0, cy, w, ch, snap)

    # ---- WILD / battle view ------------------------------------------------

    def _area_secs(self, area, zone):
        """Accordion sections with resolved expand state:
        [(key, label, mons, open)], zone_key. Defaults: collapsed, EXCEPT the
        habitat you're standing in (the dial-down) and single-section maps
        (a lone collapsed header is pointless). User taps override."""
        secs = encounters.roster_sections(area)
        zk = zone if zone in ("land", "water") else None
        out = []
        for key, lab, mons in secs:
            dflt = (key == zk) or len(secs) == 1
            out.append((key, lab, mons, bool(self.area_open.get(key, dflt))))
        return out, zk
        """Out of battle: what LIVES here, ROM-extracted. Header = the map's
        own name (live from ROM). Roaming shows the WHOLE roster (every
        habitat, dex marker per species); standing on grass/water DIALS DOWN
        to that habitat. Zone from the tile's encounter field (FR/LG); Emerald
        fails open to roster."""
        area = snap.get("area")
        ow = snap.get("overworld") or {}
        zone = ow.get("enc_zone")
        dex = snap.get("dex") or {}
        ob, sb = dex.get("owned_bits"), dex.get("seen_bits")
        if not area:
            self._blit_c("No wild Pokemon around here.", self.size_body,
                         _t("dink1", (170, 160, 140)), x0 + w // 2, y0 + 24)
            return
        kind = "land" if (zone == "land" and area.get("land")) else \
               "water" if (zone == "water" and area.get("water")) else None
        here = kind is not None
        short = {"land": "GRASS", "water": "WATER"}
        mapname = (ow.get("map_name") or "").upper() or "THIS AREA"
        hdr = "%s  > IN %s" % (mapname, short[kind]) if here else mapname
        self._blit(hdr, self.size_body,
                   _t("gold1", (222, 186, 70)) if here
                   else _t("ink0", (235, 225, 205)), x0 + 24, y0 + 2)
        leg = bool(ob or sb)
        bottom = y0 + h - (30 if leg else 6)      # reserve a dex-legend row
        sc = self._scr["wild"]
        top = y0 + 30
        self._clip(x0, top, w, bottom - top)
        start = top - int(round(sc.offset))
        yy = start
        secs, zk = self._area_secs(area, zone)
        focus_rel = focus_end = None
        for key, lab, mons, open_ in secs:
            hot = key == zk
            if key == self._area_focus:
                focus_rel = yy - start
            glyph = "-" if open_ else "+"
            col = _t("gold1", (222, 186, 70)) if hot else _t(
                "dink2", (150, 140, 120))
            self._blit("%s %s" % (glyph, lab), self.size_meta, col,
                       x0 + 24, yy)
            self._blit("%d" % len(mons), self.size_meta,
                       _t("dink3", (120, 112, 100)), x0 + w - 60, yy)
            if top - 26 < yy < bottom:      # only visible headers are tappable
                self._hits.append((x0 + 12, yy - 4, w - 24, 26,
                                   ("asec", key, open_)))
            yy += 28
            if open_:
                for m in mons:
                    yy = self._area_row(x0, yy, w, m, ob, sb)
                if key == self._area_focus:
                    focus_end = yy - start
                yy += 4
        self._unclip()
        m = yy - start - (bottom - top)
        sc.set_max(m if m > 8 else 0)       # micro-overflow reads as jitter
        if self._area_focus is not None:
            # expand-reveal: scroll the minimum that shows the just-opened
            # section; already-visible sections don't move
            vp = bottom - top
            if focus_rel is not None and focus_end is not None \
                    and focus_end - sc.offset > vp:
                want = min(float(focus_rel), float(focus_end - vp))
                sc.offset = max(0.0, min(want, sc.max))
                sc.v = 0.0
            self._area_focus = None
        self._scrollbar(sc, x0 + w - 12, top, bottom - top,
                        _t("surface.ink", (40, 36, 32)), self._accent())
        if leg:
            lx = x0 + 24
            for st, lab in (("caught", "caught"), ("seen", "seen"),
                            ("new", "new")):
                mc = {"caught": (222, 186, 70), "seen": (150, 145, 135),
                      "new": (200, 64, 48)}[st]
                self._fill(lx, y0 + h - 22, 10, 10, mc)
                self._blit(lab, self.size_meta, _t("dink1", (170, 160, 140)),
                           lx + 14, y0 + h - 24)
                lx += 14 + 8 * len(lab) + 20

    def _area_row(self, x0, yy, w, m, ob, sb):
        """One species row: icon + name + dex marker (right of name) + lvl/odds."""
        self._draw_icon(m["dex"], False, x0 + 12, yy - 8, scale=0.6)
        name_w = self._blit(pokemath.species_name(m["dex"]), self.size_body,
                            _t("ink0", (235, 225, 205)), x0 + 62, yy, max_w=150)
        state = pokemath.dex_state(m["dex"], ob, sb)
        mc = {"caught": (222, 186, 70), "seen": (150, 145, 135),
              "new": (200, 64, 48)}.get(state)
        if mc:
            self._fill(x0 + 62 + name_w + 8, yy + 4, 10, 10, mc)
        lv = "Lv%d-%d" % (m["min"], m["max"]) if m["min"] != m["max"] \
            else "Lv%d" % m["min"]
        self._blit(lv, self.size_meta, _t("dink1", (170, 160, 140)),
                   x0 + 238, yy + 3)
        self._blit("%d%%" % m["pct"], self.size_meta,
                   _t("gold1", (222, 186, 70)), x0 + 320, yy + 3)
        return yy + 34

    def _draw_wild(self, x0, y0, w, h, snap):
        enemies = snap.get("enemy") or []
        if not snap.get("in_battle") or not enemies:
            self._draw_area(x0, y0, w, h, snap)
            self._draw_session_strip(x0, y0 + h - 34, w, snap)
            return
        kind = snap.get("battle_kind", "wild")
        e = enemies[0]
        if kind == "trainer":     # card follows the mon that's actually out
            idx = snap.get("enemy_active")
            if isinstance(idx, int) and 0 <= idx < len(enemies):
                e = enemies[idx]
            else:
                e = next((m for m in enemies if m.get("hp", 0) > 0),
                         enemies[0])
        card_h = h - 40
        self._th.nine("card_r12", x0 + 12, y0, w - 24, card_h, 12,
                      tint=_t("surface", (32, 28, 26)))

        # left: sprite + identity
        lx, ly = x0 + 28, y0 + 12
        self._draw_icon(e["dex"], e.get("shiny"), lx, ly, scale=1.8)
        name = e["name"] + (" " + chr(0x2605) if e.get("shiny") else "")
        col = _t("gold1", (222, 186, 70)) if e.get("shiny") else _t(
            "ink0", (235, 225, 205))
        name_w = self._blit(name, self.size_title, col, lx + 130, ly)
        sub = "Lv %d" % e["level"]
        if e.get("gender"):
            sub += "  " + e["gender"]
        if kind == "trainer":
            sub += "  (TRAINER)"
        self._blit(sub, self.size_body, _t("dink1", (170, 160, 140)),
                   lx + 130, ly + 26)
        # dex badge (Pokedex flags): NEW! = never seen, UNCAUGHT = seen not owned
        dex = snap.get("dex") or {}
        ds = pokemath.dex_state(e["dex"], dex.get("owned_bits"),
                                dex.get("seen_bits"))
        badge = ("NEW!", (200, 64, 48), 62) if ds == "new" else \
                ("UNCAUGHT", (210, 150, 40), 118) if ds == "seen" else None
        if badge:
            lbl, col, pw = badge
            bx = lx + 130 + name_w + 14
            self._th.pill(bx, ly + 2, pw, 22, fill=col, alpha=255)
            self._blit_c(lbl, self.size_meta, (245, 235, 220), bx + pw // 2, ly + 5)
        self._type_pills(e.get("types"), lx + 130, ly + 50)
        # HP + status
        self._hp_bar(lx, ly + 110, 250, 16, e["hp"], e["max_hp"])
        hp_lab = "%d / %d" % (e["hp"], e["max_hp"])
        self._blit(hp_lab, self.size_meta, _t("dink1", (170, 160, 140)),
                   lx, ly + 130)
        st = e.get("status", "")
        if st:
            self._th.pill(lx + 200, ly + 128, 46, 20,
                          fill=STATUS_COLOR.get(st, (120, 120, 120)), alpha=245)
            self._blit_c(STATUS_LABEL[st], self.size_meta, (30, 26, 22),
                         lx + 223, ly + 131)

        # catch odds (wild only)
        row_y = ly + 158
        if kind == "wild":
            pct = pokemath.catch_pct(snap["era"], e["dex"], e["max_hp"],
                                     max(1, e["hp"]), e.get("status", ""))
            if pct is not None:
                self._blit("CATCH  %s%%" % pct, self.size_body,
                           _t("gold1", (222, 186, 70)), lx, row_y)
                slp = pokemath.catch_pct(snap["era"], e["dex"], e["max_hp"],
                                         max(1, e["hp"]), "slp")
                if slp is not None and not e.get("status"):
                    self._blit("asleep: %s%%" % slp, self.size_meta,
                               _t("dink2", (150, 140, 120)), lx + 130, row_y + 3)
        if e.get("item"):
            self._blit("Holds an item!", self.size_meta,
                       _t("warn", (222, 170, 60)), lx, row_y + 26)

        # right column: IVs + verdict + hidden power + chain
        rx = x0 + w // 2 + 40
        ry = y0 + 14
        ivs = e.get("ivs") or {}
        mx = 15 if snap["era"] <= 2 else 31
        self._blit("IVs", self.size_meta, _t("dink2", (150, 140, 120)), rx, ry)
        order = ["hp", "atk", "def", "spa", "spd", "spe"]
        for i, k in enumerate(order):
            v = ivs.get(k, 0)
            yy = ry + 20 + i * 22
            self._blit(k.upper(), self.size_meta, _t("dink1", (170, 160, 140)),
                       rx, yy)
            self._th.pill(rx + 44, yy + 3, 110, 10,
                          fill=_t("surface.ink", (40, 36, 32)), alpha=235)
            fw = max(4, int(110 * v / mx))
            good = v >= mx - 1
            self._th.pill(rx + 44, yy + 3, fw, 10,
                          fill=_t("gold1", (222, 186, 70)) if good
                          else self._accent(), alpha=255)
            self._blit(str(v), self.size_meta, _t("ink0", (235, 225, 205)),
                       rx + 162, yy)
        tot = sum(ivs.get(k, 0) for k in order[:4]) if snap["era"] <= 2 else \
            sum(ivs.get(k, 0) for k in order)
        verdict = pokemath.iv_judge(tot, snap["era"])
        self._blit(verdict.upper(), self.size_body,
                   _t("gold1", (222, 186, 70)) if "Outstanding" in verdict
                   else _t("ink0", (235, 225, 205)), rx, ry + 156)
        hp_t = e.get("hidden_power")
        if hp_t:
            self._blit("Hidden Power: %s %d" % (hp_t[0].upper(), hp_t[1]),
                       self.size_meta, _t("dink1", (170, 160, 140)),
                       rx, ry + 182)
        if e.get("nature"):
            self._blit(e["nature"], self.size_meta,
                       _t("dink2", (150, 140, 120)), rx, ry + 202)

        # trainer battle: enemy team rail
        if kind == "trainer" and len(enemies) > 1:
            ty = y0 + card_h - 56
            self._blit("ENEMY TEAM", self.size_meta,
                       _t("dink2", (150, 140, 120)), lx, ty - 16)
            for i, em in enumerate(enemies[:6]):
                exx = lx + i * 74
                self._draw_icon(em["dex"], em.get("shiny"), exx, ty, scale=0.8)
                self._blit("L%d" % em["level"], self.size_meta,
                           _t("dink1", (170, 160, 140)), exx + 16, ty + 44)

        self._draw_session_strip(x0, y0 + h - 34, w, snap, enemy=e)

    def _draw_session_strip(self, x0, y, w, snap, enemy=None):
        s = self.poller.session
        mins = max(1, (time.time() - s["started"]) / 60.0)
        rate = s["encounters"] / (mins / 60.0)
        bits = ["%d encounters" % s["encounters"], "%.0f/hr" % rate]
        if enemy is not None and enemy.get("chain", 0) > 1:
            bits.insert(0, "CHAIN x%d %s" % (enemy["chain"], enemy["name"]))
        if s["shinies"]:
            bits.append("%d SHINY" % s["shinies"])
        self._blit("   -   ".join(bits), self.size_meta,
                   _t("dink2", (150, 140, 120)), x0 + 24, y)

    # ---- PARTY view ---------------------------------------------------------

    def _draw_party(self, x0, y0, w, h, snap):
        party = snap.get("party") or []
        if not party:
            self._blit_c("No Pokemon in party", self.size_body,
                         _t("dink1", (170, 160, 140)), x0 + w // 2, y0 + 30)
            return
        self.party_sel = min(self.party_sel, len(party) - 1)
        row_h = 44
        for i, m in enumerate(party):
            ry = y0 + i * row_h
            focused = i == self.party_sel
            if focused:
                self._th.nine("card_r8", x0 + 10, ry, w // 2 + 30, row_h - 4, 8,
                              tint=_t("surface", (36, 32, 28)))
            self._hits.append((x0 + 10, ry, w // 2 + 30, row_h - 4,
                               ("party", i)))
            self._draw_icon(m["dex"], m.get("shiny"), x0 + 14, ry - 4, scale=0.75)
            nm = (m.get("nick") or m["name"])[:14]
            col = _t("gold1", (222, 186, 70)) if m.get("shiny") else _t(
                "ink0", (235, 225, 205))
            self._blit(nm, self.size_body, col, x0 + 72, ry + 4)
            self._blit("Lv%d" % m["level"], self.size_meta,
                       _t("dink1", (170, 160, 140)), x0 + 224, ry + 8)
            self._hp_bar(x0 + 268, ry + 10, 90, 12, m["hp"], m["max_hp"])
            st = m.get("status", "")
            if st:
                self._th.pill(x0 + 366, ry + 8, 42, 18,
                              fill=STATUS_COLOR.get(st, (120, 120, 120)),
                              alpha=245)
                self._blit_c(STATUS_LABEL[st], self.size_meta, (30, 26, 22),
                             x0 + 387, ry + 10)

        # detail panel for the selected mon (right side)
        m = party[self.party_sel]
        dx = x0 + w // 2 + 56
        dy = y0 + 2
        self._th.nine("card_r12", dx - 8, dy, w - (dx - x0) - 12,
                      h - 12, 12, tint=_t("surface", (32, 28, 26)))
        self._blit((m.get("nick") or m["name"]), self.size_body,
                   _t("ink0", (235, 225, 205)), dx + 6, dy + 8, max_w=170)
        self._type_pills(m.get("types"), dx + 6, dy + 32)
        yy = dy + 60
        for mid, pp in m.get("moves", []):
            if not mid:
                continue
            mv = pokemath.move(mid) or {}
            self._blit(pokemath.move_name(mid), self.size_meta,
                       _t("ink0", (235, 225, 205)), dx + 6, yy, max_w=130)
            self._blit("PP %d" % pp, self.size_meta,
                       _t("dink2", (150, 140, 120)), dx + 142, yy)
            yy += 20
        nx = pokemath.next_moves(m["dex"], min(snap["era"], 5), m["level"], 2)
        if nx:
            lvl, mid = nx[0]
            self._blit("Lv%d: %s" % (lvl, pokemath.move_name(mid)),
                       self.size_meta, _t("gold1", (222, 186, 70)),
                       dx + 6, yy + 6, max_w=190)
            yy += 26
        if m.get("nature"):
            self._blit(m["nature"], self.size_meta,
                       _t("dink1", (170, 160, 140)), dx + 6, yy + 8)
            yy += 22
        hp_t = m.get("hidden_power")
        if hp_t:
            self._blit("HP: %s %d" % (hp_t[0].upper(), hp_t[1]),
                       self.size_meta, _t("dink2", (150, 140, 120)),
                       dx + 6, yy + 8)
        if m.get("friendship") is not None:
            fr = m["friendship"]
            lab = "<3 %d" % fr + ("  MAX" if fr >= 255 else "")
            self._blit(lab, self.size_meta,
                       self._accent() if fr >= 220
                       else _t("dink2", (150, 140, 120)),
                       dx + 6, dy + h - 40)

    # ---- TRAINER view -------------------------------------------------------

    def _draw_trainer(self, x0, y0, w, h, snap):
        t = snap.get("trainer") or {}
        ow = snap.get("overworld") or {}
        dexs = snap.get("dex") or {}
        self._th.nine("card_r12", x0 + 12, y0, w - 24, h - 16, 12,
                      tint=_t("surface", (32, 28, 26)))
        lx, ly = x0 + 32, y0 + 16
        if t.get("name"):
            self._blit(t["name"], self.size_title,
                       _t("ink0", (235, 225, 205)), lx, ly)
        if t.get("tid") is not None:
            self._blit("ID %05d" % t["tid"], self.size_meta,
                       _t("dink2", (150, 140, 120)), lx + 170, ly + 6)
        rows = []
        if t.get("money") is not None:
            rows.append(("MONEY", "$%d" % t["money"]))
        if t.get("coins") is not None:
            rows.append(("COINS", str(t["coins"])))
        if t.get("badges") is not None:
            rows.append(("BADGES", str(t["badges"])))
        if ow.get("map_id") is not None:
            loc = "map %s" % ow["map_id"]
            if "map_group" in ow:
                loc = "%s-%s" % (ow.get("map_group"), ow["map_id"])
            if ow.get("x") is not None:
                loc += "  (%s, %s)" % (ow.get("x"), ow.get("y"))
            rows.append(("WHERE", loc))
        if ow.get("tod"):
            rows.append(("TIME", ow["tod"].upper()))
        yy = ly + 40
        for lab, val in rows:
            self._blit(lab, self.size_meta, _t("dink2", (150, 140, 120)),
                       lx, yy + 3)
            self._blit(val, self.size_body, _t("ink0", (235, 225, 205)),
                       lx + 90, yy)
            yy += 30

        # repel bar
        rep = ow.get("repel")
        if rep is not None:
            self._blit("REPEL", self.size_meta, _t("dink2", (150, 140, 120)),
                       lx, yy + 3)
            self._th.pill(lx + 90, yy + 4, 150, 12,
                          fill=_t("surface.ink", (40, 36, 32)), alpha=235)
            if rep > 0:
                fw = max(4, int(150 * min(1.0, rep / 250.0)))
                self._th.pill(lx + 90, yy + 4, fw, 12,
                              fill=self._accent(), alpha=255)
            self._blit(str(rep), self.size_meta, _t("dink1", (170, 160, 140)),
                       lx + 248, yy + 2)
            yy += 30

        # dex progress
        rx = x0 + w // 2 + 40
        ry = y0 + 20
        if dexs:
            self._blit("POK" + _E + "DEX", self.size_body,
                       _t("ink0", (235, 225, 205)), rx, ry)
            for i, (lab, key) in enumerate((("SEEN", "seen"),
                                            ("CAUGHT", "caught"))):
                v = dexs.get(key)
                if v is None:
                    continue
                yy2 = ry + 32 + i * 30
                self._blit(lab, self.size_meta, _t("dink2", (150, 140, 120)),
                           rx, yy2 + 2)
                self._blit(str(v), self.size_body,
                           _t("gold1", (222, 186, 70)) if key == "caught"
                           else _t("ink0", (235, 225, 205)), rx + 76, yy2)
        src = "DraStic gate" if snap.get("source") == "ds" else "RetroArch"
        self._blit("live via %s" % src, self.size_meta,
                   _t("dink3", (120, 112, 100)), rx, y0 + h - 44)
        if self.poller.save_available() and not snap.get("in_battle"):
            lab = "SAVING..." if self.poller.saving() else "SAVE GAME"
            self._pill_button(lab, lx, y0 + h - 68, 130, 30, False, ("save",))

    # ---- MAP view -----------------------------------------------------------

    def _draw_map(self, x0, y0, w, h, snap):
        """Navigable map of the CURRENT area: pan / zoom / follow over the
        real-tile render (pixel) or the collision grid (block). Body shared
        with the native skin (self._draw_map_body); this path draws only the
        theme header."""
        ow = snap.get("overworld") or {}
        mapname = (ow.get("map_name") or "").upper() or "THIS AREA"
        self._blit(mapname, self.size_body, _t("ink0", (235, 225, 205)),
                   x0 + 24, y0 + 2)
        tb_h = self.MAP_TOOLBAR_H
        map_h = max(80, h - 30 - tb_h - 6)
        self._draw_map_body(x0 + 12, y0 + 26, w - 24, map_h, snap)
        self._draw_map_toolbar(x0 + 12, y0 + 26 + map_h + 6, w - 24, tb_h,
                               self._mapview, None)

    # ---- LOG view -----------------------------------------------------------

    def _draw_log(self, x0, y0, w, h, snap):
        s = self.poller.session
        rows = s["log"]
        if not rows:
            self._blit_c("Encounters will be logged here.", self.size_body,
                         _t("dink1", (170, 160, 140)), x0 + w // 2, y0 + 60)
            return
        sc = self._scr["log"]
        top = y0 + 8
        bot = y0 + h - 6
        self._clip(x0, top, w, bot - top)
        yy = top - int(round(sc.offset))
        now = time.time()
        for (ts, dex, shiny, lvl) in rows:
            self._draw_icon(dex, shiny, x0 + 20, yy - 6, scale=0.6)
            nm = pokemath.species_name(dex) + (" " + chr(0x2605) if shiny else "")
            col = _t("gold1", (222, 186, 70)) if shiny else _t(
                "ink0", (235, 225, 205))
            self._blit(nm, self.size_body, col, x0 + 70, yy)
            self._blit("Lv%d" % lvl, self.size_meta,
                       _t("dink1", (170, 160, 140)), x0 + 240, yy + 3)
            lab = pokemath.fmt_ago(now - ts) + " ago"
            self._blit(lab, self.size_meta, _t("dink3", (120, 112, 100)),
                       x0 + 310, yy + 3)
            yy += 36
        self._unclip()
        m = yy - (top - int(round(sc.offset))) - (bot - top)
        sc.set_max(m if m > 8 else 0)
        self._scrollbar(sc, x0 + w - 12, top, bot - top,
                        _t("surface.ink", (40, 36, 32)), self._accent())

    # -------------------------------------------------------------- input --

    VIEW_ORDER = ("wild", "party", "trainer", "log", "map")

    def _set_view(self, key, auto=False):
        """Single choke point for every view change -- keeps the top-screen
        nav cursor (Pillar 2) in lockstep with the bottom deck."""
        if not auto:
            self._rest_view = key          # your manual pick = the resting view
        if key == self.view:
            return
        self.view = key
        sc = self._scr.get(key)
        if sc is not None:
            sc.reset()                     # every visit starts at the top
        self.poller.set_deck_view(key)

    def _tick_autoview(self, snap):
        """Contextual auto-view: the deck follows the game's live context so it
        feels like part of the game (design intent 2026-07-19: 'always move and react with
        it'). Edge-triggered on the CONTEXT (autoview.next_view) so it only
        switches when the situation changes -- a wild battle jumps to WILD, a
        trainer battle to the enemy CARD, and the overworld hands back to your
        resting view (last manual pick). A manual pick mid-context sticks until
        the context changes again. Never disabled by a manual tap."""
        if not self._auto_view:
            return
        self._ctx, target = autoview.next_view(
            bool(snap.get("in_battle")), snap.get("battle_kind"),
            self._ctx, self._rest_view)
        if target is not None:
            self._set_view(target, auto=True)

    # ---- kinetic scroll (vertical drags routed from catalog._ig_touch) ----

    def _scroll(self):
        """Scroll1D backing the CURRENT view, or None. The in-battle WILD
        card is a fixed layout -- only the out-of-battle AREA list scrolls."""
        if self.view == "wild" and (self.poller.snapshot or {}).get("in_battle"):
            return None
        return self._scr.get(self.view)

    def scroll_press(self, y):
        sc = self._scroll()
        if sc is not None:
            sc.press(y)

    def scroll_drag(self, y):
        sc = self._scroll()
        if sc is not None:
            sc.drag(y)

    def scroll_release(self):
        sc = self._scroll()
        if sc is not None:
            sc.release()

    def scroll_cancel(self):
        sc = self._scroll()
        if sc is not None:
            sc.cancel()

    def scrollable(self):
        """True when the current view's content overflows (max set at draw)."""
        sc = self._scroll()
        return bool(sc is not None and sc.max > 0.0)

    def _haptic_tap(self):
        if self._haptic:
            try:
                self._haptic("tap")
            except Exception:
                pass

    def _border_nav_tap(self, px, panel_w):
        """A tap on the top-screen nav band. Three jobs, in order:
        1. WAKE the bottom deck (reset the catalog idle-dim, like play-start).
        2. If the deck is on ANOTHER page, any nav tap SUMMONS the poketch
           page -- first tap means "come here", nothing else fires.
        3. On the page: tab cells switch the deck view, the BACK cell (right
           of LOG) fires the game's B button. Cell geometry mirrors
           compose_nav_argb: 8px frame inset, tabs + BACK equal cells."""
        cat = getattr(self, "_cat", None)
        if cat is not None:
            try:
                cat._ig_last_touch = time.monotonic()
                cat._dim_a = 0.0
            except Exception:
                pass
            try:
                kinds = cat._page_kinds()
                cur = kinds[max(0, min(cat._ig_page, len(kinds) - 1))]
                if "pkmn" in kinds and cur != "pkmn":
                    cat._set_page(kinds.index("pkmn"))
                    self._haptic_tap()
                    return
            except Exception:
                pass
        inset = 8
        ncell = len(self.VIEW_ORDER) + 1          # tabs + BACK
        cell = (panel_w - 2 * inset) / float(ncell)
        idx = int((px - inset) / cell) if cell > 0 else 0
        idx = max(0, min(ncell - 1, idx))
        if idx >= len(self.VIEW_ORDER):
            self.poller.press_back()
        else:
            self._set_view(self.VIEW_ORDER[idx])
        self._haptic_tap()

    def tap(self, x, y):
        for (hx, hy, hw, hh, action) in self._hits:
            if hx <= x <= hx + hw and hy <= y <= hy + hh:
                if action[0] == "view":
                    self._set_view(action[1])
                elif action[0] == "party":
                    self.party_sel = action[1]
                elif action[0] == "asec":   # accordion header: fold/unfold
                    self.area_open[action[1]] = not action[2]
                    # expanding a section low in the list would open it below
                    # the fold -- next draw scrolls its header to the top
                    self._area_focus = action[1] if not action[2] else None
                elif action[0] == "save":   # CARD view -> gated save sequence
                    self.poller.request_save()
                elif action[0] == "map":        # MAP toolbar buttons
                    mv = self._mapview
                    cmd = action[1]
                    if cmd == "mode":
                        mv.toggle_mode()
                    elif cmd == "follow":
                        mv.toggle_follow()
                    elif cmd == "zin":
                        mv.zoom_in()
                    elif cmd == "zout":
                        mv.zoom_out()
                    elif cmd == "fit":
                        mv.fit()
                    elif cmd == "me":
                        mv.locate()
                    elif cmd.startswith("ov:"):
                        mv.toggle_overlay(cmd[3:])
                elif action[0] == "viewstep":   # bezel side buttons (Poketch)
                    i = self.VIEW_ORDER.index(self.view) if self.view in \
                        self.VIEW_ORDER else 0
                    self._set_view(self.VIEW_ORDER[(i + action[1]) %
                                                   len(self.VIEW_ORDER)])
                if self._haptic:
                    try:
                        self._haptic("tap")
                    except Exception:
                        pass
                return True
        return False

    def tick(self):
        """Battle auto-view + scroll physics (fling decay / spring-back)."""
        now = time.monotonic()
        dt = 0.0 if self._tick_t is None else min(0.1, now - self._tick_t)
        self._tick_t = now
        snap = self.poller.snapshot
        if snap is None:
            return
        sc = self._scroll()
        if sc is not None and dt > 0:
            sc.tick(dt)
        if self.view == "map" and dt > 0:
            self._mapview.tick(dt)
        ow = snap.get("overworld") or {}
        key = (ow.get("map_group"), ow.get("map_id"))
        if key != self._area_key:          # new map -> AREA starts at the top
            self._area_key = key
            self._scr["wild"].reset()
            self.area_open.clear()         # accordion folds back to defaults
        self._tick_autoview(snap)


# ============================================================================
# catalog.py integration (dos_surface.py module-function contract)
# ============================================================================

_POKEMON_SYSTEMS = ("gb", "gbc", "gba", "nds")


def _st(cat):
    v = getattr(cat, "_poketch", None)
    if v is None:
        try:
            v = PoketchView(cat.ren, cat._font,
                            haptic=getattr(cat, "_haptic", None))
        except Exception as e:
            # surface construction failures -- a silent None here makes the
            # page vanish with zero trace (bit us 2026-07-16)
            try:
                with open("/tmp/poketch.log", "a") as f:
                    f.write("%s _st FAILED: %r\n"
                            % (time.strftime("%H:%M:%S"), e))
            except OSError:
                pass
            raise
        try:
            from layout import Rect
            v.configure((0, 0, cat.W, cat.H), 18, 12)
        except Exception:
            v.configure((0, 0, 640, 480), 18, 12)
        v._cat = cat                  # border nav taps poke the idle-dim awake
        cat._poketch = v
    return v


def _sysname(cat):
    gi = getattr(cat, "_game_info", None) or {}
    name = gi.get("systemName") or ""
    if not name and getattr(cat, "cur_sys", None) is not None:
        name = cat.cur_sys.name
    return name


def available(cat):
    """The page exists only while a Pokemon game is being read successfully."""
    v = getattr(cat, "_poketch", None)
    return v is not None and v.poller.active()


def on_launch(cat, sysname):
    if sysname in _POKEMON_SYSTEMS:
        _st(cat).poller.start()


def tick(cat):
    v = getattr(cat, "_poketch", None)
    if v is None:
        if _sysname(cat) in _POKEMON_SYSTEMS:
            _st(cat).poller.start()
        return
    if _sysname(cat) in _POKEMON_SYSTEMS and getattr(cat, "_game_running", False):
        v.poller.start()
    v.tick()


def draw_page(cat, with_strip=True):
    _st(cat).draw(with_strip=with_strip)


def key_tap(cat, x, y):
    _st(cat).tap(x, y)


def scroll_press(cat, y):
    _st(cat).scroll_press(y)


def scroll_drag(cat, y):
    _st(cat).scroll_drag(y)


def scroll_release(cat):
    _st(cat).scroll_release()


def scroll_cancel(cat):
    _st(cat).scroll_cancel()


def scrollable(cat):
    """catalog._ig_touch lock gate: vertical drags become list scroll only
    when the current deck view actually overflows."""
    return _st(cat).scrollable()


def map_grab(cat, x, y):
    """catalog._ig_touch: True when this down should own the whole gesture as a
    2D map pan (MAP view + inside the map surface). Suppresses page-swipe."""
    return _st(cat).map_grab(x, y)


def map_press(cat, x, y):
    _st(cat).map_press(x, y)


def map_drag(cat, x, y):
    _st(cat).map_drag(x, y)


def map_release(cat, x, y):
    _st(cat).map_release(x, y)


def map_cancel(cat):
    _st(cat).map_cancel()


def animating(cat):
    """catalog render-on-demand gate: keep full FPS while a poketch map pan /
    list scroll is still in motion (else it judders at the 2 FPS idle floor)."""
    v = getattr(cat, "_poketch", None)
    return bool(v and v.is_animating())


def owns_touch(cat, kind, x, y):
    return False


def keep_lit(cat):
    v = getattr(cat, "_poketch", None)
    return bool(v and (v.poller.snapshot or {}).get("in_battle"))


def end_game(cat):
    v = getattr(cat, "_poketch", None)
    if v is not None:
        v.poller.stop()
        v.view = "party"
        v._auto_view = True
        v._rest_view = "party"
        v._ctx = None
        v.area_open.clear()
        v._clear_map_tex()
        for sc in v._scr.values():
            sc.reset()
