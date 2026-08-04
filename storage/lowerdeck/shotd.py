#!/usr/bin/env python3
"""shotd -- a screenshot hotkey daemon for rgOS.

Hold FUNCTION and tap L2 -> both panels are grabbed to /storage/screenshots as
two PNGs (top + bottom), and the LED blips green so you know it landed. Walk the
UI, press the chord on every screen you want, pull the folder when you're done.

Why a standalone daemon: evdev is multi-reader (the same fact the touch layer
rides), so this reads the pad node in parallel with the catalog without stealing
input -- it never touches what the frontend sees. grim captures the compositor
output, so it works on ANY lowerdeck screen (catalog, activity, Pal Park, the
Poketch deck, DOS). It canNOT capture a live RetroArch game frame (direct
scanout comes back black) -- use RA's own SCREENSHOT netcmd for in-game.
"""
import os
import struct
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from haptics import HapticMotor          # rumble feedback (same event7 FF node)
except Exception:                             # never let a missing motor kill capture
    HapticMotor = None

PAD_NODE = "/dev/input/event7"            # retrogame_joypad (js0 event7)
SHOT_DIR = "/storage/screenshots"
LOG = "/tmp/shotd.log"
GLOW = "/run/glowd.cmd"                    # optional LED feedback (glowd)

# input_event on aarch64: struct input_event { timeval(2*long); u16 type; u16 code; s32 value }
_EV_FMT = "@llHHi"
_EV_SZ = struct.calcsize(_EV_FMT)
_EV_KEY = 0x01

# the chord: hold FUNCTION (BTN_MODE), tap L2. FUNCTION is the dedicated combo
# modifier on this pad; L2 is otherwise free in the frontend. (codes from
# catalog.py: BTN_MODE=0x13c, BTN_L2=0x138.)
BTN_MODE = 0x13c
BTN_L2 = 0x138

# grim output names (swaymsg -t get_outputs): the two DSI panels. DSI-2 is the
# PHYSICAL TOP screen (the game / now-playing), DSI-1 is the bottom (lowerdeck).
# Verified against catalog.py's shelf-thumbnail (grim -o DSI-2 == "the TOP panel")
# and a live capture set 2026-07-17.
OUT_TOP = "DSI-2"
OUT_BOT = "DSI-1"

# grim needs to find the compositor; the frontend runs on wayland under this
# runtime dir (same one SWAYSOCK lives in).
_ENV = dict(os.environ)
_ENV.setdefault("XDG_RUNTIME_DIR", "/run/0-runtime-dir")


def _log(msg):
    try:
        with open(LOG, "a") as f:
            f.write("%s shotd: %s\n" % (time.strftime("%H:%M:%S"), msg))
    except OSError:
        pass


def _wayland_display():
    """Find the wayland socket name under the runtime dir (wayland-1, usually)."""
    rd = _ENV["XDG_RUNTIME_DIR"]
    try:
        socks = sorted(n for n in os.listdir(rd)
                       if n.startswith("wayland-") and not n.endswith(".lock"))
        return socks[0] if socks else "wayland-1"
    except OSError:
        return "wayland-1"


def _blip(color="green"):
    try:
        with open(GLOW, "w") as f:
            f.write("pulse %s 1\n" % color)
    except OSError:
        pass


# rumble motor (best-effort singleton). Its own O_RDWR fd on event7 -- non-
# grabbing, so it coexists with our button read loop and the frontend.
_MOTOR = None


def _motor():
    global _MOTOR
    if _MOTOR is None and HapticMotor is not None:
        try:
            _MOTOR = HapticMotor()
        except Exception as e:
            _log("no haptic motor: %r" % e)
            _MOTOR = False                    # sentinel: tried once, unavailable
    return _MOTOR or None


def _buzz(ok=True):
    m = _motor()
    if not m:
        return
    try:
        if ok:
            m.tick(duration_ms=95, strong=0xE800, weak=0x7000)   # firm "got it"
        else:
            m.play("error")                                      # double reject
    except OSError as e:
        _log("buzz failed: %r" % e)


def _grab(out, path):
    try:
        r = subprocess.run(["grim", "-o", out, path], env=_ENV,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                           timeout=8)
        if r.returncode != 0:
            _log("grim %s failed rc=%d %s" % (out, r.returncode,
                                              r.stderr.decode("utf-8", "replace").strip()))
            return False
        return True
    except (OSError, subprocess.SubprocessError) as e:
        _log("grim %s errored: %r" % (out, e))
        return False


def capture():
    _buzz(True)                               # instant "press landed" feedback
    os.makedirs(SHOT_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    top = os.path.join(SHOT_DIR, "shot-%s-top.png" % stamp)
    bot = os.path.join(SHOT_DIR, "shot-%s-bot.png" % stamp)
    ok_t, ok_b = _grab(OUT_TOP, top), _grab(OUT_BOT, bot)
    if ok_t or ok_b:
        _blip("green")
        _log("captured %s (top=%s bot=%s)" % (stamp, ok_t, ok_b))
    else:
        _buzz(False)                          # error rumble: nothing was saved
        _blip("red")
        _log("capture FAILED %s" % stamp)


def main():
    _ENV["WAYLAND_DISPLAY"] = _wayland_display()
    _log("start (pad=%s wayland=%s outputs=%s/%s)"
         % (PAD_NODE, _ENV["WAYLAND_DISPLAY"], OUT_TOP, OUT_BOT))
    held = {BTN_MODE: False, BTN_L2: False}
    while True:
        try:
            fd = os.open(PAD_NODE, os.O_RDONLY)
        except OSError as e:
            _log("pad open failed %r; retry in 3s" % e)
            time.sleep(3.0)
            continue
        try:
            buf = b""
            while True:
                data = os.read(fd, _EV_SZ * 64)
                if not data:
                    break
                buf += data
                while len(buf) >= _EV_SZ:
                    _, _, typ, code, val = struct.unpack(_EV_FMT, buf[:_EV_SZ])
                    buf = buf[_EV_SZ:]
                    if typ != _EV_KEY or code not in held:
                        continue
                    if val == 1:                      # press
                        # fire on the L2 EDGE while FUNCTION is already down
                        if code == BTN_L2 and held[BTN_MODE]:
                            capture()
                        held[code] = True
                    elif val == 0:                    # release
                        held[code] = False
        except OSError as e:
            _log("pad read lost %r; reopening" % e)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
        time.sleep(0.5)


if __name__ == "__main__":
    main()