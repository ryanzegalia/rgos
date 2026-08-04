# lowerdeck (rgOS fork)

The bottom-screen UI for rgOS on the Anbernic RG DS.

## Where this came from

This started as a fork of **[bulzipke/lowerdeck](https://github.com/bulzipke/lowerdeck)**
("Touch UI for the second screen of dual-screen handhelds", GPL-2.0), which is where the
SDL2/ctypes UI shell, the RetroArch UDP network-command client and the local
RetroAchievements proxy come from. Those parts are still recognisably upstream's, and this
fork stays GPL-2.0-or-later because of it.

What I changed is the scope. Upstream is a companion *panel* that sits alongside RetroArch
during a game. In rgOS the bottom screen is the whole interface -- it boots into a library,
launches games, and is where every setting lives. That grew the package from upstream's
handful of modules to the ~84 in this directory.

rgOS-only, none of it upstream:

- **catalog** -- the library itself: franchise collections, box art, search, launching.
- **settings** -- a two-level settings tree that applies live via ROCKNIX helpers.
- **per-game surfaces** -- Poketch/PokeNav for Pokemon games, a DOS trackpad + keyboard
  surface, and Pal Park.
- **beyond RetroArch** -- DraStic, PPSSPP and the 3DS core are driven too, not just RA.
- **achievements offline** -- the proxy is pre-seeded so cheevos work with no network.

If you want the small, clean, do-one-thing version, go upstream. This one is specific to my
device and my firmware.

## How it runs

`main.py` draws the SDL2 UI on the secondary display. `ra_proxy.py` is a small local HTTP
server started by the run-emu script before RetroArch and self-exits a few seconds after
RetroArch goes away; RetroArch is pointed at it with
`cheevos_custom_host = "http://127.0.0.1:8080"`, and commands go back the other way over
UDP 55355 with `network_cmd_enable = "true"`.

Pure stdlib plus a hand-rolled SDL2 ctypes binding -- no `pip install`. It needs Python
3.10+, `libSDL2` / `libSDL2_image` / `libSDL2_ttf`, and a TTF font.

`config.json` holds the defaults; an optional `config.local.json` beside it overrides keys.

rgOS wires all of this up itself (see `../../image/` and the autostart hooks), so there is
nothing to configure by hand on a flashed card.

## License

GPL-2.0-or-later, as inherited from upstream. See `LICENSE`.
