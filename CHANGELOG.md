# Changelog

## 0.1.0-alpha (unreleased)

First public cut of the source. No image is published yet. This entry is the honest summary of
what the firmware contains relative to the stock ROCKNIX base it forks.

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