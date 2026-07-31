# SPDX-License-Identifier: GPL-2.0-or-later
# poketch_border.py -- Pillar 2 render beachhead: a persistent, live status/tab strip drawn
# into the TOP panel's bottom border OVER the running GBA game, via mako (zwlr_layer_shell
# overlay). Same delivery path as ra_toast/osd_toast: compose the whole strip with libcairo
# and hand mako the raw pixels as the org.freedesktop.Notifications image-data hint (ROCKNIX
# gdk-pixbuf has no loader modules so mako cannot decode icon FILES). Posted under app-name
# "PoketchBorder" (mako section: transparent chrome-less transport, bottom-anchored,
# default-timeout=0 = sticky), refreshed IN PLACE via replaces_id (/tmp/poketch_border.id)
# only when the content changes (avoids re-serializing ~140KB of pixels every poll tick).
#
# The render (this file) and the INPUT (tapping a tab chip) are decoupled, exactly like
# Pillar 1's game-menu conversion: the top-panel evdev reader (touchconv) maps a tap that
# lands in the border region -> a tab action, so mako never needs to be interactive.
#
# SPIKE 2026-07-18: proves the persistent-strip-over-game render path. Live poller data +
# real tabs + the game-viewport shrink that opens the border come next.
#
# Usage: poketch_border.py [--heal] [--clear] ["headline"] ["field"]

import ctypes
import math
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "poketch"))

from ra_toast import _cairo, _env, _ft_face, _font_file, _surface_to_rgba, _TextExtents, heal_mako
from notify_bus import NotifyBus
from native_chrome_cairo import ChromeSet, _ext_cairo, TILE
import json as _json
import theme_tokens as _tk

_DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "poketch", "data")
_CTL_JSON = "/tmp/poketch_border.json"   # poller writes {chrome, frame, tabs, active}
_CHROME_CACHE = {}
NAV_TABS = ["WILD", "PARTY", "CARD", "LOG"]

_FMT_ARGB32 = 0
STRIP_W, STRIP_H = 640, 54          # logical size = the bottom border band (640x480 - 640x426)
# mako applies a buffer scale of 2 to its notification surface on this compositor (the output
# reports scale 1.0, yet a 640px image renders at 320px physical). So render at 2x and let mako
# downscale it back to a crisp 640x54 physical strip that spans the full panel width.
RENDER_SCALE = 2
_ID_PATH = "/tmp/poketch_border.id"
_CTL_PATH = "/tmp/poketch_border.ctl"   # poller writes 'headline<TAB>field<TAB>active' here

try:
    TITLE_SIZE = float(_tk.TYPE["title"])
    BODY_SIZE = float(_tk.TYPE["body"])
except Exception:
    TITLE_SIZE, BODY_SIZE = 20.0, 15.0


def _rgba(c, a=1.0):
    return (c[0] / 255.0, c[1] / 255.0, c[2] / 255.0, a)


# Palette = the poketch deck's OWN design tokens (theme_tokens), so the border matches the
# bottom deck and follows the active deck theme -- never a foreign brand look. Same approach
# ra_toast/osd_toast use. The accent is the deck's reserved cyan focus/selection signal.
PANEL = _rgba(_tk.T["bg.center"], 0.97)          # LIGHT deck chrome -- matches the bottom deck
ACCENT = _rgba(_tk.T["accent"])                  # cyan device-seam + active-tab fill
INK = _rgba(_tk.T["ink0"])                       # dark primary ink (wordmark)
DIM = _rgba(_tk.T["ink1"])                       # dark secondary ink (field + inactive tab label)
CHIP_BG = _rgba(_tk.T["surface.dim"])            # light-gray inactive tab chip
ACTIVE_LABEL = _rgba(_tk.on_color(_tk.T["accent"]))  # readable label ON the cyan active chip


def _rr(c, cr, x, y, w, h, r):
    c.cairo_new_sub_path(cr)
    c.cairo_arc(cr, x + w - r, y + r, r, -math.pi / 2, 0)
    c.cairo_arc(cr, x + w - r, y + h - r, r, 0, math.pi / 2)
    c.cairo_arc(cr, x + r, y + h - r, r, math.pi / 2, math.pi)
    c.cairo_arc(cr, x + r, y + r, r, math.pi, 3 * math.pi / 2)
    c.cairo_close_path(cr)


def _text(c, cr, cff, size, rgba, x, y, s):
    c.cairo_set_font_face(cr, cff)
    c.cairo_set_font_size(cr, float(size))
    c.cairo_set_source_rgba(cr, *rgba)
    c.cairo_move_to(cr, x, y)
    c.cairo_show_text(cr, s.encode("utf-8"))


def _text_w(c, cr, cff, size, s):
    c.cairo_set_font_face(cr, cff)
    c.cairo_set_font_size(cr, float(size))
    te = _TextExtents()
    c.cairo_text_extents(cr, s.encode("utf-8"), ctypes.byref(te))
    return te.x_advance


def _new_cff(c):
    fp = _font_file()
    face = _ft_face(fp) if fp else None
    return c.cairo_ft_font_face_create_for_ft_face(face, 0) if face else None


def _paint(c, cr, cff, w, h, headline, field, tabs, active):
    """Draw the strip in an w x h logical space. Shared by the mako (2x) and layer (1x) paths."""
    # panel + a 2px accent hairline along the top edge (the "device seam")
    c.cairo_set_source_rgba(cr, *PANEL)
    c.cairo_rectangle(cr, 0, 0, w, h)
    c.cairo_fill(cr)
    c.cairo_set_source_rgba(cr, *ACCENT)
    c.cairo_rectangle(cr, 0, 0, w, 2)
    c.cairo_fill(cr)
    if not cff:
        return
    # left: wordmark (E-acute built as an escape -- mojibake guard blocks accented bytes)
    wm = "POK" + chr(0xC9) + "TCH"
    base = h - 18
    _text(c, cr, cff, TITLE_SIZE, INK, 12, base, wm)
    wmw = _text_w(c, cr, cff, TITLE_SIZE, wm)
    # live field (poller data lands here next)
    _text(c, cr, cff, BODY_SIZE, DIM, int(12 + wmw + 18), base - 1, field)
    # right: tab chips (touchconv maps a border tap -> tab action, decoupled like Pillar 1)
    chw, gap, chh = 74, 8, 30
    n = len(tabs)
    x0 = w - (chw * n + gap * (n - 1)) - 12
    cy = (h - chh) / 2.0 + 1.0
    for i, t in enumerate(tabs):
        cx = x0 + i * (chw + gap)
        c.cairo_set_source_rgba(cr, *(ACCENT if i == active else CHIP_BG))
        _rr(c, cr, cx, cy, chw, chh, 8)
        c.cairo_fill(cr)
        tw = _text_w(c, cr, cff, BODY_SIZE, t)
        _text(c, cr, cff, BODY_SIZE, ACTIVE_LABEL if i == active else DIM,
              cx + (chw - tw) / 2.0, cy + chh / 2.0 + 6.0, t)


def compose(headline, field, tabs=("INFO", "DEX", "MAP"), active=0):
    """(w, h, straight-RGBA) for the mako path (2x render)."""
    c = _cairo()
    cff = _new_cff(c)
    pw, ph = STRIP_W * RENDER_SCALE, STRIP_H * RENDER_SCALE
    surf = c.cairo_image_surface_create(_FMT_ARGB32, pw, ph)
    cr = c.cairo_create(surf)
    c.cairo_scale(cr, RENDER_SCALE, RENDER_SCALE)
    _paint(c, cr, cff, STRIP_W, STRIP_H, headline, field, tabs, active)
    out = _surface_to_rgba(c, surf, pw, ph)
    c.cairo_destroy(cr)
    c.cairo_surface_destroy(surf)
    return out


def compose_argb(headline, field, w=STRIP_W, h=STRIP_H, tabs=("INFO", "DEX", "MAP"), active=0):
    """(stride, h, premultiplied-ARGB8888 bytes) for the wl_shm layer surface -- exact w x h,
    no scaling. cairo ARGB32 native-endian == wl_shm ARGB8888 (premultiplied BGRA bytes)."""
    c = _cairo()
    cff = _new_cff(c)
    surf = c.cairo_image_surface_create(_FMT_ARGB32, w, h)
    cr = c.cairo_create(surf)
    _paint(c, cr, cff, w, h, headline, field, tabs, active)
    c.cairo_surface_flush(surf)
    stride = c.cairo_image_surface_get_stride(surf)
    data = ctypes.string_at(c.cairo_image_surface_get_data(surf), stride * h)
    c.cairo_destroy(cr)
    c.cairo_surface_destroy(surf)
    return stride, h, data


def _get_chrome(c, chrome_dir):
    if not chrome_dir:
        return None
    cs = _CHROME_CACHE.get(chrome_dir)
    if cs is None:
        cs = ChromeSet(c, chrome_dir, _DATA_DIR)
        _CHROME_CACHE[chrome_dir] = cs
    return cs


def _auto_chrome():
    """Standalone fallback: newest skin cache with a chrome/ dir (the poller normally names it)."""
    import glob
    best = None
    for d in glob.glob("/storage/poketch/skins/*/"):
        if os.path.isdir(os.path.join(d, "chrome")):
            if best is None or os.path.getmtime(d) > os.path.getmtime(best):
                best = d
    return best.rstrip("/") if best else None


def _red_cursor(c, cr, x, y, s):
    """FRLG-style red right-pointing selection cursor."""
    c.cairo_set_source_rgba(cr, 0.86, 0.05, 0.05, 1.0)
    c.cairo_move_to(cr, x, y)
    c.cairo_line_to(cr, x + s, y + s * 0.5)
    c.cairo_line_to(cr, x, y + s)
    c.cairo_close_path(cr)
    c.cairo_fill(cr)


def _px_back_arrow(c, cr, x, cy, px, rgba=(80 / 255.0, 80 / 255.0, 80 / 255.0, 1.0)):
    """Chunky left-pointing PIXEL arrow (staircase triangle + tail), drawn in
    px-sized squares so it reads as game art next to the bitmap font. Returns
    the arrow's total width. `cy` is the vertical center."""
    c.cairo_set_source_rgba(cr, *rgba)
    for i in range(4):                       # staircase head: 1,3,5,7 px tall
        hh = (2 * i + 1) * px
        c.cairo_rectangle(cr, x + i * px, cy - hh / 2.0, px, hh)
        c.cairo_fill(cr)
    c.cairo_rectangle(cr, x + 4 * px, cy - 1.5 * px, 3 * px, 3 * px)  # tail
    c.cairo_fill(cr)
    return 7 * px


def compose_nav_argb(w, h, tabs, active, chrome_dir=None, frame_idx=1):
    """PURE-NAV bar in the game's OWN font + window frame (falls back to the deck theme if the
    ROM chrome is not cached). Returns (stride, h, premultiplied ARGB8888) for the layer buffer."""
    c = _ext_cairo(_cairo())
    surf = c.cairo_image_surface_create(_FMT_ARGB32, w, h)
    cr = c.cairo_create(surf)
    chrome = _get_chrome(c, chrome_dir)
    if chrome and chrome.ok:
        fs = 1                                   # frame tile scale -> 8px native border
        fr = chrome.frame(frame_idx)
        if fr and fr.ok:
            fr.draw(cr, 0, 0, w, h, fs)
        else:
            c.cairo_set_source_rgba(cr, *_rgba(_tk.T["bg.center"]))
            c.cairo_rectangle(cr, 0, 0, w, h)
            c.cairo_fill(cr)
        font = chrome.font_dark
        fscale = 2                               # 32px glyphs (fit the ~38px interior)
        gh = 16 * fscale
        inset = TILE * fs
        int_w = w - 2 * inset
        # last cell = BACK (fires the game's B button); same width as a tab
        cell = int_w / float(len(tabs) + 1)
        ty = inset + (h - 2 * inset - gh) / 2.0
        for i, t in enumerate(tabs):
            lw = font.measure(t, fscale)
            cx = inset + i * cell
            lx = cx + (cell - lw) / 2.0
            if i == active:
                _red_cursor(c, cr, lx - 18, ty + gh * 0.18, gh * 0.55)
            font.draw(cr, t, lx, ty, fscale)
        # BACK cell: chunky pixel left-arrow + label, in the same game font
        bl = "BACK"
        aw = 7 * 4                               # arrow width at 4px pixels
        blw = font.measure(bl, fscale)
        bx = inset + len(tabs) * cell + (cell - (aw + 10 + blw)) / 2.0
        _px_back_arrow(c, cr, bx, ty + gh / 2.0, 4)
        font.draw(cr, bl, bx + aw + 10, ty, fscale)
    else:
        _paint_nav_theme(c, cr, w, h, tabs, active)
    c.cairo_surface_flush(surf)
    stride = c.cairo_image_surface_get_stride(surf)
    data = ctypes.string_at(c.cairo_image_surface_get_data(surf), stride * h)
    c.cairo_destroy(cr)
    c.cairo_surface_destroy(surf)
    return stride, h, data


def _paint_nav_theme(c, cr, w, h, tabs, active):
    """Fallback nav (no ROM chrome): light deck chrome + TTF tab chips, cyan active."""
    cff = _new_cff(c)
    c.cairo_set_source_rgba(cr, *PANEL)
    c.cairo_rectangle(cr, 0, 0, w, h)
    c.cairo_fill(cr)
    c.cairo_set_source_rgba(cr, *ACCENT)
    c.cairo_rectangle(cr, 0, 0, w, 2)
    c.cairo_fill(cr)
    if not cff:
        return
    chh = 34
    cy = (h - chh) / 2.0 + 1.0
    cell = (w - 16) / float(len(tabs) + 1)       # last cell = BACK
    for i, t in enumerate(tabs):
        cx = 8 + i * cell
        c.cairo_set_source_rgba(cr, *(ACCENT if i == active else CHIP_BG))
        _rr(c, cr, cx + 4, cy, cell - 8, chh, 8)
        c.cairo_fill(cr)
        tw = _text_w(c, cr, cff, TITLE_SIZE, t)
        _text(c, cr, cff, TITLE_SIZE, ACTIVE_LABEL if i == active else DIM,
              cx + (cell - tw) / 2.0, cy + chh / 2.0 + 7.0, t)
    bx = 8 + len(tabs) * cell
    c.cairo_set_source_rgba(cr, *CHIP_BG)
    _rr(c, cr, bx + 4, cy, cell - 8, chh, 8)
    c.cairo_fill(cr)
    blw = _text_w(c, cr, cff, TITLE_SIZE, "BACK")
    ax = bx + (cell - (21 + 8 + blw)) / 2.0
    _px_back_arrow(c, cr, ax, cy + chh / 2.0, 3, DIM)
    _text(c, cr, cff, TITLE_SIZE, DIM, ax + 21 + 8, cy + chh / 2.0 + 7.0, "BACK")


def _replaces_id():
    try:
        with open(_ID_PATH) as f:
            return str(int(f.read().strip() or 0))
    except (OSError, ValueError):
        return "0"


def show(headline, field, timeout_ms=0):
    """Compose the strip and push it to mako over the in-process D-Bus client (no busctl
    ARG_MAX ceiling, so the full 2x buffer goes through). replaces_id refreshes in place."""
    w, h, rgba = compose(headline, field)
    try:
        rid = int(_replaces_id())
    except ValueError:
        rid = 0
    bus = NotifyBus()
    try:
        nid = bus.notify_image("PoketchBorder", rid, w, h, rgba, timeout_ms)
    finally:
        bus.close()
    if nid:
        try:
            with open(_ID_PATH, "w") as f:
                f.write(str(nid))
        except OSError:
            pass


def clear():
    rid = _replaces_id()
    if rid != "0":
        subprocess.run(["busctl", "--user", "call", "org.freedesktop.Notifications",
                        "/org/freedesktop/Notifications", "org.freedesktop.Notifications",
                        "CloseNotification", "u", rid],
                       env=_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=10)
    try:
        os.remove(_ID_PATH)
    except OSError:
        pass


def wl_run():
    """Daemon: open the wlr-layer-shell strip on the top panel and paint the PURE-NAV bar in the
    running game's native font + window frame. Deterministic geometry (exact 640x54, bottom of
    DSI-2). Config is a JSON control file the poller writes: {chrome, frame, tabs, active}. We
    repaint on any mtime change of it and hold the surface until closed."""
    import select
    from wl_layer import LayerStrip, ANCHOR_BOTTOM, ANCHOR_LEFT, ANCHOR_RIGHT

    strip = LayerStrip()
    cw, ch = strip.open(0, STRIP_H, ANCHOR_BOTTOM | ANCHOR_LEFT | ANCHOR_RIGHT,
                        output_name="DSI-2")
    w = cw or STRIP_W
    h = ch or STRIP_H

    def read_cfg():
        try:
            with open(_CTL_JSON) as f:
                return _json.load(f) or {}
        except (OSError, ValueError):
            return {}

    def paint():
        cfg = read_cfg()
        tabs = cfg.get("tabs") or NAV_TABS
        active = int(cfg.get("active", 0))
        chrome = cfg.get("chrome") or _auto_chrome()
        frame = int(cfg.get("frame", 1))
        stride, hh, data = compose_nav_argb(w, h, tabs, active, chrome, frame)
        strip.set_pixels(data, stride, w, hh)

    paint()
    print("wl-nav painted %dx%d on %s" % (w, h, strip.output_name), flush=True)
    last_mtime = -1.0
    # 60ms control-file poll: a tab tap must repaint the cursor faster than the
    # eye tracks the finger (0.5s here read as lag). tmpfs stat is ~free.
    while not strip.closed:
        try:
            mt = os.path.getmtime(_CTL_JSON)
        except OSError:
            mt = 0.0
        if mt != last_mtime:
            last_mtime = mt
            paint()
        r, _, _ = select.select([strip.sock], [], [], 0.06)
        if r:
            strip._pump()


if __name__ == "__main__":
    argv = sys.argv[1:]
    if "--wl" in argv:
        wl_run()
        sys.exit(0)
    if "--heal" in argv:
        argv = [a for a in argv if a != "--heal"]
        heal_mako()
    if "--clear" in argv:
        clear()
        print("cleared")
        sys.exit(0)
    headline = argv[0] if argv else "READY"
    field = argv[1] if len(argv) > 1 else "Pillar 2 border strip -- live surface over the game"
    show(headline, field, 0)
    print("posted")
