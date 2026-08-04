#!/usr/bin/env python3
"""Poketch total touch conversion (P0 infra + P1 battle menus + P2 dialog).

Top-screen touches become dpad+A sequences the game cannot distinguish from
the pad, fired faster than perception. Read-only against game RAM; the ONLY
write path is evdev injection into the real pad node (event7) -- the proven
DraStic-hook mechanism (input_inject_event distributes to every reader of the
node, RetroArch included; verified live 2026-07-16: gMain.heldKeys shows the
injected bits).

Pipeline:
  top-panel raw evdev tap -> letterbox map -> context resolver (RAM) ->
  dpad path + A -> re-read cursor to verify -> abort if context changed.

Everything game-specific comes from profile["touch"] (generated into
profiles.json by tools/poketch_gen_profiles.py from pret .sym research --
NOTHING hardcoded per game here). Games without a touch block simply never
convert. Bottom deck stays pure info in battle by design decision 2026-07-16.

Panels (fact registry): TOP = fe5c0000/event1, BOTTOM = fe5e0000/event2.
The catalog reads the bottom node the same raw way (catalog._BottomTouch);
raw os.read below libinput coexists with sway/RA and never steals focus.
"""
import os
import select
import struct
import threading
import time

from readers import RAClient

_LOG = "/tmp/poketch.log"

# top Goodix panel (fe5c = i2c-3 = event1); bottom (fe5e) belongs to the deck
TOP_NODE = "/dev/input/by-path/platform-fe5c0000.i2c-event"
# hands-free test seam: a uinput touchscreen with this NAME is read too
# (created by the tap-injection test tool; never present in normal play)
TEST_DEV_NAME = "poketch-test-touch"

PAD_NODE = "/dev/input/event7"

# struct input_event on aarch64 (same shape catalog.py proved live)
_EV_FMT = "@llHHi"
_EV_SZ = struct.calcsize(_EV_FMT)
_EV_SYN, _EV_KEY, _EV_ABS = 0x00, 0x01, 0x03
_SYN_REPORT = 0x00
_ABS_MT_SLOT = 0x2F
_ABS_MT_TRACKING_ID = 0x39
_ABS_MT_POSITION_X = 0x35
_ABS_MT_POSITION_Y = 0x36

BTN_A = 0x131                      # EAST = A (catalog.py, confirmed live)
BTN_B = 0x130                      # SOUTH = B (catalog.py button map)
BTN_START = 0x13B                  # confirmed live 2026-07-18 (opens start menu)
BTN_DPAD = {"UP": 0x220, "DOWN": 0x221, "LEFT": 0x222, "RIGHT": 0x223}

# pret/pokefirered src/start_menu.c enum StartMenuOption: the A-handler runs
# sStartMenuActionTable[sStartMenuOrder[sStartMenuCursorPos]], so the SAVE row
# is wherever sStartMenuOrder holds this id. FR/LG value; pokeemerald's enum
# differs (SAVE=5 there) -- fine, its start menu detector is dark anyway.
STARTMENU_SAVE = 4

# Letterbox geometry MEASURED from the RA gba-shell overlay's transparent
# cutout (fx/gba/gba-shell.png alpha, 2026-07-17): the GBA renders into
# x[11..627] y[6..417] = 617x412 on the 640x480 top panel. The panel's ABS
# range is 0..639 / 0..479 (EVIOCGABS-confirmed screen space), so these apply
# straight to raw touch coords. The old "2x centred at +80,+80" was WRONG --
# it undersized every hitbox by ~28%, so computed cells sat up-and-left of
# where the game draws. Tolerable on the action menu (right side, big
# overlap) but it pushed the LOWEST cell (Ember, bottom move slot) clean off
# its own box -> tapping Ember left you on Scratch. Per-axis scale differs
# trivially: 617/240=2.571x, 412/160=2.575x. Left/right margin 11/12 -> the
# image sits ~1px left of centre (matches the eye).
GAME_W, GAME_H = 240, 160
LB_OFF_X, LB_OFF_Y = 11, 6
LB_W, LB_H = 617, 412
PANEL_W, PANEL_H = 640, 480

# Pillar-2 border: when runemu injected the border viewport for THIS launch it
# left this marker ("PLATFORM x y w h"). While it exists the game rect is NOT
# the gba-shell cutout above -- the letterbox map switches to the marker's
# rect, and taps BELOW it (the freed bottom band) belong to the nav bar, not
# the game. Keyed on the runtime marker, never the armed flag (the flag only
# promises the NEXT launch).
BORDER_MARKER = "/tmp/poketch_border.applied"

# tap discipline: small motion + short hold = tap; anything else is dropped
TAP_SLOP_PX = 24                   # panel px between down and up
TAP_MAX_S = 0.5

# injection pacing: hold ~3 frames, gap ~2 -- JOY_NEW wants a clean edge
PRESS_HOLD_S = 0.05
PRESS_GAP_S = 0.035
VERIFY_TRIES = 4                   # re-read cursor up to 4x (~120 ms)
VERIFY_WAIT_S = 0.03
SEQ_TIMEBOX_S = 0.6                # whole tap->A conversion must fit here

# dialog tap-to-advance: one A per wait instance. A re-tap on the SAME wait
# id inside this window is a double-tap (dropped); after it, it's lost-
# injection recovery (if the game still shows this exact wait 1s after an A,
# the press never landed)
DLG_REFIRE_S = 1.0

# P3 overworld menus (start menu / yes-no / generic sMenu multichoice).
# Two independent arm gates because the two families have DIFFERENT detector
# quality (device-derived 2026-07-17 on live FR rev1):
#
#  P3_ARMED (start menu) -- SAFE + ARMED. sStartMenuWindowId self-cleans to
#    0xFF the instant the menu closes (confirmed live: 0xFF in battle AND in the
#    plain overworld, a valid live window index only while the menu is up). So
#    window-existence on THAT dedicated symbol is a clean fail-closed detector.
#
#  P3_MENU_ARMED (yes-no + generic sMenu) -- BUILT but DISARMED. The shared
#    struct Menu does NOT self-clean: after a menu closes its windowId keeps
#    pointing at whatever window it last used (seen live pointing at the dead
#    battle window 2 in the overworld). Window-existence alone therefore risks a
#    false convert if that stale id ever coincides with a live non-menu window.
#    The real signal is the field task's function pointer (Task_*YesNo* /
#    multichoice input handler) -- analogous to the battle controller-func
#    detector -- which still needs an on-device derive. Until then this stays
#    False and the generic-menu branch never fires. See docs "P3 ARM CHECKLIST".
P3_ARMED = True
P3_MENU_ARMED = False

# battle menus are drawn into 20-tile-high banks of a tall BG0 tilemap; the
# game selects the visible bank with gBattle_BG0_Y (verified live FR rev1:
# 0 = message, 160 = action menu; moves predicted 320 = bank 2)
BG0Y_ACTION = 160
BG0Y_MOVES = 320


def _log(msg):
    try:
        with open(_LOG, "a") as f:
            f.write(f"{time.strftime('%H:%M:%S')} touchconv: {msg}\n")
    except OSError:
        pass


def letterbox_to_game(px, py):
    """Top-panel px -> game px, or None outside the 617x412 shell cutout."""
    gx = (px - LB_OFF_X) * GAME_W / LB_W
    gy = (py - LB_OFF_Y) * GAME_H / LB_H
    if 0 <= gx < GAME_W and 0 <= gy < GAME_H:
        return gx, gy
    return None


def parse_windows(blob):
    """gWindows blob (32 x 12B) -> list of dicts. Entry: bg,left,top,w,h in
    TILES. bg=0xFF marks a free slot."""
    wins = []
    for i in range(min(32, len(blob) // 12)):
        e = blob[i * 12:(i + 1) * 12]
        wins.append({"bg": e[0], "left": e[1], "top": e[2],
                     "w": e[3], "h": e[4]})
    return wins


def win_rect(win):
    """Window -> screen-px rect (x0,y0,x1,y1). Battle menus live in 20-row
    tilemap banks, so the on-screen row is tilemapTop % 20 (verified live:
    action menu top=35 draws at y=120, exactly (35%20)*8)."""
    x0 = win["left"] * 8
    y0 = (win["top"] % 20) * 8
    return (x0, y0, x0 + win["w"] * 8, y0 + win["h"] * 8)


def win_rect_plain(win):
    """Overworld window -> screen-px rect. The 20-row-bank de-banking above is
    a BATTLE-engine quirk (tall BG0 tilemap, one bank per phase); field/overworld
    menus draw into a normal tilemap where tilemapTop IS the literal screen row.
    (P3 -- assumption flagged for on-device geometry confirmation.)"""
    x0 = win["left"] * 8
    y0 = win["top"] * 8
    return (x0, y0, x0 + win["w"] * 8, y0 + win["h"] * 8)


def _hit(rect, gx, gy, pad=2):
    return (rect[0] - pad) <= gx < (rect[2] + pad) and \
           (rect[1] - pad) <= gy < (rect[3] + pad)


def quadrant_targets(rect, arrow_pad=8):
    """2x2 menu rect -> [(target, rect)] with bit0=column, bit1=row (the gen3
    cursor convention: HandleInputChooseAction XORs bit0 on L/R, bit1 on U/D).
    Each cell is widened left by arrow_pad px to cover the cursor arrow gutter."""
    x0, y0, x1, y1 = rect
    cw, ch = (x1 - x0) / 2.0, (y1 - y0) / 2.0
    out = []
    for tgt in range(4):
        cx0 = x0 + (tgt & 1) * cw
        cy0 = y0 + ((tgt >> 1) & 1) * ch
        out.append((tgt, (cx0 - arrow_pad, cy0, cx0 + cw, cy0 + ch)))
    return out


def dpad_path(cur, tgt):
    """XOR path across the 2x2 grid: at most one horizontal + one vertical."""
    seq = []
    d = (cur ^ tgt) & 3
    if d & 1:
        seq.append("RIGHT" if tgt & 1 else "LEFT")
    if d & 2:
        seq.append("DOWN" if tgt & 2 else "UP")
    return seq


def vgrid_targets(rect, rows, cols, arrow_pad=8):
    """A rows x cols menu rect -> [(index, cell_rect)], row-major linear index
    (index = row*cols + col -- the gen3 struct Menu / start-menu cursor
    convention). Cols=1 is the vertical-list case (start menu, yes/no). Each
    cell widens left by arrow_pad over the cursor-arrow gutter, like the battle
    quadrants. (P3 -- exact row bands pending on-device geometry confirm.)"""
    x0, y0, x1, y1 = rect
    cw = (x1 - x0) / float(max(1, cols))
    ch = (y1 - y0) / float(max(1, rows))
    out = []
    for r in range(rows):
        for c in range(cols):
            cx0 = x0 + c * cw
            cy0 = y0 + r * ch
            out.append((r * cols + c, (cx0 - arrow_pad, cy0, cx0 + cw, cy0 + ch)))
    return out


def grid_path(cur, tgt, cols):
    """Linear-index walk across a row-major grid: vertical (row) presses then
    horizontal (col) presses. Mirrors gen3 Menu_MoveCursor (index +/- cols on
    U/D, +/- 1 on L/R). Cols=1 collapses to a pure UP/DOWN vertical walk of
    abs(tgt-cur) presses -- the start-menu / yes-no case."""
    cols = max(1, cols)
    cr, cc = divmod(cur, cols)
    tr, tc = divmod(tgt, cols)
    seq = ["DOWN" if tr > cr else "UP"] * abs(tr - cr)
    seq += ["RIGHT" if tc > cc else "LEFT"] * abs(tc - cc)
    return seq


def parse_menu(blob, off):
    """struct Menu blob -> {cursor,min,max,windowid,columns,rows} (P3). The
    cursor/min/max fields are s8 in the decomp; windowid/columns/rows are u8.
    `off` is profile touch['menu']['off'] (byte offsets from src/menu.c,
    size-gated at extraction). None if the blob is short."""
    if blob is None or len(blob) <= max(off.values()):
        return None

    def s8(v):
        return v - 256 if v >= 128 else v

    return {"cursor": s8(blob[off["cursor_off"]]),
            "min": s8(blob[off["min_off"]]),
            "max": s8(blob[off["max_off"]]),
            "windowid": blob[off["windowid_off"]],
            "columns": blob[off["columns_off"]],
            "rows": blob[off["rows_off"]]}


def parse_printers(blob, spec):
    """sTextPrinters blob -> [(active, state, currentChar)] per slot. Layout
    from spec (profile["touch"]["printer"], pret struct TextPrinter): the
    currentChar dword advances when the next page starts printing, so
    (slot, currentChar) identifies one wait INSTANCE, not just the window."""
    out = []
    stride = spec.get("stride", 0)
    if stride <= 0:
        return out
    ao, so = spec.get("active_off", 0), spec.get("state_off", 0)
    if max(ao, so, 3) >= stride:
        return out
    for i in range(min(spec.get("count", 0), len(blob) // stride)):
        e = blob[i * stride:(i + 1) * stride]
        out.append((e[ao], e[so], int.from_bytes(e[0:4], "little")))
    return out


def find_dialog_wait(blob, spec):
    """-> (slot, currentChar) of the first printer sitting at a BUTTON wait,
    else None. Wait states come from the profile (LIVE-DERIVED on FR rev1:
    1 = PAUSE_UNTIL_PRESS no-arrow, 2 = \\p prompt-clear, 3 = \\l
    prompt-scroll -- all three poll JOY_NEW(A|B); state 2 proven on device,
    parked indefinitely until one injected A cleared it). 4/5/6 = scroll
    anim / sound / timer: A is dead there, a tap must never convert."""
    waits = spec.get("wait_states") or ()
    for slot, (act, st, ch) in enumerate(parse_printers(blob, spec)):
        if act == 1 and st in waits:
            return slot, ch
    return None


class PadInjector:
    """Writes input_event structs into the REAL pad node. Every reader of
    event7 (RetroArch's joypad driver included) sees them as pad presses."""

    def __init__(self, node=PAD_NODE):
        self.node = node
        self._fd = -1

    def _ensure(self):
        if self._fd < 0:
            self._fd = os.open(self.node, os.O_WRONLY)
        return self._fd

    def _emit(self, etype, code, value):
        os.write(self._ensure(), struct.pack(_EV_FMT, 0, 0, etype, code, value))

    def press(self, code, hold=PRESS_HOLD_S):
        self._emit(_EV_KEY, code, 1)
        self._emit(_EV_SYN, _SYN_REPORT, 0)
        time.sleep(hold)
        self._emit(_EV_KEY, code, 0)
        self._emit(_EV_SYN, _SYN_REPORT, 0)

    def close(self):
        if self._fd >= 0:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = -1


def find_test_node(blob=None):
    """/proc/bus/input/devices scan for the tap-injection test device.
    NOTE the handlers line reads `H: Handlers=event8 js0` -- the first token
    is glued to `Handlers=`, so split on '=' before scanning (the un-split
    version silently never matched; caught by selftest on a captured blob)."""
    if blob is None:
        try:
            blob = open("/proc/bus/input/devices").read()
        except OSError:
            return None
    for b in blob.split("\n\n"):
        if f'Name="{TEST_DEV_NAME}"' in b:
            for ln in b.splitlines():
                if ln.startswith("H:"):
                    for tok in ln.split("=", 1)[-1].split():
                        if tok.startswith("event"):
                            return "/dev/input/" + tok
    return None


class TopTouch:
    """Raw evdev tap reader for the top panel (+ the test device when present).
    Mirrors catalog._BottomTouch: raw os.read + struct.unpack, MT protocol B
    slot 0, select() loop, non-grabbing (coexists with everything). Emits
    TAPS only -- a down..up within TAP_SLOP_PX and TAP_MAX_S; swipes drop."""

    def __init__(self, on_tap):
        self.on_tap = on_tap
        self._stop = threading.Event()
        self._t = None
        self._fds = {}                     # fd -> node (for logging)
        self._st = {}                      # fd -> MT slot-0 parser state

    def start(self):
        if self._t and self._t.is_alive():
            return
        self._stop.clear()
        self._t = threading.Thread(target=self._run, daemon=True,
                                   name="poketch-toptouch")
        self._t.start()

    def stop(self):
        self._stop.set()

    def _open(self, node):
        try:
            fd = os.open(node, os.O_RDONLY | os.O_NONBLOCK)
            self._fds[fd] = node
            self._st[fd] = {"slot": 0, "x": 0, "y": 0, "down_xy": None,
                            "down_t": 0.0, "active": False, "moved": 0.0}
            _log(f"touch reader open {node} fd={fd}")
            return fd
        except OSError as e:
            _log(f"touch open failed {node}: {e}")
            return None

    def _run(self):
        self._open(TOP_NODE)
        test_scanned = 0.0
        try:
            while not self._stop.is_set():
                now = time.time()
                if now - test_scanned > 3.0:        # hot-add the test device
                    test_scanned = now
                    tn = find_test_node()
                    if tn and tn not in self._fds.values():
                        _log(f"test device appeared -> {tn}")
                        self._open(tn)
                    if TOP_NODE not in self._fds.values():
                        self._open(TOP_NODE)        # panel came back?
                if not self._fds:
                    time.sleep(1.0)
                    continue
                r, _, _ = select.select(list(self._fds), [], [], 0.2)
                for fd in r:
                    try:
                        data = os.read(fd, _EV_SZ * 256)
                    except OSError:
                        node = self._fds.pop(fd, "?")
                        self._st.pop(fd, None)
                        _log(f"touch node lost: {node}")
                        continue
                    self._feed(self._st[fd], data)
        except Exception as e:              # never take the poller down
            _log(f"touch reader died: {e!r}")
        finally:
            for fd in list(self._fds):
                try:
                    os.close(fd)
                except OSError:
                    pass
            self._fds.clear()
            self._st.clear()

    def _feed(self, s, data):
        """Coordinates are only coherent at SYN_REPORT frames -- capturing
        down_xy on the first position EVENT pairs a fresh X with a stale Y
        and misreads every tap as a swipe (found live 2026-07-16)."""
        for off in range(0, len(data) - _EV_SZ + 1, _EV_SZ):
            _, _, typ, code, val = struct.unpack(_EV_FMT,
                                                 data[off:off + _EV_SZ])
            if typ == _EV_ABS:
                if code == _ABS_MT_SLOT:
                    s["slot"] = val
                elif s["slot"] == 0:
                    if code == _ABS_MT_TRACKING_ID:
                        if val >= 0:
                            s["active"] = True
                            s["down_xy"] = None      # set at first SYN frame
                            s["down_t"] = time.time()
                            s["moved"] = 0.0
                        else:
                            if s["active"] and s["down_xy"] is not None:
                                dt = time.time() - s["down_t"]
                                if s["moved"] <= TAP_SLOP_PX and dt <= TAP_MAX_S:
                                    try:
                                        self.on_tap(s["x"], s["y"])
                                    except Exception as e:
                                        _log(f"on_tap error: {e!r}")
                                else:
                                    _log(f"drop swipe (moved={s['moved']:.0f}px"
                                         f" dt={dt:.2f}s)")
                            s["active"] = False
                    elif code == _ABS_MT_POSITION_X:
                        s["x"] = val
                    elif code == _ABS_MT_POSITION_Y:
                        s["y"] = val
            elif typ == _EV_SYN and code == _SYN_REPORT and s["active"]:
                if s["down_xy"] is None:
                    s["down_xy"] = (s["x"], s["y"])
                else:
                    s["moved"] = max(s["moved"],
                                     abs(s["x"] - s["down_xy"][0]),
                                     abs(s["y"] - s["down_xy"][1]))


class TouchConverter:
    """Owns the tap reader + injector + its own RAClient (own UDP socket --
    replies route by source port, so it never collides with the poller's).
    ensure(profile) each poller tick keeps lifecycle simple + idempotent."""

    def __init__(self):
        self._touch = None
        self._pad = PadInjector()
        self._ra = None
        self._prof = None
        self._prof_id = None               # registry may hand out fresh dicts
        self._tk = None                    # profile["touch"] shortcut
        self.nav_cb = None                 # cb(panel_x, panel_w): border-nav tap
        self._vp = None                    # cached border viewport (x,y,w,h)
        self._vp_mtime = -1.0
        self._busy = threading.Event()
        self._last_ctx = ""
        self._dlg_wait = None              # (slot, currentChar) from _context
        self._dlg_fired = (None, 0.0)      # last wait id answered + when
        self._menu = None                  # P3: last struct Menu snapshot
        self._start = None                 # P3: last (winId, nRows, cursor)

    # ------------------------------------------------------------ lifecycle

    def ensure(self, profile, source):
        """Called every poller tick. Starts on an era-3 RA profile carrying a
        touch block; stops on anything else. Idempotent both ways."""
        want = bool(profile and source == "ra" and profile.get("era") == 3
                    and profile.get("touch"))
        if want and profile.get("id") != self._prof_id:
            self._prof = profile
            self._prof_id = profile.get("id")
            self._tk = profile["touch"]
            if self._ra is None:
                self._ra = RAClient()
            if self._touch is None:
                self._touch = TopTouch(self._on_tap)
            self._touch.start()
            _log(f"armed for {profile.get('id')} "
                 f"(win_action={self._tk.get('win_action_menu')})")
        elif not want and self._prof is not None:
            self.stop()

    def stop(self):
        if self._touch:
            self._touch.stop()
        self._prof = None
        self._prof_id = None
        self._tk = None
        self._last_ctx = ""
        self._dlg_wait = None
        self._dlg_fired = (None, 0.0)
        self._menu = None
        self._start = None

    # ------------------------------------------------------------ RAM reads

    def _rd(self, key, n):
        tk = self._tk
        if not tk or key not in tk:
            return None
        return self._ra.read_bus(tk[key], n)

    def _rd_addr(self, addr, n):
        """Read n bytes at an absolute bus address (P3 anchors live nested in
        tk['menu']/tk['start_menu'], not as flat top-level tk keys)."""
        if not addr or self._ra is None:
            return None
        return self._ra.read_bus(addr, n)

    def _cursor(self, key, battler):
        b = self._rd(key, 4)
        if b is None or battler >= len(b):
            return None
        return b[battler]

    def _context(self):
        """-> (name, arg) where name in 'action'|'move'|'dialog'|''. Battle
        menus: arg = battler; the controller func pointer IS the game's own
        'this menu accepts input right now' and bg0_y cross-checks what's
        physically displayed. 'dialog': some text printer sits at its button
        wait (arg = printer slot; full wait id stashed in self._dlg_wait) --
        checked LAST so a battle menu always wins."""
        tk = self._tk
        funcs = self._rd("controller_funcs", 16)
        bim = self._rd("battler_in_menu", 1)
        bg = self._rd("bg0_y", 2)
        if funcs is None or bim is None or bg is None:
            return "", 0
        battler = bim[0] & 3
        ptr = int.from_bytes(funcs[battler * 4:battler * 4 + 4],
                             "little") & ~1          # THUMB bit
        bg0 = int.from_bytes(bg, "little")
        if ptr == tk.get("h_choose_action") and bg0 == BG0Y_ACTION:
            return "action", battler
        if ptr == tk.get("h_choose_move") and bg0 == BG0Y_MOVES:
            return "move", battler
        # P3 overworld menus sit between the battle handlers and dialog: a
        # battle menu always wins, and a real modal menu wins over a lingering
        # printer state. Only consulted once the live detectors are armed.
        if P3_ARMED:
            p3, arg = self._p3_context()
            if p3:
                return p3, arg
        pr = tk.get("printer")
        if pr:
            blob = self._rd("text_printers", pr["count"] * pr["stride"])
            if blob is not None:
                hit = find_dialog_wait(blob, pr)
                if hit is not None:
                    self._dlg_wait = hit
                    return "dialog", hit[0]
        return "", battler

    def _p3_context(self):
        """P3 overworld menus -> ('yesno'|'menu'|'startmenu', windowId) or
        ('', 0). The battle handlers used the game's own controller-func
        pointer as the 'accepts input now' signal; these menus have no single
        clean pointer, so the DETECTOR here is window-existence + cursor-bounds
        and MUST fail closed -- a stray top-screen tap in the plain overworld
        must never resolve to a context. Start-menu detector is device-verified
        (self-cleaning windowId); the generic-menu one stays behind
        P3_MENU_ARMED. Snapshots ride self._start / self._menu."""
        tk = self._tk
        winblob = self._rd("windows", 384)
        if winblob is None:
            return "", 0
        wins = parse_windows(winblob)

        def win_live(idx):
            return isinstance(idx, int) and 0 <= idx < len(wins) \
                and wins[idx]["bg"] != 0xFF

        # start menu FIRST (it also populates the shared sMenu below, but its
        # dedicated symbols give a cleaner detector). TWO gates, both required:
        #   1. sStartMenuCallback == StartCB_HandleInput -- the game's own
        #      "start menu is polling dpad NOW" pointer. It flips to a
        #      StartMenu<X>Callback the instant a row is picked, so this is what
        #      rules out the party/bag SUB-SCREENS opened from the menu (there
        #      sStartMenuWindowId lingers at a live window -- device-verified
        #      2026-07-17, that stale id is exactly why window-existence alone
        #      false-fires). Analogue of the battle controller-func gate.
        #   2. sStartMenuWindowId valid+live -- open vs. plain overworld walking
        #      (0xFF when closed) + the row geometry source.
        # Requires the guard addrs (FR/LG); absent (Emerald) -> stays dark.
        sm = tk.get("start_menu")
        if isinstance(sm, dict) and "start_cb" in sm and "start_cb_input" in sm:
            cbb = self._rd_addr(sm["start_cb"], 4)
            if cbb is not None and \
                    (int.from_bytes(cbb, "little") & ~1) == sm["start_cb_input"]:
                wb = self._rd_addr(sm.get("start_win"), 1)
                nb = self._rd_addr(sm.get("start_num"), 1)
                cb = self._rd_addr(sm.get("start_cursor"), 1)
                if wb and nb and cb:
                    widx, nrows, cur = wb[0], nb[0], cb[0]
                    if win_live(widx) and 1 <= nrows <= 9 and cur < nrows:
                        self._start = (widx, nrows, cur)
                        return "startmenu", widx

        # shared struct Menu -- yes/no + multichoice. The struct never
        # self-cleans (its stale windowId was seen pointing at the dead battle
        # window in the overworld), so raw window-existence would false-fire.
        # Two sub-cases with DIFFERENT gates:
        mk = tk.get("menu")
        if isinstance(mk, dict):
            m = parse_menu(self._rd_addr(mk["base"], 12), mk["off"])
            if m and win_live(m["windowid"]) \
                    and m["min"] <= m["cursor"] <= m["max"]:
                yn = self._rd_addr(mk.get("yesno_win"), 1)
                is_yn = (yn is not None and yn[0] != 0xFF
                         and yn[0] == m["windowid"])
                # YES/NO -- ARMED. The sMenu window == sYesNoWindowId, and that
                # window exists ONLY while a yes/no is on screen (CreateYesNoMenu
                # makes it, it's removed on close), so window-identity + live is
                # a self-cleaning gate. Device-verified 2026-07-17 (save prompt:
                # win==yesno==2 live, max==1; writing sMenu.cursor=NO + A
                # cancelled it). Covers save/script/PC yes/no regardless of the
                # driving task. Battle-menu reuse of the same window can't leak
                # in -- the battle handlers above return first.
                if is_yn and m["max"] == 1:
                    self._menu = m
                    return "yesno", m["windowid"]
                # MULTICHOICE -- has no window-identity tell, so it needs the
                # field task-func gate (a gTasks entry ==
                # Task_MultichoiceMenu_HandleInput). Behind P3_MENU_ARMED until
                # that lands.
                if P3_MENU_ARMED and not is_yn and m["max"] >= 1:
                    self._menu = m
                    return "menu", m["windowid"]
        return "", 0

    # ------------------------------------------------------------- tap path

    def press_back(self):
        """Border BACK cell -> one B press (the game's universal back-out).
        Same injector as every other conversion; armed games only."""
        if self._prof is None:
            return
        self._pad.press(BTN_B)
        _log("B fired (border BACK)")

    # ------------------------------------------------------------- save seq

    def save_available(self):
        """True when the save flow could run right now: armed profile whose
        start-menu detector carries the callback guard (FR/LG)."""
        sm = (self._tk or {}).get("start_menu") or {}
        return "start_cb" in sm and "start_order" in sm

    def request_save(self):
        """Deck SAVE button. Drives the game's OWN save flow through the armed
        detectors: START -> SAVE row (instant-select) -> YES -> dismiss the
        saved-game message. The ONLY deck action that writes to the game, and
        it's user-tapped -- distinct from the never-SAVE automation rule.
        Every step waits for the game's own menu signal and the sequence
        unwinds with one B if anything unexpected shows. Returns True when
        the sequence STARTED (outcome rides the log)."""
        if self._prof is None or self._busy.is_set() or not self.save_available():
            return False
        ctx, _ = self._context()
        if ctx:                             # battle / menu / dialog on screen
            _log(f"save: refused, ctx={ctx}")
            return False
        threading.Thread(target=self._save_seq, daemon=True).start()
        return True

    def _wait_ctx(self, want, timeout, allow=("",)):
        """Poll _context until `want` shows (-> arg), a non-allowed context
        takes the screen (-> None), or the timeout runs out (-> None)."""
        end = time.time() + timeout
        while time.time() < end:
            ctx, arg = self._context()
            if ctx == want:
                return arg
            if ctx not in allow:
                _log(f"save: unexpected ctx={ctx} while waiting for {want}")
                return None
            time.sleep(0.06)
        return None

    def _select_row(self, cursor_addr, tgt, ctx_want):
        """Instant-select one menu row: write the cursor byte (verified
        readback), re-check the context, one A. The save-seq sibling of
        _convert_menu's core."""
        signed = ctx_want != "startmenu"
        cur = self._read_lin_cursor(cursor_addr, signed)
        if cur is None:
            _log(f"save: {ctx_want} cursor unreadable")
            return False
        if cur != tgt:
            if not self._ra.write_bus(cursor_addr, bytes([tgt & 0xFF])):
                _log(f"save: {ctx_want} cursor write failed")
                return False
            if self._read_lin_cursor(cursor_addr, signed) != tgt:
                _log(f"save: {ctx_want} cursor write didn't take")
                return False
        ctx, _ = self._context()
        if ctx != ctx_want:
            _log(f"save: ctx flipped ({ctx_want} -> {ctx}) before A")
            return False
        self._pad.press(BTN_A)
        return True

    def _save_seq(self):
        self._busy.set()
        t0 = time.time()
        done = False
        try:
            sm = self._tk["start_menu"]
            opened = False
            for _ in (0, 1):                # unsettled field can eat a START
                self._pad.press(BTN_START)
                if self._wait_ctx("startmenu", 1.2) is not None:
                    opened = True
                    break
            if not opened:
                _log("save: start menu never opened")
                return
            order = self._rd_addr(sm["start_order"], 9)
            num = self._rd_addr(sm["start_num"], 1)
            if not order or not num:
                _log("save: menu order read failed")
                return
            idx = next((i for i in range(min(num[0], 9))
                        if order[i] == STARTMENU_SAVE), None)
            if idx is None:
                _log("save: no SAVE row in this menu")
                return
            _log(f"save: menu open, SAVE at row {idx}")
            if not self._select_row(sm["start_cursor"], idx, "startmenu"):
                return
            # the flow raises ONE yes/no on a fresh file and TWO on an
            # existing one ("There is already a saved file. Is it okay to
            # overwrite it?" -- hit live 2026-07-19). Answer YES (row 0;
            # NO=1 was the device-verified cancel) to every yes/no until the
            # "<player> saved the game." message button-waits, then dismiss.
            mk = self._tk["menu"]
            cur_addr = mk["base"] + mk["off"]["cursor_off"]
            answered = 0
            last_yes = 0.0
            end = time.time() + 16.0
            while time.time() < end:
                ctx, _ = self._context()
                if ctx == "yesno":
                    if not self._select_row(cur_addr, 0, "yesno"):
                        return
                    answered += 1
                    last_yes = time.time()
                    _log(f"save: YES #{answered}")
                    settle = time.time() + 1.0
                    while time.time() < settle:   # never double-answer one
                        c2, _ = self._context()   # prompt; a NEW yes/no is
                        if c2 != "yesno":         # caught by the outer loop
                            break
                        time.sleep(0.06)
                elif ctx == "dialog" and answered:
                    self._advance_dialog(time.time())
                    done = True
                    _log(f"save: complete ({answered} confirm(s), "
                         f"{int((time.time() - t0) * 1000)} ms)")
                    return
                elif ctx in ("action", "move"):
                    _log("save: battle took the screen mid-save")
                    return
                else:
                    # FRLG's "saved the game." message auto-closes (no button
                    # wait -- device-run 2026-07-19): quiet after the last YES
                    # means the flash write ran and the flow ended. The window
                    # must outlast the LATE overwrite confirm ("already a saved
                    # file..." -- info-window redraw + 2 printed lines put its
                    # yes/no ~3.5s after YES #1, seen live sneaking past 3.0)
                    if answered and time.time() - last_yes > 6.0:
                        done = True
                        _log(f"save: complete ({answered} confirm(s), "
                             f"{int((time.time() - t0) * 1000)} ms)")
                        return
                    time.sleep(0.08)
            if not answered:
                _log("save: yes/no never showed")
        except Exception as e:
            _log(f"save: error {e!r}")
        finally:
            if not done:                    # a menu left open? one B unwinds
                try:
                    ctx, _ = self._context()
                    if ctx in ("startmenu", "yesno"):
                        self._pad.press(BTN_B)
                        _log("save: unwound with B")
                except Exception:
                    pass
            self._busy.clear()

    def _border_vp(self):
        """Live border viewport (x, y, w, h) or None, cached by marker mtime."""
        try:
            mt = os.path.getmtime(BORDER_MARKER)
        except OSError:
            self._vp = None
            self._vp_mtime = -1.0
            return None
        if mt != self._vp_mtime:
            self._vp_mtime = mt
            self._vp = None
            try:
                with open(BORDER_MARKER) as f:
                    parts = f.read().split()
                if len(parts) >= 5:
                    self._vp = tuple(int(v) for v in parts[1:5])
            except (OSError, ValueError):
                pass
        return self._vp

    def _on_tap(self, px, py):
        _log(f"tap raw ({px},{py})")
        vp = self._border_vp()
        if vp is not None:
            vx, vy, vw, vh = vp
            if py >= vy + vh:              # the freed band under the game rect
                cb = self.nav_cb
                if cb is not None:
                    try:
                        cb(px, PANEL_W)
                    except Exception as e:
                        _log(f"nav_cb error: {e!r}")
                return
            gx = (px - vx) * GAME_W / float(vw)
            gy = (py - vy) * GAME_H / float(vh)
            g = (gx, gy) if (0 <= gx < GAME_W and 0 <= gy < GAME_H) else None
        else:
            g = letterbox_to_game(px, py)
        if g is None:
            return
        if self._busy.is_set():             # one sequence in flight; taps drop
            return
        self._busy.set()
        try:
            self._convert(*g)
        except Exception as e:
            _log(f"convert error: {e!r}")
        finally:
            self._busy.clear()

    def _targets(self, ctx, battler):
        """-> (cursor_key, [(target, rect)]) for the live context, from the
        CURRENT gWindows table (tiles*8 -> px; %20 de-banks the tilemap row)."""
        tk = self._tk
        blob = self._rd("windows", 384)
        if blob is None:
            return None, []
        wins = parse_windows(blob)
        if ctx == "action":
            wi = tk.get("win_action_menu", 2)
            if wi >= len(wins) or wins[wi]["bg"] == 0xFF:
                return None, []
            return "action_cursor", quadrant_targets(win_rect(wins[wi]))
        # move menu: gen3 draws one window per move in a 2x2 (slot bit0=col,
        # bit1=row -- same cursor convention as the action menu). Hit-testing
        # those RAW windows leaves dead gaps a real thumb keeps landing in:
        # between the columns (x80..88), left of col0 (x0..16), and below the
        # bottom row. So PARTITION the move box into gapless quadrants off the
        # live window geometry instead. Col0 extends to the screen edge and the
        # bottom row extends down -- the two directions a thumb overshoots --
        # but never past the box's right edge, so the PP/TYPE panel beside it
        # stays inert. Quadrants gate on gNumberOfMovesToChoose, so the empty
        # "-" slot remains a no-op.
        nm = self._rd("num_moves", 1)
        n_moves = nm[0] if nm else 4
        rects = {}
        for slot, wi in enumerate(tk.get("win_move_slots", [3, 4, 5, 6])):
            if wi < len(wins) and wins[wi]["bg"] != 0xFF:
                rects[slot] = win_rect(wins[wi])
        if not rects:
            return "move_cursor", []
        xr = [r[2] for r in rects.values()]
        yb = [r[3] for r in rects.values()]
        lcol_r = [rects[s][2] for s in rects if not (s & 1)]        # slots 0,2
        rcol_l = [rects[s][0] for s in rects if s & 1]              # slots 1,3
        xsplit = ((max(lcol_r) + min(rcol_l)) / 2.0
                  if lcol_r and rcol_l else max(xr))
        trow_b = [rects[s][3] for s in rects if not ((s >> 1) & 1)]  # slots 0,1
        brow_t = [rects[s][1] for s in rects if (s >> 1) & 1]        # slots 2,3
        ysplit = ((max(trow_b) + min(brow_t)) / 2.0
                  if trow_b and brow_t else max(yb))
        left, right = 0, max(xr)
        top, bot = min(r[1] for r in rects.values()), min(GAME_H, max(yb) + 8)
        out = []
        for slot in sorted(rects):
            if slot >= n_moves:
                continue
            out.append((slot, (
                left if not (slot & 1) else xsplit,
                top if not ((slot >> 1) & 1) else ysplit,
                xsplit if not (slot & 1) else right,
                ysplit if not ((slot >> 1) & 1) else bot)))
        return "move_cursor", out

    def _menu_geometry(self, ctx, arg):
        """P3: -> (rect, cols, n_cells, cursor_addr, cur0) for the tapped menu
        from the CURRENT gWindows + the snapshot _context stashed, or None.
        Overworld windows are NOT bank-folded (win_rect_plain)."""
        tk = self._tk
        blob = self._rd("windows", 384)
        if blob is None:
            return None
        wins = parse_windows(blob)
        if not (0 <= arg < len(wins)) or wins[arg]["bg"] == 0xFF:
            return None
        rect = win_rect_plain(wins[arg])
        if ctx == "startmenu":
            _, nrows, cur0 = self._start or (arg, 0, 0)
            cursor_addr = tk["start_menu"]["start_cursor"]
            return rect, 1, nrows, cursor_addr, cur0
        m = self._menu or {}
        cols = max(1, m.get("columns", 1))
        n_cells = m.get("max", 0) + 1
        cursor_addr = tk["menu"]["base"] + tk["menu"]["off"]["cursor_off"]
        return rect, cols, n_cells, cursor_addr, m.get("cursor", 0)

    def _read_lin_cursor(self, addr, signed):
        b = self._rd_addr(addr, 1)
        if b is None:
            return None
        v = b[0]
        return (v - 256 if v >= 128 else v) if signed else v

    def _convert_menu(self, ctx, arg, gx, gy, t0):
        """P3 vertical/grid menus (start menu / yes-no / multichoice). Hit a
        cell -> INSTANT-SELECT: write the linear cursor byte the game's own
        A-handler reads = target, then press A. No d-pad walk.

        Device-verified 2026-07-17 (FR rev1): the start menu's A-handler selects
        by sStartMenuCursorPos (wrote cursor=2 with the arrow on EXIT -> A opened
        the TRAINER CARD, not EXIT), so a write+A fires the tapped row instantly.
        This replaced the d-pad walk, which the overworld input handler throttled
        -- rapid presses dropped and a 5-row walk stalled one short. The visual
        arrow lags the write, but the selection is immediate so it's unseen. The
        cursor byte is the ONLY thing written (never save state); we read it back
        to confirm the write took before committing the A."""
        geo = self._menu_geometry(ctx, arg)
        if geo is None:
            return
        rect, cols, n_cells, cursor_addr, cur0 = geo
        if n_cells < 1:
            return
        rows = (n_cells + cols - 1) // cols
        signed = (ctx != "startmenu")
        tgt = None
        for idx, cell in vgrid_targets(rect, rows, cols):
            if idx < n_cells and _hit(cell, gx, gy):
                tgt = idx
                break
        if tgt is None:
            return
        cur = self._read_lin_cursor(cursor_addr, signed)
        if cur is None or not (0 <= cur < n_cells):
            return
        _log(f"tap ({gx:.0f},{gy:.0f}) ctx={ctx} cur={cur} -> tgt={tgt}"
             f" (cols={cols} n={n_cells}) instant-select")
        if cur != tgt:                          # already there -> skip the write
            if not self._ra.write_bus(cursor_addr, bytes([tgt & 0xFF])):
                _log("p3 cursor write send failed, no A")
                return
            rb = self._read_lin_cursor(cursor_addr, signed)
            if rb != tgt:                       # write didn't take -> don't fire
                _log(f"p3 cursor write didn't take (rb={rb} tgt={tgt}), no A")
                return
        ctx3, arg3 = self._context()            # context still valid? (re-reads
        if ctx3 != ctx or arg3 != arg:          # cursor=tgt, still in-bounds)
            _log(f"p3 context changed before A ({ctx}->{ctx3}), abort")
            return
        self._pad.press(BTN_A)
        _log(f"A fired ({ctx} tgt={tgt}, {int((time.time() - t0) * 1000)} ms)")

    def _convert(self, gx, gy):
        t0 = time.time()
        ctx, battler = self._context()
        if not ctx:
            return
        if ctx == "dialog":
            self._advance_dialog(t0)
            return
        if ctx in ("startmenu", "menu", "yesno"):
            self._convert_menu(ctx, battler, gx, gy, t0)
            return
        ckey, targets = self._targets(ctx, battler)
        if not ckey:
            return
        tgt = None
        for t, rect in targets:
            if _hit(rect, gx, gy):
                tgt = t
                break
        if tgt is None:
            return
        cur = self._cursor(ckey, battler)
        if cur is None or cur > 3:
            return
        _log(f"tap ({gx:.0f},{gy:.0f}) ctx={ctx} cur={cur} -> tgt={tgt}")

        for attempt in (0, 1):              # initial + one correction round
            for name in dpad_path(cur, tgt):
                self._pad.press(BTN_DPAD[name])
                time.sleep(PRESS_GAP_S)
            # verify the cursor landed (lag frames happen)
            landed = False
            for _ in range(VERIFY_TRIES):
                cur = self._cursor(ckey, battler)
                if cur == tgt:
                    landed = True
                    break
                time.sleep(VERIFY_WAIT_S)
            if landed:
                break
            if time.time() - t0 > SEQ_TIMEBOX_S:
                _log("timebox exceeded, abort")
                return
            ctx2, b2 = self._context()      # context flipped? bail out
            if ctx2 != ctx or b2 != battler or cur is None:
                _log(f"context changed mid-seq ({ctx}->{ctx2}), abort")
                return
        if cur != tgt:
            _log(f"cursor never landed (cur={cur} tgt={tgt}), no A")
            return
        ctx3, b3 = self._context()          # last look before committing
        if ctx3 != ctx or b3 != battler:
            _log("context changed before A, abort")
            return
        self._pad.press(BTN_A)
        _log(f"A fired ({ctx} tgt={tgt}, {int((time.time()-t0)*1000)} ms)")

    def _advance_dialog(self, t0):
        """Tap ANYWHERE in the letterbox while a printer waits for a button ->
        one A. No hitbox, no cursor walk: the game is literally polling for
        A/B. One press per wait instance; scrolling text never gets here
        (state gate in find_dialog_wait). The post-press read is telemetry
        only -- never auto-refire: a NEW wait id means the next page arrived
        and deserves its own tap."""
        wid = self._dlg_wait
        last_id, last_t = self._dlg_fired
        if wid == last_id and t0 - last_t < DLG_REFIRE_S:
            return                          # double-tap on the same wait
        self._pad.press(BTN_A)
        self._dlg_fired = (wid, t0)
        cleared = False
        pr = self._tk.get("printer") if self._tk else None
        if pr:
            for _ in range(VERIFY_TRIES):
                blob = self._rd("text_printers", pr["count"] * pr["stride"])
                if blob is not None and find_dialog_wait(blob, pr) != wid:
                    cleared = True
                    break
                time.sleep(VERIFY_WAIT_S)
        _log(f"A fired (dialog slot={wid[0]} cleared={cleared}, "
             f"{int((time.time() - t0) * 1000)} ms)")