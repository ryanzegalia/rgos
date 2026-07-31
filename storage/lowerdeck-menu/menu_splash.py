# SPDX-License-Identifier: GPL-2.0-or-later
# lowerdeck MENU-MODE splash daemon (RG DS Wave 2.3) - 2026-06-09
#
# The TOP-screen half of the two-app dual-screen experience:
#   * ES (the catalog/launcher) runs on the OTHER panel.
#   * This daemon runs persistently on the TOP panel and paints a big splash of
#     whatever the user is currently HIGHLIGHTING in ES, updated live via the
#     browse feed (ES `game-selected` event -> 10-forward.sh -> UDP 127.0.0.1:55356).
#
# It is a SEPARATE process / window from the in-game main.py (which is left
# untouched - no regression risk). It reuses the proven sdl2.py ctypes layer.
#
# What it shows:
#   * System highlighted  -> big system splash art (themes/.../assets/images/systems/<sys>.png)
#   * Game highlighted     -> big game art (/storage/roms/<sys>/images/<stem>-image.png),
#                              game title, and (when scrolling fast) a big scroll LETTER.
#
# Zero build tax: pure Python, instant iteration. Wayland app_id "lowerdeck-menu"
# so Sway can route it to the TOP panel independently of the in-game "lowerdeck".

import calendar
import ctypes
import json
import math
import os
import queue
import re
import select
import socket
import struct
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import sdl2 as sdl

try:
    from haptics import HapticMotor   # FF rumble via event7 (best-effort; never fatal)
except Exception:
    HapticMotor = None

HERE = Path(__file__).resolve().parent
THEME_SYSTEMS = Path(
    "/storage/.config/emulationstation/themes/dii-ess-aye/assets/images/systems"
)
# keyed transparent system logos (theme pass) -- float matless on the color flood
LOGO_SYSTEMS = Path("/storage/lowerdeck/assets/theme/systems")
LOGO_SYSTEMS_DARK = Path("/storage/lowerdeck/assets/theme/systems-dark")
ROMS_ROOT = Path("/storage/roms")
PALPARK_ART = "/storage/palpark/art"       # baked sprite bundle (detail/<kind>/<dex>.png)

UDP_HOST = "127.0.0.1"
UDP_PORT = 55356            # the browse-feed port (distinct from RA's 55355)
CMD_PORT = 55357           # reverse channel: splash -> catalog (page / launch commands)
APP_ID = "lowerdeck-menu"

# Raw evdev read of the TOP panel's OWN Goodix digitizer (event1 / fe5c0000). The bottom panel
# (fe5e, read by catalog) is a SEPARATE device; each is a clean 640x480 space, one per screen.
# Sway won't hand a client SDL/Wayland touch (it routes the node to ES's seat), so -- exactly like
# catalog does for the bottom -- we os.read this node raw (no grab; coexists with the compositor).
_TOP_NODE = "/dev/input/by-path/platform-fe5c0000.i2c-event"
_EV_FMT = "@llHHi"                        # struct input_event on aarch64 (24 bytes)
_EV_SZ = struct.calcsize(_EV_FMT)
_EV_SYN, _EV_ABS = 0x00, 0x03
_SYN_REPORT = 0x00
_ABS_MT_SLOT = 0x2f
_ABS_MT_TRACKING_ID = 0x39
_ABS_MT_POSITION_X = 0x35
_ABS_MT_POSITION_Y = 0x36

# Shared design system: theme.py lives in the bottom app's tree (single source of
# truth for tokens + baked assets); it self-binds its SDL calls so importing it here
# needs no sdl2.py changes.
sys.path.insert(0, "/storage/lowerdeck")
import theme  # noqa: E402

# Light DSi aesthetic -- aliases into the design system (theme.py has already
# applied the active deck by this point, so these follow the theme).
BG = theme.T["bg.base"]
PANEL = theme.T["surface"]
TEXT = theme.T["ink0"]
TEXT_DIM = theme.T["ink1"]
LETTER = theme.T["accent"]
# Activity heatmap ramp: empty -> deepening ACCENT by play intensity. Derived from
# tokens (not baked) so deck themes recolor the calendar for free.
HEAT = [
    theme.T["surface.dim"],
    theme.mix(theme.T["surface.dim"], theme.T["accent.lite"], 0.55),
    theme.mix(theme.T["accent.lite"], theme.T["accent"], 0.5),
    theme.T["accent"],
    theme.T["accent.deep"],
]
# Console-mix bar palette; single source in theme_tokens (shared with catalog).
MIXPAL = theme.MIX_BARS
GOLD = theme.T["gold.pip"]  # trophy accent: calendar day markers + day-detail unlock counts
FONT_CANDIDATES = [
    "/storage/.config/emulationstation/themes/dii-ess-aye/assets/fonts/dsi_font.otf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
]


def _err() -> str:
    return sdl.error()


class Splash:
    def __init__(self):
        self.win = None
        self.ren = None
        self.W = 640
        self.H = 480
        self._fonts: dict[int, int] = {}
        self.font_path = next((p for p in FONT_CANDIDATES if os.path.exists(p)), "")
        self._th = None            # theme.Theme -- created once the renderer exists
        # LRU text-texture cache (mirrors catalog.py). The old render-every-frame path
        # rasterized + destroyed every glyph string each repaint; a measure-only variant
        # of that leak OOM'd the device (2026-06-11 Fire Emblem freeze). Cache OWNS the
        # textures -- callers must never DestroyTexture them.
        self._txt: dict = {}
        self._txt_order: list = []
        self.TXT_CACHE_MAX = 256

        # current highlight state (from the browse feed)
        self._sys = ""        # ES system theme name, e.g. "gba"
        self._name = ""       # game display name (empty => system-level highlight)
        self._rom = ""        # absolute rom path (empty => system-level)
        self._letter = ""     # scroll-letter overlay (transient)
        self._letter_until = 0.0
        self._dirty = True

        # top-screen "mode": browse art (default) vs the dual-screen Activity visualization
        # vs the Pal Park deck's selected-mon detail (the bank browser on the bottom drives it).
        self._mode = "browse"        # "browse" | "activity" | "palpark"
        self._act_payload = None     # last render-ready activity payload from catalog

        # Pal Park deck detail (top screen = the selected mon, in full). palpark_view.py on the
        # bottom sends "mon-selected"/"mon-cleared" straight to this feed port (55356).
        self._pp_mon = None          # last selected-mon payload
        self._pp_prev_mode = "browse"  # mode to restore when the deck closes
        self._pp_sprite_tex = None   # big detail sprite (single-slot cache, keyed by path)
        self._pp_sprite_key = ""
        self._pp_sprite_w = self._pp_sprite_h = 0
        self._pp_manifest = None     # lazy dex->name lookup (from the baked bundle)
        self._pp_detail = None       # rich detail (stats/moves/ribbons/met) for the summary
        self._pp_tab = "stats"       # active summary tab: info|stats|moves|ribbons
        self._pp_icons = {}          # path -> (tex, w, h) | None ; type/ball/ribbon icons
        self._pp_idle = None         # census summary while the deck idles (no selection)
        self._pp_seen = 0.0          # last heartbeat from the bottom deck (staleness guard)
        self._pp_hit_tabs = []       # top-screen touch targets for the summary tabs
        self._pp_send = None         # M2 send flow: last palpark-map / palpark-decl payload

        # top-screen TOUCH (event1): raw evdev reader thread -> queue -> main-thread handler.
        self._touchq = queue.Queue()
        self._touch_stop = threading.Event()
        self._press = None           # (x, y) of the current touch-down
        self._cmd_sock = None        # reverse channel to catalog
        self._act_daysel = None      # None = calendar; int day = that day's detail panel
        self._hit_prev = self._hit_next = self._hit_back = None   # touch targets, refreshed each draw
        self._hit_days = {}          # {day_num: (x, y, w, h)}
        self._act_month = None       # "YYYY-MM" currently shown (splash OWNS month nav locally)
        self._act_min = self._act_max = None   # nav bounds (oldest / current month) from the payload

        # texture cache for the big art (keyed by resolved path)
        self._art_tex = None
        self._art_w = 0
        self._art_h = 0
        self._art_key = ""

        self._sock = None
        self._running = False
        self._wall_tex = None      # active deck's top wallpaper (one-shot lazy load)
        self._wall_tried = False
        self._dimmed = False       # sleep-parity: dim to match the bottom screen
        self._haptic = None        # FF rumble motor (set in start(), best-effort)
        self._last_haptic = 0.0    # for fast-scroll rate-limiting
        self._launching_until = 0.0  # show the LAUNCHING treatment (top-screen launch parity)
        # crossfade engine (mirrors the catalog): art/state changes fade instead of hard-swapping,
        # so the TOP screen moves in lockstep with the bottom (one smooth cross-screen motion).
        self._scene_tex = None
        self._from_tex = None
        self._fade_until = 0.0
        self._fade_dur = 0.0

    # ---------- sdl lifecycle ----------
    def start(self) -> int:
        os.environ.setdefault("SDL_VIDEODRIVER", "wayland")
        os.environ["SDL_VIDEO_WAYLAND_WMCLASS"] = APP_ID
        os.environ["SDL_APP_ID"] = APP_ID
        sdl.SetHint(sdl.HINT_APP_NAME, APP_ID.encode())
        sdl.SetHint(sdl.HINT_VIDEO_WAYLAND_WMCLASS, APP_ID.encode())

        if sdl.Init(sdl.INIT_VIDEO | sdl.INIT_EVENTS) != 0:
            print(f"SDL_Init failed: {_err()}", file=sys.stderr)
            return 2
        sdl.IMG_Init(sdl.IMG_INIT_PNG | sdl.IMG_INIT_JPG)
        sdl.TTF_Init()

        self.win = sdl.CreateWindow(
            APP_ID.encode(),
            sdl.WINDOWPOS_UNDEFINED, sdl.WINDOWPOS_UNDEFINED,
            0, 0,
            sdl.WINDOW_FULLSCREEN_DESKTOP | sdl.WINDOW_BORDERLESS,
        )
        if not self.win:
            print(f"CreateWindow failed: {_err()}", file=sys.stderr)
            return 2
        self.ren = sdl.CreateRenderer(
            self.win, -1, sdl.RENDERER_ACCELERATED | sdl.RENDERER_PRESENTVSYNC
        )
        if not self.ren:
            print(f"CreateRenderer failed: {_err()}", file=sys.stderr)
            return 2
        sdl.SetRenderDrawBlendMode(self.ren, sdl.BLENDMODE_BLEND)

        w, h = ctypes.c_int(0), ctypes.c_int(0)
        sdl.GetWindowSize(self.win, ctypes.byref(w), ctypes.byref(h))
        self.W, self.H = (w.value or 640), (h.value or 480)
        self._th = theme.Theme(self.ren)

        for _n in ("_scene_tex", "_from_tex"):   # crossfade target textures
            tex = sdl.CreateTexture(self.ren, sdl.PIXELFORMAT_ARGB8888,
                                    sdl.TEXTUREACCESS_TARGET, self.W, self.H)
            if tex:
                sdl.SetTextureBlendMode(tex, sdl.BLENDMODE_BLEND)
            setattr(self, _n, tex)

        self._open_socket()
        self._cmd_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)   # send-only to catalog
        self._touch_thread = threading.Thread(target=self._touch_run, daemon=True)
        self._touch_thread.start()

        # haptics: tactile tick on browse-settle (best-effort; never fatal). Motor is
        # global (one device), so buzzing here is felt regardless of which screen ES is on.
        if HapticMotor is not None:
            try:
                self._haptic = HapticMotor()
            except Exception as e:
                print(f"haptics unavailable: {e}", file=sys.stderr)
                self._haptic = None

        self._running = True
        return self._loop()

    def _open_socket(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((UDP_HOST, UDP_PORT))
        self._sock.setblocking(False)

    # ---------- fonts ----------
    def _font(self, size: int):
        if not self.font_path or size <= 0:
            return None
        f = self._fonts.get(size)
        if f is None:
            f = sdl.TTF_OpenFont(self.font_path.encode(), size)
            if not f:
                return None
            self._fonts[size] = f
        return f

    def _text_tex(self, text: str, size: int, color):
        font = self._font(size)
        if font is None or not text:
            return None
        c = sdl.Color(color[0], color[1], color[2], 255)
        surf = sdl.TTF_RenderUTF8_Blended(font, text.encode("utf-8"), c)
        if not surf:
            return None
        try:
            tex = sdl.CreateTextureFromSurface(self.ren, surf)
            return (tex, surf.contents.w, surf.contents.h) if tex else None
        finally:
            sdl.FreeSurface(surf)

    def _wallpaper(self):
        """One-shot lazy load of the deck's top wallpaper (the deck is fixed for the
        process lifetime, so a single uncached slot is enough; failure = no wall)."""
        if self._wall_tried:
            return self._wall_tex
        self._wall_tried = True
        if theme.WALLPAPER_TOP and os.path.exists(theme.WALLPAPER_TOP):
            surf = sdl.IMG_Load(theme.WALLPAPER_TOP.encode("utf-8"))
            if surf:
                try:
                    self._wall_tex = sdl.CreateTextureFromSurface(self.ren, surf) or None
                finally:
                    sdl.FreeSurface(surf)
        return self._wall_tex

    def _text_cached(self, text: str, size: int, color):
        """LRU-cached text texture keyed by (text,size,color). The cache OWNS the texture
        (freed only on eviction) -- callers must NOT DestroyTexture it. Kills the old
        rasterize-and-destroy-every-repaint churn."""
        if not text:
            return None
        key = (text, size, color)
        hit = self._txt.get(key)
        if hit is not None:
            return hit
        t = self._text_tex(text, size, color)
        if t is None:
            return None
        self._txt[key] = t
        self._txt_order.append(key)
        if len(self._txt_order) > self.TXT_CACHE_MAX:
            old = self._txt_order.pop(0)
            e = self._txt.pop(old, None)
            if e:
                sdl.DestroyTexture(e[0])
        return t

    def _blit_text_centered(self, text: str, cx: int, cy: int, size: int, color) -> None:
        t = self._text_cached(text, size, color)
        if not t:
            return
        tex, tw, th = t
        dst = sdl.Rect(int(cx - tw / 2), int(cy - th / 2), tw, th)
        sdl.RenderCopy(self.ren, tex, None, ctypes.byref(dst))

    def _blit_text_left(self, text: str, x: int, cy: int, size: int, color, max_w=None) -> int:
        t = self._text_cached(text, size, color)
        if not t:
            return 0
        tex, tw, th = t
        if max_w is not None and tw > int(max_w):
            src = sdl.Rect(0, 0, int(max_w), th)
            dst = sdl.Rect(int(x), int(cy - th / 2), int(max_w), th)
            sdl.RenderCopy(self.ren, tex, ctypes.byref(src), ctypes.byref(dst))
            return int(max_w)
        dst = sdl.Rect(int(x), int(cy - th / 2), tw, th)
        sdl.RenderCopy(self.ren, tex, None, ctypes.byref(dst))
        return tw

    def _blit_text_right(self, text: str, x_right: int, cy: int, size: int, color) -> int:
        """Returns the rendered width (callers lay out from it - NEVER re-render to measure:
        the measure-only leak here is what OOM'd the 1GB device after 22h - the 2026-06-11
        Fire Emblem freeze). Now cached, so repaints reuse one texture."""
        t = self._text_cached(text, size, color)
        if not t:
            return 0
        tex, tw, th = t
        dst = sdl.Rect(int(x_right - tw), int(cy - th / 2), tw, th)
        sdl.RenderCopy(self.ren, tex, None, ctypes.byref(dst))
        return tw

    # ---------- status bar (#4: clock/battery/wifi live on the TOP screen) ----------
    @staticmethod
    def _read(path: str, default: str = "") -> str:
        try:
            with open(path) as f:
                return f.read().strip()
        except OSError:
            return default

    _batt_cache = (0.0, None, False)

    def _battery_state(self):
        """(pct, plugged). Plug truth = charger/online -- battery/status reads 'Full' at
        100% even ON the cable, which is how the old '+' indicator silently vanished
        exactly when the user could see the plug in the port (2026-07-10)."""
        now = time.monotonic()
        ts, pct, plugged = self._batt_cache
        if now - ts < 0.4:
            return pct, plugged
        cap = self._read("/sys/class/power_supply/battery/capacity")
        plugged = self._read("/sys/class/power_supply/charger/online") == "1"
        pct = int(cap) if cap.isdigit() else None
        self._batt_cache = (now, pct, plugged)
        return pct, plugged

    def _draw_battery(self, x_right: int, cy: int, h: int, pct: int, plugged: bool) -> int:
        """Bespoke battery: pill body + nub + proportional charge fill with a bolt notch.
        Gold fill on the cable, red fill when low, ink otherwise. Returns width consumed."""
        bh = max(10, int(h * 0.92))
        bw = int(bh * 2.05)
        nub_w = max(2, bh // 5)
        nub_h = max(4, bh // 2)
        top = cy - bh // 2
        gx = x_right - bw - nub_w
        low = pct <= 20 and not plugged
        fill_c = GOLD if plugged else ((198, 64, 52) if low else TEXT)
        self._outline_rect(gx, top, bw, bh, TEXT_DIM, 1)
        self._fill_rect(gx + bw, top + (bh - nub_h) // 2, nub_w, nub_h, TEXT_DIM)
        iw = int((bw - 4) * max(0, min(100, pct)) / 100.0)
        if iw > 0:
            self._fill_rect(gx + 2, top + 2, iw, bh - 4, fill_c)
        if plugged:
            # bolt notch: two offset dark ticks cut into the fill read as lightning
            bx = gx + bw // 2
            dk = theme.T["ink.bg"]
            self._fill_rect(bx, top + 2, 2, bh // 2 - 1, dk)
            self._fill_rect(bx - 2, top + bh // 2, 2, bh // 2 - 2, dk)
        tw = self._blit_text_right("%d%%" % pct, gx - int(self.W * 0.012), cy, h, TEXT)
        return bw + nub_w + int(self.W * 0.012) + tw

    def _wifi_quality(self):
        # /proc/net/wireless link quality -> 0-4, None = no wifi interface up.
        for line in self._read("/proc/net/wireless").splitlines():
            line = line.strip()
            if line.startswith(("wlan", "wlp")):
                parts = line.replace(".", " ").split()
                try:
                    link = int(parts[2])  # link quality (0..70-ish)
                except (IndexError, ValueError):
                    return None
                return min(4, max(0, round(link / 17.5)))
        return None

    _WIFI_R = (2, (5, 7), (9, 11))    # fan geometry: dot radius, arc1 (in,out), arc2 (in,out)
    _wifi_spans = None                 # class-cached per-row fill spans (geometry is static)

    @staticmethod
    def _wifi_arc_spans(r_in, r_out):
        """Per-row fill spans of an annulus clipped to the upward 90-degree wedge --
        one piece of the standard wifi fan, from flat 1px-row rect fills."""
        rows = []
        for dy in range(-r_out, 0):
            d2 = dy * dy
            hi = min(int(math.isqrt(max(0, r_out * r_out - d2))), -dy)
            lo = int(math.ceil(math.sqrt(r_in * r_in - d2))) if r_in * r_in > d2 else 0
            if lo > hi:
                continue
            if lo == 0:
                rows.append((dy, -hi, 2 * hi + 1))
            else:
                rows.append((dy, -hi, hi - lo + 1))
                rows.append((dy, lo, hi - lo + 1))
        return rows

    def _draw_wifi(self, x_right: int, cy: int, q: int) -> int:
        """The universal wifi fan (vertex dot + two arcs), lit by link quality:
        q>=1 dot, q>=2 inner arc, q>=3 outer arc. Unlit pieces stay dim so weak
        signal reads as a faded fan, not a missing icon. Returns width consumed."""
        if type(self)._wifi_spans is None:
            dot_r, a1, a2 = self._WIFI_R
            type(self)._wifi_spans = (self._wifi_arc_spans(0, dot_r),
                                      self._wifi_arc_spans(*a1),
                                      self._wifi_arc_spans(*a2))
        dot, a1, a2 = type(self)._wifi_spans
        r_out = self._WIFI_R[2][1]
        cx = x_right - r_out               # fan vertex column
        by = cy + r_out // 2               # vertex baseline (fan opens upward from here)
        dim = theme.T["dink3"]
        for spans, lit in ((dot, q >= 1), (a1, q >= 2), (a2, q >= 3)):
            c = TEXT if lit else dim
            for dy, x0, w in spans:
                self._fill_rect(cx + x0, by + dy, w, 1, c)
        return 2 * r_out

    def _draw_status_bar(self) -> None:
        h = max(11, int(self.H * 0.034))
        cy = int(self.H * 0.045)
        clock = datetime.now().strftime("%-I:%M %p") if os.name != "nt" else datetime.now().strftime("%I:%M %p")
        self._blit_text_left(clock, int(self.W * 0.02), cy, h, TEXT)
        right = self.W - int(self.W * 0.02)
        pct, plugged = self._battery_state()
        if pct is not None:
            right -= self._draw_battery(right, cy, h, pct, plugged) + int(self.W * 0.03)
        q = self._wifi_quality()
        if q is not None:
            self._draw_wifi(right, cy, q)

    # ---------- art ----------
    def _resolve_art(self) -> str:
        """Pick the art path for the current highlight: game art if a rom is
        highlighted, else the system splash."""
        if self._rom:
            rom = Path(self._rom)
            stem = rom.stem
            sysdir = rom.parent
            # standard ES layout: <sys>/images/<stem>-image.png
            cand = sysdir / "images" / f"{stem}-image.png"
            if cand.is_file():
                return str(cand)
            # fallback: thumb
            cand = sysdir / "images" / f"{stem}-thumb.png"
            if cand.is_file():
                return str(cand)
        # system-level splash. Mirror the theme's resolution order so the splash
        # uses the SAME icon the bottom screen uses (and supports a future custom
        # per-system splash override that wins if present):
        #   custom <sys>-splash.png  ->  <sys>.png  ->  auto-<sys>.png  ->  default.png
        # (favorites/recent/allgames ship as auto-favorites/auto-lastplayed/auto-allgames)
        if self._sys:
            s = self._sys
            alias = {"recent": "auto-lastplayed", "lastplayed": "auto-lastplayed",
                     "favorites": "auto-favorites", "allgames": "auto-allgames"}
            for stem in (f"{s}-splash", s, alias.get(s, ""), f"auto-{s}", "default"):
                if not stem:
                    continue
                # keyed transparent logo (theme pass) wins: it floats matless on the
                # app-color flood instead of sitting in a gray box
                cand = LOGO_SYSTEMS / f"{stem}.png"
                dark = theme._luma(theme.T["bg.base"]) < 0.5   # dark deck canvas
                sub = "systems-bw" if theme.LOGO_STYLE == "bw" else "systems"
                pref = LOGO_SYSTEMS.parent / (sub + ("-dark" if dark else "")) / f"{stem}.png"
                if pref.is_file():
                    cand = pref
                elif dark and (LOGO_SYSTEMS_DARK / f"{stem}.png").is_file():
                    cand = LOGO_SYSTEMS_DARK / f"{stem}.png"
                if cand.is_file():
                    return str(cand)
                cand = THEME_SYSTEMS / f"{stem}.png"
                if cand.is_file():
                    return str(cand)
        return ""

    def _ensure_art(self) -> None:
        key = self._resolve_art()
        if key == self._art_key:
            return
        if self._art_tex:
            sdl.DestroyTexture(self._art_tex)
            self._art_tex = None
            self._art_w = self._art_h = 0
        if not key:
            self._art_key = ""
            return
        # commit _art_key only on a SUCCESSFUL load. Committing before the load poisoned
        # the cache: a transient IMG_Load failure (file mid-write by gen_thumbs, partial
        # PNG) made the key==_art_key short-circuit above eat every retry, sticking that
        # selection on the text fallback until the user navigated away and back.
        surf = sdl.IMG_Load(key.encode("utf-8"))
        if not surf:
            self._art_key = ""
            print(f"art load failed (will retry): {key}", file=sys.stderr)
            return
        try:
            tex = sdl.CreateTextureFromSurface(self.ren, surf)
            if tex:
                self._art_tex = tex
                self._art_w = surf.contents.w
                self._art_h = surf.contents.h
                self._art_key = key
            else:
                self._art_key = ""
        finally:
            sdl.FreeSurface(surf)

    # ---------- Pal Park deck detail (top-screen mon) ----------
    def _pp_species_name(self, dex):
        if self._pp_manifest is None:
            try:
                with open(os.path.join(PALPARK_ART, "manifest.json"), encoding="utf-8") as f:
                    self._pp_manifest = json.load(f).get("mons") or {}
            except Exception:
                self._pp_manifest = {}
        return ((self._pp_manifest.get(str(dex)) or {}).get("name") or "").upper()

    def _ensure_pp_sprite(self, m) -> None:
        """Load the big detail sprite for the selected mon (single-slot cache, keyed by
        path -- same discipline as _ensure_art: commit the key only on a successful load)."""
        dex = m.get("dex")
        shiny = bool(m.get("shiny"))
        key = ""
        if dex:
            cand = os.path.join(PALPARK_ART, "detail", "shiny" if shiny else "regular", "%s.png" % dex)
            if shiny and not os.path.exists(cand):
                cand = os.path.join(PALPARK_ART, "detail", "regular", "%s.png" % dex)
            key = cand if os.path.exists(cand) else ""
        if key == self._pp_sprite_key:
            return
        if self._pp_sprite_tex:
            sdl.DestroyTexture(self._pp_sprite_tex)
            self._pp_sprite_tex = None
            self._pp_sprite_w = self._pp_sprite_h = 0
        if not key:
            self._pp_sprite_key = ""
            return
        surf = sdl.IMG_Load(key.encode("utf-8"))
        if not surf:
            self._pp_sprite_key = ""
            return
        try:
            tex = sdl.CreateTextureFromSurface(self.ren, surf)
            if tex:
                self._pp_sprite_tex = tex
                self._pp_sprite_w = surf.contents.w
                self._pp_sprite_h = surf.contents.h
                self._pp_sprite_key = key
            else:
                self._pp_sprite_key = ""
        finally:
            sdl.FreeSurface(surf)

    STAT_NAMES = ("HP", "Atk", "Def", "SpA", "SpD", "Spe")

    # Standard Pokemon type palette -- fallback chip color when a type icon is missing.
    # (Icons carry their own color; this only shows for unbaked/unknown slugs.)
    TYPE_RGB = {
        "normal": (168, 168, 120), "fire": (240, 128, 48), "water": (104, 144, 240),
        "electric": (248, 208, 48), "grass": (120, 200, 80), "ice": (152, 216, 216),
        "fighting": (192, 48, 40), "poison": (160, 64, 160), "ground": (224, 192, 104),
        "flying": (168, 144, 240), "psychic": (248, 88, 136), "bug": (168, 184, 32),
        "rock": (184, 160, 56), "ghost": (112, 88, 152), "dragon": (112, 56, 248),
        "dark": (112, 88, 72), "steel": (184, 184, 208), "fairy": (238, 153, 172),
    }

    # PKHeX ribbon-flag stem (kebab) -> pokesprite filename stem (before "-ribbon").
    # Word-order flips + renames; plain "<stem>-ribbon.png" covers everything else.
    _RIB_SPECIAL = {
        "champion-g3": "champion", "champion-sinnoh": "sinnoh-champion",
        "champion-kalos": "kalos-champion", "champion-g6-hoenn": "hoenn-champion",
        "champion-alola": "alola-champion", "champion-battle": "battle-champion",
        "champion-regional": "regional-champion", "champion-national": "national-champion",
        "champion-world": "world-champion",
        "battler-skillful": "skillful-battler", "battler-expert": "expert-battler",
        "battle-royale": "battle-royal-master",
        "count-memory-contest": "contest-memory", "count-memory-battle": "battle-memory",
        "master-coolness": "coolness-master", "master-beauty": "beauty-master",
        "master-cuteness": "cuteness-master", "master-cleverness": "cleverness-master",
        "master-toughness": "toughness-master",
        "ability-great": "great-ability", "ability-double": "double-ability",
        "ability-multi": "multi-ability", "ability-pair": "pair-ability",
        "ability-world": "world-ability",
    }
    _RIB_CONTEST = re.compile(r"^g([34])-(cool|beauty|cute|smart|tough)"
                              r"(?:-(super|hyper|master|great|ultra))?$")

    @staticmethod
    def _pp_camel_split(s: str) -> str:
        return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", s)

    @classmethod
    def _pp_ribbon_stem(cls, name: str) -> str:
        """PKHeX RibbonInfo.Name (property name) -> pokesprite filename stem."""
        raw = name[6:] if name.startswith("Ribbon") else name
        k = cls._pp_camel_split(raw).lower().replace(" ", "-")
        m = cls._RIB_CONTEST.match(k)
        if m:  # Gen 3/4 contest ribbons carry region + tier inside the filename
            gen, cat, tier = m.groups()
            region = "hoenn" if gen == "3" else "sinnoh"
            return f"{cat}-ribbon-{tier}-{region}" if tier else f"{cat}-ribbon-{region}"
        return cls._RIB_SPECIAL.get(k, k) + "-ribbon"

    @classmethod
    def _pp_ribbon_label(cls, name: str) -> str:
        raw = name[6:] if name.startswith("Ribbon") else name
        return cls._pp_camel_split(raw)

    def _pp_icon(self, path):
        """Small UI icon (type/ball/ribbon) -> (tex, w, h) | None, cached by path."""
        if path in self._pp_icons:
            return self._pp_icons[path]
        ent = None
        if path and os.path.exists(path):
            surf = sdl.IMG_Load(path.encode("utf-8"))
            if surf:
                try:
                    tex = sdl.CreateTextureFromSurface(self.ren, surf)
                    if tex:
                        ent = (tex, surf.contents.w, surf.contents.h)
                finally:
                    sdl.FreeSurface(surf)
        self._pp_icons[path] = ent
        return ent

    def _pp_blit_icon(self, path, x, y, h, alpha=255):
        ent = self._pp_icon(path)
        if not ent:
            return 0
        tex, iw, ih = ent
        w = max(1, int(iw * h / ih))
        if alpha != 255:
            sdl.SetTextureAlphaMod(tex, alpha)
        dst = sdl.Rect(int(x), int(y), w, int(h))
        sdl.RenderCopy(self.ren, tex, None, ctypes.byref(dst))
        if alpha != 255:
            sdl.SetTextureAlphaMod(tex, 255)   # icons are cache-shared; never leave a mod behind
        return w

    def _pp_pill_bar(self, x, cy, w, h, frac, fill, track):
        """Rounded meter: pill track + pill fill (the deck's bar grammar, not a raw rect)."""
        self._th.pill(x, cy - h // 2, w, h, fill=track, alpha=235)
        frac = max(0.0, min(1.0, frac))
        fw = int(w * frac)
        if fw > 0:
            self._th.pill(x, cy - h // 2, max(h, fw), h, fill=fill)

    def _pp_type_chips(self, slugs, cx, cy, h):
        """Row of type icons (real pokesprite badges), centered on cx. Fallback = colored pill."""
        slugs = [s for s in (slugs or []) if s]
        if not slugs:
            return
        gap = 6
        ws, ents = [], []
        for s in slugs:
            ent = self._pp_icon(os.path.join(PALPARK_ART, "types", s + ".png"))
            w = max(1, int(ent[1] * h / ent[2])) if ent else int(h * 2.6)
            ws.append(w)
            ents.append(ent)
        total = sum(ws) + gap * (len(ws) - 1)
        x = cx - total // 2
        for s, w, ent in zip(slugs, ws, ents):
            if ent:
                dst = sdl.Rect(int(x), int(cy - h // 2), w, int(h))
                sdl.RenderCopy(self.ren, ent[0], None, ctypes.byref(dst))
            else:
                self._th.pill(x, cy - h // 2, w, h, fill=self.TYPE_RGB.get(s, theme.T["surface.dim"]))
                self._blit_text_centered(s.upper(), x + w // 2, cy, max(8, h - 8), (255, 255, 255))
            x += w + gap

    # ---------- the Pal Park scenes (TOP screen = the mon, in full) ----------

    _PP_ROMAN = {"1": "I", "2": "II", "3": "III", "4": "IV", "5": "V",
                 "6": "VI", "7": "VII"}

    @classmethod
    def _pp_roman(cls, fmt):
        d = "".join(c for c in str(fmt or "") if c.isdigit())
        return cls._PP_ROMAN.get(d[-1], "") if d else ""

    def _pp_tag(self, x, cy, text, fill, ink, h=20, size=None):
        """A printed tag: SQUARE corners (cart-label grammar -- only tappable things
        are pill-round). Returns the drawn width."""
        t = self._text_cached(text, size or theme.TYPE["meta"], ink)
        w = (t[1] if t else 40) + 14
        self._fill_rect(x, cy - h // 2, w, h, fill)
        self._blit_text_centered(text, x + w // 2, cy, size or theme.TYPE["meta"], ink)
        return w

    def _pp_flood(self, acc):
        """Shared Pal Park canvas: warm base + wallpaper/glow + origin-accent wash."""
        W, H = self.W, self.H
        self._fill_rect(0, 0, W, H, theme.T["bg.edge"])
        wall = self._wallpaper()
        if wall:
            dst = sdl.Rect(0, 0, W, H)
            sdl.RenderCopy(self.ren, wall, None, ctypes.byref(dst))
            dim = int(255 * theme.PARAM["wallpaper.dim"])
            self._th.vgrad(0, 0, W, H, theme.T["bg.edge"], theme.T["bg.edge"],
                           alpha_top=dim, alpha_bottom=dim)
        else:
            self._th.stretch("bg_glow", 0, 0, W, H, tint=theme.T["bg.center"])
        if acc:
            fm = 1.0 - theme.PARAM["flood.mute"]
            self._th.vgrad(0, 0, W, H, theme.lite(acc), theme.deep(acc),
                           alpha_top=int(40 * fm), alpha_bottom=int(84 * fm))

    def _draw_palpark_idle(self):
        """Deck open, nothing selected: the Park vista -- census headline over a soft ball mark."""
        W, H = self.W, self.H
        self._pp_flood(None)
        s = self._pp_idle or {}
        wm = int(H * 0.46)
        self._pp_blit_icon(os.path.join(PALPARK_ART, "balls", "poke.png"),
                           (W - wm) // 2, int(H * 0.16), wm, alpha=26)
        self._blit_text_centered("PAL PARK", W // 2, int(H * 0.40), theme.TYPE["clock"], TEXT)
        parts = []
        if s:
            parts.append("%s saves" % s.get("regions", 0))
            parts.append("%s Pokemon" % s.get("mons", 0))
            parts.append("%s banked" % s.get("vault", 0))
        line = "  ·  ".join(parts)
        if line:
            self._blit_text_centered(line, W // 2, int(H * 0.49), theme.TYPE["header"], TEXT_DIM)
        if s.get("on_loan"):
            self._blit_text_centered("%s on loan" % s["on_loan"], W // 2, int(H * 0.56),
                                     theme.TYPE["label"], GOLD)
        self._blit_text_centered("Choose a Pokemon on the touch screen", W // 2, int(H * 0.88),
                                 theme.TYPE["meta"], theme.T["ink2"])

    def _pp_frame(self, x, y, w, h, color, px=3):
        """Rectangular frame out of fills (the stamp's double ring)."""
        self._fill_rect(x, y, w, px, color)
        self._fill_rect(x, y + h - px, w, px, color)
        self._fill_rect(x, y, px, h, color)
        self._fill_rect(x + w - px, y, px, h, color)

    def _pp_sprite_fit(self, x, y, box, inset=10):
        """Blit the cached detail sprite centered inside a box, aspect-fit."""
        if not (self._pp_sprite_tex and self._pp_sprite_w and self._pp_sprite_h):
            return False
        avail = box - 2 * inset
        scale = min(avail / self._pp_sprite_w, avail / self._pp_sprite_h)
        dw = max(1, int(self._pp_sprite_w * scale))
        dh = max(1, int(self._pp_sprite_h * scale))
        dst = sdl.Rect(x + (box - dw) // 2, y + (box - dh) // 2, dw, dh)
        sdl.RenderCopy(self.ren, self._pp_sprite_tex, None, ctypes.byref(dst))
        return True

    def _draw_palpark_map(self, now: float) -> None:
        """SEND flow, map step: the traveler + a destination postcard for the town
        focused on the bottom screen (design K.3 surface 2)."""
        p = self._pp_send or {}
        m = p.get("mon") or {}
        dest = p.get("dest") or {}
        W, H = self.W, self.H
        acc = theme.SYS_ACCENT.get(dest.get("sys") or "", None) \
            or theme.SYS_ACCENT.get(m.get("sys") or "", None)
        self._pp_flood(acc)
        TOP = 36
        shiny = bool(m.get("shiny"))
        # the traveler, packed and ready (left)
        art = int(H * 0.30)
        ax, ay = 56, TOP + 34
        self._th.card(ax, ay, art, art, r=14,
                      fill=theme.T["gold2"] if shiny else theme.T["surface"], shadow=3)
        if not self._pp_sprite_fit(ax, ay, art):
            self._blit_text_centered("#%s" % m.get("dex", "?"), ax + art // 2,
                                     ay + art // 2, theme.TYPE["title"], theme.T["ink2"])
        self._blit_text_centered(m.get("nickname") or "?", ax + art // 2, ay + art + 18,
                                 theme.TYPE["header"], TEXT)
        self._blit_text_centered("Lv %s \u00b7 %s" % (m.get("level", "?"),
                                                       m.get("origin") or "?"),
                                 ax + art // 2, ay + art + 40, theme.TYPE["meta"], TEXT_DIM)
        # the crossing arrow
        self._blit_text_centered("\u2192", ax + art + 52, ay + art // 2,
                                 theme.TYPE["clock"], acc or theme.T["accent"])
        # the destination postcard (right)
        px_ = ax + art + 104
        pw = W - px_ - 56
        ph = int(H * 0.52)
        py = TOP + 34
        vault = bool(dest.get("vault"))
        self._th.card(px_, py, pw, ph, r=20,
                      fill=theme.T["surface.ink"] if vault else theme.T["surface"], shadow=3)
        self._fill_rect(px_ + 3, py + 3, pw - 6, 10,
                        theme.T["gold1"] if vault else (acc or theme.T["accent"]))
        ink_hi = theme.T["dink0"] if vault else TEXT
        ink_lo = theme.T["dink2"] if vault else TEXT_DIM
        cxp = px_ + pw // 2
        self._blit_text_centered(dest.get("label") or "?", cxp, py + int(ph * 0.32),
                                 theme.TYPE["clock"],
                                 theme.T["gold1"] if vault else ink_hi)
        if dest.get("ot"):
            self._blit_text_centered("OT %s" % dest["ot"], cxp, py + int(ph * 0.56),
                                     theme.TYPE["label"], ink_lo)
        if dest.get("mons") is not None:
            self._blit_text_centered("%s Pokemon live here" % dest.get("mons", 0),
                                     cxp, py + int(ph * 0.70), theme.TYPE["label"], ink_lo)
        if dest.get("visiting"):
            self._blit_text_centered("%s of yours already visiting" % dest["visiting"],
                                     cxp, py + int(ph * 0.84), theme.TYPE["label"], GOLD)
        if vault:
            self._blit_text_centered("no fees \u00b7 no accounts \u00b7 always yours",
                                     cxp, py + int(ph * 0.72), theme.TYPE["meta"],
                                     theme.T["dink3"])
        self._blit_text_centered("Pick a town on the touch screen", W // 2, int(H * 0.90),
                                 theme.TYPE["meta"], theme.T["ink2"])

    def _draw_palpark_decl(self, now: float) -> None:
        """SEND flow, customs step: the booth at night -- dark cinematic mirror with
        the passage banner + the big stamp verdict (design K.3 surface 3)."""
        p = self._pp_send or {}
        m = p.get("mon") or {}
        dest = p.get("dest") or {}
        d = p.get("decl") or {}
        phase = p.get("phase") or "plan"
        W, H = self.W, self.H
        self._fill_rect(0, 0, W, H, theme.T["ink.bg"])
        acc = theme.SYS_ACCENT.get(dest.get("sys") or "", None) or theme.T["accent"]
        self._th.vgrad(0, 0, W, 100, theme.deep(acc), theme.T["ink.bg"],
                       alpha_top=46, alpha_bottom=0)
        self._th.vgrad(0, H - 100, W, 100, theme.T["ink.bg"], theme.deep(acc),
                       alpha_top=0, alpha_bottom=38)
        TOP = 36
        art = int(H * 0.32)
        ay = TOP + 30
        # traveler (left, on a dark mat)
        ax = 64
        self._th.card(ax, ay, art, art, r=16, fill=theme.T["surface.ink"], shadow=3)
        if m.get("shiny"):
            self._pp_frame(ax, ay, art, art, theme.T["gold.pip"], px=2)
        if not self._pp_sprite_fit(ax, ay, art):
            self._blit_text_centered("#%s" % m.get("dex", "?"), ax + art // 2,
                                     ay + art // 2, theme.TYPE["title"], theme.T["dink3"])
        self._blit_text_centered(m.get("nickname") or "?", ax + art // 2, ay + art + 18,
                                 theme.TYPE["header"], theme.T["dink0"])
        # bulk send: the lead rides the mat, the rest ride this line
        party = int(m.get("party") or 0)
        if party > 1:
            self._blit_text_centered("+%d more traveler%s"
                                     % (party - 1, "" if party == 2 else "s"),
                                     ax + art // 2, ay + art + 40,
                                     theme.TYPE["meta"], theme.T["gold1"])
        # destination crest (right, dark)
        cx2 = W - 64 - art
        self._th.card(cx2, ay, art, art, r=16, fill=theme.T["surface.ink"], shadow=3)
        self._fill_rect(cx2 + 3, ay + 3, art - 6, 8, acc)
        self._blit_text_centered(dest.get("label") or "?", cx2 + art // 2,
                                 ay + int(art * 0.46), theme.TYPE["title"], theme.T["dink0"])
        if dest.get("ot"):
            self._blit_text_centered("OT %s" % dest["ot"], cx2 + art // 2,
                                     ay + int(art * 0.68), theme.TYPE["meta"],
                                     theme.T["dink3"])
        # the passage
        mid = W // 2
        self._blit_text_centered("--==[  C U S T O M S  ]==--", mid, ay + 22,
                                 theme.TYPE["meta"], theme.T["dink3"])
        self._blit_text_centered("\u2192", mid, ay + art // 2 + 4,
                                 theme.TYPE["clock"], acc)
        # the stamp
        txt, col = {
            "plan": ("INSPECTING...", theme.T["dink3"]),
            "ready": ("CLEARED - LEGAL", theme.T["success"]),
            "blocked": ("BLOCKED", theme.T["danger"]),
            "sending": ("STAMPING...", theme.T["gold1"]),
            "sent": ("SENT", theme.T["gold1"]),
            "failed": ("REFUSED", theme.T["danger"]),
        }.get(phase) or ("...", theme.T["dink3"])
        if phase == "ready" and d and d.get("legal") is False:
            txt, col = "CLEARED - FLAGGED", theme.T["warn"]
        t = self._text_cached(txt, theme.TYPE["header"], col)
        sw = (t[1] if t else 160) + 48
        sh = 48
        sx, sy2 = mid - sw // 2, ay + art + 34
        self._pp_frame(sx, sy2, sw, sh, col, px=3)
        self._pp_frame(sx + 6, sy2 + 6, sw - 12, sh - 12, col, px=1)
        self._blit_text_centered(txt, mid, sy2 + sh // 2, theme.TYPE["header"], col)
        # the passport story line
        story = p.get("summary") or ""
        if phase == "blocked":
            story = d.get("block") or (d.get("report") or [""])[0] or story
        if not story:
            c = d.get("carries") or []
            story = c[0] if c else ""
        if story:
            self._blit_text_centered(str(story)[:96], mid, sy2 + sh + 22,
                                     theme.TYPE["label"], theme.T["dink2"])
        # manifest counts strip (detail lives on the bottom screen)
        parts = []
        for key_, lbl in (("carries", "carries"), ("held_at_border", "held at border"),
                          ("effects", "effects")):
            rows = d.get(key_) or []
            if rows:
                parts.append("%d %s" % (len(rows), lbl))
        if parts:
            self._blit_text_centered("  \u00b7  ".join(parts), mid, sy2 + sh + 46,
                                     theme.TYPE["meta"], theme.T["dink3"])

    def _draw_palpark_scene(self, now: float) -> None:
        if self._pp_send is not None:      # M2 send flow: map postcard / customs booth
            self._pp_hit_tabs = []
            if self._pp_send.get("ev") == "palpark-map":
                self._draw_palpark_map(now)
            else:
                self._draw_palpark_decl(now)
            if not self._dimmed:
                self._draw_status_bar()
            return
        m = self._pp_mon
        W, H = self.W, self.H
        if m is None:                      # idle vista (deck open, no selection)
            self._draw_palpark_idle()
            if not self._dimmed:
                self._draw_status_bar()
            return
        d = self._pp_detail
        acc = theme.SYS_ACCENT.get(m.get("sys") or "", None)
        shiny = bool(m.get("shiny"))
        self._pp_flood(acc)

        TOP = 36                           # status band -- nothing else draws above this line
        LW = int(W * 0.44)
        spec = self._pp_species_name(m.get("dex"))

        # ---- LEFT: the mon, in full (mat card + identity + chips) ----
        art = int(min(LW - 40, H * 0.44))
        ax = (LW - art) // 2
        ay = TOP + 8
        self._th.card(ax, ay, art, art, r=16,
                      fill=theme.T["gold2"] if shiny else theme.T["surface"],
                      shadow=3, border=theme.T["gold.pip"] if shiny else None)
        if self._pp_sprite_tex and self._pp_sprite_w and self._pp_sprite_h:
            inset = 12
            avail = art - 2 * inset
            scale = min(avail / self._pp_sprite_w, avail / self._pp_sprite_h)
            dw = max(1, int(self._pp_sprite_w * scale))
            dh = max(1, int(self._pp_sprite_h * scale))
            dst = sdl.Rect(ax + (art - dw) // 2, ay + (art - dh) // 2, dw, dh)
            sdl.RenderCopy(self.ren, self._pp_sprite_tex, None, ctypes.byref(dst))
        else:
            self._blit_text_centered("#%s" % m.get("dex", "?"), ax + art // 2, ay + art // 2,
                                     theme.TYPE["title"], theme.T["ink2"])

        name = m.get("nickname") or spec or ("#%s" % m.get("dex", "?"))
        sy = ay + art + 22
        disp = name + (" ★" if shiny else "")
        t = self._text_cached(disp, theme.TYPE["title"],
                              theme.T["gold0"] if shiny else TEXT)
        if t:
            tex, tw, th = t
            dst = sdl.Rect(LW // 2 - tw // 2, sy - th // 2, tw, th)
            sdl.RenderCopy(self.ren, tex, None, ctypes.byref(dst))
            g = (d or {}).get("gender")
            glyph = {0: "♂", 1: "♀"}.get(g)
            if glyph:
                gc = (96, 140, 224) if g == 0 else (232, 120, 150)
                self._blit_text_left(glyph, LW // 2 + tw // 2 + 6, sy, theme.TYPE["header"], gc)
        self._blit_text_centered("#%s · %s" % (m.get("dex", "?"), spec or "?"),
                                 LW // 2, sy + 24, theme.TYPE["label"], TEXT_DIM)
        self._pp_type_chips((d or {}).get("types"), LW // 2, sy + 48, 20)

        # chip row: ball icon + level + origin / on-loan (the passport strip)
        cy = sy + 78
        chip_h = 22
        state = m.get("state") or ""
        on_loan = state == "ON_LOAN" and m.get("on_loan_to")
        lv_txt = "Lv %s" % m.get("level", "?")
        org_txt = ("ON LOAN → %s" % m["on_loan_to"]) if on_loan else (m.get("origin") or "")
        ball = self._pp_icon(os.path.join(PALPARK_ART, "balls",
                                          ((d or {}).get("ball_slug") or "") + ".png")) \
            if (d or {}).get("ball_slug") else None
        lv_t = self._text_cached(lv_txt, theme.TYPE["label"], theme.T["dink0"])
        org_t = self._text_cached(org_txt, theme.TYPE["label"],
                                  theme.T["surface.ink"] if on_loan else (255, 255, 255)) \
            if org_txt else None
        hack = (m.get("hack") or "")
        bw = int(ball[1] * chip_h / ball[2]) if ball else 0
        total = (bw + 8 if ball else 0) + (lv_t[1] + 18 if lv_t else 0) \
            + ((org_t[1] + 14 + 8) if org_t else 0)
        x = LW // 2 - total // 2
        if ball:
            dst = sdl.Rect(int(x), int(cy - chip_h // 2), bw, chip_h)
            sdl.RenderCopy(self.ren, ball[0], None, ctypes.byref(dst))
            x += bw + 8
        if lv_t:
            pw = lv_t[1] + 18
            self._th.pill(x, cy - chip_h // 2, pw, chip_h, fill=theme.T["surface.ink"], alpha=205)
            self._blit_text_centered(lv_txt, x + pw // 2, cy, theme.TYPE["label"], theme.T["dink0"])
            x += pw + 8
        if org_t:
            # the record tag: printed, square; amber when hack/modified-born (the mark
            # rides the payload text as the record-book asterisk)
            fill = theme.T["gold1"] if on_loan else \
                (theme.T["warn"] if hack else (acc or theme.T["accent.deep"]))
            ink = theme.T["surface.ink"] if (on_loan or hack) else (255, 255, 255)
            self._pp_tag(x, cy, org_txt, fill, ink, h=chip_h, size=theme.TYPE["label"])

        # row 2 -- the two-line truth: the FACT (BORN: <game>) + the ANSWER (a fresh
        # vanilla-inspection verdict). Both ride the mon payload; both printed tags.
        cy2 = cy + 28
        row2 = []
        born = (m.get("born") or "")
        if born:
            row2.append(("BORN: " + born,
                         theme.T["warn"] if hack else theme.T["surface.ink"],
                         theme.T["surface.ink"] if hack else theme.T["dink1"]))
        trav = m.get("travel")
        if isinstance(trav, dict):
            ok = bool(trav.get("passes_inspection"))
            row2.append(("CAN TRAVEL" if ok else "CAN'T TRAVEL",
                         theme.T["success"] if ok else theme.T["danger"],
                         theme.T["surface.ink"]))
        if row2:
            widths = [(self._text_cached(t2, theme.TYPE["meta"], i2) or (None, 40))[1] + 14
                      for t2, _f2, i2 in row2]
            x2 = LW // 2 - (sum(widths) + 8 * (len(row2) - 1)) // 2
            for (t2, f2, i2), w2 in zip(row2, widths):
                self._pp_tag(x2, cy2, t2, f2, i2)
                x2 += w2 + 8

        # the RECORDS line -- the shelf made visible (one entry per era ever lived;
        # CURRENT = the era the canon record wears today)
        recs = m.get("records")
        if recs:
            cur = self._pp_roman(m.get("format"))
            parts = []
            for r_ in recs:
                roman = self._pp_roman(r_.get("format")) or "?"
                yr = (r_.get("acquired_utc") or "")[:4]
                seg = "Gen %s" % roman + ((" (%s)" % yr) if yr else "")
                if roman == cur:
                    seg += " ● CURRENT"
                parts.append(seg)
            self._blit_text_left("RECORDS   " + "  ·  ".join(parts), 16, cy2 + 26,
                                 theme.TYPE["meta"], theme.T["ink2"], max_w=LW - 28)

        # ---- RIGHT: tab strip + content card ----
        RX = LW + 8
        RW = W - RX - 12
        tabs = [("info", "INFO"), ("stats", "STATS"), ("moves", "MOVES"), ("ribbons", "RIBBONS")]
        if m.get("state"):                 # vault mons carry a ledger -> the passport tab
            tabs.append(("journey", "JOURNEY"))
        gap = 6
        tw = (RW - gap * (len(tabs) - 1)) // len(tabs)
        ty, tabh = TOP + 4, 28
        self._pp_hit_tabs = []
        for i, (t_key, lbl) in enumerate(tabs):
            tx = RX + i * (tw + gap)
            on = (t_key == self._pp_tab)
            self._pp_hit_tabs.append((t_key, (tx - 4, ty - 10, tw + 8, tabh + 20)))
            if on:
                self._th.pill(tx, ty, tw, tabh, fill=theme.T["accent"], alpha=255,
                              gloss=True, shadow=1)
            else:
                self._th.pill(tx, ty, tw, tabh, fill=theme.T["surface"], alpha=210)
            self._blit_text_centered(lbl, tx + tw // 2, ty + tabh // 2, theme.TYPE["meta"],
                                     (255, 255, 255) if on else theme.T["ink1"])

        cy0 = ty + tabh + 10
        self._th.card(RX, cy0, RW, H - cy0 - 12, r=16, fill=theme.T["surface"],
                      alpha=246, shadow=2)
        ix, iy = RX + 14, cy0 + 12
        iw, ih = RW - 28, H - cy0 - 12 - 24
        if self._pp_tab == "journey" and m.get("state"):
            # the passport page rides the mon payload, not the detail fetch
            self._pp_draw_journey(m.get("journey"), ix, iy, iw, ih)
        elif d is None:
            self._blit_text_centered("Reading %s..." % (name or "Pokemon"),
                                     RX + RW // 2, cy0 + (H - cy0 - 12) // 2,
                                     theme.TYPE["body"], TEXT_DIM)
        elif self._pp_tab == "stats":
            self._pp_draw_stats(d, ix, iy, iw, ih)
        elif self._pp_tab == "moves":
            self._pp_draw_moves(d, ix, iy, iw, ih)
        elif self._pp_tab == "ribbons":
            self._pp_draw_ribbons(d, ix, iy, iw, ih)
        else:
            self._pp_draw_info(d, ix, iy, iw, ih)

        if not self._dimmed:
            self._draw_status_bar()

    # passport stamp per ledger op: label, where-line template, pill token
    _J_STAMPS = {
        "deposit":       ("ARRIVED",      "from {g}", "gold1"),
        "loan":          ("VISIT",        "to {g}",   "accent"),
        "homecoming":    ("CAME HOME",    "from {g}", "gold1"),
        # Gen 4's own word for the permanent cross-gen move ("MIGRATE FROM RUBY") --
        # the franchise named our op two decades ago; use its vocabulary
        "withdraw":      ("MIGRATED",     "to {g}",   "accent.deep"),
        "rollback":      ("ROLLED BACK",  "{g}",      "warn"),
        "lost":          ("LOST",         "{g}",      "danger"),
        "write-off":     ("WRITE-OFF",    "{g}",      "danger"),
        "echo-dissolve": ("ECHO CLEARED", "{g}",      "warn"),
    }

    def _pp_draw_journey(self, rows, x, y, w, h):
        """The passport page: this mon's border crossings from the engine ledger,
        oldest-first, newest at the bottom (rows ride the mon-selected payload)."""
        if rows is None:
            self._blit_text_centered("Fetching travel history...", x + w // 2, y + h // 2,
                                     theme.TYPE["body"], TEXT_DIM)
            return
        if not rows:
            self._blit_text_centered("No stamps yet -- never crossed a border.",
                                     x + w // 2, y + h // 2, theme.TYPE["body"], TEXT_DIM)
            return
        rh = 42
        fit = max(1, (h - 6) // rh)
        yy = y + 4
        show = rows[-fit:]
        if len(rows) > fit:
            self._blit_text_left("... %d earlier stamps" % (len(rows) - (fit - 1)), x + 4,
                                 yy + 9, theme.TYPE["meta"], theme.T["ink2"])
            yy += 22
            show = rows[-(fit - 1):] if fit > 1 else rows[-1:]
        for r_ in show:
            op = str(r_.get("op") or "?")
            lbl, where, tkey = self._J_STAMPS.get(op, (op.upper(), "{g}", "surface.dim"))
            g = r_.get("game_version") or "?"
            self._blit_text_left((r_.get("ts_utc") or "")[:10], x + 4, yy + 11,
                                 theme.TYPE["meta"], theme.T["ink2"])
            # paper grammar: the op is a RUBBER STAMP -- colored outline box, colored
            # text, nothing filled; each entry sits on a hairline ledger rule
            col = theme.T.get(tkey, theme.T["surface.dim"])
            st = self._text_cached(lbl, theme.TYPE["meta"], col)
            pw = (st[1] if st else 60) + 14
            bx, by, bh2 = x + 88, yy + 2, 18
            self._fill_rect(bx, by, pw, 1, col)
            self._fill_rect(bx, by + bh2 - 1, pw, 1, col)
            self._fill_rect(bx, by, 1, bh2, col)
            self._fill_rect(bx + pw - 1, by, 1, bh2, col)
            self._blit_text_centered(lbl, bx + pw // 2, by + bh2 // 2,
                                     theme.TYPE["meta"], col)
            self._blit_text_left(where.format(g=g), x + 88 + pw + 10, yy + 11,
                                 theme.TYPE["label"], TEXT, max_w=w - (88 + pw + 14))
            det = (r_.get("detail") or "").split("|")[0].strip()
            if det:
                self._blit_text_left(det, x + 88, yy + 30, theme.TYPE["meta"],
                                     theme.T["dink3"], max_w=w - 92)
            yy += rh
            self._fill_rect(x + 2, yy - 4, w - 4, 1,
                            theme.T.get("hairline", theme.T["surface.dim"]))

    def _pp_draw_stats(self, d, x, y, w, h):
        s = d.get("stats") or {}
        ivs = s.get("iv") or [0] * 6
        evs = s.get("ev") or [0] * 6
        fin = s.get("final") or [0] * 6
        iv_max = s.get("iv_max") or 31
        ev_max = s.get("ev_max") or 252
        up, dn = s.get("nature_up", -1), s.get("nature_down", -1)
        has_final = s.get("has_final")
        iv_lbl = "DV" if s.get("system") == "dv" else "IV"
        ev_lbl = "EXP" if s.get("ev_system") == "statexp" else "EV"

        # column grid (fixed, header-aligned)
        lab_w = 46
        bx = x + lab_w
        bw = int(w * 0.26)
        ivn_x = bx + bw + 6
        ex = ivn_x + 30
        ew = int(w * 0.18)
        evn_r = ex + ew + 40
        fin_r = x + w

        hy = y + 8
        self._blit_text_left(iv_lbl, bx, hy, theme.TYPE["meta"], theme.T["ink2"])
        self._blit_text_left(ev_lbl, ex, hy, theme.TYPE["meta"], theme.T["ink2"])
        if has_final:
            self._blit_text_right("STAT", fin_r, hy, theme.TYPE["meta"], theme.T["ink2"])

        # judge verdict chip (HOME-style overall read on the IV/DV total)
        tot = sum(ivs[:6])
        pct = tot / max(1, 6 * iv_max)
        verdict = ("AMAZING" if pct >= 0.83 else "GREAT" if pct >= 0.66
                   else "VERY GOOD" if pct >= 0.5 else "DECENT")
        vt = self._text_cached(verdict, theme.TYPE["meta"],
                               theme.T["surface.ink"] if pct >= 0.83 else theme.T["ink1"])
        if vt:
            pw = vt[1] + 16
            px = x + w - pw - (44 if has_final else 0)
            fill = theme.T["gold1"] if pct >= 0.83 else theme.T["surface.dim"]
            self._th.pill(px, hy - 9, pw, 18, fill=fill, alpha=245, gloss=pct >= 0.83)
            self._blit_text_centered(verdict, px + pw // 2, hy, theme.TYPE["meta"],
                                     theme.T["surface.ink"] if pct >= 0.83 else theme.T["ink1"])

        rh = (h - 24) // 6
        for i in range(6):
            rc = y + 24 + i * rh + rh // 2
            col = theme.T["success.deep"] if i == up else (theme.T["danger"] if i == dn else TEXT)
            tag = self.STAT_NAMES[i] + ("▲" if i == up else ("▼" if i == dn else ""))
            self._blit_text_left(tag, x, rc, theme.TYPE["body"], col)
            iv = ivs[i] if i < len(ivs) else 0
            ivmax = iv >= iv_max
            self._pp_pill_bar(bx, rc, bw, 8, iv / max(1, iv_max),
                              GOLD if ivmax else theme.T["accent"], theme.T["surface.dim"])
            self._blit_text_left(str(iv), ivn_x, rc, theme.TYPE["label"],
                                 theme.T["gold0"] if ivmax else theme.T["ink1"])
            ev = evs[i] if i < len(evs) else 0
            self._pp_pill_bar(ex, rc, ew, 8, ev / max(1, ev_max),
                              theme.T["accent.deep"], theme.T["surface.dim"])
            self._blit_text_right(str(ev), evn_r, rc, theme.TYPE["meta"], theme.T["ink2"])
            if has_final:
                self._blit_text_right(str(fin[i] if i < len(fin) else 0), fin_r, rc,
                                      theme.TYPE["header"], TEXT)

    def _pp_draw_moves(self, d, x, y, w, h):
        moves = d.get("moves") or []
        if not moves:
            self._blit_text_centered("No moves", x + w // 2, y + h // 2,
                                     theme.TYPE["body"], TEXT_DIM)
            return
        rh = min(66, (h - 6) // 4)
        for i in range(4):
            ry = y + i * rh
            rc = ry + (rh - 6) // 2
            if i >= len(moves):
                self._th.nine("card_r8", x, ry + 3, w, rh - 9, 8,
                              tint=theme.T["surface.dim"], alpha=70)
                self._blit_text_centered("—", x + w // 2, rc, theme.TYPE["body"], theme.T["ink2"])
                continue
            mv = moves[i]
            self._th.nine("card_r8", x, ry + 3, w, rh - 9, 8,
                          tint=theme.T["surface.dim"], alpha=110)
            slug = mv.get("type_slug") or ""
            icon_w = 0
            if slug:
                icon_w = self._pp_blit_icon(os.path.join(PALPARK_ART, "types", slug + ".png"),
                                            x + 10, rc - 11, 22)
                if not icon_w:   # missing icon -> colored type pill
                    icon_w = 46
                    self._th.pill(x + 10, rc - 10, icon_w, 20,
                                  fill=self.TYPE_RGB.get(slug, theme.T["surface.dim"]))
                    self._blit_text_centered(slug[:3].upper(), x + 10 + icon_w // 2, rc,
                                             theme.TYPE["meta"], (255, 255, 255))
            self._blit_text_left(mv.get("name") or "-", x + 20 + icon_w, rc,
                                 theme.TYPE["body"], theme.T["ink0"], max_w=w - icon_w - 110)
            pp_now, pp_max = mv.get("pp", 0) or 0, mv.get("pp_max", 0) or 0
            pc = theme.T["danger"] if pp_now <= 0 else \
                (theme.T["gold0"] if pp_max and pp_now < pp_max / 2 else theme.T["ink1"])
            self._blit_text_right("PP %s/%s" % (pp_now, pp_max), x + w - 12, rc,
                                  theme.TYPE["label"], pc)

    def _pp_draw_ribbons(self, d, x, y, w, h):
        ribs = d.get("ribbons") or []
        self._blit_text_left("%d RIBBON%s" % (len(ribs), "" if len(ribs) == 1 else "S"),
                             x, y + 8, theme.TYPE["meta"], theme.T["ink2"])
        if not ribs:
            self._blit_text_centered("None yet", x + w // 2, y + h // 2,
                                     theme.TYPE["body"], TEXT_DIM)
            return
        gy = y + 24
        cell_w, cell_h, icon = 64, 66, 38
        cols = max(1, w // cell_w)
        max_rows = max(1, (h - 24) // cell_h)
        shown = ribs[:cols * max_rows]
        for i, rb in enumerate(shown):
            cx = x + (i % cols) * cell_w
            ry = gy + (i // cols) * cell_h
            stem = self._pp_ribbon_stem(str(rb))
            path = os.path.join(PALPARK_ART, "ribbons", stem + ".png")
            ic_x = cx + (cell_w - icon) // 2
            if not self._pp_blit_icon(path, ic_x, ry, icon):
                self._th.nine("card_r8", ic_x, ry, icon, icon, 8,
                              tint=theme.T["surface.dim"], alpha=160)
                self._blit_text_centered("?", cx + cell_w // 2, ry + icon // 2,
                                         theme.TYPE["label"], theme.T["ink2"])
            words = [w for w in self._pp_ribbon_label(str(rb)).split(" ")
                     if w not in ("G3", "G4", "G6")]
            lbl = words[1] if len(words) > 1 and words[0] == "Champion" else words[0]
            self._blit_text_centered(lbl, cx + cell_w // 2, ry + icon + 9,
                                     theme.TYPE["meta"], theme.T["ink1"])
        if len(ribs) > len(shown):
            self._blit_text_right("+%d more" % (len(ribs) - len(shown)), x + w, y + 8,
                                  theme.TYPE["meta"], theme.T["ink2"])

    def _pp_draw_info(self, d, x, y, w, h):
        rows = [("OT", "%s · %s/%s" % (d.get("ot") or "?", d.get("tid"), d.get("sid"))),
                ("Nature", d.get("nature") or "—"),
                ("Ability", d.get("ability") or "—")]
        if d.get("held_item"):
            rows.append(("Item", d["held_item"]))
        rows.append(("Origin", d.get("origin_game") or "—"))
        if d.get("met_location"):
            met = d["met_location"]
            if d.get("met_level"):
                met += " · Lv %s" % d["met_level"]
            rows.append(("Met", met))
        if d.get("met_date"):
            rows.append(("Date", d["met_date"]))
        rows.append(("Friend", d.get("friendship", 0)))
        val_x = x + 88
        rh = min(40, (h - 6) // max(1, len(rows)))
        for i, (k, v) in enumerate(rows):
            rc = y + 6 + i * rh + rh // 2
            self._blit_text_left(k, x + 2, rc, theme.TYPE["label"], TEXT_DIM)
            if k == "Friend":
                fr = int(v or 0)
                self._pp_pill_bar(val_x, rc, 96, 8, fr / 255.0,
                                  theme.T["gold1"] if fr >= 220 else theme.T["accent"],
                                  theme.T["surface.dim"])
                self._blit_text_left(str(fr), val_x + 104, rc, theme.TYPE["label"], theme.T["ink1"])
            else:
                self._blit_text_left(str(v), val_x, rc, theme.TYPE["body"], theme.T["ink0"],
                                     max_w=x + w - val_x - 4)
            if i < len(rows) - 1:
                sdl.SetRenderDrawColor(self.ren, 0, 0, 0, 22)
                sep = sdl.Rect(int(x), int(y + 6 + (i + 1) * rh), int(w), 1)
                sdl.RenderFillRect(self.ren, ctypes.byref(sep))

    # ---------- browse feed ----------
    def _drain_feed(self) -> None:
        if not self._sock:
            return
        got = False
        while True:
            try:
                data, _ = self._sock.recvfrom(65535)   # activity payload w/ day-detail can exceed 4KB
            except BlockingIOError:
                break
            except OSError:
                break
            got = True
            self._apply(data)
        if got:
            self._dirty = True

    def _apply(self, data: bytes) -> None:
        try:
            msg = json.loads(data.decode("utf-8", "replace"))
        except (ValueError, UnicodeError):
            return
        ev = msg.get("ev")
        if ev == "deck-reload":
            # a deck switch landed on the bottom deck: relaunch INTO the new theme (tokens +
            # every baked texture reload for free). exec keeps the PID so systemd stays happy;
            # the catalog only sends this while no game is running (mid-game it defers to quit).
            print("splash: deck-reload -> re-exec", flush=True)
            os.execv(sys.executable, [sys.executable] + sys.argv)
        if ev == "activity":
            # catalog opened/updated the Activity view -> become the top half of the dual-screen
            # visualization. Payload is render-ready (catalog computes; we only draw).
            self._act_payload = msg
            self._act_min = msg.get("min_month")
            self._act_max = msg.get("cur_month")
            if self._mode != "activity":
                self._mode = "activity"
                self._act_month = msg.get("cur_month")
                self._act_daysel = None
                self._press = None   # a finger already down predates this mode -> not our gesture
                self._begin_fade()
            if self._act_month is None:
                self._act_month = msg.get("cur_month")
            self._dirty = True
            return
        if ev == "activity-page":          # physical-button paging hint from catalog (D-pad / shoulders)
            if self._mode == "activity":
                self._page_month(int(msg.get("delta", 0) or 0))
            return
        if self._mode == "activity" and ev != "top-state":
            # ANY other feed event returns the top screen to browse mode (the safe default) --
            # _close_activity re-emits game/system-selected, so this reverts in lockstep.
            # EXCEPT top-state: that's the 1Hz level-triggered reconciler heartbeat -- its own
            # handler below compares owners (owner=="activity" = stay), and letting it fall
            # through here bounced the calendar to browse once a second (2026-07-10).
            self._mode = "browse"
            self._press = None   # drop any in-flight gesture with the mode it started in
            self._begin_fade()
            self._dirty = True
        if self._mode == "palpark" and ev in ("game-selected", "system-selected",
                                              "launching", "started"):
            # the bottom is BROWSING again -> the deck is gone. mon-cleared is the polite
            # goodbye; this is the belt-and-suspenders path so the two screens can never
            # stay split (deck on top, catalog on the bottom).
            self._mode = "browse"
            self._pp_mon = None
            self._pp_idle = None
            self._pp_send = None
            self._begin_fade()
            self._dirty = True
        if ev in ("sleep", "screensaver-start"):
            self._dimmed = True
            return
        if ev in ("wake", "screensaver-stop"):
            self._dimmed = False
            self._launching_until = 0.0   # back from a game -> drop the LAUNCHING treatment
            self._begin_fade()
            return
        if ev == "launching":
            # top-screen launch parity: the bottom just showed its LAUNCHING card -> match it here
            self._sys = msg.get("sys", "") or self._sys
            self._name = msg.get("name", "") or self._name
            self._rom = msg.get("rom", "") or self._rom
            # held until the 'started' event clears it (real boot can be ~7s; cleared in lockstep
            # with the bottom switching to now-playing). RA covers this panel meanwhile. The
            # catalog sends its own launch-failure deadline as 'hold' (8s normally, 20s for
            # dual-window 3DS) so a silently failed launch drops the banner here in lockstep
            # instead of holding a stale LAUNCHING treatment for a hardcoded 20s.
            self._launching_until = time.monotonic() + float(msg.get("hold") or 20.0)
            self._ensure_art()
            self._begin_fade()
            self._dirty = True
            return
        if ev == "started":
            # PARITY: the bottom just switched to now-playing -> stop LAUNCHING here in lockstep
            self._launching_until = 0.0
            self._begin_fade()
            self._dirty = True
            return
        if ev == "top-state":
            # RECONCILER (level-triggered): the bottom names its current owner once a
            # second. If we hold a modal surface (palpark/activity) the bottom has left,
            # drop it -- no missed transition event can strand this screen for >1s.
            owner = msg.get("owner") or "browse"
            if self._mode in ("palpark", "activity") and self._mode != owner:
                self._mode = "browse"
                self._press = None
                self._pp_mon = None
                self._pp_idle = None
                self._pp_send = None
                self._act_payload = None
                self._ensure_art()
                self._begin_fade()
                self._dirty = True
            if owner == "browse" and self._mode == "browse" and msg.get("sys"):
                if time.monotonic() >= self._launching_until:
                    # silent convergence: adopt the bottom's selection if we drifted
                    # (splash restart, boot race) -- art only, no haptic tick
                    new = (msg.get("sys", "") or "", msg.get("name", "") or "",
                           msg.get("rom", "") or "")
                    if new != (self._sys, self._name, self._rom):
                        self._sys, self._name, self._rom = new
                        self._ensure_art()
                        self._begin_fade()
                        self._dirty = True
            return
        if ev == "mon-selected":
            # the Pal Park deck moved its selection -> become the top half: this mon, in full.
            prev = (self._pp_mon or {}).get("dex")
            self._pp_mon = msg
            self._pp_detail = msg.get("detail")
            self._pp_tab = msg.get("tab") or "stats"
            self._pp_idle = None
            self._pp_send = None
            self._pp_seen = time.monotonic()
            entering = self._mode != "palpark"
            if entering:
                self._pp_prev_mode = self._mode
                self._mode = "palpark"
            self._ensure_pp_sprite(msg)
            if entering or msg.get("dex") != prev:   # fade on mon change, not tab/detail updates
                self._begin_fade()
            self._dirty = True
            return
        if ev == "palpark-idle":
            entering = self._mode != "palpark"
            if entering:
                self._pp_prev_mode = self._mode
                self._mode = "palpark"
            had_mon = self._pp_mon is not None or self._pp_send is not None
            self._pp_mon = None
            self._pp_idle = msg.get("summary") or {}
            self._pp_send = None
            self._pp_seen = time.monotonic()
            if entering or had_mon:
                self._begin_fade()
            self._dirty = True
            return
        if ev in ("palpark-map", "palpark-decl"):
            # M2 send flow: the bottom is picking a destination / at the customs booth.
            # Same heartbeat contract as mon-selected -- silence self-heals to browse.
            entering = self._mode != "palpark"
            if entering:
                self._pp_prev_mode = self._mode
                self._mode = "palpark"
            prev = self._pp_send or {}
            changed = entering or self._pp_mon is not None or self._pp_idle is not None \
                or prev.get("ev") != ev or prev.get("phase") != msg.get("phase") \
                or (prev.get("dest") or {}).get("label") != (msg.get("dest") or {}).get("label")
            self._pp_send = msg
            self._pp_mon = None
            self._pp_idle = None
            self._pp_seen = time.monotonic()
            self._ensure_pp_sprite(msg.get("mon") or {})
            if changed:
                self._begin_fade()
            self._dirty = True
            return
        if ev == "mon-cleared":
            # deck closed or dropped to a non-mon screen -> restore the pre-Pal-Park view.
            if self._mode == "palpark":
                self._mode = self._pp_prev_mode or "browse"
                self._pp_mon = None
                self._pp_idle = None
                self._pp_send = None
                self._ensure_art()      # repaint whatever browse art was up before
                self._begin_fade()
            self._dirty = True
            return
        if ev in ("game-selected", "system-selected"):
            if msg.get("wake"):
                # atomic quit-restore: wake rides on the selection datagram itself (a separate
                # "wake" packet let us paint one frame of the OLD art before the correction)
                self._dimmed = False
                self._launching_until = 0.0
            # trust the incoming sys verbatim -- falling back to the old self._sys on an
            # empty field silently kept the PREVIOUS system's logo (fail loud, not stale)
            new_sys = msg.get("sys", "") or ""
            new_name = msg.get("name", "") or ""
            new_rom = msg.get("rom", "") or ""
            changed = (new_sys, new_name, new_rom) != (self._sys, self._name, self._rom)
            # a scroll letter, if the forward script grows to send one
            letter = (msg.get("letter") or "").strip()[:1].upper()
            self._sys = new_sys
            self._name = new_name
            self._rom = new_rom
            # tactile scroll feedback (research-backed vocabulary + fast-scroll rate-limit):
            #   system crossing -> firm 'nav_sys' double (always fires);
            #   item scroll -> 'nav', or lighter 'nav_fast' when held, or skip if too fast so
            #   the ERM motor never merges ticks into a continuous drone.
            if changed and self._haptic is not None and not self._dimmed:
                if ev == "system-selected":
                    self._haptic.play("nav_sys")
                    self._last_haptic = time.monotonic()
                else:
                    now = time.monotonic()
                    dt = now - self._last_haptic
                    if dt >= 0.110:
                        self._haptic.play("nav"); self._last_haptic = now
                    elif dt >= 0.045:
                        self._haptic.play("nav_fast"); self._last_haptic = now
                    # else: <45ms since last -> skip (too fast; motor can't keep up)
            if letter:
                self._letter = letter
                self._letter_until = time.monotonic() + 0.9
            self._ensure_art()
            if changed:
                self._begin_fade()   # crossfade the art swap (smooth browse on the top)

    # ---------- render ----------
    def _draw(self) -> None:
        now = time.monotonic()
        if not self._scene_tex or not self._from_tex:
            self._draw_scene(now)
            sdl.RenderPresent(self.ren)
            return
        sdl.SetRenderTarget(self.ren, self._scene_tex)
        self._draw_scene(now)
        sdl.SetRenderTarget(self.ren, None)
        sdl.RenderCopy(self.ren, self._scene_tex, None, None)
        if self._fade_until > now and self._fade_dur > 0:   # fade the previous frame OUT over the new
            a = int(255 * max(0.0, min(1.0, (self._fade_until - now) / self._fade_dur)))
            sdl.SetTextureAlphaMod(self._from_tex, a)
            sdl.RenderCopy(self.ren, self._from_tex, None, None)
        sdl.RenderPresent(self.ren)
        if self._fade_until <= now:                          # keep _from_tex = last presented frame
            sdl.SetRenderTarget(self.ren, self._from_tex)
            sdl.RenderCopy(self.ren, self._scene_tex, None, None)
            sdl.SetRenderTarget(self.ren, None)

    def _begin_fade(self, dur: float = 0.18) -> None:
        if self._from_tex and self._scene_tex:
            self._fade_dur = dur
            self._fade_until = time.monotonic() + dur

    def _draw_scene(self, now: float) -> None:
        if self._mode == "palpark":
            alive = (self._pp_mon is not None or self._pp_idle is not None
                     or self._pp_send is not None) \
                and (now - self._pp_seen) <= 6.0
            if alive:
                self._draw_palpark_scene(now)
                return
            # deck went silent (closed uncleanly / crashed) -> self-heal to browse
            self._mode = "browse"
            self._pp_mon = None
            self._pp_idle = None
            self._pp_send = None
            self._ensure_art()
            self._begin_fade()
        if self._mode == "activity" and self._act_payload is not None:
            self._draw_activity_scene(now)
            return
        sdl.SetRenderDrawColor(self.ren, BG[0], BG[1], BG[2], 255)
        sdl.RenderClear(self.ren)
        # warmth + APP-COLOR FLOOD (the DSi idiom): warm canvas, then the whole screen
        # takes a soft wash of the selected system's signature color. The existing
        # crossfade makes color changes glide as you scroll systems on the bottom.
        self._fill_rect(0, 0, self.W, self.H, theme.T["bg.edge"])
        wall = self._wallpaper()
        if wall:
            dst = sdl.Rect(0, 0, self.W, self.H)
            sdl.RenderCopy(self.ren, wall, None, ctypes.byref(dst))
            dim = int(255 * theme.PARAM["wallpaper.dim"])
            self._th.vgrad(0, 0, self.W, self.H, theme.T["bg.edge"], theme.T["bg.edge"],
                           alpha_top=dim, alpha_bottom=dim)
        else:
            self._th.stretch("bg_glow", 0, 0, self.W, self.H, tint=theme.T["bg.center"])
        acc = theme.SYS_ACCENT.get(self._sys) if self._sys else None
        if acc:
            fm = 1.0 - theme.PARAM["flood.mute"]
            self._th.vgrad(0, 0, self.W, self.H, theme.lite(acc), theme.deep(acc),
                           alpha_top=int(58 * fm), alpha_bottom=int(112 * fm))

        # big art centered in the upper ~75%. Game covers float on an E3 white mat +
        # shadow; keyed system LOGOS (transparent) float matless on the color flood.
        if self._art_tex and self._art_w and self._art_h:
            logo = self._art_key.startswith(str(LOGO_SYSTEMS))
            avail_w = int(self.W * (0.52 if logo else 0.86))
            avail_h = int(self.H * (0.44 if logo else 0.66))
            scale = min(avail_w / self._art_w, avail_h / self._art_h)
            dw = max(1, int(self._art_w * scale))
            dh = max(1, int(self._art_h * scale))
            dx = (self.W - dw) // 2
            dy = int(self.H * 0.12)   # leave the top strip clear for the status bar
            if logo:
                dy += (int(self.H * 0.66) - dh) // 2   # optically center in the art region
            else:
                self._th.nine("shadow_r16", dx - 18, dy - 14, dw + 36, dh + 36, 32, alpha=165)
                self._th.nine("card_r16", dx - 8, dy - 8, dw + 16, dh + 16, 17,
                              tint=theme.T["surface"])
            dst = sdl.Rect(dx, dy, dw, dh)
            sdl.RenderCopy(self.ren, self._art_tex, None, ctypes.byref(dst))
        else:
            self._blit_text_centered(
                self._sys.upper() if self._sys else "RGOS",
                self.W // 2, int(self.H * 0.42), max(18, int(self.H * 0.10)),
                theme.deep(acc) if acc else TEXT_DIM,
            )

        # title strip (game name, or system name)
        title = self._name or (self._sys.upper() if self._sys else "")
        if title:
            self._blit_text_centered(
                title, self.W // 2, int(self.H * 0.88),
                max(14, int(self.H * 0.058)), TEXT,
            )

        # status bar (clock / battery / wifi) - lives here on the TOP screen now,
        # so it no longer scrolls with the ES carousel on the bottom (#4).
        if not self._dimmed:
            self._draw_status_bar()

        # transient scroll letter overlay (big, centered, accent)
        if self._letter and time.monotonic() < self._letter_until:
            self._blit_text_centered(
                self._letter, self.W // 2, self.H // 2,
                max(48, int(self.H * 0.5)), LETTER,
            )

        # LAUNCHING treatment (top-screen launch parity): when the bottom shows its LAUNCHING
        # card, the top shows a matching banner over the game art - so the press visibly lands on
        # BOTH screens at once, until RetroArch maps + covers this panel.
        if self._launching_until and now < self._launching_until:
            bar_y = int(self.H * 0.78)
            bar_h = max(26, int(self.H * 0.10))
            pw = int(self.W * 0.52)
            px = (self.W - pw) // 2
            self._th.pill(px, bar_y, pw, bar_h, fill=acc or LETTER, alpha=242,
                          gloss=True, shadow=2)
            self._blit_text_centered("LAUNCHING", self.W // 2, bar_y + bar_h // 2,
                                     max(13, int(self.H * 0.052)), (255, 255, 255))

        # sleep parity: when the bottom screen sleeps/screensavers, dim this one
        # to match (a near-black scrim over everything). The event scripts also
        # power DSI-2 off on full sleep; this covers the dim-but-on case.
        if self._dimmed:
            sdl.SetRenderDrawColor(self.ren, 0, 0, 0, 235)
            full = sdl.Rect(0, 0, self.W, self.H)
            sdl.RenderFillRect(self.ren, ctypes.byref(full))

    # ---------- activity (dual-screen TOP: calendar heatmap + streak sparkbar) ----------
    @staticmethod
    def _heat_level(secs: float) -> int:
        if secs <= 0:
            return 0
        if secs < 15 * 60:
            return 1
        if secs < 60 * 60:
            return 2
        if secs < 2 * 3600:
            return 3
        return 4

    def _fill_rect(self, x, y, w, h, color) -> None:
        sdl.SetRenderDrawColor(self.ren, color[0], color[1], color[2], 255)
        r = sdl.Rect(int(x), int(y), int(w), int(h))
        sdl.RenderFillRect(self.ren, ctypes.byref(r))

    def _outline_rect(self, x, y, w, h, color, t: int = 3) -> None:
        self._fill_rect(x, y, w, t, color)
        self._fill_rect(x, y + h - t, w, t, color)
        self._fill_rect(x, y, t, h, color)
        self._fill_rect(x + w - t, y, t, h, color)

    def _draw_activity_scene(self, now: float) -> None:
        # never let an activity render bug crash the daemon (that would black the top screen):
        # on any error, drop back to browse mode and paint a clean background.
        try:
            self._draw_activity()
        except Exception as e:
            print(f"activity render error -> browse: {e}", file=sys.stderr)
            self._mode = "browse"
            sdl.SetRenderDrawColor(self.ren, BG[0], BG[1], BG[2], 255)
            sdl.RenderClear(self.ren)

    def _draw_activity(self) -> None:
        if self._act_daysel is not None:
            self._draw_day_detail(self._act_daysel)
            return
        p = self._act_payload or {}
        self._hit_days = {}
        W, H = self.W, self.H
        sdl.SetRenderDrawColor(self.ren, BG[0], BG[1], BG[2], 255)
        sdl.RenderClear(self.ren)

        # month to render -- the splash OWNS this locally (self._act_month) and pages WITHOUT a
        # catalog round-trip. Day totals for the month come from the full day_secs map in the payload.
        month = self._act_month or p.get("cur_month") or datetime.now().strftime("%Y-%m")
        try:
            yy, mm = int(month[:4]), int(month[5:7])
        except (ValueError, IndexError):
            _n = datetime.now()
            yy, mm = _n.year, _n.month
        first_wd, ndays = calendar.monthrange(yy, mm)   # Mon=0
        first_col = (first_wd + 1) % 7                  # shift to Sunday-first columns
        all_secs = p.get("day_secs") or {}
        pfx = f"{yy:04d}-{mm:02d}-"
        days, month_secs = {}, 0.0
        for _k, _v in all_secs.items():
            if _k.startswith(pfx):
                days[str(int(_k[8:10]))] = float(_v)
                month_secs += float(_v)
        achs, month_ach = {}, 0
        for _k, _v in (p.get("day_ach") or {}).items():
            if _k.startswith(pfx) and _v:
                achs[str(int(_k[8:10]))] = int(_v)
                month_ach += int(_v)
        can_prev = bool(self._act_min) and month > self._act_min
        can_next = bool(self._act_max) and month < self._act_max

        # keep the persistent top-screen status bar (clock / battery / wifi) for console-OS consistency
        if not self._dimmed:
            self._draw_status_bar()

        # title + month header with shoulder-page arrows
        self._blit_text_centered(p.get("scope_label") or "ACTIVITY",
                                 W // 2, int(H * 0.085), max(17, int(H * 0.058)), TEXT)
        mlabel = f"{calendar.month_name[mm].upper()} {yy}"
        acy = int(H * 0.165)
        self._blit_text_centered(mlabel, W // 2, acy, max(14, int(H * 0.05)), LETTER)
        if can_prev:
            self._blit_text_centered("<", int(W * 0.10), acy, max(16, int(H * 0.05)), TEXT_DIM)
            self._hit_prev = (int(W * 0.10) - 36, acy - 32, 72, 64)
        else:
            self._hit_prev = None
        if can_next:
            self._blit_text_centered(">", int(W * 0.90), acy, max(16, int(H * 0.05)), TEXT_DIM)
            self._hit_next = (int(W * 0.90) - 36, acy - 32, 72, 64)
        else:
            self._hit_next = None

        # weekday header
        pad_x = int(W * 0.05)
        grid_w = W - 2 * pad_x
        col_w = grid_w / 7.0
        gap = max(3, int(col_w * 0.09))
        cell_w = int(col_w - gap)
        for c, name in enumerate(("Su", "Mo", "Tu", "We", "Th", "Fr", "Sa")):
            self._blit_text_centered(name, int(pad_x + c * col_w + col_w / 2),
                                     int(H * 0.235), max(9, int(H * 0.028)), TEXT_DIM)

        # calendar grid, cells tinted by play intensity; today ringed in red
        gy0 = int(H * 0.275)
        grid_bottom = int(H * 0.72)
        nrows = (first_col + ndays + 6) // 7
        row_h = min(int(col_w), (grid_bottom - gy0) // max(1, nrows))
        cell_h = max(8, row_h - gap)
        now_dt = datetime.now()
        cur_month = (yy == now_dt.year and mm == now_dt.month)
        for d in range(1, ndays + 1):
            idx = first_col + (d - 1)
            r, c = divmod(idx, 7)
            cx = int(pad_x + c * col_w)
            cy = gy0 + r * row_h
            self._hit_days[d] = (cx, cy, cell_w, cell_h)
            lvl = self._heat_level(float(days.get(str(d), 0) or 0))
            self._fill_rect(cx, cy, cell_w, cell_h, HEAT[lvl])
            self._blit_text_centered(str(d), cx + cell_w // 2, cy + cell_h // 2,
                                     max(9, int(cell_h * 0.42)),
                                     (255, 255, 255) if lvl >= 3 else TEXT_DIM)
            if cur_month and d == now_dt.day:
                self._outline_rect(cx, cy, cell_w, cell_h, (196, 30, 30), 3)
            if achs.get(str(d)):
                # gold trophy pip: an achievement fell on this day
                dot = max(4, cell_w // 7)
                self._fill_rect(cx + cell_w - dot - 3, cy + 3, dot, dot, GOLD)

        # console-mix bar: which systems you played THIS month, by time (from day_detail's per-game
        # sys+secs). A different dimension than the temporal calendar above, so not redundant.
        mix = {}
        for _k, _games in (p.get("day_detail") or {}).items():
            if _k.startswith(pfx):
                for _g in _games:
                    _sy = (_g.get("sys") or "").upper()
                    if _sy:
                        mix[_sy] = mix.get(_sy, 0.0) + float(_g.get("s", 0))
        mix_items = sorted(mix.items(), key=lambda kv: kv[1], reverse=True)
        mtot = sum(v for _, v in mix_items)
        if mtot > 0:
            self._blit_text_centered("what you played", W // 2, int(H * 0.74),
                                     max(9, int(H * 0.028)), TEXT_DIM)
            sb_y, sb_h = int(H * 0.775), int(H * 0.065)
            x = pad_x
            for i, (sy, v) in enumerate(mix_items):
                seg = int(grid_w * (v / mtot))
                if seg < 3:
                    continue
                self._fill_rect(x, sb_y, seg, sb_h, MIXPAL[i % len(MIXPAL)])
                if seg > 44:                          # wide enough to label inside the segment
                    self._blit_text_centered(sy, x + seg // 2, sb_y + sb_h // 2,
                                             max(10, int(H * 0.032)), (255, 255, 255))
                x += seg

        # footer rollup
        streak = int(p.get("streak") or 0)
        hrs = month_secs / 3600.0
        htxt = f"{hrs:.1f}h" if hrs >= 0.1 else f"{int(month_secs // 60)}m"
        foot = f"{htxt} this month"
        if month_ach > 0:
            foot += f"   -   {month_ach} trophies"
        if streak > 0:
            foot += f"   -   {streak} day streak"
        self._blit_text_centered(foot, W // 2, int(H * 0.925), max(11, int(H * 0.04)), TEXT)

        if self._dimmed:
            sdl.SetRenderDrawColor(self.ren, 0, 0, 0, 235)
            sdl.RenderFillRect(self.ren, ctypes.byref(sdl.Rect(0, 0, W, H)))

    def _draw_day_detail(self, day) -> None:
        """Tap-a-day panel: that day's games (time each), with a back affordance to the calendar."""
        p = self._act_payload or {}
        W, H = self.W, self.H
        sdl.SetRenderDrawColor(self.ren, BG[0], BG[1], BG[2], 255)
        sdl.RenderClear(self.ren)
        if not self._dimmed:
            self._draw_status_bar()
        month = self._act_month or p.get("cur_month") or datetime.now().strftime("%Y-%m")
        try:
            yy, mm = int(month[:4]), int(month[5:7])
        except (ValueError, IndexError):
            _n = datetime.now()
            yy, mm = _n.year, _n.month
        detail = (p.get("day_detail") or {}).get(f"{month}-{int(day):02d}") or []
        self._blit_text_left("< back", int(W * 0.05), int(H * 0.085), max(14, int(H * 0.046)), LETTER)
        self._hit_back = (0, 0, int(W * 0.34), int(H * 0.17))
        self._blit_text_centered(f"{calendar.month_name[mm][:3].upper()} {day}, {yy}",
                                 W // 2, int(H * 0.085), max(17, int(H * 0.058)), TEXT)
        tot = sum(float(g.get("s", 0)) for g in detail)
        tot_ach = sum(int(g.get("a", 0) or 0) for g in detail)
        plural = "s" if len(detail) != 1 else ""
        head = f"{self._fmt_secs(tot)}   .   {len(detail)} game{plural}"
        if tot_ach:
            head += f"   .   {tot_ach} troph" + ("y" if tot_ach == 1 else "ies")
        self._blit_text_centered(head, W // 2, int(H * 0.17), max(12, int(H * 0.042)), TEXT_DIM)
        if not detail:
            self._blit_text_centered("Nothing played this day", W // 2, H // 2,
                                     max(14, int(H * 0.05)), TEXT_DIM)
        else:
            y0 = int(H * 0.255)
            rh = min(int(H * 0.115), (int(H * 0.9) - y0) // max(1, len(detail)))
            for i, g in enumerate(detail):
                ry = y0 + i * rh
                self._fill_rect(int(W * 0.05), ry + 3, int(W * 0.90), rh - 6, PANEL)
                sysu = (g.get("sys") or "").upper()
                label = (g.get("n") or "") + (f"   ({sysu})" if sysu else "")
                self._blit_text_left(label, int(W * 0.08), ry + rh // 2, max(14, int(H * 0.046)), TEXT)
                self._blit_text_right(self._fmt_secs(g.get("s", 0)), int(W * 0.95),
                                      ry + rh // 2, max(13, int(H * 0.046)), LETTER)
                na = int(g.get("a", 0) or 0)
                if na:
                    # gold unlock count, right-aligned short of the playtime column
                    self._blit_text_right(f"+{na} ach", int(W * 0.80),
                                          ry + rh // 2, max(12, int(H * 0.042)), GOLD)
        if self._dimmed:
            sdl.SetRenderDrawColor(self.ren, 0, 0, 0, 235)
            sdl.RenderFillRect(self.ren, ctypes.byref(sdl.Rect(0, 0, W, H)))

    @staticmethod
    def _fmt_secs(secs) -> str:
        s = int(secs or 0)
        h, m = s // 3600, (s % 3600) // 60
        if h:
            return f"{h}h {m}m"
        if m:
            return f"{m}m"
        return f"{s}s"

    # ---------- top-screen touch (event1, raw evdev; mirrors catalog's bottom reader) ----------
    def _touch_run(self) -> None:
        try:
            fd = os.open(_TOP_NODE, os.O_RDONLY | os.O_NONBLOCK)
        except OSError as e:
            print(f"top touch open failed ({_TOP_NODE}): {e}", file=sys.stderr)
            return
        print(f"top touch reader live on {_TOP_NODE} fd={fd}", file=sys.stderr)
        slot = 0
        x = y = 0
        active = False
        pending_down = False
        try:
            while not self._touch_stop.is_set():
                r, _, _ = select.select([fd], [], [], 0.2)
                if not r:
                    continue
                try:
                    data = os.read(fd, _EV_SZ * 256)
                except OSError:
                    continue
                for off in range(0, len(data) - _EV_SZ + 1, _EV_SZ):
                    _, _, typ, code, val = struct.unpack(_EV_FMT, data[off:off + _EV_SZ])
                    if typ == _EV_ABS:
                        if code == _ABS_MT_SLOT:
                            slot = val
                        elif slot == 0:
                            if code == _ABS_MT_TRACKING_ID:
                                if val >= 0:
                                    active = True
                                    pending_down = True
                                elif active:
                                    self._touchq.put(("up", x, y))
                                    active = False
                            elif code == _ABS_MT_POSITION_X:
                                x = val
                            elif code == _ABS_MT_POSITION_Y:
                                y = val
                    elif typ == _EV_SYN and code == _SYN_REPORT and active:
                        self._touchq.put(("down" if pending_down else "motion", x, y))
                        pending_down = False
        except Exception as e:
            print(f"top touch reader stopped: {e}", file=sys.stderr)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def _drain_touch(self) -> None:
        got = False
        try:
            while True:
                kind, x, y = self._touchq.get_nowait()
                got = True
                self._on_touch(kind, x, y)
        except queue.Empty:
            pass
        if got:
            self._dirty = True

    def _on_touch(self, kind: str, x: int, y: int) -> None:
        # Touch means something on the Activity screen and the Pal Park summary tabs;
        # ignore during plain browse.
        if self._mode == "palpark":
            if kind == "down":
                self._press = (x, y)
                return
            if kind != "up" or self._press is None:
                return
            px, py = self._press
            self._press = None
            if abs(x - px) > 40 or abs(y - py) > 40:
                return
            for t_key, rect in self._pp_hit_tabs:
                if self._in(rect, x, y):
                    if t_key != self._pp_tab:
                        self._pp_tab = t_key
                        self._dirty = True
                        if self._haptic is not None and not self._dimmed:
                            self._haptic.play("nav")
                        try:  # keep the bottom deck's tab in lockstep (its own cmd port)
                            self._cmd_sock.sendto(
                                json.dumps({"ev": "palpark-tab", "tab": t_key}).encode(),
                                (UDP_HOST, 55358))
                        except OSError:
                            pass
                    return
            return
        if self._mode != "activity":
            return
        if kind == "down":
            self._press = (x, y)
            return
        if kind != "up":
            return
        if self._press is None:
            # no matching down IN THIS MODE (the gesture straddled a browse<->activity flip):
            # discarding it beats the old (x, y) fallback, which forced dx=dy=0 and reclassified
            # a mid-flip swipe as a stationary tap at the lift point.
            return
        px, py = self._press
        self._press = None
        dx, dy = x - px, y - py
        p = self._act_payload or {}
        # DAY-DETAIL view: a back tap (top-left) or a swipe-right returns to the calendar.
        if self._act_daysel is not None:
            if self._in(self._hit_back, x, y) or (dx > 60 and abs(dx) > abs(dy)):
                self._act_daysel = None
                self._dirty = True
            return
        # CALENDAR: horizontal swipe pages months; taps hit the arrows or a day cell (LOCAL nav).
        if abs(dx) > 60 and abs(dx) > abs(dy):
            self._page_month(-1 if dx > 0 else 1)            # swipe right -> older, left -> newer
            return
        if self._in(self._hit_prev, x, y):
            self._page_month(-1)
            return
        if self._in(self._hit_next, x, y):
            self._page_month(1)
            return
        for day, rect in self._hit_days.items():
            if self._in(rect, x, y):
                key = f"{self._act_month}-{int(day):02d}"
                if (p.get("day_detail") or {}).get(key):     # only days with plays open a panel
                    self._act_daysel = day
                    self._dirty = True
                return

    @staticmethod
    def _in(rect, x, y) -> bool:
        if not rect:
            return False
        rx, ry, rw, rh = rect
        return rx <= x <= rx + rw and ry <= y <= ry + rh

    def _page_month(self, delta: int) -> None:
        """Change the displayed month LOCALLY (no catalog round-trip). Clamped to [min, cur]."""
        if not self._act_month:
            return
        m = self._month_add(self._act_month, delta)
        if self._act_min and m < self._act_min:
            m = self._act_min
        if self._act_max and m > self._act_max:
            m = self._act_max
        if m != self._act_month:
            self._act_month = m
            self._act_daysel = None
            self._dirty = True

    @staticmethod
    def _month_add(ym: str, delta: int) -> str:
        y, mo = int(ym[:4]), int(ym[5:7])
        mo += delta
        while mo > 12:
            mo -= 12
            y += 1
        while mo < 1:
            mo += 12
            y -= 1
        return f"{y:04d}-{mo:02d}"

    def _cmd(self, msg: dict) -> None:
        if self._cmd_sock is None:
            return
        try:
            self._cmd_sock.sendto(json.dumps(msg).encode(), (UDP_HOST, CMD_PORT))
        except OSError:
            pass

    # ---------- loop ----------
    def _loop(self) -> int:
        ev = sdl.Event()
        self._ensure_art()
        last = 0.0
        try:
            while self._running:
                while sdl.PollEvent(ctypes.byref(ev)):
                    if ev.type == sdl.EVENT_QUIT:
                        self._running = False
                self._drain_feed()
                self._drain_touch()
                now = time.monotonic()
                # redraw on change, DURING a crossfade, while launching/letter is showing, or idle tick.
                # +0.06 pad: one extra repaint AFTER the fade deadline. The last in-fade repaint lands
                # at whatever alpha the ~16ms tick hits (usually 5-15%), and without the pad nothing
                # redraws until the 0.5s idle tick -- a ghost of the old frame sat at ~10% for up to
                # half a second whenever a scroll stopped right as its fade ended.
                fading = (self._fade_until + 0.06) > now
                if (self._dirty or fading
                        or (self._launching_until and now < self._launching_until)
                        or (self._letter and now < self._letter_until)
                        or (now - last) > 0.5):
                    if not self._art_tex and (self._rom or self._sys):
                        self._ensure_art()   # retry a failed/mid-write art load on the idle tick
                    self._draw()
                    self._dirty = False
                    last = now
                sdl.Delay(16)
        finally:
            self._teardown()
        return 0

    def _teardown(self) -> None:
        self._touch_stop.set()
        if self._cmd_sock:
            try:
                self._cmd_sock.close()
            except OSError:
                pass
        if self._haptic:
            self._haptic.close()
        if self._art_tex:
            sdl.DestroyTexture(self._art_tex)
        for f in self._fonts.values():
            sdl.TTF_CloseFont(f)
        if self.ren:
            sdl.DestroyRenderer(self.ren)
        if self.win:
            sdl.DestroyWindow(self.win)
        if self._sock:
            self._sock.close()
        sdl.TTF_Quit()
        sdl.IMG_Quit()
        sdl.Quit()


def main() -> int:
    return Splash().start()


if __name__ == "__main__":
    sys.exit(main())
