# How RGOS was built

A large share of the code in this repo, and most of the documentation, was written with an AI
coding assistant (Anthropic's Claude). This is the longer version of the note in the README, for
anyone who wants to know which parts that means and how the result was checked.

## Why it was built this way

I build production software for a living. Firmware is not that. SDL2 rendering, evdev touch
panels, Rockchip device trees, RetroArch's network command protocol, decoding Pokemon save
structures out of emulator RAM -- none of that was my background when I started.

The alternative was spending months getting competent in five unfamiliar domains before reaching
the part I actually wanted to build, which was a frontend that treats the RG DS as the two-screen
device it is. I chose to work through those domains with the model instead. That is the whole
decision, and it is the reason this exists at all instead of sitting in a notes file.

## What the model wrote

Most of the implementation, across effectively every subsystem: the two Python/SDL2 screens, the
Wireless Transfer portal, the Pal Park save tooling, the DOS input surface, the metadata
pipeline, the systemd and sway wiring. Most of the prose in this repo too, including this file.

## What was mine

Every design decision. That the bottom screen should be the entire interface rather than a
companion to a conventional frontend. That EmulationStation stays as the launch backend but
renders nothing, because its core selection and save-state handling are worth keeping and its UI
is not. That emulator cores get pinned, because a save mesh across four handhelds breaks the
moment two devices disagree about a core version. What the Poketch shows, and when. Where the
line falls between what is baked into the image and what is dropped into `/storage` -- the one
structural call the rest of the repo is organized around, and the one I'd push back on a patch
for getting wrong.

And all of the testing, because that is the part no model can do.

## How it was verified

I own one RG DS. Nothing entered this repo before it ran on that device.

In practice most of the work was a loop: try it on the hardware, find what is wrong, describe it
precisely enough to be actionable, fix, try again. The bugs that mattered were the ones that only
appear when you are holding the thing:

- the touch panel eating roughly half the taps, which reading the code would never have surfaced
- the speakers coming up silent after a resume, but only sometimes
- the boot jingle wedging the audio daemon, so the first launch after a boot had no sound
- a map render that looked wrong in a way I had to describe carefully, several times, before it
  could be fixed at all

That loop ran many times per feature. A change that looked correct and did not work on the panel
was, for this project's purposes, simply wrong.

There is a related failure mode worth naming, because it bit me: the device is the source of
truth for anything that was debugged on the device. Work done directly on the handheld during a
long session can sit there un-copied while the repo quietly falls behind, and then a plausible
looking cleanup in the repo deletes something the running device still needs. Reconciling the two
directions is part of the routine now, not an afterthought.

The automated tests are honest about their scope. `python -m pytest tests/` covers four
pure-logic modules -- the settings model, the config parser, the picker, the choice list -- and
runs off-device in under a second. That is a small fraction of what is here. Everything else was
checked by hand on the device, and `docs/KNOWN-ISSUES.md` lists what is still broken rather than
leaving it out.

## What this means if you are about to flash it

It does not change what the code does. It does mean the verification story is one person and one
handheld, and that is the real limit here -- more than the fact that a model helped write it. If
a second RG DS behaves differently from mine, I have no way to know that yet.

Alpha, one device, no image published. `ROADMAP.md` is where it's headed.
