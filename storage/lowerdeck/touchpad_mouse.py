#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
# touchpad_mouse.py - turn the RG DS BOTTOM Goodix panel (event2) into a virtual
# RELATIVE mouse via a kernel uinput node, so RetroArch's `udev` input driver reads
# it as a real RETRO_DEVICE_MOUSE. DOSBox-Pure then drives the DOS cursor with it.
#
# WHY a uinput node (not the rgstic SDL-inject trick): RetroArch here runs with
# input_driver=udev and reads /dev/input/eventN directly - there is NO SDL queue to
# inject into. The rgstic LD_PRELOAD shim only works because DraStic is an in-process
# SDL2 app. For udev-RetroArch the only path is a real kernel input device. This
# daemon creates one.
#
# Gestures (laptop-touchpad style, relative):
#   1 finger drag .............. move cursor
#   quick tap .................. left click
#   two-finger tap ............. right click
#   press-and-hold then drag ... left-button drag (hold)
#
# Coexistence: opens event2 read-only WITHOUT EVIOCGRAB, so catalog.py keeps seeing
# the same touches (it gates its own handling off while touchpad mode is active).
#
# Lifecycle: runs until SIGTERM/SIGINT, then destroys the uinput node cleanly.
# catalog.py spawns it via Popen on enable and .terminate()s it on exit.
#
# Tuning: env TOUCHPAD_SENS (float, default 1.3), TOUCHPAD_DEBUG=1 for event logging,
#         TOUCHPAD_EVENT (default /dev/input/event2).
#
# CLI:  python3 touchpad_mouse.py            # run until killed
#       TOUCHPAD_DEBUG=1 python3 touchpad_mouse.py

import fcntl
import math
import os
import select
import signal
import struct
import sys
import time

# ---- uinput ioctls (same encoding as uinput_kbd.py) ----
UI_SET_EVBIT = 0x40045564   # _IOW('U', 100, int)
UI_SET_KEYBIT = 0x40045565  # _IOW('U', 101, int)
UI_SET_RELBIT = 0x40045566  # _IOW('U', 102, int)
UI_DEV_CREATE = 0x5501      # _IO('U', 1)
UI_DEV_DESTROY = 0x5502     # _IO('U', 2)

# ---- linux/input-event-codes.h ----
EV_SYN, EV_KEY, EV_REL, EV_ABS = 0x00, 0x01, 0x02, 0x03
SYN_REPORT = 0
REL_X, REL_Y = 0x00, 0x01
BTN_LEFT, BTN_RIGHT, BTN_MIDDLE = 0x110, 0x111, 0x112
ABS_MT_SLOT = 0x2F
ABS_MT_POSITION_X = 0x35
ABS_MT_POSITION_Y = 0x36
ABS_MT_TRACKING_ID = 0x39

# struct input_event: { struct timeval (2x long), __u16 type, __u16 code, __s32 value }
# native size/alignment => 24 bytes on the device's 64-bit kernel.
EVFMT = "llHHi"
EVSIZE = struct.calcsize(EVFMT)

# ---- gesture thresholds ----
SENS = float(os.environ.get("TOUCHPAD_SENS", "1.3"))   # px-of-finger -> px-of-cursor
TAP_TIME = 0.25       # max seconds for a tap-to-be-a-click
TAP_DIST = 16.0       # max finger travel (px) for a tap to still count as a click
RIGHT_TAP_TIME = 0.40  # two-finger tap is a little more forgiving
HOLD_S = 0.45         # press-and-hold this long (while still) -> begin a drag
IDLE_TICK = 0.04      # select() wakeup so hold-drag can fire with no new events
DEBUG = os.environ.get("TOUCHPAD_DEBUG") == "1"
EVENT_NODE = os.environ.get("TOUCHPAD_EVENT", "/dev/input/event2")


def log(*a):
    if DEBUG:
        print("[touchpad]", *a, file=sys.stderr, flush=True)


class UinputMouse:
    """Relative mouse uinput device. .move()/.click()/.button() then .close()."""

    def __init__(self, name=b"lowerdeck-touch-mouse"):
        self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_KEY)
        fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_REL)
        for code in (BTN_LEFT, BTN_RIGHT, BTN_MIDDLE):
            fcntl.ioctl(self.fd, UI_SET_KEYBIT, code)
        for code in (REL_X, REL_Y):
            fcntl.ioctl(self.fd, UI_SET_RELBIT, code)
        # legacy uinput_user_dev: name[80] + input_id{bus,vid,pid,ver} + ff_max(i)
        # + absmin/absmax/absfuzz/absflat[64] int32 arrays (zeroed; unused for REL).
        dev = struct.pack("80sHHHHi", name, 0x03, 0x1209, 0x4C4D, 1, 0) + b"\x00" * (4 * 64 * 4)
        os.write(self.fd, dev)
        fcntl.ioctl(self.fd, UI_DEV_CREATE)
        time.sleep(0.4)  # let udev/RetroArch notice the hotplugged device
        self._left_down = False
        log("uinput mouse created")

    def _emit(self, etype, code, value):
        os.write(self.fd, struct.pack(EVFMT, 0, 0, etype, code, value))

    def _syn(self):
        self._emit(EV_SYN, SYN_REPORT, 0)

    def move(self, dx, dy):
        if dx == 0 and dy == 0:
            return
        if dx:
            self._emit(EV_REL, REL_X, int(dx))
        if dy:
            self._emit(EV_REL, REL_Y, int(dy))
        self._syn()

    def button(self, code, down):
        self._emit(EV_KEY, code, 1 if down else 0)
        self._syn()
        if code == BTN_LEFT:
            self._left_down = bool(down)

    def click(self, code=BTN_LEFT):
        self.button(code, True)
        time.sleep(0.02)
        self.button(code, False)

    def close(self):
        try:
            if self._left_down:
                self.button(BTN_LEFT, False)
        except Exception:
            pass
        try:
            fcntl.ioctl(self.fd, UI_DEV_DESTROY)
        except Exception:
            pass
        try:
            os.close(self.fd)
        except Exception:
            pass
        log("uinput mouse destroyed")


class TouchReader:
    """Reads MT-B protocol from the bottom panel and drives a UinputMouse."""

    def __init__(self, mouse, node=EVENT_NODE):
        # O_RDONLY, NO EVIOCGRAB -> catalog.py keeps receiving the same touches.
        self.fd = os.open(node, os.O_RDONLY | os.O_NONBLOCK)
        self.m = mouse
        self.cur_slot = 0
        self.active = {}          # slot -> [x, y]
        self.pending_release = set()
        self.last = None          # (x, y) of primary finger from prior frame
        self.frac = [0.0, 0.0]    # sub-pixel REL accumulators
        # per-gesture (touchdown..all-up) state
        self.g_start = 0.0
        self.g_moved = 0.0
        self.g_maxcontacts = 0
        self.dragging = False

    # ---- gesture bookkeeping ----
    def _primary(self):
        return min(self.active) if self.active else None

    def _begin_gesture(self):
        self.g_start = time.monotonic()
        self.g_moved = 0.0
        self.g_maxcontacts = len(self.active)
        self.dragging = False
        self.last = None
        self.frac = [0.0, 0.0]
        log("gesture begin")

    def _maybe_hold_drag(self):
        if (not self.dragging and len(self.active) == 1
                and self.g_moved < TAP_DIST
                and (time.monotonic() - self.g_start) > HOLD_S):
            self.m.button(BTN_LEFT, True)
            self.dragging = True
            log("hold-drag start")

    def _end_gesture(self):
        dur = time.monotonic() - self.g_start
        if self.dragging:
            self.m.button(BTN_LEFT, False)
            self.dragging = False
            log("hold-drag end")
        elif self.g_maxcontacts >= 2 and dur < RIGHT_TAP_TIME and self.g_moved < TAP_DIST * 1.6:
            self.m.click(BTN_RIGHT)
            log("right click")
        elif self.g_maxcontacts == 1 and dur < TAP_TIME and self.g_moved < TAP_DIST:
            self.m.click(BTN_LEFT)
            log("left click")
        self.last = None

    # ---- raw event handling ----
    def _apply_event(self, etype, code, value):
        if etype == EV_ABS:
            if code == ABS_MT_SLOT:
                self.cur_slot = value
            elif code == ABS_MT_TRACKING_ID:
                if value == -1:
                    self.pending_release.add(self.cur_slot)
                else:
                    self.active.setdefault(self.cur_slot, [0, 0])
            elif code == ABS_MT_POSITION_X:
                self.active.setdefault(self.cur_slot, [0, 0])[0] = value
            elif code == ABS_MT_POSITION_Y:
                self.active.setdefault(self.cur_slot, [0, 0])[1] = value
        elif etype == EV_SYN and code == SYN_REPORT:
            self._commit_frame()

    def _commit_frame(self):
        was_empty = not self.active or all(s in self.pending_release for s in self.active)
        # a fresh contact appearing while nothing was tracked starts a new gesture
        if self.active and self.last is None and not self.pending_release:
            if was_empty or self.g_start == 0.0 or self.g_maxcontacts == 0:
                self._begin_gesture()
        self.g_maxcontacts = max(self.g_maxcontacts, len(self.active))

        p = self._primary()
        if p is not None:
            px, py = self.active[p]
            if self.last is None:
                self.last = (px, py)
            else:
                dx = (px - self.last[0]) * SENS + self.frac[0]
                dy = (py - self.last[1]) * SENS + self.frac[1]
                idx, idy = int(dx), int(dy)
                self.frac[0], self.frac[1] = dx - idx, dy - idy
                if idx or idy:
                    self.m.move(idx, idy)
                self.g_moved += math.hypot(px - self.last[0], py - self.last[1])
                self.last = (px, py)
            self._maybe_hold_drag()

        # process lifts
        if self.pending_release:
            for s in self.pending_release:
                self.active.pop(s, None)
            self.pending_release.clear()
            if not self.active:
                self._end_gesture()
                self.g_maxcontacts = 0
            else:
                # primary may have changed; re-seat to avoid a jump
                self.last = None

    def pump(self):
        try:
            data = os.read(self.fd, EVSIZE * 64)
        except BlockingIOError:
            return
        except OSError as e:
            log("read error", e)
            return
        for off in range(0, len(data) - EVSIZE + 1, EVSIZE):
            _s, _us, etype, code, value = struct.unpack(EVFMT, data[off:off + EVSIZE])
            self._apply_event(etype, code, value)

    def tick(self):
        # called on idle so hold-drag fires even when the finger is perfectly still
        if self.active:
            self._maybe_hold_drag()

    def close(self):
        try:
            os.close(self.fd)
        except Exception:
            pass


def main():
    running = {"v": True}

    def _stop(*_):
        running["v"] = False

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    try:
        mouse = UinputMouse()
    except Exception as e:
        print(f"FATAL: cannot create uinput mouse: {e}", file=sys.stderr, flush=True)
        return 2
    try:
        reader = TouchReader(mouse)
    except Exception as e:
        print(f"FATAL: cannot open {EVENT_NODE}: {e}", file=sys.stderr, flush=True)
        mouse.close()
        return 3

    print(f"touchpad_mouse: armed on {EVENT_NODE} (sens={SENS})", flush=True)
    poller = select.poll()
    poller.register(reader.fd, select.POLLIN)
    try:
        while running["v"]:
            events = poller.poll(IDLE_TICK * 1000)
            if events:
                reader.pump()
            else:
                reader.tick()
    finally:
        reader.close()
        mouse.close()
        print("touchpad_mouse: stopped", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
