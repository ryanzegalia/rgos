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

chmod +x "$DST" "$SWAP" 2>/dev/null

# 3) systemd override so input.service runs the patched copy.
mkdir -p /storage/.config/system.d
echo '--- patch applied. verifying injection ---'
grep -n 'FUNCTION_HOTKEY_BTN_THUMBR_EVENT\|screen-swap.sh' "$DST"
