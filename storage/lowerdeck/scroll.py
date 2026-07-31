# SPDX-License-Identifier: GPL-2.0-or-later
# scroll.py - reusable iOS-grade 1D kinetic scroll physics (axis-agnostic).
#
# Used by both the achievements list (vertical) and the savestate shelf (horizontal).
# Implements the three things the original lowerdeck scroll lacked (per the research in
# docs/rgds-research/MULTITOUCH-HAPTICS-LIBS.md):
#   1. VELOCITY RING-BUFFER  - fling speed from a weighted ~90ms window, not the noisy last frame.
#   2. RUBBER-BAND overscroll - content resists being dragged past the edges (Apple's formula).
#   3. SPRING bounce-back     - releasing/flinging past an edge springs smoothly back to the bound.
# Plus an optional DETENT callback (fires once per item boundary crossed) for haptic scroll ticks.
#
# Units: position in px, velocity in px/ms, time deltas in seconds (tick) -> converted internally.

import time
from collections import deque


class Scroll1D:
    DECEL = 0.998          # per-ms exponential fling decay (Apple "normal")
    MIN_V = 0.04           # px/ms; below this a fling stops (prevents eternal micro-drift)
    RUBBER_C = 0.55        # rubber-band stiffness (iOS default; lower = stiffer)
    SPRING_K = 200.0       # spring stiffness 1/s^2 (in px/s domain - keeps K*dt^2 << 1, stable)
    SPRING_C = 28.0        # spring damping 1/s (~2*sqrt(K) => near-critical, no oscillation)
    VEL_WINDOW_MS = 90.0   # look-back window for the velocity estimate
    TAP_PX = 12            # total travel under this = a tap, not a drag

    def __init__(self, on_detent=None, detent_size=0.0):
        self.offset = 0.0          # current scroll position (valid range [0, max])
        self.max = 0.0
        self.v = 0.0               # px/ms (sign: +offset moves content the way a fling carries)
        self._drag = False
        self._p0 = 0.0             # finger pos at press
        self._o0 = 0.0             # offset at press
        self._moved = 0.0          # max travel this gesture (tap vs drag)
        self._samples = deque()    # (t_ms, finger_pos) ring buffer
        self._on_detent = on_detent
        self._detent = float(detent_size)
        self._detent_idx = 0

    # ---- config ----
    def set_max(self, m):
        self.max = max(0.0, float(m))

    def set_detent(self, size, callback):
        self._detent = float(size)
        self._on_detent = callback

    def reset(self):
        self.offset = 0.0
        self.v = 0.0
        self._drag = False
        self._samples.clear()

    def cancel(self):
        self._drag = False
        self.v = 0.0

    @property
    def dragging(self):
        return self._drag

    @staticmethod
    def _ms():
        return time.monotonic() * 1000.0

    # ---- gesture ----
    def press(self, pos):
        self._drag = True
        self.v = 0.0
        self._p0 = pos
        self._o0 = self.offset
        self._moved = 0.0
        self._samples.clear()
        self._samples.append((self._ms(), pos))
        self._detent_idx = self._idx(self.offset)

    def drag(self, pos):
        if not self._drag:
            return
        delta = pos - self._p0
        self._moved = max(self._moved, abs(delta))
        target = self._o0 - delta          # content moves opposite the finger
        if target < 0.0:
            self.offset = -self._rubber(-target)
        elif target > self.max:
            self.offset = self.max + self._rubber(target - self.max)
        else:
            self.offset = target
        t = self._ms()
        self._samples.append((t, pos))
        cut = t - self.VEL_WINDOW_MS
        while len(self._samples) > 2 and self._samples[0][0] < cut:
            self._samples.popleft()
        self._emit_detents()

    def release(self):
        """Returns True if this gesture was a TAP (no meaningful drag)."""
        was_tap = self._moved < self.TAP_PX
        self._drag = False
        if was_tap:
            self.v = 0.0
        elif len(self._samples) >= 2:
            t0, p0 = self._samples[0]
            t1, p1 = self._samples[-1]
            span = t1 - t0
            self.v = -(p1 - p0) / span if span > 1.0 else 0.0
        else:
            self.v = 0.0
        return was_tap

    # ---- per-frame physics ----
    def tick(self, dt):
        if self._drag or dt <= 0:
            return
        if self.offset < 0.0 or self.offset > self.max:
            self._spring(dt)
        elif abs(self.v) >= self.MIN_V:
            dt_ms = dt * 1000.0
            self.offset += self.v * dt_ms
            self.v *= self.DECEL ** dt_ms
            self._emit_detents()
        else:
            self.v = 0.0

    def _spring(self, dt):
        # critically-damped spring back to the nearest bound. Work in px/s (not px/ms) so
        # K*dt^2 and C*dt stay well under the explicit-Euler stability limit.
        target = 0.0 if self.offset < 0.0 else self.max
        vs = self.v * 1000.0           # px/s
        accel = -self.SPRING_K * (self.offset - target) - self.SPRING_C * vs
        vs += accel * dt
        self.offset += vs * dt
        self.v = vs / 1000.0
        if abs(self.offset - target) < 0.5 and abs(vs) < 30.0:
            self.offset = target
            self.v = 0.0

    def _rubber(self, overflow):
        dim = self.max if self.max > 1.0 else 240.0
        return dim * (1.0 - 1.0 / (overflow * self.RUBBER_C / dim + 1.0))

    # ---- detents (for haptic scroll ticks) ----
    def _idx(self, off):
        return int(off // self._detent) if self._detent > 0.0 else 0

    def _emit_detents(self):
        if not self._on_detent or self._detent <= 0.0:
            return
        idx = self._idx(self.offset)
        if idx != self._detent_idx and 0.0 <= self.offset <= self.max:
            self._detent_idx = idx
            self._on_detent()


if __name__ == "__main__":
    # pure-logic smoke test (no SDL): fling and watch it decay + spring at the edge
    s = Scroll1D()
    s.set_max(1000.0)
    s.press(500.0)
    for p in (480, 440, 380, 300):   # quick upward flick
        s.drag(float(p))
    s.release()
    print(f"release v={s.v:.3f} px/ms, offset={s.offset:.1f}")
    for _ in range(120):
        s.tick(1 / 60.0)
    print(f"after 2s: offset={s.offset:.1f} (max {s.max:.0f}), v={s.v:.4f}")
