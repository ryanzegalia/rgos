# SPDX-License-Identifier: GPL-2.0-or-later
# uinput_kbd.py - tiny virtual KEYBOARD (ctypes/ioctl, no pip). Creates a uinput device
# whose key events the compositor routes to the FOCUSED surface (gptokeyb's mechanism).
#
# VERDICT 2026-06-11 (the DraStic investigation): DraStic IGNORES Wayland keyboard
# entirely - it is SDL2-JOYSTICK-only (reads event7 directly; its readme keyboard docs
# + the drastic.gptk letters are Pandora-era vestiges; gptokeyb only matters for its
# -sudokill combo). The working DraStic hook is EVDEV WRITE INJECTION into the real
# pad's node instead - see the chapter's "DRASTIC CONTROL HOOK" section. This module
# stays for future surface-focused keyboard needs (it registers + delivers fine; it
# was verified against sway's input list live).
#
# CLI test:  python3 uinput_kbd.py s        # create kbd, tap 's', destroy
#            python3 uinput_kbd.py m 0.5    # custom hold seconds

import fcntl
import os
import struct
import sys
import time

UI_SET_EVBIT = 0x40045564     # _IOW('U', 100, int)
UI_SET_KEYBIT = 0x40045565    # _IOW('U', 101, int)
UI_DEV_CREATE = 0x5501        # _IO('U', 1)
UI_DEV_DESTROY = 0x5502       # _IO('U', 2)
EV_SYN, EV_KEY = 0x00, 0x01
SYN_REPORT = 0

# linux input-event-codes KEY_* for everything DraStic understands (+ menu nav spares)
KEYS = {
    "esc": 1, "1": 2, "2": 3, "enter": 28, "space": 57,
    "s": 31, "l": 38, "m": 50, "f": 33, "x": 45, "z": 44, "c": 46,
    "up": 103, "down": 108, "left": 105, "right": 106,
    "lshift": 42,
}


class UinputKeyboard:
    """Create once, .press() many, .close() at teardown. The 0.4s settle after create
    is REQUIRED - the compositor needs a beat to pick the hotplugged device up."""

    def __init__(self, name=b"lowerdeck-virtual-keyboard"):
        self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_KEY)
        for code in KEYS.values():
            fcntl.ioctl(self.fd, UI_SET_KEYBIT, code)
        # legacy struct uinput_user_dev: name[80] + input_id{bus,vid,pid,ver} + ff_max
        # + absmax/absmin/absfuzz/absflat[64] int32 arrays (zeroed)
        dev = struct.pack("80sHHHHi", name, 0x03, 0x1209, 0x4C4B, 1, 0) + b"\x00" * (4 * 64 * 4)
        os.write(self.fd, dev)
        fcntl.ioctl(self.fd, UI_DEV_CREATE)
        time.sleep(0.4)

    def _emit(self, etype, code, value):
        os.write(self.fd, struct.pack("llHHi", 0, 0, etype, code, value))

    def press(self, key, hold=0.06, shift=False):
        """Tap a key (name from KEYS). shift=True wraps it in LSHIFT (DraStic's
        shift+M = file menu)."""
        code = KEYS[key]
        if shift:
            self._emit(EV_KEY, KEYS["lshift"], 1)
            self._emit(EV_SYN, SYN_REPORT, 0)
        self._emit(EV_KEY, code, 1)
        self._emit(EV_SYN, SYN_REPORT, 0)
        time.sleep(hold)
        self._emit(EV_KEY, code, 0)
        self._emit(EV_SYN, SYN_REPORT, 0)
        if shift:
            self._emit(EV_KEY, KEYS["lshift"], 0)
            self._emit(EV_SYN, SYN_REPORT, 0)

    def close(self):
        try:
            fcntl.ioctl(self.fd, UI_DEV_DESTROY)
        except Exception:
            pass
        try:
            os.close(self.fd)
        except Exception:
            pass


if __name__ == "__main__":
    key = sys.argv[1] if len(sys.argv) > 1 else "s"
    hold = float(sys.argv[2]) if len(sys.argv) > 2 else 0.06
    kbd = UinputKeyboard()
    kbd.press(key, hold)
    time.sleep(0.2)
    kbd.close()
    print(f"injected '{key}' (hold {hold}s)")
