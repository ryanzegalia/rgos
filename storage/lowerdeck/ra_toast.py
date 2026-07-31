# SPDX-License-Identifier: GPL-2.0-or-later
# ra_toast.py -- the over-game notification card family (RetroAchievements), shown on the
# TOP screen via mako. Two cards, one visual language (dark DSi panel, rounded 14, #44AAEE
# accent -- same family as osd_toast's volume pill):
#
#   unlock   badge + "Achievement Unlocked" + "<name> (<points>)"
#   summary  session-start card: BIG game icon + title + "<earned> of <total>" + progress
#            bar (the RetroArch native summary look I love, in our theme)
#
# Why a full composite (not mako styling): ROCKNIX's gdk-pixbuf has no image-loader
# modules, so mako can't decode an icon file; and mako's card styling can't reproduce
# this layout anyway. So we COMPOSE the whole card with libcairo + libfreetype (both
# on-device, independent of gdk-pixbuf) and hand mako the finished panel as the raw-pixel
# "image-data" hint (which needs no loader). mako's [app-name="RetroAchievements"] section
# is a transparent, chrome-less transport so the panel we draw IS the toast.
#
# Dispatch: catalog._tick_cheevos is the ONE caller for both cards (its proxy-state diff
# covers RetroArch, DraStic/RGStic and PPSSPP identically); ra_engine no longer spawns
# directly. CLI:
#   ra_toast.py <badge.png> <title> <subtitle> [timeout_ms]                    # unlock
#   ra_toast.py --summary <icon.png> <title> <earned> <total> [timeout] [delay_s]

import ctypes
import math
import os
import subprocess
import sys
import time

FONT_PATHS = [
    "/storage/lowerdeck/assets/retroarch.ttf",
    "/usr/share/fonts/liberation/LiberationSans-Regular.ttf",
]
# palette + type from the shared design tokens (SDL-free; follows the active deck)
import theme_tokens as _tk


def _rgba(c, a=1.0):
    return (c[0] / 255.0, c[1] / 255.0, c[2] / 255.0, a)


FONT_SIZE = float(_tk.TYPE["header"])   # unlock card text
TITLE_SIZE = float(_tk.TYPE["title"])   # summary card game title
SUB_SIZE = float(_tk.TYPE["body"])      # summary card progress line

_FMT_ARGB32 = 0
RADIUS = 14.0
PANEL_RGBA = _rgba(_tk.T["surface.ink.dim"], 0.93)   # the family panel (osd_toast pill)
FAINT_RGBA = _rgba(_tk.T["ink2"])                    # secondary text
BRIGHT_RGBA = _rgba(_tk.T["bg.center"])              # primary text
ACCENT_RGBA = _rgba(_tk.T["accent"])
TRACK_RGBA = _rgba(_tk.T["line.dark"])
_BADGE_URL = "https://media.retroachievements.org/Badge/{}.png"
_IMAGE_URL = "https://media.retroachievements.org/Images/{}.png"


class _FontExtents(ctypes.Structure):
    _fields_ = [("ascent", ctypes.c_double), ("descent", ctypes.c_double),
                ("height", ctypes.c_double), ("max_x_advance", ctypes.c_double),
                ("max_y_advance", ctypes.c_double)]


class _TextExtents(ctypes.Structure):
    _fields_ = [("x_bearing", ctypes.c_double), ("y_bearing", ctypes.c_double),
                ("width", ctypes.c_double), ("height", ctypes.c_double),
                ("x_advance", ctypes.c_double), ("y_advance", ctypes.c_double)]


def _cairo():
    c = ctypes.CDLL("libcairo.so.2")
    P = ctypes.c_void_p
    D = ctypes.c_double
    sig = {
        "cairo_image_surface_create": (P, [ctypes.c_int, ctypes.c_int, ctypes.c_int]),
        "cairo_image_surface_create_from_png": (P, [ctypes.c_char_p]),
        "cairo_create": (P, [P]),
        "cairo_destroy": (None, [P]),
        "cairo_surface_destroy": (None, [P]),
        "cairo_surface_status": (ctypes.c_int, [P]),
        "cairo_surface_flush": (None, [P]),
        "cairo_image_surface_get_data": (ctypes.POINTER(ctypes.c_ubyte), [P]),
        "cairo_image_surface_get_width": (ctypes.c_int, [P]),
        "cairo_image_surface_get_height": (ctypes.c_int, [P]),
        "cairo_image_surface_get_stride": (ctypes.c_int, [P]),
        "cairo_set_source_rgba": (None, [P, D, D, D, D]),
        "cairo_rectangle": (None, [P, D, D, D, D]),
        "cairo_fill": (None, [P]),
        "cairo_paint": (None, [P]),
        "cairo_save": (None, [P]),
        "cairo_restore": (None, [P]),
        "cairo_translate": (None, [P, D, D]),
        "cairo_scale": (None, [P, D, D]),
        "cairo_set_source_surface": (None, [P, P, D, D]),
        "cairo_ft_font_face_create_for_ft_face": (P, [P, ctypes.c_int]),
        "cairo_set_font_face": (None, [P, P]),
        "cairo_set_font_size": (None, [P, D]),
        "cairo_font_extents": (None, [P, P]),
        "cairo_text_extents": (None, [P, ctypes.c_char_p, P]),
        "cairo_move_to": (None, [P, D, D]),
        "cairo_show_text": (None, [P, ctypes.c_char_p]),
        # path/clip primitives for the rounded family look
        "cairo_new_sub_path": (None, [P]),
        "cairo_arc": (None, [P, D, D, D, D, D]),
        "cairo_line_to": (None, [P, D, D]),
        "cairo_close_path": (None, [P]),
        "cairo_clip": (None, [P]),
    }
    for name, (res, args) in sig.items():
        fn = getattr(c, name)
        fn.restype = res
        fn.argtypes = args
    return c


def _ft_face(path):
    ft = ctypes.CDLL("libfreetype.so.6")
    ft.FT_Init_FreeType.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
    ft.FT_New_Face.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long,
                               ctypes.POINTER(ctypes.c_void_p)]
    lib = ctypes.c_void_p()
    if ft.FT_Init_FreeType(ctypes.byref(lib)) != 0:
        return None
    face = ctypes.c_void_p()
    if ft.FT_New_Face(lib, path.encode("utf-8"), 0, ctypes.byref(face)) != 0:
        return None
    return face   # lib/face intentionally leaked: the process is one-shot per toast


def _font_file():
    for p in FONT_PATHS:
        if os.path.exists(p):
            return p
    return None


def _rounded(c, cr, x, y, w, h, r):
    c.cairo_new_sub_path(cr)
    c.cairo_arc(cr, x + w - r, y + r, r, -math.pi / 2, 0)
    c.cairo_arc(cr, x + w - r, y + h - r, r, 0, math.pi / 2)
    c.cairo_arc(cr, x + r, y + h - r, r, math.pi / 2, math.pi)
    c.cairo_arc(cr, x + r, y + r, r, math.pi, 3 * math.pi / 2)
    c.cairo_close_path(cr)


def _draw_image(c, cr, png_path, x, y, size, radius):
    """Paint a PNG scaled into a rounded square at (x, y). Silently skips on any load
    problem -- a missing icon must never cost the card."""
    if not png_path:
        return False
    surf = c.cairo_image_surface_create_from_png(png_path.encode("utf-8"))
    ok = bool(surf) and c.cairo_surface_status(surf) == 0
    if ok:
        w = c.cairo_image_surface_get_width(surf)
        h = c.cairo_image_surface_get_height(surf)
        if w > 0 and h > 0:
            c.cairo_save(cr)
            _rounded(c, cr, x, y, size, size, radius)
            c.cairo_clip(cr)
            c.cairo_translate(cr, x, y)
            c.cairo_scale(cr, size / float(w), size / float(h))
            c.cairo_set_source_surface(cr, surf, 0.0, 0.0)
            c.cairo_paint(cr)
            c.cairo_restore(cr)
    if surf:
        c.cairo_surface_destroy(surf)
    return ok


def _surface_to_rgba(c, surf, w, h):
    """ARGB32 (premultiplied, native-endian -> B,G,R,A bytes) -> straight RGBA."""
    c.cairo_surface_flush(surf)
    stride = c.cairo_image_surface_get_stride(surf)
    raw = ctypes.string_at(c.cairo_image_surface_get_data(surf), stride * h)
    out = bytearray(w * h * 4)
    o = 0
    for y in range(h):
        base = y * stride
        for x in range(w):
            i = base + x * 4
            b, g, r, a = raw[i], raw[i + 1], raw[i + 2], raw[i + 3]
            if a and a != 255:
                r = min(255, (r * 255) // a)
                g = min(255, (g * 255) // a)
                b = min(255, (b * 255) // a)
            out[o] = r; out[o + 1] = g; out[o + 2] = b; out[o + 3] = a
            o += 4
    return w, h, bytes(out)


def _fonted(c, cr, cff, size):
    c.cairo_set_font_face(cr, cff)
    c.cairo_set_font_size(cr, float(size))
    fe = _FontExtents()
    c.cairo_font_extents(cr, ctypes.byref(fe))
    return fe


def _text_w(c, cr, txt):
    te = _TextExtents()
    c.cairo_text_extents(cr, txt.encode("utf-8"), ctypes.byref(te))
    return te.x_advance


def compose_rgba(badge_path, title, subtitle, font_size=FONT_SIZE):
    """The UNLOCK card: rounded family panel, badge left, two text lines."""
    fp = _font_file()
    if not fp:
        return None
    c = _cairo()
    face = _ft_face(fp)
    if not face:
        return None
    cff = c.cairo_ft_font_face_create_for_ft_face(face, 0)

    # --- metrics pass ---
    tmp = c.cairo_image_surface_create(_FMT_ARGB32, 8, 8)
    mcr = c.cairo_create(tmp)
    fe = _fonted(c, mcr, cff, font_size)
    lh = fe.height
    pad = lh * (2.0 / 3.0)
    panel_h = int(round(lh * 4.0))
    badge_sq = panel_h - 12.0            # inset badge, rounded -- the family look
    text_w = max(_text_w(c, mcr, title), _text_w(c, mcr, subtitle))
    panel_w = int(round(6.0 + badge_sq + pad + text_w + pad))
    c.cairo_destroy(mcr); c.cairo_surface_destroy(tmp)

    # --- draw pass ---
    surf = c.cairo_image_surface_create(_FMT_ARGB32, panel_w, panel_h)
    cr = c.cairo_create(surf)
    c.cairo_set_source_rgba(cr, *PANEL_RGBA)
    _rounded(c, cr, 0.5, 0.5, panel_w - 1.0, panel_h - 1.0, RADIUS)
    c.cairo_fill(cr)
    _draw_image(c, cr, badge_path, 6.0, 6.0, badge_sq, 8.0)

    fe = _fonted(c, cr, cff, font_size)
    tx = 6.0 + badge_sq + pad
    c.cairo_set_source_rgba(cr, *FAINT_RGBA)
    c.cairo_move_to(cr, tx, lh + fe.ascent * 0.6)
    c.cairo_show_text(cr, title.encode("utf-8"))
    c.cairo_set_source_rgba(cr, *BRIGHT_RGBA)
    c.cairo_move_to(cr, tx, panel_h - lh + fe.descent)
    c.cairo_show_text(cr, subtitle.encode("utf-8"))

    out = _surface_to_rgba(c, surf, panel_w, panel_h)
    c.cairo_destroy(cr); c.cairo_surface_destroy(surf)
    return out


def compose_text(title, subtitle, font_size=FONT_SIZE):
    """A badge-less two-line card in the family panel -- the themed 'press again to quit'
    warning (line 1 bright = the action, line 2 faint = the consequence). Same DSi panel +
    delivery as the unlock card so every quit gesture warns in ONE visual language."""
    fp = _font_file()
    if not fp:
        return None
    c = _cairo()
    face = _ft_face(fp)
    if not face:
        return None
    cff = c.cairo_ft_font_face_create_for_ft_face(face, 0)

    # --- metrics pass ---
    tmp = c.cairo_image_surface_create(_FMT_ARGB32, 8, 8)
    mcr = c.cairo_create(tmp)
    fe = _fonted(c, mcr, cff, font_size)
    lh = fe.height
    pad = lh * (2.0 / 3.0)
    panel_h = int(round(lh * 4.0))
    text_w = max(_text_w(c, mcr, title), _text_w(c, mcr, subtitle))
    panel_w = int(round(pad + text_w + pad))
    c.cairo_destroy(mcr); c.cairo_surface_destroy(tmp)

    # --- draw pass ---
    surf = c.cairo_image_surface_create(_FMT_ARGB32, panel_w, panel_h)
    cr = c.cairo_create(surf)
    c.cairo_set_source_rgba(cr, *PANEL_RGBA)
    _rounded(c, cr, 0.5, 0.5, panel_w - 1.0, panel_h - 1.0, RADIUS)
    c.cairo_fill(cr)

    fe = _fonted(c, cr, cff, font_size)
    tx = pad
    c.cairo_set_source_rgba(cr, *BRIGHT_RGBA)
    c.cairo_move_to(cr, tx, lh + fe.ascent * 0.6)
    c.cairo_show_text(cr, title.encode("utf-8"))
    c.cairo_set_source_rgba(cr, *FAINT_RGBA)
    c.cairo_move_to(cr, tx, panel_h - lh + fe.descent)
    c.cairo_show_text(cr, subtitle.encode("utf-8"))

    out = _surface_to_rgba(c, surf, panel_w, panel_h)
    c.cairo_destroy(cr); c.cairo_surface_destroy(surf)
    return out


def compose_summary(icon_path, title, earned, total):
    """The SESSION-START card: big game icon, game title, '<earned> of <total>
    achievements' and a progress bar. Our themed take on RetroArch's native summary."""
    fp = _font_file()
    if not fp:
        return None
    c = _cairo()
    face = _ft_face(fp)
    if not face:
        return None
    cff = c.cairo_ft_font_face_create_for_ft_face(face, 0)

    inset, icon_sq, pad = 12.0, 72.0, 14.0
    panel_h = int(round(icon_sq + inset * 2))          # 96
    sub = ("%d of %d achievements earned" % (earned, total)) if total else "No achievements"

    tmp = c.cairo_image_surface_create(_FMT_ARGB32, 8, 8)
    mcr = c.cairo_create(tmp)
    fe_t = _fonted(c, mcr, cff, TITLE_SIZE)
    title_w = _text_w(c, mcr, title)
    fe_s = _fonted(c, mcr, cff, SUB_SIZE)
    sub_w = _text_w(c, mcr, sub)
    c.cairo_destroy(mcr); c.cairo_surface_destroy(tmp)

    col_w = max(title_w, sub_w, 230.0)
    tx = inset + icon_sq + pad
    panel_w = int(round(tx + col_w + inset))

    surf = c.cairo_image_surface_create(_FMT_ARGB32, panel_w, panel_h)
    cr = c.cairo_create(surf)
    c.cairo_set_source_rgba(cr, *PANEL_RGBA)
    _rounded(c, cr, 0.5, 0.5, panel_w - 1.0, panel_h - 1.0, RADIUS)
    c.cairo_fill(cr)
    if not _draw_image(c, cr, icon_path, inset, inset, icon_sq, 10.0):
        # placeholder tile so the layout never collapses
        c.cairo_set_source_rgba(cr, *TRACK_RGBA)
        _rounded(c, cr, inset, inset, icon_sq, icon_sq, 10.0)
        c.cairo_fill(cr)

    fe_t = _fonted(c, cr, cff, TITLE_SIZE)
    c.cairo_set_source_rgba(cr, *BRIGHT_RGBA)
    c.cairo_move_to(cr, tx, inset + fe_t.ascent + 2.0)
    c.cairo_show_text(cr, title.encode("utf-8"))

    fe_s = _fonted(c, cr, cff, SUB_SIZE)
    c.cairo_set_source_rgba(cr, *FAINT_RGBA)
    c.cairo_move_to(cr, tx, inset + fe_t.height + fe_s.ascent + 8.0)
    c.cairo_show_text(cr, sub.encode("utf-8"))

    # progress bar
    bh = 6.0
    by = panel_h - inset - bh - 2.0
    c.cairo_set_source_rgba(cr, *TRACK_RGBA)
    _rounded(c, cr, tx, by, col_w, bh, bh / 2.0)
    c.cairo_fill(cr)
    frac = (earned / float(total)) if total else 0.0
    fill = col_w * max(0.0, min(1.0, frac))
    if fill >= bh:
        c.cairo_set_source_rgba(cr, *ACCENT_RGBA)
        _rounded(c, cr, tx, by, fill, bh, bh / 2.0)
        c.cairo_fill(cr)

    out = _surface_to_rgba(c, surf, panel_w, panel_h)
    c.cairo_destroy(cr); c.cairo_surface_destroy(surf)
    return out


def _fetch(icon_path, url_fmt):
    """Pull a badge/game-image PNG from RA's CDN into icon_path (named <name>.png)."""
    name = os.path.splitext(os.path.basename(icon_path))[0]
    if not name:
        return
    try:
        import ssl
        import urllib.request
        req = urllib.request.Request(url_fmt.format(name),
                                     headers={"User-Agent": "RGStic-toast/1"})
        with urllib.request.urlopen(req, context=ssl.create_default_context(), timeout=8) as r:
            data = r.read()
        if data:
            os.makedirs(os.path.dirname(icon_path), exist_ok=True)
            tmp = icon_path + ".part"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, icon_path)
    except Exception:
        pass


def _fetch_badge(icon_path):
    _fetch(icon_path, _BADGE_URL)


def _env():
    env = dict(os.environ)
    xdg = env.get("XDG_RUNTIME_DIR", "/var/run/0-runtime-dir")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={xdg}/bus")
    return env


def heal_mako():
    """Restart mako bound over the CURRENT foreground surface. A mako started at sway boot
    while the catalog owned the overlay layer ACCEPTS every D-Bus Notify (returns an id) but
    paints NOTHING (diagnosed live 2026-06-26); one (re)launched while the game is foreground
    binds correctly and renders over it. Same heal ra_engine does for DraStic -- callers on
    the RetroArch path pass --heal-mako on the FIRST toast of a game session (this helper is
    already out-of-process, so the ~1s settle never stalls the catalog frame loop).
    HOME/XDG_CONFIG_HOME are REQUIRED: without them mako misses /storage/.config/mako/config
    and runs on built-in defaults (64px max-icon-size crushed the card, live 2026-07-02)."""
    try:
        xdg = os.environ.get("XDG_RUNTIME_DIR", "/var/run/0-runtime-dir")
        env = dict(os.environ,
                   XDG_RUNTIME_DIR=xdg,
                   WAYLAND_DISPLAY=os.environ.get("WAYLAND_DISPLAY", "wayland-1"),
                   HOME=os.environ.get("HOME") or "/storage",
                   XDG_CONFIG_HOME="/storage/.config",
                   DBUS_SESSION_BUS_ADDRESS=f"unix:path={xdg}/bus")
        subprocess.run(["pkill", "-x", "mako"], env=env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.5)
        # detached: the fresh mako outlives this helper as the session notification daemon
        subprocess.Popen(["mako"], env=env, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        time.sleep(0.4)
    except Exception:
        pass    # best-effort: a failed heal must never eat the toast itself


def _send_image_data(w, h, rgba, timeout_ms, app="RetroAchievements"):
    args = ["busctl", "--user", "call", "org.freedesktop.Notifications",
            "/org/freedesktop/Notifications", "org.freedesktop.Notifications", "Notify",
            "susssasa{sv}i", app, "0", "", "", "", "0",
            "1", "image-data", "(iiibiiay)",
            str(w), str(h), str(w * 4), "true", "8", "4",
            str(len(rgba))] + [str(byte) for byte in rgba] + [str(timeout_ms)]
    subprocess.run(args, env=_env(), stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=25, check=True)


def notify(title, subtitle, icon_path="", timeout_ms=6000):
    """Compose + show the unlock card. Falls back to a plain text toast."""
    if icon_path and not os.path.exists(icon_path):
        _fetch_badge(icon_path)
    try:
        panel = compose_rgba(icon_path, title, subtitle)
    except Exception:
        panel = None
    if panel:
        try:
            _send_image_data(panel[0], panel[1], panel[2], timeout_ms)
            return True
        except Exception:
            pass
    # fallback: text-only. Post under an EMPTY app-name so mako styles it with the GLOBAL
    # themed-text section -- the "RetroAchievements" section is a transparent image-only
    # transport (format=), which rendered this fallback as a BLANK notification (NOTE-2).
    # busctl, not dbus-send: dbus-send without --type=method_call emits a SIGNAL that mako
    # never receives -- the old fallback exited 0 but was never delivered (live 2026-07-04).
    # GLOBAL has markup=1, so escape Pango-special chars from achievement titles.
    def _esc(s):
        return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    try:
        subprocess.run(
            ["busctl", "--user", "call", "org.freedesktop.Notifications",
             "/org/freedesktop/Notifications", "org.freedesktop.Notifications", "Notify",
             "susssasa{sv}i", "", "0", "", _esc(title), _esc(subtitle),
             "0", "0", str(timeout_ms)],
            env=_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except Exception:
        pass
    return False


def notify_text(title, subtitle, timeout_ms=2600):
    """Compose + show the badge-less warning card (quit confirm). Falls back to a plain
    text toast under the GLOBAL themed-text mako section on any compose/send failure."""
    try:
        panel = compose_text(title, subtitle)
    except Exception:
        panel = None
    if panel:
        try:
            _send_image_data(panel[0], panel[1], panel[2], timeout_ms)
            return True
        except Exception:
            pass
    def _esc(s):
        return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    try:
        subprocess.run(
            ["busctl", "--user", "call", "org.freedesktop.Notifications",
             "/org/freedesktop/Notifications", "org.freedesktop.Notifications", "Notify",
             "susssasa{sv}i", "", "0", "", _esc(title), _esc(subtitle),
             "0", "0", str(timeout_ms)],
            env=_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except Exception:
        pass
    return False


def notify_summary(icon_path, title, earned, total, timeout_ms=6500, delay_s=0.0):
    """Compose + show the session-start card (optionally after a reveal delay)."""
    if delay_s > 0:
        time.sleep(delay_s)
    if icon_path and not os.path.exists(icon_path):
        _fetch(icon_path, _IMAGE_URL)
    try:
        panel = compose_summary(icon_path, title, earned, total)
    except Exception:
        panel = None
    if panel:
        try:
            _send_image_data(panel[0], panel[1], panel[2], timeout_ms)
            return True
        except Exception:
            pass
    return False


if __name__ == "__main__":
    argv = sys.argv[1:]
    if "--heal-mako" in argv:
        # restart mako over the foreground game BEFORE posting (NOTE-3). Callers pass this
        # on the first toast of a session; every later toast reuses the healed daemon.
        argv = [a for a in argv if a != "--heal-mako"]
        heal_mako()
    if argv and argv[0] == "--text":
        # badge-less warning card (quit confirm):  --text <title> <subtitle> [timeout_ms]
        title = argv[1] if len(argv) > 1 else "PRESS AGAIN TO QUIT"
        subtitle = argv[2] if len(argv) > 2 else ""
        tmo = int(argv[3]) if len(argv) > 3 else 2600
        print("ok" if notify_text(title, subtitle, tmo) else "fail")
    elif argv and argv[0] == "--summary":
        icon = argv[1] if len(argv) > 1 else ""
        title = argv[2] if len(argv) > 2 else ""
        earned = int(argv[3]) if len(argv) > 3 else 0
        total = int(argv[4]) if len(argv) > 4 else 0
        tmo = int(argv[5]) if len(argv) > 5 else 6500
        delay = float(argv[6]) if len(argv) > 6 else 0.0
        print("ok" if notify_summary(icon, title, earned, total, tmo, delay) else "fail")
    else:
        icon = argv[0] if len(argv) > 0 else ""
        title = argv[1] if len(argv) > 1 else "Achievement Unlocked"
        subtitle = argv[2] if len(argv) > 2 else ""
        tmo = int(argv[3]) if len(argv) > 3 else 8000
        print("ok" if notify(title, subtitle, icon, tmo) else "fail")