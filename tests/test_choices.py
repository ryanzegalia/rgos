# SPDX-License-Identifier: GPL-2.0-or-later
"""
Off-device tests for choices.py -- the PICKER choice sources (shaders, video filters).

Builds throwaway fixture trees and asserts the device-truth rules hold without a device:
  * shaders: ONLY .glslp surface (gl driver can't load .slangp/.cgp -> hiding them is honesty);
    value is the path RELATIVE to the root (what `--set-shader /tmp/shaders/<v>` needs); loose
    presets land under 'General'; sorted (group, label).
  * video filters: only the INTERSECTION of the 32bit/64bit dirs (so a choice is never a missing
    file for the launched core's bitness); value is the bare filename.
  * pretty_label: off -> 'None'; else basename, extension stripped, underscores spaced.
  * a missing/unreadable root degrades to [] (never raises -- catalog IS the frontend).
Run: `python3 tests/test_choices.py`.
"""

import os
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "storage", "lowerdeck"))

import choices  # noqa: E402

_results = []


def _check(name, fn):
    try:
        fn()
        _results.append((name, True, ""))
    except AssertionError as e:
        _results.append((name, False, str(e) or "assertion failed"))
    except Exception as e:  # pragma: no cover
        _results.append((name, False, "%s: %s" % (type(e).__name__, e)))


def _touch(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write("shaders = 1\n")


def _shader_tree():
    root = tempfile.mkdtemp(prefix="shaders_")
    _touch(os.path.join(root, "bilinear.glslp"))
    _touch(os.path.join(root, "Brighter-with_Contrast.glslp"))
    _touch(os.path.join(root, "annotated_passthru.slang"))   # not a preset -> ignored
    _touch(os.path.join(root, "two.slangp"))                 # slang preset -> hidden (gl driver)
    _touch(os.path.join(root, "old.cgp"))                    # Cg preset -> hidden (gl driver)
    _touch(os.path.join(root, "crt", "zfast-crt.glslp"))
    _touch(os.path.join(root, "crt", "crt-pi.glslp"))
    _touch(os.path.join(root, "crt", "vulkan-only.slangp"))  # hidden
    _touch(os.path.join(root, "handheld", "lcd3x.glslp"))
    return root


def _filter_tree(only32=("Only32.filt",), only64=("Only64.filt",), common=("2xBR.filt", "Scale2x.filt")):
    root = tempfile.mkdtemp(prefix="filters_")
    for fn in common + only32:
        _touch(os.path.join(root, "32bit", "video", fn))
    for fn in common + only64:
        _touch(os.path.join(root, "64bit", "video", fn))
    return root


# ---- pretty_label -------------------------------------------------------------

def test_pretty_off_values():
    for v in (None, "", "none", "0", "false"):
        assert choices.pretty_label(v) == "None", repr(v)


def test_pretty_strips_dir_and_ext():
    assert choices.pretty_label("crt/zfast-crt.glslp") == "zfast-crt"
    assert choices.pretty_label("bilinear.glslp") == "bilinear"
    assert choices.pretty_label("two.slangp") == "two"
    assert choices.pretty_label("old.cgp") == "old"


def test_pretty_filter_underscores_spaced():
    assert choices.pretty_label("Blargg_NTSC_SNES_Composite.filt") == "Blargg NTSC SNES Composite"
    assert choices.pretty_label("2xBR.filt") == "2xBR"


# ---- shaders ------------------------------------------------------------------

def test_shaders_glslp_only():
    root = _shader_tree()
    try:
        vals = [c.value for c in choices.list_shaders(root)]
        assert all(v.endswith(".glslp") for v in vals), vals
        # the slangp/cgp/slang files must NOT appear (gl driver can't load them honestly)
        assert not any("slang" in v or v.endswith(".cgp") for v in vals), vals
        assert set(vals) == {
            "Brighter-with_Contrast.glslp", "bilinear.glslp",
            "crt/crt-pi.glslp", "crt/zfast-crt.glslp", "handheld/lcd3x.glslp"}, vals
    finally:
        _rmtree(root)


def test_shaders_value_is_relpath_forward_slash():
    root = _shader_tree()
    try:
        by_label = {c.label: c for c in choices.list_shaders(root)}
        assert by_label["zfast-crt"].value == "crt/zfast-crt.glslp"
        assert "/" in by_label["zfast-crt"].value and "\\" not in by_label["zfast-crt"].value
        assert by_label["lcd3x"].value == "handheld/lcd3x.glslp"
    finally:
        _rmtree(root)


def test_shaders_grouping_and_sort():
    root = _shader_tree()
    try:
        items = choices.list_shaders(root)
        groups = {c.label: c.group for c in items}
        assert groups["bilinear"] == "General", "loose presets group under General"
        assert groups["zfast-crt"] == "crt"
        assert groups["lcd3x"] == "handheld"
        # sorted by (group.lower(), label.lower())
        keyed = [(c.group.lower(), c.label.lower()) for c in items]
        assert keyed == sorted(keyed), keyed
    finally:
        _rmtree(root)


def test_shaders_missing_root_is_empty():
    assert choices.list_shaders("/nonexistent/shaders/xyz") == []


# ---- video filters ------------------------------------------------------------

def test_filters_intersection_only():
    root = _filter_tree()
    try:
        vals = {c.value for c in choices.list_video_filters(root)}
        assert vals == {"2xBR.filt", "Scale2x.filt"}, vals
        assert "Only32.filt" not in vals and "Only64.filt" not in vals, "bitness-only filters lie"
    finally:
        _rmtree(root)


def test_filters_value_is_bare_filename():
    root = _filter_tree()
    try:
        for c in choices.list_video_filters(root):
            assert "/" not in c.value and c.value.endswith(".filt"), c.value
            assert c.group == "", "filters are a flat list"
    finally:
        _rmtree(root)


def test_filters_sorted_by_label():
    root = _filter_tree(common=("Zoom.filt", "Alpha.filt", "mid.filt"))
    try:
        labels = [c.label for c in choices.list_video_filters(root)]
        assert labels == sorted(labels, key=str.lower), labels
    finally:
        _rmtree(root)


def test_filters_missing_root_is_empty():
    assert choices.list_video_filters("/nonexistent/filters/xyz") == []


def _rmtree(path):
    import shutil
    shutil.rmtree(path, ignore_errors=True)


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