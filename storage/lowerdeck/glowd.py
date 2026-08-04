#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
# glowd.py - the RG DS light conductor (2026-07-10).
#
# One daemon owns all three PWM LED channels and turns them into a small, calm language:
#
#   UPPER window (green + red dies share one light pipe -> mixable green..orange..red):
#     steady green            = awake and fine (respects led.color / led.brightness settings)
#     steady red              = battery <=20% discharging
#     blinking red            = battery <=5% discharging (never blinks while charging)
#     brief pulses            = notifications (see FIFO below)
#
#   LOWER window (amber) - the MacBook-style charge story:
#     plug in   -> plug_in haptic + amber swells up, then BREATHES (~4s sine) while charging
#     full      -> settles to a calm steady glow ("topped off, resting")
#     unplug    -> plug_out haptic + quick graceful fade to dark (<400ms - still reads instant)
#
# Replaces ROCKNIX's battery_led_status quirk daemon (same low-battery semantics, absorbed
# here); glowd kills it on start and re-kills if ledcontrol respawns it after resume.
#
# Notification API - anything on the device can speak light:
#     echo "pulse green 2"  > /run/glowd.cmd     # double green wink (e.g. save-state landed)
#     echo "pulse red 1"    > /run/glowd.cmd     # single red blip (something was refused)
#     echo "pulse amber 2"  > /run/glowd.cmd     # lower-window wink
#     echo "demo"           > /run/glowd.cmd     # full plug-in choreography without a cable
# Pulses are brief, low-key, and never override the critical-battery blink.
#
# Suspend interplay: zz-goodnight owns the LEDs' final suspend state (upper off; amber left
# dimly glowing if plugged - charging-while-asleep, PWM holds through suspend). glowd is
# frozen with the rest of userspace and simply repaints correct state within a tick of thaw.

import math
import os
import select
import signal
import subprocess
import sys
import time

sys.path.insert(0, "/storage/lowerdeck")
try:
    from haptics import HapticMotor
except Exception:
    HapticMotor = None

LEDS = "/sys/class/leds"
GREEN, RED, AMBER = "green:power", "red:status", "amber:charging"
FIFO = "/run/glowd.cmd"
CFG = "/storage/.config/system/configs/system.cfg"
PSU = "/sys/class/power_supply"

TICK = 0.10            # 10 Hz: smooth breathing + <=100ms notification latency
BREATH_PERIOD = 4.2    # seconds per breath while charging
THRESHOLD_LOW = 20
THRESHOLD_CRITICAL = 5


def log(msg):
    print(f"glowd: {msg}", flush=True)


class Led:
    """One sysfs channel; skips redundant writes so steady states cost nothing.
    The cache is INVALIDATED every ~2s by the main loop: other writers exist
    (zz-goodnight during suspend, ROCKNIX ledcontrol on resume), and a stale
    cache once left amber dark while glowd believed it was glowing (2026-07-10)."""

    def __init__(self, name):
        self.path = f"{LEDS}/{name}/brightness"
        self.last = None

    def set(self, val):
        val = max(0, min(255, int(val)))
        if val == self.last:
            return
        try:
            with open(self.path, "w") as f:
                f.write(str(val))
            self.last = val
        except OSError:
            pass


def read_str(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


class Glowd:
    def __init__(self):
        self.green, self.red, self.amber = Led(GREEN), Led(RED), Led(AMBER)
        self.motor = None
        if HapticMotor:
            try:
                self.motor = HapticMotor()
            except Exception as e:
                log(f"no haptics: {e}")
        # settings (reread every 5s)
        self.bri = 255
        self.idle_color = "green"
        self._cfg_next = 0.0
        # battery (reread every 2s) / charger (every tick)
        self.cap = 100
        self.status = "Unknown"
        self._batt_next = 0.0
        self.plugged = read_str(f"{PSU}/charger/online") == "1"
        # amber engine: phase in {off, swell, breath, fullglow, fade}
        self.phase = "breath" if (self.plugged and self.status == "Charging") else \
                     ("fullglow" if self.plugged else "off")
        self.phase_t0 = time.monotonic()
        self.amber_from = 0.0
        # pulse overlay: list of (window, color, steps) - steps are (level_fn, duration)
        self.pulse = None          # dict(win, color, seq=[(lvl, until_rel)], t0)
        self._blink_on = False
        self._blink_next = 0.0
        self._guard_next = 0.0
        self._inval_next = 0.0
        self._lid_next = 0.0
        self.lid_closed = False
        self._fifo = self._open_fifo()
        self._buf = b""

    # ---------- inputs ----------
    def _open_fifo(self):
        try:
            if os.path.exists(FIFO):
                os.unlink(FIFO)
            os.mkfifo(FIFO)
            os.chmod(FIFO, 0o666)
            # O_RDWR keeps a phantom writer so reads never hit persistent EOF
            return os.open(FIFO, os.O_RDWR | os.O_NONBLOCK)
        except OSError as e:
            log(f"fifo unavailable: {e}")
            return None

    def _read_settings(self, now):
        if now < self._cfg_next:
            return
        self._cfg_next = now + 5.0
        bri, color = "max", "green"
        try:
            with open(CFG) as f:
                for line in f:
                    if line.startswith("led.brightness="):
                        bri = line.split("=", 1)[1].strip()
                    elif line.startswith("led.color="):
                        color = line.split("=", 1)[1].strip()
        except OSError:
            pass
        self.bri = {"mid": 63, "min": 15}.get(bri, 255)
        self.idle_color = color if color in ("green", "red") else "green"

    def _read_lid(self, now):
        if now < self._lid_next:
            return
        self._lid_next = now + 0.5
        self.lid_closed = read_str("/run/lid.state") == "closed"   # pwrkeyd publishes

    def _invalidate_caches(self, now):
        """Other writers exist (zz-goodnight, ROCKNIX ledcontrol on resume) - resync
        the skip-cache with reality every 2s so glowd always wins within a beat."""
        if now < self._inval_next:
            return
        self._inval_next = now + 2.0
        self.green.last = self.red.last = self.amber.last = None

    def _read_power(self, now):
        plugged = read_str(f"{PSU}/charger/online") == "1"
        if now >= self._batt_next:
            self._batt_next = now + 2.0
            try:
                self.cap = int(read_str(f"{PSU}/battery/capacity") or "100")
            except ValueError:
                pass
            self.status = read_str(f"{PSU}/battery/status", "Unknown")
        if plugged != self.plugged:
            self.plugged = plugged
            self._on_plug_change(now)

    def _on_plug_change(self, now):
        if self.plugged:
            log("plug IN")
            self._haptic("plug_in")
            self._set_phase("swell", now)
        else:
            log("plug OUT")
            self._haptic("plug_out")
            self._set_phase("fade", now)

    def _haptic(self, name):
        if self.motor:
            try:
                self.motor.play(name)
            except OSError:
                pass

    def _drain_fifo(self, now):
        if self._fifo is None:
            return
        try:
            while True:
                r, _, _ = select.select([self._fifo], [], [], 0)
                if not r:
                    break
                chunk = os.read(self._fifo, 512)
                if not chunk:
                    break
                self._buf += chunk
        except OSError:
            return
        while b"\n" in self._buf:
            line, self._buf = self._buf.split(b"\n", 1)
            self._command(line.decode(errors="replace").strip(), now)

    def _command(self, line, now):
        if not line:
            return
        parts = line.split()
        if parts[0] == "pulse" and len(parts) >= 2:
            color = parts[1]
            n = min(5, max(1, int(parts[2]) if len(parts) > 2 else 1))
            self._start_pulse(color, n, now)
            log(f"pulse {color} x{n}")
        elif parts[0] == "demo":
            log("demo plug choreography")
            self._haptic("plug_in")
            self._set_phase("swell", now)
            self._demo_until = now + 7.0   # _tick_amber fades back to truth after this

    def _start_pulse(self, color, n, now):
        """A pulse is a wink: dip dark, flash bright, dip, restore - repeated n times."""
        if color not in ("green", "red", "amber"):
            return
        seq = []
        t = 0.0
        for _ in range(n):
            seq.append((0.0, t + 0.06)); t += 0.06        # dip
            seq.append((1.0, t + 0.14)); t += 0.14        # flash
            seq.append((0.0, t + 0.08)); t += 0.08        # dip
        self.pulse = {"win": "lower" if color == "amber" else "upper",
                      "color": color, "seq": seq, "t0": now}

    # ---------- amber engine ----------
    def _set_phase(self, phase, now):
        self.amber_from = (self.amber.last or 0) / 255.0
        self.phase = phase
        self.phase_t0 = now

    def _amber_level(self, now):
        """0.0-1.0 target for the lower window, from phase + elapsed."""
        t = now - self.phase_t0
        breath_hi, breath_lo, rest = 0.65, 0.12, 0.45
        if self.phase == "off":
            return 0.0
        if self.phase == "swell":                       # 0 -> bright over 600ms, then hand off
            if t >= 0.6:
                self._set_phase("breath" if self.status == "Charging" else "fullglow", now)
                return breath_hi
            return self.amber_from + (breath_hi - self.amber_from) * (t / 0.6)
        if self.phase == "breath":                      # sine breathing while charging
            if not self.plugged and not self._demo_active(now):
                self._set_phase("fade", now)
                return self.amber_from
            if self.status != "Charging" and self.plugged:
                self._set_phase("fullglow", now)        # topped off mid-breath
                return self.amber_from
            mid = (breath_hi + breath_lo) / 2.0
            amp = (breath_hi - breath_lo) / 2.0
            return mid + amp * math.sin(2 * math.pi * t / BREATH_PERIOD - math.pi / 2)
        if self.phase == "fullglow":                    # ease to the calm resting glow
            if not self.plugged and not self._demo_active(now):
                self._set_phase("fade", now)
                return self.amber_from
            if self.status == "Charging":
                self._set_phase("breath", now)
                return self.amber_from
            if t >= 0.4:
                return rest
            return self.amber_from + (rest - self.amber_from) * (t / 0.4)
        if self.phase == "fade":                        # graceful 350ms out
            if t >= 0.35:
                self._set_phase("off", now)
                return 0.0
            return self.amber_from * (1.0 - t / 0.35)
        return 0.0

    _demo_until = 0.0

    def _demo_active(self, now):
        if now < self._demo_until:
            return True
        if self._demo_until and now >= self._demo_until:
            self._demo_until = 0.0
            if not self.plugged:
                self._set_phase("fade", now)
            return False
        return False

    # ---------- upper window ----------
    def _paint_upper(self, now):
        # pulse overlay borrows the window (but never over a critical blink)
        critical = self.cap <= THRESHOLD_CRITICAL and self.status == "Discharging"
        if self.pulse and self.pulse["win"] == "upper" and not critical:
            lvl = self._pulse_level(now)
            if lvl is None:
                self.pulse = None
            else:
                c = self.pulse["color"]
                self.green.set(int(lvl * self.bri) if c == "green" else 0)
                self.red.set(int(lvl * self.bri) if c == "red" else 0)
                return
        if critical:
            if now >= self._blink_next:
                self._blink_on = not self._blink_on
                self._blink_next = now + 0.5
            self.green.set(0)
            self.red.set(self.bri if self._blink_on else 0)
            return
        if self.lid_closed:
            # hinge shut = the upper window goes silent. Pulses (handled above) and the
            # critical blink still speak - brief messages through a closed shell are the
            # point - but no steady "I'm awake" green while the device presents as asleep
            # (charger plug/unplug wakes it invisibly for a few seconds at a time).
            self.green.set(0)
            self.red.set(0)
            return
        if self.cap <= THRESHOLD_LOW and self.status == "Discharging":
            self.green.set(0)
            self.red.set(self.bri)
            return
        if self.idle_color == "red":
            self.green.set(0), self.red.set(self.bri)
        else:
            self.red.set(0), self.green.set(self.bri)

    def _pulse_level(self, now):
        t = now - self.pulse["t0"]
        for lvl, until in self.pulse["seq"]:
            if t < until:
                return lvl
        return None

    def _paint_lower(self, now):
        if self.pulse and self.pulse["win"] == "lower":
            lvl = self._pulse_level(now)
            if lvl is None:
                self.pulse = None
            else:
                self.amber.set(int(lvl * self.bri))
                return
        self.amber.set(int(self._amber_level(now) * self.bri))

    # ---------- suspend hold ----------
    _SLEEP_FLAG = "/run/glowd.sleep"   # raised first thing in the sleep hook pre, cleared in post
    _EMBER_RAW = 70                    # matches zz-goodnight's parked ember (visible through shell)
    _sleep_next = 0.0
    _sleeping = False

    def _ember_now(self):
        """Goodnight amber: ember only while ACTIVELY charging -- a full pack (or no
        charger) sleeps dark. The recharge-blip RTC re-runs the park every ~15min of
        suspended charging, so 'charged -> light off' happens within one blip."""
        return self._EMBER_RAW if (self.plugged and self.status == "Charging") else 0

    def _sleep_held(self, now):
        """True while the device PRESENTS AS ASLEEP (2026-07-12). Raised first thing in
        the sleep hook's pre; persists across resume until pwrkeyd sees a real human
        input (_present_awake) -- so unattended wakes (recharge-blip RTC, charger events)
        stay visually dark. Also fixes the ember race: glowd stays ALIVE for a beat after
        the sleep hooks finish (kernel freezer is the LAST step), so without this hold
        the 10Hz breath repaint overwrote zz-goodnight's parked ember and the freeze
        landed at a random breath phase (trough = 'charging but dark', caught live)."""
        if now < self._sleep_next:
            return self._sleeping
        self._sleep_next = now + 0.2
        held = os.path.exists(self._SLEEP_FLAG)
        if held and not self._sleeping:
            self.green.set(0)
            self.red.set(0)
            self.amber.set(self._ember_now())
            log(f"sleep hold: parked (plugged={self.plugged}, status={self.status})")
        elif not held and self._sleeping:
            self.green.last = self.red.last = self.amber.last = None   # hooks wrote behind us
            log("sleep hold: released")
        self._sleeping = held
        return held

    def _paint_sleep(self, now):
        """Hands-off painting during the hold: pulse overlays (save-state wink, warnings)
        still speak through the shell; everything else stays parked at goodnight. Repaints
        the base each tick (cache-gated, so no PWM churn) -- during a recharge blip
        _read_power refreshes status, so Full flips the ember off right here."""
        if self.pulse:
            lvl = self._pulse_level(now)
            if lvl is None:
                self.pulse = None
            elif self.pulse["win"] == "upper":
                c = self.pulse["color"]
                self.green.set(int(lvl * self.bri) if c == "green" else 0)
                self.red.set(int(lvl * self.bri) if c == "red" else 0)
                return
            else:
                self.amber.set(int(lvl * self.bri))
                return
        self.green.set(0)
        self.red.set(0)
        self.amber.set(self._ember_now())

    # ---------- stock daemon guard ----------
    def _guard(self, now):
        if now < self._guard_next:
            return
        self._guard_next = now + 10.0
        try:
            out = subprocess.run(["pgrep", "-f", "battery_led_status"],
                                 capture_output=True, text=True).stdout.strip()
            if out:
                subprocess.run(["pkill", "-f", "battery_led_status"])
                log(f"re-killed stock battery_led_status ({out.split()})")
        except OSError:
            pass

    def run(self):
        signal.signal(signal.SIGTERM, self._bye)
        signal.signal(signal.SIGINT, self._bye)
        log(f"up (plugged={self.plugged})")
        while True:
            now = time.monotonic()
            self._read_settings(now)
            self._read_lid(now)
            self._invalidate_caches(now)
            self._read_power(now)
            self._drain_fifo(now)
            if self._sleep_held(now):
                self._paint_sleep(now)   # suspend pipeline running: park + pulses only
                time.sleep(TICK)
                continue
            self._guard(now)
            self._paint_upper(now)
            self._paint_lower(now)
            time.sleep(TICK)

    def _bye(self, *_):
        # leave a sane static state behind
        self.green.set(self.bri), self.red.set(0)
        self.amber.set(self.bri if (self.plugged and self.status == "Charging") else 0)
        log("bye")
        sys.exit(0)


if __name__ == "__main__":
    Glowd().run()
