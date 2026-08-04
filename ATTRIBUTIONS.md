# Attributions

RGOS stands on a lot of other people's work. This file credits every upstream it
builds on or bundles, with its license. RGOS itself is **GPL-2.0-or-later**.

> **Pal Park links against PKHeX.Core, which is GPL-3.0-or-later.** Two different things
> are true here and they are worth keeping apart:
>
> - **Pal Park's source** in this repo is GPL-2.0-or-later, the same as the rest of RGOS.
> - **A built Pal Park** is a combined work with PKHeX.Core, so it can only be
>   distributed under **GPL-3.0-or-later**. The "or later" in this project's license is
>   exactly what makes that legal -- it lets the combination be taken to GPL-3.
>
> If you ship a Pal Park binary, GPL-3 terms bind you, not GPL-2 ones. Nothing else in
> RGOS is affected: Pal Park is a separate program that ships alongside the distro rather
> than being linked into it, and the distro side stays GPL-2.0-or-later so it remains
> compatible with ROCKNIX upstream.

## What RGOS is a fork of

- **ROCKNIX** -- the base distribution RGOS forks. GPL-2.0 (LibreELEC build system
  lineage). Itself a fork of JELOS, which descends from EmuELEC / LibreELEC.
  <https://github.com/ROCKNIX/distribution>
- **lowerdeck** -- the dual-screen companion panel RGOS's catalog/menu apps are forked
  from, by bulzipke. GPL-2.0. RGOS took the SDL2/ctypes UI shell, the RetroArch UDP
  network-command client and the RetroAchievements proxy, then grew them into the whole
  frontend (library, settings, per-game surfaces). <https://github.com/bulzipke/lowerdeck>

## What RGOS patches

- **EmulationStation (emulationstation-next)** -- run headless as the launch
  backend; patched (letter-overlay, headless render, idle-sleep). MIT License,
  Copyright (c) 2014 Alec Lofquist. Patches preserve the MIT notice.
  <https://github.com/ROCKNIX/emulationstation-next>
- **The system sleep hook** (`storage/lowerdeck/sleep-hook`) -- a modified copy of
  ROCKNIX's `/usr/lib/systemd/system-sleep/sleep`, carrying its original GPL-2.0
  header and JELOS/ROCKNIX copyright lines. RGOS keeps its own copy because the
  hook is baked into the read-only image and the sleep etiquette (mute, LEDs,
  recharge blips, deep park) has to live somewhere writable.

## What RGOS builds assets from (not redistributed here)

- **Dan Patrick's redrawn system-logo pack** -- the source of the per-system logos the
  catalog shows. `tools/prep_logo_pack.py` cuts the device's PNG sets out of it, but
  neither the pack nor the generated logos are tracked in this repo; you supply the pack
  and run the tool.

## Compiled third-party binaries tracked in this repo

Two third-party binaries are committed here. They are called out separately because shipping a
compiled object carries obligations that citing a project does not.

- **banim** -- `storage/bootanim/bootanim` is the prebuilt player from **banim**, shim80's boot
  animation system for Linux handhelds. **GPL-3.0.** A 6 KB no-libc aarch64 executable that
  paints frames straight to `/dev/fb0`, which is exactly why RGOS uses it: it runs before any
  graphics stack exists. `storage/bootanim/rgds.banim` is RGOS's own animation **data** in
  banim's format, not part of banim itself. <https://github.com/shim80/banim>

  > **This one is GPL-3.0, and RGOS is GPL-2.0-or-later.** Same shape as the Pal Park note at
  > the top: banim is a separate program that RGOS *invokes from a shell script*, not code
  > linked into anything, so this is mere aggregation and the rest of RGOS stays GPL-2.0-or-
  > later. But the binary itself travels under GPL-3, and anyone redistributing it owes the
  > corresponding source -- which is at the link above, unmodified.

- **gdk-pixbuf** (BMP loader) -- `storage/bootanim/pixbuf-loaders/libpixbufloader-bmp.so` is
  the stock BMP image loader module from **gdk-pixbuf 2.42.10** (aarch64), committed so the
  boot animation can decode its handoff frame before the full desktop stack is up. It is
  **LGPL-2.1-or-later**, unmodified, and the accompanying `loaders.cache` records that licence.
  Under the LGPL you are entitled to the source and to replace this module with your own build:
  the upstream source is at <https://gitlab.gnome.org/GNOME/gdk-pixbuf> (tag 2.42.10), and the
  file here is an unmodified distribution build, so nothing in RGOS needs to be reverse
  engineered to rebuild it. If this ever gets modified, that stops being true and the modified
  source has to ship with it.

## What RGOS bundles / integrates

- **Syncthing** -- save/file sync. MPL-2.0. <https://github.com/syncthing/syncthing>
- **RetroArch** -- emulator frontend / cores host. GPL-3.0.
  - **rcheevos** (RetroAchievements support inside RetroArch) -- MIT.
- **mediamtx** -- WebRTC server for the dual-screen stream. MIT.
  <https://github.com/bluenviron/mediamtx>
- **FFmpeg** -- capture/encode for the stream. LGPL/GPL per build.
- **DraStic**, libretro cores, and other emulators -- each under its own license;
  several cores (Snes9x, Genesis Plus GX, MAME 200x, FBA) are NON-COMMERCIAL only,
  which is why RGOS is distributed free of charge and never bundled with sold
  hardware.
- **DOSBox-Pure** -- the libretro DOS core the DOS surface drives. GPL-2.0-or-later,
  Bernhard Schelling. <https://github.com/schellingb/dosbox-pure>
- **SDL2** (libSDL2 / SDL2_image / SDL2_ttf) -- linked at runtime by the dual-screen
  frontend through `storage/lowerdeck/sdl2.py`, a ctypes wrapper written for RGOS (no
  SDL source is vendored). zlib license. <https://libsdl.org>
- **Vosk** (`vosk-api` + the `vosk-model-small-en-us-0.15` model) -- the offline
  speech engine behind voice search. Apache-2.0, Alpha Cephei. Neither the library nor
  the model is tracked here; both are deployed to `/storage/vosk` on the device.
  <https://alphacephei.com/vosk/>

## Pal Park's .NET dependencies

Pal Park (`palpark/`) is a .NET project; these come in as NuGet packages and are not
vendored in the tree. Versions are pinned in the `.csproj` files.

- **PKHeX.Core** 26.4.11 -- save parsing, legality analysis and encounter generation.
  **GPL-3.0-or-later**, Kurt (kwsch). This is what Pal Park is built on; see the
  licensing note at the top. <https://github.com/kwsch/PKHeX>
- **Microsoft.Data.Sqlite** 10.0.9 -- the vault database. MIT, Microsoft.
- **SQLitePCLRaw.bundle_e_sqlite3** 3.0.3 -- SQLite native bundle, pinned ahead of the
  transitive 2.1.x to clear GHSA-2m69-gcr7-jv3q. Apache-2.0, Eric Sink. Bundles
  **SQLite** itself, which is public domain. <https://sqlite.org>
- **xunit** 2.9.3 / **xunit.runner.visualstudio** 3.1.4 -- test framework. Apache-2.0.
- **Xunit.SkippableFact** 1.5.23 -- runtime test skipping, which xunit 2.x does not have
  built in. MS-PL, Andrew Arnott. <https://github.com/AArnott/Xunit.SkippableFact>
- **Microsoft.NET.Test.Sdk** 17.14.1 -- MIT, Microsoft.
- **coverlet.collector** 6.0.4 -- coverage collection. MIT.

## Data RGOS bakes from, and ships the results of

These are other people's datasets. RGOS does not redistribute the sources, but it does
track files derived from them, so they are credited here as if it did.

- **The Keyb2Joypad Project** -- `tools/dos-hotkeys/keyb2joypad.yml` is committed
  verbatim (2.2 MB): the per-game DOS gamepad mapping database that the hotkey strips are
  generated from. Copyright Jemy Murphy and bigjim, **used with permission**, with
  amendments and fixes by the DOSBox Pure project. That permission is theirs, not
  RGOS's -- if you reuse this file, ask them, not me. The file's own header carries the
  notice and it must stay.
- **veekun/pokedex** -- the CSV dataset `tools/poketch_bake_data.py` reads. The baked
  tables under `storage/lowerdeck/poketch/data/` (species, moves, learnsets, type chart)
  are derived from it. You supply the CSVs; they are not tracked here.
  <https://github.com/veekun/pokedex>
- **libretro-database** -- `tools/palpark_bake_dat.py` builds
  `tools/palpark-rom-dat.json` (ROM hash -> title/system) from the libretro-database DAT
  mirrors. That baked file is tracked. <https://github.com/libretro/libretro-database>
- **No-Intro** and **Redump**, via **Retool** -- the DAT sets `tools/voiceindex/parse_dats.py`
  reads to build the voice index's title universe, and the source of the ROM checksums quoted
  in `storage/lowerdeck/dlplay/ADDING-PORTS.md`. You supply your own Retool output; no DAT is
  tracked here. <https://no-intro.org> · <http://redump.org> ·
  <https://github.com/unexpectedpanda/retool>
- **Wikimedia Commons** -- every franchise wordmark under
  `storage/lowerdeck/assets/theme/collections/` comes from Commons, restricted to
  PD / PD-textlogo / CC0 / CC BY. Each shipped logo has its own row naming the source file and
  licence in `assets-src/collection-logos/CREDITS.md`, which is the full record for these.
- **The pret decompilations** -- **pret/pokefirered**, **pret/pokeemerald** and
  **pret/pokeruby**. Poketch's map renderer, decoders and RAM offset tables use their
  documented struct layouts and constants as reference; no code is copied. Each offset in
  `storage/lowerdeck/poketch/data/profiles.json` and `tools/poketch-ramdata/` records the
  header it came from. <https://github.com/pret/pokefirered> ·
  <https://github.com/pret/pokeemerald> · <https://github.com/pret/pokeruby>
- **pokebot-nds** and **Project Pokemon** -- documentation for the Gen 4 block-shuffle
  encryption and the Gen 4 text encoding, used as reference by
  `storage/lowerdeck/poketch/decoders.py` and `gametext.py`.

## Made for RGOS (mine, so that nobody has to wonder)

Saying what *is* original matters as much as crediting what isn't, because the two things a
reader would reasonably raise an eyebrow at are both in the boot sequence.

- **The boot jingle** (`storage/bootanim/rgds-boot.wav`) is **original** -- synthesised from
  FM-bell pickup notes by a generator script, then scaled to 15% amplitude (`scale_jingle.py`,
  because the full-volume `aplay` retry loop wedged WirePlumber). The boot sequence is called
  "DSi-style" because that is the *feel* it is going for. **No Nintendo audio is sampled,
  included or derived from.**
- **The boot animation** (`storage/bootanim/rgds.banim`) and the handoff wallpaper are original
  artwork -- the RGDS wordmark with a slide-in, a sheen sweep and an idle loop, generated frame
  by frame. The wordmark itself is mine; "RG DS" is Anbernic's product name, used to say which
  device this firmware is for.
- **The rgosfps overlay** (`storage/lowerdeck/tools/rgosfps/`) is mine, and its `.c` sources sit
  next to the `.so` files so the binaries can be rebuilt.
- **`storage/lowerdeck/assets/click.wav`** is inherited from lowerdeck upstream, covered by the
  fork entry at the top of this file.

## Services RGOS connects to (no code bundled, accounts are the user's own)

- **ScreenScraper** -- box-art/metadata. RGOS registers its own application
  `devid`; each user supplies their own ScreenScraper account at onboarding.
- **RetroAchievements** -- each user logs in with their own account at runtime.

> If you redistribute RGOS: keep this file, keep the upstream copyright notices,
> publish your modified build tree (GPL requirement), and credit the projects above.
