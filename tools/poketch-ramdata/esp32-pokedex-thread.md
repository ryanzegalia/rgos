# ESP32 PokeDex (in-game data)
by u/Weird_Marionberry_47 | score 198 | 17 comments | url: https://v.redd.it/lvuimv58snch1

## POST BODY
I've been working on a Pokédex companion for the LilyGO T-Deck (ESP32-S3), and I'd love to hear your thoughts and ideas (this is my first Reddit post!).

The project uses a backend written in Go.

It automatically detects the emulator that's currently running and streams live game data to the T-Deck over Wi-Fi.

Current features

- Automatic emulator detection.

- Real-time wild Pokémon information (HP, level, moves, IVs, held items, etc.).

- Pokémon sprites and assets stored locally on the T-Deck's microSD card.

- Displays your current position on the Johto or Kanto map whenever you're outside of battle.

- Full Twitch chat integration, allowing you to read and send messages directly from the device.

- [Update 1] Configure Wi-Fi, ip, port and Twitch channel from options menu.

The goal is to create a real companion device that enhances the Pokémon experience without modifying the game itself.

I'm still actively developing it, so I'd really appreciate any suggestions.

If you were using a device like this while playing Pokémon, what features would you like to see? I'd love to hear any ideas that could make it even more useful.

I'm also thinking about porting it to a round ESP32 display/keychain that should be arriving soon.

If there's enough interest, I'd be happy to make a short demo video and open-source parts of the project.

### [Vagranter] (score 2)
Yooo! Love seeing another t-deck in the wild. Did you stick with tft_eSPI? I ripped some really nice closeups from 'pokemon pinball' Pokedex entries that I'm using in my own project. If you want the BMPs, hit me up.

  ### [Weird_Marionberry_47] (score 1)
  Yes, I am using TFT_eSPI, I had to give the SD card its own SPI peripheral to avoid conflicts while displaying some images (weird line artifacts not loading).
  Thank you for the proposal on the BMPs but on crystal I would have empty spaces due to the extended rooster of Pokémon.
  
  I love seeing original projects on T-Deck's.

    ### [Vagranter] (score 1)
    I wish I'd thought of extending the hardware like that. Instead, I wrote a whole "load screen" routine to batch load from the SD card. 

### [bmorcelli] (score 2)
Woooow.. loved it!!

### [OutrageousWarning550] (score 2)
Please show off more in a youtube video and if possible please post a dyi guide on github I would love to replay classics and having twitch integration is amazing. Keep up the awesome work!

  ### [Weird_Marionberry_47] (score 1)
  I am planning on doing a video on updates, and posting soruce + firmware files for the t-deck.

### [BlueDit1001] (score 2)
Very cool!

### [Comprehensive_Eye805] (score 1)
Is it Arduino?

  ### [Weird_Marionberry_47] (score 3)
  It is an ESP32-S3, Lilygo T-Deck is the name of the device for full harware specs.

### [coleskidmore] (score 1)
this is such a cool idea, the twitch chat integration is a nice touch. would love to see shiny detection with some kind of alert since that seems like a natural fit for a companion device like this. definitely open source it if you can, feels like something the community would run with

  ### [Weird_Marionberry_47] (score 3)
  I have made shiny detectors on my uno r4 since I used to have a bot shiny hunting.
  I'll think about adding that alert for that specific case since I still haven't played with this thing's microphone yet.
  I will have to check the rules about self promos here on reddit, but the idea is to make a video about it and publish on GitHub.

### [Yawodo] (score 1)
So cool! I'm kinda new to the hobby but would this work on my handheld emulator a Miyoo Mini+?, I can't quite tell if there is a physical connection here (USB-C for example or if it's connected over WiFi).

And would it work with rom-hacks or just the vanilla games for now.

Super impressed!

  ### [Weird_Marionberry_47] (score 2)
  I am also new to embedded, this is my very first ESP32 program (I have mild experience with arduino but only basic and always network oriented tcp, http..., so c++ and wirings are not my strength, well at least not yet)  
  I'am digging more into FreeRTOS but my strength is at system programming and automations so I am trying to bring that into embedded systems (if that even makes sense).
  
  Now back on topic, this uses Wi-Fi for exchanging data.
  
  I have 3 implementations for the backend but the one I use the most now when it comes to http (the one in this project) is written in Go.  
  I have another rest implementation in Java SpringBoot, but the one I use the most is written in AutoHotkey v1 (a library I normally use locally but I have examples that allow it to connect externally via HTTP, TCP, SSE, WebSocket and IPC via WM\_COPYDATA, sending periodical updates), it's name is EmuHook, I have mostly demo videos uploaded, made them public just recently.
  
  The ESP32 just does periodic checks to the /data endpoint and receives a JSON with current stats, the backend queries the emulator and retrieves the set of values specified.  
  It supports a few emulators by previously made memory maps for each emulator, so it gets a consistent way to work with emulated games's memory, it also supports pc native processes ie: fan games.
  
  I have also tried with gen3 although from then onwards it is a bit harder to get the data (DMA, encrypted memory, suffling...) and it works the same once those tidbits are sorted out.  
  Some gen3 romhacks based on the decomp should be fairly easy to do since afaik they removed encryption.  
  This one works with a few romhacks that do not change original wild pokemon addresses IIRC perfect crystal, crystal clear and (don't quite quote me on this last ones) polished crystal and sour crystal (if it's not directly compatible, I may make another one since those two I want to play them).
  
  About the Miyoo, not straight out of the box. My method uses an external program to query the emulators, in case of the Miyoo, if it's the plus version or one with wifi/bluetooth it may be able to work if you can have background task querying the emu or adding a rest server to the source of the emulator itself which I don't know if that would be an easy task or not.
  
  TLDR:
  
  \- Connection type: Wi-Fi
  
  \- Would it work with rom-hacks: YES
  
  \- Would work on my handheld emulator a Miyoo Mini+: Doable with patience I guess

### [Lambchop012] (score 1)
Would love a demo on how Todo this.

Is it compatible with fan games if the user (me) uploaded/changed the correct files on the esp32?

  ### [Weird_Marionberry_47] (score 2)
  I am planning a video on this.
  What would need to be changed is the backend, the program that hooks onto the emulator.
  But yes, it already supports some romhacka that do not change the memory layout for wild pokemons.

### [Dull-Marketing-661] (score 0)
Repo?

  ### [Weird_Marionberry_47] (score 1)
  I don't have a repo for this one yet.
  I have public repos on similar setup for backend memory API and Arduino UNO R4 Wifi boards at https://github.com/elModo7
