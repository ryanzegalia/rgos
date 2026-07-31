# SPDX-License-Identifier: GPL-2.0-or-later
# RetroArch Network Control Interface client (UDP).
# See: https://docs.libretro.com/development/retroarch/network-control-interface/

import socket


class RAClient:
    def __init__(self, host: str = "127.0.0.1", port: int = 55355, timeout: float = 0.25):
        self._addr = (host, port)
        self._timeout = timeout
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.settimeout(timeout)

    def _send(self, cmd: str) -> None:
        self._sock.sendto(cmd.encode("ascii"), self._addr)

    def _query(self, cmd: str) -> str | None:
        self._send(cmd)
        try:
            data, _ = self._sock.recvfrom(1024)
            return data.decode("ascii", errors="replace").strip()
        except socket.timeout:
            return None

    def menu_toggle(self) -> None:
        self._send("MENU_TOGGLE")

    def quit(self) -> None:
        """Clean shutdown of the running content (netcmd QUIT). RA flushes SRAM/autosave on
        its way out -- the SAVE-SAFE exit, vs a killgame SIGKILL that can lose battery saves
        since the last autosave. network_cmd_enable is forced true per launch by runemu-fps.sh
        (verified live 2026-07-07). The catalog owns the two-press: RA's own input_exit_emulator
        + quit_press_twice are unbound on-device so only WE quit (no native popup, no double-quit)."""
        self._send("QUIT")

    def save_state(self) -> None:
        self._send("SAVE_STATE")

    def load_state(self) -> None:
        self._send("LOAD_STATE")

    # NOTE: the absolute 'SET_STATE_SLOT n' netcmd is silently IGNORED on this RA build
    # (verified live 2026-06-10: the save landed in the current slot). Slot targeting must
    # use these RELATIVE pulses against a caller-tracked mirror. Slot -1 = the .state.auto
    # autosave slot (verified addressable: MINUS below 0 then SAVE_STATE wrote .state.auto).
    def state_slot_plus(self) -> None:
        self._send("STATE_SLOT_PLUS")

    def state_slot_minus(self) -> None:
        self._send("STATE_SLOT_MINUS")

    def screenshot(self) -> None:
        self._send("SCREENSHOT")

    def set_shader(self, path: str) -> None:
        """Live-load a shader preset into the running core (SET_SHADER <abs path>).
        Verified on this build 2026-07-05 (savestate-pinned pixel diffs): applies within
        ~1 frame while RUNNING; a PAUSED frame does NOT repaint until the next emulated
        frame. Callers pass /tmp/shaders/stock.glsl for 'off' (empty-arg behavior is
        unverified on this build; stock = passthrough, visually identical to off)."""
        self._send(f"SET_SHADER {path}")

    def get_status(self) -> tuple[str, str] | None:
        """RA GET_STATUS -> (state, payload) or None if no reply.
        Reply form: 'GET_STATUS <STATE>[ <system>,<content>,crc32=<crc>]'.
        VERIFIED LIVE on the RG DS RA build (2026-06-10): the netcmd socket gives NO
        reply at all while the core + content are still booting, then answers
        'PLAYING ...' the instant content is live. So the FIRST non-None reply is the
        real "game has actually started" signal -- window-map happened at t=0.9s but the
        first GET_STATUS reply landed at t=7.3s (the ~6.4s ROM boot). Use this to time the
        now-playing switch + session timer, NOT the window-map (which is ~6s too early)."""
        res = self._query("GET_STATUS")
        if not res or not res.startswith("GET_STATUS"):
            return None
        parts = res.split(" ", 2)
        state = parts[1].strip() if len(parts) > 1 else ""
        payload = parts[2].strip() if len(parts) > 2 else ""
        return (state, payload)

    def status_request(self) -> None:
        """Fire a GET_STATUS with NO wait -- pair with poll_status_reply() on a later tick.
        Render-loop callers must use this split form: the blocking get_status() parks the
        caller in recvfrom for the full socket timeout whenever RA is still booting (the
        no-reply-while-booting behavior documented above), which froze the UI for ~250ms
        out of every 300ms poll for the whole boot window."""
        self._send("GET_STATUS")

    def poll_status_reply(self) -> tuple[str, str] | None:
        """Non-blocking drain of any queued GET_STATUS reply -> (state, payload), or None
        if nothing has arrived yet. Keeps only the newest GET_STATUS datagram; non-status
        packets are discarded (their blocking callers prefix-check and retry anyway)."""
        last = None
        self._sock.setblocking(False)
        try:
            while True:
                try:
                    data, _ = self._sock.recvfrom(1024)
                except OSError:
                    break
                res = data.decode("ascii", errors="replace").strip()
                if res.startswith("GET_STATUS"):
                    last = res
        finally:
            self._sock.settimeout(self._timeout)
        if last is None:
            return None
        parts = last.split(" ", 2)
        return (parts[1].strip() if len(parts) > 1 else "",
                parts[2].strip() if len(parts) > 2 else "")

    def content_loaded(self) -> bool | None:
        """True once RA reports content live (PLAYING or PAUSED); False if CONTENTLESS;
        None if no reply yet (still booting -- the common pre-load case on this device)."""
        st = self.get_status()
        if st is None:
            return None
        return st[0] in ("PLAYING", "PAUSED")

    def get_config_param(self, param: str) -> str | None:
        res = self._query(f"GET_CONFIG_PARAM {param}")
        if res and res.startswith("GET_CONFIG_PARAM"):
            parts = res.split(" ", 2)
            if len(parts) > 2:
                return parts[2].strip()
        return None

    def get_savestate_directory(self) -> str | None:
        return self.get_config_param("savestate_directory")

    def get_menu_active(self) -> bool | None:
        res = self.get_config_param("menu_active")
        if res is None:
            return None
        return res.strip().lower() == "true"
