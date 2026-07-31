# SPDX-License-Identifier: GPL-2.0-or-later
"""
touch_drive.py -- inject taps/swipes into the catalog's Route B touch path (the successor
to the session-transient 'cattap' helpers, IN THE REPO so it survives reboots).

Writes MT-protocol-B input_events directly INTO the real bottom Goodix node
(/dev/input/by-path/platform-fe5e0000.i2c-event): evdev's write() injects through the
input core, so every reader -- including catalog._BottomTouch's open fd -- sees them
exactly like a finger. Coordinates are raw panel pixels (0..639 / 0..479), 1:1 with the
bottom surface, matching what _BottomTouch expects. This drives OUR UI only; a running
game gets real-stylus events via sway -> wl_touch, not this node's readers... but sway
ALSO sees these injected events, so don't drive it mid-game unless that's the intent.

Usage: python3 touch_drive.py CMD [CMD...]
  Each CMD is one quoted string:
    "tap X Y"                       press+release at (X,Y)
    "swipe X1 Y1 X2 Y2 [MS]"        drag over MS milliseconds (default 300); ends with a
                                    short settle-hold so kinetic flings stay small
    "btn CODE"                      gamepad button press+release into event7 (FUNCTION=316
                                    toggles the in-game overlay -- ONE per command, grim to
                                    verify state; parity drifts if you fire blind)
    "wait MS"                       sleep between commands
Remember the idle-dim rule: >25s since the last touch, the FIRST gesture is swallowed --
lead scripts with a throwaway "tap 320 30" + "wait 400".
"""

import os
import struct
import sys
import time

NODE = "/dev/input/by-path/platform-fe5e0000.i2c-event"
PAD_NODE = "/dev/input/event7"

EV_SYN, EV_KEY, EV_ABS = 0x00, 0x01, 0x03
SYN_REPORT = 0
ABS_MT_SLOT = 0x2F
ABS_MT_TRACKING_ID = 0x39
ABS_MT_POSITION_X = 0x35
ABS_MT_POSITION_Y = 0x36

_tid = int(time.time()) % 60000   # tracking id; any non-negative value reads as DOWN


def _emit(fd, etype, code, value):
    # struct input_event, aarch64: timeval (2x s64) + u16,u16,s32; kernel restamps times
    os.write(fd, struct.pack("<qqHHi", 0, 0, etype, code, value))


def _syn(fd):
    _emit(fd, EV_SYN, SYN_REPORT, 0)


def _down(fd, x, y):
    global _tid
    _tid += 1
    _emit(fd, EV_ABS, ABS_MT_SLOT, 0)
    _emit(fd, EV_ABS, ABS_MT_TRACKING_ID, _tid)
    _emit(fd, EV_ABS, ABS_MT_POSITION_X, int(x))
    _emit(fd, EV_ABS, ABS_MT_POSITION_Y, int(y))
    _syn(fd)


def _move(fd, x, y):
    _emit(fd, EV_ABS, ABS_MT_POSITION_X, int(x))
    _emit(fd, EV_ABS, ABS_MT_POSITION_Y, int(y))
    _syn(fd)


def _up(fd):
    _emit(fd, EV_ABS, ABS_MT_TRACKING_ID, -1)
    _syn(fd)


def tap(fd, x, y, hold=0.08):
    _down(fd, x, y)
    time.sleep(hold)
    _up(fd)


def swipe(fd, x1, y1, x2, y2, ms=300):
    steps = max(8, int(ms / 16))
    _down(fd, x1, y1)
    for i in range(1, steps + 1):
        t = i / steps
        _move(fd, x1 + (x2 - x1) * t, y1 + (y2 - y1) * t)
        time.sleep(ms / 1000.0 / steps)
    time.sleep(0.15)                 # settle-hold: kills the release velocity (no fling)
    _move(fd, x2, y2)
    _up(fd)


def btn(code, hold=0.09):
    pfd = os.open(PAD_NODE, os.O_WRONLY)
    try:
        _emit(pfd, EV_KEY, code, 1)
        _syn(pfd)
        time.sleep(hold)
        _emit(pfd, EV_KEY, code, 0)
        _syn(pfd)
    finally:
        os.close(pfd)


def main():
    fd = os.open(NODE, os.O_WRONLY)
    try:
        for cmd in sys.argv[1:]:
            p = cmd.split()
            if not p:
                continue
            if p[0] == "tap":
                tap(fd, float(p[1]), float(p[2]))
            elif p[0] == "swipe":
                ms = int(p[5]) if len(p) > 5 else 300
                swipe(fd, float(p[1]), float(p[2]), float(p[3]), float(p[4]), ms)
            elif p[0] == "btn":
                btn(int(p[1]))
            elif p[0] == "wait":
                time.sleep(int(p[1]) / 1000.0)
            else:
                print("?? %s" % cmd, file=sys.stderr)
            time.sleep(0.12)         # inter-command gap: distinct gestures, never merged
    finally:
        os.close(fd)


if __name__ == "__main__":
    main()