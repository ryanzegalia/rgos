#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
# suspend_magic.py - the RG DS "magic suspend" pipeline (2026-07-10).
#
# Real suspend already resumes a frozen game perfectly (RAM + emu-pause SIGSTOP); this adds
# the two missing layers: INSURANCE (a RetroArch save-state on the way down, so battery
# death / PMIC hard-cut can't eat a session) and FEEL (the haptic power journey + honest
# screens). LED truth is a sibling unit (suspend-led.service).
#
# Modes:
#   pre       ExecStart of suspend-magic.service (Before=sleep.target AND Before=
#             emu-pause-sleep.service, so the state saves BEFORE the emulator is SIGSTOPped):
#             screens dark -> save-state insurance -> goodnight thump -> stillness.
#   post      ExecStop on resume (emu-pause has already CONTed the emulators by stop order):
#             stamp /run/last-resume (pwrkeyd swallows the wake press against it) ->
#             screens on -> ascending wake double.
#   reboot|poweroff
#             Power-menu actions: save-state insurance -> descending powerdown triple ->
#             ES API restart/shutdown (saves ES metadata) with systemctl fallback.
#
# Save-state slot policy: RetroArch has LOAD_STATE_SLOT but no SAVE_STATE_SLOT, so the
# insurance save goes to slot CURRENT+1 (STATE_SLOT_PLUS -> SAVE_STATE -> verify file ->
# STATE_SLOT_MINUS). The user's active slot is never clobbered; "the slot above yours is
# the suspend slot." A SIGSTOPped core (deck pause, state T) can't service UDP - skipped,
# RAM carries it. Every step is best-effort: nothing here may ever BLOCK a suspend
# (SIGALRM hard cap + broad excepts, exit 0 always).

import os, signal, socket, subprocess, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

SWAY_ENV = dict(os.environ,
                SWAYSOCK="/var/run/0-runtime-dir/sway-ipc.0.sock",
                XDG_RUNTIME_DIR="/var/run/0-runtime-dir",
                WAYLAND_DISPLAY="wayland-1")
RA_ADDR = ("127.0.0.1", 55355)
RESUME_STAMP = "/run/last-resume"
ES_API = "http://localhost:1234"


def log(msg):
    print(f"suspend_magic: {msg}", flush=True)


def read_small(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def screens(state):  # "on" | "off"
    try:
        subprocess.run(["swaymsg", f"output * power {state}"], env=SWAY_ENV,
                       timeout=2, capture_output=True)
        log(f"screens {state}")
    except Exception as e:
        log(f"screens {state} failed: {e}")


def motor():
    try:
        from haptics import HapticMotor
        return HapticMotor()
    except Exception as e:
        log(f"no haptics: {e}")
        return None


def ra_pids_responsive():
    """RetroArch pids NOT in state T (a SIGSTOPped core can't service UDP commands)."""
    pids = []
    for name in ("retroarch", "retroarch32"):
        out = subprocess.run(["pidof", name], capture_output=True, text=True).stdout.split()
        pids += out
    live = []
    for pid in pids:
        try:
            with open(f"/proc/{pid}/status") as f:
                if not any(l.startswith("State:\tT") for l in f):
                    live.append(pid)
        except OSError:
            pass
    return live


class RaCmd:
    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.settimeout(0.35)

    def send(self, cmd):
        self.sock.sendto(cmd.encode(), RA_ADDR)

    def ask(self, cmd):
        self.send(cmd)
        try:
            return self.sock.recvfrom(4096)[0].decode(errors="replace").strip()
        except socket.timeout:
            return None


def save_state_insurance():
    """Slot-safe RA save-state. Returns True if a state file was verified on disk."""
    if not ra_pids_responsive():
        log("no responsive retroarch - skipping save-state (RAM carries it)")
        return False
    ra = RaCmd()
    status = ra.ask("GET_STATUS")
    if not status or "PLAYING" not in status:
        log(f"RA status not PLAYING ({status}) - skipping save-state")
        return False
    log(f"RA {status[:120]}")

    state_dir = None
    reply = ra.ask("GET_CONFIG_PARAM savestate_directory")
    if reply:
        val = reply.split(" ", 2)[-1].strip()
        if val and val not in ("default", "unsupported") and os.path.isdir(val):
            state_dir = val
    t0 = time.time()
    ra.send("STATE_SLOT_PLUS")
    time.sleep(0.06)
    ra.send("SAVE_STATE")
    # SAVE_STATE is async inside RA - the file appearing IS completion. Wait for it before
    # STATE_SLOT_MINUS so the save task can't land back on the user's slot.
    verified = False
    deadline = time.time() + 1.3
    while time.time() < deadline:
        if state_dir:
            try:
                if any(e.stat().st_mtime >= t0 for e in os.scandir(state_dir)
                       if ".state" in e.name):
                    verified = True
                    break
            except OSError:
                pass
            time.sleep(0.06)
        else:
            time.sleep(0.7)   # no dir to watch - fixed grace, then move on
            break
    ra.send("STATE_SLOT_MINUS")
    os.sync()
    log(f"save-state {'VERIFIED' if verified else 'fired (unverified)'} "
        f"dir={state_dir} in {time.time()-t0:.2f}s")
    if verified:
        glow("pulse green 2")   # visible wink: "your game is tucked in"
    return verified


def glow(cmd):
    """Best-effort line to the glowd notification FIFO (light language)."""
    try:
        fd = os.open("/run/glowd.cmd", os.O_WRONLY | os.O_NONBLOCK)
        os.write(fd, (cmd + "\n").encode())
        os.close(fd)
    except OSError:
        pass


def es_power(endpoint):
    try:
        import urllib.request
        urllib.request.urlopen(f"{ES_API}/{endpoint}", timeout=2)
        return True
    except Exception:
        return False


def mode_pre():
    # Never block a suspend: hard cap the whole pre phase.
    signal.signal(signal.SIGALRM, lambda *_: (log("pre hit 4s cap"), sys.exit(0)))
    signal.alarm(4)
    h = motor()
    screens("off")
    if h:
        h.play("sleep_work")         # soft hum while the game gets tucked in (async)
    save_state_insurance()
    if h:
        h.close()
    # NOTE: the goodnight thump does NOT live here -- this unit finishes ~5-6s before the
    # kernel actually sleeps (wifi teardown follows). The thump + LED-off are in the
    # zz-goodnight system-sleep hook, the literal last software act before suspend entry.
    log("pre done")


def mode_post():
    with open(RESUME_STAMP, "w") as f:
        f.write(str(time.time()))
    # Charger plug/unplug wakes the SoC even with the hinge shut (2s later logind re-sleeps
    # it). Don't light the panels inside a closed shell for that invisible detour.
    # PRESENTING-AS-ASLEEP (2026-07-12): /run/glowd.sleep now persists across resume until
    # a HUMAN input clears it (pwrkeyd._present_awake) -- so an unattended wake (the
    # recharge-blip RTC alarm, a charger event) keeps the panels dark too. pwrkeyd turns
    # them on the moment a real wake press / lid-open / touch lands.
    if read_small("/run/lid.state") == "closed":
        log("post: lid closed - leaving screens dark")
    elif os.path.exists("/run/glowd.sleep"):
        log("post: presenting as asleep - leaving screens dark")
    else:
        screens("on")
    # No haptic here -- the wake heartbeat fires from pwrkeyd the instant the lid opens /
    # the wake press lands, seconds before this unit gets to run.
    log("post done")


def mode_power(action):  # "reboot" | "poweroff" | "park"
    h = motor()
    save_state_insurance()
    if h:
        h.play_sync("powerdown")     # boot's mirror, fading out
        h.close()
    if action == "park":
        # deep-park quiet poweroff (2026-07-13): the device is PRESENTING AS ASLEEP
        # (unattended 24h shutdown) -- the ES shutdown route runs the human-facing
        # ceremony (splash + sound; it lit both screens mid-"sleep", lid open). Skip it.
        # Haptics above are allowed (etiquette permits LED + motor); screens and
        # speakers must stay dead. ES metadata save is not worth the show.
        log("park: quiet poweroff via systemctl (ES ceremony skipped)")
        subprocess.run(["systemctl", "poweroff"])
        return
    game_running = bool(ra_pids_responsive())
    # ES API saves metadata, but only works when no game runs (do_shutdown pattern)
    if not game_running and es_power("restart" if action == "reboot" else "shutdown"):
        log(f"{action} via ES API")
        return
    log(f"{action} via systemctl")
    subprocess.run(["systemctl", action])


if __name__ == "__main__":
    m = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        if m == "pre":
            mode_pre()
        elif m == "post":
            mode_post()
        elif m in ("reboot", "poweroff", "park"):
            mode_power(m)
        else:
            print("usage: suspend_magic.py pre|post|reboot|poweroff|park", file=sys.stderr)
            sys.exit(1)
    except SystemExit:
        raise
    except Exception as e:
        log(f"FAILED OPEN ({m}): {e}")
    sys.exit(0)
