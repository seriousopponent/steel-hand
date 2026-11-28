"""Unit tests for steelhand.calibrate (solver, fingerprint, store, runtime lookup)
with synthetic multi-monitor layouts.  No input is injected."""

import json
import math
import os
import time
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from steelhand import calibrate as cal  # noqa: E402
from steelhand import uinput as ui  # noqa: E402
from steelhand.input import InputController, InputError  # noqa: E402


def mon(name, logical, pixel, scale=1.0):
    return {"name": name, "logical": list(logical), "pixel": list(pixel), "scale": scale}


def whole_layout_mapping(mons):
    x, y, w, h = cal.bbox([m["logical"] for m in mons])
    return lambda dx, dy: (x + dx * w, y + dy * h)


def one_output_mapping(m):
    x, y, w, h = m["logical"]
    return lambda dx, dy: (x + dx * w, y + dy * h)


def simulate(mons, mapping, n=6, lo=0.05, hi=0.95):
    """What the GTK windows would record: device point -> (monitor, local)."""
    samples = []
    for i in range(n):
        for j in range(n):
            d = (lo + (hi - lo) * i / (n - 1), lo + (hi - lo) * j / (n - 1))
            lx, ly = mapping(*d)
            for k, m in enumerate(mons):
                x, y, w, h = m["logical"]
                if x <= lx < x + w and y <= ly < y + h:
                    samples.append({"d": d, "monitor": k, "local": (lx - x, ly - y)})
                    break
    return samples


def image_norm(data, mon_idx, fx, fy):
    """Normalized screenshot coords of fraction (fx, fy) inside monitor mon_idx."""
    x, y, w, h = data["monitors"][mon_idx]["pixel"]
    W, H = data["image"]
    return (x + fx * w) / W, (y + fy * h) / H


def logical_of(mons, idx, fx, fy):
    x, y, w, h = mons[idx]["logical"]
    return x + fx * w, y + fy * h


class TestSolver(unittest.TestCase):
    def check_layout(self, mons, mapping, unreachable=()):
        data = cal.solve(simulate(mons, mapping), mons)
        self.assertLess(data["max_residual_px"], 1e-6)
        c = cal.Calibration(data)
        for k in range(len(mons)):
            for fx, fy in ((0.5, 0.5), (0.01, 0.02), (0.97, 0.99), (0.25, 0.75)):
                s = image_norm(data, k, fx, fy)
                if k in unreachable:
                    with self.assertRaises(cal.Unreachable):
                        c.device_for(*s)
                    continue
                dx, dy = c.device_for(*s)
                lx, ly = mapping(dx, dy)
                ex, ey = logical_of(mons, k, fx, fy)
                self.assertAlmostEqual(lx, ex, delta=0.6, msg=(k, fx, fy))
                self.assertAlmostEqual(ly, ey, delta=0.6, msg=(k, fx, fy))
        return c, data

    def test_single_monitor_fractional_scale_is_identity(self):
        # this machine: 3200x2000 @175% -> GDK logical 1829x1143
        mons = [mon("eDP-1", (0, 0, 1829, 1143), (0, 0, 3200, 2000), 1.75)]
        c, data = self.check_layout(mons, whole_layout_mapping(mons))
        self.assertLess(c.identity_error_px(), 1.0)
        for s in ((0.0, 0.0), (0.5, 0.5), (0.123, 0.877), (1.0, 1.0)):
            d = c.device_for(*s)
            self.assertAlmostEqual(d[0], s[0], delta=0.001)
            self.assertAlmostEqual(d[1], s[1], delta=0.001)
        self.assertEqual(c.reachable_monitors(), ["eDP-1"])

    def test_side_by_side_equal_scale(self):
        mons = [mon("A", (0, 0, 1920, 1080), (0, 0, 1920, 1080)),
                mon("B", (1920, 0, 2560, 1440), (1920, 0, 2560, 1440))]
        c, data = self.check_layout(mons, whole_layout_mapping(mons))
        self.assertEqual(data["image"], [4480, 1440])

    def test_stacked(self):
        mons = [mon("top", (0, 0, 1920, 1080), (0, 0, 1920, 1080)),
                mon("bottom", (0, 1080, 1920, 1200), (0, 1080, 1920, 1200))]
        self.check_layout(mons, whole_layout_mapping(mons))

    def test_mixed_scale_is_not_identity(self):
        # B has scale 2: logical 1920x1080 but 3840x2160 pixels in the screenshot
        mons = [mon("A", (0, 0, 1920, 1080), (0, 0, 1920, 1080), 1),
                mon("B", (1920, 0, 1920, 1080), (1920, 0, 3840, 2160), 2)]
        c, data = self.check_layout(mons, whole_layout_mapping(mons))
        self.assertGreater(c.identity_error_px(), 100)   # identity would click far off
        s = image_norm(data, 1, 0.5, 0.5)                # centre of B
        d = c.device_for(*s)
        self.assertAlmostEqual(d[0], 0.75, delta=0.001)
        self.assertAlmostEqual(d[1], 0.5, delta=0.001)

    def test_device_mapped_to_primary_only(self):
        mons = [mon("A", (0, 0, 1920, 1080), (0, 0, 1920, 1080)),
                mon("B", (1920, 0, 1920, 1080), (1920, 0, 1920, 1080))]
        c, _ = self.check_layout(mons, one_output_mapping(mons[0]), unreachable=(1,))
        self.assertEqual(c.reachable_monitors(), ["A"])
        with self.assertRaises(cal.Unreachable) as cm:
            c.device_for(0.75, 0.5)
        self.assertIn("cannot reach", str(cm.exception))

    def test_gap_between_monitors(self):
        # B is shorter: the area below it is not on any monitor
        mons = [mon("A", (0, 0, 1920, 1200), (0, 0, 1920, 1200)),
                mon("B", (1920, 0, 1280, 720), (1920, 0, 1280, 720))]
        c, data = self.check_layout(mons, whole_layout_mapping(mons))
        with self.assertRaises(cal.Unreachable):
            c.device_for((1920 + 640) / 3200, 1100 / 1200)

    def test_negative_origin_layout(self):
        mons = [mon("L", (-1920, 0, 1920, 1080), (-1920, 0, 1920, 1080)),
                mon("R", (0, 0, 1920, 1080), (0, 0, 1920, 1080))]
        c, data = self.check_layout(mons, whole_layout_mapping(mons))
        self.assertEqual(data["monitors"][0]["pixel"][0], 0)    # rebased screenshot space

    def test_degenerate_and_too_few(self):
        with self.assertRaises(cal.CalibrationError):
            cal.solve_affine([((0, 0), (0, 0)), ((1, 1), (10, 10))])
        with self.assertRaises(cal.CalibrationError):
            cal.solve_affine([((0, 0), (0, 0)), ((0.5, 0.5), (5, 5)), ((1, 1), (10, 10))])

    def test_outlier_rejection(self):
        mons = [mon("A", (0, 0, 1829, 1143), (0, 0, 3200, 2000), 1.75)]
        s = simulate(mons, whole_layout_mapping(mons))
        s[0]["local"] = (1029.8, 621.0)          # a stale enter / the user's own mouse
        s[7]["local"] = (s[7]["local"][0] + 40, s[7]["local"][1])
        self.assertGreater(cal.solve(s, mons)["max_residual_px"], 2.0)
        data = cal.solve(s, mons, reject_outliers=True)
        self.assertLess(data["max_residual_px"], 0.01)
        self.assertEqual(len(data["rejected_outliers"]), 2)
        self.assertLess(cal.Calibration(data).identity_error_px(), 0.5)

    def test_clamped_samples_in_layout_gaps_are_dropped(self):
        # KWin 6.8, Plasma VM: 1920x1080 at scale 1.5 on top, 1280x1024 below it and 1024x768 to the
        # right of that one.  The region right of the top monitor is a gap: grid points aimed there
        # are clamped onto the nearest monitor edge.  With the 4x4 grid of the automatic calibration,
        # 4 of 16 samples were such points and the fit failed (residual 97 px); 5x5 worked.
        mons = [mon("Virtual-1", (0, 0, 1280, 720), (0, 0, 1920, 1080), 1.5),
                mon("Virtual-2", (0, 720, 1280, 1024), (0, 1080, 1920, 1536)),
                mon("Virtual-3", (1280, 720, 1024, 768), (1920, 1080, 1536, 1152))]
        mapping = whole_layout_mapping(mons)

        def clamped(dx, dy):
            lx, ly = mapping(dx, dy)
            for m in mons:
                x, y, w, h = m["logical"]
                if x <= lx < x + w and y <= ly < y + h:
                    return lx, ly
            best = None
            for m in mons:                       # nearest point of any monitor (edge pixel)
                x, y, w, h = m["logical"]
                p = (min(max(lx, x), x + w - 1), min(max(ly, y), y + h - 1))
                if best is None or math.dist(p, (lx, ly)) < math.dist(best, (lx, ly)):
                    best = p
            return best
        for n in (4, 5):
            s = simulate(mons, clamped, n=n, lo=0.06, hi=0.94)
            self.assertEqual(len(s), n * n)
            data = cal.solve(s, mons, reject_outliers=True)
            self.assertLess(data["max_residual_px"], 0.01, n)
            self.assertTrue(all(r.get("clamped") for r in data["rejected_outliers"]), n)
            k = cal.Calibration(data)
            self.assertLess(k.identity_error_px(), 0.5)
        # without rejection nothing is dropped silently
        self.assertGreater(cal.solve(simulate(mons, clamped, n=4, lo=0.06, hi=0.94), mons)["max_residual_px"], 2)

    def test_run_as_main_uses_the_canonical_module(self):
        # `python3 -m steelhand.calibrate` (the automatic calibration's child) used to run a second
        # copy of the module whose Unreachable steelhand.input did not catch: the verification
        # failed on every layout with a gap the glide crosses (KWin 6.8 VM, diagonal monitors)
        import io
        import runpy
        from contextlib import redirect_stdout
        with mock.patch.object(cal, "main", return_value=7) as m, \
                mock.patch.object(sys, "argv", ["calibrate", "--help"]), redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                runpy.run_module("steelhand.calibrate", run_name="__main__")
        self.assertEqual(cm.exception.code, 7)
        m.assert_called_once_with()

    def test_noise_reported_as_residual(self):
        mons = [mon("A", (0, 0, 1000, 1000), (0, 0, 1000, 1000))]
        s = simulate(mons, whole_layout_mapping(mons))
        s[3]["local"] = (s[3]["local"][0] + 5, s[3]["local"][1])
        data = cal.solve(s, mons)
        self.assertGreater(data["max_residual_px"], 2.0)


class TestFingerprintAndStore(unittest.TestCase):
    M1 = [{"name": "eDP-1", "x": 0, "y": 0, "width": 3200, "height": 2000, "scale": 1.75}]
    M2 = [{"name": "DP-1", "x": 3200, "y": 0, "width": 1920, "height": 1080, "scale": 1},
          {"name": "eDP-1", "x": 0, "y": 0, "width": 3200, "height": 2000, "scale": 1.75}]

    def test_fingerprint(self):
        self.assertIsNone(cal.fingerprint([]))
        a = cal.fingerprint(self.M2)
        self.assertEqual(a, cal.fingerprint(list(reversed(self.M2))))   # order-insensitive
        self.assertNotEqual(a, cal.fingerprint(self.M1))
        changed = [dict(self.M1[0], scale=2.0)]
        self.assertNotEqual(cal.fingerprint(self.M1), cal.fingerprint(changed))
        moved = [dict(self.M2[0], x=-1920), self.M2[1]]
        self.assertNotEqual(a, cal.fingerprint(moved))

    def entry(self, fp, backend="uinput"):
        mons = [mon("eDP-1", (0, 0, 1829, 1143), (0, 0, 3200, 2000), 1.75)]
        d = cal.solve(simulate(mons, whole_layout_mapping(mons)), mons)
        d.update(fingerprint=fp, backend=backend)
        return d

    def test_merge_and_lookup(self):
        st = cal.merge(None, self.entry("aaa"))
        st = cal.merge(st, self.entry("bbb"))
        st = cal.merge(st, self.entry("aaa"))         # replaces, not duplicates
        self.assertEqual([e["fingerprint"] for e in st["layouts"]], ["bbb", "aaa"])
        self.assertIsNotNone(cal.entry_for(st, "aaa"))
        self.assertIsNone(cal.entry_for(st, "zzz"))
        self.assertIsNone(cal.entry_for(st, "aaa", backend="xtest"))
        self.assertIsNone(cal.entry_for(st, None))

    def test_resolver(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "calibration.json")
            mons = {"cur": self.M1}
            r = cal.Resolver(path, ttl=0, monitors_fn=lambda: mons["cur"])
            self.assertIsNone(r.get())
            self.assertEqual(r.info()["status"], "no calibration file")
            cal.save(cal.merge(None, self.entry(cal.fingerprint(self.M1))), path)
            self.assertIsNotNone(r.get())
            info = r.info()
            self.assertTrue(info["active"])
            self.assertLess(info["identity_error_px"], 1.0)
            mons["cur"] = self.M2                       # monitor plugged in
            self.assertIsNone(r.get())
            self.assertIn("no calibration for the current", r.info()["status"])
            mons["cur"] = []                            # layout unknown
            self.assertIsNone(r.get())
            self.assertIn("unknown", r.info()["status"])
            with open(path, "w") as f:
                f.write("{not json")
            mons["cur"] = self.M1
            os.utime(path, (1, 1))
            self.assertIsNone(r.get())

    def test_malformed_entry(self):
        with self.assertRaises(cal.CalibrationError):
            cal.Calibration({"device_to_logical": [[1, 0, 0]], "monitors": [], "image": [1, 1]})
        with self.assertRaises(cal.CalibrationError):
            cal.Calibration({"device_to_logical": [[0, 0, 0], [0, 0, 0]],
                             "monitors": [{"logical": [0, 0, 1, 1], "pixel": [0, 0, 1, 1]}],
                             "image": [1, 1]})

    def test_misplaced_windows_are_detected(self):
        # nested Wayfire 0.8, two equal 1218x662 outputs: both calibration windows land on WL-1
        wanted = [[0, 0, 1218, 662], [1218, 0, 1218, 662]]
        self.assertEqual(cal.misplaced(wanted, [[0, 0, 1218, 662], [1218, 0, 1218, 662]]), [])
        bad = cal.misplaced(wanted, [[0, 0, 1218, 662], [0, 0, 1218, 662]])
        self.assertEqual(len(bad), 1)
        self.assertIn("window 2", bad[0])
        self.assertEqual(cal.misplaced(wanted, [None, None]), [])   # unknown: not judged

    def test_pair_monitors(self):
        gdk = [{"name": "Unknown", "logical": [1920, 0, 960, 540], "scale": 2},
               {"name": "Unknown", "logical": [0, 0, 1920, 1080], "scale": 1}]
        pix = [{"name": "DP-1", "x": 0, "y": 0, "width": 1920, "height": 1080, "scale": 1},
               {"name": "DP-2", "x": 1920, "y": 0, "width": 1920, "height": 1080, "scale": 2}]
        out, src = cal._pair_monitors(gdk, pix)
        self.assertEqual(out[0]["name"], "DP-2")
        self.assertEqual(out[1]["pixel"], [0.0, 0.0, 1920.0, 1080.0])
        out, src = cal._pair_monitors(gdk, [])
        self.assertIn("GDK", src)
        self.assertEqual(out[0]["pixel"], gdk[0]["logical"])


class FakeDev:
    supports_hires = True

    def __init__(self):
        self.events = []

    def emit(self, events, syn=True):
        self.events.extend(events)

    def close(self):
        pass


class TestControllerUsesCalibration(unittest.TestCase):
    def controller(self, calibration):
        c = InputController(backend="uinput", position_provider=None)
        c._backend, c._backend_why = "uinput", "test"
        dev = FakeDev()
        c._ptr = dev
        c._kbd = FakeDev()
        c._calibration = lambda: calibration
        return c, dev

    def test_identity_without_calibration(self):
        c, dev = self.controller(None)
        c.move(0.5, 0.25, instant=True)
        self.assertEqual(dev.events, [(ui.EV_ABS, ui.ABS_X, 32768), (ui.EV_ABS, ui.ABS_Y, 16384)])
        c._ptr = c._kbd = None
        c.close()

    def test_mixed_scale_calibration_applied(self):
        mons = [mon("A", (0, 0, 1920, 1080), (0, 0, 1920, 1080), 1),
                mon("B", (1920, 0, 1920, 1080), (1920, 0, 3840, 2160), 2)]
        k = cal.Calibration(cal.solve(simulate(mons, whole_layout_mapping(mons)), mons))
        c, dev = self.controller(k)
        c.move((1920 + 1920) / 5760, 0.5)          # centre of B in the screenshot
        self.assertAlmostEqual(dev.events[-2][2], 0.75 * 65536, delta=2)
        self.assertAlmostEqual(dev.events[-1][2], 0.5 * 65536, delta=2)
        self.assertEqual(c.position(), ((1920 + 1920) / 5760, 0.5))
        c._ptr = c._kbd = None
        c.close()

    def test_unreachable_refuses_before_pressing(self):
        mons = [mon("A", (0, 0, 1920, 1080), (0, 0, 1920, 1080)),
                mon("B", (1920, 0, 1920, 1080), (1920, 0, 1920, 1080))]
        k = cal.Calibration(cal.solve(simulate(mons, one_output_mapping(mons[0])), mons))
        c, dev = self.controller(k)
        for fn in (lambda: c.click(0.75, 0.5), lambda: c.move(0.9, 0.1),
                   lambda: c.scroll(0.8, 0.5, dy=1), lambda: c.drag(0.25, 0.5, 0.75, 0.5)):
            with self.assertRaises(InputError) as cm:
                fn()
            self.assertIn("cannot reach", str(cm.exception))
        self.assertEqual(dev.events, [])            # nothing moved, nothing pressed
        self.assertEqual(c._kbd.events, [])
        c.click(0.25, 0.5)                          # monitor A still works
        self.assertIn((ui.EV_KEY, ui.BTN_LEFT, 1), dev.events)
        c._ptr = c._kbd = None
        c.close()


class TestGlide(unittest.TestCase):
    def test_path_properties(self):
        from steelhand.input import glide_path, _GLIDE_MAX_STEPS
        for a, b in (((0.5, 0.5), (0.9, 0.1)), ((0, 0), (1, 1)), ((0.3, 0.3), (0.31, 0.3)),
                     ((0.8, 0.2), (0.1, 0.9))):
            p = glide_path(a, b)
            self.assertEqual(p[-1][:2], b)                                 # exact endpoint
            d = [math.hypot(x - a[0], y - a[1]) for x, y, _ in p]
            proj = [((x - a[0]) * (b[0] - a[0]) + (y - a[1]) * (b[1] - a[1])) for x, y, _ in p]
            self.assertEqual(proj, sorted(proj))                           # monotonic progress
            ts = [t for _x, _y, t in p]
            self.assertEqual(ts, sorted(ts))
            self.assertTrue(2 <= len(p) <= _GLIDE_MAX_STEPS)
            self.assertTrue(all(0 <= x <= 1 and 0 <= y <= 1 for x, y, _ in p))
            self.assertTrue(d)
        short = glide_path((0.3, 0.3), (0.31, 0.3))[-1][2]
        long_ = glide_path((0, 0), (1, 1))[-1][2]
        self.assertTrue(0.11 <= short <= 0.2, short)
        self.assertTrue(0.4 <= long_ <= 0.46, long_)
        fast = glide_path((0, 0), (1, 1), speed=3.0)[-1][2]
        self.assertAlmostEqual(fast, long_ / 3, delta=0.01)
        self.assertEqual(glide_path((0.2, 0.2), (0.2, 0.2)), [(0.2, 0.2, 0.0)])

    def test_controller_glide_and_instant(self):
        c = InputController(backend="uinput", position_provider=None)   # real position unknown
        c._backend = "uinput"
        dev = FakeDev()
        c._ptr = dev
        c._calibration = lambda: None
        t0 = time.monotonic()
        c.move(0.95, 0.9)                          # first move: from the centre
        dt = time.monotonic() - t0
        xs = [v for ty, code, v in dev.events if code == ui.ABS_X]
        self.assertGreater(len(xs), 20)
        self.assertEqual(xs[-1], int(round(0.95 * 65536)))
        self.assertTrue(abs(xs[0] - 32768) < 2000)  # starts near the centre, no jump
        self.assertTrue(0.15 < dt < 0.6, dt)
        dev.events.clear()
        c.move(0.1, 0.1, instant=True)
        self.assertEqual(len(dev.events), 2)
        dev.events.clear()
        with mock.patch.dict(os.environ, {"STEELHAND_POINTER_INSTANT": "1"}):
            c.move(0.5, 0.5)
        self.assertEqual(len(dev.events), 2)
        self.assertEqual(c.position(), (0.5, 0.5))
        c._ptr = None
        c.close()


class TestCalibrationInfo(unittest.TestCase):
    def test_info_without_file(self):
        with tempfile.TemporaryDirectory() as d:
            info = cal.calibration_info(os.path.join(d, "none.json"))
        self.assertFalse(info["active"])
        self.assertFalse(info["present"])
        json.dumps(info)


if __name__ == "__main__":
    unittest.main()
