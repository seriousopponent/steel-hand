#!/usr/bin/env python3
"""LIVE, on the REAL multi-monitor desktop: the MCP server's pointer path end to end.

    STEELHAND_LIVE=1 STEELHAND_HOST_MULTI=1 python3 -m unittest tests.test_multi_monitor_live -v

Needs >= 2 monitors, /dev/uinput and a Wayland or X11 session.  It covers EVERY monitor with a dark
fullscreen window of its own (tests/multi_monitor_targets.py) that records the pointer events it
receives; all pointer actions target those windows only, and a press is only sent to a point after a
plain move there was observed in the expected window (so presses can never reach the user's
windows).  No keys are sent.  The calibration is written to a scratch XDG_CONFIG_HOME (never the
user's ~/.config/steel-hand), the kill-switch file is a scratch file too.

Checks:
  1. STEELHAND_AUTO_CALIBRATE=0, layout not calibrated: pointer actions are refused (nothing moves),
     screenshots keep working;
  2. default: the first pointer action calibrates automatically (child process), then lands within
     2 px (screenshot image pixels) on every monitor, also when it has to cross to another
     monitor; cursor_position, clicks and a drag across monitors (press on one, release on the
     other) land within 2 px."""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tests.test_server_live import Server, text  # noqa: E402

LIVE = os.environ.get("STEELHAND_LIVE") == "1" and os.environ.get("STEELHAND_HOST_MULTI") == "1"
TOL_PX = 2.0
RESULTS: dict = {}


def _skip():
    if not LIVE:
        return "real-desktop multi-monitor test: set STEELHAND_LIVE=1 and STEELHAND_HOST_MULTI=1"
    from steelhand import env
    if len(env.monitors()) < 2:
        return "needs at least two monitors"
    if not os.access("/dev/uinput", os.W_OK):
        return "/dev/uinput not writable"
    return None


class Targets:
    popup = False          # X11 tiling WMs (i3) put every new window on the focused output

    def __init__(self):
        self.p = subprocess.Popen([sys.executable, os.path.join(ROOT, "tests", "multi_monitor_targets.py"),
                                   "--max-seconds", "400"] + (["--popup"] if Targets.popup else []),
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, start_new_session=True)
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        m = self.wait(lambda e: e["t"] == "ready", 15)
        if m is None:
            self.close()
            raise unittest.SkipTest("target windows did not become fullscreen on every monitor")
        self.mons = m["monitors"]
        if m.get("placed") != list(range(len(self.mons))) and not Targets.popup \
                and os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            self.close()
            Targets.popup = True
            self.__init__()
            return
        if m.get("placed") != list(range(len(self.mons))):
            self.close()
            raise unittest.SkipTest("the compositor did not put a target window on every monitor "
                                    f"(placed: {m.get('placed')})")

    def _read(self):
        for line in self.p.stdout:
            try:
                self.q.put(json.loads(line))
            except ValueError:
                pass

    def wait(self, pred, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                e = self.q.get(timeout=max(0.01, end - time.monotonic()))
            except queue.Empty:
                break
            if pred(e):
                return e
        return None

    def command(self, c):
        self.p.stdin.write(c + "\n")
        self.p.stdin.flush()
        if self.wait(lambda e: e["t"] == "ack" and e["cmd"] == c, 5) is None:
            raise AssertionError("target helper did not ack " + c)
        time.sleep(0.6)

    def drain(self):
        out = []
        while True:
            try:
                out.append(self.q.get_nowait())
            except queue.Empty:
                return out

    def close(self):
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            self.p.wait(5)
        except subprocess.TimeoutExpired:
            os.killpg(self.p.pid, 9)
            self.p.wait(5)


@unittest.skipIf(_skip(), _skip() or "")
class TestHostMultiMonitor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="steelhand-host-multi-")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True) if not os.environ.get("STEELHAND_KEEP_TMP") else None
        cls.cfg = os.path.join(cls.tmp, "config")
        cls.cal_file = os.path.join(cls.cfg, "steel-hand", "calibration.json")
        cls.real_cal = os.path.expanduser("~/.config/steel-hand/calibration.json")
        cls.real_before = cls._stat(cls.real_cal)
        cls.t = Targets()
        cls.addClassCleanup(cls.t.close)
        cls.srv = None

    @classmethod
    def tearDownClass(cls):
        if cls.srv is not None:
            cls.srv.close()
        RESULTS["real_calibration_file_untouched"] = cls._stat(cls.real_cal) == cls.real_before
        print("\nHOST MULTI-MONITOR RESULTS:\n" + json.dumps(RESULTS, indent=1, default=str))

    @staticmethod
    def _stat(p):
        try:
            st = os.stat(p)
            return (st.st_size, st.st_mtime_ns)
        except OSError:
            return None

    @classmethod
    def server(cls, **extra):
        if cls.srv is not None:
            cls.srv.close()
        env = dict(os.environ, XDG_CONFIG_HOME=cls.cfg, STEELHAND_STOP_FILE=os.path.join(cls.tmp, "STOP"),
                   STEELHAND_INDICATOR_POSITION="bottom", PYTHONDONTWRITEBYTECODE="1")
        for k in ("STEELHAND_DISABLED", "STEELHAND_FAKE_BACKENDS", "STEELHAND_POINTER_INSTANT",
                  "STEELHAND_INPUT_BACKEND", "STEELHAND_NO_CALIBRATION", "STEELHAND_AUTO_CALIBRATE"):
            env.pop(k, None)
        env.update(extra)
        cls.srv = Server(env)
        cls.srv.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                   "clientInfo": {"name": "host-multi", "version": "1"}})
        r = cls.call(action="screenshot")
        m = re.search(r"Screenshot (\d+)x(\d+)", text(r))
        assert m, text(r)[:300]
        cls.W, cls.H = int(m.group(1)), int(m.group(2))
        return cls.srv

    @classmethod
    def call(cls, timeout=120, **a):
        r = cls.srv.rpc("tools/call", {"name": "computer", "arguments": dict(a, screenshot=False)
                                       if a.get("action") != "screenshot" else a}, timeout=timeout)
        assert "error" not in r, r
        return r["result"]

    # -- geometry: screenshot image px <-> global logical (through the monitors' pixel rects)
    def pix_bbox(self):
        ms = self.t.mons
        x0 = min(m["pixel"][0] for m in ms)
        y0 = min(m["pixel"][1] for m in ms)
        return x0, y0, max(m["pixel"][0] + m["pixel"][2] for m in ms) - x0, \
            max(m["pixel"][1] + m["pixel"][3] for m in ms) - y0

    def shot_pt(self, k, fx, fy):
        """Screenshot-image pixel of fraction (fx, fy) of monitor k."""
        x0, y0, bw, bh = self.pix_bbox()
        px, py, pw, ph = self.t.mons[k]["pixel"]
        return (int((px - x0 + fx * pw) / bw * self.W), int((py - y0 + fy * ph) / bh * self.H))

    def logical_to_shot(self, k, gx, gy):
        x0, y0, bw, bh = self.pix_bbox()
        lx, ly, lw, lh = self.t.mons[k]["logical"]
        px, py, pw, ph = self.t.mons[k]["pixel"]
        X = px - x0 + (gx - lx) / lw * pw
        Y = py - y0 + (gy - ly) / lh * ph
        return X / bw * self.W, Y / bh * self.H

    def aim(self, sx, sy):
        """Where Steel Hand aims for screenshot pixel (sx, sy): its centre."""
        return sx + 0.5, sy + 0.5

    def err(self, k_expected, ev, sx, sy):
        if ev is None or ev["mon"] != k_expected:
            return None
        X, Y = self.logical_to_shot(ev["mon"], ev["gx"], ev["gy"])
        ax, ay = self.aim(sx, sy)
        return round(((X - ax) ** 2 + (Y - ay) ** 2) ** 0.5, 3)

    def last_motion(self, evs):
        m = [e for e in evs if e["t"] in ("motion", "enter")]
        return m[-1] if m else None

    def covered(self, sx, sy, evs, t_end):
        """X11: the target window stopped seeing the motion before the call ended while the X
        server's pointer is at the aim -- another window is above ours there (Plasma 5.27's KScreen
        OSD, 989x219 centred on the primary monitor, a few seconds after a monitor was added)."""
        if not os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            return False
        last = self.last_motion(evs)
        if last is not None and last["time"] > t_end - 0.02:
            return False
        from steelhand import xtest
        if not hasattr(type(self), "_xq"):
            type(self)._xq = xtest.XTest(None, require_xtest=False)
        p = self._xq.pointer_position()
        if p is None:
            return False
        x0, y0, bw, bh = self.pix_bbox()
        X, Y = (p[0] + 0.5 - x0) / bw * self.W, (p[1] + 0.5 - y0) / bh * self.H
        ax, ay = self.aim(sx, sy)
        return ((X - ax) ** 2 + (Y - ay) ** 2) ** 0.5 <= TOL_PX

    def observed_point(self, k, fractions):
        """First of ``fractions`` on monitor k where a plain move is observed in OUR window within
        TOL_PX (points covered by another window are skipped, recorded in RESULTS["covered"])."""
        for fx, fy in fractions:
            sx, sy = self.shot_pt(k, fx, fy)
            self.t.drain()
            self.call(action="mouse_move", coordinate=[sx, sy])
            t_end = time.monotonic()
            time.sleep(0.15)
            evs = self.t.drain()
            e = self.err(k, self.last_motion(evs), sx, sy)
            if e is not None and e <= TOL_PX:
                return sx, sy
            if not self.covered(sx, sy, evs, t_end):
                self.fail(f"pre-move not observed on monitor {k} ({e}); not clicking")
            RESULTS.setdefault("covered", []).append([self.t.mons[k]["name"], sx, sy])
        self.fail(f"every pre-move point on monitor {k} is covered by another window; not clicking")

    # -- tests
    def test_1_refused_without_calibration(self):
        self.assertFalse(os.path.exists(self.cal_file))
        self.server(STEELHAND_AUTO_CALIBRATE="0")
        self.t.drain()
        sx, sy = self.shot_pt(1, 0.5, 0.5)
        r = self.call(action="mouse_move", coordinate=[sx, sy])
        time.sleep(0.3)
        evs = self.t.drain()
        RESULTS["refused"] = {"isError": r.get("isError"), "text": text(r)[:300],
                              "events_during_call": len(evs)}
        self.assertTrue(r.get("isError"), text(r))
        self.assertIn("no pointer calibration", text(r))
        self.assertEqual([e for e in evs if e["t"] == "motion"], [])
        self.assertFalse(os.path.exists(self.cal_file))

    def test_2_auto_calibration_then_accurate(self):
        self.server()
        n = len(self.t.mons)
        # 1st pointer action: automatic calibration.  Our target windows are closed meanwhile (two
        # fullscreen windows per monitor would leave it to the compositor which one is on top) and
        # reopened after it; the move that follows the calibration is a plain motion (hover) on the
        # real desktop
        reuse = os.environ.get("STEELHAND_HOST_MULTI_CALIBRATION")
        if reuse:
            # re-check accuracy with a calibration an earlier run of this test made automatically
            # (no new calibration windows)
            os.makedirs(os.path.dirname(self.cal_file), exist_ok=True)
            shutil.copyfile(reuse, self.cal_file)
            RESULTS["auto_calibration"] = "reused " + reuse
        sx, sy = self.shot_pt(1, 0.5, 0.5)
        type(self).t.close()
        t0 = time.monotonic()
        r = self.call(action="mouse_move", coordinate=[sx, sy])
        RESULTS["first_call_s"] = round(time.monotonic() - t0, 2)
        type(self).t = Targets()          # fresh windows map on top again
        type(self).addClassCleanup(type(self).t.close)
        if os.path.exists(self.cal_file) and not reuse:
            with open(self.cal_file) as f:
                e = json.load(f)["layouts"][-1]
            RESULTS["auto_calibration"] = {k2: e.get(k2) for k2 in (
                "model", "auto", "max_residual_px", "crossings", "relative_gain", "unreachable")}
            RESULTS["auto_calibration"]["verify"] = {k2: (e.get("verify") or {}).get(k2) for k2 in (
                "max_error_px", "unobserved", "locator_max_error_px")}
        self.assertFalse(r.get("isError"), text(r))
        self.assertTrue(os.path.exists(self.cal_file))
        res = []
        first = False
        for fx, fy in ((0.5, 0.45), (0.25, 0.35), (0.8, 0.6), (0.6, 0.3)):
            for k in range(n):
                sx, sy = self.shot_pt(k, fx, fy)
                self.t.drain()
                t0 = time.monotonic()
                r = self.call(action="mouse_move", coordinate=[sx, sy])
                t_end = time.monotonic()
                dt = round(t_end - t0, 2)
                time.sleep(0.15)
                evs = self.t.drain()
                ev = self.last_motion(evs)
                rec = {"mon": self.t.mons[k]["name"], "shot": [sx, sy], "s": dt, "isError": r.get("isError"),
                       "error_px": self.err(k, ev, sx, sy)}
                if not r.get("isError") and (rec["error_px"] is None or rec["error_px"] > TOL_PX) \
                        and self.covered(sx, sy, evs, t_end):
                    rec["covered"] = True         # X server pointer at the aim, our window under another
                    res.append(rec)
                    continue
                if r.get("isError"):
                    rec["text"] = text(r)[:400]
                res.append(rec)
                if first:
                    RESULTS["first_call_s"] = dt
                    first = False
                    if os.path.exists(self.cal_file):
                        with open(self.cal_file) as f:
                            st = json.load(f)
                        e = st["layouts"][-1]
                        RESULTS["auto_calibration"] = {k2: e.get(k2) for k2 in (
                            "model", "auto", "max_residual_px", "crossings", "relative_gain")}
                        RESULTS["auto_calibration"]["verify_max_error_px"] = (e.get("verify") or {}).get("max_error_px")
                self.assertFalse(r.get("isError"), text(r))
                self.assertIsNotNone(rec["error_px"], rec)
                self.assertLessEqual(rec["error_px"], TOL_PX, rec)
        RESULTS["moves"] = res
        for k in range(n):        # a covered point is no evidence: most points must be observed
            seen = [x for x in res if x["mon"] == self.t.mons[k]["name"] and not x.get("covered")]
            self.assertGreaterEqual(len(seen), 2, res)
        self.assertTrue(os.path.exists(self.cal_file))
        # cursor_position reports where the pointer is (screenshot px)
        r = self.call(action="cursor_position")
        m = re.search(r"\((\d+),\s*(\d+)\)", text(r)) or re.search(r"(\d+)\D+(\d+)", text(r))
        RESULTS["cursor_position"] = {"text": text(r)[:200], "last_target": res[-1]["shot"]}
        self.assertTrue(m, text(r))
        self.assertLessEqual(abs(int(m.group(1)) - res[-1]["shot"][0]), 2)
        self.assertLessEqual(abs(int(m.group(2)) - res[-1]["shot"][1]), 2)

    def test_3_clicks_and_cross_monitor_drag(self):
        if self.srv is None or not os.path.exists(self.cal_file):
            self.skipTest("needs test_2")
        clicks = []
        alt = ((0.4, 0.55), (0.85, 0.15), (0.15, 0.85))
        for k in range(len(self.t.mons)):
            # a press only where a plain move was just observed in OUR window on the expected monitor
            sx, sy = self.observed_point(k, alt)
            r = self.call(action="left_click", coordinate=[sx, sy])
            time.sleep(0.2)
            evs = self.t.drain()
            press = next((x for x in evs if x["t"] == "press"), None)
            clicks.append({"mon": self.t.mons[k]["name"], "isError": r.get("isError"),
                           "press_error_px": self.err(k, press, sx, sy)})
            self.assertFalse(r.get("isError"), text(r))
            self.assertIsNotNone(clicks[-1]["press_error_px"], clicks[-1])
            self.assertLessEqual(clicks[-1]["press_error_px"], TOL_PX)
        RESULTS["clicks"] = clicks
        # drag: press on monitor 0, release on monitor 1 (implicit grab: the release is reported
        # by the window that got the press, in its own coordinates -> global)
        a = self.observed_point(0, ((0.6, 0.5), (0.8, 0.85), (0.6, 0.15)))
        b = self.observed_point(1, ((0.4, 0.5), (0.2, 0.85), (0.4, 0.15)))
        self.t.drain()
        r = self.call(action="left_click_drag", start_coordinate=list(a), coordinate=list(b))
        time.sleep(0.3)
        evs = self.t.drain()
        press = next((x for x in evs if x["t"] == "press"), None)
        rel = next((x for x in evs if x["t"] == "release"), None)
        drag = {"isError": r.get("isError"), "text": text(r)[:300],
                "press_error_px": self.err(0, press, *a)}
        if rel is not None:
            # the release went to the grabbing window (monitor 0) but its global position is exact
            X, Y = self.logical_to_shot(1, rel["gx"], rel["gy"])
            ax, ay = self.aim(*b)
            drag["release_error_px"] = round(((X - ax) ** 2 + (Y - ay) ** 2) ** 0.5, 3)
            drag["release_window"] = self.t.mons[rel["mon"]]["name"]
        RESULTS["drag"] = drag
        self.assertFalse(r.get("isError"), text(r))
        self.assertLessEqual(drag["press_error_px"], TOL_PX, drag)
        self.assertIn("release_error_px", drag)
        self.assertLessEqual(drag["release_error_px"], TOL_PX, drag)


if __name__ == "__main__":
    unittest.main(verbosity=2)
