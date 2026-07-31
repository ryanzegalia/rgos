# Architecture

RGOS runs three things at once on the RG DS, one per job:

- **A headless EmulationStation** as the launch backend. It still does the hard part (per-system
  core selection, controller mapping, save states, the gamelist) but renders nothing. A small
  source patch (`--headless`) hides its window and skips the draw and buffer swap, and it exposes
  a launch IPC on a local port so the frontend can tell it "run this ROM."
- **The bottom-screen catalog** (`storage/lowerdeck`). A Python/SDL2 app that owns the touch
  screen: browse the library by touch or buttons, view box art, achievements, and guides. When you
  pick a game it calls ES's launch IPC, and ES runs the emulator.
- **The top-screen menu/splash** (`storage/lowerdeck-menu`). Shows artwork and what's currently
  playing, and reacts as you move through the catalog.

The catalog has to share the device with the in-game video stream's x264 encoder, so two things
keep it cheap. It paces itself adaptively: 60 FPS only while something is actually moving (a held
scroll, a crossfade, art still decoding, an in-game marquee), and ~20 FPS when the screen is still -
it never skips a draw, it just slows the cadence, so an idle now-playing surface stops fighting the
encoder for a core. And box art is read through a downscaled JPG cache: the scraped covers are full
~640px ~480KB PNGs that read ~80ms each off the SD, so the catalog keeps a 256px ~27KB JPG of each
(reads ~1ms) under `/storage/thumbnails/lowerdeck`. It generates them lazily on a miss; `gen_thumbs.py`
pre-builds the whole set so the first browse is already fast.

## Why headless ES instead of a fresh launcher

ES's launch path (core selection, controller config, save states) has years of other people's
bug reports behind it and would be a slog to reimplement. So RGOS keeps it as the backend and
just stops it from drawing, instead of replacing it. The two screens are plain apps on top; ES never holds focus or input.

## How the screens stay in sync

The compositor (sway) places each window deterministically: the catalog on the bottom panel, the
splash on the top, and RetroArch fullscreen on the top panel at map time. Launch and quit both fire
off single signals so both screens switch together, with no half-states where one screen has moved
on and the other hasn't.

## The launch flow

1. You pick a game on the catalog (touch or pad).
2. The catalog calls ES's launch IPC with the system and ROM.
3. ES runs the emulator (runemu); RetroArch comes up fullscreen on the top panel.
4. On quit, both screens restore together off the single quit signal.

## Reliability

Two things keep it alive. ES's headless loop is the canary: a watchdog polls its IPC. And the
watchdog can do a compositor-level restart that the service's own restart can't, which recovers the
EGL wedge that hits some cold boots. See `source-vs-dropin.md` for what's baked vs editable.

---

## RGOS as a product (the north star)

RGOS is not just "my RG DS setup" -- the goal is a FLASHABLE IMAGE: someone writes it to an SD,
boots, and gets a finished console (online/offline, RetroAchievements, guides, the works) without
assembling it themselves. The shape that makes that real:

- **RGOS is a ROCKNIX distribution, not a new OS.** Build ON ROCKNIX and inherit its kernel,
  drivers, emulators, and -- critically -- its bundling/legal model: the user supplies their own
  ROMs and the encumbered BIOS files (exactly like ROCKNIX), we ship the OS + frontend, never the
  games or the closed DraStic/PSP BIOS. Reinventing the OS is off the table.
- **v1 targets ONE device: the Anbernic RG DS.** The lowerdeck is wired to this hardware (dual DSI
  panels, the RK3568 input stack, the DTB). A second variant (AYN Thor) is a later v2 -- the
  lowerdeck CORE ports; the device-specific layer (panels / input / DTB / quirks) is what changes.
- **The reusable core is the LOWERDECK, not any one emulator.** Everything below plugs into it.

## The adapter model (lowerdeck core + per-emulator adapters)

The lowerdeck (now-playing / overlay / savestate shelf / achievements / guides / voice / settings)
IS the product. Each emulator is an ADAPTER: a small amount of "how do I pause / save / read RAM /
award achievements / configure THIS emulator" glue. Adapters are NOT forks of the emulators.

| Emulator | Control | Pause | Save / Load | RetroAchievements | Settings |
|---|---|---|---|---|---|
| RetroArch cores | netcmd (`ra_client.py`) | netcmd / MENU | netcmd save/load state | NATIVE (RA's rcheevos) | retroarch cfg |
| DraStic ("RGStic") | input inject + `/proc/mem` | SIGSTOP the process | inject R2/L2 + file shuffle | WE BUILD IT (external rcheevos + the RAM gate) | drastic.cfg |
| PPSSPP | config + its own remote | TBD | its own | NATIVE (PPSSPP earns cheevos in-game) | ppsspp ini |

The per-app SETTINGS tab (writes each emulator's config) is the unifier that makes every adapter
feel uniform from one UI.

## The DraStic adapter ("RGStic") -- a wrapper, NOT a fork

DraStic is a CLOSED, abandoned binary -- it cannot be forked. RGStic is therefore an EXTERNAL
wrapper that makes stock DraStic feel native: pause it with SIGSTOP, raise the lowerdeck over it
(Sway IPC), inject save/load buttons into `/dev/input/event7`, and -- for RetroAchievements, which
DraStic has no engine for -- read its live RAM from OUTSIDE via `/proc/<pid>/mem` (the proven RAM
gate; DraStic shm_opens then unlinks its memory file, so it is invisible in /dev/shm but live via
the fd) and run a cross-built rcheevos against it, feeding unlocks to the lowerdeck's existing
toast. Nothing is injected INTO the DraStic binary. PPSSPP and RetroArch adapters are far cleaner
(open + IPC + native RA); DraStic is the only one we are FORCED to wrap by hand, because it is
closed and dead. Full detail lives in my private build notes (the rgstic fork plan and the
DraStic internals writeup).

## Baking RGOS into the image

Today the lowerdeck lives in `/storage` (deployed by file copy). For the flashable product it must
be baked into the ROCKNIX image as a package + autostarted (taking over ES's render role; ES stays
as the headless launch backend). The from-source rebuild that does this -- plus device-correctness,
smooth boot, the amp-noise fix, and a strip-for-performance pass -- is tracked in my private
build notes (the master rebuild plan and its product-alignment companion). ROADMAP.md carries
the public view of that work.