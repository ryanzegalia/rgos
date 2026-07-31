# SPDX-License-Identifier: GPL-2.0-or-later
# mapview.py -- pan / zoom / follow state for the poketch MAP page. Pure logic
# (no SDL): a maps-style viewer over a source image measured in SCREEN PIXELS
# once scaled. Both render modes share ONE coordinate space -- 16 source px per
# map metatile -- so the player marker and every pan/zoom sum are identical
# whether the surface is the baked real-tile PNG (pixel mode) or the collision
# block grid (block mode). The view layer turns (scale, ox, oy) into SDL draws.
#
# Momentum + rubber-band + spring-back are reused wholesale from scroll.Scroll1D
# (one per axis): the pan offset `o` (image overflow, in SCREEN px) rides a
# Scroll1D whose valid range is [0, image_px - panel_px]. Dragging the map is a
# 1:1 grab (finger px == image px) because everything on this axis is screen px;
# only the player marker crosses source->screen via *scale.

from scroll import Scroll1D

CELL = 16                       # source px per map metatile (both render modes)


class MapView:
    MAX_SCALE = 4.0             # screen px per source px cap (metatile -> 64 px)
    LOCATE_SCALE = 1.6          # zoom used when you tap "locate me"
    ZOOM_STEP = 1.4
    MIN_MARKER = 6
    DOUBLE_TAP_MS = 320.0
    DOUBLE_TAP_PX = 40

    # live map overlays (drawn on the same scale+ox+oy transform). Trainers and
    # items default ON (the high-value ones); warps + HM tiles default OFF to
    # keep a fresh map uncluttered. The view reads these; toolbar chips flip them.
    OVERLAY_KEYS = ("trainers", "items", "warps", "hm")

    def __init__(self):
        self.mode = "pixel"            # "pixel" | "block"
        self.follow = True
        self.overlays = {"trainers": True, "items": True,
                         "warps": False, "hm": False}
        self._scale = None             # None => fit-to-panel (recomputed live)
        self._sx = Scroll1D()          # pan offset o along x (0..iw-panelW)
        self._sy = Scroll1D()
        self._src = (1, 1)             # source dims (px, = cells*CELL)
        self._panel = (1, 1)           # panel dims (screen px)
        self._player = None            # (spx, spy) player source-center px | None
        self._srckey = None            # remake pan when the map identity changes
        self._last_tap = (-1e9, 0, 0)

    # ---- config (called each frame, before layout) ------------------------
    def configure(self, src_w, src_h, panel_w, panel_h, player, srckey):
        if srckey != self._srckey:     # new map -> fit + follow from scratch
            self._srckey = srckey
            self._scale = None
            self.follow = True
            self._sx.reset()
            self._sy.reset()
        self._src = (max(1, int(src_w)), max(1, int(src_h)))
        self._panel = (max(1, int(panel_w)), max(1, int(panel_h)))
        self._player = player

    def _fit(self):
        sw, sh = self._src
        pw, ph = self._panel
        return min(pw / float(sw), ph / float(sh))

    @property
    def scale(self):
        fit = self._fit()
        s = fit if self._scale is None else self._scale
        return max(fit, min(self.MAX_SCALE, s))

    def _axis(self, sc, img, panel, center_px):
        """One axis -> screen offset of the image's top-left vs the panel,
        honoring follow + clamp. Also arms the Scroll1D max. All px screen-space."""
        maxo = img - panel
        if maxo <= 0:                  # image fits -> centered, no pan
            sc.set_max(0.0)
            sc.offset = 0.0
            sc.v = 0.0
            return (panel - img) / 2.0
        sc.set_max(maxo)
        if self.follow and center_px is not None:
            sc.offset = max(0.0, min(maxo, center_px - panel / 2.0))
            sc.v = 0.0
        return -max(0.0, min(maxo, sc.offset))

    def layout(self):
        """-> (scale, ox, oy, iw, ih). ox/oy = image top-left in panel-local px;
        iw/ih = scaled image size. Player-follow + clamps already applied."""
        s = self.scale
        sw, sh = self._src
        iw, ih = sw * s, sh * s
        pw, ph = self._panel
        cx = cy = None
        if self._player is not None:
            cx, cy = self._player[0] * s, self._player[1] * s
        ox = self._axis(self._sx, iw, pw, cx)
        oy = self._axis(self._sy, ih, ph, cy)
        return s, ox, oy, iw, ih

    def player_marker(self):
        """-> (px, py, size) marker box in panel-local px, or None. Shares the
        exact offsets layout() computes this frame."""
        if self._player is None:
            return None
        s, ox, oy, _, _ = self.layout()
        size = max(self.MIN_MARKER, int(CELL * s))
        return (ox + self._player[0] * s, oy + self._player[1] * s, size)

    # ---- gestures (panel-local screen px) ---------------------------------
    def press(self, x, y):
        self._sx.press(x)
        self._sy.press(y)

    def drag(self, x, y):
        self.follow = False            # touching the map = free-roam
        self._sx.drag(x)
        self._sy.drag(y)

    def release(self):
        """-> True when the gesture was a tap (no meaningful pan on either axis)."""
        tx = self._sx.release()
        ty = self._sy.release()
        return tx and ty

    def cancel(self):
        self._sx.cancel()
        self._sy.cancel()

    def tick(self, dt):
        if dt > 0:
            self._sx.tick(dt)
            self._sy.tick(dt)

    def is_animating(self):
        """True while a pan drag or its momentum/spring is still moving. The
        catalog render loop idles at ~2 FPS unless a frame reports 'active', so
        without this the pan juddered at the idle floor."""
        for sc in (self._sx, self._sy):
            if sc.dragging or sc.v != 0.0 \
                    or sc.offset < 0.0 or sc.offset > sc.max:
                return True
        return False

    def tap(self, x, y, now_ms):
        """A tap that landed on the map surface. Double-tap zooms in on it."""
        lt, lx, ly = self._last_tap
        dbl = (now_ms - lt <= self.DOUBLE_TAP_MS
               and abs(x - lx) <= self.DOUBLE_TAP_PX
               and abs(y - ly) <= self.DOUBLE_TAP_PX)
        self._last_tap = (now_ms, x, y)
        if dbl:
            self.zoom_by(self.ZOOM_STEP * 1.3, x, y)
            self._last_tap = (-1e9, 0, 0)
            return True
        return False

    # ---- zoom -------------------------------------------------------------
    @staticmethod
    def _place(sc, img, panel, focus, src_pt, ns):
        """Put src_pt (screen px BEFORE scale, i.e. source px) back under the
        panel-local focus at new scale ns, clamped."""
        maxo = img - panel
        if maxo <= 0:
            sc.set_max(0.0)
            sc.offset = 0.0
            sc.v = 0.0
            return
        want_ox = focus - src_pt * ns          # desired image top-left
        sc.set_max(maxo)
        sc.offset = max(0.0, min(maxo, -want_ox))
        sc.v = 0.0

    def _set_scale(self, ns, fx, fy):
        fit = self._fit()
        ns = max(fit, min(self.MAX_SCALE, ns))
        old = self.scale
        if abs(ns - old) < 1e-6 and self._scale is not None:
            return
        _, ox, oy, _, _ = self.layout()        # current display (may be follow)
        src_x = (fx - ox) / old                # source point under the focus
        src_y = (fy - oy) / old
        self._scale = ns
        self.follow = False
        sw, sh = self._src
        pw, ph = self._panel
        self._place(self._sx, sw * ns, pw, fx, src_x, ns)
        self._place(self._sy, sh * ns, ph, fy, src_y, ns)

    def zoom_by(self, factor, fx=None, fy=None):
        pw, ph = self._panel
        if fx is None:
            fx = pw / 2.0
        if fy is None:
            fy = ph / 2.0
        self._set_scale(self.scale * factor, fx, fy)

    def zoom_in(self):
        self.zoom_by(self.ZOOM_STEP)

    def zoom_out(self):
        self.zoom_by(1.0 / self.ZOOM_STEP)

    def fit(self):
        self._scale = None
        self.follow = False
        self._sx.reset()
        self._sy.reset()

    def locate(self):
        """Center + zoom on the player and keep following as they walk."""
        self.follow = True
        self._scale = max(self._fit(), min(self.MAX_SCALE, self.LOCATE_SCALE))
        self._sx.v = self._sy.v = 0.0

    def toggle_mode(self):
        self.mode = "block" if self.mode == "pixel" else "pixel"

    def toggle_overlay(self, key):
        if key in self.overlays:
            self.overlays[key] = not self.overlays[key]

    def toggle_follow(self):
        self.follow = not self.follow
        if self.follow:
            self._sx.v = self._sy.v = 0.0
