#!/bin/bash
# 056-drastic-override: bind the patched start_drastic.sh over the RO squashfs one
# (adds SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS=1 so the lowerdeck DS overlay's INJECTED
# pad events reach DraStic while OUR surface holds focus - without it an unfocused SDL2
# app ignores all joystick input). Same pattern as the 050 ES dev-override bind.
if [ -f /storage/lowerdeck/start_drastic_patched.sh ]; then
  mount --bind /storage/lowerdeck/start_drastic_patched.sh /usr/bin/start_drastic.sh
fi
