# SPDX-License-Identifier: GPL-2.0-or-later
# osd_toast.py -- volume / brightness OSD pill shown OVER the running game via mako.
#
# Same delivery path as ra_toast.py (compose the whole panel with libcairo, post it as
# the org.freedesktop.Notifications image-data raw-pixel hint -- ROCKNIX's gdk-pixbuf
# has no loader modules so mako can't decode icon FILES), but a different look: a dark
# rounded DSi-style pill with a drawn speaker/sun glyph, a continuous fill bar and the
# percentage. Rapid key presses REPLACE the previous pill instead of stacking: the mako
# notification id is persisted in /tmp/osd_toast.id and passed as replaces_id.
#
# Usage: osd_toast.py volume|brightness|battery <0-100>

import ctypes
import math
import os
import subprocess
import sys

from ra_toast import _cairo, _env

_FMT_ARGB32 = 0
W, H = 320, 56
RADIUS = 14.0
# palette from the shared design tokens (SDL-free import; follows the active deck)
import theme_tokens as _tk


def _rgba(c, a=1.0):
    return (c[0] / 255.0, c[1] / 255.0, c[2] / 255.0, a)


PANEL = _rgba(_tk.T["surface.ink.dim"], 0.93)
ACCENT = _rgba(_tk.T["accent"])
EMPTY = _rgba(_tk.T["line.dark"])
GLYPH = _rgba(_tk.T["dink1"])
_ID_PATH = "/tmp/osd_toast.id"


def _refresh_palette():
    """Re-read the deck tokens (theme_tokens.T mutates in place on a deck switch). This
    module now lives IMPORTED inside the catalog (2026-07-11 -- the per-press python
    spawn was ~0.5s on this SoC), so import-time snapshots would go stale after a
    retheme; compose() refreshes the globals instead."""
    global PANEL, ACCENT, EMPTY, GLYPH
    PANEL = _rgba(_tk.T["surface.ink.dim"], 0.93)
    ACCENT = _rgba(_tk.T["accent"])
    EMPTY = _rgba(_tk.T["line.dark"])
    GLYPH = _rgba(_tk.T["dink1"])


def _cairo_ext(c):
    """Bind the path primitives ra_toast doesn't use (arcs/lines for the pill + glyphs)."""
    P = ctypes.c_void_p
    D = ctypes.c_double
    sig = {
        "cairo_new_sub_path": (None, [P]),
        "cairo_arc": (None, [P, D, D, D, D, D]),
        "cairo_line_to": (None, [P, D, D]),
        "cairo_close_path": (None, [P]),
        "cairo_stroke": (None, [P]),
        "cairo_set_line_width": (None, [P, D]),
        "cairo_set_line_cap": (None, [P, ctypes.c_int]),
    }
    for name, (res, args) in sig.items():
        fn = getattr(c, name)
        fn.restype = res
        fn.argtypes = args
    return c


def _rounded_rect(c, cr, x, y, w, h, r):
    c.cairo_new_sub_path(cr)
    c.cairo_arc(cr, x + w - r, y + r, r, -math.pi / 2, 0)
    c.cairo_arc(cr, x + w - r, y + h - r, r, 0, math.pi / 2)
    c.cairo_arc(cr, x + r, y + h - r, r, math.pi / 2, math.pi)
    c.cairo_arc(cr, x + r, y + r, r, math.pi, 3 * math.pi / 2)
    c.cairo_close_path(cr)


def _speaker(c, cr, cx, cy, s, level):
    """Speaker glyph: box + cone, with 0/1/2 arc waves by level (0 -> muted slash)."""
    c.cairo_set_source_rgba(cr, *GLYPH)
    # box
    c.cairo_rectangle(cr, cx - s * 0.9, cy - s * 0.35, s * 0.5, s * 0.7)
    c.cairo_fill(cr)
    # cone
    c.cairo_new_sub_path(cr)
    c.cairo_move_to(cr, cx - s * 0.45, cy - s * 0.35)
    c.cairo_line_to(cr, cx + s * 0.05, cy - s * 0.85)
    c.cairo_line_to(cr, cx + s * 0.05, cy + s * 0.85)
    c.cairo_line_to(cr, cx - s * 0.45, cy + s * 0.35)
    c.cairo_close_path(cr)
    c.cairo_fill(cr)
    c.cairo_set_line_width(cr, 2.0)
    c.cairo_set_line_cap(cr, 1)   # ROUND
    if level <= 0:
        # mute slash
        c.cairo_new_sub_path(cr)
        c.cairo_move_to(cr, cx + s * 0.25, cy - s * 0.55)
        c.cairo_line_to(cr, cx + s * 0.95, cy + s * 0.55)
        c.cairo_stroke(cr)
        return
    waves = 1 if level < 50 else 2
    for i in range(waves):
        r = s * (0.45 + 0.35 * i)
        c.cairo_new_sub_path(cr)
        c.cairo_arc(cr, cx + s * 0.1, cy, r, -math.pi / 3.2, math.pi / 3.2)
        c.cairo_stroke(cr)


def _sun(c, cr, cx, cy, s):
    c.cairo_set_source_rgba(cr, *GLYPH)
    c.cairo_new_sub_path(cr)
    c.cairo_arc(cr, cx, cy, s * 0.42, 0, 2 * math.pi)
    c.cairo_fill(cr)
    c.cairo_set_line_width(cr, 2.0)
    c.cairo_set_line_cap(cr, 1)
    for i in range(8):
        a = i * math.pi / 4
        c.cairo_new_sub_path(cr)
        c.cairo_move_to(cr, cx + math.cos(a) * s * 0.62, cy + math.sin(a) * s * 0.62)
        c.cairo_line_to(cr, cx + math.cos(a) * s * 0.92, cy + math.sin(a) * s * 0.92)
        c.cairo_stroke(cr)


def _battery(c, cr, cx, cy, s):
    """Battery outline + terminal nub (the fill bar next to it carries the level)."""
    c.cairo_set_source_rgba(cr, *GLYPH)
    c.cairo_set_line_width(cr, 2.0)
    w, h = s * 1.7, s * 1.0
    _rounded_rect(c, cr, cx - w / 2.0, cy - h / 2.0, w, h, 2.5)
    c.cairo_stroke(cr)
    c.cairo_rectangle(cr, cx + w / 2.0 + 1.0, cy - h * 0.25, 3.0, h * 0.5)
    c.cairo_fill(cr)


def compose(kind, value):
    """Return (w, h, straight-RGBA bytes) of the OSD pill."""
    _refresh_palette()
    c = _cairo_ext(_cairo())
    surf = c.cairo_image_surface_create(_FMT_ARGB32, W, H)
    cr = c.cairo_create(surf)
    c.cairo_set_source_rgba(cr, *PANEL)
    _rounded_rect(c, cr, 0.5, 0.5, W - 1.0, H - 1.0, RADIUS)
    c.cairo_fill(cr)
    # glyph
    if kind == "volume":
        _speaker(c, cr, 34, H / 2.0, 13.0, value)
    elif kind == "battery":
        _battery(c, cr, 33, H / 2.0, 13.0)
    else:
        _sun(c, cr, 32, H / 2.0, 13.0)
    # bar
    bx, bw, bh = 64.0, W - 64.0 - 66.0, 10.0
    by = (H - bh) / 2.0
    c.cairo_set_source_rgba(cr, *EMPTY)
    _rounded_rect(c, cr, bx, by, bw, bh, bh / 2.0)
    c.cairo_fill(cr)
    fill = bw * max(0, min(100, value)) / 100.0
    if fill >= bh:
        c.cairo_set_source_rgba(cr, *ACCENT)
        _rounded_rect(c, cr, bx, by, fill, bh, bh / 2.0)
        c.cairo_fill(cr)
    # percent text (freetype face via ra_toast helpers)
    from ra_toast import _ft_face, _font_file
    fp = _font_file()
    if fp:
        face = _ft_face(fp)
        if face:
            cff = c.cairo_ft_font_face_create_for_ft_face(face, 0)
            c.cairo_set_font_face(cr, cff)
            c.cairo_set_font_size(cr, 17.0)
            c.cairo_set_source_rgba(cr, *GLYPH)
            txt = f"{max(0, min(100, value))}%".encode("utf-8")
            c.cairo_move_to(cr, W - 54.0, H / 2.0 + 6.0)
            c.cairo_show_text(cr, txt)
    c.cairo_surface_flush(surf)
    stride = c.cairo_image_surface_get_stride(surf)
    data = ctypes.string_at(c.cairo_image_surface_get_data(surf), stride * H)
    # ARGB32 premultiplied little-endian (BGRA in memory) -> straight RGBA
    out = bytearray(W * H * 4)
    for row in range(H):
        base = row * stride
        o = row * W * 4
        for px in range(W):
            b = data[base + px * 4 + 0]
            g = data[base + px * 4 + 1]
            r = data[base + px * 4 + 2]
            a = data[base + px * 4 + 3]
            if a not in (0, 255):
                r = min(255, r * 255 // a)
                g = min(255, g * 255 // a)
                b = min(255, b * 255 // a)
            out[o + px * 4 + 0] = r
            out[o + px * 4 + 1] = g
            out[o + px * 4 + 2] = b
            out[o + px * 4 + 3] = a
    return W, H, bytes(out)


def _send(w, h, rgba, timeout_ms):
    replaces = "0"
    try:
        with open(_ID_PATH) as f:
            replaces = str(int(f.read().strip() or 0))
    except (OSError, ValueError):
        pass
    args = ["busctl", "--user", "call", "org.freedesktop.Notifications",
            "/org/freedesktop/Notifications", "org.freedesktop.Notifications", "Notify",
            "susssasa{sv}i", "OSD", replaces, "", "", "", "0",
            "1", "image-data", "(iiibiiay)",
            str(w), str(h), str(w * 4), "true", "8", "4",
            str(len(rgba))] + [str(byte) for byte in rgba] + [str(timeout_ms)]
    res = subprocess.run(args, env=_env(), stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, timeout=25, check=True)
    out = res.stdout.decode("ascii", "replace").split()   # "u <id>"
    if len(out) == 2 and out[0] == "u":
        try:
            with open(_ID_PATH, "w") as f:
                f.write(out[1])
        except OSError:
            pass


if __name__ == "__main__":
    kind = sys.argv[1] if len(sys.argv) > 1 else "volume"
    try:
        value = int(float(sys.argv[2])) if len(sys.argv) > 2 else 0
    except ValueError:
        value = 0
    w, h, rgba = compose(kind, value)
    _send(w, h, rgba, 1500)