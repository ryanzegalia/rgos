#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
# probe_touch.py - Route B coexistence gate probe for the RG DS.
#
# Passively reads a touch panel's evdev node (default BOTTOM = /dev/input/event2)
# and prints decoded MT protocol-B touches for N seconds, then exits cleanly.
#
# SAFETY: opens O_RDONLY|O_NONBLOCK and NEVER calls EVIOCGRAB, so it coexists with
# the compositor (per rgds-dualscreen-frontend lesson set). It just times out and
# closes -- never Ctrl-C it (that is the evtest-wedge footgun, and this is not evtest).
#
# GATE QUESTION: while this runs, tap the panel. If TOUCH lines appear here AND the
# app on that screen (ES/lowerdeck) still reacts to the tap, Route B works: the
# compositor does NOT exclusively grab the node, and we get raw panel pixels directly.
#
#   usage: probe_touch.py [seconds=12] [/dev/input/eventX=event2]

import os, struct, select, sys, time

SECS = float(sys.argv[1]) if len(sys.argv) > 1 else 12.0
DEV  = sys.argv[2] if len(sys.argv) > 2 else "/dev/input/event2"

EV_SYN, EV_KEY, EV_ABS = 0x00, 0x01, 0x03
SYN_REPORT = 0x00
BTN_TOUCH = 0x14a
ABS_MT_SLOT, ABS_MT_TRACKING_ID = 0x2f, 0x39
ABS_MT_POSITION_X, ABS_MT_POSITION_Y = 0x35, 0x36

# struct input_event on aarch64 LP64: __kernel_long sec(8), usec(8), u16 type,
# u16 code, s32 value  => 24 bytes. Native byte order.
FMT = "llHHi"
SZ = struct.calcsize(FMT)

fd = os.open(DEV, os.O_RDONLY | os.O_NONBLOCK)
print(f"[probe] opened {DEV} fd={fd} event_size={SZ}B  watching {SECS:.0f}s -- TAP NOW", flush=True)

x = y = None
down = False
syn_frames = 0
deadline = time.monotonic() + SECS
try:
    while time.monotonic() < deadline:
        r, _, _ = select.select([fd], [], [], 0.2)
        if not r:
            continue
        try:
            buf = os.read(fd, SZ * 128)
        except BlockingIOError:
            continue
        for off in range(0, len(buf) - SZ + 1, SZ):
            _s, _u, typ, code, val = struct.unpack(FMT, buf[off:off + SZ])
            if typ == EV_ABS and code == ABS_MT_POSITION_X:
                x = val
            elif typ == EV_ABS and code == ABS_MT_POSITION_Y:
                y = val
            elif typ == EV_KEY and code == BTN_TOUCH:
                down = bool(val)
                print(f"[probe] BTN_TOUCH {'DOWN' if down else 'up'}", flush=True)
            elif typ == EV_SYN and code == SYN_REPORT:
                syn_frames += 1
                if x is not None and y is not None:
                    print(f"[probe] TOUCH x={x:>4} y={y:>4}", flush=True)
finally:
    os.close(fd)
print(f"[probe] DONE syn_frames={syn_frames}  (0 frames while tapping => node is grabbed/no events)", flush=True)
