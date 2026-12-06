#!/usr/bin/env python3
"""LIVE end-to-end test of the real server (bin/steel-hand over stdio, real backends, real
on-screen indicator) against the GTK harness window.  Injects REAL input: opt-in only.

    STEELHAND_LIVE=1 python3 -m unittest tests.test_server_live -v

Uses a temporary kill-switch file (STEELHAND_STOP_FILE), never ~/.config/steel-hand/STOP.
Every pointer target lies on the fullscreen harness; a second virtual pointer plays the human.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tests.test_input_live import Harness, NotActive  # noqa: E402

LIVE = os.environ.get("STEELHAND_LIVE") == "1" or __name__ == "__main__"
RESULTS: dict = {}
ORANGE = (255, 122, 26)
RED = (229, 72, 77)


class Server:
    def __init__(self, env):
        self.p = subprocess.Popen([os.path.join(ROOT, "bin", "steel-hand")], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
        self.q = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.n = 0

    def _read(self):
        for line in self.p.stdout:
            self.q.put(json.loads(line))
        self.q.put(None)

    def rpc(self, method, params=None, timeout=60):
        self.n += 1
        msg = {"jsonrpc": "2.0", "id": self.n, "method": method}
        if params is not None:
            msg["params"] = params
        self.p.stdin.write((json.dumps(msg) + "\n").encode())
        self.p.stdin.flush()
        return self.q.get(timeout=timeout)

    def comp(self, **a):
        t0 = time.monotonic()
        r = self.rpc("tools/call", {"name": "computer", "arguments": a})["result"]
        r["_s"] = time.monotonic() - t0
        return r

    def write(self, msg):
        self.p.stdin.write((json.dumps(msg) + "\n").encode())
        self.p.stdin.flush()

    def send_request(self, method, params=None):
        """Send without waiting; -> the request id."""
        self.n += 1
        msg = {"jsonrpc": "2.0", "id": self.n, "method": method}
        if params is not None:
            msg["params"] = params
        self.write(msg)
        return self.n

    def wait_id(self, rid, timeout=60):
        stash = getattr(self, "stash", [])
        for m in stash:
            if m.get("id") == rid:
                stash.remove(m)
                return m
        end = time.monotonic() + timeout
        while True:
            m = self.q.get(timeout=max(0.01, end - time.monotonic()))
            if m is None:
                raise AssertionError("server exited")
            if m.get("id") == rid:
                return m
            stash.append(m)
            self.stash = stash

    def close(self):
        try:
            self.p.stdin.close()
            self.p.wait(10)
        except Exception:  # noqa: BLE001
            self.p.kill()
            self.p.wait(5)
        self.p.stdout.close()


def text(r):
    return "\n".join(c["text"] for c in r["content"] if c["type"] == "text")


def images(r):
    import base64
    return [base64.b64decode(c["data"]) for c in r["content"] if c["type"] == "image"]


def pixbuf(data):
    import gi
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf
    ld = GdkPixbuf.PixbufLoader()
    ld.write(data)
    ld.close()
    return ld.get_pixbuf()


def count_color(pb, rgb, region=None, tol=40):
    """Pixels within tol of rgb in region (x0, y0, x1, y1)."""
    W, H, n, rs = pb.get_width(), pb.get_height(), pb.get_n_channels(), pb.get_rowstride()
    px = pb.get_pixels()
    x0, y0, x1, y1 = region or (0, 0, W, H)
    hits = 0
    for y in range(y0, y1):
        row = y * rs
        for x in range(x0, x1, 2):
            o = row + x * n
            if all(abs(px[o + i] - rgb[i]) <= tol for i in range(3)):
                hits += 1
    return hits


def capture_direct():
    """A capture the server does not know about (the indicator stays visible)."""
    from steelhand import screen
    data, _m, _w, _h = screen.screenshot(1568, fmt="png")
    return pixbuf(data)


@unittest.skipUnless(LIVE, "live server test: set STEELHAND_LIVE=1 (injects real input!)")
class TestServerLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from steelhand import uinput as ui
        cls.ui = ui
        cls.tmp = tempfile.mkdtemp(prefix="steelhand-srv-live-")
        cls.stop = os.path.join(cls.tmp, "STOP")
        env = dict(os.environ, STEELHAND_STOP_FILE=cls.stop)
        for k in ("STEELHAND_DISABLED", "STEELHAND_FAKE_BACKENDS", "STEELHAND_INDICATOR",
                  "STEELHAND_AUTO_SCREENSHOT", "STEELHAND_POINTER_INSTANT"):
            env.pop(k, None)
        cls.h = Harness(timeout=240)
        cls.srv = cls.human = None
        try:
            cls.st = cls.h.wait_ready()
            cls.srv = Server(env)
            cls.srv.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                       "clientInfo": {"name": "live", "version": "1"}})
            r = cls.srv.comp(action="screenshot")
            m = re.search(r"Screenshot (\d+)x(\d+)", text(r))
            cls.W, cls.H = int(m.group(1)), int(m.group(2))
            cls.human = ui.create_pointer(settle=0.6)     # "the human's mouse"
            cls.h.cmd("focus-text")
            from steelhand import indicator as ind
            # GNOME Wayland & co: a desktop notification instead of the overlay (no border, no
            # on-screen Stop button with a hit-box), so the overlay checks below do not apply
            cls.overlay = ind.backend_info().get("backend") in ("wayland-layer-shell", "x11-overlay")
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        for name in ("srv", "human", "h"):
            o = getattr(cls, name, None)
            if o is not None:
                try:
                    o.close()
                except Exception:  # noqa: BLE001
                    pass
        shutil.rmtree(cls.tmp, ignore_errors=True)
        print("\nSERVER LIVE RESULTS:\n" + json.dumps(RESULTS, indent=1, ensure_ascii=False))

    # helpers
    def hx(self, x, y):
        """Screenshot px -> harness logical px (fullscreen harness)."""
        return (x + 0.5) / self.W * self.st["width"], (y + 0.5) / self.H * self.st["height"]

    def human_to(self, x, y):
        ax, ay = int((x + 0.5) / self.W * 65536), int((y + 0.5) / self.H * 65536)
        self.human.emit([(self.ui.EV_ABS, self.ui.ABS_X, ax), (self.ui.EV_ABS, self.ui.ABS_Y, ay)])

    def stop_box(self):
        """The Stop button's screenshot-pixel box, as the SERVER reports it when refusing a click there."""
        from steelhand import indicator as ind
        fd = os.open(os.devnull, os.O_WRONLY)
        try:
            ctl = ind.Controller(out_fd=fd)
            w, h = self.st["width"], self.st["height"]          # fullscreen harness = the output
            area = (0, 0, w, h)
            if os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
                # X11: the banner sits inside the work area (below a top panel's strut)
                import gi
                gi.require_version("Gdk", "3.0")
                from gi.repository import Gdk
                d = Gdk.Display.open(os.environ["DISPLAY"])
                if d is not None:
                    wa = d.get_monitor(0).get_workarea()
                    area = ind.banner_area(area, (wa.x, wa.y, wa.width, wa.height))
            lay = ctl.measure_banner(ind.TextEngine(), area[2])
            nb = ind.to_norm(ind.hitbox_rect(area, lay, ind.position()), (0, 0, w, h))
        finally:
            os.close(fd)
        cx, cy = int((nb[0] + nb[2]) / 2 * self.W), int((nb[1] + nb[3]) / 2 * self.H)
        r = self.srv.comp(action="left_click", coordinate=[cx, cy], screenshot=False)
        self.assertTrue(r["isError"], "the click on the Stop button was NOT refused: " + text(r))
        m = re.search(r"region \[(\d+), (\d+), (\d+), (\d+)\]", text(r))
        return tuple(map(int, m.groups()))

    def act(self, **a):
        self.h.require_active()
        r = self.srv.comp(**a)
        self.assertFalse(r["isError"], text(r))
        return r

    def test_01_real_position_through_server(self):
        self.act(action="mouse_move", coordinate=[1100, 200], screenshot=False)       # A
        time.sleep(0.3)
        B = (1400, 500)
        for _ in range(3):
            self.human_to(*B)
            time.sleep(0.05)
        time.sleep(0.3)
        t = self.h.mark()
        self.act(action="mouse_move", coordinate=[1000, 600], screenshot=False)       # C
        time.sleep(0.1)
        mot = self.h.events(t, "motion")
        bx, by = self.hx(*B)
        ax, ay = self.hx(1100, 200)
        r = {"first_sample_px_from_B": round(max(abs(mot[0]["x"] - bx), abs(mot[0]["y"] - by)), 2),
             "closest_px_to_A": round(min(max(abs(e["x"] - ax), abs(e["y"] - ay)) for e in mot), 1)}
        # cursor_position reports the REAL position after the human moves again
        self.human_to(300, 300)
        time.sleep(0.2)
        r["cursor_position"] = text(self.srv.comp(action="cursor_position"))
        RESULTS["real_position_server"] = r
        self.assertLess(r["first_sample_px_from_B"], 4, r)
        self.assertGreater(r["closest_px_to_A"], 50, r)
        m = re.search(r"Cursor at \((\d+), (\d+)\)", r["cursor_position"])
        self.assertTrue(m and abs(int(m.group(1)) - 300) <= 1 and abs(int(m.group(2)) - 300) <= 1, r)

    def test_02_latency_and_clean_screenshots(self):
        if not self.overlay:
            self.skipTest("the indicator here is a desktop notification, not the overlay")
        lat = {"click_with_screenshot": [], "click_no_screenshot": [], "type_50_chars": [],
               "key_combo": []}
        dirty = []
        pts = [(1000, 300), (1200, 350), (1100, 450), (1300, 250), (1050, 520), (1250, 480)]
        for i, (x, y) in enumerate(pts):
            r = self.act(action="left_click", coordinate=[x, y])
            lat["click_with_screenshot"].append(r["_s"])
            pb = pixbuf(images(r)[0])
            edge = (count_color(pb, ORANGE, (0, 0, self.W, 12)) + count_color(pb, ORANGE, (0, 0, 12, self.H))
                    + count_color(pb, ORANGE, (self.W - 12, 0, self.W, self.H)))
            dirty.append(edge)
        for x, y in pts:
            r = self.act(action="left_click", coordinate=[x, y + 40], screenshot=False)
            lat["click_no_screenshot"].append(r["_s"])
        lat["click_no_screenshot_isolated"] = []          # no separation wait: > 0.55 s since the last click
        for x, y in pts[:4]:
            time.sleep(0.8)
            r = self.act(action="left_click", coordinate=[x + 30, y + 80], screenshot=False)
            lat["click_no_screenshot_isolated"].append(r["_s"])
        self.h.cmd("clear")
        self.h.cmd("focus-text")
        time.sleep(0.2)
        for _ in range(4):
            r = self.act(action="type", text="The quick brown fox jumps over the lazy dog 12345", screenshot=False)
            lat["type_50_chars"].append(r["_s"])
        for _ in range(6):
            r = self.act(action="key", text="ctrl+a", screenshot=False)
            lat["key_combo"].append(r["_s"])
        # the indicator IS on screen (direct capture), but never in the server's screenshots
        vis = capture_direct()
        shown = count_color(vis, ORANGE, (0, 0, self.W, 120))   # border + banner (X11: below a top panel)
        RESULTS["latency_s"] = {k: {"median": round(statistics.median(v), 3), "max": round(max(v), 3), "n": len(v)}
                                for k, v in lat.items()}
        RESULTS["screenshots"] = {"orange_edge_pixels_in_server_shots": dirty,
                                  "orange_top_pixels_direct_capture": shown}
        self.assertTrue(all(d == 0 for d in dirty), dirty)
        self.assertGreater(shown, 50)                     # sanity: the check can see the indicator
        self.assertLess(max(lat["click_no_screenshot"]), 1.0, lat)

    def test_03_stop_button_click_interrupts_typing(self):
        """The 'human' clicks the indicator's real Stop button with their own mouse mid-type."""
        if not self.overlay:
            self.skipTest("the indicator here is a desktop notification, not the overlay")
        x0, y0, x1, y1 = self.stop_box()
        bx, by = (x0 + x1) / 2, (y0 + y1) / 2
        # the human's pointer starts away from the banner (an earlier run left it on Stop: on KWin 5.27
        # no key stroke starts while it rests there)
        self.human_to(bx, min(self.H - 1, by + 300))
        self.h.cmd("clear")
        self.h.cmd("focus-text")
        time.sleep(0.3)
        self.h.require_active()
        stamp = {}

        def human_clicks_stop():
            time.sleep(0.6)
            self.human_to(bx, by)
            time.sleep(0.08)
            stamp["t"] = time.monotonic()
            self.human.emit([(self.ui.EV_KEY, self.ui.BTN_LEFT, 1)])
            time.sleep(0.05)
            self.human.emit([(self.ui.EV_KEY, self.ui.BTN_LEFT, 0)])
        th = threading.Thread(target=human_clicks_stop)
        th.start()
        t0 = time.monotonic()
        r = self.srv.comp(action="type", text="stopme" * 300, screenshot=False)
        t_ret = time.monotonic()
        th.join()
        time.sleep(0.4)
        got = self.h.text()
        keys = self.h.events(t0, "key")
        bal = {}
        for k in keys:
            bal[k["keyval"]] = bal.get(k["keyval"], 0) + (1 if k["type"] == "press" else -1)
        last_key = max(k["t"] for k in keys)
        n = re.search(r"after typing (\d+) of (\d+)", text(r))
        banner = capture_direct()
        res = {"isError": r["isError"], "message": text(r)[:160],
               "reported_typed": int(n.group(1)) if n else None, "harness_chars": len(got),
               "server_returned_after_click_s": round(t_ret - stamp["t"], 3),
               "last_key_after_click_s": round(last_key - stamp["t"], 3),
               "unbalanced": {k: v for k, v in bal.items() if v},
               "stop_file_created": os.path.exists(self.stop),
               "red_banner_pixels": count_color(banner, RED, (0, 0, self.W, 60)),
               "next_action_refused": self.srv.comp(action="key", text="a", screenshot=False)["isError"]}
        os.remove(self.stop)                                  # resume (as the human could)
        time.sleep(1.5)
        res["after_resume_ok"] = not self.srv.comp(action="key", text="End", screenshot=False)["isError"]
        RESULTS["stop_button"] = res
        self.assertTrue(res["isError"])
        self.assertEqual(res["reported_typed"], res["harness_chars"], res)
        self.assertLess(res["server_returned_after_click_s"], 0.15, res)
        self.assertLess(res["last_key_after_click_s"], 0.1, res)
        self.assertEqual(res["unbalanced"], {})
        self.assertTrue(res["stop_file_created"])
        self.assertGreater(res["red_banner_pixels"], 50)
        self.assertTrue(res["next_action_refused"])
        self.assertTrue(res["after_resume_ok"])

    def test_05_client_cancel_interrupts_typing_and_ping_is_answered_meanwhile(self):
        self.h.cmd("clear")
        self.h.cmd("focus-text")
        time.sleep(0.3)
        self.h.require_active()
        t0 = time.monotonic()
        rid = self.srv.send_request("tools/call", {"name": "computer", "arguments": {
            "action": "type", "text": "cancelme" * 200, "screenshot": False}})
        time.sleep(0.7)
        t_cancel = time.monotonic()
        self.srv.write({"jsonrpc": "2.0", "method": "notifications/cancelled",
                        "params": {"requestId": rid, "reason": "live test"}})
        r = self.srv.wait_id(rid)["result"]
        t_ret = time.monotonic()
        time.sleep(0.4)
        got = self.h.text()
        keys = self.h.events(t0, "key")
        bal = {}
        for k in keys:
            bal[k["keyval"]] = bal.get(k["keyval"], 0) + (1 if k["type"] == "press" else -1)
        n = re.search(r"after typing (\d+) of (\d+)", text(r))
        res = {"isError": r["isError"], "message": text(r)[:160],
               "returned_after_cancel_s": round(t_ret - t_cancel, 3),
               "last_key_after_cancel_s": round(max(k["t"] for k in keys) - t_cancel, 3),
               "reported_typed": int(n.group(1)) if n else None, "harness_chars": len(got),
               "unbalanced": {k: v for k, v in bal.items() if v}}
        # not a kill switch: the next action works
        res["next_action_ok"] = not self.srv.comp(action="key", text="End", screenshot=False)["isError"]
        # ping while a long wait runs
        wid = self.srv.send_request("tools/call", {"name": "computer", "arguments": {
            "action": "wait", "duration": 2.0, "screenshot": False}})
        time.sleep(0.3)
        tp = time.monotonic()
        pid = self.srv.send_request("ping")
        pong = self.srv.wait_id(pid, timeout=5)
        res["ping_latency_s"] = round(time.monotonic() - tp, 3)
        w = self.srv.wait_id(wid)
        res["wait_ok_after_ping"] = not w["result"]["isError"]
        res["wait_returned_after_ping_s"] = round(time.monotonic() - tp, 2)
        RESULTS["client_cancel"] = res
        self.assertEqual(pong.get("result"), {})
        self.assertTrue(res["isError"], res)
        self.assertIn("Cancelled by client", res["message"])
        self.assertLess(res["returned_after_cancel_s"], 0.15, res)
        self.assertLess(res["last_key_after_cancel_s"], 0.15, res)
        self.assertEqual(res["unbalanced"], {}, res)
        self.assertEqual(res["reported_typed"], res["harness_chars"], res)
        self.assertTrue(res["next_action_ok"])
        self.assertLess(res["ping_latency_s"], 0.1, res)
        self.assertTrue(res["wait_ok_after_ping"])
        self.assertGreater(res["wait_returned_after_ping_s"], 1.0, res)
        self.assertFalse(os.path.exists(self.stop))

    def test_04_drag_never_crosses_stop_button(self):
        if not self.overlay:
            self.skipTest("the indicator here is a desktop notification, not the overlay")
        x0, y0, x1, y1 = self.stop_box()
        y = (y0 + y1) // 2
        t = self.h.mark()
        self.act(action="left_click_drag", start_coordinate=[x0 - 60, y], coordinate=[x1 + 60, y],
                 screenshot=False)
        time.sleep(0.2)
        mot = [e for e in self.h.events(t, "motion") if "b1" in e["state"]]
        hx0, hy0 = self.hx(x0, y0)
        hx1, hy1 = self.hx(x1, y1)
        inside = [e for e in mot if hx0 <= e["x"] <= hx1 and hy0 <= e["y"] <= hy1]
        btn = self.h.events(t, "button")
        RESULTS["drag_around_stop"] = {"pressed_motions": len(mot), "inside_stop_box": len(inside),
                                       "max_y_px": round(max(e["y"] for e in mot), 1),
                                       "buttons": [b["type"] for b in btn], "stop_file": os.path.exists(self.stop)}
        self.assertGreater(len(mot), 5)
        self.assertEqual(inside, [])
        self.assertFalse(os.path.exists(self.stop))


if __name__ == "__main__":
    unittest.main(verbosity=2)
