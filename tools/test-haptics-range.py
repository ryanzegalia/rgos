#!/usr/bin/env python3
# Map the real expressive range of the RG DS gpio-vibrator motor.
# Three blocks; each buzz announced with a ~1.2s gap so you can correlate by feel.
import sys, time
sys.path.insert(0, "/storage/lowerdeck-menu")
from haptics import HapticMotor

h = HapticMotor()

def play(label, dur, strong, weak, gap=1.3):
    print(f"  {label}", flush=True)
    h.tick(duration_ms=dur, strong=strong, weak=weak)
    time.sleep(dur / 1000.0 + gap)

print("BLOCK A - same 250ms duration, magnitude LOW -> MID -> MAX (does amplitude change feel?):", flush=True)
play("A1  magnitude 0x1800 (low)", 250, 0x1800, 0x1000)
play("A2  magnitude 0x8000 (mid)", 250, 0x8000, 0x6000)
play("A3  magnitude 0xFFFF (max)", 250, 0xFFFF, 0xFFFF)
time.sleep(1.0)

print("BLOCK B - same MAX magnitude, duration SHORT -> MED -> LONG (duration is our sure lever):", flush=True)
play("B1  40ms",  40,  0xFFFF, 0xFFFF)
play("B2  120ms", 120, 0xFFFF, 0xFFFF)
play("B3  300ms", 300, 0xFFFF, 0xFFFF)
time.sleep(1.0)

print("BLOCK C - PATTERNS (rhythm signatures): single vs double vs triple pulse:", flush=True)
print("  C1  single (200ms)", flush=True)
h.tick(200, 0xFFFF, 0xFFFF); time.sleep(1.6)
print("  C2  double tap", flush=True)
h.tick(50, 0xFFFF, 0xFFFF); time.sleep(0.12); h.tick(50, 0xFFFF, 0xFFFF); time.sleep(1.6)
print("  C3  triple tick", flush=True)
for _ in range(3):
    h.tick(35, 0xFFFF, 0xFFFF); time.sleep(0.10)
time.sleep(1.2)

h.close()
print("done", flush=True)
