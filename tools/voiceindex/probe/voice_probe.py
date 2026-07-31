#!/usr/bin/env python3
"""Voice-search accuracy probe. Runs ON the RG DS.

Tier A: feed probe wavs straight into the recognizer (clean-audio ASR + matcher).
Tier B: play each wav out the device's own speakers while the REAL mic capture
        path listens (pw-record via voicesearch.transcribe) -- acoustic loopback.

Usage: python3 voice_probe.py /tmp/probes [A|B|AB]
Writes results to stdout as TSV; grades against expected title substrings.
"""
import json
import os
import subprocess
import sys
import threading
import time
import wave

sys.path.insert(0, "/storage/lowerdeck")
import voicesearch as V

EXPECT = {
    "mario-world": "super mario world",
    "zelda-lttp": "link to the past",
    "doom": "doom",
    "ff7": "final fantasy vii",
    "mario-kart-ds": "mario kart ds",
    "pokemon-emerald": "emerald",
    "super-metroid": "super metroid",
    "sotn": "symphony of the night",
    "sf2": "street fighter ii",
    "sonic2": "sonic the hedgehog 2",
    "chrono-trigger": "chrono trigger",
    "earthbound": "earthbound",
    "golden-sun": "golden sun",
    "advance-wars": "advance wars",
    "kirby-superstar": "kirby super star",
    "terranigma": "terranigma",
    "actraiser": "actraiser",
    "klonoa": "klonoa",
    "shantae": "shantae",
    "alundra": "alundra",
}


def build_candidates():
    import library
    systems = library.load_systems()
    cands = []
    for s in systems:
        try:
            gs = s.games()
        except Exception:
            gs = []
        for g in gs:
            cands.append((g.name, None))
    return cands


def transcribe_wav(vs, path):
    if V.VOSK_DIR not in sys.path:
        sys.path.insert(0, V.VOSK_DIR)
    import vosk
    w = wave.open(path, "rb")
    rate = w.getframerate()
    rec = vosk.KaldiRecognizer(vs.model, rate)
    text = ""
    while True:
        data = w.readframes(3200)
        if not data:
            break
        if rec.AcceptWaveform(data):
            t = json.loads(rec.Result()).get("text", "").strip()
            if t:
                text = t
    if not text:
        text = json.loads(rec.FinalResult()).get("text", "").strip()
    w.close()
    return text


def play(path):
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", "/var/run/0-runtime-dir")
    for player in (["/usr/bin/pw-play", path],
                   ["/usr/bin/pw-cat", "-p", path],
                   ["/usr/bin/aplay", path]):
        if os.path.exists(player[0]):
            return subprocess.run(player, env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    raise RuntimeError("no audio player found")


def grade(slug, result, cands_blob):
    want = EXPECT[slug]
    if want not in cands_blob:
        return "ABSENT"
    if result and want in result["title"].lower():
        return "PASS"
    return "FAIL"


def main():
    probes_dir = sys.argv[1]
    tiers = sys.argv[2] if len(sys.argv) > 2 else "AB"

    vs = V.VoiceSearch(log=lambda m: None)
    vs.start_load()
    for _ in range(120):
        if vs.is_ready():
            break
        time.sleep(0.25)
    if not vs.is_ready():
        print("FATAL: model not ready", file=sys.stderr)
        sys.exit(1)
    idx_n = len(getattr(vs, "index", None) or {})
    cands = build_candidates()
    blob = "\n".join(t.lower() for t, _ in cands)
    print(f"# model ready, alias index keys={idx_n}, candidates={len(cands)}", flush=True)

    wavs = sorted(f for f in os.listdir(probes_dir) if f.endswith(".wav"))

    if "A" in tiers:
        print("tier\tslug\tvoice\ttranscript\tmatched\tscore\tverdict", flush=True)
        for f in wavs:
            slug, voice = f[:-4].split("__")
            t = transcribe_wav(vs, os.path.join(probes_dir, f))
            r = vs.match(t, cands) if t else None
            v = grade(slug, r, blob)
            print(f"A\t{slug}\t{voice}\t{t}\t{r['title'] if r else ''}\t"
                  f"{r['score'] if r else ''}\t{v}", flush=True)

    if "B" in tiers:
        for f in wavs:
            slug, voice = f[:-4].split("__")
            if voice != "zira":          # acoustic pass: one voice is enough signal
                continue
            out = {}

            def cap():
                out["t"] = vs.transcribe()

            th = threading.Thread(target=cap)
            th.start()
            time.sleep(0.5)              # let pw-record open before the audio starts
            play(os.path.join(probes_dir, f))
            th.join(timeout=10)
            t = out.get("t", "")
            r = vs.match(t, cands) if t else None
            v = grade(slug, r, blob)
            print(f"B\t{slug}\t{voice}\t{t}\t{r['title'] if r else ''}\t"
                  f"{r['score'] if r else ''}\t{v}", flush=True)


if __name__ == "__main__":
    main()
