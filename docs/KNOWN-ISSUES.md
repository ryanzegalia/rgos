# Known issues

Kept current. If you hit something that isn't here, open an issue.

## From a clean clone

- **The library metadata (`genome.tsv`) is not in this repo and cannot be generated from it.** It
  comes out of a separate metadata project of mine. Provisioning a device without it gives you a
  catalog that browses and launches fine, but the franchise collections and the per-system visual
  identity are the parts that thin out. This is the single biggest gap between what my device
  does and what a clone does, and it is the honest reason a screenshot here may not match yours.
- Several other read-at-runtime files are generated or built rather than tracked (system logo art,
  the DOS hotkey strips, the patched RetroArch binary). Each degrades gracefully rather than
  failing, and `docs/source-vs-dropin.md` lists what they are and how to produce them.

## Boot / firmware

- On a cold boot the catalog can crash and relaunch up to twice before it sticks (an EGL init
  race). The watchdog self-heals it, but a bad boot can cost ~70 seconds. Root cause still open.
- The first ~2 seconds after power-on are a black screen. The fix is a U-Boot splash, deferred on
  purpose: a bad bootloader flash bricks the device until reflash, so it waits until it can be
  tested safely.
- The boot-to-frontend handoff wallpaper is a plain white frame. The image loader this ROCKNIX
  base ships can't decode the intended frame; the real fix is baking the right loader into the
  image.

## Audio

- The speakers can come up muted after boot or resume -- the system thinks it has sound but
  doesn't. A self-heal hook re-routes it automatically within a few seconds; the real fix is a
  kernel amplifier change and is an image-bake item.

## Emulation

- 32-bit cores are disabled in the current image, which blocks box86-based ports. The 32-bit
  half of the build isn't wired into the image build yet.
- PSP save STATES don't sync across devices yet (the state path the shipped PPSSPP build reads
  is still unconfirmed). PSP saves themselves sync fine.
- DS firmware (nds_firmware.bin) is deliberately refused. I suspect a real firmware dump
  carries the donor console's touchscreen calibration, which would throw the stylus off, so
  the portal takes only the ARM7/ARM9 BIOS pair and lets DraStic use its own firmware defaults.

## Ports

- Papers, Please crashes in its runtime's keyboard layer on this base (data and recipe are
  correct; needs a runtime fix upstream).
- Morrowind (OpenMW) needs desktop OpenGL this device's GPU driver doesn't provide.

## Frontend

- The on-device game count can read one high (it counts the list header; cosmetic).
- The screenshot chord captures the compositor, so it gets any frontend screen but NOT a live
  emulator frame -- a running game scans out directly and comes back black. Use RetroArch's
  own screenshot hotkey for in-game shots.
- Poketch: gen 1/2 (GB/GBC) games are not decoded yet (profiles pending); the page only
  appears once live reads succeed, so on those games it simply doesn't show. Gen 3 games
  need the save loaded (CONTINUE) before data appears; decomp-rebuild hacks (Radical Red,
  Unbound) currently show UNVERIFIED and may read wrong until per-hack profiles land.
- Poketch touch conversion is gen 3 only. Armed: battle menus, dialog, start menu, yes/no
  (FireRed/LeafGreen). Multichoice + list screens (bag/party/PC) are not armed yet; Emerald's
  start menu uses a different input path and stays inactive -- which also keeps the deck's
  SAVE button (it drives the start menu) FR/LG-only for now.
- Poketch dialog tap-to-advance does not fire on the battle INTRO message ("Wild X appeared!"
  with the bounce arrow) -- that wait sits outside the sTextPrinters button-wait states the
  detector reads, so a tap there does nothing and a real A press is needed. Seen live
  2026-07-18 (the earlier "battle text auto-advances" note only covers part of battle text).
  Fix path: find the wait the battle intro actually uses and gate on it.
- Poketch border bar: arms per LAUNCH (the viewport is injected when the game starts), so
  flipping the border flag mid-game does nothing until the next launch -- by design, the
  touch map and the on-screen rect must always agree. The AREA (route encounters) panel
  needs the ROM's skin-cache extraction to have run once for that ROM (one-time, on-device);
  without it the deck just says there's nothing to show. Ruby/Sapphire have no symbol build,
  so their battle-end cross-check falls back to the old flags (worst case: the WILD card
  lingers a poll tick or two after a battle there).
- Poketch encounter-zone awareness (the "you're standing in grass" dial-down) is FireRed/
  LeafGreen only -- their metatile attributes carry an encounter-type field; Emerald's don't,
  so Emerald shows the full route roster everywhere. The map-name header and Pokedex markers
  are likewise FR/LG for now (Emerald map names use a different table). The MAP page rides
  the same chase, so it's FR/LG only too (other games say "no map data"), and its grass/water
  coloring shares the FR/LG limit -- collision would work everywhere once Emerald gets a
  layout chase of its own.
- Poketch AREA is an accordion (collapsed headers per habitat, fishing split per rod) and the
  AREA/LOG lists kinetic-scroll on a vertical drag. PARTY/TRAINER never overflow so they don't
  scroll. Accordion expand state resets when you change maps (by design).
- Poketch MAP page is navigable (drag-pan / zoom / FOLLOW / PIXEL-BLOCK toggle) but pinch-to-
  zoom (two-finger) is not wired yet -- zoom is via the ZOOM +/- buttons and double-tap. The
  fast ROM-file bake needs RetroArch's content-history to resolve the running ROM's path; if
  that lookup misses it silently falls back to the slower netcmd read (correct, just slower).
  Because a drag on the map owns the whole gesture, you leave the MAP page by swiping on the
  tab row / header rather than across the map itself.
- Poketch MAP overlays (trainers / items / HM objects / warps) are FR/LG only. The markers are
  now the game's OWN overworld sprites (item ball, trainer graphic, Cut / Rock Smash / Strength
  objects), decoded from your ROM and cached per graphicsId; a hidden (buried) item and a warp
  have no in-game object sprite, so they keep a small colored marker (hidden = hollow, since it
  is invisible in-game). A sprite draws only once its one-time bake finishes (a background
  decode off the poll thread); until then, or if the bake fails, that marker falls back to the
  colored box. A trainer's beaten-state only resolves when its script starts with a trainerbattle
  command (the common case; others show neutral). Item markers show location + collected-state
  but not the item's NAME yet (that needs a per-ball giveitem script parse). Surf / Waterfall
  TILES are captured but not drawn yet (only the HM field OBJECTS are). With the bottom deck tab
  strip removed, switching deck views is done ONLY from the top-screen border nav -- if the border
  isn't armed (a game launched before the border viewport), the deck opens on its last view until
  the border comes up.
- Poketch contextual auto-view (the deck following battle/overworld context) is live but its
  BATTLE paths (wild -> WILD, trainer -> enemy CARD) have only been exercised in the selftest, not
  yet in a live on-device battle (the test save sits at low HP, so battles weren't driven). The
  overworld resting behavior and manual-pick handling are device-verified.
- Poketch encounter LOG is keyed by ROM crc, so it's shared across saves of the same ROM (two
  save files on one cartridge accumulate into one journal). Fine for the single-save common
  case; per-save split isn't wired. The MAP page is FR/LG only (rides the same layout chase as
  encounter-zone detection); other gen 3 games and gen 1/2 show "no map data".
- Poketch MAP real-tile render: the first time you open MAP on a given map it shows "Building
  map..." (block-map) for a while. When the fast ROM-file path can't resolve the running ROM
  (see above) the tileset decode falls back to reading over RetroArch netcmds at ~1KB/chunk, and
  a large map (Route 1 is 384x1280) then takes ~25-30s to bake. One-time per map (cached to
  /storage/poketch/maps/<crc>/), instant after. Baked PNGs are crc-keyed, so they're shared
  across saves of one ROM.
- GBA overlay + shader don't honour the deck's "none" setting. `system.cfg` has
  `gba.overlayset=none` / `gba.shaderset=none`, but the live RetroArch config still runs
  `input_overlay=.../gba/gba-shell.cfg` (the letterbox border that won't turn off) and
  `video_shader=handheld/lcd-grid-v2-gba-color.glslp` (the scanlines seen with "no shader").
  The "none" path isn't clearing the live `input_overlay`/`video_shader` -- trace where they're
  set (main retroarch.cfg default / core override / setsettings) and make "none" actually clear
  them. This is the doorway to the display-takeover work (owning the letterbox border ourselves).
- In DOS pad mode the core's cursor can visually park in the top-left after you lift your
  finger. Cosmetic -- pad mode moves by relative deltas, so tracking is unaffected.

## Wireless Transfer (dlplay)

- **The transfer server has no authentication.** It binds `0.0.0.0` (`dlplay/server.py`), so
  while it is running, anyone on the same network can browse your games and saves, upload new
  ones, replace the ones you have, and change the scraper settings. A port they upload is a
  program, and it runs with full rights when you start it. There is no PIN and no pairing step
  -- an optional first-connect PIN is on the roadmap and is not in this version. It is not
  exposed beyond the LAN and it idles itself out, but treat it as "on means open": run it on a
  network you trust, and close it when you're done. (Scraper credentials specifically are handled properly -- the
  API only ever reports whether they're configured, never reads a password back.)
- **Copies of this repo from before this fix are worse than that.** While the server was
  running, someone on the same network could write files outside the games folder, which is as
  good as full control of the device. Fixed here: uploads and port archives now stay in the
  games folder. If you installed an earlier copy, update it, and keep Wireless Transfer off
  until you have.
