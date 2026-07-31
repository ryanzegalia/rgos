#!/usr/bin/env python3
"""Poketch memory readers -- the two live data gates on the RG DS.

RAClient    -- RetroArch network-command interface (UDP 127.0.0.1:55355).
               Handles gambatte (GB/GBC: READ_CORE_RAM = linear WRAM) and
               mGBA (GBA: READ_CORE_MEMORY with real bus addresses; falls
               back to READ_CORE_RAM = EWRAM when no memory map is exposed).
DrasticGate -- live DS Main RAM via /proc/<pid>/mem (ds_ram_gate discovery,
               the proven RGStic/cheevos path). Read-only here by design.

Both expose:  alive() -> bool,  read(addr, n) -> bytes|None
Address space per reader:
  RAClient.read_wram(off, n)   -- offset into the core's SYSTEM_RAM block
  RAClient.read_bus(addr, n)   -- full console bus address (mGBA)
  DrasticGate.read_bus(addr,n) -- DS bus address (0x02000000..+4MB folds in)
"""
import os
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, "/storage/lowerdeck")   # ds_ram_gate lives beside us on device

RA_HOST = ("127.0.0.1", 55355)
_CHUNK = 1024          # bytes per UDP read request (reply is hex text, stay modest)


class RAClient:
    """Minimal RetroArch network-command client. Stateless; safe to re-create."""

    def __init__(self, host=RA_HOST, timeout=1.5):
        self.host = host
        self._timeout = timeout
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.settimeout(timeout)

    def _drain(self):
        """Discard stale datagrams. A reply that lands AFTER we timed out
        (RA boot, gotcha 2) stays queued and desyncs EVERY later exchange by
        one message -- the poller then flaps attached/detached forever
        (verified live 2026-07-16, catalog vs probe)."""
        self.sock.setblocking(False)
        try:
            while True:
                self.sock.recvfrom(65536)
        except (BlockingIOError, OSError):
            pass
        finally:
            self.sock.settimeout(self._timeout)

    def _cmd(self, line, tries=2):
        verb = line.split(" ", 1)[0]
        for _ in range(tries):
            try:
                self._drain()
                self.sock.sendto(line.encode(), self.host)
                deadline = time.time() + self._timeout
                while True:
                    data, _ = self.sock.recvfrom(65536)
                    text = data.decode(errors="replace")
                    if text.startswith(verb):
                        return text
                    if time.time() > deadline:   # only mismatched garbage
                        break
            except (socket.timeout, OSError):
                continue
        return None

    def get_status(self):
        """-> dict(state, core, content, crc32) | None (None = RA not running)."""
        r = self._cmd("GET_STATUS")
        if not r or not r.startswith("GET_STATUS"):
            return None
        rest = r[len("GET_STATUS"):].strip()
        if not rest or rest == "CONTENTLESS":
            return {"state": "CONTENTLESS", "core": "", "content": "", "crc32": ""}
        state, _, info = rest.partition(" ")
        core = content = crc = ""
        if info:
            parts = info.split(",")
            core = parts[0]
            if len(parts) > 1:
                content = ",".join(parts[1:-1]) if len(parts) > 2 else parts[1]
                tail = parts[-1]
                if tail.startswith("crc32="):
                    crc = tail[6:].strip()
                    if len(parts) == 2:   # content actually WAS the crc field
                        content = ""
        return {"state": state, "core": core, "content": content, "crc32": crc}

    def alive(self):
        return self.get_status() is not None

    def _read(self, verb, addr, n):
        out = bytearray()
        while n > 0:
            take = min(n, _CHUNK)
            r = self._cmd(f"{verb} {addr:x} {take}")
            if not r:
                return None
            toks = r.split()
            # "<VERB> <addr> XX XX ..." | "<VERB> <addr> -1 <err...>"
            if len(toks) < 3 or toks[2] == "-1":
                return None
            try:
                got = bytes(int(t, 16) for t in toks[2:2 + take])
            except ValueError:
                return None
            out += got
            addr += take
            n -= take
        return bytes(out)

    def read_wram(self, off, n):
        return self._read("READ_CORE_RAM", off, n)

    def read_bus(self, addr, n):
        return self._read("READ_CORE_MEMORY", addr, n)

    def write_bus(self, addr, data):
        """WRITE_CORE_MEMORY <addr> <hex bytes...>. mGBA honors it against real
        0x02/0x03 GBA addresses (device-verified 2026-07-17). Fire-and-forget:
        the netcmd's reply is unreliable, so callers verify via read_bus. Used
        ONLY for menu-cursor writes (the byte the game's own A-handler reads) --
        never save-block state. Returns False only if the socket send failed."""
        hexb = " ".join("%02x" % b for b in data)
        try:
            self._drain()
            self.sock.sendto(f"WRITE_CORE_MEMORY {addr:x} {hexb}".encode(),
                             self.host)
            return True
        except OSError:
            return False


class DrasticGate:
    """Attach to the running DraStic and read live DS Main RAM (read-only)."""

    DS_BUS = 0x02000000
    SIZE = 0x400000

    def __init__(self):
        self.pid = None
        self.fd = None
        self.base = None
        self.gamecode = ""
        self._last_check = 0.0

    def attach(self):
        try:
            import ds_ram_gate as g
            import ds_ram_dump as d
        except ImportError:
            return False
        pids = g.find_drastic_pids()
        if not pids:
            return False
        pids = sorted(pids, key=lambda p: len(
            g.parse_anon_rw_regions(p, g.DS_MAIN_RAM_SIZE)), reverse=True)
        got = d.locate(pids[0])
        if not got:
            return False
        self.detach()
        self.fd, self.base, self.gamecode = got
        self.pid = pids[0]
        self._last_check = time.time()
        return True

    def detach(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
        self.pid = self.fd = self.base = None
        self.gamecode = ""

    def alive(self):
        if self.pid is None:
            return False
        now = time.time()
        if now - self._last_check < 2.0:
            return True
        self._last_check = now
        if not os.path.exists(f"/proc/{self.pid}/mem"):
            self.detach()
            return False
        # cart header gamecode must still match (rom swap / relaunch = new base)
        gc = self.read_bus(self.DS_BUS + 0x3FFE0C, 4)
        if gc is None or gc.decode("ascii", "replace") != self.gamecode:
            self.detach()
            return False
        return True

    def read_bus(self, addr, n):
        if self.fd is None or self.base is None:
            return None
        off = (addr - self.DS_BUS) & (self.SIZE - 1)   # 4MB mirror fold
        if off + n > self.SIZE:
            return None
        try:
            data = os.pread(self.fd, n, self.base + off)
            return data if len(data) == n else None
        except OSError:
            self.detach()
            return None

    def rom_path(self):
        try:
            import ds_ram_gate as g
            return g.rom_path_of(self.pid) if self.pid else None
        except ImportError:
            return None


def u8(b, o=0):
    return b[o]


def u16(b, o=0):
    return b[o] | (b[o + 1] << 8)


def u32(b, o=0):
    return b[o] | (b[o + 1] << 8) | (b[o + 2] << 16) | (b[o + 3] << 24)


def u16be(b, o=0):
    return (b[o] << 8) | b[o + 1]


def u24be(b, o=0):
    return (b[o] << 16) | (b[o + 1] << 8) | b[o + 2]
