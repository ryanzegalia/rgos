# SPDX-License-Identifier: GPL-2.0-or-later
# catalog.py - lowerdeck TOUCH CATALOG: the bottom-screen frontend.
#
# A systems grid -> games grid, browsed entirely by touch with the shared iOS-grade scroll
# engine + haptics. It READS the library through library.py, drives the TOP splash over the
# browse feed (UDP 127.0.0.1:55356), and LAUNCHES games by POSTing to the headless launch
# backend's :1234 IPC (es_shim.py), which runs runemu.
#
# Launching is not a thin hand-off: _launch_game() releases the gamepad so RetroArch gets
# input and re-grabs on game-end, queues a press that arrives while a previous runemu chain
# is still tearing down, and carries an ES-wedge detector (exec.log frozen ~4s after the POST
# means runemu never spawned) with auto-recovery.
#
# Reuses sdl2.py (render), scroll.py (physics), haptics.py (feedback), library.py (data).
# Wayland app_id "lowerdeck-catalog" so Sway can pin it to the bottom panel.

import ctypes
import datetime
import fcntl
import http.client
import json
import os
import queue
import random
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET

import math

import sdl2 as sdl
import syscfg
import ppsspp_cfg
import theme
try:
    import dos_surface   # bespoke 'pc' bottom-screen surface (KBD/PAD/BOTH)
except Exception as _dos_e:
    dos_surface = None
    print(f"[catalog] dos_surface unavailable: {_dos_e}", file=sys.stderr, flush=True)
try:
    import poketch_view   # bespoke live Pokemon companion page (POKETCH)
except Exception as _ptch_e:
    poketch_view = None
    print(f"[catalog] poketch_view unavailable: {_ptch_e}", file=sys.stderr, flush=True)
from scroll import Scroll1D
from library import Game, load_systems, players_max, series_key, thumb_path, THUMB_PX

try:
    from ra_client import RAClient   # RA network-control client (GET_STATUS = real "game started")
except Exception:
    RAClient = None

try:
    import osd_toast as _osd_toast_mod   # in-game OSD pill: imported ONCE (2026-07-11 -- the
    # per-press `python3 osd_toast.py` spawn cost ~0.5s on this SoC, the whole "laggy OSD" feel)
except Exception as _osd_e:
    _osd_toast_mod = None
    print(f"[catalog] osd_toast import failed (falling back to spawn): {_osd_e}",
          file=sys.stderr, flush=True)

try:
    # RetroAchievements stack (upstream lowerdeck): local proxy state poller + the list view
    from ra_state import RAStatePoller
    from achievements_view import AchievementsView
    from layout import Rect
    from settings_view import SettingsView
except Exception:
    RAStatePoller = AchievementsView = Rect = SettingsView = None

try:
    # PAL PARK deck (Pal Park bank browser; talks to palpark-cli serve on localhost)
    from palpark_view import PalParkView
except Exception:
    PalParkView = None

try:
    import settings_model
except Exception:
    settings_model = None

try:
    import fx_registry               # curated shader+overlay browser catalog (FX page)
except Exception:
    fx_registry = None

try:
    import devapply                  # bottom-screen power (Settings > Display)
except Exception:
    devapply = None

try:
    from haptics import HapticMotor
except Exception:
    HapticMotor = None

try:
    from guides import GuideStore, wrap_text, parse_guide, norm_title   # GUIDES page (GameFAQs TXT)
except Exception:
    GuideStore = wrap_text = parse_guide = norm_title = None

try:
    import genome_lanes              # HOME LANES: server-genome mood lanes (optional file)
except Exception:
    genome_lanes = None

import bisect

import select
import struct

# Route B: read the BOTTOM Goodix panel (event2) directly from its evdev node with a
# RAW os.read + struct.unpack of `struct input_event` (NOT libevdev - libevdev's
# internal buffering swallowed events on this device; a raw select+read gets every
# frame, as the dual-node diagnostic proved live). Sway routes the shared Goodix node
# to ES's seat, so a separate client never gets SDL/Wayland touch; the non-grabbing
# raw read coexists with ES + the compositor.
_BOTTOM_NODE = "/dev/input/by-path/platform-fe5e0000.i2c-event"  # bottom panel (fe5e)
_EV_FMT = "@llHHi"                       # struct input_event on aarch64 (24 bytes)
_EV_SZ = struct.calcsize(_EV_FMT)
_EV_SYN, _EV_KEY, _EV_ABS = 0x00, 0x01, 0x03
_SYN_REPORT = 0x00
_ABS_MT_SLOT = 0x2f
_ABS_MT_TRACKING_ID = 0x39
_ABS_MT_POSITION_X = 0x35
_ABS_MT_POSITION_Y = 0x36

# Gamepad (event7 / retrogame_joypad): raw evdev read + EVIOCGRAB so ES (which also reads
# event7) is EXCLUDED -> the catalog is the sole pad consumer. Codes confirmed live via
# touch-routing/gamepad_probe.py (2026-06-09). The DPAD is discrete BTN_DPAD_* (no hat/axis).
_GAMEPAD_NODE = "/dev/input/event7"
_EVIOCGRAB = 0x40044590                  # _IOW('E', 0x90, int)
BTN_A, BTN_B, BTN_X, BTN_Y = 0x131, 0x130, 0x133, 0x134   # EAST=A, SOUTH=B, NORTH=X, WEST=Y
# DS overlay (standalone/DraStic): FUNCTION = the overlay chord; L2/R2/R3 are DraStic's
# config-bound quick-load/save/fast-forward (SDL buttons 6/7/12)
BTN_MODE, BTN_START, BTN_L2, BTN_R2, BTN_R3 = 0x13c, 0x13b, 0x138, 0x139, 0x13e
DSS_DIR = "/storage/.config/drastic/savestates"
DS_SAVE_TIMEOUT = 8.0   # max secs to hold DraStic resumed waiting for an injected savestate write to land
# ROCKNIX's PPSSPP writes savestates (and its own .jpg screenshot) here, named by
# ROM STEM + slot (verified live: "<stem>_0.ppst" + "<stem>_0.jpg"). The shelf's
# PPSSPP backend mirrors the DraStic pattern: hot slot = PPSSPP's own StateSlot
# file (R2/L2 = its Save/Load State binds), SLOT 1-3 = our file copies of it.
PPST_DIR = "/storage/roms/savestates/psp/ppsspp-sa"
PPSSPP_INI_PATH = "/storage/.config/ppsspp/PSP/SYSTEM/ppsspp.ini"
RETROARCH_CFG_PATH = "/storage/.config/retroarch/retroarch.cfg"
DRASTIC_CFG = "/storage/.config/drastic/config/drastic.cfg"
PROFILE_CACHE = "/storage/lowerdeck/profile.json"   # last-known RA identity (the chip)
# Per-game play-session history (JSON-lines, one record per finished session). Durable record of
# what was played + when + for how long -> feeds the Activity view (Steam/3DS-style game history).
# Appended on game-end (_log_play_session); start time is the REAL game-start (the now-playing flip).
PLAYLOG_PATH = "/storage/lowerdeck/playlog.jsonl"
# Per-game RetroAchievements snapshot (JSON object keyed by ROM path), merge-written at game-end from
# the live ra_proxy STATE (which holds earned/total in memory but never persists it). Lets the Activity
# view show achievement progress OFFLINE -- a flat file read, no live network. See _log_ra_snapshot.
RA_ACTIVITY_PATH = "/storage/lowerdeck/ra_activity.json"
# Per-unlock event log (JSON-lines, playlog's sibling): which trophy fell on which day.
# Written by _log_cheevo_events on every FRESH unlock; read by _load_activity so the
# Activity calendar/day-detail can show trophies OFFLINE.
CHEEVOLOG_PATH = "/storage/lowerdeck/cheevolog.jsonl"
# Per-ROM PSP screen-fill mode (JSON object keyed by ROM path), value {"fill": "off"|"crop"}.
# "off" = PPSSPP's default fit (letterbox on the 4:3 panel); "crop" = uniform overscan zoom
# (DisplayScale) that fills the panel top-to-bottom with NO stretch, cropping the L/R edges.
# Applied to ppsspp.ini at launch (_apply_psp_fill); toggled from the NOW PLAYING "FILL" chip.
PSP_PREFS_PATH = "/storage/lowerdeck/psp_prefs.json"
BTN_L1, BTN_R1 = 0x136, 0x137                             # TL / TR shoulders
BTN_SELECT = 0x13a                                        # small button next to FUNCTION -> Settings
BTN_DPAD_UP, BTN_DPAD_DOWN = 0x220, 0x221
BTN_DPAD_LEFT, BTN_DPAD_RIGHT = 0x222, 0x223

APP_ID = "lowerdeck-catalog"
AZAHAR_APP_ID = "org.azahar_emu.Azahar"   # 3DS (azahar) window app_id; opens TWO windows (dual)
UDP = ("127.0.0.1", 55356)
CMD_PORT = 55357                          # reverse channel: the TOP-screen splash -> catalog (page/launch)

# Sway identifier of the (merged - BOTH panels, lesson 13) Goodix touch device. While a game
# runs we disable it IN SWAY (`input ... events disabled`): compositor-delivered bottom touches
# focus the catalog surface and PAUSE RA (pause_nonactive, lesson 39). Our own touch input is
# the RAW evdev reader below libinput, which keeps every frame regardless - so the in-game
# savestate shelf stays touchable while Sway ignores the panel entirely.
GOODIX_SWAY_ID = '"1046:911:Goodix_Capacitive_TouchScreen"'

# RetroAchievements via the local ra_proxy (upstream lowerdeck's interposer). RA is pointed at
# the proxy by `cheevos_custom_host = "http://127.0.0.1:8080"` in retroarch.cfg (persists -
# setsettings.sh never writes that key; the http:// prefix is REQUIRED or rcheevos tries TLS
# against the plain-HTTP proxy). The catalog spawns the proxy at launch; the proxy forwards
# everything upstream (unlocks still land on retroachievements.org) and self-terminates ~3s
# after RetroArch dies, so its lifecycle exactly tracks the game's.
RA_PROXY_PY = "/storage/lowerdeck/ra_proxy.py"
RA_PROXY_URL = "http://127.0.0.1:8080"
# ffmpeg for lazy box-art thumbnail generation (the stream ships one; fall back to PATH). Empty
# string = no generator -> the art worker just loads the full cover (slower, but still works).
FFMPEG_BIN = ("/storage/stream/bin/ffmpeg" if os.path.exists("/storage/stream/bin/ffmpeg")
              else (shutil.which("ffmpeg") or ""))
BADGES_DIR = "/storage/thumbnails/cheevos/badges"

# In-game savestate shelf geometry (horizontal kinetic strip - Scroll1D w/ haptic detents)
SHELF_PAD = 14
SHELF_CARD_W = 150
SHELF_GAP = 10
SHELF_TOP = 252
SHELF_CARD_H = 170
# DraStic r2.5.2.2 breaks some games' SFX on ANY savestate load (even a state
# saved seconds earlier in a healthy session); only a cold boot plays clean. The
# shelf is DISABLED for those games until a deep fix lands - battery save from
# the game's own menu instead. Matched as a rom-stem prefix. Full story:
# drastic-internals chapter, "GS:DD SFX PITCH-DOWN SOLVED" (2026-07-11).
DSS_STATE_AUDIO_BROKEN = ("Golden Sun - Dark Dawn",)
SHELF_LABEL_H = 28

# In-game idle-dim (feel-tune knobs): seconds of no touch before the bottom fades,
# and how dark it goes (0-255 overlay alpha; 225 = ~88% black).
IDLE_DIM_SEC = 25.0
IDLE_DIM_ALPHA = 225

# Activity view (Last Played / playtime / cheevos) bottom-screen layout
ACT_HEADER_H = 42       # top title strip (ACTIVITY + streak)
ACT_ROW_H = 66          # recent-games list row height (must match _activity_tap hit-test)
ACT_MIX_H = 34          # bottom system-mix bar strip

# HOME LANES view ("home"): vertical stack of horizontal game-card lanes (Netflix idiom).
# NOTE: "shelf" is TAKEN (the in-game savestate strip) -- this feature is LANES everywhere.
LANE_TITLE_H = 26       # small-caps lane title strip above each card row
LANE_CARD_W = 92        # reduced game tile (games grid is ~200px wide; art still reads)
LANE_CARD_H = 128       # card = art + name label
LANE_GAP = 10           # gap between cards in a lane
LANE_PAD = 12           # lane left/right margin
LANE_ROW_H = LANE_TITLE_H + LANE_CARD_H + 14   # one lane row in the vertical stack
AKNF_PATH = "/storage/lowerdeck/aknf.tsv"       # curated "All Killer No Filler" picklist
DORMANT_DAYS = 90       # SHELVED lane: played once but untouched this many days (Backloggd "Shelved")
ALMOST_FRAC = 0.60      # ALMOST THERE lane: RA sets at least this complete (but < 100%)
# Metadata lane index (COUCH CO-OP / CRITICS' PICKS need every system's metadata, but a
# full-library gamelist parse on each home-entry is the exact cost the lazy per-system
# loader avoids). One-time scan -> tiny JSON keyed by per-gamelist mtime; later entries
# reparse only systems whose gamelist actually changed. Cold cache degrades gracefully:
# lanes render from whatever is indexed so far and complete on the next visit.
LANE_INDEX_PATH = "/storage/lowerdeck/lane_index.json"

# FRANCHISE STACKS: collapse a system's grid so a series folds into ONE badged card
# (tap explodes it into its members; BACK collapses). series_key() derives the franchise
# from the title string alone -- no genome / no scrape needed. A group needs at least
# STACK_MIN entries to collapse; singles/pairs stay as normal tiles. STACKS_DEFAULT is the
# out-of-box mode (a persisted per-device pref overrides it). The demand: ES-DE #995 /
# Playnite #2592 -- the top structural ask nobody ships.
STACK_MIN = 3
STACKS_DEFAULT = True
# A-Z FAST-SCROLL RAIL: a thin letter strip down the games-view right edge; drag a thumb to
# jump straight to a letter (the touch twin of the gamepad QUICK SCROLL). Universal by
# construction -- it indexes whatever games are displayed, any size, no genome/scrape needed.
SCRUB_W = 24            # rail width (right edge)
SCRUB_MIN_GAMES = 40    # only show the rail once a list is longer than ~a screen of scrolling
STACK_PREFS_PATH = "/storage/lowerdeck/stack_prefs.json"    # {"on": bool}
# series_key groups the ES "ZZZ(notgame)" placeholder rows under one bogus franchise --
# never collapse (or count) those into a stack.
_NONGAME_SERIES_PREFIX = "zzz"
# COLLECTION WORDMARKS: white-on-alpha franchise logos (Wikimedia Commons PD/CC0/CC-BY,
# fetched by tools/fetch_collection_logos.py -- NO AI assets). A Stack whose display name
# keys to a file here gets a wordmark card face, tinted live with the theme ink (same
# trick as the white chrome assets). Absent file -> label + fan (the shipped default).
COLLECTIONS_DIR = "/storage/lowerdeck/assets/theme/collections"


def _collection_key(name):
    """Filename key for a franchise display name -- mirrors fetch_collection_logos.key_of.
    ("The Legend of Zelda" -> "the-legend-of-zelda", "Pok\u00e9mon" -> "pokemon")"""
    import unicodedata
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


class Stack:
    """A collapsed franchise card in the games grid. Duck-types Game for the grid layer
    (name / image / rom) but carries .members (the real Games, name-sorted) and .count.
    rom == "" is the non-launchable sentinel: activating a Stack EXPANDS it instead of
    launching. The card is a COLLECTION, not a game: it labels itself with the FRANCHISE
    (genome `series` when supplied via display=, else the representative's title with its
    sequel/subtitle markers stripped) and fans REAL member covers behind the front one."""
    __slots__ = ("name", "rom", "image", "members", "count", "series", "fan",
                 "wordmark")

    def __init__(self, series, members, display=None):
        self.series = series
        self.members = members
        self.count = len(members)
        rep = members[0]
        if display:
            self.name = display                  # canonical franchise name (genome series)
        else:
            base = re.split(r"\s*:\s+|\s+-\s+", rep.name, maxsplit=1)[0]
            base = re.sub(r"[\(\[].*?[\)\]]", "", base).strip()
            words = base.split()
            # name the FRANCHISE, not one member: strip the rep's trailing sequel marker
            # ("Final Fantasy 9" -> "Final Fantasy"), mirroring library.series_key. Single
            # letters stay ("Mega Man X"), and never strip down to nothing ("1942").
            while len(words) > 1:
                w = words[-1].rstrip("'!,.").lower()
                if w.isdigit() or (len(w) >= 2
                                   and re.match(r"^x{0,3}(ix|iv|v?i{0,3})$", w)):
                    words.pop()
                    continue
                break
            self.name = " ".join(words).strip() or rep.name
        arts = [m.image for m in members if m.image]
        self.image = arts[0] if arts else rep.image
        self.fan = arts[1:3]     # the next member covers peek out behind the front
        wk = _collection_key(self.name)
        p = (COLLECTIONS_DIR + "/" + wk + ".png") if wk else ""
        self.wordmark = p if (p and os.path.isfile(p)) else None
        self.rom = ""            # sentinel: not launchable -> expand on activate


# Long-press shelf menu: DELETE is hold-to-confirm - the finger must DWELL on it this long
# (fill animation) before the delete commits. Release early = nothing (accidental-delete guard).
MENU_DEL_HOLD_SEC = 0.9

# QUICK SCROLL (hold dpad/stick to rip through the library - the old ES fast-scroll feel).
# This pad has NO kernel autorepeat (EV lacks EV_REP, lesson 19) -> software repeat: hold a
# direction NAV_REPEAT_DELAY, then repeat with an accelerating ramp; a big letter + scrim
# overlays the grid while ripping, and the TOP splash gets a throttled feed + the letter.
NAV_REPEAT_DELAY = 0.32     # hold this long before auto-repeat engages
NAV_REPEAT_START = 0.115    # first repeat interval (~9 moves/sec)
NAV_REPEAT_MIN = 0.040      # terminal interval (~25 moves/sec)
QS_EMIT_IV = 0.20           # top-splash feed cadence during a rip (art crossfades keep up)

# In-game GUIDES page (page 2, the Pixel Guide answer): classic GameFAQs TXT walkthroughs,
# self-hosted on a LAN guides-server (:8160), matched per game + cached on the SD card.
IG_PAGES = 3             # max in-game pages; the live set is _page_kinds() (standalone
                         # DraStic games drop ACHIEVEMENTS -> NOW PLAYING / GUIDES)
MONO_FONT = "/usr/share/fonts/liberation/LiberationMono-Regular.ttf"
GUIDE_COLS = 80          # classic FAQs are 80-col ASCII: render them UNWRAPPED
GUIDE_FONT_PX = 13       # 13px LiberationMono ~= 7.8px advance -> 80 cols = 624px
GUIDE_PAD = 8            # reader side margin (640 - 2*8 = 624 = exactly 80 cols)
GUIDE_LINE_H = 17
GUIDE_BLOCK_LINES = 26   # lines per pre-rendered text-block texture
GUIDE_TOP = 64           # reader text region top (under strip + reader header)
GUIDE_CARD_H = 56        # guide-list card height (v6.2 metadata cards)
GUIDE_CARD_GAP = 10
GUIDE_LIST_TOP = 70
GUIDE_LIST_BOT = 436     # cards clip here (page dots live below)
# v6.3 BEAUTIFIER: styled reader (headings / reflowed prose / mono fallback) + INDEX
GUIDE_BLOCK_H = GUIDE_BLOCK_LINES * GUIDE_LINE_H   # pixel height of one block texture
GUIDE_P_PX = 14          # beautified prose size (the DSi/system font)
GUIDE_P_LH = 19
GUIDE_P_X = 12           # prose left margin; bullet continuations hang +14
GUIDE_H1_H = 38          # section heading cell (accent bar + 17px title)
GUIDE_H2_H = 27
GUIDE_HR_H = 16
GUIDE_PARA_PAD = 5       # extra air under each prose paragraph
GUIDE_TOC_ROW = 34       # INDEX overlay row height
GUIDE_BOT_FADE = 44      # bottom fade band (text dissolves under the page dots)

# DSi-light palette -- aliases into the design system so deck themes reach every
# call site that grew up on these names. Values resolve AFTER theme.py has applied
# the active deck (its loader runs at import), so these follow the theme.
BG = theme.T["bg.base"]
TEXT = theme.T["ink0"]
TEXT_DIM = theme.T["ink1"]
ACCENT = theme.T["accent"]
HEADER_BG = theme.T["header.bg"]

FONT_CANDIDATES = [
    "/storage/.config/emulationstation/themes/dii-ess-aye/assets/fonts/dsi_font.otf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
]


class _BottomTouch:
    """Route B touch source: reads the bottom Goodix panel (event2) with a RAW evdev
    read in a daemon thread and pushes ('down'|'motion'|'up', x, y) tuples - in raw
    0..639 / 0..479 panel pixels (1:1 with the 640x480 bottom surface) - to a queue
    drained on the MAIN thread (SDL/render state must never be touched off-thread).
    Parses MT protocol B for slot 0 (primary finger); multitouch is a later phase.
    """

    def __init__(self, q, node=_BOTTOM_NODE):
        self.q = q
        self.node = node
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._t.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        try:
            fd = os.open(self.node, os.O_RDONLY | os.O_NONBLOCK)
        except OSError as e:
            print(f"[catalog] touch open failed ({self.node}): {e}", file=sys.stderr, flush=True)
            return
        print(f"[catalog] raw touch reader live on {self.node} fd={fd}", file=sys.stderr, flush=True)
        slot = 0          # current MT slot being described by the byte stream
        x = y = 0         # latest slot-0 position
        active = False    # slot-0 finger currently down
        pending_down = False
        try:
            while not self._stop.is_set():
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
                                    print(f"[catalog] touch DOWN id={val}", file=sys.stderr, flush=True)
                                else:
                                    if active:
                                        self.q.put(("up", x, y))
                                        print(f"[catalog] touch UP ({x},{y})", file=sys.stderr, flush=True)
                                    active = False
                            elif code == _ABS_MT_POSITION_X:
                                x = val
                            elif code == _ABS_MT_POSITION_Y:
                                y = val
                    elif typ == _EV_SYN and code == _SYN_REPORT and active:
                        self.q.put(("down" if pending_down else "motion", x, y))
                        pending_down = False
        except Exception as e:  # never take the app down over a touch reader fault
            print(f"[catalog] raw touch reader stopped: {e}", file=sys.stderr, flush=True)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass


class _GamepadReader:
    """Raw evdev reader for the gamepad (event7). EVIOCGRABs the node so ES - which also
    reads event7 - stops receiving input, making the catalog the SOLE pad consumer. Pushes
    ('btn', code) to a queue drained on the main thread, on each button PRESS and on left-stick
    (ABS_X/Y) edge crossings (the stick is analog here, NOT a dpad - we threshold it into
    directional 'btn's). grab()/ungrab() release the pad to a launched game + re-grab on return.
    grab_on_start is False when the catalog starts while a game already runs (don't steal it)."""

    def __init__(self, q, node=_GAMEPAD_NODE, grab_on_start=True):
        self.q = q
        self.node = node
        self._grab_on_start = grab_on_start
        self._stop = threading.Event()
        self._fd = -1
        self._grabbed = False
        self._axis_range = {}            # axis code -> (min, max) from EVIOCGABS
        self._axis_dir = {0: 0, 1: 0}    # latched direction per axis (edge-trigger)
        self._t = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._t.start()

    def stop(self):
        self._stop.set()

    # NOTE: EVIOCGRAB is DISABLED (2026-06-10). We used to grab event7 exclusively to keep ES off
    # the pad - but ES is HEADLESS now and ignores controller input (--headless skips parseEvent),
    # so no grab is needed. Crucially, an exclusive grab BLOCKED the ROCKNIX `input_sense` daemon
    # from seeing the FUNCTION (BTN_MODE) modifier on event7, which broke FUNCTION+volume (volume
    # keys fell back to brightness) in the menu. A non-grabbing raw read coexists with input_sense
    # (FUNCTION+volume works) + RetroArch (gets the pad in-game) + headless ES (ignores it). The
    # methods stay as no-ops so the launch/return call sites need no change.
    def grab(self):
        self._grabbed = False

    def ungrab(self):
        self._grabbed = False

    # REAL exclusive grab - DS-overlay ONLY (the no-op note above still governs the menu
    # path). While our overlay is up the pad must not reach the game underneath; the
    # input_sense FUNCTION+volume loss only lasts while the overlay is open. NB a grabbed
    # device delivers events (INJECTED ones included) only to the grabber - _inject_pad
    # drops the grab around each injection.
    def grab_real(self):
        if self._fd >= 0 and not self._grabbed:
            try:
                fcntl.ioctl(self._fd, 0x40044590, 1)
                self._grabbed = True
            except OSError:
                pass

    def ungrab_real(self):
        if self._fd >= 0 and self._grabbed:
            try:
                fcntl.ioctl(self._fd, 0x40044590, 0)
            except OSError:
                pass
            self._grabbed = False

    def _read_axis_ranges(self):
        # EVIOCGABS(axis) = _IOR('E', 0x40+axis, sizeof(input_absinfo)=24); min@4, max@8.
        for ax in (0, 1):                # ABS_X, ABS_Y (left stick)
            buf = bytearray(24)
            try:
                fcntl.ioctl(self._fd, 0x80184540 + ax, buf, True)
                lo, hi = struct.unpack("ii", bytes(buf[4:12]))
                if hi > lo:
                    self._axis_range[ax] = (lo, hi)
            except OSError:
                pass

    @staticmethod
    def _axis_btn(code, adir):
        if code == 0:                    # ABS_X -> left / right
            return BTN_DPAD_LEFT if adir < 0 else BTN_DPAD_RIGHT
        return BTN_DPAD_UP if adir < 0 else BTN_DPAD_DOWN

    def _handle_axis(self, code, val):
        rng = self._axis_range.get(code)
        if not rng:
            return
        lo, hi = rng
        center = (lo + hi) / 2.0
        prev = self._axis_dir.get(code, 0)
        # hysteresis (Schmitt trigger): ENTER a deflection at 30%, EXIT at 22%. A single
        # threshold let a stick resting near the boundary (worn/off-center) chatter in and
        # out on analog noise, spraying phantom nav steps (and cancelling live touch drags).
        dead = (hi - lo) * (0.22 if prev != 0 else 0.30)
        ndir = -1 if val < center - dead else (1 if val > center + dead else 0)
        if ndir != prev:
            self._axis_dir[code] = ndir
            if prev != 0:                # leaving a deflection = a RELEASE (quick-scroll end)
                self.q.put(("rel", self._axis_btn(code, prev)))
            if ndir != 0:
                self.q.put(("btn", self._axis_btn(code, ndir)))

    def _run(self):
        try:
            self._fd = os.open(self.node, os.O_RDONLY | os.O_NONBLOCK)
        except OSError as e:
            print(f"[catalog] gamepad open failed ({self.node}): {e}", file=sys.stderr, flush=True)
            return
        self._read_axis_ranges()
        if self._grab_on_start:
            self.grab()
        print(f"[catalog] gamepad reader live on {self.node} grabbed={self._grabbed} "
              f"axes={list(self._axis_range)}", file=sys.stderr, flush=True)
        try:
            while not self._stop.is_set():
                r, _, _ = select.select([self._fd], [], [], 0.2)
                if not r:
                    continue
                try:
                    data = os.read(self._fd, _EV_SZ * 64)
                except OSError:
                    continue
                for off in range(0, len(data) - _EV_SZ + 1, _EV_SZ):
                    _, _, typ, code, val = struct.unpack(_EV_FMT, data[off:off + _EV_SZ])
                    if typ == _EV_KEY and val == 1:           # button press
                        self.q.put(("btn", code))
                    elif (typ == _EV_KEY and val == 0
                          and code in (BTN_DPAD_UP, BTN_DPAD_DOWN,
                                       BTN_DPAD_LEFT, BTN_DPAD_RIGHT, BTN_MODE)):
                        # dpad releases end the quick-scroll; the MODE release tracks
                        # the FUNCTION-held state (the standalone quit chord)
                        self.q.put(("rel", code))
                    elif typ == _EV_ABS and code in (0, 1):   # left stick X / Y
                        self._handle_axis(code, val)
        except Exception as e:
            print(f"[catalog] gamepad reader stopped: {e}", file=sys.stderr, flush=True)
        finally:
            self.ungrab()
            try:
                os.close(self._fd)
            except OSError:
                pass


class _SwayWatcher:
    """Subscribes to Sway window events (`swaymsg -t subscribe -m -r '["window"]'`) and
    reports RetroArch map/close to the main thread via a queue. This is the Phase-3 fix for
    two problems (chapter lessons 22/24/25): (1) place the game on the TOP panel the instant
    its window MAPS - a deterministic explicit move, NOT a fragile runtime for_window rule that
    doesn't stick; (2) return to the catalog the instant the game window CLOSES - no ~3s
    /runningGame poll lag (which let ES's carousel flash before we re-raised). The poll stays as
    a belt-and-suspenders backstop. RA app_id = com.libretro.RetroArch (verified live)."""
    RA_APP_ID = "com.libretro.RetroArch"
    # STANDALONE emulators (no RetroArch GET_STATUS handshake -> "shown == started"). Two layouts:
    #   drastic = dual-screen SPAN (one ~1280x480 window across both panels)
    #   ppsspp  = single-screen TOP (fullscreen on DSI-2, like an RA game but no RA dance)
    #   azahar  = 3DS dual-WINDOW (separate-windows mode: top + bottom each its own window)
    SA_APP_IDS = ("drastic", "ppsspp", AZAHAR_APP_ID, "moonlight")

    def __init__(self, q):
        self.q = q
        self.dyn_app = ""   # live PortMaster-port window app_id (native ports carry their OWN id,
                            # not com.libretro.RetroArch). Set by the catalog once discovered so a
                            # native port's map/close is reported as fast as a RetroArch game's.
        self._stop = threading.Event()
        self._proc = None
        self._t = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._t.start()

    def stop(self):
        self._stop.set()
        if self._proc and self._proc.poll() is None:
            try:
                self._proc.terminate()
            except Exception:
                pass

    def _run(self):
        dec = json.JSONDecoder()
        # OUTER loop: if the subscribe stream ever ends (sway reload, dropped conn), RESTART it -
        # a dead watcher would silently kill fast game-on-top + instant quit-return (lesson: those
        # would fall back to the slow /runningGame poll = "doesn't exit until you hammer it").
        while not self._stop.is_set():
            try:
                self._proc = subprocess.Popen(
                    ["swaymsg", "-t", "subscribe", "-m", "-r", '["window"]'],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True)
            except Exception as e:
                print(f"[catalog] sway watcher failed to start: {e}", file=sys.stderr, flush=True)
                time.sleep(1.0)
                continue
            print("[catalog] sway window watcher live", file=sys.stderr, flush=True)
            buf = ""
            try:
                # raw monitor output is compact JSON, usually newline-framed but not guaranteed;
                # an incremental raw_decode over a buffer parses either framing robustly.
                while not self._stop.is_set():
                    line = self._proc.stdout.readline()
                    if not line:
                        break       # subscribe stream ended -> fall through and restart it
                    buf += line
                    while buf.strip():
                        buf = buf.lstrip()
                        try:
                            obj, idx = dec.raw_decode(buf)
                        except ValueError:
                            break
                        buf = buf[idx:]
                        self._on_event(obj)
            except Exception as e:
                print(f"[catalog] sway watcher read error: {e}", file=sys.stderr, flush=True)
            try:                                  # reap the old subprocess so we never pile up watchers
                self._proc.terminate()
                self._proc.wait(timeout=1)
            except Exception:
                pass
            if not self._stop.is_set():
                print("[catalog] sway watcher subprocess ended -> restarting", file=sys.stderr, flush=True)
                time.sleep(0.5)

    def _on_event(self, ev):
        cont = ev.get("container") or {}
        app = cont.get("app_id")
        if app == self.RA_APP_ID:
            tag = "ra"
        elif app in self.SA_APP_IDS:
            tag = "sa"
        elif app and app == self.dyn_app:
            tag = "sa"   # the live native-port window (discovered app_id) -> standalone reveal/close
        elif not app and (cont.get("name") or "").startswith("Dolphin"):
            tag = "sa"   # Dolphin (GC/Wii) nogui sets NO wayland app_id at all -> match by title
        else:
            return
        change = ev.get("change")
        if change in ("new", "close"):
            self.q.put((tag, change))


class Catalog:
    SYS_COLS = 3
    GAME_COLS = 3
    ART_CACHE_MAX = 4096   # entry-count backstop only (guards against None/failed-load growth)
    ART_CACHE_BYTES = 320 * 1024 * 1024   # the REAL cap: evict by texture FOOTPRINT, not count. A
                           # cache MISS holds a full ~640px cover (~1.2MB) where a warm thumb is
                           # ~0.18MB, so a flat entry cap could pin ~1.2GB of full covers on a cold
                           # browse before the thumb cache warms. 320MB stays safe on the 3GB SoC.
    ART_WORKERS = 3        # cover loads are SD-read bound; a few parallel workers overlap one
                           # cover's read with another's decode (they block on I/O, not CPU).
    TXT_CACHE_MAX = 512
    # === BRICK-STYLE REVEAL + honest now-playing (the feel) ==============================
    # An RA launch reveals in TWO phases so it feels fast AND polished AND the timer is honest:
    #  PHASE 1 (top): hold our launch art over a hidden+paused RA for the first beat, then REVEAL
    #    RA on the TOP screen REVEAL_AT_MAP_SEC after its window maps -- the user WATCHES it boot
    #    (RA 'loading <system>' -> BIOS/boot animation -> game), Brick-style, instead of staring at
    #    a frozen card. We do NOT wait for GET_STATUS to reveal the top, and we do NOT start the
    #    session timer here (the game isn't really running yet).
    #  PHASE 2 (bottom + timer): keep the BOTTOM on the LAUNCHING card THROUGH the boot, then flip
    #    it to now-playing AND start the session timer at the REAL first frame (GET_STATUS
    #    content_loaded). So "now playing 0:00" lands exactly when the game actually starts and both
    #    screens commit together (by design); the timer is honest and seeds per-game playtime history.
    #
    # REVEAL_AT_MAP_SEC is THE live-tune knob for the top boot-watch (eyeball it on-device):
    #   0.0  = reveal the instant the window maps -> watch the FULL boot, incl. RA's startup black.
    #   ~2.0 = hold our launch art over the first beat of black, then reveal onto RA's loader/boot.
    # The BOTTOM flip is NOT timed off this -- it follows the real first frame (content_loaded), so
    # raising/lowering REVEAL_AT_MAP_SEC only changes how much boot you watch on top. The launch-
    # FAILURE backstop is still _launching_until (window never maps -> wedge/end).
    REVEAL_AT_MAP_SEC = 2.0

    # ES system name -> (window app_id, layout) for STANDALONE emulators (no RetroArch handshake).
    # "span" = DraStic dual-screen window across both panels; "top" = single window fullscreen on
    # DSI-2 (PPSSPP); "dual" = azahar 3DS TWO windows (top->DSI-2, bottom->DSI-1, each fullscreen).
    # Keep the app_ids in sync with _SwayWatcher.SA_APP_IDS.
    SA_EMUS = {"nds": ("drastic", "span"), "psp": ("ppsspp", "top"),
               "3ds": (AZAHAR_APP_ID, "dual"),
               # Dolphin nogui (GC/Wii): ONE window, PPSSPP-style top-screen play -- but the window
               # carries NO wayland app_id (nogui never sets one), so "dolphin" is a PSEUDO-id:
               # _sa_selector() turns it into a title criteria and the watcher matches it by title.
               # Without this wiring the splash never drops: the occluded Vulkan surface throttles
               # the whole core to ~1fps (slow crackly audio) and the unfocused window eats no input.
               "gamecube": ("dolphin", "top"), "wii": ("dolphin", "top"),
               # Moonlight game streaming: own process, own wayland window whose app_id ("moonlight")
               # is set by the launcher via SDL_VIDEO_WAYLAND_WMCLASS. Single window, PPSSPP-style
               # top-screen play (fullscreen on DSI-2). shown == started, no RA handshake. The stream
               # is 640x480 = 1:1 on the panel. Keep "moonlight" in _SwayWatcher.SA_APP_IDS in sync.
               "moonlight": ("moonlight", "top"),
               # PortMaster ports run their OWN process (own window), with NO GET_STATUS handshake
               # to wait on -> treat like a standalone single-window game: shown == started,
               # fullscreen on DSI-2. CRUCIAL: a port's window app_id is NOT fixed -- libretro ports
               # are com.libretro.RetroArch, but NATIVE ports (Simpsons, GTA SA, Godot/Love2D/box64/
               # Westonpack/Machismo...) each carry their OWN app_id. So the app_id is the empty
               # SENTINEL here and is DISCOVERED live when the window maps (_discover_port_window);
               # _place_game_sa_top reveals whatever real window appeared. This is what makes EVERY
               # port -- any runtime, including future ones -- behave like Cave Story automatically.
               "ports": ("", "port")}

    # Window app_ids the catalog ITSELF spawns -- never the game. _discover_port_window() returns
    # "the first mapped toplevel that is NOT one of these" as the live port window.
    _CHROME_APP_IDS = frozenset({
        "lowerdeck-catalog", "lowerdeck-menu", "emulationstation", "es-de", "EmulationStation",
    })

    # sysname -> settings_model emulator token (drives the contextual Settings set via
    # categories_for). Only systems with a native-config settings set appear; everything else falls
    # through to the global set. DraStic (nds) is live; ppsspp / azahar are a later phase.
    _SETTINGS_EMU = {"nds": "drastic", "psp": "ppsspp", "3ds": "azahar"}

    def _resolve_standalone(self, sysname):
        """Set _standalone / _sa_app / _sa_layout from the system being launched. _standalone gates
        the 'shown == started' reveal + parity path; _sa_layout discriminates DS-only behaviour
        (span placement, DS overlay, FUNCTION chord, pad injection) from PSP-style top-screen play."""
        app, layout = self.SA_EMUS.get(sysname, ("", ""))
        self._sa_layout = layout
        if layout == "port":
            # A port is standalone (shown == started, no RA handshake) but its real window app_id is
            # unknown until it maps. Force standalone; leave _sa_app blank for live discovery.
            self._standalone = True
            self._sa_app = ""
        else:
            self._standalone = bool(app)
            self._sa_app = app

    def _sa_selector(self):
        """sway criteria for the live standalone game window. "dolphin" is a PSEUDO app_id --
        Dolphin's wayland window has NO app_id (nogui never sets one), so address it by title."""
        if self._sa_app == "dolphin":
            return '[title="^Dolphin"]'
        return f'[app_id="{self._sa_app}"]'

    def __init__(self):
        self.win = self.ren = None
        self.W, self.H = 640, 480
        self._running = False
        self.font_path = next((p for p in FONT_CANDIDATES if os.path.exists(p)), "")
        self._fonts = {}
        self._art = {}            # path -> (tex, w, h) | None    (LRU-ish, capped)
        self._art_order = []
        self._art_bytes = 0       # running sum of resident art-texture bytes (w*h*4) for the LRU
        self._txt = {}            # (text,size,color) -> (tex,w,h)  cached TTF rasterizations
        self._txt_order = []      # TTF raster + GPU upload is CPU-heavy; the grid re-blits the
                                  # SAME labels every frame, so cache them (was ~40ms/frame churn)
        # Background box-art loader: a 640x480 PNG decode (IMG_Load) is ~15-25ms, and several new
        # tiles reveal per frame while scrolling, so decoding on the render thread stutters the
        # grid. Decode OFF-thread; the main thread only does the fast GL upload (capped per frame).
        self._art_q = queue.Queue()        # keys queued for the worker to IMG_Load
        self._art_ready = queue.Queue()    # (key, surf|None) decoded, awaiting main-thread upload
        self._art_pending = set()          # keys already queued/loading (dedup; main thread only)
        self._thumb_gen_q = queue.Queue()  # full covers missing a fresh thumb -> background ffmpeg
        self._art_loaders = []

        self.systems = []
        self.view = "systems"     # "systems" | "games"
        self.cur_sys = None       # System when in games view
        self.games = []
        self.sel = 0              # cursor / highlight index in the CURRENT view (gamepad + render)
        self._armed = -1          # touch double-tap arm: a game touch-tapped once (2nd tap = launch)
        self._stacks_on = self._load_stack_pref()   # FRANCHISE STACKS: collapse series in the grid
        self._stack_open = None   # the Stack currently exploded (viewing its members), else None
        self._stack_parent = None # (collapsed display list, cursor idx) to restore on collapse
        self._alpha = None        # A-Z rail: (key, [(letter, first_index)]) for self.games
        self._scrubbing = False   # finger is on the A-Z rail
        self._scrub_letter = ""   # last letter the scrub landed on (haptic-tick gate)

        self._th = None           # theme.Theme -- created in run() once the renderer exists
        self._sel_key = None      # (view, index) the focus pop last fired for
        self._sel_t0 = 0.0        # focus-pop ease start (drives the 1.06x scale-in)

        self._sc = Scroll1D()
        self._press_xy = None
        self._browse_lock = None      # home-grid h/v axis lock for the swipe-left -> Settings gesture
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._cmd_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)   # reverse ch: splash -> catalog
        try:
            self._cmd_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._cmd_sock.bind(("127.0.0.1", CMD_PORT))
            self._cmd_sock.setblocking(False)
        except OSError as e:
            print(f"[catalog] cmd socket bind failed: {e}", file=sys.stderr, flush=True)
            self._cmd_sock = None
        self._haptic = None
        self._last_nav_h = 0.0
        self.shot = None          # --shot PATH : headless one-frame screenshot then exit
        self.shot_sys = None      # optional system to open before the shot
        self.route_b = True       # use Route B evdev touch (proven path); --touch sdl to override
        self._tq = queue.Queue()  # touch events from the Route B thread, drained on the main loop
        self._touch = None        # _BottomTouch reader thread
        self._gq = queue.Queue()  # gamepad button events from the reader thread
        self._gamepad = None      # _GamepadReader (grabs event7 so ES is excluded)
        self._game_running = False  # a game we launched is running -> pad released to it
        self._deck_reload_pending = False  # theme switched mid-game -> splash restart deferred to quit
        self._standalone = False    # standalone emulator running (no RA dance; shown == started)
        self._sa_app = ""           # standalone window app_id ("drastic" | "ppsspp")
        self._sa_layout = ""        # "span" (DS, both panels) | "top" (PSP, DSI-2 fullscreen) | ""
        self._ds_overlay = False    # OUR in-game surface raised over the DS bottom screen
        self._ds_paused = False     # DraStic SIGSTOPped while the overlay is up (true pause)
        self._ds_repause_at = 0.0   # deferred re-pause after a save/load resume burst
        self._ds_soft_burst = False # burst that must NOT hand focus to drastic (shader re-shade)
        self._ds_save_wait = None   # (pre_mtime, deadline): hold the re-pause until an injected save's _0.dss lands
        self._mode_tap_at = 0.0     # FUNCTION double-tap clock (the overlay toggle chord)
        self._fn_down = False       # FUNCTION held (reader emits MODE press + release)
        self._quit_chord_at = 0.0   # FUNCTION+START x2 quit window (RA muscle memory)
        self._prof = None           # cached chip identity (lazy-loaded from PROFILE_CACHE)
        self._dss_target = None     # shelf slot awaiting the hot _0.dss copy after a save
        self._dss_hot = None        # the running DS game's hot slot-0 .dss path
        self._ppst_target = None    # shelf slot awaiting the scratch .ppst copy after a save (PPSSPP)
        self._ppst_hot = None       # PPSSPP scratch .ppst (its live StateSlot file; PPSSPP reads/writes here)
        self._ppst_scratch_mtime = None  # last-seen scratch mtime -> tells a real PPSSPP save from our load-stage
        self._quit_arm_at = 0.0       # QUIT GAME two-tap arm window
        self._quit_closing_at = 0.0   # QUIT-3: chip reads CLOSING... while killgame lands
        self._quit_kill_at = 0.0      # RA clean-QUIT killgame fallback deadline (0 = disarmed)
        self._game_confirmed = False  # game seen running >=1 poll (debounces a false "ended")
        self._game_end_strikes = 0    # consecutive "no game" polls before accepting game-end
        self._rg_poll_at = 0.0    # next /runningGame poll (to re-grab the pad on game-end)
        self._launching_until = 0.0   # show the "LAUNCHING ..." overlay until this time
        self._launching_name = ""
        # ES-wedge auto-recovery: a launch-timeout with NO runemu execution = the headless ES
        # backend is wedged (accepts /launch but never spawns the emulator). We restart essway +
        # one auto-relaunch. fe-watchdog is the slower backstop; this makes recovery near-instant.
        self._launch_execmtime = 0.0      # exec.log mtime captured at launch (detects "no runemu ran")
        self._wedge_recover_at = 0.0      # monotonic deadline to auto-relaunch after the ES restart
        self._wedge_recover_game = None   # the game to auto-relaunch
        self._wedge_recovered_rom = None  # rom already auto-recovered once (loop guard; cleared on a win)
        # IN-PLACE wedge heal (kills the visible "fake launch -> back to menu -> relaunch" bounce):
        # an ES wedge is detected EARLY (exec.log frozen ~4s after POST = runemu never spawned) and
        # healed WITHOUT returning to the menu -- restart essway, hold OUR launch art on both panels,
        # re-POST the same game on the fresh ES. The user sees one continuous "Launching ...".
        self._wedge_check_at = 0.0        # monotonic: early "did runemu run?" probe (set at launch)
        self._heal_repost_at = 0.0        # monotonic: re-POST the launch after essway is back
        self._heal_game = None            # the Game to re-POST after the in-place essway restart
        self._heal_tries = 0              # in-place heals this launch (capped -> fall back to menu)
        # POST-EXIT LAUNCH GATE (prevents the "won't open until you try twice" wedge at the SOURCE):
        # launching while the PREVIOUS game's runemu launch-chain is still tearing down wedges the
        # headless ES backend (accepts POST /launch, never spawns runemu). So a launch in that window
        # is QUEUED and fired the instant teardown finishes. Self-timing -- no arbitrary delay.
        self._game_ended_at = 0.0         # monotonic time of the last game-end (gate reference)
        self._queued_launch = None        # a Game held until the prev teardown / ES refresh completes
        self._es_refresh_at = 0.0         # monotonic when the post-game ES backend refresh (background
                                          # essway restart) was kicked off; 0 = none in flight
        self._es_ipc_check_at = 0.0       # throttle for the (blocking) ES IPC-ready probe while gating
        self._wq = queue.Queue()  # sway window events (RA map/close) from the watcher thread
        self._watcher = None      # _SwayWatcher (instant game-on-top + instant quit-return)
        # --- voice search (offline vosk; see voicesearch.py / _voice_* methods) ---
        self._voice = None            # VoiceSearch instance (lazy; model loads in a bg thread)
        self._voice_state = ""        # "" | listening | searching | ok | none | loading
        self._voice_label = ""        # status / result line for the overlay
        self._voice_until = 0.0       # monotonic deadline to auto-clear a transient banner
        self._voice_q = queue.Queue()
        self._voice_gen = 0           # cancel fence: bump to orphan an in-flight worker # voice worker thread -> main thread (status + result)
        self._voice_allcands = None   # cached all-games candidate list (built once; library is static per session)
        self._mic_pressed = False     # mic-button touch arm (press in -> release in = tap)
        self._navbtn_pressed = None    # header nav-button arm: "settings" | "activity" | None
        self._prompt = None            # generic touch-keyboard prompt (wifi password); dict or None
        self._power_menu = None        # power sheet (pwrkeyd long-press -> cmd=power-menu); dict or None
        self._now_playing = None  # Game obj shown on the BOTTOM now-playing view while in-game
        self._play_started = 0.0  # monotonic at the REAL game-start (now-playing flip) -> session timer
        self._play_started_epoch = 0.0  # wall-clock at the same moment -> per-game playtime history
        self._paused_total = 0.0  # session timer: accrued seconds the game was PAUSED (excluded)
        self._pause_began = 0.0   # session timer: monotonic when the current pause span started
        self._ra_placed = False   # RA explicitly moved to DSI-2 (fullscreen+focus) this game
        self._ra_placed_at = 0.0  # monotonic when RA's WINDOW mapped (~0.9s; NOT when content loads)
        self._span_reveal_at = 0.0  # monotonic deadline for the deferred span cover-drop (0 = none)
        self._ra_started = False  # PHASE 1 done: RA revealed on the TOP (shown+unpaused, booting)
        self._ra_started_at = 0.0 # monotonic when the TOP reveal fired (phase-2 content_loaded ref + cap)
        self._ra_status_at = 0.0  # next RA GET_STATUS poll (throttle the UDP round-trip)
        self._game_focus_at = 0.0 # next [RA] focus re-assert while a revealed game runs (keep unpaused)
        self._bottom_playing = False  # bottom flipped to now-playing (phase 2: at the REAL first frame)
        self._ra = RAClient(timeout=0.10) if RAClient is not None else None  # short timeout: tiny stall
        # in-game SAVESTATE SHELF (the bottom now-playing view is an interactive control surface):
        # slot -1 = RA's autosave (.state.auto) shown as CONTINUE; RA slots 0..2 shown as SLOT 1..3.
        self._save_dir = None         # savestate dir of the RUNNING game (RA GET_CONFIG_PARAM)
        self._shelf = []              # [{slot,label,path,png,mtime,pending_until}, ...]
        self._shelf_refresh_at = 0.0  # next slot-file stat refresh while in-game
        self._shelf_armed = None      # (slot, expires): filled slot tapped once -> 2nd tap = LOAD
        self._shelf_flash = {}        # slot -> (text, until): transient card flash (SAVED/LOADED)
        self._ra_slot = 0             # OUR mirror of RA's state_slot (no absolute set - lesson 42)
        self._shelf_sc = Scroll1D()   # HORIZONTAL kinetic shelf (fling + rubber-band + spring)
        # in-game PAGES: 0 = NOW PLAYING, 1 = ACHIEVEMENTS. Horizontal swipe between them with
        # live drag + rubber-band past the ends + ease-out settle (the mobile feel).
        self._ig_page = 0
        self._page_pos = 0.0          # rendered page position; drag writes through, tick eases
        self._gest = None             # in-game touch gesture: zone + axis lock for this finger
        self._pg_tex_a = None         # offscreen page textures for the swipe composite
        self._pg_tex_b = None
        self._igsv = None             # in-game SettingsView (lazy; separate from the menu's)
        self._igs_mode = "root"       # in-game SETTINGS page body: root | shader | sv
        self._igs_root_sc = Scroll1D()  # root card grid scroll (14 cards > one screen now)
        self._qa_flash = {}           # quick-action button tap flash: action -> until
        self._shelf_menu = None       # slot with the long-press OVERWRITE/DELETE menu open
        self._menu_mode = "drag"      # "drag" = long-press finger still down (slide+release);
                                      # "tap" once it lifts without choosing (menu stays for taps)
        self._menu_hot = None         # option under the finger: "overwrite" | "delete" | None
        self._menu_del_t0 = 0.0       # when the finger ENTERED DELETE (hold-to-confirm fill timer)
        self._menu_del_armed = False  # fill complete -> armed; the RELEASE performs the delete
        self._menu_hint = None        # (text, until): transient menu hint ("HOLD to delete")
        # gamer-profile chip (status strip): avatar PNG fetched once per login into BADGES_DIR
        self._avatar_path = None
        self._avatar_fetching = False
        self._inject = None           # DEV: timed touch-event schedule from /tmp/cattap scripts
        # QUICK SCROLL (hold-to-repeat dpad/stick + letter overlay; software autorepeat)
        self._held = {}               # dpad code -> press time (reader sends rel on release)
        self._nav_next = 0.0          # when the next auto-repeat move fires
        self._nav_reps = 0            # repeats this hold (drives the accel ramp + overlay gate)
        self._quick_nav = False       # True while a repeat move runs (_select takes the quick path)
        self._qs_letter = ""          # big overlay letter (first letter of the selection)
        self._qs_until = 0.0          # overlay target-visible deadline (eased via _qs_a)
        self._qs_a = 0.0              # overlay alpha, eased toward visible/hidden
        self._qs_emit_at = 0.0        # next throttled top-splash emit during a rip
        # GUIDES page (page 2): per-game walkthrough store + the TXT reader state
        self._guides = GuideStore() if GuideStore else None
        self._guide_stem = None       # rom stem of the running game (cache dir key)
        self._guide_open = None       # {"label","path","mode","loading"} while reader is up
        self._guide_sc = Scroll1D()   # vertical kinetic reader scroll
        self._guide_blocks = {}       # block-index -> pre-rendered text texture (small LRU)
        # v6.3 beautified layout (replaces the flat _guide_lines model)
        self._guide_lay = []          # positioned lines: (y, h, kind, text, x)
        self._guide_ys = []           # parallel y list (bisect into the pixel blocks)
        self._guide_total = 0         # full laid-out pixel height
        self._guide_toc = []          # [(label, y)] from h1 headings -> INDEX overlay
        self._guide_toc_open = False
        self._toc_sc = Scroll1D()     # INDEX overlay kinetic scroll
        self._guide_entry = None      # the open card entry (view-mode reload)
        self._guide_find = None       # in-guide search: {"q","hits","cur","kbd"}
        self._guide_low = []          # lowercased layout text (incremental search)
        self._mono_fonts = {}         # size -> mono TTF (ASCII-art alignment needs mono)
        self._ig_last_touch = 0.0     # last in-game touch (idle-dim timer)
        self._dim_a = 0.0             # idle-dim overlay alpha (eases toward 0 / 225)
        self._screen_off = False      # bottom backlight forced off (Settings > Display); touch wakes
        self._screen_off_swallow = False  # the wake tap's gesture is in flight -> discard until up
        self._top_off = False         # TOP backlight off (DS/3DS chip toggle / idle stage 2)
        self._menu_last_input = time.monotonic()  # menu-scope input stamp (idle saver)
        self._idle_stage = 0          # menu idle saver: 0 active / 1 dimmed / 2 screens off
        self._last_draw = 0.0         # render-on-demand: monotonic ts of the last real repaint
        self._prev_active = True      # render-on-demand: was the prior frame animating/interactive?
        self._RENDER_IDLE_HZ = 2.0    # render-on-demand: forced-repaint floor while static (clock/battery/timer stay live)
        self._games_cache = {}        # (sys, facet, stacks) -> (flat_list, built_list); stacking is ~0.5ms/game -- cache it
        self._prewarm_started = False # background game-list pre-warm kicked off once after first paint
        self._idle_next = 0.0         # next idle-saver check
        self._idle_susp_ts = -999.0   # monotonic of the last stage-3 fire (in-flight throttle)
        self._wake_next = 0.0         # next remote-activity (SSH/sentinel) poll
        try:
            self._wake_mtime = os.path.getmtime("/tmp/rgos-wake")
        except OSError:
            self._wake_mtime = None   # /tmp/rgos-wake bump = remote wake (MCP/scp/ssh touch it)
        self._ssh_n = None            # baseline inbound-:22 count; an INCREASE = a new remote session
        self._idle_saved_pct = None   # brightness % to restore on wake from stage 1/2
        self._game_info = {}          # ES /runningGame JSON for the running game (gametime etc.)
        self._fps_val = None          # 1Hz presented-FPS from /tmp/dshook_fps (drastouch export)
        self._shader_cur = None       # active DraStic shader (mirrors /tmp/dshook_shader)
        self._ra_shader_cur = None    # running RA game's shaderset (lazy, per-launch cache)
        self._ra_overlay_cur = None   # running RA game's overlayset (lazy, per-launch cache)
        self._ra_filter_cur = None    # ...and its videofilter (SIGNAL chips, same pattern)
        self._fx_cat = None           # FX browser: active category key (None = follow current)
        self._fx_menu_sys = None      # menu-side FX browser scope (a system name); None = in-game
        self._fx_game_scope = False   # in-game FX writes: False = this system, True = THIS GAME
        self._disp_next = 0.0         # next 1Hz DISPLAY-state poll
        # RetroAchievements (see RA_PROXY_* constants)
        self._ra_state = None         # RAStatePoller against ra_proxy /_ui/state (app-lifetime)
        self._ra_hardcore = False     # THIS session is an RA hardcore (direct, unproxied) one
        self._ra_proxy = None         # spawned ra_proxy subprocess (self-terminates with RA)
        self._ach = None              # AchievementsView (page 1), lazy-built at first launch
        self._settings = None         # SettingsView, lazy-built on first SELECT-button open
        self._settings_return_view = "systems"  # where SELECT was pressed (activity state below)
        self._palpark = None          # PalParkView (PAL PARK deck), lazy-built on first open
        self._palpark_return_view = "systems"
        # Activity view (Last Played / playtime / cheevos), opened by swipe-LEFT (inverse of Settings)
        self._activity_scope = None             # None = GLOBAL (all consoles); a system name = per-console
        self._activity_return_view = "systems"  # where the swipe was made -> where _close_activity returns
        self._act = None                        # cached Activity data model (built off-thread; None=loading)
        self._act_loading = False               # a background _load_activity is in flight (dedup guard)
        self._act_gl_memo = {}                  # sys name -> (gamelist mtime, {rom: row template})
        self._act_list_sc = Scroll1D()          # vertical kinetic scroll for the recent-games list -> where _back returns
        self._act_month_offset = 0              # TOP-screen heatmap: months back from current (0=this month; shoulder-paged)
        # HOME LANES view ("home"): cross-system discovery rows (Netflix idiom). Lanes are
        # built OFF-THREAD on entry (_load_home_bg, the _load_activity pattern) and cached
        # only for the visit (_close_home drops them -> fresh picks next entry). Each lane
        # dict: {"title", "items": [(sys_name, Game)], "sc": Scroll1D horizontal}.
        self._home_lanes = None                 # None = never built this visit ("Loading...")
        self._home_loading = False              # bg build in flight (dedup guard)
        self._home_cache = {}                   # (scope, day, reshuffle_n) -> built lanes (today only)
        self._genome_memo = None                # (genome mtime, gidx) -- genome parse is 40k+ rows
        self._home_scope = None                 # None = GLOBAL (all consoles); a system name = per-console (mirrors _activity_scope)
        self._facet = None                       # genre/mood drill-down active in the games grid: (kind, value)
        self._facet_label = ""                   # lane title of the active facet (the clear-pill text)
        self._facet_xmap = None                  # GLOBAL facet grid: {rom: System}; None = scoped/none
        self._reshuffle_n = 0                   # bumped per manual reshuffle; folds into the sampling seed for a fresh hand
        self._home_vsc = Scroll1D()             # vertical kinetic scroll of the lane stack
        self._home_sel = (0, 0)                 # (lane, card) dpad cursor
        self._home_armed = None                 # (lane, card) touch-tapped once -> 2nd tap launches
        self._home_lock = None                  # touch axis lock this gesture: None | "h" | "v"
        self._home_lane_hit = -1                # lane index under the finger at press (h-lock target)
        self._norm_maps = {}                    # sys name -> {norm_title: Game} (AKNF + genome match)
        self._lane_index = None                 # mtime-keyed metadata index (co-op/critics lanes)
        self._toasts = []             # unlock toasts [{title,pts,badge,at,until}]
        self._known_unlocks = None    # baseline unlock ids at reveal; new ids -> toast
        self._cheevo_at = 0.0
        self._psp_fill = "off"        # cached per-ROM PSP screen-fill mode of the running game
        # volume / brightness OSD (console-style feedback on the hardware keys)
        self._osd = None              # {"kind","value","until"} while showing
        self._osd_a = 0.0             # eased pill alpha
        self._osd_next = 0.0          # poll throttle (~3Hz)
        self._osd_cfg_mtime = 0.0     # system.cfg mtime gate (volume lives there)
        self._osd_vol = None          # last seen audio.volume
        self._osd_bri = None          # last seen backlight %
        self._osd_bri_max = 0
        self._osd_err = False         # one-shot log latch when the OSD draw self-disables
        self._osd_fill = None         # eased bar fill: repeat steps arrive ~3-4Hz, the bar glides
        self._osd_mail = None         # 1-slot mailbox for the in-game toast worker (latest wins)
        self._osd_evt = threading.Event()
        self._osd_thread = None       # lazy busctl/compose worker (never blocks the render thread)
        self._osd_pills = {}          # (kind, value) -> composed pill bytes; cleared on retheme
        self._osd_toast_err = False   # one-shot log latch for the worker
        self._batt_next = 0.0         # next low-battery check (every 20s, menu AND in-game)
        self._batt_warned = False     # warning fired this discharge leg (re-arms on charge)
        self._batt_log_n = 0          # appends since the last battlog rotation check
        if settings_model is not None:
            # settings-page volume/brightness pops the SAME pill the hardware keys get
            # (SETPILL-1) -- one feedback per event, no matter which surface changed it
            settings_model.on_device_applied = self._on_device_setting
        # status strip (clock / battery / CPU temp), refreshed every 10s
        self._batt = (None, False)
        self._temp_c = None
        self._stat_at = 0.0
        # crossfade engine: every SCENE change (view swap, launch, boot, return) fades instead of
        # hard-cutting, for the "one smooth console-OS" feel. _scene_tex = the frame we render each
        # tick; _from_tex = the frozen frame we fade OUT of, blitted over the new scene at falling alpha.
        self._scene_tex = None
        self._from_tex = None
        self._fade_until = 0.0
        self._fade_dur = 0.0
        # BOOT REVEAL HOLD (2026-07-11): on a REAL boot, keep painting the bootanim
        # handoff frame after placement until the prewarm lands (activity + lanes hand),
        # then crossfade into a READY home. The seamless-boot rule: never land on a
        # cold grid / 'Loading...'. Boot detection = our OWN tmpfs marker, created at
        # PLACEMENT (not here): boot-time catalog instances routinely die pre-placement
        # in the EGL wedge (two SEGVs before the survivor, seen live 2026-07-11), and an
        # __init__-time marker let a doomed instance burn the flag so the survivor
        # skipped the hold. A placed instance is a live one. Relaunches (marker present
        # from this boot's survivor) skip the hold. 12s-from-placement deadline in
        # _render_frame: never wedge. (/tmp/bootanim.stop can NOT be the signal --
        # sway's ExecStartPre touches it ~15s before catalog even starts.)
        self._boot_hold = not os.path.exists("/tmp/catalog.booted")
        self._boot_hold_tex = None            # lazy handoff.bmp texture, freed on release
        # the render target _draw_scene is currently drawing into (None = the screen). Lets
        # _draw_playing's mid-swipe composite restore the RIGHT target instead of assuming
        # _scene_tex - on the no-fade fast path we render STRAIGHT to the screen (None).
        self._active_target = None

    # ---------- lifecycle ----------
    def start(self):
        os.environ.setdefault("SDL_VIDEODRIVER", "wayland")
        os.environ["SDL_VIDEO_WAYLAND_WMCLASS"] = APP_ID
        os.environ["SDL_APP_ID"] = APP_ID
        sdl.SetHint(b"SDL_TOUCH_MOUSE_EVENTS", b"0")   # no synthetic mouse from touch (clean fingers)
        sdl.SetHint(sdl.HINT_APP_NAME, APP_ID.encode())
        sdl.SetHint(sdl.HINT_VIDEO_WAYLAND_WMCLASS, APP_ID.encode())
        if sdl.Init(sdl.INIT_VIDEO | sdl.INIT_EVENTS) != 0:
            print(f"SDL_Init failed: {sdl.error()}", file=sys.stderr)
            return 2
        sdl.IMG_Init(sdl.IMG_INIT_PNG | sdl.IMG_INIT_JPG)
        sdl.TTF_Init()
        # start the off-thread box-art decoders + the thumbnail generator. Cover loads are SD-read
        # bound (~80ms for a 480KB cover), so run ART_WORKERS in parallel to overlap reads with
        # decodes; the generator turns full covers into 256px JPGs once so later loads read ~27KB.
        # IMG_Load never touches the renderer, so this is safe pre-window.
        self._art_loaders = [threading.Thread(target=self._art_worker, daemon=True, name=f"art-{i}")
                             for i in range(self.ART_WORKERS)]
        for _t in self._art_loaders:
            _t.start()
        threading.Thread(target=self._thumb_gen_worker, daemon=True, name="thumb-gen").start()
        self.win = sdl.CreateWindow(
            APP_ID.encode(), sdl.WINDOWPOS_UNDEFINED, sdl.WINDOWPOS_UNDEFINED,
            0, 0, sdl.WINDOW_FULLSCREEN_DESKTOP | sdl.WINDOW_BORDERLESS)
        if not self.win:
            print(f"CreateWindow failed: {sdl.error()}", file=sys.stderr)
            return 2
        self.ren = sdl.CreateRenderer(self.win, -1,
                                      sdl.RENDERER_ACCELERATED | sdl.RENDERER_PRESENTVSYNC)
        sdl.SetRenderDrawBlendMode(self.ren, sdl.BLENDMODE_BLEND)
        w, h = ctypes.c_int(0), ctypes.c_int(0)
        sdl.GetWindowSize(self.win, ctypes.byref(w), ctypes.byref(h))
        self.W, self.H = (w.value or 640), (h.value or 480)
        # design system (theme.py): baked-PNG primitives -- rounded cards, gradients,
        # shadows, focus rings. Loads textures lazily, caches forever; draw-only after.
        self._th = theme.Theme(self.ren)

        # crossfade target textures (full-screen, alpha-blendable for the fade-out overlay)
        # + the two in-game PAGE textures (now-playing / achievements swipe composite)
        for _n in ("_scene_tex", "_from_tex", "_pg_tex_a", "_pg_tex_b"):
            tex = sdl.CreateTexture(self.ren, sdl.PIXELFORMAT_ARGB8888,
                                    sdl.TEXTUREACCESS_TARGET, self.W, self.H)
            if tex:
                sdl.SetTextureBlendMode(tex, sdl.BLENDMODE_BLEND)
            setattr(self, _n, tex)
        # haptic detent: one tick per shelf card crossed while dragging/flinging
        self._shelf_sc.set_detent(SHELF_CARD_W + SHELF_GAP, self._shelf_detent)

        if HapticMotor is not None:
            try:
                self._haptic = HapticMotor()
            except Exception as e:
                print(f"haptics off: {e}", file=sys.stderr)

        self.systems = load_systems()

        if self.shot:
            if self.shot_sys == "settings":
                self._go_settings()
            elif self.shot_sys and self.shot_sys.startswith("settings."):
                self._go_settings()
                if self._settings:
                    self._settings.select_category(self.shot_sys.split(".", 1)[1])
            elif self.shot_sys:
                for s in self.systems:
                    if s.name == self.shot_sys:
                        self._open_system(s)
                        break
            self._save_shot(self.shot)
            self._teardown()
            return 0

        # keep the runemu viewport-inject table in lockstep with the deployed registry
        self._fx_write_viewports()

        if self.route_b and os.path.exists(_BOTTOM_NODE):
            self._touch = _BottomTouch(self._tq)
            self._touch.start()
        game_now = self._running_game_active() is True
        if os.path.exists(_GAMEPAD_NODE):
            self._gamepad = _GamepadReader(self._gq, grab_on_start=not game_now)
            self._gamepad.start()
            if game_now:   # started while a game runs -> don't fight it for the pad
                self._game_running = True
                self._game_confirmed = True
                self._rg_poll_at = time.monotonic() + 1.0
                # ADOPTION (catalog restarted mid-game): resolve WHICH game from ES so the
                # now-playing page has art/title and the shelf + cheevos work; the normal
                # reveal flow then re-reveals the running game (proven live 2026-06-10).
                self._adopt_running_game()
                # adopted session keeps whatever mode it launched with -> recompute the flag
                self._ra_hardcore = self._ra_hardcore_setting(
                    self.cur_sys.name if self.cur_sys else "")
                self._ensure_cheevos()
        # assert the in-game sway-touch state: heal a stale disable left by a crashed previous
        # instance, or keep touch off in Sway if a game is already up (no focus steal mid-game).
        self._set_sway_touch(not game_now)

        # Sway window watcher: instant game-on-top (on RA map) + instant quit-return (on RA close).
        self._watcher = _SwayWatcher(self._wq)
        self._watcher.start()

        # show the first system on the top splash immediately (gives the cursor a home)
        if self.systems:
            self.sel = 0
            self._emit_system(self.systems[0])

        # Pin panels on startup: the catalog SDL window is FULLSCREEN_DESKTOP so it always MAPS
        # on DSI-2 (top), and NO sway config rule moves it (the config's DSI-1 rule still names the
        # dead 'emulationstation' app_id) -> without this it fullscreens on TOP with a blank bottom
        # on any plain start/respawn (service start, watchdog respawn, bare `systemctl restart`).
        # Skip when a game is already up (adoption owns both screens; the reveal flow re-reveals it).
        if not game_now:
            self._self_place_panels()

        self._running = True
        return self._loop()

    # ---------- fonts / text ----------
    def _font(self, size):
        if not self.font_path or size <= 0:
            return None
        f = self._fonts.get(size)
        if f is None:
            f = sdl.TTF_OpenFont(self.font_path.encode(), size)
            self._fonts[size] = f
        return f

    def _text(self, text, size, color, max_w=0):
        font = self._font(size)
        if not font or not text:
            return None
        surf = sdl.TTF_RenderUTF8_Blended(font, text.encode("utf-8"),
                                          sdl.Color(color[0], color[1], color[2], 255))
        if not surf:
            return None
        try:
            tex = sdl.CreateTextureFromSurface(self.ren, surf)
            return (tex, surf.contents.w, surf.contents.h) if tex else None
        finally:
            sdl.FreeSurface(surf)

    def _text_cached(self, text, size, color):
        """Cached text texture keyed by (text,size,color). The cache OWNS the texture (freed only
        on LRU eviction) - callers must NOT DestroyTexture it. TTF rasterization + GPU upload is
        CPU-heavy on the RK3566 and the grid re-blits the same labels every frame; caching took
        per-frame text cost from ~40ms (~19 FPS) to a few ms."""
        if not text:
            return None
        key = (text, size, color)
        hit = self._txt.get(key)
        if hit is not None:
            return hit
        t = self._text(text, size, color)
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

    def _blit_text_c(self, text, cx, cy, size, color, max_w=0):
        t = self._text_cached(text, size, color)
        if not t:
            return
        tex, tw, th = t
        if max_w and tw > max_w:
            src = sdl.Rect(0, 0, max_w, th)
            dst = sdl.Rect(int(cx - max_w / 2), int(cy - th / 2), max_w, th)
            sdl.RenderCopy(self.ren, tex, ctypes.byref(src), ctypes.byref(dst))
        else:
            dst = sdl.Rect(int(cx - tw / 2), int(cy - th / 2), tw, th)
            sdl.RenderCopy(self.ren, tex, None, ctypes.byref(dst))

    def _blit_text_r(self, text, x_right, y, size, color):
        """RIGHT-aligned text (y = vertical center). Returns the rendered width."""
        t = self._text_cached(text, size, color)
        if not t:
            return 0
        tex, tw, th = t
        dst = sdl.Rect(int(x_right - tw), int(y - th / 2), tw, th)
        sdl.RenderCopy(self.ren, tex, None, ctypes.byref(dst))
        return tw

    def _blit_text_l(self, text, x, y, size, color, max_w=0):
        """LEFT-aligned text (y = vertical center), clipped to max_w."""
        t = self._text_cached(text, size, color)
        if not t:
            return
        tex, tw, th = t
        w = min(tw, max_w) if max_w else tw
        if w < tw:
            src = sdl.Rect(0, 0, w, th)
            dst = sdl.Rect(int(x), int(y - th / 2), w, th)
            sdl.RenderCopy(self.ren, tex, ctypes.byref(src), ctypes.byref(dst))
        else:
            dst = sdl.Rect(int(x), int(y - th / 2), tw, th)
            sdl.RenderCopy(self.ren, tex, None, ctypes.byref(dst))

    # ---------- art ----------
    def _art_worker(self):
        """Background thread: decode requested images to SDL surfaces (CPU-only - IMG_Load never
        touches the renderer). The main thread turns these into textures in _art_pump."""
        while True:
            key, path = self._art_q.get()
            surf = None
            try:
                if path and os.path.isfile(path):
                    src, tp = path, thumb_path(path)
                    try:
                        if tp and os.path.getmtime(tp) >= os.path.getmtime(path):
                            src = tp                            # fresh 256px thumb -> ~27KB read
                        else:
                            self._thumb_gen_q.put((path, tp))   # stale -> regen for next time
                    except OSError:
                        self._thumb_gen_q.put((path, tp))       # no thumb yet -> regen
                    surf = sdl.IMG_Load(src.encode("utf-8"))
            except Exception:
                surf = None
            self._art_ready.put((key, surf))

    def _thumb_gen_worker(self):
        """Background: turn full box-art covers into small cached JPGs, ONE ffmpeg at a time so a
        scroll over many uncached covers can't fork a process storm. Writes atomically (tmp +
        rename) so the art workers never read a half-written thumb. No-op if ffmpeg is missing."""
        if not FFMPEG_BIN:
            return
        while True:
            src, dst = self._thumb_gen_q.get()
            try:
                if not src or not dst or not os.path.isfile(src):
                    continue
                if os.path.isfile(dst) and os.path.getmtime(dst) >= os.path.getmtime(src):
                    continue                                    # already generated (batch or prior)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                tmp = dst + ".tmp.jpg"   # .jpg ext so ffmpeg picks the JPEG muxer; rename is atomic
                subprocess.run([FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-y",
                                "-i", src, "-vf", f"scale={THUMB_PX}:-1", "-q:v", "4", tmp],
                               timeout=25, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               preexec_fn=lambda: os.nice(15))   # CPU-bound -> yield to render + x264
                if os.path.isfile(tmp):
                    os.replace(tmp, dst)
            except Exception:
                try:
                    os.remove(dst + ".tmp.jpg")
                except OSError:
                    pass

    def _art_cache_put(self, key, entry):
        """Insert (tex,w,h)|None for key and evict by MEMORY footprint, not entry count. Main
        thread only. A cache MISS holds a full ~640px cover (~1.2MB) where a warm thumb is ~0.18MB,
        so a flat entry cap could pin ~1.2GB of full covers on a cold browse - cap by bytes."""
        self._art[key] = entry
        self._art_order.append(key)
        if entry:
            self._art_bytes += entry[1] * entry[2] * 4
        while len(self._art_order) > 1 and (self._art_bytes > self.ART_CACHE_BYTES
                                            or len(self._art_order) > self.ART_CACHE_MAX):
            old = self._art_order.pop(0)
            e = self._art.pop(old, None)
            self._art_pending.discard(old)
            if e:
                self._art_bytes -= e[1] * e[2] * 4
                sdl.DestroyTexture(e[0])

    def _art_pump(self, budget=3):
        """Upload up to `budget` background-decoded surfaces to textures this frame. The GL upload
        MUST run on the render thread; it's ~10x cheaper than the decode the worker already did."""
        for _ in range(budget):
            try:
                key, surf = self._art_ready.get_nowait()
            except queue.Empty:
                break
            entry = None
            if surf:
                try:
                    tex = sdl.CreateTextureFromSurface(self.ren, surf)
                    if tex:
                        theme.set_linear(tex)   # smooth box-art scaling (was hard nearest)
                        entry = (tex, surf.contents.w, surf.contents.h)
                finally:
                    sdl.FreeSurface(surf)
            self._art_pending.discard(key)
            self._art_cache_put(key, entry)

    def _art_tex(self, path, stamp=None, lazy=False):
        """stamp: optional cache-buster (e.g. file mtime) for images that get REWRITTEN at the
        same path - savestate thumbnails. Old stamped entries age out via the LRU cap.
        lazy=True (grid box art): never decode on the render thread - enqueue for the background
        loader and return None (the tile shows its placeholder fill) until the upload lands."""
        if not path:
            return None
        key = path if stamp is None else f"{path}\x00{stamp}"
        hit = self._art.get(key)
        if hit is not None or key in self._art:
            # true LRU: renew on HIT. Eviction pops _art_order[0], and without the renewal
            # the order was insertion-only (FIFO) -- a tile the user is looking at RIGHT NOW
            # could be evicted by stale scroll-away decodes landing behind it, popping
            # visible art back to placeholder mid-scroll.
            if self._art_order and self._art_order[-1] != key:
                try:
                    self._art_order.remove(key)
                except ValueError:
                    pass
                self._art_order.append(key)
            return hit
        if lazy:
            if key not in self._art_pending:
                self._art_pending.add(key)
                self._art_q.put((key, path))
            return None
        entry = None
        if os.path.isfile(path):
            surf = sdl.IMG_Load(path.encode("utf-8"))
            if surf:
                try:
                    tex = sdl.CreateTextureFromSurface(self.ren, surf)
                    if tex:
                        theme.set_linear(tex)   # smooth scaling for covers/logos/thumbs
                        entry = (tex, surf.contents.w, surf.contents.h)
                finally:
                    sdl.FreeSurface(surf)
        self._art_cache_put(key, entry)
        return entry

    # ---------- geometry ----------
    def _header_h(self):
        return max(34, int(self.H * 0.12))

    def _grid(self):
        """Return (cols, tile_w, tile_h, gap, pad, top) for the current view."""
        cols = self.SYS_COLS if self.view == "systems" else self.GAME_COLS
        pad = 10
        gap = 8
        top = self._header_h()
        tile_w = (self.W - 2 * pad - (cols - 1) * gap) // cols
        tile_h = int(tile_w * (0.78 if self.view == "systems" else 0.92))
        return cols, tile_w, tile_h, gap, pad, top

    BANNER_H = 52             # FOR YOU banner heading the systems grid (the big lanes affordance)

    def _banner_gap(self):
        """Content height the FOR YOU banner adds above the systems-grid rows (0 elsewhere)."""
        return (self.BANNER_H + 8) if self.view == "systems" else 0

    def _banner_rect(self):
        """The banner's live rect (scrolls with the grid -- it IS the first content row)."""
        cols, tw, th, gap, pad, top = self._grid()
        return pad, top + pad - int(self._sc.offset), self.W - 2 * pad, self.BANNER_H

    def _cell_rect(self, i):
        cols, tw, th, gap, pad, top = self._grid()
        row, col = divmod(i, cols)
        x = pad + col * (tw + gap)
        y = top + pad + self._banner_gap() + row * (th + gap) - int(self._sc.offset)
        return x, y, tw, th

    def _content_h(self, n):
        cols, tw, th, gap, pad, top = self._grid()
        rows = (n + cols - 1) // cols
        return rows * (th + gap) + 2 * pad + self._banner_gap()

    def _max_scroll(self, n):
        avail = self.H - self._header_h()
        return max(0.0, self._content_h(n) - avail)

    # ---------- input ----------
    def _items(self):
        return self.systems if self.view == "systems" else self.games

    def _hit_index(self, x, y):
        cols, tw, th, gap, pad, top = self._grid()
        if y < top:
            return -1
        n = len(self._items())
        for i in range(n):
            cx, cy, cw, ch = self._cell_rect(i)
            if cx <= x <= cx + cw and cy <= y <= cy + ch:
                return i
        return -1

    # ----- A-Z fast-scroll rail -----
    @staticmethod
    def _letter_of(name):
        c = (name[:1] or "#").upper()
        return c if "A" <= c <= "Z" else "#"

    def _alpha_index(self):
        """[(letter, first_index)] into the current (name-sorted) games list -- one entry per
        letter present, in list order. Self-invalidating by list IDENTITY: every games-list
        swap (open system / explode / collapse / toggle) reassigns self.games to a NEW list, so
        caching (id, len) rebuilds automatically without a manual reset at each call site."""
        key = (id(self.games), len(self.games))
        if self._alpha is None or self._alpha[0] != key:
            out, seen = [], set()
            for i, g in enumerate(self.games):
                L = self._letter_of(g.name)
                if L not in seen:
                    seen.add(L)
                    out.append((L, i))
            self._alpha = (key, out)
        return self._alpha[1]

    def _scrub_active(self):
        return (self.view == "games" and not self._game_running
                and len(self.games) >= SCRUB_MIN_GAMES and len(self._alpha_index()) >= 6)

    def _scrub_rect(self):
        top = self._header_h()
        return self.W - SCRUB_W, top, SCRUB_W, self.H - top

    def _jump_to(self, idx):
        """Snap the grid so row(idx) sits at the top (fast-scroll jump, no easing)."""
        cols, tw, th, gap, pad, top = self._grid()
        row = idx // cols
        self._sc.set_max(self._max_scroll(len(self.games)))
        self._sc.offset = max(0.0, min(pad + row * (th + gap), self._sc.max))
        self._sc.cancel()

    def _scrub_to(self, y):
        """Map a y on the rail -> letter slice -> jump there + preview it on the TOP splash.
        Haptic ticks only when the letter actually changes (smooth thumb-drag, not per-sample)."""
        alpha = self._alpha_index()
        if not alpha:
            return
        _rx, ry, _w, h = self._scrub_rect()
        frac = (y - ry) / max(1.0, float(h))
        k = max(0, min(len(alpha) - 1, int(frac * len(alpha))))
        letter, gi = alpha[k]
        if letter == self._scrub_letter:
            return
        self._scrub_letter = letter
        self.sel = gi
        self._armed = -1
        self._jump_to(gi)
        self._emit_game(self.games[gi])
        self._qs_letter = letter
        self._qs_until = time.monotonic() + 0.30
        if self._haptic:
            self._haptic.play("nav")

    def _on_press(self, x, y):
        if getattr(self, "_boot_hold", False):
            return          # boot reveal hold: the UI is hidden behind the handoff frame
        if self.view in ("systems", "games") and not self._game_running and self._in_mic(x, y):
            self._mic_pressed = True          # mic tap: swallow so it never scrolls/selects
            return
        if self.view in ("systems", "games") and not self._game_running:
            if self.view == "systems" and self._in_rect(x, y, self._settings_btn_rect()):
                self._navbtn_pressed = "settings"
                return
            if self.view == "systems" and self._palpark_available() \
                    and self._in_rect(x, y, self._palpark_btn_rect()):
                self._navbtn_pressed = "palpark"
                return
            if self._in_rect(x, y, self._home_btn_rect()):    # HOME chip: systems (global) OR games (scoped)
                self._navbtn_pressed = "home"
                return
            if self._in_rect(x, y, self._activity_btn_rect()):
                self._navbtn_pressed = "activity"
                return
        if self.view == "fx":
            self._press_xy = (x, y)           # simple tap page: no scroll, acts on release
            return
        if self.view == "settings":
            if self._prompt is not None:
                return                        # keyboard consumes; acts on release
            if self._settings:
                self._settings.handle_press(x, y)
            return
        if self.view == "palpark":
            if self._palpark:
                self._palpark.handle_press(x, y)
            return
        if self.view == "activity":
            self._press_xy = (x, y)
            self._browse_lock = None
            self._act_list_sc.press(y)
            return
        if self.view == "home":
            self._home_press(x, y)
            return
        if self._scrub_active() and self._in_rect(x, y, self._scrub_rect(), pad=0):
            self._scrubbing = True            # A-Z rail: grab -> jump; swallow (no scroll/tap)
            self._scrub_letter = ""
            self._scrub_to(y)
            return
        self._press_xy = (x, y)
        self._browse_lock = None          # reset the swipe axis-lock for this new gesture
        # back zone in games view = the WHOLE header strip (big, easy touch target)
        if self.view == "games" and y < self._header_h():
            return
        self._sc.press(y)

    def _on_motion(self, x, y):
        if self._scrubbing:
            if self.view == "games":
                self._scrub_to(y)             # live A-Z scrub: drag the thumb, letters jump
            else:
                self._scrubbing = False       # navigated away mid-scrub -> drop the stuck flag
            return
        if self.view == "settings":
            if self._prompt is not None:
                return
            if self._settings:
                self._settings.handle_motion(x, y)
            return
        if self.view == "palpark":
            if self._palpark:
                self._palpark.handle_motion(x, y)
            return
        if self.view == "activity" and self._press_xy:
            dx, dy = x - self._press_xy[0], y - self._press_xy[1]
            if self._browse_lock is None and max(abs(dx), abs(dy)) > 12:
                self._browse_lock = "h" if abs(dx) > abs(dy) else "v"
                if self._browse_lock == "h" and self._act_list_sc.dragging:
                    self._act_list_sc.cancel()      # horizontal = the close-swipe, not a scroll
            if self._browse_lock == "h":
                return
            if self._act_list_sc.dragging:
                self._act_list_sc.drag(y)
            return
        if self.view == "home":
            self._home_motion(x, y)
            return
        # home grid: axis-lock a horizontal swipe (-> Settings) vs the vertical scroll, the
        # same 12px lock the in-game page swipe uses. Once locked horizontal, swallow the
        # gesture so the grid doesn't also scroll under it.
        if self.view in ("systems", "games") and self._press_xy:
            dx, dy = x - self._press_xy[0], y - self._press_xy[1]
            if self._browse_lock is None and max(abs(dx), abs(dy)) > 12:
                # bias the lock toward VERTICAL: horizontal here means the page-swipe (a rare,
                # deliberate gesture), while vertical is the constant scroll. The lock decision
                # lands on the first 1-2 touch samples past 12px, before a thumb arc has
                # straightened out -- an unbiased abs(dx)>abs(dy) misread a slightly diagonal
                # scroll start as "h" and swallowed the whole gesture (scroll felt stuck).
                if abs(dx) > abs(dy) * 1.5:
                    self._browse_lock = "h"
                    if self._sc.dragging:
                        self._sc.cancel()
                else:
                    self._browse_lock = "v"
            if self._browse_lock == "h":
                return
        if self._sc.dragging:
            self._sc.drag(y)

    def _on_release(self, x, y):
        if getattr(self, "_boot_hold", False):
            return          # boot reveal hold: see _on_press
        if self._scrubbing:
            self._scrubbing = False           # A-Z rail lift: settle on the landed selection
            self._scrub_letter = ""
            if self.view == "games" and 0 <= self.sel < len(self.games):
                self._emit_game(self.games[self.sel])
            return
        if self._mic_pressed:
            self._mic_pressed = False
            if self.view in ("systems", "games") and not self._game_running and self._in_mic(x, y):
                self._start_voice()
            return
        if self._navbtn_pressed:
            which = self._navbtn_pressed
            self._navbtn_pressed = None
            if which == "settings" and self.view == "systems" and self._in_rect(x, y, self._settings_btn_rect()):
                self._go_settings()
            elif which == "home" and self._in_rect(x, y, self._home_btn_rect()):
                # global from the systems grid; scoped to THIS console from a games grid (mirrors Activity)
                self._go_home(scope=self.cur_sys.name if (self.view == "games" and self.cur_sys) else None)
            elif which == "activity" and self._in_rect(x, y, self._activity_btn_rect()):
                self._go_activity(self.cur_sys.name if (self.view == "games" and self.cur_sys) else None)
            elif which == "palpark" and self._in_rect(x, y, self._palpark_btn_rect()):
                self._go_palpark()
            return
        if self.view == "fx":
            if self._press_xy:
                if y < 92:                    # header band = back (same zone as in-game FX)
                    self._close_fx()
                else:
                    self._disp_tap(x, y)      # shared FX tap router (pills + chips)
            self._press_xy = None
            return
        if self.view == "settings":
            if self._prompt is not None:
                self._prompt_tap(x, y)
            elif self._settings:
                self._settings.handle_release(x, y)
            return
        if self.view == "palpark":
            if self._palpark:
                self._palpark.handle_release(x, y)
            return
        if self.view == "activity":
            if self._browse_lock == "h" and self._press_xy:
                dx = x - self._press_xy[0]
                self._press_xy = None
                self._browse_lock = None
                if dx > int(self.W * 0.16):     # swipe-RIGHT closes Activity (inverse of open)
                    self._close_activity()
                return
            was_tap = self._act_list_sc.release() if self._act_list_sc.dragging else True
            if was_tap and self._press_xy:
                self._activity_tap(*self._press_xy)
            self._press_xy = None
            return
        if self.view == "home":
            self._home_release(x, y)
            return
        # home grid swipe-RIGHT -> open Settings; swipe-LEFT -> open Activity. Settings is the
        # screen to the LEFT of the grid (drag left-to-right pulls it in); Activity is the screen
        # to the RIGHT (drag right-to-left pulls it in) -- the natural mirror.
        if self._browse_lock == "h" and self._press_xy:
            dx = x - self._press_xy[0]
            self._press_xy = None
            self._browse_lock = None
            if dx > int(self.W * 0.16):
                self._go_settings()
            elif dx < -int(self.W * 0.16):
                # GLOBAL from the systems grid; scoped to THIS console from a games grid
                self._go_activity(self.cur_sys.name if (self.view == "games" and self.cur_sys) else None)
            return
        # back: a tap anywhere in the games-view header returns to the system grid
        if self.view == "games" and self._press_xy and self._press_xy[1] < self._header_h():
            if self._facet:                    # a genre filter is on -> clear it, don't leave
                self._clear_facet()
            elif self._stack_open:             # inside an exploded stack -> collapse first
                self._collapse_stack()
            else:
                self._go_systems()
            self._press_xy = None
            return
        was_tap = self._sc.release() if self._sc.dragging or self._press_xy else True
        if was_tap and self._press_xy:
            px, py = self._press_xy
            if self.view == "systems" and py > self._header_h():
                bx, by, bw, bh = self._banner_rect()
                if bx <= px <= bx + bw and by <= py <= by + bh:
                    self._press_xy = None
                    self._go_home()             # the FOR YOU banner IS the lanes entry
                    return
            idx = self._hit_index(px, py)
            if idx >= 0:
                self._on_tap(idx)
        self._press_xy = None

    def _on_tap(self, idx):
        if self._queued_launch is not None:
            return                          # LAUNCHING card is up -> the grid under it is inert
        if self.view == "systems":
            self._open_system(self.systems[idx])
            if self._haptic:
                self._haptic.play("nav_sys")
            return
        # second tap = launch, but ONLY if it's provably the same game (ROM identity, not a
        # raw index -- rescans/round-trips reorder the list) inside a Settings-style confirm
        # window. A bare index with no expiry meant a tap-to-stop after scrolling, or an idle
        # re-tap minutes later, could silently launch. The 0.15s floor absorbs digitizer
        # bounce (one physical touch registering as two logical taps).
        g = self.games[idx]
        if isinstance(g, Stack):
            self.sel = idx                      # a franchise card opens like a folder: ONE tap explodes
            self._expand_stack(g)
            return
        arm_age = time.monotonic() - getattr(self, "_armed_at", -1e9)
        if (idx == self._armed
                and getattr(self, "_armed_rom", None) == self.games[idx].rom
                and 0.15 <= arm_age <= 3.0):
            self._launch_game(self.games[idx])
        else:
            # first touch tap highlights + previews on the TOP splash (browse feed)
            self._armed = idx
            self._armed_rom = self.games[idx].rom
            self._armed_at = time.monotonic()
            self.sel = idx
            self._emit_game(self.games[idx])
            if self._haptic:
                self._haptic.play("select")

    # ---------- gamepad navigation (event7, grabbed; ES excluded) ----------
    def _on_button(self, code):
        if self._power_menu is not None:   # power sheet owns the pad while open
            self._power_button(code)
            return
        if self._queued_launch is not None:
            # a launch is queued behind the previous game's teardown: the bottom is showing
            # the LAUNCHING card, so nav must not keep moving the (invisible) cursor and
            # re-feeding the TOP splash new selections under the stale launch banner.
            return
        if self.view == "fx":
            if code in (BTN_B, BTN_SELECT, BTN_START):
                self._close_fx()
            return
        if self.view == "settings":
            if self._prompt is not None:
                if code in (BTN_B, BTN_SELECT):
                    self._prompt_close(None)
                return
            if code in (BTN_B, BTN_SELECT) and self._settings:
                self._settings.request_back()
            return
        if self.view == "palpark":
            if code in (BTN_SELECT, BTN_START):
                self._close_palpark()
            elif self._palpark:
                self._palpark.handle_button(code)
            return
        if self.view == "activity":
            if code in (BTN_B, BTN_SELECT, BTN_START):
                self._close_activity()
            elif code == BTN_DPAD_DOWN:
                self._act_list_sc.offset = min(self._act_list_sc.max,
                                               self._act_list_sc.offset + ACT_ROW_H)
            elif code == BTN_DPAD_UP:
                self._act_list_sc.offset = max(0.0, self._act_list_sc.offset - ACT_ROW_H)
            elif code in (BTN_DPAD_LEFT, BTN_L1):
                self._send({"ev": "activity-page", "delta": -1})   # older month (splash pages locally)
            elif code in (BTN_DPAD_RIGHT, BTN_R1):
                self._send({"ev": "activity-page", "delta": 1})    # newer month
            return
        if self.view == "home":
            self._home_button(code)
            return
        if code == BTN_DPAD_UP:
            self._move_cursor(0, -1)
        elif code == BTN_DPAD_DOWN:
            self._move_cursor(0, 1)
        elif code == BTN_DPAD_LEFT:
            self._move_cursor(-1, 0)
        elif code == BTN_DPAD_RIGHT:
            self._move_cursor(1, 0)
        elif code == BTN_A:
            self._activate()
        elif code == BTN_B:
            self._back()
        elif code == BTN_L1:
            self._switch_system(-1)
        elif code == BTN_R1:
            self._switch_system(1)
        elif code == BTN_SELECT:
            self._go_settings()
        elif code == BTN_START:
            # START mirrors SELECT: opens Activity (GLOBAL from systems, scoped from a console)
            self._go_activity(self.cur_sys.name if (self.view == "games" and self.cur_sys) else None)

    def _move_cursor(self, dcol, drow):
        n = len(self._items())
        if n == 0:
            return
        cols = self.SYS_COLS if self.view == "systems" else self.GAME_COLS
        cur = self.sel if self.sel >= 0 else 0
        if drow:
            ni = cur + drow * cols
            if 0 <= ni < n:
                cur = ni
        if dcol:
            ni = cur + dcol
            if 0 <= ni < n:
                cur = ni
        self._select(cur)
        if self._haptic and not self._quick_nav:
            self._haptic.play("nav")   # rip haptics come from the splash's rate-limited feed

    def _select(self, idx):
        """Move the cursor to idx, snap it into view, and drive the TOP splash."""
        n = len(self._items())
        if n == 0:
            return
        self.sel = max(0, min(idx, n - 1))
        self._armed = -1
        self._ensure_visible(self.sel)
        if self._quick_nav:
            self._qs_mark()            # QUICK SCROLL: letter overlay + throttled top feed
            return
        if self.view == "systems":
            self._emit_system(self.systems[self.sel])
        else:
            self._emit_game(self.games[self.sel])

    def _activate(self):
        if self.sel < 0 or self.sel >= len(self._items()):
            return
        if self.view == "systems":
            self._open_system(self.systems[self.sel])
            if self._haptic:
                self._haptic.play("nav_sys")
        else:
            g = self.games[self.sel]
            if isinstance(g, Stack):
                self._expand_stack(g)          # A on a franchise card explodes it (not a launch)
            else:
                self._launch_game(g)

    def _back(self):
        if self.view == "games":
            if self._facet:
                self._clear_facet()            # drop a genre filter -> full console grid first
            elif self._stack_open:
                self._collapse_stack()         # inside an exploded stack -> collapse, don't leave
            else:
                self._go_systems()
        elif self.view == "fx":
            self._close_fx()
        elif self.view == "settings":
            self._close_settings()
        elif self.view == "activity":
            self._close_activity()
        elif self.view == "home":
            self._close_home()

    def _go_settings(self):
        if self.view == "settings":
            return
        self._ensure_settings()
        if self._settings is None:
            return
        self._settings_return_view = self.view
        self._settings.set_context(self._settings_context())
        self._begin_fade()
        self.view = "settings"
        self._settings.on_show()
        if self._haptic:
            self._haptic.play("select")

    def _settings_context(self):
        """Context for the Settings view when opened from a system's games grid: the system name
        (drives per-system scope of RetroArch/EMU rows) plus the native emulator if it has its own
        settings set (DraStic today; drives categories_for). None when opened from the systems grid
        -- global set, no per-system scope. Pure -- does NOT call _resolve_standalone (which mutates
        launch state); reads _SETTINGS_EMU only. Reads _settings_return_view, set just above."""
        if self._settings_return_view != "games" or self.cur_sys is None:
            return None
        return {"emulator": self._SETTINGS_EMU.get(self.cur_sys.name),
                "system": self.cur_sys.name}

    def _close_settings(self):
        # return to wherever SELECT was pressed; grid scroll + selection stay untouched
        self._begin_fade()
        self.view = self._settings_return_view
        if self._haptic:
            self._haptic.play("back")

    def _go_fx(self, sysname):
        """Menu-side FX browser (opened from Settings > Emulation > FX browser). The same
        pills + chips + apply paths as the in-game page, scoped to `sysname`; with no game
        running every pick is an honest next-launch write (no live channel to lie about)."""
        if self.view == "fx":
            return
        self._fx_menu_sys = sysname
        self._fx_cat = None            # open on the category holding the current value
        self._ra_shader_cur = None     # re-resolve for this scope (cache is context-keyed)
        self._ra_overlay_cur = None
        self._ra_filter_cur = None
        self._begin_fade()
        self.view = "fx"
        if self._haptic:
            self._haptic.play("select")

    def _close_fx(self):
        if self.view != "fx":
            return
        self._fx_menu_sys = None
        self._ra_shader_cur = None     # drop menu-scope reads; in-game context re-resolves
        self._ra_overlay_cur = None
        self._ra_filter_cur = None
        self._begin_fade()
        self.view = "settings"         # FX only opens from Settings -- return there
        if self._haptic:
            self._haptic.play("back")

    def _go_palpark(self):
        if self.view == "palpark":
            return
        self._ensure_palpark()
        if self._palpark is None:
            return
        self._palpark_return_view = self.view
        self._begin_fade()
        self.view = "palpark"
        self._palpark.on_show()      # starts palpark.service + the poller (idle-stops itself)
        if self._haptic:
            self._haptic.play("select")

    def _close_palpark(self):
        if self.view != "palpark":
            return
        self._begin_fade()
        self.view = self._palpark_return_view
        if self._palpark:
            self._palpark.on_hide()   # mon-cleared to the top + poller off (serve idles out)
        # restore the TOP splash to the current selection (same lockstep as _close_activity)
        if self.view == "games" and 0 <= self.sel < len(self.games):
            self._emit_game(self.games[self.sel])
        elif 0 <= self.sel < len(self.systems):
            self._emit_system(self.systems[self.sel])
        if self._haptic:
            self._haptic.play("back")

    def _ensure_palpark(self):
        if self._palpark is not None or PalParkView is None or Rect is None:
            return
        cfg = {"corner_radius": 0, "pad_inner": 12, "panel": BG,
               "text": TEXT, "text_dim": TEXT_DIM, "accent": ACCENT}
        self._palpark = PalParkView(self.ren, cfg, self._font, haptic=self._haptic,
                                    on_close=self._close_palpark)
        self._palpark.configure(Rect(0, 0, self.W, self.H), 18, 12)

    def _palpark_available(self):
        # the deck only surfaces when the bank engine is actually deployed on the card
        return PalParkView is not None and os.path.exists("/storage/palpark-cli")

    def _ensure_settings(self):
        if self._settings is not None or SettingsView is None or Rect is None:
            return
        cfg = {"corner_radius": 0, "pad_inner": 12, "panel": BG,
               "text": TEXT, "text_dim": TEXT_DIM, "accent": ACCENT}
        self._settings = SettingsView(self.ren, cfg, self._font, haptic=self._haptic,
                                      on_close=self._close_settings,
                                      on_action=self._settings_action,
                                      on_text=self._prompt_open)
        self._settings.configure(Rect(0, 0, self.W, self.H), 18, 12)

    def _settings_action(self, token):
        """String-token ACTION rows from the Settings view -- actions that need catalog
        state. Returns the toast copy (or None for the row's default)."""
        if token == "rescan_library":
            # OFF-THREAD like the dlplay auto-rescan below: load_systems() parses every
            # gamelist.xml on disk and froze the whole UI for seconds when run inline here
            # (latency audit 2026-07-10 #1). Same worker shape; the swap + cache clears
            # apply on a later tick via _dlp_result (full=True adds the clears).
            if getattr(self, "_dlp_scanning", False):
                return "Already rescanning..."
            self._dlp_scanning = True
            cur_name = self.cur_sys.name if self.cur_sys else None

            def _scan():
                try:
                    systems = load_systems()
                    cur = None
                    if cur_name:
                        for s in systems:
                            if s.name == cur_name:
                                cur = (s, s.games())
                                break
                    self._dlp_result = (systems, cur, True)
                except Exception as e:
                    print(f"[catalog] rescan failed: {e}", file=sys.stderr, flush=True)
                finally:
                    self._dlp_scanning = False
            threading.Thread(target=_scan, daemon=True, name="settings-rescan").start()
            return "Rescanning your library..."
        if token == "restart_ui":
            subprocess.Popen(["bash", "/storage/lowerdeck/relaunch-catalog.sh"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)   # detached: survives our own stop
            return "Restarting the interface..."
        if token == "bottom_screen_off":
            # DS/3DS/portrait games RENDER on the bottom panel -- going dark there would
            # hide live game content (and for DS, the surface you must touch to play)
            if self._game_running and self._sa_layout in ("span", "dual", "port"):
                return "This game uses the bottom screen - left on"
            self._set_screen_off(True)
            return "Bottom screen off - touch it to wake"
        if token == "open_fx":
            # menu-side FX browser: scope = the system whose games grid opened Settings.
            # From the systems grid there is no system to scope to -- honest redirect.
            ctx = self._settings_context() or {}
            sysname = ctx.get("system")
            if not sysname or ctx.get("emulator"):
                return "Open Settings from a console's games grid to browse FX"
            self._go_fx(sysname)
            return None
        return None

    def _set_screen_off(self, off):
        """Bottom-panel backlight off/on (Settings > Display). bl_power via devapply so the
        brightness value (and the OSD's brightness poll) never see it. Touch stays live --
        _drain_touch turns the first tap into a wake and swallows that gesture."""
        if devapply is None:
            return
        try:
            devapply.set_bottom_screen_power(not off)
        except Exception as e:
            print(f"[catalog] bottom screen power failed: {e}", file=sys.stderr, flush=True)
            return
        self._screen_off = off
        self._ig_last_touch = time.monotonic()   # wake resets the idle-dim clock too
        if not off:
            self._menu_last_input = time.monotonic()  # wake also resets the menu idle saver
        print(f"[catalog] bottom screen {'OFF' if off else 'woken'}", file=sys.stderr, flush=True)

    def _tick_dlplay(self, now):
        """Download Play (dlplay/server.py) touches <roms>/.dlplay/refresh after every
        placement; when the sentinel moves, reload the shelf so the dropped game just
        APPEARS. Sentinel-poll (one stat every 2s) instead of a signal on purpose:
        SIGUSR1's default disposition would kill a catalog that predates the handler."""
        res = getattr(self, "_dlp_result", None)
        if res is not None:
            # a background rescan finished -> apply the swap here on the render thread.
            # full=True (the Settings Rescan-Library action) also drops every cache that
            # holds Game objects from the OLD systems list; the dlplay drop path keeps
            # them (adds only -- the mtime-keyed memos self-invalidate where it matters).
            self._dlp_result = None
            systems, cur, full = res
            self.systems = systems
            if full:
                self._home_cache.clear()      # lanes hold Game objects from the OLD systems
                self._norm_maps.clear()       # ditto the AKNF/genome match maps
                self._act_gl_memo.clear()     # activity row templates re-key off the new systems
            self.sel = min(self.sel, max(0, len(self.systems) - 1))
            if cur is not None:
                self.cur_sys, self.games = cur
            self._voice_allcands = None   # voice candidates hold OLD Game objects; rebuild lazily
            print("[catalog] rescan applied -> game list reloaded", file=sys.stderr, flush=True)
        if now < getattr(self, "_dlp_next", 0.0):
            return
        self._dlp_next = now + 2.0
        try:
            m = os.stat("/storage/roms/.dlplay/refresh").st_mtime
        except OSError:
            return
        prev = getattr(self, "_dlp_mtime", None)
        self._dlp_mtime = m
        if prev is not None and m != prev and not getattr(self, "_dlp_scanning", False):
            # rescan OFF-THREAD: load_systems() open().read()s EVERY gamelist.xml on disk;
            # inline it froze the whole UI for seconds at the arbitrary moment a Download
            # Play drop landed (mid-browse, even mid-game). The parse is pure (no SDL) ->
            # worker thread builds, the block above applies on a later tick.
            self._dlp_scanning = True
            cur_name = self.cur_sys.name if self.cur_sys else None

            def _scan():
                try:
                    systems = load_systems()
                    cur = None
                    if cur_name:
                        for s in systems:
                            if s.name == cur_name:
                                cur = (s, s.games())
                                break
                    self._dlp_result = (systems, cur, False)
                except Exception as e:
                    print(f"[catalog] dlplay rescan failed: {e}", file=sys.stderr, flush=True)
                finally:
                    self._dlp_scanning = False
            threading.Thread(target=_scan, daemon=True, name="dlplay-rescan").start()

    # ---------- generic touch keyboard (text prompt; wifi passwords) ----------
    # Same geometry family as the guide FIND keyboard, plus a shift + symbols page
    # (passwords need more than lowercase). Full-screen modal over the Settings view;
    # done -> cb(text), header tap / B -> cb(None).

    _KB_ABC = ("1234567890", "qwertyuiop", "asdfghjkl", "zxcvbnm")
    # 4th symbol row built with chr() so no quote/backslash escaping can go wrong:
    # apostrophe, double-quote, ,.<>/? then backslash and pipe.
    _KB_SYM = ("1234567890", "!@#$%^&*()", "-_=+[]{}:;",
               chr(39) + chr(34) + ",.<>/?" + chr(92) + "|")

    def _prompt_open(self, prompt, cb):
        self._prompt = {"prompt": prompt, "q": "", "cb": cb,
                        "page": "abc", "shift": False}
        if self._haptic:
            self._haptic.play("select")

    def _prompt_close(self, text):
        p, self._prompt = self._prompt, None
        if p and p.get("cb"):
            try:
                p["cb"](text)
            except Exception as e:
                print(f"[catalog] prompt cb err: {e}", file=sys.stderr, flush=True)
        if self._haptic:
            self._haptic.play("back" if text is None else "confirm")

    def _prompt_rows(self):
        p = self._prompt
        rows = self._KB_SYM if p["page"] == "sym" else self._KB_ABC
        if p["page"] == "abc" and p["shift"]:
            rows = tuple(r.upper() for r in rows)
        return rows

    def _prompt_key_rects(self):
        """(x, y, w, h, key) for the char grid + control row. Control keys: '\x01' page
        toggle, '\x02' shift, ' ' space, '<' backspace, '\n' done."""
        out = []
        kh, gap = 42, 4
        y = self.H - 5 * (kh + gap) - 6
        for r, row in enumerate(self._prompt_rows()):
            kw = (self.W - 8 - gap * (len(row) - 1)) // len(row)
            x0 = (self.W - (kw + gap) * len(row) + gap) // 2
            for c, ch in enumerate(row):
                out.append((x0 + c * (kw + gap), y + r * (kh + gap), kw, kh, ch))
        yb = y + 4 * (kh + gap)
        out.append((4, yb, 92, kh, "\x01"))
        out.append((100, yb, 92, kh, "\x02"))
        out.append((196, yb, 196, kh, " "))
        out.append((396, yb, 116, kh, "<"))
        out.append((516, yb, 120, kh, "\n"))
        return out

    def _draw_prompt(self):
        p = self._prompt
        self._fill(0, 0, self.W, self.H, theme.T["ink.scrim"])
        self._blit_text_l(p["prompt"], 14, 34, 15, theme.T["dink1.dim"], max_w=self.W - 28)
        self._fill(10, 56, self.W - 20, 40, theme.T["field"])
        self._fill(10, 94, self.W - 20, 2, ACCENT)
        self._blit_text_l(p["q"] + "|", 20, 76, 16, theme.T["dink0"], max_w=self.W - 40)
        for (x, y, w, h, key) in self._prompt_key_rects():
            special = key in (" ", "<", "\n", "\x01", "\x02")
            on = (key == "\x02" and p["shift"]) or (key == "\x01" and p["page"] == "sym")
            self._fill(x, y, w, h, ACCENT if on else (theme.T["key"] if special else theme.T["key.dim"]))
            lab = {" ": "space", "<": "delete", "\n": "done",
                   "\x01": ("abc" if p["page"] == "sym" else "?#!"),
                   "\x02": "shift"}.get(key, key)
            fg = theme.on_color(ACCENT) if on else (ACCENT if key == "\n" else theme.T["key.ink"])
            self._blit_text_c(lab, x + w // 2, y + h // 2, 15, fg)

    def _prompt_tap(self, x, y):
        p = self._prompt
        if y < 48:                             # header band = cancel
            self._prompt_close(None)
            return
        for (kx, ky, kw, kh, key) in self._prompt_key_rects():
            if kx <= x <= kx + kw and ky <= y <= ky + kh:
                if key == "\n":
                    self._prompt_close(p["q"])
                elif key == "<":
                    p["q"] = p["q"][:-1]
                elif key == "\x01":
                    p["page"] = "abc" if p["page"] == "sym" else "sym"
                elif key == "\x02":
                    p["shift"] = not p["shift"]
                else:
                    if len(p["q"]) < 63:       # WPA2 passphrase max
                        p["q"] += key
                        if p["shift"] and p["page"] == "abc":
                            p["shift"] = False   # one-shot shift, phone-style
                if self._haptic:
                    self._haptic.play("nav")
                return

    # ---------- DOS surface (bespoke 'pc' in-game page; logic in dos_surface.py) ----------
    def _draw_kbd_page(self, with_strip=True):
        if dos_surface is not None:
            dos_surface.draw_page(self, with_strip=with_strip)

    def _kbd_tap(self, x, y):
        if dos_surface is not None:
            dos_surface.key_tap(self, x, y)

    # ---------- POKETCH (bespoke live Pokemon page; logic in poketch_view.py) ----------
    def _draw_pkmn_page(self, with_strip=True):
        if poketch_view is not None:
            poketch_view.draw_page(self, with_strip=with_strip)

    def _pkmn_tap(self, x, y):
        if poketch_view is not None:
            poketch_view.key_tap(self, x, y)

    # ---------- power sheet (long-press POWER; pwrkeyd asks via cmd=power-menu) ----------
    # Token-only rendering (hard rule 2026-07-10): every color comes from theme.T, so the
    # sheet follows whatever deck is active (all themes/ decks + stock) with zero
    # per-theme work. Layout + motion stay ours (deck doctrine: themes recolor, never
    # restructure). swaynag remains only as pwrkeyd's dead-deck fallback.
    _POWER_ITEMS = (
        ("SLEEP",     "Instant doze -- resumes right where you are",        "sleep"),
        ("RESTART",   "Full reboot of the deck",                            "reboot"),
        ("POWER OFF", "All the way down (hold POWER ~10s = hard cut)",      "poweroff"),
        ("CANCEL",    "Never mind",                                         "cancel"),
    )

    def _power_menu_open(self):
        if self._game_running and self._sa_layout == "span":
            return   # a DS game owns BOTH panels: stay silent -> pwrkeyd falls back to swaynag
        if self._screen_off:
            self._set_screen_off(False)
        self._power_menu = {"sel": 0, "until": time.monotonic() + 20.0}
        try:
            with open("/run/power-menu.ack", "w") as f:
                f.write(str(time.time()))
        except OSError:
            pass
        if self._haptic:
            self._haptic.play("menu_open")

    def _power_menu_close(self):
        self._power_menu = None
        if self._haptic:
            self._haptic.play("back")

    def _power_menu_act(self):
        action = self._POWER_ITEMS[self._power_menu["sel"]][2]
        self._power_menu = None
        if action == "cancel":
            if self._haptic:
                self._haptic.play("back")
            return
        if self._haptic:
            self._haptic.play("select")
        if action == "sleep":
            subprocess.Popen(["systemctl", "suspend"])
        else:   # reboot | poweroff: save-state insurance + powerdown haptic + ES-aware action
            subprocess.Popen(["python3", "/storage/lowerdeck/suspend_magic.py", action])

    def _power_rects(self):
        """Button rects, shared by draw + hit-test so they can never disagree."""
        cw, ch, gap = int(self.W * 0.72), 62, 10
        cx = (self.W - cw) // 2
        y0 = int(self.H * 0.17)
        return [(cx, y0 + i * (ch + gap), cw, ch) for i in range(len(self._POWER_ITEMS))]

    def _power_touch(self, kind, x, y):
        if kind != "up":
            return
        self._power_menu["until"] = time.monotonic() + 20.0
        for i, (rx, ry, rw, rh) in enumerate(self._power_rects()):
            if rx <= x <= rx + rw and ry <= y <= ry + rh:
                self._power_menu["sel"] = i
                self._power_menu_act()
                return
        self._power_menu_close()   # tap outside the buttons = cancel

    def _power_button(self, code):
        pm = self._power_menu
        pm["until"] = time.monotonic() + 20.0
        n = len(self._POWER_ITEMS)
        if code == BTN_DPAD_UP:
            pm["sel"] = (pm["sel"] - 1) % n
            if self._haptic:
                self._haptic.play("nav")
        elif code == BTN_DPAD_DOWN:
            pm["sel"] = (pm["sel"] + 1) % n
            if self._haptic:
                self._haptic.play("nav")
        elif code == BTN_A:
            self._power_menu_act()
        elif code in (BTN_B, BTN_SELECT, BTN_START):
            self._power_menu_close()

    def _draw_power_sheet(self, now):
        pm = self._power_menu
        if pm is None:
            return
        if now > pm["until"]:
            self._power_menu = None
            return
        self._fill(0, 0, self.W, self.H, theme.T["ink.scrim"])
        self._blit_text_c("POWER", self.W // 2, int(self.H * 0.09), 20, theme.T["dink0"])
        for i, (x, y, w, h) in enumerate(self._power_rects()):
            label, desc, action = self._POWER_ITEMS[i]
            on = (i == pm["sel"])
            if on:
                base = theme.T["danger"] if action == "poweroff" else ACCENT
            else:
                base = theme.T["key.dim"]
            self._fill(x, y, w, h, base)
            fg = theme.on_color(base) if on else theme.T["key.ink"]
            self._blit_text_l(label, x + 18, y + h // 2 - 11, 17, fg)
            self._blit_text_l(desc, x + 18, y + h // 2 + 13, 12,
                              fg if on else theme.T["dink1.dim"], max_w=w - 36)
        self._blit_text_c("touch  /  d-pad + A   ·   B cancels", self.W // 2,
                          int(self.H * 0.945), 12, theme.T["dink1.dim"])

    def _igs_to_root(self):
        # in-game SettingsView backed out at its top level -> show OUR category root
        self._igs_mode = "root"

    def _ensure_igsv(self):
        """SECOND SettingsView for the IN-GAME settings page. Its state is fully
        instance-scoped, so it never fights the menu instance; the rect starts below
        the status strip and stops above the page dots / hint chrome."""
        if self._igsv is not None or SettingsView is None or Rect is None:
            return
        cfg = {"corner_radius": 0, "pad_inner": 12, "panel": theme.T["ink.bg"],
               "text": TEXT, "text_dim": TEXT_DIM, "accent": ACCENT}
        self._igsv = SettingsView(self.ren, cfg, self._font, haptic=self._haptic,
                                  on_close=self._igs_to_root,
                                  on_action=self._settings_action,
                                  on_text=self._prompt_open)
        self._igsv.configure(Rect(0, 40, self.W, self.H - 90), 18, 12)

    # ---------- Activity view (Last Played / playtime / cheevos) ----------
    @staticmethod
    def _fmt_dur(secs):
        secs = int(secs or 0)
        h, m = secs // 3600, (secs % 3600) // 60
        if h:
            return f"{h}h {m}m"
        if m:
            return f"{m}m"
        return f"{secs}s"

    @staticmethod
    def _fmt_rel(epoch):
        """Human 'last played' for an epoch (0 -> 'never')."""
        if not epoch:
            return "never"
        d = max(0.0, time.time() - epoch)
        if d < 120:
            return "just now"
        if d < 3600:
            return f"{int(d // 60)}m ago"
        if d < 86400:
            return f"{int(d // 3600)}h ago"
        days = int(d // 86400)
        if days == 1:
            return "yesterday"
        if days < 7:
            return f"{days}d ago"
        if days < 30:
            return f"{days // 7}w ago"
        if days < 365:
            return f"{days // 30}mo ago"
        return f"{days // 365}y ago"

    @staticmethod
    def _calc_streak(day_secs):
        """Consecutive days (ending today, or yesterday if nothing today) with >=1 play session."""
        if not day_secs:
            return 0
        now = time.time()
        today = time.strftime("%Y-%m-%d", time.localtime(now))
        offset = 0 if today in day_secs else 1     # today empty -> streak can still run through yesterday
        streak = 0
        while True:
            day = time.strftime("%Y-%m-%d", time.localtime(now - offset * 86400))
            if day in day_secs:
                streak += 1
                offset += 1
            else:
                break
        return streak

    def _act_gl_rows(self, s):
        """One system's gamelist.xml -> {rom_abs: activity row TEMPLATE}, memoized by the
        file's mtime. Re-parsing all 30+ gamelists (11k+ games) on every Activity open is
        what made it load slowly; a memo hit is a dict lookup. Templates are SHARED --
        _load_activity copies each row before mutating it."""
        gl = os.path.join(s.path, "gamelist.xml")
        try:
            mt = os.stat(gl).st_mtime
        except OSError:
            return {}
        hit = self._act_gl_memo.get(s.name)
        if hit is not None and hit[0] == mt:
            return hit[1]
        rows = {}
        try:
            root = ET.parse(gl).getroot()
        except (ET.ParseError, OSError):
            root = None
        if root is not None:
            for g in root.findall("game"):
                name = (g.findtext("name") or "").strip()
                rom = (g.findtext("path") or "").strip()
                if not name or not rom:
                    continue

                def _int(tag):
                    v = g.findtext(tag)
                    try:
                        return int(v) if v else 0
                    except ValueError:
                        return 0
                gt, pc = _int("gametime"), _int("playcount")
                lp = (g.findtext("lastplayed") or "").strip()
                lp_epoch = 0
                if lp:
                    try:
                        lp_epoch = int(time.mktime(time.strptime(lp, "%Y%m%dT%H%M%S")))
                    except (ValueError, OverflowError):
                        lp_epoch = 0
                rom_abs = os.path.normpath(os.path.join(s.path, rom))
                img_rel = (g.findtext("thumbnail") or g.findtext("image") or "").strip()
                img_abs = os.path.normpath(os.path.join(s.path, img_rel)) if img_rel else ""
                rows[rom_abs] = {"rom": rom_abs, "name": name, "system": s.name, "image": img_abs,
                                 "gametime": gt, "lastplayed": lp_epoch, "playcount": pc,
                                 "_gl_gt": gt}
        self._act_gl_memo[s.name] = (mt, rows)
        return rows

    def _load_activity(self):
        """Build the Activity data model from ON-DISK sources only (no network). The PLAYLOG is
        AUTHORITATIVE for recency + playtime: lowerdeck launches games DIRECTLY (bypassing ES), so it
        never writes <lastplayed>/<gametime> back to the gamelists -- those freeze at whenever ES last
        touched them (root cause of the "every game says 3 weeks ago" bug + yesterday's plays going
        missing). So: read the playlog first, then merge ES gamelist metadata on top (cumulative
        ES-era time + playcount), synthesizing rows for games only ever launched from lowerdeck.
        ra_activity.json supplies offline cheevos. Cached on self._act for the open. Device-side."""
        # 1) playlog aggregates -- the fresh, accurate record of what lowerdeck actually played
        sessions_by_rom, day_secs = {}, {}
        first_by_rom, last_by_rom, secs_by_rom = {}, {}, {}
        pl_name, pl_system = {}, {}
        day_games = {}     # "YYYY-MM-DD" -> {rom: {"n":name,"s":secs,"sys":system}} for day-detail
        try:
            with open(PLAYLOG_PATH) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    rom = r.get("rom") or ""
                    if not rom:
                        continue
                    start = float(r.get("start") or 0)
                    end = float(r.get("end") or 0)
                    secs = float(r.get("secs") or 0)
                    sessions_by_rom.setdefault(rom, []).append(r)
                    secs_by_rom[rom] = secs_by_rom.get(rom, 0.0) + secs
                    stamp = end or start
                    if stamp > last_by_rom.get(rom, 0):
                        last_by_rom[rom] = stamp
                    if start:
                        day = time.strftime("%Y-%m-%d", time.localtime(start))
                        day_secs[day] = day_secs.get(day, 0.0) + secs
                        dg = day_games.setdefault(day, {})
                        gi = dg.get(rom)
                        if gi is None:
                            dg[rom] = {"n": r.get("name") or "", "s": secs, "sys": r.get("system") or ""}
                        else:
                            gi["s"] += secs
                        if rom not in first_by_rom or start < first_by_rom[rom]:
                            first_by_rom[rom] = start
                    if r.get("name"):
                        pl_name[rom] = r["name"]
                    if r.get("system"):
                        pl_system[rom] = r["system"]
        except OSError:
            pass
        # 2) ES gamelists -> per-rom rows (cumulative ES-era gametime/playcount + ES-era lastplayed).
        #    Templates come from the mtime memo (the full-library ET reparse was the whole reason a
        #    cold Activity open sat on 'Loading...' for seconds); COPY each row -- step 3 mutates.
        by_rom = {}
        for s in self.systems:
            for rom_abs, tpl in self._act_gl_rows(s).items():
                by_rom[rom_abs] = dict(tpl)
        # 3) merge playlog into the rows: playlog WINS on recency, ADDS lowerdeck-era playtime, and
        #    synthesizes a row for any game that exists only in the playlog (never launched via ES).
        for rom, secs in secs_by_rom.items():
            row = by_rom.get(rom)
            if row is None:
                row = self._synth_activity_row(rom, pl_name.get(rom), pl_system.get(rom))
                if row is None:
                    continue
                by_rom[rom] = row
            row["lastplayed"] = max(int(row.get("lastplayed", 0)), int(last_by_rom.get(rom, 0)))
            row["gametime"] = int(row.get("_gl_gt", 0) + secs)   # ES-era + lowerdeck-era (disjoint)
        # 4) offline cheevos snapshot
        ra = {}
        try:
            with open(RA_ACTIVITY_PATH) as f:
                ra = json.load(f) or {}
        except (OSError, ValueError):
            ra = {}
        if not isinstance(ra, dict):
            ra = {}
        # 4b) per-unlock event log -> which trophies fell on which day (calendar + day-detail)
        day_ach, day_ach_games = {}, {}
        try:
            with open(CHEEVOLOG_PATH) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    when = float(r.get("when") or 0)
                    if not when:
                        continue
                    day = time.strftime("%Y-%m-%d", time.localtime(when))
                    day_ach[day] = day_ach.get(day, 0) + 1
                    rom = r.get("rom") or ""
                    if rom:
                        dg = day_ach_games.setdefault(day, {})
                        dg[rom] = dg.get(rom, 0) + 1
        except OSError:
            pass
        # 5) finalize: keep only games actually played (ES metadata OR a playlog session)
        rows, sys_secs = [], {}
        for rom, row in by_rom.items():
            if not (row.get("_gl_gt", 0) > 0 or row.get("lastplayed", 0) > 0
                    or row.get("playcount", 0) > 0 or rom in secs_by_rom):
                continue
            row["sessions"] = len(sessions_by_rom.get(rom, []))
            row["first_played"] = first_by_rom.get(rom, 0)
            row["cheevos"] = ra.get(rom)
            row.pop("_gl_gt", None)
            rows.append(row)
            sys_secs[row["system"]] = sys_secs.get(row["system"], 0) + row["gametime"]
        recent = sorted(rows, key=lambda r: r["lastplayed"] or r["first_played"], reverse=True)
        total = sum(sys_secs.values())
        mix = sorted(([sn, sc] for sn, sc in sys_secs.items() if sc > 0),
                     key=lambda x: x[1], reverse=True)
        self._act = {"rows": rows, "recent": recent, "mix": mix, "total_secs": total,
                     "day_secs": day_secs, "day_games": day_games,
                     "day_ach": day_ach, "day_ach_games": day_ach_games,
                     "streak": self._calc_streak(day_secs),
                     "n_games": len(rows),
                     "n_sessions": sum(len(v) for v in sessions_by_rom.values())}

    def _synth_activity_row(self, rom, name, system):
        """A recent-list row for a game that exists ONLY in the playlog (launched via lowerdeck,
        never through ES -> absent from the gamelist). Resolves art from the standard ES layout."""
        if not system:
            parts = rom.replace("\\", "/").split("/")
            try:
                system = parts[parts.index("roms") + 1]
            except (ValueError, IndexError):
                system = ""
        if not name:
            name = os.path.splitext(os.path.basename(rom))[0]
        sysdir = os.path.dirname(rom)
        stem = os.path.splitext(os.path.basename(rom))[0]
        img = ""
        for suff in ("-image.png", "-thumb.png"):
            cand = os.path.join(sysdir, "images", stem + suff)
            if os.path.isfile(cand):
                img = cand
                break
        return {"rom": rom, "name": name, "system": system, "image": img,
                "gametime": 0, "lastplayed": 0, "playcount": 0, "_gl_gt": 0}

    def _go_activity(self, scope=None):
        if self.view == "activity":
            return
        self._activity_return_view = self.view
        self._activity_scope = scope
        self._act_month_offset = 0
        self._act_list_sc = Scroll1D()
        self._begin_fade()
        self.view = "activity"                  # OPEN INSTANTLY -- data parses off-thread below
        # The gamelist parse (~1s for the whole library) ran on the MAIN thread and made the open
        # feel laggy vs Settings. Parse it in the BACKGROUND instead: the last cached _act stays on
        # screen (instant on every open after the first), a brief "Loading..." shows only the very
        # first time, and the fresh data swaps in when ready. _load_activity touches no SDL -> safe.
        if not self._act_loading:
            self._act_loading = True
            threading.Thread(target=self._load_activity_bg, daemon=True, name="activity-load").start()
        self._send(self._activity_payload())    # push the TOP-screen heatmap (cached data now, fresh on load)
        if self._haptic:
            self._haptic.play("select")

    def _load_activity_bg(self):
        try:
            self._load_activity()
        except Exception as e:
            print(f"[catalog] activity load failed: {e}", file=sys.stderr, flush=True)
            if self._act is None:
                self._act = {"rows": [], "recent": [], "mix": [], "total_secs": 0,
                             "day_secs": {}, "streak": 0, "n_games": 0, "n_sessions": 0}
        finally:
            self._act_loading = False
            if self.view == "activity":          # data just landed -> refresh the TOP heatmap
                self._send(self._activity_payload())

    def _activity_max_month_offset(self):
        """How many months back the heatmap can page, bounded by the oldest recorded play day."""
        ds = (self._act or {}).get("day_secs") or {}
        if not ds:
            return 0
        oldest = min(ds)                          # ISO 'YYYY-MM-DD' -> lexical min == chronological min
        try:
            oy, om = int(oldest[:4]), int(oldest[5:7])
        except (ValueError, IndexError):
            return 0
        t = time.localtime()
        return max(0, (t.tm_year - oy) * 12 + (t.tm_mon - om))

    def _activity_payload(self):
        """FULL render-ready Activity data for the TOP-screen splash, which owns month navigation
        LOCALLY (paging must never depend on catalog being in any particular state). `day_secs`
        drives the heatmap for ANY month in range; `day_detail` (full-date 'YYYY-MM-DD' -> that day's
        games, incl. rom for launch) feeds the tap-a-day panel. Nav range = [min_month, cur_month];
        bounded to ~18 months so the datagram stays well under the 64KB loopback cap."""
        a = self._act or {}
        day_secs = a.get("day_secs") or {}
        day_games = a.get("day_games") or {}
        day_ach = a.get("day_ach") or {}
        day_ach_games = a.get("day_ach_games") or {}
        t = time.localtime()
        cur_month = f"{t.tm_year:04d}-{t.tm_mon:02d}"
        fy, fm = t.tm_year, t.tm_mon - 17           # 18-month floor -> can page any month in [floor, now]
        while fm <= 0:
            fm += 12
            fy -= 1
        floor = f"{fy:04d}-{fm:02d}"
        secs_out = {k: round(float(v), 1) for k, v in day_secs.items() if k[:7] >= floor}
        ach_out = {k: int(v) for k, v in day_ach.items() if k[:7] >= floor and v}
        detail_out = {}
        for k, games in day_games.items():
            if k[:7] < floor:
                continue
            ach_g = day_ach_games.get(k) or {}
            items = sorted(games.items(), key=lambda kv: kv[1].get("s", 0), reverse=True)[:8]
            detail_out[k] = [{"n": (g.get("n") or "")[:28], "s": round(float(g.get("s", 0)), 1),
                              "sys": g.get("sys") or "", "rom": rom,
                              "a": int(ach_g.get(rom, 0))} for rom, g in items]
        spark = []                                  # 14-day streak sparkbar, oldest -> today
        for i in range(13, -1, -1):
            key = time.strftime("%Y-%m-%d", time.localtime(time.time() - i * 86400))
            spark.append(round(float(day_secs.get(key, 0) or 0), 1))
        scope = self._activity_scope
        label = "ACTIVITY"
        if scope:
            label = next((s.fullname for s in self.systems if s.name == scope), scope.upper())
        return {"ev": "activity", "scope_label": label,
                "day_secs": secs_out, "day_detail": detail_out,
                "day_ach": ach_out,
                "cur_month": cur_month, "min_month": floor,
                "streak": a.get("streak", 0), "spark": spark}

    def _activity_page_month(self, delta):
        """Shoulder / D-pad paging of the heatmap month. delta=+1 older, -1 newer."""
        new = max(0, min(self._act_month_offset + delta, self._activity_max_month_offset()))
        if new != self._act_month_offset:
            self._act_month_offset = new
            self._send(self._activity_payload())
            if self._haptic:
                self._haptic.play("nav")

    def _drain_activity_cmds(self):
        """Reverse channel: the TOP-screen splash (which reads its own touch panel) asks catalog to
        act -- page the heatmap month, or launch a game tapped in a day-detail panel. Only honored
        while the Activity view is open."""
        if self._cmd_sock is None:
            return
        while True:
            try:
                data, _ = self._cmd_sock.recvfrom(4096)
            except (BlockingIOError, OSError):
                break
            try:
                msg = json.loads(data.decode("utf-8", "replace"))
            except (ValueError, UnicodeError):
                continue
            if msg.get("cmd") == "power-menu":     # pwrkeyd long-press, any view
                self._power_menu_open()
                continue
            if msg.get("cmd") == "idle-wake":      # pwrkeyd: human wake (power press / lid)
                # the wake press is swallowed by pwrkeyd, so the idle saver would stay
                # dark until a SECOND input -- this stamps it awake immediately
                self._menu_last_input = time.monotonic()
                continue
            if msg.get("cmd") == "osd":            # input_sense hardware-key push, any view:
                # the pill appears the moment the key applies instead of on the ~3Hz
                # system.cfg/backlight poll (which stays as a silent fallback baseline).
                kind = msg.get("kind")
                if kind in ("volume", "brightness"):
                    try:
                        val = int(float(msg.get("value")))
                    except (TypeError, ValueError):
                        continue
                    self._show_osd(kind, val)
                    if kind == "volume":           # re-baseline so the poll can't double-fire
                        self._osd_vol = val
                    else:
                        self._osd_bri = val
                    # wake the render gate NOW: a UDP push is not 'busy' input, and at the
                    # idle floor the first pill frame would otherwise wait up to 1/2s
                    self._prev_active = True
                continue
            if msg.get("cmd") == "dev-launch":
                # remote QA lever: run the FULL launch path (pad release, window
                # placement, surface on_launch hooks) for an absolute ROM path.
                # Raw ES :1234 POSTs bypass all of that and leave the catalog
                # holding the gamepad grab -- never launch that way again.
                rom = msg.get("rom") or ""
                parts = rom.split("/")
                sysname = msg.get("system") or (
                    parts[parts.index("roms") + 1]
                    if "roms" in parts and parts.index("roms") + 1 < len(parts)
                    else "")
                print(f"[catalog] dev-launch {sysname}: {rom}",
                      file=sys.stderr, flush=True)
                self._launch_from_activity({"system": sysname, "rom": rom})
                continue
            if self.view != "activity":
                continue
            cmd = msg.get("cmd")
            if cmd == "launch":
                rom = msg.get("rom") or ""
                row = next((r for r in (self._act or {}).get("recent", []) if r.get("rom") == rom), None)
                if row:
                    self._launch_from_activity(row)

    def _close_activity(self):
        self._begin_fade()
        self.view = self._activity_return_view
        # restore the TOP splash to the current selection (it kept showing the last browse art)
        if self.view == "games" and 0 <= self.sel < len(self.games):
            self._emit_game(self.games[self.sel])
        elif 0 <= self.sel < len(self.systems):
            self._emit_system(self.systems[self.sel])
        if self._haptic:
            self._haptic.play("back")

    def _launch_from_activity(self, row):
        """Launch a game tapped in the (cross-system) Activity view: set cur_sys + games so the
        normal launch path resolves the right system/standalone, then hand off to _launch_game."""
        sys_obj = next((s for s in self.systems if s.name == row.get("system")), None)
        if not sys_obj:
            return
        self.cur_sys = sys_obj
        self.games = sys_obj.games()
        g = next((gg for gg in self.games if gg.rom == row["rom"]), None)
        if g is None:
            return
        self.view = "games"          # consistent launch context; quitting returns to this console
        self.sel = self.games.index(g)
        self._launch_game(g)

    def _activity_rows(self):
        """The recent-games list for the current Activity scope: GLOBAL (all consoles) or, when
        scoped from inside a system, only that system's games. Used by BOTH render + tap so the
        hit-test always matches what's drawn."""
        recent = (self._act or {}).get("recent", [])
        if self._activity_scope:
            recent = [r for r in recent if r.get("system") == self._activity_scope]
        return recent

    def _activity_tap(self, x, y):
        top, bot = ACT_HEADER_H, self.H - ACT_MIX_H
        if not (top <= y < bot):
            return
        recent = self._activity_rows()
        idx = int((y + int(self._act_list_sc.offset) - top) // ACT_ROW_H)
        if 0 <= idx < len(recent):
            self._launch_from_activity(recent[idx])

    def _render_activity(self):
        try:
            self._render_activity_global()
        except Exception as e:           # a render bug must NEVER black-screen the device
            print(f"[catalog] activity render error -> closing: {e}", file=sys.stderr, flush=True)
            self.view = self._activity_return_view

    def _render_activity_global(self):
        W, H = self.W, self.H
        a = self._act or {}
        scope = self._activity_scope
        recent = self._activity_rows()
        self._draw_canvas()
        # header: glass strip -- "ACTIVITY" globally, or the console's name when scoped
        self._th.vgrad(0, 0, W, ACT_HEADER_H, theme.T["header.bg"], theme.T["bg.base"])
        self._th.vgrad(0, ACT_HEADER_H - 6, W, 6, theme.T["bg.base"], theme.mix(theme.T["bg.base"], theme.T["shade"], 0.11))
        if scope:
            disp = next((s.fullname for s in self.systems if s.name == scope), scope.upper())
            self._blit_text_l(disp, 12, ACT_HEADER_H // 2, 19, TEXT, max_w=W - 150)
        else:
            self._blit_text_l("ACTIVITY", 12, ACT_HEADER_H // 2, 22, TEXT)
        streak = a.get("streak", 0)
        if streak > 0:
            t = self._text_cached(f"{streak} day streak", 13, (120, 84, 10))
            if t:
                pw = t[1] + 20
                self._th.pill(W - pw - 10, (ACT_HEADER_H - 22) // 2, pw, 22,
                              fill=theme.T["gold1"], alpha=120)
                self._blit_text_c(f"{streak} day streak", W - 10 - pw // 2,
                                  ACT_HEADER_H // 2, 13, (120, 84, 10))
        if self._act is None:                    # first-ever open: data still parsing off-thread
            self._blit_text_c("Loading...", W // 2, H // 2, 16, TEXT_DIM)
            return
        # recent-games list (scope-filtered)
        top, bot = ACT_HEADER_H, H - ACT_MIX_H
        list_h = bot - top
        self._act_list_sc.set_max(max(0.0, len(recent) * ACT_ROW_H - list_h))
        off = int(self._act_list_sc.offset)
        for i, r in enumerate(recent):
            y = top + i * ACT_ROW_H - off
            if y + ACT_ROW_H < top or y > bot:
                continue
            self._draw_activity_row(r, y)
        if not recent:
            msg = "No games played yet" if not scope else "Nothing played here yet"
            self._blit_text_c(msg, W // 2, H // 2, 16, TEXT_DIM)
        # footer: global system-mix bar, or a scoped one-system summary
        if scope:
            self._fill(0, bot, W, ACT_MIX_H, HEADER_BG)
            tot = sum(r.get("gametime", 0) for r in recent)
            self._blit_text_c(f"{len(recent)} games  -  {self._fmt_dur(tot)} played",
                              W // 2, bot + ACT_MIX_H // 2, 12, TEXT_DIM)
        else:
            self._draw_system_mix(a, bot, ACT_MIX_H)

    def _draw_activity_row(self, r, y):
        W = self.W
        sn = r.get("system", "")
        acc = theme.SYS_ACCENT.get(sn, theme.T["accent"])
        self._th.nine("card_r12", 10, y + 3, W - 20, ACT_ROW_H - 6, 13,
                      tint=theme.T["surface"], alpha=246)
        ah = ACT_ROW_H - 16
        aw = int(ah * 0.75)
        if r.get("image"):
            self._blit_fit(self._art_tex(r["image"], lazy=True), 30, y + 8, aw, ah)
        tx = 30 + aw + 12
        self._blit_text_l(r["name"], tx, y + 21, 16, TEXT, max_w=W - tx - 100)
        # per-system identity: TINTED TYPE (round-2 pick 2026-07-10 eve) -- no
        # added object; the meta line's system mark takes the system accent and the
        # rest stays dim. Color lives in a word that was already there.
        mark = theme.sys_mark(sn)
        mt = self._text_cached(mark, 12, acc)
        self._blit_text_l(mark, tx, y + 43, 12, acc)
        mw = mt[1] if mt else 0
        self._blit_text_l(f"  -  {self._fmt_rel(r.get('lastplayed'))}", tx + mw, y + 43,
                          12, TEXT_DIM, max_w=W - tx - mw - 100)
        self._blit_text_r(self._fmt_dur(r.get("gametime")), W - 20, y + 21, 15, TEXT)
        ch = r.get("cheevos")
        if ch and ch.get("total"):
            self._blit_text_r(f"{ch.get('earned', 0)}/{ch['total']} ach", W - 20, y + 43,
                              12, theme.T["gold.pip"])

    def _draw_system_mix(self, a, y, h):
        W = self.W
        self._th.vgrad(0, y, W, h, theme.T["bg.base"], theme.T["header.bg"])
        mix, total = a.get("mix", []), a.get("total_secs", 0)
        if not mix or total <= 0:
            self._blit_text_c(f"{a.get('n_games', 0)} games  -  {self._fmt_dur(total)} total",
                              W // 2, y + h // 2, 12, TEXT_DIM)
            return
        fallback = [(196, 30, 30), (68, 170, 238), (120, 180, 90), (230, 170, 60),
                    (160, 110, 200), (90, 170, 170), (200, 120, 160)]
        x, bar_w, by, bh = 10, W - 20, y + 9, h - 18
        for i, (sn, sc) in enumerate(mix):
            seg = int(bar_w * (sc / total))
            if seg < 4:
                continue
            col = theme.SYS_ACCENT.get(sn, fallback[i % len(fallback)])
            self._th.nine("card_r4", x, by, seg - 2, bh, 4, tint=col)  # 2px gaps read modern
            x += seg

    # ---------- HOME LANES view ("home") ----------
    # Cross-system discovery rows. Cheap-source lanes (playlog / AKNF picklist / genome) never
    # touch the whole library; the two metadata lanes (co-op, critics) come from the on-disk
    # mtime-keyed index so only CHANGED gamelists ever reparse. All building happens off-thread.

    def _go_home(self, ret=None, scope=None):
        if self.view == "home":
            return
        self._home_return_view = ret or self.view
        self._home_scope = scope                 # None=whole library; a system name=scoped to that console (mirrors Activity)
        self._reshuffle_n = 0                     # fresh entry -> today's hand (reshuffle re-deals within the visit)
        self._home_sel = (0, 0)
        self._home_armed = None
        self._home_lock = None
        self._home_vsc = Scroll1D()
        self._begin_fade()
        self.view = "home"                      # OPEN INSTANTLY -- lanes build off-thread below
        hit = self._home_cache.get((scope, datetime.date.today().toordinal(), 0))
        if hit is not None:
            for lane in hit:
                lane["sc"] = Scroll1D()         # fresh visit -> every lane starts unscrolled
            self._home_lanes = hit              # today's hand, prebuilt -> no build spinner
            self._home_emit_sel()
        if not self._home_loading:
            self._home_loading = True
            threading.Thread(target=self._load_home_bg, args=(hit is not None,),
                             daemon=True, name="home-lanes").start()
        if self._haptic:
            self._haptic.play("select")

    def _close_home(self):
        self._begin_fade()
        self.view = getattr(self, "_home_return_view", "systems")
        self._home_lanes = None                 # cache lives for the visit only -> fresh picks next open
        if self.view == "games" and 0 <= self.sel < len(self.games):
            self._emit_game(self.games[self.sel])
        elif 0 <= self.sel < len(self.systems):
            self._emit_system(self.systems[self.sel])
        if self._haptic:
            self._haptic.play("back")

    def _load_home_bg(self, cached=False):
        """Two-phase publish (the graceful-degradation contract): build once from whatever
        index cache exists (instant when warm), then refresh stale systems and republish
        complete. Touches no SDL -> thread-safe; list swap is atomic. cached=True = the
        view already shows today's memoized hand, so phase 1 would rebuild identical
        content -- skip straight to the index-drift check."""
        scope, n = self._home_scope, self._reshuffle_n
        try:
            if self._lane_index is None:
                self._lane_index = self._load_lane_index()
            if not cached:
                lanes = self._build_home_lanes(scope, n)
                self._home_cache_put(scope, n, lanes)
                if self.view == "home" and (self._home_scope, self._reshuffle_n) == (scope, n):
                    self._home_lanes = lanes
                    self._home_emit_sel()
            if self._refresh_lane_index():
                # phase 2 can change lane count/order (empty lanes are dropped), so a raw
                # (li, ci) cursor would silently point at a DIFFERENT game after the swap --
                # the bottom grid updates but the TOP splash kept the phase-1 emit (the
                # wrong-system-logo bug). Re-locate the cursor by ROM identity and re-emit.
                prev = self._home_sel_pair()
                lanes = self._build_home_lanes(scope, n)
                self._home_cache_put(scope, n, lanes)
                if self.view == "home" and (self._home_scope, self._reshuffle_n) == (scope, n):
                    self._home_lanes = lanes
                    self._home_sel = self._home_find(lanes, prev)
                    self._home_armed = None      # indices shifted -> disarm the two-tap launch
                    self._home_emit_sel()
        except Exception as e:
            import traceback
            print(f"[catalog] home lanes build failed: {e!r}", file=sys.stderr, flush=True)
            traceback.print_exc(file=sys.stderr)
            if self._home_lanes is None:
                self._home_lanes = []
        finally:
            self._home_loading = False
            if self.view == "home" and self._home_lanes is None:
                # a DIFFERENT hand was opened while this one built (e.g. a scoped open
                # landed during the boot prewarm) -- build the one on screen now
                self._home_loading = True
                threading.Thread(target=self._load_home_bg, daemon=True,
                                 name="home-lanes").start()

    def _home_cache_put(self, scope, n, lanes):
        """Memoize a built hand under its exact seed inputs (scope, day, reshuffle_n) --
        a hit IS today's hand, never a stale approximation. Other days' keys are pruned
        (they can never hit again)."""
        day = datetime.date.today().toordinal()
        self._home_cache = {k: v for k, v in self._home_cache.items() if k[1] == day}
        self._home_cache[(scope, day, n)] = lanes

    def _prewarm_lanes(self):
        """Boot warm-up: a couple seconds after launch, warm the deferred data models.
        ACTIVITY FIRST -- its parse is the cheap half (~1-2s: gamelist row templates +
        playlog) and it's the surface that shows a bare 'Loading...'; the lanes hand
        (genome + lane index + every gamelist) is the long pole, so building it first
        left Activity cold for the whole build (hit live 07-10 eve: 'Loading...'
        ~15s+ after every relaunch despite the morning's prewarm fix)."""
        time.sleep(2.0)
        if self._act is None and not self._act_loading:
            self._act_loading = True
            self._load_activity_bg()
        if self._home_lanes is not None or self._home_loading:
            return                                # user beat us to it
        if (None, datetime.date.today().toordinal(), 0) not in self._home_cache:
            self._home_loading = True
            self._load_home_bg()

    def _boot_prewarm_ready(self):
        """True once the boot prewarm's two deferred models are live: the activity rows
        AND today's global lanes hand (the exact key _prewarm_lanes publishes). This is
        the 'catalog ready' signal the boot reveal holds for."""
        if self._act is None:
            return False
        if self._home_lanes is not None:
            return True
        return (None, datetime.date.today().toordinal(), 0) in self._home_cache

    def _draw_boot_hold(self):
        """Paint the bootanim handoff frame (the same image swaybg holds behind us) so
        the glass shows ONE continuous picture from banim death to the ready reveal.
        Asset missing/undecodable -> release immediately; never wedge the UI."""
        if self._boot_hold_tex is None:
            try:
                surf = sdl.IMG_Load(b"/storage/bootanim/handoff.bmp")
                if surf:
                    self._boot_hold_tex = sdl.CreateTextureFromSurface(self.ren, surf)
                    sdl.FreeSurface(surf)
            except Exception:
                self._boot_hold_tex = None
            if self._boot_hold_tex is None:
                self._boot_hold = False
                return
        sdl.SetRenderDrawColor(self.ren, 0, 0, 0, 255)
        sdl.RenderClear(self.ren)
        sdl.RenderCopy(self.ren, self._boot_hold_tex, None, None)

    def _home_emit_sel(self):
        """Drive the TOP splash from the current lane selection (lanes span systems, so the
        game's own system rides along -- _emit_game's cur_sys is wrong here)."""
        pair = self._home_sel_pair()
        if pair:
            sn, g = pair[0], pair[1]             # items are (sys, Game, why) -> ignore the why chip here
            self._send({"ev": "game-selected", "sys": sn, "name": g.name, "rom": g.rom})

    def _home_sel_pair(self):
        lanes = self._home_lanes or []
        li, ci = self._home_sel
        if 0 <= li < len(lanes) and 0 <= ci < len(lanes[li]["items"]):
            return lanes[li]["items"][ci]
        return None

    @staticmethod
    def _home_find(lanes, prev):
        """Re-locate a selection by ROM identity after a lane rebuild. Lane composition
        is not stable across publishes, so index-based cursors don't survive the swap."""
        if prev:
            rom = prev[1].rom
            for li, lane in enumerate(lanes):
                for ci, it in enumerate(lane["items"]):
                    if it[1].rom == rom:
                        return (li, ci)
        return (0, 0)

    # ----- lane sources -----
    def _playlog_index(self):
        """One cheap pass of playlog.jsonl -> {rom: {"last", "name", "system"}}. The playlog
        IS the play-history substrate (same file _load_activity aggregates); lanes only need
        recency + identity, so this stays a ~15-line read instead of the full activity model."""
        idx = {}
        try:
            with open(PLAYLOG_PATH) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    rom = r.get("rom") or ""
                    if not rom:
                        continue
                    stamp = float(r.get("end") or r.get("start") or 0)
                    e = idx.get(rom)
                    if e is None:
                        idx[rom] = {"last": stamp, "name": r.get("name") or "",
                                    "system": r.get("system") or ""}
                    else:
                        if stamp > e["last"]:
                            e["last"] = stamp
                        if r.get("name"):
                            e["name"] = r["name"]
                        if r.get("system"):
                            e["system"] = r["system"]
        except OSError:
            pass
        return idx

    def _ra_activity_index(self):
        """Read ra_activity.json -> {rom: rec}. Cheap flat read, keyed by ROM path; each rec
        carries earned/total/last_played (see _log_ra_snapshot). Missing/torn -> {}. This is
        the OFFLINE achievement-progress substrate the completion lanes intersect the library
        against - never a live network call."""
        try:
            with open(RA_ACTIVITY_PATH) as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _sys_of_rom(rom):
        """Console short-name from a /storage/roms/<system>/... path ('' if not under roms).
        ra_activity is keyed by rom only, so the completion lanes recover the system this way
        (same split _check_selftest uses to resolve a remote-driver launch)."""
        if "/storage/roms/" in rom:
            return rom.split("/storage/roms/", 1)[-1].split("/", 1)[0]
        return ""

    def _norm_map(self, system):
        """Lazy per-system {norm_title(name): Game} for picklist/genome matching."""
        m = self._norm_maps.get(system.name)
        if m is None:
            m = {}
            if norm_title is not None:
                for g in system.games():
                    m.setdefault(norm_title(g.name), g)
            self._norm_maps[system.name] = m
        return m

    def _aknf_pairs(self, sysmap):
        """AKNF curated picklist -> [(sys_name, Game)] matched into the OWNED library.
        File: TSV lines "system<TAB>title" (or a JSON list of [system, title] pairs).
        Missing file / no matches -> [] and the lane is skipped."""
        try:
            with open(AKNF_PATH, encoding="utf-8", errors="replace") as f:
                raw = f.read()
        except OSError:
            return []
        rows = []
        if raw.lstrip().startswith("["):
            try:
                for e in json.loads(raw):
                    if isinstance(e, dict):
                        rows.append((e.get("system", ""), e.get("title", e.get("name", ""))))
                    elif isinstance(e, (list, tuple)) and len(e) >= 2:
                        rows.append((e[0], e[1]))
            except ValueError:
                return []
        else:
            for ln in raw.splitlines():
                if not ln.strip() or ln.lstrip().startswith("#"):
                    continue
                p = ln.split("\t")
                if len(p) >= 2:
                    rows.append((p[0], p[1]))
        out, seen = [], set()
        for sn, title in rows:
            s = sysmap.get((sn or "").strip())
            if not s or not (title or "").strip() or norm_title is None:
                continue
            g = self._norm_map(s).get(norm_title(title))
            if g and g.rom not in seen:
                seen.add(g.rom)
                out.append((s.name, g))
        return out

    @staticmethod
    def _sample(pool, cap, seed):
        """Deterministic hand of up to cap items. Seed folds in (day, reshuffle_n) so
        the hand is STABLE across visits within a day ('today's picks') but re-deals
        instantly when the header SHUFFLE chip bumps reshuffle_n."""
        pool = list(pool)
        rng = random.Random(seed)
        if len(pool) <= cap:
            rng.shuffle(pool)
            return pool
        return rng.sample(pool, cap)

    @staticmethod
    def _recency_str(epoch):
        """Compact 'time ago' for the CONTINUE why-chip: 'now','5m ago','2h ago',
        '3d ago','2w ago'. Blank when the stamp is missing/unparseable."""
        try:
            dt = time.time() - float(epoch)
        except (TypeError, ValueError):
            return ""
        dt = max(0.0, dt)
        if dt < 60:
            return "now"
        if dt < 3600:
            return "%dm ago" % (dt // 60)
        if dt < 86400:
            return "%dh ago" % (dt // 3600)
        if dt < 7 * 86400:
            return "%dd ago" % (dt // 86400)
        return "%dw ago" % (dt // (7 * 86400))

    @staticmethod
    def _dormancy_str(epoch):
        """Compact idle span for the SHELVED chip -- coarser than _recency_str because these
        gaps are always long: '13W', '4MO', '2YR'. Blank stamp -> 'SHELVED'."""
        try:
            days = max(0.0, time.time() - float(epoch)) / 86400
        except (TypeError, ValueError):
            return "SHELVED"
        if days >= 365:
            return "%dYR" % int(days // 365)
        if days >= 60:
            return "%dMO" % int(days // 30)
        return "%dW" % int(days // 7)

    @staticmethod
    def _mood_why(row):
        """Mood-lane why-chip: the session_fit gene uppercased ('SHORT') when present,
        else the mood word ('COZY')."""
        sf = (row.get("session_fit") or "").strip()
        return sf.upper() if sf else (row.get("mood") or "").upper()

    @staticmethod
    def _acclaim(row):
        """Genome critic-acclaim as a float in [0,1], or None when the row is absent /
        the acclaim cell is blank / unparseable (absence => today's rating behavior)."""
        if not row:
            return None
        v = row.get("acclaim")
        if v is None or str(v).strip() == "":
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    # ----- metadata index (COUCH CO-OP / CRITICS' PICKS) -----
    def _genome_idx(self):
        """genome_lanes.load() parses the whole 40k+-row genome -- memoize by file mtime
        (every lanes build wants it: opens, shuffles, the boot prewarm)."""
        if genome_lanes is None or norm_title is None:
            return None
        try:
            mt = os.stat(genome_lanes.GENOME_PATH).st_mtime
        except OSError:
            return None
        hit = self._genome_memo
        if hit is not None and hit[0] == mt:
            return hit[1]
        try:
            gidx = genome_lanes.load()
        except Exception:
            gidx = None
        self._genome_memo = (mt, gidx)
        return gidx

    def _load_lane_index(self):
        try:
            with open(LANE_INDEX_PATH) as f:
                idx = json.load(f)
            if isinstance(idx, dict) and isinstance(idx.get("systems"), dict):
                return idx
        except (OSError, ValueError):
            pass
        return {"v": 1, "systems": {}}

    def _refresh_lane_index(self):
        """Reparse only systems whose gamelist mtime drifted from the cached index; store
        ONLY games passing a lane filter (players>=2 or rating>=0.85) + render fields.
        Atomic JSON rewrite when anything changed. Returns True if the index moved."""
        idx = self._lane_index
        changed = False
        live = set()
        for s in self.systems:
            live.add(s.name)
            gl = os.path.join(s.path, "gamelist.xml")
            try:
                mt = round(os.stat(gl).st_mtime, 2)
            except OSError:
                continue
            ent = idx["systems"].get(s.name)
            if ent and ent.get("mt") == mt:
                continue
            coop, crit = [], []
            for g in s.games():
                pm = players_max(g.players)
                r = -1.0 if g.rating is None else round(g.rating, 3)
                if pm >= 2:
                    coop.append([g.name, g.rom, g.image, r, pm, g.players or ""])
                if r >= 0.85:
                    crit.append([g.name, g.rom, g.image, r])
            idx["systems"][s.name] = {"mt": mt, "coop": coop, "crit": crit}
            changed = True
        for gone in set(idx["systems"]) - live:
            del idx["systems"][gone]
            changed = True
        if changed:
            try:
                tmp = LANE_INDEX_PATH + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(idx, f, separators=(",", ":"))
                os.replace(tmp, LANE_INDEX_PATH)
            except OSError as e:
                print(f"[catalog] lane index write failed: {e}", file=sys.stderr, flush=True)
        return changed

    def _index_lanes(self, sysmap, gidx, coop_seed, crit_seed):
        """(coop, crit) card lists from the mtime-cached index, seed-SAMPLED per hand.
        Entries become lightweight Game objects (render-only); launch re-resolves the REAL
        Game by rom via _launch_from_home. Each card carries a WHY chip. CRITICS' PICKS
        TRUST: when the genome row carries acclaim, qualify on acclaim>=0.80 and star on
        acclaim; games with no acclaim fall back to gamelist rating>=0.85 (index-guaranteed).
        sysmap is already scope-filtered by the caller, so both pools inherit the scope."""
        coop_pool, crit = [], {}                         # crit keyed by rom -> dedupe
        for sn in sorted((self._lane_index or {}).get("systems", {})):
            if sn not in sysmap:
                continue
            ent = self._lane_index["systems"][sn]
            for rec in ent.get("coop", []):
                name, rom, image, rating, pm = rec[0], rec[1], rec[2], rec[3], rec[4]
                pstr = rec[5] if len(rec) > 5 else ""    # raw ES players string (older index rows lack it)
                why = (pstr + "P") if pstr else ("%dP" % pm if pm else "")
                coop_pool.append((sn, Game(name, rom, image,
                                           rating=None if rating < 0 else rating,
                                           players=str(pm)), why))
            for name, rom, image, rating in ent.get("crit", []):
                acc = self._acclaim(gidx.get((sn, norm_title(name)))) \
                    if (gidx and norm_title is not None) else None
                if acc is not None:
                    if acc < 0.80:
                        continue                         # trust acclaim over the local rating -> drop
                    star = acc * 5.0
                else:
                    star = rating * 5.0                  # rating>=0.85 guaranteed by the index filter
                crit[rom] = (sn, Game(name, rom, image, rating=rating), "★ %.1f" % star)
        # acclaim-qualified games the rating>=0.85 index never captured (reviewers love, local under-rates)
        if gidx and norm_title is not None:
            for (sn, nt), row in gidx.items():
                acc = self._acclaim(row)
                if acc is None or acc < 0.80 or sn not in sysmap:
                    continue
                g = self._norm_map(sysmap[sn]).get(nt)
                if g is None or g.rom in crit:
                    continue
                crit[g.rom] = (sn, g, "★ %.1f" % (acc * 5.0))
        return (self._sample(coop_pool, 15, coop_seed),
                self._sample(list(crit.values()), 15, crit_seed))

    # ----- assembly -----
    def _build_home_lanes(self, scope, n):
        # Seed folds (day, reshuffle_n): today's hand is STABLE across visits, re-deals on SHUFFLE.
        # scope/n are EXPLICIT (not read off self) so the boot prewarm and a user-opened hand
        # can build concurrently without racing on view state.
        day = datetime.date.today().toordinal()
        base = day * 131 + n * 977
        sysmap = {s.name: s for s in self.systems}
        if scope:                                         # None=whole library; a name=that console only
            sysmap = {scope: sysmap[scope]} if scope in sysmap else {}
        plog = self._playlog_index()
        played = set(plog)
        gidx = self._genome_idx()                         # mtime-memoized: acclaim + mood lanes
        pairs = []
        # a) CONTINUE -- most-recent unique games from the playlog (recency order is correct -> stable, unsampled)
        cont = []
        for rom, e in sorted(plog.items(), key=lambda kv: kv[1]["last"], reverse=True):
            s = sysmap.get(e["system"])
            if s is None:
                continue
            g = next((gg for gg in s.games() if gg.rom == rom), None)
            if g is not None:
                cont.append((s.name, g, self._recency_str(e["last"])))
                if len(cont) >= 12:
                    break
        pairs.append(("CONTINUE", cont))
        # a2) ALMOST THERE -- RA sets 60-99% complete (offline ra_activity snapshot). Personal +
        # actionable, so it rides just under CONTINUE. Closest-to-mastery first (stable, unsampled);
        # scope inherited via sysmap. Demand: research #6 / CheevoHunter / Backloggd "Completed".
        almost = []
        for rom, rec in self._ra_activity_index().items():
            try:
                tot = int(rec.get("total") or 0)
                earn = int(rec.get("earned") or 0)
            except (TypeError, ValueError):
                continue
            if tot <= 0 or earn <= 0 or earn >= tot:
                continue                              # no set / untouched / already mastered
            frac = earn / tot
            if frac < ALMOST_FRAC:
                continue
            s = sysmap.get(self._sys_of_rom(rom))
            if s is None:
                continue
            g = next((gg for gg in s.games() if gg.rom == rom), None)
            if g is not None:
                almost.append((frac, s.name, g, "%d%%" % round(frac * 100)))
        almost.sort(key=lambda t: -t[0])
        pairs.append(("ALMOST THERE", [(sn, g, why) for _f, sn, g, why in almost[:15]]))
        # a3) SHELVED 90+ DAYS -- played once but dormant (Backloggd "Shelved"; Steam smart-collection
        # dormant shelf). Most-idle first from the playlog; scope inherited. Trivial on data we have.
        cutoff = time.time() - DORMANT_DAYS * 86400
        dormant = []
        for rom, e in sorted(plog.items(), key=lambda kv: kv[1]["last"]):    # oldest-idle first
            if e["last"] >= cutoff:
                continue
            s = sysmap.get(e["system"])
            if s is None:
                continue
            g = next((gg for gg in s.games() if gg.rom == rom), None)
            if g is not None:
                dormant.append((s.name, g, self._dormancy_str(e["last"])))
                if len(dormant) >= 15:
                    break
        pairs.append(("SHELVED 90+ DAYS", dormant))
        # b) ALL KILLER, NEVER PLAYED -- curated picklist minus the playlog; today's hand
        aknf = [(sn, g, "ALL KILLER") for sn, g in self._aknf_pairs(sysmap) if g.rom not in played]
        pairs.append(("ALL KILLER, NEVER PLAYED", self._sample(aknf, 15, base + 1)))
        # c) FROM THE VAULT -- never-played, sampled across (up to 8) systems; today's hand
        rnd = random.Random(base + 2)
        names = sorted(sysmap)
        vault = []
        for sn in (names if len(names) <= 8 else rnd.sample(names, 8)):
            cands = [(sn, g, "NEVER PLAYED") for g in sysmap[sn].games() if g.rom not in played]
            if cands:
                vault.extend(cands if len(cands) <= 4 else rnd.sample(cands, 4))
        rnd.shuffle(vault)
        pairs.append(("FROM THE VAULT", vault[:15]))
        # d/e) metadata lanes from the mtime-cached index (scope inherited via sysmap)
        coop, crit = self._index_lanes(sysmap, gidx, base + 3, base + 4)
        pairs.append(("COUCH CO-OP", coop))
        pairs.append(("CRITICS' PICKS", crit))
        # f) genome mood lanes (optional server-side file; absent -> skipped silently)
        if gidx:
            owned = {}
            for sn in sorted({k[0] for k in gidx}):
                s = sysmap.get(sn)
                if s is None:
                    continue
                nm = self._norm_map(s)
                for nt in sorted(nm):
                    owned[(sn, nt)] = (sn, nm[nt])
            for title, items in genome_lanes.mood_lanes(gidx, owned, seed=base + 5):
                pairs.append((title, [(payload[0], payload[1], self._mood_why(row))
                                      for payload, row in items]))
            # g) genome GENRE lanes -- browse-by-genre off the universal genome. The facet
            # ('genre', subgenre) rides the pair so tapping the lane TITLE drills into a
            # grid filtered to that genre (see _home_tap / _facet).
            for title, items, facet, total in genome_lanes.genre_lanes(gidx, owned, seed=base + 6):
                cards = [(payload[0], payload[1], self._mood_why(row)) for payload, row in items]
                # SEE ALL whenever there's more than shown: scoped -> that console's
                # filtered grid; GLOBAL -> the all-consoles drill (_open_facet_global)
                seeall = facet if total > len(cards) else None
                pairs.append((title, cards, facet, seeall))
        lanes = []
        for entry in pairs:
            t, it = entry[0], entry[1]
            if not it:
                continue
            facet = entry[2] if len(entry) > 2 else None
            seeall = entry[3] if len(entry) > 3 else None
            lanes.append({"title": t, "items": it, "sc": Scroll1D(),
                          "facet": facet, "seeall": seeall})
        return lanes

    # ----- launch (lanes span systems -> restore the right system context first) -----
    def _launch_from_home(self, sys_name, g):
        """Mirror of _launch_from_activity: set cur_sys + games so _launch_game resolves the
        right standalone/core, re-find the REAL Game by rom (lane cards may be lightweight
        index reconstructions), then launch. Quitting returns to that console's grid."""
        sys_obj = next((s for s in self.systems if s.name == sys_name), None)
        if not sys_obj:
            return
        self.cur_sys = sys_obj
        self.games = sys_obj.games()
        real = next((gg for gg in self.games if gg.rom == g.rom), None)
        if real is None:
            return
        self.view = "games"
        self.sel = self.games.index(real)
        self._launch_game(real)

    # ----- geometry / input -----
    def _home_lane_at(self, y):
        lanes = self._home_lanes or []
        if y < ACT_HEADER_H or not lanes:
            return -1
        idx = int((y - ACT_HEADER_H + int(self._home_vsc.offset)) // LANE_ROW_H)
        return idx if 0 <= idx < len(lanes) else -1

    def _home_card_at(self, li, x, y):
        lanes = self._home_lanes or []
        if not (0 <= li < len(lanes)):
            return -1
        ly = (y - ACT_HEADER_H + int(self._home_vsc.offset)) - li * LANE_ROW_H
        if not (LANE_TITLE_H <= ly <= LANE_TITLE_H + LANE_CARD_H):
            return -1                             # title strip / row gap -> no card
        ci = int((x - LANE_PAD + int(lanes[li]["sc"].offset)) // (LANE_CARD_W + LANE_GAP))
        n = len(lanes[li]["items"])
        maxci = n if lanes[li].get("seeall") else n - 1   # n == the SEE ALL slot
        return ci if 0 <= ci <= maxci else -1

    def _home_press(self, x, y):
        self._press_xy = (x, y)
        self._home_lock = None
        self._home_lane_hit = self._home_lane_at(y)

    def _home_motion(self, x, y):
        if not self._press_xy:
            return
        dx, dy = x - self._press_xy[0], y - self._press_xy[1]
        if self._home_lock is None and max(abs(dx), abs(dy)) > 12:
            lanes = self._home_lanes or []
            if abs(dx) > abs(dy) and 0 <= self._home_lane_hit < len(lanes):
                self._home_lock = "h"             # lane strip rides horizontally
                lanes[self._home_lane_hit]["sc"].press(self._press_xy[0])
            else:
                self._home_lock = "v"             # lane stack scrolls vertically
                self._home_vsc.press(self._press_xy[1])
        lanes = self._home_lanes or []
        if self._home_lock == "h" and 0 <= self._home_lane_hit < len(lanes):
            lanes[self._home_lane_hit]["sc"].drag(x)
        elif self._home_lock == "v":
            self._home_vsc.drag(y)

    def _home_release(self, x, y):
        lanes = self._home_lanes or []
        if self._home_lock == "h" and 0 <= self._home_lane_hit < len(lanes):
            lanes[self._home_lane_hit]["sc"].release()
        elif self._home_lock == "v":
            self._home_vsc.release()
        elif self._press_xy:
            self._home_tap(*self._press_xy)
        self._press_xy = None
        self._home_lock = None

    def _home_tap(self, x, y):
        if self._in_rect(x, y, self._home_shuffle_rect()):
            self._home_reshuffle()                # header SHUFFLE chip -> re-deal today's hand
            return
        if y < ACT_HEADER_H:                      # header = the back strip (games-view idiom)
            self._close_home()
            return
        li = self._home_lane_at(y)
        ci = self._home_card_at(li, x, y)
        if li >= 0 and ci < 0:
            lane = (self._home_lanes or [])[li]
            ly = (y - ACT_HEADER_H + int(self._home_vsc.offset)) - li * LANE_ROW_H
            if lane.get("facet") and 0 <= ly <= LANE_TITLE_H:
                self._open_facet(lane["facet"], lane["title"])   # tap the genre title -> filtered grid
                return
        if li < 0 or ci < 0:
            return
        lane = (self._home_lanes or [])[li]
        if ci >= len(lane["items"]):            # tapped the SEE ALL card at the row end
            if lane.get("seeall"):
                self._open_facet(lane["seeall"], lane["title"])
            return
        sn, g = lane["items"][ci][:2]   # (sys, Game, why) -> launch needs (sys, Game)
        if self._home_armed == (li, ci):
            self._launch_from_home(sn, g)         # second tap on the same card -> launch
            return
        self._home_armed = (li, ci)               # first tap highlights + previews on TOP
        self._home_sel = (li, ci)
        self._send({"ev": "game-selected", "sys": sn, "name": g.name, "rom": g.rom})
        if self._haptic:
            self._haptic.play("select")

    def _home_button(self, code):
        if code in (BTN_B, BTN_SELECT, BTN_START):
            self._close_home()
        elif code == BTN_A:
            pair = self._home_sel_pair()
            if pair:
                self._launch_from_home(pair[0], pair[1])   # (sys, Game, why) -> launch needs (sys, Game)
        elif code == BTN_DPAD_LEFT:
            self._home_move(-1, 0)
        elif code == BTN_DPAD_RIGHT:
            self._home_move(1, 0)
        elif code == BTN_DPAD_UP:
            self._home_move(0, -1)
        elif code == BTN_DPAD_DOWN:
            self._home_move(0, 1)

    def _home_shuffle_rect(self):
        """Right-side header chip that re-deals the hand. Fixed width (avoids remeasuring
        the label every frame); vertically centered in the home header strip."""
        w, h = 74, 22
        return self.W - w - 10, (ACT_HEADER_H - h) // 2, w, h

    def _home_reshuffle(self):
        """Manual re-deal: bump the reshuffle counter (folds into the sampling seed) and
        rebuild off-thread. CONTINUE stays put (recency); every other lane gets a fresh hand.
        Session-persistent only -- no disk state."""
        self._reshuffle_n += 1
        self._home_sel = (0, 0)
        self._home_armed = None
        if self._haptic:
            self._haptic.play("select")             # haptic tick on press
        if not self._home_loading:
            self._home_loading = True
            threading.Thread(target=self._load_home_bg, daemon=True, name="home-lanes").start()

    def _home_move(self, dc, dr):
        lanes = self._home_lanes or []
        if not lanes:
            return
        li, ci = self._home_sel
        li = max(0, min(li + dr, len(lanes) - 1))
        ci = max(0, min(ci + dc, len(lanes[li]["items"]) - 1))
        self._home_sel = (li, ci)
        self._home_armed = None
        self._home_ensure_visible(li, ci)
        self._home_emit_sel()
        if self._haptic:
            self._haptic.play("nav")

    def _home_ensure_visible(self, li, ci):
        lanes = self._home_lanes or []
        avail = self.H - ACT_HEADER_H
        self._home_vsc.set_max(max(0.0, len(lanes) * LANE_ROW_H + LANE_PAD - avail))
        top, bot = li * LANE_ROW_H, (li + 1) * LANE_ROW_H
        off = self._home_vsc.offset
        if top - off < 0:
            off = top
        elif bot - off > avail:
            off = bot - avail
        self._home_vsc.offset = max(0.0, min(off, self._home_vsc.max))
        self._home_vsc.cancel()
        sc, items = lanes[li]["sc"], lanes[li]["items"]
        cell = LANE_CARD_W + LANE_GAP
        view_w = self.W - 2 * LANE_PAD
        sc.set_max(max(0.0, len(items) * cell - LANE_GAP - view_w))
        cx0, cx1 = ci * cell, ci * cell + LANE_CARD_W
        o = sc.offset
        if cx0 - o < 0:
            o = cx0
        elif cx1 - o > view_w:
            o = cx1 - view_w
        sc.offset = max(0.0, min(o, sc.max))
        sc.cancel()

    # ----- render -----
    def _render_home(self):
        try:
            self._render_home_lanes()
        except Exception as e:           # a render bug must NEVER black-screen the device
            print(f"[catalog] home render error -> closing: {e}", file=sys.stderr, flush=True)
            self.view = getattr(self, "_home_return_view", "systems")

    def _render_home_lanes(self):
        W, H = self.W, self.H
        self._fill(0, 0, W, H, theme.T["bg.base"])
        self._draw_canvas()
        # header: glass strip (activity idiom) + back affordance; whole strip taps back
        self._th.vgrad(0, 0, W, ACT_HEADER_H, theme.T["header.bg"], theme.T["bg.base"])
        self._th.vgrad(0, ACT_HEADER_H - 6, W, 6, theme.T["bg.base"], theme.T["surface.dim"])
        self._blit_text_c("‹", 18, ACT_HEADER_H // 2, 26, theme.T["accent"])
        # scoped from a console -> that console's name (Activity idiom); else the global "FOR YOU"
        scope = self._home_scope
        htitle = next((s.fullname for s in self.systems if s.name == scope), None) if scope else None
        self._blit_text_l(htitle or "FOR YOU", 36, ACT_HEADER_H // 2, 22, theme.T["ink0"])
        rx, ry, rw, rh = self._home_shuffle_rect()             # manual re-deal chip (header idiom)
        self._th.pill(rx, ry, rw, rh, fill=(12, 10, 20), alpha=140)
        self._blit_text_c("SHUFFLE", rx + rw // 2, ry + rh // 2, 11, theme.T["dink0"])
        if self._home_loading:
            self._blit_text_r("updating...", rx - 8, ACT_HEADER_H // 2, 12, theme.T["ink2"])
        lanes = self._home_lanes
        if lanes is None:
            self._blit_text_c("Building your lanes...", W // 2, H // 2, 16, theme.T["ink1"])
            return
        if not lanes:
            self._blit_text_c("Nothing to show yet - go play something!",
                              W // 2, H // 2, 16, theme.T["ink1"])
            return
        avail = H - ACT_HEADER_H
        self._home_vsc.set_max(max(0.0, len(lanes) * LANE_ROW_H + LANE_PAD - avail))
        clip = sdl.Rect(0, ACT_HEADER_H, W, avail)
        sdl.RenderSetClipRect(self.ren, ctypes.byref(clip))
        voff = int(self._home_vsc.offset)
        sli, sci = self._home_sel
        for li, ln in enumerate(lanes):
            ry = ACT_HEADER_H + li * LANE_ROW_H - voff + 6
            if ry + LANE_ROW_H < ACT_HEADER_H or ry > H:
                continue
            self._blit_text_l(ln["title"], LANE_PAD + 2, ry + LANE_TITLE_H // 2 + 2,
                              13, theme.T["ink1"])
            items, sc = ln["items"], ln["sc"]
            cell = LANE_CARD_W + LANE_GAP
            ncards = len(items) + (1 if ln.get("seeall") else 0)
            sc.set_max(max(0.0, ncards * cell - LANE_GAP - (W - 2 * LANE_PAD)))
            hoff = int(sc.offset)
            cy = ry + LANE_TITLE_H
            foc = -1
            for ci, (sn, g, why) in enumerate(items):
                cx = LANE_PAD + ci * cell - hoff
                if cx + LANE_CARD_W < 0:
                    continue
                if cx > W:
                    break
                if li == sli and ci == sci:
                    foc = ci                      # focused card paints LAST (ring over neighbors)
                    continue
                self._draw_lane_card(sn, g, why, cx, cy, False)
            if foc >= 0:
                sn, g, why = items[foc]
                self._draw_lane_card(sn, g, why, LANE_PAD + foc * cell - hoff, cy, True)
            if ln.get("seeall"):
                mcx = LANE_PAD + len(items) * cell - hoff
                if -LANE_CARD_W < mcx <= W:
                    self._draw_seeall_card(mcx, cy)
        sdl.RenderSetClipRect(self.ren, None)

    def _draw_seeall_card(self, x, y):
        """The 'SEE ALL' card at a scoped genre row's end -> drills into the filtered grid.
        A surface tile with an accent chevron disc, so it reads as an ACTION not a game."""
        th = self._th
        w, h = LANE_CARD_W, LANE_CARD_H
        th.stretch("game_base", x, y, w, h, tint=theme.T["surface"], alpha=235)
        cx, cy = x + w // 2, y + (h - 26) // 2
        self._fill_circle(cx, cy, 20, theme.T["accent"])
        self._blit_text_c(">", cx + 1, cy - 1, 22, theme.on_color(theme.T["accent"]))
        self._blit_text_c("SEE ALL", x + w // 2, y + h - 12, 11, theme.T["ink0"], max_w=w - 8)

    def _draw_lane_card(self, sn, g, why, x, y, focused):
        """Reduced game tile -- same layers as the games-grid tile (_draw_tile): white mat,
        lazy thumb-cached art, name label, accent ring on focus; plus a printed cart-label
        corner stamp so cross-system lanes keep each card's console identity readable, and a
        tiny top-left provenance chip (WHY this card is in this lane -- overlay, no layout
        shift)."""
        th = self._th
        w, h = LANE_CARD_W, LANE_CARD_H
        acc = theme.SYS_ACCENT.get(sn, theme.T["accent"])
        if focused:
            th.nine("game_shadow", x - 10, y - 8, w + 20, h + 20, 32, alpha=140)
        th.stretch("game_base", x, y, w, h, tint=theme.T["surface"],
                   alpha=255 if focused else 240)
        art = self._art_tex(g.image, lazy=True)
        self._blit_fit(art, x + 5, y + 5, w - 10, h - 30)
        if why:                                                # provenance chip (count-pill idiom)
            tc = self._text_cached(why, 9, theme.T["dink0"])
            if tc:
                pw = tc[1] + 8
                th.pill(x + 6, y + 6, pw, 14, fill=(12, 10, 20), alpha=150)
                self._blit_text_c(why, x + 6 + pw // 2, y + 13, 9, theme.T["dink0"])
        # per-system identity: cartridge-label stamp on the art's bottom-right corner
        # (2026-07-10 redesign -- replaces the 3px accent underline). Darkened-accent
        # border reads as the label's printed edge; mark ink via on_color per deck.
        mark = theme.sys_mark(sn)
        mt = self._text_cached(mark, 8, theme.on_color(acc))
        if mt:
            sw, sh2 = mt[1] + 10, 13
            sx, sy = x + w - 6 - sw, y + h - 26 - sh2
            self._fill(sx - 1, sy - 1, sw + 2, sh2 + 2, theme.mix(acc, (8, 6, 14), 0.55))
            self._fill(sx, sy, sw, sh2, acc)
            self._blit_text_c(mark, sx + sw // 2, sy + sh2 // 2, 8, theme.on_color(acc))
        self._blit_text_c(g.name, x + w // 2, y + h - 12, 11, theme.T["ink0"], max_w=w - 10)
        if focused:
            pulse = 0.5 + 0.5 * math.sin(time.monotonic() * (2 * math.pi / 1.1))
            th.stretch("game_ring", x, y, w, h, tint=theme.T["accent"],
                       alpha=int(190 + 40 * pulse))

    def _switch_system(self, direction):
        """L1/R1: jump to the prev/next console (in games view, load its games directly)."""
        if not self.systems:
            return
        if self.view == "systems":
            self._select((max(0, self.sel) + direction) % len(self.systems))
            if self._haptic:
                self._haptic.play("nav_sys")
        else:
            try:
                i = self.systems.index(self.cur_sys)
            except ValueError:
                i = 0
            self._open_system(self.systems[(i + direction) % len(self.systems)])
            if self._haptic:
                self._haptic.play("nav_sys")

    def _ensure_visible(self, idx):
        cols, tw, th, gap, pad, top = self._grid()
        row = idx // cols
        # content-space y must mirror _cell_rect: the FOR YOU banner is the first
        # content row of the systems grid, so every cell sits _banner_gap() lower.
        # Without it the down-arrow scroll stopped one banner short and left the
        # selection hanging ~52px off the bottom of the screen.
        cell_top = pad + self._banner_gap() + row * (th + gap)
        cell_bot = cell_top + th + gap
        view_h = self.H - top
        off = self._sc.offset
        if cell_top - off < 0:
            # stepping up onto the first row pulls the banner back into view too
            off = 0.0 if row == 0 else cell_top
        elif cell_bot - off > view_h:
            off = cell_bot - view_h
        self._sc.offset = max(0.0, min(off, self._sc.max))
        self._sc.cancel()

    def _check_selftest(self):
        """DEV-ONLY remote driver: if /tmp/catlaunch holds an abs ROM path, run the FULL real
        _launch_game path for it (so the warm-relaunch choreography can be reproduced over SSH
        without a physical tap). Harmless in production - the file is never created there."""
        # DEV-ONLY tap/swipe injector: /tmp/cattap holds "x y" (tap) or "x1 y1 x2 y2" (swipe,
        # interpolated motions) -> synthesized through the SAME queue the raw touch reader
        # feeds (exact production path; lets the in-game shelf/pages be driven over SSH).
        # Checked FIRST: the catlaunch block below early-returns when its file is absent.
        # Remove with /tmp/catlaunch before boot-wiring.
        try:
            if self._inject:
                while self._inject and time.monotonic() >= self._inject[0][0]:
                    _t, ev, ix, iy = self._inject.pop(0)
                    if ev in ("btn", "rel"):      # gamepad injection (quick-scroll QA)
                        self._gq.put((ev, ix))
                    else:
                        self._tq.put((ev, ix, iy))
            if os.path.exists("/tmp/cattap"):
                lines = open("/tmp/cattap").read().strip().splitlines()
                os.remove("/tmp/cattap")
                raw = lines[0].split() if lines else []
                if len(lines) == 1 and raw and raw[0].lstrip("-").isdigit():
                    if len(raw) == 2:
                        tx, ty = int(raw[0]), int(raw[1])
                        self._tq.put(("down", tx, ty))
                        self._tq.put(("up", tx, ty))
                    elif len(raw) == 4:
                        x1, y1, x2, y2 = (int(v) for v in raw)
                        self._tq.put(("down", x1, y1))
                        steps = 10
                        for i in range(1, steps + 1):
                            self._tq.put(("motion", x1 + (x2 - x1) * i // steps,
                                          y1 + (y2 - y1) * i // steps))
                        self._tq.put(("up", x2, y2))
                else:
                    # scripted form (timed): lines "down x y" / "motion x y" / "up x y" /
                    # "wait ms" - drives LONG-PRESS + dwell flows over SSH (menu redesign QA)
                    t, sched = time.monotonic(), []
                    for ln in lines:
                        p = ln.split()
                        if not p:
                            continue
                        if p[0] == "wait":
                            t += int(p[1]) / 1000.0
                        elif p[0] in ("btn", "rel"):   # "btn 545" = dpad-down press, etc.
                            sched.append((t, p[0], int(p[1]), -1))
                        else:
                            sched.append((t, p[0], int(p[1]), int(p[2])))
                    self._inject = sched
        except Exception as e:
            print(f"[catalog] cattap err: {e}", file=sys.stderr, flush=True)
        try:
            if not os.path.exists("/tmp/catlaunch"):
                return
            rom = open("/tmp/catlaunch").read().strip()
            os.remove("/tmp/catlaunch")
            if not rom or self._game_running:
                return
            sysname = rom.split("/storage/roms/", 1)[-1].split("/", 1)[0] if "/storage/roms/" in rom else ""
            for s in self.systems:
                if s.name == sysname:
                    for g in s.games():
                        if g.rom == rom:
                            self.cur_sys = s
                            self.games = s.games()
                            self.view = "games"
                            self._launch_game(g)
                            return
        except Exception as e:
            print(f"[catalog] selftest err: {e}", file=sys.stderr, flush=True)

    # ---------- launch (tap-again / gamepad A -> ES :1234 IPC) ----------
    def _launch_game(self, g):
        """Hand the ROM to ES (headless backend) via its localhost IPC. Release the gamepad
        so the launched game (RetroArch) gets input; re-grab on game-end (polled below).
        Shows a "LAUNCHING ..." overlay so the press is unmistakably registered (no re-press)."""
        if self.cur_sys is None and getattr(self, "_facet_xmap", None):
            s = self._facet_xmap.get(g.rom)      # GLOBAL facet grid: launch through the
            if s is not None:                    # game's own console context
                self._launch_from_home(s.name, g)
                return
        if self._game_running or self._queued_launch is not None:
            return                          # already launching/queued/running -> ignore (no relaunch)
        now = time.monotonic()
        if self._prev_launch_busy(now) or self._es_refresh_pending(now):
            # HOLD this launch until it's safe to POST: either the PREVIOUS game's runemu chain is
            # still tearing down, OR the post-game ES backend refresh (_kick_es_refresh) hasn't come
            # back yet. POSTing into either window wedges the headless ES backend (/launch accepted,
            # runemu never spawns) = the "won't open until you try twice" bug. Queue it and fire the
            # instant it's safe (_tick_launch_queue). Feedback (launch card + haptic) fires now so the
            # press is unmistakable; the actual launch follows within a second or two.
            self._queued_launch = g
            self._launching_name = g.name
            self._held.clear()              # a held dpad must not keep navigating under the card
            self._begin_fade()              # crossfade grid -> LAUNCHING card while we hold
            # hold=20: queue drain time is unknown; the real launch below re-sends with its
            # actual deadline, so this generous window only covers the queued gap.
            self._send({"ev": "launching", "sys": self.cur_sys.name if self.cur_sys else "",
                        "name": g.name, "rom": g.rom, "hold": 20.0})
            if self._haptic:
                self._haptic.play("launch")
            print(f"[catalog] launch QUEUED (es-refresh/teardown busy): {g.name}", file=sys.stderr, flush=True)
            return
        # ES wedged from a prior session? It reports a game running while WE are idle = the stale
        # state that makes a fresh POST stall (the bounce). Captured BEFORE we flip _game_running.
        stale_es = self._running_game_active() is True
        self._game_running = True
        self._game_confirmed = False
        self._now_playing = g
        self._purge_broken_autosave(g)
        self._play_started = 0.0   # set when the ROM actually BOOTS (RA GET_STATUS), not at press
        self._ra_placed = False
        self._span_reveal_at = 0.0 # pending graceful span reveal (see _tick_span_reveal)
        self._ra_started = False   # cleared until RA reports content live (the real "started")
        self._bottom_playing = False
        self._ra_status_at = 0.0
        self._launching_name = g.name
        self._launching_until = now + 8.0   # launch-FAILURE deadline only (display keys off _ra_started)
        self._launch_execmtime = self._execlog_mtime()   # baseline -> detect a "no runemu ran" ES wedge
        self._wedge_check_at = now + 4.0    # early ES-wedge probe (exec.log frozen by here = no runemu)
        self._heal_tries = 0                # fresh user launch -> reset the in-place heal counter
        self._heal_repost_at = 0.0
        self._heal_game = None
        self._rg_poll_at = now + 1.5
        self._resolve_standalone(self.cur_sys.name if self.cur_sys else "")
        self._apply_ra_mode(self.cur_sys.name if self.cur_sys else "")   # hardcore=direct / softcore=proxy
        if dos_surface is not None:   # pc: flip input_driver=wayland for the DOS surface touch lane
            dos_surface.on_launch(self, self.cur_sys.name if self.cur_sys else "")
        if poketch_view is not None:  # pokemon systems: start the live RAM poller
            poketch_view.on_launch(self, self.cur_sys.name if self.cur_sys else "")
        self._apply_psp_fill(g)   # PSP: write DisplayScale (screen-fill) into ppsspp.ini before it starts
        if self._sa_layout == "dual":
            # azahar (3DS) is slow to spawn + map its two windows (emulator init + shader compile);
            # the default 8s window-map deadline trips a false launch-timeout -> wedge-recovery dance
            # on every 3DS launch. Give it room (the deadline is cleared the instant a window maps).
            self._launching_until = now + 20.0
        elif self._sa_layout == "port":
            # native ports can take a LONG time to open their window (Spelunky decodes its whole
            # ogg set 60-90s+ EVERY boot; gmloadernext unpacks an APK) -- the 8s deadline reaped
            # them mid-boot (RTR bake, 2026-07-09). The deadline clears the instant the window
            # maps, and a TRUE wedge is still caught by the exec.log freeze probe above, so the
            # only cost of the long deadline is a slower give-up on a genuinely dead launch.
            self._launching_until = now + 150.0
        self._ds_overlay = False
        self._ds_paused = False
        self._ds_repause_at = 0.0
        self._ds_soft_burst = False
        self._ra_shader_cur = None   # re-resolve shaderset for the new game's system
        self._ra_overlay_cur = None  # ...and its overlayset (FX browser current-marks)
        self._ra_filter_cur = None   # ...and its videofilter (SIGNAL chips)
        self._fx_cat = None          # FX browser re-opens on the category holding the value
        self._fx_game_scope = False  # every launch starts on system scope (never sticky)
        if self._fx_menu_sys:        # game starting while the menu FX page is up: drop the
            self._fx_menu_sys = None  # menu scope so in-game FX reads the RUNNING system
            self.view = "settings"
        self._mode_tap_at = 0.0
        self._fn_down = False
        self._quit_chord_at = 0.0
        self._dss_target = None
        self._dss_hot = None
        self._ppst_target = None
        self._ppst_hot = None
        self._ppst_scratch_mtime = None
        self._quit_arm_at = 0.0
        self._quit_closing_at = 0.0
        self._quit_kill_at = 0.0
        self._reset_shelf()
        if self._sa_layout == "span":
            # DS only: compositor touch stays ENABLED (it IS the DS touchscreen) + FUNCTION must
            # not open DraStic's native menu (it's our overlay chord)
            self._assert_drastic_cfg()
        elif self._sa_layout == "dual":
            # 3DS (azahar): the BOTTOM screen IS a touchscreen, so compositor touch stays ENABLED
            # (placement maps it to DSI-1). No DraStic cfg / DS overlay / FUNCTION chord here.
            pass
        else:
            # RA and PSP-top: the game owns DSI-2, catalog on DSI-1 -> bottom taps must never
            # steal the game's focus (lesson 42). PSP has no DS touchscreen, so disable it too.
            self._set_sway_touch(False)
        # ra_proxy + state poller + achievements page (lesson 46). For DS the proxy runs
        # --standalone (active login, account view); for RA it's the MITM. Both light the chip.
        self._ensure_cheevos()
        self._begin_fade()                # crossfade grid -> LAUNCHING card
        # top-screen parity: tell the splash to react NOW (LAUNCHING treatment), in lockstep.
        # hold rides along so the splash's banner deadline matches OUR failure deadline (8s,
        # or 20s for dual-window 3DS) instead of a hardcoded 20s that outlives a failed launch.
        self._send({"ev": "launching", "sys": self.cur_sys.name if self.cur_sys else "",
                    "name": g.name, "rom": g.rom,
                    "hold": max(1.0, self._launching_until - now)})
        self._hold_launch_visual()        # OUR launch art owns BOTH panels; RA boots hidden+paused
        if self._haptic:
            self._haptic.play("launch")
        self._held.clear()                # a held dpad must not auto-repeat into the game
        self._nav_reps = 0
        self._qs_until = 0.0
        if self._gamepad:
            self._gamepad.ungrab()
        if stale_es:
            # don't POST into a wedged ES -> heal in place (restart essway, hold launch art, then
            # re-POST g on the fresh ES). The user never sees a fake launch or a menu bounce.
            print(f"[catalog] pre-launch: ES reports a stale game -> in-place heal before {g.name}",
                  file=sys.stderr, flush=True)
            self._recover_wedge_inplace(g, now)
            return
        ok = self._es_launch(g.rom)
        print(f"[catalog] launch {'OK' if ok else 'FAIL'}: {g.name} -> {g.rom}",
              file=sys.stderr, flush=True)
        if not ok:
            self._game_running = False
            self._now_playing = None
            self._launching_until = 0.0
            if self._gamepad:
                self._gamepad.grab()
            # correct the TOP splash too: it already got the "launching" event, and its only
            # clear paths are "started"/"wake" -- without this, the bottom snaps back to the
            # grid while the top holds a stale LAUNCHING banner for the full 8-20s hold.
            if self.view == "games" and 0 <= self.sel < len(self.games):
                self._emit_game(self.games[self.sel], wake=True)
            elif self.view == "systems" and 0 <= self.sel < len(self.systems):
                self._emit_system(self.systems[self.sel], wake=True)
            else:
                self._send({"ev": "wake"})

    def _es_launch(self, rom):
        """POST the absolute ROM path to ES's launch IPC (127.0.0.1:1234/launch)."""
        body = rom.encode("utf-8")
        try:
            conn = http.client.HTTPConnection("127.0.0.1", 1234, timeout=4)
            conn.request("POST", "/launch", body=body,
                         headers={"Content-Type": "text/plain",
                                  "Content-Length": str(len(body))})
            resp = conn.getresponse()
            resp.read()
            conn.close()
            return 200 <= resp.status < 300
        except Exception as e:
            print(f"[catalog] launch error: {e}", file=sys.stderr, flush=True)
            return False

    def _running_game_active(self):
        """True/False if ES reports a game running, or None if the query failed."""
        try:
            conn = http.client.HTTPConnection("127.0.0.1", 1234, timeout=1)
            conn.request("GET", "/runningGame")
            body = conn.getresponse().read().decode("utf-8", "replace")
            conn.close()
        except Exception:
            return None
        return "NO GAME RUNNING" not in body

    def _fetch_running_info(self):
        """ES /runningGame JSON for the active game (name/path/systemName/gametime...)."""
        try:
            conn = http.client.HTTPConnection("127.0.0.1", 1234, timeout=1)
            conn.request("GET", "/runningGame")
            info = json.loads(conn.getresponse().read().decode("utf-8", "replace"))
            conn.close()
            return info if isinstance(info, dict) else {}
        except Exception:
            return {}

    def _adopt_running_game(self):
        """Resolve the game ES says is running into our library objects (used when the
        catalog starts while a game is already up - e.g. a mid-game catalog restart)."""
        info = self._fetch_running_info()
        self._game_info = info
        rom = info.get("path") or ""
        sysname = info.get("systemName") or ""
        self._resolve_standalone(sysname)
        self._ds_overlay = False
        self._ds_resume()             # heal a STOP stranded by a crashed prior catalog instance
        if not rom:
            return
        for s in self.systems:
            if s.name == sysname:
                self.cur_sys = s
                self.games = s.games()
                self.view = "games"
                for i, g in enumerate(self.games):
                    if g.rom == rom:
                        self._now_playing = g
                        self._launching_name = g.name
                        self.sel = i
                        break
                break
        print(f"[catalog] adopted running game: {info.get('name')} ({sysname})",
              file=sys.stderr, flush=True)

    def _poll_running_game(self, now):
        """Belt-and-suspenders backstop to the sway watcher: poll ES /runningGame so we still
        recover if a window event is missed. Game-end is only accepted AFTER the game was
        confirmed running once (debounces the launch-startup gap that looked like an instant end
        and stole the pad back). Also recovers from a SILENT launch failure (POST 200 but no game
        ever appeared): if nothing confirms by the time the LAUNCHING overlay expires, bail."""
        if not self._game_running or now < self._rg_poll_at:
            return
        self._rg_poll_at = now + 1.0
        active = self._running_game_active()
        if active is None:
            return
        if active and self._quit_kill_at and now >= self._quit_kill_at:
            # RA's clean netcmd QUIT didn't close it in time -> the killgame sledgehammer steps in.
            print("[catalog] RA netcmd QUIT did not close the game -> killgame fallback",
                  file=sys.stderr, flush=True)
            self._quit_kill_at = 0.0
            self._spawn_killgame()
        if active:
            self._game_confirmed = True
            self._game_end_strikes = 0
            self._wedge_recovered_rom = None  # a real launch succeeded -> clear the wedge loop-guard
            self._wedge_check_at = 0.0        # confirmed running -> definitively not a wedge
            self._launching_until = 0.0      # running -> launch didn't fail (LAUNCHING display holds
            if not self._ra_placed:          # until _ra_started). watcher missed the map -> place now
                if self._standalone:
                    if self._sa_layout == "port":
                        # port window app_id is discovered inside _place_game_sa_top; it no-ops
                        # until the window actually maps, so just call it each poll.
                        self._place_game_sa_top()
                    elif self._sway_app_exists(self._sa_app):   # only once the window EXISTS
                        if self._sa_layout == "span":
                            self._place_game_span()
                        elif self._sa_layout == "dual":
                            self._place_game_dual()
                        else:
                            self._place_game_sa_top()
                else:
                    self._place_game_top()
            elif not self._ra_started and not self._standalone:
                # still booting: keep OUR launch art on top through RA's self-fullscreen race.
                # (After the reveal we STOP - the game owns DSI-2 and must not be re-covered.)
                self._hold_launch_visual()
            # (revealed + playing: focus is kept by the dedicated _keep_game_focused keeper)
        elif self._game_confirmed:
            self._game_end_strikes += 1
            if self._game_end_strikes >= 3:  # 3 consecutive "no game" polls -> real end (backstop)
                self._end_game("poll")
        else:
            # not confirmed yet -> two failure modes while we wait:
            #   (1) ES WEDGE: it accepted /launch but never spawned runemu (exec.log FROZEN). A real
            #       slow boot advances exec.log within ~1s, so a frozen log past the ~4s probe is a
            #       true wedge -> heal IN PLACE (restart essway + re-POST, NO menu bounce).
            #   (2) real launch failure: the 8s deadline elapsed AND runemu DID run but no game ever
            #       appeared -> give up to the menu.
            wedged = (self._now_playing is not None and self._heal_repost_at == 0.0
                      and self._execlog_mtime() == self._launch_execmtime)
            if wedged and self._wedge_check_at and now > self._wedge_check_at:
                self._recover_wedge_inplace(self._now_playing, now)
            elif self._launching_until and now > self._launching_until:
                if wedged:
                    self._recover_wedge_inplace(self._now_playing, now)
                else:
                    self._end_game("launch-timeout")  # runemu ran but no game -> real failure

    def _hold_launch_visual(self):
        """BOOT LAYOUT (roadmap #2 - own the TOP through the boot): OUR launch visual owns BOTH
        panels while the game loads HIDDEN. Catalog = fullscreen + FOCUSED on DSI-1 (the LAUNCHING
        card); splash = fullscreen on DSI-2 (per-console launch art) COVERING RetroArch. RA is left
        UNFOCUSED on purpose -> it loads its ROM but stays PAUSED (pause_nonactive) the whole boot,
        so 'the game doesn't start until it's shown + unpaused' (the reveal, see _mark_started).
        Verified live 2026-06-10: RA reaches GET_STATUS content-loaded while hidden+unfocused, so the
        ready signal still fires; RA self-fullscreens on map (we yank the slot back to the splash
        here) and can't be focused-behind-a-fullscreen (sway tiles them) - so the FOCUSED window must
        sit on the OTHER output (the catalog on DSI-1), which is why we focus the catalog, not RA."""
        self._sway('[app_id="lowerdeck-catalog"] fullscreen enable')
        self._sway('[app_id="lowerdeck-menu"] fullscreen enable')   # launch art on TOP, over hidden RA
        self._sway('[app_id="lowerdeck-catalog"] focus')            # RA stays unfocused -> paused

    def _place_game_top(self):
        """RA's WINDOW just mapped (a few seconds after launch, with content already loadable behind
        our launch art). DON'T reveal it yet - just HOLD the boot layout (_hold_launch_visual): our
        launch art covers the hidden, paused RA on DSI-2; the catalog keeps DSI-1. Re-asserted each
        poll too (see _poll_running_game) to win RA's self-fullscreen race. The reveal + now-playing
        switch + session timer all fire later, together, at the real ready moment (_mark_started)."""
        if self._ra_started:          # already revealed -> NEVER re-hide (defense vs a late RA 'new')
            return
        self._hold_launch_visual()
        if not self._ra_placed:
            self._ra_placed_at = time.monotonic()
            print("[catalog] RA window mapped -> HIDDEN behind launch art; HOLDING until reveal",
                  file=sys.stderr, flush=True)
        self._ra_placed = True

    def _place_game_span(self):
        """A STANDALONE dual-screen emulator window mapped (DraStic = ONE ~1280x480 window,
        both DS screens side-by-side). It must SPAN both panels: float it at layout (0,0) so
        its LEFT half lands on DSI-2 (TOP panel, layout x 0..640) and its RIGHT half on DSI-1
        (BOTTOM, x 640..1280) - then drop OUR fullscreen covers (catalog + splash revert to
        tiled UNDER the floating game). No RA dance: shown = started. NEVER fullscreen this
        window - fullscreen pins it to ONE output and kills the span."""
        if self._ra_started:          # late/duplicate 'new' must not re-run the placement
            return
        self._sway('[app_id="drastic"] floating enable')
        self._sway('[app_id="drastic"] border none')   # else a 25px sway titlebar squeezes it
        self._sway('[app_id="drastic"] resize set 1280 480')
        self._sway('[app_id="drastic"] move absolute position 0 0')
        # touch -> the DS BOTTOM screen = the window's RIGHT half = DSI-1's layout rect
        # (the config's old `map_to_output DSI-2` predates the output re-arrangement; this
        # direct command runs after that for_window rule fires, so it wins)
        # FIX 2026-06-26: route DS touch to DSI-2 + keep Sway touch ENABLED so wl_touch
        # reaches DraStic with Sway's correct (book-mode-aware) mapping. DSI-1 sent bottom
        # taps to the catalog surface (starved DraStic -> dead/rotated touch); the rgstic
        # raw-evdev shim was a workaround for that and is now dropped. Matches stock ROCKNIX
        # (verified live 2026-06-26: book-mode touch correct, no catalog steal, RA intact).
        self._sway(f'input {GOODIX_SWAY_ID} events enabled')
        self._sway(f'input {GOODIX_SWAY_ID} map_to_output DSI-2')
        if not self._ra_placed:
            self._ra_placed_at = time.monotonic()
            print("[catalog] standalone window mapped -> floated to span; holding covers to settle",
                  file=sys.stderr, flush=True)
        self._ra_placed = True
        # GRACEFUL REVEAL (2026-07-11): do NOT drop the covers or focus here. resize/move
        # above are only wayland CONFIGURE requests -- DraStic hasn't committed a 1280x480
        # buffer yet, so an instant reveal showed its old-size surface at (0,0): bottom
        # panel black + right of the top panel black, then a visible snap into place.
        # Hold our launch art one settle beat instead; _tick_span_reveal drops the covers.
        if not self._span_reveal_at:
            self._span_reveal_at = time.monotonic() + self.SPAN_SETTLE_SEC

    SPAN_SETTLE_SEC = 0.45   # configure->commit beat: old-size buffer gone before the glass shows

    def _tick_span_reveal(self, now):
        """Deferred second half of _place_game_span: after the settle beat, drop OUR covers
        and reveal the (already fully sized+placed) span window in one clean transition."""
        if not self._span_reveal_at or now < self._span_reveal_at:
            return
        self._span_reveal_at = 0.0
        if not self._game_running or self._ra_started:   # died mid-hold / already revealed
            return
        self._sway('[app_id="lowerdeck-menu"] fullscreen disable')
        self._sway('[app_id="lowerdeck-catalog"] fullscreen disable')
        self._mark_started("span-settled")               # focuses the span window (standalone path)

    def _discover_port_window(self):
        """Return the app_id of the LIVE PortMaster-port window: the first mapped toplevel whose
        app_id is real and is NOT catalog/system chrome. A port's runtime decides its app_id
        (libretro -> com.libretro.RetroArch; native SDL/Godot/Love2D/box64/Westonpack/Machismo ->
        its OWN id), so we DISCOVER it rather than assume RetroArch. '' until such a window exists.
        THIS is what lets any port -- present or future -- reveal like Cave Story with zero per-port
        config: we reveal whatever window the port actually opened."""
        try:
            out = subprocess.run(["swaymsg", "-t", "get_tree", "-r"], timeout=2,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
            tree = json.loads(out or b"{}")
        except Exception as e:
            print(f"[catalog] port-window discovery failed: {e}", file=sys.stderr, flush=True)
            return ""
        found = []
        def walk(n):
            a = n.get("app_id")
            if a and a not in self._CHROME_APP_IDS and not a.startswith("lowerdeck"):
                found.append(a)
            for c in n.get("nodes", []) + n.get("floating_nodes", []):
                walk(c)
        walk(tree)
        return found[0] if found else ""

    def _place_game_sa_top(self):
        """A STANDALONE single-screen game window mapped (PPSSPP, or ANY PortMaster port). Unlike
        DraStic it does NOT span - it plays fullscreen on the TOP panel (DSI-2), exactly like an RA
        game, but there is NO RetroArch GET_STATUS handshake (shown == started). So reveal it ONCE
        the instant the window maps: drop OUR launch covers, then fullscreen+focus it on DSI-2. The
        splash reverts to tiled UNDER it; the catalog keeps DSI-1.

        For the 'port' layout the window app_id is not known ahead of time (native ports aren't
        RetroArch), so DISCOVER it here. This single self-discovering reveal is reached by every
        path -- the watcher 'ra' event (libretro ports), the watcher dyn_app 'sa' event (native
        ports), and the /runningGame poll backstop -- so all ports converge on the same reveal."""
        if self._ra_started:          # late/duplicate 'new' (warm relaunch) must not re-cover it
            return
        if self._sa_layout == "port" and not self._sa_app:
            self._sa_app = self._discover_port_window()
            if self._sa_app and self._watcher:
                self._watcher.dyn_app = self._sa_app   # arm fast map/close detection for this window
        if not self._sa_app:
            return                    # window not mapped yet -> let the next poll/event retry
        self._sway('[app_id="lowerdeck-menu"] fullscreen disable')
        self._sway('[app_id="lowerdeck-catalog"] fullscreen disable')
        self._sway(f'{self._sa_selector()} move container to output DSI-2, fullscreen enable, focus')
        if not self._ra_placed:
            self._ra_placed_at = time.monotonic()
            print(f"[catalog] standalone-top window mapped -> revealed fullscreen on DSI-2 ({self._sa_app})",
                  file=sys.stderr, flush=True)
        self._ra_placed = True
        self._mark_started("standalone-top-map")

    def _azahar_windows(self):
        """[(con_id, is_secondary)] for every mapped azahar window (3DS), via the sway tree. Both
        windows share the app_id; the BOTTOM-screen window's title contains 'Secondary Window'."""
        try:
            out = subprocess.run(["swaymsg", "-t", "get_tree", "-r"], timeout=2,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
            tree = json.loads(out or b"{}")
        except Exception as e:
            print(f"[catalog] azahar tree query failed: {e}", file=sys.stderr, flush=True)
            return []
        found = []
        def walk(n):
            if n.get("app_id") == AZAHAR_APP_ID:
                found.append((n.get("id"), "secondary" in (n.get("name") or "").lower()))
            for c in n.get("nodes", []) + n.get("floating_nodes", []):
                walk(c)
        walk(tree)
        return found

    def _place_game_dual(self):
        """A STANDALONE dual-WINDOW emulator mapped (azahar 3DS, separate-windows mode): it opens
        TWO windows -- primary = top screen, secondary (title has 'Secondary') = bottom touch
        screen. Each maps 1:1 to a physical panel: primary -> DSI-2 (TOP), secondary -> DSI-1
        (BOTTOM), both FULLSCREEN. The secondary is born 0x0, so it MUST be explicitly fullscreened
        or the bottom panel stays blank (this was the bug). Drop OUR launch covers so the game
        shows; map compositor touch to DSI-1 (the bottom touchscreen). No RA dance: shown ==
        started. Idempotent -- re-run as each of the two windows maps; reveal once the primary is
        placed. (Verified live 2026-06-25: both 3DS screens render on their panels.)"""
        wins = self._azahar_windows()
        if not wins:
            return
        primary = None
        for cid, is_sec in wins:
            dest = "DSI-1" if is_sec else "DSI-2"
            self._sway(f'[con_id={cid}] move container to output {dest}, fullscreen enable')
            if not is_sec:
                primary = cid
        self._sway('[app_id="lowerdeck-menu"] fullscreen disable')
        self._sway('[app_id="lowerdeck-catalog"] fullscreen disable')
        self._sway(f'input {GOODIX_SWAY_ID} map_to_output DSI-1')   # bottom screen = the touchscreen
        if primary is None:
            return                        # only the secondary up so far -> wait for the primary 'new'
        self._sway(f'[con_id={primary}] focus')
        if not self._ra_placed:
            self._ra_placed_at = time.monotonic()
            print("[catalog] azahar dual windows placed -> top=DSI-2, bottom=DSI-1",
                  file=sys.stderr, flush=True)
        self._ra_placed = True
        if not self._ra_started:
            self._mark_started("azahar-dual-map")

    # ---------- DS overlay (the in-game surface, raised over DraStic on demand) ----------
    def _inject_pad(self, code, hold=0.08, release_only=False, pre_release=False, gap=0.10):
        """Drive DraStic by writing a button press into the REAL pad's event stream
        (lesson 59 - its SDL2 joystick can't tell injected from physical). MUST drop our
        exclusive overlay grab around the write: a grabbed device delivers events -
        injected included - ONLY to the grabber. release_only emits just the UP event
        (clears a modifier other readers think is still held).
        pre_release: emit a clearing UP (+ settle gap) BEFORE the press. PPSSPP's Save/Load
        State are bound to the SDL trigger AXES (L2/R2 are DIGITAL buttons the controllerdb
        maps to lefttrigger/righttrigger), so PPSSPP fires on the axis 0->max RISING EDGE.
        A stuck-high axis (a prior lost UP) eats the next press; the pre-release guarantees a
        clean edge every time. Verified 6/6 R2 save + 6/6 L2 load on RG DS 2026-07-03 (plain
        presses were ~66%). Firm hold (0.15) so PPSSPP samples the high state across frames."""
        regrab = bool(self._gamepad and self._gamepad._grabbed)
        if regrab:
            self._gamepad.ungrab_real()
        try:
            with open(_GAMEPAD_NODE, "wb", buffering=0) as f:
                def emit(t, c, v):
                    f.write(struct.pack("llHHi", 0, 0, t, c, v))
                if not release_only:
                    if pre_release:
                        emit(1, code, 0)          # clear any stuck axis
                        emit(0, 0, 0)
                        time.sleep(gap)           # let SDL/PPSSPP sample the axis-at-0 frame
                    emit(1, code, 1)
                    emit(0, 0, 0)
                    time.sleep(hold)
                emit(1, code, 0)
                emit(0, 0, 0)
        except OSError as e:
            print(f"[catalog] pad inject failed: {e}", file=sys.stderr, flush=True)
        finally:
            if regrab:
                self._gamepad.grab_real()

    def _drastic_pids(self):
        """PIDs whose /proc/PID/comm is EXACTLY 'drastic' = the emulator binary itself.
        A cmdline-substring match is too broad: start_drastic.sh, gptokeyb (-sudokill
        drastic) and runemu (--emulator=drastic) all contain the word; only the emulator's
        comm IS it (verified live: PID with argv[0] './drastic'). SIGSTOP target."""
        pids = []
        try:
            for e in os.listdir("/proc"):
                if not e.isdigit():
                    continue
                try:
                    with open(f"/proc/{e}/comm") as f:
                        if f.read().strip() == "drastic":
                            pids.append(int(e))
                except OSError:
                    continue
        except OSError:
            pass
        return pids

    def _ds_pause(self):
        """TRUE-pause the DS game: SIGSTOP the drastic process (emulation + audio halt; the
        top panel freezes on its last frame, reads as intentional). Only the catalog's overlay
        path calls this; the cleanup paths (_close_ds_overlay/_end_game/quit/adopt) always
        SIGCONT, so a STOP can never strand the game."""
        if self._ds_paused:
            return
        pids = self._drastic_pids()
        if not pids:
            return
        for pid in pids:
            try:
                os.kill(pid, signal.SIGSTOP)
            except OSError as e:
                print(f"[catalog] SIGSTOP {pid} failed: {e}", file=sys.stderr, flush=True)
        if not self._pause_began:           # session timer: start excluding this paused span
            self._pause_began = time.monotonic()
        self._ds_paused = True
        print(f"[catalog] DS game PAUSED (SIGSTOP {pids})", file=sys.stderr, flush=True)

    def _ds_resume(self):
        """Resume the DS game (SIGCONT). Idempotent + safe to call unconditionally: SIGCONT on
        a running process is a no-op, so this also HEALS a STOP stranded by a crashed prior
        catalog (called from adoption + every game-end path)."""
        pids = self._drastic_pids()
        for pid in pids:
            try:
                os.kill(pid, signal.SIGCONT)
            except OSError:
                pass
        if self._ds_paused:
            print(f"[catalog] DS game RESUMED (SIGCONT {pids})", file=sys.stderr, flush=True)
        if self._pause_began:               # session timer: accrue the paused span we just ended
            self._paused_total += time.monotonic() - self._pause_began
            self._pause_began = 0.0
        self._ds_paused = False
        self._ds_repause_at = 0.0
        self._ds_soft_burst = False

    def _toggle_ds_overlay(self):
        if not (self._standalone and self._game_running and self._ra_started):
            return
        if self._ds_overlay:
            self._close_ds_overlay()
        else:
            self._open_ds_overlay()

    def _open_ds_overlay(self):
        """Raise OUR in-game surface (now-playing + DSS shelf + guides) over the DS
        bottom screen. The game keeps running on the TOP panel. The pad is grabbed
        (overlay owns it - nothing leaks to the game) and compositor touch is disabled
        (stray taps must not hit the DS touch screen; our UI reads raw evdev)."""
        self._ds_overlay = True
        self._quit_arm_at = 0.0
        self._quit_closing_at = 0.0
        self._quit_kill_at = 0.0
        if self._gamepad:
            self._gamepad.grab_real()
        # the grab lands ON the chord's second FUNCTION press - its RELEASE never reaches
        # input_sense, which then treats every later injection as FUNCTION+<btn> (a real
        # injected R3 fired the FUNCTION+R3 screen-swap, seen on-device 2026-06-11). Clear it:
        self._inject_pad(BTN_MODE, release_only=True)
        self._set_sway_touch(False)
        self._sway('[app_id="lowerdeck-catalog"] fullscreen enable, focus')
        self._ig_last_touch = time.monotonic()
        self._dim_a = 0.0
        self._begin_fade(0.18)
        if self._haptic:
            self._haptic.play("select")
        # TRUE-pause the game while the overlay is up: the top freezes on its last frame,
        # emulation + audio halt (by design). Save/load resume briefly then re-pause; every
        # close/quit path SIGCONTs first, so the STOP can't strand the game.
        self._ds_pause()
        print("[catalog] DS overlay OPEN", file=sys.stderr, flush=True)

    def _close_ds_overlay(self):
        self._ds_resume()                     # CONT before refocus (a STOPPED game can't refocus cleanly)
        self._ds_save_wait = None             # cancel a pending save-wait re-pause (overlay is leaving)
        self._ds_overlay = False
        self._sway('[app_id="lowerdeck-catalog"] fullscreen disable')
        self._set_sway_touch(True)            # the DS touchscreen comes back
        if self._gamepad:
            self._gamepad.ungrab_real()
        self._sway('[app_id="drastic"] focus')
        if self._haptic:
            self._haptic.play("back")
        print("[catalog] DS overlay CLOSED", file=sys.stderr, flush=True)

    def _assert_drastic_cfg(self):
        """FUNCTION belongs to OUR overlay chord, not DraStic's menu: unbind
        controls_b[MENU] (1034 = SDL btn 10 = BTN_MODE). L3 (controls_a, 1035) stays
        bound as the native-menu escape hatch. DraStic can rewrite its cfg on exit,
        so re-assert before every DS launch."""
        try:
            with open(DRASTIC_CFG) as f:
                txt = f.read()
            bad = "controls_b[CONTROL_INDEX_MENU] = 1034"
            if bad in txt:
                with open(DRASTIC_CFG, "w") as f:
                    f.write(txt.replace(bad, "controls_b[CONTROL_INDEX_MENU] = 65535"))
                print("[catalog] drastic.cfg: unbound FUNCTION from the native menu",
                      file=sys.stderr, flush=True)
        except OSError as e:
            print(f"[catalog] drastic.cfg assert failed: {e}", file=sys.stderr, flush=True)

    def _dss_snap(self, png):
        """Shelf thumbnail = grim of the TOP panel (the .dss embeds a snapshot but the
        format is undocumented; a screenshot is honest). Detached - never blocks."""
        try:
            env = dict(os.environ, XDG_RUNTIME_DIR="/var/run/0-runtime-dir",
                       WAYLAND_DISPLAY="wayland-1")
            subprocess.Popen(["grim", "-o", "DSI-2", png], env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass

    def _sway_app_exists(self, app_id):
        """True when a window with this app_id is in the sway tree (poll backstop gate -
        the span placement must never run before the window actually exists)."""
        try:
            tree = json.loads(subprocess.check_output(
                ["swaymsg", "-t", "get_tree", "--raw"], timeout=2))
        except Exception:
            return False
        found = []

        def walk(n):
            if (n.get("app_id") == app_id
                    or (app_id == "dolphin" and not n.get("app_id")
                        and (n.get("name") or "").startswith("Dolphin"))):
                found.append(True)
            for c in n.get("nodes", []) + n.get("floating_nodes", []):
                walk(c)
        walk(tree)
        return bool(found)

    def _mark_started(self, why=""):
        """PHASE 1 -- THE TOP REVEAL (Brick-style 'watch it boot'). Bring the game to the FRONT +
        UNPAUSE it on the TOP screen so the user watches it boot (RA 'loading <system>' -> BIOS/boot
        animation -> game). This fires REVEAL_AT_MAP_SEC after the window maps -- NOT when the game
        is actually playable. So for RA we do NOT start the session timer or flip the BOTTOM here:
        the bottom stays on the LAUNCHING card and both the now-playing flip + the timer wait for
        the REAL first frame (_begin_play, gated on GET_STATUS content_loaded) -> 'now playing 0:00'
        lands when the game truly starts and both screens commit together (by design).
        STANDALONE (DraStic/PPSSPP/ports): no GET_STATUS handshake (shown == started), and the window
        was already placed (_place_game_span/_sa_top/_dual), so start play immediately here."""
        if self._ra_started:
            return
        boot = time.monotonic() - self._ra_placed_at if self._ra_placed_at else 0.0
        print(f"[catalog] TOP REVEAL ({why}) {boot:.1f}s after window-map -> show+unpause (watch it boot)",
              file=sys.stderr, flush=True)
        if self._standalone:
            self._sway(f'{self._sa_selector()} focus')   # span=drastic, top=ppsspp/port/dolphin
        else:
            # reveal: RA grabs the DSI-2 fullscreen slot from the splash (splash reverts to tiled,
            # hidden behind) and gets focus -> unpauses + renders its boot. One clean transition.
            self._sway('[app_id="com.libretro.RetroArch"] fullscreen enable, focus')
            print(f"[catalog] post-reveal sway: {self._sway_ra_state()}",
                  file=sys.stderr, flush=True)
        self._ra_started = True
        self._ra_started_at = time.monotonic()         # phase-2 (content_loaded) reference + FORCE cap
        npg = self._now_playing
        if self._guides and npg and self.cur_sys:      # GUIDES page: resolve for THIS game
            self._guide_stem = os.path.splitext(os.path.basename(npg.rom))[0]
            self._guides.set_game(self.cur_sys.name, self._guide_stem, npg.name)
        if self._standalone:
            # no first-frame signal -> the game is up the instant we show it: start play now.
            self._begin_play(time.monotonic(), "standalone-shown")

    def _begin_play(self, now, why=""):
        """PHASE 2 -- THE REAL GAME-START. Flip the BOTTOM (catalog) from the LAUNCHING card to
        now-playing, START the session timer (shows 0:00 then ticks), and tell the TOP to drop its
        launch banner -- all together, so both screens 'start doing stuff' at the moment the game
        actually begins (by design). For RA this is gated on GET_STATUS content_loaded (the first real
        frame, in _poll_ra_status); standalone calls it at reveal. Idempotent. Records the wall-clock
        start for the per-game playtime history (logged on game-end)."""
        if self._bottom_playing:
            return
        self._bottom_playing = True
        self._play_started = now
        self._play_started_epoch = time.time()         # wall-clock for the per-game history log
        self._paused_total = 0.0                        # fresh session -> reset the paused-time accumulator
        self._pause_began = 0.0
        self._game_info = self._fetch_running_info()    # ES metadata (gametime -> 'Xh Ym played')
        self._ig_last_touch = now                       # play-start resets the idle-dim clock
        self._dim_a = 0.0
        self._begin_fade(0.22)                          # bottom: LAUNCHING card -> now-playing (crossfade)
        self._send({"ev": "started"})                   # top: drop the launch banner, in lockstep
        print(f"[catalog] PLAY START ({why}) -> bottom now-playing + timer 0:00 (both screens together)",
              file=sys.stderr, flush=True)

    def _poll_ra_status(self, now):
        """Two-phase RA launch (Brick-style boot on top + honest now-playing on bottom):
        PHASE 1 (top reveal): REVEAL_AT_MAP_SEC after the window maps, reveal RA on the TOP so the
        user WATCHES it boot (loading -> BIOS/boot animation -> game). Does NOT start the timer or
        flip the bottom -- the game isn't really playing yet.
        PHASE 2 (play start): once RA reports its first real frame (GET_STATUS content_loaded -- the
        true game-start), flip the BOTTOM to now-playing + start the session timer via _begin_play,
        so 'now playing 0:00' lands exactly when the game actually starts and both screens move
        together. content_loaded gates ONLY the bottom/timer now -- never the top reveal (which is
        purely the REVEAL_AT_MAP_SEC timer). FORCE_PLAY_SEC caps phase 2 so a core that never answers
        still flips the bottom. Standalone/ports have no GET_STATUS -> they start play at reveal (in
        _mark_started). On a WARM relaunch content_loaded can be ~instant, but phase 2 only runs after
        the phase-1 reveal (>= REVEAL_AT_MAP_SEC), so the bottom never flips before the top is up."""
        FORCE_PLAY_SEC = 12.0
        if not self._game_running or self._standalone or now < self._ra_status_at:
            return
        if not self._ra_started:
            # PHASE 1: timed top reveal (watch it boot). Needs the window mapped (_ra_placed).
            self._ra_status_at = now + 0.10
            if self._ra_placed and now >= self._ra_placed_at + self.REVEAL_AT_MAP_SEC:
                self._mark_started("map-timer")
            return
        # PHASE 2: flip bottom + start timer at the real first frame (or the cap).
        if self._bottom_playing:
            return
        self._ra_status_at = now + 0.30
        # split request/reply across ticks: the old content_loaded() blocked in recvfrom
        # for the full 0.25s socket timeout on every poll while the core was booting (RA
        # sends NO reply until content is live) -- the UI spent ~83% of every RA boot
        # frozen. Drain last tick's reply non-blocking, fire the next request; same
        # signal, zero stall.
        loaded = None
        if self._ra:
            st = self._ra.poll_status_reply()
            if st is not None:
                loaded = st[0] in ("PLAYING", "PAUSED")
            self._ra.status_request()
        if loaded is True:
            self._begin_play(now, "content-loaded")
        elif now >= self._ra_started_at + FORCE_PLAY_SEC:
            self._begin_play(now, "force-cap")

    def _keep_game_focused(self, now):
        """While a REVEALED game runs, re-assert RA focus every ~0.5s so it stays UNPAUSED. RA pauses
        the instant it loses focus (pause_nonactive); focus is stolen by a fast warm-relaunch race or
        by a bottom-screen TOUCH (a Wayland touch focuses the catalog surface even though we read touch
        via raw evdev). Cheap (one swaymsg, a no-op when RA is already focused), snappy recovery.
        NOTE: this means the bottom can't hold focus DURING a game yet - fine while now-playing is
        passive; revisit when the in-game bottom UI needs its own touches (savestate shelf etc.)."""
        if not (self._game_running and self._ra_started) or now < self._game_focus_at:
            return
        self._game_focus_at = now + 0.5
        if self._standalone:
            if self._sa_app == "ppsspp":
                # PSP is a top-screen-only game: just HOLD its focus so SDL keeps delivering
                # pad input (incl. our injected save/load triggers). The bottom catalog reads
                # touch via raw evdev (compositor touch disabled for the game's life), so it
                # needs no Wayland focus -> safe to keep ppsspp focused. WITHOUT this, the top
                # splash (lowerdeck-menu, same DSI-2 output) intermittently steals focus and the
                # injected Save/Load State is dropped ~half the time (see _ppsspp_inject_state).
                self._sway_bg('[app_id="ppsspp"] focus')
                return
            # re-assert the SPAN geometry + focus (NEVER fullscreen - it would un-span).
            # The placement's float/resize/move burst can race the just-floated window's
            # own geometry (seen live: settled at 638,-25); this self-heals within 0.5s.
            # All keep-alive asserts ride the _sway_bg worker: they repeat every 0.5s for the
            # whole session, so a blocking form here was a metronome of render-thread stalls.
            self._sway_bg('[app_id="drastic"] move absolute position 0 0')
            if self._ds_overlay and (self._ds_save_wait is not None
                                     or (self._ds_repause_at and not self._ds_soft_burst)):
                # a save/load inject is IN FLIGHT: DraStic must HOLD focus or SDL drops the
                # injected joystick button (background-joystick off) -> the save never lands.
                # _tick_ingame restores the catalog's focus/fullscreen when it re-pauses.
                self._sway_bg('[app_id="drastic"] focus')
            elif self._ds_overlay:
                # overlay idle: hold OUR surface front (focusing drastic knocks the catalog's
                # fullscreen off, lesson 35 family).
                self._sway_bg('[app_id="lowerdeck-catalog"] fullscreen enable')
            else:
                self._sway_bg('[app_id="drastic"] focus')
            return
        # fullscreen+focus (NOT focus alone): if the reveal didn't fully take and RA is still HIDDEN
        # behind the splash, plain focus only tiles them side-by-side - fullscreen brings it to front.
        self._sway_bg('[app_id="com.libretro.RetroArch"] fullscreen enable, focus')

    # ---------- in-game savestate shelf (bottom touch surface while the game runs) ----------
    def _reset_shelf(self):
        self._save_dir = None
        self._shelf = []
        self._shelf_refresh_at = 0.0
        self._shelf_armed = None
        self._shelf_flash = {}
        self._ra_slot = 0             # RA's state_slot resets to 0 on every fresh RA instance
        self._shelf_sc.reset()
        self._gest = None
        # home page = NOW PLAYING (index 1 when the DISPLAY page sits to its left)
        self._ig_page = self._page_kinds().index("np")
        self._igs_mode = "root"       # SETTINGS page re-opens at its category root
        self._igs_root_sc.reset()
        self._page_pos = float(self._ig_page)
        self._qa_flash = {}
        self._toasts = []
        self._known_unlocks = None
        self._cheevo_at = 0.0
        self._shelf_menu = None
        self._ig_last_touch = time.monotonic()
        self._dim_a = 0.0
        self._game_info = {}

    def _ppsspp_state_slot(self):
        """PPSSPP's current save slot (ppsspp.ini [General] StateSlot). Read once per
        session when the shelf builds -- its pause menu can move the slot live, but
        the shelf pins the launch-time slot as the hot file (DraStic hot-slot rule)."""
        try:
            with open(PPSSPP_INI_PATH, encoding="utf-8") as f:
                for line in f:
                    if line.strip().startswith("StateSlot"):
                        return int(line.split("=", 1)[1].strip())
        except (OSError, ValueError, IndexError):
            pass
        return 0

    def _tick_shelf(self, now):
        """Maintain the shelf while in-game: resolve the savestate dir from RA's own config,
        stat the slot files each second (thumbnails appear as RA writes the .png next to the
        .state), expire the armed/flash treatments. Cheap: 8 stats/sec at most.
        STANDALONE (DraStic): the shelf is DSS-backed - CONTINUE = the hot slot-0 .dss
        (the only slot its save/load keys touch) and SLOT 1-3 are OUR file copies of it
        (save = inject R2, then copy the fresh _0.dss; load = copy back, inject L2).
        Thumbnails = grim of the top panel at save time."""
        if (not (self._game_running and self._ra_started)
                or now < self._shelf_refresh_at):
            return
        self._shelf_refresh_at = now + 1.0
        if self._shelf_armed and now > self._shelf_armed[1]:
            self._shelf_armed = None
        for slot in [s for s, (_, until) in list(self._shelf_flash.items()) if now > until]:
            self._shelf_flash.pop(slot, None)
        g = self._now_playing
        if not g:
            return
        if self._standalone and self._sa_app == "ppsspp":
            # PPSSPP savestate shelf -- FULLY DECOUPLED slots (decided 2026-07-03).
            # PPSSPP can only ever save/load its ONE live StateSlot file (the "scratch",
            # <stem>_<StateSlot>.ppst + .jpg). So EVERY shelf card is an INDEPENDENT COPY:
            #   CONTINUE -> <stem>_ld0.ppst   (auto-written on quit; manual saves never touch it)
            #   SLOT 1-3 -> <stem>_ld1..3.ppst
            # Save = inject R2 (PPSSPP writes the scratch) then copy scratch -> the armed card.
            # Load = copy the card -> scratch, then inject L2. The scratch is never shown, so its
            # churn is invisible and no card can clobber another (the old bug: SLOT-1 save also
            # wrote CONTINUE because CONTINUE *was* the scratch).
            stem = os.path.splitext(os.path.basename(g.rom))[0]
            if not self._shelf:
                slot = self._ppsspp_state_slot()
                self._ppst_hot = os.path.join(PPST_DIR, f"{stem}_{slot}.ppst")   # hidden scratch
                for i in (0, 1, 2, 3):
                    base = os.path.join(PPST_DIR, f"{stem}_ld{i}")
                    self._shelf.append({"slot": -1 if i == 0 else i,
                                        "label": "CONTINUE" if i == 0 else f"SLOT {i}",
                                        "path": base + ".ppst", "png": base + ".jpg",
                                        "mtime": None, "pending_until": 0.0})
                # seed CONTINUE from any existing PPSSPP progress so it isn't blank on first open
                cont = self._shelf[0]
                if not os.path.exists(cont["path"]) and os.path.exists(self._ppst_hot):
                    try:
                        shutil.copy2(self._ppst_hot, cont["path"])
                        sp = os.path.splitext(self._ppst_hot)[0] + ".jpg"
                        if os.path.exists(sp):
                            shutil.copy2(sp, cont["png"])
                    except OSError as e:
                        print(f"[catalog] ppsspp CONTINUE seed failed: {e}", file=sys.stderr, flush=True)
                try:
                    self._ppst_scratch_mtime = os.path.getmtime(self._ppst_hot)
                except OSError:
                    self._ppst_scratch_mtime = None
                content = len(self._shelf) * SHELF_CARD_W + (len(self._shelf) - 1) * SHELF_GAP
                self._shelf_sc.set_max(max(0, content - (self.W - 2 * SHELF_PAD)))
                print(f"[catalog] ppsspp shelf: scratch={self._ppst_hot}", file=sys.stderr, flush=True)
            # a PPSSPP save landed in the scratch -> copy the fresh pair into the armed card
            try:
                sm = os.path.getmtime(self._ppst_hot)
            except OSError:
                sm = None
            if sm != self._ppst_scratch_mtime:
                self._ppst_scratch_mtime = sm
                t = self._ppst_target
                if t is not None and sm is not None:
                    try:
                        shutil.copy2(self._ppst_hot, t["path"])
                        sp = os.path.splitext(self._ppst_hot)[0] + ".jpg"
                        if os.path.exists(sp):
                            shutil.copy2(sp, t["png"])
                    except OSError as e:
                        print(f"[catalog] ppst slot copy failed: {e}", file=sys.stderr, flush=True)
                    self._ppst_target = None
            # refresh each card's display mtime + thumbnail stamp
            for s2 in self._shelf:
                try:
                    m = os.path.getmtime(s2["path"])
                except OSError:
                    m = None
                try:    # PPSSPP writes the .jpg a beat after the .ppst -- stamp it per tick
                    s2["png_stamp"] = os.path.getmtime(s2["png"])
                except OSError:
                    s2["png_stamp"] = None
                if m != s2["mtime"]:
                    if s2["pending_until"] and m is not None:
                        self._shelf_flash[s2["slot"]] = ("SAVED", now + 1.5)
                    s2["mtime"] = m
                    s2["pending_until"] = 0.0
            return
        if self._standalone:
            stem = os.path.splitext(os.path.basename(g.rom))[0]
            if not self._shelf:
                self._dss_hot = os.path.join(DSS_DIR, stem + "_0.dss")
                self._shelf.append({"slot": -1, "label": "CONTINUE", "path": self._dss_hot,
                                    "png": os.path.join(DSS_DIR, stem + "_0.png"),
                                    "mtime": None, "pending_until": 0.0})
                for i in (1, 2, 3):
                    base = os.path.join(DSS_DIR, f"{stem}_ld{i}")
                    self._shelf.append({"slot": i, "label": f"SLOT {i}",
                                        "path": base + ".dss", "png": base + ".png",
                                        "mtime": None, "pending_until": 0.0})
                content = len(self._shelf) * SHELF_CARD_W + (len(self._shelf) - 1) * SHELF_GAP
                self._shelf_sc.set_max(max(0, content - (self.W - 2 * SHELF_PAD)))
            for s in self._shelf:
                try:
                    m = os.path.getmtime(s["path"])
                except OSError:
                    m = None
                try:    # thumbnail stamp: grim lands AFTER the .dss flip - stamp the png
                    s["png_stamp"] = os.path.getmtime(s["png"])
                except OSError:
                    s["png_stamp"] = None
                if m != s["mtime"]:
                    # hot slot changed (our injected save OR a physical R2). Skip the
                    # innocent initial scan (mtime None->m, nothing pending).
                    if (s["slot"] == -1 and m is not None
                            and (s["mtime"] is not None or self._dss_target is not None)):
                        self._dss_snap(s["png"])
                        t = self._dss_target
                        if t is not None:
                            try:
                                shutil.copy2(s["path"], t["path"])
                                self._dss_snap(t["png"])
                            except OSError as e:
                                print(f"[catalog] dss slot copy failed: {e}",
                                      file=sys.stderr, flush=True)
                            self._dss_target = None
                    if s["pending_until"] and m is not None:
                        self._shelf_flash[s["slot"]] = ("SAVED", now + 1.5)
                    s["mtime"] = m
                    s["pending_until"] = 0.0
            return
        if not self._save_dir and self._ra:
            self._save_dir = self._ra.get_savestate_directory()
            if self._save_dir:
                print(f"[catalog] savestate dir: {self._save_dir}", file=sys.stderr, flush=True)
        if not self._save_dir:
            return
        if not self._shelf:
            stem = os.path.splitext(os.path.basename(g.rom))[0]
            specs = [(-1, "CONTINUE")] + [(i, f"SLOT {i + 1}") for i in range(9)]
            for slot, label in specs:
                sfx = ".state.auto" if slot == -1 else (".state" if slot == 0 else f".state{slot}")
                base = os.path.join(self._save_dir, stem + sfx)
                self._shelf.append({"slot": slot, "label": label, "path": base,
                                    "png": base + ".png", "mtime": None, "pending_until": 0.0})
            content = len(self._shelf) * SHELF_CARD_W + (len(self._shelf) - 1) * SHELF_GAP
            self._shelf_sc.set_max(max(0, content - (self.W - 2 * SHELF_PAD)))
        for s in self._shelf:
            try:
                m = os.path.getmtime(s["path"])
            except OSError:
                m = None
            try:
                s["png_stamp"] = os.path.getmtime(s["png"])
            except OSError:
                s["png_stamp"] = None
            if m != s["mtime"]:
                if s["pending_until"] and m is not None:   # our save just landed on disk
                    self._shelf_flash[s["slot"]] = ("SAVED", now + 1.5)
                s["mtime"] = m
                s["pending_until"] = 0.0

    def _shelf_rects(self):
        """Card geometry: a HORIZONTAL kinetic strip (CONTINUE + 9 slots) under the info area.
        Positions move with the shelf Scroll1D offset; a partially-visible card at the right
        edge is the scroll affordance."""
        off = int(self._shelf_sc.offset)
        return [(SHELF_PAD + i * (SHELF_CARD_W + SHELF_GAP) - off, SHELF_TOP,
                 SHELF_CARD_W, SHELF_CARD_H, s) for i, s in enumerate(self._shelf)]

    def _shelf_detent(self):
        if self._haptic:
            self._haptic.play("nav")

    def _purge_broken_autosave(self, g):
        """DraStic auto-loads slot 0 at launch (global.autosave=1) - for games in
        DSS_STATE_AUDIO_BROKEN any state-load breaks SFX, and a sleep-mode autosave
        freeze-smears the whole session (both 2026-07-11 evening wedges: state saved
        08:09 in sleep mode, auto-loaded at every catalog launch). Delete the hot
        pair pre-launch so the auto-load finds nothing = always a clean cold boot.
        The quit-time auto-save recreates it; we purge again next launch."""
        if not os.path.basename(g.rom).startswith(DSS_STATE_AUDIO_BROKEN):
            return
        stem = os.path.splitext(os.path.basename(g.rom))[0]
        for ext in ("_0.dss", "_0.png"):
            p = os.path.join(DSS_DIR, stem + ext)
            try:
                os.remove(p)
                print(f"[catalog] purged autosave {p} (state-load breaks this game)",
                      file=sys.stderr, flush=True)
            except OSError:
                pass

    def _shelf_blocked(self):
        """True while the running game is one DraStic breaks on state LOAD (see
        DSS_STATE_AUDIO_BROKEN): the whole shelf is disabled - a load poisons the
        session's SFX, and a save only baits a future load. The game's own
        battery-save menu still works."""
        if not (self._standalone and self._sa_app != "ppsspp"):
            return False
        g = self._now_playing
        return bool(g and os.path.basename(g.rom).startswith(DSS_STATE_AUDIO_BROKEN))

    def _shelf_tap(self, x, y):
        """A bottom tap while in-game (raw evdev only - Sway touch is disabled, so the game
        NEVER loses focus). Empty slot = SAVE into it. Filled slot = tap to ARM (accent ring),
        tap again = LOAD (two taps so a stray touch can't wipe progress). CONTINUE (slot -1,
        RA's .state.auto autosave / DraStic's hot _0.dss) is load-only."""
        if not (self._game_running and self._ra_started):
            return
        if not self._standalone and not self._ra:
            return
        if self._shelf_blocked():
            if self._haptic:
                self._haptic.play("back")
            return                              # shelf disabled for this game (audio-break bug)
        j = getattr(self, "_shelf_job", None)
        if j is not None and j.is_alive():
            return                              # a save/load is still landing -- ignore taps
        now = time.monotonic()
        for (rx, ry, rw, rh, s) in self._shelf_rects():
            if not (rx <= x <= rx + rw and ry <= y <= ry + rh):
                continue
            armed = self._shelf_armed and self._shelf_armed[0] == s["slot"]
            if s["mtime"] is None:
                if s["slot"] == -1:
                    return                      # no autosave yet -> nothing to continue from
                self._shelf_save(s, now)
            elif armed:
                self._shelf_load(s, now)
            else:
                self._shelf_armed = (s["slot"], now + 3.0)
                if self._haptic:
                    self._haptic.play("select")
            return

    def _ra_set_slot(self, slot):
        """Move RA's state_slot to `slot` by PULSING STATE_SLOT_PLUS/MINUS against OUR mirror.
        This RA build silently IGNORES the absolute 'SET_STATE_SLOT n' netcmd (verified live
        2026-06-10: the save landed in slot 0) but the relative pulses work - slot -1 (the
        .state.auto autosave) included. The mirror starts at 0 each launch (RA default) and
        nothing else can move it: the F6/F7 slot hotkeys are keyboard-only on this device."""
        delta = slot - self._ra_slot
        for _ in range(abs(delta)):
            if delta > 0:
                self._ra.state_slot_plus()
            else:
                self._ra.state_slot_minus()
            time.sleep(0.05)
        self._ra_slot = slot

    def _shelf_slot_at(self, x, y):
        if self._shelf_blocked():
            return None                         # no card hits -> no long-press menu either
        for (rx, ry, rw, rh, s) in self._shelf_rects():
            if rx <= x <= rx + rw and ry <= y <= ry + rh:
                return s
        return None

    def _menu_zone(self, x, y):
        """Option under (x, y) on the open menu card: thumb top half = 'overwrite', bottom
        half = 'delete', label strip / outside the card = None."""
        for (rx, ry, rw, rh, s) in self._shelf_rects():
            if s["slot"] != self._shelf_menu:
                continue
            th = rh - SHELF_LABEL_H
            if rx <= x <= rx + rw and ry <= y <= ry + th:
                return "overwrite" if y < ry + th // 2 else "delete"
            return None
        return None

    def _menu_card_hit(self, x, y):
        for (rx, ry, rw, rh, s) in self._shelf_rects():
            if s["slot"] == self._shelf_menu:
                return rx <= x <= rx + rw and ry <= y <= ry + rh
        return False

    def _menu_set_hot(self, hot, now):
        """Live highlight: the option under the finger. Entering DELETE starts its
        hold-to-confirm fill clock; every zone change ticks the haptic."""
        if hot == self._menu_hot:
            return
        if hot == "delete":
            self._menu_del_t0 = now
        self._menu_del_armed = False    # leaving DELETE disarms it
        self._menu_hot = hot
        if hot and self._haptic:
            self._haptic.play("select")

    def _menu_close(self):
        self._shelf_menu = None
        self._menu_hot = None
        self._menu_hint = None
        self._menu_del_armed = False

    def _menu_commit(self, action):
        """Commit the open menu: OVERWRITE = save over the slot, DELETE = remove its files."""
        slot = self._shelf_menu
        self._menu_close()
        s = next((s0 for s0 in self._shelf if s0["slot"] == slot), None)
        if not s:
            return
        if action == "overwrite":
            self._shelf_save(s, time.monotonic())
        else:
            self._shelf_delete(s)

    def _menu_touch(self, kind, x, y):
        """Touch FSM for the open OVERWRITE/DELETE card menu (the accidental-delete guard,
        v5 redesign). 'drag' mode = the long-press finger is still down: SLIDE over an option
        for a live highlight, release on OVERWRITE commits; DELETE never fires on release -
        it only commits after the finger DWELLS on it MENU_DEL_HOLD_SEC (fill animation,
        checked in _tick_ingame). Releasing without sliding keeps the menu open in 'tap'
        mode: press an option directly (same DELETE dwell rule); a press fully outside the
        card cancels (tap-away)."""
        now = time.monotonic()
        g = self._gest
        if kind == "down":
            if not self._menu_card_hit(x, y):
                self._menu_close()                  # tap-away cancel
                return
            self._menu_mode = "tap"
            self._menu_set_hot(self._menu_zone(x, y), now)
            return
        if kind == "motion":
            if (self._menu_mode == "drag" and g
                    and max(abs(x - g["x0"]), abs(y - g["y0"])) < 14):
                return                              # origin jitter: not a slide yet
            self._menu_set_hot(self._menu_zone(x, y), now)
            return
        # release
        hot = self._menu_hot
        moved = not (g and max(abs(x - g["x0"]), abs(y - g["y0"])) < 14)
        if self._menu_mode == "drag":
            self._gest = None                       # the long-press gesture ends here
        if hot == "overwrite":
            self._menu_commit("overwrite")
        elif hot == "delete" and self._menu_del_armed:
            self._menu_commit("delete")             # armed by the hold -> release performs
        elif hot == "delete":
            # released before the fill completed -> guard holds; teach the gesture
            self._menu_hint = ("HOLD to delete", now + 1.6)
            self._menu_set_hot(None, now)
            self._menu_mode = "tap"
        elif self._menu_mode == "drag" and not moved:
            self._menu_mode = "tap"                 # plain long-press: menu stays for taps
        elif self._menu_mode == "drag":
            self._menu_close()                      # slid away and let go = cancel
        else:
            self._menu_set_hot(None, now)

    def _shelf_delete(self, s):
        for p in (s["path"], s["png"]):
            try:
                os.remove(p)
            except OSError:
                pass
        self._shelf_refresh_at = 0.0
        self._shelf_flash[s["slot"]] = ("DELETED", time.monotonic() + 1.5)
        if self._haptic:
            self._haptic.play("back")
        print(f"[catalog] shelf DELETE slot {s['slot']}", file=sys.stderr, flush=True)

    def _shelf_run(self, fn, name):
        """Run a blocking shelf primitive off the render thread: the RA slot move pulses
        with a 50ms sleep per step (up to ~0.5s) and the PPSSPP inject-verify loop retries
        up to ~2.7s -- inline they froze the whole UI per tap (latency audit 2026-07-10
        #3). One at a time: _shelf_tap ignores taps while a job is alive, and the quit
        path joins the job before killing the emulator. The existing pending_until /
        flash card states already cover the in-flight UI."""
        self._shelf_job = threading.Thread(target=fn, daemon=True, name=name)
        self._shelf_job.start()

    def _shelf_save(self, s, now):
        if self._standalone and self._sa_app == "ppsspp":
            # inject PPSSPP's Save State bind: R2 -> SDL righttrigger (controllerdb maps
            # the DIGITAL trigger b7 to the trigger AXIS) -> controls.ini "Save State =
            # 10-4010". PPSSPP writes the scratch <stem>_<slot>.ppst + .jpg itself;
            # _tick_shelf copies the fresh scratch pair into THIS card when it lands (every
            # card is an independent copy, so this never disturbs the others). pre_release =
            # clean rising edge so the trigger-axis bind fires reliably. Focus first -- SDL
            # drops joystick events to unfocused windows (the DraStic lesson).
            self._ppst_target = s
            self._shelf_run(lambda: self._ppsspp_inject_state(BTN_R2, verify=self._ppst_hot),
                            "shelf-ppst-save")
        elif self._standalone:
            # inject DraStic's quick-save (writes the hot _0.dss); _tick_shelf copies the
            # fresh hot file into this slot + grims its thumbnail when it lands
            self._dss_target = None if s["slot"] == -1 else s
            if self._ds_paused:
                # game frozen (overlay pause) -> resume so DraStic processes the save. DraStic
                # writes the .dss in a BACKGROUND thread; a blind timed re-pause can SIGSTOP it
                # mid-write and strand the save forever while the overlay stays open ("shelf SAVE
                # writes nothing", 2026-06-24). So HOLD the resume until the hot _0.dss mtime
                # actually advances, then re-freeze (serviced in _tick_ingame via _ds_save_wait).
                self._ds_resume()
                # DraStic must HOLD Wayland focus for the inject: SDL ignores joystick events
                # for an unfocused window (background-joystick off) -> the save button is dropped
                # (THE "shelf SAVE writes nothing" cause). _keep_game_focused holds it focused
                # while the save is in flight; re-pause restores the catalog's focus/fullscreen.
                self._sway('[app_id="drastic"] focus')
                try:
                    pre = os.path.getmtime(self._dss_hot) if self._dss_hot else None
                except OSError:
                    pre = None
                self._ds_save_wait = (pre, now + DS_SAVE_TIMEOUT)
                self._ds_repause_at = 0.0
            self._inject_pad(BTN_R2)
        else:
            slot = s["slot"]
            self._shelf_run(lambda: (self._ra_set_slot(slot), self._ra.save_state()),
                            "shelf-ra-save")
        s["pending_until"] = now + (DS_SAVE_TIMEOUT + 1.5 if self._standalone else 5.0)  # SAVING... until the file's mtime moves
        self._shelf_refresh_at = 0.0            # pick the new file up promptly
        if self._haptic:
            self._haptic.play("nav_sys")
        print(f"[catalog] shelf SAVE -> slot {s['slot']}", file=sys.stderr, flush=True)

    def _shelf_load(self, s, now):
        if self._standalone and self._sa_app == "ppsspp":
            # every card (CONTINUE + SLOT 1-3) is a copy -> stage it into the scratch, then
            # inject Load. Bump the scratch baseline so _tick_shelf doesn't mistake our
            # stage-copy for a fresh PPSSPP save (and wrongly re-copy it into an armed slot).
            if self._ppst_hot and os.path.exists(s["path"]):
                try:
                    shutil.copy2(s["path"], self._ppst_hot)
                    if os.path.exists(s["png"]):
                        shutil.copy2(s["png"], os.path.splitext(self._ppst_hot)[0] + ".jpg")
                    self._ppst_scratch_mtime = os.path.getmtime(self._ppst_hot)
                except OSError as e:
                    print(f"[catalog] ppst load stage failed: {e}", file=sys.stderr, flush=True)
                    return
            self._shelf_run(lambda: self._ppsspp_inject_state(BTN_L2),   # loads the scratch .ppst
                            "shelf-ppst-load")
        elif self._standalone:
            if s["slot"] != -1 and self._dss_hot:
                try:                            # stage this slot's state into the hot slot
                    shutil.copy2(s["path"], self._dss_hot)
                except OSError as e:
                    print(f"[catalog] dss load stage failed: {e}", file=sys.stderr, flush=True)
                    return
            if self._ds_paused:
                # resume so DraStic reads + renders the loaded state, then re-freeze on the
                # loaded frame (grace gives it a beat to composite before we re-pause). DraStic
                # must HOLD focus or SDL drops the injected load button (background joystick off);
                # _keep_game_focused holds it while _ds_repause_at is pending, re-pause restores us.
                self._ds_resume()
                self._sway('[app_id="drastic"] focus')
                self._ds_repause_at = now + 1.1
            self._inject_pad(BTN_L2)            # DraStic quick-load reads the hot _0.dss
        else:
            slot = s["slot"]
            self._shelf_run(lambda: (self._ra_set_slot(slot), self._ra.load_state()),
                            "shelf-ra-load")
        self._shelf_armed = None
        self._shelf_flash[s["slot"]] = ("LOADED", now + 1.5)
        if self._haptic:
            self._haptic.play("launch")
        print(f"[catalog] shelf LOAD <- slot {s['slot']}", file=sys.stderr, flush=True)

    def _focused_app(self):
        """app_id (or name) of the currently focused sway window, or None."""
        try:
            tr = json.loads(subprocess.check_output(["swaymsg", "-t", "get_tree", "--raw"], timeout=2))
        except Exception:
            return None
        res = [None]
        def walk(n):
            if n.get("focused"):
                res[0] = n.get("app_id") or n.get("name")
            for c in n.get("nodes", []) + n.get("floating_nodes", []):
                walk(c)
        walk(tr)
        return res[0]

    def _ppsspp_inject_state(self, code, verify=None):
        """Focus PPSSPP and clean-edge inject a Save/Load State trigger, RE-ASSERTING focus and
        RETRYING until it lands. SDL only delivers joystick events to the FOCUSED window; on
        this device the top-screen splash (lowerdeck-menu, same DSI-2 output) intermittently
        steals focus mid-inject, so a single inject is dropped about half the time (verified
        live -- byte-identical writes landed or not depending only on focus timing). We use a
        fresh-fd direct write (the standalone method that always lands) and, for a SAVE (verify
        = the scratch .ppst path), retry until its mtime advances; for a LOAD (verify=None) we
        inject twice (idempotent -- loading the same state twice is a no-op). Returns True if
        it landed. NOTE: blocks the loop briefly (save/load only), which is fine."""
        def _once():
            # DROP an exclusive pad grab around the write: a grabbed device delivers events --
            # injected included -- ONLY to the grabber (the catalog), never to PPSSPP. This is
            # exactly why the QUIT-BUTTON autosave (touch, pad ungrabbed) worked while the
            # FUNCTION+START CHORD autosave (pad grabbed) did not (found 2026-07-03).
            regrab = bool(self._gamepad and self._gamepad._grabbed)
            if regrab:
                self._gamepad.ungrab_real()
            try:
                for _ in range(5):                   # re-assert focus until sway confirms ppsspp
                    self._sway('[app_id="ppsspp"] focus')
                    time.sleep(0.10)
                    if self._focused_app() == "ppsspp":
                        break
                fd = os.open(_GAMEPAD_NODE, os.O_WRONLY)
                def _e(t, c, v): os.write(fd, struct.pack("llHHi", 0, 0, t, c, v))
                _e(1, code, 0); _e(0, 0, 0); time.sleep(0.10)   # clear any stuck trigger axis
                _e(1, code, 1); _e(0, 0, 0); time.sleep(0.15)   # firm press -> clean rising edge
                _e(1, code, 0); _e(0, 0, 0)                      # release
                os.close(fd)
            except OSError as e:
                print(f"[catalog] ppsspp inject write failed: {e}", file=sys.stderr, flush=True)
            finally:
                if regrab:
                    self._gamepad.grab_real()
        if verify is None:
            _once(); time.sleep(0.2); _once()        # load: idempotent double-inject
            return True
        try:
            pre = os.path.getmtime(verify)
        except OSError:
            pre = None
        for _ in range(6):
            _once()
            time.sleep(0.45)
            try:
                post = os.path.getmtime(verify)
            except OSError:
                post = None
            if post != pre:
                return True
        print("[catalog] ppsspp SAVE never landed after 6 retries", file=sys.stderr, flush=True)
        return False

    def _ppsspp_autosave_continue(self):
        """CONTINUE = a true 'resume where you left off' autosave: capture the LIVE PPSSPP
        state into the CONTINUE card (_ld0) right before killgame kills the emulator, so it
        stays independent of the manual SLOT copies (decided 2026-07-03). PPSSPP is still alive
        and focused here (touch is disabled for the game's life -> it holds Wayland focus),
        so the injected Save lands. SYNCHRONOUS + bounded: inject, wait for the scratch .ppst
        to advance, copy scratch -> CONTINUE. A miss just skips (never blocks the quit)."""
        if not (self._standalone and self._sa_app == "ppsspp" and self._shelf and self._ppst_hot):
            return
        cont = next((c for c in self._shelf if c["slot"] == -1), None)
        if not cont:
            return
        # try to capture the LIVE state (inject Save -> scratch), retrying past the quit-time
        # focus churn. If it still won't land, FALL BACK to whatever PPSSPP last wrote to the
        # scratch (the user's most recent manual save) so CONTINUE always advances to at least
        # "your last save" instead of silently skipping.
        live = self._ppsspp_inject_state(BTN_R2, verify=self._ppst_hot)
        if not live and not os.path.exists(self._ppst_hot):
            print("[catalog] ppsspp CONTINUE autosave: no live save and no prior scratch (skipped)",
                  file=sys.stderr, flush=True)
            return
        if not live:
            print("[catalog] ppsspp CONTINUE autosave: live inject did not land; using last saved scratch",
                  file=sys.stderr, flush=True)
        time.sleep(0.25)   # let PPSSPP finish the .jpg it writes just after the .ppst
        try:
            shutil.copy2(self._ppst_hot, cont["path"])
            sp = os.path.splitext(self._ppst_hot)[0] + ".jpg"
            if os.path.exists(sp):
                shutil.copy2(sp, cont["png"])
            self._ppst_scratch_mtime = os.path.getmtime(self._ppst_hot)
            print("[catalog] ppsspp CONTINUE autosaved on quit", file=sys.stderr, flush=True)
        except OSError as e:
            print(f"[catalog] ppsspp CONTINUE autosave copy failed: {e}", file=sys.stderr, flush=True)

    @staticmethod
    def _ago(mtime):
        d = max(0, int(time.time() - mtime))
        if d < 90:
            return "just now"
        if d < 3600:
            return f"{d // 60}m ago"
        if d < 86400:
            return f"{d // 3600}h ago"
        return f"{d // 86400}d ago"

    # ---------- in-game gestures (pages + shelf), ticking, device stats ----------
    def _page_kinds(self):
        """The in-game page set. RA games: NP + ACHIEVEMENTS + GUIDES. DS (DraStic) games get
        the same three - the achievements page renders the RA ACCOUNT view (profile + 'no DS
        cheevos') fed by the standalone login shim. Falls back to NP + GUIDES only if the
        achievements view never built (RAStatePoller import / shim unavailable)."""
        kinds = ("np", "guide") if (self._standalone and self._ach is None) \
            else ("np", "ach", "guide")
        # THE STANDARD (2026-07-02): EVERY game gets the SETTINGS page, sitting to the
        # LEFT of NOW PLAYING -- swipe RIGHT to reach it; ach/guides stay to the left-swipe
        # side. NOW PLAYING remains the home page (_reset_shelf homes to index("np")).
        # The page body adapts per emulator (_igs_context): DraStic gets its native cats +
        # the live Shader card; PPSSPP/Azahar their native cats; RetroArch the default set.
        kinds = ("disp",) + kinds
        if dos_surface is not None and dos_surface.available(self):
            kinds = kinds + ("kbd",)   # DOS keyboard surface (dos_surface.py)
        if poketch_view is not None and poketch_view.available(self):
            kinds = kinds + ("pkmn",)  # live Pokemon companion (poketch_view.py)
        return kinds

    def _ig_npages(self):
        return len(self._page_kinds())

    def _ig_zone(self, x, y):
        kinds = self._page_kinds()
        p = int(round(max(0.0, min(len(kinds) - 1.0, self._page_pos))))
        k = kinds[p]
        if k != "np":
            return k
        if (SHELF_TOP <= y <= SHELF_TOP + SHELF_CARD_H and self._sa_layout != "port"
                and not self._ra_hardcore):
            return "shelf"   # ports have no shelf -> taps in that band fall through to "np"
        return "np"

    def _ig_touch(self, kind, x, y):
        """In-game touch FSM (raw evdev - Sway touch is disabled so the game never loses focus).
        Zones: shelf = horizontal kinetic scroll + taps; elsewhere = page swipe (horizontal,
        axis-locked after 12px) / achievements list scroll (vertical) / plain taps (quick
        actions). The page drag writes _page_pos through live; _tick_ingame eases it after."""
        now = time.monotonic()
        if kind == "down" and self._dim_a > 160:
            # screen is idle-dimmed: this touch only WAKES - swallow the whole gesture
            # (dead-first-tap guard, the upstream lowerdeck pattern)
            self._ig_last_touch = now
            self._gest = {"swallow": True}
            return
        self._ig_last_touch = now
        if self._gest and self._gest.get("swallow"):
            if kind == "up":
                self._gest = None
            return
        if self._prompt is not None:
            # text-prompt keyboard is up (wifi password from the in-game Network page):
            # it owns every touch until done/cancelled
            if kind == "up":
                self._prompt_tap(x, y)
            return
        if self._shelf_menu is not None:
            # OVERWRITE/DELETE menu is up: it owns every touch until resolved/cancelled
            self._menu_touch(kind, x, y)
            return
        if dos_surface is not None and dos_surface.owns_touch(self, kind, x, y):
            return   # DOS PAD/BOTH surface re-emits this gesture to the game
        if kind == "down":
            zone = self._ig_zone(x, y)
            self._gest = {"x0": x, "y0": y, "x": x, "y": y, "zone": zone, "lock": None,
                          "t0": now, "lp": False}
            if zone == "shelf":
                self._shelf_sc.press(x)
            elif zone == "ach" and self._ach:
                self._ach.handle_press(x, y)
            elif zone == "guide" and not (self._guide_open
                                          and self._guide_open.get("loading")):
                if not (self._guide_find and self._guide_find.get("kbd")):
                    self._guide_active_sc().press(y)   # reader / cards / INDEX overlay
            elif zone == "disp" and self._igs_mode == "sv" and self._igsv is not None:
                self._igsv.handle_press(x, y)
            elif zone == "disp" and self._igs_mode == "root":
                self._igs_root_sc.press(y)
            elif zone == "pkmn" and poketch_view is not None:
                if poketch_view.map_grab(self, x, y):
                    # MAP page: own the WHOLE gesture as a 2D pan (both axes),
                    # so a horizontal drag pans the map instead of paging.
                    self._gest["lock"] = "pmap"
                    poketch_view.map_press(self, x, y)
                else:
                    poketch_view.scroll_press(self, y)   # AREA/LOG list scroll
            return
        g = self._gest
        if not g:
            return
        g["x"], g["y"] = x, y
        dx, dy = x - g["x0"], y - g["y0"]
        if kind == "motion":
            if g["zone"] == "shelf":
                self._shelf_sc.drag(x)
                return
            if g["lock"] is None and max(abs(dx), abs(dy)) > 12:
                if abs(dx) > abs(dy):
                    g["lock"] = "page"
                    if g["zone"] == "ach" and self._ach:
                        self._ach.cancel_drag()
                    elif g["zone"] == "guide":
                        self._guide_active_sc().cancel()
                    elif g["zone"] == "disp":
                        if self._igs_mode == "sv" and self._igsv is not None:
                            self._igsv.cancel_drag()
                        elif self._igs_mode == "root":
                            self._igs_root_sc.cancel()
                    elif g["zone"] == "pkmn" and poketch_view is not None:
                        poketch_view.scroll_cancel(self)
                else:
                    lk = g["zone"] if g["zone"] in ("ach", "guide") else "none"
                    if (g["zone"] == "disp" and self._igs_mode == "sv"
                            and self._igsv is not None):
                        lk = "disp"      # settings rows scroll like ach/guide
                    elif g["zone"] == "disp" and self._igs_mode == "root":
                        lk = "disproot"  # the root card grid scrolls too (14 cards)
                    elif (g["zone"] == "pkmn" and poketch_view is not None
                          and poketch_view.scrollable(self)):
                        lk = "pkmn"      # deck AREA/LOG lists overflow -> scroll
                    if (lk == "guide" and self._guide_find
                            and self._guide_find.get("kbd")):
                        lk = "none"          # the FIND keyboard owns its touches
                    g["lock"] = lk
            if g["lock"] == "ach" and self._ach:
                self._ach.handle_motion(x, y)
            elif g["lock"] == "guide":
                self._guide_active_sc().drag(y)
            elif g["lock"] == "disp" and self._igsv is not None:
                self._igsv.handle_motion(x, y)
            elif g["lock"] == "disproot":
                self._igs_root_sc.drag(y)
            elif g["lock"] == "pkmn" and poketch_view is not None:
                poketch_view.scroll_drag(self, y)
            elif g["lock"] == "pmap" and poketch_view is not None:
                poketch_view.map_drag(self, x, y)
            elif g["lock"] == "page":
                self._page_pos = self._drag_pos(dx)
            return
        # release
        self._gest = None
        if g["zone"] == "shelf":
            was_tap = self._shelf_sc.release()
            if was_tap and not g.get("lp"):    # a fired long-press eats its own release
                self._shelf_tap(x, y)
            return
        if g["lock"] == "page":
            if dx < -int(self.W * 0.16) and self._ig_page < self._ig_npages() - 1:
                self._set_page(self._ig_page + 1)
            elif dx > int(self.W * 0.16) and self._ig_page > 0:
                self._set_page(self._ig_page - 1)
            return                         # _tick_ingame eases _page_pos to the target
        if g["zone"] == "ach" and self._ach:
            self._ach.handle_release(x, y)
            return
        if g["zone"] == "guide":
            if g["lock"] == "guide":
                self._guide_active_sc().release()
            else:
                self._guide_active_sc().cancel()
                if g["lock"] is None:
                    self._guide_tap(x, y)
            return
        if g["zone"] == "disp":
            if self._igs_mode == "sv" and self._igsv is not None:
                self._igsv.handle_release(x, y)
            elif g["lock"] == "disproot":
                self._igs_root_sc.release()
            elif g["lock"] is None:
                self._igs_root_sc.cancel()   # pressed on down; a clean tap never scrolls
                self._igs_tap(x, y)
            return
        if g["zone"] == "kbd":
            if g["lock"] is None:
                self._kbd_tap(x, y)
            return
        if g["zone"] == "pkmn":
            if poketch_view is not None:
                if g["lock"] == "pmap":
                    poketch_view.map_release(self, x, y)   # pan-end / double-tap
                    return
                if g["lock"] == "pkmn":
                    poketch_view.scroll_release(self)
                    return
                poketch_view.scroll_cancel(self)
            if g["lock"] is None:
                self._pkmn_tap(x, y)
            return
        if g["lock"] is None and g["zone"] == "np":
            self._np_tap(x, y)

    def _drag_pos(self, dx):
        """Finger-following page position with rubber-band resistance past either end."""
        end = float(self._ig_npages() - 1)
        pos = self._ig_page - dx / float(self.W)
        if pos < 0.0:
            pos *= 0.35
        elif pos > end:
            pos = end + (pos - end) * 0.35
        return pos

    def _set_page(self, p):
        if p != self._ig_page:
            self._ig_page = p
            if self._haptic:
                self._haptic.play("nav_sys")

    def _tick_ingame(self, now, dt):
        """Per-frame in-game upkeep: shelf physics, page easing, achievements view, toasts,
        quick-action flashes, and the 10s status-strip cache (battery + CPU temp)."""
        if not self._game_running:
            return
        self._igs_root_sc.tick(dt)
        if dos_surface is not None:
            dos_surface.tick(self)
        if poketch_view is not None:
            poketch_view.tick(self)
        if now >= self._disp_next:    # 1Hz: FPS + active-shader state (drastouch-next exports)
            self._disp_next = now + 1.0
            try:
                with open("/tmp/dshook_shader") as f:
                    self._shader_cur = (f.read().strip() or "none")
            except OSError:
                self._shader_cur = None
            # FPS: freshest per-emu feed within 3s wins. The DS hook writes a plain int
            # to dshook_fps; fps_tap (RA via runemu-fps bind / PPSSPP via its launcher)
            # and the azahar Vulkan layer write "FPS:n.n". A stale file = that game is
            # not presenting right now, so the slot hides rather than lies.
            self._fps_val = None
            _best_m = 0.0
            for _fp in ("/tmp/dshook_fps", "/tmp/game_fps", "/tmp/azahar_fps"):
                try:
                    st = os.stat(_fp)
                    if time.time() - st.st_mtime > 3.0 or st.st_mtime <= _best_m:
                        continue
                    with open(_fp) as f:
                        raw = f.read().strip()
                    self._fps_val = int(round(float(raw[4:] if raw.startswith("FPS:")
                                                    else (raw or "0"))))
                    _best_m = st.st_mtime
                except (OSError, ValueError):
                    continue
        # re-pause after a save/load resume burst (only if the overlay is still up). For a SAVE we
        # HOLD the resume until the hot _0.dss write actually lands (mtime advances) so we never
        # SIGSTOP DraStic's background save mid-write and strand it (deadline-capped). LOAD keeps the
        # short _ds_repause_at timer (it only needs a beat to read + composite the loaded frame).
        if self._ds_save_wait is not None:
            pre, deadline = self._ds_save_wait
            landed = False
            if self._dss_hot:
                try:
                    landed = os.path.getmtime(self._dss_hot) != pre
                except OSError:
                    landed = False
            if landed or now >= deadline:
                self._ds_save_wait = None
                self._ds_repause_at = now + 0.3   # brief settle, then re-pause via the timer below
        if self._ds_repause_at and now >= self._ds_repause_at:
            self._ds_repause_at = 0.0
            if self._ds_overlay and self._standalone:
                self._ds_pause()
                # the save/load inject focused DraStic; hand focus + fullscreen back to the
                # overlay (a no-op after a SOFT burst -- the overlay never lost focus)
                self._sway('[app_id="lowerdeck-catalog"] fullscreen enable, focus')
                self._ds_soft_burst = False
        self._shelf_sc.tick(dt)
        if self._igsv is not None and self._igs_mode == "sv":
            self._igsv.tick(dt)
        self._guide_sc.tick(dt)
        self._toc_sc.tick(dt)
        if self._guide_open and not self._guide_open.get("loading"):
            self._guide_ensure_blocks()   # tick-time pre-render (default render target)
        g = self._gest
        # LONG-PRESS on a filled shelf card (450ms, <12px travel) -> OVERWRITE/DELETE menu
        # (Cocoon's 'Clear Slot' pattern). CONTINUE (auto) is RA-managed: no menu.
        if (g and g.get("zone") == "shelf" and not g.get("lp") and not g.get("swallow")
                and self._shelf_menu is None and now - g.get("t0", now) >= 0.45
                and abs(g["x"] - g["x0"]) < 12 and abs(g["y"] - g["y0"]) < 12):
            g["lp"] = True
            s = self._shelf_slot_at(g["x0"], g["y0"])
            if s and s["slot"] != -1:
                self._shelf_sc.cancel()
                self._shelf_armed = None
                if s["mtime"] is None:
                    self._shelf_save(s, now)        # EMPTY slot long-press = save (same as tap)
                else:
                    self._shelf_menu = s["slot"]    # filled -> OVERWRITE/DELETE menu, drag mode
                    self._menu_mode = "drag"
                    self._menu_hot = None
                    self._menu_hint = None
                    if self._haptic:
                        self._haptic.play("launch")
        # DELETE hold-to-confirm ARMING: once the finger has dwelled on DELETE long enough
        # the row ARMS (fill completes + haptic pulse + "RELEASE TO DELETE"); the commit
        # happens on RELEASE (best practice: hold = arm, release = perform - never mid-hold).
        if (self._shelf_menu is not None and self._menu_hot == "delete"
                and not self._menu_del_armed
                and now - self._menu_del_t0 >= MENU_DEL_HOLD_SEC):
            self._menu_del_armed = True
            if self._haptic:
                self._haptic.play("launch")
        if not (g and g.get("lock") == "page"):
            diff = self._ig_page - self._page_pos
            if abs(diff) < 0.003:
                self._page_pos = float(self._ig_page)
            else:
                self._page_pos += diff * min(1.0, dt * 10.0)
        # idle-dim: fade the bottom toward near-black after 25s of no touch (Cocoon's
        # now_playing dim); any touch wakes (and is swallowed - see _ig_touch).
        dim_target = float(IDLE_DIM_ALPHA) if (
            self._bottom_playing and self._shelf_menu is None
            and not self._toasts
            and self._guide_open is None    # never dim mid-read (long no-touch is NORMAL)
            and not (dos_surface is not None and dos_surface.keep_lit(self))
            and not (poketch_view is not None and poketch_view.keep_lit(self))
            and now - self._ig_last_touch > IDLE_DIM_SEC) else 0.0
        if abs(dim_target - self._dim_a) > 1:
            self._dim_a += (dim_target - self._dim_a) * min(1.0, dt * 3.0)
        else:
            self._dim_a = dim_target
        if self._ach:
            self._ach.tick(dt)
        if self._toasts and self._toasts[0]["until"] <= now:
            self._toasts.pop(0)
            if self._toasts:                # re-time the next queued toast's slide-in
                self._toasts[0]["at"] = now
                self._toasts[0]["until"] = now + 4.0
        for k in [k for k, until in self._qa_flash.items() if until < now]:
            self._qa_flash.pop(k, None)
        if now >= self._stat_at:
            self._stat_at = now + 10.0
            self._batt = self._read_battery()
            self._temp_c = self._read_temp()
            if self._ra_state:
                self._ensure_avatar(self._ra_state.get().get("user") or {})
        self._tick_cheevos(now)

    @staticmethod
    def _read_battery():
        try:
            base = "/sys/class/power_supply/battery"
            pct = int(open(base + "/capacity").read().strip())
            # plug truth = charger/online. battery/status reads "Full" at 100% even ON
            # the cable, so the old status=="Charging" test went false exactly when the
            # user could see the plug in the port (2026-07-10).
            plugged = open("/sys/class/power_supply/charger/online").read().strip() == "1"
            return pct, plugged
        except (OSError, ValueError):
            return None, False

    @staticmethod
    def _read_temp():
        try:
            return int(open("/sys/class/thermal/thermal_zone0/temp").read().strip()) / 1000.0
        except (OSError, ValueError):
            return None

    # ---------- low-battery warning (the READER for Settings > System's warning keys) ----------
    # Before 2026-07-05 system.battery.warning / .warning_threshold were persisted but nothing
    # ever read them -- the setting was a lie. This makes it real: a 20s poll in the frame loop
    # (menu AND in-game), firing the one shared OSD pill once per discharge leg.

    _BATT_WARN_DEFAULT = 15   # unset keys = warn ON at 15% (a handheld should warn out of the box)

    def _tick_battery(self, now):
        if now < self._batt_next:
            return
        self._batt_next = now + 20.0
        pct, charging = self._read_battery()
        if pct is None:
            return
        self._batt_log(pct, charging)
        if charging:
            self._batt_warned = False              # plugged in -> re-arm for the next leg
            return
        enabled, thr = self._batt_warn_cfg()
        if not enabled:
            return
        if pct <= thr and not self._batt_warned:
            self._batt_warned = True
            self._show_osd("battery", pct)
            print(f"[catalog] low-battery warning: {pct}% (threshold {thr}%)",
                  file=sys.stderr, flush=True)
        elif pct > thr + 5:
            self._batt_warned = False              # recovered clear of the line -> re-arm

    _IDLE_BATT_DEFAULT = (2, 5, 8)    # on battery: dim / screens-off / SUSPEND minutes
    _IDLE_PLUG_DEFAULT = (3, 8, 15)   # plugged in: relaxed ladder (charging continues asleep)

    def _idle_cfg(self):
        """((batt_dim, batt_off, batt_susp), (plug_dim, plug_off, plug_susp), on_charge,
        game_susp) -- raw-line read like _batt_warn_cfg. TWO ladders (2026-07-12):
        system.idle.{dim,off,susp}_min is the BATTERY ladder (the Power settings rows edit
        both ladders); plug_{dim,off,susp}_min is the PLUGGED ladder; on_charge=0 keeps its
        legacy meaning (idle never accrues on power -> plugged ladder disabled entirely);
        game_susp=0 turns off in-game idle-suspend only (menu ladder unaffected)."""
        vals = {}
        try:
            with open(syscfg.SYSTEM_CFG) as f:
                for line in f:
                    if line.startswith("system.idle."):
                        k, _, v = line.partition("=")
                        vals[k[12:].strip()] = v.strip()
        except OSError:
            pass

        def _i(key, default):
            try:
                return int(vals[key])
            except (KeyError, ValueError):
                return default

        bd, pd = self._IDLE_BATT_DEFAULT, self._IDLE_PLUG_DEFAULT
        batt = (_i("dim_min", bd[0]), _i("off_min", bd[1]), _i("susp_min", bd[2]))
        plug = (_i("plug_dim_min", pd[0]), _i("plug_off_min", pd[1]),
                _i("plug_susp_min", pd[2]))
        return (batt, plug, vals.get("on_charge", "0") in ("1", "true"),
                vals.get("game_susp", "1") not in ("0", "false"))

    def _plugged(self):
        """The charger supply's online flag -- the real 'plugged' signal (a topped-off pack
        reads status=Full, not Charging)."""
        try:
            return open("/sys/class/power_supply/charger/online").read().strip() == "1"
        except OSError:
            return self._read_battery()[1]

    def _remote_active(self, now):
        """True when remote work happened since the last poll: a wake-sentinel touch
        (/tmp/rgos-wake) or a NEW inbound SSH/sftp connection (a fresh ESTABLISHED :22 socket
        in /proc/net/tcp[6]). Cheap file reads, no subprocess. A running dlplay scrape opens
        no inbound SSH and pokes a different sentinel, so it never trips this."""
        hit = False
        try:
            m = os.path.getmtime("/tmp/rgos-wake")
        except OSError:
            m = None
        if m != self._wake_mtime:
            self._wake_mtime = m
            hit = True                 # created / touched / removed -> remote activity
        n = 0
        for tcp in ("/proc/net/tcp", "/proc/net/tcp6"):
            try:
                with open(tcp) as f:
                    next(f, None)      # header row
                    for line in f:
                        c = line.split()
                        # c[1]=local hex IP:PORT, c[3]=state; :0016=22, 01=ESTABLISHED (inbound)
                        if len(c) > 3 and c[1].endswith(":0016") and c[3] == "01":
                            n += 1
            except OSError:
                pass
        if self._ssh_n is not None and n > self._ssh_n:
            hit = True
        self._ssh_n = n
        return hit

    def _tick_idle(self, now):
        """Menu idle saver: dim after N min of no menu input, both screens off after M min.
        MENU ONLY (in-game has its own _ig_last_touch overlay dim). Skipped on the charger
        unless system.idle.on_charge=1. Wake = any menu input: the frame-level check below
        runs unthrottled so a button press restores instantly; bottom touch additionally
        rides _drain_touch's dead-first-tap wake. Remote work (SSH/scp/sentinel) also wakes
        it -- see _remote_active -- so a screen parked dark on the charger relights the moment
        a file lands or a command arrives."""
        if now >= self._wake_next:
            self._wake_next = now + 1.5
            if self._remote_active(now):
                self._menu_last_input = now   # remote activity = relight + hold awake
        if self._idle_stage > 0 and now - self._menu_last_input < 2.0:
            self._idle_wake()
            return
        if now < self._idle_next:
            return
        self._idle_next = now + 5.0
        batt, plug, on_charge, game_susp = self._idle_cfg()
        plugged = self._plugged()
        if self._game_running:
            self._tick_idle_game(now, plug[2] if plugged else batt[2],
                                 plugged and not on_charge, game_susp)
            return
        if self._top_off and self._idle_stage != 2:
            self._set_top_off(False)      # a game quit with the chip's top-off latched
            return
        if plugged and not on_charge:
            self._menu_last_input = now   # legacy on_charge=0: on power = idle never accrues
            return
        dim_min, off_min, susp_min = plug if plugged else batt
        idle = now - self._menu_last_input
        if (susp_min > 0 and idle >= susp_min * 60
                and (self._idle_stage >= 2 or off_min <= 0)):
            # STAGE 3 (2026-07-12): the rung that was missing -- actually suspend. Note
            # time.monotonic() freezes across suspend, so after an unattended wake
            # (charger blip / RTC) idle is still >= threshold and this refires as soon
            # as the 90s resume guard clears; a human wake produces input first.
            self._idle_suspend("menu", idle)
        elif off_min > 0 and self._idle_stage < 2 and idle >= off_min * 60:
            if self._idle_stage == 0:
                self._idle_dim()              # never jump to dark without the dim stage
            self._idle_stage = 2
            self._set_screen_off(True)        # bottom: touch wakes, gesture swallowed
            self._set_top_off(True)
            print("[catalog] idle saver: screens off", file=sys.stderr, flush=True)
        elif dim_min > 0 and self._idle_stage == 0 and idle >= dim_min * 60:
            self._idle_dim()
            print("[catalog] idle saver: dimmed", file=sys.stderr, flush=True)

    _IDLE_RESUME_GUARD_S = 90.0

    def _idle_suspend(self, why, idle):
        """Stage 3 -- the ladder's top rung, added 2026-07-12: REAL suspend (~0.7%/h) instead
        of sitting awake dark (3-4%/h -- battlog caught one idle evening burning 89->26).
        Rides the full sleep pipeline: suspend-magic save-state insurance, WiFi teardown,
        LED + closed-lid audio etiquette. The 90s resume guard gives a human wake time to
        produce input (which resets the idle clocks) while an unattended wake rolls back
        to sleep at the guard's edge."""
        now = time.monotonic()
        if now - self._idle_susp_ts < 30.0:
            return                            # suspend already in flight
        try:
            if time.time() - os.path.getmtime("/run/last-resume") < self._IDLE_RESUME_GUARD_S:
                return
        except OSError:
            pass
        self._idle_susp_ts = now
        print(f"[catalog] idle saver: SUSPEND ({why}, idle {idle / 60:.1f}m)",
              file=sys.stderr, flush=True)
        subprocess.Popen(["systemctl", "suspend"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _tick_idle_game(self, now, susp_min, hold, game_susp=True):
        """In-game idle -> suspend (2026-07-12). The catalog can't see pad input while a
        game owns it, so the activity clock is /run/last-input -- pwrkeyd stamps EVERY
        input node, including gptokeyb's virtual pad -- merged with the bottom-deck touch
        clock. suspend-magic saves RA state en route; DraStic rides RAM (proven through
        suspend). Cutscene-shaped risk accepted: the Switch auto-sleeps at 10m too, and
        resume is instant. game_susp=0 ("Sleep while playing" toggle) opts games out."""
        if not game_susp:
            return                    # system.idle.game_susp=0: never idle-sleep in-game
        if susp_min <= 0 or hold or not self._bottom_playing:
            return                    # launching/booting never idles out; on_charge=0 hold
        if now - self._play_started < 60:
            return
        try:
            in_age = time.time() - os.path.getmtime("/run/last-input")
        except OSError:
            return                    # no activity clock (pwrkeyd down) -> never false-fire
        idle = min(in_age, now - self._ig_last_touch)
        if idle >= susp_min * 60:
            self._idle_suspend("game", idle)

    def _idle_dim(self):
        try:
            raw = int(open("/sys/class/backlight/backlight0/brightness").read())
            mx = int(open("/sys/class/backlight/backlight0/max_brightness").read())
            self._idle_saved_pct = max(5, round(raw * 100 / mx))
        except (OSError, ValueError):
            self._idle_saved_pct = 60
        if devapply is not None:
            try:
                devapply.set_brightness(max(5, self._idle_saved_pct // 4))
            except Exception:
                pass
        self._osd_bri = None   # self-inflicted backlight change -- never pill the idle dim
        self._idle_stage = 1

    def _idle_wake(self):
        if self._idle_stage >= 2:
            if self._screen_off:
                self._set_screen_off(False)
            self._set_top_off(False)
        if self._idle_saved_pct is not None and devapply is not None:
            try:
                devapply.set_brightness(self._idle_saved_pct)
            except Exception:
                pass
            self._osd_bri = None   # restoring OUR dim is not a user change -- no pill on wake
        self._idle_saved_pct = None
        self._idle_stage = 0

    _BATTLOG = "/storage/lowerdeck/battlog.csv"

    def _batt_log(self, pct, charging):
        """20s battery history ring: epoch,pct,charging,current_avg_uA. Fuels the future
        power/chart page (~4.3k rows/day); rotated to the newest 15k rows (~3.5 days)
        every 500 appends so it can never grow unbounded."""
        try:
            cur = open("/sys/class/power_supply/battery/current_avg").read().strip()
        except OSError:
            cur = ""
        try:
            with open(self._BATTLOG, "a") as f:
                f.write(f"{int(time.time())},{pct},{1 if charging else 0},{cur}\n")
        except OSError:
            return
        self._batt_log_n += 1
        if self._batt_log_n >= 500:
            self._batt_log_n = 0
            try:
                lines = open(self._BATTLOG).readlines()
                if len(lines) > 15000:
                    open(self._BATTLOG, "w").writelines(lines[-15000:])
            except OSError:
                pass

    def _batt_warn_cfg(self):
        """(enabled, threshold%) from system.cfg -- same raw-line read as _tick_osd's volume
        poll (cheap at 0.05Hz; a syscfg snapshot per tick would be overkill)."""
        enabled, thr = True, self._BATT_WARN_DEFAULT
        try:
            with open(syscfg.SYSTEM_CFG) as f:
                for line in f:
                    if line.startswith("system.battery.warning="):
                        enabled = line.split("=", 1)[1].strip() not in ("0", "false")
                    elif line.startswith("system.battery.warning_threshold="):
                        try:
                            thr = int(line.split("=", 1)[1].strip())
                        except ValueError:
                            pass
        except OSError:
            pass
        return enabled, thr

    # ---------- RetroAchievements (ra_proxy + poller + toasts) ----------
    @staticmethod
    def _ra_not_logged_in(st):
        """True when RA is active for this game but no account is signed in -- the cue to
        prompt the user toward Settings > Achievements. 'failed' is the proxy's own verdict
        after it tried the system.cfg creds and got nothing/rejected; 'ok'/transient states
        don't nag (a missing proxy => empty st => no nag when RA is simply off)."""
        return bool(st) and st.get("login_status") == "failed"

    def _ensure_avatar(self, user):
        """Fetch the RA profile avatar ONCE per app life into BADGES_DIR (the
        achievements_view._fetch_icon pattern: daemon thread, never blocks render)."""
        url, name = user.get("avatar_url"), user.get("name")
        if not url or not name or self._avatar_fetching or self._avatar_path:
            return
        path = os.path.join(BADGES_DIR, f"avatar-{name}.png")
        if os.path.exists(path):
            self._avatar_path = path
            return
        self._avatar_fetching = True

        def _dl():
            try:
                ctx = ssl.create_default_context()
                req = urllib.request.Request(url, headers={"User-Agent": "ra-proxy/1"})
                with urllib.request.urlopen(req, context=ctx, timeout=10) as r:
                    data = r.read()
                with open(path, "wb") as f:
                    f.write(data)
                self._avatar_path = path
            except Exception as e:
                print(f"[catalog] avatar fetch failed: {e}", file=sys.stderr, flush=True)

        threading.Thread(target=_dl, daemon=True).start()

    def _ensure_cheevos(self):
        """Stand the cheevos stack up for THIS launch: ra_proxy serving on :8080 (reuse a live
        one - a warm relaunch within the proxy's 3s grace adopts the new RA - else spawn), the
        /_ui/state poller (app-lifetime singleton), and the achievements page view."""
        if RAStatePoller is None:
            return
        try:
            os.makedirs(BADGES_DIR, exist_ok=True)
        except OSError:
            pass
        # health-check + spawn on a worker: the 0.3s urlopen ran on the render thread in the
        # middle of the launch path (_mark_started) -- a guaranteed stall frame per launch,
        # and 0.3s+ when the proxy was down. Nothing after it needs the result: the poller
        # tolerates a not-yet-up proxy and the spawn is already fire-and-forget.
        # HARDCORE session: the emulator talks to RA DIRECT (custom_host cleared) -> nothing
        # to MITM; run the proxy --standalone (active login) so the chip/page still show the
        # account profile instead of a dead cache.
        standalone = self._standalone or self._ra_hardcore
        sa_emu = (self._sa_app or self._sa_layout) or "retroarch"

        def _health_spawn():
            # Adopt a live proxy ONLY when its flavor matches this launch. A bare 200 used
            # to be enough, but that adopted the PREVIOUS game's dying proxy on quick
            # relaunches (its 3s emu-gone grace outlived the health check, then it exited
            # before the new emulator spawned -> game ran with NO proxy/engine; live
            # 2026-07-08, Sonic Rush back-to-back = second DS game showed no achievements).
            # Mismatched flavor (MITM vs standalone, drastic vs ppsspp) is replaced too.
            try:
                with urllib.request.urlopen(RA_PROXY_URL + "/_ui/health", timeout=0.3) as r:
                    h = json.loads(r.read().decode("utf-8", "replace"))
            except Exception:
                h = None
            if h is not None:
                match = (bool(h.get("standalone")) == standalone
                         and (not standalone or (h.get("emu") or "") == sa_emu))
                if match:
                    return               # same flavor -> warm relaunch adopts it (engine rescans)
                try:                     # wrong flavor -> ask it to step aside, then respawn
                    urllib.request.urlopen(RA_PROXY_URL + "/_ui/quit", timeout=0.5).read()
                except Exception:
                    pass
                for _ in range(20):      # wait (max ~2s) for the port to actually free
                    try:
                        urllib.request.urlopen(RA_PROXY_URL + "/_ui/health", timeout=0.2).read()
                        time.sleep(0.1)
                    except Exception:
                        break
                print(f"[catalog] ra_proxy flavor mismatch -> replaced (want "
                      f"{'standalone:' + sa_emu if standalone else 'proxy'})",
                      file=sys.stderr, flush=True)
            if not os.path.exists(RA_PROXY_PY):
                return
            try:
                cmd = [sys.executable, RA_PROXY_PY]
                if standalone:
                    cmd.append("--standalone")   # DS/PSP: actively log in (no RetroArch to MITM)
                    # tell the account page WHICH standalone so its caption is accurate (DraStic
                    # has no engine; PPSSPP earns natively -> the page is just the profile).
                    cmd += ["--standalone-emu", sa_emu]
                self._ra_proxy = subprocess.Popen(
                    cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    cwd=os.path.dirname(RA_PROXY_PY))
                print(f"[catalog] ra_proxy spawned ({'standalone' if standalone else 'proxy'})",
                      file=sys.stderr, flush=True)
            except Exception as e:
                print(f"[catalog] ra_proxy spawn failed: {e}", file=sys.stderr, flush=True)
        threading.Thread(target=_health_spawn, daemon=True, name="cheevos-spawn").start()
        if self._ra_state is None:
            self._ra_state = RAStatePoller(RA_PROXY_URL + "/_ui/state", interval_sec=0.5)
            self._ra_state.start()
        if self._ach is None and AchievementsView is not None and Rect is not None:
            cfg = {"corner_radius": 10, "pad_inner": 10, "panel": (28, 26, 38),
                   "text": theme.T["dink1"], "text_dim": theme.T["dink2"], "accent": ACCENT}
            self._ach = AchievementsView(self.ren, cfg, self._font, BADGES_DIR, self._ra_state)
            self._ach.configure(Rect(8, 40, self.W - 16, self.H - 48), 17, 11)

    def _tick_cheevos(self, now):
        """Achievement cards: poll the proxy state 1x/sec; the FIRST poll after the reveal is
        the BASELINE (startsession's bulk of old unlocks must never toast) and fires the
        SESSION-START card (big icon + 'N of M'); every new id after that is a fresh unlock
        -> TOP-screen unlock card + haptic. Placement policy 2026-07-03: over-game cards live
        on the TOP screen only (the bottom visual toast is retired -- the achievements page
        and activity log are the bottom-screen record). Per-emulator dispatch: RetroArch =
        spawned here; DraStic = ra_engine's own spawn (it heals mako first); PPSSPP = its
        native popups (no off switch), so we spawn nothing."""
        if not (self._ra_started and self._ra_state) or now < self._cheevo_at:
            return
        self._cheevo_at = now + 1.0
        if not self._play_started or now < self._play_started + 2.0:
            return   # wait for the REAL game-start (now-playing flip) + let login/startsession land
        st = self._ra_state.get()
        if not st:
            return
        ids = {str(k) for k in (st.get("unlocks") or {})}
        if self._known_unlocks is None:
            # BASELINE only once the achievement SET is actually loaded. Baselining against
            # the engine's transient load-time state (achievements=[] while it still says
            # "checking") made the whole earned history look "fresh" one poll later ->
            # toast spam of OLD unlocks at session start (live 2026-07-02, Sonic Rush).
            status = st.get("game_status") or ""
            if not (st.get("achievements")
                    or status in ("empty", "unsupported", "unavailable")):
                return
            self._known_unlocks = ids
            self._spawn_session_card(st, len(ids))
            return
        fresh = ids - self._known_unlocks
        if not fresh:
            return
        self._known_unlocks |= ids
        by_id = {str(a.get("id")): a for a in (st.get("achievements") or [])}
        emu = st.get("emulator") or ""   # "" = RetroArch MITM; drastic/ppsspp toast themselves
        for aid in fresh:
            a = by_id.get(aid) or {}
            if not emu:
                self._spawn_unlock_card(a)
            print(f"[catalog] cheevo unlock: {a.get('title')}", file=sys.stderr, flush=True)
        self._log_cheevo_events(fresh, by_id)
        if self._haptic:
            self._haptic.play("launch")

    def _spawn_session_card(self, st, earned):
        """Session-start card on the TOP screen: big game icon + title + 'N of M
        achievements' + progress bar (ra_toast --summary). Fired ONCE per session, the
        moment the set baseline lands (set loaded + startsession seen = game revealed).
        Skips PPSSPP (its native start popup already shows) and set-less games."""
        achs = st.get("achievements") or []
        if not achs or (st.get("emulator") or "") == "ppsspp":
            return
        game = st.get("game") or {}
        icon = os.path.basename(game.get("icon_url") or "")
        icon_path = os.path.join("/storage/thumbnails/cheevos/icons", icon) if icon else ""
        try:
            helper = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ra_toast.py")
            # --heal-mako: the session card is the FIRST toast of every RA session, so it
            # carries the mako layer-shell heal (NOTE-3) -- the boot-time mako accepts
            # Notify but paints nothing; unlock cards after this reuse the healed daemon.
            # DraStic's engine heals itself (ra_engine._ensure_mako); PPSSPP never toasts.
            subprocess.Popen([sys.executable, helper, "--heal-mako", "--summary", icon_path,
                              game.get("title") or "", str(earned), str(len(achs)), "6500"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            print(f"[catalog] session card: {game.get('title')} {earned}/{len(achs)}",
                  file=sys.stderr, flush=True)
        except Exception as e:
            print(f"[catalog] session card failed: {e}", file=sys.stderr, flush=True)

    def _spawn_unlock_card(self, a):
        """Unlock card on the TOP screen for the RetroArch path (native visibility is off
        in retroarch.cfg; DraStic and PPSSPP paths toast themselves)."""
        badge = a.get("badge") or ""
        try:
            body = "%s (%s)" % (a.get("title") or "Achievement unlocked", a.get("points") or 0)
            icon = os.path.join(BADGES_DIR, badge + ".png") if badge else ""
            helper = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ra_toast.py")
            subprocess.Popen([sys.executable, helper, icon, "Achievement Unlocked", body, "6000"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except Exception as e:
            print(f"[catalog] unlock card failed: {e}", file=sys.stderr, flush=True)

    def _log_cheevo_events(self, fresh, by_id):
        """Durable per-unlock event log (JSON-lines, mirrors playlog.jsonl): one line per
        FRESH unlock with the game + when, so the Activity view can show which trophies
        fell on which day OFFLINE. Best-effort -- never breaks the toast path."""
        try:
            g = self._now_playing
            rec_base = {
                "when": int(time.time()),
                "rom": (g.rom if g else "") or "",
                "name": (g.name if g else "") or "",
                "system": (self.cur_sys.name if self.cur_sys else ""),
            }
            with open(CHEEVOLOG_PATH, "a") as f:
                for aid in sorted(fresh):
                    a = by_id.get(aid) or {}
                    rec = dict(rec_base)
                    rec.update({"id": aid, "title": a.get("title") or "",
                                "badge": a.get("badge") or "",
                                "points": a.get("points") or 0})
                    f.write(json.dumps(rec) + "\n")
        except Exception as e:
            print(f"[catalog] cheevolog write skipped: {e}", file=sys.stderr, flush=True)

    def _end_game(self, why=""):
        """Game over (instant via watcher 'close', or backstop via poll/timeout). Re-grab the
        pad, drop the in-game now-playing view, re-raise the catalog (DSI-1) + splash (DSI-2)."""
        if not self._game_running:
            return
        g_was = self._now_playing     # remember WHICH game -> ES-wedge recovery may relaunch it
        played = bool(self._play_started)   # did the game actually run? -> proactively refresh ES
        self._game_ended_at = time.monotonic()  # post-exit launch GATE reference (hold the next launch
                                                # until this game's runemu chain finishes tearing down)
        self._ds_resume()             # belt-and-suspenders: never leave DraStic SIGSTOPped
        self._log_play_session()      # durable per-game playtime record (best-effort) BEFORE we reset
        self._log_ra_snapshot()       # durable per-game cheevos snapshot (offline Activity view source)
        self._game_running = False
        if self._deck_reload_pending:      # theme switched mid-game -> restart the splash now
            self._deck_reload_pending = False
            self._send({"ev": "deck-reload"})
        self._home_cache.clear()           # playlog moved -> CONTINUE/dormant hands are stale
        if not self._home_loading:         # re-warm off-thread (cheap now: caches are hot)
            self._home_loading = True
            threading.Thread(target=self._load_home_bg, daemon=True,
                             name="home-lanes").start()
        self._game_confirmed = False
        self._game_end_strikes = 0
        self._launching_until = 0.0
        self._now_playing = None
        self._ra_placed = False
        self._ra_started = False
        self._ra_started_at = 0.0
        self._play_started = 0.0          # logged above; clear so a stale session can't double-log
        self._play_started_epoch = 0.0
        self._bottom_playing = False
        self._standalone = False
        self._sa_app = ""
        self._sa_layout = ""
        if self._watcher:
            self._watcher.dyn_app = ""   # disarm native-port map/close detection
        self._wedge_check_at = 0.0       # clear in-place heal state (game is over)
        self._heal_repost_at = 0.0
        self._heal_game = None
        self._heal_tries = 0
        self._ds_overlay = False
        self._ds_paused = False
        self._ds_repause_at = 0.0
        self._ds_soft_burst = False
        self._ra_shader_cur = None
        self._ra_overlay_cur = None
        self._ra_filter_cur = None
        self._mode_tap_at = 0.0
        self._dss_target = None
        self._ppst_target = None
        if self._gamepad:
            self._gamepad.ungrab_real()   # drop a live overlay grab before the no-op grab()
        self._reset_shelf()
        self._guide_close()           # save the reader resume point for next session
        if dos_surface is not None:
            dos_surface.end_game(self)   # close uinput kbd + drop Game Focus
        if poketch_view is not None:
            poketch_view.end_game(self)  # stop the live RAM poller + reset view
        self._set_sway_touch(True)    # back to menu: restore compositor touch (DraStic et al.)
        if self._gamepad:
            self._gamepad.grab()
        self._return_to_catalog()
        print(f"[catalog] game ended ({why}) -> back to catalog + pad re-grabbed",
              file=sys.stderr, flush=True)
        if why == "launch-timeout":
            self._maybe_recover_wedge(g_was)
        elif played:
            # the ES backend reliably wedges on the NEXT launch once a game has run -> refresh it NOW
            # (background) while the user returns + browses, so the next launch is clean (no wedge).
            self._kick_es_refresh()

    def _log_play_session(self):
        """Append one per-game play record to PLAYLOG_PATH (JSON-lines): a durable history of what
        was played, when, and for how long -> feeds a future Steam/3DS-style 'game activity' view.
        Best-effort: any error is swallowed so it can NEVER break game-end. Skips sessions that never
        truly started (failed/cancelled launch -> _play_started 0) or ran <3s (instant quit/mislaunch)."""
        try:
            if not self._play_started or not self._play_started_epoch:
                return
            secs = max(0.0, (time.monotonic() - self._play_started) - self._paused_total)
            if secs < 3.0:
                return
            g = self._now_playing
            info = self._game_info or {}
            rec = {
                "start": round(self._play_started_epoch, 1),
                "end": round(time.time(), 1),
                "secs": round(secs, 1),
                "name": (g.name if g else info.get("name", "")),
                "system": (self.cur_sys.name if self.cur_sys else info.get("systemName", "")),
                "rom": (g.rom if g else info.get("path", "")),
            }
            with open(PLAYLOG_PATH, "a") as f:
                f.write(json.dumps(rec) + "\n")
            print(f"[catalog] playlog += {rec['name']!r} {int(secs)}s", file=sys.stderr, flush=True)
        except Exception as e:
            print(f"[catalog] playlog write skipped: {e}", file=sys.stderr, flush=True)

    def _log_ra_snapshot(self):
        """Persist a per-game RetroAchievements snapshot at game-end so the Activity view can show
        earned/total + recent unlocks OFFLINE (a flat-file read, no live network). The live RA session
        (ra_proxy STATE, polled by self._ra_state) holds the full set + unlock state in memory while a
        game runs but never persists it; we mirror _log_play_session -- read the last snapshot HERE at
        game-end and merge-write one entry keyed by ROM path into ra_activity.json (atomic). unlocks is
        the game's FULL earned history (RA startsession returns all prior unlocks), so len(unlocks) is
        the honest earned-count. Best-effort -- never breaks game-end. No-op when the game has no RA set
        (len(achievements)==0) or cheevos was off."""
        try:
            st = self._ra_state.get() if self._ra_state else {}
            achs = st.get("achievements") or []
            if not achs:
                return                       # no achievement set for this game -> nothing to record
            g = self._now_playing
            rom = (g.rom if g else (self._game_info or {}).get("path") or "")
            if not rom:
                return
            unlocks = st.get("unlocks") or {}
            by_id = {str(a.get("id")): a for a in achs}
            earned = []
            for aid, meta in unlocks.items():
                a = by_id.get(str(aid)) or {}
                earned.append({"id": str(aid), "title": a.get("title") or "",
                               "badge": a.get("badge") or "", "points": a.get("points") or 0,
                               "when": (meta or {}).get("when") or 0})
            earned.sort(key=lambda u: u["when"])           # oldest -> newest; keep the most recent few
            game = st.get("game") or {}
            rec = {
                "gameid": game.get("id") or game.get("ID"),
                "title": game.get("title") or (g.name if g else ""),
                "earned": len(unlocks),
                "total": len(achs),
                "points": sum(a.get("points") or 0 for a in achs),
                "earned_points": sum(u["points"] for u in earned),
                "last_played": int(time.time()),
                "recent_unlocks": earned[-8:],
            }
            data = {}
            try:
                with open(RA_ACTIVITY_PATH) as f:
                    data = json.load(f) or {}
            except (OSError, ValueError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            data[rom] = rec
            tmp = RA_ACTIVITY_PATH + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, RA_ACTIVITY_PATH)              # atomic -> Activity view never reads a torn file
            print(f"[catalog] ra_activity += {rec['title']!r} {rec['earned']}/{rec['total']}",
                  file=sys.stderr, flush=True)
        except Exception as e:
            print(f"[catalog] ra_activity write skipped: {e}", file=sys.stderr, flush=True)

    def _execlog_mtime(self):
        """mtime of the emulator launch log; advances only when runemu actually runs a core."""
        try:
            return os.path.getmtime("/var/log/exec.log")
        except OSError:
            return 0.0

    def _maybe_recover_wedge(self, g_was):
        """A launch-timeout where exec.log NEVER advanced = the headless ES backend is wedged
        (accepts POST /launch but never spawns runemu). Restart essway (non-blocking) and schedule
        ONE auto-relaunch of the same game on the fresh ES. Fully gated + fail-safe: it only runs
        on a confirmed wedge, and any error here just leaves us at the menu (fe-watchdog backstop)."""
        try:
            if g_was is None or self._execlog_mtime() != self._launch_execmtime:
                return                              # the emulator DID run -> a real game-end, not a wedge
            if self._wedge_recovered_rom == g_was.rom:
                return                              # already auto-recovered this rom once -> don't loop
            self._wedge_recovered_rom = g_was.rom
            print("[catalog] LAUNCH-WEDGE (no runemu) -> restart essway + auto-relaunch",
                  file=sys.stderr, flush=True)
            subprocess.Popen(["systemctl", "restart", "essway"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._wedge_recover_game = g_was
            self._wedge_recover_at = time.monotonic() + 8.0   # let the fresh ES come back, then relaunch
        except Exception as e:
            print(f"[catalog] wedge-recover skipped: {e}", file=sys.stderr, flush=True)

    def _tick_wedge_recover(self, now):
        """Fire the scheduled auto-relaunch once the restarted ES has had time to come back. A
        guarded no-op except in the few seconds after a wedge restart."""
        if not self._wedge_recover_at or now < self._wedge_recover_at:
            return
        self._wedge_recover_at = 0.0
        g = self._wedge_recover_game
        self._wedge_recover_game = None
        if g is not None and not self._game_running:
            print("[catalog] wedge-recover: relaunching on the fresh ES", file=sys.stderr, flush=True)
            self._launch_game(g)

    def _es_ipc_ready(self):
        """True once the ES backend IPC answers again (used to time the re-POST after an essway
        restart). A 1s-timeout GET /caps -- cheap, only polled during an in-place heal."""
        try:
            conn = http.client.HTTPConnection("127.0.0.1", 1234, timeout=1)
            conn.request("GET", "/caps")
            conn.getresponse().read()
            conn.close()
            return True
        except Exception:
            return False

    def _recover_wedge_inplace(self, g, now):
        """Heal a wedged ES backend WITHOUT the menu bounce. The wedge: ES accepts POST /launch but
        never spawns runemu (it's stuck reporting a prior, already-dead game as 'running'; /emukill
        cannot clear it -- only an essway restart does). The OLD path called _end_game (flashing back
        to the MENU) then relaunched 8s later = the visible 'fake launch -> menu -> launch' bounce.

        Here we keep _game_running True and hold OUR launch art on BOTH panels, restart essway, and
        re-POST the SAME game on the fresh ES (via _tick_heal once the IPC is back). The user sees
        ONE continuous 'Launching ...'. Capped at 2 tries -> a genuine failure still falls back to
        the menu instead of looping forever."""
        if self._heal_tries >= 2:
            print("[catalog] in-place heal exhausted (2 tries) -> giving up to menu",
                  file=sys.stderr, flush=True)
            self._end_game("launch-timeout")
            return
        self._heal_tries += 1
        print(f"[catalog] ES-WEDGE (no runemu) -> in-place heal #{self._heal_tries}: restart essway, "
              f"hold launch art, re-launch {g.name} (NO menu bounce)", file=sys.stderr, flush=True)
        # keep the launch visual owning both panels (no _return_to_catalog -> no menu flash)
        self._hold_launch_visual()
        # hold=16 matches the extended _launching_until below -- without it the splash
        # defaults to 20s and the two banners' deadlines drift apart across the heal.
        self._send({"ev": "launching", "sys": self.cur_sys.name if self.cur_sys else "",
                    "name": g.name, "rom": g.rom, "hold": 16.0})
        subprocess.Popen(["systemctl", "restart", "essway"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self._heal_game = g
        self._heal_repost_at = now + 5.0      # let the fresh ES IPC come back, then re-POST
        self._wedge_check_at = 0.0            # disarm the early probe until the re-POST re-arms it
        self._launching_until = now + 16.0    # extend the failure deadline across the restart+boot

    def _tick_heal(self, now):
        """Re-POST a wedged launch once the restarted ES backend is answering again. Guarded no-op
        unless an in-place heal is pending."""
        if not self._heal_repost_at or now < self._heal_repost_at:
            return
        g = self._heal_game
        if g is None or not self._game_running:
            self._heal_repost_at = 0.0
            self._heal_game = None
            return
        if not self._es_ipc_ready():
            self._heal_repost_at = now + 1.0   # ES not back yet -> check again shortly
            return
        self._heal_repost_at = 0.0
        self._heal_game = None
        self._launch_execmtime = self._execlog_mtime()   # fresh baseline for the next wedge probe
        self._wedge_check_at = now + 4.0                 # re-arm the early probe for the re-POST
        self._launching_until = now + 10.0
        self._rg_poll_at = now + 1.5
        ok = self._es_launch(g.rom)
        print(f"[catalog] in-place heal: re-launched {g.name} on fresh ES ({'OK' if ok else 'FAIL'})",
              file=sys.stderr, flush=True)

    def _prev_launch_busy(self, now):
        """True while the PREVIOUS game's runemu launch-chain is still tearing down -- the window in
        which a new launch wedges the headless ES backend (the 'open it twice' bug). Self-timing:
        a 2s floor after any exit, then hold only while a runemu.sh is still alive, with a 12s hard
        cap so a stuck teardown never blocks launches forever. Cheap (only polled while gating)."""
        if not self._game_ended_at:
            return False
        gap = now - self._game_ended_at
        if gap > 12.0:               # hard cap: never gate longer than this (fall through to launch)
            return False
        if gap < 2.0:                # minimum settle after ANY game exit (ES needs a beat)
            return True
        # throttle the pgrep to 2/sec with a cached verdict: _tick_launch_queue calls this
        # EVERY FRAME while a launch is queued, and an unthrottled fork+exec 60x/sec on this
        # box visibly hitched the LAUNCHING card for the whole gate window.
        if now < getattr(self, "_pgrep_at", 0.0):
            return getattr(self, "_pgrep_busy", False)
        self._pgrep_at = now + 0.5
        try:                         # then hold ONLY while the previous runemu chain is still alive
            r = subprocess.run(["pgrep", "-f", "runemu.sh"], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=1)
            self._pgrep_busy = r.returncode == 0
        except Exception:
            self._pgrep_busy = False  # pgrep failed -> don't block (fail open)
        return self._pgrep_busy

    def _tick_launch_queue(self, now):
        """Fire a queued launch the instant the previous game's teardown finishes. A guarded no-op
        unless a launch is actually queued."""
        g = self._queued_launch
        if g is None:
            return
        if self._prev_launch_busy(now) or self._es_refresh_pending(now):
            return                   # still tearing down / ES refreshing -> keep holding
        self._queued_launch = None
        print("[catalog] queued launch firing (teardown + ES refresh done)", file=sys.stderr, flush=True)
        self._launch_game(g)

    def _kick_es_refresh(self):
        """Proactively restart the headless ES backend (essway) in the BACKGROUND right after a game
        ends. ES reliably wedges on the 2nd+ launch in a session (accepts POST /launch but never
        spawns runemu; only an essway restart clears it -- verified live the wedge persists >8s after
        a game ends). Doing it NOW -- while the user returns to the catalog and picks the next game --
        moves that ~5s cost OFF the launch path: by the next launch ES is fresh, so the launch is
        clean with NO wedge and NO in-place heal. essway is just 'emulationstation --headless' (sway
        is a separate service, see systemctl), so this never touches the compositor or the catalog. A
        launch fired before ES is back waits via _es_refresh_pending (queued, launch card holds)."""
        try:
            subprocess.Popen(["systemctl", "restart", "essway"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._es_refresh_at = time.monotonic()
            self._es_ipc_check_at = self._es_refresh_at + 2.0   # don't probe before ES could be back
            print("[catalog] ES backend refresh kicked off (background) -> next launch clean",
                  file=sys.stderr, flush=True)
        except Exception as e:
            print(f"[catalog] ES refresh skipped: {e}", file=sys.stderr, flush=True)

    def _es_refresh_pending(self, now):
        """True while the post-game background ES refresh (_kick_es_refresh) is still coming back --
        its IPC isn't answering yet. A launch in this window is HELD (queued) so we never POST into a
        half-restarted backend (which would re-wedge it). Throttled (the IPC probe can block); 8s hard
        cap so a slow/failed restart never blocks launches forever -> fall through and let the in-place
        heal be the backstop."""
        if not self._es_refresh_at:
            return False
        if now - self._es_refresh_at > 8.0:        # hard cap: stop waiting (fail open)
            self._es_refresh_at = 0.0
            return False
        if now < self._es_ipc_check_at:            # throttle the blocking probe
            return True
        self._es_ipc_check_at = now + 0.5
        if self._es_ipc_ready():
            self._es_refresh_at = 0.0
            print("[catalog] ES backend refresh complete -> launches clean", file=sys.stderr, flush=True)
            return False
        return True

    def _drain_sway_events(self, now):
        """Drain RA window events from the watcher (main thread only). 'new' -> place the game on
        TOP the instant it maps; 'close' -> return to the catalog instantly (no 3s poll lag)."""
        try:
            while True:
                kind, what = self._wq.get_nowait()
                if kind not in ("ra", "sa"):
                    continue
                if what == "new":
                    self._launching_until = 0.0   # window mapped -> launch didn't fail (retire deadline)
                    if kind == "sa" and self._sa_layout == "dual":
                        # azahar opens TWO windows -> run on EVERY 'new' (idempotent) so the late
                        # secondary still gets placed even after the primary already revealed.
                        self._place_game_dual()
                    elif not self._ra_started:    # NEVER re-hide an already-revealed game: a late or
                        if kind == "sa":          # duplicate 'new' (warm relaunch) would re-cover it
                            if self._sa_layout == "span":
                                self._place_game_span()
                            else:
                                self._place_game_sa_top()
                        elif self._sa_layout == "port":
                            # a LIBRETRO port's window IS com.libretro.RetroArch (watcher tags it
                            # "ra"), but it's NOT our managed RA -> reveal it standalone-style. NATIVE
                            # ports come through the kind=="sa" branch above (watcher.dyn_app) or the
                            # poll backstop; both converge on the same self-discovering reveal.
                            self._place_game_sa_top()
                        else:
                            self._place_game_top()
                elif what == "close":
                    self._end_game("window-close")
        except queue.Empty:
            pass

    def _sway(self, cmd):
        try:
            subprocess.run(["swaymsg", cmd], timeout=2,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            print(f"[catalog] swaymsg failed: {e}", file=sys.stderr, flush=True)

    def _sway_bg(self, cmd):
        """Fire-and-forget _sway via ONE serialized worker thread. For periodic best-effort
        calls (the 0.5s focus keep-alive) that must never block a frame: each blocking
        swaymsg is a fork+IPC round-trip (up to its 2s timeout) and running it on the render
        thread twice a second put a micro-hitch in every in-game overlay animation. A single
        worker (not thread-per-call) so a hung sway can't stack threads; the queue is capped
        and DROPS when full -- these are repeating idempotent asserts, not commands we owe."""
        q = getattr(self, "_swayq", None)
        if q is None:
            q = self._swayq = queue.Queue()

            def _run():
                while True:
                    self._sway(q.get())
            threading.Thread(target=_run, daemon=True, name="sway-bg").start()
        if q.qsize() < 8:
            q.put(cmd)

    def _set_sway_touch(self, on):
        """Enable/disable the Goodix touch device IN SWAY (libinput send_events) - see
        GOODIX_SWAY_ID. Disabled for the whole life of a game so a bottom tap can never focus
        the catalog surface and pause RA; verified live 2026-06-10 (game stays fullscreen+
        focused+PLAYING with events disabled, raw-evdev touch unaffected). Re-enabled on
        game end so standalone emulators (DraStic etc.) keep compositor touch."""
        self._sway(f'input {GOODIX_SWAY_ID} events {"enabled" if on else "disabled"}')

    def _sway_ra_state(self):
        """diag: summarize every RetroArch window in the sway tree (count + fullscreen + focused) -
        so the journal shows whether a reveal actually took effect (and whether a zombie RA window
        is confusing the [RA] criteria)."""
        try:
            tree = json.loads(subprocess.check_output(
                ["swaymsg", "-t", "get_tree", "--raw"], timeout=2))
        except Exception as e:
            return f"query-fail:{e}"
        wins = []

        def walk(n):
            if n.get("app_id") == "com.libretro.RetroArch":
                wins.append(f"fs={n.get('fullscreen_mode')},foc={n.get('focused')}")
            for c in n.get("nodes", []) + n.get("floating_nodes", []):
                walk(c)
        walk(tree)
        return f"{len(wins)}RA[{'; '.join(wins)}]"

    def _return_to_catalog(self):
        """Game over. Re-raise the catalog (DSI-1, fullscreen+focus) over the headless ES. The top
        splash needs NO restart now: it is TILED in the sway config (not floating), so RA's
        fullscreen on DSI-2 hid it WITHOUT squishing it (a FLOATING splash reverted to ~1x1 when it
        lost the per-workspace fullscreen slot -> the restart that fixed it WAS the ~1s quit-return
        lag, lesson 29). On RA close the tiled splash is already full-size on DSI-2 - so BOTH screens
        restore TOGETHER off the single RA-close signal (the parity tenet). We just re-emit the
        current pick (+ wake) so the splash repaints the right art; its UDP listener was alive the
        whole game, so this lands instantly (no 1.3s freshly-started-listener delay)."""
        # tell the TOP to restore FIRST (UDP, non-blocking) so the splash repaints in PARALLEL with
        # the catalog's blocking re-raise below -> both screens come back together (tighter quit sync).
        # ONE datagram carrying wake + the selection: two separate sendto()s left a window where the
        # splash woke and painted a frame of the PREVIOUS game's art before the correction landed.
        if self.view == "games" and 0 <= self.sel < len(self.games):
            self._emit_game(self.games[self.sel], wake=True)
        elif self.view == "systems" and 0 <= self.sel < len(self.systems):
            self._emit_system(self.systems[self.sel], wake=True)
        else:
            self._send({"ev": "wake"})
        self._sway('[app_id="lowerdeck-catalog"] move container to output DSI-1, fullscreen enable, focus')
        # re-tile the splash: at the reveal RA's fullscreen dropped it to tiled (good), but if the
        # game ENDED DURING BOOT (before reveal) the splash is still sway-fullscreen -> drop it so it
        # returns to its full-size TILED state on DSI-2 (the lesson-31 quit-parity invariant).
        self._sway('[app_id="lowerdeck-menu"] fullscreen disable')
        # start the fade AFTER the blocking swaymsg above, else the stalled render loop eats the
        # whole fade before drawing a frame of it (the "quit felt instant" bug)
        self._begin_fade(0.28)            # crossfade now-playing -> catalog grid on return

    def _self_place_panels(self):
        """Pin our windows to the correct panels at STARTUP, in a bg thread (never block the
        render loop). The catalog's SDL window uses WINDOW_FULLSCREEN_DESKTOP so it always MAPS on
        DSI-2 (top) regardless of focus output, and there is NO sway config rule to move it (the
        config's bottom-panel rule still names the dead 'emulationstation' app_id, never updated
        after the rename to lowerdeck-catalog). So the ONLY thing that ever lands it on DSI-1
        (bottom) is an explicit runtime move - relaunch-catalog.sh (dev helper) or _return_to_catalog
        (game-exit). Any OTHER (re)map - service start, fe-watchdog respawn, a bare `systemctl
        restart` - skipped placement and left the catalog fullscreen on TOP with a blank bottom.
        This makes the catalog self-heal on every startup: wait for our window to appear in the
        tree, then issue the SAME post-map move _return_to_catalog uses (a cross-output move at MAP
        time blanks the SDL window per lessons 15/18 - this post-map move is the proven-safe form).
        Catalog -> DSI-1 (bottom) fullscreen+focus; splash -> DSI-2 (top) tiled (the quit-parity
        invariant). Caller gates on `not game_now` so we never yank the catalog over a live game."""
        def _place():
            for _ in range(60):                       # up to ~6s for our window to map
                try:
                    tree = subprocess.check_output(["swaymsg", "-t", "get_tree"], timeout=2)
                    if b"lowerdeck-catalog" in tree:
                        break
                except Exception:
                    pass
                time.sleep(0.1)
            time.sleep(0.5)                           # let the SDL surface settle before the move
            self._sway('[app_id="lowerdeck-catalog"] move container to output DSI-1, fullscreen enable, focus')
            self._sway('[app_id="lowerdeck-menu"] move container to output DSI-2')
            self._sway('[app_id="lowerdeck-menu"] fullscreen disable')   # tile splash (squish-proof)
            self._sway('[app_id="lowerdeck-menu"] floating disable')
            time.sleep(0.3)
            self._sway('[app_id="lowerdeck-catalog"] focus')
            self._placed_t = time.monotonic()  # boot-hold deadline base (from placement, not start)
            self._panels_placed = True   # releases the pre-placement black gate + boot anim
            # burn the boot marker HERE, not in __init__: only a PLACED instance counts as
            # "this boot's catalog" -- pre-placement EGL-wedge SEGV casualties must not
            # burn the reveal-hold for the instance that survives (live 2026-07-11).
            try:
                open("/tmp/catalog.booted", "w").close()
            except OSError:
                pass
            print("[catalog] self-placed panels: catalog->DSI-1 (bottom), splash->DSI-2 (top)",
                  file=sys.stderr, flush=True)
        threading.Thread(target=_place, daemon=True).start()

    # ---------- navigation ----------
    # ----- franchise stacks -----
    def _load_stack_pref(self):
        try:
            with open(STACK_PREFS_PATH) as f:
                return bool(json.load(f).get("on", STACKS_DEFAULT))
        except (OSError, ValueError):
            return STACKS_DEFAULT

    def _save_stack_pref(self):
        try:
            tmp = STACK_PREFS_PATH + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"on": self._stacks_on}, f)
            os.replace(tmp, STACK_PREFS_PATH)
        except OSError:
            pass

    @staticmethod
    def _stacked(games, series_of=None):
        """Collapse a name-sorted game list into a display list: a franchise with STACK_MIN+
        members becomes ONE Stack (placed where its DISPLAY name sorts -- "Uno" under U,
        not under its first member "2 Game Pack..."; keeps the A-Z rail monotonic); everything
        else passes through untouched in name order.
        series_of(game) -> canonical franchise name (the genome `series` gene) or None;
        canonical groups also carry the proper display name ("Final Fantasy" instead of a
        member's title) and absorb the string-heuristic groups (lower(canonical) equals
        series_key output for the plain cases, so digit- and roman-numbered entries of one
        franchise finally land in ONE stack)."""
        # pass 1: series_key for every game (consistent), and learn series_key ->
        # canonical genome series where ANY member carries one. Keying the canonical map
        # by series_key is what stops partial genome coverage from fragmenting a franchise.
        sk_of, canon = [], {}
        for g in games:
            sk = series_key(g.name) or g.name.lower()
            sk_of.append(sk)
            if series_of:
                c = (series_of(g) or "").strip()
                if c and sk not in canon:
                    canon[sk] = c
        # pass 2: group by canonical-name-if-known else series_key -> every member of a
        # series_key shares one key, and series_keys sharing a genome series merge.
        groups, order, disp = {}, [], {}
        for g, sk in zip(games, sk_of):
            c = canon.get(sk)
            k = c.lower() if c else sk
            if k not in groups:
                groups[k] = []
                order.append(k)
            groups[k].append(g)
            if c and k not in disp:
                disp[k] = c
        out = []
        for k in order:
            members = groups[k]
            if len(members) >= STACK_MIN and not k.startswith(_NONGAME_SERIES_PREFIX):
                out.append(Stack(k, members, disp.get(k)))
            else:
                out.extend(members)
        # A-Z RAIL FIX: a Stack sits where its DISPLAY name sorts, not where its first
        # member did. Stable sort on the flat list's own key: plain games (already in
        # name order) keep their relative order; only Stacks relocate. The rail indexes
        # self.games in order, so list order == letter order again (monotonic).
        out.sort(key=lambda e: e.name.lower())
        return out

    def _display_games(self, system):
        """The games list the grid renders: facet-filtered (a genre drill-down) first, then
        stacked when the mode is on, else flat. MEMOIZED (2026-07-07): stacking runs
        series_key+norm_title per game (~0.5ms/game -> ~0.5s for 1000+) and was rebuilt on
        EVERY entry. Cache keyed by (system, facet, stacks); the stored flat list identity is
        the validity check, so a dlplay re-parse (new list object) auto-invalidates it."""
        flat = system.games()
        key = (system.name, self._facet, self._stacks_on)
        hit = self._games_cache.get(key)
        if hit is not None and hit[0] is flat:
            return hit[1]
        out = self._build_display(system, flat, self._facet, self._stacks_on)
        self._games_cache[key] = (flat, out)
        return out

    def _build_display(self, system, flat, facet, stacks_on):
        """Pure builder behind the _display_games cache. facet/stacks are explicit so the
        background pre-warm can build the facet=None (browse) case off the UI thread without
        touching self._facet."""
        if facet:
            flat = self._facet_filter(system, flat)
        if not stacks_on:
            return flat
        gidx = self._genome()
        sn = system.name
        if gidx and norm_title is not None:
            def series_of(g):
                return (gidx.get((sn, norm_title(g.name))) or {}).get("series")
        else:
            series_of = None
        return self._stacked(flat, series_of)

    def _prewarm_games(self):
        """Background: build+cache every system's stacked browse list so the FIRST entry is
        instant too. Gentle -- sleeps between systems so it never steals the GIL from the
        render loop; pauses while a game is running."""
        time.sleep(3.0)                      # let boot + first paint settle
        for s in list(self.systems):
            if not self._running:
                return
            while self._game_running and self._running:
                time.sleep(1.0)
            try:
                flat = s.games()
                key = (s.name, None, self._stacks_on)
                hit = self._games_cache.get(key)
                if hit is None or hit[0] is not flat:
                    self._games_cache[key] = (flat, self._build_display(s, flat, None, self._stacks_on))
            except Exception:
                pass
            time.sleep(0.15)

    def _genome(self):
        """Cached genome load ({} when absent) for facet filtering -- shares the lanes
        builder's mtime-memoized parse (_genome_idx), so the 40k-row file loads once,
        not once per consumer. (These two caches previously fought over one attribute:
        tuple memo vs raw dict = KeyError 0 on every lane build.)"""
        return self._genome_idx() or {}

    def _facet_filter(self, system, games):
        """Keep only games whose genome row carries self._facet (kind, value). Empty result
        falls back to the full list so a drill never lands on a blank grid."""
        gidx = self._genome()
        if not gidx or norm_title is None:
            return games
        want = self._facet
        keep = [g for g in games
                if want in genome_lanes.row_facets(gidx.get((system.name, norm_title(g.name))))]
        return keep or games

    def _open_facet(self, facet, label):
        """Drill a SCOPED genre/mood lane into that console's grid, filtered to the facet.
        Global (unscoped) lanes stay discovery-only -- no single console to filter."""
        sys_obj = next((s for s in self.systems if s.name == self._home_scope), None)             if self._home_scope else None
        if sys_obj is None:
            self._open_facet_global(facet, label)    # unscoped lane -> ALL-consoles drill
            return
        self._facet = facet
        self._facet_label = label
        self._facet_xmap = None
        self._scrubbing = False
        self._home_lanes = None
        self._stack_open = None
        self._stack_parent = None
        self._alpha = None
        self.cur_sys = sys_obj
        self._begin_fade()
        self.games = self._display_games(sys_obj)
        self.view = "games"
        self._armed = -1
        self._sc.reset()
        self._sc.set_max(self._max_scroll(len(self.games)))
        if self.games:
            self.sel = 0
            self._emit_game(self.games[0])
        else:
            self.sel = -1
        if self._haptic:
            self._haptic.play("nav_sys")

    def _open_facet_global(self, facet, label):
        """GLOBAL SEE ALL: drill an unscoped genre lane into an ALL-CONSOLES grid filtered
        to the facet. Flat A-Z list (no stacks -- members span consoles) + the A-Z rail.
        cur_sys is None; launches route through _launch_from_home via _facet_xmap (so a
        launch restores that game's own console context, and quitting returns to ITS
        grid). BACK / the clear-pill return to the global FOR YOU (see _clear_facet)."""
        gidx = self._genome()
        if not gidx or norm_title is None or genome_lanes is None:
            return
        pool, xmap = [], {}
        for s in self.systems:
            nm = self._norm_map(s)
            for nt in sorted(nm):
                row = gidx.get((s.name, nt))
                if row is not None and facet in genome_lanes.row_facets(row):
                    g = nm[nt]
                    if g.rom not in xmap:
                        pool.append(g)
                        xmap[g.rom] = s
        if not pool:
            return
        pool.sort(key=lambda g: g.name.lower())
        self._facet = facet
        self._facet_label = label
        self._facet_xmap = xmap
        self._scrubbing = False
        self._home_lanes = None
        self._stack_open = None
        self._stack_parent = None
        self._alpha = None
        self.cur_sys = None
        self._begin_fade()
        self.games = pool
        self.view = "games"
        self._armed = -1
        self._sc.reset()
        self._sc.set_max(self._max_scroll(len(self.games)))
        if self.games:
            self.sel = 0
            self._emit_game(self.games[0])
        else:
            self.sel = -1
        if self._haptic:
            self._haptic.play("nav_sys")

    def _clear_facet(self):
        """Drop the genre filter. Scoped -> the full console grid (stay in games view);
        the GLOBAL facet grid (no console) -> back to the global FOR YOU it came from."""
        self._facet = None
        self._facet_label = ""
        if getattr(self, "_facet_xmap", None) is not None:
            self._facet_xmap = None
            self._go_home(ret="systems", scope=None)
            return
        if not self.cur_sys:
            return
        self._stack_open = None
        self._stack_parent = None
        self._alpha = None
        self._begin_fade()
        self.games = self._display_games(self.cur_sys)
        self._armed = -1
        self.sel = 0 if self.games else -1
        self._sc.reset()
        self._sc.set_max(self._max_scroll(len(self.games)))
        if self.games:
            self._emit_game(self.games[0])
        if self._haptic:
            self._haptic.play("back")

    def _expand_stack(self, st):
        """Explode a Stack: show its members as the grid, remembering the collapsed list +
        cursor so BACK collapses right back to it (folder-open idiom)."""
        self._stack_parent = (self.games, self.sel)
        self._stack_open = st
        self._begin_fade()
        self.games = list(st.members)
        self._armed = -1
        self._sc.reset()
        self._sc.set_max(self._max_scroll(len(self.games)))
        if self.games:
            self.sel = 0
            self._emit_game(self.games[0])
        if self._haptic:
            self._haptic.play("nav_sys")

    def _collapse_stack(self):
        """BACK out of an exploded Stack -> restore the collapsed display list + cursor."""
        games, sel = self._stack_parent or (self._display_games(self.cur_sys), 0)
        self._stack_open = None
        self._stack_parent = None
        self._begin_fade()
        self.games = games
        self.sel = sel if 0 <= sel < len(games) else 0
        self._armed = -1
        self._sc.reset()
        self._sc.set_max(self._max_scroll(len(self.games)))
        self._ensure_visible(max(0, self.sel))
        if 0 <= self.sel < len(games):
            self._emit_game(games[self.sel])
        if self._haptic:
            self._haptic.play("back")

    def _toggle_stacks(self):
        """Flip franchise-stacking for the whole library (persisted). Rebuilds the current
        games grid in place; collapses any open stack first."""
        self._stacks_on = not self._stacks_on
        self._save_stack_pref()
        self._stack_open = None
        self._stack_parent = None
        if self.view == "games" and self.cur_sys:
            self.games = self._display_games(self.cur_sys)
            self.sel = 0 if self.games else -1
            self._armed = -1
            self._sc.reset()
            self._sc.set_max(self._max_scroll(len(self.games)))
            if self.games:
                self._emit_game(self.games[0])
        if self._haptic:
            self._haptic.play("select")

    def _open_system(self, system):
        self._begin_fade()                # crossfade systems -> games
        self.cur_sys = system
        self._facet = None                # a fresh console grid starts unfiltered
        self._scrubbing = False           # never inherit a stuck scrub from the prior view
        self._stack_open = None
        self._stack_parent = None
        self.games = self._display_games(system)
        self.view = "games"
        self._armed = -1
        self._sc.reset()
        self._sc.set_max(self._max_scroll(len(self.games)))
        if self.games:
            self.sel = 0
            self._emit_game(self.games[0])
        else:
            self.sel = -1
            self._emit_system(system)

    def _go_systems(self):
        self._begin_fade()                # crossfade games -> systems
        prev = self.cur_sys
        self.view = "systems"
        self.cur_sys = None
        self.games = []
        self._facet = None
        self._stack_open = None
        self._stack_parent = None
        self._armed = -1
        self._sc.reset()
        self._sc.set_max(self._max_scroll(len(self.systems)))
        self.sel = self.systems.index(prev) if prev in self.systems else 0
        self._ensure_visible(self.sel)
        if self.systems:
            self._emit_system(self.systems[self.sel])
        if self._haptic:
            self._haptic.play("back")

    # ---------- browse feed (drives the TOP splash) ----------
    def _send(self, msg):
        try:
            self._sock.sendto(json.dumps(msg).encode(), UDP)
        except OSError:
            pass

    def _emit_system(self, system, **extra):
        self._send({"ev": "system-selected", "sys": system.name, **extra})

    def _emit_game(self, g, **extra):
        # a Stack has no rom of its own: front the splash with its representative member's
        # cover but keep the franchise label, so the top screen shows real art, not a blank.
        rom = g.members[0].rom if (isinstance(g, Stack) and g.members) else g.rom
        self._send({"ev": "game-selected", "sys": self.cur_sys.name if self.cur_sys else "",
                    "name": g.name, "rom": rom, **extra})

    def _tick_topsync(self, now):
        # TOP-SCREEN RECONCILER: the event feed is edge-triggered fire-and-forget UDP,
        # so a missed/never-sent transition strands the splash on a dead surface (the
        # Pal Park close bug). This names the CURRENT top-screen owner once a second;
        # the splash drops any modal surface whose owner has moved on. Level-triggered
        # truth on top of edge-triggered speed -- new decks get sync for free.
        if now - getattr(self, "_topsync_last", 0.0) < 1.0 or self._game_running:
            return
        self._topsync_last = now
        owner = self.view if self.view in ("palpark", "activity") else "browse"
        msg = {"ev": "top-state", "owner": owner}
        # carry the browse selection so a restarted / boot-raced splash converges on
        # the truth within a beat (it adopts silently -- art only, no haptic tick)
        if owner == "browse":
            if self.view == "games" and 0 <= self.sel < len(self.games):
                g = self.games[self.sel]
                rom = g.members[0].rom if (isinstance(g, Stack) and g.members) else g.rom
                msg["sys"] = self.cur_sys.name if self.cur_sys else ""
                msg["name"] = g.name
                msg["rom"] = rom
            elif self.view == "systems" and 0 <= self.sel < len(self.systems):
                msg["sys"] = self.systems[self.sel].name
        self._send(msg)

    # ---------- render ----------
    def _render_frame(self):
        if not hasattr(self, "_boot_t0"):
            self._boot_t0 = time.monotonic()
        if not getattr(self, "_panels_placed", False) and (time.monotonic() - self._boot_t0) < 8.0:
            # pre-placement BLACK gate: the SDL window maps fullscreen on DSI-2 (top)
            # on every (re)start and only a post-map move lands it on DSI-1 (lessons
            # 15/18 forbid a map-time move). Painting UI before the move is the boot
            # "catalog on top, then shifts down" flash -- paint nothing-black instead
            # so the stray window is invisible. 8s deadline: never wedge the UI black.
            sdl.SetRenderDrawColor(self.ren, 0, 0, 0, 255)
            sdl.RenderClear(self.ren)
            return
        if getattr(self, "_boot_hold", False):
            # boot reveal hold: panels are placed but the prewarm hasn't landed -- keep
            # showing the handoff frame so the reveal is a READY home (see __init__ note)
            if self.shot:
                self._boot_hold = False           # screenshot tool wants real UI, never held
            elif (time.monotonic() - getattr(self, "_placed_t", self._boot_t0)) < 12.0 \
                    and not self._boot_prewarm_ready():
                self._draw_boot_hold()
                return
            else:
                self._boot_hold = False
                if self._boot_hold_tex is not None and self._from_tex and self._scene_tex:
                    # fade FROM the held wallpaper frame INTO the live UI (mirrors
                    # _begin_fade, but the outgoing frame is the wallpaper, not a scene)
                    sdl.SetRenderTarget(self.ren, self._from_tex)
                    sdl.RenderCopy(self.ren, self._boot_hold_tex, None, None)
                    sdl.SetRenderTarget(self.ren, None)
                    self._fade_dur = 0.30
                    self._fade_until = time.monotonic() + 0.30
                if self._boot_hold_tex is not None:
                    try:
                        sdl.DestroyTexture(self._boot_hold_tex)
                    except Exception:
                        pass
                    self._boot_hold_tex = None
                print("[catalog] boot hold released -> ready home", file=sys.stderr, flush=True)
        sdl.SetRenderDrawColor(self.ren, BG[0], BG[1], BG[2], 255)
        sdl.RenderClear(self.ren)
        # warmth: center-bright radial canvas (Wii-menu idiom) instead of a flat field.
        # One full-screen blit of a baked 640x480 PNG; the flat clear above stays as the
        # fallback if the asset is missing.
        self._draw_canvas()
        if self.view == "fx":
            self._render_fx()
            return
        if self.view == "palpark":
            if self._palpark:
                self._palpark.draw()
            return
        if self.view == "settings":
            if self._settings:
                self._settings.draw()
            if self._prompt is not None:
                self._draw_prompt()
            return
        if self.view == "activity":
            self._render_activity()
            return
        if self.view == "home":
            self._render_home()
            return
        n = len(self._items())
        self._sc.set_max(self._max_scroll(n))

        # tiles (clipped below the header)
        hh = self._header_h()
        clip = sdl.Rect(0, hh, self.W, self.H - hh)
        sdl.RenderSetClipRect(self.ren, ctypes.byref(clip))
        if self.view == "systems":
            self._draw_home_banner()
        foc = -1
        for i in range(n):
            x, y, w, h = self._cell_rect(i)
            if y + h < hh or y > self.H:
                continue
            if i == self.sel:
                foc = i          # the bloomed card paints LAST so it never sits under a neighbor
                continue
            self._draw_tile(i, x, y, w, h)
        if foc >= 0:
            self._draw_tile(foc, *self._cell_rect(foc))
        sdl.RenderSetClipRect(self.ren, None)

        self._draw_header()
        self._draw_scrubber()
        self._draw_quick_letter()

    def _draw_scrubber(self):
        """A-Z fast-scroll rail down the games-view right edge: a floating rounded letter-strip
        (card idiom, so it reads clearly on the light grid) with the present letters; the active
        one goes accent + larger while dragging. Only shown once a list is long enough
        (_scrub_active). Purely a navigation overlay -- no data dependency."""
        if not self._scrub_active():
            return
        alpha = self._alpha_index()
        rx, ry, rw, rh = self._scrub_rect()
        th = self._th
        py, ph = ry + 4, rh - 8
        # a solid card-tint strip (visible, not a ghost) -- brighter while the finger is on it
        th.nine("game_shadow", rx, py - 3, rw - 2, ph + 6, 24, alpha=90)
        th.pill(rx + 2, py, rw - 4, ph, fill=theme.T["surface"],
                alpha=255 if self._scrubbing else 232)
        n = len(alpha)
        slot = ph / float(n)
        fs = max(9, min(13, int(slot * 0.76)))
        cx = rx + rw // 2
        for k, (letter, _gi) in enumerate(alpha):
            cy = int(py + (k + 0.5) * slot)
            on = self._scrubbing and letter == self._scrub_letter
            self._blit_text_c(letter, cx, cy, fs + (5 if on else 0),
                              theme.T["accent"] if on else theme.T["ink0"])

    def _draw_quick_letter(self):
        """QUICK SCROLL overlay: while ripping (3+ repeats), the grid dims under a scrim and
        the selection's first LETTER shows huge - the old ES fast-scroll feel. Alpha eases in
        and fades back out after the rip settles."""
        now = time.monotonic()
        target = 255.0 if (((self._nav_reps >= 3) or self._scrubbing) and now < self._qs_until
                           and self._qs_letter) else 0.0
        self._qs_a += (target - self._qs_a) * 0.22
        if self._qs_a < 4:
            self._qs_a = 0.0 if target == 0.0 else self._qs_a
            return
        a = int(self._qs_a)
        sdl.SetRenderDrawColor(self.ren, 10, 9, 15, int(a * 0.45))   # scrim (the fade)
        full = sdl.Rect(0, 0, self.W, self.H)
        sdl.RenderFillRect(self.ren, ctypes.byref(full))
        t = self._text_cached(self._qs_letter, 150, (255, 255, 255))
        if t:
            tex, tw, th = t
            sdl.SetTextureAlphaMod(tex, a)
            dst = sdl.Rect(int(self.W / 2 - tw / 2), int(self.H / 2 - th / 2), tw, th)
            sdl.RenderCopy(self.ren, tex, None, ctypes.byref(dst))

    def _draw(self, render=True):
        now = time.monotonic()
        self._tick_osd(now)
        self._tick_battery(now)
        self._tick_idle(now)
        if not render:
            return                    # render-on-demand: ticks ran; skip the repaint (nothing changed)
        fading = (self._scene_tex and self._from_tex
                  and self._fade_until > now and self._fade_dur > 0)
        if not fading:
            # FAST PATH - the entire time you're browsing/scrolling there is NO fade active, so
            # render the scene STRAIGHT to the screen. The old code rendered every frame into an
            # offscreen target AND copied it back to _from_tex "ready for the next fade"; on the
            # Mali tiler each target switch forces a tile-buffer flush, and doing that 3x EVERY
            # frame stalled the GPU enough to drop scrolling to ~19 FPS (slow + janky). _from_tex
            # is now snapshotted lazily in _begin_fade, so we pay that cost only at a transition.
            self._active_target = None
            self._draw_scene(now)
            self._draw_voice_overlay(now)
            self._draw_osd(now)
            self._draw_power_sheet(now)   # topmost (fast path -- the fade path has its own)
            sdl.RenderPresent(self.ren)
            return
        # FADE PATH - render the NEW scene into the offscreen target, then blend the frozen OLD
        # frame (_from_tex, captured at _begin_fade) OUT over it at falling alpha.
        self._active_target = self._scene_tex
        sdl.SetRenderTarget(self.ren, self._scene_tex)
        self._draw_scene(now)
        sdl.SetRenderTarget(self.ren, None)
        self._active_target = None
        sdl.RenderCopy(self.ren, self._scene_tex, None, None)
        a = int(255 * max(0.0, min(1.0, (self._fade_until - now) / self._fade_dur)))
        sdl.SetTextureAlphaMod(self._from_tex, a)
        sdl.RenderCopy(self.ren, self._from_tex, None, None)
        self._draw_voice_overlay(now)
        self._draw_osd(now)
        self._draw_power_sheet(now)   # topmost: covers every scene incl. now-playing
        sdl.RenderPresent(self.ren)

    def _draw_scene(self, now):
        # Exactly ONE view owns the frame: launching card -> now-playing -> browse grid.
        # The LAUNCHING card HOLDS until _bottom_playing (set by _begin_play at the REAL first frame,
        # GET_STATUS content_loaded) - NOT at _ra_started (that's only the TOP reveal) and NOT a
        # timer - so 'now playing 0:00' flips in lockstep with the game actually starting on top.
        if (self._game_running or self._queued_launch is not None) and not self._bottom_playing:
            self._draw_launching()          # also covers a QUEUED launch (held for es-refresh/teardown)
        elif self._game_running:
            self._draw_playing()
        else:
            self._render_frame()

    def _begin_fade(self, dur=0.18):
        """Start a crossfade FROM the CURRENT (pre-change) scene INTO whatever renders next frame.
        Snapshots the current scene into _from_tex HERE - the no-fade fast path no longer keeps a
        per-frame copy. The nav fades (systems<->games, grid->launching) call this BEFORE mutating
        state, so the snapshot is the OLD scene = a real fade; the few post-change callers (return,
        launching->now-playing) hard-cut, which is fine. Call right BEFORE a scene-defining change."""
        if self._from_tex and self._scene_tex:
            now = time.monotonic()
            self._active_target = self._from_tex
            sdl.SetRenderTarget(self.ren, self._from_tex)
            self._draw_scene(now)
            sdl.SetRenderTarget(self.ren, None)
            self._active_target = None
            self._fade_dur = dur
            self._fade_until = now + dur

    def _draw_playing(self):
        """BOTTOM-panel in-game surface: a PAGED view - page 0 = NOW PLAYING (status strip, art,
        info, quick actions, the kinetic savestate shelf), page 1 = ACHIEVEMENTS (full list).
        Horizontal swipe moves between pages with live drag + rubber-band + ease-out settle;
        mid-swipe both pages render to offscreen textures and composite with an offset."""
        fmap = {"np": self._draw_np_page, "ach": self._draw_ach_page,
                "guide": self._draw_guide_page, "disp": self._draw_disp_page,
                "kbd": self._draw_kbd_page, "pkmn": self._draw_pkmn_page}
        pages = tuple(fmap[k] for k in self._page_kinds())
        pos = max(0.0, min(float(len(pages) - 1), self._page_pos))
        near = int(round(pos))
        if abs(pos - near) < 0.004 or not (self._pg_tex_a and self._pg_tex_b):
            pages[near]()
        else:
            # mid-swipe: composite the two ADJACENT pages from offscreen textures
            left = min(len(pages) - 2, int(pos))
            # restore target = the scene texture _draw() was rendering into (or None on fallback)
            prev = self._active_target
            sdl.SetRenderTarget(self.ren, self._pg_tex_a)
            pages[left](with_strip=False)
            sdl.SetRenderTarget(self.ren, self._pg_tex_b)
            pages[left + 1](with_strip=False)
            sdl.SetRenderTarget(self.ren, prev)
            sdl.SetRenderDrawColor(self.ren, 15, 13, 20, 255)
            sdl.RenderClear(self.ren)
            xa = -int((pos - left) * self.W)
            for tex, dx in ((self._pg_tex_a, xa), (self._pg_tex_b, xa + self.W)):
                dst = sdl.Rect(dx, 0, self.W, self.H)
                sdl.RenderCopy(self.ren, tex, None, ctypes.byref(dst))
            # strip + page dots are CHROME, not content: PINNED while pages pan under them
            self._draw_status_strip()
            self._draw_page_dots()
        self._draw_toasts()
        if self._prompt is not None:   # wifi-password keyboard over the in-game page
            self._draw_prompt()
        if self._dim_a > 1:    # idle-dim overlay (any touch wakes; that touch is swallowed)
            sdl.SetRenderDrawColor(self.ren, 0, 0, 0, int(self._dim_a))
            full = sdl.Rect(0, 0, self.W, self.H)
            sdl.RenderFillRect(self.ren, ctypes.byref(full))

    def _draw_np_page(self, with_strip=True):
        sdl.SetRenderDrawColor(self.ren, 15, 13, 20, 255)
        sdl.RenderClear(self.ren)
        # dark-hero register: a faint top glow lifts the page off pure flatness
        self._th.vgrad(0, 0, self.W, 150, (27, 23, 37), theme.T["ink.bg"])
        g = self._now_playing
        # framed art card, LEFT -- the E3 display piece (white mat + shadow + gloss)
        aw, ah = 236, 177
        ax, ay = SHELF_PAD, 48
        self._th.nine("shadow_r12", ax - 16, ay - 12, aw + 32, ah + 32, 28, alpha=185)
        self._th.nine("card_r12", ax - 6, ay - 6, aw + 12, ah + 12, 13,
                      tint=theme.T["bg.base"])
        self._fill(ax, ay, aw, ah, (8, 8, 12))                       # matte behind art
        art = self._art_tex(g.image) if g else None
        if art:
            self._blit_fit(art, ax + 2, ay + 2, aw - 4, ah - 4)
        elif g:
            self._blit_text_c((g.name[:1] or "?").upper(), ax + aw // 2, ay + ah // 2 - 6,
                              74, (58, 52, 74))
        self._th.nine("gloss_r12", ax, ay, aw, int(ah * 0.55), 13)   # glass sheen
        # info column, RIGHT
        ix = ax + aw + 18
        iw = self.W - ix - SHELF_PAD
        if g:
            self._blit_text_l(g.name, ix, 64, 21, theme.T["dink0"], max_w=iw)
        sysline = self.cur_sys.fullname if self.cur_sys else ""
        try:
            gt = int(self._game_info.get("gametime") or 0)
        except (TypeError, ValueError):
            gt = 0
        if gt >= 60:   # lifetime playtime from ES gamelist metadata (this game, all sessions)
            played = f"{gt // 3600}h {gt % 3600 // 60}m played" if gt >= 3600 else f"{gt // 60}m played"
            sysline = f"{sysline}   -   {played}" if sysline else played
        self._blit_text_l(sysline, ix, 92, 13, (150, 146, 164), max_w=iw)
        # session timer = wall-clock since reveal MINUS paused spans (II PAUSED shouldn't tick up).
        # _paused_total accrues closed pause spans; add the open one if a pause is in progress.
        paused = self._paused_total + (time.monotonic() - self._pause_began if self._pause_began else 0.0)
        el = int(max(0.0, time.monotonic() - self._play_started - paused)) if self._play_started else 0
        hh, mm, ss = el // 3600, (el % 3600) // 60, el % 60
        clock = f"{hh}:{mm:02d}:{ss:02d}" if hh else f"{mm:02d}:{ss:02d}"
        self._blit_text_l(clock, ix, 137, 34, theme.T["dink1"])
        if self._ds_paused:   # overlay is true-pausing the game -> say so where SESSION sits
            self._blit_text_l("II PAUSED", ix + 118, 137, 11, (240, 200, 120))
        else:
            self._blit_text_l("SESSION", ix + 118, 137, 11, theme.T["accent"])
        if self._ra_state and not self._standalone:   # stale RA data must not label a DS game
            st = self._ra_state.get()
            if self._ra_not_logged_in(st):
                self._blit_text_l("Not logged in - open Settings > Achievements to sign in",
                                  ix, 172, 13, (240, 200, 120), max_w=iw)
            else:
                achs = st.get("achievements") or []
                if achs:
                    unl = len(st.get("unlocks") or {})
                    score = (st.get("user") or {}).get("score", 0)
                    self._blit_text_l(f"{unl} / {len(achs)} achievements   -   {score} pts",
                                      ix, 172, 13, (150, 146, 164), max_w=iw)
        if self._standalone:
            # live FPS moved to the status strip (universal slot); this line keeps the
            # active-shader readout only (DS games, drastouch-next export). Login nag rides
            # here too: DS/PSP need an RA account just like RetroArch does.
            st = self._ra_state.get() if self._ra_state else {}
            if self._ra_not_logged_in(st):
                self._blit_text_l("Not logged in - open Settings > Achievements to sign in",
                                  ix, 172, 13, (240, 200, 120), max_w=iw)
            elif self._shader_cur and self._shader_cur != "none":
                self._blit_text_l(self._shader_cur, ix, 172, 13, (150, 146, 164), max_w=iw)
        for (rx, ry, rw, rh, action, label) in self._qa_rects():
            hot = self._qa_flash.get(action, 0) > time.monotonic()
            if action == "quit" and time.monotonic() < self._quit_closing_at:
                label, hot = "CLOSING...", True          # QUIT-3: visible goodbye while we kill
            elif action == "quit" and time.monotonic() < self._quit_arm_at:
                label, hot = "TAP AGAIN", True
            if action == "ff" and self._ds_paused:   # FF is dead while the game is frozen
                self._th.pill(rx, ry, rw, rh, fill=(24, 22, 31))
                self._blit_text_c(label, rx + rw // 2, ry + rh // 2, 13, (92, 88, 106))
                continue
            on = hot or (action == "fill" and self._psp_fill == "crop")   # FILL stays lit while enabled
            self._th.pill(rx, ry, rw, rh, fill=ACCENT if on else (40, 37, 52), gloss=on)
            self._blit_text_c(label, rx + rw // 2, ry + rh // 2, 13,
                              theme.on_color(ACCENT) if on else theme.T["dink1.dim"])
        if self._sa_layout != "port" and not self._ra_hardcore:
            # ports manage their own saves; HARDCORE sessions ban savestate loading (RA rule)
            # -> no (dead) savestate shelf either way
            self._draw_shelf()
        # Hint must match what THIS layout actually honors (HINT-1): the FUNCTION double-tap
        # is span-only (overlay chord), and RA games drain the pad -- FUNCTION+START never
        # fires for them, so point RA at GAME MENU (their only pause/quit affordance).
        if self._sa_layout == "span":
            hint = "double-tap FUNCTION to resume   -   swipe right: settings   -   swipe left: achievements / guides"
        elif self._standalone:
            hint = "tap QUIT GAME twice to exit   -   swipe right: settings   -   swipe left: achievements / guides"
        else:
            hint = "GAME MENU: pause / quit   -   swipe right: settings   -   swipe left: achievements / guides"
        self._blit_text_c(hint, self.W // 2, 462, 11, (110, 105, 126))
        if with_strip:
            self._draw_status_strip()
            self._draw_page_dots()

    # ---------- in-game SETTINGS page (DS: shader chips + full settings_model) ----------

    def _igs_context(self):
        """Settings context for the RUNNING game: its native emulator (DraStic/PPSSPP/
        Azahar via _SETTINGS_EMU) or None -> the default RetroArch/global set, plus the
        system name so EMU rows can scope to this system. cur_sys is set by both the
        launch path and _adopt_running_game, so it is always the running game's system."""
        sysname = self.cur_sys.name if self.cur_sys else None
        return {"emulator": self._SETTINGS_EMU.get(sysname) if sysname else None,
                "system": sysname}

    def _igs_is_ds(self):
        """The DraStic-hook shader chip grid (rides the DS hook ctl file)."""
        return self._standalone and self._sa_layout == "span"

    def _igs_is_ra(self):
        """The RetroArch shader chip grid: any RA-launched game (netcmd SET_SHADER path,
        verified live 2026-07-05 -- same instant-apply feel as the DS hook)."""
        return self._game_running and not self._standalone

    def _igs_cats(self):
        """(key, label, desc) for the in-game SETTINGS root: on DS/RA the SHADER category
        (chip grid, applies LIVE -- DS via the hook ctl file, RA via netcmd) + every
        settings_model category for the RUNNING emulator (same rows/widgets/stores as the
        menu-side Settings)."""
        cats = []
        if fx_registry is not None and self._igs_is_ds():
            cats.append(("_shader", "Shader", "pixel shader - LIVE - now: %s"
                         % (self._shader_cur or "none")))
        elif fx_registry is not None and self._igs_is_ra():
            sysname = self.cur_sys.name if self.cur_sys else ""
            label = "Shader + Overlay" if fx_registry.overlays_for(sysname) else "Shader"
            cats.append(("_shader", label, "shader chips - LIVE - now: %s"
                         % self._disp_label(self._ra_shader_current())))
        if settings_model is not None:
            try:
                for c in settings_model.categories_for(self._igs_context()):
                    cats.append((c.key, c.label, c.desc))
            except Exception as e:
                print(f"[catalog] igs cats err: {e}", file=sys.stderr, flush=True)
        return cats

    IGS_GRID_TOP = 96              # first card row y
    IGS_GRID_BOT_PAD = 50          # page dots / hint chrome below the grid

    def _igs_root_rects(self):
        """Category card rects for the SETTINGS root (draw + tap share this layout).
        SCROLLS since 2026-07-02 pm: 14 cards (shader + 6 DraStic + 7 device cats incl.
        Network/Power/Library/About) no longer fit one screen. Also maintains the scroll
        max so draw and tap always agree with the physics."""
        rects = []
        cw = (self.W - SHELF_PAD * 2 - 12) // 2
        ch, gap = 56, 8
        x0, y0 = SHELF_PAD, self.IGS_GRID_TOP
        cats = self._igs_cats()
        off = int(self._igs_root_sc.offset)
        for i, (key, label, desc) in enumerate(cats):
            col, row = i % 2, i // 2
            rects.append((x0 + col * (cw + 12), y0 + row * (ch + gap) - off, cw, ch,
                          key, label, desc))
        n_rows = (len(cats) + 1) // 2
        view_h = self.H - y0 - self.IGS_GRID_BOT_PAD
        self._igs_root_sc.set_max(max(0, n_rows * (ch + gap) - gap - view_h))
        return rects

    def _igs_root_tap(self, x, y):
        for (rx, ry, rw, rh, key, label, _desc) in self._igs_root_rects():
            if rx <= x <= rx + rw and ry <= y <= ry + rh:
                if key == "_shader":
                    self._igs_mode = "shader"
                    self._fx_cat = None  # re-open on the category holding the value
                else:
                    self._ensure_igsv()
                    if self._igsv is None:
                        return
                    # context BEFORE on_show (on_show reads it for the default scope)
                    self._igsv.set_context(self._igs_context())
                    self._igsv.on_show()
                    self._igsv.select_category(key)
                    self._igs_mode = "sv"
                if self._haptic:
                    self._haptic.play("select")
                return

    def _igs_tap(self, x, y):
        """Tap router for the SETTINGS page body (sv-mode taps go through the
        SettingsView press/release pair instead, never here)."""
        if self._igs_mode == "shader":
            if y < 92:                   # header band = back to the category root
                self._igs_mode = "root"
                if self._haptic:
                    self._haptic.play("back")
            else:
                self._disp_tap(x, y)
            return
        if self._igs_mode == "sv":
            return
        self._igs_root_tap(x, y)

    # FX browser: the curation (chips, categories, credits, perf tiers) lives in
    # fx_registry.py -- this class is only the shell (pills + cards + the proven
    # apply paths). Values stay the exact setsettings.sh formats, so persistence
    # (<sys>.shaderset / <sys>.overlayset / nds.shader) is unchanged.
    FX_PILL_Y = 100       # category pill row (below the header + sub line)
    FX_PILL_H = 26
    FX_GRID_TOP = 140     # first chip card row

    @staticmethod
    def _disp_label(name):
        """Short chip label: DS hook names pass through; RA preset paths -> file stem."""
        if not name or name == "none":
            return "none"
        return name.rsplit("/", 1)[-1].removesuffix(".glslp")

    def _fx_cfg_value(self, key, rom=None):
        """Raw effective value for an FX key, firmware resolution order:
        per-game (`<sys>["<rom>"].<key>`, when rom given) > <sys>.<key> > global.<key>
        > None. First match wins per tier, mirroring setsettings' get_setting.
        Raw-line read like _batt_warn_cfg (cheap, no snapshot dependency)."""
        sysname = self._fx_sysname()
        try:
            with open(syscfg.SYSTEM_CFG) as f:
                lines = f.read().splitlines()
        except OSError:
            return None
        prefs = []
        if sysname and rom:
            prefs.append('%s["%s"].%s=' % (sysname, rom, key))
        if sysname:
            prefs.append("%s.%s=" % (sysname, key))
        prefs.append("global.%s=" % key)
        for pref in prefs:
            for ln in lines:
                if ln.startswith(pref):
                    return ln[len(pref):].strip() or None
        return None

    def _fx_rom(self):
        """The running ROM's basename -- the exact token setsettings matches per-game
        keys against (runemu passes the path; setsettings keeps `${2##*/}`). None in
        menu scope / no game."""
        if self._fx_menu_sys or not self._game_running:
            return None
        p = (self._game_info or {}).get("path") or ""
        return p.rsplit("/", 1)[-1] or None

    def _fx_persist(self, key, value):
        """Persist an FX pick honoring the scope toggle. Game scope writes the per-game
        key DIVERGENCE-ONLY (a value equal to the system-effective one clears the
        per-game override, so it keeps inheriting); system scope writes <sys>.<key>."""
        sysname = self._fx_sysname()
        if not sysname:
            return
        rom = self._fx_rom() if self._fx_game_scope else None
        if rom:
            gkey = '%s["%s"].%s' % (sysname, rom, key)
            eff = self._fx_cfg_value(key) or "none"   # what clearing would inherit
            if value == eff:
                syscfg.clear_key(gkey)
            else:
                syscfg.set_key(gkey, value)
        else:
            syscfg.set_key("%s.%s" % (sysname, key), value)

    def _ra_shader_current(self):
        """The FX scope's effective shaderset (per-game > sys > global > none), cached
        per launch; the cache is also the tap mirror so the grid highlights instantly.
        In menu-FX mode the same cache serves the _fx_menu_sys scope (reset on open/close)."""
        if self._ra_shader_cur is None:
            self._ra_shader_cur = self._fx_cfg_value("shaderset", rom=self._fx_rom()) or "none"
        return self._ra_shader_cur

    def _ra_overlay_current(self):
        """The FX scope's effective overlayset, cached like _ra_shader_current."""
        if self._ra_overlay_cur is None:
            self._ra_overlay_cur = self._fx_cfg_value("overlayset", rom=self._fx_rom()) or "none"
        return self._ra_overlay_cur

    def _ra_videofilter_current(self):
        """The FX scope's effective videofilter, cached like _ra_shader_current."""
        if self._ra_filter_cur is None:
            self._ra_filter_cur = self._fx_cfg_value("videofilter", rom=self._fx_rom()) or "none"
        return self._ra_filter_cur

    def _fx_apply_filter(self, value):
        """SIGNAL chip pick: honest next-launch write. setsettings.sh resolves the bare
        filename against the core's bitness dir at game start (<sys>.videofilter)."""
        self._ra_filter_cur = value
        try:
            self._fx_persist("videofilter", value)
        except Exception as e:
            print(f"[catalog] videofilter persist failed: {e}", file=sys.stderr, flush=True)

    def _fx_sysname(self):
        """The system the FX browser is scoped to: the menu-side scope when set (opened
        from Settings), else the running game's system."""
        if self._fx_menu_sys:
            return self._fx_menu_sys
        return self.cur_sys.name if self.cur_sys else None

    def _fx_blocks(self):
        """Ordered ((Cat, (Fx...)), ...) for the active context; () without registry.
        Menu scope is always an RA system (the FX row only shows for RA-driven grids)."""
        if fx_registry is None:
            return ()
        if self._fx_menu_sys:
            return fx_registry.ra_browser(self._fx_menu_sys)
        if self._igs_is_ds():
            return fx_registry.ds_browser()
        return fx_registry.ra_browser(self.cur_sys.name if self.cur_sys else "")

    def _fx_current(self, cat_key):
        """The value the browser should mark as ON for a category (overlay has its own
        store; every shader category shares the one live shader slot)."""
        if cat_key == "overlay":
            return self._ra_overlay_current()
        if cat_key == "signal":
            return self._ra_videofilter_current()
        if self._igs_is_ds() and not self._fx_menu_sys:
            return self._shader_cur or "none"
        return self._ra_shader_current()

    def _fx_active_cat(self, blocks):
        """The open category: the last tapped one, else the one holding the current
        shader (so the page opens showing what's applied), else the first."""
        keys = [c.key for c, _ in blocks]
        if self._fx_cat in keys:
            return self._fx_cat
        cur = self._fx_current("")
        if cur and cur != "none":
            for c, entries in blocks:
                if any(fx.value == cur for fx in entries):
                    return c.key
        return keys[0] if keys else None

    def _fx_entries(self, blocks, cat_key):
        """Chip list for one category; OVERLAY and SIGNAL grow an explicit Off chip
        (each has its own store, so the header OFF pill doesn't cover them)."""
        for c, entries in blocks:
            if c.key == cat_key:
                if cat_key == "overlay" and fx_registry is not None:
                    off = fx_registry.Fx("none", "Off", "no overlay art", "", 0, False)
                    return (off,) + tuple(entries)
                if cat_key == "signal" and fx_registry is not None:
                    off = fx_registry.Fx("none", "Off", "no CPU filter", "", 0, False)
                    return (off,) + tuple(entries)
                return tuple(entries)
        return ()

    def _fx_pill_rects(self, blocks):
        """[(x, y, w, h, key, label)] for the OFF pill + category pills (draw + tap
        share this layout; widths follow the real rendered label width)."""
        rects = []
        x, y, h = SHELF_PAD, self.FX_PILL_Y, self.FX_PILL_H
        for key, label in [("_off", "OFF")] + [(c.key, c.label) for c, _ in blocks]:
            t = self._text_cached(label, 12, theme.T["dink1"])
            w = (t[1] if t else 8 * len(label)) + 26
            rects.append((x, y, w, h, key, label))
            x += w + 8
        return rects

    def _fx_scope_rect(self):
        """Right-aligned scope-toggle pill rect (draw + tap share). None when per-game
        scope doesn't apply: menu page (no game), DS hook context (nds.shader is one
        global slot), or the running ROM is unknown."""
        if self._fx_menu_sys or not self._igs_is_ra() or not self._fx_rom():
            return None
        label = "THIS GAME" if self._fx_game_scope \
            else "ALL " + ((self._fx_sysname() or "system").upper())
        t = self._text_cached(label, 12, theme.T["dink1"])
        w = (t[1] if t else 8 * len(label)) + 26
        return (self.W - SHELF_PAD - w, self.FX_PILL_Y, w, self.FX_PILL_H, label)

    def _fx_card_rects(self, entries):
        """Chip card rects (draw + tap share this layout). Registry curation keeps
        every category <= 8 chips = 4 rows, so the grid never needs to scroll."""
        rects = []
        cw = (self.W - SHELF_PAD * 2 - 12) // 2
        ch, gap = 64, 10
        x0, y0 = SHELF_PAD, self.FX_GRID_TOP
        for i, fx in enumerate(entries):
            col, row = i % 2, i // 2
            rects.append((x0 + col * (cw + 12), y0 + row * (ch + gap), cw, ch, fx))
        return rects

    def _fx_apply_shader(self, name):
        """Live shader switch + persist -- the proven paths. DS: hook ctl file +
        nds.shader (+ the 0.25s soft-burst blink when paused). RA: netcmd SET_SHADER
        (verified frame-accurate 2026-07-05) + the running system's shaderset."""
        if self._igs_is_ds():
            self._shader_cur = name
            try:
                with open("/tmp/dshook_shader", "w") as f:
                    f.write(name + "\n")
            except OSError as e:
                print(f"[catalog] shader ctl write failed: {e}", file=sys.stderr, flush=True)
            try:
                syscfg.set_key("nds.shader", name)
            except Exception as e:
                print(f"[catalog] shader persist failed: {e}", file=sys.stderr, flush=True)
            if self._ds_paused:
                # a frozen game can't render the new shader (the hook's ctl poll lives
                # in SDL_RenderPresent) -> BLINK the game awake: the hook polls every
                # 6 frames, so 0.25s guarantees a re-shaded frame presents before
                # _tick_ingame re-freezes. Soft burst = focus never moves.
                self._ds_resume()
                self._ds_repause_at = time.monotonic() + 0.25
                self._ds_soft_burst = True
            return
        self._ra_shader_cur = name
        if self._ra and not self._fx_menu_sys:   # menu scope: no game -> persist only
            try:
                self._ra.set_shader("/tmp/shaders/stock.glsl" if name == "none"
                                    else "/tmp/shaders/" + name)
            except Exception as e:
                print(f"[catalog] RA set_shader failed: {e}", file=sys.stderr, flush=True)
        sysname = self._fx_sysname()
        if sysname:
            try:
                self._fx_persist("shaderset", name)
            except Exception as e:
                print(f"[catalog] shaderset persist failed: {e}", file=sys.stderr, flush=True)

    @staticmethod
    def _fx_write_viewports():
        """Materialize fx_registry's OVERLAY_VIEWPORT canon as the tsv runemu-fps.sh
        greps at launch (the appendconfig viewport inject -- the ONLY config path
        RA honors a custom_viewport from on this firmware). Idempotent + atomic;
        called at boot and on every overlay apply so the card never drifts from
        the deployed registry."""
        if fx_registry is None:
            return
        try:
            body = fx_registry.viewport_tsv()
            path = fx_registry.VIEWPORT_TSV
            try:
                with open(path, "r", encoding="utf-8") as f:
                    if f.read() == body:
                        return
            except OSError:
                pass
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(body)
            os.replace(tmp, path)
        except Exception as e:
            print(f"[catalog] fx viewport tsv write failed: {e}", file=sys.stderr, flush=True)

    def _fx_apply_overlay(self, value):
        """Overlay pick: honest next-launch write. setsettings.sh set_overlay turns
        <sys>.overlayset into input_overlay=/storage/overlays/<value> at game start.
        FIRMWARE TRAP (found live 2026-07-07): an UNSET bezel key makes set_overlay
        fall into write_bezel_config and exit before ever reading overlayset -- so
        every overlay write also pins global.bezel=none (idempotent).
        POSITIONING (2026-07-09): the game lands IN a shell's window because
        runemu-fps.sh injects aspect_ratio_index=23 + custom_viewport into the
        per-launch appendconfig, keyed off <sys>.overlayset via fx_viewports.tsv.
        Off returns overlayset to none and the next launch simply skips the inject."""
        self._ra_overlay_cur = value
        sysname = self._fx_sysname()
        if sysname:
            try:
                syscfg.set_key("global.bezel", "none")
                self._fx_persist("overlayset", value)
            except Exception as e:
                print(f"[catalog] overlayset persist failed: {e}", file=sys.stderr, flush=True)
            if fx_registry is not None:
                try:
                    # purge any stale override the DEAD 2026-07-07 bias mechanism
                    # materialized (a leftover would fight the appendconfig inject),
                    # and refresh the viewport tsv the inject reads.
                    rom = self._fx_rom() if self._fx_game_scope else None
                    stem = rom.rsplit(".", 1)[0] if rom else None
                    fx_registry.apply_overlay_wiring(sysname, value, game_stem=stem)
                    self._fx_write_viewports()
                except Exception as e:
                    print(f"[catalog] overlay wiring failed: {e}", file=sys.stderr, flush=True)

    def _disp_tap(self, x, y):
        """FX browser tap: scope toggle, OFF pill (shader off, instantly -- the one-tap
        escape), category pills, then chip cards (shaders live, overlays next-launch)."""
        blocks = self._fx_blocks()
        if not blocks:
            return
        sr = self._fx_scope_rect()
        if sr:
            srx, sry, srw, srh, _slabel = sr
            if srx <= x <= srx + srw and sry <= y <= sry + srh:
                self._fx_game_scope = not self._fx_game_scope
                if self._haptic:
                    self._haptic.play("toggle_on" if self._fx_game_scope else "toggle_off")
                return
        for (rx, ry, rw, rh, key, _label) in self._fx_pill_rects(blocks):
            if rx <= x <= rx + rw and ry <= y <= ry + rh:
                if key == "_off":
                    self._fx_apply_shader("none")
                else:
                    self._fx_cat = key
                if self._haptic:
                    self._haptic.play("select")
                return
        cat = self._fx_active_cat(blocks)
        for (rx, ry, rw, rh, fx) in self._fx_card_rects(self._fx_entries(blocks, cat)):
            if rx <= x <= rx + rw and ry <= y <= ry + rh:
                if cat == "overlay":
                    self._fx_apply_overlay(fx.value)
                elif cat == "signal":
                    self._fx_apply_filter(fx.value)
                else:
                    self._fx_apply_shader(fx.value)
                if self._haptic:
                    self._haptic.play("select")
                return

    def _draw_fx_body(self, next_launch_all=False):
        """The FX browser body (title + sub + pills + chip cards) -- shared by the in-game
        page (live apply) and the menu-side view (next_launch_all=True: no game running,
        so EVERY chip carries the honest next-launch tag and the sub line says so)."""
        blocks = self._fx_blocks()
        has_ovl = any(c.key == "overlay" for c, _ in blocks)
        sysname = (self._fx_sysname() or "this system").upper()
        title = "SHADER + OVERLAY" if has_ovl else "SHADER"
        if next_launch_all:
            title = sysname + "  -  " + title
        self._blit_text_l(title, SHELF_PAD, 48, 21, theme.T["dink0"])
        cat = self._fx_active_cat(blocks)
        game_scope = self._fx_game_scope and not next_launch_all and self._fx_rom()
        sticks = "for THIS game only" if game_scope else f"for {sysname} games"
        if next_launch_all:
            sub = f"< back   -   picks apply at the NEXT launch of {sysname} games"
        elif cat == "overlay":
            sub = f"< back   -   overlay art loads at the NEXT launch, sticks {sticks}"
        elif cat == "signal":
            sub = f"< back   -   CPU filter loads at the NEXT launch, sticks {sticks}"
        elif self._igs_is_ds():
            sub = "< back   -   applies live to the running game, sticks for all DS games"
        else:
            sub = f"< back   -   applies live to the running game, sticks {sticks}"
        self._blit_text_l(sub, SHELF_PAD, 76, 12, theme.T["dink2"])
        if not blocks:
            self._blit_text_c("shader catalog unavailable", self.W // 2, self.H // 2,
                              15, theme.T["dink2"])
        cur_sh = self._fx_current("")
        for (rx, ry, rw, rh, key, label) in self._fx_pill_rects(blocks):
            on = (cur_sh in ("", "none") if key == "_off" else key == cat)
            self._th.pill(rx, ry, rw, rh,
                          fill=theme.T["accent"] if on else theme.T["key"])
            self._blit_text_c(label, rx + rw // 2, ry + rh // 2, 12,
                              theme.on_color(theme.T["accent"]) if on else theme.T["dink1"])
        sr = None if next_launch_all else self._fx_scope_rect()
        if sr:
            rx, ry, rw, rh, label = sr
            on = self._fx_game_scope
            self._th.pill(rx, ry, rw, rh,
                          fill=theme.T["accent"] if on else theme.T["key"])
            self._blit_text_c(label, rx + rw // 2, ry + rh // 2, 12,
                              theme.on_color(theme.T["accent"]) if on else theme.T["dink1"])
        cur = self._fx_current(cat)
        perf_ink = {1: theme.T["dink3"], 2: theme.T["warn"], 3: theme.T["danger"]}
        for (rx, ry, rw, rh, fx) in self._fx_card_rects(self._fx_entries(blocks, cat)):
            on = (fx.value == cur)
            self._th.card(rx, ry, rw, rh, r=12, shadow=1,
                          fill=theme.T["accent"] if on else theme.T["surface.ink"])
            fg = theme.on_color(theme.T["accent"]) if on else theme.T["key.ink"]
            dim = theme.mix(theme.on_color(theme.T["accent"]), theme.T["accent"], 0.35) if on \
                else theme.T["dink2"]
            self._blit_text_l(fx.label, rx + 14, ry + 14, 15, fg, max_w=rw - 74)
            self._blit_text_l(fx.blurb, rx + 14, ry + 34, 11, dim, max_w=rw - 28)
            if fx.credit:
                self._blit_text_l("by " + fx.credit, rx + 14, ry + 52, 10,
                                  dim if on else theme.T["dink3"], max_w=rw - 96)
            if fx.perf and fx_registry is not None:
                self._blit_text_r(fx_registry.PERF_LABEL.get(fx.perf, ""),
                                  rx + rw - 12, ry + 14, 10,
                                  theme.on_color(theme.T["accent"]) if on else perf_ink.get(fx.perf))
            if (next_launch_all or cat in ("overlay", "signal")) and fx.value != "none":
                self._blit_text_r("next launch", rx + rw - 12, ry + 52, 10,
                                  theme.on_color(theme.T["accent"]) if on else theme.T["warn"])

    def _render_fx(self):
        """Menu-side FX browser page (view == 'fx'): the shared FX body on the settings
        background, every chip honestly tagged next-launch (no running game to re-shade)."""
        bg = theme.T["ink.bg"]
        sdl.SetRenderDrawColor(self.ren, bg[0], bg[1], bg[2], 255)
        sdl.RenderClear(self.ren)
        self._draw_fx_body(next_launch_all=True)

    def _draw_disp_page(self, with_strip=True):
        """In-game SETTINGS page: root category grid -> the FX browser (categorized
        shader + overlay chips, re-shades the RUNNING game live) or a pinned
        SettingsView category (the same rows/widgets/toasts as the menu Settings)."""
        bg = theme.T["ink.bg"]
        sdl.SetRenderDrawColor(self.ren, bg[0], bg[1], bg[2], 255)
        sdl.RenderClear(self.ren)
        if self._igs_mode == "sv" and self._igsv is not None:
            if self._igsv.at_top:
                self._igs_mode = "root"  # backed out of the category -> our root
            else:
                self._igsv.draw()
                if with_strip:
                    self._draw_status_strip()
                    self._draw_page_dots()
                return
        if self._igs_mode == "shader":
            self._draw_fx_body()
        else:
            self._blit_text_l("SETTINGS", SHELF_PAD, 48, 21, theme.T["dink0"])
            emu = self._igs_context().get("emulator")
            sub = {
                "drastic": "DraStic - Nintendo DS   -   Shader applies LIVE; other rows apply next launch",
                "ppsspp": "PPSSPP - Sony PSP   -   emulator rows apply next launch; device rows are live",
                "azahar": "Azahar - Nintendo 3DS   -   emulator rows apply next launch; device rows are live",
            }.get(emu, "RetroArch   -   emulator rows apply next launch; device rows are live")
            self._blit_text_l(sub, SHELF_PAD, 76, 12, (150, 146, 164))
            view_h = self.H - self.IGS_GRID_TOP - self.IGS_GRID_BOT_PAD
            clip = sdl.Rect(0, self.IGS_GRID_TOP, self.W, view_h)
            sdl.RenderSetClipRect(self.ren, ctypes.byref(clip))
            for (rx, ry, rw, rh, key, label, desc) in self._igs_root_rects():
                if ry + rh < self.IGS_GRID_TOP or ry > self.IGS_GRID_TOP + view_h:
                    continue
                self._fill(rx, ry, rw, rh, (36, 33, 47))
                self._blit_text_l(label, rx + 14, ry + 10, 15, theme.T["key.ink"],
                                  max_w=rw - 28)
                self._blit_text_l(desc, rx + 14, ry + 32, 11, (140, 136, 154),
                                  max_w=rw - 28)
            sdl.RenderSetClipRect(self.ren, None)
            if self._igs_root_sc.max > 0:      # thin scroll hint on the right edge
                frac = self._igs_root_sc.offset / self._igs_root_sc.max
                th = max(24, int(view_h * view_h / (view_h + self._igs_root_sc.max)))
                ty = self.IGS_GRID_TOP + int((view_h - th) * max(0.0, min(1.0, frac)))
                self._fill(self.W - 5, ty, 3, th, ACCENT)
        if with_strip:
            self._draw_status_strip()
            self._draw_page_dots()

    def _draw_ach_page(self, with_strip=True):
        sdl.SetRenderDrawColor(self.ren, 15, 13, 20, 255)
        sdl.RenderClear(self.ren)
        if self._ach:
            self._ach.draw()
        else:
            self._blit_text_c("RetroAchievements unavailable", self.W // 2, self.H // 2,
                              15, (150, 146, 164))
        if with_strip:
            self._draw_status_strip()
            self._draw_page_dots()

    def _draw_guide_page(self, with_strip=True):
        """Page 2: GUIDES (the Pixel Guide answer) - a list of classic GameFAQs TXT
        walkthroughs matched to the RUNNING game (LAN guides-server), opening into
        a mono-font reader with kinetic vertical scroll + per-guide resume."""
        sdl.SetRenderDrawColor(self.ren, 15, 13, 20, 255)
        sdl.RenderClear(self.ren)
        go = self._guide_open
        if go:
            self._draw_guide_reader(go)
        else:
            self._draw_guide_list()
        if with_strip:
            self._draw_status_strip()
            self._draw_page_dots()

    def _guide_card_rows(self, ents):
        """(y, entry) pairs for the scrollable guide-card list (shared by draw + tap)."""
        off = int(self._guide_sc.offset)
        step = GUIDE_CARD_H + GUIDE_CARD_GAP
        return [(GUIDE_LIST_TOP + i * step - off, e) for i, e in enumerate(ents)]

    def _draw_guide_list(self):
        self._blit_text_l("GUIDES", SHELF_PAD, 48, 21, theme.T["dink0"])
        ents = self._guides.entries() if self._guides else []
        if not ents:
            msg = ("no guides found for this game" if self._guides
                   else "guides module unavailable")
            self._blit_text_c(msg, self.W // 2, self.H // 2, 14, (110, 105, 126))
            return
        view_h = GUIDE_LIST_BOT - GUIDE_LIST_TOP
        step = GUIDE_CARD_H + GUIDE_CARD_GAP
        self._guide_sc.set_max(max(0, len(ents) * step - GUIDE_CARD_GAP - view_h))
        clip = sdl.Rect(0, GUIDE_LIST_TOP - 4, self.W, view_h + 8)
        sdl.RenderSetClipRect(self.ren, ctypes.byref(clip))
        cw = self.W - 2 * SHELF_PAD
        for (ry, e) in self._guide_card_rows(ents):
            if ry + GUIDE_CARD_H < GUIDE_LIST_TOP - 8 or ry > GUIDE_LIST_BOT + 4:
                continue
            self._fill(SHELF_PAD, ry, cw, GUIDE_CARD_H, (28, 26, 38))
            title = e.get("gtype") or "FAQ"
            if e.get("version"):
                title += f"   ·   v{e['version']}"
            self._blit_text_l(title, SHELF_PAD + 14, ry + 17, 14,
                              theme.T["dink1"], max_w=cw - 150)
            sub = []
            if e.get("author"):
                sub.append(f"by {e['author']}")
            if e.get("updated"):
                sub.append(e["updated"])
            if e.get("kb"):
                sub.append(f"{e['kb']} KB")
            self._blit_text_l("   ·   ".join(sub) if sub else f"FAQ #{e['id']}",
                              SHELF_PAD + 14, ry + 38, 11, (140, 136, 156), max_w=cw - 140)
            frac = float(e.get("frac") or 0.0)
            if e["state"] == "cached" and 0.02 < frac < 0.97:
                tag, col = f"{int(frac * 100)}%  RESUME", ACCENT
            else:
                tag, col = {"cached": ("READ", ACCENT),
                            "remote": ("DOWNLOAD", (150, 146, 164)),
                            "fetching": ("FETCHING...", ACCENT),
                            "error": ("RETRY", theme.T["danger"])}[e["state"]]
            self._blit_text_r(tag, self.W - SHELF_PAD - 14, ry + GUIDE_CARD_H // 2, 12, col)
            if e["state"] == "cached" and frac > 0.02:   # thin read-progress bar
                self._fill(SHELF_PAD, ry + GUIDE_CARD_H - 3,
                           int(cw * min(1.0, frac)), 3, ACCENT)
        sdl.RenderSetClipRect(self.ren, None)

    def _draw_guide_reader(self, go):
        if go.get("loading"):
            self._blit_text_c("loading...", self.W // 2, self.H // 2, 14, (110, 105, 126))
            return
        # text window: blit pre-rendered pixel-range block textures at the scroll offset
        # (_guide_ensure_blocks renders them at tick time, outside the scene pass)
        bh = GUIDE_BLOCK_H
        off = int(self._guide_sc.offset)
        first = max(0, off // bh)
        clip = sdl.Rect(0, GUIDE_TOP - 2, self.W, self.H - GUIDE_TOP + 2)
        sdl.RenderSetClipRect(self.ren, ctypes.byref(clip))
        y = GUIDE_TOP - (off - first * bh)
        bi = first
        while y < self.H and bi * bh < self._guide_total:
            tex = self._guide_blocks.get(bi)
            if tex:
                dst = sdl.Rect(0, y, self.W, bh)
                sdl.RenderCopy(self.ren, tex, None, ctypes.byref(dst))
            y += bh
            bi += 1
        # search-hit highlights: line-level accent washes (bisect the sorted hit ys
        # to only touch the visible window - "the" can have thousands of hits)
        fnd = self._guide_find
        if fnd and fnd["hits"]:
            hys = fnd["hys"]
            lo_i = bisect.bisect_left(hys, off - 30)
            hi_i = bisect.bisect_right(hys, off + (self.H - GUIDE_TOP))
            for hi2 in range(lo_i, hi_i):
                li = fnd["hits"][hi2]
                ey, eh, _, _, ex2 = self._guide_lay[li]
                a = 96 if hi2 == fnd["cur"] else 42
                sdl.SetRenderDrawColor(self.ren, ACCENT[0], ACCENT[1], ACCENT[2], a)
                hr2 = sdl.Rect(max(0, ex2 - 4), GUIDE_TOP + ey - off - 1,
                               self.W - max(0, ex2 - 4) - 8, eh)
                sdl.RenderFillRect(self.ren, ctypes.byref(hr2))
        sdl.RenderSetClipRect(self.ren, None)
        # bottom fade band: text dissolves into the bg under the page dots
        for k in range(11):
            a = int(255 * (k + 1) / 11.0)
            sdl.SetRenderDrawColor(self.ren, 15, 13, 20, a)
            fr = sdl.Rect(0, self.H - GUIDE_BOT_FADE + k * 4, self.W, 4)
            sdl.RenderFillRect(self.ren, ctypes.byref(fr))
        # reader header (under the status strip): back / label / % + FIND + INDEX
        self._fill(0, 30, self.W, 32, (10, 9, 15))
        self._blit_text_c("‹", 18, 46, 22, ACCENT)
        self._blit_text_l("Back", 32, 46, 12, (150, 146, 164))
        xr = self.W - 14
        if self._guide_toc or go.get("mode") == "raw":   # raw keeps the door to PRETTY
            xr -= self._blit_text_r("INDEX", xr, 46, 12, ACCENT) + 14
        if not go.get("loading"):
            xr -= self._blit_text_r("FIND", xr, 46, 12, ACCENT) + 14
        smax = self._guide_sc.max
        if smax > 0:
            pct = int(round(100.0 * min(1.0, max(0.0, self._guide_sc.offset / smax))))
            self._blit_text_r(f"{pct}%", xr, 46, 11, (150, 146, 164))
        self._blit_text_c(go["label"], self.W // 2, 46, 12, theme.T["dink1"],
                          max_w=self.W - 400)
        if self._guide_toc_open:
            self._draw_guide_toc(go)
        elif self._guide_find:
            self._draw_guide_find()

    def _draw_guide_toc(self, go):
        """The INDEX overlay: tappable section list (the beautifier's h1 headings) +
        the view-mode toggle footer. Kinetic via _toc_sc; current section highlighted."""
        sdl.SetRenderDrawColor(self.ren, 8, 7, 12, 222)
        r = sdl.Rect(0, 62, self.W, self.H - 62)
        sdl.RenderFillRect(self.ren, ctypes.byref(r))
        top, bot = 70, self.H - 48
        self._toc_sc.set_max(max(0, len(self._guide_toc) * GUIDE_TOC_ROW - (bot - top)))
        cur = 0
        for k, (_, sy) in enumerate(self._guide_toc):
            if sy <= self._guide_sc.offset + 6:
                cur = k
        if not self._guide_toc:
            self._blit_text_c("no sections detected in this guide",
                              self.W // 2, (top + bot) // 2, 13, (130, 126, 148))
        clip = sdl.Rect(0, top - 4, self.W, bot - top + 8)
        sdl.RenderSetClipRect(self.ren, ctypes.byref(clip))
        off = int(self._toc_sc.offset)
        total = max(1, self._guide_total)
        for k, (label, sy) in enumerate(self._guide_toc):
            ry = top + k * GUIDE_TOC_ROW - off
            if ry + GUIDE_TOC_ROW < top - 4 or ry > bot + 4:
                continue
            if k == cur:
                self._fill(8, ry + 5, 3, GUIDE_TOC_ROW - 12, ACCENT)
            col = theme.T["dink0"] if k == cur else theme.T["dink1.dim"]
            self._blit_text_l(label, 24, ry + GUIDE_TOC_ROW // 2 - 1, 13, col,
                              max_w=self.W - 110)
            self._blit_text_r(f"{int(100 * sy / total)}%", self.W - 16,
                              ry + GUIDE_TOC_ROW // 2 - 1, 11, theme.T["dink3"])
        sdl.RenderSetClipRect(self.ren, None)
        self._fill(0, self.H - 44, self.W, 44, (12, 11, 18))
        cmode = "PRETTY" if go.get("mode") != "raw" else "RAW TXT"
        self._blit_text_c(f"view:  {cmode}   ·   tap to switch", self.W // 2,
                          self.H - 22, 12, (170, 166, 184))

    # ---------- in-guide search (FIND): our own SDL touch keyboard ----------
    def _find_key_rects(self):
        """(x, y, w, h, key) for the QWERTY overlay - shared by draw + tap. Special
        keys: ' ' space, '<' backspace, '\\n' done."""
        rows = ["1234567890", "qwertyuiop", "asdfghjkl", "zxcvbnm"]
        out = []
        kh, gap = 42, 4
        y = self.H - 5 * (kh + gap) - 6
        for r, row in enumerate(rows):
            kw = (self.W - 8 - gap * (len(row) - 1)) // len(row)
            x0 = (self.W - (kw + gap) * len(row) + gap) // 2
            for c, ch in enumerate(row):
                out.append((x0 + c * (kw + gap), y + r * (kh + gap), kw, kh, ch))
        yb = y + 4 * (kh + gap)
        out.append((4, yb, 330, kh, " "))
        out.append((340, yb, 140, kh, "<"))
        out.append((486, yb, 150, kh, "\n"))
        return out

    def _draw_guide_find(self):
        fnd = self._guide_find
        n, cur = len(fnd["hits"]), fnd["cur"]
        cnt = f"{cur + 1}/{n}" if n else ("no matches" if fnd["q"] else "")
        if not fnd["kbd"]:
            # compact find bar docked under the header; reader scrolls beneath
            self._fill(0, 62, self.W, 32, (12, 11, 18))
            self._blit_text_l(fnd["q"], 14, 78, 13, theme.T["dink1"], max_w=270)
            self._blit_text_r(cnt, 380, 78, 12, ACCENT if n else (150, 146, 164))
            self._blit_text_c("^", 430, 80, 16, ACCENT)
            self._blit_text_c("v", 500, 78, 14, ACCENT)
            self._blit_text_c("close", 580, 78, 12, (170, 166, 184))
            return
        # full keyboard mode: scrim everything below the header
        sdl.SetRenderDrawColor(self.ren, 8, 7, 12, 225)
        r = sdl.Rect(0, 62, self.W, self.H - 62)
        sdl.RenderFillRect(self.ren, ctypes.byref(r))
        self._fill(10, 70, self.W - 20, 36, theme.T["field"])
        self._fill(10, 104, self.W - 20, 2, ACCENT)
        q = fnd["q"] + "|"
        self._blit_text_l(q, 20, 88, 15, theme.T["dink0"], max_w=self.W - 160)
        self._blit_text_r(cnt, self.W - 20, 88, 12, ACCENT if n else (150, 146, 164))
        for (x, y, w, h, key) in self._find_key_rects():
            self._fill(x, y, w, h, theme.T["key"] if key in (" ", "<", "\n")
                       else theme.T["key.dim"])
            lab = {" ": "space", "<": "delete", "\n": "done"}.get(key, key.upper())
            self._blit_text_c(lab, x + w // 2, y + h // 2, 15,
                              ACCENT if key == "\n" else theme.T["key.ink"])

    def _find_requery(self):
        """Incremental search over the lowercased layout; live-jump to the first hit
        at/after the current position so typing gives instant context."""
        fnd = self._guide_find
        q = fnd["q"].lower()
        if len(q) >= 2:
            hits = [i for i, t in enumerate(self._guide_low) if q in t]
        else:
            hits = []
        fnd["hits"] = hits
        fnd["hys"] = [self._guide_lay[i][0] for i in hits]
        if hits:
            here = self._guide_sc.offset - 4
            k = bisect.bisect_left(fnd["hys"], here)
            fnd["cur"] = min(k, len(hits) - 1)
            self._find_show_cur()
        else:
            fnd["cur"] = -1

    def _find_show_cur(self):
        fnd = self._guide_find
        if not (0 <= fnd["cur"] < len(fnd["hits"])):
            return
        self._guide_sc.cancel()
        self._guide_sc.offset = min(max(0.0, fnd["hys"][fnd["cur"]] - 96.0),
                                    self._guide_sc.max)

    def _guide_find_tap(self, x, y):
        fnd = self._guide_find
        n = len(fnd["hits"])
        if not fnd["kbd"]:                   # docked bar (only ever called for its row)
            if x >= 550:                     # close
                self._guide_find = None
            elif x >= 465 and n:             # next
                fnd["cur"] = (fnd["cur"] + 1) % n
                self._find_show_cur()
            elif x >= 395 and n:             # prev
                fnd["cur"] = (fnd["cur"] - 1) % n
                self._find_show_cur()
            if self._haptic:
                self._haptic.play("select")
            return
        for (kx, ky, kw, kh, key) in self._find_key_rects():
            if kx <= x <= kx + kw and ky <= y <= ky + kh:
                if key == "\n":
                    if fnd["q"].strip() and n:
                        fnd["kbd"] = False    # dock to the compact bar
                    else:
                        self._guide_find = None
                elif key == "<":
                    fnd["q"] = fnd["q"][:-1]
                    self._find_requery()
                else:
                    if len(fnd["q"]) < 28:
                        fnd["q"] += key
                        self._find_requery()
                if self._haptic:
                    self._haptic.play("nav")
                return
        if y < 62:                           # header tap: dismiss the keyboard
            if fnd["q"].strip() and n:
                fnd["kbd"] = False           # keep the docked bar + highlights
            else:
                self._guide_find = None

    def _guide_active_sc(self):
        """The INDEX overlay owns vertical drags while it's up."""
        return self._toc_sc if self._guide_toc_open else self._guide_sc

    def _guide_set_view(self, mode):
        """INDEX-footer toggle: persist the position under the OLD mode, then re-open
        in the new one (the restore lands proportionally via frac)."""
        go, e = self._guide_open, self._guide_entry
        if not go or go.get("loading") or not e or not self._guides:
            return
        frac = (self._guide_sc.offset / self._guide_sc.max
                if self._guide_sc.max > 0 else 0.0)
        self._guides.set_pos(go["path"], self._guide_sc.offset, frac,
                             go.get("mode", "pretty"))
        if self._haptic:
            self._haptic.play("select")
        lo = go.get("list_off") or 0.0
        self._guide_load(e, mode=mode)
        if self._guide_open:
            self._guide_open["list_off"] = lo    # _guide_load grabbed the READER offset

    def _guide_tap(self, x, y):
        if self._guide_open:
            go = self._guide_open
            if self._guide_find:
                if self._guide_find["kbd"]:
                    self._guide_find_tap(x, y)     # the keyboard consumes everything
                    return
                if 62 <= y < 94:                   # the docked find bar's row
                    self._guide_find_tap(x, y)
                    return
                # otherwise fall through: header (Back/FIND/INDEX) + content as normal
            if self._guide_toc_open:
                if y >= self.H - 44:           # footer = view-mode toggle
                    self._guide_set_view("raw" if go.get("mode") != "raw" else "pretty")
                elif y < GUIDE_TOP:            # header = just close the overlay
                    self._guide_toc_open = False
                else:                          # row = jump to that section
                    k = (y - 70 + int(self._toc_sc.offset)) // GUIDE_TOC_ROW
                    if 0 <= k < len(self._guide_toc):
                        self._guide_sc.cancel()
                        self._guide_sc.offset = min(
                            max(0.0, self._guide_toc[k][1] - 6.0), self._guide_sc.max)
                        if self._haptic:
                            self._haptic.play("select")
                    self._guide_toc_open = False
                return
            if y < GUIDE_TOP:                  # strip / reader header
                if (self.W - 220 <= x < self.W - 120 and not go.get("loading")):
                    # FIND: open the keyboard (re-edit the query if a bar is docked)
                    if self._guide_find:
                        self._guide_find["kbd"] = True
                    else:
                        self._guide_find = {"q": "", "hits": [], "hys": [],
                                            "cur": -1, "kbd": True}
                    self._guide_toc_open = False
                    if self._haptic:
                        self._haptic.play("select")
                    return
                if (x >= self.W - 120 and not go.get("loading")
                        and (self._guide_toc or go.get("mode") == "raw")):
                    self._guide_find = None
                    self._guide_toc_open = True       # open INDEX pre-scrolled to here
                    cur = 0
                    for k, (_, sy) in enumerate(self._guide_toc):
                        if sy <= self._guide_sc.offset + 6:
                            cur = k
                    view = (self.H - 48) - 70
                    self._toc_sc.reset()
                    self._toc_sc.set_max(max(0, len(self._guide_toc) * GUIDE_TOC_ROW
                                             - view))
                    self._toc_sc.offset = min(max(0.0, cur * GUIDE_TOC_ROW - view // 2),
                                              self._toc_sc.max)
                    if self._haptic:
                        self._haptic.play("select")
                else:
                    self._guide_close()
            return
        ents = self._guides.entries() if self._guides else []
        for (ry, e) in self._guide_card_rows(ents):
            if (SHELF_PAD <= x <= self.W - SHELF_PAD
                    and max(ry, GUIDE_LIST_TOP - 4) <= y <= min(ry + GUIDE_CARD_H,
                                                                GUIDE_LIST_BOT + 4)):
                if e["state"] == "cached":
                    self._guide_load(e)
                elif e["state"] in ("remote", "error"):
                    e["state"] = "remote"
                    self._guides.fetch(e)
                if self._haptic:
                    self._haptic.play("select")
                return

    def _guide_load(self, e, mode=None):
        """Open the reader: parse (beautifier) + lay out on a daemon thread (a 300KB FAQ
        is ~0.5s on this SoC - never stall the render loop), then restore the saved
        position. mode: 'pretty' (default, heuristic styling) or 'raw' (pure mono)."""
        bits = [e.get("gtype") or "FAQ"]
        if e.get("author"):
            bits.append(f"by {e['author']}")
        if mode is None:
            mode = self._guides.get_view(e["path"]) if self._guides else "pretty"
        if not parse_guide:
            mode = "raw"
        go = {"label": "   ·   ".join(bits), "path": e["path"], "loading": True,
              "mode": mode,
              "list_off": self._guide_sc.offset}   # the card list's scroll, restored on Back
        self._guide_open = go
        self._guide_entry = e
        self._guide_toc_open = False
        # measure REAL hinted advances on the MAIN thread (SDL_ttf is not thread-safe):
        # mono column count for preformatted text (hinting rounds 13px LiberationMono to
        # an 8px advance - assuming 0.6*px clipped line tails once), and a per-char
        # advance table for the prose wrap (char-sums overestimate vs kerning = safe).
        cols = GUIDE_COLS
        try:
            surf = sdl.TTF_RenderUTF8_Blended(self._mono(GUIDE_FONT_PX), b"0" * 40,
                                              sdl.Color(255, 255, 255, 255))
            if surf:
                a = surf.contents.w / 40.0
                sdl.FreeSurface(surf)
                if a > 0:
                    cols = max(40, int((self.W - 2 * GUIDE_PAD) / a))
        except Exception:
            pass
        adv, dflt = {}, 8.0
        pf = self._font(GUIDE_P_PX)
        if pf:
            try:
                wq, hq = ctypes.c_int(0), ctypes.c_int(0)
                for ci in range(32, 127):
                    ch = chr(ci)
                    if sdl.TTF_SizeUTF8(pf, ch.encode(), ctypes.byref(wq),
                                        ctypes.byref(hq)) == 0:
                        adv[ch] = float(wq.value)
                dflt = adv.get("n", 8.0)
            except Exception:
                adv = {}
        self._guide_lay, self._guide_ys = [], []
        self._guide_total, self._guide_toc = 0, []
        self._guide_find, self._guide_low = None, []
        for t in self._guide_blocks.values():
            sdl.DestroyTexture(t)
        self._guide_blocks = {}
        self._guide_sc.reset()

        def _ld():
            try:
                with open(e["path"], "rb") as f:
                    text = f.read().decode("utf-8", "replace")
            except OSError:
                text = "(failed to read guide)"
            used = go["mode"]
            doc = None
            if used == "pretty" and parse_guide and adv:
                try:
                    doc = parse_guide(text)
                except Exception as ex:                    # ALWAYS fall back to mono
                    print(f"[guides] beautify failed ({ex}) - raw fallback", flush=True)
            if doc is None:
                used = "raw"
                doc = [("m", l) for l in (wrap_text(text, cols) if wrap_text
                                          else text.splitlines())]
            lay, ys, total, toc = self._guide_layout(doc, adv, dflt, cols)
            low = [e[3].lower() if e[2] != "hr" else "" for e in lay]
            if self._guide_open is go:
                go["mode"] = used
                self._guide_lay, self._guide_ys = lay, ys
                self._guide_low = low
                self._guide_total, self._guide_toc = total, toc
                # +fade headroom so the END can scroll clear of the bottom fade band
                smax = max(0, total - (self.H - GUIDE_TOP - GUIDE_BOT_FADE))
                self._guide_sc.set_max(smax)
                self._guide_sc.offset = (self._guides.get_restore(e["path"], used, smax)
                                         if self._guides else 0.0)
                go["loading"] = False

        threading.Thread(target=_ld, daemon=True).start()

    def _guide_layout(self, doc, adv, dflt, mono_cols):
        """Lay the parsed doc out into positioned lines (y, h, kind, text, x) + the
        INDEX [(label, y)]. Pure python (loader thread): prose wraps via the advance
        table measured on the main thread; mono hard-cuts at the measured columns."""
        pw = self.W - GUIDE_P_X * 2
        sp = adv.get(" ", dflt)

        def wrapw(txt, maxw):
            out, cur, cw = [], "", 0.0
            for word in txt.split():
                ww = sum(adv.get(c, dflt) for c in word)
                while ww > maxw and len(word) > 1:         # monster token: hard split
                    k, acc = 0, 0.0
                    while k < len(word) and acc + adv.get(word[k], dflt) <= maxw:
                        acc += adv.get(word[k], dflt)
                        k += 1
                    k = max(1, k)
                    if cur:
                        out.append(cur)
                        cur, cw = "", 0.0
                    out.append(word[:k])
                    word = word[k:]
                    ww = sum(adv.get(c, dflt) for c in word)
                if cur and cw + sp + ww > maxw:
                    out.append(cur)
                    cur, cw = word, ww
                elif cur:
                    cur += " " + word
                    cw += sp + ww
                else:
                    cur, cw = word, ww
            if cur:
                out.append(cur)
            return out or [""]

        lay, ys, toc = [], [], []
        y, blanks, last_kind = 0, 0, "m"
        for kind, txt in doc:
            if kind == "":
                blanks += 1
                continue
            if blanks:
                if last_kind == "m" and kind == "m":       # art spacing stays authentic
                    y += GUIDE_LINE_H * min(blanks, 3)
                else:                                      # styled content breathes tighter
                    y += 9 * min(blanks, 2)
                blanks = 0
            if kind == "m":
                segs = ([txt[k:k + mono_cols] for k in range(0, len(txt), mono_cols)]
                        or [""])
                for sg in segs:
                    lay.append((y, GUIDE_LINE_H, "m", sg, GUIDE_PAD))
                    ys.append(y)
                    y += GUIDE_LINE_H
            elif kind in ("p", "b"):
                hang = 14 if kind == "b" else 0
                wls = wrapw(txt, pw - hang)
                for li, wl in enumerate(wls):
                    h = GUIDE_P_LH + (GUIDE_PARA_PAD if li == len(wls) - 1 else 0)
                    x = GUIDE_P_X + (hang if (kind == "b" and li > 0) else 0)
                    lay.append((y, h, "p", wl, x))
                    ys.append(y)
                    y += h
            elif kind == "h1":
                lay.append((y, GUIDE_H1_H, "h1", txt, GUIDE_P_X))
                ys.append(y)
                toc.append((txt, y))
                y += GUIDE_H1_H
            elif kind == "h2":
                lay.append((y, GUIDE_H2_H, "h2", txt, GUIDE_P_X))
                ys.append(y)
                y += GUIDE_H2_H
            elif kind == "hr":
                lay.append((y, GUIDE_HR_H, "hr", "", GUIDE_P_X))
                ys.append(y)
                y += GUIDE_HR_H
            last_kind = kind
        return lay, ys, y, toc

    def _guide_close(self):
        go = self._guide_open
        if go and not go.get("loading") and self._guides:
            frac = (self._guide_sc.offset / self._guide_sc.max
                    if self._guide_sc.max > 0 else 1.0)
            self._guides.set_pos(go["path"], self._guide_sc.offset, frac,
                                 go.get("mode", "pretty"))   # resume point + view mode
            for e in self._guides.entries():
                if e.get("path") == go["path"]:
                    e["frac"] = frac           # the card's RESUME badge updates immediately
        self._guide_open = None
        self._guide_entry = None
        self._guide_toc_open = False
        self._guide_find, self._guide_low = None, []
        self._guide_lay, self._guide_ys = [], []
        self._guide_total, self._guide_toc = 0, []
        self._toc_sc.reset()
        for t in self._guide_blocks.values():
            sdl.DestroyTexture(t)
        self._guide_blocks = {}
        self._guide_sc.reset()
        if go and not go.get("loading"):
            self._guide_sc.offset = float(go.get("list_off") or 0.0)   # back to the card list

    def _guide_ensure_blocks(self):
        """Pre-render pixel-range block textures around the scroll window. Runs at TICK
        time (default render target) - no nesting inside the scene/page render passes.
        A layout line that crosses a block edge draws into BOTH blocks (clipped by the
        texture bounds on each side, so the seam is invisible)."""
        if not self._guide_lay:
            return
        bh = GUIDE_BLOCK_H
        first = max(0, int(self._guide_sc.offset) // bh)
        for bi in (first, first + 1, first + 2):
            if bi in self._guide_blocks or bi * bh >= self._guide_total:
                continue
            for k in [k for k in self._guide_blocks if abs(k - first) > 3]:
                sdl.DestroyTexture(self._guide_blocks.pop(k))
            tex = sdl.CreateTexture(self.ren, sdl.PIXELFORMAT_ARGB8888,
                                    sdl.TEXTUREACCESS_TARGET, self.W, bh)
            if not tex:
                return
            sdl.SetTextureBlendMode(tex, sdl.BLENDMODE_BLEND)
            sdl.SetRenderTarget(self.ren, tex)
            sdl.SetRenderDrawColor(self.ren, 15, 13, 20, 255)
            sdl.RenderClear(self.ren)
            lo, hi = bi * bh, (bi + 1) * bh
            idx = max(0, bisect.bisect_right(self._guide_ys, lo) - 1)
            while idx < len(self._guide_lay):
                ey, eh, kind, txt, ex = self._guide_lay[idx]
                if ey >= hi:
                    break
                if ey + eh > lo:
                    self._guide_draw_entry(ey - lo, kind, txt, ex)
                idx += 1
            sdl.SetRenderTarget(self.ren, None)
            self._guide_blocks[bi] = tex

    def _guide_draw_entry(self, ty, kind, txt, x):
        """Paint one laid-out line into the current block texture at local y=ty."""
        if kind == "m":
            if txt:
                t = self._text_mono(self._mono(GUIDE_FONT_PX), txt, theme.T["dink1.dim"])
                if t:
                    ttex, tw, th = t
                    dst = sdl.Rect(x, ty + (GUIDE_LINE_H - th) // 2, tw, th)
                    sdl.RenderCopy(self.ren, ttex, None, ctypes.byref(dst))
                    sdl.DestroyTexture(ttex)
        elif kind == "p":
            self._blit_text_l(txt, x, ty + GUIDE_P_LH // 2, GUIDE_P_PX, theme.T["dink1"])
        elif kind == "h1":
            self._fill(x, ty + 9, 4, GUIDE_H1_H - 18, ACCENT)
            self._blit_text_l(txt, x + 12, ty + GUIDE_H1_H // 2 + 1, 17,
                              theme.T["dink0"], max_w=self.W - x - 24)
        elif kind == "h2":
            self._blit_text_l(txt, x, ty + GUIDE_H2_H // 2 + 1, 14, ACCENT,
                              max_w=self.W - x - 16)
        elif kind == "hr":
            self._fill(x, ty + GUIDE_HR_H // 2, self.W - 2 * x, 1, (62, 58, 78))

    def _mono(self, size):
        f = self._mono_fonts.get(size)
        if f is None:
            f = sdl.TTF_OpenFont(MONO_FONT.encode(), size)
            self._mono_fonts[size] = f
        return f

    def _text_mono(self, font, text, color):
        if not font or not text:
            return None
        surf = sdl.TTF_RenderUTF8_Blended(font, text.encode("utf-8"),
                                          sdl.Color(color[0], color[1], color[2], 255))
        if not surf:
            return None
        try:
            tex = sdl.CreateTextureFromSurface(self.ren, surf)
            return (tex, surf.contents.w, surf.contents.h) if tex else None
        finally:
            sdl.FreeSurface(surf)

    def _is_psp(self):
        """Running game is a PSP title on standalone PPSSPP (the 'top' single-screen layout)."""
        return (self._standalone and self._sa_layout == "top"
                and self.cur_sys is not None and self.cur_sys.name == "psp")

    def _psp_fill_label(self):
        return "FILL: ON" if self._psp_fill == "crop" else "FILL: OFF"

    def _psp_fill_mode(self, rom):
        """Per-ROM PSP screen-fill mode read from disk: 'crop' (overscan fill) or 'off' (letterbox)."""
        if not rom:
            return "off"
        try:
            with open(PSP_PREFS_PATH) as f:
                data = json.load(f) or {}
            rec = data.get(rom)
            if isinstance(rec, dict) and rec.get("fill") == "crop":
                return "crop"
        except (OSError, ValueError):
            pass
        return "off"

    def _psp_fill_store(self, rom, mode):
        """Persist the per-ROM fill mode (atomic merge-write, the RA_ACTIVITY_PATH idiom)."""
        if not rom:
            return
        data = {}
        try:
            with open(PSP_PREFS_PATH) as f:
                data = json.load(f) or {}
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        rec = data.get(rom) if isinstance(data.get(rom), dict) else {}
        rec["fill"] = mode
        data[rom] = rec
        try:
            tmp = PSP_PREFS_PATH + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, PSP_PREFS_PATH)
        except OSError as e:
            print(f"[catalog] psp fill persist failed: {e}", file=sys.stderr, flush=True)

    def _apply_psp_fill(self, g):
        """Write the running PSP game's screen-fill mode into ppsspp.ini BEFORE PPSSPP starts
        (called from _launch_game while PPSSPP is not running, so the ini write sticks). 'crop' =
        uniform overscan zoom (DisplayScale) that fills the 4:3 panel with no stretch, cropping the
        L/R edges; 'off' = restore PPSSPP's default fit (letterbox). Written to BOTH [Graphics] and
        [DisplayLayout.Landscape] (the section that's live in PSP's landscape orientation)."""
        if not self._is_psp():
            self._psp_fill = "off"
            return
        rom = g.rom if g else None
        mode = self._psp_fill_mode(rom)
        self._psp_fill = mode
        # 640x480 panel, 480x272 source: the DisplayScale that makes the aspect-correct image fill
        # the 480px height is 480 * (480/272) / 640 = 1.3235 (overscans ~12% off each side, no distort).
        scale = "1.3235" if mode == "crop" else "1.0"
        try:
            for section in ("Graphics", "DisplayLayout.Landscape"):
                ppsspp_cfg.set_key(section, "DisplayScale", scale)
                if mode == "crop":                 # crop must not ALSO stretch -> force uniform + native aspect
                    ppsspp_cfg.set_key(section, "DisplayStretch", "False")
                    ppsspp_cfg.set_key(section, "DisplayAspectRatio", "1.0")
                    ppsspp_cfg.set_key(section, "DisplayIntegerScale", "False")
            # perf: FrameSkip=1 renders only every OTHER frame -> halves a 30fps game (Crisis Core)
            # to 15 even on capable hardware. Render every frame. PPSSPP rewrites its ini on exit,
            # so re-assert the good value here, before every launch (immune to that clobber).
            ppsspp_cfg.set_key("Graphics", "FrameSkip", "0")
            ppsspp_cfg.set_key("Graphics", "ShowFPSCounter", "3")   # TEMP: on-screen fps+speed to verify
            print(f"[catalog] psp launch cfg: fill={mode} scale={scale} frameskip=0 for {rom}",
                  file=sys.stderr, flush=True)
        except OSError as e:
            print(f"[catalog] psp fill apply failed: {e}", file=sys.stderr, flush=True)

    def _ra_hardcore_setting(self, sysname):
        """Effective retroachievements.hardcore for this system (per-system key over global,
        straight from system.cfg -- the SAME key setsettings.sh maps onto RetroArch's
        cheevos_hardcore_mode_enable at every launch). DS (span), 3DS (dual) and ports never
        count: DraStic's RGStic engine is softcore-only by RA server policy (unvalidated
        client) and 3DS/ports have no RA handshake at all."""
        if self._sa_layout in ("span", "dual", "port"):
            return False
        try:
            v, _scope = syscfg.SystemCfg().get_effective(sysname, "retroachievements.hardcore")
            return v == "1"
        except Exception:
            return False

    def _retroarch_cfg_set(self, pairs):
        """Idempotently set `key = "value"` lines in retroarch.cfg (atomic tmp+replace,
        missing keys appended). Safe to own these keys from here: this build runs
        config_save_on_exit=false, so RetroArch never rewrites the file behind us."""
        try:
            with open(RETROARCH_CFG_PATH, "r", encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines(True)
            todo = dict(pairs)
            for i, ln in enumerate(lines):
                key = ln.split("=", 1)[0].strip() if "=" in ln else None
                if key in todo:
                    lines[i] = '%s = "%s"\n' % (key, todo.pop(key))
            for key, val in todo.items():
                lines.append('%s = "%s"\n' % (key, val))
            tmp = RETROARCH_CFG_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(lines)
            os.replace(tmp, RETROARCH_CFG_PATH)
            return True
        except OSError as e:
            print(f"[catalog] retroarch.cfg edit failed: {e}", file=sys.stderr, flush=True)
            return False

    def _apply_ra_mode(self, sysname):
        """RA COMPLIANCE SWITCH, applied per launch and never mid-session (RA forbids
        casual<->hardcore switches without a full reset; launch-time-only gives us that
        for free). Driven by the EXISTING settings row `retroachievements.hardcore`.

        Softcore (default, =0): emulators ride the local proxy chain (:8080 ra_proxy ->
        :8081 RAOfflineProxy) for offline caching + themed toasts. The offline proxy is
        RA-sanctioned as SOFTCORE-ONLY and refuses h=1 awards outright.

        Hardcore (=1, RetroArch systems + PPSSPP): the session must be UNPROXIED -- point
        the emulator straight at retroachievements.org and re-enable its NATIVE unlock
        popups (our themed toast pipeline is proxy-fed and goes dark). Enforcement of the
        hardcore rules themselves (no savestate loads/cheats/rewind) is the approved
        emulator's own job once it's talking direct; setsettings.sh maps this same
        system.cfg key onto cheevos_hardcore_mode_enable each launch."""
        hc = self._ra_hardcore_setting(sysname)
        self._ra_hardcore = hc
        host = "" if hc else RA_PROXY_URL   # empty custom host = the real RA server, both emus
        if not self._standalone:
            vis = "true" if hc else "false"
            self._retroarch_cfg_set({
                "cheevos_custom_host": host,
                "cheevos_visibility_account": vis,
                "cheevos_visibility_summary": vis,
                "cheevos_visibility_unlock": vis,
            })
        elif self._is_psp():
            try:
                ppsspp_cfg.set_key("Achievements", "AchievementsChallengeMode",
                                   "True" if hc else "False")
                ppsspp_cfg.set_key("Achievements", "AchievementsHost", host)
            except OSError as e:
                print(f"[catalog] psp RA mode apply failed: {e}", file=sys.stderr, flush=True)
        if hc:
            print(f"[catalog] RA HARDCORE session ({sysname}): direct connection, native "
                  "popups on, savestate shelf hidden", file=sys.stderr, flush=True)

    def _spawn_killgame(self):
        """Fire killgame.sh (never inline pkill: self-match trap). The sledgehammer -- always
        closes the game; standalone (DraStic/PSP/port) quit path + the RA clean-QUIT fallback."""
        try:
            subprocess.Popen(["bash", "/storage/lowerdeck/killgame.sh"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            print(f"[catalog] killgame spawn failed: {e}", file=sys.stderr, flush=True)

    def _quit_running_game(self, source):
        """THE quit path (QUIT-2): every quit gesture (touch chip second tap, FUNCTION+START
        chord, future gestures) funnels here so the pre-kill sequence can never drift between
        call sites. RA games get a SAVE-SAFE exit: netcmd QUIT (RA flushes SRAM/autosave on its
        way out), with killgame armed as a fallback in _poll_running_game if RA doesn't die by
        the deadline. Standalone (DraStic/PSP/port) has no netcmd -> straight to killgame after
        the PPSSPP CONTINUE autosave + a DraStic CONT (a STOPPED process can't die cleanly).
        Also the one place that says goodbye (QUIT-3): the QUIT chip relabels CLOSING..."""
        now = time.monotonic()
        w = getattr(self, "_quit_worker", None)
        if w is not None and w.is_alive():
            return                             # quit already in flight
        self._quit_closing_at = now + 4.0      # chip reads CLOSING... IMMEDIATELY
        # Pre-kill sequence OFF-THREAD (latency audit 2026-07-10 #4): the PPSSPP CONTINUE
        # capture retries up to ~3s and froze the render loop when inline -- the quit
        # gesture felt like a hang. The worker serializes behind any in-flight shelf
        # save/load (same order as the old blocking code), then kills.

        def _work():
            j = getattr(self, "_shelf_job", None)
            if j is not None:
                j.join(timeout=3.5)            # let an in-flight shelf action land first
            self._ppsspp_autosave_continue()   # capture CONTINUE before the kill (PPSSPP only)
            self._ds_resume()                  # CONT first: a STOPPED process can't die cleanly
            if not self._standalone and self._ra is not None:
                print(f"[catalog] quit ({source}) -> RA netcmd QUIT (killgame fallback armed)",
                      file=sys.stderr, flush=True)
                try:
                    self._ra.quit()
                except Exception as e:
                    print(f"[catalog] RA quit netcmd failed: {e} -> killgame now",
                          file=sys.stderr, flush=True)
                    self._spawn_killgame()
                    return
                self._quit_kill_at = time.monotonic() + 3.0   # RA didn't close in 3s -> killgame steps in
                return
            print(f"[catalog] quit ({source}) -> killgame", file=sys.stderr, flush=True)
            self._spawn_killgame()
        self._quit_worker = threading.Thread(target=_work, daemon=True, name="quit-game")
        self._quit_worker.start()

    def _quit_warn_toast(self):
        """FIRST press of ANY quit gesture: the one themed 'press again to quit' card over the
        top screen (mako), same delivery as the volume OSD pill. This is the single warning that
        replaces BOTH DraStic's old haptic-only nudge AND RetroArch's native (now-disabled)
        'press again to quit' popup -- one visual language for every game. Also buzzes."""
        try:
            helper = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ra_toast.py")
            subprocess.Popen([sys.executable, helper, "--text", "PRESS AGAIN TO QUIT",
                              "tap again to close the game", "2600"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except Exception as e:
            print(f"[catalog] quit warn toast failed: {e}", file=sys.stderr, flush=True)
        if self._haptic:
            self._haptic.play("nav_sys")

    def _set_top_off(self, off):
        """TOP (DSI-2) backlight toggle: the DS/3DS deck chip (bottom-centric games keep
        playing on touch) and stage 2 of the menu idle saver. No touch on the top panel,
        so the chip is an explicit toggle; the idle saver wakes on any menu input."""
        if devapply is None:
            return
        try:
            devapply.set_top_screen_power(not off)
        except Exception as e:
            print(f"[catalog] top screen power failed: {e}", file=sys.stderr, flush=True)
            return
        self._top_off = off
        print(f"[catalog] top screen {'OFF' if off else 'woken'}", file=sys.stderr, flush=True)

    def _screen_chip_label(self):
        # span/dual (DS/3DS): both panels are game surfaces -> the chip drives the TOP
        # panel as a toggle (bottom stays for touch play). Everything else: bottom off.
        if self._sa_layout in ("span", "dual"):
            return "TOP ON" if self._top_off else "TOP OFF"
        return "SCREEN OFF"

    def _screen_chip_tap(self):
        if self._sa_layout in ("span", "dual"):
            self._set_top_off(not self._top_off)
        else:
            self._set_screen_off(True)

    def _qa_rects(self):
        """Quick actions in the info column under the session timer. RA games: RA-netcmd
        menu + screenshot. Standalone (DraStic): injected fast-forward + a two-tap QUIT
        (DraStic's quit is unbound and gptokeyb's combo is opaque - killgame is ours).
        PSP adds a SCREEN FILL toggle -> three narrower chips share the row."""
        y, bw, bh = 196, 120, 34
        x0 = SHELF_PAD + 236 + 18
        if self._standalone:
            # ports are their own app (not an emulator) -> no fast-forward; QUIT only.
            if self._sa_layout == "port":
                return [(x0, y, bw, bh, "quit", "QUIT GAME")]
            if self._is_psp():
                # FF + QUIT + FILL + SCREEN on one row -> 84px chips (4*84+3*6=354 <= 358).
                b, gap = 84, 6
                return [(x0, y, b, bh, "ff", "FAST FWD"),
                        (x0 + b + gap, y, b, bh, "quit", "QUIT GAME"),
                        (x0 + 2 * (b + gap), y, b, bh, "fill", self._psp_fill_label()),
                        (x0 + 3 * (b + gap), y, b, bh, "screen", self._screen_chip_label())]
            b, gap = 108, 12
            return [(x0, y, b, bh, "ff", "FAST FWD"),
                    (x0 + b + gap, y, b, bh, "quit", "QUIT GAME"),
                    (x0 + 2 * (b + gap), y, b, bh, "screen", self._screen_chip_label())]
        # RA games: the game owns the TOP panel, so the bottom deck is optional chrome ->
        # SCREEN OFF (bottom backlight, touch wakes) earns a chip. Same 108px 3-up as PSP.
        b, gap = 108, 12
        return [(x0, y, b, bh, "menu", "GAME MENU"),
                (x0 + b + gap, y, b, bh, "shot", "SNAPSHOT"),
                (x0 + 2 * (b + gap), y, b, bh, "screen", "SCREEN OFF")]

    def _np_tap(self, x, y):
        if self._standalone:
            now = time.monotonic()
            for (rx, ry, rw, rh, action, _label) in self._qa_rects():
                if rx <= x <= rx + rw and ry <= y <= ry + rh:
                    if action == "ff" and self._ds_paused:
                        # FF is meaningless on a SIGSTOPped game (it's frozen) - the button is
                        # drawn dimmed; just nudge a "denied" tick and don't toggle FF.
                        if self._haptic:
                            self._haptic.play("back")
                        return
                    self._qa_flash[action] = now + 0.35
                    if action == "ff":
                        self._inject_pad(BTN_R3)        # DraStic fast-forward toggle
                    elif action == "quit":
                        if now < self._quit_arm_at:     # second tap inside 3s = quit
                            self._quit_running_game("touch-chip")
                        else:
                            self._quit_arm_at = now + 3.0
                            self._quit_warn_toast()      # themed 'press again' card (chip also shows TAP AGAIN)
                    elif action == "fill":              # PSP: toggle overscan screen-fill (applies next launch)
                        self._psp_fill = "off" if self._psp_fill == "crop" else "crop"
                        self._psp_fill_store(self._now_playing.rom if self._now_playing else None,
                                             self._psp_fill)
                    elif action == "screen":
                        self._screen_chip_tap()
                    if self._haptic:
                        self._haptic.play("select")
                    return
            return
        for (rx, ry, rw, rh, action, _label) in self._qa_rects():
            if rx <= x <= rx + rw and ry <= y <= ry + rh:
                self._qa_flash[action] = time.monotonic() + 0.35
                if action == "menu" and self._ra:
                    self._ra.menu_toggle()
                elif action == "shot" and self._ra:
                    self._ra.screenshot()
                elif action == "screen":
                    # bottom deck off while the game plays on top; first touch wakes
                    self._set_screen_off(True)
                if self._haptic:
                    self._haptic.play("select")
                return

    def _draw_status_strip(self):
        """In-game chrome bar, console-OS convention (Switch home): IDENTITY top-LEFT (the
        gamer chip: avatar + name + RA points + online dot), STATUS cluster top-RIGHT with
        battery OUTERMOST, then time, then CPU temp. Page dots are NOT bar content - they
        live with the paged content (_draw_page_dots, bottom-center, the iOS pattern)."""
        self._fill(0, 0, self.W, 30, (10, 9, 15))
        # LEFT: gamer-profile chip ("think gamerscore", v5 #2 - replaces RA's login popup).
        # No live RA poller (DS games / fresh catalog) -> fall back to the cached identity.
        st = self._ra_state.get() if self._ra_state else {}
        user = st.get("user") or {}
        online = st.get("login_status") == "ok"
        if user.get("name"):
            self._profile_remember(user)
        else:
            user = self._profile_cached()
            online = False
            if user.get("name") and not self._avatar_path:
                # throttle: this branch lives on the per-frame draw path and the badge may
                # never exist (offline / no avatar) -- don't stat() every frame forever
                if time.monotonic() >= getattr(self, "_avatar_next_stat", 0.0):
                    self._avatar_next_stat = time.monotonic() + 5.0
                    p = os.path.join(BADGES_DIR, f"avatar-{user['name']}.png")
                    if os.path.exists(p):
                        self._avatar_path = p
        if user.get("name"):
            av = self._art_tex(self._avatar_path) if self._avatar_path else None
            if av:
                self._fill(7, 4, 22, 22, (60, 56, 76))   # thin frame
                self._blit_fit(av, 8, 5, 20, 20)
            else:
                self._fill_circle(18, 15, 10, (36, 33, 47))
                self._blit_text_c(user["name"][:1].upper(), 18, 15, 12, (150, 146, 164))
            self._fill_circle(27, 23, 3, (120, 205, 130) if online else (110, 105, 126))
            score = user.get("score") or user.get("softcore_score") or 0
            self._blit_text_l(f"{user['name']}  {score:,}", 38, 15, 13, (190, 186, 204))
        # RIGHT cluster, outermost first: battery icon, %, clock, temp
        pct, chg = self._batt
        x = self.W - 12
        if pct is not None:
            bw, bh = 26, 13
            bx, by = x - bw - 4, 8
            col = ACCENT if chg else (theme.T["danger"] if pct <= 20 else (190, 186, 204))
            self._fill(bx, by, bw, bh, (60, 56, 76))
            self._fill(bx + 1, by + 1, bw - 2, bh - 2, (10, 9, 15))
            self._fill(bx + 2, by + 2, max(1, int((bw - 4) * pct / 100)), bh - 4, col)
            self._fill(bx + bw, by + 3, 3, bh - 6, (60, 56, 76))   # nub
            x = bx - 6
            x -= self._blit_text_r(f"{pct}%", x, 15, 13, (190, 186, 204)) + 16
        x -= self._blit_text_r(time.strftime("%I:%M %p").lstrip("0"),
                               x, 15, 13, (190, 186, 204)) + 16
        if self._temp_c is not None:
            x -= self._blit_text_r(f"{self._temp_c:.0f}C", x, 15, 13, (150, 146, 164)) + 16
        if self._fps_val is not None:
            # universal FPS slot (added 2026-07-02): any emulator that exports a fresh
            # /tmp/dshook_fps-style feed shows here; hidden when stale (paused / no source)
            self._blit_text_r(f"{self._fps_val} fps", x, 15, 13, (150, 146, 164))

    def _profile_cached(self):
        if self._prof is None:
            try:
                with open(PROFILE_CACHE) as f:
                    self._prof = json.load(f)
            except Exception:
                self._prof = {}
        return self._prof

    def _profile_remember(self, user):
        """Persist the chip identity (written only on change) so games without a live
        RA poller - DS/standalone, or before the first RA launch - still show it."""
        snap = {"name": user.get("name"),
                "score": user.get("score") or 0,
                "softcore_score": user.get("softcore_score") or 0}
        if snap != self._profile_cached():
            self._prof = snap
            try:
                with open(PROFILE_CACHE, "w") as f:
                    json.dump(snap, f)
            except OSError:
                pass

    def _draw_page_dots(self):
        """iOS-style paging dots: bottom-center, WITH the content they paginate."""
        n = self._ig_npages()
        cur = int(round(max(0.0, min(n - 1.0, self._page_pos))))
        for i in range(n):
            col = ACCENT if i == cur else (70, 65, 88)
            self._fill_circle(int(self.W // 2 + (i - (n - 1) / 2.0) * 18), 444, 4, col)

    def _draw_toasts(self):
        """Achievement-unlock toast: top-center card (badge + title + points) that slides in,
        holds, slides out. One at a time; the tick re-times queued ones."""
        if not self._toasts:
            return
        now = time.monotonic()
        t = self._toasts[0]
        w, h = 400, 54
        x = (self.W - w) // 2
        age, left = now - t["at"], t["until"] - now
        y = 8
        if age < 0.25:
            y = int(-h + (h + 8) * (age / 0.25))
        elif left < 0.3:
            y = int(-h + (h + 8) * (left / 0.3))
        self._th.nine("shadow_r12", x - 12, y - 8, w + 24, h + 24, 28, alpha=160)
        self._th.nine("card_r12", x, y, w, h, 13, tint=(22, 19, 30), alpha=248)
        self._th.nine("ring_r12", x, y, w, h, 13, tint=theme.T["gold1"], alpha=210)
        badge = self._art_tex(t["badge"]) if t["badge"] else None
        if badge:
            self._blit_fit(badge, x + 6, y + 5, 44, 44)
        self._blit_text_l("ACHIEVEMENT UNLOCKED", x + 60, y + 16, 11, ACCENT)
        self._blit_text_l(t["title"], x + 60, y + 37, 15, theme.T["dink0"], max_w=w - 130)
        if t["pts"]:
            self._blit_text_c(f"+{t['pts']}", x + w - 26, y + h // 2, 16, theme.T["dink0"])

    def _draw_shelf(self):
        """The savestate shelf: a horizontal KINETIC strip (Scroll1D - fling, rubber-band,
        spring, haptic detent per card). Card states: empty ('+ tap to save'), filled
        (thumbnail + label + age), armed (accent ring + TAP TO LOAD), SAVING/SAVED/LOADED."""
        now = time.monotonic()
        self._blit_text_l("RESTORE POINTS", SHELF_PAD, SHELF_TOP - 14, 11, (110, 105, 126))
        if self._shelf_blocked():
            cy = SHELF_TOP + SHELF_CARD_H // 2
            self._blit_text_c("SAVE STATES BREAK THIS GAME'S AUDIO", self.W // 2,
                              cy - 13, 14, theme.T["danger"])
            self._blit_text_c("disabled until fixed - use the game's own save menu instead",
                              self.W // 2, cy + 13, 11, (110, 105, 126),
                              max_w=self.W - 2 * SHELF_PAD)
            return
        rects = self._shelf_rects()
        if not rects:
            self._blit_text_c("savestates loading...", self.W // 2,
                              SHELF_TOP + SHELF_CARD_H // 2, 12, (90, 86, 104))
            return
        clip = sdl.Rect(0, SHELF_TOP - 6, self.W, SHELF_CARD_H + 12)
        sdl.RenderSetClipRect(self.ren, ctypes.byref(clip))
        for (x, y, w, h, s) in rects:
            if x + w < 0 or x > self.W:
                continue
            if self._shelf_menu == s["slot"]:
                # long-press menu card: slide/press over an option = LIVE HIGHLIGHT;
                # OVERWRITE commits on release, DELETE only after the hold-to-confirm fill.
                th = h - SHELF_LABEL_H
                hot = self._menu_hot
                self._th.nine("fring_r10", x - 5, y - 5, w + 10, h + 10, 12,
                              tint=ACCENT, alpha=235)
                self._th.nine("card_r10", x, y, w, h, 11, tint=(20, 18, 28))
                oy, oh = y + 4, th // 2 - 6
                self._th.nine("card_r8", x + 4, oy, w - 8, oh, 9,
                              tint=ACCENT if hot == "overwrite" else theme.T["surface.ink"])
                self._blit_text_c("OVERWRITE", x + w // 2, oy + oh // 2, 13,
                                  theme.on_color(ACCENT) if hot == "overwrite" else ACCENT)
                dy, dh = y + th // 2 + 2, th // 2 - 6
                self._th.nine("card_r8", x + 4, dy, w - 8, dh, 9, tint=(54, 26, 32))
                armed = self._menu_del_armed
                if hot == "delete":   # hold-to-confirm fill; full + ARMED -> release performs
                    frac = 1.0 if armed else min(
                        1.0, (now - self._menu_del_t0) / MENU_DEL_HOLD_SEC)
                    self._th.nine("card_r8", x + 4, dy, int((w - 8) * frac), dh, 9,
                                  tint=theme.T["danger"])
                self._blit_text_c("RELEASE TO DELETE" if armed else "DELETE",
                                  x + w // 2, dy + dh // 2, 11 if armed else 13,
                                  theme.T["dink0"] if hot == "delete" else theme.T["danger"])
                hint = self._menu_hint
                if hint and hint[1] > now:
                    htxt, hcol = hint[0], theme.T["danger"]
                elif self._menu_mode == "drag":
                    htxt, hcol = "slide + release", (110, 105, 126)
                else:
                    htxt, hcol = "tap away to cancel", (110, 105, 126)
                self._blit_text_c(htxt, x + w // 2, y + th + SHELF_LABEL_H // 2, 10, hcol)
                continue
            armed = self._shelf_armed and self._shelf_armed[0] == s["slot"]
            filled = s["mtime"] is not None
            thumb_h = h - SHELF_LABEL_H
            if armed:
                self._th.nine("fring_r10", x - 5, y - 5, w + 10, h + 10, 12,
                              tint=ACCENT, alpha=225)
            self._th.nine("card_r10", x, y, w, h, 11,
                          tint=theme.T["surface.ink"] if filled else theme.T["surface.ink.dim"])
            if filled:
                art = self._art_tex(s["png"], stamp=s.get("png_stamp") or s["mtime"],
                                    lazy=True)   # full-panel PNG: decode off-thread like all art
                if art:
                    self._blit_fit(art, x + 3, y + 3, w - 6, thumb_h - 6)
                else:
                    self._blit_text_c("?", x + w // 2, y + thumb_h // 2,
                                      int(thumb_h * 0.4), (90, 86, 104))
            else:
                if s["slot"] == -1:
                    self._blit_text_c("auto", x + w // 2, y + thumb_h // 2,
                                      max(10, int(thumb_h * 0.16)), (66, 60, 84))
                else:
                    self._blit_text_c("+", x + w // 2, y + thumb_h // 2 - 7,
                                      int(thumb_h * 0.40), (66, 60, 84))
                    self._blit_text_c("tap to save", x + w // 2, y + thumb_h - 12,
                                      11, (90, 86, 104))
            flash = self._shelf_flash.get(s["slot"])
            if s["pending_until"] > now:
                txt, col = "SAVING...", ACCENT
            elif flash:
                txt, col = flash[0], ACCENT
            elif armed:
                txt, col = "TAP TO LOAD", ACCENT
            elif filled:
                txt, col = f"{s['label']}  {self._ago(s['mtime'])}", theme.T["dink1.dim"]
            else:
                txt, col = s["label"], (110, 105, 126)
            self._blit_text_c(txt, x + w // 2, y + thumb_h + SHELF_LABEL_H // 2,
                              13, col, max_w=w - 8)
        sdl.RenderSetClipRect(self.ren, None)

    def _draw_launching(self):
        """Full-screen 'LAUNCHING <game>' card - unmistakable feedback that the press took
        (kills the old 'press A again because nothing happened' double-launch)."""
        sdl.SetRenderDrawColor(self.ren, 8, 8, 12, 255)   # fully OPAQUE -> no now-playing bleed
        full = sdl.Rect(0, 0, self.W, self.H)
        sdl.RenderFillRect(self.ren, ctypes.byref(full))
        self._blit_text_c("LAUNCHING", self.W // 2, int(self.H * 0.40),
                          max(20, int(self.H * 0.12)), theme.T["dink0"])
        self._blit_text_c(self._launching_name, self.W // 2, int(self.H * 0.57),
                          max(13, int(self.H * 0.065)), ACCENT, max_w=self.W - 40)

    def _save_shot(self, path):
        """Headless screenshot: read the rendered backbuffer straight to PNG (no compositor/grim)."""
        # Render to an offscreen TARGET TEXTURE, then read THAT. Reading the GL default
        # backbuffer is unreliable (content isn't present before swap / undefined after);
        # a target texture gives a deterministic, readable surface.
        tgt = sdl.CreateTexture(self.ren, sdl.PIXELFORMAT_ARGB8888,
                                sdl.TEXTUREACCESS_TARGET, self.W, self.H)
        if not tgt:
            return
        sdl.SetRenderTarget(self.ren, tgt)
        self._render_frame()
        surf = sdl.CreateRGBSurfaceWithFormat(0, self.W, self.H, 24, sdl.PIXELFORMAT_RGB888)
        if surf:
            sdl.RenderReadPixels(self.ren, None, sdl.PIXELFORMAT_RGB888,
                                 surf.contents.pixels, surf.contents.pitch)
            sdl.IMG_SavePNG(surf, path.encode())
            sdl.FreeSurface(surf)
        sdl.SetRenderTarget(self.ren, None)
        sdl.DestroyTexture(tgt)

    def _draw_channel_card(self, i, x, y, w, h):
        """Wii-channel card: per-system tinted diagonal-gradient body + top gloss + fat
        corners. The ONE focused card blooms: scale pop (ease-out-back), the screen's only
        drop-shadow, a gold selector halo, and a breathing edge ring. All layers are baked
        exact-size PNGs (assets/theme/chan_*) tinted live via SetTextureColorMod."""
        s = self.systems[i]
        th = self._th
        now = time.monotonic()
        acc = theme.SYS_ACCENT.get(s.name, theme.T["accent"])
        focused = (i == self.sel)
        if focused and self._sel_key != (self.view, i):
            self._sel_key = (self.view, i)
            self._sel_t0 = now
        pulse = 0.5 + 0.5 * math.sin(now * (2 * math.pi / 1.1))
        if focused:
            k = theme.ease_out_back(min(1.0, (now - self._sel_t0) / 0.22))
            gw, gh = int(w * 0.03 * k), int(h * 0.03 * k)
            x, y, w, h = x - gw // 2, y - gh // 2, w + gw, h + gh
            th.nine("chan_shadow", x - 12, y - 9, w + 24, h + 24, 40, alpha=150)
        body_a = 255 if focused else 236
        mute = theme.PARAM["channel.mute"]
        if focused:
            mute = max(0.0, mute - 0.72)      # focus blooms the system color back in
        body = theme.mix(acc, theme.T["surface"], mute)
        th.stretch("chan_base", x, y, w, h, tint=theme.deep(body), alpha=body_a)
        th.stretch("chan_ramp", x, y, w, h, tint=theme.lite(body), alpha=body_a)
        th.stretch("chan_gloss", x, y, w, h)
        art = self._art_tex(s.icon())
        self._blit_fit(art, x + 16, y + 12, w - 32, h - 48)
        ly = y + h - 17
        lum = (0.299 * body[0] + 0.587 * body[1] + 0.114 * body[2]) / 255.0
        if lum > 0.60:
            self._blit_text_c(s.fullname, x + w // 2, ly, 15, theme.T["ink0"], max_w=w - 16)
        else:
            self._blit_text_c(s.fullname, x + w // 2 + 1, ly + 1, 15, (10, 8, 16), max_w=w - 16)
            self._blit_text_c(s.fullname, x + w // 2, ly, 15, theme.T["dink0"], max_w=w - 16)
        cnt = f"{s.count}"
        t = self._text_cached(cnt, 11, theme.T["dink0"])
        if t:
            pw = t[1] + 14
            th.pill(x + w - pw - 8, y + 8, pw, 18, fill=(12, 10, 20), alpha=110)
            self._blit_text_c(cnt, x + w - 8 - pw // 2, y + 17, 11, theme.T["dink0"])
        if focused:
            th.stretch("chan_ring", x, y, w, h, tint=(255, 255, 255),
                       alpha=int(205 + 30 * pulse))

    def _draw_tile(self, i, x, y, w, h):
        if self.view == "systems":
            self._draw_channel_card(i, x, y, w, h)
        else:
            g = self.games[i]
            th = self._th
            now = time.monotonic()
            focused = (i == self.sel)
            if focused and self._sel_key != (self.view, i):
                self._sel_key = (self.view, i)
                self._sel_t0 = now
            if focused:
                pulse = 0.5 + 0.5 * math.sin(now * (2 * math.pi / 1.1))
                k = theme.ease_out_back(min(1.0, (now - self._sel_t0) / 0.22))
                gw, gh = int(w * 0.03 * k), int(h * 0.03 * k)
                x, y, w, h = x - gw // 2, y - gh // 2, w + gw, h + gh
                th.nine("game_shadow", x - 12, y - 9, w + 24, h + 24, 32, alpha=150)
            is_stack = isinstance(g, Stack)
            if is_stack:
                # fanned "pile" peeking down-right behind the front cover -> reads as a
                # group. Deeper cards carry REAL member art (fan[1] then fan[0]) so the
                # pile visibly contains OTHER games, not copies of the front one.
                fans = getattr(g, "fan", None) or []
                for fi, off in ((1, 10), (0, 5)):
                    th.stretch("game_base", x + off, y + off, w, h,
                               tint=theme.T["surface.dim"], alpha=215)
                    if fi < len(fans):
                        fart = self._art_tex(fans[fi], lazy=True)
                        self._blit_fit(fart, x + off + 6, y + off + 6, w - 12, h - 30)
            # white mat card; art inset so its square corners stay inside the R16 curve
            th.stretch("game_base", x, y, w, h, tint=theme.T["surface"],
                       alpha=255 if focused else 240)
            wm = getattr(g, "wordmark", None) if is_stack else None
            wt = self._art_tex(wm, lazy=True) if wm else None
            if wt:
                # white-on-alpha wordmark tinted to the live theme ink -> always on-theme
                ink = theme.T["ink0"]
                theme._SetTextureColorMod(wt[0], ink[0], ink[1], ink[2])
                self._blit_fit(wt, x + 16, y + 14, w - 32, h - 46)
                theme._SetTextureColorMod(wt[0], 255, 255, 255)
            else:
                art = self._art_tex(g.image, lazy=True)
                self._blit_fit(art, x + 6, y + 6, w - 12, h - 30)
            self._blit_text_c(g.name, x + w // 2, y + h - 13, 13, theme.T["ink0"],
                              max_w=w - 18)
            if is_stack:                        # count badge (accent pill, top-right of the cover)
                lbl = "×%d" % g.count
                tc = self._text_cached(lbl, 11, theme.on_color(theme.T["accent"]))
                bw = (tc[1] + 12) if tc else 30
                th.pill(x + w - bw - 7, y + 7, bw, 17, fill=theme.T["accent"], alpha=240)
                self._blit_text_c(lbl, x + w - bw // 2 - 7, y + 15, 11, theme.on_color(theme.T["accent"]))
            if focused:
                th.stretch("game_ring", x, y, w, h, tint=theme.T["accent"],
                           alpha=int(190 + 40 * pulse))

    def _draw_home_banner(self):
        """FOR YOU banner heading the systems grid -- the BIG lanes affordance (the small
        header chip stays as the shortcut). First content row: scrolls away with the grid."""
        x, y, w, h = self._banner_rect()
        if y + h < self._header_h() or y > self.H:
            return
        th = self._th
        acc = theme.T["accent"]
        th.card(x, y, w, h, r=16, fill=theme.T["surface"], shadow=1,
                border=acc, border_alpha=70)
        d = h - 18
        th.pill(x + 10, y + 9, d, d, fill=acc, alpha=235)      # glyph plate (circle)
        gx, gy = x + 10 + d // 2, y + h // 2
        gi = theme.on_color(acc)
        for ky in (-8, 0, 8):                                   # lanes glyph, plate-inverted
            self._fill(gx - 9, gy + ky - 2, 5, 4, gi)
            self._fill(gx - 2, gy + ky - 2, 11, 4, gi)
        tx = x + 10 + d + 12
        self._blit_text_l("FOR YOU", tx, y + h // 2 - 9, 15, theme.T["ink0"])
        self._blit_text_l("Today's picks from your library", tx, y + h // 2 + 10, 11,
                          theme.T["ink1"], max_w=w - (tx - x) - 40)
        self._blit_text_c("›", x + w - 20, y + h // 2, 24, acc)

    def _draw_header(self):
        hh = self._header_h()
        # glass strip: bright top falling into the canvas, closed by a soft hairline
        # (GPU vertex gradient -- no texture, no alloc)
        self._th.vgrad(0, 0, self.W, hh, theme.T["header.bg"], theme.T["bg.base"])
        self._th.vgrad(0, hh - 6, self.W, 6, theme.T["bg.base"], theme.mix(theme.T["bg.base"], theme.T["shade"], 0.11))
        sdl.SetRenderDrawColor(self.ren, 0, 0, 0, 26)
        sep = sdl.Rect(0, hh - 1, self.W, 1)
        sdl.RenderFillRect(self.ren, ctypes.byref(sep))
        if self.view == "systems":
            self._blit_text_c("LIBRARY", self.W // 2, hh // 2, max(16, int(hh * 0.42)), TEXT)
            self._draw_settings_button()      # LEFT nav button: Settings (mirrors swipe-right)
            self._draw_home_button()          # LEFT nav button #2: HOME lanes (FOR YOU)
            if self._palpark_available():
                self._draw_palpark_button()   # LEFT nav button #3: PAL PARK (only when the bank ships)
        else:
            # back affordance: the header-LEFT is tappable -> back to systems
            self._blit_text_c("‹", int(hh * 0.5), hh // 2, max(24, int(hh * 0.66)), ACCENT)
            self._blit_text_c("Back", int(hh * 1.3), hh // 2, max(11, int(hh * 0.30)), TEXT_DIM)
            # exploded franchise stack -> show the franchise name (BACK collapses to the grid)
            title = ("%s  (%d GAMES)" % (self._stack_open.name, self._stack_open.count)
                     ) if self._stack_open else (
                self.cur_sys.fullname if self.cur_sys else (self._facet_label or ""))
            self._blit_text_c(title, self.W // 2, hh // 2, max(15, int(hh * 0.36)), TEXT,
                              max_w=self.W - 5 * hh)     # reserve the right cluster (home+mic+activity)
            self._draw_home_button()          # HOME lanes scoped to THIS console (right cluster, left of mic)
        self._draw_activity_button()          # RIGHT nav button: Activity (mirrors swipe-left; both views)
        self._draw_mic_button(hh)             # voice-search button, now left of the Activity button

    def _draw_canvas(self):
        """Full-screen background field: the active deck's wallpaper (under a
        bg-colored readability scrim) when it ships one, else the token-driven
        radial warmth. Either way every color comes from live tokens."""
        self._fill(0, 0, self.W, self.H, theme.T["bg.edge"])
        if theme.WALLPAPER:
            art = self._art_tex(theme.WALLPAPER)
            if art:
                dst = sdl.Rect(0, 0, self.W, self.H)
                sdl.RenderCopy(self.ren, art[0], None, ctypes.byref(dst))
                c = theme.T["bg.edge"]
                sdl.SetRenderDrawColor(self.ren, c[0], c[1], c[2],
                                       int(255 * theme.PARAM["wallpaper.dim"]))
                sdl.RenderFillRect(self.ren, ctypes.byref(dst))
                return
        self._th.stretch("bg_glow", 0, 0, self.W, self.H, tint=theme.T["bg.center"])

    def _fill(self, x, y, w, h, color):
        sdl.SetRenderDrawColor(self.ren, color[0], color[1], color[2], 255)
        r = sdl.Rect(int(x), int(y), int(w), int(h))
        sdl.RenderFillRect(self.ren, ctypes.byref(r))

    def _blit_fit(self, art, x, y, w, h):
        if not art or w <= 0 or h <= 0:
            return
        tex, iw, ih = art
        if iw <= 0 or ih <= 0:
            return
        scale = min(w / iw, h / ih)
        dw, dh = max(1, int(iw * scale)), max(1, int(ih * scale))
        dst = sdl.Rect(int(x + (w - dw) / 2), int(y + (h - dh) / 2), dw, dh)
        sdl.RenderCopy(self.ren, tex, None, ctypes.byref(dst))

    # ---------- voice search (offline vosk; see voicesearch.py) ----------
    def _mic_rect(self):
        d = 42
        x = self.W - 2 * d - 16      # sits just LEFT of the Activity nav-button (which is at W-d-8)
        y = (self._header_h() - d) // 2
        return x, y, d, d

    def _in_mic(self, x, y):
        rx, ry, rw, rh = self._mic_rect()
        return (rx - 6) <= x <= (rx + rw + 6) and (ry - 4) <= y <= (ry + rh + 8)

    # ---------- header nav buttons (discoverable taps that mirror the swipe gestures) ----------
    @staticmethod
    def _in_rect(x, y, rect, pad=6):
        rx, ry, rw, rh = rect
        return (rx - pad) <= x <= (rx + rw + pad) and (ry - pad) <= y <= (ry + rh + pad)

    def _settings_btn_rect(self):
        hh, d = self._header_h(), 42
        return 8, (hh - d) // 2, d, d               # LEFT edge (Settings is the screen to the left)

    def _home_btn_rect(self):
        hh, d = self._header_h(), 42
        if self.view == "games":
            return self.W - 3 * d - 24, (hh - d) // 2, d, d   # right cluster, left of the mic (scoped entry)
        return 58, (hh - d) // 2, d, d              # systems view: beside Settings (global entry)

    def _activity_btn_rect(self):
        hh, d = self._header_h(), 42
        return self.W - d - 8, (hh - d) // 2, d, d   # RIGHT edge (Activity is the screen to the right)

    def _palpark_btn_rect(self):
        hh, d = self._header_h(), 42
        return 108, (hh - d) // 2, d, d              # systems view: third in the left cluster

    def _draw_palpark_button(self):
        x, y, w, h = self._palpark_btn_rect()
        cx, cy = x + w // 2, y + h // 2
        bgc = self._chip_bg()
        self._fill_circle(cx, cy, w // 2, bgc)
        # pokeball glyph: accent ball, light band across, hub button (the PAL PARK deck)
        r = 11
        self._fill_circle(cx, cy, r, ACCENT)
        self._fill(cx - r, cy - 1, 2 * r, 3, bgc)
        self._fill_circle(cx, cy, 4, bgc)
        self._fill_circle(cx, cy, 2, ACCENT)

    def _draw_settings_button(self):
        x, y, w, h = self._settings_btn_rect()
        cx, cy = x + w // 2, y + h // 2
        self._fill_circle(cx, cy, w // 2, self._chip_bg())
        # 'sliders' glyph: three horizontal bars with alternating knobs
        for i, ky in enumerate((-8, 0, 8)):
            self._fill(cx - 10, cy + ky - 1, 20, 2, ACCENT)
            kx = cx + (6 if i != 1 else -6)
            self._fill(kx - 2, cy + ky - 3, 4, 6, ACCENT)

    def _draw_home_button(self):
        x, y, w, h = self._home_btn_rect()
        cx, cy = x + w // 2, y + h // 2
        self._fill_circle(cx, cy, w // 2, self._chip_bg())
        # 'lanes' glyph: three rows, each a card square + its strip (the FOR YOU stack)
        for ky in (-9, -1, 7):
            self._fill(cx - 10, cy + ky, 6, 5, ACCENT)
            self._fill(cx - 2, cy + ky, 12, 5, ACCENT)

    def _draw_activity_button(self):
        x, y, w, h = self._activity_btn_rect()
        cx, cy = x + w // 2, y + h // 2
        bgc = self._chip_bg()
        self._fill_circle(cx, cy, w // 2, bgc)
        # 'calendar' glyph (activity log / dates -> mirrors the month heatmap on the top screen)
        self._fill(cx - 6, cy - 12, 3, 5, ACCENT)         # binder nub L
        self._fill(cx + 3, cy - 12, 3, 5, ACCENT)         # binder nub R
        self._fill(cx - 11, cy - 9, 22, 20, ACCENT)       # body frame + accent header band
        self._fill(cx - 9, cy - 2, 18, 11, bgc)           # punch out the light page below the header
        for ry in (cy + 1, cy + 6):                       # grid dots (2 rows x 3 cols)
            for rx in (cx - 6, cx - 1, cx + 4):
                self._fill(rx, ry, 3, 3, ACCENT)

    def _chip_bg(self):
        """Header nav-chip puck fill, derived from live tokens (was hardcoded (228,224,234):
        bright white pucks on any dark deck). mix(header.bg, ink0, 0.08) reproduces that
        exact value on the stock light look and lifts subtly on dark decks."""
        return theme.mix(theme.T["header.bg"], theme.T["ink0"], 0.08)

    def _fill_circle(self, cx, cy, r, color, alpha=255):
        sdl.SetRenderDrawColor(self.ren, color[0], color[1], color[2], alpha)
        for dy in range(-r, r + 1):
            dx = int((r * r - dy * dy) ** 0.5)
            rect = sdl.Rect(cx - dx, cy + dy, 2 * dx, 1)
            sdl.RenderFillRect(self.ren, ctypes.byref(rect))

    def _draw_mic_glyph(self, cx, cy, color):
        hw = 5
        top = cy - 13
        bot = cy + 1
        self._fill_circle(cx, top + hw, hw, color)
        self._fill(cx - hw, top + hw, 2 * hw, (bot - hw) - (top + hw), color)
        self._fill_circle(cx, bot - hw, hw, color)
        self._fill(cx - hw - 3, cy - 2, 2, 6, color)        # cradle left
        self._fill(cx + hw + 1, cy - 2, 2, 6, color)        # cradle right
        self._fill(cx - hw - 3, cy + 4, 2 * hw + 6, 2, color)  # cradle base
        self._fill(cx - 1, cy + 4, 2, 8, color)             # stem
        self._fill(cx - 5, cy + 12, 10, 2, color)           # foot

    def _draw_mic_button(self, hh):
        if self._voice is False:
            return
        x, y, w, h = self._mic_rect()
        cx, cy = x + w // 2, y + h // 2
        r = w // 2
        st = self._voice_state
        if st == "listening":
            frac = (time.monotonic() * 2.0) % 1.0
            pulse = 1.0 - abs(2.0 * frac - 1.0)             # triangle 0..1..0
            self._fill_circle(cx, cy, int(r + 2 + 5 * pulse), ACCENT, alpha=int(50 + 90 * pulse))
            self._fill_circle(cx, cy, r, ACCENT)
            glyph = (255, 255, 255)
        elif st == "searching":
            self._fill_circle(cx, cy, r, ACCENT)
            glyph = (255, 255, 255)
        else:
            self._fill_circle(cx, cy, r, self._chip_bg())
            glyph = ACCENT
        self._draw_mic_glyph(cx, cy, glyph)

    def _draw_voice_overlay(self, now):
        st = self._voice_state
        if not st:
            return
        if st in ("listening", "searching"):
            sdl.SetRenderDrawColor(self.ren, 0, 0, 0, 150)
            full = sdl.Rect(0, 0, self.W, self.H)
            sdl.RenderFillRect(self.ren, ctypes.byref(full))
            self._draw_mic_button(self._header_h())         # keep the live mic above the scrim
            msg = "Listening..." if st == "listening" else "Searching..."
            self._blit_text_c(msg, self.W // 2, self.H // 2 - 12, 34, (245, 245, 250))
            sub = (self._voice_label or "say a game name (tap mic to cancel)") if st == "listening" else (self._voice_label or "")
            if sub:
                self._blit_text_c(sub, self.W // 2, self.H // 2 + 22, 16, theme.T["dink1.dim"],
                                  max_w=self.W - 40)
        else:
            label = self._voice_label
            if not label:
                return
            bw = min(self.W - 20, 380)
            bx = (self.W - bw) // 2
            by = self._header_h() + 8
            col = (38, 140, 70) if st == "ok" else (150, 60, 60) if st == "none" else (90, 90, 100)
            sdl.SetRenderDrawColor(self.ren, col[0], col[1], col[2], 235)
            rr = sdl.Rect(bx, by, bw, 40)
            sdl.RenderFillRect(self.ren, ctypes.byref(rr))
            txt = ("Found: " + label) if st == "ok" else label
            self._blit_text_c(txt, self.W // 2, by + 20, 16, (245, 245, 250), max_w=bw - 16)

    # ---------- volume / brightness OSD (console-style hardware-key feedback) ----------
    _SYSCFG_PATH = "/storage/.config/system/configs/system.cfg"
    _BACKLIGHT = "/sys/class/backlight/backlight0"

    def _tick_osd(self, now):
        """Watch the OS volume/brightness state and pop a themed OSD on change. Volume
        comes from system.cfg audio.volume (written by /usr/bin/volume on the hardware
        keys); brightness from the backlight sysfs. Poll is mtime/value-gated at ~3Hz.
        The very first observation of each value is the baseline -- no OSD on boot."""
        if now < self._osd_next:
            return
        self._osd_next = now + 0.3
        try:
            stm = os.stat(self._SYSCFG_PATH).st_mtime
            if stm != self._osd_cfg_mtime:
                self._osd_cfg_mtime = stm
                vol = None
                with open(self._SYSCFG_PATH) as f:
                    for ln in f:
                        if ln.startswith("audio.volume="):
                            try:
                                vol = int(float(ln.split("=", 1)[1].strip() or 0))
                            except ValueError:
                                vol = None
                            break
                if vol is not None:
                    if self._osd_vol is not None and vol != self._osd_vol:
                        self._show_osd("volume", vol)
                    self._osd_vol = vol
        except OSError:
            pass
        try:
            if not self._osd_bri_max:
                with open(self._BACKLIGHT + "/max_brightness") as f:
                    self._osd_bri_max = int(f.read().strip() or 1)
            with open(self._BACKLIGHT + "/brightness") as f:
                cur = int(f.read().strip() or 0)
            pct = int(round(cur * 100.0 / self._osd_bri_max))
            if self._osd_bri is not None and pct != self._osd_bri:
                self._show_osd("brightness", pct)
            self._osd_bri = pct
        except (OSError, ValueError):
            pass

    def _retheme(self):
        """A deck switch landed (settings Theme row -> theme_tokens.set_deck). The token dicts
        already carry the new palette in place; re-sync everything that SNAPSHOTTED colors:
        theme.py's string re-exports, this module's constants, and every live view's cfg dict.
        Then nudge the TOP splash to relaunch into the new deck -- deferred while a game is up
        (a splash restart mid-game would flash over the game window)."""
        global BG, TEXT, TEXT_DIM, ACCENT, HEADER_BG
        theme.resync_deck()
        self._osd_pills.clear()   # in-game OSD pill cache carries the old deck's colors
        BG = theme.T["bg.base"]
        TEXT = theme.T["ink0"]
        TEXT_DIM = theme.T["ink1"]
        ACCENT = theme.T["accent"]
        HEADER_BG = theme.T["header.bg"]
        for view, panel in ((self._settings, BG), (self._palpark, BG),
                            (self._igsv, theme.T["ink.bg"])):
            if view is None:
                continue
            view.cfg.update(panel=panel, text=TEXT, text_dim=TEXT_DIM, accent=ACCENT)
            if hasattr(view, "retheme"):
                view.retheme()
        if self._ach is not None:   # its panel is a fixed dark mat; only the inks follow the deck
            self._ach.cfg.update(text=theme.T["dink1"], text_dim=theme.T["dink2"], accent=ACCENT)
        if self._game_running:
            self._deck_reload_pending = True
        else:
            self._send({"ev": "deck-reload"})

    def _on_device_setting(self, key, value):
        """settings_model.on_device_applied hook: a DEVICE row's live apply landed (settings
        page tap/slider, main thread). Volume/brightness pop the same OSD pill the hardware
        keys get (SETPILL-1); then re-baseline the poll (None) so _tick_osd can't double-fire
        on the same change when it next reads system.cfg / the backlight sysfs."""
        if key == "ui.theme":
            self._retheme()
            return
        kind = {"audio.volume": "volume", "display.brightness": "brightness"}.get(key)
        if kind is None:
            return
        try:
            self._show_osd(kind, int(float(value)))
        except (TypeError, ValueError):
            return
        if kind == "volume":
            self._osd_vol = None
        else:
            self._osd_bri = None

    def _show_osd(self, kind, value):
        value = max(0, min(100, int(value)))
        if self._game_running:
            # In-game: feedback lives on the TOP screen ONLY (mako pill over the game).
            # Drawing the bottom pill too read as two different popups (2026-07-03) --
            # one event, one indicator, placed where the eyes are.
            self._osd_toast_bg(kind, value)
            return
        # In menu: the bottom screen is where you're looking -> SDL pill, no mako.
        if self._osd_a <= 0:
            self._osd_fill = None   # fresh pill -> bar starts AT the value (no stale glide)
        self._osd = {"kind": kind, "value": value, "until": time.monotonic() + 1.4}

    def _osd_toast_bg(self, kind, value):
        """In-game mako pill WITHOUT the old per-press `python3 osd_toast.py` spawn (~0.5s
        cold start on this SoC = the entire laggy-OSD feel). osd_toast is imported once,
        composed pills are cached per (kind, value) (cleared on retheme), and busctl runs
        on a 1-slot-mailbox worker thread: a held key never builds a backlog -- the newest
        value simply overwrites the pending one and mako replaces the pill in place."""
        if _osd_toast_mod is None:                 # import failed at boot -> old spawn path
            try:
                helper = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                      "osd_toast.py")
                subprocess.Popen([sys.executable, helper, kind, str(value)],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
            except Exception as e:
                print(f"[catalog] osd toast failed: {e}", file=sys.stderr, flush=True)
            return
        self._osd_mail = (kind, value)             # latest wins; no queue to drain
        if self._osd_thread is None or not self._osd_thread.is_alive():
            self._osd_thread = threading.Thread(target=self._osd_toast_worker,
                                                daemon=True, name="osd-toast")
            self._osd_thread.start()
        self._osd_evt.set()

    def _osd_toast_worker(self):
        while True:
            self._osd_evt.wait()
            self._osd_evt.clear()
            while True:
                mail, self._osd_mail = self._osd_mail, None
                if mail is None:
                    break
                kind, value = mail
                try:
                    pill = self._osd_pills.get((kind, value))
                    if pill is None:
                        pill = _osd_toast_mod.compose(kind, value)
                        self._osd_pills[(kind, value)] = pill
                    _osd_toast_mod._send(*pill, 1500)
                except Exception as e:
                    if not self._osd_toast_err:
                        self._osd_toast_err = True
                        print(f"[catalog] osd toast worker: {e}", file=sys.stderr, flush=True)

    def _draw_osd(self, now):
        """In-menu OSD pill (top-center): label + fill bar + percent, DSi-light styling.
        Eases in/out like the quick-scroll overlay; in-game feedback goes via mako."""
        # A draw error drops the pill, never the frame loop (an unbound sdl shim call here
        # black-screened the device 2026-07-02 -- same degrade-don't-die rule as Activity).
        try:
            self._draw_osd_inner(now)
        except Exception as e:
            if not self._osd_err:
                self._osd_err = True
                print(f"[catalog] OSD draw disabled: {e}", file=sys.stderr, flush=True)
            self._osd = None
            self._osd_a = 0.0

    def _draw_osd_inner(self, now):
        o = self._osd
        target = 255.0 if (o and now < o["until"]) else 0.0
        # asymmetric ease: pop IN fast (~2 frames -- the pill must feel wired to the key),
        # fade OUT soft (the old 0.30 both ways read as lag on top of the poll delay)
        self._osd_a += (target - self._osd_a) * (0.65 if target > self._osd_a else 0.30)
        if self._osd_a < 4:
            self._osd_a = 0.0
            if o is not None and target == 0.0:
                self._osd = None        # fully faded -> release the 60 FPS render hold
                self._osd_fill = None
            return
        if not o:
            return
        a = int(self._osd_a)
        bw, bh = 320, 58
        bx = (self.W - bw) // 2
        by = 14
        sdl.SetRenderDrawColor(self.ren, 255, 255, 255, int(a * 0.97))
        sdl.RenderFillRect(self.ren, ctypes.byref(sdl.Rect(bx, by, bw, bh)))
        sdl.SetRenderDrawColor(self.ren, ACCENT[0], ACCENT[1], ACCENT[2], a)
        sdl.RenderDrawRect(self.ren, ctypes.byref(sdl.Rect(bx, by, bw, bh)))
        sdl.RenderDrawRect(self.ren, ctypes.byref(sdl.Rect(bx + 1, by + 1, bw - 2, bh - 2)))
        label = {"volume": "VOLUME", "battery": "BATTERY LOW"}.get(o["kind"], "BRIGHTNESS")
        t = self._text_cached(label, 13, TEXT_DIM)
        if t:
            tex, tw, th = t
            sdl.SetTextureAlphaMod(tex, a)
            sdl.RenderCopy(self.ren, tex, None,
                           ctypes.byref(sdl.Rect(bx + 16, by + 8, tw, th)))
            sdl.SetTextureAlphaMod(tex, 255)
        t = self._text_cached(f"{o['value']}%", 15, TEXT)
        if t:
            tex, tw, th = t
            sdl.SetTextureAlphaMod(tex, a)
            sdl.RenderCopy(self.ren, tex, None,
                           ctypes.byref(sdl.Rect(bx + bw - 16 - tw, by + 6, tw, th)))
            sdl.SetTextureAlphaMod(tex, 255)
        # fill bar
        px, pw, ph = bx + 16, bw - 32, 10
        py = by + bh - 20
        sdl.SetRenderDrawColor(self.ren, 214, 212, 224, a)
        sdl.RenderFillRect(self.ren, ctypes.byref(sdl.Rect(px, py, pw, ph)))
        # the bar GLIDES toward the live value: hold-repeat steps land ~3-4Hz, and a
        # snapping fill reads as chunky even at 60 FPS (the % text still snaps -- honest)
        v = float(o["value"])
        if self._osd_fill is None:
            self._osd_fill = v
        self._osd_fill += (v - self._osd_fill) * 0.35
        if abs(v - self._osd_fill) < 0.4:
            self._osd_fill = v
        fill = int(pw * self._osd_fill / 100.0)
        if fill > 0:
            sdl.SetRenderDrawColor(self.ren, ACCENT[0], ACCENT[1], ACCENT[2], a)
            sdl.RenderFillRect(self.ren, ctypes.byref(sdl.Rect(px, py, fill, ph)))

    def _voice_load(self):
        if self._voice is not None:
            return
        try:
            import voicesearch
            self._voice = voicesearch.VoiceSearch(log=lambda m: print(m, flush=True))
            self._voice.start_load()
            print("voice: loading model in background", flush=True)
        except Exception as e:
            print("voice: init failed: %r" % e, flush=True)
            self._voice = False

    def _voice_set(self, state, label, hold):
        self._voice_state = state
        self._voice_label = label or ""
        self._voice_until = (time.monotonic() + hold) if hold else 0.0

    def _cancel_voice(self):
        """Abort an in-flight voice capture (second tap on the mic).
        The worker thread winds down on its own; bumping the gen fence
        orphans anything it still puts on the queue, so a stale result
        can never scroll the library after the user bailed."""
        self._voice_gen += 1
        v = self._voice
        try:
            if v:
                v.cancel()
        except Exception:
            pass
        self._voice_set("", "", 0.0)
        if self._haptic:
            self._haptic.play("back")

    def _start_voice(self):
        v = self._voice
        if not v:
            self._voice_set("loading", "voice unavailable", 1.5)
            return
        if not v.is_ready():
            self._voice_set("loading", "loading voice...", 1.5)
            return
        if self._voice_state in ("listening", "searching"):
            self._cancel_voice()          # second tap on the mic = cancel
            return
        if self.view == "games" and self.cur_sys is not None:
            systems = None                                   # current-system scope
            # FLAT candidates -- a game buried in a collapsed Stack must still be sayable;
            # payload carries the Game itself and _apply_voice_result resolves it into the
            # current display list (auto-expanding its stack when needed).
            flat = self.cur_sys.games()
            if self._facet:
                flat = self._facet_filter(self.cur_sys, flat)
            cands = [(g.name, (self.cur_sys, g)) for g in flat]
        else:
            systems = list(self.systems)                     # all-games scope
            cands = None
        self._voice_set("listening", "", 0.0)
        if self._haptic:
            self._haptic.play("select")
        threading.Thread(target=self._voice_worker,
                         args=(systems, cands, self._voice_gen), daemon=True).start()

    def _voice_worker(self, systems, cands, gen):
        try:
            transcript = self._voice.transcribe(
                on_partial=lambda t: self._voice_q.put((gen, "partial", t)))
            self._voice_q.put((gen, "searching", transcript))
            if not transcript:
                self._voice_q.put((gen, "result", None, ""))
                return
            if cands is None:                                # all-games: enumerate every system
                cands = self._voice_allcands                 # cached across searches (library is static)
                if cands is None:
                    cands = []
                    for s in systems:
                        try:
                            gs = s.games()
                        except Exception:
                            gs = []
                        for g in gs:
                            cands.append((g.name, (s, g)))
                    self._voice_allcands = cands
            result = self._voice.match(transcript, cands)
            self._voice_q.put((gen, "result", result, transcript))
        except Exception as e:
            print("voice: worker error %r" % e, flush=True)
            self._voice_q.put((gen, "result", None, ""))

    def _drain_voice(self, now):
        try:
            while True:
                msg = self._voice_q.get_nowait()
                if msg[0] != self._voice_gen:
                    continue                            # orphaned by a cancel -- drop
                kind = msg[1]
                if kind == "partial":
                    self._voice_label = msg[2]          # live "hearing..." feedback
                elif kind == "searching":
                    self._voice_set("searching", msg[2], 0.0)
                elif kind == "result":
                    self._apply_voice_result(msg[2], msg[3] if len(msg) > 3 else "")
        except queue.Empty:
            pass

    def _apply_voice_result(self, result, transcript):
        if not result:
            label = ("heard: " + transcript) if transcript else "didn't catch that"
            self._voice_set("none", label, 2.4)
            if self._haptic:
                self._haptic.play("back")
            return
        system, target = result["payload"]
        if self.view != "games" or self.cur_sys is not system:
            self._open_system(system)                        # cross-system: jump in first
        idx = self._display_index(target)                    # resolves into/through Stacks
        if idx >= 0:
            self._select(idx)                                # highlight + scroll into view (NO launch)
        self._voice_set("ok", result["title"], 1.8)
        if self._haptic:
            self._haptic.play("select")

    def _display_index(self, target):
        """Index of `target` (a Game) in the CURRENT display list. If it lives inside a
        collapsed Stack, EXPAND that stack first and return the member's index. Identity
        first, name-equality fallback (library lists are cached, but stay safe). -1 = gone."""
        for i, g in enumerate(self.games):
            if g is target or (not isinstance(g, Stack) and g.name == target.name):
                return i
        for i, g in enumerate(self.games):
            if isinstance(g, Stack) and any(
                    m is target or m.name == target.name for m in g.members):
                self._select(i)
                self._expand_stack(g)
                for j, m in enumerate(self.games):
                    if m is target or m.name == target.name:
                        return j
                return 0
        return -1

    # ---------- loop ----------
    def _loop(self):
        ev = sdl.Event()
        last = time.monotonic()
        self._sc.set_max(self._max_scroll(len(self.systems)))
        self._voice_load()                # kick off the one-time vosk model load (bg thread)
        try:
            while self._running:
                frame_t0 = time.monotonic()
                busy = (not self._tq.empty()) or (not self._gq.empty())   # input waiting to drain
                while sdl.PollEvent(ctypes.byref(ev)):
                    self._handle(ev)
                    busy = True
                if busy and not self._game_running:
                    self._menu_last_input = time.monotonic()   # menu idle-saver stamp
                self._drain_touch()
                self._drain_gamepad()
                self._drain_activity_cmds()       # reverse cmds from the TOP-screen splash
                self._check_selftest()            # DEV: /tmp/catlaunch -> drive a real _launch_game
                now = time.monotonic()
                self._drain_voice(now)            # apply voice worker status/results on the UI thread
                if self._voice_state in ("ok", "none", "loading") and self._voice_until and now > self._voice_until:
                    self._voice_state = ""        # auto-clear the transient result banner
                anim0 = self._anim_state()        # eased/scrolled scalars BEFORE the ticks+draw move them
                self._tick_nav(now)               # QUICK SCROLL: hold-to-repeat dpad/stick
                self._drain_sway_events(now)
                self._poll_running_game(now)
                self._tick_span_reveal(now)       # graceful DS reveal: covers drop after the settle beat
                self._tick_launch_queue(now)      # fire a queued launch once the prev teardown finishes
                self._tick_wedge_recover(now)     # auto-relaunch after an ES-wedge essway restart
                self._tick_heal(now)              # in-place wedge heal: re-POST after essway is back
                self._poll_ra_status(now)         # phase 1: top reveal timer; phase 2: content_loaded -> play
                self._keep_game_focused(now)      # keep a revealed game FOCUSED -> never stuck paused
                self._tick_shelf(now)             # savestate shelf: dir resolve + slot-file stats
                self._tick_dlplay(now)            # Download Play placed a ROM -> reload the shelf
                self._tick_ingame(now, now - last)  # shelf physics, page easing, toasts, stats
                self._tick_topsync(now)           # top-screen owner heartbeat (splash reconciler)
                self._sc.tick(now - last)
                if self.view == "activity":
                    self._act_list_sc.tick(now - last)
                if self.view == "home":
                    self._home_vsc.tick(now - last)
                    for _ln in (self._home_lanes or ()):
                        _ln["sc"].tick(now - last)
                if self.view == "settings" and self._settings:
                    self._settings.tick(now - last)
                if self.view == "palpark" and self._palpark:
                    self._palpark.tick(now - last)
                last = now
                # RENDER-ON-DEMAND (2026-07-07 eve): ticks above ALWAYS run; the repaint below is
                # skipped when nothing changed. A static grid repainted at 20 FPS burned ~0.5 core;
                # now it repaints only when interactive/animating (prev frame active), on fresh input
                # (busy), or at a 2 FPS floor to keep clock/battery/in-game timer current. Screens-off
                # (idle stage 2) skips even the floor. Input still polls every loop -> wake is instant.
                _force = (self._idle_stage < 2
                          and (now - self._last_draw) >= 1.0 / self._RENDER_IDLE_HZ)
                _render = busy or self._prev_active or _force
                if _render:
                    self._art_pump()      # upload any background-decoded box art (capped per frame)
                self._draw(_render)       # ticks always run inside; the actual repaint is gated on _render
                if _render:
                    self._last_draw = now
                if not getattr(self, "_boot_signaled", False):
                    # release the boot anim only once the panels are PLACED (or the render
                    # gate's same 8s deadline) -- releasing at first frame revealed the
                    # catalog fullscreen on the TOP panel for the whole placement gap.
                    # (catalog.service used to touch this in ExecStartPre, killing the anim
                    # seconds before anything replaced it - part of the boot black-gap.)
                    if getattr(self, "_panels_placed", False) or (now - getattr(self, "_boot_t0", now)) > 8.0:
                        self._boot_signaled = True
                        try:
                            open("/tmp/bootanim.stop", "w").close()
                        except OSError:
                            pass
                        print("[catalog] panels placed -> bootanim.stop", file=sys.stderr, flush=True)
                        if not self._prewarm_started:
                            self._prewarm_started = True
                            threading.Thread(target=self._prewarm_games, daemon=True).start()
                # Adaptive frame pace. Browsing a still grid, or sitting on the in-game now-playing
                # surface (which idle-dims to near-black during a stream), nothing on screen moves -
                # and redrawing those identical frames at 60 FPS burned ~0.4 of a core, fighting the
                # x264 stream encoder for it. Hold 60 FPS only while something is actually animating
                # (input pending, a tracked offset/ease moved this frame, a held nav, a crossfade,
                # the quick-scroll overlay, the launch card, or an in-game marquee/toast/menu);
                # otherwise idle at ~20 FPS. We never skip the draw, so the worst case is an idle
                # animation running a touch slower for a frame, never a frozen or stale screen.
                # (FRAME_IDLE 0.0500 -> 0.0333 if first-touch ever feels sticky; busy bumps the very
                # next frame back to 60 FPS, so first-response latency is one idle frame at most.)
                # _art_pending keeps 60 FPS while box art is still decoding/uploading: _art_pump
                # drains _art_ready only 3/frame, so idling at 20 FPS makes art that is still
                # streaming in after a scroll pop in 3x slower. Stay 60 FPS until art settles, then
                # idle - the screen IS still changing while tiles are filling in.
                moved = anim0 != self._anim_state()
                active = (busy or moved or self._held or self._art_pending
                          or self._osd is not None or self._osd_a > 0   # OSD pill: its alpha/fill
                          # ease INSIDE _draw, invisible to anim_state -- without this the pill
                          # animated at the 2 FPS idle floor (the 'chunky OSD' complaint, 07-11)
                          or now < self._sel_t0 + 0.26   # focus-bloom scale pop (theme)
                          or self._voice_state in ("listening", "searching")
                          or (self._voice_state and now < self._voice_until)
                          or self._fade_until > now or now < self._qs_until
                          or self._sc.dragging
                          or (self._settings is not None and now < self._settings.toast_until)
                          or (self._igsv is not None and now < self._igsv.toast_until)
                          or (self._game_running
                              and (not self._bottom_playing or self._ig_animating(now))))
                self._prev_active = active   # render-on-demand: gate next frame's repaint
                _spare = (0.0166 if active else 0.0500) - (time.monotonic() - frame_t0)
                if _spare > 0:
                    sdl.Delay(int(_spare * 1000))
        finally:
            self._teardown()
        return 0

    def _anim_state(self):
        """Snapshot of every eased / kinetically-scrolled scalar that drives an on-screen
        animation. Comparing two snapshots across a frame tells the loop whether anything MOVED -
        the scroll physics and the eases all settle to EXACT rest values (offset = target, v = 0,
        _dim_a = dim_target), so a plain != is a reliable 'still animating?' test with no epsilon.
        Covers values moved by the ticks AND by _draw itself (the quick-scroll alpha eases in
        _draw_quick_letter), since both run between the two reads."""
        return (self._sc.offset, self._dim_a, self._page_pos, self._qs_a,
                self._shelf_sc.offset, self._guide_sc.offset, self._toc_sc.offset,
                self._act_list_sc.offset,
                self._ach.scroll_y if self._ach else 0.0,
                self._settings.scroll_y if self._settings else 0.0,
                self._palpark.scroll_y if self._palpark else 0.0,
                self._igsv.scroll_y if self._igsv else 0.0,
                self._igs_root_sc.offset,
                self._home_vsc.offset,
                tuple(ln["sc"].offset for ln in (self._home_lanes or ())))

    def _ig_animating(self, now):
        """In-game surfaces that animate on their own clock with no tracked scalar moving: a toast
        sliding in, a quick-action flash, the shelf overwrite/delete menu (hold-to-confirm fill), a
        held shelf/guide drag, or the achievements page - whose long title/description text marquees
        continuously while it overflows. Cheap, and only reached while a game is running."""
        if self._toasts or self._qa_flash or self._shelf_menu is not None:
            return True
        if self._shelf_sc.dragging or self._guide_sc.dragging or self._toc_sc.dragging:
            return True
        if poketch_view is not None and poketch_view.animating(self):
            return True   # map pan / deck list scroll still moving -> hold FPS
        kinds = self._page_kinds()
        p = int(round(max(0.0, min(len(kinds) - 1.0, self._page_pos))))
        return kinds[p] == "ach"

    def _drain_touch(self):
        """Dispatch Route B touch events queued by the reader thread (main thread only).
        While a launched game runs, the bottom shows the passive now-playing view -> drain +
        discard touches (don't navigate the hidden grid underneath)."""
        try:
            while True:
                kind, x, y = self._tq.get_nowait()
                if self._screen_off:
                    # panel is dark: the first touch only WAKES it (dead-first-tap, same
                    # pattern as idle-dim) -- the whole wake gesture is swallowed
                    if kind == "down":
                        self._set_screen_off(False)
                        self._screen_off_swallow = True
                    continue
                if self._screen_off_swallow:
                    if kind == "up":
                        self._screen_off_swallow = False
                    continue
                if self._power_menu is not None:   # power sheet owns ALL touch (also in-game)
                    self._power_touch(kind, x, y)
                    continue
                if self._game_running:
                    # in-game the bottom is the now-playing CONTROL surface (shelf + pages +
                    # quick actions). Sway touch is disabled (lesson 42) -> no focus steal.
                    # DS SPAN only: the bottom panel is the DS TOUCH SCREEN - our raw reader
                    # still sees every tap, so route to the surface ONLY while the overlay is up
                    # (else stray gameplay touches would fire hidden shelf actions). RA and PSP-top
                    # keep the bottom as the now-playing CONTROL surface, so route taps there.
                    if self._bottom_playing and (self._sa_layout != "span" or self._ds_overlay):
                        self._ig_touch(kind, x, y)
                    continue
                if kind == "down":
                    self._on_press(x, y)
                elif kind == "motion":
                    self._on_motion(x, y)
                elif kind == "up":
                    self._on_release(x, y)
        except queue.Empty:
            pass

    def _drain_gamepad(self):
        """Dispatch gamepad button presses queued by the reader thread (main thread only).
        While a launched game runs, the pad belongs to it -> drain + discard (no catalog nav)."""
        try:
            while True:
                kind, code = self._gq.get_nowait()
                if self._game_running:
                    # DS overlay chord: double-tap FUNCTION (<=0.45s) toggles our surface
                    # over the DS bottom screen. FUNCTION leaks nothing to DraStic (its
                    # menu binding is unbound by _assert_drastic_cfg) - but chord BASE
                    # buttons DO leak (DraStic has no hotkey suppression), which is fine
                    # for the QUIT chord below (you're leaving anyway).
                    now = time.monotonic()
                    if kind == "btn" and code == BTN_MODE:
                        self._fn_down = True
                        # DS SPAN only: double-tap FUNCTION toggles OUR overlay. PSP-top must NOT
                        # intercept FUNCTION (it leaks to PPSSPP for its own pause menu).
                        if self._sa_layout == "span" and self._ra_started:
                            if now - self._mode_tap_at <= 0.45:
                                self._mode_tap_at = 0.0
                                self._toggle_ds_overlay()
                            else:
                                self._mode_tap_at = now
                    elif kind == "rel" and code == BTN_MODE:
                        self._fn_down = False
                    elif (kind == "btn" and code == BTN_START and self._fn_down
                          and self._ra_started):
                        # FUNCTION+START twice inside 2.5s = quit -- the ONE gesture for EVERY
                        # game type now (RA + standalone; the _standalone gate is gone). RA's own
                        # input_exit_emulator + quit_press_twice are unbound per launch by
                        # runemu-fps.sh, so only WE handle the combo: no native popup, no double
                        # quit. First chord = themed 'press again' card; second funnels to
                        # _quit_running_game (RA -> clean netcmd QUIT, standalone -> killgame).
                        if now < self._quit_chord_at:
                            self._quit_chord_at = 0.0
                            self._quit_running_game("fn-start-chord")
                        else:
                            self._quit_chord_at = now + 2.5
                            self._quit_warn_toast()
                    elif kind == "btn" and code == BTN_B and self._ds_overlay:
                        self._close_ds_overlay()
                    self._held.clear()
                    continue
                if kind == "btn":
                    self._on_button(code)
                    if code in (BTN_DPAD_UP, BTN_DPAD_DOWN, BTN_DPAD_LEFT, BTN_DPAD_RIGHT):
                        now = time.monotonic()
                        self._held[code] = now
                        self._nav_next = now + NAV_REPEAT_DELAY
                        self._nav_reps = 0
                elif kind == "rel":
                    self._held.pop(code, None)
                    if not self._held and self._nav_reps:
                        self._nav_settle()
        except queue.Empty:
            pass

    def _tick_nav(self, now):
        """Software autorepeat (QUICK SCROLL): the pad has no kernel key-repeat, so holding a
        direction repeats the move here with an accelerating ramp - the old ES rip-through-the-
        library feel. One direction held only; anything else cancels the rip."""
        if (self._held and not self._game_running and self._nav_reps == 0
                and now - max(self._held.values()) > 2.0):
            self._held.clear()   # phantom held key (a lost release) must not pin the pacer at 60 FPS
        if self._game_running or len(self._held) != 1 or now < self._nav_next:
            return
        code = next(iter(self._held))
        self._nav_reps += 1
        self._nav_next = now + max(NAV_REPEAT_MIN,
                                   NAV_REPEAT_START * (0.86 ** self._nav_reps))
        self._quick_nav = True
        try:
            self._on_button(code)
        finally:
            self._quick_nav = False

    def _qs_mark(self):
        """A repeat move just landed: refresh the letter overlay + the throttled top feed.
        Per-move art swaps would thrash the splash at 25 moves/sec; QS_EMIT_IV keeps its
        crossfade smooth, and the `letter` field rides the same event (the splash already
        renders it + rate-limits its own scroll haptics - the old ES feed contract)."""
        now = time.monotonic()
        self._qs_until = now + 0.30
        item = None
        if self.view == "games" and 0 <= self.sel < len(self.games):
            item = self.games[self.sel]
            self._qs_letter = (item.name[:1] or "").upper()
        else:
            self._qs_letter = ""
        if now < self._qs_emit_at:
            return
        self._qs_emit_at = now + QS_EMIT_IV
        if item is not None:
            self._send({"ev": "game-selected", "sys": self.cur_sys.name if self.cur_sys else "",
                        "name": item.name, "rom": item.rom, "letter": self._qs_letter})
        elif self.view == "systems" and 0 <= self.sel < len(self.systems):
            self._emit_system(self.systems[self.sel])

    def _nav_settle(self):
        """The rip ended (all directions released): emit the FINAL pick unthrottled so the top
        splash settles on the right art immediately; the letter overlay eases out on its own."""
        self._nav_reps = 0
        self._qs_until = 0.0
        if self.view == "games" and 0 <= self.sel < len(self.games):
            self._emit_game(self.games[self.sel])
        elif self.view == "systems" and 0 <= self.sel < len(self.systems):
            self._emit_system(self.systems[self.sel])

    def _handle(self, ev):
        t = ev.type
        if t == sdl.EVENT_QUIT:
            self._running = False
        elif (not self.route_b) and t in (sdl.EVENT_FINGERDOWN, sdl.EVENT_FINGERUP, sdl.EVENT_FINGERMOTION):
            tf = ctypes.cast(ctypes.byref(ev), ctypes.POINTER(sdl.TouchFingerEvent)).contents
            x, y = tf.x * self.W, tf.y * self.H
            if t == sdl.EVENT_FINGERDOWN:
                self._on_press(x, y)
            elif t == sdl.EVENT_FINGERMOTION:
                self._on_motion(x, y)
            else:
                self._on_release(x, y)

    def _teardown(self):
        if self._touch:
            self._touch.stop()
        if self._gamepad:
            self._gamepad.stop()
        if self._watcher:
            self._watcher.stop()
        if self._ra_state:
            self._ra_state.stop()
        if self._ach:
            try:
                self._ach.teardown()
            except Exception:
                pass
        for _t in (self._scene_tex, self._from_tex, self._pg_tex_a, self._pg_tex_b):
            if _t:
                sdl.DestroyTexture(_t)
        for e in self._art.values():
            if e:
                sdl.DestroyTexture(e[0])
        for f in self._fonts.values():
            if f:
                sdl.TTF_CloseFont(f)
        if self._haptic:
            self._haptic.close()
        if self.ren:
            sdl.DestroyRenderer(self.ren)
        if self.win:
            sdl.DestroyWindow(self.win)
        sdl.TTF_Quit()
        sdl.IMG_Quit()
        sdl.Quit()


def main():
    argv = sys.argv[1:]
    c = Catalog()
    if "--touch" in argv:
        i = argv.index("--touch")
        mode = argv[i + 1] if i + 1 < len(argv) else "route_b"
        c.route_b = (mode != "sdl")   # --touch sdl falls back to SDL/Wayland finger events
    if "--shot" in argv:
        i = argv.index("--shot")
        c.shot = argv[i + 1] if i + 1 < len(argv) else "/tmp/catalog.png"
        if i + 2 < len(argv) and not argv[i + 2].startswith("-"):
            c.shot_sys = argv[i + 2]
    if not c.shot:
        threading.Thread(target=c._prewarm_lanes, daemon=True,
                         name="lanes-prewarm").start()
    return c.start()


if __name__ == "__main__":
    sys.exit(main())
