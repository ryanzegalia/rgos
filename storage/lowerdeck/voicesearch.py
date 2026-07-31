"""voicesearch.py -- offline voice game-search for the lowerdeck catalog.

Tap the mic, say a game name, and it scrolls to + highlights that game (it never
launches -- the caller decides what to do with the match).

Engine: vosk small EN, CPU-only, deployed under /storage/vosk. We run the
recognizer in OPEN-VOCABULARY mode (no grammar) and then fuzzy + phonetic match
the transcript against the supplied candidate titles.

Why not a vosk grammar: a grammar can only contain words that are in the model's
lexicon, and ~1,825 words across the 5,686-game library are out-of-vocabulary
(every digit, plus proper nouns like "nightfire"). Grammar mode silently DROPS
those words, so "1942" or "Castlevania" become unfindable. Open-vocab lets the
model approximate ("nineteen forty two", "castle vania") and the matcher below
bridges the gap by normalising both sides to a spoken form and scoring on
sequence + token overlap + a cheap phonetic skeleton.

Threading: the model load (~2s) runs once in a background thread (start_load).
search() is meant to be called from a worker thread; it shells out to arecord,
streams audio into the recognizer, and returns the best match. The caller applies
the result on the UI thread.
"""

import os
import re
import json
import time
import subprocess
import threading
import difflib

VOSK_DIR = "/storage/vosk"
MODEL_DIR = os.path.join(VOSK_DIR, "vosk-model-small-en-us-0.15")
RATE = 16000
CHUNK = 3200            # ~100ms of 16kHz S16_LE mono
MAX_SECONDS = 6.0       # hard cap on a single utterance
SCORE_CUTOFF = 0.50     # below this we report "no match"

# ---------------------------------------------------------------------------
# Mic capture target. CRITICAL: on ROCKNIX the PipeWire default *source* is
# (mis)configured to the speaker SINK, so a bare `pw-record` records the sink's
# monitor -- i.e. a loopback of EmulationStation's game/UI audio -- NOT the mic.
# That made every capture sound like muffled game audio and vosk return nothing
# (diagnosed 2026-06-23). We MUST target the real ALSA input source explicitly.
# ---------------------------------------------------------------------------
MIC_TARGET_FALLBACK = ("alsa_input._sys_devices_platform_sound_sound_card0"
                       ".HiFi__Mic__source")
_MIC_TARGET = None      # cached real-mic node (see resolve_mic_target)

def resolve_mic_target():
    """Return the PipeWire node name of the real mic source.
    Picks the first `alsa_input.*source` node from `pw-cli ls Node`; falls back
    to the known ROCKNIX name. Never raises -- returns the fallback on any error.

    A successful resolution is cached module-wide: the mic node is stable per boot,
    so we avoid shelling out to pw-cli (which can burn up to its 4s timeout) on every
    single transcribe() call. The fallback is NOT cached, so if pw-cli was momentarily
    unavailable a later tap can still resolve the real node."""
    global _MIC_TARGET
    if _MIC_TARGET is not None:
        return _MIC_TARGET
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", "/var/run/0-runtime-dir")
    try:
        out = subprocess.run(["/usr/bin/pw-cli", "ls", "Node"],
                             capture_output=True, text=True, env=env,
                             timeout=4).stdout
        m = re.findall(r'alsa_input\.[^\s"]*', out)
        if m:
            _MIC_TARGET = m[0]      # cache only a real resolution
            return _MIC_TARGET
    except Exception:
        pass
    return MIC_TARGET_FALLBACK      # transient failure -> retry next time

# ---------------------------------------------------------------------------
# Number + roman handling, so on-disk titles line up with what gets SPOKEN.
# The model emits words ("two", "nineteen forty two"), never digits, so we push
# title text into the same shape before matching.
# ---------------------------------------------------------------------------
_ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight",
         "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen",
         "sixteen", "seventeen", "eighteen", "nineteen"]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy",
         "eighty", "ninety"]
# Only the unambiguous roman tokens. i / v / x are left alone on purpose
# ("Mega Man X" is spoken "ex", "Final Fantasy V" is "five" but also a letter) --
# the fuzzy + phonetic pass recovers those without us guessing wrong here.
_ROMAN_SAFE = {"ii": 2, "iii": 3, "iv": 4, "vi": 6, "vii": 7, "viii": 8,
               "ix": 9, "xi": 11, "xii": 12, "xiii": 13}


def _two_digit_words(n):
    if n < 20:
        return _ONES[n]
    t, o = divmod(n, 10)
    return _TENS[t] + ("" if o == 0 else " " + _ONES[o])


def _num_to_words(n):
    """0..9999 in a natural spoken form. Years (1100-2099) use 'nineteen eighty
    five' style; everything else uses hundreds/thousands."""
    if n < 100:
        return _two_digit_words(n)
    if 1100 <= n <= 2099:
        hi, lo = divmod(n, 100)
        if lo == 0:
            return _two_digit_words(hi) + " hundred"
        if lo < 10:
            return _two_digit_words(hi) + " oh " + _ONES[lo]
        return _two_digit_words(hi) + " " + _two_digit_words(lo)
    if n < 1000:
        h, r = divmod(n, 100)
        return _ONES[h] + " hundred" + ("" if r == 0 else " " + _two_digit_words(r))
    th, r = divmod(n, 1000)
    return _num_to_words(th) + " thousand" + ("" if r == 0 else " " + _num_to_words(r))


def _expand_numbers(s):
    def repl(m):
        n = int(m.group(0))
        return _num_to_words(n) if n <= 9999 else m.group(0)
    return re.sub(r"\b\d{1,4}\b", repl, s)


_PAREN = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]")   # (USA, Europe), [!], (Rev A)


def spoken_form(s):
    """Normalise a title or a transcript into a common, lowercase, words-only
    'spoken' form used for matching."""
    s = s.lower()
    # No-Intro embeds the leading article as a trailing ", The"/", A"/", An"
    # ("Legend of Zelda, The - A Link to the Past"), while ScreenScraper (what the
    # device shows) writes it up front ("The Legend of Zelda : A Link..."). Drop the
    # comma-article suffix here so both naming styles converge to the same key --
    # without this ~2/3 of device titles never match the index (voiceindex/RESUME.md).
    s = re.sub(r",\s*(the|an?)\b", "", s)
    s = _PAREN.sub(" ", s)
    s = s.replace("&", " and ")
    s = re.sub(r"[._/]", " ", s)
    s = " ".join(_ROMAN_SAFE_word(w) for w in s.split())
    s = _expand_numbers(s)
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"^(the|a)\s+", "", s)
    return s


def _ROMAN_SAFE_word(w):
    return _num_to_words(_ROMAN_SAFE[w]) if w in _ROMAN_SAFE else w


def _phon(w):
    """Cheap phonetic skeleton: first letter + de-voweled, de-doubled tail.
    Catches ASR mangling of proper nouns (castlevania / castelvania / cassel)."""
    w = re.sub(r"[^a-z]", "", w.lower())
    if not w:
        return ""
    skel = w[0] + re.sub(r"[aeiou]", "", w[1:])
    return re.sub(r"(.)\1+", r"\1", skel)


_KEY_MEMO = {}


def _key_parts(key):
    """Per-key derived data, memoized for the life of the process. A search runs
    _score over every key of ~6k candidates; recomputing the phonetic skeletons
    each time was most of the 3s+ match latency on the device."""
    p = _KEY_MEMO.get(key)
    if p is None:
        ktok = key.split()
        p = (ktok, set(ktok), {_phon(w) for w in ktok}, key.replace(" ", ""),
             " ".join(sorted(ktok)))
        _KEY_MEMO[key] = p
    return p


def _score(q, qtok, qset, qph, key, best_s=0.0):
    if not key:
        return 0.0
    lq, lk = len(q), len(key)
    # length bound: ratio() can't beat 2*min/(sum), and overlap+phon top out at a
    # combined 0.45 -- if even a perfect rest can't reach best_s, skip the two
    # expensive SequenceMatcher calls entirely.
    if best_s > 0.45 and (2.0 * min(lq, lk) / (lq + lk)) * 0.55 + 0.45 <= best_s:
        return 0.0
    ktok, kset, kph, _kj, ksort = _key_parts(key)
    r_full = difflib.SequenceMatcher(None, q, key).ratio()
    r_sort = difflib.SequenceMatcher(None, " ".join(sorted(qtok)), ksort).ratio()
    overlap = len(qset & kset) / max(1, len(qset))
    phon = len(qph & kph) / max(1, len(qph))
    return max(r_full, r_sort) * 0.55 + overlap * 0.30 + phon * 0.15


class VoiceSearch:
    def __init__(self, log=None):
        self._log = log or (lambda *a: None)
        self._cancel_evt = threading.Event()
        self.model = None
        self._loading = False
        self._key_cache = {}        # title -> spoken_form, persists across searches
        self._keys_cache = {}       # title -> [spoken_form + index aliases]
        self.index = {}             # spoken_form(title) -> [extra alias/pronunciation keys]
        self._lock = threading.Lock()

    # -- lifecycle ----------------------------------------------------------
    def start_load(self):
        """Kick off the one-time model load in the background."""
        if self.model is not None or self._loading:
            return
        self._loading = True
        threading.Thread(target=self._load, daemon=True).start()

    def _load(self):
        try:
            import sys
            if VOSK_DIR not in sys.path:
                sys.path.insert(0, VOSK_DIR)
            import vosk
            vosk.SetLogLevel(-1)
            t0 = time.monotonic()
            self.model = vosk.Model(MODEL_DIR)
            self._log("voicesearch: model loaded in %.2fs" % (time.monotonic() - t0))
        except Exception as e:
            self._log("voicesearch: model load FAILED: %r" % e)
        # universal alias/pronunciation index (built offline from the No-Intro/Redump
        # 1G1R English DATs). Optional: absent -> pure-fuzzy fallback (old behaviour).
        try:
            import gzip
            here = os.path.dirname(os.path.abspath(__file__))
            for p in (os.path.join(here, "voiceindex.json.gz"),
                      os.path.join(here, "voiceindex.json")):
                if os.path.isfile(p):
                    op = gzip.open if p.endswith(".gz") else open
                    with op(p, "rt", encoding="utf-8") as f:
                        self.index = json.load(f).get("aliases", {})
                    self._log("voicesearch: voice index loaded (%d titles) from %s"
                              % (len(self.index), os.path.basename(p)))
                    break
        except Exception as e:
            self._log("voicesearch: voice index load failed (%r) -- fuzzy only" % e)
        self._loading = False

    def is_ready(self):
        return self.model is not None

    # -- matching -----------------------------------------------------------
    def _key(self, title):
        k = self._key_cache.get(title)
        if k is None:
            k = spoken_form(title)
            self._key_cache[title] = k
        return k

    def _keys(self, title):
        """All match keys for a title: its spoken form (keys[0]) + every index
        alias/pronunciation variant for it. Cached across searches."""
        ks = self._keys_cache.get(title)
        if ks is None:
            base = self._key(title)
            ks = [base] + [a for a in self.index.get(base, ()) if a and a != base]
            self._keys_cache[title] = ks
        return ks

    def match(self, transcript, candidates):
        """candidates: list of (title, payload). Returns best dict or None.
        payload is opaque -- the caller decides what it means.

        Two-tier: an EXACT hit on a title's spoken form or any precomputed alias
        ('ff7' -> Final Fantasy VII) wins instantly (score 1.0); otherwise the
        fuzzy+phonetic score is taken as the MAX over the title's keys (so an
        alias can carry a near-miss). Pure-fuzzy when the index is absent."""
        q = spoken_form(transcript)
        if not q:
            return None
        qtok = q.split()
        qset = set(qtok)
        qph = {_phon(w) for w in qtok}
        qjoin = q.replace(" ", "")
        qparts = [(w, _phon(w)) for w in qtok]
        exact = None
        exact_len = 1e9
        best = None
        best_s = 0.0
        best_len = 1e9
        for title, payload in candidates:
            keys = self._keys(title)
            base = keys[0]
            if q in keys:                       # exact title/alias hit -> instant
                if len(base) < exact_len:       # tie-break to the most specific title
                    exact = (title, payload)
                    exact_len = len(base)
                continue
            if exact is not None:
                continue                        # already have an exact; skip fuzzy work
            s = 0.0
            for k in keys:
                # multi-word guard: a fuzzy candidate must share >=2 tokens (exact
                # or phonetic) with a multi-word query. One shared word was enough
                # for "smash melee" to land on Smash T.V. at 0.572 -- a confident
                # wrong game is worse than no match, so starve those out here.
                if len(qtok) >= 2:
                    ktok, kset2, kph2, kjoin, _ks = _key_parts(k)
                    if qjoin not in kjoin and kjoin not in qjoin:
                        # a query word counts as shared if some key word is the same,
                        # sounds the same, or is nearly the same spelling -- ASR loves
                        # near-misses like "chronos trigger" (probe caught the strict
                        # version of this guard starving that exact case).
                        shared = 0
                        for qt, qp in qparts:
                            if qt in kset2 or qp in kph2:
                                shared += 1
                            else:
                                for kt in ktok:
                                    if (qt[0] == kt[0] and abs(len(qt) - len(kt)) <= 2
                                            and difflib.SequenceMatcher(None, qt, kt).ratio() >= 0.8):
                                        shared += 1
                                        break
                            if shared >= 2:
                                break
                        if shared < 2:
                            continue
                sk = _score(q, qtok, qset, qph, k, best_s)
                if sk > s:
                    s = sk
            if s > best_s or (abs(s - best_s) < 1e-6 and len(base) < best_len):
                best_s = s
                best = (title, payload)
                best_len = len(base)
        if exact:
            return {"title": exact[0], "payload": exact[1],
                    "score": 1.0, "transcript": transcript}
        if best and best_s >= SCORE_CUTOFF:
            return {"title": best[0], "payload": best[1],
                    "score": round(best_s, 3), "transcript": transcript}
        return None

    def cancel(self):
        """Abort an in-flight transcribe() promptly. The record loop polls this
        every ~100ms chunk; transcribe returns "" and reaps its recorder."""
        self._cancel_evt.set()

    # -- recording + transcription -----------------------------------------
    def transcribe(self, max_seconds=MAX_SECONDS, on_partial=None):
        """Record from the mic via PipeWire and return an open-vocab transcript.
        Streams into the recognizer, surfaces live partials via on_partial(text),
        and stops early on vosk's endpoint (~1s of silence after speech)."""
        if not self.is_ready():
            return ""
        self._cancel_evt.clear()
        import sys
        if VOSK_DIR not in sys.path:
            sys.path.insert(0, VOSK_DIR)
        import vosk
        cap_rate = 48000               # capture at native rate; vosk resamples 48k->16k internally
        rec = vosk.KaldiRecognizer(self.model, cap_rate)
        # Capture via PipeWire (pw-record), explicitly TARGETING the mic source.
        # Without --target, pw-record uses the default source, which on ROCKNIX is the
        # speaker SINK monitor (game-audio loopback), not the mic -- see resolve_mic_target.
        # pw-record emits RAW s16 PCM to stdout (no WAV header). We inherit the catalog's
        # XDG_RUNTIME_DIR so pw-record finds the live PipeWire socket; stderr -> file.
        env = dict(os.environ)
        env.setdefault("XDG_RUNTIME_DIR", "/var/run/0-runtime-dir")
        mic = resolve_mic_target()
        self._log("voicesearch: capturing from mic target %r" % mic)
        try:
            errf = open("/tmp/voice-rec.err", "wb")
            proc = subprocess.Popen(
                ["/usr/bin/pw-record", "--target", mic,
                 "--rate", str(cap_rate), "--channels", "1",
                 "--format", "s16", "--quality", "15", "-"],
                stdout=subprocess.PIPE, stderr=errf, env=env)
        except Exception as e:
            self._log("voicesearch: pw-record spawn FAILED: %r" % e)
            return ""
        text = ""
        total = 0
        last_partial = ""
        t0 = time.monotonic()
        spoke_at = 0.0
        try:
            while time.monotonic() - t0 < max_seconds:
                if self._cancel_evt.is_set():
                    return ""       # cancelled -- finally still reaps pw-record
                data = proc.stdout.read(CHUNK)
                if not data:
                    break
                total += len(data)
                if rec.AcceptWaveform(data):
                    text = json.loads(rec.Result()).get("text", "").strip()
                    if text:
                        break          # endpoint hit with content -> done
                else:
                    partial = json.loads(rec.PartialResult()).get("partial", "").strip()
                    if partial and partial != last_partial:
                        last_partial = partial
                        spoke_at = time.monotonic()
                        if on_partial:
                            on_partial(partial)
                    elif spoke_at and (time.monotonic() - spoke_at) > 1.0:
                        break           # ~1s of silence after speaking -> wrap up
                    elif not spoke_at and (time.monotonic() - t0) > 4.0:
                        break           # 4s of dead air before any speech -> give up early
            if not text:
                text = json.loads(rec.FinalResult()).get("text", "").strip()
        finally:
            try:
                proc.terminate()
                proc.wait(timeout=1)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                errf.close()
            except Exception:
                pass
        self._log("voicesearch: recorded %d bytes (%.1fs) -> %r"
                  % (total, total / float(cap_rate * 2), text))
        return text

    def search(self, candidates, max_seconds=MAX_SECONDS):
        """Full path: record -> transcribe -> match. Returns dict or None."""
        t0 = time.monotonic()
        transcript = self.transcribe(max_seconds=max_seconds)
        self._log("voicesearch: heard %r in %.2fs" % (transcript, time.monotonic() - t0))
        if not transcript:
            return None
        return self.match(transcript, candidates)
