#!/bin/bash
# Self-healing patch for ROCKNIX input_sense: adds FUNCTION+R3 (BTN_MODE+BTN_THUMBR)
# -> /storage/.config/screen-swap.sh.  Re-runs at every boot so it survives
# firmware updates that replace /usr/bin/input_sense.
SRC=/usr/bin/input_sense
DST=/storage/.config/input_sense.patched
SWAP=/storage/.config/screen-swap.sh

# Start from the CURRENT stock script every boot (self-heals against updates).
cp -f "$SRC" "$DST"

# 1) Add the R3 event pattern right after the BTN_TOUCH pattern def (idempotent).
if ! grep -q 'FUNCTION_HOTKEY_BTN_THUMBR_EVENT' "$DST"; then
  sed -i '/^FUNCTION_HOTKEY_TOUCH_EVENT=/a FUNCTION_HOTKEY_BTN_THUMBR_EVENT="*(BTN_THUMBR), value 1*"' "$DST"
fi

# 2) Add a dispatch branch. Insert just before the first 'esac' that closes the
#    hotkey case block -> we hook the FUNCTION_HOTKEY_A case area. Safer: append a
#    standalone matcher in the main read-loop by inserting before the LAST 'esac'
#    in the hotkey section. We target the line with FUNCTION_HOTKEY_BTN_SOUTH_EVENT
#    block and add our case right after the hotkey-C case for clarity.
if ! grep -q 'screen-swap.sh' "$DST"; then
  # Insert a new case branch right after the FUNCTION_HOTKEY_C_EVENT close.
  awk '
    BEGIN{done=0}
    {print}
    /\(\$\{FUNCTION_HOTKEY_C_EVENT\}\)/{inC=1}
    inC && /^      ;;/ && !done {
      print "      (${FUNCTION_HOTKEY_BTN_THUMBR_EVENT})"
      print "        if [ \"${FN_A_PRESSED}\" = true ]; then"
      print "          ${DEBUG} && log $0 \"FUNCTION+R3: screen swap\""
      print "          /storage/.config/screen-swap.sh \&"
      print "        fi"
      print "      ;;"
      done=1; inC=0
    }
  ' "$DST" > "$DST.tmp" && mv "$DST.tmp" "$DST"
fi

# 2.5) Route the Volume/Brightness OSD popups through osd-notify.sh so they REPLACE in place
#      (x-canonical-private-synchronous hint) instead of stacking down the screen. Idempotent:
#      once rewritten the mako-notify pattern no longer matches. The one-shot "Screenshot Saved"
#      notification is left on mako-notify (no stacking issue). Survives this self-heal regen.
sed -i 's#/usr/bin/mako-notify "Volume: ${CUR_VOLUME}%" -no-es#/storage/.config/osd-notify.sh "Volume: ${CUR_VOLUME}%" volume#g' "$DST"
sed -i 's#/usr/bin/mako-notify "Brightness: ${CUR_BRIGHTNESS}%" -no-es#/storage/.config/osd-notify.sh "Brightness: ${CUR_BRIGHTNESS}%" brightness#g' "$DST"

# 2.6) Instant OSD push (2026-07-11): inject wrapper functions that SHADOW the
#      /usr/bin/volume + /usr/bin/brightness binaries, so EVERY call site in the daemon
#      (repeat loop, FN combos, direct keys) applies then pushes the fresh value to the
#      catalog's UDP cmd port 55357 -- the lowerdeck pill pops the moment the key lands
#      instead of on the catalog's ~3Hz poll. Function text lives in osd-push.snippet.
if ! grep -q 'osd_udp_push' "$DST"; then
  sed -i '/^KEY_VOLUME_DOWN=/r /storage/.config/osd-push.snippet' "$DST"
fi

chmod +x "$DST" "$SWAP" 2>/dev/null

# 3) systemd override so input.service runs the patched copy.
mkdir -p /storage/.config/system.d
echo '--- patch applied. verifying injection ---'
grep -n 'FUNCTION_HOTKEY_BTN_THUMBR_EVENT\|screen-swap.sh\|osd_udp_push' "$DST"
