# Ports

Ports are PC games running natively on the handheld -- no emulator. RGOS treats them as
first-class citizens of the dual-screen catalog: launch from the library like any game, the
port reveals fullscreen on the top screen, the bottom screen keeps the now-playing controls,
and quit is clean. On stock firmware for this device most of this doesn't work at all; making
ports behave was a real chunk of this project.

## How you install one

Two paths:

1. **Wireless Transfer (the easy one).** Open the portal from Settings, go to the Ports tab,
   and drop the file the port asks for -- a ROM, a disc image, or your own game files from GOG
   or Steam. The portal knows each port's recipe: it verifies the file, places it, extracts
   archives where needed, and builds assets on the device. Drop the file, it works.
2. **The PortMaster CLI** over SSH (`harbourmaster install <port>.zip`), for anything not in
   the portal's recipe list yet.

RGOS never ships game data. Every port needs files you own -- that's the deal, and it's why
some ports below say "bring your own."

## Verified on this device

Every port here was launched, revealed, and played on the actual hardware -- not assumed
from a compatibility list.

| Port | You supply | Notes |
|---|---|---|
| Balatro | your Balatro purchase | 640x480 patch applied by the recipe |
| The Binding of Isaac: Rebirth | Steam Linux build (Afterbirth+) | needs the exact pinned depot build |
| Undertale | your Undertale purchase (Linux assets) | |
| Fallout 1 | your game files | |
| Fallout 2 | your game files | |
| Gravity Circuit | your game files | |
| Ship of Harkinian (Ocarina of Time) | OoT ROM (NTSC 1.2) | portal builds the o2r on-device |
| 2 Ship 2 Harkinian (Majora's Mask) | MM ROM (US) | portal builds the o2r on-device |
| Pokemon Fire Ash | free fan game | |
| PokeWilds | free fan game | |
| RVGL (Re-Volt) | your game files | |
| Nazi Zombies Portable | free | |
| Chip 'n Dale Rescue Rangers | your game files | armhf build runs fine here |
| Beat2x | free | |
| FreeDink | free | |
| Moonlight | a gaming PC to stream from | pairs like any Moonlight client |
| The Simpsons: Hit & Run | your game files | native ARM64 community build |
| Cave Story | free | |
| Dusklight (Twilight Princess) | your TP USA GameCube disc image | Vulkan-only port; runs on this GPU |
| Perfect Dark | your PD ROM (USA Rev 1) | |
| SpaghettiKart (Mario Kart 64) | your MK64 ROM (USA) | |
| Half-Life | your Steam Half-Life files | full menu + game via xash3d |
| OpenCrossing (Animal Crossing) | your AC USA GameCube disc image | first launch compiles shaders, be patient |

Installed and waiting on your files (launcher works, data is yours to bring): GTA III,
GTA Vice City, Jedi Academy.

## Known broken

- **Papers, Please** -- crashes in its runtime's keyboard layer on this base. The data and
  recipe are correct; it needs a runtime fix, not user action.
- **Morrowind (OpenMW)** -- needs desktop OpenGL that this device's GPU driver doesn't
  provide. Data stages fine; it'll work only if the driver situation ever changes.

## One useful surprise

Ports built only for 32-bit ARM (armhf) often run here unmodified -- the base ships a full
32-bit compatibility layer. If a port says it needs different hardware, it can be worth
trying anyway before writing it off.
