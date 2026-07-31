# Working on RGOS

RGOS is one person's project on one piece of hardware, so there is no review queue and no
process to learn. If you want to change something, this is what I'd want to know.

## Before you start

Open an issue first if the change is more than a fix. I have a fairly specific idea of what
this firmware is for, and I'd rather tell you "I don't want that" in a paragraph than have you
find out after a weekend of work. ROADMAP.md is where it's going; if your
idea is already on it, say so in the issue and I'll tell you where it stands.

You will need the hardware. Almost nothing here can be tested off-device -- the frontend talks
to two real panels, a real touch stack, and a real emulator process. The exceptions are the
pure-logic modules under `tests/`, which run anywhere with `python -m pytest tests/`.

## Where things go

| Layer | Path | What it means |
|---|---|---|
| SOURCE | `image/` | Baked into the image: EmulationStation patches, systemd units, device tree. Survives a reflash. |
| DROP-IN | `storage/` | Lives in `/storage`, laid down by `provision-rgds.sh`: the frontend, autostart, input rules, boot animation. Fast to iterate. |
| Dev-only | `tools/` | Asset prep and one-off extractors. Never shipped to the device. |

`docs/source-vs-dropin.md` explains why each piece lands where it does. That split is the core
design decision in the repo, so a change that puts something on the wrong side of it is the one
kind of patch I'll push back on for structural reasons.

## The change loop

1. Make the change in the right layer.
2. Update the doc that covers it, in the same commit. A change that needed a doc update and
   didn't get one is not done.

   | If you change... | Update... |
   |---|---|
   | the dual-screen design, launch flow, screen roles | `docs/architecture.md` |
   | what goes in the image vs `/storage` | `docs/source-vs-dropin.md` |
   | how to build or flash the image | `docs/build.md` |
   | how RGOS is distributed or set up at first boot | `docs/distribution.md` |
   | an upstream you bundle or fork | `ATTRIBUTIONS.md` |
   | anything a user would notice | `ROADMAP.md` + `CHANGELOG.md` (+ `docs/KNOWN-ISSUES.md` if a defect opened or closed) |

   That last row is how anyone watching the repo follows the work without reading diffs.
3. Keep your own machine out of the diff. Device IPs, SSH users, Wi-Fi details and account
   logins belong in `local.config`, which is gitignored. `local.config.example` shows the shape.
4. Say what changed and why. Lowercase subject under ~70 characters, then a blank line and a
   short body explaining the reason in plain words, with real numbers where you have them. I
   care much more about the why than the what -- the diff already says what.

## Testing

`python -m pytest tests/` covers four modules: the settings model, the config parser, the
picker, and the choice list. It's pure logic, it runs off-device in under a second, and it is
a small fraction of what's here -- don't mistake a green run for the firmware working. Keep it
green anyway; a red suite means something drifted.

Everything else needs a real device. If your change touches the panels, input, or a running
emulator, say in the PR what you actually put your hands on versus what you're assuming still
works. I'd much rather read "verified the DOS pad, did not retest PSP" than a claim I can't
check.
