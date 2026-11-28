"""The portal broker (steelhand/screen.py): portal Screenshot calls run in a detached child so
that a permission dialog answered after the server exited still has its file deleted.

Never touches the host's portal: every test sets STEELHAND_FAKE_PORTAL, so both the broker
child and the in-process fallback use the fixed fake steelhand._fakes.fake_portal_capture.
On a screen.py without the broker the tests fail in setUp, before any capture is attempted."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from steelhand import screen  # noqa: E402


def _wait(pred, timeout=10.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


def _alive(pid):
    try:
        with open("/proc/%d/stat" % pid) as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


class BrokerCase(unittest.TestCase):
    mode = "ok"

    def setUp(self):
        if not hasattr(screen, "_broker_capture") or not hasattr(screen, "_portal_impl"):
            self.fail("this screen.py has no portal broker")   # never fall through to a real portal call
        self.dir = tempfile.mkdtemp(prefix="sh-broker-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.log = os.path.join(self.dir, "calls.log")
        envp = mock.patch.dict(os.environ, {"STEELHAND_FAKE_PORTAL": self.mode, "STEELHAND_FAKE_PORTAL_DIR": self.dir,
                                            "STEELHAND_FAKE_LOG": self.log, "STEELHAND_PORTAL_BROKER": "1"})
        envp.start()
        self.addCleanup(envp.stop)
        for name, val in (("_IN_HELPER", False), ("_broker", None), ("_old_brokers", []),
                          ("_broker_cooldown_until", 0.0), ("_late_threads", []), ("_budget_end", None),
                          ("_portal_ok_once", True)):
            p = mock.patch.object(screen, name, val)
            p.start()
            self.addCleanup(p.stop)
        # belt and braces: this process must never reach the session bus here
        p = mock.patch.object(screen.Gio, "bus_get_sync", side_effect=AssertionError("real D-Bus used"))
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self._stop_brokers)

    def _stop_brokers(self):
        bs = ([screen._broker] if screen._broker else []) + list(screen._old_brokers)
        open(os.path.join(self.dir, "approve"), "w").close()   # release any pending fake late reply
        for b in bs:
            b.close()
        for b in bs:
            try:
                b.proc.wait(10)
            except subprocess.TimeoutExpired:
                b.proc.kill()      # only processes this test started
                b.proc.wait(5)

    def calls(self, name=None):
        try:
            with open(self.log) as f:
                rows = [json.loads(x) for x in f if x.strip()]
        except OSError:
            return []
        return [r for r in rows if name is None or r["call"] == name]

    def broker_pid(self):
        return screen._broker.proc.pid


class RoundTrip(BrokerCase):
    def test_capture_runs_in_the_broker_and_returns_its_file(self):
        p1 = screen._portal_capture()
        self.assertTrue(os.path.isfile(p1))
        self.assertTrue(p1.startswith(self.dir))
        pid = self.broker_pid()
        self.assertNotEqual(pid, os.getpid())
        p2 = screen._portal_capture()
        self.assertEqual(self.broker_pid(), pid)          # one long-lived broker, reused
        self.assertNotEqual(p1, p2)
        rows = self.calls("portal_capture")
        self.assertEqual([r["kw"]["pid"] for r in rows], [pid, pid])
        self.assertTrue(all(r["kw"]["helper"] for r in rows))   # in-process path inside the broker
        self.assertEqual(screen.pending_late_replies(), 0)

    def test_broker_is_detached_and_holds_no_inherited_fds(self):
        screen._portal_capture()
        pid = self.broker_pid()
        self.assertEqual(os.getsid(pid), pid)             # own session: survives a process-group kill
        fds = {int(n): os.readlink("/proc/%d/fd/%s" % (pid, n)) for n in os.listdir("/proc/%d/fd" % pid)}
        for n in (0, 1, 2):
            self.assertEqual(fds.get(n), "/dev/null")      # not the server's stdin/stdout/terminal
        rest = [t for n, t in fds.items() if n > 2]
        self.assertTrue(rest and all(t.startswith("socket:") or t.startswith("anon_inode:") for t in rest), fds)
        self.assertEqual(os.readlink("/proc/%d/cwd" % pid), "/")

    def test_concurrent_captures_are_serialised(self):
        out, errs = [], []

        def one():
            try:
                out.append(screen._portal_capture())
            except Exception as e:  # noqa: BLE001
                errs.append(e)
        ts = [threading.Thread(target=one) for _ in range(6)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        self.assertEqual(errs, [])
        self.assertEqual(len(set(out)), 6)
        self.assertTrue(all(os.path.isfile(p) for p in out))
        self.assertEqual({r["kw"]["pid"] for r in self.calls("portal_capture")}, {self.broker_pid()})

    def test_idle_broker_exits_promptly_on_eof(self):
        screen._portal_capture()
        b = screen._broker
        t0 = time.monotonic()
        screen.close_broker()
        self.assertLess(time.monotonic() - t0, 0.2)        # never blocks shutdown
        b.proc.wait(5)
        self.assertLess(time.monotonic() - t0, 3.0)

    def test_no_broker_inside_a_helper_process(self):
        with mock.patch.object(screen, "_IN_HELPER", True), mock.patch.object(screen.subprocess, "Popen") as pop:
            p = screen._portal_capture()
        pop.assert_not_called()
        self.assertIsNone(screen._broker)
        self.assertEqual(self.calls("portal_capture")[0]["kw"]["pid"], os.getpid())
        self.assertTrue(os.path.isfile(p))

    def test_opt_out(self):
        with mock.patch.dict(os.environ, {"STEELHAND_PORTAL_BROKER": "0"}), \
                mock.patch.object(screen.subprocess, "Popen") as pop:
            screen._portal_capture()
        pop.assert_not_called()


class Fallback(BrokerCase):
    def test_in_process_when_the_broker_cannot_start_then_retried(self):
        with mock.patch.object(screen.subprocess, "Popen", side_effect=OSError("no exec")):
            p = screen._portal_capture()
        self.assertTrue(os.path.isfile(p))
        self.assertEqual(self.calls("portal_capture")[0]["kw"]["pid"], os.getpid())
        self.assertIsNone(screen._broker)
        screen._portal_capture()                            # lazily started on the next capture
        self.assertIsNotNone(screen._broker)
        self.assertEqual(self.calls("portal_capture")[1]["kw"]["pid"], self.broker_pid())

    def test_in_process_when_the_broker_dies_at_start(self):
        with mock.patch.object(screen, "_helper_env",
                                  return_value=dict(os.environ, PYTHONPATH="/nonexistent-steelhand")):
            # without the package on PYTHONPATH the child dies at once -> EOF -> in-process
            t0 = time.monotonic()
            p = screen._portal_capture()
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertTrue(os.path.isfile(p))
        self.assertEqual(self.calls("portal_capture")[0]["kw"]["pid"], os.getpid())


class Crash(BrokerCase):
    mode = "crash"

    def test_in_process_when_the_broker_dies_mid_request(self):
        p = screen._portal_capture()
        self.assertTrue(os.path.isfile(p))
        rows = self.calls("portal_capture")
        self.assertTrue(rows[0]["kw"]["helper"])            # the broker got it and died ...
        self.assertEqual(rows[1]["kw"]["pid"], os.getpid())  # ... the server did it itself
        self.assertIsNone(screen._broker)


class Hang(BrokerCase):
    mode = "hang"

    def test_unanswered_request_is_bounded_and_its_late_file_is_deleted(self):
        os.environ["STEELHAND_FAKE_PORTAL_HANG_S"] = "4"
        with mock.patch.object(screen, "_portal_timeout", return_value=0.5), \
                mock.patch.object(screen, "_PORTAL_CALL_TIMEOUT", 0.3):
            t0 = time.monotonic()
            with self.assertRaises(screen.ScreenError) as cm:
                screen._portal_capture()
            took = time.monotonic() - t0
        self.assertIn("did not answer", str(cm.exception))
        self.assertLess(took, 0.5 + 0.3 + screen._BROKER_REPLY_SLACK + screen._BROKER_REPLY_GRACE + 1.5)
        old = screen._old_brokers[0]
        old.proc.wait(10)                                   # finishes the hung capture, then exits
        self.assertEqual([f for f in os.listdir(self.dir) if f.startswith("Screenshot")], [])


class Deny(BrokerCase):
    mode = "deny"

    def test_portal_errors_come_back_unchanged(self):
        with self.assertRaises(screen.ScreenError) as cm:
            screen._portal_capture()
        self.assertIn("denied/cancelled", str(cm.exception))
        self.assertIn("approve the screenshot permission dialog", str(cm.exception))
        self.assertIsNotNone(screen._broker)                # a portal error is not a broker failure


class LateReply(BrokerCase):
    mode = "late"

    def test_server_gone_with_a_pending_reply_broker_stays_and_deletes_the_file(self):
        with self.assertRaises(screen.ScreenError) as cm:
            screen._portal_capture()
        self.assertIn("approve the screenshot permission dialog", str(cm.exception))
        self.assertEqual(screen.pending_late_replies(), 1)   # counted on the broker side
        b = screen._broker
        t0 = time.monotonic()
        screen.close_broker()                                # the server goes away
        self.assertLess(time.monotonic() - t0, 0.2)
        time.sleep(0.7)
        self.assertIsNone(b.proc.poll())                     # still waiting for the dialog
        open(os.path.join(self.dir, "approve"), "w").close()  # the human approves, later
        b.proc.wait(10)
        written = self.calls("portal_late_written")
        self.assertEqual(len(written), 1)
        self.assertEqual(written[0]["kw"]["pid"], b.proc.pid)
        self.assertFalse(os.path.exists(written[0]["args"][0]))

    def test_broker_gives_up_after_the_late_wait_limit(self):
        with mock.patch.object(screen, "_LATE_REPLY_WAIT_S", 1.0):
            with self.assertRaises(screen.ScreenError):
                screen._portal_capture()
        b = screen._broker
        screen.close_broker()
        t0 = time.monotonic()
        b.proc.wait(10)
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertEqual(len(self.calls("portal_late_gave_up")), 1)
        self.assertEqual(self.calls("portal_late_written"), [])

    def test_server_sigkilled_the_late_file_is_still_deleted(self):
        # the real scenario: a whole server process dies hard while the dialog is open
        code = ("import os, signal, sys; sys.path.insert(0, %r)\n"
                "from steelhand import screen\n"
                "assert hasattr(screen, '_broker_capture')\n"
                "try:\n    screen._portal_capture()\nexcept screen.ScreenError:\n    pass\n"
                "print(screen._broker.proc.pid, screen.pending_late_replies(), flush=True)\n"
                "os.kill(os.getpid(), signal.SIGKILL)\n" % ROOT)
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL)
        self.assertEqual(p.returncode, -signal.SIGKILL, p.stderr)
        pid, pending = map(int, p.stdout.split())
        self.assertEqual(pending, 1)
        self.addCleanup(lambda: _alive(pid) and os.kill(pid, signal.SIGKILL))  # the broker we caused
        time.sleep(0.5)
        self.assertTrue(_alive(pid))                         # outlived the SIGKILLed server
        open(os.path.join(self.dir, "approve"), "w").close()
        self.assertTrue(_wait(lambda: not _alive(pid), 10))
        written = self.calls("portal_late_written")
        self.assertEqual([r["kw"]["pid"] for r in written], [pid])
        self.assertFalse(os.path.exists(written[0]["args"][0]))
        self.assertEqual([f for f in os.listdir(self.dir) if f.startswith("Screenshot")], [])


if __name__ == "__main__":
    unittest.main()
