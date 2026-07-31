# Attributions

RGOS stands on a lot of other people's work. This file credits every upstream it
builds on or bundles, with its license. RGOS itself is **GPL-2.0-or-later**.

## What RGOS is a fork of

- **ROCKNIX** -- the base distribution RGOS forks. GPL-2.0 (LibreELEC build system
  lineage). Itself a fork of JELOS, which descends from EmuELEC / LibreELEC.
  <https://github.com/ROCKNIX/distribution>
- **lowerdeck** -- the RG DS dual-screen frontend package RGOS's catalog/menu apps
  are forked from. GPL-2.0-or-later (per the package's SPDX headers).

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

## What RGOS bundles / integrates

- **Syncthing** -- save/file sync. MPL-2.0. <https://github.com/syncthing/syncthing>
- **RetroArch** -- emulator frontend / cores host. GPL-3.0.
  - **rcheevos** (RetroAchievements support inside RetroArch) -- MIT.
- **mediamtx** -- WebRTC server for the dual-screen stream. (its own license)
- **FFmpeg** -- capture/encode for the stream. LGPL/GPL per build.
- **DraStic**, libretro cores, and other emulators -- each under its own license;
  several cores (Snes9x, Genesis Plus GX, MAME 200x, FBA) are NON-COMMERCIAL only,
  which is why RGOS is distributed free of charge and never bundled with sold
  hardware.

## Services RGOS connects to (no code bundled, accounts are the user's own)

- **ScreenScraper** -- box-art/metadata. RGOS registers its own application
  `devid`; each user supplies their own ScreenScraper account at onboarding.
- **RetroAchievements** -- each user logs in with their own account at runtime.

> If you redistribute RGOS: keep this file, keep the upstream copyright notices,
> publish your modified build tree (GPL requirement), and credit the projects above.
