# RGOS

A custom firmware for the Anbernic RG DS, a ROCKNIX fork built around the device's two screens
instead of working against them.

The RG DS is a dual-screen clamshell, but most firmware treats it like a single-screen handheld
and leaves the second screen fighting for focus. RGOS rebuilds the frontend around both screens:

- The bottom screen is a touch-first frontend for browsing your library (touch or buttons).
- The top screen shows artwork and what's currently playing.
- EmulationStation runs headless as the launch backend. It still handles core selection,
  controller mapping, and save states, but it renders nothing. The two Python/SDL2 screens own
  the interface.

I built this for my own RG DS because nothing handled the two screens the way I wanted. Parts of
it are still rough, but it is built as if it ships: the goal is a ready-to-flash image in the
spirit of Knulli. Flash it, run a short first-boot setup (save sync, achievements, scraping),
and play.

## Status

Alpha. The source is public and this repo is where the work happens day to day. A ready-to-flash
image is **not published yet** -- a release candidate exists and is being tested on my own
hardware first. The flashing pipeline (Raspberry Pi Imager pointed at a hosted OS list) is built
but nothing is hosted yet.

- `ROADMAP.md` -- what works, what's in flight, what still blocks the image release
- `docs/KNOWN-ISSUES.md` -- what's broken right now
- `docs/FAQ.md` -- ROMs/BIOS policy, device support, why cores are fixed
- `CHANGELOG.md` -- what this firmware changes relative to stock ROCKNIX

## What's in it

Beyond the dual-screen frontend, the parts that exist and run on the device today:

- **Wireless Transfer** -- a web portal the device hosts on your LAN: drop ROMs, saves, and BIOS
  files from a browser, install ports, upload box art, run one-button scraping.
- **Pal Park** -- an on-device Pokemon bank. Every mon across every save on the card in one
  vault; move or loan them between games, with snapshots, rollback, and legality checks guarding
  every write.
- **DOS play** -- DOSBox-Pure with a bottom-screen keyboard/trackpad surface, per-game hotkey
  strips, and key icons extracted from your own game files.
- **Ports** -- PC games running natively, first-class in the catalog: launch, top-screen
  reveal, clean quit. 23 ports verified on the hardware so far, most installable by dropping
  your own game files into Wireless Transfer. The list: `docs/PORTS.md`.
- **Voice search** -- offline mic search over the library.
- **Offline achievements** -- a RetroAchievements proxy so unlocks work with no internet and
  sync later.
- **Catalog metadata** -- series, ratings, achievement guides, and cheats, built offline by a
  metadata pipeline and shipped to the device as one file.
- Save sync across devices (Syncthing mesh), a boot animation with a held reveal, per-emulator
  contextual settings, and a pile of input/audio/power fixes for this specific hardware.

## How it's organized

- `image/` - the SOURCE half: everything baked into the image (EmulationStation patches, systemd
  units, device tree). Reproducible, survives a reflash.
- `storage/` - the DROP-IN half: everything that lives in `/storage` and is laid down by the
  provision script (the frontend, autostart wiring, input patches, boot animation, streaming,
  save-mesh). Editable, fast to iterate.
- `tools/` - dev-only helpers, never shipped.
- `docs/` - the architecture, the source-vs-dropin breakdown, and build/flash steps.

The split between `image/` and `storage/` is the core design decision. `docs/source-vs-dropin.md`
explains why each piece lands where it does.

## License

GPL-2.0-or-later. Copyright (C) 2026 Ryan Zegalia. RGOS forks GPL-licensed projects (ROCKNIX, the
lowerdeck frontend), so it stays GPL. See ATTRIBUTIONS.md for every upstream and its license.
Distributed free of charge, and never bundled with hardware for sale, because some included
emulator cores are non-commercial.

## Setup

You flash RGOS with Raspberry Pi Imager pointed at a hosted OS list, then run a small web page that
writes your Wi-Fi and accounts to one file on the card. The first boot reads that file, gets you
online and signed in, and deletes it. Skip the page and the same setup runs on the device itself.
Full walkthrough, and why it's built this way: `docs/distribution.md`.

(The hosted OS list is not live yet -- until the first image release, this section describes
where it's headed, not something you can do today.)