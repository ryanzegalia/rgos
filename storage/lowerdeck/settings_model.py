# SPDX-License-Identifier: GPL-2.0-or-later
"""
settings_model.py -- the pure, SDL-free logic behind the lowerdeck Settings view.

Owns the menu structure (CATEGORIES -> rows), how each row's value + scope resolve, what a
tap does (toggle / cycle / step / slide / pick), and how a chosen value is applied -- all
off-device testable. settings_view.py is a thin SDL shell that renders this model.

Two setting CLASSES:
  * EMU rows    -- write system.cfg via syscfg.py (global.<key> / <sys>.<key>); the firmware's
    setsettings.sh applies them at the NEXT game launch.
  * DEVICE rows -- their own top-level namespace key (display.* / audio.* / system.*), resolved
    via get_raw (no global. prefix). Each may carry an `apply(value)` helper (live apply) and/or
    `persist=True` (write system.cfg itself). Three real shapes:
      - helper self-persists  (brightness/volume/paneladj): apply set, persist=False.
      - apply doesn't persist  (cpu/gpu governor): apply set, persist=True -> model persists.
      - persist-only           (battery warning): apply=None, persist=True -> a reader honors it.

Five widget KINDS: TOGGLE / CHOICE / STEPPER / NSTEP (numeric slider), and PICKER -- a row whose
options are too many / too device-specific to hardcode (shaders, video filters). A PICKER row
doesn't cycle; tapping it opens a live file/list picker (choices.py enumerates the device) and
the chosen value writes global.<key> exactly like any EMU row.

Every row carries an honest `applies` string ("instantly" / "on the next sleep" / ...) that the
view shows as a toast, so a change always says WHEN it takes effect. v1 EMU scope is GLOBAL only
(per-system override is Step 8); DEVICE rows are device-global (one panel, one CPU).

Every EMU key is DEVICE-CONFIRMED honored by setsettings.sh (names can differ from ES: showFPS
not show_fps, etc.). Every DEVICE row is bound to an apply path verified on the RG DS -- see
devapply.py. Every PICKER's choice source + value format is verified against setsettings.sh --
see choices.py. A wrong key, apply, or value format is a silent no-op or a lie, so none ships
unverified.
"""

import collections

import syscfg
import choices
import devapply
import dlplayctl
import netops
import sysinfo
import theme_tokens
import drastic_cfg
import ppsspp_cfg
import azahar_cfg
import azahar_console
from devapply import ApplyError  # re-exported so the view can catch model.ApplyError

# widget kinds
TOGGLE = "toggle"     # 0/1, tap flips
CHOICE = "choice"     # cycle a fixed string list, wraps
STEPPER = "stepper"   # ordered string presets, +/- moves one step, CLAMPS at the ends
NSTEP = "nstep"       # numeric live stepper/slider (min/max/step), CLAMPS -- DEVICE rows
PICKER = "picker"     # tap opens a live file/list picker (choices.py); writes the picked value
ACTION = "action"     # tap RUNS something (sleep/reboot/rescan); confirm-armed when destructive
INFO = "info"         # read-only live fact (IP, battery, version); apply field is the getter
TEXT = "text"         # tap opens the on-screen keyboard (catalog on_text hook); writes the typed string

# setting classes
EMU = "emu"           # system.cfg write, applied by setsettings.sh at next game launch
DEVICE = "device"     # own-namespace key; live apply and/or self-persist (see module docstring)
DRASTIC = "drastic"   # DraStic's own drastic.cfg (store="cfg") or system.cfg nds.* (store="sys")
PPSSPP = "ppsspp"     # PPSSPP's sectioned ppsspp.ini -- store=section, key=ini key (ppsspp_cfg)
AZAHAR = "azahar"     # Azahar's qt-config.ini -- store=section, key=ini key (azahar_cfg, \default-aware)
CFGNAND = "cfgnand"   # Azahar's binary CFG config NAND savegame -- store=block-id hex (azahar_console)
THEME = "theme"       # deck theme -- themes/active via theme_tokens.set_deck (live, in-process)

Row = collections.namedtuple(
    "Row", "key label kind choices unit help cls apply nmin nmax nstep persist applies picker store labels confirm")
# picker (PICKER source) / store (DRASTIC routing "cfg"|"sys") / labels (CHOICE display map) /
# confirm (ACTION arms a tap-again-to-confirm) default
Row.__new__.__defaults__ = (None, None, (), False)
Category = collections.namedtuple("Category", "key label desc rows")


def _row(key, label, kind, choices, unit="", help="", labels=()):
    """An EMU row: writes global.<key> (or <sys>.<key>); applies at next game launch. `labels` is
    an optional CHOICE/STEPPER display map (stored numeric value -> shown word), like _grow's."""
    return Row(key, label, kind, tuple(choices), unit, help, EMU, None, 0, 0, 0,
               False, "next time you launch a game", None, None, tuple(labels))


def _prow(key, label, picker, help=""):
    """An EMU PICKER row. Tapping opens the live picker named `picker` (choices.py enumerates the
    device); the chosen value writes global.<key> and applies at the next game launch. No static
    choices -- the options are read from disk, so they always match what's actually installed."""
    return Row(key, label, PICKER, (), "", help, EMU, None, 0, 0, 0, False,
               "next time you launch a game", picker)


def _drow(key, label, kind, *, choices=(), apply=None, persist=False, applies="instantly",
          unit="", help="", nmin=0, nmax=0, nstep=0):
    """A DEVICE row. `key` is the FULL system.cfg key (own namespace). `apply(value)` runs the
    live helper (None = persist-only). `persist` writes system.cfg before/after the apply for
    helpers that don't self-persist. `applies` is the honest 'applies when' copy."""
    return Row(key, label, kind, tuple(choices), unit, help, DEVICE, apply, nmin, nmax, nstep,
               persist, applies)


def _grow(key, label, kind, choices=(), *, labels=(), unit="", help="", nmin=0, nmax=0, nstep=0,
          store="cfg"):
    """A DraStic row. store='cfg' writes DraStic's own drastic.cfg[key]; store='sys' writes
    system.cfg nds.<key> for a launcher-applied key (hires_3d / threaded_3d / follow_3d_renderer /
    microphone_sensitivity -- the launcher sed-syncs those into drastic.cfg each launch, so writing
    drastic.cfg directly would be clobbered). Both apply at the NEXT launch (DraStic reads
    drastic.cfg only at launch). `labels` is an optional display map parallel to `choices` (the cfg
    stores a number; we show a word)."""
    return Row(key, label, kind, tuple(choices), unit, help, DRASTIC, None, nmin, nmax, nstep,
               False, "next time you launch a game", None, store, tuple(labels))


def _ppsspp(section, key, label, kind, choices=(), *, labels=(), unit="", help=""):
    """A PPSSPP row: reads/writes ppsspp.ini [section] key (PPSSPP loads its ini at launch, so it
    applies next launch). The ini section rides in Row.store; `key` is the ini key. Booleans are
    True/False (display_value maps them to On/Off)."""
    return Row(key, label, kind, tuple(choices), unit, help, PPSSPP, None, 0, 0, 0,
               False, "next time you launch a game", None, section, tuple(labels))


def _azahar(section, key, label, kind, choices=(), *, labels=(), unit="", help=""):
    """An Azahar row: reads/writes qt-config.ini [section] key (Azahar loads its ini at launch, so
    it applies next launch). The ini section rides in Row.store; `key` is the ini key. Booleans are
    lowercase true/false (display_value maps them to On/Off); azahar_cfg sets the \\default
    companion on write."""
    return Row(key, label, kind, tuple(choices), unit, help, AZAHAR, None, 0, 0, 0,
               False, "next time you launch a game", None, section, tuple(labels))


def _console(store, key, label, kind, choices=(), *, labels=(), help=""):
    """A CFGNAND row: reads/writes ONE inline (<=4 byte) block in Azahar's binary CFG "config" NAND
    savegame -- the emulated 3DS's console identity (system language, sound-output mode). `store` is
    the block-id hex string; the value is the single stored byte. Applies at the NEXT launch (Azahar
    reads config at boot); azahar_console overwrites the byte in place -- no other block moves."""
    return Row(key, label, kind, tuple(choices), "", help, CFGNAND, None, 0, 0, 0,
               False, "next time you launch a game", None, store, tuple(labels))


def _console_text(store, key, label, help=""):
    """A CFGNAND TEXT row: tapping opens the on-screen keyboard; the typed string is written into a
    string block of the CFG NAND savegame (e.g. the 3DS username). `store` is the block-id hex."""
    return Row(key, label, TEXT, (), "", help, CFGNAND, None, 0, 0, 0,
               False, "next time you launch a game", None, store, ())


def _cat(key, label, desc, rows):
    return Category(key, label, desc, tuple(rows))


def _irow(key, label, getter, help=""):
    """A read-only INFO row (DEVICE class): `getter` is a no-arg callable returning the
    display string; it rides in the Row.apply slot. Getters are TTL-cached in their module
    (sysinfo/netops) because effective() runs on every draw of a visible row."""
    return Row(key, label, INFO, (), "", help, DEVICE, getter, 0, 0, 0, False, "", None, None, ())


def _arow(key, label, run, *, help="", confirm=False, toast="Done"):
    """An ACTION row (DEVICE class): tapping RUNS `run`. A callable runs directly (power
    ops); a STRING token routes through the view's on_action callback into the catalog
    (rescan_library / restart_ui -- actions that need catalog state). `confirm` arms a
    tap-again-to-confirm for destructive actions. `toast` (in Row.applies) is the success
    copy shown after the run -- a full sentence, not an 'Applies ...' fragment."""
    return Row(key, label, ACTION, (), "", help, DEVICE, run, 0, 0, 0, False, toast,
               None, None, (), confirm)


def _irange(lo, hi):
    """('lo'..'hi') inclusive, as the strings DraStic stores -- the choices tuple for a numeric
    STEPPER row. STEPPER clamps at the ends, so this range doubles as the min/max."""
    return tuple(str(n) for n in range(lo, hi + 1))


# DEVICE apply bindings -- each verified on-device (RG DS, ROCKNIX, 2026-06). Named functions
# (not lambdas) so they read devapply at call time -> tests that stub devapply._run exercise them.
def _apply_contrast(v):   devapply.set_panel("contrast", v)
def _apply_saturation(v): devapply.set_panel("saturation", v)
def _apply_hue(v):        devapply.set_panel("hue", v)


# RetroAchievements offline cache (ra_seed_sweep.py) -- the "achievement scraper":
# every ROM's RA data (hash->game, full set definitions) is fetched through the
# offline proxy and stored on the SD, so first boots earn achievements with NO
# internet. The sweeper runs by itself (daily timer + after dlplay uploads); the
# INFO row surfaces its status file, the ACTION row triggers a pass right now.
_RA_SWEEP_STATUS = "/storage/.config/raofflineproxy/seed_sweep_status.json"
_ra_sweep_cache = [0.0, ""]


def _ra_cache_status():
    import json
    import os
    import time
    now = time.monotonic()
    if now - _ra_sweep_cache[0] < 2.0:
        return _ra_sweep_cache[1]
    try:
        with open(_RA_SWEEP_STATUS) as f:
            s = json.load(f)
        if s.get("running"):
            txt = "Fetching now..."
        else:
            games = int(s.get("games") or 0)
            missing = int(s.get("missing") or 0)
            if missing > 0:
                txt = f"{games - missing:,} games ready -- {missing:,} to fetch"
                if "offline" in (s.get("note") or ""):
                    txt += " (needs internet)"
            else:
                txt = f"Complete -- {games:,} games offline-ready"
    except (OSError, ValueError):
        txt = "Runs automatically when online"
    _ra_sweep_cache[0], _ra_sweep_cache[1] = now, txt
    return txt


def _ra_cache_sweep():
    import subprocess
    subprocess.Popen(["systemctl", "start", "--no-block", "ra-seed-sweep"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# RetroAchievements LOGIN (ra_login.py) -- the one online step auth needs. The
# username/password TEXT rows write global.retroachievements.username/password
# (where RetroArch + ra_proxy read); "Log in" verifies via login2 and caches it
# for offline; the status INFO row shows the verified state with a check mark.
_RA_LOGIN_STATUS = "/storage/lowerdeck/ra_login_status.json"
_ra_login_cache = [0.0, ""]


def _ra_login_status():
    import json
    import time
    now = time.monotonic()
    if now - _ra_login_cache[0] < 1.0:
        return _ra_login_cache[1]
    try:
        with open(_RA_LOGIN_STATUS) as f:
            s = json.load(f)
        st = s.get("status")
        user = s.get("user") or ""
        if st == "ok":
            txt = f"✓ Logged in as {user}"          # green check (view colors 'ok' state)
        elif st == "checking":
            txt = "Verifying..."
        elif st == "failed":
            txt = "Login failed -- check username/password"
        elif st == "offline":
            txt = "Can't verify -- no internet"
        else:
            txt = "Not logged in"
    except (OSError, ValueError):
        txt = "Not logged in"
    _ra_login_cache[0], _ra_login_cache[1] = now, txt
    return txt


def _ra_login_verify():
    import subprocess
    subprocess.Popen([__import__("sys").executable, "/storage/lowerdeck/ra_login.py"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


CATEGORIES = (
    _cat("emulation", "Emulation", "Video, input & latency (applies on launch)", (
        _row("ratio",        "Aspect ratio",    CHOICE,  ("core", "4/3", "16/9", "3/2"),
             help="Screen shape the core renders at"),
        _row("smooth",       "Smoothing",       TOGGLE,  ("0", "1"),
             help="Blur pixels with a bilinear filter (off = crisp)"),
        _row("integerscale", "Integer scale",   TOGGLE,  ("0", "1"),
             help="Whole-number pixel scaling: sharp, may add black borders"),
        _row("integerscaleoverscale", "Integer overscale", TOGGLE, ("0", "1"),
             help="With integer scale on, crop slightly to fill (no black bars)"),
        _row("rotation",     "Rotation",        CHOICE,  ("0", "1", "2", "3"),
             labels=("Normal", "90", "180", "270"),
             help="Rotate the screen for vertical/TATE games -- scope to that system"),
        _arow("fx.browser",  "FX browser",      "open_fx",
              toast="Opening the FX browser",
              help="Curated shader + overlay chips -- credits, perf badges, plain English"),
        _prow("shaderset",   "Shader",          "shaders",
             help="GLSL screen shader -- the FULL preset tree, for deep cuts"),
        _prow("videofilter", "Video filter",    "videofilter",
             help="CPU image filter -- NTSC, dot-matrix, smoothing scalers"),
        _row("audiolatency", "Audio latency",   STEPPER, ("16", "32", "64", "96"), "ms",
             help="Audio buffer; lower = less lag, more crackle risk"),
        _row("showFPS",      "Show FPS",        TOGGLE,  ("0", "1"),
             help="Overlay the frame-rate counter in-game"),
        _row("rewind",       "Rewind",          TOGGLE,  ("0", "1"),
             help="Enable the rewind feature (uses more CPU/RAM)"),
        _row("runahead",     "Run-ahead",       STEPPER, ("0", "1", "2", "3"),
             labels=("Off", "1", "2", "3"),
             help="Hide input latency by N frames (heavier; some systems skip it)"),
        _row("analogue",     "Analog as D-pad", TOGGLE,  ("0", "1"),
             help="Left stick acts as the D-pad (ignored where unsupported)"),
    )),
    _cat("saves", "Saves", "Battery saves & savestates", (
        _row("autosave",              "Autosave",        TOGGLE, ("0", "1"),
             help="Auto-save the in-game battery save on exit"),
        _row("incrementalsavestates", "Auto savestates", TOGGLE, ("0", "1"),
             help="Auto-create a savestate when you quit a game"),
    )),
    _cat("achievements", "Achievements", "RetroAchievements options", (
        _irow("ra.login.status", "Account", _ra_login_status,
              help="Your RetroAchievements sign-in. Log in once online; then every game earns achievements offline"),
        _row("retroachievements.username",            "Username",          TEXT, (),
             help="Your RetroAchievements username (tap to type)"),
        _row("retroachievements.password",            "Password",          TEXT, (),
             help="Your RetroAchievements password (tap to type)"),
        _arow("ra.login.verify", "Log in", _ra_login_verify,
              toast="Verifying with RetroAchievements...",
              help="Verify your username + password and sign in (needs internet this once)"),
        _row("retroachievements",                     "RetroAchievements", TOGGLE, ("0", "1"),
             help="Master switch for achievements"),
        _row("retroachievements.hardcore",            "Hardcore mode",     TOGGLE, ("0", "1"),
             help="Direct online connection: no savestate shelf, no offline unlocks. DS is always softcore"),
        _row("retroachievements.leaderboards",        "Leaderboards",      TOGGLE, ("0", "1"),
             help="Compete on online leaderboards"),
        _row("retroachievements.richpresence",        "Rich presence",     TOGGLE, ("0", "1"),
             help="Report detailed status to the RA site"),
        _row("retroachievements.sound",               "Unlock sound",      TOGGLE, ("0", "1"),
             help="Play a sound when an achievement unlocks"),
        _row("retroachievements.badges",              "Badges",            TOGGLE, ("0", "1"),
             help="Download achievement badge art"),
        _row("retroachievements.challengeindicators", "Challenge cues",    TOGGLE, ("0", "1"),
             help="On-screen indicator while a challenge is active"),
        _row("retroachievements.screenshot",          "Auto screenshot",   TOGGLE, ("0", "1"),
             help="Capture a screenshot on each unlock"),
        _irow("ra.cache.status", "Offline cache", _ra_cache_status,
              help="Achievement data stored on the SD card -- games earn achievements with no internet"),
        _arow("ra.cache.sweep",  "Fetch game data now", _ra_cache_sweep,
              toast="Fetching achievement data in the background",
              help="Grab achievement data for newly added games (also runs by itself daily and after uploads)"),
    )),
    _cat("appearance", "Appearance", "Deck theme for both screens", (
        Row("ui.theme", "Theme", PICKER, (), "",
            "Recolor the whole interface -- menus, lanes & the top screen",
            THEME, None, 0, 0, 0, False, "instantly", "decktheme"),
    )),
    _cat("display", "Display", "Brightness & color -- applies instantly", (
        _drow("display.brightness", "Brightness", NSTEP, apply=devapply.set_brightness, unit="%",
              help="Backlight level on both screens", nmin=5, nmax=100, nstep=5),
        _drow("display.contrast",   "Contrast",   NSTEP, apply=_apply_contrast,
              help="Difference between light and dark", nmin=1, nmax=100, nstep=5),
        _drow("display.saturation", "Saturation", NSTEP, apply=_apply_saturation,
              help="Color intensity (low = washed out)", nmin=1, nmax=100, nstep=5),
        _drow("display.hue",        "Hue",        NSTEP, apply=_apply_hue,
              help="Shifts the color wheel; 50 = neutral (no tint)", nmin=1, nmax=100, nstep=5),
        _arow("display.bottomoff", "Bottom screen off", "bottom_screen_off",
              toast="Bottom screen off - touch it to wake",
              help="Turn the bottom screen's light off to save battery; touch it to wake"),
    )),
    _cat("audio", "Audio", "Volume -- applies instantly", (
        _drow("audio.volume", "Volume", NSTEP, apply=devapply.set_volume, unit="%",
              help="Master output volume", nmin=0, nmax=100, nstep=5),
    )),
    _cat("system", "System", "Performance & battery", (
        _drow("system.cpugovernor", "CPU mode", CHOICE,
              choices=("menu_eco", "ondemand", "schedutil", "performance"),
              persist=True, applies="on the next game quit / boot",
              help="Menu CPU profile (menu_eco = eco cap; per-system brackets set the rest)"),
        _drow("system.gpuperf", "GPU mode", CHOICE,
              choices=("auto", "performance", "powersave"),
              persist=True, applies="on the next game quit / boot",
              help="Menu GPU governor (auto = scale with load; games may pin, then restore)"),
        _drow("system.battery.warning", "Low-battery warning", TOGGLE, choices=("0", "1"),
              persist=True, applies="when the battery next drops",
              help="Warn you when the battery is getting low"),
        _drow("system.battery.warning_threshold", "Warn at", NSTEP, persist=True,
              applies="when the battery next drops", unit="%",
              help="Battery level that triggers the warning", nmin=5, nmax=50, nstep=5),
    )),
    _cat("network", "Network", "WiFi -- status, networks & radio", (
        _irow("net.ssid", "Connected to", netops.status_line,
              help="Active WiFi network and signal strength"),
        _irow("net.ip", "IP address", netops.ip_line,
              help="This device's address on your network"),
        Row("wifi.join", "Join a network", PICKER, (), "",
            "Pick a nearby network to connect (asks for the password if needed)",
            DEVICE, None, 0, 0, 0, False, "now", "wifinet"),
        _drow("wifi.enabled", "WiFi radio", TOGGLE, choices=("0", "1"),
              apply=netops.set_wifi_enabled,
              help="Turn WiFi off to save battery (also kills remote access)"),
    )),
    _cat("power", "Power", "Sleep timers, restart & shut down", (
        _arow("power.sleep", "Sleep now", devapply.suspend_now,
              toast="Going to sleep...",
              help="Screens off, instant wake -- same as the power button"),
        _arow("power.restart_ui", "Restart interface", "restart_ui", confirm=True,
              toast="Restarting the interface...",
              help="Reload this menu (a running game keeps running)"),
        _arow("power.reboot", "Restart device", devapply.reboot_device, confirm=True,
              toast="Restarting...",
              help="Full reboot -- takes about a minute"),
        _arow("power.off", "Shut down", devapply.poweroff_device, confirm=True,
              toast="Shutting down...",
              help="Power off completely"),
        # Idle ladders (catalog._tick_idle re-reads system.cfg every 5s -- persist-only
        # rows apply with no restart). BATTERY and PLUGGED are independent ladders,
        # picked live by the charger's online flag.
        _drow("system.idle.dim_min", "On battery: dim after", NSTEP, persist=True,
              applies="from the next idle stretch", unit="min",
              help="Inactivity before the screens dim on battery (0 = never)",
              nmin=0, nmax=30, nstep=1),
        _drow("system.idle.off_min", "On battery: screens off", NSTEP, persist=True,
              applies="from the next idle stretch", unit="min",
              help="Inactivity before both screens turn off on battery (0 = never)",
              nmin=0, nmax=60, nstep=1),
        _drow("system.idle.susp_min", "On battery: sleep after", NSTEP, persist=True,
              applies="from the next idle stretch", unit="min",
              help="Inactivity before the device goes to sleep on battery (0 = never)",
              nmin=0, nmax=120, nstep=1),
        _drow("system.idle.on_charge", "Save power while charging", TOGGLE, choices=("0", "1"),
              persist=True, applies="immediately",
              help="Dim, screen-off & sleep on the charger too (off = stay awake plugged in)"),
        _drow("system.idle.plug_dim_min", "Plugged in: dim after", NSTEP, persist=True,
              applies="from the next idle stretch", unit="min",
              help="Inactivity before the screens dim while plugged in (0 = never)",
              nmin=0, nmax=30, nstep=1),
        _drow("system.idle.plug_off_min", "Plugged in: screens off", NSTEP, persist=True,
              applies="from the next idle stretch", unit="min",
              help="Inactivity before both screens turn off while plugged in (0 = never)",
              nmin=0, nmax=60, nstep=1),
        _drow("system.idle.plug_susp_min", "Plugged in: sleep after", NSTEP, persist=True,
              applies="from the next idle stretch", unit="min",
              help="Inactivity before the device goes to sleep while plugged in (0 = never)",
              nmin=0, nmax=120, nstep=1),
        _drow("system.idle.game_susp", "Sleep while playing", TOGGLE, choices=("0", "1"),
              persist=True, applies="from the next idle stretch",
              help="Idle-sleep during a game on the timers above (a save state is captured first)"),
        _drow("system.idle.blip_min", "Charging light check-in", NSTEP, persist=True,
              applies="on the next sleep", unit="min",
              help="While asleep on the charger, silently update the amber light this often (0 = never)",
              nmin=0, nmax=60, nstep=5),
        _drow("system.idle.park_hr", "Power off after asleep", NSTEP, persist=True,
              applies="on the next sleep", unit="hr",
              help="Asleep on battery, untouched this long: save & shut down fully (0 = never)",
              nmin=0, nmax=72, nstep=12),
        _drow("system.suspendmode", "Sleep mode", CHOICE,
              choices=("mem", "standby", "freeze", "off"),
              apply=devapply.set_suspend_mode, applies="on the next sleep",
              help="How the device sleeps (mem = deep sleep, off = never)"),
    )),
    _cat("library", "Library", "Game list & storage", (
        _arow("lib.rescan", "Refresh game list", "rescan_library",
              toast="Game list refreshed",
              help="Re-read the game lists -- pick up newly added games"),
        _irow("lib.storage", "Storage", sysinfo.storage,
              help="Free space on the games partition"),
    )),
    _cat("share", "Download Play", "Add games from your phone or computer", (
        _arow("share.start", "Start sharing", dlplayctl.start,
              toast="Sharing is on -- the address is under Status",
              help="Host a page on your network for adding games, saves & BIOS files"),
        _arow("share.stop", "Stop sharing", dlplayctl.stop,
              toast="Sharing stopped",
              help="Turn the page off (it also turns itself off when idle)"),
        _irow("share.status", "Status", dlplayctl.status_line,
              help="Open this address in any browser on your network"),
    )),
    _cat("about", "About", "This device & its system", (
        _irow("about.device", "Device", sysinfo.device_model),
        _irow("about.os", "System", sysinfo.os_version),
        _irow("about.kernel", "Kernel", sysinfo.kernel),
        _irow("about.host", "Hostname", sysinfo.hostname),
        _irow("about.ip", "IP address", netops.ip_line),
        _irow("about.battery", "Battery", sysinfo.battery),
        _irow("about.uptime", "Awake for", sysinfo.uptime),
    )),
)

# Flat view of every row, for the data-layer helpers and tests (scope-agnostic).
ROWS = tuple(r for c in CATEGORIES for r in c.rows)

# DraStic-native settings (drastic.cfg, plus the launcher-applied nds.* keys). Shown only in the
# DraStic context (categories_for). Every key is a verified drastic.cfg line; the three store="sys"
# keys (hires_3d / threaded_3d / follow_3d_renderer) route through system.cfg nds.* because the
# launcher (start_drastic_patched.sh) sed-rewrites them into drastic.cfg every launch -- writing
# drastic.cfg directly would be clobbered. EXCLUDED on purpose: screen_orientation (the RG DS dual
# screen must stay horizontal). DEFERRED (range/enum unverified or needs a text widget):
# microphone_sensitivity, clock_speed, slot2_device_type, frame_interval, rtc_*, firmware.username.
DRASTIC_CATEGORIES = (
    _cat("drastic_video", "Video & 3D", "Frameskip, 3D rendering & on-screen extras", (
        _grow("frameskip_type", "Frameskip", CHOICE, ("0", "1", "2"),
              labels=("Disabled", "Manual", "Automatic"),
              help="How DraStic drops frames to hold speed"),
        _grow("frameskip_value", "Frameskip amount", STEPPER, _irange(0, 9),
              help="Frames skipped between drawn frames (Manual frameskip)"),
        _grow("safe_frameskip", "Safe frameskip", TOGGLE, ("0", "1"),
              help="Never skip a frame that would corrupt the picture"),
        _grow("hires_3d", "Hi-res 3D", TOGGLE, ("0", "1"), store="sys",
              help="Render 3D at higher internal resolution (heavier)"),
        _grow("threaded_3d", "Threaded 3D", TOGGLE, ("0", "1"), store="sys",
              help="Own core for 3D - tested OK here 2026-07-02 (touch + fps fine)"),
        _grow("follow_3d_renderer", "2D follows 3D", TOGGLE, ("0", "1"), store="sys",
              help="Keep the 2D screen on the 3D renderer (fixes some splits)"),
        _grow("disable_edge_marking", "No edge marking", TOGGLE, ("0", "1"),
              help="Turn off the 3D outline/edge effect"),
        _grow("interframe_blend", "Interframe blend", TOGGLE, ("0", "1"),
              help="Blend successive frames to smooth flicker effects"),
        _grow("show_frame_counter", "Show FPS", TOGGLE, ("0", "1"),
              help="Overlay DraStic's frame-rate counter"),
    )),
    _cat("drastic_sound", "Sound & Input", "Audio, touch, fast-forward & rumble", (
        _grow("enable_sound", "Sound", TOGGLE, ("0", "1"),
              help="Master audio on/off"),
        _grow("mirror_touch", "Mirror touch", TOGGLE, ("0", "1"),
              help="Show the touch cursor on the other screen too"),
        _grow("fast_forward", "Fast forward", TOGGLE, ("0", "1"),
              help="Start at unthrottled (turbo) speed"),
        _grow("rumble_frames", "Rumble length", STEPPER, _irange(0, 10),
              help="Frames the rumble pak buzzes per hit (0 = off)"),
        _grow("screen_swap", "Swap screens", TOGGLE, ("0", "1"),
              help="Put the top DS screen on the bottom panel"),
    )),
    _cat("drastic_saves", "Saves", "Savestates & battery backups", (
        _grow("savestate_number", "Savestate slot", STEPPER, _irange(0, 9),
              help="Which slot the save/load-state buttons use"),
        _grow("compress_savestates", "Compress savestates", TOGGLE, ("0", "1"),
              help="Zlib-compress savestate files (smaller, tiny CPU cost)"),
        _grow("savestate_snapshot", "Savestate thumbnails", TOGGLE, ("0", "1"),
              help="Store a screenshot inside each savestate"),
        _grow("backup_in_savestates", "Backup save in state", TOGGLE, ("0", "1"),
              help="Embed the battery save inside each savestate"),
    )),
    _cat("drastic_rom", "ROM & Cards", "How DraStic loads ROMs & cart features", (
        _grow("unzip_roms", "Unzip ROMs", TOGGLE, ("0", "1"),
              help="Extract zipped ROMs to disk before loading"),
        _grow("preload_roms", "Preload ROMs", TOGGLE, ("0", "1"),
              help="Load the whole ROM into RAM at launch"),
        _grow("trim_roms", "Trim ROMs", TOGGLE, ("0", "1"),
              help="Ignore trailing padding in trimmed ROM files"),
        _grow("ignore_gamecard_limit", "Ignore card limit", TOGGLE, ("0", "1"),
              help="Bypass the gamecard size check (some homebrew/hacks)"),
    )),
    _cat("drastic_firmware", "DS Firmware", "The emulated DS user profile", (
        _grow("firmware.language", "Language", CHOICE, ("0", "1", "2", "3", "4", "5"),
              labels=("Japanese", "English", "French", "German", "Italian", "Spanish"),
              help="System language the games see"),
        _grow("firmware.favorite_color", "Favorite color", STEPPER, _irange(0, 15),
              help="DS profile color (0-15)"),
        _grow("firmware.birthday_month", "Birthday month", STEPPER, _irange(1, 12),
              help="DS profile birth month (1-12)"),
        _grow("firmware.birthday_day", "Birthday day", STEPPER, _irange(1, 31),
              help="DS profile birth day (1-31)"),
    )),
    _cat("drastic_cheats", "Cheats", "Action Replay cheat support", (
        _grow("enable_cheats", "Enable cheats", TOGGLE, ("0", "1"),
              help="Apply cheats from the game's cheat database"),
    )),
)

# PPSSPP-native settings (ppsspp.ini). store = the ini section; values are the ini's own forms
# (ints, and True/False booleans). Shown only in the PPSSPP (psp) context via categories_for.
PPSSPP_CATEGORIES = (
    _cat("ppsspp_video", "Graphics & Speed", "Resolution, frameskip & rendering", (
        _ppsspp("Graphics", "InternalResolution", "Resolution", STEPPER, ("1", "2", "3"),
                labels=("1x (native)", "2x", "3x"),
                help="Internal render resolution -- sharper but heavier"),
        _ppsspp("Graphics", "FrameSkip", "Frameskip", STEPPER, ("0", "1", "2", "3", "4", "5"),
                help="Frames skipped to hold speed"),
        _ppsspp("Graphics", "AutoFrameSkip", "Auto frameskip", TOGGLE, ("False", "True"),
                help="Skip frames automatically when running slow"),
        _ppsspp("Graphics", "TextureFiltering", "Texture filter", CHOICE, ("1", "2", "3", "4"),
                labels=("Auto", "Nearest", "Linear", "Auto (max)"),
                help="How textures are smoothed"),
        _ppsspp("Graphics", "AnisotropyLevel", "Anisotropic", STEPPER, ("0", "1", "2", "3", "4"),
                labels=("Off", "2x", "4x", "8x", "16x"),
                help="Sharpen textures viewed at an angle"),
        _ppsspp("Graphics", "VSync", "VSync", TOGGLE, ("False", "True"),
                help="Sync to the display refresh (less tearing)"),
        _ppsspp("Graphics", "DisplayStretch", "Stretch to screen", TOGGLE, ("False", "True"),
                help="Fill the screen, ignoring the aspect ratio"),
        _ppsspp("Graphics", "DisplayIntegerScale", "Integer scale", TOGGLE, ("False", "True"),
                help="Whole-number scaling: sharp, may add borders"),
        _ppsspp("Graphics", "SkipBufferEffects", "Skip buffer effects", TOGGLE, ("False", "True"),
                help="Faster, but can break some visual effects"),
        _ppsspp("Graphics", "ShowFPSCounter", "FPS counter", CHOICE, ("0", "1", "2", "3"),
                labels=("Off", "Speed", "FPS", "Both"),
                help="On-screen speed / FPS display"),
    )),
    _cat("ppsspp_sound", "Sound", "Audio output", (
        _ppsspp("Sound", "Enable", "Sound", TOGGLE, ("False", "True"),
                help="Master audio on/off"),
        _ppsspp("Sound", "GlobalVolume", "Volume", STEPPER, _irange(0, 10),
                help="Master output volume (0-10)"),
        _ppsspp("Sound", "AudioLatency", "Audio latency", CHOICE, ("0", "1", "2"),
                labels=("Low", "Medium", "High"),
                help="Audio buffer; lower = less lag, more crackle risk"),
    )),
    _cat("ppsspp_system", "System", "PSP system options", (
        _ppsspp("SystemParam", "ButtonPreference", "Confirm button", CHOICE, ("0", "1"),
                labels=("Circle (JP)", "Cross (US)"),
                help="Which face button confirms in menus"),
        _ppsspp("General", "UIScaleFactor", "Menu size", STEPPER,
                ("-8", "-6", "-4", "-2", "0"),
                labels=("50% (fits this screen)", "59%", "71%", "84%", "100% (oversized)"),
                help="PPSSPP pause-menu/UI size -- DPI auto-scale blows it up on this panel"),
    )),
)

# Azahar-native settings (qt-config.ini). store = the ini SECTION (each verified against the live
# device ini 2026-07-09 so the header matches what THIS build emits); booleans are lowercase
# true/false and azahar_cfg sets each key's \default companion on write. This mirrors Azahar's own
# settings dialog, minus what doesn't apply here: raw custom-layout coords are EXCLUDED (a curated
# Screen Layout row writes the safe layout_option presets instead -- 4=Separate Windows keeps the
# RG DS dual-screen); stereoscopic-3D *output* modes are EXCLUDED (the panels aren't
# autostereoscopic) while disable_right_eye_render is kept as a pure performance lever; and
# console-identity fields (username, language, sound-mode, region flags) are CFG-NAND savegame data,
# NOT ini keys, so azahar_cfg physically cannot write them. Everything applies at the NEXT launch
# (Azahar rewrites the ini on exit, so we only write it while Azahar is closed). Azahar (3ds) context.
AZAHAR_CATEGORIES = (
    _cat("azahar_video", "Graphics", "Renderer & shaders", (
        _azahar("Renderer", "graphics_api", "Graphics API", CHOICE, ("0", "1", "2"),
                labels=("Software", "OpenGL", "Vulkan"),
                help="Rendering backend. Vulkan is the default; try OpenGL if a game won't boot or glitches"),
        _azahar("Renderer", "use_hw_shader", "Hardware shaders", TOGGLE, ("false", "true"),
                help="GPU-accelerate shader emulation (off is slower but more compatible)"),
        _azahar("Renderer", "shaders_accurate_mul", "Accurate multiplication", TOGGLE,
                ("false", "true"),
                help="Fixes shader glitches in some games at a speed cost (needs hardware shaders on)"),
        _azahar("Renderer", "async_shader_compilation", "Async shaders", TOGGLE, ("false", "true"),
                help="Compile shaders in the background -- less stutter, brief glitches"),
        _azahar("Renderer", "use_disk_shader_cache", "Disk shader cache", TOGGLE, ("false", "true"),
                help="Store compiled shaders on disk to cut stutter on replay"),
        _azahar("Renderer", "use_vsync", "VSync", TOGGLE, ("false", "true"),
                help="Sync to the display refresh to stop tearing"),
    )),
    _cat("azahar_enhance", "Enhancements", "Upscaling & textures", (
        _azahar("Renderer", "resolution_factor", "Resolution", STEPPER, ("1", "2", "3"),
                labels=("1x (native)", "2x", "3x"),
                help="Internal render resolution -- sharper but heavier"),
        _azahar("Renderer", "texture_filter", "Texture filter", CHOICE,
                ("0", "1", "2", "3", "4", "5"),
                labels=("None", "Anime4K", "Bicubic", "ScaleForce", "xBRZ", "MMPX"),
                help="Upscale / smooth textures (heavier)"),
        _azahar("Renderer", "texture_sampling", "Texture sampling", CHOICE, ("0", "1", "2"),
                labels=("Game default", "Nearest", "Linear"),
                help="Override texture filtering -- usually leave on Game default"),
        _azahar("Layout", "filter_mode", "Linear filtering", TOGGLE, ("false", "true"),
                help="Smooth the final image (off = sharp pixels)"),
        _azahar("Renderer", "use_integer_scaling", "Integer scale", TOGGLE, ("false", "true"),
                help="Whole-number scaling: sharp, may add borders"),
        _azahar("Utility", "custom_textures", "Custom textures", TOGGLE, ("false", "true"),
                help="Load texture packs from load/textures/[Title ID]/"),
        _azahar("Utility", "preload_textures", "Preload textures", TOGGLE, ("false", "true"),
                help="Load all custom textures at boot (needs Custom textures on)"),
    )),
    _cat("azahar_speed", "Speed", "Frame rate & CPU", (
        _azahar("Renderer", "frame_limit", "Emulation speed", CHOICE,
                ("50", "75", "100", "150", "200", "0"),
                labels=("50%", "75%", "100%", "150%", "200%", "Unlimited"),
                help="Cap emulation speed. 100% = a real 3DS; Unlimited removes the cap"),
        _azahar("Renderer", "turbo_limit", "Turbo speed", CHOICE,
                ("150", "200", "300", "500"),
                labels=("150%", "200%", "300%", "500%"),
                help="Fast-forward target speed while the turbo button is held"),
        _azahar("Core", "cpu_clock_percentage", "CPU clock", STEPPER,
                ("50", "75", "100", "150", "200"),
                labels=("50%", "75%", "100%", "150%", "200%"),
                help="Emulated CPU speed -- raise to fix slowdown; too high can freeze games"),
        _azahar("Renderer", "disable_right_eye_render", "Skip right-eye render", TOGGLE,
                ("false", "true"),
                help="Skip the 2nd 3D eye for a big speedup (may flicker in a few games)"),
    )),
    _cat("azahar_system", "System", "Console model & region", (
        _azahar("System", "is_new_3ds", "New 3DS mode", TOGGLE, ("false", "true"),
                help="Emulate a New 3DS (some games require it)"),
        _azahar("System", "region_value", "Region", CHOICE,
                ("-1", "0", "1", "2", "3", "4", "5", "6"),
                labels=("Auto", "Japan", "USA", "Europe", "Australia", "China", "Korea", "Taiwan"),
                help="Console region (Auto = match the game)"),
        _azahar("System", "apply_region_free_patch", "Region-free patch", TOGGLE, ("false", "true"),
                help="Let out-of-region games appear and boot"),
        _azahar("System", "lle_applets", "LLE applets", TOGGLE, ("false", "true"),
                help="Use real applet firmware if it's installed"),
        _azahar("System", "enable_required_online_lle_modules", "Online LLE modules", TOGGLE,
                ("false", "true"),
                help="Load firmware modules needed for online features"),
    )),
    _cat("azahar_sound", "Sound", "Audio output", (
        _azahar("Audio", "audio_emulation", "Audio mode", CHOICE, ("0", "1", "2"),
                labels=("HLE (fast)", "LLE", "LLE multicore"),
                help="HLE is fastest; LLE is more accurate but heavier"),
        _azahar("Audio", "volume", "Volume", STEPPER,
                ("0", "0.25", "0.5", "0.75", "1"),
                labels=("0%", "25%", "50%", "75%", "100%"),
                help="Azahar's internal output volume"),
        _azahar("Audio", "enable_audio_stretching", "Audio stretching", TOGGLE, ("false", "true"),
                help="Smooth audio when the emulator runs slow"),
        _azahar("Audio", "enable_realtime_audio", "Realtime audio", TOGGLE, ("false", "true"),
                help="Keep audio full-speed when the frame rate drops (may desync)"),
    )),
    _cat("azahar_layout", "Screen Layout", "How the two screens are placed", (
        _azahar("Layout", "layout_option", "Screen layout", CHOICE, ("4", "1", "2", "3"),
                labels=("Dual screen", "Single (one screen)", "Large + small", "Side by side"),
                help="Dual keeps the RG DS two-screen setup. Others put both 3DS screens on the top panel"),
        _azahar("Layout", "swap_screen", "Swap screens", TOGGLE, ("false", "true"),
                help="Swap which panel shows the top vs bottom 3DS screen"),
    )),
    _cat("azahar_console", "Console", "3DS system identity (applies next launch)", (
        _console_text("0x000A0000", "username", "Username",
                      help="The 3DS console nickname (up to 10 characters)"),
        _console("0x000A0002", "language", "System language", CHOICE,
                 ("0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "11"),
                 labels=("Japanese", "English", "French", "German", "Italian", "Spanish",
                         "Chinese", "Korean", "Dutch", "Portuguese", "Russian", "Chinese (Trad.)"),
                 help="The 3DS system language games read. Set Region off Auto for it to always stick"),
        _console("0x00070001", "sound_output", "Sound output", CHOICE, ("0", "1", "2"),
                 labels=("Mono", "Stereo", "Surround"),
                 help="Speaker output mode the 3DS reports to games"),
        _console("0x000A0001:0", "birth_month", "Birth month", CHOICE,
                 ("1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "11", "12"),
                 labels=("January", "February", "March", "April", "May", "June", "July",
                         "August", "September", "October", "November", "December"),
                 help="Console birthday month (some games greet you / drop birthday bonuses)"),
        _console("0x000A0001:1", "birth_day", "Birth day", STEPPER, _irange(1, 31),
                 help="Console birthday day of month"),
        _console("0x000B0000:3", "country", "Country", CHOICE,
                 ("49", "18", "36", "16", "110", "82", "77", "78", "105", "83", "94", "67",
                  "108", "66", "98", "107", "96", "74", "76", "97", "100", "65", "95", "1",
                  "136", "160", "144", "128", "104"),
                 labels=("United States", "Canada", "Mexico", "Brazil", "United Kingdom", "Ireland",
                         "France", "Germany", "Spain", "Italy", "Netherlands", "Belgium",
                         "Switzerland", "Austria", "Portugal", "Sweden", "Norway", "Denmark",
                         "Finland", "Poland", "Russia", "Australia", "New Zealand", "Japan",
                         "South Korea", "China", "Hong Kong", "Taiwan", "South Africa"),
                 help="Console country (affects region/online; common countries listed)"),
    )),
    _cat("azahar_advanced", "Advanced", "For tinkering -- safe defaults are above", (
        _azahar("Core", "use_cpu_jit", "CPU JIT", TOGGLE, ("false", "true"),
                help="JIT CPU emulation -- leave on unless debugging"),
        _azahar("Core", "delay_start_for_lle_modules", "Delay for LLE modules", TOGGLE,
                ("false", "true"),
                help="Delay the first launch so LLE modules can initialize"),
    )),
)

# Device categories (brightness / volume / power) are hardware, context-independent -> appended
# in every contextual view alongside the emulator-specific ones.
# EXPLICIT whitelist (ordering is the display order appended after the emu-specific cats).
# 2026-07-02 pm: Network/Power/Library/About were briefly menu-only (the in-game root grid was
# a fixed no-scroll layout); the grid scrolls now, so ALL device cats ride into every context.
_DEVICE_CAT_KEYS = ("appearance", "display", "audio", "system", "network", "power", "library",
                    "share", "about")
_DEVICE_CATEGORIES = tuple(c for c in CATEGORIES if c.key in _DEVICE_CAT_KEYS)


# Native-emulator settings sets, keyed by the catalog's emulator token (categories_for picks one).
# Each shows WITH the always-relevant DEVICE categories; an unknown emulator (or no context) falls
# back to the default EMU + DEVICE set (the RetroArch / global menu).
_EMU_CATEGORIES = {
    "drastic": DRASTIC_CATEGORIES,
    "ppsspp": PPSSPP_CATEGORIES,
    "azahar": AZAHAR_CATEGORIES,
}


def categories_for(context):
    """The category tuple to show for `context` ({"emulator": ..., "system": ...} or None). A known
    native emulator (DraStic / PPSSPP) -> its settings + the always-relevant DEVICE categories.
    Anything else (RetroArch / unknown / the systems grid) -> the default EMU + DEVICE set."""
    emu = (context or {}).get("emulator") if context else None
    cats = _EMU_CATEGORIES.get(emu)
    if cats:
        return cats + _DEVICE_CATEGORIES
    return CATEGORIES


def full_key(row, system=None):
    """The system.cfg key this row addresses. DEVICE keys are their own namespace (returned
    verbatim). EMU keys are scoped: falsy system => the global default, else <system>.<key>.
    Works for dotted EMU keys too (retroachievements.hardcore -> global.retroachievements.hardcore)."""
    if row.cls == DEVICE:
        return row.key
    return ("%s.%s" % (system, row.key)) if system else ("global.%s" % row.key)


def effective(cfg, row, system=None):
    """(value, scope) for this row from a syscfg.SystemCfg snapshot. DEVICE keys read raw
    (one namespace, no scope) -> INHERITED when set, UNSET when not. EMU keys resolve by
    precedence. value is None when unset; scope is syscfg.OVERRIDE / INHERITED / UNSET."""
    if row.kind == INFO:
        # live read-only fact; the getter never raises (module contract) but stay defensive
        try:
            v = row.apply() if callable(row.apply) else None
        except Exception:
            v = None
        return (v, syscfg.INHERITED)
    if row.kind == ACTION:
        return (None, syscfg.UNSET)      # actions have no value; the view draws them specially
    if row.cls == DEVICE:
        v = cfg.get_raw(row.key)
        return (v, syscfg.INHERITED if v is not None else syscfg.UNSET)
    if row.cls == DRASTIC:
        if row.store == "sys":
            return cfg.get_effective("nds", row.key)   # launcher-applied system.cfg nds.<key>
        v = drastic_cfg.get(row.key)                   # DraStic's own drastic.cfg
        return (v, syscfg.INHERITED if v is not None else syscfg.UNSET)
    if row.cls == PPSSPP:
        v = ppsspp_cfg.get(row.store, row.key)         # ppsspp.ini [section] key
        return (v, syscfg.INHERITED if v is not None else syscfg.UNSET)
    if row.cls == AZAHAR:
        v = azahar_cfg.get(row.store, row.key)         # qt-config.ini [section] key
        return (v, syscfg.INHERITED if v is not None else syscfg.UNSET)
    if row.cls == CFGNAND:
        v = azahar_console.get(row.store)              # CFG NAND config block (store = block-id hex)
        return (v, syscfg.INHERITED if v is not None else syscfg.UNSET)
    if row.cls == THEME:
        return (theme_tokens.ACTIVE_DECK, syscfg.INHERITED)   # live module state (same process)
    return cfg.get_effective(system, row.key)


def display_value(row, value):
    """Human label for the current value. None (unset) shows the firmware-default marker --
    we never invent the firmware's default, we just say it isn't explicitly set."""
    if row.kind == ACTION:
        return ""                        # actions carry no value; the view draws the affordance
    if row.kind == INFO:
        return value if value is not None else "-"
    if row.kind == TEXT:                  # typed values: mask passwords, never show "Default"
        if row.key.endswith(".password"):
            return "••••••" if value else "Not set"
        return value if value else "Not set"
    if value is None:
        return "Default"
    if row.cls == THEME:
        return theme_tokens.deck_label(value)     # 'gb-dot' -> 'GB Dot', stock -> 'Stock'
    if row.kind == PICKER:
        return choices.pretty_label(value)   # "none" -> "None"; a path/filename -> friendly name
    if row.kind == TOGGLE:
        low = value.strip().lower() if isinstance(value, str) else value
        if low in ("1", "true", "on", "yes"):     # 0/1 (EMU/device) or True/False (PPSSPP/Azahar)
            return "On"
        if low in ("0", "false", "off", "no"):
            return "Off"
        return value                       # out-of-range raw value, shown verbatim
    if row.labels and value in row.choices:
        return row.labels[row.choices.index(value)]   # numeric cfg value -> friendly word
    if row.unit:
        sep = "" if row.unit == "%" else " "  # "85%" but "32 ms"
        return value + sep + row.unit
    return value


def is_at_limit(row, value, direction=1):
    """For a stepper (STEPPER or NSTEP), True if a step in `direction` would not move (already
    at min/max). Lets the view fire the 'limit' wall haptic. False for toggle/choice (wrap)."""
    if row.kind not in (STEPPER, NSTEP):
        return False
    return next_value(row, value, direction) == value


def next_value(row, value, direction=1):
    """The value a tap/step selects. direction +1 forward, -1 back. (Not used for PICKER rows --
    those set an explicit picked value via apply_value, never a cycle.)

      * unset / non-numeric: the first interaction enters the range/list -- never auto-snaps
        without a deliberate tap.
      * TOGGLE/CHOICE wrap; STEPPER (presets) and NSTEP (numeric) clamp at the ends.
    """
    fwd = direction >= 0
    if row.kind == NSTEP:
        try:
            cur = int(value)
        except (TypeError, ValueError):
            return str(row.nmin if fwd else row.nmax)
        nxt = cur + (row.nstep if fwd else -row.nstep)
        return str(max(row.nmin, min(row.nmax, nxt)))
    choices = row.choices
    if value is None:
        return choices[0] if fwd else choices[-1]
    if value in choices:
        i = choices.index(value)
        if row.kind == STEPPER:
            j = i + (1 if fwd else -1)
            j = max(0, min(len(choices) - 1, j))    # clamp, no wrap
            return choices[j]
        j = (i + (1 if fwd else -1)) % len(choices)  # wrap
        return choices[j]
    return choices[0] if fwd else choices[-1]


def slider_value(row, frac):
    """Map a 0..1 track fraction to this NSTEP row's snapped, clamped value (as a string).
    Pure, so the swipe-slider math is unit-testable off-device. `frac` is the finger's position
    across the row's value track; the result snaps to `nstep` and clamps to [nmin, nmax]."""
    frac = max(0.0, min(1.0, frac))
    steps = (row.nmax - row.nmin) / row.nstep if row.nstep else 0
    val = row.nmin + round(frac * steps) * row.nstep
    return str(int(max(row.nmin, min(row.nmax, val))))


# Fired after a DEVICE row's live apply succeeds, as (key, value). The catalog hooks this
# to pop the same volume/brightness OSD pill the hardware keys get, so "change volume" gives
# ONE feedback regardless of which surface changed it (SETPILL-1). Module-level so every
# apply path (tap, slider, picker) funnels through without threading a handle everywhere.
on_device_applied = None


def apply_value(row, value, path=syscfg.SYSTEM_CFG, system=None):
    """Apply the chosen value.

      * EMU (incl. PICKER) -> syscfg.set_key(global.<key>) (setsettings applies at next launch).
      * DEVICE -> run the live `apply` helper (if any), THEN persist the raw key when `persist`
        is set. Apply-before-persist so an apply failure (ApplyError) leaves the stored value
        UNCHANGED -- never persist a value we couldn't actually apply.
    """
    if row.cls == DEVICE:
        if row.apply is not None:
            if not callable(row.apply):       # fail loud on a misconfigured DEVICE row
                raise ApplyError("row %s apply is not callable" % row.key)
            row.apply(value)
            cb = on_device_applied
            if cb is not None:
                try:
                    cb(row.key, value)
                except Exception:
                    pass                      # feedback must never break the apply itself
        if row.persist:
            syscfg.set_key(row.key, value, path=path)   # raw key -- own namespace, no global.
        return
    if row.cls == DRASTIC:
        if row.store == "sys":
            syscfg.set_key("nds.%s" % row.key, value, path=path)   # launcher-applied nds.<key>
        else:
            drastic_cfg.set_key(row.key, value)                    # DraStic's own drastic.cfg
        return
    if row.cls == PPSSPP:
        ppsspp_cfg.set_key(row.store, row.key, value)              # ppsspp.ini [section] key
        return
    if row.cls == AZAHAR:
        azahar_cfg.set_key(row.store, row.key, value)             # qt-config.ini [section] key (+\default)
        return
    if row.cls == CFGNAND:
        azahar_console.set_key(row.store, value)                  # CFG NAND config block (in-place byte)
        return
    if row.cls == THEME:
        theme_tokens.set_deck(value)         # retokens live + persists themes/active
        cb = on_device_applied               # catalog hook -> _retheme (repaint + splash nudge)
        if cb is not None:
            try:
                cb(row.key, value)
            except Exception:
                pass                         # feedback must never break the apply itself
        return
    syscfg.set_key(full_key(row, system), value, path=path)


def tap(cfg, row, path=syscfg.SYSTEM_CFG, system=None, direction=1):
    """Resolve current -> compute next -> apply -> return the new value. The view uses this
    for a single tap target; steppers pass direction for the -/+ zones. After a DEVICE tap
    the caller should reload the cfg snapshot to reflect the persisted (possibly clamped)
    value -- the returned value is what we asked for; the snapshot is the truth.

    PICKER rows are NOT tapped through here -- the view opens the picker and calls apply_value
    with the explicit picked value."""
    cur, _scope = effective(cfg, row, system)
    nxt = next_value(row, cur, direction)
    apply_value(row, nxt, path=path, system=system)
    return nxt


# --- per-system scope (Step 8): divergence-only writes + reset-to-global ---------------------
# The SELECT menu can be scoped to the system you opened it from (e.g. GBC). A scoped change writes
# <sys>.<key> ONLY when it diverges from the effective global default; if it equals global, the
# override is cleared so the system cleanly inherits global (and follows future global changes).
# That keeps system.cfg minimal and the row state honest: OVERRIDE = set-for-this-system,
# INHERITED = using-the-global-default. EMU rows only -- DEVICE keys are device-global (one panel,
# one CPU), so a scoped write on a DEVICE row falls back to the normal device apply.

def set_scoped(cfg, row, value, system, path=syscfg.SYSTEM_CFG):
    """Write `value` for `system` with DIVERGENCE-ONLY semantics. If it equals the effective
    global, clear any <sys>.<key> override (inherit global); else write the override. DEVICE rows
    have no per-system scope -> normal apply."""
    if row.cls == DEVICE:
        apply_value(row, value, path=path)
        return
    glob, _scope = cfg.get_effective(None, row.key)        # the global default (None if unset)
    sys_key = "%s.%s" % (system, row.key)
    if value == glob:
        syscfg.clear_key(sys_key, path=path)               # equals global -> drop the override
    else:
        syscfg.set_key(sys_key, value, path=path)


def reset_to_global(row, system, path=syscfg.SYSTEM_CFG):
    """Remove this system's override so it inherits the global default again (no-op for DEVICE)."""
    if row.cls != DEVICE:
        syscfg.clear_key("%s.%s" % (system, row.key), path=path)


def tap_scoped(cfg, row, system, path=syscfg.SYSTEM_CFG, direction=1):
    """Like tap(), but for a per-system scope: resolve this system's effective value
    (override > global), compute the next, and write it divergence-only. Returns the new value."""
    cur, _scope = effective(cfg, row, system)
    nxt = next_value(row, cur, direction)
    set_scoped(cfg, row, nxt, system, path=path)
    return nxt