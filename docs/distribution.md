# Distributing and setting up RGOS

I want to hand someone an RGOS card they can flash and have working in a few minutes, on
Windows or a Mac, without a scary "unknown publisher" warning and without me writing and
signing a native app for three platforms. The way RGOS does that: a stock flasher writes the
bytes, a small web page collects the setup, and a one-shot service on the device ties the two
together at first boot.

## Flashing with stock Raspberry Pi Imager

Raspberry Pi Imager is signed by the Raspberry Pi Foundation, so Windows SmartScreen and macOS
Gatekeeper already trust it. No warning, nothing to click through. I point it at a hosted RGOS
list so RGOS shows up with its own name and icon, with Stable and Nightly channels:

    rpi-imager --repo https://downloads.rgos.example/os_list.json

or in the GUI: the gear icon -> App Options -> Content Repository -> EDIT -> use a custom URL ->
the same link -> APPLY & RESTART.

**Why I don't fork the Imager.** Forking it throws away the Foundation's signature, so every user
is back to the SmartScreen/Gatekeeper warning I was trying to avoid. A paid code-signing
certificate doesn't fix that anymore either: the instant-trust EV bypass went away in March 2024,
so a fresh cert sits in reputation jail for weeks before SmartScreen stops warning on it. And the
Imager's customization panel (the Wi-Fi / SSH / user fields) is hardcoded, so I can't add a
ScreenScraper or RetroAchievements field to it without forking. A fork costs the signature *and*
still can't hold the fields I need. The setup page below does the fields instead.

**Alternates.** balenaEtcher on the desktop and EtchDroid on Android (USB-OTG) both flash the raw
`.img` with no manifest and no Pi-model filter. They're the fallback, and EtchDroid is the only
option from a phone.

### The os_list.json

Two files, both in the repo root and uploaded to the download host:

- `os_list.json` is the top-level list. It defines the RG DS as a selectable device and has one
  RGOS entry that points, via `subitems_url`, at the channel file.
- `rgos-channels.json` holds the Stable and Nightly image entries. Imager fetches it lazily when
  you open the RGOS group. I split them because inline `subitems` had bugs before Imager 1.7;
  `subitems_url` is the documented-safe way to nest. The `imager` metadata block belongs only in
  the top-level file, never in the channel file.

**The load-bearing detail is `extract_sha256`.** Imager hashes the *decompressed* image as it
writes and compares it to `extract_sha256`. On a mismatch it doesn't just stop -- it aborts the
write and invalidates the partition table, on purpose, so you get a card that obviously needs a
re-flash instead of a half-written image that boots wrong. So that hash has to be exact, and it's
the hash of the `.img`, not the `.img.xz`. `extract_size` is the exact uncompressed byte count.
Get either wrong and every single write fails.

The committed channel file ships with zeroed hashes and zero sizes on purpose -- a half-finished
manifest can't flash anything. At release, compute the real values and fill them in:

    xz -dc rgos-stable.img.xz | sha256sum     # -> extract_sha256
    xz -dc rgos-stable.img.xz | wc -c         # -> extract_size (bytes)
    stat -c %s rgos-stable.img.xz             # -> image_download_size
    sha256sum rgos-stable.img.xz              # -> image_download_sha256

`init_format` is `"none"`. That turns the Imager customization panel *off* for RGOS, deliberately:
those fields are Raspberry Pi OS's, they write a Pi `firstrun.sh` that RGOS doesn't run, and they
can't hold the accounts RGOS needs. RGOS does its own setup instead.

**The one rough edge:** Imager is built around Raspberry Pi models, and the RG DS isn't one. The
`os_list.json` defines a custom "Anbernic RG DS" device so it appears in the device list, but this
is the Pi-centric corner of the format. Validate that the manifest loads and the device shows in a
current Imager before any public release, and tell users that Etcher, which has no device list at
all, always works as a fallback.

## Setup: a static web page, not the Imager panel

`setup/index.html` is plain HTML and JavaScript with no server behind it. Open it in Chrome or
Edge, fill in Wi-Fi, ScreenScraper, and RetroAchievements (and a time zone), and it writes one
file -- `rgos-setup.conf` -- onto the card.

**Why a web page holds the fields.** It has no field limit, where Imager's panel is hardcoded to
its own list. And a web page is exempt from SmartScreen and Gatekeeper entirely: there's no
executable to sign, so there's no warning to begin with. That gives me a place for the explainer
and the RGOS-specific accounts the Imager panel could never hold, for nothing.

**Privacy.** Everything stays in the browser. The page makes zero network requests, and that's
enforced with a Content-Security-Policy that forbids outbound connections -- so it's auditable,
not just a claim. Wi-Fi and account passwords never leave the computer. The file is plain text;
you can read it before you flash.

**How it writes the file.** It uses the File System Access API (`showDirectoryPicker`): you pick
the card, it writes `rgos-setup.conf` onto it with the right name, so the file can't end up in
Downloads by mistake. That API is Chrome/Edge desktop only -- Firefox, Safari, and every phone
browser don't have it -- so the page also has a plain Download button that drops the same file in
your Downloads folder to drag onto the card. Either path produces an identical file.

### The rgos-setup.conf schema

`KEY=VALUE`, one per line, LF line endings. The first-boot reader splits on the first `=` only (so
a password can contain `=`), strips a trailing CR from Windows-written files, and never *sources*
the file -- a password could contain shell metacharacters, and sourcing would run them. Every key
is optional; skip Wi-Fi and you can set it up on the device.

| Key | Goes to |
|---|---|
| `WIFI_SSID`, `WIFI_PSK`, `WIFI_COUNTRY` | the network, applied at first boot |
| `SS_USER`, `SS_PASSWORD` | your ScreenScraper login |
| `RA_USERNAME`, `RA_PASSWORD` | your RetroAchievements login |
| `TIMEZONE` | the device clock (e.g. `America/New_York`) |

## First boot: read it, apply it, delete it

`rgos-firstboot.service` is a one-shot systemd unit baked into the image
(`image/systemd/rgos-firstboot.service` runs `image/firstboot/rgos-firstboot.sh`, installed at
`/usr/lib/rgos/`). It runs once, and only if `rgos-setup.conf` is present and the setup hasn't
already happened.

**Why a relay service at all -- why not have the page write the real Wi-Fi config directly?**
Because the card has two partitions: a small FAT one, mounted read-only at `/flash`, and a big
ext4 one at `/storage`. A desktop or a browser can only see and write the FAT partition -- Windows
can't even mount ext4. But the Wi-Fi profile and the account logins live on the ext4 side, and
Wi-Fi has to be brought up through the live network stack, not just dropped in as a file. So the
page writes one file to the FAT partition, and the service -- running on the device, with access
to both partitions and the network -- reads it and puts each piece where it belongs.

What it does with each piece:

- **Wi-Fi.** This ROCKNIX build runs NetworkManager with the iwd backend, not connman. (Older
  LibreELEC-family guides will tell you to drop a connman `.config`; this build moved off connman,
  so that's a dead end -- I checked on the device.) The clean path is ROCKNIX's own settings plus
  its `wifictl` helper: set `wifi.ssid` / `wifi.key` / `wifi.country`, enable Wi-Fi, and let
  `wifictl connect` do the `nmcli` call. Using the distro's own helper means I'm not guessing how
  it wants the profile written.
- **Logins.** ScreenScraper and RetroAchievements go into `/storage/lowerdeck/config.local.json`,
  the frontend's own gitignored override file. RetroAchievements *also* gets written into
  `retroarch.cfg`, because that's where RetroArch reads it to unlock achievements during play.
- **Cleanup.** It deletes `rgos-setup.conf` so the passwords don't sit on the card afterward.
  `/flash` is read-only, so it remounts it writable just long enough to remove the file. It also
  drops a marker on `/storage` so setup never runs twice even if that delete fails on some card --
  the marker, not the missing file, is the real run-once guard.

ScreenScraper is the one account that isn't really optional: RGOS ships its own ScreenScraper
`devid`, but each user signs in with their own account, because the no-account free tier is
throttled down to nearly useless.

## The on-device wizard (the fallback) -- DESIGNED, NOT BUILT

**This does not exist yet.** It is the intended fallback for anyone whose browser lacks the
File System Access API -- Firefox, Safari, and every phone browser -- so it matters, and until
it lands those users have to write `/storage/rgos-setup.conf` onto the card by hand.

The design: the same fields, set on the RG DS's own screens with the on-screen keyboard, written
to `/storage/rgos-setup.conf` -- which the same first-boot reader already picks up. One reader,
two ways to feed it. It's the same shape as the dev flow's `provision-rgds.sh`: drop a config,
lay the files.

The read side is real -- `image/firstboot/rgos-firstboot.sh` already looks for the file on the
FAT boot partition and falls back to `/storage`. Only the writer is missing.

## End to end

1. Flash RGOS with Raspberry Pi Imager (custom repo) or Etcher.
2. Open the setup page, fill it in, save `rgos-setup.conf` to the card -- or skip it and use the
   on-device wizard.
3. Put the card in, power on. First boot joins Wi-Fi, signs you in, deletes the file, and gets out
   of the way.
