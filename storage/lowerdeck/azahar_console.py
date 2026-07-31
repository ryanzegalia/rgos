# SPDX-License-Identifier: GPL-2.0-or-later
"""
azahar_console.py -- read/write the emulated 3DS's CFG "config" NAND savegame, i.e. console
identity (system language, sound-output mode, ...). Unlike qt-config.ini this is a BINARY file, not
text:

    <nand>/data/<id0>/sysdata/00010017/00000000/config

Verified on-device 2026-07-09 it is a FLAT 0x8000 buffer with NO checksum and NO DISA/DIFF wrapper
(the tail is zero-filled; Azahar reads it straight into its in-memory CFG block array). Layout:

    off 0x00: u16 total_entries
    off 0x02: u16 data_pointer            (high-water mark for the large-block data region)
    off 0x04: total_entries x 12-byte entries, each:
                  struct { u32 block_id; u32 offset_or_data; u16 size; u16 flags; }

A block whose size <= 4 stores its DATA INLINE in the offset_or_data field (little-endian, byte 0
first) -- e.g. language (1B), sound-output (1B), birthday (2B). A block whose size > 4 stores
offset_or_data as an ABSOLUTE file offset to a fixed-width data slot -- e.g. username = a 28-byte
UTF-16LE slot.

We ONLY overwrite an EXISTING block's data IN PLACE (never add / resize / move a block), so
total_entries, the whole entry table, and every other block stay byte-identical -- the safest
possible edit and the reason no checksum/repack is needed.

Azahar loads config at launch and only rewrites it when the *guest* changes a System Setting, so an
edit made while Azahar is CLOSED persists and is read at the next launch (same "applies next launch"
contract as azahar_cfg). Caveat: with qt-config Region = Auto-select, Azahar may auto-pick the
language to match the auto-selected region per game; set Region to a concrete value for the console
language to always win. (See settings_model AZAHAR_CATEGORIES "Console" help.)
"""

import glob
import os
import struct

# The id0 dir is console-unique (all-zeros on a fresh Azahar), so glob rather than hardcode it.
_CONFIG_GLOB = "/storage/.local/share/azahar/nand/data/*/sysdata/00010017/00000000/config"

# CFG block ids we touch.
LANGUAGE = 0x000A0002        # 1 byte: 0=JP 1=EN 2=FR 3=DE 4=IT 5=ES 6=zh-CN 7=KO 8=NL 9=PT 10=RU 11=zh-TW
SOUND_OUTPUT = 0x00070001    # 1 byte: 0=Mono 1=Stereo 2=Surround
BIRTHDAY = 0x000A0001        # 2 bytes inline: byte0=month(1-12), byte1=day(1-31)
COUNTRY = 0x000B0000         # 4 bytes inline: byte2=state_code, byte3=country_code (index into 3DS table)
USERNAME = 0x000A0000        # 28-byte block; the name is char16_t[10] = 20 bytes UTF-16LE at its data
                             # offset, followed by u32 zero + u32 ng_word (which we never touch).

# block_id -> name-field byte length, for the (size > 4) string blocks stored in the data region.
_STRING_BLOCKS = {USERNAME: 20}


def config_path():
    """Absolute path of the CFG config savegame, or None if Azahar hasn't created its NAND yet."""
    hits = sorted(glob.glob(_CONFIG_GLOB))
    return hits[0] if hits else None


def _read(path):
    path = path or config_path()
    if not path or not os.path.exists(path):
        return None, path
    with open(path, "rb") as f:
        return f.read(), path


def _entry_offset(buf, block_id):
    """File offset of the 12-byte table entry for block_id, or -1 if the block is absent."""
    total = struct.unpack_from("<H", buf, 0)[0]
    for i in range(total):
        off = 4 + i * 12
        if struct.unpack_from("<I", buf, off)[0] == block_id:
            return off
    return -1


def _write(buf, path):
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(buf)
    os.replace(tmp, path)


def get_inline_byte(block_id, path=None, byte=0):
    """Byte `byte` of an inline (size <= 4) block's data, or None if the file/block is absent."""
    buf, _ = _read(path)
    if buf is None:
        return None
    off = _entry_offset(buf, block_id)
    if off < 0:
        return None
    return buf[off + 4 + byte]                  # offset_or_data field starts at entry+4


def set_inline_byte(block_id, value, path=None, byte=0):
    """Overwrite one byte of an inline block's offset_or_data in place (atomic), preserving every
    other byte -- total_entries, the entry table, and all sibling blocks/bytes are untouched. This
    is what lets month and day (two bytes of one block) be edited independently."""
    buf, path = _read(path)
    if buf is None:
        raise IOError("no Azahar CFG config savegame found (launch a 3DS game once to create it)")
    off = _entry_offset(buf, block_id)
    if off < 0:
        raise KeyError("CFG block %#010x not present" % block_id)
    size = struct.unpack_from("<H", buf, off + 8)[0]
    if size > 4:
        raise ValueError("CFG block %#010x is not inline (size %d)" % (block_id, size))
    b = bytearray(buf)
    b[off + 4 + byte] = int(value) & 0xFF       # only this byte changes
    _write(bytes(b), path)


def _data_span(buf, block_id):
    """(absolute file offset, declared size) of a large (size > 4) block's data, or (None, None)."""
    off = _entry_offset(buf, block_id)
    if off < 0:
        return None, None
    od, size = struct.unpack_from("<IH", buf, off + 4)   # offset_or_data (abs file offset), size
    return od, size


def get_string(block_id, nbytes, path=None):
    """Decode the UTF-16LE string in a large block's fixed slot (trailing NULs stripped)."""
    buf, _ = _read(path)
    if buf is None:
        return None
    od, _size = _data_span(buf, block_id)
    if od is None:
        return None
    return buf[od:od + nbytes].decode("utf-16-le", "replace").rstrip("\x00")


def set_string(block_id, text, nbytes, path=None):
    """Write `text` UTF-16LE into a large block's fixed `nbytes` slot, truncated to fit and NUL-
    padded, IN PLACE. Only the name slot's bytes change -- any trailing fields in the block (e.g.
    the username block's u32 zero + u32 ng_word after the 20-byte name) are left untouched."""
    buf, path = _read(path)
    if buf is None:
        raise IOError("no Azahar CFG config savegame found (launch a 3DS game once to create it)")
    od, _size = _data_span(buf, block_id)
    if od is None:
        raise KeyError("CFG block %#010x not present" % block_id)
    enc = str(text)[:nbytes // 2].encode("utf-16-le")[:nbytes].ljust(nbytes, b"\x00")
    b = bytearray(buf)
    b[od:od + nbytes] = enc
    _write(bytes(b), path)


def _parse_store(store):
    """'0x000A0002' -> (block, 0); '0x000A0001:1' -> (block, 1)."""
    blk, _, idx = store.partition(":")
    return int(blk, 16), (int(idx) if idx else 0)


def get(store, path=None):
    """Model read entrypoint. Returns a string: the decimal byte for inline blocks, or the decoded
    text for string blocks. None if the file/block is absent."""
    block, byte = _parse_store(store)
    if block in _STRING_BLOCKS:
        return get_string(block, _STRING_BLOCKS[block], path)
    v = get_inline_byte(block, path, byte)
    return None if v is None else str(v)


def set_key(store, value, path=None):
    """Model write entrypoint. `value` is a decimal string for inline blocks, or the text for a
    string block."""
    block, byte = _parse_store(store)
    if block in _STRING_BLOCKS:
        set_string(block, value, _STRING_BLOCKS[block], path)
    else:
        set_inline_byte(block, int(value), path, byte)
