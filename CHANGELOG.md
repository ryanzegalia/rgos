# Changelog

## 0.1.0-alpha (unreleased)

First public cut of the source. No image is published yet. This entry is what the firmware
contains relative to the stock ROCKNIX base it forks.

### The frontend

- Dual-screen frontend: a touch-first catalog on the bottom panel, artwork and now-playing on
  top. EmulationStation stays as the headless launch backend (patched to render nothing and
  idle at 30Hz instead of eating most of a core).
- Boot animation with a held reveal: home never lands on a cold grid or a "Loading..." -- the
  handoff frame holds until the library is actually warm.
- Per-emulator contextual settings, two levels deep, plus an in-game settings page reachable
  from Now Playing. Theme picker with live preview. Power holds the whole sleep story in one
  place -- both idle ladders (on battery and plugged in each get their own dim / screens-off /
  sleep timers), sleep-while-playing, the deep-park hour, and the sleep mode itself -- so you
  are never setting half of it under System and half of it under Power.
- Offline voice search over the library (on-device recognition, no cloud). A second tap on
  the mic cancels a listen mid-capture, dead air gives up after 4 seconds instead of the full
  window, and games added over Wireless Transfer are voice-findable right after the rescan.
- Per-system visual identity in the catalog (tinted type), themed quit/notification toasts,
  and a latency pass that moved every tap-path blocker off the render thread.

### The device

- Correct RG DS device tree applied at first boot -- kills the stock black-screen-on-first-boot.
- Quiet kernel boot (no console spam), deferred console takeover, kernel boot logo.
- Power: idle ladder (dim / display off / suspend, battery vs plugged), sleep-while-playing
  toggle, deep park (auto poweroff after N hours asleep), charging check-in blip. A closed
  console stays closed: a wake nobody asked for -- a charger plugged in, the blip's own
  timer -- leaves both panels dark until a real press, lid-open or touch lands, and deep park
  shuts down without the goodbye splash and sound it would otherwise play to an empty room.
- Audio self-heal for the muted-speaker route on boot and resume.
- Touch fixes deep enough to need a patched RetroArch (three Wayland touch bugs), a udev rule
  pinning the bottom panel to the right output, and a first-press hotkey fix.
- Capture path unmuted at boot: the codec powers up with its master capture volume at a hard
  digital mute and nothing in the stock chain fixes it -- the mic recorded pure silence.
  Found by an acoustic self-test (playing known audio out the speaker into the mic).
- Screenshot chord: hold FUNCTION and tap L2 anywhere in the frontend to grab both panels to
  /storage/screenshots, with an LED blip so you know it landed. Walk the UI, press it on
  every screen you want, pull the folder later.

### The apps

- Wireless Transfer: a web portal the device hosts -- ROM/save/BIOS drop with automatic
  placement, a ports installer, an art studio for your own box art, and one-button scraping.
- Wireless Transfer security fix: an upload could be written outside the games folder by
  anyone on the same network while the server was on. Uploads and port archives now stay in the
  games folder. Update if you installed an earlier copy; there is still no PIN, see
  `docs/KNOWN-ISSUES.md`.
- DS BIOS drops: the real ARM7/ARM9 pair is hash-checked and filed under the names DraStic
  wants, including when it arrives as bios7.bin / bios9.bin (the common melonDS/RetroArch
  names). DraStic runs on a built-in fallback without it, but I'd rather feed it the real pair
  when you have it.
- Pal Park: an on-device Pokemon bank. One vault across every save on the card, cross-game
  moves and loans, and a write-safety layer (snapshots, rollback, legality gate, integrity
  sentinel) so a power yank can't eat a save.
- Poketch: a live in-game Pokemon companion on the bottom screen. While a Pokemon game runs,
  the in-game deck grows an era-branded page (POKeDEX/POKeGEAR/POKeNAV/POKeTCH/C-GEAR) with
  the wild encounter's real stats (HP, IVs, hidden power, catch odds), your party, a trainer
  card, and an encounter log with shiny-chain counts. Reads the emulator's live RAM
  (RetroArch netcmds for GB/GBC/GBA, the DraStic memory gate for DS) -- read-only, no game
  modification, works with ROM hacks via a scanned per-ROM profile registry. Shiny and
  egg-ready alerts toast over the game (even DS games) with haptics. Mon sprites are
  extracted at runtime from YOUR OWN ROM (per-gamecode+crc cache, pure-Python LZ77 + 4bpp
  decode) -- nothing copyrighted ships, and ROM hacks show their own modified art. The era's
  device skin wraps the page and always follows the running game (no toggle to fall out of);
  all games get all features (skins are costumes, not capability tiers).
- Poketch touch conversion (gen 3): tap the game's OWN menus on the top screen and they play
  instantly -- battle menus, tap-anywhere to advance dialog, the start menu, and yes/no prompts
  (save / NPC questions / "use item?"). Each context fires only on the game's own "taking input
  now" signal read from live RAM (nothing hardcoded per game), so a stray tap can't mis-fire.
  Overworld menus select by writing the cursor byte the game's own handler reads + one A press
  (the only value ever written; never save state) -- instant and drop-proof. Multichoice menus
  and the bag/list screens are the next pass.
- Poketch border bar (gen 3): the game rides at the top of its screen and the freed strip
  under it becomes the deck's menu -- WILD/PARTY/CARD/LOG drawn with the game's OWN font and
  window frame, the red selection cursor tracking whatever the bottom deck shows (including
  its automatic jump to WILD when a battle starts). Tapping a tab on the TOP screen switches
  the bottom deck; every other top-screen tap still plays the game's own menus, with the
  touch map re-derived from the live viewport so nothing drifts. Out of battle, the deck's
  WILD view answers "what lives in this grass?" -- the current route's wild species, level
  ranges and real encounter odds, read from encounter tables discovered inside your own ROM
  (ROM hacks show their edited tables automatically). Battle state is now cross-checked
  against the game's own main-callback pointer, so the deck snaps back to the route view the
  moment a battle ends instead of lingering on the last wild card. The bar is also the deck's
  remote: any tap on it wakes an idle-dimmed bottom screen, a tap while the deck sits on some
  other page summons the companion page in one touch, and a pixel BACK cell to the right of
  LOG presses the game's B button -- one tap backs you out of whatever menu you're in.
- Poketch context truth: the route panel is ZONE-AWARE -- it reads the same metatile encounter
  field the game itself checks (grass, cave floors and surf water all count), from the correct
  tileset attribute pointer (a struct-offset fix -- it had been dereferencing the tileset's
  callback pointer and reading garbage, so grass detection was flaky). It no longer nags: the
  route's whole roster always shows, and standing in a habitat just DIALS DOWN to that one and
  marks it as where you're standing.
- Poketch AREA panel overhaul: the header is now the map's OWN name ("ROUTE 1"), read live from
  your ROM (hacks' renamed maps come through for free). Roaming a route shows the whole area
  roster -- every habitat (grass / surf / fishing / rock smash) it can produce; step onto grass
  or water and it focuses that habitat in detail. Each species carries a Pokedex marker (caught /
  seen / not-yet-seen) sitting just after its name, read from your save's dex flags, with a small
  legend keying the colors. In battle the wild mon's card carries a dex badge from those same
  flags: red NEW! if you've never seen it, amber UNCAUGHT if you've seen but not caught it. The
  trainer card shows money with the game's own Pokedollar glyph, and trainer battles follow the
  enemy mon that's actually out (its real party index), exact even after a mid-battle switch.
  Trainer battles now show the whole enemy team live -- icons, levels, KOs -- with the full
  stat card following the mon that's actually out, not just the first party slot.
- Poketch encounter LOG now persists per ROM: the encounter/shiny journal is written to disk
  keyed by the ROM's crc and reloaded when you relaunch the game or restart the frontend, so
  it's a durable record instead of a session scratchpad (the WILD-page rate counters stay
  session-scoped). Log rows show a compact relative time that scales past minutes to hours
  and days now that entries can be old.
- Poketch MAP page (gen 3 FR/LG): a fifth deck tab renders a minimap of the map you're standing
  in with your position as a blinking marker. It now renders the REAL game tiles: on first view
  of a map the deck decodes that map's own tilesets out of the ROM (the same LZ77 + 4bpp +
  palette machinery that extracts the sprites), composites the whole map to a cached PNG, and
  draws it -- so it looks like the game, not colored blocks. The decode runs once per map in the
  background ("Building map..." shows meanwhile), is cached to disk so it's instant forever
  after, and falls back to a fast collision block-map (walls/paths/grass/water) while it builds
  or on games without the tileset chase. Nothing copyrighted ships -- the tiles come from your
  own ROM at runtime. Alongside it: the session/encounter strip now only appears on the WILD
  page (every other view gets that space back as body room), and the CARD view's SAVE button
  sits clear of the panel frame.
- Poketch MAP page is now a NAVIGABLE map (gen 3 FR/LG). The fit-to-panel minimap became a
  maps-style surface you can drive: drag to pan, ZOOM +/- and double-tap to zoom, a FIT button
  to frame the whole map and a LOCATE button that jumps to and follows your position, a FOLLOW
  toggle (recenter on you as you walk vs. free-roam), and a PIXEL/BLOCK mode toggle that swaps
  between the real game tiles and the collision map (walls/paths/grass/water with a legend) as
  a first-class choice instead of just a fallback. Panning owns the whole gesture, so a drag
  moves the map instead of flipping deck pages. First-map bakes are much faster too: the deck
  now reads the ROM file straight off the card (crc-checked so it can never bake the wrong
  game) instead of streaming it over the emulator's slow debug channel -- a big route drops
  from ~26s to a few seconds.
- Poketch SAVE button (gen 3, FR/LG): the trainer-card view grows a SAVE button that plays the
  game's OWN save flow for you -- opens the start menu, picks SAVE off the game's live menu
  order, answers "Would you like to save?" (and the "okay to overwrite it?" confirm when the
  game raises it) with YES, and reports completion. Every step waits for the game's own
  "this menu takes input now" signal and the whole sequence backs out with a B if anything
  unexpected appears -- it cannot fire in battle and a failed step never leaves a menu
  half-open. This is the deck's ONLY game-writing action and it runs strictly from a user tap.
- Poketch MAP overlay markers are now the game's OWN overworld sprites (gen 3 FR/LG), not
  colored boxes: a real Poke Ball for a ground item, each trainer drawn as their actual
  overworld graphic, and the cut tree / rock / boulder for HM spots. They're pulled from your
  ROM at runtime (uncompressed object graphics, decoded 4bpp + palette, transparent) and cached
  once per graphic -- nothing copyrighted ships. A beaten trainer / collected item dims. Hidden
  (buried) items and warps have no in-game sprite, so they keep a small marker. Also new: an HMS
  toggle chip that draws the HM field objects (Cut / Rock Smash / Strength).
- Poketch MAP overlays (gen 3 FR/LG): the map now shows what's ON it, read from the map's own
  event tables in the ROM and kept live from your save. TRAINERS (red, greyed once you've beaten
  them), ITEMS (gold -- both hidden items AND the visible Poke Balls on the ground, greyed once
  picked up), and WARPS, each a toggle chip on the map toolbar. Beaten/collected state comes from
  the same save flags the Pokedex already reads, so it updates as you play.
- Poketch MAP toolbar is now drawn in the game's OWN menu frame + font with the red FRLG menu
  cursor, as a single menu box (the earlier per-button frames collided at their corners). And the
  deck's bottom tab row is GONE -- view switching lives on the top-screen border nav, so every
  deck page reclaims that row (the map is taller). While the MAP page is open the deck also polls
  faster so your position marker tracks smoothly as you walk.
- Poketch deck now FOLLOWS the game (contextual auto-view): a wild battle jumps the deck to the
  WILD card, a trainer battle to the enemy TEAM card, and when the battle ends the deck hands
  back to the view you were resting on -- so it moves with the game instead of sitting still. It
  is edge-triggered on the situation, so a manual pick mid-battle is respected, and it is no
  longer switched off permanently the first time you tap a tab.
- Poketch MAP: hidden items now render HOLLOW to tell them apart from the visible Poke Balls on
  the ground -- a buried item is invisible in-game, so a solid marker looked like a ball that
  wasn't there.
- Poketch AREA accordion + fishing rods: the route roster is now an accordion -- one header
  row per habitat with a species count, collapsed by default so a busy map reads at a glance.
  Fishing splits into its real three rod tiers (OLD 70/30, GOOD 60/20/20, SUPER 40/40/15/4/1
  -- each rod is its own 100% machine, never summed across), so "what can THIS rod catch?"
  finally has an answer. Tap a header to unfold it; the habitat you're physically standing in
  and single-habitat maps start unfolded. Unfolding a section that would open past the fold
  auto-scrolls it into view, and the AREA and LOG lists both flick-scroll (same kinetic
  physics as the game grid) with a scrollbar that only appears on overflow. The LOG view now
  keeps the whole session (60 encounters) reachable instead of the last handful.
- DOS surface: keyboard, trackpad, or combined modes on the bottom screen, per-game hotkey
  strips for 3,500+ known games, and key icons extracted on-device from your own game files.
  Weapon keys wear that game's own weapon art with the number as a corner badge. The click
  buttons sit on the pad edge your clicking thumb reaches, and the bottom screen stays lit
  while it's acting as the controller rather than dimming out under your thumb.
- Offline RetroAchievements proxy, pre-seeded so unlocks work with no internet on first boot
  and sync later.
- PortMaster integrated first-class into the dual-screen catalog: ports launch from the
  library, reveal on the top screen whatever their window is, and quit clean. 23 ports
  verified on the hardware; the Wireless Transfer portal auto-installs the recipes (file
  verification, archive extraction, on-device asset builds). See docs/PORTS.md.

### The data

- Catalog metadata (series, ratings, achievement guides, cheats, speedrun times) built offline
  by a metadata pipeline and shipped to the device as a single nightly-exported file, with a
  fail-closed quality gate -- a bad pipeline run can never corrupt the device's copy.
- Save and save-state sync across devices over a Syncthing mesh, with format conversion where
  emulators disagree about save layouts.
- Curated, fixed emulator cores. Save-state portability across devices and updates is the
  point; core choice is traded away for it.
### Getting the repo ready to be read (2026-08-03)

No firmware behaviour changed here. This is the pass that made the repo honest enough to hand
to a stranger, done before anything was published rather than after someone found it.

- **Provenance, properly.** The bottom-screen frontend is a fork of
  [lowerdeck](https://github.com/bulzipke/lowerdeck) by bulzipke (GPL-2.0) -- now stated at the
  top of `storage/lowerdeck/README.md` and credited with a URL in `ATTRIBUTIONS.md`, where it
  previously had neither. That README was upstream's, describing hardware RGOS does not support
  and a layout it does not have; it is rewritten to say what the fork actually changed.
- **The two committed binaries are now credited.** `storage/bootanim/bootanim` is the prebuilt
  player from [banim](https://github.com/shim80/banim) by shim80 (**GPL-3.0**), and
  `libpixbufloader-bmp.so` is the stock gdk-pixbuf 2.42.10 BMP loader (**LGPL-2.1-or-later**).
  Both shipped uncredited before. Also recorded: the boot jingle and animation are **original**
  -- "DSi-style" is the feel, not the source, and no Nintendo audio is involved.
- Missing credits added: pret/pokeemerald and pret/pokeruby (only pokefirered was listed),
  No-Intro / Redump via Retool, and a pointer to the per-logo Wikimedia credits.
- Copyright lines added to both `LICENSE` files, which carried none. lowerdeck's also records
  that upstream portions remain upstream's.
- **A disclosure about how this is built**, in `README.md`. It was one sentence; it now says
  plainly that a large share of the code and most of the docs were written with AI assistance,
  what was mine (design calls, and all the on-device testing), and what my actual background is.
- Claims reconciled with the code: ports are 9-of-23 installable by file-drop, not "most";
  Majora's Mask has no portal recipe despite the table saying so; voice search's 86.9% is a
  matcher-level number and still owes a live mic test; the on-device setup wizard is designed
  and **not built**, which matters because it is the documented fallback for Firefox, Safari and
  every phone browser; `KNOWN-ISSUES.md` no longer contradicts itself about the Poketch map.
- `docs/KNOWN-ISSUES.md` gained the one that was missing: **Wireless Transfer has no
  authentication** -- while it runs, anyone on the network can read and write the card.
- **Fixed: `061-retroarch-touchfix.sh` never reached the device.** It sat in a stray
  `.config/autostart` copy under `storage/`, which `provision-rgds.sh` does not read; only
  `storage/autostart/` is deployed. Moved there, stray copy dropped. The touchfix had been
  silently absent from every provisioned card.
- 34 files removed: a scraped forum thread, an internal work log that leaked build-rig details,
  eight superseded DOS icon extractors, a byte-identical duplicate of the shipped voice index,
  and nine collection logos that were the wrong franchise, broken, or vetoed-but-shipped.
- `tools/` documented for the first time (`tools/README.md`) -- 20 scripts that a reader had no
  way to tell apart from abandoned ones.

### Code that only existed on my device (2026-08-04)

- **`sleep-while-playing` was documented here and implemented nowhere in this repo.** The
  in-game idle-suspend it describes needs an "activity clock" -- a watcher on every input node
  that bumps `/run/last-input`, because a running game grabs the physical pad and gptokeyb
  re-emits on its own uinput node. That code was written on 2026-07-12, lives in `pwrkeyd.py`,
  and had never been committed. Nine files were in that state; all nine are now in.
- The others: the L2-SEGV EGL-wedge detector and governor-restore backstop in `fe-watchdog.sh`
  and `killgame.sh` (2026-07-07), the HiFi-profile / 44100 Hz rate-pinning rework in
  `rgds-audio-fix.py` (2026-07-11), the sleep-presentation states in `glowd.py` (2026-07-12),
  and smaller fixes in `osd_toast.py`, `ra_engine.py`, `relaunch-catalog.sh` and
  `start_drastic_patched.sh`. +309 lines.
- Found by hashing every tracked file against the live device instead of reading the repo alone.
  Every previous pass checked the docs against the repo, so a feature documented here and
  written only on the handheld was invisible to all of them. 9 files had drifted this way;
  14 more differ the other way round (repo newer), which is just a device pending a re-provision.
- **A second sweep found four more, in the blind spot of the first.** The first sweep compared
  files that keep their name from repo to device. Anything `provision-rgds.sh` copies to a
  *renamed* destination was skipped, and that is where the rest was hiding:
  `screen-swap-patch.sh` had lost the instant-OSD push (2026-07-11) -- wrapper functions that
  shadow `/usr/bin/volume` and `/usr/bin/brightness` so the pill appears the moment the key
  lands instead of on the catalog's ~3Hz poll -- along with the OSD popup re-routing that stops
  the popups stacking down the screen. Both live in `osd-push.snippet` and `osd-notify.sh`,
  which existed **only** on the device and are now tracked and provisioned. `20-diiessaye-theme.sh`
  had `max_render_time off` where the device (and the sway config this very script writes) had
  `8`. `fe-watchdog.service` had lost its `[Install]` section.

### Three scripts a clean clone was missing, and one it should not have deleted (2026-08-04)

- **Fixed: `power-profiles.sh` and `restore-topscreen.sh` were referenced but never committed.**
  `058-power-tier0.sh` appends a line sourcing `power-profiles.sh` into the shell profile, so a
  clean install produced a login-time error and no per-system CPU frequency brackets at all.
  `fe-watchdog.sh` calls `restore-topscreen.sh` to re-tile the top screen after a game quits --
  the device-wide primitive every launcher cleanup routes through. Both existed only on my
  handheld.
- **Fixed: `dsi2_app.py` was deleted as an orphan while it was in active use.** It reads the sway
  tree and reports which window owns the top screen; `fe-watchdog.sh` uses it for the "no game
  running means the top screen must be the menu" invariant. It looked orphaned because the
  *repo's* copy of `fe-watchdog.sh` was the stale one -- the reference only exists in the device
  copy, which was not pulled in until later the same day. Without it that check reads an empty
  string, decides the invariant is violated, and re-tiles on every pass. The drift is what made a
  live file look dead.
- **`docs/source-vs-dropin.md` now states what this repo does not ship** -- the generated art, the
  DOS hotkey strips, the patched RetroArch binary, and `genome.tsv`, which comes from a separate
  project of mine and cannot be produced from this one. That last is the biggest difference
  between what my device does and what a clone does, and it was not written down anywhere.

### A clean clone could not have provisioned a working device (2026-08-04)

- **Fixed: nothing in the repo carried an execute bit.** Of 521 tracked files under `storage/`
  and `image/`, git recorded exactly **one** as executable -- and it was a shared library, which
  does not need it. 60 files that do need it (every autostart script, the whole bring-up chain,
  the systemd-sleep hooks, and the `bootanim` binary) were recorded 0644. Found by actually
  running `deploy.sh` from a Windows checkout for the first time: a filesystem with no POSIX
  permission bits materialises the whole tree as 0644, `provision-rgds.sh` copies that faithfully
  onto the device with `cp -a`, and `bootanim.service` died with status 126 (found, not
  executable) on the next boot. The modes are now recorded in git, and `provision-rgds.sh`
  re-asserts them on every run -- anything with a shebang or an ELF header gets `+x` -- so a
  deploy from a machine that cannot represent the bit still lands a bootable device.
- Most of the tree had been surviving this by accident: units invoke their scripts as
  `sh <file>` or `python3 <file>`, which ignores the bit entirely. Only what systemd `exec`s
  directly actually broke. The sleep hooks are the quiet case -- systemd skips a non-executable
  hook **silently**, so that one would not have announced itself at all.

### The bring-up chain, tracked at last (2026-08-04)

- **The pieces that stand the frontend up are now in the repo.** `sway.service` and
  `essway.service` turned out to be stock ROCKNIX units that ship with the base distro -- RGOS
  never needed to carry them. What it *does* carry, and what was missing, is the one-line drop-in
  that repoints essway at RGOS's own launcher, that launcher, and the compositor config:
  `image/systemd/essway.service.d/override.conf`, `storage/lowerdeck/start_es_shim.sh`, and
  `storage/.config/sway/config`. The sway config is the two-screen contract itself -- which
  `app_id` lands on DSI-1 versus DSI-2, the Goodix touch-to-output mapping, `max_render_time 8`.
  Nothing deployed `storage/.config/` at all, so `provision-rgds.sh` now lays the sway config too.
  `docs/source-vs-dropin.md` walks the whole boot chain.
- **The WirePlumber drop-ins are tracked and laid too, and one of them was never tracked at
  all.** The repo's copy of `99-rgds-no-volume-restore.conf` was a superseded draft; the device
  has been running a later revision since 2026-07-11 -- the one that fixes the volume model, so
  streams stay at 1.0 and the sink is the single level control (defaulting *both* low is what
  made the device silent once). `95-rgds-never-suspend.conf` was live on the device and in no
  commit at all. Both pulled from the device; the provision step, which never copied
  `storage/.config/` at all, now lays them.
- Header-vs-behaviour drift swept across all 177 tracked modules. `palpark_view.py` still
  described itself as "slice 1, READ-ONLY browse" with the send flow as future work, while
  `_begin_send()` / `_emit_send()` / `_tap_send()` have been live for a while; rewritten.
