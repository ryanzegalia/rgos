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

## Build vs deploy

See `build.md`. Short version: SOURCE changes need an image rebuild; DROP-IN changes deploy by
copying files to `/storage` and re-running the provision step.