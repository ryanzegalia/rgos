#!/usr/bin/env python3
# Longer, clearer intensity test: does the gpio-vibrator respond to magnitude and/or gain?
# 600ms buzzes, ~2.4s gaps so each is easy to judge in isolation.
import sys, time
sys.path.insert(0, "/storage/lowerdeck-menu")
from haptics import HapticMotor

h = HapticMotor()
D = 600

def buzz(label, strong, weak, gap=2.4):
    print(f"  >>> {label}", flush=True)
    h.tick(duration_ms=D, strong=strong, weak=weak)
    time.sleep(D / 1000.0 + gap)

print("BLOCK A - MAGNITUDE sweep, gain at 100%, each 600ms (do they get stronger?):", flush=True)
h.set_gain(1.0)
buzz("A1  magnitude ~10%  (0x1800)", 0x1800, 0x1000)
buzz("A2  magnitude ~50%  (0x8000)", 0x8000, 0x6000)
buzz("A3  magnitude 100%  (0xFFFF)", 0xFFFF, 0xFFFF)
time.sleep(1.2)

print("BLOCK G - GAIN sweep, magnitude pinned at MAX, each 600ms (does master gain change it?):", flush=True)
h.set_gain(0.20); buzz("G1  gain 20%  (max magnitude)", 0xFFFF, 0xFFFF)
h.set_gain(0.55); buzz("G2  gain 55%  (max magnitude)", 0xFFFF, 0xFFFF)
h.set_gain(1.00); buzz("G3  gain 100% (max magnitude)", 0xFFFF, 0xFFFF)

h.set_gain(1.0)
h.close()
print("done", flush=True)
