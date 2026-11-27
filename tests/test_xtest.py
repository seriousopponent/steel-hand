"""steelhand.xtest: unit tests with a fake X connection + an opt-in LIVE test
inside a private nested (rootful) Xwayland server on display :8.

    python3 -m unittest tests.test_xtest -v                 # unit tests only
    STEELHAND_LIVE=1 python3 -m unittest tests.test_xtest -v  # + nested X server

The live part starts ``Xwayland :8`` (a window on the desktop for ~30 s), runs
the GTK harness inside it with GDK_BACKEND=x11 and injects through XTEST into
THAT server only: nothing can reach the real session.  The server, the harness
and their temp files are always cleaned up.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from steelhand import keymap as km  # noqa: E402
from steelhand import uinput as ui  # noqa: E402
from steelhand import xtest  # noqa: E402
from steelhand.input import InputController, InputError  # noqa: E402

LIVE = os.environ.get("STEELHAND_LIVE") == "1" or __name__ == "__main__"
NESTED_DISPLAY = ":8"
RESULTS: dict = {}


class FakeXT:
    def __init__(self, size=(1280, 800)):
        self.size = size
        self.log = []

    def screen_size(self):
        return self.size

    def motion(self, x, y):
        self.log.append(("motion", x, y))

    def button(self, b, down):
        self.log.append(("button", b, down))

    def key(self, kc, down):
        if not 8 <= kc <= 255:
            raise xtest.XTestError(22, "range")
        self.log.append(("key", kc, down))


class TestAdapters(unittest.TestCase):
    def test_keyboard_offsets_evdev_by_8(self):
        f = FakeXT()
        k = xtest.XTestKeyboard(f)
        k.emit([(ui.EV_KEY, 30, 1)])
        k.emit([(ui.EV_KEY, 30, 0)])
        self.assertEqual(f.log, [("key", 38, True), ("key", 38, False)])
        with self.assertRaises(xtest.XTestError):
            k.emit([(ui.EV_KEY, 248, 1)])      # KEY_MICMUTE -> X keycode 256

    def test_pointer_abs_to_root_pixels(self):
        f = FakeXT((1280, 800))
        p = xtest.XTestPointer(f)
        p.emit([(ui.EV_ABS, ui.ABS_X, 32768), (ui.EV_ABS, ui.ABS_Y, 32768)])
        p.emit([(ui.EV_ABS, ui.ABS_X, 65535), (ui.EV_ABS, ui.ABS_Y, 0)])
        p.emit([(ui.EV_ABS, ui.ABS_X, 0)])   # Y keeps its last value
        self.assertEqual(f.log, [("motion", 640, 400), ("motion", 1279, 0), ("motion", 0, 0)])

    def test_buttons_and_wheel(self):
        f = FakeXT()
        p = xtest.XTestPointer(f)
        for code, b in ((ui.BTN_LEFT, 1), (ui.BTN_MIDDLE, 2), (ui.BTN_RIGHT, 3),
                        (ui.BTN_SIDE, 8), (ui.BTN_EXTRA, 9)):
            f.log.clear()
            p.emit([(ui.EV_KEY, code, 1)])
            p.emit([(ui.EV_KEY, code, 0)])
            self.assertEqual(f.log, [("button", b, True), ("button", b, False)])
        f.log.clear()
        p.emit([(ui.EV_REL, ui.REL_WHEEL_HI_RES, -120), (ui.EV_REL, ui.REL_WHEEL, -1)])  # down
        p.emit([(ui.EV_REL, ui.REL_WHEEL, 2)])                                           # up x2
        p.emit([(ui.EV_REL, ui.REL_HWHEEL, 1), (ui.EV_REL, ui.REL_HWHEEL, -1)])          # right, left
        p.emit([(ui.EV_REL, ui.REL_WHEEL_HI_RES, 60)])                                   # ignored
        self.assertEqual([b for _k, b, d in f.log if d], [5, 4, 4, 7, 6])

    def test_motion_flushed_before_button(self):
        f = FakeXT((100, 100))
        p = xtest.XTestPointer(f)
        p.emit([(ui.EV_ABS, ui.ABS_X, 0), (ui.EV_ABS, ui.ABS_Y, 0)])
        f.log.clear()
        p.emit([(ui.EV_ABS, ui.ABS_X, 65535), (ui.EV_KEY, ui.BTN_LEFT, 1)])
        self.assertEqual(f.log, [("motion", 99, 0), ("button", 1, True)])


class TestBackendSelection(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop("STEELHAND_INPUT_BACKEND", None)

    def tearDown(self):
        self.env.stop()

    def choose(self, *, uinput_ok, session, xtest_ok=(True, ""), backend=None, display=None):
        c = InputController(backend=backend, display=display)
        with mock.patch.object(ui, "check_access", return_value=(uinput_ok, "NO-UINPUT")), \
                mock.patch.object(ui, "find_uinput", return_value="/dev/null"), \
                mock.patch.object(km, "session_type", return_value=session), \
                mock.patch.object(xtest, "available", return_value=xtest_ok):
            try:
                return c._choose_backend()
            finally:
                c.close()

    def test_uinput_preferred_everywhere(self):
        self.assertEqual(self.choose(uinput_ok=True, session="wayland")[0], "uinput")
        self.assertEqual(self.choose(uinput_ok=True, session="x11")[0], "uinput")

    def test_xtest_fallback_on_x11_only(self):
        self.assertEqual(self.choose(uinput_ok=False, session="x11")[0], "xtest")
        with self.assertRaises(InputError) as cm:
            self.choose(uinput_ok=False, session="wayland")
        self.assertIn("NO-UINPUT", str(cm.exception))
        with self.assertRaises(InputError) as cm:
            self.choose(uinput_ok=False, session="x11", xtest_ok=(False, "no XTEST ext"))
        self.assertIn("no XTEST ext", str(cm.exception))

    def test_env_override(self):
        os.environ["STEELHAND_INPUT_BACKEND"] = "xtest"
        self.assertEqual(self.choose(uinput_ok=True, session="x11")[0], "xtest")
        with self.assertRaises(InputError) as cm:       # XTEST cannot drive a Wayland desktop
            self.choose(uinput_ok=True, session="wayland")
        self.assertIn("XWayland", str(cm.exception))
        os.environ["STEELHAND_INPUT_BACKEND"] = "uinput"
        with self.assertRaises(InputError):
            self.choose(uinput_ok=False, session="x11")
        os.environ["STEELHAND_INPUT_BACKEND"] = "bogus"
        with self.assertRaises(InputError):
            self.choose(uinput_ok=True, session="x11")

    def test_explicit_display_allows_xtest_under_wayland(self):
        self.assertEqual(self.choose(uinput_ok=True, session="wayland", backend="xtest",
                                     display=":8")[0], "xtest")

    def test_unavailable_message_names_rules_file(self):
        with mock.patch.object(ui, "find_uinput", return_value="/dev/uinput"), \
                mock.patch.object(os, "access", return_value=False), \
                mock.patch.object(km, "session_type", return_value="wayland"):
            c = InputController()
            ok, why = c.available()
            c.close()
        self.assertFalse(ok)
        self.assertIn("60-steel-hand-uinput.rules", why)
        self.assertIn("udevadm control --reload", why)
        self.assertIn("udevadm trigger", why)
        self.assertIn("modprobe uinput", why)
        self.assertIn("log out", why)


# ------------------------------------------------------------------ live --
def _x11_lock_group(display: str, group: int):
    x = ctypes.CDLL("libX11.so.6")
    x.XOpenDisplay.restype = ctypes.c_void_p
    x.XOpenDisplay.argtypes = [ctypes.c_char_p]
    dpy = x.XOpenDisplay(display.encode())
    if not dpy:
        raise RuntimeError("cannot open " + display)
    try:
        x.XkbLockGroup.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]
        x.XkbLockGroup(dpy, 0x100, group)
        x.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x.XSync(dpy, 0)
    finally:
        x.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x.XCloseDisplay(dpy)


class NestedX:
    def __init__(self, display=NESTED_DISPLAY, geometry="1280x800", lifetime=180):
        self.display = display
        sock = f"/tmp/.X11-unix/X{display.lstrip(':')}"
        if os.path.exists(sock):
            raise unittest.SkipTest(f"display {display} already in use")
        exe = shutil.which("Xwayland")
        if not exe or not os.environ.get("WAYLAND_DISPLAY"):
            raise unittest.SkipTest("needs Xwayland inside a Wayland session")
        # behind the seat-hiding proxy: the real desktop's keyboard/pointer cannot reach it
        # (tests/x11_harness.py docstring: host modifiers otherwise stick in its core keyboard)
        from tests import x11_harness
        self.proxy = x11_harness.SeatlessProxy()
        xenv = dict(os.environ, WAYLAND_DISPLAY=self.proxy.path)
        xenv.pop("DISPLAY", None)
        self.proc = subprocess.Popen(["timeout", str(lifetime), exe, display, "-geometry", geometry,
                                      "-noreset", "-nolisten", "tcp"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=xenv)
        end = time.monotonic() + 10
        while time.monotonic() < end:
            if os.path.exists(sock) and xtest.available(display)[0]:
                break
            time.sleep(0.1)
        else:
            self.close()
            raise unittest.SkipTest("nested Xwayland did not start")
        x = xtest.XTest(display)
        self.size = x.screen_size()
        x.close()

    def env(self):
        e = dict(os.environ)
        e.pop("WAYLAND_DISPLAY", None)
        e.update(DISPLAY=self.display, GDK_BACKEND="x11")
        return e

    def setxkbmap(self, *args):
        subprocess.run(["setxkbmap", "-display", self.display, *args], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(3)
        self.proxy.stop()


@unittest.skipUnless(LIVE, "live nested-X test: set STEELHAND_LIVE=1 (opens a window briefly)")
class TestXTestNestedLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("setxkbmap"):
            raise unittest.SkipTest("setxkbmap not installed")
        from tests.test_input_live import Harness
        cls.x = NestedX()
        try:
            cls.x.setxkbmap("tr", "-option", "", "-option", "lv3:ralt_switch,compose:rctrl")
            W, H = cls.x.size
            cls.h = Harness(timeout=150, extra_args=("--geometry", f"{W}x{H}+0+0"), env=cls.x.env())
            cls.st = cls.h.wait_ready(timeout=12)
            cls.c = InputController(backend="xtest", display=cls.x.display)
            ok, why = cls.c.available()
            if not ok:
                raise unittest.SkipTest(why)
            # never touch the real clipboard from the nested test
            cls.c._paste_fallback = lambda chunk: False
            # Rootful Xwayland re-syncs modifier state with the HOST keyboard the
            # first time each modifier changes (seen as one phantom Alt press);
            # tap every modifier once so the measured part starts clean.
            for m in ("shift", "ctrl", "alt", "super"):
                cls.c.key(m)
                time.sleep(0.15)
            cls.c.key("shift ctrl alt super")
            time.sleep(0.3)
            cls.t_clean = time.monotonic()
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        for name in ("c", "h", "x"):
            obj = getattr(cls, name, None)
            if obj is not None:
                try:
                    obj.close()
                except Exception:  # noqa: BLE001
                    pass
        print("\nNESTED XTEST RESULTS:\n" + json.dumps(RESULTS, indent=1, ensure_ascii=False))

    def tearDown(self):
        self.c.release_all()

    def ev(self, t, kind=None):
        return self.h.events(t, kind)

    def test_01_motion_accuracy(self):
        W, H = self.x.size
        errs = []
        panel = self.st["widgets"]["panel"]
        for nx, ny in [(i / 6, j / 6) for i in range(7) for j in range(7)] + [(0.123, 0.877)]:
            ex = min(W - 1, int(round(nx * 65536)) * W // 65536)
            ey = min(H - 1, int(round(ny * 65536)) * H // 65536)
            if panel["x"] - 5 <= ex <= panel["x"] + panel["w"] + 5 and \
                    panel["y"] - 5 <= ey <= panel["y"] + panel["h"] + 5:
                continue
            t = self.h.mark()
            self.c.move(nx, ny)
            time.sleep(0.05)
            evs = [e for e in self.ev(t) if e["kind"] in ("motion", "enter")]
            self.assertTrue(evs, (nx, ny))
            # the user's real pointer crossing the nested window also produces
            # motion: judge by the closest event
            e = min(evs, key=lambda e: abs(e["x"] - ex) + abs(e["y"] - ey))
            errs.append(max(abs(e["x"] - ex), abs(e["y"] - ey)))
        RESULTS["motion"] = {"points": len(errs), "max_err_px": max(errs), "root": [W, H]}
        self.assertLessEqual(max(errs), 1.0)

    def test_06_glide_starts_at_real_pointer(self):
        """XQueryPointer: after 'the human' moves the pointer (another X client), the glide starts there."""
        import statistics
        W, H = self.x.size
        A, B, C = (0.15, 0.15), (0.85, 0.2), (0.6, 0.12)
        self.c.move(*A)
        human = xtest.XTest(self.x.display)            # a separate client: not tracked by the controller
        try:
            time.sleep(0.2)
            bx, by = int(B[0] * W), int(B[1] * H)
            human.motion(bx, by)
            human.sync()
            time.sleep(0.2)
            t = self.h.mark()
            self.c.move(*C)
            time.sleep(0.1)
            mot = self.ev(t, "motion")
            lat = []
            for _ in range(40):
                t0 = time.perf_counter()
                q = self.c._query_position(force=True)
                lat.append((time.perf_counter() - t0) * 1000)
        finally:
            human.close()
        lat.sort()
        first = mot[0]
        r = {"first_sample_px_from_B": max(abs(first["x"] - bx), abs(first["y"] - by)),
             "closest_px_to_A": min(max(abs(e["x"] - A[0] * W), abs(e["y"] - A[1] * H)) for e in mot),
             "query_now": q, "query_ms_median": round(statistics.median(lat), 3),
             "query_ms_p95": round(lat[37], 3), "method": self.c._pos_stats["method"]}
        RESULTS["real_position"] = r
        self.assertLessEqual(r["first_sample_px_from_B"], 3, r)
        self.assertGreater(r["closest_px_to_A"], 50, r)
        self.assertAlmostEqual(q[0], (int(C[0] * 65536) * W // 65536 + 0.5) / W, delta=1.0 / W)

    def test_02_clicks_and_scroll(self):
        r = {}
        for button, want in (("left", 1), ("middle", 2), ("right", 3), ("back", 8), ("forward", 9)):
            t = self.h.mark()
            self.c.click(0.7, 0.2, button=button)
            time.sleep(0.1)
            r[button] = [(e["type"], e["button"]) for e in self.ev(t, "button")]
            self.assertEqual(r[button], [("press", want), ("release", want)])
            time.sleep(0.45)
        t = self.h.mark()
        self.c.click(0.7, 0.3, count=3)
        time.sleep(0.1)
        r["triple"] = [e["type"] for e in self.ev(t, "button")]
        self.assertIn("2press", r["triple"])
        self.assertIn("3press", r["triple"])
        time.sleep(0.45)
        # (GDK/X11 reports Super as the raw Mod4 bit in button events)
        for mod, st in (("shift", {"shift"}), ("ctrl", {"ctrl"}), ("alt", {"alt"}),
                        ("super", {"super", "mod4"})):
            t = self.h.mark()
            self.c.click(0.75, 0.25, modifiers=[mod])
            time.sleep(0.1)
            evs = self.ev(t, "button")
            r[f"{mod}_click_state"] = evs[0]["state"] if evs else None
            self.assertTrue(evs and st & set(evs[0]["state"]), (mod, evs))
            time.sleep(0.45)
        sc = {}
        for kw, want in (({"dy": 3}, ("down", 3)), ({"dy": -2}, ("up", 2)), ({"dx": 2}, ("right", 2)),
                         ({"dx": -1}, ("left", 1)), ({"dy": 0.5}, ("down", 1))):
            t = self.h.mark()
            self.c.scroll(0.6, 0.6, **kw)
            time.sleep(0.15)
            evs = self.ev(t, "scroll")
            dirs = [e["direction"] for e in evs if e["direction"] != "smooth"]
            smooth = [e for e in evs if e["direction"] == "smooth"]
            sc[json.dumps(kw)] = {"discrete": dirs, "smooth": len(smooth)}
            self.assertEqual((dirs[0] if dirs else None, len(dirs)), want, (kw, evs))
        r["scroll"] = sc
        RESULTS["clicks_scroll"] = r

    def _press_events(self, combo, want=None):
        for attempt in (0, 1):
            before = self.host_focused()
            t = self.h.mark()
            self.c.key(combo)
            time.sleep(0.08)
            got = [(e["keyval"], e["state"]) for e in self.ev(t, "key") if e["type"] == "press"]
            stable = before is not False and self.host_focused() is not False
            if want is None or (got and got[-1][0] == want) or stable or attempt:
                return got
            RESULTS.setdefault("retried_after_host_focus_loss", []).append(combo)
        return got

    def test_03_key_combos(self):
        self.h.cmd("clear")
        self.h.cmd("focus-text")
        time.sleep(0.1)
        r = {}
        for combo, want in (("Return", "Return"), ("Tab", "Tab"), ("F5", "F5"), ("Home", "Home"),
                            ("esc", "Escape"), ("Page_Down", "Page_Down")):
            got = self._press_events(combo, want)
            r[combo] = got
            self.assertEqual(got[-1][0], want)
        for combo, key, mods in (("ctrl+a", "a", {"ctrl"}), ("alt+x", "x", {"alt"}),
                                 ("super+e", "e", {"super"}), ("ctrl+alt+t", "t", {"ctrl", "alt"}),
                                 ("ctrl+shift+ı", "I", {"ctrl", "shift"})):
            got = self._press_events(combo, key)
            r[combo] = got
            self.assertEqual(got[-1][0], key, (combo, got))
            self.assertTrue(mods <= set(got[-1][1]), (combo, got))
        RESULTS["keys"] = r

    def host_focused(self) -> bool | None:
        """Is the nested server's window the focused window of the REAL desktop?
        (When the user clicks elsewhere, rootful Xwayland re-syncs keyboard state
        with the host, which corrupts an in-flight test step.)"""
        try:
            from steelhand import apps
            wins = [w for w in apps.list_windows() if w.get("title", "").endswith(self.x.display)]
            return bool(wins and wins[0].get("focused"))
        except Exception:  # noqa: BLE001
            return None

    def _type_once(self, text):
        self.h.cmd("clear")
        self.h.cmd("focus-text")
        time.sleep(0.15)
        before = self.host_focused()
        failed = self.c.type_text(text)
        time.sleep(0.3)
        return self.h.text(), failed, before is not False and self.host_focused() is not False

    def _type(self, text, expect=None):
        """Type; if the result is wrong AND the host focus moved meanwhile, retry once."""
        got, failed, stable = self._type_once(text)
        if expect is not None and (got, failed) != expect and not stable:
            RESULTS.setdefault("retried_after_host_focus_loss", []).append(text)
            got, failed, _ = self._type_once(text)
        return got, failed

    def test_04_typing_layouts(self):
        r = {}
        full = ("Merhaba Dünya! ğüşıöç ĞÜŞİÖÇ iİıI @€#{}[]\\|~ ABCxyz 0123456789 "
                ".,;:!?'\"()<>=+-*/_%&$^`é ß\nikinci satır\tsekme\n")
        # tr (+ AltGr, compose key on right ctrl)
        self.x.setxkbmap("tr", "-option", "", "-option", "lv3:ralt_switch,compose:rctrl")
        self.c._get_keymap(refresh=True)
        got, failed = self._type(full, (full, []))
        r["tr"] = {"ok": got == full and not failed, "failed": failed,
                   "keymap": self.c.keymap_info()["layouts"]}
        self.assertEqual((got, failed), (full, []))
        got, failed = self._type("→ ñ č", ("→ ñ č", []))
        r["tr_compose"] = {"got": got, "failed": failed}
        self.assertEqual((got, failed), ("→ ñ č", []))
        got, failed = self._type("aжb😀c", ("abc", ["ж", "😀"]))
        r["tr_unmappable"] = {"got": got, "failed": failed}
        self.assertEqual((got, failed), ("abc", ["ж", "😀"]))
        # us
        self.x.setxkbmap("us", "-option", "")
        self.c._get_keymap(refresh=True)
        ascii_ = "Hello World! @#{}[]|~ 0123456789 .,;:?'\"()<>=+-*/_%&$^`\n"
        got, failed = self._type(ascii_ + "ğ", (ascii_, ["ğ"]))
        r["us"] = {"ok": got == ascii_ and failed == ["ğ"], "got": got, "failed": failed}
        self.assertEqual((got, failed), (ascii_, ["ğ"]))
        # us,tr with the active group switched by the X server state
        self.x.setxkbmap("us,tr", "-option", "")
        for group, text, want_failed in ((1, "ığüşöç İ @", []), (0, "abc ğ", ["ğ"])):
            _x11_lock_group(self.x.display, group)
            time.sleep(0.1)
            km_ = self.c._get_keymap(refresh=True)
            exp = text if not want_failed else text.replace("ğ", "")
            got, failed = self._type(text, (exp, want_failed))
            r[f"us,tr group {group}"] = {"active_group": km_.group, "known": km_.group_known,
                                         "got": got, "failed": failed}
            self.assertEqual((km_.group, km_.group_known), (group, True))
            self.assertEqual((got, failed), (exp, want_failed))
        _x11_lock_group(self.x.display, 0)
        RESULTS["typing"] = r

    def test_05_no_stuck_keys(self):
        pressed = {}
        for e in self.h.events(self.t_clean, "key"):
            pressed[e["keyval"]] = pressed.get(e["keyval"], 0) + (1 if e["type"] == "press" else -1)
        stuck = {k: v for k, v in pressed.items() if v > 0}
        RESULTS["stuck"] = stuck
        if stuck:
            RESULTS["stuck_trace"] = [(e["t"], e["type"], e["keyval"], e["hw"]) for e in
                                      self.h.events(self.t_clean) if e["kind"] == "key" and e["keyval"] in stuck]
            RESULTS["focus_trace"] = [(e["t"], e.get("active")) for e in self.h.events(0, "focus")]
        if stuck and RESULTS.get("retried_after_host_focus_loss"):
            self.skipTest(f"stuck {stuck} after host focus changes (rootful-Xwayland resync)")
        self.assertEqual(stuck, {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
