# SPDX-License-Identifier: GPL-2.0-or-later
# notify_bus.py -- minimal pure-python D-Bus session-bus client for
# org.freedesktop.Notifications.Notify with a raw image-data hint, sent IN-PROCESS over the
# bus socket. Why not busctl/dbus-send: they pass every pixel byte as a separate argv entry,
# which blows ARG_MAX (~2 MB incl. pointers) above ~640x54 -- too small for a full-width
# layer-shell strip. This client marshals the message itself, so a full 1280x108 buffer
# (the 2x mako needs for a crisp 640x54 physical strip) goes through with no exec ceiling.
#
# Scope: exactly the Notify call + the image-data (iiibiiay) variant. Little-endian marshalling,
# EXTERNAL auth + Hello handshake. No external deps (jeepney/dbus/gi are all absent on ROCKNIX).

import os
import socket
import struct

_HDR_PATH = 1
_HDR_INTERFACE = 2
_HDR_MEMBER = 3
_HDR_DESTINATION = 6
_HDR_SIGNATURE = 8

_NOTIF_DEST = "org.freedesktop.Notifications"
_NOTIF_PATH = "/org/freedesktop/Notifications"
_NOTIF_IFACE = "org.freedesktop.Notifications"


def _bus_address():
    addr = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    if not addr:
        xdg = os.environ.get("XDG_RUNTIME_DIR", "/var/run/0-runtime-dir")
        addr = "unix:path=%s/bus" % xdg
    # take the first transport, unix:path= or unix:abstract=
    for part in addr.split(";"):
        part = part.strip()
        if part.startswith("unix:"):
            kv = dict(p.split("=", 1) for p in part[5:].split(",") if "=" in p)
            if "path" in kv:
                return ("path", kv["path"])
            if "abstract" in kv:
                return ("abstract", kv["abstract"])
    raise RuntimeError("no unix D-Bus session address: %r" % addr)


class _Buf:
    """Little-endian D-Bus marshaller. Alignment is relative to message start (offset 0)."""

    def __init__(self):
        self.b = bytearray()

    def pad(self, n):
        while len(self.b) % n:
            self.b.append(0)

    def byte(self, v):
        self.b.append(v & 0xFF)

    def u16(self, v):
        self.pad(2)
        self.b += struct.pack("<H", v & 0xFFFF)

    def u32(self, v):
        self.pad(4)
        self.b += struct.pack("<I", v & 0xFFFFFFFF)

    def i32(self, v):
        self.pad(4)
        self.b += struct.pack("<i", v)

    def boolean(self, v):
        self.u32(1 if v else 0)

    def string(self, s):
        raw = s.encode("utf-8")
        self.u32(len(raw))
        self.b += raw
        self.b.append(0)

    def objpath(self, s):
        self.string(s)

    def signature(self, s):
        raw = s.encode("ascii")
        self.byte(len(raw))
        self.b += raw
        self.b.append(0)

    def reserve_u32(self):
        """Write a placeholder u32 (aligned), return its offset for later patching."""
        self.pad(4)
        off = len(self.b)
        self.b += b"\x00\x00\x00\x00"
        return off

    def patch_u32(self, off, v):
        struct.pack_into("<I", self.b, off, v & 0xFFFFFFFF)


def _marshal_notify(app, replaces, summary, body, hints_image, timeout, serial):
    """hints_image = (w, h, rowstride, has_alpha, bits, channels, data_bytes) or None."""
    m = _Buf()
    # fixed header: endian 'l', METHOD_CALL(1), flags 0, proto 1, body_len(placeholder), serial
    m.byte(ord("l"))
    m.byte(1)
    m.byte(0)
    m.byte(1)
    body_len_off = m.reserve_u32()
    m.u32(serial)

    # header fields: ARRAY of STRUCT(byte code, VARIANT). array-length is byte count of content.
    hlen_off = m.reserve_u32()
    m.pad(8)                       # struct elements align to 8
    hstart = len(m.b)

    def field_str(code, sigchar, value):
        m.pad(8)                   # each struct(yv) aligns to 8
        m.byte(code)
        m.signature(sigchar)
        if sigchar == "o":
            m.objpath(value)
        elif sigchar == "g":
            m.signature(value)
        else:                      # 's'
            m.string(value)

    field_str(_HDR_PATH, "o", _NOTIF_PATH)
    field_str(_HDR_DESTINATION, "s", _NOTIF_DEST)
    field_str(_HDR_INTERFACE, "s", _NOTIF_IFACE)
    field_str(_HDR_MEMBER, "s", "Notify")
    field_str(_HDR_SIGNATURE, "g", "susssasa{sv}i")
    m.patch_u32(hlen_off, len(m.b) - hstart)

    # body starts on an 8-aligned boundary
    m.pad(8)
    body_start = len(m.b)

    m.string(app)                  # s app_name
    m.u32(replaces)                # u replaces_id
    m.string("")                   # s app_icon
    m.string(summary)              # s summary
    m.string(body)                 # s body
    # as actions (empty)
    alen = m.reserve_u32()
    m.pad(4)
    astart = len(m.b)
    m.patch_u32(alen, len(m.b) - astart)   # 0
    # a{sv} hints
    dlen = m.reserve_u32()
    m.pad(8)                       # dict_entry aligns to 8
    dstart = len(m.b)
    if hints_image is not None:
        w, h, rowstride, has_alpha, bits, channels, data = hints_image
        m.pad(8)                   # this dict_entry
        m.string("image-data")     # key s
        m.signature("(iiibiiay)")  # value VARIANT signature
        m.pad(8)                   # the (…) struct aligns to 8
        m.i32(w)
        m.i32(h)
        m.i32(rowstride)
        m.boolean(has_alpha)
        m.i32(bits)
        m.i32(channels)
        blen = m.reserve_u32()     # ay length
        bstart = len(m.b)
        m.b += data
        m.patch_u32(blen, len(m.b) - bstart)
    m.patch_u32(dlen, len(m.b) - dstart)

    m.i32(timeout)                 # i expire_timeout

    m.patch_u32(body_len_off, len(m.b) - body_start)
    return bytes(m.b)


def _read_msg(sock):
    """Read one full D-Bus message; return (serial, reply_serial, body_bytes)."""
    hdr = _recvn(sock, 16)
    endian = hdr[0:1]
    fmt = "<" if endian == b"l" else ">"
    body_len = struct.unpack(fmt + "I", hdr[4:8])[0]
    serial = struct.unpack(fmt + "I", hdr[8:12])[0]
    fields_len = struct.unpack(fmt + "I", hdr[12:16])[0]
    fields = _recvn(sock, fields_len)
    # pad header (16 + fields_len) up to 8
    total = 16 + fields_len
    pad = (8 - (total % 8)) % 8
    if pad:
        _recvn(sock, pad)
    body = _recvn(sock, body_len)
    reply_serial = None
    # parse header fields just enough to find REPLY_SERIAL (code 5, type u)
    i = 0
    while i < len(fields):
        i += (8 - (i % 8)) % 8
        if i >= len(fields):
            break
        code = fields[i]
        i += 1
        siglen = fields[i]
        i += 1
        sig = fields[i:i + siglen].decode("ascii")
        i += siglen + 1            # sig + nul
        if sig == "u":
            i += (4 - (i % 4)) % 4
            val = struct.unpack(fmt + "I", fields[i:i + 4])[0]
            i += 4
            if code == 5:
                reply_serial = val
        elif sig in ("s", "o"):
            i += (4 - (i % 4)) % 4
            slen = struct.unpack(fmt + "I", fields[i:i + 4])[0]
            i += 4 + slen + 1
        elif sig == "g":
            gl = fields[i]
            i += 1 + gl + 1
        else:
            break
    return serial, reply_serial, body, fmt


def _recvn(sock, n):
    out = bytearray()
    while len(out) < n:
        chunk = sock.recv(n - len(out))
        if not chunk:
            raise RuntimeError("D-Bus socket closed")
        out += chunk
    return bytes(out)


class NotifyBus:
    def __init__(self):
        kind, path = _bus_address()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect("\0" + path if kind == "abstract" else path)
        self._serial = 0
        self._auth()
        self._hello()

    def _auth(self):
        self.sock.sendall(b"\0")
        uid = str(os.getuid()).encode("ascii").hex().encode("ascii")
        self.sock.sendall(b"AUTH EXTERNAL " + uid + b"\r\n")
        resp = self._recv_line()
        if not resp.startswith(b"OK"):
            raise RuntimeError("D-Bus auth failed: %r" % resp)
        self.sock.sendall(b"BEGIN\r\n")

    def _recv_line(self):
        buf = bytearray()
        while not buf.endswith(b"\r\n"):
            c = self.sock.recv(1)
            if not c:
                break
            buf += c
        return bytes(buf)

    def _next_serial(self):
        self._serial += 1
        return self._serial

    def _hello(self):
        serial = self._next_serial()
        m = _Buf()
        m.byte(ord("l"))
        m.byte(1)
        m.byte(0)
        m.byte(1)
        bl = m.reserve_u32()
        m.u32(serial)
        hl = m.reserve_u32()
        m.pad(8)
        hs = len(m.b)

        def f(code, sc, v):
            m.pad(8)
            m.byte(code)
            m.signature(sc)
            (m.objpath if sc == "o" else m.string)(v)

        f(_HDR_PATH, "o", "/org/freedesktop/DBus")
        f(_HDR_DESTINATION, "s", "org.freedesktop.DBus")
        f(_HDR_INTERFACE, "s", "org.freedesktop.DBus")
        f(_HDR_MEMBER, "s", "Hello")
        m.patch_u32(hl, len(m.b) - hs)
        m.pad(8)
        m.patch_u32(bl, 0)
        self.sock.sendall(bytes(m.b))
        # drain until we get the reply to our Hello serial
        for _ in range(8):
            _, reply_serial, _, _ = _read_msg(self.sock)
            if reply_serial == serial:
                return

    def notify_image(self, app, replaces, w, h, rgba, timeout_ms=0):
        serial = self._next_serial()
        hints = (w, h, w * 4, True, 8, 4, rgba)
        msg = _marshal_notify(app, replaces, "", "", hints, timeout_ms, serial)
        self.sock.sendall(msg)
        for _ in range(8):
            _, reply_serial, body, fmt = _read_msg(self.sock)
            if reply_serial == serial:
                if len(body) >= 4:
                    return struct.unpack(fmt + "I", body[0:4])[0]
                return 0
        return 0

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


if __name__ == "__main__":
    import sys
    w = int(sys.argv[1]) if len(sys.argv) > 1 else 1280
    h = int(sys.argv[2]) if len(sys.argv) > 2 else 108
    # solid diagnostic: red body, yellow left edge, cyan right edge
    row = bytearray()
    for x in range(w):
        if x < 24:
            row += bytes((255, 255, 0, 255))
        elif x >= w - 24:
            row += bytes((0, 255, 255, 255))
        else:
            row += bytes((220, 30, 30, 255))
    rgba = bytes(row) * h
    bus = NotifyBus()
    rid = bus.notify_image("PoketchBorder", 0, w, h, rgba, 0)
    print("notify id", rid)