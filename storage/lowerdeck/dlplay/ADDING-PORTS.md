# Wireless Transfer -- Adding Ports (runbook)

> Wireless Transfer (the on-device web portal, formerly "Download Play", port 8480) is the
> drag-drop butler: you throw a file at it over wifi and it figures out what it is, puts it
> where it belongs, does any processing, and makes it show up / work. This doc is how to teach
> it a new **port**.

---

## The mental model (read this first)

A PortMaster port is two separate things, and you handle them in two separate places:

| Layer | What it is | Who installs it | Wireless Transfer's job |
|-------|-----------|-----------------|-------------------------|
| **The engine** | the port's scripts + binary (`ports/<x>.sh` + `ports/<x>/`) | PortMaster (or baked into the RGOS image) | none |
| **The game file** | the copyrighted ROM/data the engine needs (only some ports) | **the user, via Wireless Transfer** | recognize -> place -> prep |

So there are three kinds of port, and only ONE kind needs work here:

1. **`rtr: true` (ready-to-run)** -- self-contained (Cave Story, FreeDink, Beat2x...).
   **Nothing to do.** Bake the engine into the image; it works the moment it's on the device.
   It will never appear on the Ports tab because it needs no file.

2. **Needs a FREE file** (Pokemon fan-games, RVGL content pack...).
   Legally redistributable -> **bake the data into the image too**, so it's effectively rtr.
   (Optional: still add a manifest entry as a fallback if you'd rather users supply it.)

3. **Needs a COPYRIGHTED file the user owns** (Ship of Harkinian -> OoT ROM, Stardew, Undertale,
   Balatro, Fallout...). **This is the only kind that needs a manifest recipe below.** You cannot
   ship the file; the user drops theirs and Wireless Transfer installs it.

**Answer to "do I do this for every port?"** -- No. Only kind #3. Everything else is just baked
into the image. And kind #3 is a ~10-line data recipe, not new code (usually).

---

## How to add a kind-#3 port

### Step 1 -- Learn what the port wants

SSH to the device and read the port's own launch script and README:

```bash
ssh root@<device-ip>
cat "/storage/roms/ports/<Port Name>.sh"          # the launch logic
cat  /storage/roms/ports/<portdir>/README.md       # usually states the required file + path
ls   /storage/roms/ports/<portdir>/                 # find the data dir (gamedata/, baseroms/, ...)
```

You are hunting four facts:
- **required file**: what does the user have to supply? (a ROM? a `.exe`? a Steam `data.win`? a zip?)
- **where it goes**: the exact dir + filename the engine loads from.
- **is there a build/patch step?** (SoH extracts a ROM into `oot.o2r`; most ports just read the file
  in place, no build.)
- **how do you know it's ready?** a file whose existence means "installed & playable"
  (SoH: `oot.o2r`; a no-build port: the placed file itself).

### Step 2 -- Add the recipe to `PORT_MANIFEST` (in `ident.py`)

One entry per port. Fields (all documented in `ident.py` above the manifest):

```python
"stardew": {
    "title": "Stardew Valley",
    "portdir": "ports/stardewvalley",
    "launch":  "ports/Stardew Valley.sh",      # only if a post-processor patches it
    "needs": [{
        "slot": "game",
        "label": "Stardew Valley game files",
        "system": None,                         # None = no ROM sniff; explicit drop only
        "dest_dir": "gamedata",                 # <portdir>/gamedata/
        "dest_name": "Stardew Valley.zip",      # placed name (post-proc may unzip it)
        "clear_exts": (),                       # wipe siblings first? usually () for gamedata
        "ready_file": "gamedata/StardewValley.dll",   # exists => ready to play
        "post": "unzip_gamedata",               # or None if the file is used as-is
        "hint": "Drop your Stardew Valley Linux files (zip from your GOG/Steam copy).",
        "md5": {},                              # optional known-good hashes for a verified badge
    }],
},
```

Rules of thumb:
- **`system`**: set it (e.g. `"n64"`, `"psx"`) ONLY if the file is a ROM that `ident.sniff_*`
  recognizes AND you want a plain drag onto the Add tab to auto-route to this port. If the file is
  a generic zip/exe, leave it `None` -- users install it from the Ports tab "Choose file" button
  (unambiguous, no auto-routing).
- **`clear_exts`**: only when the build step globs a dir and a leftover file would break it (SoH).
  For "drop a file, engine reads it" ports, leave `()`.
- **`md5`**: optional. Known hashes get a "verified" badge and enable auto-routing. Unknown dumps
  are still placed on an explicit drop -- the port validates at its own build/launch time.

### Step 3 -- Pick or write a post-processor (in `server.py`)

`POST_PROCESSORS` maps a name -> `fn(app, rec, portdir)` run right after the file lands. Three shapes:

- **No post at all** -- most no-build ports. Set `"post": None`. The placed file IS the install.
- **A generic post** -- reuse one (see templates below): `unzip_gamedata`, `copy_as`.
- **A bespoke post** -- only when the port has a real build/quirk. `soh_otr` is the reference: it
  mirrors `oot.o2r` -> `oot-mq.o2r` and patches the launch script to kill the Master-Quest
  re-extract loop. Copy its shape.

**`unzip_gamedata`** (drop a zip/tar, extract into the data dir) -- BUILT + live in `server.py`
(2026-07-09; handles zip+tar, `unzip_strip_top`, archive cleanup). The sketch below shows the
shape; the real implementation is in `server.py`:

```python
def _post_unzip_gamedata(app, rec, portdir):
    need = rec["needs"][0]
    zpath = os.path.join(portdir, need["dest_dir"], need["dest_name"])
    dest  = os.path.join(portdir, need["dest_dir"])
    try:
        with zipfile.ZipFile(zpath) as z:
            z.extractall(dest)
        os.unlink(zpath)                 # keep only the extracted files
    except (zipfile.BadZipFile, OSError):
        pass

POST_PROCESSORS = {"soh_otr": _post_soh_otr, "unzip_gamedata": _post_unzip_gamedata}
```

**Template: `copy_as`** -- placement already put it at `dest_name`; a no-op post is unnecessary,
just set `"post": None`. Use a bespoke post only if you must rename/chmod/symlink after.

### Step 4 -- Deploy + restart + test

```bash
# from your clone of this repo:
scp storage/lowerdeck/dlplay/ident.py  root@<device-ip>:/storage/lowerdeck/dlplay/ident.py
scp storage/lowerdeck/dlplay/server.py root@<device-ip>:/storage/lowerdeck/dlplay/server.py
# frontend only if you touched it:
scp storage/lowerdeck/dlplay/static/index.html root@<device-ip>:/storage/lowerdeck/dlplay/static/index.html

ssh root@<device-ip> 'systemctl restart dlplay.service'
```

Test WITHOUT a browser (fast, repeatable) -- upload a file straight to `place_port`:

```bash
ssh root@<device-ip> '
  curl -s http://127.0.0.1:8480/api/ports                       # is the port listed?
  curl -s -X POST http://127.0.0.1:8480/api/upload \
    -H "X-DLP-Name: mygame.zip" -H "X-DLP-Id: t1" -H "X-DLP-Port: <key>:0" \
    --data-binary @/path/to/a/real/file
  # expect: {"ev":"port_ok", ... "ready":true/false ...}
  curl -s http://127.0.0.1:8480/api/ports                       # need now present:true?
'
```

Then the real UX check: open `http://<device-ip>:8480` -> **Ports** tab -> the port shows with a
"Choose file" button (or drop the file on the **Add** tab and watch it auto-route). Green dot +
"ready to play" (or "launch once to finish" if it has a build step).

---

## What the engine already does for you (don't rebuild)

`place_port()` (server.py) handles, for every recipe:
- unwraps a zip that carries the file (people zip ROMs);
- md5-hashes it -> `verified` badge if it matches a known-good hash;
- backs up anything it replaces into `.dlplay/trash/<date>/` (7-day retention, never destructive);
- clears sibling roms if `clear_exts` is set;
- atomic place (`.part` -> `os.replace`);
- runs the post-processor;
- pokes the catalog so the shelf hot-reloads;
- emits `port_ok` / `port_bad` over SSE with a human message.

`port_status()` drives the Ports tab and the auto-router gate. You never touch either -- just add
the data recipe.

---

## Gotchas learned the hard way

- **The build step usually CANNOT run headless.** SoH's `soh.elf` extractor segfaults under every
  headless SDL driver (dummy/offscreen/kmsdrm) -- it needs the real weston+display the PortMaster
  patcher sets up. So Wireless Transfer does NOT build archives itself; it places the file + fixes
  bugs, and the one-time build happens on first launch (on-screen progress bar). Don't try to make
  `place_port` invoke the game binary.
- **SoH's `mv`-onto-itself trap.** Its `otrgen` renames `baseroms/*.*64 -> rom1.z64`; if you place
  the ROM already named `rom1.z64`, the rename is a no-op mv that errors and fails the build. That's
  why the recipe places it as `oot.z64` and sets `clear_exts` to wipe stray roms first.
- **`rtr: true` does NOT mean "runs on this device."** It means "no user file needed." A port can be
  rtr and still fail on hardware -- e.g. Nazi Zombies Portable needs the **Panfrost** GPU driver and
  errors under libMali. That's a system-wide driver decision, not a per-port or Wireless-Transfer
  thing. Verify rtr ports actually launch before shipping them.
- **Copyright line:** never bake a kind-#3 file into the image. The manifest holds facts (paths,
  hashes) only. Kind-#2 free files are the exception you CAN bake.

---

## Reference: the working example

Ship of Harkinian is the reference recipe. See `PORT_MANIFEST["soh"]` in `ident.py` and
`_post_soh_otr()` in `server.py`. It exercises every feature: hash verify, `clear_exts`, a
`ready_file`, and a bespoke post-processor that patches the port's launch script. Copy its shape
for anything with a real build step; for a plain "drop a file the engine reads" port, you need far
less (no `post`, no `clear_exts`, no `launch`).

---

## Ports set up + verified on the RG DS (2026-07-09)

A batch of ports was installed, given hash-verified data where owned, and verified to launch
**on the TOP screen** through the catalog. This is the reference for how each "kind" maps to a
recipe.

### Single-file, no-build N64 ports -- ALREADY IN THE MANIFEST, live & tested

`perfectdark` and `spaghettikart` are in `PORT_MANIFEST` and passed the end-to-end `/api/upload`
drop test (`port_ok`, `verified:true`, ROM placed, `ready:true`). They are the template for any
"engine reads/relocates a single ROM at launch" port:
- `dest_dir: ""` (port root -- the launcher itself finds/relocates the ROM),
- `ready_file` = the artifact the launcher writes on first run (PD: `conf/data/pd.ntsc-final.z64`;
  SK: `spaghetti.o2r`), so a fresh drop reads "launch once to finish" then flips to "ready",
- `system: "n64"` + an `md5` entry -> verified badge + auto-route a matching bare ROM.
- Hashes: Perfect Dark = md5 `e03b088b6ac9e0080440efed07c1e40f` (USA Rev 1 / NTSC-final);
  Mario Kart 64 = md5 `3a67d9986f54eb282924fca4cd5f6dff` / sha1 `579c48e2...11ae95...` (USA).

### Folder / disc ports -- LIVE in the manifest (engine features built 2026-07-09)

All 6 are now in `PORT_MANIFEST` and the two engine features they needed are built + smoke-tested
on-device (GTA III unzip+strip end-to-end; Jedi pk3 keep-whole end-to-end):

1. **`unzip_gamedata` post-processor** (`server.py` `POST_PROCESSORS`) -- extracts the whole dropped
   zip/tar into `need["unzip_into"]` (default = `dest_dir`), optionally stripping a single wrapper
   directory (`unzip_strip_top: True` -> a `valve/...` or `Data Files/...` zip lands correctly),
   then deletes the archive. Used by Half-Life, Morrowind, GTA III, GTA Vice City.
2. **keep-original-extension placement** -- `dest_keep_ext: True` places the drop under its OWN
   filename (not `dest_name`), and ALSO forces raw placement (no ROM-in-zip peek). Used by Dusklight
   (disc glob `*.rvz/*.iso/...`) and Jedi Academy (the `assets*.pk3` are themselves zips -> must be
   stored whole, never extracted).
3. **flexible presence** -- `port_status` gates "present" on `present_glob` (any match under
   `dest_dir` -- disc/keep-ext ports) or `present_file` (an extracted marker -- unzip ports),
   falling back to `dest_dir/dest_name`. So a port whose launcher relocates/renames the drop still
   reports state correctly.

New `need` fields (all optional): `dest_keep_ext`, `whole_archive`, `unzip_into`,
`unzip_strip_top`, `present_glob`, `present_file`. See the 6 recipes in `ident.py` for live examples.

Recipe facts captured on-device (drop target is under `<roms>/<portdir>/`):

| Port | portdir | Drop target dir | What the user supplies | Ownership |
|------|---------|-----------------|------------------------|-----------|
| Dusklight (TP) | `ports/zelda-dusklight` | port root (keep ext) | TP GC **USA** disc `.rvz/.iso/.ciso/.gcm/.nkit.iso` | GC ROM |
| Half-Life | `ports/Half-Life` | `valve/` (unzip) | the Steam `valve/` folder (app 70), zipped | Steam-owned |
| Morrowind (OpenMW) | `ports/openmw` | `data/` (unzip) | the `Data Files/` folder (app 22320), zipped | Steam-owned |
| GTA III | `ports/gta3` | port root (unzip) | all files of the **classic 2001** game (not Definitive) | Steam/RGL |
| GTA Vice City | `ports/gtavc` | port root (unzip) | all files of the **classic 2002** game (not Definitive) | Steam/RGL |
| Jedi Academy | `ports/JediAcademy` | `base/` (unzip) | `assets0.pk3` + `assets1.pk3` + `assets2.pk3` | disc/Steam |

### HARD device requirements found while testing

- **Dusklight needs a Vulkan driver + glibc >= 2.41.** The RG DS has Mali-G52 Vulkan (Panfrost
  ICD present) and glibc 2.41 -- it runs (v1.4.1, Aurora Vulkan backend, disc read directly, 3D
  menu). There is **no GLES fallback** in Aurora; a device without Vulkan cannot run this port.
  The manifest can't express "needs Vulkan", so gate it in the Ports-tab copy if shipping widely.

### THE placement lesson (why a port can look "broken on the bottom screen")

Native ports carry their **own** wayland `app_id` (`dev.twilitrealm.dusk`, `pd.arm64`,
`love.aarch64`, ...), not `com.libretro.RetroArch`. The catalog already handles this: launching a
`ports/` game through the catalog hits `_sa_layout == "port"` -> `_place_game_sa_top()` discovers
the live window and moves it to **DSI-2 (the TOP panel)**, fullscreen+focus. **But that placement
only happens on the catalog launch path.** Running a port's `.sh` directly over SSH (a bare
`bash "Foo.sh"`) bypasses it, so the window is born on whatever output has focus -- DSI-1, the
BOTTOM touch panel -- and looks broken. Always test ports **through the catalog** (drop a path into
`/tmp/catlaunch`, or tap it on-device), never by running the `.sh` by hand, or you'll chase a
placement "bug" that isn't one. Confirmed live 2026-07-09: Perfect Dark via catlaunch -> `pd.arm64`
on DSI-2 (top), lowerdeck-catalog on DSI-1 (bottom). Correct.
