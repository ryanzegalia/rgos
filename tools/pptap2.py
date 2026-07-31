#!/usr/bin/env python3
# pptap2.py -- inject touch on the RG DS panels.
#   pptap2.py {bot|top} tap X Y
#   pptap2.py {bot|top} hold X Y [duration_s]     (press-and-hold, e.g. hold-to-send)
#   pptap2.py {bot|top} swipe X1 Y1 X2 Y2 [duration_s]
# bot = /dev/input/event2 (catalog / lowerdeck), top = /dev/input/event1 (menu_splash).
import struct, sys, time

DEV = {"top": "/dev/input/event1", "bot": "/dev/input/event2"}
EV_SYN, EV_KEY, EV_ABS = 0x00, 0x01, 0x03
SYN_REPORT = 0
BTN_TOUCH = 0x14a
ABS_X, ABS_Y = 0x00, 0x01
ABS_MT_SLOT, ABS_MT_TRACKING_ID = 0x2f, 0x39
ABS_MT_POSITION_X, ABS_MT_POSITION_Y = 0x35, 0x36
FMT = "llHHi"  # 64-bit input_event


def emit(f, typ, code, val):
    f.write(struct.pack(FMT, 0, 0, typ, code, val))


def syn(f):
    emit(f, EV_SYN, SYN_REPORT, 0)
    f.flush()


def down(f, x, y, tid=77):
    emit(f, EV_ABS, ABS_MT_SLOT, 0)
    emit(f, EV_ABS, ABS_MT_TRACKING_ID, tid)
    emit(f, EV_KEY, BTN_TOUCH, 1)
    emit(f, EV_ABS, ABS_MT_POSITION_X, x)
    emit(f, EV_ABS, ABS_MT_POSITION_Y, y)
    emit(f, EV_ABS, ABS_X, x)
    emit(f, EV_ABS, ABS_Y, y)
    syn(f)


def move(f, x, y):
    emit(f, EV_ABS, ABS_MT_POSITION_X, x)
    emit(f, EV_ABS, ABS_MT_POSITION_Y, y)
    emit(f, EV_ABS, ABS_X, x)
    emit(f, EV_ABS, ABS_Y, y)
    syn(f)


def up(f):
    emit(f, EV_ABS, ABS_MT_TRACKING_ID, -1)
    emit(f, EV_KEY, BTN_TOUCH, 0)
    syn(f)


def main():
    scr, act = sys.argv[1], sys.argv[2]
    f = open(DEV[scr], "wb")
    if act == "tap":
        x, y = int(sys.argv[3]), int(sys.argv[4])
        down(f, x, y)
        time.sleep(0.06)
        up(f)
    elif act == "hold":
        x, y = int(sys.argv[3]), int(sys.argv[4])
        dur = float(sys.argv[5]) if len(sys.argv) > 5 else 1.2
        down(f, x, y)
        time.sleep(dur)
        up(f)
    elif act == "swipe":
        x1, y1, x2, y2 = (int(a) for a in sys.argv[3:7])
        dur = float(sys.argv[7]) if len(sys.argv) > 7 else 0.6
        steps = 24
        down(f, x1, y1)
        time.sleep(0.03)
        for i in range(1, steps + 1):
            t = i / steps
            move(f, int(x1 + (x2 - x1) * t), int(y1 + (y2 - y1) * t))
            time.sleep(dur / steps)
        time.sleep(0.05)
        up(f)
    else:
        sys.exit("unknown action " + act)
    f.close()


if __name__ == "__main__":
    main()
