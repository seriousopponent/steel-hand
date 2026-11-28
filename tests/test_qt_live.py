#!/usr/bin/env python3
"""LIVE end-to-end test of Steel Hand against a PyQt6 application.  Injects REAL input: opt-in only.

    STEELHAND_LIVE=1 python3 -m unittest tests.test_qt_live -v
    STEELHAND_LIVE=1 python3 -m unittest tests.test_qt_live.TestQtWayland -v     # one configuration

Two configurations (each is its own TestCase class):

  TestQtWayland   Qt on the platform plugin `wayland` (falls back to `xcb` via the session's
                  XWayland when the wayland plugin is missing) in the live desktop session.  The
                  Qt window is fullscreen, input goes through /dev/uinput, screenshots through the
                  desktop portal.
  TestQtNestedX   Qt on `xcb` inside a private nested X server (tests/x11_harness.NestedX) with
                  Steel Hand forced onto its X11 path (XTEST input, Xlib screenshots, X11
                  clipboard).  Nothing can reach the real session, and the real session's keyboard and
                  pointer cannot reach the test either: the nested Xwayland runs behind a
                  proxy that hides the compositor's wl_seat (x11_harness.SEATLESS_PROXY_CODE).

The app (tests/qt_harness.py) reports its own state as JSON; every assertion is made from that
state, never from pixels (only the "is the window where the screenshot says" check uses pixels).
All actions go through the real MCP server (bin/steel-hand over stdio) like an AI client's would.

Safety: before every input action the test checks that the Qt window is the active one (the app's
own `active` flag AND `list_windows` showing it focused when the desktop reports focus); otherwise
the whole class aborts.  Only keys/clicks inside the test window are sent.  The user's clipboard
text is saved first and restored in a class cleanup.  The kill-switch file is a temp file, never
~/.config/steel-hand/STOP.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tests.test_input_live import NotActive  # noqa: E402
from tests.test_server_live import Server, images, pixbuf, text  # noqa: E402

LIVE = os.environ.get("STEELHAND_LIVE") == "1" or __name__ == "__main__"
RESULTS: dict = {}
HARNESS = os.path.join(ROOT, "tests", "qt_harness.py")
MAGENTA = (255, 0, 255)

TURKISH = "ğüşiöçı İĞÜŞÖÇ"
PUNCT = "Hello, world! (a) [b] {c} <d> @#$%^&*_-+=;:'\"/?\\|~` 0123456789."
EMOJI = "x😀y 🚀"


def qt_status() -> tuple[bool, str, str]:
    """(PyQt6 importable, why not, Qt plugin dir) using the interpreter that will run the app."""
    try:
        p = subprocess.run([sys.executable, "-c",
                            "from PyQt6.QtCore import QLibraryInfo as L;"
                            "print(L.path(L.LibraryPath.PluginsPath))"],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e), ""
    if p.returncode != 0:
        return False, "PyQt6 not importable: " + p.stderr.strip()[-200:], ""
    return True, "", p.stdout.strip()


def has_wayland_plugin(plugins: str) -> bool:
    return bool(glob.glob(os.path.join(plugins, "platforms", "libqwayland*.so")))


class QtApp:
    """The PyQt6 test application as a child process."""

    def __init__(self, tmp: str, title: str, platform: str, extra_args=(), env=None, timeout=240):
        self.state_path = os.path.join(tmp, "state.json")
        self.errlog = open(os.path.join(tmp, "qt_harness.stderr"), "w")
        e = dict(env if env is not None else os.environ)
        e["QT_QPA_PLATFORM"] = platform
        self.proc = subprocess.Popen([sys.executable, HARNESS, self.state_path, "--title", title,
                                      "--timeout", str(timeout), *extra_args],
                                     stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self.errlog,
                                     text=True, env=e, start_new_session=True)

    def state(self):
        try:
            with open(self.state_path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def cmd(self, c):
        try:
            self.proc.stdin.write(c + "\n")
            self.proc.stdin.flush()
        except (OSError, ValueError):
            pass

    def alive(self):
        return self.proc.poll() is None

    def close(self):
        self.cmd("quit")
        try:
            self.proc.wait(4)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(3)
        for f in (self.proc.stdin, self.errlog):
            try:
                f.close()
            except Exception:  # noqa: BLE001
                pass


class QtLiveTests:
    """All the tests; subclasses provide configure() (and the platform name)."""

    PLATFORM = ""          # expected QGuiApplication.platformName()
    CONFIG = ""

    # ------------------------------------------------------------- set-up --
    @classmethod
    def configure(cls, qt_platform: str, plugins: str) -> dict:
        """-> {"app_env": dict, "app_args": list, "server_env": dict}; may call addClassCleanup."""
        raise NotImplementedError

    @classmethod
    def setUpClass(cls):
        cls.aborted = None
        cls.addClassCleanup(cls._print_results)          # registered first = runs last
        ok, why, plugins = qt_status()
        if not ok:
            raise unittest.SkipTest(why)
        cls.tmp = tempfile.mkdtemp(prefix="steelhand-qt-")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.title = "SteelHand-Qt-%s-%d" % (cls.CONFIG, os.getpid())
        conf = cls.configure(cls.PLATFORM, plugins)
        env = conf["server_env"]
        env["STEELHAND_STOP_FILE"] = os.path.join(cls.tmp, "STOP")      # never the real kill-switch file

        cls.srv = Server(env)
        cls.addClassCleanup(cls.srv.close)
        cls.srv.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                   "clientInfo": {"name": "qt-live", "version": "1"}})
        # the user's clipboard: save now, restore in a cleanup (runs on failure too)
        cls.orig_clip = cls._read_clipboard()
        cls.addClassCleanup(cls._restore_clipboard)

        cls.app = QtApp(cls.tmp, cls.title, cls.PLATFORM, conf["app_args"], conf["app_env"])
        cls.addClassCleanup(cls.app.close)
        end = time.monotonic() + 20
        st = None
        hooked = False
        while time.monotonic() < end:
            if not cls.app.alive():
                raise RuntimeError("Qt app exited: " + open(os.path.join(cls.tmp, "qt_harness.stderr")).read()[-800:])
            st = cls.app.state()
            if st and st.get("visible") and not hooked:
                hooked = True
                cls.on_visible()
            if st and st.get("active") and st.get("visible") and st["window"]["size"][0] > 400 \
                    and st["platform"] == cls.PLATFORM:
                break
            time.sleep(0.1)
        else:
            raise NotActive("Qt window never became active (state=%r)" % (st and {k: st.get(k) for k in
                            ("platform", "active", "visible", "fullscreen")}))
        time.sleep(0.5)                       # let compositor/WM configure settle
        cls.step = None
        r = cls.srv.rpc("tools/call", {"name": "computer", "arguments": {"action": "screenshot"}})["result"]
        m = re.search(r"Screenshot (\d+)x(\d+)", text(r))
        cls.W, cls.H = int(m.group(1)), int(m.group(2))
        RESULTS.setdefault(cls.CONFIG, {})["screenshot"] = [cls.W, cls.H]
        RESULTS[cls.CONFIG]["app"] = {k: cls.app.state()[k] for k in ("platform", "screen", "window", "fullscreen")}
        # make the window the focused one the way an AI client would (and so list_windows reports it)
        r = cls.srv.rpc("tools/call", {"name": "focus_window", "arguments": {"query": cls.title, "screenshot": False}})["result"]
        RESULTS[cls.CONFIG]["focus_window"] = text(r)[:300]
        time.sleep(0.6)
        cls.after_ready()

    @classmethod
    def on_visible(cls):
        """Called once, as soon as the Qt window is mapped."""

    @classmethod
    def after_ready(cls):
        pass

    @classmethod
    def _print_results(cls):
        print("\nQT LIVE RESULTS (%s):\n%s" % (cls.CONFIG, json.dumps(RESULTS.get(cls.CONFIG, {}), indent=1,
                                                                    ensure_ascii=False)))

    # ---------------------------------------------------------- clipboard --
    @classmethod
    def _read_clipboard(cls):
        r = cls.srv.rpc("tools/call", {"name": "clipboard_read", "arguments": {}})["result"]
        t = text(r)
        if r.get("isError") or t.startswith("The clipboard is empty"):
            return None
        return t

    @classmethod
    def _restore_clipboard(cls):
        if cls.orig_clip is None:
            RESULTS.setdefault(cls.CONFIG, {})["clipboard_restore"] = "original was empty/non-text: not restorable"
            return
        try:
            r = cls.srv.rpc("tools/call", {"name": "clipboard_write", "arguments": {"text": cls.orig_clip}},
                            timeout=20)["result"]
            now = cls._read_clipboard()
            RESULTS.setdefault(cls.CONFIG, {})["clipboard_restore"] = "ok" if now == cls.orig_clip else \
                "MISMATCH after restore (isError=%s)" % r.get("isError")
        except Exception as e:  # noqa: BLE001
            RESULTS.setdefault(cls.CONFIG, {})["clipboard_restore"] = "FAILED: %r" % e

    # ------------------------------------------------------------ helpers --
    def setUp(self):
        if self.aborted:
            self.fail("aborted earlier, no further input is sent: " + self.aborted)
        self.begin()

    @property
    def st(self):
        return self.app.state()

    def tool(self, name, **args):
        r = self.srv.rpc("tools/call", {"name": name, "arguments": args}, timeout=120)
        if "error" in r:
            raise AssertionError("%s -> RPC error %r" % (name, r["error"]))
        return r["result"]

    def guard(self):
        """Refuse to send input unless the Qt window is the focused one."""
        cls = type(self)
        st = self.st
        if not self.app.alive():
            cls.aborted = "Qt app is gone"
            raise NotActive(cls.aborted)
        popup = bool(st and st.get("popups"))
        if not (st and st.get("visible") and st.get("title") == self.title and (st.get("active") or popup)):
            cls.aborted = "Qt window is not the active window (state: %r)" % (
                st and {k: st.get(k) for k in ("title", "active", "visible", "popups")})
            raise NotActive(cls.aborted)
        t = text(self.tool("list_windows"))
        if "window(s)" in t and "focus state not reported" not in t:
            mine = [ln for ln in t.splitlines() if self.title in ln]
            if not mine:
                cls.aborted = "list_windows does not list the test window:\n" + t[:600]
                raise NotActive(cls.aborted)
            if not mine[0].startswith("* ") and not popup:
                cls.aborted = "list_windows says the test window is not focused:\n" + t[:600]
                raise NotActive(cls.aborted)
            RESULTS[self.CONFIG]["list_windows_focus_checked"] = True
        else:
            RESULTS[self.CONFIG]["list_windows_focus_checked"] = "unavailable: " + t[:100]

    def act(self, **a):
        """One `computer` input action through the MCP server (guarded); -> the tool's text."""
        self.guard()
        a.setdefault("screenshot", False)
        r = self.tool("computer", **a)
        t = text(r)
        self.assertFalse(r.get("isError"), "%s failed: %s" % (a, t))
        return t

    def wait(self, pred, what, timeout=5.0):
        end = time.monotonic() + timeout
        st = None
        while time.monotonic() < end:
            st = self.st
            try:
                if st and pred(st):
                    return st
            except (KeyError, IndexError, TypeError):
                pass
            time.sleep(0.05)
        self.fail("timed out waiting for %s; state: %s" % (what, json.dumps(
            {k: st.get(k) for k in ("line", "text", "button_clicks", "checked", "combo", "slider", "menu",
                                    "ctx", "list", "popups", "focus", "active", "mouse_buttons")} if st else None,
            ensure_ascii=False)[:1500]))

    def begin(self):
        # the previous test's last gesture must be fully processed by the app first: a reset that
        # overtakes a still-queued button release (e.g. the end of a slider drag) is undone by it
        self.wait(lambda s: s["mouse_buttons"] == 0 and not s["slider"]["down"], "no button held (previous gesture done)")
        self.app.cmd("reset")
        self.wait(lambda s: s["line"]["text"] == "" and not s["popups"] and s["button_clicks"] == 0
                  and s["combo"]["index"] == 0 and not s["checked"] and s["slider"]["value"] == 0,
                  "reset")
        time.sleep(0.15)

    def shot_xy(self, grect, fx=0.5, fy=0.5):
        """Global logical rect [x,y,w,h] -> screenshot px of its (fx, fy) point (checked to be in the window)."""
        st = self.st
        sx, sy, sw, sh = st["screen"]["rect"]
        gx, gy = grect[0] + grect[2] * fx, grect[1] + grect[3] * fy
        wx, wy, ww, wh = st["window"]["rect"]
        self.assertTrue(wx <= gx < wx + ww and wy <= gy < wy + wh,
                        "target %r outside the test window %r -- refusing" % ((gx, gy), st["window"]["rect"]))
        return [int(round((gx - sx) * self.W / sw)), int(round((gy - sy) * self.H / sh))]

    def at(self, name, fx=0.5, fy=0.5):
        return self.shot_xy(self.st["widgets"][name], fx, fy)

    def click(self, name, fx=0.5, fy=0.5, action="left_click"):
        return self.act(action=action, coordinate=self.at(name, fx, fy))

    def popup_item(self, cls_name, key):
        for p in self.st["popups"]:
            for group in ("actions", "items"):
                if key in p.get(group, {}):
                    return p[group][key]
        return None

    def focus_line(self):
        self.click("line")
        self.wait(lambda s: s["focus"] == "line", "line edit focus")

    def type_into(self, widget, s, expect=None):
        self.click(widget)
        self.wait(lambda st: st["focus"] == widget, widget + " focus")
        out = self.act(action="type", text=s)
        RESULTS[self.CONFIG]["last_type_output"] = out[:300]
        key = "line" if widget == "line" else "text"
        exp = s if expect is None else expect
        try:
            st = self.wait(lambda st: st[key]["text"] == exp, "%s text == %r" % (widget, exp), timeout=6)
        except AssertionError as e:
            raise AssertionError("%s\n[type tool said: %s]" % (e, out[:300])) from None
        return out, st

    # ------------------------------------------------------------- tests --
    def test_00_window_where_expected(self):
        """Window geometry from the app agrees with a real screenshot; list_windows sees it focused."""
        self.guard()
        st = self.st
        self.assertEqual(st["platform"], self.PLATFORM)
        r = self.tool("computer", action="screenshot")
        imgs = images(r)
        self.assertTrue(imgs, "no screenshot image")
        pb = pixbuf(imgs[0])
        W, H, n, rs, px = pb.get_width(), pb.get_height(), pb.get_n_channels(), pb.get_rowstride(), pb.get_pixels()
        self.assertEqual((W, H), (self.W, self.H))
        bx = self.st["widgets"]["button"]
        x0, y0 = self.shot_xy(bx, 0, 0)
        x1, y1 = self.shot_xy(bx, 1, 1)
        xs, ys = [], []
        for y in range(0, H, 2):
            row = y * rs
            for x in range(0, W, 2):
                o = row + x * n
                if all(abs(px[o + i] - MAGENTA[i]) <= 45 for i in range(3)):
                    xs.append(x)
                    ys.append(y)
        self.assertGreater(len(xs), 50, "marker colour (the Click button) not found in the screenshot")
        bbox = (min(xs), min(ys), max(xs), max(ys))
        RESULTS[self.CONFIG]["button_bbox_shot"] = bbox
        RESULTS[self.CONFIG]["button_expected_shot"] = [x0, y0, x1, y1]
        for got, want in zip(bbox, (x0, y0, x1, y1)):
            self.assertLessEqual(abs(got - want), 8, "button in screenshot %r vs from app JSON %r" % (bbox, (x0, y0, x1, y1)))
        wl = text(self.tool("list_windows"))
        RESULTS[self.CONFIG]["list_windows_mine"] = [ln for ln in wl.splitlines() if self.title in ln]
        self.assertIn(self.title, wl)

    def test_01_button_click(self):
        self.click("button")
        self.wait(lambda s: s["button_clicks"] == 1, "1 click")
        self.click("button")
        self.wait(lambda s: s["button_clicks"] == 2, "2 clicks")
        self.click("button", action="right_click")           # a right click must not count as a click
        time.sleep(0.4)
        self.assertEqual(self.st["button_clicks"], 2)

    def test_02_type_turkish_line(self):
        out, st = self.type_into("line", TURKISH)
        RESULTS[self.CONFIG]["type_turkish"] = out[:200]
        self.assertEqual(st["line"]["text"], TURKISH)

    def test_03_type_punctuation_line(self):
        out, st = self.type_into("line", PUNCT)
        RESULTS[self.CONFIG]["type_punct"] = out[:200]
        self.assertEqual(st["line"]["text"], PUNCT)

    def test_04_type_emoji_line(self):
        out, st = self.type_into("line", EMOJI)
        RESULTS[self.CONFIG]["type_emoji"] = out[:200]
        self.assertEqual(st["line"]["text"], EMOJI)

    def test_05_type_text_edit_multiline(self):
        s = "Satır bir ğüşiöçı\nİkinci satır ĞÜŞÖÇ, ok!\n\tüçüncü 😀 (tab)"
        out, st = self.type_into("text", s)
        RESULTS[self.CONFIG]["type_multiline"] = out[:200]
        self.assertEqual(st["text"]["text"], s)

    def test_06_select_all_and_replace(self):
        self.type_into("line", "old text ğ")
        self.act(action="key", text="ctrl+a")
        self.wait(lambda s: s["line"]["selected"] == "old text ğ", "line select-all")
        self.act(action="type", text="yeni metin İ")
        self.wait(lambda s: s["line"]["text"] == "yeni metin İ", "line replaced")
        self.type_into("text", "satır 1\nsatır 2 ü")
        self.act(action="key", text="ctrl+a")
        self.wait(lambda s: s["text"]["selected"].replace(" ", "\n") == "satır 1\nsatır 2 ü", "text select-all")
        self.act(action="type", text="tek")
        self.wait(lambda s: s["text"]["text"] == "tek", "text replaced")

    def test_07_checkbox(self):
        self.click("check", 0.1, 0.5)
        self.wait(lambda s: s["checked"], "checked")
        self.click("check", 0.1, 0.5)
        self.wait(lambda s: not s["checked"], "unchecked")
        self.click("check", 0.1, 0.5)
        self.wait(lambda s: s["checked"], "checked again")

    def test_08_combo_pick(self):
        self.click("combo")
        self.wait(lambda s: any("Gamma" in p.get("items", {}) or "Gamma" in p.get("actions", {})
                                for p in s["popups"]), "combo popup")
        r = self.popup_item("combo", "Gamma")
        self.act(action="left_click", coordinate=self.shot_xy(r))
        self.wait(lambda s: s["combo"] == {"index": 2, "text": "Gamma"} and not s["popups"], "Gamma picked")
        self.click("combo")
        self.wait(lambda s: s["popups"], "combo popup 2")
        self.act(action="left_click", coordinate=self.shot_xy(self.popup_item("combo", "Delta")))
        self.wait(lambda s: s["combo"]["text"] == "Delta" and not s["popups"], "Delta picked")

    def test_09_slider_drag(self):
        sl = self.st["slider"]
        h, g = sl["handle"], sl["groove"]
        start = self.shot_xy(h)
        travel = g[2] - h[2]
        for want in (75, 20):
            cur = self.st["slider"]
            hh = cur["handle"]
            start = self.shot_xy(hh)
            endx = g[0] + h[2] / 2 + travel * want / 100.0
            end = self.shot_xy([endx, h[1] + h[3] / 2, 0, 0], 0, 0)
            self.act(action="left_click_drag", start_coordinate=start, coordinate=end)
            # done = released (the value already gets there during the drag, before the release)
            st = self.wait(lambda s: abs(s["slider"]["value"] - want) <= 2 and not s["slider"]["down"]
                           and s["mouse_buttons"] == 0, "slider ~%d, released" % want)
            RESULTS[self.CONFIG]["slider_%d" % want] = st["slider"]["value"]

    def test_10_file_menu(self):
        self.act(action="left_click", coordinate=self.shot_xy(self.st["menu"]["file_rect"]))
        self.wait(lambda s: any("Do Thing" in p.get("actions", {}) for p in s["popups"]), "File menu open")
        self.act(action="left_click", coordinate=self.shot_xy(self.popup_item("menu", "Do Thing")))
        self.wait(lambda s: s["menu"]["count"] == 1 and s["menu"]["last"] == "Do Thing" and not s["popups"],
                  "menu action triggered")
        self.act(action="left_click", coordinate=self.shot_xy(self.st["menu"]["file_rect"]))
        self.wait(lambda s: any("Other Thing" in p.get("actions", {}) for p in s["popups"]), "File menu open 2")
        self.act(action="left_click", coordinate=self.shot_xy(self.popup_item("menu", "Other Thing")))
        self.wait(lambda s: s["menu"]["count"] == 2 and s["menu"]["last"] == "Other Thing", "second action")

    def test_11_context_menu(self):
        self.click("ctx", 0.3, 0.5, action="right_click")
        self.wait(lambda s: any("Ctx Two" in p.get("actions", {}) for p in s["popups"]), "context menu open")
        self.act(action="left_click", coordinate=self.shot_xy(self.popup_item("ctx", "Ctx Two")))
        self.wait(lambda s: s["ctx"] == {"count": 1, "last": "Ctx Two"} and not s["popups"], "Ctx Two chosen")
        # a left click elsewhere dismisses a context menu without choosing anything
        self.click("ctx", 0.3, 0.5, action="right_click")
        self.wait(lambda s: s["popups"], "context menu open again")
        self.click("button")
        self.wait(lambda s: not s["popups"], "context menu dismissed")
        self.assertEqual(self.st["ctx"]["count"], 1)

    def test_12_list_scroll_and_click(self):
        self.assertEqual(self.st["list"]["scroll"], 0)
        self.act(action="scroll", coordinate=self.at("list"), scroll_direction="down", scroll_amount=5)
        s1 = self.wait(lambda s: s["list"]["scroll"] > 0, "list scrolled down")["list"]["scroll"]
        time.sleep(0.4)
        s1 = self.st["list"]["scroll"]
        self.act(action="scroll", coordinate=self.at("list"), scroll_direction="down", scroll_amount=10)
        s2 = self.wait(lambda s: s["list"]["scroll"] > s1, "list scrolled further")["list"]["scroll"]
        RESULTS[self.CONFIG]["list_scroll_positions"] = [s1, s2]
        time.sleep(0.4)
        row = self.st["list"]["first_visible_row"]
        x, y = self.at("list", 0.1, 0.0)
        self.act(action="left_click", coordinate=[x, y + 10])
        self.wait(lambda s: s["list"]["clicked"] != "", "list item clicked")
        clicked = self.st["list"]["clicked"]
        self.assertIn(clicked, ["Item %03d" % (row + k) for k in (0, 1)], clicked)
        self.act(action="scroll", coordinate=self.at("list"), scroll_direction="up", scroll_amount=50)
        self.wait(lambda s: s["list"]["scroll"] == 0, "list back to top")

    def test_13_double_and_triple_click_selection(self):
        s = "alpha beta gamma"
        self.type_into("line", s)
        st = self.st
        xs = st["line"]["char_x"]
        lr = st["widgets"]["line"]
        gx = (xs[6] + xs[10]) / 2.0                        # middle of "beta"
        pt = self.shot_xy([gx, lr[1] + lr[3] / 2.0, 0, 0], 0, 0)
        self.act(action="double_click", coordinate=pt)
        self.wait(lambda s: s["line"]["selected"] == "beta", "double click selects the word")
        self.act(action="triple_click", coordinate=pt)
        self.wait(lambda s: s["line"]["selected"] == "alpha beta gamma", "triple click selects the line")

    def test_14_key_combos_and_clipboard(self):
        base = "abc def ğ İ"
        self.type_into("line", base)
        # computer_batch: select-all + copy in one call
        self.guard()
        r = self.tool("computer_batch", actions=[{"action": "key", "text": "ctrl+a"},
                                                  {"action": "key", "text": "ctrl+c"}], screenshot=False)
        self.assertFalse(r.get("isError"), text(r))
        self.wait(lambda s: s["line"]["selected"] == base, "select-all")
        time.sleep(0.4)
        self.guard()
        clip = text(self.tool("clipboard_read"))
        self.assertEqual(clip, base, "clipboard after ctrl+c")
        self.act(action="key", text="BackSpace")
        self.wait(lambda s: s["line"]["text"] == "", "deleted")
        self.act(action="key", text="ctrl+z")
        self.wait(lambda s: s["line"]["text"] == base, "ctrl+z restored the text")
        # clipboard_write then ctrl+v replaces the selection
        pasted = "Pano ✓ çğ"
        self.guard()
        self.assertFalse(self.tool("clipboard_write", text=pasted).get("isError"))
        self.act(action="key", text="ctrl+a")
        self.act(action="key", text="ctrl+v")
        self.wait(lambda s: s["line"]["text"] == pasted, "ctrl+v pasted the clipboard_write text")
        # ctrl+x cuts, and a key sequence with repeat
        self.act(action="key", text="ctrl+a ctrl+x")
        self.wait(lambda s: s["line"]["text"] == "", "ctrl+x cut")
        self.guard()
        self.assertEqual(text(self.tool("clipboard_read")), pasted)
        self.act(action="key", text="a", repeat=3)
        self.wait(lambda s: s["line"]["text"] == "aaa", "repeat=3")


@unittest.skipUnless(LIVE, "live Qt test: set STEELHAND_LIVE=1 (injects real input!)")
class TestQtWayland(QtLiveTests, unittest.TestCase):
    """Native Wayland Qt on the live desktop (xcb through the session's XWayland if the plugin is missing)."""
    CONFIG = "wayland"
    PLATFORM = "wayland"

    @classmethod
    def configure(cls, qt_platform, plugins):
        from steelhand import env
        if env.session_type() != "wayland":
            raise unittest.SkipTest("not a Wayland session")
        app_env = dict(os.environ)
        if not has_wayland_plugin(plugins):
            RESULTS.setdefault(cls.CONFIG, {})["note"] = "Qt wayland plugin missing in %s: using xcb via XWayland" % plugins
            cls.PLATFORM = "xcb"
            if not app_env.get("DISPLAY"):
                raise unittest.SkipTest("no wayland plugin and no XWayland DISPLAY")
        else:
            app_env.pop("DISPLAY", None)         # prove it really is native Wayland
        senv = dict(os.environ)
        for k in ("STEELHAND_DISABLED", "STEELHAND_FAKE_BACKENDS", "STEELHAND_INDICATOR",
                  "STEELHAND_AUTO_SCREENSHOT", "STEELHAND_POINTER_INSTANT", "STEELHAND_INPUT_BACKEND",
                  "STEELHAND_SCREENSHOT_BACKEND", "STEELHAND_SESSION_TYPE"):
            senv.pop(k, None)
        senv["STEELHAND_INDICATOR_POSITION"] = "bottom"      # keep the Stop banner off the menu bar
        return {"app_env": app_env, "app_args": [], "server_env": senv}


@unittest.skipUnless(LIVE, "live Qt test: set STEELHAND_LIVE=1 (injects real input!)")
class TestQtX11Session(QtLiveTests, unittest.TestCase):
    """Qt/xcb on the live X11 desktop session (Xorg), Steel Hand with its default backends."""
    CONFIG = "x11-session"
    PLATFORM = "xcb"

    @classmethod
    def configure(cls, qt_platform, plugins):
        from steelhand import env
        if env.session_type() != "x11" or not os.environ.get("DISPLAY"):
            raise unittest.SkipTest("not an X11 session")
        senv = dict(os.environ)
        for k in ("STEELHAND_DISABLED", "STEELHAND_FAKE_BACKENDS", "STEELHAND_INDICATOR",
                  "STEELHAND_AUTO_SCREENSHOT", "STEELHAND_POINTER_INSTANT", "STEELHAND_INPUT_BACKEND",
                  "STEELHAND_SCREENSHOT_BACKEND", "STEELHAND_SESSION_TYPE"):
            senv.pop(k, None)
        senv["STEELHAND_INDICATOR_POSITION"] = "bottom"
        return {"app_env": dict(os.environ), "app_args": [], "server_env": senv}


@unittest.skipUnless(LIVE, "live Qt test: set STEELHAND_LIVE=1 (opens a nested X server window briefly)")
class TestQtNestedX(QtLiveTests, unittest.TestCase):
    """Qt/xcb inside a private nested X server; Steel Hand forced onto XTEST + Xlib + X11 clipboard."""
    CONFIG = "nested-x11"
    PLATFORM = "xcb"

    @classmethod
    def on_visible(cls):
        # The fake WM (it only publishes _NET_CLIENT_LIST / _NET_ACTIVE_WINDOW for list_windows and
        # focus_window) starts once the window is mapped, so the app's own start-up runs without a
        # WM exactly as before.
        cls.nested.start_fake_wm()

    @classmethod
    def configure(cls, qt_platform, plugins):
        from tests import x11_harness
        why = x11_harness.unavailable_reason()
        if why:
            raise unittest.SkipTest(why)
        x = x11_harness.NestedX(1280, 800)
        cls.addClassCleanup(x.stop)
        if shutil.which("setxkbmap"):
            subprocess.run(["setxkbmap", "-display", x.display, "tr", "-option", ""],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        cls.nested = x
        app_env = dict(os.environ, DISPLAY=x.display)
        app_env.pop("WAYLAND_DISPLAY", None)
        senv = dict(os.environ, DISPLAY=x.display, STEELHAND_SESSION_TYPE="x11", STEELHAND_INPUT_BACKEND="xtest",
                    STEELHAND_SCREENSHOT_BACKEND="xlib", STEELHAND_INDICATOR="0", STEELHAND_NO_CALIBRATION="1")
        senv.pop("WAYLAND_DISPLAY", None)
        for k in ("STEELHAND_DISABLED", "STEELHAND_FAKE_BACKENDS", "STEELHAND_AUTO_SCREENSHOT",
                  "STEELHAND_POINTER_INSTANT", "GDK_BACKEND"):
            senv.pop(k, None)
        return {"app_env": app_env, "app_args": ["--geometry", "auto"],
                "server_env": senv}

    def guard(self):
        if self.nested.proxy.p.poll() is not None:
            type(self).aborted = "the nested X server's seat-hiding Wayland proxy is gone"
            raise NotActive(self.aborted)
        super().guard()

    def test_15_host_input_isolated(self):
        """The real desktop's keyboard/pointer cannot reach the nested server: Xwayland has no
        seat (no xwayland-* devices), only XTEST drives its core devices."""
        from steelhand import keymap as km
        from tests import x11_harness
        devs = km.x11_devices(self.nested.display)
        RESULTS[self.CONFIG]["devices"] = [d["name"] for d in devs]
        self.assertEqual(x11_harness.host_input_devices(self.nested.display), [])
        self.assertTrue(any(d["name"] == "Virtual core XTEST keyboard" for d in devs), devs)
        self.assertTrue(any(d["name"] == "Virtual core XTEST pointer" for d in devs), devs)

if __name__ == "__main__":
    unittest.main(verbosity=2)
