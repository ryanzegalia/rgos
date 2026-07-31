# SPDX-License-Identifier: GPL-2.0-or-later
"""
Off-device tests for settings_model.py (build-plan Step 3, pure logic).

Exercises the tap semantics (toggle flip, choice wrap, stepper clamp, unset/out-of-range
handling), display strings, and the read->compute->write round trip via syscfg on a temp
file. The DEVICE-class tests stub devapply._run with a recorder that also simulates the
helper's own set_setting persistence, so the live-apply path round-trips off-device. No SDL.
Run: `python3 tests/test_settings_model.py`.
"""

import os
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "storage", "lowerdeck"))

import syscfg          # noqa: E402
import settings_model as sm  # noqa: E402
import devapply        # noqa: E402  -- DEVICE-class apply layer, stubbed in the device tests

FIXTURE = (
    "global.smooth=1\n"
    "global.incrementalsavestates=1\n"
    "global.audiolatency=64\n"
    "global.ratio=weirdcustomvalue\n"   # set but OUT of the choice list
    # showFPS, autosave, integerscale deliberately UNSET
)

# A system.cfg holding the DEVICE-namespace keys exactly as seen live on the RG DS.
DEV_FIXTURE = (
    "display.brightness=85\n"
    "display.brightness2=85\n"
    "display.contrast=50\n"
    "display.saturation=50\n"
    "display.hue=50\n"
    "audio.volume=20\n"
    "system.cpugovernor=performance\n"
    "system.gpuperf=performance\n"
    "system.battery.warning=0\n"
    "system.battery.warning_threshold=25\n"
    "system.suspendmode=mem\n"
)

_results = []


def _check(name, fn):
    try:
        fn()
        _results.append((name, True, ""))
    except AssertionError as e:
        _results.append((name, False, str(e) or "assertion failed"))
    except Exception as e:  # pragma: no cover
        _results.append((name, False, "%s: %s" % (type(e).__name__, e)))


def _fresh():
    fd, path = tempfile.mkstemp(prefix="sm_", suffix=".cfg")
    os.close(fd)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(FIXTURE)
    return path


def _dev_fresh():
    fd, path = tempfile.mkstemp(prefix="dev_", suffix=".cfg")
    os.close(fd)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(DEV_FIXTURE)
    return path


def _row(key):
    for r in sm.ROWS:
        if r.key == key:
            return r
    raise KeyError(key)


class _Recorder:
    """Stand-in for devapply._run: records each helper argv AND mimics the helper's own
    set_setting persistence into the temp system.cfg, so model.tap round-trips off-device
    exactly like the real device (where brightness/paneladj/volume each persist themselves)."""

    def __init__(self, path):
        self.path = path
        self.calls = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        prog = argv[0].rsplit("/", 1)[-1]
        if prog == "brightness" and len(argv) >= 4 and argv[1] == "set":   # set all <pct>
            syscfg.set_key("display.brightness", argv[3], path=self.path)
            syscfg.set_key("display.brightness2", argv[3], path=self.path)
        elif prog == "paneladj" and len(argv) >= 3:                        # <prop> <val>
            syscfg.set_key("display." + argv[1], argv[2], path=self.path)
        elif prog == "volume" and len(argv) >= 2:                          # <pct>
            syscfg.set_key("audio.volume", argv[1], path=self.path)


def _with_run(fn, path):
    """Run fn() with devapply._run swapped for a fresh _Recorder bound to `path`; restore
    afterwards. Returns the recorder so the test can assert the captured argv."""
    rec = _Recorder(path)
    orig = devapply._run
    devapply._run = rec
    try:
        fn(rec)
    finally:
        devapply._run = orig
    return rec


def test_rows_well_formed():
    assert sm.ROWS, "no rows defined"
    for r in sm.ROWS:
        assert r.kind in (sm.TOGGLE, sm.CHOICE, sm.STEPPER, sm.NSTEP, sm.PICKER,
                          sm.ACTION, sm.INFO, sm.TEXT), "bad kind: %r" % (r,)
        if r.kind in (sm.ACTION, sm.INFO):
            # Valueless rows: ACTION runs `apply` on tap, INFO reads it to draw a live fact.
            # Both need something to call, neither cycles a list or stores a value.
            assert r.cls == sm.DEVICE, "ACTION/INFO rows are DEVICE: %s" % r.key
            assert r.apply is not None, "ACTION/INFO row has nothing to run: %s" % r.key
            assert not r.choices, "ACTION/INFO row carries no choices: %s" % r.key
            assert not r.persist, "ACTION/INFO row persists nothing: %s" % r.key
        elif r.kind == sm.TEXT:
            # The value is typed on the on-screen keyboard, so there is no list to cycle.
            assert not r.choices, "TEXT row carries no choices: %s" % r.key
        elif r.kind == sm.NSTEP:
            assert r.cls == sm.DEVICE, "NSTEP must be a DEVICE row: %s" % r.key
            assert r.apply is not None or r.persist, "DEVICE NSTEP must apply or persist: %s" % r.key
            assert r.nmin < r.nmax and r.nstep > 0, "bad numeric range: %s" % r.key
            assert not r.choices, "NSTEP row must have no choices: %s" % r.key
        elif r.kind == sm.PICKER:
            assert r.cls in (sm.EMU, sm.DEVICE, sm.THEME), "unexpected PICKER class: %s" % r.key
            assert not r.choices, "PICKER has no static choices (enumerated live): %s" % r.key
            assert r.picker, "PICKER row needs a picker source id: %s" % r.key
        else:
            assert r.cls == sm.EMU or r.apply is not None or r.persist,\
                "non-NSTEP rows are EMU in v1 (update this test for a non-numeric DEVICE row later): %s" % r.key
            assert len(r.choices) >= 2, "row %s needs >=2 choices" % r.key
            if r.kind == sm.TOGGLE:
                assert set(r.choices) == {"0", "1"}, "toggle must be 0/1: %s" % r.key


def test_toggle_flip():
    r = _row("smooth")
    assert sm.next_value(r, "1") == "0"
    assert sm.next_value(r, "0") == "1"
    assert sm.next_value(r, "0", direction=-1) == "1"  # toggle wraps either way


def test_choice_wraps():
    r = _row("ratio")  # ("core","4/3","16/9","3/2")
    assert sm.next_value(r, "core") == "4/3"
    assert sm.next_value(r, "3/2") == "core", "choice should wrap past the end"
    assert sm.next_value(r, "core", direction=-1) == "3/2", "choice should wrap below the start"


def test_stepper_clamps():
    r = _row("audiolatency")  # ("16","32","64","96")
    assert sm.next_value(r, "32") == "64"
    assert sm.next_value(r, "96") == "96", "stepper must clamp at max (no wrap)"
    assert sm.next_value(r, "16", direction=-1) == "16", "stepper must clamp at min"
    assert sm.is_at_limit(r, "96", 1) is True
    assert sm.is_at_limit(r, "96", -1) is False
    assert sm.is_at_limit(r, "32", 1) is False


def test_unset_first_tap():
    r = _row("showFPS")
    assert sm.next_value(r, None) == "0", "unset forward -> first choice"
    assert sm.next_value(r, None, direction=-1) == "1", "unset back -> last choice"


def test_out_of_range_enters_list():
    r = _row("ratio")  # current 'weirdcustomvalue' not in choices
    # the raw value is preserved for display; first tap enters the list, never silent-snaps
    assert sm.next_value(r, "weirdcustomvalue") == "core"
    assert sm.display_value(r, "weirdcustomvalue") == "weirdcustomvalue"


def test_display_strings():
    assert sm.display_value(_row("smooth"), "1") == "On"
    assert sm.display_value(_row("smooth"), "0") == "Off"
    assert sm.display_value(_row("smooth"), None) == "Default"
    assert sm.display_value(_row("audiolatency"), "32") == "32 ms"
    assert sm.display_value(_row("ratio"), None) == "Default"


def test_effective_reads_global():
    path = _fresh()
    cfg = syscfg.SystemCfg(path)
    assert sm.effective(cfg, _row("smooth")) == ("1", syscfg.INHERITED)
    assert sm.effective(cfg, _row("showFPS")) == (None, syscfg.UNSET)
    os.remove(path)


def test_tap_writes_and_roundtrips():
    path = _fresh()
    cfg = syscfg.SystemCfg(path)
    # smooth 1 -> tap -> 0, persisted as global.smooth
    new = sm.tap(cfg, _row("smooth"), path=path)
    assert new == "0"
    cfg.reload()
    assert cfg.get_raw("global.smooth") == "0"
    assert sm.effective(cfg, _row("smooth")) == ("0", syscfg.INHERITED)

    # unset showFPS -> tap appends global.showFPS=0
    new = sm.tap(cfg, _row("showFPS"), path=path)
    assert new == "0"
    cfg.reload()
    assert cfg.get_raw("global.showFPS") == "0"

    # audiolatency 64 -> step up -> 96 (then clamp)
    assert sm.tap(cfg, _row("audiolatency"), path=path, direction=1) == "96"
    cfg.reload()
    assert sm.tap(cfg, _row("audiolatency"), path=path, direction=1) == "96"
    os.remove(path)


def test_full_key():
    r = _row("smooth")
    assert sm.full_key(r) == "global.smooth"
    assert sm.full_key(r, system="snes") == "snes.smooth"


def test_categories_well_formed():
    assert sm.CATEGORIES, "no categories"
    seen = set()
    for c in sm.CATEGORIES:
        assert c.key and c.label, "category needs key + label"
        assert c.key not in seen, "duplicate category key %s" % c.key
        seen.add(c.key)
        assert c.rows, "category %s has no rows" % c.key
    flat = [r for c in sm.CATEGORIES for r in c.rows]
    assert list(sm.ROWS) == flat, "ROWS must be the flattened category rows"


def test_achievements_keys_and_full_key():
    ach = next(c for c in sm.CATEGORIES if c.key == "achievements")
    keys = {r.key for r in ach.rows}
    assert "retroachievements" in keys
    assert "retroachievements.hardcore" in keys
    hc = next(r for r in ach.rows if r.key == "retroachievements.hardcore")
    assert sm.full_key(hc) == "global.retroachievements.hardcore"
    assert sm.full_key(hc, system="snes") == "snes.retroachievements.hardcore"
    # A credential is typed, never selected: a password/token row must be a TEXT row so the
    # value comes off the on-screen keyboard, and it must carry no choices -- a credential
    # baked into the model's source is a credential shipped in the repo.
    for r in sm.ROWS:
        if "password" in r.key or "token" in r.key:
            assert r.kind == sm.TEXT, "credential row must be TEXT: %s" % r.key
            assert not r.choices, "credential row must not ship a value: %s" % r.key
    # and a password must never render its own value back to the screen
    pw = _row("retroachievements.password")
    assert sm.display_value(pw, "hunter2") == "••••••"
    assert sm.display_value(pw, "") == "Not set"


# --- DEVICE class (Display + Audio): live-apply via helpers, no syscfg double-write -------

def test_display_audio_categories_present():
    keys = {c.key for c in sm.CATEGORIES}
    assert "display" in keys and "audio" in keys
    disp = next(c for c in sm.CATEGORIES if c.key == "display")
    assert {r.key for r in disp.rows} == {
        "display.brightness", "display.contrast", "display.saturation", "display.hue",
        "display.bottomoff"}
    audio = next(c for c in sm.CATEGORIES if c.key == "audio")
    assert {r.key for r in audio.rows} == {"audio.volume"}


def test_device_rows_are_nstep_device():
    for key in ("display.brightness", "display.contrast", "display.saturation",
                "display.hue", "audio.volume"):
        r = _row(key)
        assert r.cls == sm.DEVICE, key
        assert r.kind == sm.NSTEP, key
        assert callable(r.apply), key
        assert r.nmin < r.nmax and r.nstep > 0, key
        assert not r.choices, key


def test_device_full_key_is_unprefixed():
    r = _row("display.brightness")
    # DEVICE keys are their own namespace -- never global.* and never per-system scoped
    assert sm.full_key(r) == "display.brightness"
    assert sm.full_key(r, system="snes") == "display.brightness"


def test_nstep_steps_and_clamps():
    r = _row("audio.volume")   # 0..100 step 5
    assert sm.next_value(r, "20") == "25"
    assert sm.next_value(r, "20", direction=-1) == "15"
    assert sm.next_value(r, "100") == "100", "clamp at max"
    assert sm.next_value(r, "0", direction=-1) == "0", "clamp at min"
    assert sm.is_at_limit(r, "100", 1) is True
    assert sm.is_at_limit(r, "0", -1) is True
    assert sm.is_at_limit(r, "50", 1) is False
    # brightness min clamp is 5, matching the device helper's own floor
    b = _row("display.brightness")
    assert sm.next_value(b, "5", direction=-1) == "5"
    assert sm.next_value(b, "10", direction=-1) == "5"


def test_nstep_unset_or_garbage_enters_range():
    r = _row("display.contrast")  # 1..100
    assert sm.next_value(r, None) == "1"
    assert sm.next_value(r, None, direction=-1) == "100"
    assert sm.next_value(r, "not-a-number") == "1", "garbage enters at min, never crashes"


def test_device_display_strings():
    assert sm.display_value(_row("audio.volume"), "20") == "20%"
    assert sm.display_value(_row("display.brightness"), "85") == "85%"
    assert sm.display_value(_row("display.contrast"), "50") == "50"   # no unit
    assert sm.display_value(_row("audio.volume"), None) == "Default"


def test_device_effective_reads_raw_key():
    path = _dev_fresh()
    cfg = syscfg.SystemCfg(path)
    assert sm.effective(cfg, _row("display.brightness")) == ("85", syscfg.INHERITED)
    assert sm.effective(cfg, _row("audio.volume")) == ("20", syscfg.INHERITED)
    os.remove(path)


def test_device_tap_volume_invokes_helper_and_persists():
    path = _dev_fresh()

    def body(rec):
        cfg = syscfg.SystemCfg(path)
        new = sm.tap(cfg, _row("audio.volume"), path=path, direction=1)   # 20 -> 25
        assert new == "25"
        assert rec.calls == [["/usr/bin/volume", "25"]], rec.calls
        cfg.reload()
        assert cfg.get_raw("audio.volume") == "25", "helper must have persisted the value"

    _with_run(body, path)
    os.remove(path)


def test_device_tap_brightness_sets_both_screens():
    path = _dev_fresh()

    def body(rec):
        cfg = syscfg.SystemCfg(path)
        new = sm.tap(cfg, _row("display.brightness"), path=path, direction=1)  # 85 -> 90
        assert new == "90"
        assert rec.calls == [["/usr/bin/brightness", "set", "all", "90"]], rec.calls
        cfg.reload()
        assert cfg.get_raw("display.brightness") == "90"
        assert cfg.get_raw("display.brightness2") == "90", "set all must move both screens"

    _with_run(body, path)
    os.remove(path)


def test_device_tap_paneladj_contrast():
    path = _dev_fresh()

    def body(rec):
        cfg = syscfg.SystemCfg(path)
        new = sm.tap(cfg, _row("display.contrast"), path=path, direction=-1)  # 50 -> 45
        assert new == "45"
        assert rec.calls == [["/usr/bin/paneladj", "contrast", "45"]], rec.calls
        cfg.reload()
        assert cfg.get_raw("display.contrast") == "45"

    _with_run(body, path)
    os.remove(path)


def test_device_tap_never_writes_global_prefix():
    # regression: a DEVICE tap must NOT create a global.display.* / global.audio.* line
    path = _dev_fresh()

    def body(rec):
        cfg = syscfg.SystemCfg(path)
        sm.tap(cfg, _row("display.brightness"), path=path)
        sm.tap(cfg, _row("audio.volume"), path=path)
        body_txt = "".join(syscfg.read_lines(path))
        assert "global.display" not in body_txt, body_txt
        assert "global.audio" not in body_txt, body_txt

    _with_run(body, path)
    os.remove(path)


def test_device_apply_error_propagates_and_leaves_value():
    # a failing helper must raise ApplyError (the view catches it -> 'error' haptic) and the
    # persisted value must be UNCHANGED (the helper persists nothing on failure).
    path = _dev_fresh()

    def boom(argv):
        raise devapply.ApplyError("simulated helper failure")

    orig = devapply._run
    devapply._run = boom
    try:
        cfg = syscfg.SystemCfg(path)
        raised = False
        try:
            sm.tap(cfg, _row("audio.volume"), path=path, direction=1)
        except devapply.ApplyError:
            raised = True
        assert raised, "a failing device helper must raise ApplyError"
        cfg.reload()
        assert cfg.get_raw("audio.volume") == "20", "value must be unchanged on apply failure"
    finally:
        devapply._run = orig
    os.remove(path)


def test_apply_error_reexported_on_model():
    # the view catches model.ApplyError -- it must be the same class devapply raises
    assert sm.ApplyError is devapply.ApplyError


def test_slider_value_maps_snaps_clamps():
    v = _row("audio.volume")   # 0..100 step 5
    assert sm.slider_value(v, 0.0) == "0"
    assert sm.slider_value(v, 1.0) == "100"
    assert sm.slider_value(v, 0.5) == "50"
    assert sm.slider_value(v, -0.3) == "0", "fraction below 0 clamps"
    assert sm.slider_value(v, 1.7) == "100", "fraction above 1 clamps"
    assert sm.slider_value(v, 0.07) == "5", "snaps to nearest step (7% -> 5)"
    assert sm.slider_value(v, 0.13) == "15", "snaps to nearest step (13% -> 15)"
    b = _row("display.brightness")  # 5..100 step 5
    assert sm.slider_value(b, 0.0) == "5", "brightness floor (nmin=5) honored"
    assert sm.slider_value(b, 1.0) == "100"


def test_system_category_and_no_cooling():
    sysc = next((c for c in sm.CATEGORIES if c.key == "system"), None)
    assert sysc is not None, "System category missing"
    keys = {r.key for r in sysc.rows}
    assert {"system.cpugovernor", "system.gpuperf", "system.battery.warning",
            "system.battery.warning_threshold"} <= keys
    # Everything about going to sleep lives under Power, next to the sleep/restart actions --
    # System is performance and battery only.
    assert "system.suspendmode" not in keys, "sleep mode belongs to Power"
    assert not any(k.startswith("system.idle.") for k in keys), "idle ladders belong to Power"
    # cooling.profile must NOT ship -- the RG DS has no fan
    assert "cooling.profile" not in {r.key for r in sm.ROWS}


def test_power_category_owns_the_sleep_story():
    pwr = next((c for c in sm.CATEGORIES if c.key == "power"), None)
    assert pwr is not None, "Power category missing"
    keys = {r.key for r in pwr.rows}
    # the four actions, plus sleep mode and both idle ladders
    assert {"power.sleep", "power.reboot", "power.off", "system.suspendmode"} <= keys
    # battery and plugged-in are independent ladders -- each has dim / screens-off / sleep
    for stem in ("dim_min", "off_min", "susp_min"):
        assert "system.idle.%s" % stem in keys, "battery ladder missing %s" % stem
        assert "system.idle.plug_%s" % stem in keys, "plugged ladder missing %s" % stem
    assert {"system.idle.on_charge", "system.idle.game_susp",
            "system.idle.blip_min", "system.idle.park_hr"} <= keys


def test_per_row_applies_copy():
    assert _row("audio.volume").applies == "instantly"
    assert _row("system.battery.warning").applies == "when the battery next drops"
    assert _row("system.suspendmode").applies == "on the next sleep"
    assert _row("smooth").applies == "next time you launch a game"   # EMU default


def test_cpu_governor_persist_only():
    # The governors are persist-only: a running game owns the clocks, so the stored value is
    # read at the next game quit / boot rather than flipped live under whatever is playing.
    path = _dev_fresh()

    def body(rec):
        cfg = syscfg.SystemCfg(path)
        new = sm.tap(cfg, _row("system.cpugovernor"), path=path, direction=1)  # performance wraps
        assert new == "menu_eco", new
        assert rec.calls == [], "persist-only row must call no helper"
        cfg.reload()
        assert cfg.get_raw("system.cpugovernor") == "menu_eco"

    _with_run(body, path)
    os.remove(path)


def test_gpu_perf_persist_only():
    path = _dev_fresh()

    def body(rec):
        cfg = syscfg.SystemCfg(path)
        new = sm.tap(cfg, _row("system.gpuperf"), path=path, direction=1)  # performance -> powersave
        assert new == "powersave", new
        assert rec.calls == [], "persist-only row must call no helper"
        cfg.reload()
        assert cfg.get_raw("system.gpuperf") == "powersave"

    _with_run(body, path)
    os.remove(path)


def test_battery_warning_persist_only():
    path = _dev_fresh()

    def body(rec):
        cfg = syscfg.SystemCfg(path)
        new = sm.tap(cfg, _row("system.battery.warning"), path=path)  # 0 -> 1
        assert new == "1"
        assert rec.calls == [], "persist-only row must call no helper"
        cfg.reload()
        assert cfg.get_raw("system.battery.warning") == "1"
        thr = _row("system.battery.warning_threshold")
        sm.apply_value(thr, sm.slider_value(thr, 0.0), path=path)   # slide to min -> 5
        cfg.reload()
        assert cfg.get_raw("system.battery.warning_threshold") == "5"

    _with_run(body, path)
    os.remove(path)


def test_suspend_mode_apply_via_helper():
    path = _dev_fresh()

    def body(rec):
        cfg = syscfg.SystemCfg(path)
        new = sm.tap(cfg, _row("system.suspendmode"), path=path, direction=1)  # mem -> standby
        assert new == "standby", new
        assert rec.calls == [["/usr/bin/suspendmode", "standby"]], rec.calls
        cfg.reload()
        # suspendmode self-persists on-device (persist=False) -- the model must NOT write it,
        # and the recorder doesn't simulate the helper's persist, so the temp cfg is unchanged
        assert cfg.get_raw("system.suspendmode") == "mem", "model must not double-persist suspend"

    _with_run(body, path)
    os.remove(path)


def test_apply_failure_skips_persist():
    # apply-before-persist: a failing live apply must NOT persist (stored value stays truthful).
    # No shipped row currently both applies and persists, so the ordering is exercised against a
    # synthetic row -- the guarantee belongs to apply_value, not to any one setting.
    path = _dev_fresh()
    row = _row("system.cpugovernor")._replace(
        apply=lambda v: devapply._run(["/usr/bin/does-not-matter", v]), persist=True)

    def boom(argv):
        raise devapply.ApplyError("simulated")

    orig = devapply._run
    devapply._run = boom
    try:
        cfg = syscfg.SystemCfg(path)
        raised = False
        try:
            sm.tap(cfg, row, path=path)
        except devapply.ApplyError:
            raised = True
        assert raised, "a failing apply must surface, not be swallowed"
        cfg.reload()
        assert cfg.get_raw("system.cpugovernor") == "performance", "must not persist on apply failure"
    finally:
        devapply._run = orig
    os.remove(path)


def test_picker_rows_present_in_emulation():
    emu = next(c for c in sm.CATEGORIES if c.key == "emulation")
    by_key = {r.key: r for r in emu.rows}
    assert "shaderset" in by_key and "videofilter" in by_key
    for key, src in (("shaderset", "shaders"), ("videofilter", "videofilter")):
        r = by_key[key]
        assert r.kind == sm.PICKER, key
        assert r.cls == sm.EMU, key
        assert r.picker == src, "picker source id wrong for %s: %r" % (key, r.picker)
        assert not r.choices, key
        assert r.applies == "next time you launch a game", key


def test_picker_full_key_scopes_like_emu():
    r = _row("shaderset")
    assert sm.full_key(r) == "global.shaderset"
    assert sm.full_key(r, system="snes") == "snes.shaderset"


def test_picker_display_value():
    r = _row("shaderset")
    assert sm.display_value(r, None) == "Default", "unset shows Default, never invents a default"
    assert sm.display_value(r, "none") == "None"
    assert sm.display_value(r, "crt/zfast-crt.glslp") == "zfast-crt"
    f = _row("videofilter")
    assert sm.display_value(f, "2xBR.filt") == "2xBR"
    assert sm.display_value(f, "Blargg_NTSC_SNES_Composite.filt") == "Blargg NTSC SNES Composite"


def test_picker_apply_writes_global_and_off():
    path = _fresh()
    cfg = syscfg.SystemCfg(path)
    r = _row("shaderset")
    # picking a preset writes the relative path verbatim as global.shaderset
    sm.apply_value(r, "crt/zfast-crt.glslp", path=path)
    cfg.reload()
    assert cfg.get_raw("global.shaderset") == "crt/zfast-crt.glslp"
    assert sm.effective(cfg, r) == ("crt/zfast-crt.glslp", syscfg.INHERITED)
    # picking "None (off)" writes the literal none (setsettings disables the shader)
    sm.apply_value(r, "none", path=path)
    cfg.reload()
    assert cfg.get_raw("global.shaderset") == "none"
    assert sm.display_value(r, "none") == "None"
    os.remove(path)


def test_picker_value_with_path_roundtrips_byte_faithful():
    # a shader value is a path; syscfg must not mangle the '/'-bearing value on rewrite
    path = _fresh()
    cfg = syscfg.SystemCfg(path)
    val = "handheld/gameboy-player/gameboy-player-crt-easymode.glslp"
    sm.apply_value(_row("shaderset"), val, path=path)
    cfg.reload()
    assert cfg.get_raw("global.shaderset") == val
    os.remove(path)


def test_set_scoped_divergence_only():
    path = _fresh()                                     # FIXTURE: global.smooth=1
    cfg = syscfg.SystemCfg(path)
    r = _row("smooth")
    # a system value that DIFFERS from global -> writes the override
    sm.set_scoped(cfg, r, "0", system="gbc", path=path)
    cfg.reload()
    assert cfg.get_raw("gbc.smooth") == "0"
    assert sm.effective(cfg, r, system="gbc") == ("0", syscfg.OVERRIDE)
    # a system value EQUAL to global -> clears the override (inherit), never writes a redundant line
    sm.set_scoped(cfg, r, "1", system="gbc", path=path)
    cfg.reload()
    assert cfg.get_raw("gbc.smooth") is None, "equals global -> override removed"
    assert sm.effective(cfg, r, system="gbc") == ("1", syscfg.INHERITED)
    os.remove(path)


def test_reset_to_global():
    path = _fresh()
    cfg = syscfg.SystemCfg(path)
    r = _row("smooth")
    sm.set_scoped(cfg, r, "0", system="snes", path=path)
    cfg.reload()
    assert cfg.get_raw("snes.smooth") == "0"
    sm.reset_to_global(r, system="snes", path=path)
    cfg.reload()
    assert cfg.get_raw("snes.smooth") is None
    assert sm.effective(cfg, r, system="snes") == ("1", syscfg.INHERITED)
    os.remove(path)


def test_tap_scoped_writes_override():
    path = _fresh()
    cfg = syscfg.SystemCfg(path)
    r = _row("smooth")                                  # global=1
    new = sm.tap_scoped(cfg, r, system="gba", path=path)  # 1 -> 0, diverges -> override
    assert new == "0"
    cfg.reload()
    assert cfg.get_raw("gba.smooth") == "0"
    # global is untouched by a scoped write
    assert cfg.get_raw("global.smooth") == "1"
    os.remove(path)


def test_set_scoped_picker_value():
    path = _fresh()
    cfg = syscfg.SystemCfg(path)
    r = _row("shaderset")                               # global unset
    sm.set_scoped(cfg, r, "crt/zfast-crt.glslp", system="gbc", path=path)
    cfg.reload()
    assert cfg.get_raw("gbc.shaderset") == "crt/zfast-crt.glslp"
    assert sm.effective(cfg, r, system="gbc") == ("crt/zfast-crt.glslp", syscfg.OVERRIDE)
    os.remove(path)


def test_set_scoped_device_row_has_no_per_system():
    # a DEVICE row scoped to a system must NOT create <sys>.display.* -- it stays device-global
    path = _dev_fresh()

    def body(rec):
        cfg = syscfg.SystemCfg(path)
        sm.set_scoped(cfg, _row("audio.volume"), "30", system="gbc", path=path)
        cfg.reload()
        assert cfg.get_raw("audio.volume") == "30", "device write stays in its own namespace"
        assert cfg.get_raw("gbc.audio.volume") is None, "no per-system scoping for DEVICE keys"

    _with_run(body, path)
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
