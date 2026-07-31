# SPDX-License-Identifier: GPL-2.0-or-later
"""
devapply.py -- invoke ROCKNIX device helpers to apply DEVICE-class settings LIVE.

DEVICE settings (Display brightness/contrast/saturation/hue, Audio volume) apply
immediately, and each helper persists the value into system.cfg itself via the firmware's
own set_setting. So -- unlike EMU settings, which the UI writes to system.cfg for
setsettings.sh to apply at the NEXT game launch -- DEVICE settings are NOT written through
syscfg.py: the helper owns BOTH the live apply and the persist. This module is the thin,
device-truth-faithful wrapper; settings_model binds a row's apply to one of these.

Verified on-device (RG DS, ROCKNIX 7.0.2 aarch64, 2026-06-13):
  brightness set all <pct>   -> /sys/class/backlight/*/brightness + set_setting
                                display.brightness[/2]; min clamp 5; screen 1=top, 2=bottom.
  paneladj <prop> <1..100>   -> drm_tool set /dev/dri/card0 <connector> <prop> <val> +
                                set_setting display.<prop>; prop = contrast|saturation|hue.
  volume <0..100>            -> pactl set-sink-volume @DEFAULT_SINK@ <pct>% + set_setting
                                audio.volume; needs XDG_RUNTIME_DIR (catalog runs as root
                                with it; we also set it on the child env defensively).

SDL-free. All process spawning funnels through _run(), which tests monkeypatch to a recorder
so the model's DEVICE branch is exercised off-device.

Timing/threading: _run() is SYNCHRONOUS -- the catalog calls it inside the touch handler and
blocks until the helper exits. Each helper does its live apply AND its set_setting persist
before returning (verified on-device: a tap round-trips and reads back the persisted value
with no stale read), so the view can reload immediately and show the truth. TIMEOUT_S caps a
hung helper (e.g. a stalled pactl/DRM ioctl) at a worst-case UI freeze; a timeout surfaces as
ApplyError, not a crash. Do NOT lower TIMEOUT_S blindly -- pactl cold-start can be slow. A
non-blocking apply (background thread + in-flight guard) is a v2 nicety; for v1 the helpers
return in well under a second in normal operation.
"""

import os
import subprocess

BRIGHTNESS = "/usr/bin/brightness"
PANELADJ = "/usr/bin/paneladj"
VOLUME = "/usr/bin/volume"
SUSPENDMODE = "/usr/bin/suspendmode"
# ROCKNIX shell-function libraries (sourced; the governor appliers are functions, not binaries).
FUNCTIONS = "/etc/profile.d/001-functions"
FREQ_FUNCS = "/etc/profile.d/099-freqfunctions"

# The per-session sound server (used by the volume helper's pactl) lives under here.
XDG_RUNTIME_DIR = "/var/run/0-runtime-dir"

TIMEOUT_S = 5.0


class ApplyError(Exception):
    """A device helper failed (missing binary, non-zero exit, or timeout). The caller
    surfaces this as the 'error' haptic and leaves the on-screen value unchanged -- the
    helper persists nothing on failure, so a snapshot reload still shows the true value."""


def _env():
    """Child env = our env plus a guaranteed XDG_RUNTIME_DIR so the volume helper's pactl can
    reach the per-session sound server even if we were launched without it set."""
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", XDG_RUNTIME_DIR)
    return env


def _run(argv):
    """Run a device helper; raise ApplyError on any failure. Isolated so tests stub it.
    Output is discarded (helpers echo the applied value); we never log a value."""
    try:
        r = subprocess.run(argv, env=_env(), stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as e:
        raise ApplyError("%s failed: %s" % (argv[0], type(e).__name__))
    if r.returncode != 0:
        raise ApplyError("%s exited %d" % (argv[0], r.returncode))


def set_brightness(pct):
    """Backlight on BOTH screens (matches the device's own brightness buttons). 5..100."""
    _run([BRIGHTNESS, "set", "all", str(int(pct))])


def set_panel(prop, value):
    """A drm_tool colour property -- contrast / saturation / hue. 1..100."""
    _run([PANELADJ, str(prop), str(int(value))])


def set_volume(pct):
    """Default-sink output volume via the pactl-backed helper. 0..100."""
    _run([VOLUME, str(int(pct))])


def _run_func(func, arg):
    """Call a ROCKNIX shell FUNCTION (set_cpu_gov, gpu_performance_level) that lives in the
    sourced profile.d files, not a standalone binary. The VALUE is passed as a positional
    arg ("$1") and quoted in the script -- so it can NEVER be parsed as shell, structurally
    injection-proof regardless of the caller (defense in depth: today's callers pass only
    fixed model choice tokens). `func` is a hardcoded literal from THIS module, not input;
    only it is interpolated. Output is dropped at the subprocess level (see _run); a missing
    source file leaves the function undefined -> bash exits 127 -> ApplyError."""
    script = '. %s; . %s; %s "$1"' % (FUNCTIONS, FREQ_FUNCS, func)
    _run(["bash", "-lc", script, "ff-devapply", str(arg)])


def set_cpu_governor(gov):
    """Live CPU governor -- writes scaling_governor on every policy via ROCKNIX set_cpu_gov.
    Does NOT persist; the model persists system.cpugovernor itself (persist=True)."""
    _run_func("set_cpu_gov", gov)


def set_gpu_perf(level):
    """Live GPU devfreq governor via ROCKNIX gpu_performance_level. Does NOT persist."""
    _run_func("gpu_performance_level", level)


def set_suspend_mode(mode):
    """Sleep mode via the ROCKNIX `suspendmode` helper -- it rewrites sleep.conf, persists
    system.suspendmode, and restarts systemd-logind. Verified session-safe: ROCKNIX runs the
    graphical stack outside a logind session, so the restart tears nothing down. The atomicity
    of the (sleep.conf + set_setting) write is the helper's contract, not ours -- a mid-write
    crash there could diverge sleep.conf from system.cfg (a firmware bug we can't prevent)."""
    _run([SUSPENDMODE, str(mode)])


# ---------- power ACTIONS (Settings > Power) ----------
# systemctl is the device's own power path: logind has HandlePowerKey=suspend /
# HandleLidSwitch=suspend (verified on-device 2026-07-02), so `systemctl suspend` sleeps
# exactly like the power button, honoring system.suspendmode. reboot/poweroff are the
# standard systemd verbs. All three return promptly (the state change happens after).

# ---------- bottom panel power (Settings > Display "Bottom screen off") ----------
# backlight0 = the BOTTOM panel (DSI-1): /proc/device-tree dsi@fe060000/panel@0 carries
# backlight phandle 0x5d = /backlight0, and fe060000.dsi is the FIRST dsi bound by
# rockchip-drm -> connector DSI-1 (verified live 2026-07-05). bl_power, NOT brightness=0:
# the OSD's 3Hz brightness poll and the resume-path `brightness set` both write/read the
# brightness file, so an off state stored there would false-fire the pill and get clobbered.
BOTTOM_BL_POWER = "/sys/class/backlight/backlight0/bl_power"
TOP_BL_POWER = "/sys/class/backlight/backlight1/bl_power"


def set_bottom_screen_power(on):
    """Bottom panel backlight hard on/off (bl_power 4 = FB_BLANK_POWERDOWN, 0 = unblank).
    Touch keeps working while dark (the catalog reads raw evdev), so a tap can wake it."""
    try:
        with open(BOTTOM_BL_POWER, "w") as f:
            f.write("0\n" if on else "4\n")
    except OSError as e:
        raise ApplyError("bl_power write failed: %s" % type(e).__name__)


def set_top_screen_power(on):
    """Top (DSI-2) backlight hard on/off -- same bl_power semantics as the bottom node
    (0/4 round-trip verified live 2026-07-07). No touch up there: callers own the wake
    path (chip toggle in-game; any input for the menu idle saver)."""
    try:
        with open(TOP_BL_POWER, "w") as f:
            f.write("0\n" if on else "4\n")
    except OSError as e:
        raise ApplyError("top bl_power write failed: %s" % type(e).__name__)


def suspend_now():
    """Sleep immediately -- same path as a power-button press."""
    _run(["systemctl", "suspend"])


def reboot_device():
    """Full device restart."""
    _run(["systemctl", "reboot"])


def poweroff_device():
    """Full shutdown."""
    _run(["systemctl", "poweroff"])
