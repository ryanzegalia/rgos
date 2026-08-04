#!/usr/bin/env python3
# Scale the RGDS boot jingle to ~15% amplitude. Self-contained (no ffmpeg/sox/audioop on device).
# Always scales FROM a preserved original backup, so re-running is idempotent / re-tunable.
import wave, array, os, shutil, sys

SRC = "/storage/bootanim/rgds-boot.wav"
BAK = "/storage/bootanim/rgds-boot.wav.orig"
GAIN = float(sys.argv[1]) if len(sys.argv) > 1 else 0.15

if not os.path.exists(BAK):
    shutil.copy2(SRC, BAK)

w = wave.open(BAK, "rb")
params = w.getparams()
frames = w.readframes(w.getnframes())
w.close()

samples = array.array("h")          # signed 16-bit (width=2 confirmed)
samples.frombytes(frames)
for i in range(len(samples)):
    v = int(samples[i] * GAIN)
    if v > 32767:
        v = 32767
    elif v < -32768:
        v = -32768
    samples[i] = v

out = wave.open(SRC, "wb")
out.setparams(params)
out.writeframes(samples.tobytes())
out.close()
print("scaled jingle to gain", GAIN, "(from", BAK + ")")
