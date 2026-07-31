# SPDX-License-Identifier: GPL-2.0-or-later
"""
syscfg.py -- read / atomically-write ROCKNIX system.cfg for the lowerdeck Settings view.

The Settings UI WRITES system.cfg; the firmware's setsettings.sh APPLIES the chosen keys
into retroarch.cfg at the NEXT game launch. We never touch retroarch.cfg -- it is
regenerated each launch, so our edit there would be thrown away (the "setsettings trap").

This module is self-contained and SDL-free: plain text in, plain text out, so it is
fully testable off-device. It owns ALL system.cfg reads and writes.

Design (from the build plan):
  * Line-oriented, NOT dict-reconstruct -- preserves comments, blanks, ordering, and
    LEGAL duplicate keys (setsettings sed/appends, so duplicates occur in practice).
  * Reads resolve the effective value by precedence: <system>.<key> (override) >
    global.<key> (inherited) > unset. A duplicate key resolves LAST-occurrence-wins.
  * Writes edit the LAST matching line IN PLACE (never reconstruct from a map, never
    append a duplicate when one already exists); atomic via same-dir tmp + fsync +
    os.replace. The tmp MUST be in the same directory (same filesystem) or os.replace
    degrades to a non-atomic copy.
  * Credentials are CONTAINED at the parse boundary: retroachievements.password/token
    are preserved byte-for-byte as opaque lines on rewrite but are NEVER loaded into the
    value model, NEVER returned by get_effective/get_raw, NEVER eligible for any picker.
    No function here interpolates a parsed VALUE into a log/exception -- keys by name only.

Mirrors the existing idioms it sits next to:
  * SYSTEM_CFG path + key matching from ra_proxy.py:_cfg_value (partition on '=',
    stripped LHS == key).
  * tmp + os.replace atomic write from catalog.py:_thumb_gen_worker (lesson 75), with the
    fsync the plan adds; NOT the drastic.cfg truncate-rewrite (catalog.py:_assert_drastic_cfg).
"""

import os

SYSTEM_CFG = "/storage/.config/system/configs/system.cfg"

# Credential containment. Blocked keys are passed through on rewrite as opaque raw lines
# but never enter the value model. The first two are the exact keys ra_proxy.py reads from
# system.cfg; ("password", "token") is a defensive contains-guard so any future secret-ish
# key is also kept out of the model and any log/repr.
BLOCKED_KEY_SUBSTRINGS = (
    "retroachievements.password",
    "retroachievements.token",
    "password",
    "token",
)


def is_blocked(full_key):
    """True if full_key must never enter the value model (credential containment)."""
    k = full_key.lower()
    return any(sub in k for sub in BLOCKED_KEY_SUBSTRINGS)


# --- line helpers -------------------------------------------------------------

def _split_ending(line):
    r"""Return (body, ending) where ending is the trailing newline ('' | '\n' | '\r\n' | '\r')."""
    if line.endswith("\r\n"):
        return line[:-2], "\r\n"
    if line.endswith("\n"):
        return line[:-1], "\n"
    if line.endswith("\r"):
        return line[:-1], "\r"
    return line, ""


def _line_key(line):
    """The config key a line defines, or None for blanks / comments / non key=val lines.

    Mirrors ra_proxy._cfg_value's matching (partition on '=', key is the stripped LHS), so
    both 'key=val' and 'key = val' resolve to the same key.
    """
    body, _ = _split_ending(line)
    s = body.lstrip()
    if not s or s.startswith("#"):
        return None
    k, sep, _v = s.partition("=")
    if not sep:
        return None
    return k.strip()


def _line_value(line):
    """The value a key=val line holds: everything after the first '=', stripped."""
    body, _ = _split_ending(line)
    _k, sep, v = body.partition("=")
    if not sep:
        return None
    return v.strip()


def _set_line_value(line, value):
    """Rewrite a key=val line with a new value, preserving EVERYTHING except the value
    token: the 'key=' prefix verbatim (including any spacing up to and including the first
    '='), the whitespace immediately around the value, and the original line ending. We edit
    in place rather than re-serialize, so a 'key = val' line keeps its spacing and a value
    that itself contains '=' round-trips intact."""
    body, ending = _split_ending(line)
    eq = body.find("=")
    if eq < 0:                        # not a key=val line; leave it untouched
        return line
    before = body[:eq + 1]            # 'key=' / 'key =' -- verbatim through the first '='
    after = body[eq + 1:]            # the old value with its surrounding whitespace
    if after.strip() == "":          # empty / whitespace-only old value
        return before + after + str(value) + ending
    lead = after[:len(after) - len(after.lstrip())]
    trail = after[len(after.rstrip()):]
    return before + lead + str(value) + trail + ending


# --- read ---------------------------------------------------------------------

def read_lines(path=SYSTEM_CFG):
    """Raw lines verbatim (endings preserved, no newline translation). [] if absent.

    newline="" disables universal-newline translation so a Linux ('\\n') file round-trips
    byte-identically even when this runs on a Windows test host.
    """
    try:
        with open(path, "r", encoding="utf-8", newline="") as f:
            return f.readlines()
    except OSError:
        return []


def _last_index(lines, full_key):
    """Index of the LAST line defining full_key, or -1 (duplicate keys: last wins)."""
    found = -1
    for i, line in enumerate(lines):
        if _line_key(line) == full_key:
            found = i
    return found


# --- write (always re-read from disk first) -----------------------------------

def _fsync_dir(d):
    """fsync a directory so a just-completed os.replace survives a power loss (the durable-
    rename pattern). Best-effort: unsupported on some platforms (e.g. Windows raises on
    opening a directory), and a failure here never undoes the already-atomic replace."""
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write(path, lines):
    """Write lines to a same-dir tmp file, flush+fsync, os.replace onto path, then fsync the
    directory so the rename itself is power-loss durable.

    Copies catalog.py:_thumb_gen_worker (tmp suffix on the dest path + os.replace) and adds
    the file+dir fsync the plan requires for a power-loss-safe config write. The tmp carries
    a per-process suffix so a concurrent writer (or a peer like set_setting.sh) can't clobber
    an in-progress file via a shared fixed name. Cleans up the tmp on failure. NOT the
    drastic.cfg truncate-rewrite (a mid-write power-pull there leaves a truncated file).
    """
    tmp = "%s.tmp.%d" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.writelines(lines)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        _fsync_dir(os.path.dirname(path) or ".")
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def set_key(full_key, value, path=SYSTEM_CFG):
    """Set full_key=value. Re-reads disk NOW (ES / set_setting.sh are peer writers, so we
    never write from a stale snapshot), edits the LAST matching line in place, or appends
    one if the key is absent, then atomic-writes. Refuses blocked (credential) keys."""
    if is_blocked(full_key):
        raise ValueError("refusing to write a blocked key")
    lines = read_lines(path)
    idx = _last_index(lines, full_key)
    if idx >= 0:
        lines[idx] = _set_line_value(lines[idx], value)
    else:
        # Match the file's existing line ending so we never introduce a mixed-ending file.
        nl = "\r\n" if any(l.endswith("\r\n") for l in lines) else "\n"
        # Make sure the current last line is newline-terminated before we append, or the
        # new key would be concatenated onto it.
        if lines:
            body, ending = _split_ending(lines[-1])
            if ending == "":
                lines[-1] = body + nl
        lines.append("%s=%s%s" % (full_key, value, nl))
    _atomic_write(path, lines)


def clear_key(full_key, path=SYSTEM_CFG):
    """Delete the LAST line defining full_key (used by 'reset to global' = drop the
    <sys>.<key> override so the system inherits global again). Returns True if a line was
    removed, False if the key was absent. Refuses blocked keys."""
    if is_blocked(full_key):
        raise ValueError("refusing to touch a blocked key")
    lines = read_lines(path)
    idx = _last_index(lines, full_key)
    if idx < 0:
        return False
    del lines[idx]
    _atomic_write(path, lines)
    return True


# --- snapshot for display -----------------------------------------------------

OVERRIDE = "override"
INHERITED = "inherited"
UNSET = "unset"


class SystemCfg:
    """A read snapshot of system.cfg for rendering the Settings rows. Cheap to rebuild;
    call reload() after every write so the view reflects disk. Credentials never enter the
    value model, so no repr/dump of this object can leak them."""

    def __init__(self, path=SYSTEM_CFG):
        self.path = path
        self.reload()

    def reload(self):
        self.lines = read_lines(self.path)
        # Value model: managed (non-blocked) full_key -> value, LAST occurrence wins.
        self._values = {}
        for line in self.lines:
            k = _line_key(line)
            if k is None or is_blocked(k):
                continue
            self._values[k] = _line_value(line)

    def get_raw(self, full_key):
        """Value for an exact full_key (managed keys only), or None."""
        if is_blocked(full_key):
            return None
        return self._values.get(full_key)

    def get_effective(self, system, key):
        """(value, scope) for `key` on `system`, by precedence:
        <system>.<key> -> (v, OVERRIDE); global.<key> -> (v, INHERITED); else (None, UNSET).
        A falsy `system` means the global scope itself."""
        if is_blocked(key):
            return (None, UNSET)
        if system:
            v = self._values.get("%s.%s" % (system, key))
            if v is not None:
                return (v, OVERRIDE)
        v = self._values.get("global.%s" % key)
        if v is not None:
            return (v, INHERITED)
        return (None, UNSET)

    def find_per_game(self, system, key):
        """Best-effort detect a per-game override that would SHADOW a system/global edit.
        Format CONFIRMED from firmware source 2026-07-07 (/etc/profile.d/001-functions
        get_setting): `<system>["<rom-basename-with-ext>"].<key>` resolves before the
        system and global tiers. Returns the rom token of the first match, or None.
        The FX browser's per-game scope (catalog._fx_persist) DOES edit these keys;
        this helper only powers the Settings view's one-line shadow note."""
        prefix = "%s[" % system
        suffix = "].%s" % key
        for line in self.lines:
            k = _line_key(line)
            if k and k.startswith(prefix) and k.endswith(suffix):
                inner = k[len(prefix):-len(suffix)]
                return inner.strip().strip('"').strip("'") or "?"
        return None
