# FAQ

**Where do the games come from?**
You supply your own ROMs, BIOS files, and game files. RGOS ships none of that and never will.
The Wireless Transfer portal and the SD card are how your files get onto the device.

**Is this legal?**
The firmware is GPL and every upstream project is credited in `ATTRIBUTIONS.md` with its
license. It is distributed free and never sold with hardware, because some bundled emulator
cores are non-commercial. What you load onto it is on you.

**What device does it run on?**
One device: the Anbernic RG DS. Nothing else is targeted or tested. That's a v1 policy, not an
accident -- the whole point is building around this specific pair of screens
(`docs/architecture.md` explains the model).

**Why can't I pick my own emulator cores?**
Because I sync saves between handhelds, and save states only survive that if the core versions
match. My RG DS shares a save mesh with a TrimUI Brick and an RG34XX SP (both on Knulli) and a
Steam Deck -- put a state down on one, pick it up on another. That only works if every device is
running the same core build, so RGOS pins its cores to the ones that line up across those
firmwares, and they survive updates too. Letting each install drift its core versions quietly
breaks the mesh, so it's a deliberate trade. If you want full core control, stock ROCKNIX is the
right firmware for you.

**Will an update wipe my stuff?**
The update design has three tiers: software updates apply from the menu in seconds with no
reboot, system updates need a reboot, and only structural changes need a reflash. User data is
never touched by the first two. The updater itself isn't built yet -- see `ROADMAP.md`.

**What about a reflash?**
A reflash rewrites the card, so pull your saves first (the Wireless Transfer portal can export
them, and if you run the Syncthing mesh they already live on your other machines). The update
tiers exist specifically so reflashes stay rare.

**Scraping asks for a ScreenScraper login. Why?**
Box-art scraping runs against ScreenScraper's API, and their quota is per-user account.
Create a free account and log in once from the Scrape tab; the device does the rest.

**Does voice search send my voice anywhere?**
No. Recognition runs entirely on the device (vosk, offline). Nothing leaves the handheld.