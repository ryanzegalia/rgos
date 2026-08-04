#!/usr/bin/env python3
# RGDS audio recovery (runs once at boot, after WirePlumber + the boot jingle).
#
# WHY: the boot jingle (rgds-bootanim.sh) plays via `aplay -D plughw:0,0` in a retry loop that
# overlaps WirePlumber's startup. WP can't acquire the rk817 card while aplay holds it, so it
# leaves the card with NO active profile -> no sink -> everything plays into a Dummy/null output
# (silent). ACP auto-profile is disabled on this build, so nothing re-asserts the profile.
# This script waits for WP + the jingle to finish, sets the card profile, makes the resulting
# sink the default, drives the level and holds it, and maxes the mic gain.
#
# 2026-07-11: profile switched Pro Audio -> HiFi + graph pinned to 44100 Hz.
# HiFi gives a real stereo Speaker sink (playback_FL/FR); Pro Audio exposed raw AUX
# channels, which WirePlumber auto-mapped DraStic onto -> crackle + wrong routing.
# 44100 matches DraStic's SDL stream rate; DraStic paces emulation off the audio
# clock, so a 48000 graph dragged games to ~92% speed. The jingle is unaffected
# (raw ALSA, finishes before this script acts). Pro Audio remains the fallback if
# a future build drops the HiFi profile.
import json, subprocess, time, os, sys

os.environ.setdefault("XDG_RUNTIME_DIR", "/var/run/0-runtime-dir")
DEVNAME = "alsa_card._sys_devices_platform_sound_sound_card0"
LEVEL = "0.70"             # linear sink volume (wpctl) for the HiFi Speaker sink -- matches the
                           # level verified live 2026-07-11 (game SFX + music clean, no clipping).
GRAPH_RATE = "44100"       # clock.force-rate; DraStic outputs 44100 and syncs speed to it.


def sh(*a):
    return subprocess.run(list(a), stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode


def dump():
    try:
        return json.loads(subprocess.check_output(["pw-dump"], text=True,
                                                   stderr=subprocess.DEVNULL))
    except Exception:
        return []


# 1) wait for WirePlumber to answer
for _ in range(60):
    if sh("wpctl", "status") == 0:
        break
    time.sleep(0.5)

# 2) wait for the boot jingle to release the card (aplay gone) so WP can open it
for _ in range(60):
    if subprocess.run(["pgrep", "-f", "aplay.*rgds-boot"],
                      stdout=subprocess.DEVNULL).returncode != 0:
        break
    time.sleep(0.5)

# 3) find the rk817 card device id + profile indexes (HiFi preferred, Pro Audio fallback)
dev_id = None
hifi_idx = None
pro_idx = None
for o in dump():
    props = (o.get("info") or {}).get("props") or {}
    if props.get("device.name") == DEVNAME:
        dev_id = o.get("id")
        for p in ((o["info"].get("params") or {}).get("EnumProfile") or []):
            nm = (p.get("name", "") + " " + p.get("description", "")).lower()
            if "hifi" in nm:
                hifi_idx = p.get("index")
            elif "pro" in nm:
                pro_idx = p.get("index")
        break

if dev_id is None:
    sys.exit(0)              # card not present yet - nothing to do (exit clean, never block boot)
profile_idx = hifi_idx if hifi_idx is not None else (pro_idx if pro_idx is not None else 1)

sh("wpctl", "set-profile", str(dev_id), str(profile_idx))
time.sleep(1.5)              # let WP build the sink node from the new profile

# 4) make the card's sink the default + drive the level to LEVEL and HOLD it.
def find_sink():
    best = None
    for o in dump():
        props = (o.get("info") or {}).get("props") or {}
        if props.get("media.class") != "Audio/Sink":
            continue
        name = props.get("node.name", "")
        if "sound_card0" not in name:
            continue
        if "Speaker" in name:         # HiFi Speaker sink -- the preferred target
            return o.get("id")
        if "pro-output" in name or "HiFi" in name:
            best = o.get("id")
    return best


# Set the default sink + drive the level to LEVEL and HOLD it. The conf default (0.5927 cubic =
# ~0.84 linear) means the sink ALREADY comes up audible, but the catalog connecting to the graph
# re-settles the sink once at startup. We re-assert LEVEL a handful of times over ~8s to ride
# through that settle window so it never lands silent. Volume-restore is disabled, so nothing
# fights this (the old 130s loop only lost because restore was still on).
sid = None
for _ in range(20):                      # wait up to ~20s for the sink to appear after the profile set
    sid = find_sink()
    if sid is not None:
        break
    time.sleep(1.0)
if sid is not None:
    sh("wpctl", "set-default", str(sid))
    sh("wpctl", "set-mute", str(sid), "0")
    for _ in range(6):
        sh("wpctl", "set-volume", str(sid), LEVEL)
        time.sleep(1.5)

# Pin the graph rate LATE in boot with read-back verify: an early write races
# pipewire's own settings registration and gets clobbered back to 0 (observed on
# the first reboot 2026-07-11: profile+volume held, rate read '0'). A manual set
# at steady state sticks, so retry-until-readback wins the race deterministically.
def rate_pinned():
    try:
        out = subprocess.check_output(["pw-metadata", "-n", "settings", "0", "clock.force-rate"],
                                      text=True, stderr=subprocess.DEVNULL)
        return "'" + GRAPH_RATE + "'" in out
    except Exception:
        return False

for _ in range(10):
    sh("pw-metadata", "-n", "settings", "0", "clock.force-rate", GRAPH_RATE)
    time.sleep(1.5)
    if rate_pinned():
        break

# Persist the mic capture gain at max (+27 dB). The profile re-assert leaves the rk817 analog
# capture PGA at 0 dB, so any recording comes back near-silent. (The on-device mic is too muffled
# for speech recognition regardless, but keep the gain maxed so capture is at least at level.)
sh("amixer", "-c", "0", "sset", "Mic Capture Gain", "15")

# 5) speaker-route self-heal (2026-07-11). Userspace jack logic (headphone_sense, JELOS-era)
# can persist audio.device=headphone + 'Internal Speakers Switch' off with NOTHING plugged
# (wrong quirk GPIO / inverted evtest polarity for this hardware) -- caught live 2026-07-10:
# active streams at 95% volume into a muted amp. The kernel jack control ('Headphones Jack',
# numid=1) is ground truth. If the jack is empty, force the speaker path on and correct the
# persisted setting so ROCKNIX scripts stop re-asserting the headphone route. The resume-side
# twin of this lives in zz-goodnight (post leg) -- boot and wake are both covered.
try:
    jack = subprocess.check_output(["amixer", "-c", "0", "cget", "numid=1"], text=True,
                                   stderr=subprocess.DEVNULL)
    if "values=off" in jack:
        sh("amixer", "-c", "0", "cset", "name=Internal Speakers Switch", "on")
        sh("bash", "-lc", ". /etc/profile >/dev/null 2>&1; set_setting audio.device speakers")
except Exception:
    pass

sys.exit(0)
