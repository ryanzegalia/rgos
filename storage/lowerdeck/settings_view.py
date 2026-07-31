# SPDX-License-Identifier: GPL-2.0-or-later
"""
settings_view.py -- the lowerdeck Settings UI (SDL shell), two-level + picker.

A self-contained browse-mode view on the SAME contract as achievements_view.py: catalog
builds it lazily and forwards touch / tick / draw. Level 1 is the CATEGORY list; tapping a
category drills into Level 2, its setting rows. It renders the model from settings_model.py
and routes taps into it. EMU rows write system.cfg via syscfg.py (setsettings.sh applies them
at the next game launch); DEVICE rows invoke a ROCKNIX helper that applies live. Each tap
shows an honest, class-aware toast -- "applies next launch" for EMU, "applies instantly" for
DEVICE.

PICKER rows (Shader, Video filter) open a THIRD level: a live file/list picker. Its options are
enumerated from the device by choices.py (a firmware update changes what's installed, so they're
never hardcoded). A long source (the shader presets) is shown folder-first -- a group level, then
that folder's presets -- so it stays navigable instead of a 600-row wall; a short source (the
video filters) is a flat list. Picking a value writes global.<key> via the same EMU path and pops
back to the rows, which now show the new value. The picker reuses the setting-list scroll
(self._sc), so catalog's pacer already covers it -- no catalog change.

Numeric DEVICE rows (NSTEP) are also SLIDERS: a horizontal swipe across the row sets the
value (a level-fill bar draws behind the row so it reads as a slide bar). Vertical drags still
scroll the list; a tap still hits the -/+ zones. And while a DEVICE category is open the view
re-reads system.cfg (mtime-gated) so an external change -- the hardware volume buttons,
headphone auto-switch -- shows up live without reopening.

Pure logic lives in settings_model.py / syscfg.py / choices.py (off-device testable). This is
the SDL layer only; verified by py_compile + on-device --shot. Render helpers mirror
achievements_view.py (these views share no base class, so the helpers are duplicated by
design). NO alpha blending -- solid tints only (the device sdl2 exposes BLENDMODE_BLEND, not
the SDL_-prefixed name, and the catalog's own flash idiom is solid fills).

Pacer wiring (catalog Step 5): self._settings.scroll_y is in _anim_state(); the loop's
active clause includes `now < self._settings.toast_until`. The poll-sync needs no scalar --
the catalog draws every frame, so a reloaded value shows within one idle frame.
"""

import collections
import ctypes

import theme_tokens as _tk
import os
import threading
import time

import sdl2 as sdl
from layout import Rect
from scroll import Scroll1D

import syscfg
import choices
import netops
import settings_model as model


def _wifi_choices():
    """Live networks for the wifinet picker, as Choice leaves. Secured/saved metadata rides
    in a parallel dict keyed by SSID (open_picker stashes it) -- Choice has no extra slots."""
    out = []
    meta = {}
    for ssid, label, secured, saved in netops.pick_networks():
        out.append(choices.Choice(ssid, label, ""))
        meta[ssid] = (secured, saved)
    return out, meta


# PICKER source id -> (live choice provider, grouped?). Grouped pickers (shaders) show a folder
# level first (organized, not a 600-row dump); flat pickers (filters) list every choice directly.
# "wifinet" is special-cased: no 'None (off)' leaf, and picking routes to the async wifi join
# (never a cfg write).
_PICKERS = {
    "shaders":     (choices.list_shaders, True),
    "videofilter": (choices.list_video_filters, False),
    "decktheme":   (choices.list_deck_themes, False),
}

# Sentinel the EMU-category list prepends as its first item: the per-system scope toggle
# ("This system (SNES)" vs "All systems"). Not a settings Row -- the view renders and taps it
# specially; matched by identity only.
_SCOPE_ROW = object()


def _color(rgb):
    a = rgb[3] if len(rgb) == 4 else 255
    return sdl.Color(rgb[0], rgb[1], rgb[2], a)


def _mix(c0, c1, t):
    """Blend two RGB colors (t in 0..1) into a solid RGB -- opaque tints so we never need a
    render blend mode."""
    return tuple(int(c0[i] * (1.0 - t) + c1[i] * t) for i in range(3))


class SettingsView:
    TEXT_CACHE_MAX = 128
    FLASH_S = 0.35
    TOAST_S = 2.5
    SLIDER_DECIDE_PX = 8     # finger travel before a gesture commits to scroll vs slider
    BACK_SWIPE_FRAC = 0.16   # leftward travel (fraction of width) that commits swipe-left = back
    RESYNC_S = 0.3           # how often to re-read system.cfg for external changes (mtime-gated)

    def __init__(self, renderer, cfg, font_provider, cfg_path=syscfg.SYSTEM_CFG,
                 haptic=None, on_close=None, on_action=None, on_text=None):
        self.renderer = renderer
        self.cfg = cfg
        self._font = font_provider
        self._cfg_path = cfg_path
        self._haptic = haptic
        self._on_close = on_close            # called when backing out of the top (category) level
        self._on_action = on_action          # catalog hook for string ACTION tokens (rescan/restart)
        self._on_text = on_text              # catalog hook: on_text(prompt, cb) opens the keyboard

        self.rect = Rect(0, 0, 0, 0)
        self._sc = Scroll1D()

        self._sys = None                     # syscfg.SystemCfg snapshot, lazy
        self._cat = None                     # current Category (None = showing the category list)
        self._context = None                 # settings context (catalog sets pre-on_show); None = global
        self._scope_all = True               # EMU write scope: True = all systems (global), False = this system
        self._pick = None                    # active picker state (dict) or None -- the 3rd level
        self._press = None                   # (x, y) of the active press, for tap hit-test
        self._gesture = None                 # None (undecided) | "scroll" | "slider"
        self._press_row = None               # NSTEP row under the press (slider candidate), or None
        self._slider = None                  # (row, value_str) while a slider drag is in progress
        self._slider_last = None             # last snapped int value, for the per-step detent haptic
        self._flash = {}                     # row.key -> until (tap highlight)
        self._toast_until = 0.0              # apply-feedback toast deadline
        self._toast_msg = ""                 # class-aware copy set at tap (instant vs launch)
        self._cfg_mtime = None               # last-seen system.cfg mtime, for the resync gate
        self._next_resync = 0.0              # next allowed resync time
        self._armed = None                   # (row.key, deadline) tap-again-to-confirm ACTION state
        self._job = None                     # in-flight wifi join: {"t", "res", "ssid"} or None

        self._hot_bg = _mix(cfg["panel"], cfg["accent"], 0.30)
        self._toast_bg = _mix(cfg["panel"], _tk.T["shade"], 0.12)
        self._track_fill = _mix(cfg["panel"], cfg["accent"], 0.14)    # the resting slider level bar
        self._slider_active = _mix(cfg["panel"], cfg["accent"], 0.34)  # brighter while sliding/just-set

        self._text_tex = collections.OrderedDict()
        self.size_title = 0
        self.size_footer = 0

    # ---------- lifecycle ----------

    def configure(self, rect, font_size_label, font_size_date):
        self.rect = rect
        self.size_title = max(font_size_date, int(font_size_label * 0.92))
        self.size_footer = font_size_date

    def set_context(self, context):
        """Set the active settings context (catalog passes it before on_show). None => the global
        set; {"emulator": ...} => that emulator's native settings + the device categories. Drives
        which category tuple _items() / select_category() walk via model.categories_for. Not reset
        by on_show, so the catalog can set it once per open."""
        self._context = context

    def on_show(self):
        """Entering Settings: fresh disk snapshot, back to the category list, reset state."""
        self._sys = syscfg.SystemCfg(self._cfg_path)
        self._cat = None
        self._pick = None
        self._sc.reset()
        self._reset_gesture()
        self._flash.clear()
        self._toast_until = 0.0
        self._toast_msg = ""
        self._cfg_mtime = self._safe_mtime()
        self._next_resync = 0.0
        self._armed = None
        # Default scope: 'this system' when opened from a specific system's grid (the contextual
        # intent, and what the firmware's own per-system menu does), 'all systems' when global.
        self._scope_all = self._scope_system() is None

    def teardown(self):
        for tex, _, _ in self._text_tex.values():
            sdl.DestroyTexture(tex)
        self._text_tex.clear()

    def retheme(self):
        """Recompute the tints derived from cfg at __init__ time. The catalog calls this after
        a live deck switch updates self.cfg's colors in place (text cache is color-keyed, so
        stale entries just age out of the LRU -- no flush needed)."""
        self._hot_bg = _mix(self.cfg["panel"], self.cfg["accent"], 0.30)
        self._toast_bg = _mix(self.cfg["panel"], _tk.T["shade"], 0.12)
        self._track_fill = _mix(self.cfg["panel"], self.cfg["accent"], 0.14)
        self._slider_active = _mix(self.cfg["panel"], self.cfg["accent"], 0.34)

    # ---------- input ----------

    @property
    def scroll_y(self):
        return self._sc.offset

    @property
    def toast_until(self):
        return self._toast_until

    @property
    def at_top(self):
        # True when neither a category nor a picker is open (the L1 category list).
        # The in-game embed watches this to swap back to its own category root.
        return self._cat is None and self._pick is None

    def hit(self, x, y):
        return self.rect.contains(x, y)

    def _reset_gesture(self):
        self._press = None
        self._gesture = None
        self._press_row = None
        self._slider = None
        self._slider_last = None

    def handle_press(self, x, y):
        if not self.hit(x, y):
            return False
        self._press = (x, y)
        self._gesture = None
        self._press_row = self._slider_row_at(y)   # NSTEP row under the press, or None
        self._slider = None
        self._slider_last = None
        self._sc.press(y)                          # start scroll tracking (cancelled if it's a slide)
        return True

    def handle_motion(self, x, y):
        if self._press is None:
            return False
        px, py = self._press
        if self._gesture is None:
            dx, dy = x - px, y - py
            if (self._press_row is not None and abs(dx) > abs(dy)
                    and abs(dx) >= self.SLIDER_DECIDE_PX):
                self._gesture = "slider"           # horizontal on a numeric row -> slide it
                self._sc.cancel()
            elif abs(dx) > abs(dy) and abs(dx) >= self.SLIDER_DECIDE_PX:
                self._gesture = "hback"            # horizontal swipe (not a slider) -> back/close
                self._sc.cancel()                  # commit decided on release by leftward distance
            elif abs(dx) >= self.SLIDER_DECIDE_PX or abs(dy) >= self.SLIDER_DECIDE_PX:
                self._gesture = "scroll"
            else:
                return True                        # undecided: consume, but move nothing yet
        if self._gesture == "slider":
            self._slider_set_from_x(x)
            return True
        if self._gesture == "hback":
            return True                            # consume; no live movement, commit on release
        if self._gesture == "scroll" and self._sc.dragging:
            self._sc.drag(y)
            return True
        return False

    def handle_release(self, x, y):
        if self._gesture == "slider":
            self._commit_slider()
            self._reset_gesture()
            return True, False
        if self._gesture == "hback":
            # swipe-LEFT far enough = back one level (closes Settings at the top level), the
            # symmetric inverse of the catalog's swipe-RIGHT-to-open. Too-short / rightward = no-op.
            if self._press is not None and (x - self._press[0]) <= -self._back_commit_px():
                self.request_back()
            self._reset_gesture()
            return True, False
        if not self._sc.dragging:
            self._reset_gesture()
            return False, False
        was_tap = self._sc.release()
        if was_tap and self._press is not None:
            px, py = self._press
            # header strip = back one level (rect.y-relative: the in-game embed's rect
            # does not start at y=0, so the band is rect.y .. rect.y + header height)
            if py < self.rect.y + self._header_height():
                self.request_back()
            else:
                self._activate_at(px, py)
        self._reset_gesture()
        return True, was_tap

    def cancel_drag(self):
        self._sc.cancel()
        self._reset_gesture()

    def request_back(self):
        """B / SELECT / header-tap: drill up. In a picker -> up one picker level, or (at the
        picker root) back to the setting rows. From a category -> the category list; from the
        category list -> close Settings (via the on_close callback catalog passes in)."""
        if self._pick is not None:
            if len(self._pick["stack"]) > 1:
                self._pop_pick_level()
            else:
                self._close_picker()
            self._play("back")
            return
        if self._cat is not None:
            self._cat = None
            self._sc.reset()
            self._reset_gesture()
            self._play("back")
        elif self._on_close:
            self._on_close()

    def select_category(self, key):
        """Jump straight into a category by key (used by the --shot headless render). `key` may
        be 'emulation' or a dotted 'emulation.shaderset' -- the latter also opens that PICKER
        row's picker, so the picker sub-screen can be screenshotted without a real tap."""
        cat_key, _, row_key = key.partition(".")
        for c in self._categories():
            if c.key == cat_key:
                self._cat = c
                self._sc.reset()
                if row_key:
                    if self._sys is None:
                        self._sys = syscfg.SystemCfg(self._cfg_path)
                    for r in c.rows:
                        if r.key == row_key and r.kind == model.PICKER:
                            self.open_picker(r)
                            break
                return

    # ---------- per-frame ----------

    def tick(self, dt):
        now = time.monotonic()
        for k in [k for k, until in self._flash.items() if until < now]:
            self._flash.pop(k, None)
        if self._armed is not None and self._armed[1] < now:
            self._armed = None               # confirm window lapsed -- disarm silently
        if self._job is not None and not self._job["t"].is_alive():
            self._job_finish(now)
        self._sc.set_max(self._max_scroll())
        self._sc.tick(dt)
        self._maybe_resync(now)

    def _maybe_resync(self, now):
        """While a DEVICE category is open and no touch/picker is active, re-read system.cfg if it
        changed on disk -- so an external write (hardware volume buttons -> ES -> system.cfg,
        headphone auto-switch) shows up live. mtime-gated so we don't reparse a still file."""
        if self._sys is None or self._cat is None or self._press is not None \
                or self._pick is not None:
            return
        if not any(r.cls == model.DEVICE for r in self._cat.rows):
            return
        if now < self._next_resync:
            return
        self._next_resync = now + self.RESYNC_S
        m = self._safe_mtime()
        if m is not None and m != self._cfg_mtime:
            self._cfg_mtime = m
            self._sys.reload()

    def _safe_mtime(self):
        try:
            return os.path.getmtime(self._cfg_path)
        except OSError:
            return None

    # ---------- actions ----------

    def _categories(self):
        """The top-level Category tuple for the active context (emulator-native + device, or the
        global set). Single source for _items() and select_category()."""
        return model.categories_for(self._context)

    def _scope_system(self):
        """The system to scope EMU settings to (from the catalog context), or None when Settings was
        opened globally (the systems grid). Only set when opened from a specific system's grid."""
        return (self._context or {}).get("system") if self._context else None

    def _row_system(self, row):
        """The system this row resolves/writes under now: the context system when scope is set to
        'this system' AND the row is a per-system (EMU) key; else None (the global default, or a
        DEVICE/DRASTIC row that has no per-system scope -- those route themselves)."""
        if row is _SCOPE_ROW or getattr(row, "cls", None) != model.EMU or self._scope_all:
            return None
        return self._scope_system()

    def _scopable(self):
        """True when the open category has per-system (EMU) rows and a system context exists -> the
        scope row should head the list."""
        return (self._cat is not None and self._pick is None
                and self._scope_system() is not None
                and any(getattr(r, "cls", None) == model.EMU for r in self._cat.rows))

    def _scope_label(self):
        sysname = self._scope_system()
        if self._scope_all or not sysname:
            return "All systems"
        return "This system (%s)" % sysname.upper()

    def _items(self):
        if self._pick is not None:
            return self._pick_level()[1]
        if self._cat is None:
            return self._categories()
        if self._scopable():
            return (_SCOPE_ROW,) + self._cat.rows
        return self._cat.rows

    def _slider_row_at(self, y):
        """The NSTEP (slider) row under y, or None -- only inside a category, in the list area,
        and never while a picker is open (picker rows are not sliders)."""
        if self._cat is None or self._pick is not None:
            return None
        item = self._item_at(y)
        if item is not None and getattr(item, "kind", None) == model.NSTEP:
            return item
        return None

    def _track_x0(self):
        return self.rect.x + int(self.cfg.get("pad_inner", 10))

    def _track_w(self):
        pad = int(self.cfg.get("pad_inner", 10))
        sb = max(4, self.rect.w // 80)
        return max(1, self.rect.w - 2 * pad - sb)

    def _slider_set_from_x(self, x):
        """Update the in-progress slider value from the finger's x. Optimistic: applied on
        release (smooth tracking, no per-frame subprocess); a per-step detent haptic ticks."""
        row = self._press_row
        if row is None:
            return
        frac = (x - self._track_x0()) / max(1, self._track_w())
        val = model.slider_value(row, frac)
        self._slider = (row, val)
        iv = int(val)
        if self._slider_last is not None and self._slider_last != iv:
            self._play("nav")
        self._slider_last = iv

    def _commit_slider(self):
        """Apply the slider's final value (one helper call, gesture already ended -> no UI
        hitch), reload to show the truth, flash + toast like a tap."""
        if self._slider is None or self._sys is None:
            return
        row, val = self._slider
        try:
            model.apply_value(row, val, path=self._cfg_path)
        except (OSError, ValueError, model.ApplyError):
            self._play("error")
            self._sys.reload()
            return
        self._sys.reload()
        self._cfg_mtime = self._safe_mtime()
        now = time.monotonic()
        self._flash[row.key] = now + self.FLASH_S
        self._toast_until = now + self.TOAST_S
        self._toast_msg = "Applies " + row.applies
        self._play("confirm")

    def _activate_at(self, x, y):
        if self._pick is not None:               # a picker is open -> route the tap into it
            self._pick_activate_at(y)
            return
        item = self._item_at(y)
        if item is None:
            return
        if self._cat is None:                    # category list -> drill in
            self._cat = item
            self._sc.reset()
            self._play("select")
            return
        if item is _SCOPE_ROW:                   # the scope toggle row -> flip this-system / all
            self._toggle_scope()
            return
        if self._sys is None:
            return
        row = item
        if row.kind == model.INFO:
            return                           # read-only fact -- nothing to do
        if row.kind == model.ACTION:
            self._run_action(row)
            return
        if row.kind == model.PICKER:             # picker row -> open the file/list picker
            self.open_picker(row)
            # honest haptic: 'select' only if it actually opened (an unknown picker id no-ops)
            self._play("select" if self._pick is not None else "error")
            return
        if row.kind == model.TEXT:               # text row -> open the on-screen keyboard
            if self._on_text is None:
                self._toast_until = time.monotonic() + self.TOAST_S
                self._toast_msg = "No keyboard here"
                self._play("error")
                return
            cur, _sc = model.effective(self._sys, row, self._row_system(row))
            # never echo a stored password back into the prompt
            show_cur = cur and not row.key.endswith(".password")
            prompt = row.label + (" (%s)" % cur if show_cur else "")
            self._on_text(prompt, lambda t, r=row: self._commit_text(r, t))
            self._play("select")
            return
        direction = 1
        steppable = row.kind in (model.STEPPER, model.NSTEP)
        if steppable:
            frac = (x - self.rect.x) / max(1, self.rect.w)
            direction = 1 if frac >= 0.5 else -1
        system = self._row_system(row)           # the scope system for an EMU row, else None
        cur, _scope = model.effective(self._sys, row, system)
        if steppable and model.is_at_limit(row, cur, direction):
            self._play("limit")
            return
        try:
            if system:                           # this-system EMU write: divergence-only override
                new = model.tap_scoped(self._sys, row, system, path=self._cfg_path,
                                       direction=direction)
            else:
                new = model.tap(self._sys, row, path=self._cfg_path, direction=direction)
        except (OSError, ValueError, model.ApplyError):
            self._play("error")
            return
        self._sys.reload()
        self._cfg_mtime = self._safe_mtime()
        now = time.monotonic()
        self._flash[row.key] = now + self.FLASH_S
        self._toast_until = now + self.TOAST_S
        self._toast_msg = "Applies " + row.applies
        if row.kind == model.TOGGLE:
            self._play("toggle_on" if model.display_value(row, new) == "On" else "toggle_off")
        else:
            self._play("select")

    def _toggle_scope(self):
        """Flip the EMU-write scope between 'this system' and 'all systems' and toast which is now
        active, so the next tap is unambiguous. Rows re-resolve next frame (effective reads the same
        snapshot with / without the system), so no reload is needed."""
        self._scope_all = not self._scope_all
        now = time.monotonic()
        self._toast_until = now + self.TOAST_S
        self._toast_msg = "Editing: " + self._scope_label()
        self._play("toggle_off" if self._scope_all else "toggle_on")

    def _play(self, name):
        if self._haptic:
            self._haptic.play(name)

    # ---------- TEXT rows (keyboard-entered values) ----------

    def _commit_text(self, row, text):
        """Callback the catalog keyboard fires with the typed string (or None if cancelled).
        Applies it through the model exactly like a tap, then toasts when it takes effect."""
        now = time.monotonic()
        if text is None:                          # user backed out of the keyboard
            return
        try:
            model.apply_value(row, text, path=self._cfg_path, system=self._row_system(row))
        except (OSError, ValueError, model.ApplyError):
            self._toast_until = now + self.TOAST_S
            self._toast_msg = "That didn't work"
            self._play("error")
            return
        self._sys.reload()
        self._cfg_mtime = self._safe_mtime()
        self._flash[row.key] = now + self.FLASH_S
        self._toast_until = now + self.TOAST_S
        self._toast_msg = "Applies " + row.applies
        self._play("confirm")

    # ---------- ACTION rows (power / rescan / restart) ----------

    def _run_action(self, row):
        """Run an ACTION row. confirm=True arms a 3s tap-again window first (destructive
        actions never fire off a single stray tap). A callable runs directly; a string token
        routes to the catalog's on_action (actions needing catalog state), whose return
        string (if any) becomes the toast."""
        now = time.monotonic()
        if row.confirm and not (self._armed is not None and self._armed[0] == row.key):
            self._armed = (row.key, now + 3.0)
            self._toast_until = now + 3.0
            self._toast_msg = "Tap again to confirm"
            self._play("toggle_on")
            return
        self._armed = None
        msg = row.applies                    # the _arow success copy (a full sentence)
        try:
            if callable(row.apply):
                row.apply()
            elif isinstance(row.apply, str) and self._on_action is not None:
                out = self._on_action(row.apply)
                if out:
                    msg = out
            else:
                self._play("error")
                return
        except (OSError, ValueError, model.ApplyError):
            self._play("error")
            self._toast_until = now + self.TOAST_S
            self._toast_msg = "That didn't work"
            return
        self._flash[row.key] = now + self.FLASH_S
        self._toast_until = now + self.TOAST_S
        self._toast_msg = msg
        self._play("confirm")

    # ---------- wifi join (async -- nmcli connect can take ~30s) ----------

    def _wifi_join(self, ssid):
        """Picked a network in the wifinet picker. Secured + unsaved -> ask the catalog for
        the passphrase (its touch keyboard); otherwise connect straight away. The picker's
        stashed metadata answers secured/saved without another nmcli round-trip."""
        meta = (self._pick or {}).get("wifimeta") or {}
        secured, saved = meta.get(ssid, (False, False))
        self._close_picker()
        if secured and not saved:
            if self._on_text is None:
                self._toast_until = time.monotonic() + self.TOAST_S
                self._toast_msg = "Needs a password (no keyboard here)"
                self._play("error")
                return
            self._on_text("Password for %s" % ssid,
                          lambda pw: self._wifi_connect(ssid, pw) if pw else None)
        else:
            self._wifi_connect(ssid, None)

    def _wifi_connect(self, ssid, password):
        """Start the join on a background thread; the busy toast holds until _job_finish.
        One join at a time -- a second pick while connecting is refused with a toast."""
        if self._job is not None:
            self._toast_until = time.monotonic() + self.TOAST_S
            self._toast_msg = "Still connecting..."
            return
        res = {}

        def work():
            try:
                netops.connect(ssid, password)
                res["ok"] = True
            except netops.NetError as e:
                res["ok"] = False
                res["err"] = str(e)

        t = threading.Thread(target=work, daemon=True)
        t.start()
        self._job = {"t": t, "res": res, "ssid": ssid}
        self._toast_until = time.monotonic() + 120.0   # held open; _job_finish rewrites it
        self._toast_msg = "Connecting to %s..." % ssid
        self._play("select")

    def _job_finish(self, now):
        job, self._job = self._job, None
        res = job["res"]
        netops.invalidate()                  # status/IP rows re-read the new truth
        self._toast_until = now + self.TOAST_S
        if res.get("ok"):
            self._toast_msg = "Connected to %s" % job["ssid"]
            self._play("confirm")
        else:
            self._toast_msg = "Couldn't connect: %s" % (res.get("err") or "unknown")[:60]
            self._play("error")

    # ---------- picker (3rd level: shaders / video filters) ----------

    def open_picker(self, row):
        """Open the live file/list picker for a PICKER row. Enumerates the choices from the
        device now (choices.py), reuses self._sc (already paced via scroll_y), and saves the
        setting-list scroll so _close_picker can restore it."""
        if row.picker == "wifinet":
            try:
                leaves, meta = _wifi_choices()
            except netops.NetError:
                leaves, meta = [], {}
            self._pick = {
                "row": row, "current": None, "leaves": leaves, "grouped": False,
                "stack": [], "saved_offset": self._sc.offset, "wifimeta": meta,
            }
            self._push_pick_level(self._pick_root())
            return
        spec = _PICKERS.get(row.picker)
        if spec is None:
            return
        provider, grouped = spec
        if self._sys is None:
            self._sys = syscfg.SystemCfg(self._cfg_path)
        cur, _scope = model.effective(self._sys, row, self._row_system(row))
        self._pick = {
            "row": row,
            "current": cur,                 # the value to mark as selected
            "leaves": provider(),           # full flat list of Choice (enumerated from disk)
            "grouped": grouped,
            "stack": [],                    # [(title, items)]; item = ("leaf",Choice)|("group",name)
            "saved_offset": self._sc.offset,
        }
        self._push_pick_level(self._pick_root())

    def _pick_root(self):
        """The picker's top level: a 'None (off)' leaf, then either folder nodes (grouped source)
        or every choice (flat source)."""
        p = self._pick
        if p["row"].picker == "wifinet":
            items = [("leaf", c) for c in p["leaves"]]
            if not items:
                items = [("leaf", choices.Choice("", "No networks found", ""))]
            return ("WiFi networks", items)
        if p["row"].picker == "decktheme":
            # no synthetic off-leaf: 'Stock' (first in the source) IS the off state
            return (p["row"].label, [("leaf", c) for c in p["leaves"]])
        items = [("leaf", choices.Choice(choices.OFF_VALUE, "None (off)", ""))]
        if p["grouped"]:
            seen, groups = set(), []
            for c in p["leaves"]:
                if c.group not in seen:
                    seen.add(c.group)
                    groups.append(c.group)
            # 'General' (loose top-level presets) first, then folders alphabetically
            groups.sort(key=lambda g: (g != choices._GENERAL, g.lower()))
            items += [("group", g) for g in groups]
        else:
            items += [("leaf", c) for c in p["leaves"]]
        return (p["row"].label, items)

    def _enter_group(self, group):
        items = [("leaf", c) for c in self._pick["leaves"] if c.group == group]
        self._push_pick_level((group, items))

    def _push_pick_level(self, level):
        self._pick["stack"].append(level)
        self._sc.reset()

    def _pop_pick_level(self):
        self._pick["stack"].pop()
        self._sc.reset()

    def _pick_level(self):
        return self._pick["stack"][-1]

    def _pick_activate_at(self, y):
        item = self._item_at(y)
        if item is None:
            return
        if item[0] == "group":
            self._enter_group(item[1])
            self._play("select")
        else:
            self._apply_pick(item[1].value)

    def _apply_pick(self, value):
        """Write the picked value (EMU global.<key>) and pop back to the rows, where the row now
        shows it. Mirrors a tap's flash + honest 'applies next launch' toast."""
        row = self._pick["row"]
        if row.picker == "wifinet":
            if value:                        # "" = the 'No networks found' placeholder
                self._wifi_join(value)
            return
        system = self._row_system(row)
        try:
            if system:                           # this-system EMU write: divergence-only override
                model.set_scoped(self._sys, row, value, system, path=self._cfg_path)
            else:
                model.apply_value(row, value, path=self._cfg_path)
        except (OSError, ValueError, model.ApplyError):
            self._play("error")
            return
        self._sys.reload()
        self._cfg_mtime = self._safe_mtime()
        now = time.monotonic()
        self._flash[row.key] = now + self.FLASH_S
        self._toast_until = now + self.TOAST_S
        self._toast_msg = "Applies " + row.applies
        self._play("confirm")
        self._close_picker()

    def _close_picker(self):
        if self._pick is not None:
            self._sc.offset = self._pick["saved_offset"]   # restore the setting-list scroll
        self._pick = None

    def _pick_value_is_current(self, value):
        cur = self._pick["current"]
        if cur == value:
            return True
        return value == choices.OFF_VALUE and cur in ("none", "0", "false", "")

    # ---------- geometry ----------

    def _header_height(self):
        return max(34, int(self.rect.h * 0.12))

    def _back_commit_px(self):
        """Leftward travel (px) that commits a swipe-left = back. Mirrors the catalog's
        swipe-right-to-open threshold (W * 0.16) so enter and leave are symmetric."""
        return max(1, int(self.rect.w * self.BACK_SWIPE_FRAC))

    def _row_height(self):
        return max(58, int(self.rect.h * 0.16))

    def _footer_height(self, now):
        return (self._line_skip(self.size_footer) + 10) if now < self._toast_until else 0

    def _list_metrics(self, now):
        hh = self._header_height()
        list_y = self.rect.y + hh
        list_h = self.rect.h - hh - self._footer_height(now)
        return list_y, max(0, list_h)

    def _max_scroll(self):
        list_y, list_h = self._list_metrics(time.monotonic())
        total = len(self._items()) * self._row_height()
        return max(0.0, total - list_h)

    def _item_at(self, y):
        list_y, list_h = self._list_metrics(time.monotonic())
        if y < list_y or y >= list_y + list_h:
            return None
        idx = int((y - list_y + self.scroll_y) // self._row_height())
        items = self._items()
        if 0 <= idx < len(items):
            return items[idx]
        return None

    # ---------- drawing ----------

    def draw(self):
        if self._sys is None:
            self.on_show()
        cfg = self.cfg
        now = time.monotonic()
        self._fill_round_rect(self.rect, int(cfg.get("corner_radius", 0)), cfg["panel"])

        hh = self._header_height()
        picking = self._pick is not None
        if picking:
            header = "‹  " + self._pick_level()[0]
        elif self._cat is None:
            header = "SETTINGS"
        else:
            header = "‹  " + self._cat.label
        top_level = (self._cat is None and not picking)
        self._blit_text_c(header, self.rect.x + self.rect.w // 2, self.rect.y + hh // 2,
                          max(16, int(hh * (0.42 if top_level else 0.40))), cfg["text"])
        self._hsep(self.rect.x + 6, self.rect.y + hh - 1, self.rect.w - 12)

        list_y, list_h = self._list_metrics(now)
        if list_h <= 0:
            return
        row_h = self._row_height()
        items = self._items()
        first = max(0, int(self.scroll_y // row_h))
        last = min(len(items) - 1, int((self.scroll_y + list_h) // row_h))

        scrollbar_w = max(4, self.rect.w // 80)
        list_w = self.rect.w - scrollbar_w
        clip = sdl.Rect(self.rect.x, list_y, list_w, list_h)
        sdl.RenderSetClipRect(self.renderer, ctypes.byref(clip))
        for i in range(first, last + 1):
            top = list_y + int(i * row_h - self.scroll_y)
            rect = Rect(self.rect.x, top, list_w, int(row_h))
            if picking:
                self._draw_pick_row(items[i], rect)
            elif self._cat is None:
                self._draw_category_row(items[i], rect)
            elif items[i] is _SCOPE_ROW:
                self._draw_scope_row(rect)
            else:
                self._draw_setting_row(items[i], rect, now)
            sep_y = top + int(row_h) - 1
            if list_y <= sep_y < list_y + list_h:
                self._hsep(self.rect.x + 8, sep_y, list_w - 16)
        sdl.RenderSetClipRect(self.renderer, None)

        self._draw_scrollbar(list_y, list_h, len(items), row_h, scrollbar_w)

        if now < self._toast_until:
            self._draw_toast()

    def _draw_category_row(self, cat, rect):
        cfg = self.cfg
        pad = int(cfg.get("pad_inner", 10))
        ls_t = self._line_skip(self.size_title)
        ls_h = self._line_skip(self.size_footer)
        block_h = ls_t + (ls_h if cat.desc else 0)
        y = rect.y + max(2, (rect.h - block_h) // 2)
        text_x = rect.x + pad
        text_w = max(0, rect.w - 2 * pad)
        self._draw_split_line(cat.label, "›", self.size_title,
                              cfg["text"], cfg["text_dim"], text_x, y, text_w)
        if cat.desc:
            self._blit_text(cat.desc, self.size_footer, cfg["text_dim"],
                            text_x, y + ls_t, max_w=text_w)

    def _draw_pick_row(self, item, rect):
        """A picker row: a 'group' node (folder, drills in, shows ›) or a 'leaf' (a selectable
        choice). The current selection is shown by a tinted fill + accent label -- no glyph, so
        no risk of a missing-glyph box (the device font has no guaranteed checkmark)."""
        cfg = self.cfg
        pad = int(cfg.get("pad_inner", 10))
        text_x = rect.x + pad
        text_w = max(0, rect.w - 2 * pad)
        ls_t = self._line_skip(self.size_title)
        y = rect.y + max(2, (rect.h - ls_t) // 2)
        if item[0] == "group":
            group = item[1]
            cur = self._pick["current"]
            has_cur = cur is not None and any(
                c.group == group and c.value == cur for c in self._pick["leaves"])
            if has_cur:
                self._fill_row(rect, self._hot_bg)
            self._draw_split_line(group, "›", self.size_title,
                                  cfg["accent"] if has_cur else cfg["text"],
                                  cfg["accent"] if has_cur else cfg["text_dim"],
                                  text_x, y, text_w)
            return
        choice = item[1]
        is_cur = self._pick_value_is_current(choice.value)
        if is_cur:
            self._fill_row(rect, self._hot_bg)
        self._draw_split_line(choice.label, "", self.size_title,
                              cfg["accent"] if is_cur else cfg["text"], cfg["text_dim"],
                              text_x, y, text_w)
        if self._pick["row"].picker == "decktheme":
            self._draw_deck_swatch(choice.value, rect, pad)

    def _draw_deck_swatch(self, name, rect, pad):
        """Right-aligned palette preview on a decktheme picker row: the deck's bg / surface /
        accent / ink as four color chips, so a theme reads at a glance before picking it."""
        cache = self._pick.setdefault("swatch", {})
        cols = cache.get(name)
        if cols is None:
            cols = cache[name] = _tk.deck_swatch(name)
        ch = max(14, int(rect.h * 0.30))
        cw = ch
        gap = 4
        x = rect.x + rect.w - pad - len(cols) * (cw + gap) + gap
        y = rect.y + (rect.h - ch) // 2
        for c in cols:
            # hairline ring first so a chip matching the panel color stays visible
            ring = _mix(c, _tk.T["shade"], 0.45)
            sdl.SetRenderDrawColor(self.renderer, ring[0], ring[1], ring[2], 255)
            sdl.RenderFillRect(self.renderer, ctypes.byref(sdl.Rect(x - 1, y - 1, cw + 2, ch + 2)))
            sdl.SetRenderDrawColor(self.renderer, c[0], c[1], c[2], 255)
            sdl.RenderFillRect(self.renderer, ctypes.byref(sdl.Rect(x, y, cw, ch)))
            x += cw + gap

    def _draw_scope_row(self, rect):
        """The per-system scope toggle heading an EMU category: 'Apply to  This system (SNES)',
        value accented so it reads as the interactive control it is (tap flips it). A faint fill
        sets it apart from the setting rows below."""
        cfg = self.cfg
        pad = int(cfg.get("pad_inner", 10))
        self._fill_row(rect, self._track_fill)
        text_x = rect.x + pad
        text_w = max(0, rect.w - 2 * pad)
        ls_t = self._line_skip(self.size_title)
        y = rect.y + max(2, (rect.h - ls_t) // 2)
        self._draw_split_line("Apply to", self._scope_label(), self.size_title,
                              cfg["text"], cfg["accent"], text_x, y, text_w)

    def _draw_setting_row(self, row, rect, now):
        cfg = self.cfg
        pad = int(cfg.get("pad_inner", 10))
        hot = self._flash.get(row.key, 0) > now

        value, scope = model.effective(self._sys, row, self._row_system(row))
        sliding = self._slider is not None and self._slider[0].key == row.key
        if sliding:
            value, scope = self._slider[1], syscfg.OVERRIDE   # show the in-progress value, accented

        if row.kind == model.NSTEP:
            # a level-fill bar across the row -> it reads (and swipes) like a slide bar;
            # brighten while actively sliding or just-changed
            fw = 0
            if value is not None:
                try:
                    frac = (int(value) - row.nmin) / max(1, row.nmax - row.nmin)
                except ValueError:
                    frac = 0.0
                fw = int(rect.w * max(0.0, min(1.0, frac)))
            if fw > 0:
                tint = self._slider_active if (sliding or hot) else self._track_fill
                sdl.SetRenderDrawColor(self.renderer, tint[0], tint[1], tint[2], 255)
                sdl.RenderFillRect(self.renderer,
                                   ctypes.byref(sdl.Rect(rect.x, rect.y, fw, rect.h)))
        elif hot:
            sdl.SetRenderDrawColor(self.renderer, self._hot_bg[0], self._hot_bg[1],
                                   self._hot_bg[2], 255)
            sdl.RenderFillRect(self.renderer,
                               ctypes.byref(sdl.Rect(rect.x, rect.y, rect.w, rect.h)))

        armed = self._armed is not None and self._armed[0] == row.key
        if armed:
            self._fill_row(rect, self._hot_bg)
        disp = model.display_value(row, value)
        if row.kind == model.ACTION:
            disp = "tap again to confirm" if armed else "›"
        elif row.kind == model.PICKER and row.picker == "wifinet":
            disp = "›"
        elif (row.kind == model.NSTEP and value is not None) or \
                (row.kind == model.STEPPER and value in row.choices):
            disp = "‹ %s ›" % disp     # hints the -/+ zones (and that it's a slider)

        text_x = rect.x + pad
        text_w = max(0, rect.w - 2 * pad)
        ls_t = self._line_skip(self.size_title)
        ls_h = self._line_skip(self.size_footer)
        block_h = ls_t + (ls_h if row.help else 0)
        y = rect.y + max(2, (rect.h - block_h) // 2)

        is_set = value is not None
        val_color = cfg["accent"] if (hot or sliding or armed or scope == syscfg.OVERRIDE) else (
            cfg["text"] if is_set else cfg["text_dim"])
        # verified RA login reads green (checkmark); a failed/rejected login reads amber
        if row.kind == model.INFO and isinstance(disp, str):
            if disp.startswith("✓"):
                val_color = cfg.get("success", (120, 205, 130))
            elif "failed" in disp.lower():
                val_color = cfg.get("warn", (240, 200, 120))
        self._draw_split_line(row.label, disp, self.size_title,
                              cfg["text"], val_color, text_x, y, text_w)
        if row.help:
            self._blit_text(row.help, self.size_footer, cfg["text_dim"],
                            text_x, y + ls_t, max_w=text_w)

    def _fill_row(self, rect, color):
        sdl.SetRenderDrawColor(self.renderer, color[0], color[1], color[2], 255)
        sdl.RenderFillRect(self.renderer,
                           ctypes.byref(sdl.Rect(rect.x, rect.y, rect.w, rect.h)))

    def _draw_toast(self):
        cfg = self.cfg
        msg = self._toast_msg
        if not msg:                       # no class-set copy -> draw nothing, never guess a class
            return
        fh = self._line_skip(self.size_footer)
        y = self.rect.y + self.rect.h - fh - 4
        sdl.SetRenderDrawColor(self.renderer, self._toast_bg[0], self._toast_bg[1],
                               self._toast_bg[2], 255)
        band = sdl.Rect(self.rect.x, y - 4, self.rect.w, fh + 8)
        sdl.RenderFillRect(self.renderer, ctypes.byref(band))
        self._blit_text_c(msg, self.rect.x + self.rect.w // 2, y + fh // 2,
                          self.size_footer, cfg["text"])

    def _draw_scrollbar(self, list_y, list_h, n_rows, row_h, bar_w):
        if list_h <= 0 or n_rows <= 0:
            return
        content_h = n_rows * row_h
        if content_h <= list_h:
            return
        x = self.rect.x + self.rect.w - bar_w
        sdl.SetRenderDrawColor(self.renderer, *_tk.T["shade"], 60)
        track = sdl.Rect(x, list_y, bar_w, list_h)
        sdl.RenderFillRect(self.renderer, ctypes.byref(track))
        thumb_h = max(20, int(list_h * (list_h / content_h)))
        max_scroll = content_h - list_h
        t = self.scroll_y / max_scroll if max_scroll > 0 else 0
        thumb_y = list_y + int((list_h - thumb_h) * max(0.0, min(1.0, t)))
        accent = self.cfg["accent"]
        sdl.SetRenderDrawColor(self.renderer, accent[0], accent[1], accent[2], 220)
        thumb = sdl.Rect(x, thumb_y, bar_w, thumb_h)
        sdl.RenderFillRect(self.renderer, ctypes.byref(thumb))

    # ---------- render helpers (mirror achievements_view.py) ----------

    def _hsep(self, x, y, w):
        sdl.SetRenderDrawColor(self.renderer, *_tk.T["shade"], 90)
        b = sdl.Rect(x, y, w, 1)
        sdl.RenderFillRect(self.renderer, ctypes.byref(b))

    def _line_skip(self, size):
        font = self._font(size)
        if not font:
            return size
        return sdl.TTF_FontLineSkip(font) or sdl.TTF_FontHeight(font) or size

    def _render_text(self, text, size, color):
        if not text:
            return None
        key = (text, size, tuple(color))
        cached = self._text_tex.get(key)
        if cached is not None:
            self._text_tex.move_to_end(key)
            return cached
        font = self._font(size)
        if not font:
            return None
        surf = sdl.TTF_RenderUTF8_Blended(font, text.encode("utf-8"), _color(color))
        if not surf:
            return None
        try:
            tex = sdl.CreateTextureFromSurface(self.renderer, surf)
            if not tex:
                return None
            entry = (tex, surf.contents.w, surf.contents.h)
            self._text_tex[key] = entry
            while len(self._text_tex) > self.TEXT_CACHE_MAX:
                _, evicted = self._text_tex.popitem(last=False)
                sdl.DestroyTexture(evicted[0])
            return entry
        finally:
            sdl.FreeSurface(surf)

    def _blit_text(self, text, size, color, x, y, max_w=None):
        entry = self._render_text(text, size, color)
        if entry is None:
            return
        tex, w, h = entry
        if max_w is not None and max_w < w:
            src = sdl.Rect(0, 0, max_w, h)
            dst = sdl.Rect(x, y, max_w, h)
            sdl.RenderCopy(self.renderer, tex, ctypes.byref(src), ctypes.byref(dst))
        else:
            dst = sdl.Rect(x, y, w, h)
            sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))

    def _blit_text_c(self, text, cx, cy, size, color):
        entry = self._render_text(text, size, color)
        if entry is None:
            return
        tex, w, h = entry
        dst = sdl.Rect(cx - w // 2, cy - h // 2, w, h)
        sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))

    def _draw_split_line(self, left_text, right_text, size, left_color, right_color,
                         x, y, total_w):
        right_w = right_h = 0
        right_entry = None
        if right_text:
            right_entry = self._render_text(right_text, size, right_color)
            if right_entry:
                _, right_w, right_h = right_entry
        gap = max(8, size // 4) if right_w else 0
        left_max_w = max(0, total_w - right_w - gap)
        if left_text and left_max_w > 0:
            self._blit_text(left_text, size, left_color, x, y, max_w=left_max_w)
        if right_entry and right_w > 0:
            tex, _, _ = right_entry
            ry = y + (self._line_skip(size) - right_h) // 2
            dst = sdl.Rect(x + total_w - right_w, ry, right_w, right_h)
            sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))

    def _fill_round_rect(self, rect, radius, color):
        sdl.SetRenderDrawColor(self.renderer, color[0], color[1], color[2], 255)
        r = max(0, min(radius, rect.w // 2, rect.h // 2))
        if r <= 0:
            full = sdl.Rect(rect.x, rect.y, rect.w, rect.h)
            sdl.RenderFillRect(self.renderer, ctypes.byref(full))
            return
        x0, y0, w, h = rect.x, rect.y, rect.w, rect.h
        for sr in (
            sdl.Rect(x0 + r, y0, w - 2 * r, r),
            sdl.Rect(x0 + r, y0 + h - r, w - 2 * r, r),
            sdl.Rect(x0, y0 + r, w, h - 2 * r),
        ):
            sdl.RenderFillRect(self.renderer, ctypes.byref(sr))
        for yy in range(r):
            dy = r - yy - 0.5
            dx_sq = r * r - dy * dy
            if dx_sq <= 0:
                continue
            dx = int(dx_sq ** 0.5)
            if dx <= 0:
                continue
            xl = x0 + r - dx
            xr = x0 + w - r
            ty = y0 + yy
            by = y0 + h - 1 - yy
            for sr in (
                sdl.Rect(xl, ty, dx, 1),
                sdl.Rect(xr, ty, dx, 1),
                sdl.Rect(xl, by, dx, 1),
                sdl.Rect(xr, by, dx, 1),
            ):
                sdl.RenderFillRect(self.renderer, ctypes.byref(sr))