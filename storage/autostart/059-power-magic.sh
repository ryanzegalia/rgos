#!/bin/sh
# 059-power-magic.sh -- logind config for the power-magic stack (2026-07-10).
# pwrkeyd owns the power key; the lid stays with logind as the always-alive backup, with
# the laptop-grade 30s holdoff cut to 2s (it only needs to debounce the hall sensor now).
# /etc is RO squashfs on ROCKNIX, so the drop-in lives in /run (rewritten every boot here)
# and logind restarts once to read it. Boot-time restart is invisible on this device.
mkdir -p /run/systemd/logind.conf.d
cat > /run/systemd/logind.conf.d/50-power-magic.conf << 'EOF'
[Login]
HandlePowerKey=ignore
HandleLidSwitch=suspend
HoldoffTimeoutSec=2s
EOF
systemctl restart systemd-logind

# 1b) LED ownership: bind a no-op stub over /usr/bin/ledcontrol -- the single choke point
# every stock LED writer funnels through (powerstate's 2s 'discharging' tick at >97%
# battery ran led_off on all three channels, blinking glowd's amber glow off forever).
if [ -x /storage/lowerdeck/ledcontrol-stub ]; then
  mount | grep -q ' /usr/bin/ledcontrol ' || \
    mount --bind /storage/lowerdeck/ledcontrol-stub /usr/bin/ledcontrol
fi

# 2) goodnight hook: /usr/lib/systemd/system-sleep is RO squashfs, so shadow the whole dir
# with a copy that adds zz-goodnight (final thump + LED truth, sequenced AFTER the ROCKNIX
# 'sleep' hook). HASH GUARD like 057: only bind while the baked 'sleep' hook matches the
# sha recorded at install time -- a firmware update changing it means our shadow copy would
# silently revert upstream fixes, so on mismatch skip the bind and leave a breadcrumb.
SLEEPDIR=/usr/lib/systemd/system-sleep
SHADOW=/storage/lowerdeck/system-sleep.shadow
BASEHASH=/storage/lowerdeck/sleep-base.sha1
if [ -f "$BASEHASH" ] && [ -x /storage/lowerdeck/zz-goodnight ]; then
  CUR=$(sha1sum "$SLEEPDIR/sleep" | cut -d' ' -f1)
  if [ "$CUR" = "$(cat "$BASEHASH")" ]; then
    mkdir -p "$SHADOW"
    # CANONICAL SLEEP HOOK (2026-07-13): /storage/lowerdeck/sleep-hook is the source of
    # truth (mute etiquette + recharge blips + deep park live there), copied in each boot
    # exactly like zz-goodnight below. NEVER edit $SHADOW/sleep directly -- the pre-fix
    # `cp` from the baked squashfs hook stomped all custom sleep work on the first reboot
    # (2026-07-13, deep-park cold boot). Fallback to the baked hook keeps sleep functional
    # if the canonical file ever goes missing.
    if [ -x /storage/lowerdeck/sleep-hook ]; then
      cp -a /storage/lowerdeck/sleep-hook "$SHADOW/sleep"
    else
      cp -a "$SLEEPDIR/sleep" "$SHADOW/sleep"
    fi
    # neuter the post-resume `ledcontrol` call in the shadow copy: it blanks ALL THREE
    # LEDs then re-lights green on every wake (the resume green-flicker + amber wipe,
    # seen live 2026-07-10). glowd owns the LEDs now. Hash guard above keeps this sed
    # from ever running against an unknown upstream version of the hook. (No-op on the
    # canonical hook -- its ledcontrol line is already neutered.)
    sed -i 's|^    ledcontrol$|    : # ledcontrol neutered - glowd owns the LEDs (059-power-magic)|' "$SHADOW/sleep"
    cp -a /storage/lowerdeck/zz-goodnight "$SHADOW/zz-goodnight"
    chmod +x "$SHADOW"/*
    mount | grep -q " $SLEEPDIR " || mount --bind "$SHADOW" "$SLEEPDIR"
  else
    echo "system-sleep/sleep changed upstream (hash mismatch) - goodnight bind SKIPPED" \
      > /storage/lowerdeck/zz-goodnight.SKIPPED
  fi
fi
