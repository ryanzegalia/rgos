"""
route_b_evdev_reader.py
Route B fallback: read the BOTTOM Goodix touch panel directly via libevdev ctypes.

DESIGN INTENT
-------------
This module is the Route B fallback for per-panel touch routing on the Anbernic RG DS.
Use it if Route A (libinput quirks rename) does NOT survive the ROCKNIX reboot test.

Route B bypasses Sway entirely: the lowerdeck fork reads /dev/input/by-path/
platform-fe5e0000.i2c-event directly using libevdev.so.2 loaded via ctypes.
Sway and seatd do NOT hold the touch nodes exclusively (no EVIOCGRAB -- verified
live on ROCKNIX 20260601), so a passive non-grabbing open coexists with the
compositor. The app receives raw protocol-B multitouch SYN frames and parses them
itself, at the cost of SDL's normalized coordinate pipeline.

REQUIREMENTS
------------
- Python 3.13.5 (on-device ROCKNIX; verified present)
- libevdev.so.2 at /usr/lib/libevdev.so.2 (ships with ROCKNIX; verified present)
- No pip, no python-evdev, no external packages

LINUX MT PROTOCOL B PRIMER
---------------------------
Protocol B (slot-based) encodes per-finger data inside ABS_MT_SLOT slots.
A SYN frame for two fingers looks like:
    EV_ABS  ABS_MT_SLOT         0
    EV_ABS  ABS_MT_TRACKING_ID  <id>    (>= 0 = down, -1 = lifted)
    EV_ABS  ABS_MT_POSITION_X   <x>     (0..639)
    EV_ABS  ABS_MT_POSITION_Y   <y>     (0..479)
    EV_ABS  ABS_MT_SLOT         1
    EV_ABS  ABS_MT_TRACKING_ID  <id2>
    EV_ABS  ABS_MT_POSITION_X   <x2>
    ...
    EV_SYN  SYN_REPORT          0       <-- commit this frame

The CURRENT SLOT persists across frames (only changes when ABS_MT_SLOT arrives).
State is maintained per-slot: {slot -> {x, y, tracking_id}}.
Slot state is valid while tracking_id >= 0.

COORDINATE SPACE
----------------
This panel (bottom, /dev/input/event2) reports X=0..639 and Y=0..479 over its
OWN 640x480 surface. These are RAW panel coordinates; no normalization is done.
The caller maps them to screen pixels 1:1 (the panel IS the 640x480 bottom screen).
Compare to SDL's pipeline which normalizes to 0.0..1.0 then maps to output rect --
with Route B you skip that entire chain and get direct pixel coordinates.

SAFETY NOTE FOR ON-DEVICE USE
------------------------------
!! Do NOT call this module in a way that blocks while evtest is already running !!
   ROCKNIX's input_sense daemon runs evtest on every input device at boot.
   The touch nodes (event1, event2) are NOT grabbed by input_sense (it only grabs
   the joypad/event7). However, running additional readers on these nodes is safe
   as long as EVIOCGRAB is NOT called (this module never calls it).
   The __main__ smoke-test below is for REVIEW and OFF-DEVICE testing.
   On-device, import this as a module; do not run it standalone unless you have
   verified no conflicting exclusive-grab holder on the touch nodes.
"""

import ctypes
import ctypes.util
import os
import select
import time
from typing import Generator, Dict, Optional, Tuple

# ---------------------------------------------------------------------------
# libevdev constants (from <linux/input-event-codes.h> and libevdev.h)
# ---------------------------------------------------------------------------

# Event types
EV_SYN = 0x00
EV_ABS = 0x03

# EV_SYN codes
SYN_REPORT = 0

# ABS codes relevant to MT protocol B
ABS_MT_SLOT         = 0x2f
ABS_MT_TRACKING_ID  = 0x39
ABS_MT_POSITION_X   = 0x35
ABS_MT_POSITION_Y   = 0x36
ABS_MT_PRESSURE     = 0x3a  # optional: Goodix reports this
ABS_MT_TOUCH_MAJOR  = 0x30  # optional

# libevdev_read_flag
LIBEVDEV_READ_FLAG_NORMAL  = 1
LIBEVDEV_READ_FLAG_SYNC    = 2
LIBEVDEV_READ_FLAG_FORCE_SYNC = 4
LIBEVDEV_READ_FLAG_BLOCKING = 8

# libevdev_next_event return codes
LIBEVDEV_READ_STATUS_SUCCESS  = 0
LIBEVDEV_READ_STATUS_SYNC     = 1
EAGAIN = 11  # errno EAGAIN: no event available in non-blocking read

# ---------------------------------------------------------------------------
# C struct: struct input_event  (from <linux/input.h>)
# On aarch64 Linux: sec=8B, usec=8B, type=2B, code=2B, value=4B = 24 bytes
# ---------------------------------------------------------------------------

class InputEvent(ctypes.Structure):
    _fields_ = [
        ("sec",   ctypes.c_long),
        ("usec",  ctypes.c_long),
        ("type",  ctypes.c_uint16),
        ("code",  ctypes.c_uint16),
        ("value", ctypes.c_int32),
    ]


# ---------------------------------------------------------------------------
# libevdev binding
# ---------------------------------------------------------------------------

def _load_libevdev() -> ctypes.CDLL:
    """Load libevdev.so.2 from well-known ROCKNIX paths."""
    candidates = [
        "/usr/lib/libevdev.so.2",
        "/usr/lib/aarch64-linux-gnu/libevdev.so.2",
        "/lib/libevdev.so.2",
    ]
    # Also try ctypes.util as a fallback
    found = ctypes.util.find_library("evdev")
    if found:
        candidates.insert(0, found)

    for path in candidates:
        if os.path.exists(path):
            lib = ctypes.CDLL(path, use_errno=True)
            _configure_libevdev(lib)
            return lib

    raise OSError(
        "libevdev.so.2 not found. Checked: " + ", ".join(candidates)
    )


def _configure_libevdev(lib: ctypes.CDLL) -> None:
    """Declare function signatures on the loaded library handle."""

    # struct libevdev *libevdev_new(void)
    lib.libevdev_new.restype  = ctypes.c_void_p
    lib.libevdev_new.argtypes = []

    # void libevdev_free(struct libevdev *dev)
    lib.libevdev_free.restype  = None
    lib.libevdev_free.argtypes = [ctypes.c_void_p]

    # int libevdev_new_from_fd(int fd, struct libevdev **dev)
    lib.libevdev_new_from_fd.restype  = ctypes.c_int
    lib.libevdev_new_from_fd.argtypes = [
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_void_p),
    ]

    # int libevdev_set_fd(struct libevdev *dev, int fd)
    lib.libevdev_set_fd.restype  = ctypes.c_int
    lib.libevdev_set_fd.argtypes = [ctypes.c_void_p, ctypes.c_int]

    # int libevdev_get_fd(struct libevdev *dev)
    lib.libevdev_get_fd.restype  = ctypes.c_int
    lib.libevdev_get_fd.argtypes = [ctypes.c_void_p]

    # const char *libevdev_get_name(struct libevdev *dev)
    lib.libevdev_get_name.restype  = ctypes.c_char_p
    lib.libevdev_get_name.argtypes = [ctypes.c_void_p]

    # int libevdev_get_id_vendor(struct libevdev *dev)
    lib.libevdev_get_id_vendor.restype  = ctypes.c_int
    lib.libevdev_get_id_vendor.argtypes = [ctypes.c_void_p]

    # int libevdev_get_id_product(struct libevdev *dev)
    lib.libevdev_get_id_product.restype  = ctypes.c_int
    lib.libevdev_get_id_product.argtypes = [ctypes.c_void_p]

    # int libevdev_has_event_code(struct libevdev *dev, unsigned int type,
    #                             unsigned int code)
    lib.libevdev_has_event_code.restype  = ctypes.c_int
    lib.libevdev_has_event_code.argtypes = [
        ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint
    ]

    # int libevdev_get_abs_maximum(struct libevdev *dev, unsigned int code)
    lib.libevdev_get_abs_maximum.restype  = ctypes.c_int
    lib.libevdev_get_abs_maximum.argtypes = [ctypes.c_void_p, ctypes.c_uint]

    # int libevdev_get_abs_minimum(struct libevdev *dev, unsigned int code)
    lib.libevdev_get_abs_minimum.restype  = ctypes.c_int
    lib.libevdev_get_abs_minimum.argtypes = [ctypes.c_void_p, ctypes.c_uint]

    # int libevdev_next_event(struct libevdev *dev, unsigned int flags,
    #                         struct input_event *ev)
    lib.libevdev_next_event.restype  = ctypes.c_int
    lib.libevdev_next_event.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.POINTER(InputEvent),
    ]

    # int libevdev_event_is_type(struct input_event *ev, unsigned int type)
    lib.libevdev_event_is_type.restype  = ctypes.c_int
    lib.libevdev_event_is_type.argtypes = [
        ctypes.POINTER(InputEvent), ctypes.c_uint
    ]

    # int libevdev_event_is_code(struct input_event *ev, unsigned int type,
    #                            unsigned int code)
    lib.libevdev_event_is_code.restype  = ctypes.c_int
    lib.libevdev_event_is_code.argtypes = [
        ctypes.POINTER(InputEvent), ctypes.c_uint, ctypes.c_uint
    ]


# ---------------------------------------------------------------------------
# SlotState: per-finger tracking
# ---------------------------------------------------------------------------

class SlotState:
    """Mutable state for one MT slot."""
    __slots__ = ("x", "y", "tracking_id", "dirty")

    def __init__(self) -> None:
        self.x:           int  = 0
        self.y:           int  = 0
        self.tracking_id: int  = -1   # -1 = slot not in use
        self.dirty:       bool = False  # updated this frame

    @property
    def active(self) -> bool:
        return self.tracking_id >= 0

    def copy(self) -> dict:
        return {
            "x":           self.x,
            "y":           self.y,
            "tracking_id": self.tracking_id,
            "active":      self.active,
        }


# ---------------------------------------------------------------------------
# BottomPanelReader: the public interface
# ---------------------------------------------------------------------------

# Default device path: by-path is stable across reboots (unlike eventN numbers)
BOTTOM_PANEL_PATH = "/dev/input/by-path/platform-fe5e0000.i2c-event"
MAX_SLOTS = 5   # Goodix GT9xx supports up to 5 simultaneous fingers


class BottomPanelReader:
    """
    Opens the bottom Goodix touch panel non-exclusively via libevdev and
    yields per-SYN-frame snapshots of all active finger slots.

    Usage::

        with BottomPanelReader() as reader:
            for frame in reader.frames():
                for slot, state in frame.items():
                    if state["active"]:
                        print(f"slot {slot}: ({state['x']}, {state['y']}) "
                              f"id={state['tracking_id']}")

    The `frames()` generator blocks until a SYN_REPORT arrives (using
    select() with a configurable timeout), then yields the FULL slot snapshot
    (all slots, active and inactive). Callers filter by state["active"].
    """

    def __init__(
        self,
        path: str = BOTTOM_PANEL_PATH,
        timeout_ms: int = 100,
    ) -> None:
        self._path      = path
        self._timeout   = timeout_ms / 1000.0
        self._lib:  Optional[ctypes.CDLL]  = None
        self._dev:  Optional[ctypes.c_void_p] = None
        self._fd:   int = -1
        self._slots: Dict[int, SlotState] = {
            i: SlotState() for i in range(MAX_SLOTS)
        }
        self._current_slot = 0

    # -- context manager --

    def __enter__(self) -> "BottomPanelReader":
        self.open()
        return self

    def __exit__(self, *_) -> None:
        self.close()

    # -- lifecycle --

    def open(self) -> None:
        """Load libevdev and open the device node NON-exclusively."""
        if self._lib is None:
            self._lib = _load_libevdev()

        # O_RDONLY + O_NONBLOCK: we never EVIOCGRAB, so Sway keeps its copy
        self._fd = os.open(self._path, os.O_RDONLY | os.O_NONBLOCK)

        dev_ptr = ctypes.c_void_p()
        rc = self._lib.libevdev_new_from_fd(
            self._fd, ctypes.byref(dev_ptr)
        )
        if rc < 0:
            os.close(self._fd)
            self._fd = -1
            raise OSError(f"libevdev_new_from_fd failed: {rc}")

        self._dev = dev_ptr

        # Sanity-check: confirm this device has the MT codes we expect
        required = [ABS_MT_SLOT, ABS_MT_TRACKING_ID, ABS_MT_POSITION_X,
                    ABS_MT_POSITION_Y]
        for code in required:
            if not self._lib.libevdev_has_event_code(self._dev, EV_ABS, code):
                self.close()
                raise ValueError(
                    f"Device at {self._path} is missing ABS_MT code 0x{code:02x}. "
                    "Is this the right node?"
                )

        name    = self._lib.libevdev_get_name(self._dev)
        x_max   = self._lib.libevdev_get_abs_maximum(self._dev, ABS_MT_POSITION_X)
        y_max   = self._lib.libevdev_get_abs_maximum(self._dev, ABS_MT_POSITION_Y)
        vendor  = self._lib.libevdev_get_id_vendor(self._dev)
        product = self._lib.libevdev_get_id_product(self._dev)

        print(
            f"[BottomPanelReader] opened: {name.decode(errors='replace')} "
            f"({vendor:#06x}:{product:#06x}) "
            f"max=({x_max},{y_max}) fd={self._fd}"
        )

    def close(self) -> None:
        if self._dev is not None and self._lib is not None:
            self._lib.libevdev_free(self._dev)
            self._dev = None
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    # -- reading --

    def frames(self) -> Generator[Dict[int, dict], None, None]:
        """
        Blocking generator. Each iteration yields a dict:
            { slot_index: {"x": int, "y": int, "tracking_id": int, "active": bool} }
        for ALL MAX_SLOTS slots (caller checks ["active"]).
        Yields on each SYN_REPORT. Returns when the fd becomes invalid.
        """
        ev = InputEvent()
        ev_ptr = ctypes.byref(ev)
        read_flag = LIBEVDEV_READ_FLAG_NORMAL

        while True:
            # Block until data is available (or timeout)
            try:
                rlist, _, _ = select.select([self._fd], [], [], self._timeout)
            except (ValueError, OSError):
                return  # fd closed

            if not rlist:
                continue  # timeout, loop

            rc = self._lib.libevdev_next_event(self._dev, read_flag, ev_ptr)

            if rc == LIBEVDEV_READ_STATUS_SUCCESS:
                syn = self._process_event(ev)
                if syn:
                    yield {
                        slot: state.copy()
                        for slot, state in self._slots.items()
                    }
                    # Reset dirty flags
                    for s in self._slots.values():
                        s.dirty = False

            elif rc == LIBEVDEV_READ_STATUS_SYNC:
                # Kernel dropped events (buffer overflow); re-sync
                read_flag = LIBEVDEV_READ_FLAG_SYNC
            elif rc == -EAGAIN:
                # Non-blocking: no more events right now
                read_flag = LIBEVDEV_READ_FLAG_NORMAL
            else:
                # Unexpected error
                break

    def _process_event(self, ev: InputEvent) -> bool:
        """
        Update slot state from one input_event.
        Returns True if this was a SYN_REPORT (frame complete).
        """
        if ev.type == EV_SYN and ev.code == SYN_REPORT:
            return True

        if ev.type == EV_ABS:
            code  = ev.code
            value = ev.value
            if code == ABS_MT_SLOT:
                if 0 <= value < MAX_SLOTS:
                    self._current_slot = value
            elif code == ABS_MT_TRACKING_ID:
                self._slots[self._current_slot].tracking_id = value
                self._slots[self._current_slot].dirty = True
            elif code == ABS_MT_POSITION_X:
                self._slots[self._current_slot].x = value
                self._slots[self._current_slot].dirty = True
            elif code == ABS_MT_POSITION_Y:
                self._slots[self._current_slot].y = value
                self._slots[self._current_slot].dirty = True

        return False

    # -- convenience: active fingers only --

    def active_fingers(self, frame: Dict[int, dict]) -> Dict[int, dict]:
        """Filter a frame dict to only slots with active fingers."""
        return {k: v for k, v in frame.items() if v["active"]}


# ---------------------------------------------------------------------------
# __main__ smoke-test
# ---------------------------------------------------------------------------
# !! ON-DEVICE SAFETY NOTE !!
# Running this __main__ block on the RG DS is SAFE (non-grabbing read),
# but observe these precautions:
#   1. Confirm input_sense is NOT running evtest on event2:
#        pgrep -a evtest  (should show event0-1-3-7 etc, NOT event2 touch nodes)
#   2. Run for a SHORT time (Ctrl-C to exit) -- leave the node free for Sway.
#   3. Do NOT run while evtest is already open on the same node.
#   4. A reboot cleanly recovers any wedged input state.
#
# On the development workstation (non-aarch64), this will fail at _load_libevdev()
# with OSError (no device + wrong arch libevdev) -- that is expected.
#
# Usage on device:
#   ssh root@<device> "python3 /path/to/route_b_evdev_reader.py"

if __name__ == "__main__":
    import sys

    print("Route B smoke-test: reading bottom panel touch events.")
    print("Press Ctrl-C to stop.\n")

    try:
        with BottomPanelReader(timeout_ms=200) as reader:
            frame_count = 0
            start = time.monotonic()
            for frame in reader.frames():
                active = reader.active_fingers(frame)
                if active:
                    finger_strs = ", ".join(
                        f"slot{s}:({d['x']},{d['y']}) tid={d['tracking_id']}"
                        for s, d in sorted(active.items())
                    )
                    print(f"frame {frame_count:4d}  fingers={len(active)}  {finger_strs}")
                elif frame_count % 50 == 0:
                    # Print a heartbeat every ~5s even with no touches
                    elapsed = time.monotonic() - start
                    print(f"  (no touch  t={elapsed:.1f}s)")
                frame_count += 1

                # Safety: auto-exit after 60s to avoid blocking the node
                if time.monotonic() - start > 60.0:
                    print("Auto-exit after 60s safety timeout.")
                    break

    except KeyboardInterrupt:
        print("\nStopped by user.")
    except OSError as e:
        print(f"\nFailed to open device: {e}")
        print("Is /dev/input/by-path/platform-fe5e0000.i2c-event present?")
        print("(On non-device hosts this is expected to fail.)")
        sys.exit(1)
