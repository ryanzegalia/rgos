#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
# pwrkeyd.py - the RG DS power button, reimagined (2026-07-10).
#
# logind's HandlePowerKey is set to ignore (autostart/059-power-magic.sh); this daemon
# owns the key. The lid STAYS with logind (HandleLidSwitch=suspend, HoldoffTimeoutSec=2s)
# as the belt-and-suspenders backup - we just front-run it for instant feel. Layers:
#
#   short press  -> ack tick at key-DOWN + screens dark at release + systemctl suspend
#                   (suspend-magic.service does save-state + goodnight thump en route)
#   hold >=700ms -> menu_open haptic + swaynag power menu (touch: Sleep/Restart/Off/Cancel)
#   lid close    -> screens dark + suspend immediately (no logind holdoff wait)
#   hold ~6-10s  -> PMIC hardware cut. Not ours, can't be disabled - the un-brickable
#                   escape hatch. Nothing below may ever matter to it.
#
# Wake-press swallow: the press that wakes the device arrives as a fresh KEY_POWER after
# resume and must not instantly re-suspend - any press within 2s of /run/last-resume
# (stamped by suspend_magic post) is swallowed. Same guard for lid-close chatter (500ms
# debounce; the hall sensor sits right at threshold when "barely open").
#
# Remote test hooks: SIGUSR1 = simulate short press, SIGUSR2 = simulate long press.
# If this daemon dies: Restart=always brings it back in 1s; meanwhile lid-suspend (logind)
# and the PMIC cut still work, and SSH is untouched. No brick path.

import fcntl, json, os, select, signal, socket, struct, subprocess, sys, time

EV_KEY, KEY_POWER = 0x01, 116
EV_SW, SW_LID = 0x05, 0
EVENT_FMT = "llHHi"                    # struct input_event on aarch64 (24 bytes)
EVENT_SZ = struct.calcsize(EVENT_FMT)

LONG_PRESS_S = 0.70
WAKE_SWALLOW_S = 2.0
LID_DEBOUNCE_S = 0.5
SUSPEND_REFIRE_GUARD_S = 3.0
MENU_TTL_S = 20.0
RESUME_STAMP = "/run/last-resume"
LID_STATE = "/run/lid.state"           # "open"/"closed" - read by glowd + suspend_magic + zz
EVIOCGSW = 0x8008451b                  # EVIOCGSW(8): current switch states, SW_LID = bit 0

SWAY_ENV = dict(os.environ,
                SWAYSOCK="/var/run/0-runtime-dir/sway-ipc.0.sock",
                XDG_RUNTIME_DIR="/var/run/0-runtime-dir",
                WAYLAND_DISPLAY="wayland-1")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def log(msg):
    print(f"pwrkeyd: {msg}", flush=True)


def find_input(name_wanted):
    for cap in os.listdir("/sys/class/input"):
        if not cap.startswith("event"):
            continue
        try:
            with open(f"/sys/class/input/{cap}/device/name") as f:
                if f.read().strip() == name_wanted:
                    return f"/dev/input/{cap}"
        except OSError:
            continue
    return None


class Pwrkeyd:
    def __init__(self):
        self.motor = None
        self._motor_open()
        pwr = find_input("rk805 pwrkey")
        lid = find_input("gpio-keys-hall")
        if not pwr:
            raise RuntimeError("rk805 pwrkey input device not found")
        self.fd_pwr = os.open(pwr, os.O_RDONLY | os.O_NONBLOCK)
        self.fd_lid = os.open(lid, os.O_RDONLY | os.O_NONBLOCK) if lid else None
        log(f"watching power={pwr} lid={lid}")
        # publish the CURRENT hinge position at startup (events only cover changes)
        closed = False
        if self.fd_lid is not None:
            try:
                buf = bytearray(8)
                fcntl.ioctl(self.fd_lid, EVIOCGSW, buf)
                closed = bool(buf[0] & 1)
            except OSError:
                pass
        self._write_lid_state(closed)
        self.down_ts = None
        self.menu_shown_for_press = False
        self.swallow_press = False
        self.last_lid_ts = 0.0
        self.last_suspend_ts = 0.0
        self.menu_proc = None
        self.menu_ts = 0.0
        self._deck_menu_req = 0.0   # wall-clock of the pending deck power-sheet request
        signal.signal(signal.SIGUSR1, lambda *_: self._short_press_action("SIGUSR1"))
        signal.signal(signal.SIGUSR2, lambda *_: self._open_menu("SIGUSR2"))

    # --- helpers -------------------------------------------------------------
    def _motor_open(self):
        try:
            from haptics import HapticMotor
            self.motor = HapticMotor()
        except Exception as e:
            self.motor = None
            log(f"no haptics: {e}")

    def haptic(self, name):
        for attempt in (1, 2):
            try:
                if self.motor:
                    self.motor.play(name)
                return
            except OSError:
                self._motor_open()   # joypad node can bounce; reopen once

    def screens_off(self):
        subprocess.Popen(["swaymsg", "output * power off"], env=SWAY_ENV,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def screens_on(self):
        subprocess.Popen(["swaymsg", "output * power on"], env=SWAY_ENV,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    @staticmethod
    def _write_lid_state(closed):
        try:
            with open(LID_STATE, "w") as f:
                f.write("closed" if closed else "open")
        except OSError:
            pass

    def just_resumed(self):
        try:
            return (time.time() - os.path.getmtime(RESUME_STAMP)) < WAKE_SWALLOW_S
        except OSError:
            return False

    def do_suspend(self, why):
        now = time.time()
        if now - self.last_suspend_ts < SUSPEND_REFIRE_GUARD_S:
            log(f"suspend ({why}) suppressed - refire guard")
            return
        self.last_suspend_ts = now
        log(f"suspend ({why})")
        self.screens_off()
        subprocess.Popen(["systemctl", "suspend"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # --- press actions -------------------------------------------------------
    def _short_press_action(self, why):
        self.haptic("sleep_ack")
        self.do_suspend(f"short press via {why}")

    def _open_menu(self, why):
        """Deck-native power sheet first: the catalog renders it themed (token-only, follows
        the active deck) with working touch via its own evdev reader, and acks by touching
        /run/power-menu.ack. No fresh ack within 450ms (deck dead, DS game owning both
        panels) -> swaynag fallback so there is ALWAYS some menu."""
        self._close_menu()
        log(f"power menu ({why})")
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.sendto(json.dumps({"cmd": "power-menu"}).encode(), ("127.0.0.1", 55357))
            s.close()
            self._deck_menu_req = time.time()
        except OSError:
            self._deck_menu_req = 0.0
            self._open_swaynag()

    def _open_swaynag(self):
        self.haptic("menu_open")
        log("power menu fallback (swaynag)")
        py = "/usr/bin/python3"
        sm = "/storage/lowerdeck/suspend_magic.py"
        # DSI-1 = lowerdeck-catalog = the bottom TOUCH deck (DSI-2 is the top screen,
        # despite the names). Without -y overlay the nag renders UNDERNEATH the deck UI
        # (verified 2026-07-10); later surfaces in the same layer stack on top.
        self.menu_proc = subprocess.Popen(
            ["swaynag", "-y", "overlay", "-o", "DSI-1", "-e", "bottom",
             "-t", "warning", "-m", "POWER", "--font", "Sans 16",
             "-Z", "Sleep", "systemctl suspend",
             "-Z", "Restart", f"{py} {sm} reboot",
             "-Z", "Power Off", f"{py} {sm} poweroff",
             "-s", "Cancel"],
            env=SWAY_ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.menu_ts = time.time()

    def _close_menu(self):
        if self.menu_proc and self.menu_proc.poll() is None:
            self.menu_proc.terminate()
            log("power menu closed")
        self.menu_proc = None

    def menu_open(self):
        return self.menu_proc is not None and self.menu_proc.poll() is None

    # --- event handling ------------------------------------------------------
    def on_power(self, value):
        now = time.time()
        if value == 1:                                     # down
            self.swallow_press = self.just_resumed()
            if self.swallow_press:
                log("wake press swallowed")
                self.haptic("wake")   # power-button wake gets the same instant heartbeat
                return
            self.down_ts = now
            self.menu_shown_for_press = False
            if self.menu_open():
                # a tap while the menu is up = Cancel
                self._close_menu()
                self.menu_shown_for_press = True           # eat the release too
                return
            self.haptic("sleep_ack")
        elif value == 0:                                   # up
            if self.swallow_press:
                self.swallow_press = False
                return
            if self.down_ts is None or self.menu_shown_for_press:
                self.down_ts = None
                return
            held = now - self.down_ts
            self.down_ts = None
            if held < LONG_PRESS_S:
                self.do_suspend("short press")

    def on_lid(self, value):
        now = time.time()
        if now - self.last_lid_ts < LID_DEBOUNCE_S:
            return
        self.last_lid_ts = now
        if value == 1:                                     # closed
            log("lid closed")
            self._write_lid_state(True)
            self._close_menu()
            self.haptic("sleep_ack")                       # instant "heard you", same as the button
            self.do_suspend("lid close")
        else:                                              # opened
            log("lid opened")
            self._write_lid_state(False)
            self.screens_on()
            # the wake heartbeat fires HERE, within ms of the hinge -- reassurance during
            # the black-screen gap, not a doorbell after the door is already open
            self.haptic("wake")

    def tick(self):
        now = time.time()
        # long-press fires WHILE held (no waiting for release)
        if (self.down_ts is not None and not self.menu_shown_for_press
                and now - self.down_ts >= LONG_PRESS_S):
            self.menu_shown_for_press = True
            self._open_menu("long press")
        if self.menu_proc and self.menu_proc.poll() is None and now - self.menu_ts > MENU_TTL_S:
            log("power menu TTL expired")
            self._close_menu()
        # deck power-sheet ack check: no fresh ack within the window -> swaynag fallback
        if self._deck_menu_req and time.time() - self._deck_menu_req > 0.45:
            req, self._deck_menu_req = self._deck_menu_req, 0.0
            try:
                ack = os.path.getmtime("/run/power-menu.ack")
            except OSError:
                ack = 0.0
            if ack < req:
                self._open_swaynag()

    def run(self):
        fds = [self.fd_pwr] + ([self.fd_lid] if self.fd_lid is not None else [])
        while True:
            try:
                ready, _, _ = select.select(fds, [], [], 0.1)
            except InterruptedError:
                continue
            for fd in ready:
                try:
                    buf = os.read(fd, EVENT_SZ * 16)
                except (BlockingIOError, InterruptedError):
                    continue
                for off in range(0, len(buf) - EVENT_SZ + 1, EVENT_SZ):
                    _, _, etype, code, value = struct.unpack_from(EVENT_FMT, buf, off)
                    if etype == EV_KEY and code == KEY_POWER:
                        self.on_power(value)
                    elif etype == EV_SW and code == SW_LID and fd == self.fd_lid:
                        self.on_lid(value)
            self.tick()


if __name__ == "__main__":
    Pwrkeyd().run()
