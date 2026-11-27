"""Unit tests (fakes, no real input) for multi-monitor pointer safety:

A. never act blindly on an uncalibrated multi-monitor layout: automatic calibration (child process,
   single flight, kill switch, time budget), refusal when it is off or fails, layout changes;
B. compositors that map the absolute device onto the ACTIVE output (cosmic-comp): per-output maps,
   relative hops across the shared edge, landing check before any press.

The fake compositor below implements cosmic-comp's documented behaviour (src/input/mod.rs):
absolute motion -> active output's geometry; relative motion -> position += delta, the output
containing the new position becomes active, clamped to that output."""

import json
import os
import signal
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from steelhand import calibrate as cal  # noqa: E402
from steelhand import input as inp  # noqa: E402
from steelhand import uinput as ui  # noqa: E402
from steelhand.input import InputAborted, InputController, InputError  # noqa: E402

# the real host: eDP-1 3200x2000 @1.75 (logical 1829x1143) and HDMI-A-1 1920x1080 @1 to its right
# (COSMIC puts it at logical x=1828: one logical column overlaps); screenshot rendered at 1.75
MONS = [
    {"name": "eDP-1", "logical": [0, 0, 1829, 1143], "pixel": [0, 0, 3200, 2000], "scale": 1.75},
    {"name": "HDMI-A-1", "logical": [1828, 0, 1920, 1080], "pixel": [3199, 0, 3360, 1890], "scale": 1.0},
]
ENV_MONS = [{"name": m["name"], "x": m["pixel"][0], "y": m["pixel"][1], "width": m["pixel"][2],
             "height": m["pixel"][3], "scale": m["scale"]} for m in MONS]


def per_output_data(mons=MONS):
    po = {m["name"]: [[m["logical"][2], 0, m["logical"][0]], [0, m["logical"][3], m["logical"][1]]]
          for m in mons}
    first = mons[0]["name"]
    img = cal.bbox([m["pixel"] for m in mons])
    return {"version": 2, "model": "active_output", "device_to_logical": po[first], "per_output": po,
            "monitors": [dict(m, samples=16, residual_px=0.0) for m in mons], "image": [img[2], img[3]],
            "samples": 32, "rejected_outliers": [], "max_residual_px": 0.0,
            "fingerprint": cal.fingerprint(ENV_MONS), "backend": "uinput"}


class FakeCompositor:
    def __init__(self, mons=MONS, gain=1.0, rel_switches=True, abs_works=True):
        self.mons = mons
        self.pos = [900.0, 500.0]
        self.active = mons[0]["name"]
        self.gain = gain
        self.rel_switches = rel_switches
        self.abs_works = abs_works
        self.log = []               # ("abs"|"rel"|"btn", ...)
        self.abs_v = [0, 0]

    def mon(self, name):
        return next(m for m in self.mons if m["name"] == name)

    def containing(self, x, y):
        for m in self.mons:
            lx, ly, w, h = m["logical"]
            if lx <= x < lx + w and ly <= y < ly + h:
                return m["name"]
        return None

    def on_abs(self, events):
        for ty, code, v in events:
            if ty == ui.EV_ABS:
                self.abs_v[0 if code == ui.ABS_X else 1] = v
            elif ty == ui.EV_KEY:
                self.log.append(("btn", code, v, tuple(self.pos), self.active))
        if any(ty == ui.EV_ABS for ty, _c, _v in events) and self.abs_works:
            lx, ly, w, h = self.mon(self.active)["logical"]
            self.pos = [lx + self.abs_v[0] / 65536 * w, ly + self.abs_v[1] / 65536 * h]
            self.log.append(("abs", tuple(self.pos), self.active))

    def on_rel(self, events):
        dx = sum(v for ty, c, v in events if ty == ui.EV_REL and c == ui.REL_X) * self.gain
        dy = sum(v for ty, c, v in events if ty == ui.EV_REL and c == ui.REL_Y) * self.gain
        x, y = self.pos[0] + dx, self.pos[1] + dy
        out = self.containing(x, y) if self.rel_switches else None
        if out is not None and out != self.active:
            self.active = out
        lx, ly, w, h = self.mon(self.active)["logical"]
        self.pos = [min(max(x, lx), lx + w - 1e-6), min(max(y, ly), ly + h - 1e-6)]
        self.log.append(("rel", tuple(self.pos), self.active))

    def detail(self, calib):
        return (self.active, calib.norm_from_logical(self.pos[0], self.pos[1], self.active))


class Dev:
    supports_hires = True

    def __init__(self, fn):
        self.fn = fn
        self.events = []

    def emit(self, events, syn=True):
        self.events.extend(events)
        self.fn(events)

    def close(self):
        pass


def make(comp, data=None, provider=True):
    c = InputController(backend="uinput", position_provider=None)
    c._backend, c._backend_why = "uinput", "test"
    c._ptr = Dev(comp.on_abs)
    c._rel = Dev(comp.on_rel)
    c._kbd = Dev(lambda e: None)
    k = cal.Calibration(data or per_output_data())
    c._calibration = lambda: k
    if provider:
        c._active_provider = lambda: comp.detail(k)
    return c, k


def norm_of(name, fx, fy, k):
    m = k.monitor(name)
    x, y, w, h = m["pixel"]
    return ((x + fx * w) / k.image[0], (y + fy * h) / k.image[1])


def logical_of(name, fx, fy):
    m = next(m for m in MONS if m["name"] == name)
    x, y, w, h = m["logical"]
    return (x + fx * w, y + fy * h)


class TestGeometry(unittest.TestCase):
    def test_shared_edge_with_one_px_overlap(self):
        e = cal.shared_edge(MONS[0]["logical"], MONS[1]["logical"])
        self.assertEqual((e["axis"], e["sign"]), ("x", 1))
        self.assertLess(e["a_in"], 1828)          # strictly on eDP-1 only
        self.assertGreater(e["b_in"], 1829)       # strictly on HDMI-A-1 only
        self.assertEqual((e["lo"], e["hi"]), (0, 1080))
        back = cal.shared_edge(MONS[1]["logical"], MONS[0]["logical"])
        self.assertEqual(back["sign"], -1)
        self.assertGreater(back["a_in"], 1829)
        self.assertLess(back["b_in"], 1828)

    def test_stacked_and_disjoint(self):
        e = cal.shared_edge([0, 0, 1920, 1080], [0, 1080, 1280, 720])
        self.assertEqual((e["axis"], e["sign"], e["lo"], e["hi"]), ("y", 1, 0, 1280))
        self.assertIsNone(cal.shared_edge([0, 0, 100, 100], [500, 0, 100, 100]))
        self.assertIsNone(cal.shared_edge([0, 0, 100, 100], [100, 100, 100, 100]))   # corner only

    def test_hops_chain_of_three(self):
        mons = [{"name": n, "logical": [i * 1000, 0, 1000, 800], "pixel": [i * 1000, 0, 1000, 800]}
                for i, n in enumerate("ABC")]
        k = cal.Calibration(per_output_data(mons))
        self.assertEqual(k.hops("A", "A"), [])
        self.assertEqual([(h["from"], h["to"]) for h in k.hops("A", "C")], [("A", "B"), ("B", "C")])
        self.assertEqual([(h["from"], h["to"]) for h in k.hops("C", "A")], [("C", "B"), ("B", "A")])
        d = per_output_data(mons)
        del d["per_output"]["B"]
        self.assertIsNone(cal.Calibration(d).hops("A", "C"))       # B not calibrated: no path

    def test_device_for_active_output(self):
        k = cal.Calibration(per_output_data())
        n = norm_of("HDMI-A-1", 0.5, 0.5, k)
        self.assertEqual(k.target_monitor(*n), "HDMI-A-1")
        d = k.device_for(*n, active="HDMI-A-1")
        self.assertAlmostEqual(d[0], 0.5, delta=1e-3)
        with self.assertRaises(cal.Unreachable):
            k.device_for(*n, active="eDP-1")
        with self.assertRaises(cal.Unreachable):
            k.device_for(*n)                        # active unknown
        self.assertEqual(k.reachable_monitors(), ["eDP-1", "HDMI-A-1"])
        self.assertGreater(k.identity_error_px(), 1000)

    def test_entry_for_ignores_v1_multi_monitor(self):
        d1 = per_output_data()
        d1.update(version=1, model="global")
        d1.pop("per_output")
        st = cal.merge(None, d1)
        self.assertIsNone(cal.entry_for(st, d1["fingerprint"]))
        single = dict(d1, monitors=[d1["monitors"][0]], fingerprint="one")
        st = cal.merge(st, single)
        self.assertIsNotNone(cal.entry_for(st, "one"))             # single-monitor v1 still valid
        st = cal.merge(st, per_output_data())
        self.assertIsNotNone(cal.entry_for(st, d1["fingerprint"]))

    def test_malformed_model(self):
        d = per_output_data()
        d["model"] = "weird"
        with self.assertRaises(cal.CalibrationError):
            cal.Calibration(d)
        d = per_output_data()
        d["per_output"] = {}
        with self.assertRaises(cal.CalibrationError):
            cal.Calibration(d)


class TestActiveOutputPointer(unittest.TestCase):
    def setUp(self):
        os.environ.pop("STEELHAND_POINTER_INSTANT", None)

    def done(self, c):
        c._ptr = c._kbd = c._rel = None
        c.close()

    def press_at(self, comp):
        return [e for e in comp.log if e[0] == "btn" and e[2] == 1]

    def test_click_on_other_monitor_crosses_and_lands_exactly(self):
        for gain in (0.3, 1.0, 2.7):                # any acceleration: positioning is absolute
            comp = FakeCompositor(gain=gain)
            c, k = make(comp)
            c.click(*norm_of("HDMI-A-1", 0.25, 0.6, k))
            presses = self.press_at(comp)
            self.assertEqual(len(presses), 1)
            _b, _c, _v, pos, active = presses[0]
            want = logical_of("HDMI-A-1", 0.25, 0.6)
            self.assertEqual(active, "HDMI-A-1")
            self.assertAlmostEqual(pos[0], want[0], delta=0.05)
            self.assertAlmostEqual(pos[1], want[1], delta=0.05)
            self.assertTrue(any(e[0] == "rel" for e in comp.log))
            # every absolute sample after the hop is on HDMI-A-1, none before it lands there
            first_rel = next(i for i, e in enumerate(comp.log) if e[0] == "rel")
            self.assertTrue(all(e[2] == "eDP-1" for e in comp.log[:first_rel] if e[0] == "abs"))
            self.done(c)

    def test_rounded_cursor_query_at_the_edge_is_not_trusted(self):
        # cosmic-comp reports a new cursor session's position ROUNDED: at x=1828.6 (still eDP-1,
        # which spans x < 1829) the query already names HDMI-A-1 (x >= 1828)
        comp = FakeCompositor(gain=0.9)
        c, k = make(comp)

        def rounded():
            x, y = round(comp.pos[0]), round(comp.pos[1])
            name = "HDMI-A-1" if x >= 1829 or (x >= 1828 and comp.pos[0] >= 1828.5) else comp.containing(x, y)
            return (name, k.norm_from_logical(x, y, name), (float(x), float(y)))
        c._active_provider = rounded
        c.click(*norm_of("HDMI-A-1", 0.6, 0.5, k))
        first_rel = next(i for i, e in enumerate(comp.log) if e[0] == "rel")
        self.assertFalse([e for e in comp.log[first_rel:] if e[0] == "abs" and e[2] == "eDP-1"],
                         "an absolute move was sent while the compositor still had eDP-1 active")
        press = [e for e in comp.log if e[0] == "btn" and e[2] == 1]
        self.assertEqual(press[0][4], "HDMI-A-1")
        self.done(c)

    def test_back_and_same_monitor(self):
        comp = FakeCompositor()
        comp.active, comp.pos = "HDMI-A-1", [2800.0, 300.0]
        c, k = make(comp)
        c.move(*norm_of("eDP-1", 0.9, 0.1, k))
        self.assertEqual(comp.active, "eDP-1")
        want = logical_of("eDP-1", 0.9, 0.1)
        self.assertAlmostEqual(comp.pos[0], want[0], delta=0.05)
        n_rel = sum(1 for e in comp.log if e[0] == "rel")
        c.move(*norm_of("eDP-1", 0.2, 0.8, k))       # same monitor: no relative motion at all
        self.assertEqual(sum(1 for e in comp.log if e[0] == "rel"), n_rel)
        c.move(*norm_of("HDMI-A-1", 0.99, 0.99, k), instant=True)
        self.assertEqual(comp.active, "HDMI-A-1")
        self.assertAlmostEqual(comp.pos[0], logical_of("HDMI-A-1", 0.99, 0.99)[0], delta=0.05)
        self.done(c)

    def test_drag_across_monitors(self):
        comp = FakeCompositor()
        c, k = make(comp)
        c.drag(*norm_of("eDP-1", 0.7, 0.4, k), *norm_of("HDMI-A-1", 0.3, 0.5, k), duration=0.2)
        btn = [e for e in comp.log if e[0] == "btn"]
        self.assertEqual([e[2] for e in btn], [1, 0])
        self.assertEqual(btn[0][4], "eDP-1")
        self.assertEqual(btn[1][4], "HDMI-A-1")
        down, up = comp.log.index(btn[0]), comp.log.index(btn[1])
        self.assertTrue(any(e[0] == "rel" for e in comp.log[down:up]))     # crossed while held
        self.assertAlmostEqual(btn[1][3][0], logical_of("HDMI-A-1", 0.3, 0.5)[0], delta=0.05)
        self.done(c)

    def test_crossing_fails_refuses_without_press(self):
        comp = FakeCompositor(rel_switches=False)
        c, k = make(comp)
        with self.assertRaises(InputError) as cm:
            c.click(*norm_of("HDMI-A-1", 0.5, 0.5, k))
        self.assertIn("could not be moved", str(cm.exception))
        self.assertEqual(self.press_at(comp), [])
        self.assertEqual(comp.active, "eDP-1")
        self.done(c)

    def test_landing_mismatch_refuses(self):
        comp = FakeCompositor(abs_works=False)          # absolute events ignored
        c, k = make(comp)
        with self.assertRaises(InputError) as cm:
            c.click(*norm_of("eDP-1", 0.2, 0.2, k))
        self.assertIn("did not land", str(cm.exception))
        self.assertEqual(self.press_at(comp), [])
        self.done(c)

    def test_unknown_pointer_monitor_refuses(self):
        comp = FakeCompositor()
        c, k = make(comp)
        c._active_provider = lambda: None
        with self.assertRaises(InputError) as cm:
            c.click(*norm_of("eDP-1", 0.2, 0.2, k))
        self.assertIn("cannot be read", str(cm.exception))
        self.assertEqual(comp.log, [])
        self.done(c)

    def test_unreachable_monitor_refused_before_motion(self):
        d = per_output_data()
        del d["per_output"]["HDMI-A-1"]
        comp = FakeCompositor()
        c, k = make(comp, d)
        with self.assertRaises(InputError) as cm:
            c.click(*norm_of("HDMI-A-1", 0.5, 0.5, k))
        self.assertIn("cannot reach", str(cm.exception))
        self.assertEqual(comp.log, [])
        self.done(c)

    def test_kill_switch_during_crossing(self):
        comp = FakeCompositor(gain=0.05)                # slow crossing: many steps
        c, k = make(comp)
        n = {"rel": 0}
        orig = comp.on_rel

        def on_rel(ev):
            n["rel"] += 1
            orig(ev)
        c._rel = Dev(on_rel)
        c.set_abort_check(lambda: n["rel"] >= 3)
        with self.assertRaises(InputAborted):
            c.click(*norm_of("HDMI-A-1", 0.5, 0.5, k))
        self.assertLessEqual(n["rel"], 4)
        self.assertEqual(self.press_at(comp), [])
        self.done(c)

    def test_stop_button_near_edge_held_move(self):
        comp = FakeCompositor()
        c, k = make(comp)
        a = norm_of("eDP-1", 0.995, 0.5, k)
        c.set_forbidden_rects([[a[0] - 0.01, a[1] - 0.2, a[0] + 0.01, a[1] + 0.2]])
        with self.assertRaises(InputError) as cm:
            c.drag(*norm_of("eDP-1", 0.5, 0.5, k), *norm_of("HDMI-A-1", 0.5, 0.5, k), duration=0.1)
        self.assertIn("Stop button", str(cm.exception))
        self.assertEqual(self.press_at(comp), [])
        self.done(c)

    def test_cursor_position_uses_calibration(self):
        comp = FakeCompositor()
        comp.active, comp.pos = "HDMI-A-1", list(logical_of("HDMI-A-1", 0.5, 0.5))
        c, k = make(comp)
        c._cal = k
        d = c._active_detail()
        self.assertEqual(d[0], "HDMI-A-1")
        want = norm_of("HDMI-A-1", 0.5, 0.5, k)
        self.assertAlmostEqual(d[1][0], want[0], delta=1e-6)
        self.done(c)


class FakeResolverMonitors:
    def __init__(self, mons):
        self.mons = mons

    def __call__(self):
        return self.mons


class TestAutoCalibration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "calibration.json")
        self.mons = FakeResolverMonitors(ENV_MONS)
        inp._AUTO_FAIL.clear()
        inp._AUTO_LAST.clear()
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        for k in ("STEELHAND_AUTO_CALIBRATE", "STEELHAND_NO_CALIBRATION", "STEELHAND_CALIBRATE_CHILD"):
            os.environ.pop(k, None)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def controller(self):
        comp = FakeCompositor()
        c = InputController(backend="uinput", position_provider=None)
        c._backend, c._backend_why = "uinput", "test"
        c._ptr = Dev(comp.on_abs)
        c._rel = Dev(comp.on_rel)
        c._kbd = Dev(lambda e: None)
        c._cal_resolver = cal.Resolver(self.path, ttl=0, monitors_fn=self.mons)
        c._active_provider = lambda: comp.detail(c._cal) if c._cal is not None else None
        return c, comp

    def done(self, c):
        c._ptr = c._kbd = c._rel = None
        c.close()

    def write_ok(self, **_kw):
        cal.save(cal.merge(cal.load(self.path), per_output_data()), self.path)
        return {"error": None, "written": self.path, "model": "active_output",
                "reachable": ["eDP-1", "HDMI-A-1"], "verify": {"max_error_px": 0.1}}

    def test_disabled_refuses_pointer_but_not_keyboard(self):
        os.environ["STEELHAND_AUTO_CALIBRATE"] = "0"
        c, comp = self.controller()
        with mock.patch.object(cal, "run_child") as rc:
            for fn in (lambda: c.click(0.5, 0.5), lambda: c.move(0.1, 0.1),
                       lambda: c.scroll(0.5, 0.5, dy=1), lambda: c.drag(0.1, 0.1, 0.2, 0.2),
                       lambda: c.button_down("left")):
                with self.assertRaises(InputError) as cm:
                    fn()
                self.assertIn("no pointer calibration", str(cm.exception))
                self.assertIn("STEELHAND_AUTO_CALIBRATE=0", str(cm.exception))
            rc.assert_not_called()
        self.assertEqual(comp.log, [])
        info = c.calibration_info()
        self.assertIn("NO calibration", info["summary"])
        self.assertFalse(info["auto_calibrate"])
        with mock.patch.object(c, "_get_keymap") as gk:      # keyboard path is not gated
            gk.side_effect = InputError("keymap stub")
            with self.assertRaises(InputError) as cm:
                c.key("a")
            self.assertEqual(str(cm.exception), "keymap stub")
        self.done(c)

    def test_auto_runs_once_then_acts(self):
        c, comp = self.controller()
        with mock.patch.object(cal, "run_child", side_effect=self.write_ok) as rc:
            c.click(*norm_of("HDMI-A-1", 0.5, 0.5, cal.Calibration(per_output_data())))
            c.click(*norm_of("eDP-1", 0.5, 0.5, cal.Calibration(per_output_data())))
            self.assertEqual(rc.call_count, 1)
            self.assertEqual(rc.call_args.kwargs["path"], self.path)
        self.assertEqual(len([e for e in comp.log if e[0] == "btn" and e[2] == 1]), 2)
        info = c.calibration_info()
        self.assertTrue(info["active"])
        self.assertEqual(info["reachable"], ["eDP-1", "HDMI-A-1"])
        self.assertIn("layout calibrated", info["summary"])
        self.assertEqual(info["last_auto_calibration"]["written"], self.path)
        self.done(c)

    def test_auto_failure_refuses_and_is_remembered(self):
        c, comp = self.controller()
        with mock.patch.object(cal, "run_child", return_value={"error": "windows covered", "written": False}) as rc:
            with self.assertRaises(InputError) as cm:
                c.click(0.2, 0.2)
            self.assertIn("Automatic calibration failed: windows covered", str(cm.exception))
            with self.assertRaises(InputError) as cm:
                c.click(0.2, 0.2)
            self.assertIn("s ago", str(cm.exception))
            self.assertEqual(rc.call_count, 1)                   # not re-run on every action
        self.assertEqual(comp.log, [])
        self.assertIn("auto_calibration_failed", c.calibration_info())
        # after the retry interval a new attempt is made
        fp = cal.fingerprint(ENV_MONS)
        t, msg = inp._AUTO_FAIL[fp]
        inp._AUTO_FAIL[fp] = (t - inp._AUTO_RETRY_S - 1, msg)
        with mock.patch.object(cal, "run_child", side_effect=self.write_ok) as rc:
            c.click(0.2, 0.2)
            self.assertEqual(rc.call_count, 1)
        self.done(c)

    def test_kill_switch_during_auto_calibration(self):
        c, comp = self.controller()
        c.set_abort_check(lambda: True)
        with mock.patch.object(cal, "run_child") as rc:
            with self.assertRaises(InputAborted):
                c.click(0.2, 0.2)          # stopped before anything (op start)
            rc.assert_not_called()
        flag = {"on": False}
        c.set_abort_check(lambda: flag["on"])

        def child(path, poll, **_kw):
            flag["on"] = True
            poll()                          # raises: the real run_child kills the child here
            return {}
        with mock.patch.object(cal, "run_child", side_effect=child):
            with self.assertRaises(InputAborted):
                c.click(0.2, 0.2)
        self.assertEqual(comp.log, [])
        self.done(c)

    def test_single_monitor_needs_nothing(self):
        self.mons.mons = ENV_MONS[:1]
        c, comp = self.controller()
        c._active_provider = None
        with mock.patch.object(cal, "run_child") as rc:
            c.move(0.5, 0.25, instant=True)
            rc.assert_not_called()
        self.assertEqual(c._ptr.events[-2:], [(ui.EV_ABS, ui.ABS_X, 32768), (ui.EV_ABS, ui.ABS_Y, 16384)])
        self.assertIn("single monitor", c.calibration_info()["summary"])
        self.done(c)

    def test_layout_change_at_runtime(self):
        self.mons.mons = ENV_MONS[:1]
        c, comp = self.controller()
        c._active_provider = None
        c.move(0.5, 0.5, instant=True)
        self.mons.mons = ENV_MONS                    # monitor plugged in
        os.environ["STEELHAND_AUTO_CALIBRATE"] = "0"
        with self.assertRaises(InputError):
            c.move(0.5, 0.5, instant=True)
        self.done(c)

    def test_explicit_identity_opt_out(self):
        os.environ["STEELHAND_NO_CALIBRATION"] = "1"
        c, comp = self.controller()
        c._active_provider = None
        with mock.patch.object(cal, "run_child") as rc:
            c.move(0.5, 0.5, instant=True)
            rc.assert_not_called()
        self.done(c)

    def test_no_recursion_in_calibration_child(self):
        os.environ["STEELHAND_CALIBRATE_CHILD"] = "1"
        c, comp = self.controller()
        with mock.patch.object(cal, "run_child") as rc:
            with self.assertRaises(InputError):
                c.click(0.2, 0.2)
            rc.assert_not_called()
        self.done(c)

    def test_resolver_ttl(self):
        r = cal.Resolver(self.path, ttl=60, monitors_fn=self.mons)
        cal.save(cal.merge(None, per_output_data()), self.path)
        self.assertIsNotNone(r.get())
        self.mons.mons = ENV_MONS[:1]
        self.assertIsNotNone(r.get())                # cached within the TTL
        r.invalidate()
        self.assertIsNone(r.get())
        self.assertEqual(r.state()["monitors"], 1)


class TestRunChild(unittest.TestCase):
    def script(self, body):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d, True))
        p = os.path.join(d, "fakepython")
        with open(p, "w") as f:
            f.write("#!/bin/sh\n" + body.replace("{d}", d))
        os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
        return p, d

    def test_json_result(self):
        p, _d = self.script('echo \'{"error": null, "written": "/x", "argv": "\'"$*"\'"}\'\n')
        res = cal.run_child(path="/x/c.json", timeout=10, python=p)
        self.assertEqual(res["written"], "/x")
        self.assertIn("--if-needed", res["argv"])
        self.assertIn("--file /x/c.json", res["argv"])

    def test_garbage_output(self):
        p, _d = self.script("echo oops; echo boom >&2; exit 3\n")
        res = cal.run_child(timeout=10, python=p)
        self.assertIn("exited with 3", res["error"])
        self.assertIn("boom", res["error"])

    @staticmethod
    def _read(path):
        try:
            with open(path) as f:
                return f.read().strip()
        except OSError:
            return ""

    def _alive(self, pidfile):
        for _ in range(50):
            if self._read(pidfile):
                break
            time.sleep(0.05)
        return int(self._read(pidfile))

    def assertDead(self, pid):
        for _ in range(60):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            # a zombie of an orphan is reaped by init; check its state
            try:
                with open(f"/proc/{pid}/stat") as f:
                    if f.read().split()[2] == "Z":
                        return
            except OSError:
                return
            time.sleep(0.05)
        self.fail(f"process {pid} still alive")

    def test_timeout_kills_process_group(self):
        p, d = self.script("sleep 30 & echo $! > {d}/gc; sleep 30\n")
        t0 = time.monotonic()
        res = cal.run_child(timeout=1.0, python=p)
        self.assertLess(time.monotonic() - t0, 6)
        self.assertIn("did not finish", res["error"])
        self.assertDead(self._alive(os.path.join(d, "gc")))

    def test_poll_exception_kills_and_propagates(self):
        p, d = self.script("sleep 30 & echo $! > {d}/gc; sleep 30\n")
        n = {"k": 0}

        def poll():
            n["k"] += 1
            if n["k"] > 5:
                raise InputAborted()
        with self.assertRaises(InputAborted):
            cal.run_child(timeout=20, python=p, poll=poll)
        self.assertDead(self._alive(os.path.join(d, "gc")))


class TestRunGuards(unittest.TestCase):
    def test_stopped_does_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            stop = os.path.join(d, "STOP")
            open(stop, "w").close()
            with mock.patch.dict(os.environ, {"STEELHAND_STOP_FILE": stop}):
                with self.assertRaises(cal.CalibrationError) as cm:
                    cal.run(path=os.path.join(d, "c.json"))
            self.assertIn("kill switch", str(cm.exception))
            self.assertFalse(os.path.exists(os.path.join(d, "c.json")))

    def test_if_needed_skips_when_present(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "c.json")
            cal.save(cal.merge(None, per_output_data()), path)
            with mock.patch.dict(os.environ, {"STEELHAND_STOP_FILE": os.path.join(d, "STOP")}), \
                    mock.patch.object(cal, "current_monitors", return_value=ENV_MONS), \
                    mock.patch.object(cal, "lock_path", return_value=os.path.join(d, "t.lock")), \
                    mock.patch.object(cal, "_run") as r:
                res = cal.run(path=path, if_needed=True)
                r.assert_not_called()
            self.assertTrue(res["already"])
            self.assertEqual(res["model"], "active_output")

    def test_lock_is_single_flight(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "c.json")
            lock = os.path.join(d, "test.lock")
            held = cal._FileLock(lock)
            self.assertTrue(held.acquire(1))
            try:
                with mock.patch.dict(os.environ, {"STEELHAND_STOP_FILE": os.path.join(d, "STOP")}), \
                        mock.patch.object(cal, "lock_path", return_value=lock), \
                        mock.patch.object(cal, "_run") as r:
                    with self.assertRaises(cal.CalibrationError) as cm:
                        cal.run(path=path, timeout=0.1)
                    r.assert_not_called()
                self.assertIn("another calibration", str(cm.exception))
            finally:
                held.release()


if __name__ == "__main__":
    unittest.main()
