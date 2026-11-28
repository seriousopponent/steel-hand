import ast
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
from steelhand import _x11, clipboard, env  # noqa: E402
from tests import x11_harness  # noqa: E402


def _helpers():
    res = set()
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                argv = f.read().split(b"\0")
        except OSError:
            continue
        if b"steelhand.clipboard" in argv and (b"--serve" in argv or b"--serve-x11" in argv):
            res.add(pid)
    return res


@unittest.skipUnless(os.environ.get("STEELHAND_LIVE") == "1",
                     "writes the user's REAL clipboard: opt-in with STEELHAND_LIVE=1")
class Clipboard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if env.session_type() != "wayland" and not os.environ.get("DISPLAY"):
            raise unittest.SkipTest("no graphical session")
        clipboard._active = None
        cls.orig = clipboard.get_text()

    @classmethod
    def tearDownClass(cls):
        if cls.orig is not None:
            clipboard.set_text(cls.orig)  # best effort restore of the user's clipboard (text only)
        else:
            clipboard.release_owned()     # it was empty / non-text: at least leave no test text behind

    def test_roundtrip_unicode(self):
        t = "steelhand test ünï 😀 \n\ttabs\n"
        self.assertTrue(clipboard.set_text(t))
        self.assertEqual(clipboard.get_text(), t)

    def test_large(self):
        t = ("0123456789abcdef" * 64 + "\n") * 600  # ~620 KB
        self.assertTrue(clipboard.set_text(t))
        self.assertEqual(clipboard.get_text(), t)

    def test_set_does_not_block_and_old_helper_exits(self):
        before = _helpers()                          # other Steel Hand sessions may own helpers too
        self.assertTrue(clipboard.set_text("first"))
        first = _helpers() - before
        t0 = time.time()
        self.assertTrue(clipboard.set_text("second"))
        self.assertLess(time.time() - t0, 3.0)
        time.sleep(0.5)
        self.assertEqual(clipboard.get_text(), "second")
        now = _helpers()
        self.assertEqual(first & now, set(), "OUR previous owner should have exited (%s -> %s)" % (first, now))
        self.assertEqual(len(now - before), 1)

    def test_release_owned_empties_the_clipboard(self):
        self.assertTrue(clipboard.set_text("to be released"))
        self.assertTrue(clipboard.release_owned())
        time.sleep(0.3)
        self.assertIsNone(clipboard.get_text())

    def test_no_stdout(self):
        code = ("import sys; sys.path.insert(0, %r); from steelhand import clipboard as c; "
                "c.set_text('x'); c.get_text()" % ROOT)
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=30)
        self.assertEqual(p.stdout, b"")

    def test_unavailable_returns_falsy(self):
        env = dict(os.environ, WAYLAND_DISPLAY="no-such-display")
        code = ("import sys; sys.path.insert(0, %r); from steelhand import clipboard as c; "
                "print(c.get_text(), c.set_text('x'))" % ROOT)
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(p.stdout.strip(), "None False")



# --------------------------------------------------------------------------- fake CLI backends
def _script(path, body):
    with open(path, "w") as f:
        f.write("#!/bin/sh\n" + body + "\n")
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)


class FakeCliBackends(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sh-clip-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.store = os.path.join(self.dir, "store")
        clipboard._active = None
        self.addCleanup(setattr, clipboard, "_active", None)

    def session(self, st, **extra):
        e = {"PATH": self.dir + ":/bin", "XDG_SESSION_TYPE": st, "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", "/tmp"),
             "HOME": os.environ.get("HOME", "/"), "XDG_CURRENT_DESKTOP": extra.pop("desktop", "sway")}
        e.update(extra)
        p = mock.patch.dict(os.environ, e, clear=True)
        p.start()
        self.addCleanup(p.stop)
        env.reset()
        self.addCleanup(env.reset)

    def test_wayland_without_data_control_uses_wl_clipboard(self):
        _script(os.path.join(self.dir, "wl-copy"), 'cat > "%s"' % self.store)
        _script(os.path.join(self.dir, "wl-paste"),
                '[ -s "%s" ] && /bin/cat "%s" || { echo "Nothing is copied" >&2; exit 1; }' % (self.store, self.store))
        self.session("wayland", WAYLAND_DISPLAY="no-such-display")
        self.assertIsNone(clipboard.get_text())          # empty -> None, not an error
        self.assertTrue(clipboard.set_text("héllo wl"))
        self.assertEqual(clipboard.get_text(), "héllo wl")
        self.assertEqual(clipboard.backend_info()["active"], "wl-clipboard")

    def test_set_false_if_readback_differs(self):
        _script(os.path.join(self.dir, "wl-copy"), "cat > /dev/null")  # swallows the text
        _script(os.path.join(self.dir, "wl-paste"), 'printf stale')
        self.session("wayland", WAYLAND_DISPLAY="no-such-display")
        self.assertFalse(clipboard.set_text("fresh"))

    def test_failed_verification_kills_the_owner(self):
        # an owner that keeps running (like a backgrounded wl-copy) but serves the wrong text
        pidf = os.path.join(self.dir, "pid")
        _script(os.path.join(self.dir, "wl-copy"), 'cat > /dev/null; echo $$ > "%s"; exec sleep 30' % pidf)
        _script(os.path.join(self.dir, "wl-paste"), 'printf stale')
        self.session("wayland", WAYLAND_DISPLAY="no-such-display")
        self.assertFalse(clipboard.set_text("fresh"))
        with open(pidf) as f:
            pid = int(f.read())
        time.sleep(0.2)
        self.assertFalse(os.path.exists("/proc/%d" % pid) and open("/proc/%d/stat" % pid).read().split()[2] != "Z",
                         "the unverified owner is still running")
        self.assertEqual(clipboard._owners, [])

    def _paste_store_or_stale(self):
        _script(os.path.join(self.dir, "wl-paste"),
                '[ -s "%s" ] && /bin/cat "%s" || printf stale' % (self.store, self.store))

    def _count(self):
        try:
            with open(os.path.join(self.dir, "count")) as f:
                return int(f.read())
        except OSError:
            return 0

    def test_late_readback_within_deadline_is_success(self):
        # gnome-shell under load: the new owner becomes visible only after ~0.5 s (the old check
        # gave up after 3 reads 0.1 s apart); the background owner keeps running like wl-copy's
        tmp = os.path.join(self.dir, "pending")
        _script(os.path.join(self.dir, "wl-copy"),
                'cat > "%s"; (sleep 0.5; mv "%s" "%s"; exec sleep 30) >/dev/null 2>&1 &' % (tmp, tmp, self.store))
        self._paste_store_or_stale()
        self.session("wayland", WAYLAND_DISPLAY="no-such-display")
        self.addCleanup(clipboard.release_owned)
        t0 = time.monotonic()
        self.assertTrue(clipboard.set_text("late"))
        self.assertGreater(time.monotonic() - t0, 0.45)
        self.assertEqual(clipboard.get_text(), "late")

    def test_write_undone_by_compositor_is_retried(self):
        # the first owner is cancelled at once (its process group is gone, old text still there):
        # a genuinely lost write -> a NEW owner is started, not a longer wait on the dead one
        cnt = os.path.join(self.dir, "count")
        _script(os.path.join(self.dir, "wl-copy"),
                'n=$(cat "%s" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "%s"\n'
                'if [ $n = 1 ]; then cat > /dev/null; exit 0; fi\n'
                'cat > "%s"; (exec sleep 30) >/dev/null 2>&1 &' % (cnt, cnt, self.store))
        self._paste_store_or_stale()
        self.session("wayland", WAYLAND_DISPLAY="no-such-display")
        self.addCleanup(clipboard.release_owned)
        t0 = time.monotonic()
        self.assertTrue(clipboard.set_text("second try"))
        self.assertEqual(self._count(), 2)
        self.assertLess(time.monotonic() - t0, 1.5, "a lost owner must be detected before the deadline")

    def test_write_that_never_shows_is_not_masked(self):
        # owner alive but the read-back never matches: False after the deadline, no retry storm
        cnt = os.path.join(self.dir, "count")
        _script(os.path.join(self.dir, "wl-copy"),
                'n=$(cat "%s" 2>/dev/null || echo 0); echo $((n+1)) > "%s"; cat > /dev/null; '
                '(exec sleep 30) >/dev/null 2>&1 &' % (cnt, cnt))
        _script(os.path.join(self.dir, "wl-paste"), "printf stale")
        self.session("wayland", WAYLAND_DISPLAY="no-such-display")
        clipboard.release_owned()   # owners left by earlier tests
        t0 = time.monotonic()
        self.assertFalse(clipboard.set_text("fresh"))
        el = time.monotonic() - t0
        self.assertGreaterEqual(el, clipboard._VERIFY_DEADLINE - 0.05)
        self.assertLess(el, clipboard._VERIFY_DEADLINE + 1.5)
        self.assertEqual(self._count(), 1)
        self.assertEqual(clipboard._owners, [])

    def test_release_owned_kills_our_owner(self):
        pidf = os.path.join(self.dir, "pid")
        _script(os.path.join(self.dir, "wl-copy"),
                'cat > "%s"; echo $$ > "%s"; exec sleep 30' % (self.store, pidf))
        _script(os.path.join(self.dir, "wl-paste"),
                '[ -s "%s" ] && /bin/cat "%s" || { echo "Nothing is copied" >&2; exit 1; }' % (self.store, self.store))
        self.session("wayland", WAYLAND_DISPLAY="no-such-display")
        self.addCleanup(clipboard.release_owned)
        self.assertTrue(clipboard.set_text("mine"))
        with open(pidf) as f:
            pid = int(f.read())
        self.assertTrue(clipboard.release_owned())
        time.sleep(0.2)
        alive = os.path.exists("/proc/%d" % pid) and open("/proc/%d/stat" % pid).read().split()[2] != "Z"
        self.assertFalse(alive)
        self.assertEqual(clipboard._owners, [])

    def test_owner_lifetime_is_one_hour(self):
        self.assertEqual(clipboard._SERVE_TIMEOUT, 3600)

    def test_x11_xclip_fallback_when_native_unavailable(self):
        _script(os.path.join(self.dir, "xclip"),
                'case "$*" in *-o*) [ -s "%s" ] && /bin/cat "%s" || { echo "Error: target STRING not available" >&2; exit 1; };; '
                '*) cat > "%s";; esac' % (self.store, self.store, self.store))
        self.session("x11", DISPLAY=":987")
        self.assertTrue(clipboard.set_text("via xclip"))
        self.assertEqual(clipboard.get_text(), "via xclip")
        self.assertEqual(clipboard.backend_info()["active"], "xclip/xsel")

    def test_nothing_available_is_falsy(self):
        self.session("x11", DISPLAY=":987")
        self.assertIsNone(clipboard.get_text())
        self.assertFalse(clipboard.set_text("x"))

    def test_chain_by_session(self):
        # GNOME: no data-control; wl-copy/wl-paste steal keyboard focus for each call, the XWayland
        # selection (bridged by Mutter) does not -> it comes before wl-clipboard
        self.session("wayland", desktop="GNOME", DISPLAY=":0", WAYLAND_DISPLAY="w")
        self.assertEqual(clipboard._chain(), ["wayland-data-control", "xwayland", "wl-clipboard"])
        self.session("wayland", desktop="KDE", DISPLAY=":0", WAYLAND_DISPLAY="w")
        self.assertEqual(clipboard._chain(), ["wayland-data-control", "wl-clipboard", "xwayland"])
        self.session("wayland", desktop="sway", DISPLAY=":0", WAYLAND_DISPLAY="w")
        self.assertEqual(clipboard._chain(), ["wayland-data-control", "wl-clipboard"])
        self.session("x11", DISPLAY=":0")
        self.assertEqual(clipboard._chain(), ["x11-native", "xclip/xsel"])
        self.assertFalse(clipboard.set_text(b"bytes"))  # type: ignore[arg-type]


# --------------------------------------------------------------------------- native X11 (nested server)
_REASON = x11_harness.unavailable_reason()


class _Requestor:
    """A hand-driven ICCCM requestor (own connection, window and property) for INCR tests."""

    def __init__(self, display: str):
        self.c = _x11.Conn.open(display)
        L = self.c.L
        self.win = L.XCreateSimpleWindow(self.c.dpy, self.c.root, 0, 0, 1, 1, 0, 0, 0)
        L.XSelectInput(self.c.dpy, self.win, _x11.PropertyChangeMask)
        self.prop = self.c.atom("SH_TEST_INCR")
        self.chunks: list[bytes] = []

    def start_incr(self, target: str = "UTF8_STRING", timeout: float = 5.0):
        """ConvertSelection; -> (reply type name, announced size).  Deletes the INCR property (= go)."""
        c = self.c
        c.L.XConvertSelection(c.dpy, c.atom("CLIPBOARD"), c.atom(target), self.prop, self.win, _x11.CurrentTime)
        c.flush()
        deadline = time.monotonic() + timeout
        while True:
            ev = c.wait_event(max(0.0, deadline - time.monotonic()))
            if ev is None:
                raise AssertionError("no SelectionNotify")
            if ev.type == _x11.SelectionNotify and ev.xselection.requestor == self.win:
                break
        if ev.xselection.property == 0:
            raise AssertionError("owner refused")
        atype, _fmt, val = c.get_property(self.win, self.prop, delete=True)
        c.flush()
        return c.atom_name(atype), (val[0] if val else None)

    def next_chunk(self, timeout: float = 5.0, expect_timeout: bool = False):
        """Wait for the owner's next write, read and delete it; b'' marks the end, None = nothing came."""
        c = self.c
        if not self.wait_new_value(timeout):
            if expect_timeout:
                return None
            raise AssertionError("INCR chunk did not arrive")
        _t, _f, val = c.get_property(self.win, self.prop, delete=True)
        c.flush()
        val = bytes(val or b"")
        if val:
            self.chunks.append(val)
        return val

    def wait_new_value(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            ev = self.c.wait_event(max(0.0, deadline - time.monotonic()))
            if ev is None:
                return False
            if ev.type == _x11.PropertyNotify and ev.xproperty.window == self.win \
                    and ev.xproperty.atom == self.prop and ev.xproperty.state == _x11.PropertyNewValue:
                return True

    def drain(self) -> bytes:
        while self.next_chunk():
            pass
        return self.data()

    def data(self) -> bytes:
        return b"".join(self.chunks)

    def close(self):
        self.c.close()


_DYING_REQUESTOR = r'''
import sys, time
sys.path.insert(0, %r)
from tests.test_clipboard import _Requestor
import os
r = _Requestor(os.environ["DISPLAY"])
r.start_incr()
r.next_chunk()
print("CHUNK", flush=True)
time.sleep(60)
''' % ROOT


@unittest.skipIf(_REASON, _REASON or "")
class NestedXClipboard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.before_helpers = _helpers()  # e.g. the long-lived owner of the user's real clipboard
        cls.x = x11_harness.NestedX(400, 300)
        try:
            cls.gtk = cls.x.client("Clip client", 10, 10, w=200, h=100)
        except BaseException:
            cls.x.stop()
            raise
        cls.patch = mock.patch.dict(os.environ, {"DISPLAY": cls.x.display, "STEELHAND_SESSION_TYPE": "x11"})
        cls.patch.start()
        env.reset()
        clipboard._active = None
        line = "ünï 😀 ✓ steel hand ∑ 漢字 " * 6 + "\n"
        cls.big = line * (8 * 1024 * 1024 // len(line.encode()) + 1)  # a bit over 8 MiB of UTF-8
        cls.big_bytes = cls.big.encode("utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.patch.stop()
        clipboard._active = None
        clipboard.release_owned()
        cls.x.stop()
        deadline = time.time() + 5
        while time.time() < deadline and _helpers() - cls.before_helpers:
            time.sleep(0.1)

    def test_1_empty_then_roundtrip_with_native_helper(self):
        self.assertIsNone(clipboard.get_text())
        t = "x11 ünï 😀\n\ttabs"
        self.assertTrue(clipboard.set_text(t))
        self.assertEqual(clipboard.backend_info()["active"], "x11-native")
        self.assertEqual(clipboard.get_text(), t)

    def test_2_real_gtk_client_reads_what_we_set(self):
        t = "for gtk ünï ✓"
        self.assertTrue(clipboard.set_text(t))
        self.assertEqual(self.gtk.clipboard_get(), t)
        big = ("0123456789abcdef" * 64 + "\n") * 600  # ~600 KB, one big request
        self.assertTrue(clipboard.set_text(big))
        self.assertEqual(self.gtk.clipboard_get(), big)

    def test_3_we_read_what_gtk_client_sets_including_incr(self):
        self.gtk.cmd("set from gtk ünï\\nline2")
        self.assertEqual(clipboard.get_text(), "from gtk ünï\nline2")
        self.assertEqual(self.gtk.cmd("setbig 6000000"), "OK")
        got = clipboard.get_text()
        self.assertEqual(got, "abcdefghij" * 600000)

    def _set_big(self):
        t0 = time.monotonic()
        self.assertTrue(clipboard.set_text(self.big))  # includes the full read-back verification
        took = time.monotonic() - t0
        self.assertLess(took, 3.0, "set_text of 8 MB took %.2fs" % took)
        return self._owner()

    def _owner(self):
        p = clipboard._owners[-1][0]
        self.assertIsNone(p.poll(), "the owner helper is not running")
        return p

    def test_4_incr_8mb_unicode_read_by_us_and_gtk(self):
        p = self._set_big()
        r = _Requestor(self.x.display)
        try:
            atype, size = r.start_incr()       # it really is served with INCR, total size announced
            self.assertEqual((atype, size), ("INCR", len(self.big_bytes)))
            self.assertEqual(r.drain(), self.big_bytes)
        finally:
            r.close()
        t0 = time.monotonic()
        self.assertEqual(clipboard.get_text(), self.big)
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertEqual(self.gtk.clipboard_get(), self.big)  # a real GTK requestor
        self.assertIsNone(p.poll())
        self.assertTrue(clipboard.set_text("small again ü"))  # small payloads: one property, as before
        self.assertEqual(clipboard.get_text(), "small again ü")

    def test_4b_oversized_payload_still_refused(self):
        self.assertTrue(clipboard.set_text("small"))
        self.assertFalse(clipboard.set_text("y" * (40 * 1024 * 1024)))  # > _MAX_BYTES (readers' cap)

    def test_6_two_concurrent_readers_both_get_everything(self):
        p = self._set_big()
        a, b = _Requestor(self.x.display), _Requestor(self.x.display)
        try:
            self.assertEqual(a.start_incr()[0], "INCR")
            self.assertEqual(b.start_incr()[0], "INCR")
            done = {a: False, b: False}
            while not all(done.values()):       # strictly interleaved: both transfers open at once
                for r in (a, b):
                    if not done[r]:
                        done[r] = r.next_chunk() == b""
            self.assertEqual(a.data(), self.big_bytes)
            self.assertEqual(b.data(), self.big_bytes)
        finally:
            a.close()
            b.close()
        # a real GTK client and our reader at the same time
        self.gtk.p.stdin.write("get\n")
        self.gtk.p.stdin.flush()
        self.assertEqual(clipboard.get_text(), self.big)
        line = self.gtk.readline(20)
        self.assertTrue(line.startswith("GET "), line[:100])
        self.assertEqual(ast.literal_eval(line[4:]), self.big)
        self.assertIsNone(p.poll())

    def test_7_requestor_dying_mid_transfer_does_not_wedge_owner(self):
        p = self._set_big()
        # (a) window destroyed in the same flush as "next chunk please" (the delete): the owner
        #     sees the delete first, writes to a window that no longer exists and gets BadWindow
        r = _Requestor(self.x.display)
        try:
            r.start_incr()
            r.next_chunk()
            self.assertTrue(r.wait_new_value())   # chunk 2 is there; we never read it
            r.c.L.XDeleteProperty(r.c.dpy, r.win, r.prop)
            r.c.L.XDestroyWindow(r.c.dpy, r.win)
            r.c.flush()
            r.c.take_errors()
        finally:
            r.close()
        # (b) a requestor process SIGKILLed mid-transfer
        k = subprocess.Popen([sys.executable, "-c", _DYING_REQUESTOR], stdout=subprocess.PIPE, text=True,
                             env=dict(os.environ, DISPLAY=self.x.display), start_new_session=True)
        try:
            self.assertEqual(k.stdout.readline().strip(), "CHUNK")
        finally:
            k.kill()
            k.wait()
            k.stdout.close()
        time.sleep(0.3)
        self.assertIsNone(p.poll(), "owner died")
        self.assertEqual(clipboard.get_text(), self.big)   # still serving, full data
        self.assertEqual(self.gtk.clipboard_get(), self.big)

    def test_8_stalled_requestor_is_dropped_others_unaffected(self):
        p = self._set_big()
        r = _Requestor(self.x.display)
        try:
            r.start_incr()
            first = r.next_chunk()
            self.assertTrue(first)
            # it now holds the property and never deletes it: other readers must still work
            self.assertEqual(clipboard.get_text(), self.big)
            self.assertTrue(r.wait_new_value())  # chunk 2 was written; we sit on it
            time.sleep(clipboard._INCR_STALL + 1.0)
            r.c.L.XDeleteProperty(r.c.dpy, r.win, r.prop)  # too late: "next chunk please"
            r.c.flush()
            self.assertFalse(r.wait_new_value(1.5), "the stalled transfer should have been dropped")
            self.assertIsNone(p.poll())
            self.assertEqual(clipboard.get_text(), self.big)
        finally:
            r.close()

    def test_5_old_owner_exits_when_replaced(self):
        self.assertTrue(clipboard.set_text("first"))
        first = _helpers() - self.before_helpers
        self.assertTrue(first)
        self.assertTrue(clipboard.set_text("second"))
        time.sleep(0.6)
        self.assertEqual(clipboard.get_text(), "second")
        self.assertFalse(first & (_helpers() - self.before_helpers), "previous owner process should have exited")


if __name__ == "__main__":
    unittest.main()
