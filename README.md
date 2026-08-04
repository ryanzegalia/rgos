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

I built this for my own RG DS because nothing handled the two screens the way I wanted. This is a
personal repo that I made for my device that I just kinda wanna share -- it is not a product, it
has no roadmap I owe anyone, and it is tested on exactly one handheld: mine. Parts of it are still
rough, but it is built as if it ships: the goal is a ready-to-flash image in the spirit of Knulli.
Flash it, run a short first-boot setup (save sync, achievements, scraping), and play.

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
  reveal, clean quit. 23 ports verified on the hardware so far; 9 of those install by dropping
  your own game files into Wireless Transfer, and the rest still need the PortMaster CLI. The
  list, and which ones have a drop-in recipe: `docs/PORTS.md`.
- **Voice search** -- offline mic search over the library. Measured at the matcher level
  (86.9% title recognition); it still owes a live spoken-mic test on the device.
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

`sway.service` and `essway.service` themselves are stock ROCKNIX units and come with the base
distro -- RGOS only overrides `essway`'s ExecStart so it runs `es_shim.py` instead of headless
EmulationStation. That override, its launcher, and the sway config that carries the two-screen
window rules are all tracked here.

## License

GPL-2.0-or-later. Copyright (C) 2026 Ryan Zegalia. RGOS forks GPL-licensed projects (ROCKNIX, the
lowerdeck frontend), so it stays GPL. See ATTRIBUTIONS.md for every upstream and its license.
Distributed free of charge, and never bundled with hardware for sale, because some included
emulator cores are non-commercial.

One carve-out worth knowing before you redistribute: Pal Park links PKHeX.Core, which is
GPL-3.0-or-later. Pal Park's own source stays GPL-2.0-or-later like everything else here, but a
*built* Pal Park is a combined work and has to go out under GPL-3.0-or-later. The "or later" in
this project's license is what makes that legal. Nothing else in RGOS is affected -- Pal Park is
a separate program that ships alongside the distro, not linked into it. Details in
`palpark/README.md`.

## How this was built

I built this with a lot of help from an AI coding assistant (Anthropic's Claude), and I'd rather
say that up front than have you find out later.

I'm not a professional software developer. I run a fairly large homelab -- a media server, a
pile of Linux boxes and Docker services, a save-sync mesh across four handhelds -- so I'm
comfortable with systems, networking and the command line. Firmware is not that. SDL2 rendering,
evdev touch panels, Rockchip device trees, RetroArch's network command protocol, decoding
Pokemon save structures out of emulator RAM -- none of that was my background when I started.
Rather than spend months learning five unfamiliar domains well enough to get to the part I
actually wanted, I worked through them with the model.

What that means concretely. A large share of the code here, and most of the documentation, was
written with AI assistance. What was mine: every design decision -- that the bottom screen
should be the whole interface, that cores get pinned so my save mesh keeps working, what the
Poketch should show and when. And all of the testing, because that is the part no model can do.
I own one RG DS and everything in here was tried on it. A lot of this project was me reporting
back what was actually broken on the device -- the touch panel eating half the taps, the
speakers coming up silent after resume, the boot jingle wedging the audio daemon, a map render
that looked wrong in a way I had to describe carefully before it could be fixed. That loop ran
many times per feature, and the bugs that matter are the ones that only appear when you're
holding the thing.

I'm telling you because you deserve to know what you're reading and what you'd be flashing. It
doesn't change what the code does. Everything here ran on real hardware before it went in, and
the things that don't work yet are listed in `docs/KNOWN-ISSUES.md` rather than quietly left
out. But if it matters to you, now you know before you download it.

## Setup

You flash RGOS with Raspberry Pi Imager pointed at a hosted OS list, then run a small web page that
writes your Wi-Fi and accounts to one file on the card. The first boot reads that file, gets you
online and signed in, and deletes it. Full walkthrough, and why it's built this way:
`docs/distribution.md`.

The web page needs a browser with the File System Access API (Chrome/Edge). An on-device
fallback wizard for everyone else is designed but **not built yet** -- until it is, a Firefox,
Safari or phone user has to write the setup file onto the card by hand.

(The hosted OS list is not live yet -- until the first image release, this section describes
where it's headed, not something you can do today.)