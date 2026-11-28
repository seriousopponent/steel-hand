import glob
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from steelhand import env, screen  # noqa: E402
from tests import x11_harness  # noqa: E402

import gi  # noqa: E402

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, GLib  # noqa: E402


def _leftovers():
    rd = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
    return glob.glob(rd + "/steelhand-shot-*") + glob.glob("/tmp/screenshot-*.png")


class Reencode(unittest.TestCase):
    def test_png_with_alpha_to_jpeg_same_size(self):
        pb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 120, 80)
        pb.fill(0x336699FF)
        ok, png = pb.save_to_bufferv("png", [], [])
        big, *_ = screen.reencode(bytes(png), quality=90)
        small, mime, w, h = screen.reencode(bytes(png), quality=20)
        self.assertEqual((mime, w, h), ("image/jpeg", 120, 80))
        self.assertLessEqual(len(small), len(big))
        with self.assertRaises(screen.ScreenError):
            screen.reencode(b"not an image")

    def test_jpeg_encoder_never_gets_alpha(self):
        # gdk-pixbuf 2.44 + glycin (Fedora 45) writes an RGBA pixbuf as a GRAYSCALE JPEG: the
        # portal's RGBA PNG must be flattened to RGB before JPEG encoding, colours kept.
        pb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 40, 30)
        pb.fill(0xFF00FFFF)
        seen = []
        real = GdkPixbuf.Pixbuf.save_to_bufferv

        def spy(self_pb, kind, keys, vals):
            seen.append((kind, self_pb.get_has_alpha(), self_pb.get_n_channels()))
            return real(self_pb, kind, keys, vals)
        with mock.patch.object(GdkPixbuf.Pixbuf, "save_to_bufferv", spy):
            data, mime = screen._encode(pb, "jpeg", 90)
            screen._encode(pb, "png", 90)
        self.assertEqual(seen, [("jpeg", False, 3), ("png", True, 4)])   # PNG keeps the alpha
        ld = GdkPixbuf.PixbufLoader()
        ld.write(data)
        ld.close()
        r, g, b = ld.get_pixbuf().get_pixels()[:3]
        self.assertTrue(r > 200 and g < 50 and b > 200, (r, g, b))


class ScaledSizeMath(unittest.TestCase):
    def test_fit_never_upscales_and_keeps_long_edge(self):
        self.assertEqual(screen._fit(3200, 2000, 1568), (1568, 980))
        self.assertEqual(screen._fit(2000, 3200, 1568), (980, 1568))
        self.assertEqual(screen._fit(800, 600, 1568), (800, 600))

    def test_zoom_upscale_capped_at_2x(self):
        self.assertEqual(screen._fit(100, 50, 1568, allow_upscale=2.0), (200, 100))

    def test_bad_edge(self):
        with self.assertRaises(screen.ScreenError):
            screen._fit(10, 10, 0)


@unittest.skipUnless(os.environ.get("STEELHAND_LIVE") == "1",
                     "live screen test: set STEELHAND_LIVE=1 (captures the real desktop, may call the portal)")
class LiveScreen(unittest.TestCase):
    def setUp(self):
        self.before = set(_leftovers())
        screen._active = None
        screen._tried.clear()

    def tearDown(self):
        screen._active = None
        screen._tried.clear()
        self.assertEqual(set(_leftovers()) - self.before, set(), "temp files leaked")

    def test_screenshot_matches_scaled_size(self):
        w, h = screen.screen_size()
        self.assertGreater(w, 0)
        for m in (1568, 1000, 777, 5000):
            data, mime, iw, ih = screen.screenshot(max_long_edge=m)
            self.assertEqual((iw, ih), screen.scaled_size(m))
            self.assertEqual(max(iw, ih), min(m, max(w, h)))
            self.assertEqual(mime, "image/jpeg")
            self.assertEqual(data[:2], b"\xff\xd8")

    def test_png(self):
        data, mime, iw, ih = screen.screenshot(max_long_edge=640, fmt="png")
        self.assertEqual(mime, "image/png")
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")

    def test_decodes_with_the_reported_size(self):
        # robust on dark, locked or blank screens: decodability and dimensions, not byte size
        data, mime, iw, ih = screen.screenshot()
        ld = GdkPixbuf.PixbufLoader()
        ld.write(data)
        ld.close()
        pb = ld.get_pixbuf()
        self.assertEqual((pb.get_width(), pb.get_height()), (iw, ih))
        self.assertEqual((iw, ih), screen.scaled_size(1568))

    def test_reencode_keeps_pixel_size(self):
        data, mime, iw, ih = screen.screenshot(max_long_edge=640)
        out, m2, w2, h2 = screen.reencode(data, quality=30)
        self.assertEqual((m2, w2, h2), ("image/jpeg", iw, ih))
        self.assertEqual(out[:2], b"\xff\xd8")

    def test_zoom(self):
        data, mime, iw, ih = screen.zoom(0.0, 0.0, 0.25, 0.25)
        self.assertEqual(data[:2], b"\xff\xd8")
        w, h = screen.screen_size()
        self.assertEqual(max(iw, ih), min(1568, int(round(w * 0.25 * 2))) if w * 0.25 * 2 < 1568 else 1568)
        with self.assertRaises(screen.ScreenError):
            screen.zoom(0.5, 0.5, 0.5, 0.9)

    def test_bad_format(self):
        with self.assertRaises(screen.ScreenError):
            screen.screenshot(fmt="bmp")

    def test_repeated_quick(self):
        for _ in range(3):
            screen.screenshot(max_long_edge=400)

    def test_cli_fallback_path(self):
        if not shutil.which("cosmic-screenshot"):
            self.skipTest("cosmic-screenshot not installed")
        d = tempfile.mkdtemp()
        try:
            p = screen._cli_capture(d)
            self.assertTrue(os.path.getsize(p) > 1000)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_fallback_used_when_portal_fails(self):
        if env.desktop() != "cosmic" or not shutil.which("cosmic-screenshot"):
            self.skipTest("COSMIC-specific fallback chain")
        orig = screen._portal_capture
        screen._portal_capture = lambda: (_ for _ in ()).throw(screen.ScreenError("boom"))
        try:
            data, mime, w, h = screen.screenshot(max_long_edge=400)
            self.assertEqual(data[:2], b"\xff\xd8")
        finally:
            screen._portal_capture = orig

    def test_no_stdout_output(self):
        code = ("import sys; sys.path.insert(0, %r); from steelhand import screen; "
                "screen.screenshot(400); screen.zoom(0,0,.5,.5)" % ROOT)
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=60)
        self.assertEqual(p.stdout, b"")



# --------------------------------------------------------------------------- fake-tool chain tests
def _png(path, rgb=(51, 102, 153), size=(64, 48)):
    pb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, *size)
    pb.fill((rgb[0] << 24) | (rgb[1] << 16) | (rgb[2] << 8) | 0xFF)
    pb.savev(path, "png", [], [])


class FakeToolsCase(unittest.TestCase):
    """Fake screenshot binaries on a private PATH; real portal/Xlib are patched out or fail."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sh-faketools-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.png = os.path.join(self.dir, "src.png")
        _png(self.png)
        self.log = os.path.join(self.dir, "calls.log")
        screen._active = None
        screen._tried.clear()
        self.addCleanup(self._reset)
        self.portal_fail = mock.patch.object(screen, "_portal_capture",
                                             side_effect=screen.ScreenError("portal unavailable (test)"))
        self.portal_fail.start()
        self.addCleanup(self.portal_fail.stop)
        bus = mock.patch.object(screen, "_bus_name_owned", return_value=True)  # never ask the host's bus
        bus.start()
        self.addCleanup(bus.stop)
        icc = mock.patch.object(screen, "_image_copy_available", return_value=False)  # never capture the host
        icc.start()
        self.addCleanup(icc.stop)

    def _reset(self):
        screen._active = None
        screen._size_cache = None
        screen._tried.clear()
        env.reset()

    def tool(self, name, body, png=None):
        p = os.path.join(self.dir, name)
        with open(p, "w") as f:
            f.write("#!/bin/sh\necho \"%s $*\" >> %s\n%s\n" % (name, self.log, body.replace("@PNG@", png or self.png)))
        os.chmod(p, os.stat(p).st_mode | stat.S_IXUSR)
        return p

    def session(self, st, desktop="", **extra):
        e = {"PATH": self.dir, "XDG_SESSION_TYPE": st, "XDG_CURRENT_DESKTOP": desktop,
             "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "HOME": os.environ.get("HOME", "/")}
        e.update(extra)
        p = mock.patch.dict(os.environ, e, clear=True)
        p.start()
        self.addCleanup(p.stop)
        env.reset()

    def calls(self):
        return open(self.log).read().splitlines() if os.path.exists(self.log) else []


class WaylandChains(FakeToolsCase):
    def test_wlroots_uses_grim_and_remembers_it(self):
        self.tool("grim", '/bin/cp @PNG@ "$1"')
        self.session("wayland", "sway", WAYLAND_DISPLAY="wayland-test")
        data, mime, w, h = screen.screenshot(max_long_edge=1000, fmt="png")
        self.assertEqual((w, h), (64, 48))
        self.assertEqual(screen.backend_info()["active"], "grim")
        self.assertEqual(screen.backend_info()["order"][0], "grim")
        screen.screenshot()
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(screen.screen_size(), (64, 48))

    def test_kde_uses_spectacle_background_fullscreen(self):
        self.tool("spectacle", 'while [ $# -gt 0 ]; do [ "$1" = "-o" ] && o="$2"; shift; done; /bin/cp @PNG@ "$o"')
        self.session("wayland", "KDE")
        screen.screenshot()
        self.assertEqual(screen.backend_info()["active"], "spectacle")
        c = self.calls()[0]
        for flag in ("-b", "-n", "-f", "-o"):
            self.assertIn(" " + flag, c)

    def test_gnome_falls_through_portal_to_gnome_screenshot(self):
        self.tool("gnome-screenshot", 'while [ $# -gt 0 ]; do [ "$1" = "-f" ] && o="$2"; shift; done; /bin/cp @PNG@ "$o"')
        self.session("wayland", "ubuntu:GNOME")
        with mock.patch.object(screen, "_gnome_shell_capture", side_effect=screen.ScreenError("restricted")):
            screen.screenshot()
        info = screen.backend_info()
        self.assertEqual(info["active"], "gnome-screenshot")
        self.assertIn("portal", info["failures"])
        self.assertEqual(info["order"][:2], ["portal", "gnome-screenshot"])

    def test_gnome_shell_dbus_backend_in_chain(self):
        self.session("wayland", "GNOME")
        self.assertIn("gnome-shell", screen._order())
        self.session("wayland", "COSMIC")
        self.assertNotIn("gnome-shell", screen._order())

    def test_reprobe_when_active_backend_fails_later(self):
        self.tool("grim", '/bin/cp @PNG@ "$1"')
        self.session("wayland", "sway")
        screen.screenshot()
        self.assertEqual(screen.backend_info()["active"], "grim")
        self.tool("grim", "echo broken >&2; exit 1")
        alt = os.path.join(self.dir, "portal.png")
        _png(alt, (200, 10, 10), (32, 24))
        self.portal_fail.stop()
        with mock.patch.object(screen, "_portal_capture", return_value=shutil.copy(alt, alt + ".copy")):
            _d, _m, w, h = screen.screenshot()
        self.assertEqual((w, h), (32, 24))
        info = screen.backend_info()
        self.assertEqual(info["active"], "portal")
        self.assertIn("grim", info["failures"])
        self.portal_fail.start()

    def test_all_black_frame_is_skipped_but_returned_if_nothing_else(self):
        black = os.path.join(self.dir, "black.png")
        _png(black, (0, 0, 0))
        self.tool("grim", '/bin/cp @PNG@ "$1"', png=black)
        self.session("wayland", "sway")
        self.portal_fail.stop()
        good = os.path.join(self.dir, "good.png")
        _png(good, (10, 200, 10), (32, 24))
        with mock.patch.object(screen, "_portal_capture", side_effect=lambda: shutil.copy(good, good + ".c")):
            _d, _m, w, h = screen.screenshot()
        self.assertEqual((w, h), (32, 24), "non-black backend must win over the black frame")
        self.assertEqual(screen.backend_info()["active"], "portal")
        self.portal_fail.start()
        screen._active = None
        screen._tried.clear()
        _d, _m, w, h = screen.screenshot()  # grim black, portal fails: black frame is the honest answer
        self.assertEqual((w, h), (64, 48))

    def test_timeout_then_next_backend(self):
        self.tool("grim", "/bin/sleep 30")
        self.session("wayland", "sway")  # wlroots chain: grim, portal
        good = os.path.join(self.dir, "good.png")
        _png(good, (10, 200, 10), (32, 24))
        self.portal_fail.stop()
        self.addCleanup(self.portal_fail.start)
        with mock.patch.object(screen, "_CLI_TIMEOUT", 0.6), \
                mock.patch.object(screen, "_portal_capture", side_effect=lambda: shutil.copy(good, good + ".c")):
            t = time.time()
            screen.screenshot()
        self.assertLess(time.time() - t, 10)
        info = screen.backend_info()
        self.assertEqual(info["active"], "portal")
        self.assertIn("timed out", info["failures"]["grim"])

    def test_desktop_specific_tools_only_on_their_desktop(self):
        # gnome-screenshot on Weston / KWin hung for its whole timeout (21 s per capture)
        for t in ("gnome-screenshot", "spectacle", "cosmic-screenshot"):
            self.tool(t, "/bin/sleep 30")
        self.tool("grim", "exit 1")
        for desk, want in (("weston", set()), ("sway", set()), ("KDE", {"spectacle"}),
                           ("GNOME", {"gnome-screenshot"}), ("COSMIC", {"cosmic-screenshot"})):
            self.session("wayland", desk)
            got = set(screen._order()) & {"gnome-screenshot", "spectacle", "cosmic-screenshot"}
            self.assertEqual(got, want, desk)
        self.session("x11", "XFCE", DISPLAY=":987")   # on X11 they read the root window: any desktop
        self.assertTrue({"gnome-screenshot", "spectacle"} <= set(screen._order()))

    def test_gnome_screenshot_skipped_without_gnome_shell(self):
        # bare Mutter (no org.gnome.Shell.Screenshot): gnome-screenshot would only hang
        self.tool("gnome-screenshot", "/bin/sleep 30")
        self.session("wayland", "GNOME")
        with mock.patch.object(screen, "_bus_name_owned", return_value=False):
            self.assertNotIn("gnome-screenshot", screen._order())
        with mock.patch.object(screen, "_bus_name_owned", return_value=True):
            self.assertIn("gnome-screenshot", screen._order())

    def test_kde_tries_portal_before_spectacle(self):
        self.tool("spectacle", "exit 1")
        self.session("wayland", "KDE")
        self.assertEqual(screen._order()[:2], ["portal", "spectacle"])

    def test_weston_failure_is_fast_and_names_every_backend(self):
        self.tool("gnome-screenshot", "/bin/sleep 30")   # must not even be started
        self.tool("grim", 'echo "compositor doesn\'t support wlr-screencopy-unstable-v1" >&2; exit 1')
        self.session("wayland", "weston")
        t = time.monotonic()
        with self.assertRaises(screen.ScreenError) as cm:
            screen.screenshot()
        self.assertLess(time.monotonic() - t, 3)
        msg = str(cm.exception)
        self.assertIn("tried portal, grim", msg)
        self.assertIn("portal: portal unavailable (test)", msg)
        self.assertIn("grim: grim failed (rc=1): compositor doesn't support wlr-screencopy", msg)
        self.assertNotIn("gnome-screenshot", [c.split()[0] for c in self.calls()])

    def test_total_capture_time_is_bounded(self):
        self.tool("grim", "/bin/sleep 30")
        self.session("wayland", "sway", STEELHAND_SCREENSHOT_CMD="/bin/sh -c '/bin/sleep 30' {file}")
        with mock.patch.object(screen, "_CLI_TIMEOUT", 5.0), mock.patch.object(screen, "_CHAIN_BUDGET", 1.5):
            t = time.monotonic()
            with self.assertRaises(screen.ScreenError) as cm:
                screen.screenshot()
        self.assertLess(time.monotonic() - t, 3.0)
        msg = str(cm.exception)
        self.assertIn("custom: sh timed out after 1.5 s", msg)
        time.sleep(0.2)
        mine = []
        for pid in filter(str.isdigit, os.listdir("/proc")):
            try:
                with open("/proc/%s/cmdline" % pid, "rb") as f:
                    cmd = f.read()
                with open("/proc/%s/environ" % pid, "rb") as f:
                    ours = self.dir.encode() in f.read()
            except OSError:
                continue
            if ours and cmd.startswith(b"/bin/sleep\x0030"):
                mine.append(pid)
        self.assertEqual(mine, [], "a timed-out capture tool left its children running")
        self.assertIn("grim: not tried, the 1.5 s capture budget was used up", msg)

    def test_nothing_available_is_an_explicit_error(self):
        self.session("wayland", "sway")
        with self.assertRaises(screen.ScreenError) as cm:
            screen.screenshot()
        self.assertIn("portal", str(cm.exception))

    def test_no_session(self):
        self.session("tty")
        with mock.patch.object(env, "x11_display", return_value=None), mock.patch.object(env, "wayland_socket", return_value=None):
            with self.assertRaises(screen.ScreenError) as cm:
                screen.screenshot()
        self.assertIn("no graphical session", str(cm.exception))


class OverridesAndSafety(FakeToolsCase):
    def test_x11_tools_never_used_in_wayland_session(self):
        self.tool("scrot", '/bin/cp @PNG@ "$1"')
        self.tool("import", '/bin/cp @PNG@ "$3"')
        self.session("wayland", "sway", STEELHAND_SCREENSHOT_BACKEND="scrot")
        with self.assertRaises(screen.ScreenError) as cm:
            screen.screenshot()
        self.assertIn("not an X11 session", str(cm.exception))
        self.assertEqual(self.calls(), [])
        self.session("wayland", "sway", STEELHAND_SCREENSHOT_BACKEND="xlib")
        with self.assertRaises(screen.ScreenError):
            screen.screenshot()
        self.session("wayland", "sway")
        self.assertTrue(set(screen._order()).isdisjoint({"xlib", "import", "scrot", "maim", "xfce4-screenshooter"}))

    def test_x11_chain_xlib_fails_then_cli_tools(self):
        self.tool("scrot", '/bin/cp @PNG@ "$1"')
        self.session("x11", "XFCE", DISPLAY=":987")  # no such server: native Xlib must fail cleanly
        screen.screenshot()
        info = screen.backend_info()
        self.assertEqual(info["order"][0], "xlib")
        self.assertEqual(info["active"], "scrot")
        self.assertIn("xlib", info["failures"])

    def test_forced_backend(self):
        self.tool("grim", '/bin/cp @PNG@ "$1"')
        self.tool("spectacle", 'while [ $# -gt 0 ]; do [ "$1" = "-o" ] && o="$2"; shift; done; /bin/cp @PNG@ "$o"')
        self.session("wayland", "KDE", STEELHAND_SCREENSHOT_BACKEND="grim")
        screen.screenshot()
        self.assertEqual(screen.backend_info()["active"], "grim")
        self.assertEqual(screen.backend_info()["order"], ["grim"])

    def test_unknown_forced_backend(self):
        self.session("wayland", "KDE", STEELHAND_SCREENSHOT_BACKEND="nope")
        with self.assertRaises(screen.ScreenError) as cm:
            screen.screenshot()
        self.assertIn("valid:", str(cm.exception))

    def test_custom_command_runs_first(self):
        self.tool("grim", '/bin/cp @PNG@ "$1"')
        cmd = "/bin/cp %s {file}" % self.png
        self.session("wayland", "sway", STEELHAND_SCREENSHOT_CMD=cmd)
        screen.screenshot()
        self.assertEqual(screen.backend_info()["active"], "custom")
        self.assertEqual(screen.backend_info()["order"][0], "custom")
        self.assertEqual(self.calls(), [])  # grim never needed

    def test_custom_command_needs_placeholder(self):
        self.session("wayland", "sway", STEELHAND_SCREENSHOT_CMD="/bin/true", STEELHAND_SCREENSHOT_BACKEND="custom")
        with self.assertRaises(screen.ScreenError) as cm:
            screen.screenshot()
        self.assertIn("{file}", str(cm.exception))

    def test_no_tmp_leak(self):
        before = set(_leftovers())
        self.tool("grim", '/bin/cp @PNG@ "$1"')
        self.session("wayland", "sway")
        screen.screenshot()
        self.tool("grim", "exit 1")
        screen._active = None
        with self.assertRaises(screen.ScreenError):
            screen.screenshot()
        self.assertEqual(set(_leftovers()) - before, set())


class DoctorProbe(FakeToolsCase):
    """--doctor captures in a child process that outlives it while a portal request is unanswered
    (seen on GNOME 51: the dialog was approved after the doctor exited and ~/Pictures/Screenshot.png
    stayed behind, because the in-process reaper had died with the doctor)."""

    def test_probe_runs_in_a_child_process(self):
        self.session("wayland", "sway", STEELHAND_SCREENSHOT_BACKEND="custom",
                     STEELHAND_SCREENSHOT_CMD="/bin/cp %s {file}" % self.png)
        r = screen.doctor_probe(1000, timeout=60)
        self.assertNotIn("error", r)
        self.assertNotEqual(r["pid"], os.getpid())
        self.assertEqual(r["size"], [64, 48])
        self.assertEqual((r["shot"]["w"], r["shot"]["h"]), (64, 48))
        self.assertEqual(r["backend_info"]["active"], "custom")
        self.assertEqual(r["late_pending"], 0)

    def test_child_reports_at_once_then_waits_for_the_late_answer(self):
        import json
        import threading
        answered = threading.Event()
        late = threading.Thread(target=answered.wait, daemon=True)   # stands in for a reaper
        late.start()
        self.addCleanup(answered.set)

        def timed_out(*_a):
            screen._late_threads.append(late)
            raise screen.ScreenError("portal Screenshot timed out after 30s")

        r, w = os.pipe()
        self.addCleanup(os.close, r)
        with mock.patch.object(screen, "screen_size", timed_out), mock.patch.object(screen, "_late_threads", []), \
                mock.patch.object(screen, "_LATE_REPLY_WAIT_S", screen._LATE_REPLY_WAIT_S), \
                mock.patch.object(screen, "_IN_HELPER", False):
            child = threading.Thread(target=screen._probe_main, args=(w, 1568), daemon=True)
            child.start()
            res = json.loads(os.read(r, 65536).decode())
            self.assertIn("timed out", res["error"])
            self.assertEqual(res["late_pending"], 1)
            self.assertEqual(os.read(r, 10), b"")                    # reported and closed ...
            self.assertTrue(child.is_alive())                         # ... but still waiting
            self.assertEqual(screen._LATE_REPLY_WAIT_S, screen._PROBE_LATE_REPLY_WAIT_S)
            answered.set()
            child.join(5)
            self.assertFalse(child.is_alive())


class PortalMessages(unittest.TestCase):
    def test_first_call_timeout_is_longer_on_gnome_and_kde_but_bounded(self):
        with mock.patch.object(screen, "_portal_ok_once", False):
            for d in ("GNOME", "KDE"):
                with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": d}):
                    self.assertGreaterEqual(screen._portal_timeout(), 25)
                    self.assertLess(screen._portal_timeout(), screen._CHAIN_BUDGET)
            with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "COSMIC"}):
                self.assertEqual(screen._portal_timeout(), screen._PORTAL_TIMEOUT)
        with mock.patch.object(screen, "_portal_ok_once", True), mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "GNOME"}):
            self.assertEqual(screen._portal_timeout(), screen._PORTAL_TIMEOUT)

    def test_timeout_message_mentions_permission_dialog(self):
        class Bus:
            def get_unique_name(self):
                return ":1.99"

            def signal_subscribe(self, *a):
                return 1

            def signal_unsubscribe(self, *a):
                pass

            def call_sync(self, *a):
                return GLib.Variant("(o)", ("/org/freedesktop/portal/desktop/request/x/y",))

        with mock.patch.object(screen.Gio, "bus_get_sync", return_value=Bus()), \
                mock.patch.object(screen, "_broker_wanted", return_value=False), \
                mock.patch.object(screen, "_portal_timeout", return_value=1):
            with self.assertRaises(screen.ScreenError) as cm:
                screen._portal_capture()
        self.assertIn("approve the screenshot permission dialog", str(cm.exception))

    def test_late_approval_after_timeout_leaves_no_screenshot_behind(self):
        # seen on GNOME 51: the dialog was approved after the 30 s timeout and the portal wrote
        # ~/Pictures/Screenshot.png, which nobody deleted
        handle = "/org/freedesktop/portal/desktop/request/x/late"
        subs = []

        class Bus:
            def get_unique_name(self):
                return ":1.99"

            def signal_subscribe(self, _n, _i, _s, path, _a, _f, cb):
                subs.append((path, cb))
                return len(subs)

            def signal_unsubscribe(self, *a):
                pass

            def call_sync(self, *a):
                return GLib.Variant("(o)", (handle,))

        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        shot = os.path.join(d, "Screenshot.png")
        with mock.patch.object(screen.Gio, "bus_get_sync", return_value=Bus()), \
                mock.patch.object(screen, "_broker_wanted", return_value=False), \
                mock.patch.object(screen, "_portal_timeout", return_value=0.2), \
                mock.patch.object(screen, "_LATE_REPLY_WAIT_S", 5.0):
            with self.assertRaises(screen.ScreenError):
                screen._portal_capture()
        # [0] token path, [1] resubscribed real handle (call-scoped), [2] the late-reply reaper
        self.assertEqual([p for p, _cb in subs[1:]], [handle, handle])
        late = [subs[2][1]]
        open(shot, "wb").close()
        late[0](None, None, None, None, "Response",
                GLib.Variant("(ua{sv})", (0, {"uri": GLib.Variant("s", "file://" + shot)})))
        self.assertFalse(os.path.exists(shot))


# --------------------------------------------------------------------------- nested X server (real Xlib)
_REASON = x11_harness.unavailable_reason()


@unittest.skipIf(_REASON, _REASON or "")
class NestedXScreen(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.x = x11_harness.NestedX(800, 600)
        try:
            cls.red = cls.x.client("Alpha shot", 50, 60, w=400, h=300, color="#cc2222")
            cls.blue = cls.x.client("Beta shot", 500, 200, w=250, h=200, color="#2222cc")
            time.sleep(0.5)
        except BaseException:
            cls.x.stop()
            raise
        cls.patch = mock.patch.dict(os.environ, {"DISPLAY": cls.x.display, "STEELHAND_SESSION_TYPE": "x11"})
        cls.patch.start()
        env.reset()

    @classmethod
    def tearDownClass(cls):
        cls.patch.stop()
        cls.x.stop()
        screen._active = None
        screen._size_cache = None
        env.reset()

    def setUp(self):
        screen._active = None
        screen._tried.clear()
        screen._size_cache = None

    @staticmethod
    def px(pb, x, y):
        o = y * pb.get_rowstride() + x * pb.get_n_channels()
        return tuple(pb.get_pixels()[o:o + 3])

    def test_native_xlib_size_and_content(self):
        self.assertEqual(env.session_type(), "x11")
        t = time.time()
        pb = screen._capture_pixbuf()
        self.assertLess(time.time() - t, 2.0)
        self.assertEqual((pb.get_width(), pb.get_height()), (800, 600))
        self.assertEqual(screen.backend_info()["active"], "xlib")
        self.assertEqual(self.px(pb, 100, 100), (0xcc, 0x22, 0x22))   # red client: channel order is RGB, not BGR
        self.assertEqual(self.px(pb, 520, 210), (0x22, 0x22, 0xcc))   # blue client
        self.assertEqual(self.px(pb, 790, 590), (0, 0, 0))             # bare root
        self.assertEqual(screen.screen_size(), (800, 600))

    def test_screenshot_zoom_and_scaling(self):
        data, mime, w, h = screen.screenshot(max_long_edge=400)
        self.assertEqual((w, h, mime), (400, 300, "image/jpeg"))
        data, mime, w, h = screen.zoom(0.0, 0.0, 0.5, 0.5, max_long_edge=1000, fmt="png")
        self.assertEqual((w, h), (800, 600))  # 400x300 region, 2x cap
        self.assertEqual(data[:4], b"\x89PNG")

    def test_matches_imagemagick(self):
        if not shutil.which("import"):
            self.skipTest("ImageMagick import not installed")
        with mock.patch.dict(os.environ, {"STEELHAND_SCREENSHOT_BACKEND": "import"}):
            ref = screen._capture_pixbuf()
        screen._active = None
        mine = screen._capture_pixbuf()
        self.assertEqual((ref.get_width(), ref.get_height()), (mine.get_width(), mine.get_height()))
        for pt in ((100, 100), (520, 210), (790, 590), (5, 5)):
            self.assertEqual(self.px(ref, *pt), self.px(mine, *pt))

    def test_xlib_refused_when_session_is_wayland(self):
        with mock.patch.dict(os.environ, {"STEELHAND_SESSION_TYPE": "wayland"}):
            with self.assertRaises(screen.ScreenError):
                screen._xlib_capture("")


class DiagnosticsAndStdout(unittest.TestCase):
    def test_backend_info_shape(self):
        i = screen.backend_info()
        for k in ("active", "order", "failures", "session_type", "desktop"):
            self.assertIn(k, i)

    def test_no_stdout_with_forced_failure(self):
        code = ("import sys; sys.path.insert(0, %r); from steelhand import screen\n"
                "try: screen.screenshot()\nexcept Exception: pass" % ROOT)
        e = dict(os.environ, STEELHAND_SCREENSHOT_BACKEND="grim", PATH="/nonexistent")
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=60, env=e)
        self.assertEqual(p.stdout, b"")


if __name__ == "__main__":
    unittest.main()


class ImageCopyBackend(unittest.TestCase):
    """The built-in ext-image-copy-capture backend: stitching and chain position (no compositor)."""

    def out(self, name, rect, size, color, order="bgra"):
        w, h = size
        px = bytes((color[2], color[1], color[0], 255)) if order == "bgra" else bytes(color + (255,))
        return {"name": name, "rect": rect, "size": size, "order": order, "stride": w * 4, "data": px * (w * h)}

    def test_stitches_outputs_like_a_full_desktop_capture(self):
        from steelhand import _wl
        outs = [self.out("A", (0, 0, 40, 20), (80, 40), (255, 0, 0)),          # scale 2
                self.out("B", (40, 0, 30, 10), (30, 10), (0, 0, 255), "rgba")]   # scale 1 -> upscaled
        with mock.patch.object(_wl, "capture_outputs", return_value=outs):
            pb = screen._image_copy_capture("/nonexistent")
        self.assertEqual((pb.get_width(), pb.get_height()), (140, 40))
        px = pb.get_pixels()
        rs = pb.get_rowstride()

        def at(x, y):
            return tuple(px[y * rs + x * 3:y * rs + x * 3 + 3])
        self.assertEqual(at(10, 10), (255, 0, 0))
        self.assertEqual(at(100, 10), (0, 0, 255))
        self.assertEqual(at(100, 30), (0, 0, 0))                      # below B: outside every output

    def test_unavailable_becomes_screen_error(self):
        from steelhand import _wl
        with mock.patch.object(_wl, "capture_outputs", side_effect=_wl.Unavailable("compositor lacks x")):
            with self.assertRaises(screen.ScreenError):
                screen._image_copy_capture("/nonexistent")

    def test_chain_position(self):
        self.assertEqual(screen._WAYLAND_REST[0], "ext-image-copy")
        self.assertEqual(screen._WAYLAND_CHAINS["wlroots"], ["grim", "ext-image-copy", "portal"])
        self.assertNotIn("ext-image-copy", screen._WAYLAND_CHAINS["gnome"] + screen._WAYLAND_CHAINS["kde"])

    def test_rgb_conversion(self):
        from steelhand import _wl
        self.assertEqual(_wl.to_rgb(bytes([1, 2, 3, 255, 4, 5, 6, 255]), "bgra", 8, 2, 1), bytes([3, 2, 1, 6, 5, 4]))
        self.assertEqual(_wl.to_rgb(bytes([1, 2, 3, 9, 0, 0, 0, 0]), "rgba", 8, 1, 1), bytes([1, 2, 3]))
