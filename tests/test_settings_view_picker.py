# SPDX-License-Identifier: GPL-2.0-or-later
"""
Off-device tests for the PICKER navigation state machine in settings_view.py.

The picker logic (open -> folder level -> preset level -> back/close, current-selection match) is
pure enough to test without a device -- we mock `sdl2` so the SDL view imports, stub the choice
PROVIDER (no real /tmp/shaders), and drive the nav directly. This locks the parts a future edit
could break silently: the 'None (off)' prepend, General-first folder ordering, group drill, the
back stack (pop level vs close picker), and the scroll save/restore on open/close.

Rendering itself is verified by the on-device `--shot` path, not here. Run:
`python3 tests/test_settings_view_picker.py`.
"""

import os
import sys
import tempfile
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "storage", "lowerdeck"))

# Mock the SDL binding so the view module imports off-device. The nav methods under test never
# call into sdl; only the draw/render helpers do, and we don't exercise those here.
sys.modules.setdefault("sdl2", mock.MagicMock())

import syscfg              # noqa: E402
import choices             # noqa: E402
import settings_model as model  # noqa: E402
import settings_view as sv      # noqa: E402

_CFG = {
    "panel": (230, 230, 235), "accent": (40, 140, 220),
    "text": (20, 20, 20), "text_dim": (120, 120, 120),
    "pad_inner": 10, "corner_radius": 0,
}

# choices.list_shaders returns leaves pre-sorted by (group, label); the view relies on that
# contract (it doesn't re-sort within a group), so the fixture honors it: aperture before zfast.
_GROUPED = [
    choices.Choice("a.glslp", "a", "General"),
    choices.Choice("crt/aperture.glslp", "aperture", "crt"),
    choices.Choice("crt/zfast.glslp", "zfast", "crt"),
]
_FLAT = [
    choices.Choice("2xBR.filt", "2xBR", ""),
    choices.Choice("Scale2x.filt", "Scale2x", ""),
]

_results = []


def _check(name, fn):
    try:
        fn()
        _results.append((name, True, ""))
    except AssertionError as e:
        _results.append((name, False, str(e) or "assertion failed"))
    except Exception as e:  # pragma: no cover
        _results.append((name, False, "%s: %s" % (type(e).__name__, e)))


def _emu_row(key):
    emu = next(c for c in model.CATEGORIES if c.key == "emulation")
    return next(r for r in emu.rows if r.key == key)


def _fresh_view(provider_overrides):
    """A SettingsView with a temp (empty) system.cfg and the given {picker_id: (provider, grouped)}
    overrides installed into _PICKERS. Returns (view, cfg_path, restore_fn)."""
    fd, path = tempfile.mkstemp(prefix="svp_", suffix=".cfg")
    os.close(fd)
    open(path, "w").close()
    view = sv.SettingsView(renderer=None, cfg=_CFG, font_provider=lambda s: None, cfg_path=path)
    view._sys = syscfg.SystemCfg(path)
    view._cat = next(c for c in model.CATEGORIES if c.key == "emulation")
    saved = dict(sv._PICKERS)
    sv._PICKERS.update(provider_overrides)

    def restore():
        sv._PICKERS.clear()
        sv._PICKERS.update(saved)
        os.remove(path)
    return view, path, restore


def test_open_grouped_root_prepends_off_and_orders_general_first():
    view, _path, restore = _fresh_view({"shaders": (lambda: list(_GROUPED), True)})
    try:
        view.open_picker(_emu_row("shaderset"))
        assert view._pick is not None, "picker did not open"
        title, items = view._pick_level()
        assert title == "Shader", title
        assert items[0] == ("leaf", choices.Choice(choices.OFF_VALUE, "None (off)", "")), items[0]
        groups = [g for kind, g in items if kind == "group"]
        assert groups == ["General", "crt"], "General must sort first, then folders alpha: %r" % groups
    finally:
        restore()


def test_flat_root_lists_every_choice_no_groups():
    view, _path, restore = _fresh_view({"videofilter": (lambda: list(_FLAT), False)})
    try:
        view.open_picker(_emu_row("videofilter"))
        _title, items = view._pick_level()
        assert items[0][0] == "leaf" and items[0][1].value == choices.OFF_VALUE
        assert all(kind == "leaf" for kind, _ in items), "flat picker has no group nodes"
        assert [c.value for kind, c in items[1:]] == ["2xBR.filt", "Scale2x.filt"]
    finally:
        restore()


def test_drill_group_then_back_pops_then_closes_and_restores_scroll():
    view, _path, restore = _fresh_view({"shaders": (lambda: list(_GROUPED), True)})
    try:
        view._sc.offset = 123.0                      # pretend we'd scrolled the rows list
        view.open_picker(_emu_row("shaderset"))
        assert view._pick["saved_offset"] == 123.0
        view._enter_group("crt")
        title, items = view._pick_level()
        assert title == "crt"
        assert [c.value for kind, c in items] == ["crt/aperture.glslp", "crt/zfast.glslp"], \
            "group level lists that folder's leaves, sorted by label"
        view.request_back()                          # crt -> root (pop one level)
        assert view._pick is not None and len(view._pick["stack"]) == 1
        view.request_back()                          # root -> close picker, restore scroll
        assert view._pick is None, "backing out of the picker root must close it"
        assert view._sc.offset == 123.0, "the setting-list scroll must be restored on close"
    finally:
        restore()


def test_apply_pick_writes_global_and_closes():
    view, path, restore = _fresh_view({"shaders": (lambda: list(_GROUPED), True)})
    try:
        view.open_picker(_emu_row("shaderset"))
        view._enter_group("crt")
        view._apply_pick("crt/zfast.glslp")
        assert view._pick is None, "picking a value pops back to the rows"
        cfg = syscfg.SystemCfg(path)
        assert cfg.get_raw("global.shaderset") == "crt/zfast.glslp"
    finally:
        restore()


def test_current_selection_match():
    view, _path, restore = _fresh_view({"shaders": (lambda: list(_GROUPED), True)})
    try:
        view.open_picker(_emu_row("shaderset"))
        view._pick["current"] = "crt/zfast.glslp"
        assert view._pick_value_is_current("crt/zfast.glslp") is True
        assert view._pick_value_is_current("a.glslp") is False
        assert view._pick_value_is_current(choices.OFF_VALUE) is False, "a set shader is not 'off'"
        view._pick["current"] = "none"
        assert view._pick_value_is_current(choices.OFF_VALUE) is True, "'none' marks the off leaf"
        view._pick["current"] = None
        assert view._pick_value_is_current(choices.OFF_VALUE) is False, "unset marks nothing (honest)"
    finally:
        restore()


def test_unknown_picker_id_does_not_open():
    view, _path, restore = _fresh_view({})
    try:
        # a row whose picker id isn't registered must no-op, not crash or half-open
        row = model._prow("bogus", "Bogus", "no_such_source")
        view.open_picker(row)
        assert view._pick is None, "an unknown picker id must leave _pick None"
    finally:
        restore()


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