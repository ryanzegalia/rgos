#!/usr/bin/env python3
"""Poketch pre-deploy self-test (workstation, no SDL / no device needed).

1. compiles every poketch module
2. static data sanity (species/typechart/moves/learnsets/charmaps/profiles)
3. gen3 mon encrypt->decode round trip (validates shuffle + XOR + checksum)
4. gen4/5 mon encrypt->decode round trip (validates LCRNG + perm convention)
5. gen1/2 text decode + math spot checks

Usage: python tools/poketch_selftest.py
"""
import json
import os
import py_compile
import struct
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
LD = os.path.join(HERE, "..", "storage", "lowerdeck")
PK = os.path.join(LD, "poketch")
sys.path.insert(0, PK)

FAIL = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  {detail}" if detail else ""))
    if not cond:
        FAIL.append(name)


# 1. compile everything ------------------------------------------------------
for f in ("readers.py", "pokemath.py", "gametext.py", "registry.py",
          "decoders.py", "poller.py", "maprender.py", "mapview.py"):
    try:
        py_compile.compile(os.path.join(PK, f), doraise=True)
        ok = True
    except py_compile.PyCompileError as e:
        ok = False
        print(e)
    check(f"compile {f}", ok)
for f in ("poketch_skin.py", "poketch_view.py", "poketch_native.py",
          "scroll.py", "catalog.py"):
    try:
        py_compile.compile(os.path.join(LD, f), doraise=True)
        ok = True
    except py_compile.PyCompileError as e:
        ok = False
        print(e)
    check(f"compile {f}", ok)

# 2. static data -------------------------------------------------------------
import pokemath

pika = pokemath.species(25)
check("species #25", pika is not None and pika["name"] == "Pikachu",
      str(pika)[:60])
check("pikachu types", pokemath.species_types(25, 2) == ["electric"])
check("clefairy gen2 = normal", pokemath.species_types(35, 2) == ["normal"])
check("clefairy now = fairy", pokemath.species_types(35, 6) == ["fairy"])
check("magnemite gen1 electric-only", pokemath.species_types(81, 1) == ["electric"])
check("magnemite gen2 steel", "steel" in pokemath.species_types(81, 2))
check("gen1 chart: ghost vs psychic = 0",
      pokemath.type_multiplier("ghost", ["psychic"], 1) == 0.0)
check("gen2 chart: ghost vs psychic = 2",
      pokemath.type_multiplier("ghost", ["psychic"], 2) == 2.0)
check("move 53 flamethrower", pokemath.move_name(53) == "Flamethrower")
ls = pokemath.learnset(1, 1)
check("bulbasaur gen1 learnset", len(ls) > 3, str(ls[:4]))
check("catch pct full-hp mewtwo low",
      (pokemath.catch_pct(3, 150, 300, 300) or 0) < 5)
check("catch pct 1hp slp caterpie high",
      (pokemath.catch_pct(3, 10, 30, 1, "slp") or 0) > 60)

import registry as reg

r = reg.registry()
check("profiles loaded", len(r.get("profiles", {})) >= 12,
      f"{len(r.get('profiles', {}))} profiles")
check("ds gamecodes", r.get("ds_gamecode", {}).get("CPUE") == "platinum_us")
em = reg.profile_by_id("emerald_us")
check("emerald profile device", em and em["device"].endswith("NAV"), em and em["device"])

# 3. gen3 round trip ----------------------------------------------------------
import decoders
from decoders import _decode_mon3

G3 = em["monspec"]


def build_gen3_mon(pid, otid, species_internal, level=17, hp=31, maxhp=44):
    order = G3["g3_orders"][pid % 24]
    G = bytearray(12)
    G[0:2] = struct.pack("<H", species_internal)
    G[2:4] = struct.pack("<H", 0)              # item
    G[4:8] = struct.pack("<I", 5000)           # exp
    G[9] = 100                                 # friendship
    A = bytearray(12)
    A[0:2] = struct.pack("<H", 33)             # tackle
    A[8] = 35                                  # pp
    E = bytearray(12)
    E[0] = 10
    M = bytearray(12)
    ivword = (31) | (20 << 5) | (15 << 10) | (7 << 15) | (31 << 20) | (3 << 25)
    M[4:8] = struct.pack("<I", ivword)
    blocks = {"G": G, "A": A, "E": E, "M": M}
    plain = b"".join(bytes(blocks[c]) for c in order)
    checksum = sum(struct.unpack("<24H", plain)) & 0xFFFF
    key = pid ^ otid
    enc = b"".join(struct.pack("<I", struct.unpack("<I", plain[i:i + 4])[0] ^ key)
                   for i in range(0, 48, 4))
    m = bytearray(100)
    m[0:4] = struct.pack("<I", pid)
    m[4:8] = struct.pack("<I", otid)
    m[8:18] = b"\xbc\xbd\xbe\xff\x00\x00\x00\x00\x00\x00"   # nick "ABC"
    m[28:30] = struct.pack("<H", checksum)
    m[32:80] = enc
    pf = G3["party_fields"]
    m[pf["status"]] = 0
    m[pf["level"]] = level
    m[pf["hp"]:pf["hp"] + 2] = struct.pack("<H", hp)
    m[pf["max_hp"]:pf["max_hp"] + 2] = struct.pack("<H", maxhp)
    return bytes(m)


mon = _decode_mon3(build_gen3_mon(0xDEADBEEF, 0x12345678, 277), G3)
check("gen3 decode species (internal 277 -> Treecko 252)",
      mon is not None and mon["dex"] == 252, mon and mon["name"])
check("gen3 level/hp", mon and mon["level"] == 17 and mon["hp"] == 31)
check("gen3 ivs", mon and mon["ivs"]["hp"] == 31 and mon["ivs"]["spe"] == 7,
      mon and str(mon["ivs"]))
check("gen3 move", mon and mon["moves"][0][0] == 33 and mon["moves"][0][1] == 35)
check("gen3 friendship", mon and mon.get("friendship") == 100)
# shiny: pid chosen so tid^sid^pidhi^pidlo < 8
# tid=0x1234 (otid lo), sid=0x5678 (otid hi); pidhi=0x1234 -> pidlo must be
# tid^sid^pidhi^3 = 0x5678^3 = 0x567B
pid = 0x1234567B
mon2 = _decode_mon3(build_gen3_mon(pid, 0x56781234, 1), G3)
check("gen3 shiny rule", mon2 is not None and mon2["shiny"], mon2 and mon2["name"])
# corrupted checksum -> None
bad = bytearray(build_gen3_mon(0xABCDEF01, 0x11111111, 25))
bad[40] ^= 0xFF
check("gen3 checksum gate", _decode_mon3(bytes(bad), G3) is None)

# 4. gen4/5 round trip ---------------------------------------------------------
from decoders import decode_pkm45, PERMS, _lcrng_words


def build_g45_mon(pid, tid, sid, species, era=4, level=30, hp=77, maxhp=90):
    A = bytearray(32)
    A[0:2] = struct.pack("<H", species)
    A[4:6] = struct.pack("<H", tid)
    A[6:8] = struct.pack("<H", sid)
    A[0x0C] = 120                               # friendship
    A[0x10] = 8                                 # hp EV
    B = bytearray(32)
    B[0:2] = struct.pack("<H", 85)              # thunderbolt... move id 85
    B[8] = 15                                   # pp
    ivword = (31) | (31 << 5) | (31 << 10) | (2 << 15) | (30 << 20) | (11 << 25)
    B[0x10:0x14] = struct.pack("<I", ivword)
    B[0x18] = 0x02                              # female
    B[0x19] = 3                                 # nature (gen5)
    C = bytearray(32)
    C[0:6] = "PIK".encode("utf-16-le")          # gen5 utf16 nick
    C[6:8] = b"\xff\xff"
    D = bytearray(32)
    D[0:4] = "OT".encode("utf-16-le")
    D[4:6] = b"\xff\xff"
    blocks = [bytes(A), bytes(B), bytes(C), bytes(D)]
    plain = b"".join(blocks)
    checksum = sum(struct.unpack("<64H", plain)) & 0xFFFF
    perm = PERMS[((pid >> 13) & 31) % 24]
    shuffled = b"".join(blocks[perm[i] - 1] for i in range(4))
    words = _lcrng_words(checksum, 64)
    enc = bytearray()
    for i in range(64):
        v = struct.unpack("<H", shuffled[i * 2:i * 2 + 2])[0] ^ words[i]
        enc += struct.pack("<H", v)
    mon_len = 236 if era == 4 else 220
    m = bytearray(mon_len)
    m[0:4] = struct.pack("<I", pid)
    m[6:8] = struct.pack("<H", checksum)
    m[8:136] = enc
    ext_len = mon_len - 0x88
    ext = bytearray(ext_len)
    ext[0] = 0x40                               # paralyzed
    ext[0x8C - 0x88] = level
    ext[0x8E - 0x88:0x8E - 0x88 + 2] = struct.pack("<H", hp)
    ext[0x90 - 0x88:0x90 - 0x88 + 2] = struct.pack("<H", maxhp)
    ew = _lcrng_words(pid, (ext_len + 1) // 2)
    for i in range((ext_len) // 2):
        v = struct.unpack("<H", ext[i * 2:i * 2 + 2])[0] ^ ew[i]
        m[0x88 + i * 2:0x88 + i * 2 + 2] = struct.pack("<H", v)
    return bytes(m)


m5 = decode_pkm45(build_g45_mon(0xC0FFEE11, 40000, 1234, 495, era=5), 5, 220)
check("gen5 decode species (Snivy 495)", m5 is not None and m5["dex"] == 495,
      m5 and m5["name"])
check("gen5 level/hp/status", m5 and m5["level"] == 30 and m5["hp"] == 77
      and m5["status"] == "par")
check("gen5 nature explicit", m5 and m5["nature"] == pokemath.NATURES[3])
check("gen5 gender F", m5 and m5["gender"] == "F")
check("gen5 nick utf16", m5 and m5["nick"] == "PIK", m5 and m5["nick"])
check("gen5 move", m5 and m5["moves"][0][0] == 85 and m5["moves"][0][1] == 15)
m4 = decode_pkm45(build_g45_mon(0x00000000 | 7, 7, 0, 25, era=4), 4, 236)
check("gen4 decode + shiny", m4 is not None and m4["dex"] == 25 and m4["shiny"],
      m4 and f"{m4['name']} shiny={m4['shiny']}")
bad = bytearray(build_g45_mon(0x5555AAAA, 1, 2, 100))
bad[20] ^= 0x55
check("gen45 checksum gate", decode_pkm45(bytes(bad), 4, 236) is None)

# 5. text + math ---------------------------------------------------------------
import gametext

check("gen12 text PIKACHU",
      gametext.gen12(bytes([0x8F, 0x88, 0x8A, 0x80, 0x82, 0x87, 0x94, 0x50]))
      == "PIKACHU")
check("gen2 shiny dvs", pokemath.shiny_gen2(0x2AAA) and
      not pokemath.shiny_gen2(0xFFFF))
check("hidden power gen3 max", pokemath.hidden_power_gen3plus(
    {"hp": 31, "atk": 31, "def": 31, "spe": 31, "spa": 31, "spd": 31})
    == ("dark", 70))

# 5b. REAL-DATA gen3 fixture (dumped from live FireRed on-device 2026-07-16).
# Synthetic round-trips can't catch a wrong-but-consistent permutation table:
# this mon (TATIS the Charmander, Scratch+Growl) decoded as "Caterpie with
# garbage moves" under the inverted g3_orders bug. Never remove this check.
_fr_raw = bytes.fromhex(
    "237021cab217ec0bcebbcec3cdffffffffff0202c0bbcecebfccff00bbc00000"
    "913fc8e3c2c3efea9167cdc19567cdc17467cdc1912acdc19167ccc09167cdc1"
    "9167cdc19b67e0c19167cdc1b14fcdc10000000006ff100015000c000a000b00"
    "0d000c00")
_fr_spec = json.load(open(os.path.join(PK, "data", "profiles.json")))[
    "profiles"]["firered_leafgreen_us"]["monspec"]
_fr = __import__("decoders")._decode_mon3(_fr_raw, _fr_spec)
check("gen3 REAL fixture species", _fr and _fr["dex"] == 4,
      _fr and _fr["name"])
check("gen3 REAL fixture moves", _fr and [x[0] for x in _fr["moves"]]
      == [10, 45, 0, 0], _fr and str(_fr["moves"]))
check("gen3 REAL fixture identity", _fr and _fr["nick"] == "TATIS"
      and _fr["level"] == 6 and _fr["hp"] == 16)

# 6. skin extractor core (no SDL) ----------------------------------------------
sys.path.insert(0, HERE)
import poketch_extract_gen3 as PX

# LZ77: 8 literals then one backref block (disp 7, len 8) -> 16 bytes
lz = bytes([0x10, 16, 0, 0, 0x00]) + b"ABCDEFGH" + bytes([0x80, 0x50, 0x07])
check("lz77 literal+backref", PX.lz77_decompress(lz, 0) == b"ABCDEFGH" * 2)
check("lz77 rejects bad header", PX.lz77_decompress(b"\x11\x10\x00\x00", 0)
      is None)
check("bgr555 palette decode", PX.decode_palette(
    struct.pack("<HHH", 0x001F, 0x03E0, 0x7C00))[:3]
    == [(255, 0, 0), (0, 255, 0), (0, 0, 255)])
# glued adjacent tables split on species-tag reset (normal|shiny palettes)
tbl = bytearray()
ents = []
for run in range(2):
    for tag in range(10):
        addr = 0x08000000 | (0x1000 + run * 128 + tag * 8)
        tbl += struct.pack("<IHH", addr, tag, 0)
        ents.append(addr & 0xFFFFFF)
runs = PX._split_by_tag(bytes(tbl), 0, ents)
check("tag-reset table split", len(runs) == 2 and
      len(runs[0][1]) == 10 and runs[1][0] == 80)

# 7. chrome extraction (native-skin font/frames) ------------------------------
for nf in ("poketch_chrome.py", "poketch_native.py"):
    try:
        py_compile.compile(os.path.join(LD, nf), doraise=True)
        check("compile " + nf, True)
    except py_compile.PyCompileError as e:
        print(e)
        check("compile " + nf, False)

# font locator on a synthetic ROM: glyphs at 0, u8 width table at 0x8000.
# A-Z glyphs get 4px of ink in the top row (2bpp MSB-first: v=0x5500).
srom = bytearray(0x8000 + 512 + 64)
for c in range(0xBB, 0xD5):
    struct.pack_into("<H", srom, c * 64, 0x5500)
for i in range(512):
    srom[0x8000 + i] = 6
font = PX.find_normal_font(bytes(srom))
check("chrome font locator", font == (0, 0x8000), str(font))
check("chrome glyph ink width", PX._glyph_ink_w(bytes(srom[:0x8000]), 0xBB) == 4)

# user-frame table locator on a synthetic ROM: 10 {gfx,pal} pairs,
# pal step 0x20, solid center tile, valid BGR555 palettes
from_ = bytearray(0x4000)
for fi in range(10):
    g, p = 0x100 + fi * 0x120, 0x2000 + fi * 0x20
    for k in range(16):
        struct.pack_into("<H", from_, p + k * 2, 0x1000 + k)
    from_[g + 128:g + 160] = b"\x11" * 32          # tile 4 solid
for fi in range(10):
    struct.pack_into("<II", from_, 0x3000 + fi * 8,
                     0x08000000 | (0x100 + fi * 0x120),
                     0x08000000 | (0x2000 + fi * 0x20))
frames = PX.find_user_frames(bytes(from_))
check("chrome frame-table locator", frames is not None and len(frames) == 10
      and frames[0] == (0x100, 0x2000), str(frames and frames[0]))

# 8. touch conversion (P0 infra + P1 battle menus) ----------------------------
try:
    py_compile.compile(os.path.join(PK, "touchconv.py"), doraise=True)
    check("compile touchconv.py", True)
except py_compile.PyCompileError as e:
    print(e)
    check("compile touchconv.py", False)
import touchconv as TC

# letterbox map: the 617x412 cutout at (11,6), MEASURED from the gba-shell
# overlay's alpha (2026-07-17). The old 2x-at-+80,+80 reading undersized every
# hitbox and pushed the bottom move slot (Ember) off its own box. Panel ABS
# range is 0..639/0..479, so panel px == screen px == these coords.
def _approx(got, want, tol=0.6):
    return got is not None and abs(got[0] - want[0]) <= tol \
        and abs(got[1] - want[1]) <= tol


check("letterbox origin", TC.letterbox_to_game(11, 6) == (0, 0))
check("letterbox centre", _approx(TC.letterbox_to_game(11 + 308, 6 + 206),
                                  (119.8, 80.0)),
      str(TC.letterbox_to_game(319, 212)))
check("letterbox far corner", _approx(TC.letterbox_to_game(627, 417),
                                      (239.6, 159.6), 1.0),
      str(TC.letterbox_to_game(627, 417)))
check("letterbox outside", TC.letterbox_to_game(5, 200) is None      # left of
      and TC.letterbox_to_game(628, 200) is None                     # right of
      and TC.letterbox_to_game(300, 5) is None                       # above
      and TC.letterbox_to_game(300, 419) is None)                    # below
# regression: Ember (bottom-left move, drawn ~panel 135,375) must map INTO the
# game's bottom move row. Under the old 2x/+80 map this landed at gy 148 on a
# rect that ended at 152 -- one sloppy px low and the tap died.
check("letterbox Ember lands in bottom row",
      _approx(TC.letterbox_to_game(135, 375), (48.2, 143.3), 1.0),
      str(TC.letterbox_to_game(135, 375)))

# tilemap de-banking: battle menus draw in 20-row banks (top=35 -> y 120)
check("win_rect bank1", TC.win_rect(
    {"left": 17, "top": 35, "w": 12, "h": 4}) == (136, 120, 232, 152))
check("win_rect bank2", TC.win_rect(
    {"left": 2, "top": 57, "w": 8, "h": 2}) == (16, 136, 80, 152))
check("win_rect bank0", TC.win_rect(
    {"left": 1, "top": 15, "w": 28, "h": 4}) == (8, 120, 232, 152))

# 2x2 quadrants carry the gen3 cursor convention (bit0=col, bit1=row)
quads = dict(TC.quadrant_targets((136, 120, 232, 152)))
check("quad FIGHT top-left", TC._hit(quads[0], 150, 125)
      and not TC._hit(quads[0], 200, 125))
check("quad BAG top-right", TC._hit(quads[1], 200, 125))
check("quad POKEMON bottom-left", TC._hit(quads[2], 150, 145))
check("quad RUN bottom-right", TC._hit(quads[3], 220, 148))
check("quad arrow gutter", TC._hit(quads[0], 130, 125),
      "cell widens left over the cursor arrow")

# dpad path: XOR walk, <=2 presses, exact directions
_paths = {(c, t): TC.dpad_path(c, t) for c in range(4) for t in range(4)}
check("path lengths", all(len(v) == bin(c ^ t).count("1")
      for (c, t), v in _paths.items()))
check("path 0->3", _paths[(0, 3)] == ["RIGHT", "DOWN"])
check("path 3->0", _paths[(3, 0)] == ["LEFT", "UP"])
check("path 1->2", _paths[(1, 2)] == ["LEFT", "DOWN"])
check("path 2->2 empty", _paths[(2, 2)] == [])

# profiles carry the touch block (generated, never hand-typed)
_fr_t = reg.profile_by_id("firered_us").get("touch") or {}
_em_t = reg.profile_by_id("emerald_us").get("touch") or {}
_need = {"windows", "bg0_y", "battle_comm", "action_cursor", "move_cursor",
         "battler_in_menu", "controller_funcs", "num_moves",
         "h_choose_action", "h_choose_move", "win_action_menu",
         "win_move_slots"}
check("firered touch block", _need <= set(_fr_t),
      f"missing {_need - set(_fr_t)}" if not _need <= set(_fr_t) else "")
check("emerald touch block", _need <= set(_em_t))
check("firered touch addrs", _fr_t.get("action_cursor") == 0x02023FF8
      and _fr_t.get("h_choose_action") == 0x0802E44C)
check("ruby has no touch block",
      "touch" not in (reg.profile_by_id("ruby_us") or {}))


class _StubRA:
    """Canned read_bus for context-resolver checks (addr -> bytes)."""

    def __init__(self, mem):
        self.mem = mem

    def read_bus(self, addr, n):
        v = self.mem.get(addr)
        return v[:n] if v is not None else None


def _ctx_with(bg0, ptr0, bim=0):
    tv = TC.TouchConverter()
    tv._tk = _fr_t
    funcs = struct.pack("<I", ptr0 | 1) + b"\x00" * 12   # THUMB bit set
    tv._ra = _StubRA({
        _fr_t["controller_funcs"]: funcs,
        _fr_t["battler_in_menu"]: bytes([bim]),
        _fr_t["bg0_y"]: struct.pack("<H", bg0),
    })
    return tv._context()


check("ctx action", _ctx_with(160, _fr_t["h_choose_action"]) == ("action", 0))
check("ctx move", _ctx_with(320, _fr_t["h_choose_move"]) == ("move", 0))
check("ctx bank mismatch", _ctx_with(0, _fr_t["h_choose_action"]) == ("", 0),
      "handler set but message bank showing -> no fire")
check("ctx foreign func", _ctx_with(160, 0x08030624) == ("", 0))

# move targets: one window per slot, empties skipped via gNumberOfMovesToChoose
_wins = bytearray(b"\xff" + b"\x00" * 11) * 32
for wi, (lf, tp, w, h) in {2: (17, 35, 12, 4), 3: (2, 55, 8, 2),
                           4: (11, 55, 8, 2), 5: (2, 57, 8, 2),
                           6: (11, 57, 8, 2)}.items():
    _wins[wi * 12:wi * 12 + 5] = bytes([0, lf, tp, w, h])
_tv = TC.TouchConverter()
_tv._tk = _fr_t
_tv._ra = _StubRA({_fr_t["windows"]: bytes(_wins),
                   _fr_t["num_moves"]: b"\x03"})
_ck, _tg = _tv._targets("move", 0)
check("move targets skip empty slot", _ck == "move_cursor"
      and [t for t, _ in _tg] == [0, 1, 2], str([t for t, _ in _tg]))
# gapless quadrants, NOT the raw text windows: columns meet at the x80/x88 gap
# midpoint (84), col0 runs out to the screen edge, the bottom row runs 8px past
# the box. Raw windows left dead gaps a thumb kept landing in.
_tgd = dict(_tg)
check("move quad slot1 (top-right)", _tgd[1] == (84, 120, 152, 136),
      str(_tgd[1]))
check("move quad slot0 reaches left edge", _tgd[0] == (0, 120, 84, 136),
      str(_tgd[0]))
check("move quad slot2 (Ember) is tall + reaches left edge",
      _tgd[2] == (0, 136, 84, 160), str(_tgd[2]))
check("move quads are gapless in x", _tgd[0][2] == _tgd[1][0])
check("move quads are gapless in y", _tgd[0][3] == _tgd[2][1])
check("move quads never reach the PP/TYPE box (x>152)",
      max(r[2] for r in _tgd.values()) == 152)
# a sloppy low-left Ember tap (the exact real-world miss) must resolve to slot2
check("Ember tap resolves to slot2", TC._hit(_tgd[2], 30.7, 147.2)
      and not TC._hit(_tgd[0], 30.7, 147.2))
_ck2, _tg2 = _tv._targets("action", 0)
check("action targets", _ck2 == "action_cursor" and len(_tg2) == 4)

# evdev tap parser on synthetic MT protocol-B streams (X arrives before Y --
# the stream shape that misread taps as swipes until the SYN-frame fix)
_taps = []
_rd_touch = TC.TopTouch(lambda x, y: _taps.append((x, y)))
_stt = {"slot": 0, "x": 0, "y": 0, "down_xy": None, "down_t": 0.0,
        "active": False, "moved": 0.0}


def _ev(t, c, v):
    return struct.pack(TC._EV_FMT, 0, 0, t, c, v)


_rd_touch._feed(_stt, _ev(3, 0x39, 9) + _ev(3, 0x35, 400) +
                _ev(3, 0x36, 336) + _ev(0, 0, 0) +
                _ev(3, 0x39, -1) + _ev(0, 0, 0))
check("tap parser: injected tap", _taps == [(400, 336)], str(_taps))
_taps.clear()
_rd_touch._feed(_stt, _ev(3, 0x39, 10) + _ev(3, 0x35, 100) +
                _ev(3, 0x36, 100) + _ev(0, 0, 0) +
                _ev(3, 0x35, 220) + _ev(0, 0, 0) +   # drag 120px right
                _ev(3, 0x39, -1) + _ev(0, 0, 0))
check("tap parser: swipe drops", _taps == [], str(_taps))
_taps.clear()
_rd_touch._feed(_stt, _ev(3, 0x2F, 1) + _ev(3, 0x39, 11) +
                _ev(3, 0x35, 50) + _ev(3, 0x36, 50) + _ev(0, 0, 0) +
                _ev(3, 0x2F, 0) + _ev(0, 0, 0))
check("tap parser: slot-1 ignored", _taps == [], str(_taps))

# test-device locator on a captured /proc/bus/input/devices block
_proc_blob = (
    'I: Bus=0019 Vendor=0001 Product=0001 Version=0100\n'
    'N: Name="rocknix-singleadc-joypad"\n'
    'H: Handlers=event7 js0\n\n'
    'I: Bus=0003 Vendor=1209 Product=5052 Version=0001\n'
    'N: Name="poketch-test-touch"\n'
    'P: Phys=\nS: Sysfs=/devices/virtual/input/input13\nU: Uniq=\n'
    'H: Handlers=event8 \nB: PROP=0\nB: EV=b\n'
    'B: KEY=400 0 0 0 0 0\nB: ABS=260800000000003\n')
_found = TC.find_test_node(_proc_blob)
check("test-node locator", _found == "/dev/input/event8", str(_found))
check("test-node locator no-match", TC.find_test_node(
    _proc_blob.replace("poketch-test-touch", "other")) is None)

# 9. P2 dialog tap-to-advance: printer-wait decode + fire guard ---------------
_pr = (_fr_t.get("printer") or {})
check("firered printer block", _pr.get("stride") == 0x24
      and _pr.get("count") == 32 and _pr.get("wait_states") == [1, 2, 3],
      str(_pr))
check("emerald printer block",
      (_em_t.get("printer") or {}).get("wait_states") == [1, 2, 3])


def _printer(char_ptr=0, active=0, state=0):
    e = bytearray(0x24)
    e[0:4] = struct.pack("<I", char_ptr)
    e[0x1B] = active
    e[0x1C] = state
    return bytes(e)


# slot2 mirrors the live capture (\p wait, state 2). Sound wait (5), timed
# pause (6) and an INACTIVE printer with a stale wait state must never count.
_pblob = (_printer() + _printer(0x083FDABD, 1, 0) +      # printing
          _printer(0x020229A1, 1, 2) +                   # \p arrow wait
          _printer(0x08111111, 1, 5) +                   # sound wait
          _printer(0x08222222, 1, 6) +                   # timed pause
          _printer(0x08333333, 0, 2)) + _printer() * 26  # stale inactive
check("printer wait decode", TC.find_dialog_wait(_pblob, _pr)
      == (2, 0x020229A1), str(TC.find_dialog_wait(_pblob, _pr)))
check("printer wait state1", TC.find_dialog_wait(
    _printer(0x08000010, 1, 1) + _printer() * 31, _pr) == (0, 0x08000010))
check("printer wait state3", TC.find_dialog_wait(
    _printer() + _printer(0x08000020, 1, 3) + _printer() * 30, _pr)
    == (1, 0x08000020))
check("printer scroll-anim not wait", TC.find_dialog_wait(
    _printer(0x08000030, 1, 4) + _printer() * 31, _pr) is None)
check("printer idle none", TC.find_dialog_wait(_printer() * 32, _pr) is None)


def _ctx_ra(bg0, ptr0, printers):
    tv = TC.TouchConverter()
    tv._tk = _fr_t
    tv._ra = _StubRA({
        _fr_t["controller_funcs"]: struct.pack("<I", ptr0 | 1) + b"\x00" * 12,
        _fr_t["battler_in_menu"]: b"\x00",
        _fr_t["bg0_y"]: struct.pack("<H", bg0),
        _fr_t["text_printers"]: printers,
    })
    return tv


_tvd = _ctx_ra(0, 0x08030624, _pblob)
check("ctx dialog", _tvd._context() == ("dialog", 2)
      and _tvd._dlg_wait == (2, 0x020229A1))
_tvb = _ctx_ra(160, _fr_t["h_choose_action"], _pblob)
check("ctx action beats dialog", _tvb._context() == ("action", 0))
check("ctx idle printers -> none",
      _ctx_ra(0, 0x08030624, _printer() * 32)._context() == ("", 0))


class _StubPad:
    def __init__(self):
        self.presses = []

    def press(self, code, hold=0):
        self.presses.append(code)


_tvg = _ctx_ra(0, 0x08030624, _pblob)
_tvg._pad = _StubPad()
_tvg._convert(120, 80)                     # tap anywhere -> one A
check("dialog tap fires A", _tvg._pad.presses == [TC.BTN_A],
      str(_tvg._pad.presses))
_tvg._convert(30, 20)                      # same wait id, immediate re-tap
check("dialog double-tap absorbed", _tvg._pad.presses == [TC.BTN_A])
_tvg._dlg_fired = (_tvg._dlg_fired[0], time.time() - 2 * TC.DLG_REFIRE_S)
_tvg._convert(200, 140)                    # same wait, stale -> recovery
check("dialog stale refire allowed",
      _tvg._pad.presses == [TC.BTN_A, TC.BTN_A])

# 10. P3 start menu / yes-no / generic sMenu (built, UNARMED pending device) ---
# profiles carry the generated P3 blocks
check("firered start_menu block",
      {"start_cursor", "start_num", "start_order", "start_win"}
      <= set((_fr_t.get("start_menu") or {})), str(_fr_t.get("start_menu")))
check("firered menu block",
      (_fr_t.get("menu") or {}).get("base") == 0x0203ADE4
      and (_fr_t.get("menu") or {}).get("off", {}).get("cursor_off") == 2,
      str(_fr_t.get("menu")))
check("emerald start_menu block (aliased syms)",
      {"start_cursor", "start_num", "start_order", "start_win"}
      <= set((_em_t.get("start_menu") or {})))
check("ruby has no P3 blocks",
      "start_menu" not in (reg.profile_by_id("ruby_us") or {}).get("touch", {}))

# P3 stays DARK while unarmed: _context must never return a menu context
check("P3 start armed, menu disarmed by default",
      TC.P3_ARMED is True and TC.P3_MENU_ARMED is False)

# vgrid geometry: row-major linear index, cols=1 vertical + 2x2 grid
_vq = dict(TC.vgrid_targets((0, 0, 64, 64), 2, 1))
check("vgrid vertical rows", len(_vq) == 2 and TC._hit(_vq[0], 30, 10)
      and TC._hit(_vq[1], 30, 50) and not TC._hit(_vq[0], 30, 50))
check("vgrid arrow gutter", TC._hit(_vq[0], -4, 10))
_gq = dict(TC.vgrid_targets((0, 0, 64, 64), 2, 2))
check("vgrid 2x2 index order", len(_gq) == 4
      and TC._hit(_gq[0], 10, 10) and TC._hit(_gq[1], 50, 10)
      and TC._hit(_gq[2], 10, 50) and TC._hit(_gq[3], 50, 50))

# grid_path: vertical collapse (cols=1) + true grid walk
check("grid_path down", TC.grid_path(0, 3, 1) == ["DOWN"] * 3)
check("grid_path up", TC.grid_path(3, 0, 1) == ["UP"] * 3)
check("grid_path noop", TC.grid_path(2, 2, 1) == [])
check("grid_path 3-col", TC.grid_path(0, 5, 3) == ["DOWN", "RIGHT", "RIGHT"])
check("grid_path 3-col back", TC.grid_path(5, 0, 3) == ["UP", "LEFT", "LEFT"])

# parse_menu: s8 cursor/min/max, u8 windowid/columns/rows
_moff = _fr_t["menu"]["off"]


def _menu_blob(cursor, mn, mx, wid, cols, rows):
    b = bytearray(12)
    b[_moff["cursor_off"]] = cursor & 0xFF
    b[_moff["min_off"]] = mn & 0xFF
    b[_moff["max_off"]] = mx & 0xFF
    b[_moff["windowid_off"]] = wid
    b[_moff["columns_off"]] = cols
    b[_moff["rows_off"]] = rows
    return bytes(b)


_pm = TC.parse_menu(_menu_blob(1, 0, 1, 8, 1, 2), _moff)
check("parse_menu decode", _pm == {"cursor": 1, "min": 0, "max": 1,
      "windowid": 8, "columns": 1, "rows": 2}, str(_pm))
check("parse_menu s8 negative",
      TC.parse_menu(_menu_blob(0xFF, 0, 3, 0, 1, 4), _moff)["cursor"] == -1)
check("parse_menu short blob", TC.parse_menu(b"\x00" * 4, _moff) is None)


def _p3_ra(winmap, extra):
    """gWindows blob (idx->(bg,left,top,w,h)) + absolute-addr overrides."""
    wb = bytearray(b"\xff" + b"\x00" * 11) * 32
    for idx, (bg, lf, tp, w, h) in winmap.items():
        wb[idx * 12:idx * 12 + 5] = bytes([bg, lf, tp, w, h])
    mem = {_fr_t["windows"]: bytes(wb)}
    mem.update(extra)
    tv = TC.TouchConverter()
    tv._tk = _fr_t
    tv._ra = _StubRA(mem)
    return tv


# --- start menu resolver + walk: 6-row list in window 6, rect y16..112.
# The detector needs sStartMenuCallback == StartCB_HandleInput (device-derived
# guard that rules out the party/bag sub-screens where the windowId lingers).
_smk = _fr_t["start_menu"]
check("firered start_menu has callback guard",
      "start_cb" in _smk and "start_cb_input" in _smk)
_scb_ok = struct.pack("<I", _smk["start_cb_input"] | 1)   # THUMB bit set
_scb_bad = struct.pack("<I", 0x0806F461 | 1)              # StartMenuPokemonCallback


def _sm_ra(winmap, win=6, num=6, cur=0, cb=None):
    return _p3_ra(winmap, {
        _smk["start_win"]: bytes([win]), _smk["start_num"]: bytes([num]),
        _smk["start_cursor"]: bytes([cur]),
        _smk["start_cb"]: cb if cb is not None else _scb_ok})


_tvsm = _sm_ra({6: (0, 1, 2, 12, 12)})
check("p3 startmenu detect", _tvsm._p3_context() == ("startmenu", 6)
      and _tvsm._start == (6, 6, 0), str(_tvsm._p3_context()))
# window 6 rect = win_rect_plain(left1,top2,w12,h12) = (8,16,104,112); 6 rows @16px.
# INSTANT-SELECT sim: model the game -- write_bus sets the cursor cell, read_bus
# returns it, A is recorded. A tapped row must WRITE the cursor = that row (no
# d-pad presses) then fire exactly one A. Device-verified: the A-handler selects
# by the written cursor var, not the visual arrow.
_cell = [0]
_simwin = bytearray(b"\xff" + b"\x00" * 11) * 32
_simwin[6 * 12:6 * 12 + 5] = bytes([0, 1, 2, 12, 12])   # win6: rect (8,16,104,112)
_simbase = {
    _fr_t["windows"]: bytes(_simwin),
    _fr_t["controller_funcs"]: struct.pack("<I", 0x08030624 | 1) + b"\0" * 12,
    _fr_t["battler_in_menu"]: b"\x00", _fr_t["bg0_y"]: struct.pack("<H", 0),
    _fr_t["text_printers"]: _printer() * 32,
    _smk["start_win"]: b"\x06", _smk["start_num"]: b"\x06", _smk["start_cb"]: _scb_ok,
}


class _SimRA:
    def read_bus(self, addr, n):
        if addr == _smk["start_cursor"]:
            return bytes([_cell[0]])
        return _simbase.get(addr)

    def write_bus(self, addr, data):
        if addr == _smk["start_cursor"]:
            _cell[0] = data[0]
        return True


class _SimPad:
    def __init__(self):
        self.presses = []

    def press(self, code, hold=0):
        self.presses.append(code)


def _sim_tap(y, cur0):
    _cell[0] = cur0
    tc = TC.TouchConverter()
    tc._tk = _fr_t
    tc._ra = _SimRA()
    tc._pad = _SimPad()
    tc._context()                       # sets self._start from the sim RA
    tc._convert_menu("startmenu", 6, 40, y, time.time())
    return tc._pad.presses


# tap EXIT (bottom row 5, y96..112) from cursor 0 -> write cursor=5, one A, NO d-pad
_p = _sim_tap(104, 0)
check("p3 instant-select last row: write cursor + single A, no walk",
      _cell[0] == 5 and _p == [TC.BTN_A], f"cell={_cell[0]} presses={_p}")
# tap POKEMON (row0, y16..32) from cursor 5 -> write cursor=0, one A
_p = _sim_tap(24, 5)
check("p3 instant-select first row", _cell[0] == 0 and _p == [TC.BTN_A],
      f"cell={_cell[0]} presses={_p}")
# tap the row the cursor is already on -> no write needed, still one A
_p = _sim_tap(72, 3)                    # row3 y64..80, cursor already 3
check("p3 instant-select same row fires A without a write",
      _cell[0] == 3 and _p == [TC.BTN_A], f"cell={_cell[0]} presses={_p}")
# THE party-screen false-positive guard: windowId still points at a LIVE window
# but sStartMenuCallback flipped to StartMenuPokemonCallback -> must NOT fire.
check("p3 startmenu fail-closed in sub-screen (callback flipped)",
      _sm_ra({6: (0, 1, 2, 12, 12)}, cb=_scb_bad)._p3_context() == ("", 0))
# window gone -> no context (fail closed)
check("p3 startmenu fail-closed on dead window",
      _sm_ra({})._p3_context() == ("", 0))
check("p3 startmenu fail-closed cursor>=rows",
      _sm_ra({6: (0, 1, 2, 12, 12)}, num=2, cur=5)._p3_context() == ("", 0))
# Emerald lacks the guard addrs -> start menu stays dark (fail closed)
_em_sm = dict(_em_t)
check("emerald start menu dark (no callback guard)",
      "start_cb" not in (_em_t.get("start_menu") or {}))

_mk = _fr_t["menu"]
# YES/NO is ARMED unconditionally on the window-identity gate (sMenu.windowid ==
# sYesNoWindowId, live, max==1) -- device-verified 2026-07-17, no arm flag.
_tvyn = _p3_ra({8: (0, 20, 14, 8, 4)}, {
    _mk["base"]: _menu_blob(0, 0, 1, 8, 1, 2), _mk["yesno_win"]: b"\x08"})
check("p3 yesno detect (armed, window-identity)",
      _tvyn._p3_context() == ("yesno", 8), str(_tvyn._p3_context()))
# yes/no fail-closed: the yes/no window is gone
check("p3 yesno fail-closed on dead window",
      _p3_ra({}, {_mk["base"]: _menu_blob(0, 0, 1, 8, 1, 2),
                  _mk["yesno_win"]: b"\x08"})._p3_context() == ("", 0))
# yes/no fail-closed: a LIVE sMenu window that ISN'T the yes/no window (stale
# sMenu pointing at some other live window) must NOT read as a yes/no
check("p3 yesno fail-closed when sMenu.win != sYesNoWindowId",
      _p3_ra({8: (0, 1, 2, 8, 4)}, {_mk["base"]: _menu_blob(0, 0, 1, 8, 1, 2),
                                    _mk["yesno_win"]: b"\x02"})._p3_context() == ("", 0))
# MULTICHOICE (max>1, not the yes/no window) stays behind P3_MENU_ARMED
_tvmc = _p3_ra({8: (0, 1, 2, 14, 8)}, {
    _mk["base"]: _menu_blob(0, 0, 3, 8, 1, 4), _mk["yesno_win"]: b"\xff"})
check("p3 multichoice dark when disarmed", _tvmc._p3_context() == ("", 0))
TC.P3_MENU_ARMED = True
try:
    check("p3 multichoice detect when armed",
          _tvmc._p3_context() == ("menu", 8))
finally:
    TC.P3_MENU_ARMED = False

# --- _context precedence: battle beats a P3 yes/no; a lone yes/no surfaces
_tvpri = _ctx_ra(160, _fr_t["h_choose_action"], _pblob)
check("battle action beats P3 yesno", _tvpri._context() == ("action", 0))
_tvarm = _p3_ra({8: (0, 20, 14, 8, 4)}, {
    _fr_t["controller_funcs"]: struct.pack("<I", 0x08030624 | 1) + b"\0" * 12,
    _fr_t["battler_in_menu"]: b"\x00",
    _fr_t["bg0_y"]: struct.pack("<H", 0),
    _fr_t["text_printers"]: _printer() * 32,
    _mk["base"]: _menu_blob(0, 0, 1, 8, 1, 2), _mk["yesno_win"]: b"\x08"})
check("_context surfaces yesno (no arm flag needed)",
      _tvarm._context() == ("yesno", 8))
check("P3 arm flags at module default (start+yesno on, multichoice off)",
      TC.P3_ARMED is True and TC.P3_MENU_ARMED is False)

# 9. Pillar 2 border + area encounters ---------------------------------------
for nf in ("border_link.py", "encounters.py", "wl_layer.py",
           "native_chrome_cairo.py", "notify_bus.py"):
    try:
        py_compile.compile(os.path.join(PK, nf), doraise=True)
        check("compile " + nf, True)
    except py_compile.PyCompileError as e:
        print(e)
        check("compile " + nf, False)
try:
    py_compile.compile(os.path.join(LD, "poketch_border.py"), doraise=True)
    check("compile poketch_border.py", True)
except py_compile.PyCompileError as e:
    print(e)
    check("compile poketch_border.py", False)

import tempfile

# wild-header discovery on a synthetic ROM: 24 headers + terminator, land
# info on every map, water info on map 3.1 only
wrom = bytearray(0x3000)
land_slots, water_slots = 0x100, 0x200
for i, (mn, mx, sp) in enumerate([(2, 4, 16), (3, 5, 16), (2, 4, 19),
                                  (3, 5, 19), (4, 4, 19), (5, 5, 19),
                                  (3, 3, 10), (4, 4, 10), (5, 5, 13),
                                  (6, 6, 13), (4, 5, 25), (5, 5, 25)]):
    struct.pack_into("<BBH", wrom, land_slots + i * 4, mn, mx, sp)
for i in range(5):
    struct.pack_into("<BBH", wrom, water_slots + i * 4, 5, 20, 72)
land_info, water_info = 0x400, 0x410
wrom[land_info] = 20
struct.pack_into("<I", wrom, land_info + 4, 0x08000000 | land_slots)
wrom[water_info] = 4
struct.pack_into("<I", wrom, water_info + 4, 0x08000000 | water_slots)
wtable = 0x1000
for e in range(24):
    pos = wtable + e * 20
    wrom[pos], wrom[pos + 1] = 3, e
    struct.pack_into("<I", wrom, pos + 4, 0x08000000 | land_info)
    if e == 1:
        struct.pack_into("<I", wrom, pos + 8, 0x08000000 | water_info)
wrom[wtable + 24 * 20:wtable + 24 * 20 + 20] = \
    b"\xff\xff\x00\x00" + b"\x00" * 16
whit = PX.find_wild_headers(bytes(wrom))
check("wild-header locator", whit == (wtable, 24), str(whit))
with tempfile.TemporaryDirectory() as td:
    wmaps = PX.extract_encounters(bytes(wrom), td)
    check("wild extract maps", wmaps is not None and len(wmaps) == 24
          and "3.1" in wmaps and "water" in wmaps["3.1"])
    check("wild extract land table",
          wmaps["3.0"]["land"]["rate"] == 20
          and wmaps["3.0"]["land"]["slots"][0] == [2, 4, 16])
    # AreaIndex aggregation over the freshly written cache
    with open(os.path.join(td, "manifest.json"), "w") as f:
        json.dump({"internal_to_dex": {"16": 16, "19": 19, "10": 10,
                                       "13": 13, "25": 25, "72": 72}}, f)
    import encounters as ENC
    ai = ENC.AreaIndex(td)
    check("area index loads", ai.ok)
    ag = ai.for_map(3, 0)
    check("area map has land, no water", ag is not None and "land" in ag
          and "water" not in ag)
    mons = ag["land"]["mons"]
    check("area aggregation dedupes + sums pct",
          mons[0]["dex"] == 16 and mons[0]["pct"] == 40
          and mons[0]["min"] == 2 and mons[0]["max"] == 5, str(mons[0]))
    check("area aggregation sorted by odds",
          [m["pct"] for m in mons] == sorted(
              [m["pct"] for m in mons], reverse=True))
    ag1 = ai.for_map(3, 1)
    check("area water present on 3.1", ag1 is not None and "water" in ag1
          and ag1["water"]["mons"][0]["dex"] == 72)
    check("area unknown map -> None", ai.for_map(9, 9) is None)

# fishing rods: three separate 100% machines, aggregated per rod
with tempfile.TemporaryDirectory() as td:
    fish_slots = [[5, 10, 129], [5, 10, 129],                  # old 70/30
                  [5, 15, 129], [5, 15, 118], [5, 15, 118],    # good 60/20/20
                  [10, 30, 130], [10, 30, 60], [10, 30, 61],   # super 40/40/15
                  [10, 30, 130], [10, 30, 147]]                #       /4/1
    with open(os.path.join(td, "encounters.json"), "w") as f:
        json.dump({"maps": {"1.2": {"fish": {"rate": 30,
                                             "slots": fish_slots}}}}, f)
    ai = ENC.AreaIndex(td)
    ag = ai.for_map(1, 2)
    rods = (ag or {}).get("fish", {}).get("rods") or {}
    check("fish rods present", set(rods) == {"old", "good", "super"},
          str(sorted(rods)))
    old = rods.get("old", {}).get("mons") or []
    check("old rod aggregates to 100%",
          len(old) == 1 and old[0]["dex"] == 129 and old[0]["pct"] == 100,
          str(old))
    good = rods.get("good", {}).get("mons") or []
    check("good rod split 60/40",
          [(m["dex"], m["pct"]) for m in good] == [(129, 60), (118, 40)],
          str(good))
    sup = rods.get("super", {}).get("mons") or []
    check("super rod sums dup slots",
          sup and sup[0]["dex"] == 130 and sup[0]["pct"] == 44, str(sup))
    check("fish mons stays the super rod (back-compat)",
          ag["fish"]["mons"] == rods["super"]["mons"])
    secs = ENC.roster_sections(ag)
    check("roster splits fishing into keyed rod tiers",
          [(s[0], s[1]) for s in secs] == [("fish.old", "OLD ROD"),
                                          ("fish.good", "GOOD ROD"),
                                          ("fish.super", "SUPER ROD")],
          str([s[:2] for s in secs]))

# border viewport marker parse + nav-band tap routing (no RA, no device)
with tempfile.TemporaryDirectory() as td:
    marker = os.path.join(td, "pb.applied")
    with open(marker, "w") as f:
        f.write("gba 0 0 640 426\n")
    TC.BORDER_MARKER = marker
    _tvb = TC.TouchConverter()
    check("border vp parse", _tvb._border_vp() == (0, 0, 640, 426),
          str(_tvb._border_vp()))
    navs = []
    _tvb.nav_cb = lambda px, pw: navs.append((px, pw))
    _tvb._on_tap(320, 450)                      # in the freed 54px band
    check("border nav tap routes to cb", navs == [(320, 640)], str(navs))
    _tvb._on_tap(320, 200)                      # in the game rect: no nav
    check("border game tap skips cb", len(navs) == 1)
    os.remove(marker)
    check("border vp gone after marker removal", _tvb._border_vp() is None)

# border_link control-file write + view sync (daemon never spawned: the
# runtime marker is absent, so update() stays in the stopped branch)
import border_link as BL
_blk = BL.BorderLink()
check("border VIEW_TO_TAB covers the deck views",
      list(BL.VIEW_TO_TAB) == ["wild", "party", "trainer", "log", "map"]
      and BL.NAV_TABS == ["WILD", "PARTY", "CARD", "LOG", "MAP"])
BL.LIVE_MARKER = os.path.join(tempfile.gettempdir(), "pb-none-such")
_blk.update({"era": 3}, "ra", {}, {})
check("border stays down without the runtime marker",
      _blk._proc is None and _blk._last is None)

# 10. deck SAVE button gating (no device, no RA) ------------------------------
_tsv = TC.TouchConverter()
check("save refused with no profile", _tsv.request_save() is False)
_tsv._tk = {"start_menu": {"start_cursor": 1, "start_num": 2,
                           "start_order": 3, "start_win": 4}}
check("save unavailable without the callback guard (Emerald shape)",
      _tsv.save_available() is False)
_tsv._tk = _fr_t
check("save available on the FR touch block", _tsv.save_available() is True)
check("save constants decomp-grounded",
      TC.STARTMENU_SAVE == 4 and TC.BTN_START == 0x13B)

# 11. MAP view minimap (synthetic memory, no device) --------------------------
# 17x16 VMap (2x2 real map after the 7-tile margin crop): grass / water on the
# primary tileset, one collision tile, one secondary-tileset walkable tile
_mm = {}
_mm[0x100] = struct.pack("<iiI", 17, 16, 0x02010000)      # gBackupMapLayout
grid = bytearray(struct.pack("<H", 0x0C00) * (17 * 16))   # default: blocked
for (gx, gy2, v) in ((7, 7, 0x0000), (8, 7, 0x0001),
                     (7, 8, 0x0C02), (8, 8, 0x0002)):
    struct.pack_into("<H", grid, 2 * (gy2 * 17 + gx), v)
_mm[0x02010000] = bytes(grid)
_mm[0x200] = struct.pack("<I", 0x08000100)                # gMapHeader.mapLayout
_mm[0x08000110] = struct.pack("<I", 0x08000200)           # primary tileset
_mm[0x08000114] = struct.pack("<I", 0x08000300)           # secondary tileset
_mm[0x08000214] = struct.pack("<I", 0x08000400)           # primary attrs
_mm[0x08000314] = struct.pack("<I", 0x08000500)           # secondary attrs
_mm[0x08000400] = struct.pack("<II", 1 << 24, 2 << 24)    # enc land / water


def _mread(addr, n):
    out = bytearray(n)
    for base, data in _mm.items():
        lo, hi = max(addr, base), min(addr + n, base + len(data))
        if lo < hi:
            out[lo - addr:hi - addr] = data[lo - base:hi - base]
    return bytes(out)


_mg = decoders.map_grid_gen3(
    _mread, {"backup_layout": 0x100, "map_header": 0x200, "primary_count": 2})
check("map grid builds from the layout chase", _mg is not None
      and _mg["w"] == 2 and _mg["h"] == 2, str(_mg))
check("map grid classifies grass/water/blocked/walk",
      _mg is not None and _mg["cells"] == bytes([2, 3, 0, 1]),
      str(list(_mg["cells"]) if _mg else None))
check("map grid fails closed without the chase",
      decoders.map_grid_gen3(_mread, None) is None)

# 12. encounter LOG persistence + relative-time formatting --------------------
check("fmt_ago tiers", (pokemath.fmt_ago(12), pokemath.fmt_ago(300),
                        pokemath.fmt_ago(7200), pokemath.fmt_ago(200000))
      == ("12s", "5m", "2h", "2d"))
import poller as _POLL
_POLL.LOG_DIR = tempfile.mkdtemp()
_pl = _POLL.PoketchPoller()
_pl.rom_key = {"crc": "84ee4776", "gamecode": ""}
_pl._load_log()
_pl.session["log"] = [[1000.0, 16, False, 3], [900.0, 19, True, 4]]
_pl._persist_log()
_pl.session = _pl._fresh_session()        # simulate a relaunch
_pl._log_key = None
_pl._load_log()
check("log journal survives a relaunch (per-ROM persist)",
      _pl.session["log"] == [[1000.0, 16, False, 3], [900.0, 19, True, 4]],
      str(_pl.session["log"]))
_pl.rom_key = {"crc": "deadbeef", "gamecode": ""}
_pl._log_key = None
_pl._load_log()
check("a different ROM starts with an empty journal",
      _pl.session["log"] == [])

# 13. real-tile map render core (synthetic ROM, no device) --------------------
import maprender as _MR
# a 2x2 map, one 16x16 metatile filling the primary tileset. Build a tiny ROM
# with a MapLayout -> map grid + one primary tileset (2 tiles: idx0 transparent
# grid clears to color, idx1 solid palette color).
_ROM = 0x08000000
mem = {}
def _put(a, b): mem[a] = b
# primary tileset tiles: raw (uncompressed marker: header byte != 0x10). tile 1
# = all pixel value 1. 2 tiles * 32 bytes.
tiles = bytearray(NUM := 0)
_tiles = bytes(32) + bytes([0x11] * 32)          # tile0 zeros, tile1 all idx1
_put(0x08001000, b"\x00" + _tiles[1:])           # header byte 0x00 = "not lz77"
# actually store the whole raw slab at the tiles ptr; _tileset reads a slab
_put(0x08001000, _tiles + bytes(640 * 32))
# palette: color1 = pure red (BGR555 0x001F)
pal = bytearray(32)
pal[2], pal[3] = 0x1F, 0x00
_put(0x08002000, bytes(pal) + bytes(15 * 32))
# metatile 0: bottom-left tile = tile1/pal0, others tile0. 8 u16.
mt = struct.pack("<8H", 1, 0, 0, 0, 0, 0, 0, 0)
_put(0x08003000, mt + bytes(639 * 16))
# tileset struct @0x08004000: isComp=0, tiles@+4, pals@+8, meta@+0x0c
ts = struct.pack("<BBH", 0, 0, 0) + struct.pack("<III", 0x08001000, 0x08002000,
                                                0x08003000) + bytes(8)
_put(0x08004000, ts)
# map grid @0x08005000: 2x2 all metatile 0
_put(0x08005000, struct.pack("<4H", 0, 0, 0, 0))
# MapLayout @0x08006000: w=2 h=2 border map@0x5000 prim@0x4000 sec@0x4000
_put(0x08006000, struct.pack("<ii", 2, 2) + struct.pack("<III",
     0, 0x08005000, 0x08004000) + struct.pack("<I", 0x08004000))

def _memread(addr, n):
    out = bytearray(n)
    for base, data in mem.items():
        lo, hi = max(addr, base), min(addr + n, base + len(data))
        if lo < hi:
            out[lo - addr:hi - addr] = data[lo - base:hi - base]
    return bytes(out)

_res = _MR.render_map(_memread, 0x08006000)
check("map render returns sized rgba", _res is not None
      and _res[0] == 32 and _res[1] == 32, str(_res[:2] if _res else None))
if _res:
    w_, h_, rgba = _res
    # entry[0] draws the top-left 8x8 (tile1/pal color1 = red); (8,0) is tile0
    red = rgba[(2 * w_ + 2) * 4:(2 * w_ + 2) * 4 + 3]
    blk = rgba[(2 * w_ + 10) * 4:(2 * w_ + 10) * 4 + 3]
    check("map render composites the right tile+palette",
          red == bytes([255, 0, 0]) and blk == bytes([0, 0, 0]),
          "red=%s blk=%s" % (list(red), list(blk)))
check("map render fails closed on a bad layout ptr",
      _MR.render_map(_memread, 0x02000000) is None)

# 13b. ROM-file reader (fast bake source) crc-gate ---------------------------
import binascii as _bx
_rombuf = bytes(range(256)) * 16                  # 4096 deterministic bytes
_romdir = tempfile.mkdtemp()
_rompath = os.path.join(_romdir, "x.gba")
with open(_rompath, "wb") as _rf:
    _rf.write(_rombuf)
_romcrc = "%08x" % (_bx.crc32(_rombuf) & 0xFFFFFFFF)
_rd = _MR.rom_file_reader(_rompath, _romcrc)
check("rom_file_reader crc match -> reader over ROM space",
      _rd is not None and _rd(0x08000000, 4) == _rombuf[:4]
      and _rd(0x08000010, 2) == _rombuf[0x10:0x12], str(_rd))
check("rom_file_reader crc miss -> None (no bad-ROM bake)",
      _MR.rom_file_reader(_rompath, "deadbeef") is None)
check("rom_file_reader out-of-ROM addr -> None",
      _rd is not None and _rd(0x02000000, 4) is None)

# 13c. map event tables (trainers / hidden items / warps) --------------------
# synthetic MapHeader -> MapEvents -> one trainer object (script = trainerbattle
# id 7), one warp, one hidden item; verify the ROM struct parse.
_obj = bytearray(0x18)
_obj[0], _obj[1], _obj[9] = 1, 5, 9                 # localId, gfx, movementType
struct.pack_into("<h", _obj, 4, 3)                  # x
struct.pack_into("<h", _obj, 6, 4)                  # y
struct.pack_into("<H", _obj, 0x0C, 1)               # trainerType (!=0 = trainer)
struct.pack_into("<H", _obj, 0x0E, 2)               # trainerRange
struct.pack_into("<I", _obj, 0x10, 0x08007500)      # script ptr
struct.pack_into("<H", _obj, 0x14, 0x0100)          # flagId
_ball = bytearray(0x18)                             # 2nd object = visible item ball
_ball[1] = 0x5C                                     # OBJ_EVENT_GFX_ITEM_BALL
struct.pack_into("<h", _ball, 4, 8)                 # x
struct.pack_into("<h", _ball, 6, 9)                 # y
struct.pack_into("<H", _ball, 0x14, 0x0140)         # flagId = collected flag
_bg = bytearray(0x0C)
struct.pack_into("<H", _bg, 0, 6)                   # x
struct.pack_into("<H", _bg, 2, 7)                   # y
_bg[5] = 7                                          # BG kind = hidden item
struct.pack_into("<I", _bg, 8, (1 << 24) | (2 << 16) | 4)   # qty1 flag2 item4
_put(0x08007000, struct.pack("<II", 0, 0x08007100))         # MapHeader.events@+4
_put(0x08007100, struct.pack("<4B", 2, 1, 0, 1) +           # 2 objects, 1 warp, 1 bg
     struct.pack("<IIII", 0x08007200, 0x08007300, 0, 0x08007400))
_put(0x08007200, bytes(_obj) + bytes(_ball))                # trainer + item ball
_put(0x08007300, struct.pack("<hhBBBB", 10, 11, 0, 0, 0, 0))   # warp
_put(0x08007400, bytes(_bg))
_put(0x08007500, bytes([0x5C, 0x00]) + struct.pack("<H", 7) + bytes(4))  # script
_ev = _MR.read_map_events(_memread, 0x08007000)
_ev_hidden = [it for it in (_ev["items"] if _ev else []) if it.get("hidden")]
_ev_balls = [it for it in (_ev["items"] if _ev else []) if it.get("ball")]
check("map events: trainer parsed + tid from trainerbattle script",
      bool(_ev) and len(_ev["trainers"]) == 1
      and _ev["trainers"][0]["x"] == 3 and _ev["trainers"][0]["y"] == 4
      and _ev["trainers"][0]["tid"] == 7 and _ev["trainers"][0]["rng"] == 2,
      str(_ev["trainers"] if _ev else None))
check("map events: hidden item item/flag/qty unpacked",
      len(_ev_hidden) == 1 and _ev_hidden[0]["item"] == 4
      and _ev_hidden[0]["flag"] == 2 and _ev_hidden[0]["qty"] == 1
      and _ev_hidden[0]["x"] == 6 and _ev_hidden[0]["y"] == 7,
      str(_ev_hidden))
check("map events: visible item ball (gfx 0x5C) detected with its flag",
      len(_ev_balls) == 1 and _ev_balls[0]["x"] == 8 and _ev_balls[0]["y"] == 9
      and _ev_balls[0]["flag"] == 0x0140,
      str(_ev_balls))
check("map events: warp parsed",
      bool(_ev) and len(_ev["warps"]) == 1
      and _ev["warps"][0]["x"] == 10 and _ev["warps"][0]["y"] == 11)
check("map events fails closed on a bad header ptr",
      _MR.read_map_events(_memread, 0x02000000) is None)

# 13d. overworld object SPRITE decode (real ROM assets for the overlay markers)-
# gObjectEventGraphicsInfoPointers[gfx] -> ObjectEventGraphicsInfo -> images[0]
# -> 4bpp tiles + a paletteTag -> sObjectEventSpritePalettes. Build a 16x16
# (2x2 tile) sprite whose top-left tile is colour1 (red) and the rest colour0
# (transparent), and verify the struct-offset chain + the decoded RGBA.
_GFX = 3
_put(0x08008000 + _GFX * 4, struct.pack("<I", 0x08008100))     # gfx ptr -> info
_info = bytearray(0x20)
struct.pack_into("<H", _info, 0x02, 0x1234)                    # paletteTag
struct.pack_into("<h", _info, 0x08, 16)                        # width
struct.pack_into("<h", _info, 0x0A, 16)                        # height
struct.pack_into("<I", _info, 0x1C, 0x08008200)               # images*
_put(0x08008100, bytes(_info))
_put(0x08008200, struct.pack("<II", 0x08008300, 0x80))         # frame0 data,size
# tiles: tile0 all colour1 (0x11 packs two idx-1 nibbles), tiles 1-3 colour0
_put(0x08008300, bytes([0x11] * 32) + bytes(96))
# palette table: entry0 {data, tag=0x1234}; palette: colour1 = red (BGR555 0x1F)
_put(0x08008400, struct.pack("<IHH", 0x08008500, 0x1234, 0))
_owpal = bytearray(32)
_owpal[2], _owpal[3] = 0x1F, 0x00
_put(0x08008500, bytes(_owpal))
_spr = _MR.read_ow_sprite(_memread, 0x08008000, 0x08008400, _GFX)
check("ow sprite decodes to native size", _spr is not None
      and _spr[0] == 16 and _spr[1] == 16, str(_spr[:2] if _spr else None))
if _spr:
    _sw, _sh, _srgba = _spr
    _p00 = _srgba[0:4]                                         # top-left pixel
    _p80 = _srgba[8 * 4:8 * 4 + 4]                             # (8,0) = tile1
    check("ow sprite: colour1 opaque red, colour0 transparent",
          _p00 == bytes([255, 0, 0, 255]) and _p80[3] == 0,
          "p00=%s p80=%s" % (list(_p00), list(_p80)))
check("ow sprite fails closed on a non-ROM gfx table",
      _MR.read_ow_sprite(_memread, 0x02000000, 0x08008400, _GFX) is None)
check("ow sprite fails closed when the palette tag is absent",
      _MR.read_ow_sprite(_memread, 0x08008000, 0x08009000, _GFX) is None)

# 14. MapView pan / zoom / follow (pure logic, no SDL) ------------------------
sys.path.insert(0, LD)                 # scroll.py lives beside the deck modules
import mapview as _MV
_mv = _MV.MapView()
# 320x160 source (20x10 metatiles), 200x150 panel, player at cell (10,5)
_mv.configure(320, 160, 200, 150, ((10 + 0.5) * 16, (5 + 0.5) * 16), "A")
check("mapview fit scale", abs(_mv.scale - 0.625) < 1e-6, str(_mv.scale))
_s, _ox, _oy, _iw, _ih = _mv.layout()
check("mapview fit centers the image", abs(_ox) < 0.5 and abs(_oy - 25) < 0.5,
      "%.2f,%.2f" % (_ox, _oy))
for _ in range(40):
    _mv.zoom_in()
check("mapview zoom clamps to MAX_SCALE",
      abs(_mv.scale - _MV.MapView.MAX_SCALE) < 1e-6, str(_mv.scale))
_mv.fit()
for _ in range(10):
    _mv.zoom_out()
check("mapview never zooms out past fit", abs(_mv.scale - _mv._fit()) < 1e-6,
      str(_mv.scale))
_mv2 = _MV.MapView()
_mv2.configure(1600, 1600, 200, 200, (800.0, 800.0), "B")
_mv2._scale = 1.0
_mv2.follow = True
_s2, _ox2, _oy2, _iw2, _ih2 = _mv2.layout()
check("mapview follow centers the player",
      abs((_ox2 + 800.0) - 100.0) < 1.0 and abs((_oy2 + 800.0) - 100.0) < 1.0,
      "%.2f,%.2f" % (_ox2 + 800.0, _oy2 + 800.0))
_m0 = _mv2.mode
_mv2.toggle_mode()
check("mapview mode toggle flips pixel<->block",
      _mv2.mode != _m0 and _mv2.mode in ("pixel", "block"))
_mv3 = _MV.MapView()
_mv3.configure(320, 160, 200, 150, None, "C")
_r1 = _mv3.tap(50, 50, 1000.0)
_r2 = _mv3.tap(52, 51, 1150.0)
check("mapview double-tap zooms (2nd tap true, 1st false)", (not _r1) and _r2)
check("mapview lone tap does not zoom", not _mv3.tap(50, 50, 9000.0))
_mv4 = _MV.MapView()
_mv4.configure(1600, 1600, 200, 200, (800.0, 800.0), "D")
_mv4._scale = 1.0
_mv4.follow = True
_mv4.layout()                                     # seed follow offset (=700)
_before = _mv4._sx.offset
_mv4.press(100, 100)
_mv4.drag(140, 100)                               # grab + pull right
_mv4.release()
check("mapview drag pans (pull right reveals left, x offset drops)",
      _mv4._sx.offset < _before and not _mv4.follow,
      "%.1f -> %.1f" % (_before, _mv4._sx.offset))
_mv6 = _MV.MapView()
check("mapview overlay defaults (trainers+items on, warps off)",
      _mv6.overlays["trainers"] and _mv6.overlays["items"]
      and not _mv6.overlays["warps"])
_mv6.toggle_overlay("warps")
_mv6.toggle_overlay("trainers")
check("mapview overlay toggle flips a layer",
      _mv6.overlays["warps"] and not _mv6.overlays["trainers"])

# 15. contextual auto-view state machine (pure logic) ------------------------
import autoview as _AV
# entering a wild battle from the overworld -> WILD
_c, _t2 = _AV.next_view(True, "wild", "over", "map")
check("autoview: wild battle -> WILD", _c == "wild" and _t2 == "wild")
# entering a trainer battle -> the enemy CARD (trainer view)
_c, _t2 = _AV.next_view(True, "trainer", "over", "map")
check("autoview: trainer battle -> trainer card", _c == "trainer" and _t2 == "trainer")
# battle ends -> hand back to the resting (last manual) view, not a hardcoded one
_c, _t2 = _AV.next_view(False, "", "wild", "map")
check("autoview: battle end -> resting view (map)", _c == "over" and _t2 == "map")
# no context change -> no switch (a manual pick mid-context is respected)
_c, _t2 = _AV.next_view(True, "wild", "wild", "party")
check("autoview: unchanged context -> no forced switch", _c == "wild" and _t2 is None)
_c, _t2 = _AV.next_view(False, "", "over", "log")
check("autoview: staying in overworld -> no yank", _c == "over" and _t2 is None)

print()
if FAIL:
    print(f"{len(FAIL)} FAILURES: {FAIL}")
    sys.exit(1)
print("ALL GREEN")
