# Roadmap

What's done, what's in flight, and what still blocks a public image. This is the working
punch list, not marketing -- dates are when something actually shipped to my device.

## Blocking the first public image

These have to land before I'll hand anyone an image:

- [ ] **The product bake.** Today the frontend and most apps live in `/storage` and get laid
      down by the provision script. The public image bakes them in as real packages
      (frontend, boot animation, autostart wiring, curated configs). The current release
      candidate proves the image pipeline; the bake is the remaining half.
- [ ] **Boot partition sizing.** Stock's boot partition is 2GB and already 83% full. The first
      public image has to grow it (likely 4GB) so a future system update can never outgrow it
      and force everyone to reflash. Must be right the first time.
- [ ] **Kernel audio fix.** The muted-speaker-after-boot/resume bug is root-caused; today's
      fix is a self-heal hook, the real fix is a kernel amplifier change in the bake.
- [ ] **32-bit cores.** The image build only runs the 64-bit pass right now, so box86-based
      ports are off. Needs the two-pass build wired in -- a long from-scratch toolchain build
      that gets its own de-risking session.
- [ ] **Flash test.** The seeded release candidate still needs a full flash onto a real card
      and a boot-verify sweep. I have not flashed my own image yet; that's the next milestone.
- [ ] **The updater.** Design is locked (three tiers: menu software updates with no reboot,
      system updates with a reboot, reflash only for structural changes; user data never
      touched). Nothing is built. Includes picking where the update channel is hosted.
- [ ] **ScreenScraper credentials.** Scraping currently runs with dev credentials that cannot
      ship. RGOS needs its own registered developer ID before any release.
- [ ] **Image + OS-list hosting.** `rgos-channels.json` ships placeholder URLs and zeroed
      hashes on purpose; a release fills them in and hosts the image somewhere real.
- [ ] **Tests that cover more than the easy parts.** Be clear about what today's suite is: 4
      files against 4 of the 84 modules under `storage/lowerdeck` -- the config parser, the
      settings model, the picker and the choice list. All pure logic, all off-device, and it
      runs in under a second because none of it touches a panel, an input device or a running
      emulator. That is worth having and it is nowhere near a release gate. What's missing is
      the layer that can actually break a user's device: the launch path, the input stack, the
      save-mesh write path. Some of that needs a device in the loop and a harness that doesn't
      exist yet.
- [ ] **A full-pass manual test sweep** plus a settings audit, once the above land.

## In progress

**Catalog / frontend**
- Collections: the design problem (how curated collections coexist with the lane model) is
  identified but not solved.
- Per-game long-press menu (favorites, hide, per-game overrides) -- stubs exist, no feature.
- Render-on-demand: the menu still paints at full rate when nothing animates; the real
  CPU/battery fix over today's clock-cap workaround.
- A visual-debt pass on the activity rows and lane cards is pending a design decision.

**Settings**
- Updates / Backup category is not built at all (waits on the updater).
- Bluetooth pairing UI (service and agent exist, no UI).
- Per-core advanced settings (N64 alone has ~15 options) -- much later.
- NEW: a contextual pass -- show settings based on what state the console is in (in-game vs
  menu, charging vs battery, online vs not) instead of showing everything all the time.
  Today's routing is per-emulator only; this is a fresh design axis.

**Pal Park**
- Everything is engine-complete and device-verified against sandbox saves. The remaining
  milestone is graduation: the first write against a real save, which I'm gating deliberately.
- Smaller: a recovery web page for suitcase restores, write-off/dissolve surfaces in the deck
  UI, a couple of format-sniffing edge cases.

**Poketch (live in-game companion)**
- Shipped 2026-07-16: reader layer (RetroArch netcmds + DraStic gate), gen 3/4/5 decoders
  (encryption/shuffle/checksum), per-ROM profile registry with a scanner that mapped all 31
  Pokemon ROMs on the card (hacks resolve to base-game profiles + live sanity probe), the
  in-game deck page (WILD/PARTY/TRAINER/LOG), shiny/egg/repel alerts, and a `dev-launch`
  remote-QA command. Device-verified live against the real White 2 save (party, nicknames,
  coords, repel decoded from DraStic RAM).
- Touch conversion (tap the game's OWN menus on the top screen, driven from live RAM): P0 infra,
  P1 battle menus, P2 dialog tap-to-advance, P3 start menu + YES/NO are live + device-verified
  on gen 3 (real-finger). Menus select by WRITING the cursor byte the game's own A-handler reads
  + one A -- instant and drop-proof (the only value ever written; never save state). Each context
  fires only on the game's own "taking input now" signal, so a stray tap never mis-fires.
  Remaining: multichoice (built, awaiting the gTasks task-func gate), P4 list menus (bag/mart/dex,
  then party/PC), Emerald's start menu.
- Border bar shipped 2026-07-18 (the DISPLAY-takeover pillar): the game top-anchors at full
  width and the freed bottom strip becomes the deck's menu, drawn with the game's own font +
  window frame on a wlr-layer-shell surface. Tab taps on the TOP screen switch the bottom deck;
  the cursor follows the deck both ways (poller-owned daemon lifecycle + JSON control). The
  touch letterbox re-derives from the live viewport marker, so game-menu taps keep landing.
  Out of battle the WILD view shows the current route's wild table (species/levels/odds) from
  encounter data discovered structurally in the user's own ROM; battle state is cross-checked
  against gMain.callback2 so the deck never lingers on a stale encounter. The skin now always
  follows the running game (manual toggle removed). Device-verified end to end (nav taps,
  battle taps under the new map, Route 1 odds against canon). Same-day follow-up: the bar
  doubles as the deck's remote -- taps wake the idle-dimmed bottom screen, summon the
  companion page from any other deck page, and a pixel BACK cell fires the game's B button
  (verified live closing the START menu). The route panel is zone-aware on FR/LG (odds only
  when the tile under the player can roll an encounter -- the game's own metatile encounter
  field; verified live flipping at the grass edge), and trainer battles show the whole enemy
  team with the stat card following the mon that's out.
- AREA panel matured 2026-07-18: header is the map's own name (read live from ROM), roaming
  shows the full area roster (all habitats) and stepping onto grass/water dials down to that
  habitat, each species tagged with a caught/seen/new Pokedex marker from the save's dex flags.
  Encounter-zone detection got a struct-offset fix (the tileset metatile-attributes pointer is
  at +0x14, not +0x10 -- it had been reading the tileset callback and returning garbage). Trainer
  battles now track the enemy's real active party slot (gBattlerPartyIndexes).
- AREA accordion + rods + scroll (late 2026-07-18, device-verified in Pallet Town): the roster
  is an accordion (header + count per habitat, collapsed by default; the habitat under your
  feet and single-habitat maps start open; expanding a section that runs past the fold
  auto-scrolls it into view). Fishing aggregates per rod (OLD/GOOD/SUPER as separate 100%
  machines) with one accordion section each. Vertical drags on the deck body kinetic-scroll
  the AREA and LOG lists (Scroll1D, clip + overflow-only scrollbar); LOG now reaches the whole
  60-encounter session buffer.
- SAVE button (2026-07-19, device-verified through the 1-confirm AND 2-confirm overwrite
  variants): the CARD view drives the game's own START -> SAVE -> YES flow through the armed
  P3 detectors (SAVE row found in the live sStartMenuOrder, every A gated on the game's own
  input signal, B-unwind on surprises, overworld-only). FR/LG; Emerald stays dark with its
  start-menu detector. The completion message auto-closes (no button wait); the overwrite
  confirm can lag ~3.5s and is waited out.
- MAP page (2026-07-19, device-verified in Pallet Town incl. live player tracking): fifth
  deck tab + border-nav cell; decoders.map_grid_gen3 bulk-reads the gBackupMapLayout grid
  (chunked, once per map, poller-cached) and classifies per tile -- collision from the grid
  u16 (all gen3), grass/water from the FRLG attribute chase (fails open to walkable). RLE
  row rendering, blinking player marker, legend. Emerald/gen 1-2: "no map data". Same
  commit: session strip is WILD-only now; CARD's SAVE button raised off the panel frame.
- LOG persistence (2026-07-19, device-verified: seeded -> reloaded on attach -> rendered
  through 4 time tiers): the encounter journal writes to /storage/poketch/logs/<crc>.json
  (atomic replace) on each append and reloads on attach, so it survives relaunches + frontend
  restarts (session stats stay session-scoped). 150-entry cap; pokemath.fmt_ago gives
  s/m/h/d relative time.
- Real-tile MAP render (2026-07-19, device-verified on FR Route 1 + Route 2): poketch/
  maprender.py walks the map's MapLayout -> both Tilesets out of ROM space and composites the
  whole map at 16px/metatile to a cached PNG (LZ77 + 4bpp + BGR555, two-layer metatiles), baked
  lazily on first MAP view (own RAClient, off the poll thread) to /storage/poketch/maps/<crc>/
  <g>.<m>.png; the renderers load it into the shared pan/zoom map surface with the blinking
  player marker, block-map as the building/fallback. Nothing copyrighted ships (tiles decoded
  from the user's own ROM).
- NAVIGABLE MAP (2026-07-19, device-verified FR Route 2): the fit-to-panel view became a
  maps-style pan/zoom/follow surface (mapview.py -- pure-logic pan offsets riding
  scroll.Scroll1D momentum/rubber-band, one per axis). Drag-to-pan owns the whole gesture (no
  page flip), ZOOM +/- + double-tap-to-zoom around the point, FIT (frame the map), LOCATE
  (jump-to + follow the player), a FOLLOW toggle (recenter vs free-roam), and a first-class
  PIXEL/BLOCK MODE toggle (real tiles vs the collision map + legend). The surface is shared by
  the native skin and the theme fallback, so both feel identical. The bake now also reads the
  ROM FILE directly (RetroArch content-history path resolve, crc-gated so a wrong ROM can never
  bake, unzip once) -- FR Route 2 dropped ~26s -> ~4s. Pixel mode draws crisp (NEAREST) via a
  visible source-rect crop (no giant off-panel quad), and a pan/scroll in progress holds full
  FPS (poketch_view.animating -> catalog _ig_animating) instead of juddering at the 2 FPS idle
  floor. TILE-DECODE GOTCHA fixed here: the BIOS LZ77 header is byte0=0x10 (type) + bytes1..3 =
  size; parsing size from byte0 folded the 0x10 in (out_size ~5.2M for a 20KB tileset), tripped
  the sanity cap, and read the raw COMPRESSED stream as tile pixels -> scrambled/speckled tiles
  (invisible at fit-size, obvious once zoomed). OPEN: pinch-to-zoom (2-finger MT off the bottom
  node) and the eager "prebake every map at first launch" pass (the fast reader is its
  prerequisite, now in place).
- REAL ROM SPRITES for the overlay markers (2026-07-19, device-verified Pewter City): the
  overlay markers are now the game's OWN overworld object sprites instead of colored boxes.
  maprender.read_ow_sprite walks gObjectEventGraphicsInfoPointers[graphicsId] ->
  ObjectEventGraphicsInfo (paletteTag@0x02, width@0x08, height@0x0A, images@0x1C) -> frame-0 4bpp
  tiles + the sprite palette (sObjectEventSpritePalettes, tag match), decoded to a transparent
  RGBA PNG (colour 0 clear) and cached one-per-graphicsId under /storage/poketch/maps/<crc>/ow/.
  Overworld sprites are UNCOMPRESSED + symbol-located (the mon LZ77-blob scan can't find them), so
  the two ROM table addresses ride the sym pipeline (profiles addrs.ow_sprites, FR/LG). The poller
  bakes the graphicsIds present on the map off-thread (ROM-file reader preferred); poketch_view
  draws each event's sprite lower-center on its tile (fixed screen size, dimmed when beaten/
  collected), falling back to the colored marker for a hidden item / warp / an un-baked sprite.
  STRUCT OFFSETS VERIFIED live against ground truth: the item ball's images[0].data resolved to
  gObjectEventPic_ItemBall (0x0838BA98) exactly, size 0x80, 16x16. Also landed: an HMS toggle chip
  that draws the Cut / Rock Smash / Strength field objects (their own sprites). Device-verified in
  Pewter City -- the cut tree rendered as its real ROM sprite, the hidden item as the hollow
  fallback. Nothing copyrighted ships (sprites decoded from the user's ROM at runtime).
- MAP OVERLAYS + native toolbar + tab removal (2026-07-19, device-verified Route 2 -> Pewter
  City): maprender.read_map_events walks the map's MapEvents tables out of ROM (gMapHeader+4 ->
  objectEvents/warps/bgEvents, pret/pokefirered struct offsets verified live) for TRAINERS
  (trainerType!=0, trainerId from a tiny trainerbattle-script parse), ITEMS (BgEvent hidden
  items AND visible item-ball ObjectEvents by gfx 0x5C), and WARPS. The poller caches the static
  tables per map and re-reads the SaveBlock1 flag bitfield each tick to annotate beaten/collected
  (FLAG_TRAINER_FLAG_START 0x500 + id / FLAG_HIDDEN_ITEMS_START 0x3E8 + id / a ball's own flagId).
  poketch_view draws the overlays on the shared pan/zoom transform, toggled by TRAINERS/ITEMS/
  WARPS chips. The map toolbar was rebuilt as ONE game menu frame with text cells (game font +
  red cursor) -- the per-button frames were colliding. The bottom deck tab strip was removed
  (top border nav owns view switching) so every page reclaims the height, and the overworld poll
  speeds up while MAP is open for smooth follow. Device-verified live: the trainer beside the
  player read beaten=True, a Poke Ball one tile ahead surfaced, Route 2's 6 warps matched canon.
  OPEN: HM overlay draw (Cut/RockSmash/Strength objects + Surf/Waterfall tiles are captured but
  not drawn yet), item NAME on a ball (needs the giveitem script arg).
- Contextual auto-view (2026-07-19): the deck follows the game -- poketch/autoview.py (pure,
  selftest-covered) is edge-triggered on context: wild battle -> WILD, trainer battle -> the
  enemy CARD, overworld -> the resting view (last manual pick, default PARTY). A manual pick is
  now the resting view (no longer kills auto-view). Overworld/manual paths device-verified; the
  battle paths ride the selftest (couldn't drive a live battle -- save protection). Hidden items
  now draw hollow vs the solid visible-ball marker (a buried item is invisible in-game).
  OPEN: inner L2/R2 -> cycle deck tabs, deck-wide RA shader
  overlay, a bake-speed tile-cache for the pixel map (keep pixel, kill the ~4s bake), and
  pinch-to-zoom. (Real ROM sprites for the markers: DONE, see the entry above.)
- Border remaining: per-era tab sets (gen 4/5 pages), encounter-cache auto-extraction on first
  attach (today it's a one-time manual run per ROM), Emerald zone-awareness (its metatile
  attributes lack the encounter field), time-of-day tables for gen 2 when gen 1/2 profiles land.
- Remaining: gen 1/2 address profiles (research compiled separately; regenerate + redeploy),
  battle-view live verify (needs a wild encounter driven on-device), on-screen touch pass of
  the deck page, item-name tables for gen 4/5, map-id -> name tables, per-hack address
  overrides for decomp rebuilds (Radical Red / Unbound), Azahar (3DS) source later.

**Voice search**
- Fuzzy guard shipped 2026-07-16: multi-word queries now need two shared words to fuzzy-match,
  so a one-word overlap can't return a confident wrong game. Remaining: titles with
  subtitle/edition drift need a mapping pass at load time.
- Cancel shipped 2026-07-16: a second tap on the mic aborts the capture in ~100ms, and a
  cancelled search can never scroll the library late. Dead air now gives up at 4 seconds.
- Probe-tested 2026-07-16 with a synthesized 20-title set: 84% title-level accuracy on clean
  audio; every miss is the recognizer mangling an invented word (actraiser, klonoa, alundra)
  -- the case for swapping in a recognizer that can be biased with real game titles. Same
  probe found and fixed a dead mic-capture path and cut match latency 3.3s -> 0.5s.
- Evaluate a title-biased recognizer (sherpa-onnx zipformer + hotwords fed the full canonical
  game universe, not just the owned library) -- and the flow it unlocks: hearing a game you
  don't own yet offers it through Wireless Transfer instead of failing.
- Still owes one live spoken-mic test on the device; everything so far is verified at the
  matcher level (86.9% title recognition on a 5,690-game library).

**Ports**
- Portal auto-install recipes cover 9 ports; the rest of the 23 verified ports need recipes
  so everything installs by file-drop.
- On-device browse and install with no computer at all -- the PortMaster GUI adapted to the
  two screens, or a curated in-catalog flow.
- Papers, Please runtime crash; port cover art; the now-playing band for ports is half empty.

**Wireless Transfer**
- QR code on the device screen so a phone can find the portal (today it shows a URL toast).
- Art studio automation: bulk fill-missing-art, a review queue, media-pack import.
- More scrape providers, 7z support, an optional first-connect PIN, Syncthing pairing tab.

**DOS surface**
- Genre-default hotkey strips for games without a curated strip.
- Alternate icon styles per game, a few remaining extractable weapon icons.
- Settings rows for the three DOS touch preferences. Left-handed grip, keep-controls-lit
  and strip icons all work and all read from system.cfg, but nothing in Settings writes
  them yet, so changing one means editing a file.
- A cursor-parking cosmetic fix to take upstream to RetroArch. The patch is verified here and
  the issue is drafted (`patches/UPSTREAM-ISSUE-DRAFT.md`, 2026-07-10) but **not filed yet**.

**Metadata pipeline**
- Achievement guides currently trust a single best guide per game; the cross-guide
  corroboration and confidence-badge pass is designed, not built.
- Some titles miss achievement matching by name; the fix is hash-based matching.
- Trivia extraction is queued as the next pipeline phase.

**Emulation**
- PSP save-state path detective work (states don't sync; saves do).
- melonDS hardware rendering is a closed door until upstream moves (driver limits on this SoC).
- Multi-user save profiles exist on my other handhelds; porting them here needs a settings row.

**Browser (experimental)**
- A dual-screen web browser proved out stage 0 (it runs, renders, and inputs on the device).
  Span mode across both panels, coexistence with a running game, and boot persistence are
  designed but not built.

## Done (highlights)

- The test suite is green again (72 checks). The stale expectations were real drift: row
  kinds the model grew after the tests were written (actions, live info rows, typed text),
  the governors becoming persist-only, and the sleep settings moving to Power.
- Dual-screen frontend live as the daily driver: touch catalog, top-screen now-playing,
  headless EmulationStation backend, boot animation with a held reveal, latency pass.
- Release candidate image built from source: correct device tree at first boot, quiet boot,
  kernel logo, curated seed payload. Preflight passes; flash test pending.
- Update-path architecture decided: pinned fork of ROCKNIX with deliberate upstream adoption,
  three-tier updates, curated fixed cores for cross-device save-state portability.
- Wireless Transfer uploads can no longer be written outside the games folder. The first-connect
  PIN is still open, above.
- Wireless Transfer portal: ROM/save/BIOS drop, ports installer, art studio, one-button
  scraping -- all verified end-to-end on the device.
- Pal Park engine + deck UI: vault, cross-game moves, loans, records, write-safety layer with
  snapshots/rollback/integrity sentinel. Device-verified against sandbox saves. The suite runs
  on real saves, which are personal and therefore not in the repo, so what a clone reproduces
  is 9 passed / 38 skipped: recovery, the guards, and a synthesized Gen 5 write-proof. Drop
  your own saves into `palpark/fixtures/` and the skipped cases run -- with the set used here
  that is 54 passed, 1 skipped (no boxed Poliwag in the Emerald save to exercise one crossing).
- DOS surface fully live: keyboard/trackpad/combined modes, per-game hotkey strips
  (3,500+ games matched, hand-curated classics), on-device icon extraction, a curated
  ~110-game library -- required root-causing three RetroArch Wayland touch bugs.
- Offline achievements proxy live and pre-seeded for 3,556 games.
- Ports first-class: PortMaster wired into the dual-screen catalog (any port's window reveals
  on the top screen, quits clean), 23 ports verified live on the hardware, portal
  auto-install engine verified end-to-end. `docs/PORTS.md` lists which ones and how far.
- Metadata pipeline: 44k titles across 36 systems, a dozen enrichment phases (series,
  ratings, guides, cheats, speedrun times), nightly fail-closed export, weekly self-audit.
- Voice search on-device (offline). 86.9% title recognition measured at the matcher level;
  one live spoken-mic test on the device is still owed.
- Power stack: idle ladder, deep park, suspend/resume with display and audio self-heal.
- Save mesh across devices with automatic format conversion where emulators disagree.

## Later / ideas

- Netplay, screenshot gallery, library-level save-state browser.
- Dim/keep-awake policy per bottom-screen page (guide pages stay lit, idle pages sleep).
- Game-asset icons on more surfaces, strip-key art fan-out.
- ScummVM touch surface via the same standalone-SDL shim lane as DOS.