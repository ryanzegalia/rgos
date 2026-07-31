# DRAFT -- upstream issue for libretro/RetroArch (not yet filed)

> Prepared 2026-07-10 from the RG DS spike + source analysis. PATCH VERIFIED
> ON DEVICE 2026-07-10 evening: with all three fixes, DOSBox-Pure tracks
> drags 1:1 via RETRO_POINTER, consecutive gestures work, and no coordinate
> slams remain (verified with mid-gesture core-framebuffer screenshots).
> All bugs confirmed present on master (diff vs commit bdba046: zero diff).

**Title:** Wayland touch: pointer coordinates near the viewport center are
silently replaced by the mouse fallback, plus a ghost-finger slot bug and a
(0,0) sentinel that swallows legitimate touches (three bugs)

## Environment
- RetroArch 1.22.2 (also present on current master)
- Wayland (`input_driver = "wayland"`), wlroots compositor (Sway) on an
  aarch64 handheld (Anbernic RG DS, ROCKNIX); core: DOSBox-Pure with
  `dosbox_pure_mouse_input = "direct"` (RETRO_DEVICE_POINTER consumer)

## Symptoms
1. During a drag, the core's pointer tracks the finger 1:1 -- but the frames
   surrounding touch **down and up** intermittently report X at the far left
   edge (translated -0x7fff), slamming the core's cursor to the left border.
2. After the first desynced gesture, **all subsequent touches are ignored**.
   A POINTER-consuming core that probes multi-touch (e.g. DOSBox-Pure's
   touchpad mode) permanently sees a phantom second finger.

## Root causes (file:line on master)

### Bug A -- wl_touch_handle_down writes the wrong slot
`input/common/wayland_common.c` (~line 357): the handler searches for the
first **free** slot `i`, but then writes every field to
`active_touch_positions[wl->num_active_touches]` instead of
`active_touch_positions[i]`. Whenever the two indices diverge (possible as
soon as one up/cancel is missed or delivered out of order), an existing
active touch is clobbered: its original id is lost, its matching up event
never finds it, `num_active_touches` never returns to 0 -- a permanent ghost
finger. There is no config workaround (the touch-vmouse options are
udev-driver-only).

Suggested fix: write to slot `[i]`; treat a down for an id that is already
tracked as an in-place update instead of allocating a second entry; break
after the matching id in `wl_touch_handle_up`.

### Bug B -- (0,0) sentinel + stale coords of inactive slots
`input/drivers/wayland_input.c` (~line 120): `input_wl_touch_state` skips any
touch whose coordinates are exactly (0,0) ("desktop mouse events" shortcut) --
swallowing legitimate presses at the top-left pixel -- while `input_wl_poll`
copies x/y of **inactive** slots unconditionally (`wl_touch_handle_up` zeroes
the slot, so the release-adjacent frames translate zeroed coordinates;
x=0 translates to the leftmost pointer value, hence the left-edge slam).
Also `if (idx <= MAX_TOUCHES)` reads one past the `touches[MAX_TOUCHES]`
array.

Suggested fix: gate `input_wl_touch_state` on `touches[idx].active` instead
of the (0,0) coordinate check; only copy coordinates for active slots in
`input_wl_poll` (keep last coords on release so the PRESSED=0 frame does not
teleport the pointer); `idx < MAX_TOUCHES`.

### Bug C -- POINTER queries treat coordinate 0 as "no touch data" (the
### biggest one -- this alone makes touch unusable)
`input/drivers/wayland_input.c` `input_wl_state`, `RETRO_DEVICE_POINTER`
case (~line 322):

```c
int16_t touch_state = input_wl_touch_state(...);
/* Touch state is only reported if it is meaningful. */
if (touch_state)
   return touch_state;
/* Fall through to system pointer emulating max. 3 touches. */
```

`0` is a perfectly valid pointer coordinate -- it is the exact CENTER of the
viewport in libretro pointer space. Any touch whose translated X or Y lands
near a viewport midline returns 0 for that axis, fails the truthiness check,
and falls through to the seat-mouse fallback. On a touch-only device the
seat pointer never moves, so `wl->mouse.x/y` stay (0,0) and the confined
viewport translation reports `-0x7fff` -- the core sees the pointer slam to
the top-left edge whenever the finger crosses a midline (and constantly
while idle). Symptom in DOSBox-Pure direct mode: cursor teleports to the
top-left corner on taps at/near the screen center.

Suggested fix: dispatch on `wl->touches[idx].active` -- an active touch owns
the pointer and its state is returned unconditionally (0 included); only an
inactive slot falls through to the mouse emulation.

## Patch
A working patch with all three fixes (verified on device with DOSBox-Pure
touchpad + direct mouse modes: 1:1 drag tracking, clean consecutive
gestures, no coordinate slams) is attached:
`0100-wayland-touch-fixes.patch`. Happy to open a PR.
