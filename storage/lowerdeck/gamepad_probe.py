#!/usr/bin/env python3
# Passive raw-evdev probe of the RG DS gamepad (event7 / retrogame_joypad) to learn the
# exact code->button map for THIS device before wiring gamepad nav into catalog.py.
# Non-grabbing O_RDONLY (coexists with ES). Prints each BTN press + significant ABS moves.
import os, struct, time, select

NODE = "/dev/input/event7"
FMT = "@llHHi"          # struct input_event on aarch64
SZ = struct.calcsize(FMT)

fd = os.open(NODE, os.O_RDONLY | os.O_NONBLOCK)
print("PROBE START - press buttons now (A B X Y, L1 R1, DPAD u/d/l/r, FUNCTION)", flush=True)
t0 = time.time()
seen = {}
while time.time() - t0 < 30:
    r, _, _ = select.select([fd], [], [], 0.3)
    if not r:
        continue
    data = os.read(fd, SZ * 64)
    for off in range(0, len(data) - SZ + 1, SZ):
        _, _, typ, code, val = struct.unpack(FMT, data[off:off + SZ])
        if typ == 1:                       # EV_KEY (buttons)
            print(f"BTN code={code} 0x{code:x} val={val}", flush=True)
        elif typ == 3:                     # EV_ABS (sticks / dpad)
            last = seen.get(code)
            if last is None or abs(val - last) > 300:
                seen[code] = val
                print(f"ABS code={code} 0x{code:x} val={val}", flush=True)
print("PROBE END", flush=True)
os.close(fd)
