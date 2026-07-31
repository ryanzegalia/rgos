#!/usr/bin/env python3
# Probe the RG DS rumble motor's real FF capability ceiling (event7).
import ctypes, fcntl, os, glob

EV_FF = 0x15
def _ior(nr, size): return (2 << 30) | (0x45 << 8) | nr | (size << 16)

NAMES = {0x50:"RUMBLE",0x51:"PERIODIC",0x52:"CONSTANT",0x53:"SPRING",0x54:"FRICTION",
         0x55:"DAMPER",0x56:"INERTIA",0x57:"RAMP",0x58:"SQUARE",0x59:"TRIANGLE",
         0x5a:"SINE",0x5b:"SAW_UP",0x5c:"SAW_DOWN",0x5d:"CUSTOM",0x60:"GAIN",0x61:"AUTOCENTER"}

dev = "/dev/input/event7"
fd = os.open(dev, os.O_RDONLY)
buf = (ctypes.c_uint8 * 16)()
fcntl.ioctl(fd, _ior(0x20 + EV_FF, 16), buf)           # EVIOCGBIT(EV_FF)
supported = [NAMES[c] for c in sorted(NAMES) if buf[c // 8] & (1 << (c % 8))]
print("FF effects supported :", supported)

neff = ctypes.c_int(0)
try:
    fcntl.ioctl(fd, _ior(0x84, 4), neff)               # EVIOCGEFFECTS
    print("max simultaneous fx :", neff.value)
except OSError as e:
    print("EVIOCGEFFECTS failed:", e)
os.close(fd)

vib = (glob.glob("/sys/class/leds/*vib*") + glob.glob("/sys/class/leds/*motor*") +
       glob.glob("/sys/class/timed_output/*") + glob.glob("/sys/bus/platform/drivers/pwm-vibra/*") +
       glob.glob("/sys/bus/platform/drivers/gpio-vibrator/*"))
print("sysfs vibrator nodes :", vib or "none (FF-only)")
