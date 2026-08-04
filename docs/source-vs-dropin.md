# Source vs drop-in

The core design decision in RGOS: what gets baked into the image (SOURCE) versus what lives in
`/storage` as an editable file (DROP-IN).

The thing to understand first: `/storage` does NOT survive a full reflash either. A fresh image
wipes it. So "drop-in" only survives a reflash if the provision step re-lays it. The real split is:

- **SOURCE** - baked into the image build (a patch, package, device tree, or systemd unit). Survives
  a reflash automatically.
- **DROP-IN** - lives in `/storage`, version-controlled here, re-laid by the provision step after a
  flash. This is the fast-iteration half: editable without a 15-minute image rebuild.

During development everything behaves like a drop-in (fast to change). For a shipped image, the
parts that are "the product" get baked, and the only things left in `/storage` are per-user data
(saves, ROMs, account logins collected at first-boot setup).

## What's baked (`image/`)

- The EmulationStation patches: letter-overlay, headless-render, and the loop frame-cap. The headless
  ES binary and its launch wrapper.
- The frontend watchdog, which recovers the cold-boot EGL wedge that the service's own restart can't.
- The boot-animation / handoff systemd wiring, and the device tree. The RG DS needs the right DTB or
  it black-screens on boot.
- The joypad button mapping that lives in the device tree.
- The first-boot setup service. On the very first boot it reads the setup file off the card, joins
  Wi-Fi, writes your ScreenScraper and RetroAchievements logins, and deletes the file. See
  `distribution.md`.

## What stays in `/storage` (`storage/`), re-laid by provision

- The catalog and menu frontend (`storage/lowerdeck`, `storage/lowerdeck-menu`). The editable part,
  still moving.
- The autostart overrides and the self-healing `input_sense` screen-swap patcher. The patcher
  rebuilds itself from the current stock binary each boot, so it auto-adapts to firmware updates.
  Baking it would freeze it to one version, which is worse.
- Boot-animation assets, streaming config, save-mesh config.
- Per-user data and account logins. Never baked: collected at first-boot setup, stored only on the
  device.

## What this repo does not ship

A clean clone lays down every script and unit, but several things the frontend reads are
generated, built, or personal, and are deliberately not tracked. Provision does not create them,
so a fresh device comes up with those features degraded rather than broken. What is missing and
where it comes from:

The left column is written as plain text, not as repo paths, because none of it is in the repo --
these are places on the *device*, and code-quoting them would read as a promise this repo does
not keep.

| absent from the repo | what it is | how you get it |
|---|---|---|
| lowerdeck/genome.tsv | the library metadata (titles, series, collections) | **not producible from this repo.** It is exported from a separate metadata project of mine. Without it the catalog still browses; the franchise collections and per-system identity are what thin out. |
| lowerdeck/assets/theme/systems/ | per-system logo art | `tools/gen_theme_assets.py` + `tools/prep_system_logos.py` |
| lowerdeck/dos-hotkey-strips.json, dos-surface-modes.json, strip-icons/ | the DOS bottom-screen hotkey strips | `tools/dos-hotkeys/build_strips.py` and `fficons.py` |
| lowerdeck/bin/retroarch-touchfix | RetroArch built with `patches/0100-wayland-touch-fixes.patch` | build it yourself; `061-retroarch-touchfix.sh` bind-mounts it over the stock binary and is a no-op if absent |
| lowerdeck/assets/retroarch.ttf | a font | not mine to redistribute |
| lowerdeck/aknf.tsv, fx_viewports.tsv | curated picklist / per-core viewport table | hand-maintained; the features that read them degrade gracefully |
| battlog.csv, cheevolog.jsonl, psp_prefs.json, profile.json | logs and per-user state | written on the device at runtime. `profile.json` is seeded from `profile.json.example`. |

The rule behind the table: anything generated, anything built from a patch, anything that is
someone else's to license, and anything personal stays out. That is why the repo is ~30 MB
instead of a few hundred.

## Build vs deploy

See `build.md`. Short version: SOURCE changes need an image rebuild; DROP-IN changes deploy by
copying files to `/storage` and re-running the provision step.
## The compositor and the launch backend

Worth spelling out, because the chain is not obvious from the file tree and it is the part
people ask about.

`sway.service` and `essway.service` are **stock ROCKNIX units** -- they ship with the base
distro, and RGOS does not replace either. What RGOS does is override one line:

- `image/systemd/essway.service.d/override.conf` repoints essway's `ExecStart` at
  `storage/lowerdeck/start_es_shim.sh`, which sources ROCKNIX's own `es_settings` (for timezone,
  locale and SDL env, exactly as stock `start_es.sh` did) and then runs `es_shim.py` instead of
  headless EmulationStation. Deleting that one drop-in and reloading systemd puts stock ES back,
  which is the intended escape hatch.
- `storage/.config/sway/config` carries the two-screen contract: which `app_id` lands on DSI-1
  versus DSI-2, the Goodix touch-to-output mapping, `no_focus` for RetroArch, and
  `max_render_time 8`. It is not cosmetic -- without it the catalog and menu come up on the
  wrong panels and touch lands in the wrong place.

So the boot chain is: ROCKNIX starts `sway`, then `essway` (overridden) starts `es_shim.py` on
`127.0.0.1:1234`; `catalog.service` runs `boot-catalog.sh`, which waits for the sway socket
**and** that port before handing off to `relaunch-catalog.sh` to place the two windows.

The same applies to `storage/.config/wireplumber/`, which the provision step also lays. Those two
drop-ins are load-bearing on this hardware rather than tuning: the rk817 "Pro Audio" profile
enumerates with an unstable channel map, so WirePlumber's volume-restore key keeps changing and
it re-imposes a stale volume that beats every runtime re-assert. Turning the volume-state hooks
off is what lets the boot audio fix set the level authoritatively. Streams stay at full and the
sink is the single level control -- defaulting both of them low is what made the device silent
once, and it took a while to find.
