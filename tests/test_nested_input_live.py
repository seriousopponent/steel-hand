#!/usr/bin/env python3
"""LIVE: Steel Hand's REAL input path into real compositors running nested and FULLSCREEN on the
host output:  MCP stdio server (in the nested session's environment) -> /dev/uinput -> host COSMIC
-> nested compositor (sway / labwc / Wayfire / KWin / gnome-shell ...) -> GTK or Qt client.
TestMultiOutput_*: a nested compositor with TWO outputs, WL-1 fullscreen on the host (see
_MultiOutputInput for what real input can and cannot verify there).

    STEELHAND_LIVE=1 STEELHAND_NESTED_INPUT=1 python3 -m unittest tests.test_nested_input_live -v
    STEELHAND_NESTED_KINDS=sway,labwc   (subset)

This TAKES OVER THE SCREEN for a few seconds per class (the nested compositor's window is made
fullscreen on the host) and injects real keyboard / mouse events.

Safety:
  * before EVERY input action the nested compositor's host window must be focused and fullscreen
    on the host (COSMIC toplevel state), the HOST pointer must be on the host monitor that shows
    that window (COSMIC maps the absolute uinput device onto the pointer's monitor: anywhere else
    the events would reach the user's real desktop), AND the test client must be the active window
    inside the nested session; otherwise the class stops with a "DISTURBED" result (never a product failure)
    and no further input is sent;
  * every compositor runs under a `timeout` watchdog (it and its host window die after
    max_seconds whatever happens), fullscreen is left and the compositor closed in class cleanups;
  * only keys the host does not act on are sent (no super / alt+tab / ctrl+alt+...);
  * the host clipboard text is saved first and restored if it changed; the kill-switch file is a
    temp file (STEELHAND_STOP_FILE), never ~/.config/steel-hand/STOP.
"""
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

from tests import nested_compositors as nc  # noqa: E402
from tests.test_input_live import Harness, NotActive  # noqa: E402
from tests.test_qt_live import EMOJI, PUNCT, TURKISH, QtLiveTests, qt_status  # noqa: E402
from tests.test_server_live import Server, images, pixbuf, text  # noqa: E402

LIVE = os.environ.get("STEELHAND_LIVE") == "1" and os.environ.get("STEELHAND_NESTED_INPUT") == "1"
WANT = [k for k in (os.environ.get("STEELHAND_NESTED_KINDS") or "sway,labwc,wayfire,kwin,gnome-shell,mutter,weston").split(",") if k]
BIN = {"sway": "sway", "labwc": "labwc", "wayfire": "wayfire", "weston": "weston", "kwin": "kwin_wayland", "mutter": "mutter",
       "gnome-shell": "gnome-shell"}
MAX_SECONDS = int(os.environ.get("STEELHAND_NESTED_MAX_S", "240"))   # watchdog per compositor
RESULTS: dict = {}
ORANGE = (255, 122, 26)


class Disturbed(NotActive):
    """The session left the state the test needs (focus / fullscreen lost): not a product failure."""


def _skip_reason(kind):
    if not LIVE:
        return "nested INPUT test: set STEELHAND_LIVE=1 and STEELHAND_NESTED_INPUT=1 (takes over the screen)"
    if not nc.available():
        return "test prefix %s missing" % nc.PREFIX
    if kind not in WANT:
        return "not in STEELHAND_NESTED_KINDS"
    if not os.path.exists(os.path.join(nc.PREFIX, "usr", "bin", BIN[kind])):
        return "%s not in the test prefix" % BIN[kind]
    if not nc.host_wayland():
        return "no host Wayland session"
    try:
        nc.host_toplevels()
    except Exception as e:  # noqa: BLE001
        return "cannot watch host focus/fullscreen (needs COSMIC): %s" % e
    if not os.access("/dev/uinput", os.W_OK):
        return "/dev/uinput not writable"
    return None


# ------------------------------------------------------------------ host clipboard
def _host_clip_get():
    from steelhand import clipboard
    try:
        return clipboard.get_text()
    except Exception:  # noqa: BLE001
        return None


def _host_pointer_output():
    """Name of the HOST output the host pointer is on (COSMIC cursor query), or None."""
    from steelhand import _wl
    try:
        loc = _wl.CursorLocator()
    except Exception:  # noqa: BLE001
        return None
    try:
        d = loc.query_detail()
        return d["output"] if d else None
    finally:
        loc.close()


def _pointer_on_window(hw) -> tuple[bool, str]:
    """(True, "") only while the HOST pointer is on the host monitor that shows the nested window.
    COSMIC maps Steel Hand's absolute uinput device onto the monitor the host pointer is on: with the
    pointer on another monitor, clicks / glides would land on the user's real desktop there.
    Unknown (no cursor query, no output_enter) counts as "not safe"."""
    win = nc.host_toplevel_outputs(hw.ident)
    if not win or len(win) != 1:
        return False, "cannot tell which single host monitor shows the nested window (%r)" % (win,)
    ptr = _host_pointer_output()
    if ptr != win[0]:
        return False, "the host pointer is on host monitor %r, not on %r where the nested window is" % (ptr, win[0])
    return True, ""


# ------------------------------------------------------------------ one fullscreen session
class Session:
    """A nested compositor, fullscreen on the host, plus the host-side input guard."""

    def __init__(self, kind, tmp, config=None):
        self.kind, self.tmp = kind, tmp
        self.n = nc.Nested(kind, width=1280, height=800, logdir=os.path.join(tmp, "nested"),
                           max_seconds=MAX_SECONDS, config=config)
        self.hw = None
        self.disturbed = None
        self.host_clip = _host_clip_get()

    def start(self):
        x_mon = None
        if self.kind in ("mutter", "gnome-shell"):
            # X11-nested backends keep the output size they start with, so it must equal the size
            # of the fullscreen window: the host MONITOR the window goes fullscreen on (COSMIC opens
            # it on the pointer's monitor), not the whole host X screen -- with two monitors that
            # spans both (6559x2000 here) and every pointer position inside the nested session was
            # off by the ratio (click / glide / drag failures)
            x_mon = _host_pointer_output()
            size = nc.host_x_monitor(x_mon) if x_mon else None
            if size is None:
                raise Disturbed("cannot tell the X size of the host monitor the pointer is on (%r)" % (x_mon,))
            self.n.width, self.n.height = size
        before = nc.host_toplevels()
        self.n.start()
        self.hw = nc.HostWindow(before)
        self.hw.activate()
        self.hw.fullscreen(True)
        time.sleep(1.0)
        ok, why = self.hw.ok_for_input()
        if not ok:
            raise Disturbed("nested window not focused+fullscreen after start: " + why)
        if x_mon is not None and nc.host_toplevel_outputs(self.hw.ident) != [x_mon]:
            raise Disturbed("nested output sized for host monitor %r but the window is fullscreen on %r"
                            % (x_mon, nc.host_toplevel_outputs(self.hw.ident)))
        ok, why = _pointer_on_window(self.hw)
        if not ok:
            raise Disturbed(why)

    def geometry(self) -> dict:
        """Diagnostics: nested output size vs the host monitor that shows the nested window."""
        return {"nested_size": [self.n.width, self.n.height],
                "window_outputs": nc.host_toplevel_outputs(self.hw.ident),
                "pointer_output": _host_pointer_output()}

    def guard(self):
        """Before every input action: focused + fullscreen on the host AND the host pointer on the
        host monitor of the nested window (else the absolute device would reach another monitor)."""
        if self.disturbed:
            raise Disturbed(self.disturbed)
        ok, why = self.hw.ok_for_input()
        if ok:
            ok, why = _pointer_on_window(self.hw)
        if not ok:
            self.disturbed = "DISTURBED: " + why
            raise Disturbed(self.disturbed)

    def server_env(self, **extra):
        e = self.n.env(STEELHAND_STOP_FILE=os.path.join(self.tmp, "STOP"),
                       STEELHAND_INDICATOR_POSITION="bottom", PYTHONDONTWRITEBYTECODE="1")
        for k in ("STEELHAND_DISABLED", "STEELHAND_FAKE_BACKENDS", "STEELHAND_INDICATOR", "STEELHAND_AUTO_SCREENSHOT",
                  "STEELHAND_POINTER_INSTANT", "STEELHAND_INPUT_BACKEND", "STEELHAND_SCREENSHOT_BACKEND",
                  "STEELHAND_SESSION_TYPE", "GDK_BACKEND"):
            e.pop(k, None)
        e.update(extra)
        return e

    def close(self):
        try:
            if self.hw is not None and self.hw.state():
                try:
                    self.hw.fullscreen(False, timeout=2)
                except Exception:  # noqa: BLE001
                    pass
        finally:
            self.n.stop()
            now = _host_clip_get()
            if self.host_clip is not None and now != self.host_clip:
                from steelhand import clipboard
                clipboard.set_text(self.host_clip)
                RESULTS.setdefault("host_clipboard", []).append("restored after %s" % self.kind)


# ------------------------------------------------------------------ Qt client
class _QtNested(QtLiveTests):
    """The whole Qt suite (tests/test_qt_live.py) with a native-Wayland Qt client INSIDE the nested
    compositor and Steel Hand running in the nested session's environment."""
    PLATFORM = "wayland"
    KIND = ""
    CONFIG_OPTS: dict = {}

    @classmethod
    def configure(cls, qt_platform, plugins):
        sess = Session(cls.KIND, cls.tmp, cls.CONFIG_OPTS)
        cls.sess = sess
        cls.addClassCleanup(sess.close)
        try:
            sess.start()
        except Disturbed as e:
            raise unittest.SkipTest("DISTURBED before start: %s" % e)
        app_env = sess.n.env(QT_QPA_PLATFORM="wayland")
        app_env.pop("DISPLAY", None)
        RESULTS.setdefault(cls.CONFIG, {})["host_window"] = sess.hw.state()
        RESULTS[cls.CONFIG]["geometry"] = sess.geometry()
        return {"app_env": app_env, "app_args": [], "server_env": sess.server_env()}

    @classmethod
    def setUpClass(cls):
        import tests.test_qt_live as tql
        tql.RESULTS = RESULTS          # one results dict
        super().setUpClass()

    def guard(self):
        try:
            self.sess.guard()
        except Disturbed as e:
            type(self).aborted = str(e)
            self.skipTest(str(e))      # a host-side disturbance is a skip, never a product failure
        super().guard()

    def setUp(self):
        # after a DISTURBED abort the remaining tests are skipped with that reason (inside the test
        # run: raising SkipTest from run() itself escapes unittest and kills the whole run)
        ab = type(self).aborted
        if ab and str(ab).startswith("DISTURBED"):
            self.skipTest(ab)
        super().setUp()

    def test_00_window_where_expected(self):
        """As in test_qt_live, but list_windows is only required where the compositor has a
        toplevel protocol (GNOME / KWin 5.27 have none: that is reported, not failed)."""
        wl = text(self.tool("list_windows"))
        if "not supported" not in wl:
            return super().test_00_window_where_expected()
        RESULTS[self.CONFIG]["list_windows"] = wl[:200]
        self.guard()
        from tests.test_qt_live import MAGENTA
        pb = pixbuf(images(self.tool("computer", action="screenshot"))[0])
        W, H, n, rs, px = pb.get_width(), pb.get_height(), pb.get_n_channels(), pb.get_rowstride(), pb.get_pixels()
        self.assertEqual((W, H), (self.W, self.H))
        bx = self.st["widgets"]["button"]
        want = self.shot_xy(bx, 0, 0) + self.shot_xy(bx, 1, 1)
        xs, ys = [], []
        for y in range(0, H, 2):
            for x in range(0, W, 2):
                o = y * rs + x * n
                if all(abs(px[o + i] - MAGENTA[i]) <= 45 for i in range(3)):
                    xs.append(x)
                    ys.append(y)
        self.assertGreater(len(xs), 50, "marker colour (the Click button) not found in the screenshot")
        bbox = (min(xs), min(ys), max(xs), max(ys))
        RESULTS[self.CONFIG]["button_bbox_shot"], RESULTS[self.CONFIG]["button_expected_shot"] = bbox, want
        for got, w in zip(bbox, want):
            self.assertLessEqual(abs(got - w), 8, (bbox, want))


# ------------------------------------------------------------------ GTK client
class _GtkNested:
    """Pointer + keyboard checks against tests/input_harness.py (GTK3, fullscreen) through MCP."""
    KIND = ""
    LAYOUT = None          # nested keymap; None = the compositor's default (US)
    SCALE = None           # nested output scale; None = 1
    CONFIG = ""

    @classmethod
    def setUpClass(cls):
        cls.res = RESULTS.setdefault(cls.CONFIG, {})
        cls.tmp = tempfile.mkdtemp(prefix="steelhand-nin-")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        opts = {"xkb_layout": cls.LAYOUT} if cls.LAYOUT else {}
        if cls.SCALE:
            opts["scale"] = cls.SCALE
        cls.sess = Session(cls.KIND, cls.tmp, opts)
        cls.addClassCleanup(cls.sess.close)
        try:
            cls.sess.start()
        except Disturbed as e:
            raise unittest.SkipTest("DISTURBED before start: %s" % e)
        cls.res["host_window"] = cls.sess.hw.state()
        cls.res["geometry"] = cls.sess.geometry()
        cls.h = Harness(timeout=MAX_SECONDS, env=cls.sess.n.env())
        cls.addClassCleanup(cls.h.close)
        st = cls.h.wait_ready(timeout=15)
        cls.st = st
        cls.srv = Server(cls.sess.server_env())
        cls.addClassCleanup(cls.srv.close)
        cls.srv.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                   "clientInfo": {"name": "nested-input", "version": "1"}})
        r = cls.srv.rpc("tools/call", {"name": "computer", "arguments": {"action": "screenshot"}})["result"]
        m = re.search(r"Screenshot (\d+)x(\d+)", text(r))
        cls.shot_ok = bool(m)
        cls.W, cls.H = (int(m.group(1)), int(m.group(2))) if m else (None, None)
        cls.res["screenshot"] = [cls.W, cls.H] if m else text(r)[:300]
        cls.res["harness"] = {k: st[k] for k in ("width", "height", "scale", "monitor", "backend")}
        cls.res["keymap"] = cls._keymap_info()

    @classmethod
    def _keymap_info(cls):
        code = ("import sys, json; sys.path.insert(0, %r)\nfrom steelhand import keymap\n"
                "i = keymap.keymap_info(); print(json.dumps({k: i.get(k) for k in "
                "('source', 'source_detail', 'layouts', 'mapped_chars')}))" % ROOT)
        r = subprocess.run([sys.executable, "-c", code], env=cls.sess.n.env(), capture_output=True, text=True,
                           timeout=60)
        try:
            return json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {"error": (r.stdout + r.stderr)[-300:]}

    # ---- helpers
    def guard(self):
        try:
            self.sess.guard()
            self.h.require_active()
        except NotActive as e:
            if not isinstance(e, Disturbed):
                self.sess.disturbed = "DISTURBED: test client lost focus inside the nested session (%s)" % e
            self.skipTest(self.sess.disturbed or str(e))

    def setUp(self):
        if self.sess.disturbed:
            self.skipTest(self.sess.disturbed)

    def tool(self, name, **args):
        r = self.srv.rpc("tools/call", {"name": name, "arguments": args}, timeout=120)
        if "error" in r:
            raise AssertionError("%s -> RPC error %r" % (name, r["error"]))
        return r["result"]

    def act(self, **a):
        self.guard()
        a.setdefault("screenshot", False)
        r = self.tool("computer", **a)
        self.assertFalse(r.get("isError"), "%s failed: %s" % (a, text(r)))
        return text(r)

    def need_pointer(self):
        if not self.shot_ok:
            self.skipTest("no screenshot backend in this nested session, so MCP has no coordinate space "
                          "(see the input-module pointer test instead)")

    def to_shot(self, x, y):
        """Harness logical px -> screenshot px."""
        return [int(round(x * self.W / self.st["width"])), int(round(y * self.H / self.st["height"]))]

    def to_log(self, px, py):
        return (px + 0.5) * self.st["width"] / self.W, (py + 0.5) * self.st["height"] / self.H

    def in_panel(self, x, y, pad=12):
        r = self.st["widgets"]["panel"]
        return r["x"] - pad <= x <= r["x"] + r["w"] + pad and r["y"] - pad <= y <= r["y"] + r["h"] + pad

    def text_now(self):
        return self.h.text()

    def clear(self):
        self.h.cmd("clear")
        self.h.cmd("focus-text")
        time.sleep(0.25)

    def type_and_check(self, s, key):
        self.clear()
        out = self.act(action="type", text=s)
        end = time.monotonic() + 8
        while time.monotonic() < end and self.text_now() != s:
            time.sleep(0.05)
        got = self.text_now()
        self.res[key] = {"want": s, "got": got, "tool": out[:200]}
        self.assertEqual(got, s, "typed text differs; tool said: " + out[:200])

    # ---- pointer
    def test_01_click_accuracy(self):
        self.need_pointer()
        pts = [(0.25, 0.25), (0.75, 0.25), (0.5, 0.5), (0.9, 0.85), (0.1, 0.12), (0.62, 0.71)]
        errs = []
        for fx, fy in pts:
            px, py = int(fx * self.W), int(fy * self.H)
            lx, ly = self.to_log(px, py)
            if self.in_panel(lx, ly) or ly > self.st["height"] - 60:
                continue
            t = self.h.mark()
            self.act(action="left_click", coordinate=[px, py])
            time.sleep(0.25)
            b = [e for e in self.h.events(t, "button") if e["type"] == "press"]
            self.assertTrue(b, "no button press arrived for %r" % ((px, py),))
            errs.append(round(max(abs(b[-1]["x"] - lx), abs(b[-1]["y"] - ly)), 2))
        self.res["click_err_logical_px"] = errs
        # one screenshot pixel is width/W logical px; allow 1.5 of them
        self.assertLessEqual(max(errs), 1.5 * max(1.0, self.st["width"] / self.W) + 0.5, errs)

    def test_02_glide(self):
        self.need_pointer()
        self.act(action="mouse_move", coordinate=self.to_shot(60, 60))
        time.sleep(0.3)
        t = self.h.mark()
        tx, ty = self.st["width"] - 80, self.st["height"] * 0.45
        t0 = time.monotonic()
        self.act(action="mouse_move", coordinate=self.to_shot(tx, ty))
        dur = time.monotonic() - t0
        time.sleep(0.15)
        mot = self.h.events(t, "motion")
        r = {"seconds": round(dur, 3), "motion_events": len(mot),
             "spread_s": round(mot[-1]["t"] - mot[0]["t"], 3) if mot else None,
             "end_err": round(max(abs(mot[-1]["x"] - tx), abs(mot[-1]["y"] - ty)), 2) if mot else None,
             "max_step_px": round(max((max(abs(b["x"] - a["x"]), abs(b["y"] - a["y"]))
                                       for a, b in zip(mot, mot[1:])), default=0), 1)}
        self.res["glide"] = r
        self.assertGreater(r["motion_events"], 8, r)
        self.assertGreater(r["spread_s"], 0.2, r)
        self.assertLess(r["max_step_px"], (tx - 60) / 3, "a jump, not a glide: %r" % r)
        self.assertLess(r["end_err"], 2.5, r)

    def test_03_double_triple_right(self):
        self.need_pointer()
        p = self.to_shot(self.st["width"] * 0.7, self.st["height"] * 0.3)
        out = {}
        for action, want in (("double_click", "2press"), ("triple_click", "3press"), ("right_click", None)):
            t = self.h.mark()
            self.act(action=action, coordinate=p)
            time.sleep(0.35)
            evs = self.h.events(t, "button")
            out[action] = [(e["type"], e["button"]) for e in evs]
            if want:
                self.assertIn((want, 1), out[action], out)
            else:
                self.assertEqual([(ty, b) for ty, b in out[action] if ty == "press"], [("press", 3)], out)
            time.sleep(0.6)
        self.res["multi_click"] = out

    def test_04_drag(self):
        self.need_pointer()
        a = self.to_shot(self.st["width"] * 0.55, self.st["height"] * 0.2)
        b = self.to_shot(self.st["width"] * 0.85, self.st["height"] * 0.4)
        t = self.h.mark()
        self.act(action="left_click_drag", start_coordinate=a, coordinate=b)
        time.sleep(0.3)
        evs = self.h.events(t)
        press = [e for e in evs if e["kind"] == "button" and e["type"] == "press"]
        rel = [e for e in evs if e["kind"] == "button" and e["type"] == "release"]
        held = [e for e in evs if e["kind"] == "motion" and "b1" in e["state"]]
        la, lb = self.to_log(*a), self.to_log(*b)
        r = {"press": press[:1], "release": rel[-1:], "motions_with_button1": len(held)}
        self.res["drag"] = r
        self.assertTrue(press and rel, r)
        self.assertLess(max(abs(press[0]["x"] - la[0]), abs(press[0]["y"] - la[1])), 3, r)
        self.assertLess(max(abs(rel[-1]["x"] - lb[0]), abs(rel[-1]["y"] - lb[1])), 3, r)
        self.assertGreater(len(held), 5, r)

    def test_05_scroll(self):
        self.need_pointer()
        p = self.to_shot(self.st["width"] * 0.7, self.st["height"] * 0.3)
        out = {}
        for d in ("down", "up"):
            t = self.h.mark()
            self.act(action="scroll", coordinate=p, scroll_direction=d, scroll_amount=3)
            time.sleep(0.3)
            sc = self.h.events(t, "scroll")
            out[d] = [(e["direction"], round(e.get("dy", 0) or 0, 2)) for e in sc]
            dirs = {e["direction"] for e in sc}
            ok = d in dirs or ("smooth" in dirs and any((e.get("dy", 0) > 0) == (d == "down")
                                                         for e in sc if e["direction"] == "smooth"))
            self.assertTrue(ok, out)
        self.res["scroll"] = out

    # ---- keyboard
    def test_10_type_ascii_newline(self):
        self.type_and_check("Hello nested world 123\nsecond line", "type_ascii")

    def test_11_type_turkish(self):
        self.type_and_check(TURKISH, "type_turkish")

    def test_12_type_punct(self):
        self.type_and_check(PUNCT, "type_punct")

    def test_13_type_emoji(self):
        self.type_and_check(EMOJI, "type_emoji")

    def test_14_layout_specific(self):
        """Keymap from the COMPOSITOR: characters whose keys differ between layouts.  With a wrong
        keymap they come out wrong (de: y/z swapped); with the right one the layout's own letters
        arrive as KEY presses (keyvals), not through the clipboard-paste fallback."""
        s = {"de": "yz äöü ß @€ <>|", "tr": "ıiİI ğü şç ö \"é<>"}.get(self.LAYOUT, "yz@#[]{};:'\"<>|\\")
        t = self.h.mark()
        self.type_and_check(s, "type_layout_specific")
        presses = [e for e in self.h.events(t, "key") if e["type"] == "press"]
        keyvals = [e["keyval"] for e in presses]
        pasted = any(e["keyval"] in ("v", "V") and "ctrl" in e["state"] for e in presses)
        self.res["type_layout_specific"].update(keyvals=keyvals[:40], used_paste=pasted)
        want = {"de": {"adiaeresis", "odiaeresis", "udiaeresis", "ssharp", "EuroSign", "y", "z"},
                "tr": {"idotless", "Iabovedot", "gbreve", "udiaeresis", "scedilla", "ccedilla", "odiaeresis"}
                }.get(self.LAYOUT, {"y", "z", "at", "bracketleft", "braceleft"})
        self.assertFalse(want - set(keyvals), "not typed as keys: %r" % (want - set(keyvals)))
        self.assertFalse(pasted, "the layout's own characters went through the paste fallback")

    def test_18_unmappable_uses_paste(self):
        """A character the nested layout cannot produce is pasted (ctrl+v) inside the nested session."""
        s = "x😀y"
        t = self.h.mark()
        self.type_and_check(s, "type_unmappable")
        presses = [e for e in self.h.events(t, "key") if e["type"] == "press"]
        self.assertTrue(any(e["keyval"] in ("v", "V") and "ctrl" in e["state"] for e in presses),
                        [e["keyval"] for e in presses])

    def test_15_combos(self):
        self.clear()
        self.act(action="type", text="abc")
        self.act(action="key", text="ctrl+a")
        self.act(action="key", text="ctrl+c")
        self.act(action="key", text="End")
        self.act(action="key", text="ctrl+v")
        end = time.monotonic() + 4
        while time.monotonic() < end and self.text_now() != "abcabc":
            time.sleep(0.05)
        self.res["combos"] = self.text_now()
        self.assertEqual(self.text_now(), "abcabc")

    def test_16_hold_key(self):
        self.clear()
        t = self.h.mark()
        self.act(action="hold_key", text="shift", duration=0.6)
        time.sleep(0.2)
        ks = [e for e in self.h.events(t, "key") if e["keyval"].startswith("Shift")]
        r = [(e["type"], e["keyval"], round(e["t"] - t, 2)) for e in ks]
        self.res["hold_key"] = r
        self.assertEqual([x[0] for x in r][:1], ["press"], r)
        self.assertEqual([x[0] for x in r][-1:], ["release"], r)
        held = ks[-1]["t"] - ks[0]["t"]
        self.assertGreater(held, 0.45, r)
        rep = [e for e in ks if e["type"] == "press"]
        self.assertLessEqual(len(rep), 3, r)          # compositor key repeat may add some, never a flood

    def test_99_no_key_left_held(self):
        pressed = {}
        for e in self.h.events(0, "key"):
            pressed[e["keyval"]] = pressed.get(e["keyval"], 0) + (1 if e["type"] == "press" else -1)
        stuck = {k: v for k, v in pressed.items() if v > 0}
        self.res["stuck_keys"] = stuck
        self.assertEqual(stuck, {})

    def test_19_kill_switch_aborts_type(self):
        stop = os.path.join(self.tmp, "STOP")
        self.clear()
        s = "abcdefghij0123456789" * 40
        stamp = {}

        def engage():
            time.sleep(1.0)
            open(stop, "w").close()
            stamp["t"] = time.monotonic()
        self.guard()
        t = self.h.mark()
        th = threading.Thread(target=engage)
        th.start()
        try:
            r = self.tool("computer", action="type", text=s, screenshot=False)
        finally:
            th.join()
        t_ret = time.monotonic()
        time.sleep(0.5)
        got = self.text_now()
        keys = self.h.events(t, "key")
        bal = {}
        for e in keys:
            bal[e["keyval"]] = bal.get(e["keyval"], 0) + (1 if e["type"] == "press" else -1)
        last = max((e["t"] for e in keys), default=0)
        try:
            os.unlink(stop)
        except OSError:
            pass
        rr = {"isError": r.get("isError"), "text": text(r)[:200], "typed_chars": len(got),
              "prefix_ok": s.startswith(got), "returned_after_stop_s": round(t_ret - stamp["t"], 3),
              "last_key_after_stop_s": round(last - stamp["t"], 3),
              "unbalanced": {k: v for k, v in bal.items() if v}}
        self.res["kill_switch"] = rr
        self.assertTrue(r.get("isError"), rr)
        self.assertTrue(rr["prefix_ok"], rr)
        self.assertLess(len(got), len(s), rr)
        self.assertEqual(rr["unbalanced"], {}, rr)
        self.assertLess(rr["last_key_after_stop_s"], 0.3, rr)
        # after the file is removed, input works again
        time.sleep(0.3)
        self.clear()
        self.act(action="type", text="ok")
        end = time.monotonic() + 3
        while time.monotonic() < end and self.text_now() != "ok":
            time.sleep(0.05)
        self.assertEqual(self.text_now(), "ok")


class _GtkNestedStop(_GtkNested):
    """Stop button + kill switch + focus_window (layer-shell compositors: sway / labwc)."""

    def _stop_button_box(self):
        """The Stop button as actually drawn, from an independent grim capture (overlay visible)."""
        self.act(action="wait", duration=0.2)        # shows the overlay
        time.sleep(0.8)
        path = os.path.join(self.tmp, "stop.png")
        self.sess.n.capture(path)
        from tests.test_nested_live import pixbuf_from
        pb = pixbuf_from(path=path)
        W, H, n, rs, px = pb.get_width(), pb.get_height(), pb.get_n_channels(), pb.get_rowstride(), pb.get_pixels()
        # the button is a filled orange rounded rect: rows whose orange run is 60..400 px long
        # (the glowing border is a full-width line, the banner's dot is tiny)
        box = None
        for y in range(int(H * 0.8), H - 2):
            row = y * rs
            run = start = 0
            for x in range(0, W + 1):
                o = row + x * n
                hit = x < W and all(abs(px[o + i] - ORANGE[i]) <= 30 for i in range(3))
                if hit:
                    if not run:
                        start = x
                    run += 1
                elif run:
                    if 60 <= run <= 400:
                        x0, y0, x1, y1 = box or (start, y, start + run - 1, y)
                        box = (min(x0, start), min(y0, y), max(x1, start + run - 1), max(y1, y))
                    run = 0
        self.assertIsNotNone(box, "Stop button not found in the grim capture")
        return box, (W, H)

    def test_20_model_cannot_click_stop(self):
        self.need_pointer()
        (x0, y0, x1, y1), (gw, gh) = self._stop_button_box()
        cx, cy = (x0 + x1) / 2 * self.W / gw, (y0 + y1) / 2 * self.H / gh
        self.guard()
        t = self.h.mark()
        r = self.tool("computer", action="left_click", coordinate=[int(cx), int(cy)], screenshot=False)
        time.sleep(0.3)
        self.res["stop_click"] = {"box_grim": [x0, y0, x1, y1], "target": [int(cx), int(cy)],
                                  "isError": r.get("isError"), "text": text(r)[:240],
                                  "buttons_after": len(self.h.events(t, "button"))}
        self.assertTrue(r.get("isError"), "click on Stop was not refused: " + text(r))
        self.assertIn("Stop", text(r))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "STOP")))


class _FocusNested:
    """focus_window decides where typing goes: two (non-fullscreen) Qt windows in the nested session."""
    KIND = ""
    CONFIG = ""

    @classmethod
    def setUpClass(cls):
        from tests.test_qt_live import QtApp
        ok, why, _plugins = qt_status()
        if not ok:
            raise unittest.SkipTest(why)
        cls.res = RESULTS.setdefault(cls.CONFIG, {})
        cls.tmp = tempfile.mkdtemp(prefix="steelhand-nin-")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.sess = Session(cls.KIND, cls.tmp)
        cls.addClassCleanup(cls.sess.close)
        try:
            cls.sess.start()
        except Disturbed as e:
            raise unittest.SkipTest("DISTURBED before start: %s" % e)
        cls.apps = {}
        for i, title in enumerate(("SH-Focus-A", "SH-Focus-B")):
            d = os.path.join(cls.tmp, title)
            os.makedirs(d)
            a = QtApp(d, title, "wayland", ["--geometry", "800x600+%d+40" % (40 + 860 * i)],
                      env=cls.sess.n.env(QT_QPA_PLATFORM="wayland"), timeout=MAX_SECONDS)
            cls.addClassCleanup(a.close)
            cls.apps[title] = a
            end = time.monotonic() + 20
            while time.monotonic() < end and not (a.state() or {}).get("active"):
                time.sleep(0.1)
            a.cmd("focus-line")
        cls.srv = Server(cls.sess.server_env())
        cls.addClassCleanup(cls.srv.close)
        cls.srv.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                   "clientInfo": {"name": "nested-focus", "version": "1"}})

    def test_01_focus_window_then_type(self):
        out = {}
        for target, word in (("SH-Focus-A", "alpha"), ("SH-Focus-B", "beta"), ("SH-Focus-A", "gamma")):
            self.sess.guard()
            r = self.srv.rpc("tools/call", {"name": "focus_window", "arguments": {"query": target, "screenshot": False}})["result"]
            self.assertFalse(r.get("isError"), text(r))
            end = time.monotonic() + 3
            while time.monotonic() < end and not self.apps[target].state()["active"]:
                time.sleep(0.05)
            st = self.apps[target].state()
            self.assertTrue(st["active"], "%s not active after focus_window" % target)
            if st["focus"] != "line":
                self.apps[target].cmd("focus-line")
                time.sleep(0.3)
            self.sess.guard()
            other = [a for t, a in self.apps.items() if t != target][0]
            if other.state()["active"]:
                self.sess.disturbed = "DISTURBED: both windows active?"
                self.skipTest(self.sess.disturbed)
            r = self.srv.rpc("tools/call", {"name": "computer", "arguments": {"action": "type", "text": word,
                                                                                 "screenshot": False}})["result"]
            self.assertFalse(r.get("isError"), text(r))
            time.sleep(0.5)
            out[word] = {t: a.state()["line"]["text"] for t, a in self.apps.items()}
            out[word]["focus_tool"] = text(r)[:80]
        self.res["focus_window_type"] = out
        self.assertEqual(out["alpha"]["SH-Focus-A"], "alpha")
        self.assertEqual(out["alpha"]["SH-Focus-B"], "")
        self.assertEqual(out["beta"]["SH-Focus-B"], "beta")
        self.assertEqual(out["beta"]["SH-Focus-A"], "alpha")
        self.assertEqual(out["gamma"]["SH-Focus-A"], "alphagamma")
        self.assertEqual(out["gamma"]["SH-Focus-B"], "beta")


# ------------------------------------------------------------------ input module without MCP
class _PointerNoShot:
    """Where no screenshot backend exists (KWin in the prefix), MCP has no coordinate space; check
    the uinput -> host -> nested pointer mapping through steelhand.input directly (normalized
    coordinates == fraction of the fullscreen nested output), run in the nested environment."""
    KIND = ""
    CONFIG = ""

    @classmethod
    def setUpClass(cls):
        cls.res = RESULTS.setdefault(cls.CONFIG, {})
        cls.tmp = tempfile.mkdtemp(prefix="steelhand-nin-")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.sess = Session(cls.KIND, cls.tmp)
        cls.addClassCleanup(cls.sess.close)
        try:
            cls.sess.start()
        except Disturbed as e:
            raise unittest.SkipTest("DISTURBED before start: %s" % e)
        cls.h = Harness(timeout=MAX_SECONDS, env=cls.sess.n.env())
        cls.addClassCleanup(cls.h.close)
        cls.st = cls.h.wait_ready(timeout=15)

    def _run(self, ops):
        code = r'''
import sys, json, time; sys.path.insert(0, %r)
from steelhand.input import InputController
c = InputController(); c.set_abort_check(lambda: False)
for op in json.loads(sys.argv[1]):
    getattr(c, op[0])(*op[1:]); time.sleep(0.6)
c.release_all(); c.close()
''' % ROOT
        self.sess.guard()
        self.h.require_active()
        r = subprocess.run([sys.executable, "-c", code, json.dumps(ops)], env=self.sess.server_env(),
                           capture_output=True, text=True, timeout=90)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        time.sleep(0.3)
        self.sess.guard()

    def test_01_click_mapping_and_glide(self):
        pts = [(0.2, 0.2), (0.8, 0.3), (0.5, 0.5), (0.75, 0.15)]
        t0 = self.h.mark()
        self._run([["move", 0.05, 0.05]] + [["click", nx, ny] for nx, ny in pts])
        press = [e for e in self.h.events(t0, "button") if e["type"] == "press"]
        W, H = self.st["width"], self.st["height"]
        errs = [round(max(abs(e["x"] - nx * W), abs(e["y"] - ny * H)), 2) for e, (nx, ny) in zip(press, pts)]
        mot = self.h.events(t0, "motion")
        self.res["click_mapping"] = {"errors_logical_px": errs, "presses": len(press), "motion_events": len(mot),
                                     "harness": [W, H]}
        self.assertEqual(len(press), len(pts), self.res["click_mapping"])
        self.assertLess(max(errs), 2.5, errs)
        self.assertGreater(len(mot), 8 * len(pts), "no glide: %d motion events" % len(mot))

    def test_02_multi_right_drag_scroll(self):
        t0 = self.h.mark()
        self._run([["click", 0.7, 0.3, "left", 2], ["click", 0.7, 0.3, "left", 3], ["click", 0.7, 0.3, "right"],
                   ["drag", 0.55, 0.2, 0.85, 0.4], ["scroll", 0.7, 0.3, 0, 3], ["scroll", 0.7, 0.3, 0, -3]])
        b = [(e["type"], e["button"]) for e in self.h.events(t0, "button")]
        sc = self.h.events(t0, "scroll")
        held = [e for e in self.h.events(t0, "motion") if "b1" in e["state"]]
        self.res["multi_drag_scroll"] = {"buttons": b, "scroll": [(e["direction"], e.get("dy")) for e in sc],
                                         "motions_b1": len(held)}
        self.assertIn(("2press", 1), b)
        self.assertIn(("3press", 1), b)
        self.assertIn(("press", 3), b)
        self.assertGreater(len(held), 5)
        dys = [e.get("dy") or 0 for e in sc]
        self.assertTrue(any(d > 0 for d in dys) and any(d < 0 for d in dys), dys)


# ------------------------------------------------------------------ two nested outputs
class _MultiOutputInput:
    """REAL input with TWO nested outputs.  uinput goes to the HOST, which has one panel: the host
    maps the absolute device onto that panel, where WL-1's host window is fullscreen.  The second
    output is HEADLESS-1 (off-screen, beside WL-1): real host input can never reach it.  (A second
    *window* output, WL-2, would be hidden behind the fullscreen WL-1 window; the host then stops
    sending it frame callbacks and captures of the layout stall -- seen in 2 of 6 runs.)  So a
    2-output nested layout cannot be driven end to end through uinput; this class tests what is
    honestly testable:

    * uncalibrated with STEELHAND_AUTO_CALIBRATE=0: pointer actions are refused, nothing is sent
      (the identity mapping would miss by half the layout here);
    * uncalibrated, default: the first pointer action runs the automatic calibration (child
      process).  Its relative hop towards HEADLESS-1 leaves the nested window, so either the
      calibration refuses to store (the pointer left the calibration windows: inconclusive) and the
      click is refused, or (host pointer clamped at the host layout edge) it stores WL-1 only and
      the click lands on the aimed pixel -- never anywhere else;
    * `python3 -m steelhand.calibrate` (scratch XDG_CONFIG_HOME, never the user's file) measures
      that, reports WL-1 reachable and HEADLESS-1 unreachable, and stores the mapping;
    * calibrated, MCP clicks on WL-1 land on the aimed pixel, and a click on HEADLESS-1 is refused
      (nothing is sent) instead of hitting a wrong place.

    Host with several monitors (COSMIC maps the absolute device onto the monitor the HOST pointer is
    on): before every action the host pointer must be on the host monitor that shows the nested
    window (_pointer_on_window, as for every class here), else the class stops (DISTURBED) --
    input would reach the user's other monitor."""
    KIND = ""
    CONFIG = ""

    @classmethod
    def setUpClass(cls):
        cls.res = RESULTS.setdefault(cls.CONFIG, {})
        cls.tmp = tempfile.mkdtemp(prefix="steelhand-nin-multi-")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.host_clip = _host_clip_get()
        cls.real_cal = os.path.expanduser("~/.config/steel-hand/calibration.json")
        cls.real_cal_before = cls._stat(cls.real_cal)
        cls.n = nc.Nested(cls.KIND, width=1280, height=800, logdir=os.path.join(cls.tmp, "nested"),
                          max_seconds=MAX_SECONDS, config={"outputs": 1, "headless": 1})
        cls.hw = None
        cls.disturbed = None
        cls.addClassCleanup(cls._close)
        before = nc.host_toplevels()
        cls.n.start()
        cls.hw = nc.HostWindow(before, title="wlroots - WL-1")
        cls.hw.activate()
        cls.hw.fullscreen(True)
        time.sleep(1.5)
        ok, why = cls.hw.ok_for_input()
        if ok:
            ok, why = _pointer_on_window(cls.hw)
        if not ok:
            raise unittest.SkipTest("DISTURBED before start: " + why)
        cls.host_out = _host_pointer_output()
        cls.res["host_pointer_output"] = cls.host_out
        if cls.KIND == "wayfire":
            cls.n.pin_modes()          # WL-1 changed size when it went fullscreen on the host
        o = {x["name"]: x for x in cls.n.outputs()}
        w1 = int(o["WL-1"]["logical"][0])
        cls.outs = {x["name"]: x for x in cls.n.set_layout({"WL-1": {"pos": (0, 0), "scale": 1, "transform": "normal"},
                                                            "HEADLESS-1": {"pos": (w1, 0), "scale": 1, "transform": "normal"}})}
        cls.res["outputs"] = cls.outs
        cls.res["host_window"] = cls.hw.state()
        cls.cfg_home = os.path.join(cls.tmp, "config")
        os.makedirs(cls.cfg_home)
        cls.cal_file = os.path.join(cls.cfg_home, "steel-hand", "calibration.json")
        cls.clients = {}
        for name, color in (("WL-1", "#0000ff"), ("HEADLESS-1", "#00ff00")):
            x = cls.outs[name]
            if cls.KIND == "wayfire":   # its active output follows clicks (see tests/test_nested_live.py)
                cls._vclick_output(name)
            cls.clients[name] = cls.n.client(color, "SH-MULTI-IN-" + name, "steelhand-multi-in-" + name.lower(),
                                             fullscreen_at=(x["x"], x["y"]))
        time.sleep(0.8)
        cls.res["clients"] = {k: c.geom for k, c in cls.clients.items()}
        cls.srv = None
        # one server and one screenshot for the whole class (the server keeps the size it measured)
        for attempt in range(3):
            try:
                cls.W, cls.H = cls.shot()
                break
            except AssertionError as e:
                if "timed out" not in str(e) or attempt == 2:
                    if "timed out" in str(e):
                        raise unittest.SkipTest(
                            "not testable this time: no capture of the 2-output layout completed (grim timed out "
                            "3 times): %s" % str(e)[:200])
                    raise
        cls.res["screenshot_attempts"] = attempt + 1
        cls.mons = cls.monitors()
        cls.res["screenshot"], cls.res["monitors"] = [cls.W, cls.H], cls.mons

    @classmethod
    def _vclick_output(cls, name):
        outs = list(cls.outs.values())
        bx0, by0 = min(o["x"] for o in outs), min(o["y"] for o in outs)
        bw = max(o["x"] + o["logical"][0] for o in outs) - bx0
        bh = max(o["y"] + o["logical"][1] for o in outs) - by0
        o = cls.outs[name]
        cls.n.vpointer([["click", int((o["x"] + o["logical"][0] / 2 - bx0) / bw * 65536),
                         int((o["y"] + o["logical"][1] / 2 - by0) / bh * 65536)]])

    @staticmethod
    def _stat(path):
        try:
            st = os.stat(path)
            return (st.st_size, st.st_mtime_ns)
        except OSError:
            return None

    @classmethod
    def _close(cls):
        try:
            if getattr(cls, "srv", None) is not None:
                cls.srv.close()
            for c in getattr(cls, "clients", {}).values():
                c.close()
            if cls.hw is not None and cls.hw.state():
                try:
                    cls.hw.fullscreen(False, timeout=2)
                except Exception:  # noqa: BLE001
                    pass
        finally:
            cls.n.stop()
            now = _host_clip_get()
            if cls.host_clip is not None and now != cls.host_clip:
                from steelhand import clipboard
                clipboard.set_text(cls.host_clip)
                RESULTS.setdefault("host_clipboard", []).append("restored after %s" % cls.CONFIG)
            cls.res["real_calibration_file_untouched"] = cls._stat(cls.real_cal) == cls.real_cal_before

    def setUp(self):
        if type(self).disturbed:
            self.skipTest(type(self).disturbed)

    def guard(self):
        ok, why = self.hw.ok_for_input()
        if ok:
            ok, why = _pointer_on_window(self.hw)
        if not ok:
            type(self).disturbed = "DISTURBED: " + why
            self.skipTest(type(self).disturbed)

    @classmethod
    def senv(cls, **extra):
        e = cls.n.env(STEELHAND_STOP_FILE=os.path.join(cls.tmp, "STOP"), XDG_CONFIG_HOME=cls.cfg_home,
                       STEELHAND_INDICATOR_POSITION="bottom", PYTHONDONTWRITEBYTECODE="1")
        for k in ("STEELHAND_DISABLED", "STEELHAND_FAKE_BACKENDS", "STEELHAND_INDICATOR", "STEELHAND_AUTO_SCREENSHOT",
                  "STEELHAND_POINTER_INSTANT", "STEELHAND_INPUT_BACKEND", "STEELHAND_SCREENSHOT_BACKEND",
                  "STEELHAND_SESSION_TYPE", "STEELHAND_NO_CALIBRATION", "GDK_BACKEND"):
            e.pop(k, None)
        e.update(extra)
        return e

    @classmethod
    def fresh_server(cls, **extra):
        if cls.srv is not None:
            cls.srv.close()
            cls.srv = None
        srv = Server(cls.senv(**extra))
        srv.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                               "clientInfo": {"name": "nested-multi-input", "version": "1"}})
        cls.srv = srv
        cls.shot()           # the server keeps the image size it measured: same layout, same size
        return srv

    @classmethod
    def server(cls):
        if cls.srv is None:
            srv = Server(cls.senv())
            srv.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                   "clientInfo": {"name": "nested-multi-input", "version": "1"}})
            cls.srv = srv
        return cls.srv

    @classmethod
    def tool(cls, name, **args):
        r = cls.server().rpc("tools/call", {"name": name, "arguments": args}, timeout=120)
        if "error" in r:
            raise AssertionError("%s -> RPC error %r" % (name, r["error"]))
        return r["result"]

    @classmethod
    def monitors(cls):
        code = ("import sys, json; sys.path.insert(0, %r)\nfrom steelhand import env\n"
                "print(json.dumps(env.monitors()))" % ROOT)
        r = subprocess.run([sys.executable, "-c", code], env=cls.senv(), capture_output=True, text=True, timeout=60)
        return {m["name"]: m for m in json.loads(r.stdout.strip().splitlines()[-1])}

    @classmethod
    def shot(cls):
        r = cls.tool("computer", action="screenshot")
        m = re.search(r"Screenshot (\d+)x(\d+)", text(r))
        if not m:
            raise AssertionError("screenshot failed: " + text(r)[:300])
        return int(m.group(1)), int(m.group(2))

    def drain(self):
        for c in self.clients.values():
            while not c.q.empty():
                c.q.get_nowait()

    def click(self, sx, sy):
        """MCP left_click at screenshot pixel (sx, sy) -> ({output: press}, tool result)."""
        self.drain()
        self.guard()
        r = self.tool("computer", action="left_click", coordinate=[sx, sy], screenshot=False)
        got = {}
        for nm, c in self.clients.items():
            try:
                got[nm] = c.expect("btn", 1.5)
            except queue.Empty:
                pass
            self.drain()
        self.guard()
        return got, r

    def wl1_point(self, fx, fy):
        W, H, mons = self.W, self.H, self.mons
        cw = max(m["x"] + m["width"] for m in mons.values())
        ch = max(m["y"] + m["height"] for m in mons.values())
        m1, o1 = mons["WL-1"], self.outs["WL-1"]
        sx, sy = int((m1["x"] + fx * m1["width"]) * W / cw), int((m1["y"] + fy * m1["height"]) * H / ch)
        want = (((sx + 0.5) * cw / W - m1["x"]) / m1["width"] * o1["logical"][0],
                ((sy + 0.5) * ch / H - m1["y"]) / m1["height"] * o1["logical"][1])
        return sx, sy, want

    def test_01_uncalibrated_refused(self):
        self.assertFalse(os.path.exists(self.cal_file))
        self.guard()
        self.fresh_server(STEELHAND_AUTO_CALIBRATE="0")
        sx, sy, _want = self.wl1_point(0.5, 0.5)
        got, r = self.click(sx, sy)
        self.res["uncalibrated_refused"] = {"isError": r.get("isError"), "text": text(r)[:300], "got": sorted(got)}
        self.assertTrue(r.get("isError"), text(r))
        self.assertIn("no pointer calibration", text(r))
        self.assertEqual(got, {})
        self.assertFalse(os.path.exists(self.cal_file))

    def test_01b_auto_calibration(self):
        self.assertFalse(os.path.exists(self.cal_file))
        self.guard()
        self.fresh_server()
        sx, sy, want = self.wl1_point(0.3, 0.4)
        t0 = time.monotonic()
        got, r = self.click(sx, sy)
        rec = {"isError": r.get("isError"), "text": text(r)[:400], "s": round(time.monotonic() - t0, 2),
               "got": {k: [round(v["x"], 1), round(v["y"], 1)] for k, v in got.items()},
               "want_local": [round(v, 1) for v in want], "stored": os.path.exists(self.cal_file)}
        self.res["auto_calibration"] = rec
        if r.get("isError"):
            self.assertIn("Automatic calibration failed", text(r))
            self.assertEqual(got, {}, rec)
            self.assertFalse(os.path.exists(self.cal_file))
        else:
            self.assertEqual(sorted(got), ["WL-1"], rec)
            tol = 1.5 + self.outs["WL-1"]["logical"][0] / self.W
            self.assertLessEqual(abs(got["WL-1"]["x"] - want[0]), tol, rec)
            self.assertLessEqual(abs(got["WL-1"]["y"] - want[1]), tol, rec)
            with open(self.cal_file) as f:
                e = json.load(f)["layouts"][-1]
            rec["model"], rec["unreachable"] = e.get("model"), e.get("unreachable")
            self.assertEqual(e.get("unreachable"), ["HEADLESS-1"], rec)
            os.remove(self.cal_file)          # test_02 measures again with the CLI

    def test_02_calibrate_tool(self):
        self.guard()
        r = subprocess.run([sys.executable, "-m", "steelhand.calibrate", "--json", "--timeout", "25"], cwd=ROOT,
                           env=self.senv(), capture_output=True, text=True, timeout=90)
        self.guard()
        try:
            d = json.loads(r.stdout)
        except ValueError:
            self.fail("calibrate output: %s %s" % (r.stdout[-800:], r.stderr[-800:]))
        self.res["calibrate"] = {k: d.get(k) for k in ("error", "written", "samples", "missing", "reachable",
                                                       "monitors_without_events", "max_residual_px",
                                                       "identity_error_px", "device_to_logical", "pixel_source",
                                                       "monitors")}
        if self.KIND == "wayfire" and "did not put each calibration window on the monitor" in (d.get("error") or ""):
            # Wayfire 0.8 ignores the output in xdg_toplevel.set_fullscreen for NEW windows: both
            # calibration windows land on the active output.  The tool re-requests fullscreen on the
            # wanted output (that works there); if it still fails it must refuse, not store
            self.assertFalse(d.get("written"), d)
            self.assertFalse(os.path.exists(self.cal_file))
            return
        self.assertIsNone(d.get("error"), d)
        self.assertEqual(d["written"], self.cal_file)
        self.assertEqual(d["reachable"], ["WL-1"], d)
        self.assertEqual(d["monitors_without_events"], ["HEADLESS-1"], d)
        self.assertEqual(d.get("unreachable"), ["HEADLESS-1"], d)
        self.assertEqual(d.get("model"), "global", d)
        self.assertLessEqual(d["max_residual_px"], 2.0, d)
        # the device spans WL-1's logical rect: L = (dx * w1, dy * h1)
        o1 = self.outs["WL-1"]
        (a, b, c), (dd, e, f) = d["device_to_logical"]
        self.assertLessEqual(abs(a - o1["logical"][0]), 3, d)
        self.assertLessEqual(abs(e - o1["logical"][1]), 3, d)
        self.assertLessEqual(max(abs(b), abs(dd), abs(c - o1["x"]), abs(f - o1["y"])), 3, d)

    def test_03_calibrated_clicks(self):
        if not os.path.exists(self.cal_file):
            self.skipTest("no calibration stored (test_02)")
        self.guard()
        self.fresh_server()
        W, H, mons = self.W, self.H, self.mons
        cw = max(m["x"] + m["width"] for m in mons.values())
        ch = max(m["y"] + m["height"] for m in mons.values())
        res = []
        m1, o1 = mons["WL-1"], self.outs["WL-1"]
        for fx, fy in ((0.25, 0.3), (0.75, 0.7), (0.5, 0.5), (0.1, 0.9)):
            sx, sy = int((m1["x"] + fx * m1["width"]) * W / cw), int((m1["y"] + fy * m1["height"]) * H / ch)
            want = (((sx + 0.5) * cw / W - m1["x"]) / m1["width"] * o1["logical"][0],
                    ((sy + 0.5) * ch / H - m1["y"]) / m1["height"] * o1["logical"][1])
            got, r = self.click(sx, sy)
            res.append({"shot": [sx, sy], "want_local": [round(v, 1) for v in want], "isError": r.get("isError"),
                        "got": {k: [round(v["x"], 1), round(v["y"], 1)] for k, v in got.items()}})
            self.assertFalse(r.get("isError"), text(r))
            self.assertEqual(sorted(got), ["WL-1"], res[-1])
            tol = 1.5 + o1["logical"][0] / W        # one screenshot pixel in logical px
            self.assertLessEqual(abs(got["WL-1"]["x"] - want[0]), tol, res[-1])
            self.assertLessEqual(abs(got["WL-1"]["y"] - want[1]), tol, res[-1])
        m2 = mons["HEADLESS-1"]
        sx, sy = int((m2["x"] + 0.5 * m2["width"]) * W / cw), int((m2["y"] + 0.5 * m2["height"]) * H / ch)
        got, r = self.click(sx, sy)
        refused = {"shot": [sx, sy], "isError": r.get("isError"), "text": text(r)[:400], "got": sorted(got)}
        self.res["calibrated"] = {"screenshot": [W, H], "clicks_wl1": res, "click_other_output": refused}
        self.assertTrue(r.get("isError"), refused)
        self.assertIn("cannot reach", text(r))
        self.assertEqual(got, {}, refused)


# ------------------------------------------------------------------ concrete classes
def _make(name, bases, attrs, kind):
    why = _skip_reason(kind)
    cls = type(name, bases + (unittest.TestCase,), dict(attrs, KIND=kind))
    if why:
        cls = unittest.skip(why)(cls)
    globals()[name] = cls


for _k in nc.WLROOTS_KINDS:
    _kk = _k
    _make("TestGtk_%s_us" % _kk, (_GtkNestedStop,), {"CONFIG": "%s-gtk-us" % _kk}, _kk)
    _make("TestGtk_%s_tr" % _kk, (_GtkNested,), {"CONFIG": "%s-gtk-tr" % _kk, "LAYOUT": "tr"}, _kk)
    _make("TestGtk_%s_de" % _kk, (_GtkNested,), {"CONFIG": "%s-gtk-de" % _kk, "LAYOUT": "de"}, _kk)
    _make("TestGtk_%s_scale15" % _kk, (_GtkNested,), {"CONFIG": "%s-gtk-scale1.5" % _kk, "SCALE": 1.5}, _kk)
    _make("TestQt_%s" % _kk, (_QtNested,), {"CONFIG": "%s-qt" % _kk}, _kk)
    _make("TestFocus_%s" % _kk, (_FocusNested,), {"CONFIG": "%s-focus" % _kk}, _kk)
    _make("TestQt_%s_scale15" % _kk, (_QtNested,), {"CONFIG": "%s-qt-scale1.5" % _kk,
                                                    "CONFIG_OPTS": {"scale": 1.5}}, _kk)
for _k in ("sway", "labwc", "wayfire"):
    _make("TestMultiOutput_%s" % _k, (_MultiOutputInput,), {"CONFIG": "%s-2outputs" % _k}, _k)
_make("TestGtk_kwin_us", (_GtkNested,), {"CONFIG": "kwin-gtk-us"}, "kwin")
_make("TestGtk_kwin_tr", (_GtkNested,), {"CONFIG": "kwin-gtk-tr", "LAYOUT": "tr"}, "kwin")
_make("TestGtk_kwin_de", (_GtkNested,), {"CONFIG": "kwin-gtk-de", "LAYOUT": "de"}, "kwin")
_make("TestPointer_kwin", (_PointerNoShot,), {"CONFIG": "kwin-pointer"}, "kwin")
for _k in ("mutter", "weston"):
    _make("TestGtk_%s" % _k, (_GtkNested,), {"CONFIG": "%s-gtk" % _k}, _k)
    _make("TestPointer_%s" % _k, (_PointerNoShot,), {"CONFIG": "%s-pointer" % _k}, _k)
_make("TestGtk_gnome_shell", (_GtkNested,), {"CONFIG": "gnome-shell-gtk"}, "gnome-shell")
_make("TestQt_gnome_shell", (_QtNested,), {"CONFIG": "gnome-shell-qt"}, "gnome-shell")


def setUpModule():
    import signal

    def _term(_sig, _frm):
        raise SystemExit(143)
    signal.signal(signal.SIGTERM, _term)


def tearDownModule():
    if RESULTS:
        print("\nNESTED INPUT RESULTS:\n" + json.dumps(RESULTS, indent=1, ensure_ascii=False, default=str))


if __name__ == "__main__":
    unittest.main(verbosity=2)
