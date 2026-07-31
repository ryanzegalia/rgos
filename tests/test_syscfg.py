# SPDX-License-Identifier: GPL-2.0-or-later
"""
Off-device acceptance tests for syscfg.py (build-plan Step 1).

Pure stdlib, no pytest -- run with `python3 tests/test_syscfg.py` (or `python ...`) on any
host. Each gate works on a throwaway copy of a representative system.cfg in a temp dir.

The six plan gates:
  1. Zero-edit round-trip is BYTE-IDENTICAL.
  2. Set an existing key edits the LAST matching line in place; no duplicate appended.
  3. Set a NEW key appends one line; the file is otherwise unchanged.
  4. Duplicate-key file: last-wins on read; an edit hits the last line.
  5. A value containing '=' round-trips intact.
  6. Blocked keys (retroachievements password/token) are preserved verbatim and never
     appear in get_effective / the value model / a repr.
Plus: get_effective precedence, clear_key (reset-to-global), per-game shadow detection,
and write-refusal for blocked keys.
"""

import os
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "storage", "lowerdeck"))

import syscfg  # noqa: E402

# A representative system.cfg: comments, a blank line, global + per-system keys, a real
# duplicate (global.smooth twice, different values), plaintext creds, a value-with-'=',
# and a per-game override line. Linux line endings, trailing newline, key=value no spaces.
FIXTURE = (
    "# ROCKNIX system.cfg (test fixture)\n"
    "global.audiolatency=32\n"
    "global.analogue=1\n"
    "n64.analogue=0\n"
    "global.shaderset=scanlines\n"
    "gba.shaderset=none\n"
    "global.smooth=0\n"
    "\n"
    "global.retroachievements.username=testuser\n"
    "global.retroachievements.password=hunter2secret\n"
    "global.retroachievements.token=ABCDEF0123456789TOKEN\n"
    "snes.ratio=4/3\n"
    "global.custom_path=/storage/foo=bar/baz\n"
    'n64["Super Mario 64"].ratio=16/9\n'
    "# a legal duplicate -- setsettings sed/appends, so dupes happen\n"
    "global.smooth=1\n"
)

SECRETS = ("hunter2secret", "ABCDEF0123456789TOKEN")

_results = []


def _check(name, fn):
    try:
        fn()
        _results.append((name, True, ""))
    except AssertionError as e:
        _results.append((name, False, str(e) or "assertion failed"))
    except Exception as e:  # pragma: no cover - surfaces unexpected breakage
        _results.append((name, False, "%s: %s" % (type(e).__name__, e)))


def _fresh():
    """Write the fixture to a unique temp file, return its path."""
    fd, path = tempfile.mkstemp(prefix="system_", suffix=".cfg")
    os.close(fd)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(FIXTURE)
    return path


def _raw_bytes(path):
    with open(path, "rb") as f:
        return f.read()


# --- gate 1: byte-identical zero-edit round-trip ------------------------------

def test_round_trip_identical():
    path = _fresh()
    before = _raw_bytes(path)
    lines = syscfg.read_lines(path)
    syscfg._atomic_write(path, lines)          # rewrite with NO change
    after = _raw_bytes(path)
    assert before == after, "zero-edit round-trip changed bytes"
    os.remove(path)


# --- gate 2: set existing edits last line in place, no dup --------------------

def test_set_existing_in_place():
    path = _fresh()
    n_before = len(syscfg.read_lines(path))
    syscfg.set_key("snes.ratio", "16/9", path=path)
    lines = syscfg.read_lines(path)
    assert len(lines) == n_before, "line count changed on in-place edit"
    hits = [l for l in lines if syscfg._line_key(l) == "snes.ratio"]
    assert len(hits) == 1, "expected exactly one snes.ratio line, got %d" % len(hits)
    assert syscfg._line_value(hits[0]) == "16/9", "value not updated"
    os.remove(path)


# --- gate 3: set new key appends one line, rest unchanged ---------------------

def test_set_new_appends_one():
    path = _fresh()
    before = syscfg.read_lines(path)
    syscfg.set_key("global.show_fps", "1", path=path)
    after = syscfg.read_lines(path)
    assert len(after) == len(before) + 1, "expected exactly one appended line"
    assert after[:-1] == before, "existing lines changed when appending a new key"
    assert syscfg._line_key(after[-1]) == "global.show_fps"
    assert syscfg._line_value(after[-1]) == "1"
    os.remove(path)


# --- gate 4: duplicate key -> last wins on read, edit hits the last -----------

def test_duplicate_last_wins():
    path = _fresh()
    cfg = syscfg.SystemCfg(path)
    assert cfg.get_raw("global.smooth") == "1", "read should resolve last duplicate (=1)"
    val, scope = cfg.get_effective(None, "smooth")
    assert (val, scope) == ("1", syscfg.INHERITED), "effective global should be last dup"

    syscfg.set_key("global.smooth", "9", path=path)
    lines = syscfg.read_lines(path)
    smooth = [(i, syscfg._line_value(l)) for i, l in enumerate(lines)
              if syscfg._line_key(l) == "global.smooth"]
    assert len(smooth) == 2, "edit must not collapse the duplicate"
    assert smooth[0][1] == "0", "the FIRST duplicate must be left untouched"
    assert smooth[1][1] == "9", "the LAST duplicate must be the one edited"
    os.remove(path)


# --- gate 5: value containing '=' round-trips --------------------------------

def test_value_with_equals():
    path = _fresh()
    cfg = syscfg.SystemCfg(path)
    assert cfg.get_raw("global.custom_path") == "/storage/foo=bar/baz", "read mangled '='"
    syscfg.set_key("global.custom_path", "/x=y=z", path=path)
    cfg.reload()
    assert cfg.get_raw("global.custom_path") == "/x=y=z", "write mangled a value with '='"
    os.remove(path)


# --- gate 6: credential containment ------------------------------------------

def test_credentials_contained():
    path = _fresh()
    cfg = syscfg.SystemCfg(path)

    # never in the value model
    for k in ("global.retroachievements.password", "global.retroachievements.token"):
        assert cfg.get_raw(k) is None, "blocked key leaked via get_raw: %s" % k
        assert k not in cfg._values, "blocked key entered the value model: %s" % k

    # never via get_effective
    for key in ("retroachievements.password", "retroachievements.token"):
        assert cfg.get_effective(None, key) == (None, syscfg.UNSET)

    # the secret VALUE never appears in the value model's repr
    model_repr = repr(cfg._values)
    for s in SECRETS:
        assert s not in model_repr, "secret leaked into value-model repr"

    # but the raw lines (and thus the file) still hold them verbatim for round-trip
    blob = "".join(cfg.lines)
    for s in SECRETS:
        assert s in blob, "credential line was dropped (must be preserved opaquely)"

    # a zero-edit rewrite preserves the credential lines byte-for-byte
    before = _raw_bytes(path)
    syscfg._atomic_write(path, cfg.lines)
    assert _raw_bytes(path) == before, "rewrite altered credential bytes"

    # writes refuse blocked keys
    for k in ("global.retroachievements.password", "global.retroachievements.token"):
        try:
            syscfg.set_key(k, "x", path=path)
            assert False, "set_key must refuse blocked key %s" % k
        except ValueError:
            pass
        try:
            syscfg.clear_key(k, path=path)
            assert False, "clear_key must refuse blocked key %s" % k
        except ValueError:
            pass
    os.remove(path)


# --- precedence: override > inherited > unset --------------------------------

def test_precedence():
    path = _fresh()
    cfg = syscfg.SystemCfg(path)
    # n64.analogue=0 overrides global.analogue=1
    assert cfg.get_effective("n64", "analogue") == ("0", syscfg.OVERRIDE)
    # snes has no analogue override -> inherits global
    assert cfg.get_effective("snes", "analogue") == ("1", syscfg.INHERITED)
    # gba.shaderset=none overrides global.shaderset=scanlines
    assert cfg.get_effective("gba", "shaderset") == ("none", syscfg.OVERRIDE)
    # a key set on no scope -> unset
    assert cfg.get_effective("snes", "runahead") == (None, syscfg.UNSET)
    os.remove(path)


# --- clear_key: reset-to-global drops the override ---------------------------

def test_clear_key_resets_override():
    path = _fresh()
    removed = syscfg.clear_key("n64.analogue", path=path)
    assert removed is True, "clear_key should report a removal"
    cfg = syscfg.SystemCfg(path)
    # n64 now inherits global.analogue=1
    assert cfg.get_effective("n64", "analogue") == ("1", syscfg.INHERITED)
    # global.analogue itself untouched
    assert cfg.get_raw("global.analogue") == "1"
    # clearing an absent key is a no-op False
    assert syscfg.clear_key("snes.nonesuch", path=path) is False
    os.remove(path)


# --- per-game shadow detection (heuristic) ----------------------------------

def test_per_game_shadow():
    path = _fresh()
    cfg = syscfg.SystemCfg(path)
    rom = cfg.find_per_game("n64", "ratio")
    assert rom == "Super Mario 64", "per-game rom token not detected, got %r" % rom
    # the per-game key must NOT pollute system/global resolution
    assert cfg.get_effective("n64", "ratio") == (None, syscfg.UNSET)
    assert cfg.find_per_game("snes", "ratio") is None
    os.remove(path)


def test_set_existing_preserves_spacing():
    # 'key = val' style: editing the value must keep the spacing around '=' (only the value
    # token changes), and must NOT collapse it to 'key =val'.
    fd, path = tempfile.mkstemp(prefix="spaced_", suffix=".cfg")
    os.close(fd)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write("global.spaced = 7\nglobal.tight=1\n")
    syscfg.set_key("global.spaced", "9", path=path)
    syscfg.set_key("global.tight", "0", path=path)
    with open(path, "r", encoding="utf-8", newline="") as f:
        body = f.read()
    assert "global.spaced = 9\n" in body, "spacing around '=' was not preserved: %r" % body
    assert "global.tight=0\n" in body, "tight format mangled: %r" % body
    os.remove(path)


def test_append_matches_crlf():
    # A CRLF file must stay all-CRLF after appending a new key (no mixed endings).
    fd, path = tempfile.mkstemp(prefix="crlf_", suffix=".cfg")
    os.close(fd)
    with open(path, "wb") as f:
        f.write(b"global.audiolatency=32\r\nglobal.analogue=1\r\n")
    syscfg.set_key("global.show_fps", "1", path=path)
    raw = _raw_bytes(path)
    assert b"global.show_fps=1\r\n" in raw, "appended line should use CRLF: %r" % raw
    assert b"\n" not in raw.replace(b"\r\n", b""), "mixed line endings introduced: %r" % raw
    os.remove(path)


def main():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            _check(name, fn)
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    for name, ok, msg in _results:
        mark = "PASS" if ok else "FAIL"
        line = "  [%s] %s" % (mark, name)
        if not ok:
            line += "  -- " + msg
        print(line)
    print("\n%d/%d passed" % (passed, total))
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
