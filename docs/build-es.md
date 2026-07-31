# Rebuilding EmulationStation (the fast SOURCE loop)

EmulationStation is the one baked-SOURCE piece with a quick iteration loop. A full image bake
takes hours; an ES-only rebuild is about 5-15 minutes once the toolchain is cached (I measured ~4
minutes for the busy-loop change). This is how that loop works, so it stays ~10 minutes and not
hours.

## Where it lives

The ES patches are version-controlled here in `image/emulationstation/patches/`. The build tree
itself is too big for git, so it lives in a WSL distro:

- WSL distro: `ROCKNIX-build`, build tree at `/build/rocknix/distribution`.
- Builder image: `ghcr.io/rocknix/rocknix-build:latest` (Docker, inside the distro).
- ES is pinned to a specific `emulationstation-next` commit via `PKG_VERSION` in
  `projects/ROCKNIX/packages/ui/emulationstation/package.mk`. Keep that pin so the build is
  reproducible; bumping it is a deliberate change.
- The patches the build applies live at
  `projects/ROCKNIX/packages/ui/emulationstation/patches/` in the tree -- keep them byte-identical
  to the repo's copies (`image/emulationstation/patches/`).

## The loop

1. Edit the patch in `image/emulationstation/patches/` and copy it into the build tree's patches
   dir (same filename).
2. Clean + build the package. The clean is the part that bites if you skip it: ROCKNIX stamps the
   unpack step, so a *changed* patch is NOT re-applied on a plain rebuild -- you'd compile the old
   source. `clean emulationstation` forces a re-unpack (re-applies the patches), then `build`
   recompiles only ES. The toolchain and sysroot stay cached, so this is the ~5-15 minute path.

   ```sh
   docker run --init --env-file .env --rm --user "$(id -u):$(id -g)" \
     -v "$DIST:$DIST" -w "$DIST" ghcr.io/rocknix/rocknix-build:latest \
     bash -lc "PROJECT=ROCKNIX DEVICE=RK3566 DEVICE_ROOT=RK3566 ARCH=aarch64 ./scripts/clean emulationstation && \
               PROJECT=ROCKNIX DEVICE=RK3566 DEVICE_ROOT=RK3566 ARCH=aarch64 ./scripts/build emulationstation"
   ```

   The built binary lands at
   `build.ROCKNIX-RK3566.aarch64/install_pkg/emulationstation-<pin>/usr/bin/emulationstation`.
3. Sanity-check the patch took: `grep` your change in the rebuilt source under
   `build.ROCKNIX-RK3566.aarch64/build/emulationstation-<pin>/es-app/src/...`.

## Deploying the binary (dev)

On the device, the patched ES is delivered by a bind-mount: `/storage/bin/emulationstation` is
bind-mounted over `/usr/bin/emulationstation` by the `050-es-dev-override.sh` autostart hook (the
rootfs is a read-only squashfs, so you can't write `/usr/bin` directly). ES runs under
`essway.service` via `start_es.sh`.

A bind-mount of a file pins the *inode*, so you can't just `cp` a new binary over the source -- the
mount would still point at the old inode. And you can't overwrite a running binary (it's busy). So:

1. `systemctl stop essway` (frees the binary).
2. Overwrite the bind source IN PLACE so the inode is preserved: `cat new-binary > /storage/bin/emulationstation`.
3. `systemctl start essway`.

The change persists across reboots because `050-` re-binds the (now updated) `/storage/bin/emulationstation`.

## Don't lose the cache

Don't `make clean` the whole tree or prune the builder Docker image between ES iterations -- the
toolchain/sysroot cache is what makes the rebuild ~5 minutes instead of hours. Cleaning a single
package (`clean emulationstation`) is fine and is what step 2 does.

For a full image bake (all SOURCE, hours), see `build.md`.
