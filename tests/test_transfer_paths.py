# SPDX-License-Identifier: GPL-2.0-or-later
"""
Wireless Transfer: whatever a request calls itself, its file stays in the games folder.

Runs the real server on 127.0.0.1 with a made-up card in a temp folder. Nothing outside that
folder is written, no service is started and no box art is fetched.
"""

import http.client
import io
import json
import os
import sys
import tarfile
import threading

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "storage", "lowerdeck"))

from dlplay import server as S  # noqa: E402


@pytest.fixture
def box(tmp_path, monkeypatch):
    roms = tmp_path / "card" / "roms"
    (roms / "gba").mkdir(parents=True)
    (roms / "psx").mkdir()
    (roms / "segacd").mkdir()
    (tmp_path / "outside").mkdir()
    cfg = tmp_path / "es.cfg"
    cfg.write_text("<systemList>" + "".join(
        "<system><name>%s</name><fullname>%s</fullname><path>%s</path>"
        "<extension>%s</extension></system>" % (n, n, roms / n, e)
        for n, e in (("gba", ".gba"), ("psx", ".bin"), ("segacd", ".bin"))) + "</systemList>")
    monkeypatch.setattr(S.library, "ES_CFG", str(cfg))
    monkeypatch.setattr(S.subprocess, "Popen", lambda *a, **k: None)
    monkeypatch.setattr(S.gamelists, "fetch_art", lambda *a, **k: None)
    app = S.App({"roms": str(roms), "es_cfg": str(cfg), "device_name": "T"})
    monkeypatch.setattr(S.Handler, "app", app, raising=False)
    srv = S.ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def send(name, body, tid, path="/api/upload", **extra):
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        head = {"X-DLP-Name": name, "X-DLP-Id": tid}
        head.update(extra)
        c.request("POST", path, body=body, headers=head)
        r = c.getresponse()
        out = json.loads(r.read())
        c.close()
        return out

    yield tmp_path, roms, app, send
    srv.shutdown()
    srv.server_close()


def _outside(tmp_path):
    return sorted(os.listdir(tmp_path / "outside"))


def test_an_id_with_a_path_in_it_stays_in_the_staging_folder(box):
    tmp_path, roms, app, send = box
    ev = send("Thing.bin", b"payload", "../../../../outside/hit")
    assert ev["ev"] == "choice"            # two systems take a .bin, so the file is held
    assert _outside(tmp_path) == []
    held = app.pending[ev["id"]]["staged"]
    assert os.path.dirname(os.path.realpath(held)) == os.path.realpath(app.staging)


def test_an_absolute_id_stays_in_the_staging_folder(box, monkeypatch):
    tmp_path, roms, app, send = box
    monkeypatch.chdir(tmp_path)
    tid = str(tmp_path / "outside" / "x")[-39:]
    tid = "/" + tid.lstrip("/")
    seen = []
    real = S.ident.identify
    monkeypatch.setattr(S.ident, "identify", lambda p, *a, **k: (seen.append(p), real(p, *a, **k))[1])
    send("Thing.bin", b"payload", tid)
    assert [os.path.dirname(p) for p in seen] == [app.staging]


def test_a_refused_upload_does_not_touch_a_file_elsewhere(box):
    tmp_path, roms, app, send = box
    keep = tmp_path / "outside" / "keep-me.txt"
    keep.write_text("important")
    ev = send("me.txt", b"zz", "../../../../outside/keep")
    assert ev["ev"] == "reject"
    assert keep.read_text() == "important"
    assert os.listdir(app.staging) == []


def test_a_normal_upload_lands_and_a_held_one_can_be_placed(box):
    tmp_path, roms, app, send = box
    ev = send("My Game.gba", b"g" * 512, "ab12cd34lxyz9")
    assert ev["ev"] == "placed" and ev["system"] == "gba"
    assert (roms / "gba" / "My Game.gba").read_bytes() == b"g" * 512
    ev = send("Disc.bin", b"d" * 64, "zz98yy76lxyz9")
    assert ev["ev"] == "choice" and ev["id"] == "zz98yy76lxyz9"   # the page looks it up by id
    done = send("-", json.dumps({"id": ev["id"], "system": "psx"}), "-", path="/api/resolve")
    assert done["ev"] == "placed"
    assert (roms / "psx" / "Disc.bin").read_bytes() == b"d" * 64
    assert os.listdir(app.staging) == []


def _tar(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for name, data in entries:
            ti = tarfile.TarInfo(name)
            if data is None:
                ti.type, ti.linkname = tarfile.SYMTYPE, "../../../../../../outside"
                t.addfile(ti)
            else:
                ti.size = len(data)
                t.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


@pytest.mark.parametrize("has_filter", [True, False])
@pytest.mark.parametrize("bad", [
    [("valve/../../../../../../outside/evil", b"x")],
    [("valve/link", None), ("valve/link/evil", b"x")],
])
def test_a_port_archive_cannot_unpack_outside_its_folder(box, monkeypatch, has_filter, bad):
    if has_filter and not hasattr(tarfile, "data_filter"):
        pytest.skip("this Python has no tar filter")
    if not has_filter:
        _older_python(monkeypatch)
    tmp_path, roms, app, send = box
    (roms / "ports" / "Half-Life").mkdir(parents=True)
    send("valve.tar", _tar([("valve/liblist.gam", b"ok")] + bad), "id1", **{"X-DLP-Port": "halflife:0"})
    assert _outside(tmp_path) == []


@pytest.mark.parametrize("has_filter", [True, False])
def test_a_normal_port_archive_still_unpacks(box, monkeypatch, has_filter):
    if has_filter and not hasattr(tarfile, "data_filter"):
        pytest.skip("this Python has no tar filter")
    if not has_filter:
        _older_python(monkeypatch)
    tmp_path, roms, app, send = box
    port = roms / "ports" / "Half-Life"
    port.mkdir(parents=True)
    ev = send("valve.tar", _tar([("valve/liblist.gam", b"ok"), ("valve/maps/a.bsp", b"m")]), "id1",
              **{"X-DLP-Port": "halflife:0"})
    assert ev["ev"] == "port_ok" and ev["ready"]
    assert (port / "valve" / "liblist.gam").read_bytes() == b"ok"
    assert (port / "valve" / "maps" / "a.bsp").read_bytes() == b"m"


def _older_python(monkeypatch):
    """Behave like a Python from before tar filters: none on offer, and nothing refused."""
    if not hasattr(tarfile, "data_filter"):
        return
    trusted = staticmethod(tarfile.fully_trusted_filter)
    monkeypatch.setattr(tarfile.TarFile, "extraction_filter", trusted, raising=False)
    monkeypatch.delattr(tarfile, "data_filter")
