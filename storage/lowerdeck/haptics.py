# SPDX-License-Identifier: GPL-2.0-or-later
# haptics.py - RG DS rumble via the Linux Force-Feedback evdev API (pure ctypes).
#
# Confirmed viable on this device: event7 "retrogame_joypad" reports EV_FF (ev=0x20000b,
# bit 21 set), i.e. the rumble motor is a real FF evdev node. No SDL haptic, no python-evdev.
#
# Coexists with the compositor: we open O_RDWR (FF upload needs write) but never EVIOCGRAB,
# so Sway/ES keep reading the joypad's buttons while we drive its motor.
#
# CRITICAL: the struct layout below matches the REAL kernel `struct ff_effect` on aarch64
# (48 bytes, NOT packed). The MULTITOUCH-HAPTICS-LIBS.md recipe used _pack_=1 + a 36-byte
# union pad => 50 bytes, which would make EVIOCSFF (size-encoded as 48) fail. Offsets here:
#   type@0 id@2 direction@4 trigger@6(4) replay@10(4) [pad@14(2) -> union 8-aligned@16]
#   rumble.strong_magnitude@16 weak_magnitude@18  ... pad to 48.
#
#   usage (module):  from haptics import HapticMotor
#                    h = HapticMotor(); h.tick(60); ...; h.close()
#   usage (selftest): python3 haptics.py        # 3 escalating buzzes - you should FEEL them

import ctypes, fcntl, glob, json, os, threading, time
from ctypes import c_uint16, c_int16, c_uint8, c_long, c_int32

EV_FF      = 0x15
FF_RUMBLE  = 0x50
FF_GAIN    = 0x60   # master gain "volume" (0..0xFFFF), set via an EV_FF event write

# _IOW('E', nr, size): (dir=1<<30) | (type 'E'=0x45 << 8) | nr | (size << 16)
def _iow(nr, size):
    return (1 << 30) | (ord('E') << 8) | nr | (size << 16)


class FfEffect(ctypes.Structure):
    # Natural alignment (NOT packed) - matches kernel struct ff_effect on LP64/aarch64.
    _fields_ = [
        ("type",             c_uint16),   # @0
        ("id",               c_int16),    # @2  (-1 => kernel assigns)
        ("direction",        c_uint16),   # @4
        ("trigger_button",   c_uint16),   # @6
        ("trigger_interval", c_uint16),   # @8
        ("replay_length",    c_uint16),   # @10 (ms; 0 = play until stopped)
        ("replay_delay",     c_uint16),   # @12
        ("_pad_union_align", c_uint16),   # @14 -> union 8-byte aligned at @16
        ("strong_magnitude", c_uint16),   # @16 (heavy motor, 0..0xFFFF)
        ("weak_magnitude",   c_uint16),   # @18 (light motor, 0..0xFFFF)
        ("_pad_tail",        c_uint8 * 28),  # @20 .. @48
    ]


class InputEvent(ctypes.Structure):
    # struct input_event on aarch64: time(2x long) + type/code(u16) + value(s32) = 24B
    _fields_ = [
        ("sec",   c_long),
        ("usec",  c_long),
        ("type",  c_uint16),
        ("code",  c_uint16),
        ("value", c_int32),
    ]


# Build the ioctl numbers from the verified struct size (48).
_FF_SZ = ctypes.sizeof(FfEffect)
EVIOCSFF  = _iow(0x80, _FF_SZ)   # upload/update an effect
EVIOCRMFF = _iow(0x81, 4)        # remove an effect (arg = effect id, int)


def find_ff_device():
    """First /dev/input/eventX whose EV capability hex has bit 21 (EV_FF) set."""
    for cap in sorted(glob.glob("/sys/class/input/event*/device/capabilities/ev")):
        try:
            if int(open(cap).read().strip(), 16) & (1 << EV_FF):
                node = cap.replace("/sys/class/input/", "/dev/input/")
                return node.replace("/device/capabilities/ev", "")
        except (OSError, ValueError):
            continue
    return None


# --- Haptic vocabulary (research-backed; see docs/rgds-research/HAPTIC-VOCABULARY.md) ---
# Synthesized from Apple Core Haptics, Android VibrationEffect/Material 3, and game/handheld UX.
# Tuned to ERM reality on this device: min pulse ~20ms, min inter-pulse gap ~25ms, meaning encoded
# in pattern SHAPE (ascending=positive, descending=negative, equal-repeat=error) since we have no
# sharpness axis. intensity is 0.0-1.0 of full magnitude, applied UNDER the master gain.
#   "pulse"  : (dur_ms, intensity)
#   "pattern": [(dur_ms, intensity, gap_s_after), ...]
EFFECTS = {
    "nav":       ("pulse", 22, 0.18),                                       # scroll item (slow)
    "nav_fast":  ("pulse", 18, 0.11),                                       # scroll held/fast (rate-limited)
    "nav_sys":   ("pattern", [(55, 0.40, 0.025), (30, 0.40, 0.0)]),         # cross into a system - firm double
    "select":    ("pulse", 80, 0.55),                                       # confirm / open
    "confirm":   ("pulse", 80, 0.55),                                       # alias of select
    "launch":    ("pattern", [(120, 0.60, 0.04), (80, 0.85, 0.0)]),         # ascending ramp (anticipation)
    "back":      ("pattern", [(65, 0.30, 0.03), (30, 0.18, 0.0)]),          # descending (reversal)
    "limit":     ("pulse", 45, 0.70),                                       # list boundary "wall"
    "toggle_on": ("pattern", [(40, 0.45, 0.02), (20, 0.30, 0.0)]),          # ascending
    "toggle_off":("pattern", [(25, 0.30, 0.02), (40, 0.20, 0.0)]),          # descending
    "error":     ("pattern", [(30, 0.55, 0.025), (30, 0.55, 0.0)]),         # equal double (reject)
    "boot":      ("pattern", [(40, 0.38, 0.04), (40, 0.55, 0.04), (95, 1.0, 0.0)]),  # ascending triple
    # --- power journey (suspend/resume/shutdown -- pwrkeyd + suspend_magic, 2026-07-10) ---
    # Grammar holds: descending = going away, ascending = coming alive. The sleep sequence is
    # ack -> work-hum -> one hard commit thump, then guaranteed stillness (the silence IS the
    # "off" signal). Wake is boot's little sibling: quick da-DUM, no theater.
    "sleep_ack":    ("pulse", 22, 0.30),                                    # press/lid heard
    "sleep_work":   ("pulse", 260, 0.16),                                   # tucking the save-state in
    "sleep_commit": ("pulse", 100, 0.95),                                   # goodnight thump -> stillness
    "wake":         ("pattern", [(40, 0.50, 0.03), (70, 0.85, 0.0)]),       # ascending heartbeat
    "menu_open":    ("pattern", [(50, 0.50, 0.03), (65, 0.70, 0.0)]),       # power menu up - firm double
    "powerdown":    ("pattern", [(95, 1.0, 0.04), (40, 0.55, 0.04), (40, 0.38, 0.0)]),  # boot, mirrored
    "plug_in":      ("pattern", [(35, 0.45, 0.03), (60, 0.75, 0.0)]),       # power arrived (soft wake)
    "plug_out":     ("pattern", [(60, 0.55, 0.03), (35, 0.30, 0.0)]),       # power gone (soft descent)
}


def _mag(intensity):
    """intensity 0.0-1.0 -> (strong, weak). Weak tracks strong at ~0.45 (validated feel,
    single-motor device)."""
    m = max(0, min(0xFFFF, int(intensity * 0xFFFF)))
    return m, int(m * 0.45)


def load_strength(default=0.85):
    """User 'haptic strength' 0.0..1.0 from haptics.json (next to this module or in
    /storage/lowerdeck-menu). One number scales every effect via the master FF gain."""
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, "haptics.json"), "/storage/lowerdeck-menu/haptics.json"):
        try:
            with open(p) as f:
                return max(0.0, min(1.0, float(json.load(f).get("strength", default))))
        except Exception:
            continue
    return default


class HapticMotor:
    def __init__(self, device_path=None, strength=None):
        assert _FF_SZ == 48, f"ff_effect sizeof={_FF_SZ}, expected 48 (recompute EVIOCSFF)"
        assert FfEffect.strong_magnitude.offset == 16, "rumble magnitudes misaligned vs kernel"
        self.fd = None
        self.effect_id = -1
        self._lock = threading.Lock()
        path = device_path or find_ff_device()
        if not path:
            raise RuntimeError("no EV_FF /dev/input node found (expected event7 retrogame_joypad)")
        self.path = path
        self.fd = os.open(path, os.O_RDWR)
        self._upload(strong=0xC000, weak=0x6000, length_ms=80)
        self.set_gain(load_strength() if strength is None else strength)

    def _upload(self, strong, weak, length_ms):
        e = FfEffect()
        e.type = FF_RUMBLE
        e.id = self.effect_id          # keep id to UPDATE in place after first upload
        e.replay_length = length_ms & 0xFFFF
        e.replay_delay = 0
        e.strong_magnitude = strong & 0xFFFF
        e.weak_magnitude = weak & 0xFFFF
        fcntl.ioctl(self.fd, EVIOCSFF, e)   # kernel writes assigned id back into e.id
        self.effect_id = e.id

    def tick(self, duration_ms=60, strong=0xC000, weak=0x6000):
        """Fire one rumble pulse. Kernel auto-stops after duration_ms (replay_length)."""
        if self.fd is None:
            return
        with self._lock:   # serialize EVIOCSFF+play (a pattern thread may overlap the caller)
            self._upload(strong=strong, weak=weak, length_ms=duration_ms)
            ev = InputEvent(0, 0, EV_FF, self.effect_id & 0xFFFF, 1)   # value=1 => play once
            os.write(self.fd, bytes(ev))

    def play(self, name):
        """Fire a NAMED effect from EFFECTS. Single pulses are immediate; multi-pulse patterns
        run in a daemon thread so the caller's render loop never blocks."""
        spec = EFFECTS.get(name)
        if not spec or self.fd is None:
            return
        if spec[0] == "pulse":
            _, dur, inten = spec
            s, w = _mag(inten)
            self.tick(duration_ms=dur, strong=s, weak=w)
        else:  # "pattern"
            threading.Thread(target=self._run_pattern, args=(list(spec[1]),), daemon=True).start()

    def play_sync(self, name):
        """Like play() but BLOCKING -- returns only after the motor is silent again. For the
        suspend pipeline, where the commit thump must finish before the kernel sleeps."""
        spec = EFFECTS.get(name)
        if not spec or self.fd is None:
            return
        if spec[0] == "pulse":
            _, dur, inten = spec
            s, w = _mag(inten)
            self.tick(duration_ms=dur, strong=s, weak=w)
            time.sleep(dur / 1000.0)
        else:
            self._run_pattern(list(spec[1]))

    def _run_pattern(self, steps):
        for dur, inten, gap in steps:
            if self.fd is None:
                return
            s, w = _mag(inten)
            try:
                self.tick(duration_ms=dur, strong=s, weak=w)
            except OSError:
                return
            time.sleep(dur / 1000.0 + gap)

    def set_gain(self, level):
        """Master FF gain 0.0..1.0 - scales ALL effects on this fd (the user 'strength' knob)."""
        if self.fd is None:
            return
        val = max(0, min(0xFFFF, int(level * 0xFFFF)))
        os.write(self.fd, bytes(InputEvent(0, 0, EV_FF, FF_GAIN, val)))

    def stop(self):
        if self.fd is None or self.effect_id < 0:
            return
        ev = InputEvent(0, 0, EV_FF, self.effect_id & 0xFFFF, 0)
        os.write(self.fd, bytes(ev))

    def close(self):
        if self.fd is None:
            return
        try:
            if self.effect_id >= 0:
                fcntl.ioctl(self.fd, EVIOCRMFF, self.effect_id)
        except OSError:
            pass
        os.close(self.fd)
        self.fd = None


if __name__ == "__main__":
    h = HapticMotor()
    print(f"FF node {h.path}  master gain={load_strength():.2f}  -- VOCABULARY DEMO (feel each):",
          flush=True)
    # nav x3 shows the scroll-tick cadence; the rest are the named events.
    demo = ["nav", "nav", "nav", "nav_sys", "select", "launch", "back",
            "limit", "toggle_on", "toggle_off", "error", "boot"]
    for name in demo:
        print(f"  >>> {name}", flush=True)
        h.play(name)
        time.sleep(1.5)
    h.close()
    print("done", flush=True)
