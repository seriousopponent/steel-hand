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
from steelhand import env  # noqa: E402
from steelhand import input as inp  # noqa: E402
from steelhand import keymap as km  # noqa: E402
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


class TestLayoutHoles(unittest.TestCase):
    def test_probe_points_in_layout_holes(self):
        # niri 26.04, Virtual-3 (1600x900) below Virtual-1 at (400, 1080) and Virtual-1/2 at x=2000/3920:
        # half of the bounding-box probe grid lies off every output; niri ignores those moves, and
        # the automatic calibration failed with "8 of 16 probe motions produced no event"
        rects = [(2000, 0, 1920, 1080), (3920, 0, 1280, 1024), (400, 1080, 1600, 900)]
        self.assertTrue(cal.in_layout_hole((0.06, 0.06), rects))       # (688, 119): above Virtual-3, left of V-1
        self.assertFalse(cal.in_layout_hole((0.5, 0.25), rects))       # inside Virtual-1
        self.assertFalse(cal.in_layout_hole((0.1, 0.9), rects))        # inside Virtual-3
        self.assertTrue(cal.in_layout_hole((0.94, 0.94), rects))       # below Virtual-2
        side = [(0, 0, 1920, 1080), (1920, 0, 1280, 1024)]
        self.assertTrue(cal.in_layout_hole((0.9, 0.97), side))          # under the shorter monitor
        self.assertFalse(cal.in_layout_hole((0.5, 0.5), side))
        self.assertFalse(cal.in_layout_hole((0.5, 0.5), []))


class TestPopupFallback(unittest.TestCase):
    def test_x11_windows_left_on_the_focused_output(self):
        # i3 4.25 (Arch, Xorg, 3 heads): all calibration windows landed on Virtual-1, so automatic
        # calibration failed and every pointer action was refused; X11 now re-places them as
        # override-redirect windows
        want = [[0, 0, 1920, 1080], [1920, 0, 1280, 1024], [400, 1080, 1600, 900]]
        got = [[0, 0, 1920, 1080]] * 3
        self.assertEqual(cal.popup_fallback("x11", want, got), [1, 2])
        self.assertEqual(cal.popup_fallback("x11", want, [want[0], None]), [1, 2])
        self.assertEqual(cal.popup_fallback("x11", want, want), [])
        self.assertEqual(cal.popup_fallback("wayland", want, got), [])      # river: refused, as before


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

    def keyed(self, c, comp):
        """keyboard events into the compositor's log too (order of Escape vs. the button release)"""
        c._kbd = Dev(lambda ev: comp.log.append(("key",) + tuple((code, v) for ty, code, v in ev
                                                                  if ty == ui.EV_KEY)))

    def test_failed_drag_is_cancelled_and_released_at_the_start(self):
        # review finding: the crossing fails with the button held -> it used to be released wherever the
        # pointer was (a drop at an unaimed place, here right at the monitor edge)
        comp = FakeCompositor(rel_switches=False)
        c, k = make(comp)
        self.keyed(c, comp)
        with self.assertRaises(InputError) as cm:
            c.drag(*norm_of("eDP-1", 0.7, 0.4, k), *norm_of("HDMI-A-1", 0.3, 0.5, k), duration=0.2)
        msg = str(cm.exception)
        self.assertIn("could not be moved", msg)
        self.assertIn("Escape was pressed", msg)
        self.assertIn("released there", msg)
        self.assertTrue(cm.exception.release["at_start"])
        btn = [e for e in comp.log if e[0] == "btn"]
        self.assertEqual([e[2] for e in btn], [1, 0])
        want = logical_of("eDP-1", 0.7, 0.4)
        self.assertAlmostEqual(btn[1][3][0], want[0], delta=0.05)     # released at the drag start
        self.assertAlmostEqual(btn[1][3][1], want[1], delta=0.05)
        esc = comp.log.index(("key", (km.KEY["esc"], 1)))
        self.assertLess(comp.log.index(btn[0]), esc)                  # Escape while the button is held,
        self.assertLess(esc, comp.log.index(btn[1]))                   # before the release
        self.assertEqual(c._buttons_down, set())
        self.done(c)

    def test_failed_drag_after_the_kill_switch_only_releases(self):
        comp = FakeCompositor(gain=0.05)
        c, k = make(comp)
        self.keyed(c, comp)
        n = {"rel": 0}
        orig = comp.on_rel

        def on_rel(ev):
            n["rel"] += 1
            orig(ev)
        c._rel = Dev(on_rel)
        c.set_abort_check(lambda: n["rel"] >= 3)
        with self.assertRaises(InputAborted):
            c.drag(*norm_of("eDP-1", 0.7, 0.4, k), *norm_of("HDMI-A-1", 0.3, 0.5, k), duration=0.2)
        btn = [e for e in comp.log if e[0] == "btn"]
        self.assertEqual([e[2] for e in btn], [1, 0])                 # never left held ...
        self.assertFalse([e for e in comp.log if e[0] == "key"])      # ... and no key
        i = comp.log.index(btn[1])
        self.assertFalse([e for e in comp.log[i - 1:i] if e[0] == "abs"])   # no motion back before it
        self.done(c)

    def test_relative_device_is_ready_before_a_crossing_drag_presses(self):
        comp = FakeCompositor()
        c, k = make(comp)
        c._rel = None
        made = []

        def create(settle, poll):
            made.append((len([e for e in comp.log if e[0] == "btn"]), poll))
            return Dev(comp.on_rel)
        with mock.patch.object(ui, "create_rel_pointer", side_effect=create):
            c.drag(*norm_of("eDP-1", 0.7, 0.4, k), *norm_of("HDMI-A-1", 0.3, 0.5, k), duration=0.2)
        self.assertEqual(len(made), 1)
        self.assertEqual(made[0][0], 0)                 # created before the button went down
        self.assertTrue(callable(made[0][1]))           # with the kill switch polled meanwhile
        # the kill switch during that wait: nothing pressed
        comp = FakeCompositor()
        c2, k = make(comp)
        c2._rel = None

        def stopped(settle, poll):
            raise InputAborted()
        with mock.patch.object(ui, "create_rel_pointer", side_effect=stopped):
            with self.assertRaises(InputAborted):
                c2.drag(*norm_of("eDP-1", 0.7, 0.4, k), *norm_of("HDMI-A-1", 0.3, 0.5, k), duration=0.2)
        self.assertEqual(self.press_at(comp), [])
        self.done(c)
        self.done(c2)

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


class TestGlobalLandingWithStaleCursor(unittest.TestCase):
    """wlroots (sway) maps the device onto the whole layout ("global" model); the landing check reads the
    compositor's cursor.  sway 1.12 with software cursors (after `grim -c`, or WLR_NO_HARDWARE_CURSORS)
    keeps reporting a frozen position: the locator then answers None, and actions must work and land
    exactly instead of being refused forever; a wrong reading that does get through refuses the press
    and does not drag the on-screen hand to it."""

    MONS = [{"name": "Virtual-1", "logical": [0, 0, 1280, 800], "pixel": [0, 0, 1280, 800], "scale": 1.0},
            {"name": "Virtual-2", "logical": [1280, 0, 1024, 768], "pixel": [1280, 0, 1024, 768], "scale": 1.0}]

    def setUp(self):
        os.environ.pop("STEELHAND_POINTER_INSTANT", None)
        self.data = {"version": 2, "model": "global", "device_to_logical": [[2304, 0, 0], [0, 800, 0]],
                     "monitors": [dict(m, samples=16, residual_px=0.0) for m in self.MONS],
                     "image": [2304, 800], "samples": 32, "rejected_outliers": [], "max_residual_px": 0.0,
                     "fingerprint": "fp", "backend": "uinput"}

    def controller(self, provider):
        comp = {"pos": [100.0, 100.0], "abs": [0, 0], "log": []}

        def on_abs(events):
            for ty, code, v in events:
                if ty == ui.EV_ABS:
                    comp["abs"][0 if code == ui.ABS_X else 1] = v
                    comp["pos"] = [comp["abs"][0] / 65536 * 2304, comp["abs"][1] / 65536 * 800]
                elif ty == ui.EV_KEY and v == 1:
                    comp["log"].append(tuple(comp["pos"]))
        c = InputController(backend="uinput", position_provider=None)
        c._backend, c._backend_why = "uinput", "test"
        c._ptr = Dev(on_abs)
        c._kbd = Dev(lambda e: None)
        k = cal.Calibration(self.data)
        c._calibration = lambda: k
        c._active_provider = lambda: provider(comp, k)
        t = [1000.0]
        c._clock = lambda: t[0]
        c._raw_sleep = lambda s: t.__setitem__(0, t[0] + s)
        hand = []
        c.set_motion_hook(hand.append)
        return c, k, comp, hand

    def targets(self):
        pts = []
        for i in range(10):
            pts.append(((100 + 100 * i) / 2304, (80 + 60 * i) / 800))          # Virtual-1
            pts.append(((1300 + 95 * i) / 2304, (60 + 65 * i) / 800))          # Virtual-2
        return pts

    def test_unreadable_cursor_lands_on_both_monitors(self):
        c, k, comp, hand = self.controller(lambda comp, k: None)
        for nx, ny in self.targets():
            c.click(nx, ny)
            got = comp["log"][-1]
            self.assertAlmostEqual(got[0], nx * 2304, delta=0.1)
            self.assertAlmostEqual(got[1], ny * 800, delta=0.1)
            self.assertEqual(hand[-1], (nx, ny))
        self.assertEqual(len(comp["log"]), 20)
        c._ptr = c._kbd = None
        c.close()

    def test_fresh_cursor_reading_passes(self):
        def fresh(comp, k):
            x, y = comp["pos"]
            mon = "Virtual-1" if x < 1280 else "Virtual-2"
            return (mon, k.norm_from_logical(x, y, mon), (x, y))
        c, k, comp, hand = self.controller(fresh)
        for nx, ny in self.targets():
            c.click(nx, ny)
        self.assertEqual(len(comp["log"]), 20)
        c._ptr = c._kbd = None
        c.close()

    def test_stale_reading_refuses_and_leaves_the_hand_alone(self):
        stale = ("Virtual-1", (1257 / 2304, 580 / 800), (1257.0, 580.0))
        c, k, comp, hand = self.controller(lambda comp, k: stale)
        nx, ny = 1900 / 2304, 300 / 800
        with self.assertRaises(InputError) as cm:
            c.click(nx, ny)
        self.assertIn("did not land", str(cm.exception))
        self.assertEqual(comp["log"], [])                          # nothing pressed
        self.assertNotIn(stale[1], hand)                           # the hand never went to the stale reading
        self.assertEqual(hand[-1], (nx, ny))                       # it stays where the pointer was sent
        self.assertEqual(c.position(), stale[1])                   # the next glide starts from the reading
        c._ptr = c._kbd = None
        c.close()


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
        # hermetic: the host session's own output count is not consulted unless a test sets it
        self.own = mock.patch.object(env, "session_output_count", return_value=None)
        self.own.start()

    def tearDown(self):
        self.own.stop()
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

    def test_auto_retries_once_when_the_layout_changed_while_measuring(self):
        # Plasma 5.27 X11: a calibration started while a monitor was still being added measured the
        # old layout ("8 of 16 probe motions produced no event"); the child now says layout_changed
        c, comp = self.controller()
        calls = []

        def child(**kw):
            calls.append(kw)
            if len(calls) == 1:
                return {"error": cal.LAYOUT_CHANGED + " (...) -- not stored", "written": False,
                        "layout_changed": True}
            return self.write_ok()
        with mock.patch.object(cal, "run_child", side_effect=child):
            c.click(*norm_of("HDMI-A-1", 0.5, 0.5, cal.Calibration(per_output_data())))
        self.assertEqual(len(calls), 2)
        self.assertTrue(inp._AUTO_LAST.get("retried_after_layout_change"))
        self.assertEqual(len([e for e in comp.log if e[0] == "btn" and e[2] == 1]), 1)
        self.done(c)

    def test_auto_layout_change_is_retried_only_once(self):
        c, comp = self.controller()
        res = {"error": cal.LAYOUT_CHANGED + " -- not stored", "written": False, "layout_changed": True}
        with mock.patch.object(cal, "run_child", return_value=res) as rc:
            with self.assertRaises(InputError) as cm:
                c.click(0.2, 0.2)
            self.assertEqual(rc.call_count, 2)
        self.assertIn("layout changed during the calibration", str(cm.exception))
        self.assertEqual(comp.log, [])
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

    def test_auto_calibration_refused_while_a_button_or_key_is_held(self):
        self.mons.mons = ENV_MONS[:1]
        c, comp = self.controller()
        c._active_provider = None
        c._get_keymap = lambda refresh=False: km.build_keymap(km.RMLVO(layout="us"))
        c.move(0.5, 0.5, instant=True)
        c.button_down("left")
        self.mons.mons = ENV_MONS                    # a second monitor appears while the button is down
        n = len(comp.log)
        with mock.patch.object(cal, "run_child") as rc:
            with self.assertRaises(InputError) as cm:
                c.move(0.2, 0.2)                     # would have dragged through the calibration motions
            rc.assert_not_called()
            self.assertIn("still held", str(cm.exception))
            self.assertIn("nothing was sent", str(cm.exception))
            self.assertEqual(comp.log[n:], [])
            c.button_up("left")
            c.key_down("ctrl")
            with self.assertRaises(InputError) as cm:
                c.click(0.2, 0.2)
            self.assertIn("still held", str(cm.exception))
            rc.assert_not_called()
            c.key_up("ctrl")
        self.done(c)

    def test_coordinate_less_actions_refused_right_after_auto_calibration(self):
        c, comp = self.controller()
        k = cal.Calibration(per_output_data())
        here = norm_of("eDP-1", 0.5, 0.5, k)
        for what, fn in (("pressed", lambda: c.button_down("left")),
                         ("clicked", lambda: c.click(*here, at_cursor=True)),
                         ("scrolled", lambda: c.scroll(*here, dy=1, at_cursor=True)),
                         ("dragged", lambda: c.drag(*here, *norm_of("eDP-1", 0.6, 0.6, k), at_cursor=True))):
            if os.path.exists(self.path):
                os.remove(self.path)                 # uncalibrated again
            with mock.patch.object(cal, "run_child", side_effect=self.write_ok) as rc:
                with self.assertRaises(InputError) as cm:
                    fn()
                self.assertEqual(rc.call_count, 1, what)
            self.assertIn("ran just now", str(cm.exception))
            self.assertIn(f"nothing was {what}", str(cm.exception))
            self.assertIn("retry with a coordinate", str(cm.exception))
            self.assertEqual([e for e in comp.log if e[0] == "btn"], [], what)
            self.assertEqual(c._buttons_down, set())
        with mock.patch.object(cal, "run_child") as rc:   # calibration stored now: the same press works
            c.button_down("left")
            c.button_up("left")
            rc.assert_not_called()
        self.assertEqual([e[2] for e in comp.log if e[0] == "btn"], [1, 0])
        self.done(c)

    def test_unreadable_layout_refused_when_several_monitors_are_known(self):
        cal.save(cal.merge(None, per_output_data()), self.path)
        k = cal.Calibration(per_output_data())
        with mock.patch.object(env, "drm_connectors", return_value=None):
            c, comp = self.controller()
            c.click(*norm_of("eDP-1", 0.5, 0.5, k))        # layout read: 2 monitors
            self.mons.mons = []                           # env.monitors() fails (tool timeout ...)
            n = len(comp.log)
            with self.assertRaises(InputError) as cm:
                c.click(0.3, 0.3)
            self.assertIn("cannot be read right now", str(cm.exception))
            self.assertIn("has 2 monitors", str(cm.exception))
            self.assertEqual(comp.log[n:], [])            # no identity-mapped guess
            self.assertIn("last known: 2", c.calibration_info()["summary"])
            self.mons.mons = ENV_MONS
            with mock.patch.object(c._cal_resolver, "state", side_effect=RuntimeError("broken file")):
                with self.assertRaises(InputError) as cm:
                    c.move(0.3, 0.3)
            self.assertIn("calibration lookup failed: RuntimeError: broken file", str(cm.exception))
            self.assertEqual(comp.log[n:], [])
            c.click(*norm_of("eDP-1", 0.5, 0.5, k))        # readable again: works
            self.done(c)
            # nothing read yet, but the compositor's output list says 2: refused too
            self.mons.mons = []
            c, comp = self.controller()
            c._locator_outputs = lambda: 2
            with self.assertRaises(InputError) as cm:
                c.move(0.3, 0.3)
            self.assertIn("wl_output list has 2 monitors", str(cm.exception))
            self.done(c)

    def test_unreadable_layout_on_a_single_monitor_keeps_working(self):
        one = (("card0-eDP-1", "connected", "enabled"), ("card0-DP-1", "disconnected", "disabled"))
        self.mons.mons = ENV_MONS[:1]
        with mock.patch.object(env, "drm_connectors", return_value=one):
            c, comp = self.controller()
            c._active_provider = None
            c.move(0.5, 0.5, instant=True)
            self.mons.mons = []                           # the query fails from now on
            c.move(0.5, 0.25, instant=True)               # identity: exact on one monitor
            self.assertEqual(c._ptr.events[-2:], [(ui.EV_ABS, ui.ABS_X, 32768), (ui.EV_ABS, ui.ABS_Y, 16384)])
            self.done(c)
        two = one[:1] + (("card1-HDMI-A-1", "connected", "enabled"),)
        with mock.patch.object(env, "drm_connectors", return_value=two):
            c, comp = self.controller()                   # never read, but the kernel drives 2 displays
            with self.assertRaises(InputError) as cm:
                c.move(0.5, 0.25, instant=True)
            self.assertIn("display connectors has 2 monitors", str(cm.exception))
            self.done(c)

    def test_the_sessions_own_output_count_wins_over_the_kernels_connectors(self):
        # a nested compositor with ONE output on a two-monitor host: the host's DRM connectors say 2
        two = (("card0-eDP-1", "connected", "enabled"), ("card1-HDMI-A-1", "connected", "enabled"))
        one = two[:1]
        self.mons.mons = []                               # layout unreadable
        with mock.patch.object(env, "drm_connectors", return_value=two):
            for own_src in ("session", "locator"):
                c, comp = self.controller()
                c._active_provider = None
                with mock.patch.object(env, "session_output_count", return_value=1 if own_src == "session" else None):
                    if own_src == "locator":
                        c._locator_outputs = lambda: 1
                    c.move(0.5, 0.25, instant=True)       # single monitor: identity, not refused
                self.assertEqual(c._ptr.events[-2:], [(ui.EV_ABS, ui.ABS_X, 32768), (ui.EV_ABS, ui.ABS_Y, 16384)])
                self.done(c)
        # the session itself has 2 outputs: refused, whatever the kernel says
        with mock.patch.object(env, "drm_connectors", return_value=one), \
                mock.patch.object(env, "session_output_count", return_value=2):
            c, comp = self.controller()
            with self.assertRaises(InputError) as cm:
                c.move(0.5, 0.25, instant=True)
            self.assertIn("session's own output list has 2 monitors", str(cm.exception))
            self.assertNotIn("display connectors", str(cm.exception))
            self.done(c)
        # the session's count unavailable: the DRM connectors still guard a real multi-monitor machine
        with mock.patch.object(env, "drm_connectors", return_value=two):
            c, comp = self.controller()
            with self.assertRaises(InputError) as cm:
                c.move(0.5, 0.25, instant=True)
            self.assertIn("display connectors has 2 monitors", str(cm.exception))
            self.done(c)

    def test_a_slow_first_read_never_locks_a_single_monitor_session_out(self):
        import threading
        hang = threading.Event()
        self.addCleanup(hang.set)
        two = (("card0-eDP-1", "connected", "enabled"), ("card1-HDMI-A-1", "connected", "enabled"))

        n = [0]

        def stuck():                                      # first read: too slow; later reads: fail
            n[0] += 1
            if n[0] == 1:
                hang.wait(0.6)
            return []
        with mock.patch.object(env, "drm_connectors", return_value=two), \
                mock.patch.object(env, "session_output_count", return_value=1):
            c, comp = self.controller()
            c._active_provider = None
            c._cal_resolver = cal.Resolver(self.path, ttl=2.0, single_ttl=30.0, budget=0.05, first_budget=0.2,
                                           monitors_fn=stuck, signal_fn=lambda: two)
            t = [1000.0]
            c._cal_resolver._clock = lambda: t[0]
            for i in range(30):                           # every action works (identity), back-off or not
                c.move(0.5, 0.25, instant=True)
                t[0] += 1.0
                if i == 2:
                    time.sleep(0.7)                       # the slow first read has answered (failed)
            self.assertGreaterEqual(n[0], 2)
            self.assertEqual(c._ptr.events[-2:], [(ui.EV_ABS, ui.ABS_X, 32768), (ui.EV_ABS, ui.ABS_Y, 16384)])
            self.done(c)

    def test_same_layout_from_another_monitor_tool_needs_no_recalibration(self):
        cal.save(cal.merge(None, per_output_data()), self.path)
        self.assertEqual(cal.fingerprint([dict(m, source="wlr-randr") for m in ENV_MONS]), cal.fingerprint(ENV_MONS))
        # mixed scales: another tool rounds HDMI-A-1 1 px differently -> another fingerprint, same layout
        alt = [dict(m, width=m["width"] + (1 if m["name"] == "HDMI-A-1" else 0)) for m in ENV_MONS]
        self.assertNotEqual(cal.fingerprint(alt), cal.fingerprint(ENV_MONS))
        self.mons.mons = alt
        c, comp = self.controller()
        with mock.patch.object(cal, "run_child") as rc:
            c.click(*norm_of("HDMI-A-1", 0.5, 0.5, cal.Calibration(per_output_data())))
            rc.assert_not_called()
        self.done(c)
        store = cal.load(self.path)
        for other in ([dict(m, name=m["name"] + "x") for m in ENV_MONS],              # other connectors
                      [dict(m, width=m["width"] + 5) for m in ENV_MONS],             # really resized
                      [dict(m, scale=1.25) for m in ENV_MONS],                        # rescaled
                      ENV_MONS[:1]):
            self.assertIsNone(cal.entry_for(store, cal.fingerprint(other), monitors=other))

    def test_cursor_position_uses_the_stored_calibration_without_a_pointer_action(self):
        cal.save(cal.merge(None, per_output_data()), self.path)
        k = cal.Calibration(per_output_data())
        comp = FakeCompositor()
        comp.active, comp.pos = "HDMI-A-1", list(logical_of("HDMI-A-1", 0.5, 0.5))

        class Loc:
            def query_detail(self):
                m = comp.mon(comp.active)
                return {"output": comp.active, "rect": tuple(m["logical"]), "global": tuple(comp.pos),
                        "norm": (0.5, 0.5)}           # union-normalized: wrong on mixed scales

            def close(self):
                pass
        c = InputController(backend="uinput")         # built-in position query
        c._backend, c._backend_why = "uinput", "test"
        c._cal_resolver = cal.Resolver(self.path, ttl=0, monitors_fn=self.mons)
        c._locator = Loc()
        with mock.patch.object(inp._km, "session_type", return_value="wayland"), \
                mock.patch.object(cal, "run_child") as rc:
            p = c.pointer_position()
            rc.assert_not_called()
        want = norm_of("HDMI-A-1", 0.5, 0.5, k)
        self.assertAlmostEqual(p[0], want[0], delta=1e-6)
        self.assertAlmostEqual(p[1], want[1], delta=1e-6)
        self.assertIsNone(c._cal)                     # no pointer action state was touched
        os.remove(self.path)                          # uncalibrated layout: answer, but never calibrate
        with mock.patch.object(inp._km, "session_type", return_value="wayland"), \
                mock.patch.object(cal, "run_child") as rc:
            self.assertEqual(c.pointer_position(), (0.5, 0.5))
            rc.assert_not_called()
        c.close()

    def test_resolver_ttl(self):
        r = cal.Resolver(self.path, ttl=60, monitors_fn=self.mons)
        cal.save(cal.merge(None, per_output_data()), self.path)
        self.assertIsNotNone(r.get())
        self.mons.mons = ENV_MONS[:1]
        self.assertIsNotNone(r.get())                # cached within the TTL
        r.invalidate()
        self.assertIsNone(r.get())
        self.assertEqual(r.state()["monitors"], 1)


class TestLayoutRecheck(unittest.TestCase):
    """The per-action layout re-check: cheap on one monitor, bounded in time, hot-plug seen at once."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.calls = 0
        self.mons = ENV_MONS[:1]
        self.sig = ("card0-eDP-1", "connected", "enabled")
        self.t = [1000.0]

    def fn(self):
        self.calls += 1
        return self.mons

    def resolver(self, signal=True, **kw):
        r = cal.Resolver(os.path.join(self.tmp.name, "c.json"), ttl=2.0, single_ttl=30.0, budget=kw.pop("budget", 1.0),
                         first_budget=kw.pop("first_budget", None),
                         monitors_fn=kw.pop("fn", self.fn), signal_fn=(lambda: self.sig) if signal else None)
        r._clock = lambda: self.t[0]
        return r

    def test_single_monitor_rechecks_rarely_but_sees_a_hotplug_at_once(self):
        r = self.resolver()
        self.assertEqual(r.state()["monitors"], 1)
        for _ in range(10):                      # 10 pointer actions over 25 s: no monitor query
            self.t[0] += 2.5
            r.state()
        self.assertEqual(self.calls, 1)
        self.t[0] += 6
        r.state()
        self.assertEqual(self.calls, 2)          # the long TTL still re-reads now and then
        self.mons, self.sig = ENV_MONS, ("card0-eDP-1", "connected", "enabled", "HDMI-A-1 connected")
        self.t[0] += 0.1
        self.assertEqual(r.state()["monitors"], 2)   # hot-plug: re-read on the very next action
        self.t[0] += 2.5
        r.state()
        self.assertEqual(self.calls, 4)          # several monitors: the short TTL again

    def test_without_a_signal_the_short_ttl_stays(self):
        r = self.resolver(signal=False)
        r.state()
        self.t[0] += 2.5
        r.state()
        self.assertEqual(self.calls, 2)

    def test_a_slow_monitor_query_is_bounded(self):
        import threading
        go = threading.Event()

        def slow():
            self.calls += 1
            go.wait(10)
            return ENV_MONS
        r = self.resolver(fn=slow, budget=0.2)
        t0 = time.monotonic()
        st = r.state()
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertIsNone(st["fingerprint"])
        self.assertIn("has not answered within 0.2 s", st["status"])
        t0 = time.monotonic()
        r.state()                                # still running: no second wait, no second query
        self.assertLess(time.monotonic() - t0, 0.1)
        go.set()
        time.sleep(0.05)
        self.assertEqual(r.state()["monitors"], 2)   # its late answer is used
        self.assertEqual(self.calls, 1)

    def test_the_first_read_gets_the_long_budget_once(self):
        import threading
        go = threading.Event()
        self.addCleanup(go.set)

        def slow():
            self.calls += 1
            time.sleep(0.4)                       # slower than budget, within first_budget
            return self.mons
        r = self.resolver(fn=slow, budget=0.05, first_budget=3.0)
        t0 = time.monotonic()
        st = r.state()
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertEqual((st["monitors"], st["status"]), (1, "no calibration file"))   # not "unknown"
        # a first read that outlasts even first_budget: unknown once, then only the short budget
        r = self.resolver(fn=lambda: (go.wait(10), self.mons)[1], budget=0.05, first_budget=0.3)
        t0 = time.monotonic()
        self.assertIsNone(r.state()["fingerprint"])
        self.assertGreater(time.monotonic() - t0, 0.25)
        go.set()
        time.sleep(0.05)
        self.assertEqual(r.state()["monitors"], 1)

    def test_a_slow_re_read_keeps_the_last_good_layout_unless_something_was_plugged(self):
        slow = [False]
        hold = __import__("threading").Event()
        self.addCleanup(hold.set)

        def fn():
            self.calls += 1
            if slow[0]:
                hold.wait(10)
            return self.mons
        self.mons = ENV_MONS                      # two monitors: short TTL
        r = self.resolver(fn=fn, budget=0.05, first_budget=2.0)
        fp = r.state()["fingerprint"]
        self.assertIsNotNone(fp)
        slow[0] = True
        self.t[0] += 2.5                          # TTL re-read, signal unchanged, query hangs
        t0 = time.monotonic()
        st = r.state()
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertEqual((st["fingerprint"], st["monitors"]), (fp, 2))
        hold.set()
        time.sleep(0.05)
        r.state()                                 # late answer consumed
        hold.clear()
        self.sig = ("card0-eDP-1", "connected", "enabled", "DP-2 connected")   # hot-plug + slow
        self.t[0] += 0.1
        st = r.state()
        self.assertIsNone(st["fingerprint"])      # not the stale layout
        self.assertIn("has not answered within 0.05 s", st["status"])
        self.assertEqual(st["last_known_monitors"], 2)
        hold.set()

    def test_a_failing_query_is_retried_with_a_growing_interval(self):
        self.mons = []
        r = self.resolver(signal=False)
        for _ in range(40):                      # 40 actions, 1 s apart
            r.state()
            self.t[0] += 1.0
        self.assertLessEqual(self.calls, 6)
        self.assertEqual(r.state()["last_known_monitors"], 0)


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


def fake_gi(n_monitors=1):
    """Just enough of gi (Gtk/Gdk/GLib) for calibrate._run: windows that become fullscreen at once and a
    main loop running idle/timeout callbacks.  -> (sys.modules patch dict, shared state)."""
    import threading
    import types
    st = {"destroyed": False, "lock": threading.Lock(), "idle": [], "timers": {}, "n": [0]}

    class MainLoop:
        def __init__(self):
            self.running = False

        def run(self):
            self.running = True
            while self.running:
                with st["lock"]:
                    todo, st["idle"][:] = list(st["idle"]), []
                    now = time.monotonic()
                    due = [(k, fn) for k, (t, fn) in st["timers"].items() if t <= now]
                    for k, _fn in due:
                        del st["timers"][k]
                for fn in todo + [fn for _k, fn in due]:
                    fn()
                time.sleep(0.005)

        def quit(self):
            self.running = False

    def idle_add(fn, *a):
        with st["lock"]:
            st["idle"].append(lambda: fn(*a))
        return 0

    def timeout_add(ms, fn, *a):
        with st["lock"]:
            st["n"][0] += 1
            st["timers"][st["n"][0]] = (time.monotonic() + ms / 1000.0, lambda: fn(*a))
            return st["n"][0]

    def source_remove(k):
        with st["lock"]:
            st["timers"].pop(k, None)
    GLib = types.SimpleNamespace(MainLoop=MainLoop, idle_add=idle_add, timeout_add=timeout_add,
                                 source_remove=source_remove)

    class Geo:
        def __init__(self, i):
            self.x, self.y, self.width, self.height = i * 1920, 0, 1920, 1080

    class Mon:
        def __init__(self, i):
            self.i = i

        def get_geometry(self):
            return Geo(self.i)

        def get_model(self):
            return f"M{self.i}"

        def get_scale_factor(self):
            return 1

        def is_primary(self):
            return self.i == 0

    class Disp:
        def get_n_monitors(self):
            return n_monitors

        def get_monitor(self, i):
            return Mon(i)

        def get_monitor_at_window(self, w):
            return Mon(w.mon)
    disp = Disp()
    WindowState = types.SimpleNamespace(FULLSCREEN=16)
    Gdk = types.SimpleNamespace(Display=types.SimpleNamespace(get_default=lambda: disp),
                                EventMask=types.SimpleNamespace(POINTER_MOTION_MASK=4, ENTER_NOTIFY_MASK=8),
                                WindowState=WindowState)

    class Widget:
        def __init__(self, **_kw):
            self.cbs = {}
            self.mon = 0

        def connect(self, sig, cb):
            self.cbs[sig] = cb

        def __getattr__(self, name):          # set_decorated, add, add_events, unfullscreen ...
            return lambda *a, **k: None

    class Window(Widget):
        def fullscreen_on_monitor(self, _screen, i):
            self.mon = i

        def get_screen(self):
            return None

        def get_window(self):
            return self

        def show_all(self):
            self.cbs["window-state-event"](self, types.SimpleNamespace(new_window_state=16))

        def destroy(self):
            st["destroyed"] = True
    Gtk = types.SimpleNamespace(init_check=lambda argv: (True, argv), Window=Window, DrawingArea=Widget,
                                events_pending=lambda: False, main_iteration_do=lambda block: None)
    gi = types.ModuleType("gi")
    gi.require_version = lambda *a: None
    repo = types.ModuleType("gi.repository")
    repo.Gdk, repo.GLib, repo.Gtk = Gdk, GLib, Gtk
    gi.repository = repo
    return {"gi": gi, "gi.repository": repo}, st


class TestRunWorkerStop(unittest.TestCase):
    def test_worker_stops_before_results_are_read_or_windows_destroyed(self):
        # review finding: after the hard stop the worker got th.join(1.0) and could keep moving the pointer
        # (and appending samples) while the results were read and the windows destroyed
        mods, st = fake_gi()
        moves = []
        t0 = time.monotonic()

        class Ctl:
            def __init__(self, backend=None, abort_check=None):
                self.abort_check = abort_check

            def available(self):
                return True, ""

            def _pointer(self):                 # a step that does not poll anything (device pick-up)
                time.sleep(max(0.0, t0 + 3.8 - time.monotonic()))

            def _move_device(self, dx, dy):
                moves.append(st["destroyed"])

            def close(self):
                pass
        with mock.patch.dict(sys.modules, mods), mock.patch.object(inp, "InputController", Ctl), \
                mock.patch.object(cal, "current_monitors", return_value=ENV_MONS[:1]):
            res = cal._run(2, 0.5, False, os.path.join(tempfile.gettempdir(), "never-written.json"),
                           lambda: False, True, True)
        time.sleep(max(0.0, t0 + 4.4 - time.monotonic()))   # a worker that was left running has moved by now
        self.assertTrue(moves, "the worker never resumed")
        self.assertNotIn(True, moves, "the pointer was moved after the calibration windows were destroyed")
        self.assertTrue(res["error"])
        self.assertFalse(res["written"])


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


class TestRiverPlacement(unittest.TestCase):
    """river-classic 0.3 fullscreens every new window on the FOCUSED output: three monitors were
    refused ("window 2 ... is on the monitor at [0, 0, 1920, 1080]")."""

    def test_river_focuses_the_output_before_each_window(self):
        calls = []
        with mock.patch.object(cal._env, "session_type", return_value="wayland"):
            f = cal.river_placer(globals_fn=lambda: ["wl_compositor", "zriver_control_v1", "wl_output"],
                                 which=lambda n: "/usr/bin/riverctl", runner=lambda argv: calls.append(argv) or 0)
        self.assertIsNotNone(f)
        self.assertTrue(f("Virtual-2"))
        self.assertEqual(calls, [["/usr/bin/riverctl", "focus-output", "Virtual-2"]])

    def test_every_other_compositor_is_left_alone(self):
        ran = []
        with mock.patch.object(cal._env, "session_type", return_value="wayland"):
            for globs in (["wl_compositor", "zwlr_layer_shell_v1"],               # sway, Hyprland, niri ...
                          ["wl_compositor", "zcosmic_toplevel_info_v1"],          # COSMIC
                          ["wl_compositor", "org_kde_plasma_window_management"],  # KDE
                          [], None):                                              # GNOME / unreadable
                self.assertIsNone(cal.river_placer(globals_fn=lambda g=globs: g, which=lambda n: "/x",
                                                   runner=lambda a: ran.append(a) or 0))
            self.assertIsNone(cal.river_placer(globals_fn=lambda: ["zriver_control_v1"], which=lambda n: None))
        with mock.patch.object(cal._env, "session_type", return_value="x11"):
            self.assertIsNone(cal.river_placer(globals_fn=lambda: ["zriver_control_v1"], which=lambda n: "/x"))
        self.assertEqual(ran, [])


class TestVerifyObservation(unittest.TestCase):
    """The verification's reading of where the pointer landed (Plasma 5.27 X11, monitors just added)."""

    def test_settled_events_waits_for_late_events(self):
        # a busy window main loop still delivers the glide's motions (every 30 ms) until 0.2 s after
        # the move: a fixed 80 ms read took an intermediate point; the settled read takes the last one
        clock = {"t": 0.0, "next": 0.03}
        evs = [(0.0, 0, 10.0, 10.0)]

        def sleep(d):
            clock["t"] += d
            if clock["t"] >= clock["next"] and len(evs) < 8:
                evs.append((clock["t"], 0, 500.0 if len(evs) == 7 else 10.0 + len(evs), 400.0))
                clock["next"] += 0.03
        got = cal.settled_events(lambda t: [e for e in evs if e[0] >= t], 0.0,
                                 clock=lambda: clock["t"], sleep=sleep)
        self.assertEqual(got[-1][2:], (500.0, 400.0))
        self.assertGreaterEqual(clock["t"], 0.18 + cal.VERIFY_QUIET_S)

    def test_settled_events_returns_quickly_when_quiet_and_gives_up_at_max(self):
        clock = {"t": 0.0}

        def sleep(d):
            clock["t"] += d
        got = cal.settled_events(lambda t: [(0.0, 0, 1.0, 1.0)], 0.0, clock=lambda: clock["t"], sleep=sleep)
        self.assertEqual(len(got), 1)
        self.assertLess(clock["t"], cal.VERIFY_MIN_S + cal.VERIFY_QUIET_S + 0.02)
        clock["t"] = 0.0
        self.assertEqual(cal.settled_events(lambda t: [], 0.0, clock=lambda: clock["t"], sleep=sleep), [])
        self.assertLessEqual(clock["t"], cal.VERIFY_MAX_S + 0.02)

    def test_landing_on_an_overlapping_monitor_is_measured(self):
        # measured on Xfce 4.20: a hot-plugged 1608x1200 display cloned at +0+0 over 1920x1080; the
        # Virtual-2 calibration window lies above Virtual-1's, so every Virtual-1 aim "landed on"
        # Virtual-2 at the right spot (got == aim), and verification failed 4 of 4 times
        rects = [(0.0, 0.0, 1920.0, 1080.0), (0.0, 0.0, 1608.0, 1200.0)]
        self.assertEqual(cal.landing_error_px(0, 1, (576.0, 432.0), (576.01, 432.0), rects), 0.01)
        self.assertEqual(cal.landing_error_px(0, 0, (576.0, 432.0), (577.0, 432.0), rects), 1.0)
        # outside the other monitor (no overlap there): a landing on the wrong monitor stays a miss
        self.assertIsNone(cal.landing_error_px(0, 1, (1700.0, 432.0), (1600.0, 432.0), rects))
        side = [(0.0, 0.0, 1920.0, 1080.0), (1920.0, 0.0, 1280.0, 1024.0)]
        self.assertIsNone(cal.landing_error_px(0, 1, (576.0, 432.0), (2000.0, 432.0), side))

    def rec(self, **kw):
        r = {"monitor": "Virtual-1", "aim_px": [576.0, 432.0], "landed_on": "Virtual-1",
             "got_px": [1507.7, 603.59], "error_px": 947.37, "events": 34, "last_event_ms": -150.6,
             "x_pointer_px": [576.5, 432.5]}
        r.update(kw)
        return r

    def test_covered_by_a_foreign_window_is_not_a_miss(self):
        # measured: KScreen's OSD (989x219 at 465,430) above the calibration window; the X server's
        # pointer is at the aim, the window's last motion is 150 ms before the move ended
        self.assertTrue(cal.covered_landing(self.rec()))

    def test_a_real_miss_stays_a_miss(self):
        self.assertFalse(cal.covered_landing(self.rec(x_pointer_px=[1507.5, 603.5])))   # pointer is there
        self.assertFalse(cal.covered_landing(self.rec(last_event_ms=0.4)))               # events up to the end
        self.assertFalse(cal.covered_landing(self.rec(x_pointer_px=None)))               # nothing to compare
        self.assertFalse(cal.covered_landing(self.rec(landed_on="Virtual-2", error_px=None)))
        self.assertFalse(cal.covered_landing(self.rec(error_px=0.5)))                    # not a miss at all
        r = self.rec(x_pointer_px=None, locator_px=[576.4, 432.1])                     # Wayland locator
        self.assertTrue(cal.covered_landing(r))

    def test_retry_due(self):
        self.assertTrue(cal.verify_retry_due(self.rec(x_pointer_px=None)))
        self.assertTrue(cal.verify_retry_due(self.rec(landed_on="Virtual-2", error_px=None)))
        self.assertFalse(cal.verify_retry_due(self.rec(error_px=1.0)))
        self.assertFalse(cal.verify_retry_due(self.rec(covered=True)))
        self.assertFalse(cal.verify_retry_due({"unobserved": True}))
        self.assertFalse(cal.verify_retry_due(self.rec(error="refused")))
        self.assertFalse(cal.verify_retry_due(self.rec(first_try={})))   # once only

    def test_layout_changed(self):
        mons = [dict(m, pixel=m["pixel"]) for m in MONS]
        fp = cal.fingerprint(ENV_MONS)
        self.assertIsNone(cal.layout_changed(fp, mons, monitors_fn=lambda: ENV_MONS))
        self.assertIsNone(cal.layout_changed(None, mons, monitors_fn=lambda: []))
        more = ENV_MONS + [{"name": "DP-9", "x": 99999, "y": 0, "width": 1280, "height": 1024, "scale": 1}]
        msg = cal.layout_changed(fp, mons, monitors_fn=lambda: more)
        self.assertIn("now 3", msg)
        self.assertIn("DP-9 1280x1024+99999+0", msg)


if __name__ == "__main__":
    unittest.main()
