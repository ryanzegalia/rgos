#!/bin/sh
# 045-audio-capture: unmute the codec's capture path at boot.
#
# The codec powers up with 'Master Capture Volume' at 0 (-95dB digital mute)
# and nothing else in the boot chain ever sets it -- so every PipeWire mic
# capture (voice search, anything reading the mic source) records bit-perfect
# silence. Found 2026-07-16 by the voice-search acoustic probe: 20 captures,
# RMS 0 / peak 0, while 'Mic Capture Gain' (the separate analog stage) sat at
# max. 255 = 0dB, i.e. no attenuation; gain staging stays in the analog knob.
amixer -c 0 cset name='Master Capture Volume' 255,255 >/dev/null 2>&1 || true
