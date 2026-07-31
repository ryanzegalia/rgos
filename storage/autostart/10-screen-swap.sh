#!/bin/bash
# Re-build the patched input_sense from the CURRENT stock script (self-heals
# across firmware updates), then ensure the override is in place. The systemd
# drop-in already points input.service at the patched copy.
/storage/.config/screen-swap-patch.sh >/dev/null 2>&1
