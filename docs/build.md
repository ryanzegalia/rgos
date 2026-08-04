# Building and deploying

## Config

Copy `local.config.example` to `local.config` and fill in your device IP, SSH user, and build
paths. `local.config` is gitignored, so your values never get committed.

## Building the image (SOURCE changes)

The image is a ROCKNIX fork built from the full ROCKNIX build tree, a LibreELEC-style meta-build.
The EmulationStation patches in `image/emulationstation/patches/` apply automatically during the
package build. For the fast ES-only rebuild loop (about 5-15 minutes, no full image bake), see
`build-es.md`.

1. Stage the patches into the ROCKNIX build tree's emulationstation package `patches/` dir.
2. Build the emulationstation package (ROCKNIX, RK3566, aarch64). The first cold build takes hours
   because it bootstraps a cross-compiler and sysroot; after that, an ES-only rebuild is about
   5-15 minutes because the toolchain is cached.
3. Fold the resulting binary into a full image build.

The build-env paths (the build tree location, the WSL distro if you build under WSL) live in
`local.config` as the `ROCKNIX_BUILD_*` values.

The image also installs the systemd units in `image/systemd/` and the first-boot reader
(`image/firstboot/rgos-firstboot.sh` -> `/usr/lib/rgos/`), with `rgos-firstboot.service` enabled.
That service is what runs the first-boot setup; `distribution.md` covers what it does.

## Deploying drop-ins (no rebuild)

For changes under `storage/`, you don't rebuild the image. Run `./deploy.sh` from the repo root: it
syncs the tree to the device and runs `provision-rgds.sh` there, which lays the files, installs the
autostart binds and systemd units, runs the self-healing input patcher, and fills config
placeholders (like the stream's LAN IP) from `local.config`. It's idempotent, so re-run it freely.

## The DTB

The RG DS needs the right device tree (`rk3568-anbernic-rg-ds.dtb`) set as the FDT in the boot
config, or it black-screens on first boot. The boot config is on the FAT boot partition, so it's
also editable from a desktop after a flash if you ever need to fix it without a rebuild.

A known-good one is in the repo at `storage/bootanim/extlinux.conf.example` -- four lines, and
the `FDT` line is the one that matters.