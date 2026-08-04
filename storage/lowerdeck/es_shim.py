#!/usr/bin/env python3
"""es_shim.py -- lowerdeck launch broker on 127.0.0.1:1234 (replaces headless EmulationStation).

The headless batocera-ES this replaces burned ~9% CPU (SDL audio thread pumping
silence) + ~140 MB RSS to serve exactly three endpoints for catalog.py:

    POST /launch       body = absolute ROM path (text/plain) -> spawn runemu.sh
    GET  /runningGame  JSON while a game is up / {"msg":"NO GAME RUNNING"}
    GET  /caps         version blob (fe-watchdog greps for "Version")

Baseline command captured from the real ES on 2026-07-07 (must stay in sync):
  runemu.sh <rom> -P<sys> --core=<core> --emulator=<emu> \
    --controllers=" -p1index 0 -p1guid <guid> " -autosave 1 -state_slot -99
  stdout -> /var/log/es_launch_stdout.log (head -300), stderr -> es_launch_stderr.log

Extra job ES never did: when the game child exits (including a SIGKILLed chain
via killgame.sh, which bypasses runemu's own restores), re-assert the system CPU
and GPU governors so a dead game can never leave the menu stuck at performance.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ES_SYSTEMS = "/storage/.config/emulationstation/es_systems.cfg"
SYSTEM_CFG = "/storage/.config/system/configs/system.cfg"
RUNEMU = "/usr/bin/runemu.sh"
STDOUT_LOG = "/var/log/es_launch_stdout.log"
STDERR_LOG = "/var/log/es_launch_stderr.log"
# Built-in pad, captured from the real ES launch baseline (stable per device).
CONTROLLERS = " -p1index 0 -p1guid 19009b4d4b4800000111000000010000 "
GPU_GOV_NODE = "/sys/devices/platform/fde60000.gpu/devfreq/fde60000.gpu/governor"

def log(msg):
    print(f"[es_shim] {msg}", file=sys.stderr, flush=True)

# ---------- es_systems.cfg: system -> (default emulator, default core) ----------

def parse_es_systems():
    out = {}
    root = ET.parse(ES_SYSTEMS).getroot()
    for s in root.iter("system"):
        name = (s.findtext("name") or "").strip()
        if not name:
            continue
        emu_name, core_name = "", ""
        emus = s.find("emulators")
        if emus is not None:
            first_emu = None
            for e in emus.iter("emulator"):
                if first_emu is None:
                    first_emu = e
                for c in e.iter("core"):
                    if c.get("default") == "true":
                        emu_name = e.get("name") or ""
                        core_name = (c.text or "").strip()
                        break
                if core_name:
                    break
            if not core_name and first_emu is not None:
                emu_name = first_emu.get("name") or ""
                c = first_emu.find(".//core")
                if c is not None:
                    core_name = (c.text or "").strip()
        out[name] = (emu_name, core_name)
    return out

# ---------- system.cfg lookups (mirrors get_setting resolution order) ----------

def read_cfg():
    d = {}
    try:
        with open(SYSTEM_CFG, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                d[k] = v
    except OSError:
        pass
    return d

def get_setting(cfg, key, system=None, rom=None):
    if system and rom:
        v = cfg.get(f'{system}["{rom}"].{key}')
        if v not in (None, ""):
            return v
    if system:
        v = cfg.get(f"{system}.{key}")
        if v not in (None, ""):
            return v
    v = cfg.get(f"global.{key}")
    if v not in (None, ""):
        return v
    return cfg.get(key, "")

# ---------- game child tracking ----------

class GameState:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.info = {}
        self.started = 0.0

    def running(self):
        with self.lock:
            return self.proc is not None and self.proc.poll() is None

STATE = GameState()

def restore_governors():
    cfg = read_cfg()
    cpu = get_setting(cfg, "cpugovernor", "system") or cfg.get("system.cpugovernor") or "ondemand"
    if not re.fullmatch(r"[A-Za-z0-9_-]+", cpu):
        cpu = "ondemand"
    # the value may be a lowerdeck power-profile FUNCTION (menu_eco/eco8/perf_full...),
    # not a kernel governor -- execute it through the same shell chain runemu uses
    # (099-freqfunctions sources 010-governors sources power-profiles.sh)
    try:
        subprocess.run(
            ["bash", "-c",
             ". /etc/profile.d/001-functions; . /etc/profile.d/099-freqfunctions; " + cpu],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        n = "shell"
    except Exception:
        n = "failed"
    gpu = cfg.get("system.gpuperf") or "simple_ondemand"
    if gpu in ("auto", "default"):
        gpu = "simple_ondemand"
    try:
        with open(GPU_GOV_NODE, "w") as f:
            f.write(gpu)
    except OSError:
        gpu = "(write failed)"
    log(f"governors restored: cpu={cpu} ({n}), gpu={gpu}")

def reaper(proc):
    rc = proc.wait()
    with STATE.lock:
        if STATE.proc is proc:
            STATE.proc = None
            STATE.info = {}
    log(f"game exited rc={rc}")
    time.sleep(0.5)          # let a straggling runemu tail finish its own restores
    restore_governors()      # then assert ours (covers SIGKILLed chains / crashes)

def launch(rom):
    if not os.path.isfile(rom):
        return (404, f"rom not found: {rom}")
    m = re.match(r"^/storage/roms/([^/]+)/", rom)
    if not m:
        return (400, f"rom not under /storage/roms: {rom}")
    system = m.group(1)
    emu, core = ES_DEFAULTS.get(system, ("", ""))
    cfg = read_cfg()
    base = os.path.basename(rom)
    emu = get_setting(cfg, "emulator", system, base) or emu
    core = get_setting(cfg, "core", system, base) or core
    argv = [RUNEMU, rom, f"-P{system}"]
    if core:
        argv.append(f"--core={core}")
    if emu:
        argv.append(f"--emulator={emu}")
    argv.append(f"--controllers={CONTROLLERS}")
    autosave = get_setting(cfg, "autosave", system, base)
    if autosave not in ("", "0", "false"):
        argv += ["-autosave", autosave, "-state_slot", "-99"]
    with STATE.lock:
        if STATE.proc is not None and STATE.proc.poll() is None:
            return (409, "a game is already running")
        out = open(STDOUT_LOG, "wb", buffering=0)
        err = open(STDERR_LOG, "wb", buffering=0)
        try:
            proc = subprocess.Popen(argv, stdout=out, stderr=err,
                                    cwd="/storage", start_new_session=True)
        finally:
            out.close()
            err.close()
        STATE.proc = proc
        STATE.started = time.time()
        name = re.sub(r"\.[^.]+$", "", base)
        name = re.sub(r"\s*[(\[].*?[)\]]", "", name).strip() or base
        STATE.info = {
            "id": hashlib.md5(rom.encode()).hexdigest(),
            "path": rom,
            "name": name,
            "systemName": system,
            "favorite": "false", "hidden": "false", "kidgame": "false",
            "playcount": "0", "lastplayed": "0", "gametime": "0",
        }
    threading.Thread(target=reaper, args=(proc,), daemon=True).start()
    log(f"launched [{system}/{emu}/{core}] {base}")
    return (200, "OK")

# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code, body, ctype="application/json"):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/caps":
            self._send(200, json.dumps({"Version": "20260707-lowerdeck-shim", "SortName": False}))
        elif self.path == "/runningGame":
            with STATE.lock:
                up = STATE.proc is not None and STATE.proc.poll() is None
                info = dict(STATE.info)
                started = STATE.started
            if up:
                info["gametime"] = str(int(time.time() - started))
                self._send(200, json.dumps(info))
            else:
                self._send(200, json.dumps({"msg": "NO GAME RUNNING"}))
        else:
            self._send(404, json.dumps({"msg": "unknown endpoint"}))

    def do_POST(self):
        if self.path != "/launch":
            self._send(404, json.dumps({"msg": "unknown endpoint"}))
            return
        n = int(self.headers.get("Content-Length") or 0)
        rom = self.rfile.read(n).decode("utf-8", "replace").strip()
        code, msg = launch(rom)
        self._send(code, json.dumps({"msg": msg}))

    def log_message(self, fmt, *args):
        pass  # journald noise; launches are logged explicitly


if __name__ == "__main__":
    ES_DEFAULTS = parse_es_systems()
    log(f"parsed {len(ES_DEFAULTS)} systems from es_systems.cfg")
    srv = ThreadingHTTPServer(("127.0.0.1", 1234), Handler)
    log("listening on 127.0.0.1:1234")
    srv.serve_forever()
