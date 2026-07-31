# SPDX-License-Identifier: GPL-2.0-or-later
# wl_layer.py -- minimal pure-python wlroots layer-shell client: ONE persistent surface anchored
# to an edge of an output, painted from a raw ARGB8888 (premultiplied, wl_shm) buffer. No
# libwayland / no generated bindings (zwlr_layer_shell_v1 ships in no lib on ROCKNIX), so we speak
# the Wayland wire protocol directly, including shm fd-passing over SCM_RIGHTS. This gives the
# Pillar-2 border strip DETERMINISTIC geometry (exact size + position on the top panel), which
# mako's notification layout could not.
#
# Wire format: each message = u32 object_id, u32 (size<<16 | opcode), then args. Strings are
# u32 length (incl NUL) + bytes + pad to 4. fds ride out-of-band via sendmsg SCM_RIGHTS.

import array
import mmap
import os
import socket
import struct

ANCHOR_TOP = 1
ANCHOR_BOTTOM = 2
ANCHOR_LEFT = 4
ANCHOR_RIGHT = 8
LAYER_BOTTOM = 1
LAYER_TOP = 2
LAYER_OVERLAY = 3
_FMT_ARGB8888 = 0

# wl_display is always object id 1.
_DISPLAY = 1


def _pad4(n):
    return (-n) % 4


def _u(v):
    return struct.pack("<I", v & 0xFFFFFFFF)


def _i(v):
    return struct.pack("<i", v)


def _str(s):
    b = s.encode("utf-8") + b"\0"
    return struct.pack("<I", len(b)) + b + b"\0" * _pad4(len(b))


class LayerStrip:
    """A single layer-shell surface. open() then set_pixels(argb, stride) to paint/refresh."""

    def __init__(self):
        rt = os.environ.get("XDG_RUNTIME_DIR", "/run/0-runtime-dir")
        disp = os.environ.get("WAYLAND_DISPLAY", "wayland-1")
        path = disp if disp.startswith("/") else os.path.join(rt, disp)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(path)
        self.inbuf = b""
        self._nid = 1
        self.globals = []          # list of (name, interface, version)
        self._out_bindings = {}    # wl_output binding id -> name string
        self.cfg_serial = None
        self.cfg_wh = (0, 0)
        self.closed = False
        self._buf_w = self._buf_h = self._buf_stride = 0
        self._mm = None
        self._pool = None
        self._buffer = None
        self._pool_size = 0

    # --- low level ---
    def _alloc(self):
        self._nid += 1
        return self._nid

    def _send(self, oid, opcode, payload=b"", fd=None):
        msg = struct.pack("<II", oid, ((8 + len(payload)) << 16) | opcode) + payload
        if fd is not None:
            self.sock.sendmsg([msg], [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                                       array.array("i", [fd]))])
        else:
            self.sock.sendall(msg)

    def _fill(self, n):
        while len(self.inbuf) < n:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("wayland connection closed")
            self.inbuf += chunk

    def _read(self):
        self._fill(8)
        oid, szop = struct.unpack("<II", self.inbuf[:8])
        size = szop >> 16
        opcode = szop & 0xFFFF
        self._fill(size)
        body = self.inbuf[8:size]
        self.inbuf = self.inbuf[size:]
        return oid, opcode, body

    def _roundtrip(self):
        """Sync: dispatch events until our sync callback returns done."""
        cb = self._alloc()
        self._send(_DISPLAY, 0, _u(cb))       # wl_display.sync(callback)
        while True:
            oid, opcode, body = self._read()
            self._dispatch(oid, opcode, body)
            if oid == cb and opcode == 0:      # wl_callback.done
                return

    def _dispatch(self, oid, opcode, body):
        if oid == _DISPLAY and opcode == 0:    # wl_display.error(object, code, message)
            obj, code = struct.unpack("<II", body[:8])
            mlen = struct.unpack("<I", body[8:12])[0]
            msg = body[12:12 + mlen].split(b"\0", 1)[0].decode("utf-8", "replace")
            raise RuntimeError("wl_display.error obj=%d code=%d: %s" % (obj, code, msg))
        if oid == getattr(self, "_registry", None) and opcode == 0:  # global
            name = struct.unpack("<I", body[:4])[0]
            ilen = struct.unpack("<I", body[4:8])[0]
            iface = body[8:8 + ilen].split(b"\0", 1)[0].decode("ascii")
            rest = 8 + ilen + _pad4(ilen)
            ver = struct.unpack("<I", body[rest:rest + 4])[0]
            self.globals.append((name, iface, ver))
        elif oid in self._out_bindings and opcode == 4:      # wl_output.name(string)
            nlen = struct.unpack("<I", body[:4])[0]
            self._out_bindings[oid] = body[4:4 + nlen].split(b"\0", 1)[0].decode("ascii")
        elif oid == getattr(self, "_layer_surface", None) and opcode == 0:  # configure(serial,w,h)
            serial, w, h = struct.unpack("<III", body[:12])
            self.cfg_serial = serial
            self.cfg_wh = (w, h)
            self._send(self._layer_surface, 6, _u(serial))   # ack_configure
        elif oid == getattr(self, "_layer_surface", None) and opcode == 1:  # closed
            self.closed = True

    def _find(self, iface):
        for name, i, ver in self.globals:
            if i == iface:
                return name, ver
        return None

    def _bind(self, iface, ver_cap=None):
        g = self._find(iface)
        if g is None:
            raise RuntimeError("compositor missing %s" % iface)
        name, ver = g
        use = ver if ver_cap is None else min(ver, ver_cap)
        nid = self._alloc()
        self._send(self._registry, 0, _u(name) + _str(iface) + _u(use) + _u(nid))
        return nid

    def _bind_reg(self, reg_name, iface, use, nid):
        self._send(self._registry, 0, _u(reg_name) + _str(iface) + _u(use) + _u(nid))

    def _pick_output(self, output_name):
        """Bind every wl_output, collect names, return the binding id whose name matches
        (or the first output if no match / no name given)."""
        ids = []
        for reg_name, iface, ver in self.globals:
            if iface == "wl_output":
                oid = self._alloc()
                use = min(ver, 4)                 # v4 introduced the name event
                self._out_bindings[oid] = None
                self._bind_reg(reg_name, "wl_output", use, oid)
                ids.append(oid)
        self._roundtrip()                          # drain geometry/mode/name/done bursts
        if output_name:
            for oid in ids:
                if self._out_bindings.get(oid) == output_name:
                    return oid
        return ids[0] if ids else 0

    # --- setup ---
    def open(self, width, height, anchor, layer=LAYER_OVERLAY, namespace="poketch-border",
             exclusive_zone=0, output_name=None):
        self._registry = self._alloc()
        self._send(_DISPLAY, 1, _u(self._registry))        # wl_display.get_registry
        self._roundtrip()                                  # collect globals

        self._compositor = self._bind("wl_compositor", 4)
        self._shm = self._bind("wl_shm", 1)
        self._layer_shell = self._bind("zwlr_layer_shell_v1")

        # confine the surface to a specific output (the top panel). A NULL output makes wlroots
        # place/stretch the layer across outputs -- that was the cross-panel bleed.
        output_id = self._pick_output(output_name)
        self.output_name = self._out_bindings.get(output_id)

        self._surface = self._alloc()
        self._send(self._compositor, 0, _u(self._surface))  # wl_compositor.create_surface

        self._layer_surface = self._alloc()
        self._send(self._layer_shell, 0,
                   _u(self._layer_surface) + _u(self._surface) + _u(output_id)
                   + _u(layer) + _str(namespace))          # get_layer_surface
        self._send(self._layer_surface, 0, _u(width) + _u(height))   # set_size
        self._send(self._layer_surface, 1, _u(anchor))               # set_anchor
        self._send(self._layer_surface, 2, _i(exclusive_zone))       # set_exclusive_zone
        self._send(self._surface, 6)                                 # wl_surface.commit
        # wait for the first configure
        self.cfg_serial = None
        while self.cfg_serial is None and not self.closed:
            oid, opcode, body = self._read()
            self._dispatch(oid, opcode, body)
        return self.cfg_wh

    def _ensure_pool(self, stride, height):
        size = stride * height
        if self._mm is not None and size <= self._pool_size:
            return
        fd = os.memfd_create("poketch-border", 0)
        os.ftruncate(fd, size)
        self._mm = mmap.mmap(fd, size)
        self._pool_size = size
        self._pool = self._alloc()
        self._send(self._shm, 0, _u(self._pool) + _u(size), fd=fd)   # wl_shm.create_pool
        os.close(fd)

    def set_pixels(self, argb, stride, width, height):
        """argb = premultiplied ARGB8888 (wl_shm) bytes, len == stride*height. Paint + commit."""
        self._ensure_pool(stride, height)
        self._mm.seek(0)
        self._mm.write(argb)
        buf = self._alloc()
        self._send(self._pool, 0,
                   _u(buf) + _i(0) + _i(width) + _i(height) + _i(stride) + _u(_FMT_ARGB8888))
        self._send(self._surface, 1, _u(buf) + _i(0) + _i(0))        # attach
        self._send(self._surface, 9, _i(0) + _i(0) + _i(width) + _i(height))  # damage_buffer
        self._send(self._surface, 6)                                 # commit
        self._buffer = buf
        # drain any pending events (buffer.release, configure) without blocking hard
        self._pump()

    def _pump(self):
        import select
        while True:
            r, _, _ = select.select([self.sock], [], [], 0)
            if not r:
                return
            oid, opcode, body = self._read()
            self._dispatch(oid, opcode, body)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


if __name__ == "__main__":
    import sys
    import time
    H = int(sys.argv[1]) if len(sys.argv) > 1 else 54
    out = sys.argv[2] if len(sys.argv) > 2 else "DSI-2"
    s = LayerStrip()
    # width 0 + LEFT|RIGHT anchor => the compositor stretches to the output width and reports it.
    cw, ch = s.open(0, H, ANCHOR_BOTTOM | ANCHOR_LEFT | ANCHOR_RIGHT, output_name=out)
    W = cw or 640
    H = ch or H
    print("output=%s configured=%dx%d" % (s.output_name, W, H), flush=True)
    stride = W * 4
    # test pattern (premultiplied ARGB8888 = B,G,R,A LE): red body, yellow left, cyan right,
    # green center -- reads exact geometry off a screenshot.
    row = bytearray()
    for x in range(W):
        if x < 12:
            row += bytes((0, 255, 255, 255))      # yellow
        elif x >= W - 12:
            row += bytes((255, 255, 0, 255))      # cyan
        elif abs(x - W // 2) < 2:
            row += bytes((0, 255, 0, 255))        # green center
        else:
            row += bytes((30, 30, 220, 255))      # red
    px = bytes(row) * H
    s.set_pixels(px, stride, W, H)
    print("painted; holding surface", flush=True)
    while not s.closed:
        time.sleep(1.0)
