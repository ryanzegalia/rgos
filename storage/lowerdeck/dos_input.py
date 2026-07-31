#!/usr/bin/env python3
"""dos_input -- uinput emitters for the DOS bottom-screen surface.

Two persistent virtual devices, productionized from a proven standalone spike:

  UinputKeyboard  -- virtual keyboard -> Sway seat -> RA (input_driver=wayland)
                     -> DOSBox-Pure. Verified end-to-end on device.
  UinputTouch     -- virtual MT protocol-B touchscreen (absolute, mappable to an
                     output via `swaymsg input ... map_to_output`). Feeds
                     RETRO_POINTER for DBP's own touchpad/direct mouse modes.

Injection hygiene (07-10 spike verdict -- do not relax):
  * never emit coordinate 0 (RA's wayland path treats (0,0) as a sentinel on
    unpatched builds; clamp to 1..max)
  * exactly ONE BTN_TOUCH press/release per gesture
  * a fresh, monotonically increasing MT tracking id per contact
  * interpolate drags (DBP pad-mode first-move gate = 256/65535 units)

Devices are created once per arm (seat adoption takes ~1s after UI_DEV_CREATE)
and kept for the whole game session; call .close() on disarm/exit.
"""
import os
import time
import struct
import fcntl

UI_SET_EVBIT   = 0x40045564  # _IOW('U', 100, int)
UI_SET_KEYBIT  = 0x40045565  # _IOW('U', 101, int)
UI_SET_ABSBIT  = 0x40045567  # _IOW('U', 103, int)
UI_SET_PROPBIT = 0x4004556E  # _IOW('U', 110, int)
UI_DEV_CREATE  = 0x5501
UI_DEV_DESTROY = 0x5502

EV_SYN, EV_KEY, EV_ABS = 0x00, 0x01, 0x03
SYN_REPORT = 0
BTN_TOUCH = 0x14A
ABS_X, ABS_Y = 0x00, 0x01
ABS_MT_SLOT = 0x2F
ABS_MT_POSITION_X = 0x35
ABS_MT_POSITION_Y = 0x36
ABS_MT_TRACKING_ID = 0x39
INPUT_PROP_DIRECT = 0x01
EVFMT = "llHHi"

# ---------------------------------------------------------------------------
# Linux input-event-codes for everything the DOS keyboard surface can emit.
# ---------------------------------------------------------------------------
KEYS = {
    "esc": 1,
    "1": 2, "2": 3, "3": 4, "4": 5, "5": 6, "6": 7, "7": 8, "8": 9,
    "9": 10, "0": 11, "minus": 12, "equal": 13, "backspace": 14,
    "tab": 15,
    "q": 16, "w": 17, "e": 18, "r": 19, "t": 20, "y": 21, "u": 22,
    "i": 23, "o": 24, "p": 25, "lbracket": 26, "rbracket": 27,
    "enter": 28, "ctrl": 29,
    "a": 30, "s": 31, "d": 32, "f": 33, "g": 34, "h": 35, "j": 36,
    "k": 37, "l": 38, "semicolon": 39, "apostrophe": 40, "grave": 41,
    "shift": 42, "backslash": 43,
    "z": 44, "x": 45, "c": 46, "v": 47, "b": 48, "n": 49, "m": 50,
    "comma": 51, "dot": 52, "slash": 53, "rshift": 54,
    "alt": 56, "space": 57, "capslock": 58,
    "f1": 59, "f2": 60, "f3": 61, "f4": 62, "f5": 63, "f6": 64,
    "f7": 65, "f8": 66, "f9": 67, "f10": 68, "f11": 87, "f12": 88,
    "home": 102, "up": 103, "pgup": 104, "left": 105, "right": 106,
    "end": 107, "down": 108, "pgdn": 109, "insert": 110, "delete": 111,
}

# Modifiers the surface latches (tap once -> held until the next normal key).
MODIFIERS = ("ctrl", "shift", "alt")

# ---------------------------------------------------------------------------
# Keyboard layout data for the renderer. Each key: (label, keyname, width)
# where width is in flex units of the row. Shifted glyphs are cosmetic only --
# the shift LATCH produces the shifted character inside DOS itself.
# ---------------------------------------------------------------------------
LAYOUT_FROW = [
    ("`", "grave", 1.2),
    ("F1", "f1", 1), ("F2", "f2", 1), ("F3", "f3", 1), ("F4", "f4", 1),
    ("F5", "f5", 1), ("F6", "f6", 1), ("F7", "f7", 1), ("F8", "f8", 1),
    ("F9", "f9", 1), ("F10", "f10", 1),
]

LAYOUT_MAIN = [
    [
        # ESC lives on the always-visible base layout: DOS games lean on it
        # constantly (menus, back out); backtick moved to the Fn row.
        ("ESC", "esc", 1),
        ("1", "1", 1), ("2", "2", 1), ("3", "3", 1), ("4", "4", 1),
        ("5", "5", 1), ("6", "6", 1), ("7", "7", 1), ("8", "8", 1),
        ("9", "9", 1), ("0", "0", 1), ("-", "minus", 1), ("=", "equal", 1),
        ("BKSP", "backspace", 1.6),
    ],
    [
        ("TAB", "tab", 1.4),
        ("Q", "q", 1), ("W", "w", 1), ("E", "e", 1), ("R", "r", 1),
        ("T", "t", 1), ("Y", "y", 1), ("U", "u", 1), ("I", "i", 1),
        ("O", "o", 1), ("P", "p", 1), ("[", "lbracket", 1),
        ("]", "rbracket", 1), ("\\", "backslash", 1.2),
    ],
    [
        ("CTRL", "ctrl", 1.6),
        ("A", "a", 1), ("S", "s", 1), ("D", "d", 1), ("F", "f", 1),
        ("G", "g", 1), ("H", "h", 1), ("J", "j", 1), ("K", "k", 1),
        ("L", "l", 1), (";", "semicolon", 1), ("'", "apostrophe", 1),
        ("ENTER", "enter", 1.8),
    ],
    [
        ("SHIFT", "shift", 2.0),
        ("Z", "z", 1), ("X", "x", 1), ("C", "c", 1), ("V", "v", 1),
        ("B", "b", 1), ("N", "n", 1), ("M", "m", 1), (",", "comma", 1),
        (".", "dot", 1), ("/", "slash", 1), ("UP", "up", 1.2),
    ],
    [
        ("ALT", "alt", 1.4), ("Fn", "__frow", 1.2),
        ("SPACE", "space", 5.4),
        ("LEFT", "left", 1.2), ("DOWN", "down", 1.2), ("RIGHT", "right", 1.2),
    ],
]

# Default generic hotkey strip for the BOTH/hybrid mode (per-game profiles
# override this; seeded later from keyb2joypad.yml).
DEFAULT_HOTKEY_STRIP = [
    [("ESC", "esc"), ("ENTER", "enter"), ("SPACE", "space"),
     ("F1", "f1"), ("F2", "f2"), ("F3", "f3"), ("F4", "f4")],
    [("1", "1"), ("2", "2"), ("3", "3"), ("4", "4"), ("5", "5"),
     ("Y", "y"), ("N", "n")],
]


class UinputKeyboard(object):
    """Persistent virtual keyboard. Create on surface arm, close on disarm.

    Latching model: the surface calls tap(key, latched=set_of_modifiers);
    modifiers are pressed before and released after the key, then the caller
    clears its latch state. hold()/release() exist for a future held-key UX.
    """

    def __init__(self, name=b"lowerdeck-dos-kbd", settle=1.0):
        self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_KEY)
        for code in KEYS.values():
            fcntl.ioctl(self.fd, UI_SET_KEYBIT, code)
        dev = struct.pack("80sHHHHi", name, 0x03, 0x1209, 0x4C4B, 1, 0)
        dev += b"\x00" * (4 * 64 * 4)  # absmax/absmin/absfuzz/absflat unused
        os.write(self.fd, dev)
        fcntl.ioctl(self.fd, UI_DEV_CREATE)
        time.sleep(settle)  # let the Sway seat adopt the keyboard

    def _emit(self, etype, code, value):
        os.write(self.fd, struct.pack(EVFMT, 0, 0, etype, code, value))

    def _syn(self):
        self._emit(EV_SYN, SYN_REPORT, 0)

    def press(self, key):
        self._emit(EV_KEY, KEYS[key], 1)
        self._syn()

    def release(self, key):
        self._emit(EV_KEY, KEYS[key], 0)
        self._syn()

    def tap(self, key, latched=(), hold=0.04):
        """Press latched modifiers, tap the key, release modifiers."""
        for mod in latched:
            self._emit(EV_KEY, KEYS[mod], 1)
        self._emit(EV_KEY, KEYS[key], 1)
        self._syn()
        time.sleep(hold)
        self._emit(EV_KEY, KEYS[key], 0)
        for mod in latched:
            self._emit(EV_KEY, KEYS[mod], 0)
        self._syn()

    def close(self):
        try:
            fcntl.ioctl(self.fd, UI_DEV_DESTROY)
        finally:
            os.close(self.fd)


class UinputTouch(object):
    """Persistent virtual MT-B touchscreen (absolute, 640x480).

    Absolute devices CAN be pinned to an output: after creation, run
    `swaymsg input "4617:19531:lowerdeck-dos-touch" map_to_output DSI-2`
    so the re-emitted gestures land on RetroArch's (top) surface.
    """

    W, H = 640, 480

    def __init__(self, name=b"lowerdeck-dos-touch", settle=0.6):
        self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_KEY)
        fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_ABS)
        fcntl.ioctl(self.fd, UI_SET_KEYBIT, BTN_TOUCH)
        for a in (ABS_X, ABS_Y, ABS_MT_SLOT, ABS_MT_POSITION_X,
                  ABS_MT_POSITION_Y, ABS_MT_TRACKING_ID):
            fcntl.ioctl(self.fd, UI_SET_ABSBIT, a)
        fcntl.ioctl(self.fd, UI_SET_PROPBIT, INPUT_PROP_DIRECT)
        absmax = [0] * 64
        absmax[ABS_X], absmax[ABS_Y] = self.W - 1, self.H - 1
        absmax[ABS_MT_SLOT] = 9
        absmax[ABS_MT_POSITION_X] = self.W - 1
        absmax[ABS_MT_POSITION_Y] = self.H - 1
        absmax[ABS_MT_TRACKING_ID] = 65535
        dev = struct.pack("80sHHHHi", name, 0x03, 0x1209, 0x4C4B + 0, 2, 0)
        dev += struct.pack("64i", *absmax)
        dev += b"\x00" * (3 * 64 * 4)
        os.write(self.fd, dev)
        fcntl.ioctl(self.fd, UI_DEV_CREATE)
        self._tid = 0
        self._down = False
        time.sleep(settle)

    @staticmethod
    def _clamp(v, hi):
        # Hygiene: never emit 0 (RA (0,0) sentinel on unpatched builds).
        return max(1, min(int(v), hi - 1))

    def _emit(self, etype, code, value):
        os.write(self.fd, struct.pack(EVFMT, 0, 0, etype, code, value))

    def _syn(self):
        self._emit(EV_SYN, SYN_REPORT, 0)

    def down(self, x, y):
        if self._down:
            return
        self._down = True
        self._tid = (self._tid + 1) % 65536 or 1
        x, y = self._clamp(x, self.W), self._clamp(y, self.H)
        self._emit(EV_ABS, ABS_MT_SLOT, 0)
        self._emit(EV_ABS, ABS_MT_TRACKING_ID, self._tid)
        self._emit(EV_ABS, ABS_MT_POSITION_X, x)
        self._emit(EV_ABS, ABS_MT_POSITION_Y, y)
        self._emit(EV_KEY, BTN_TOUCH, 1)
        self._emit(EV_ABS, ABS_X, x)
        self._emit(EV_ABS, ABS_Y, y)
        self._syn()

    def move(self, x, y):
        if not self._down:
            return
        x, y = self._clamp(x, self.W), self._clamp(y, self.H)
        self._emit(EV_ABS, ABS_MT_SLOT, 0)
        self._emit(EV_ABS, ABS_MT_POSITION_X, x)
        self._emit(EV_ABS, ABS_MT_POSITION_Y, y)
        self._emit(EV_ABS, ABS_X, x)
        self._emit(EV_ABS, ABS_Y, y)
        self._syn()

    def up(self):
        if not self._down:
            return
        self._down = False
        self._emit(EV_ABS, ABS_MT_SLOT, 0)
        self._emit(EV_ABS, ABS_MT_TRACKING_ID, -1)
        self._emit(EV_KEY, BTN_TOUCH, 0)
        self._syn()

    def tap(self, x, y, hold=0.06):
        self.down(x, y)
        time.sleep(hold)
        self.up()

    def two_finger_tap(self, x=300, y=240, hold=0.07):
        """Brief two-contact tap -- DBP touchpad mode reads a second finger on
        pointer idx 1 as RIGHT click. Uses MT slots 0+1 directly."""
        if self._down:
            return
        self._tid = (self._tid + 2) % 65536 or 2
        x, y = self._clamp(x, self.W), self._clamp(y, self.H)
        self._emit(EV_ABS, ABS_MT_SLOT, 0)
        self._emit(EV_ABS, ABS_MT_TRACKING_ID, self._tid - 1)
        self._emit(EV_ABS, ABS_MT_POSITION_X, x)
        self._emit(EV_ABS, ABS_MT_POSITION_Y, y)
        self._emit(EV_ABS, ABS_MT_SLOT, 1)
        self._emit(EV_ABS, ABS_MT_TRACKING_ID, self._tid)
        self._emit(EV_ABS, ABS_MT_POSITION_X, min(x + 60, self.W - 2))
        self._emit(EV_ABS, ABS_MT_POSITION_Y, y)
        self._emit(EV_KEY, BTN_TOUCH, 1)
        self._emit(EV_ABS, ABS_X, x)
        self._emit(EV_ABS, ABS_Y, y)
        self._syn()
        time.sleep(hold)
        self._emit(EV_ABS, ABS_MT_SLOT, 0)
        self._emit(EV_ABS, ABS_MT_TRACKING_ID, -1)
        self._emit(EV_ABS, ABS_MT_SLOT, 1)
        self._emit(EV_ABS, ABS_MT_TRACKING_ID, -1)
        self._emit(EV_KEY, BTN_TOUCH, 0)
        self._syn()

    def drag(self, x1, y1, x2, y2, ms=400, steps=24):
        self.down(x1, y1)
        time.sleep(0.03)
        for i in range(1, steps + 1):
            t = i / float(steps)
            self.move(x1 + (x2 - x1) * t, y1 + (y2 - y1) * t)
            time.sleep(ms / 1000.0 / steps)
        time.sleep(0.03)
        self.up()

    def close(self):
        try:
            if self._down:
                self.up()
            fcntl.ioctl(self.fd, UI_DEV_DESTROY)
        finally:
            os.close(self.fd)