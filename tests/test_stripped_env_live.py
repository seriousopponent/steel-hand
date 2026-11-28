#!/usr/bin/env python3
"""LIVE: the server started the way Claude Desktop starts MCP servers on Linux -- a stripped
environment (HOME USER LOGNAME SHELL TERM=linux PATH only, cwd=$HOME) -- must recover the
graphical session (steelhand.env.recover_session_env) and work: --doctor says RESULT: OK on the
same desktop as this test's own session, and over MCP stdio a screenshot, clipboard read,
list_windows and list_applications succeed.  Opt-in:

    STEELHAND_LIVE=1 python3 -m unittest tests.test_stripped_env_live -v

No input is injected, the clipboard is only read, no window is opened or focused (the on-screen
indicator is turned off) and the kill switch is a temporary file.  With `env -i` from a shell the
parent chain still holds a full environment, so every other source is also checked on its own
(STEELHAND_ENV_SOURCES), plus a start re-parented away from this process tree (double fork + setsid)
as for a client whose ancestors carry nothing usable (Claude Desktop's Electron main process
overwrites its /proc environ).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from steelhand import env as shenv  # noqa: E402

LIVE = os.environ.get("STEELHAND_LIVE") == "1" or __name__ == "__main__"
LAUNCHER = os.path.join(ROOT, "bin", "steel-hand")
HOME = os.path.expanduser("~")

# re-parent: fork, setsid, fork again; the grandchild (reparented to the nearest subreaper) execs argv
_REPARENT = ("import os, sys\n"
             "if os.fork(): os._exit(0)\n"
             "os.setsid()\n"
             "if os.fork(): os._exit(0)\n"
             "os.execv(sys.argv[1], sys.argv[1:])\n")


def stripped_env(**extra) -> dict:
    """Exactly what Claude Desktop passes (observed in /proc/<server>/environ), plus `extra`."""
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    e = {"HOME": HOME, "USER": user, "LOGNAME": user, "SHELL": "/bin/bash", "TERM": "linux",
         "PATH": HOME + "/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}
    e.update(extra)
    return e


def slurp(path) -> str:
    with open(path) as f:
        return f.read()


def argv_for(args, reparent=False):
    a = [LAUNCHER] + list(args)
    return (["/usr/bin/python3", "-c", _REPARENT] + a) if reparent else a


@unittest.skipUnless(LIVE, "live test: set STEELHAND_LIVE=1 (reads the real screen and clipboard)")
class StrippedEnvironmentLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shenv.session_type() == "tty":
            raise unittest.SkipTest("needs a graphical session")
        cls.want_desktop = shenv.desktop()
        cls.tmp = tempfile.mkdtemp(prefix="steelhand-stripped-live-")
        cls.extra = {"STEELHAND_STOP_FILE": os.path.join(cls.tmp, "STOP"), "STEELHAND_INDICATOR": "off"}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def doctor(self, reparent=False, **extra):
        out = os.path.join(self.tmp, "doctor.txt")
        with open(out, "w") as f:
            p = subprocess.run(argv_for(["--doctor"], reparent), env=stripped_env(**self.extra, **extra),
                               cwd=HOME, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT, timeout=180)
        if reparent:   # the launcher runs detached: wait for its report
            import time
            end = time.monotonic() + 180
            while time.monotonic() < end and "RESULT:" not in slurp(out):
                time.sleep(0.2)
        text = slurp(out)
        self.assertEqual(p.returncode, 0, text[-3000:])
        return text

    def check_doctor(self, text, source_re):
        self.assertIn("RESULT: OK", text, text[-3000:])
        self.assertRegex(text, r"session env: started with a stripped environment; recovered \d+ variable")
        self.assertRegex(text, source_re)
        self.assertIn('"desktop": "%s"' % self.want_desktop, text)
        self.assertRegex(text, r"\[ok\]\s+screenshot: \d+x\d+")
        for var in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "XDG_SESSION_TYPE"):
            self.assertRegex(text, r"\n\s+%s=\S+\s+<- " % var)

    def test_doctor_default_sources(self):
        self.check_doctor(self.doctor(), r"session source: ")

    def test_doctor_reparented(self):
        t = self.doctor(reparent=True)
        self.check_doctor(t, r"session source: ")
        print("\nre-parented start used:", re.search(r"session source: ([^)]*\)?)", t).group(1))

    def test_doctor_each_non_ancestor_source(self):
        for src, pat in (("session", r"session source: (login|user manager) session \d+ process"),
                         ("systemd", r"session source: systemd user environment"),
                         ("loginctl", r"session source: loginctl/sockets")):
            with self.subTest(source=src):
                self.check_doctor(self.doctor(STEELHAND_ENV_SOURCES=src), pat)

    def mcp(self, reparent=False, **extra):
        p = subprocess.Popen(argv_for([], reparent), env=stripped_env(**self.extra, **extra), cwd=HOME,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        n = [0]

        def rpc(method, params=None):
            n[0] += 1
            m = {"jsonrpc": "2.0", "id": n[0], "method": method}
            if params is not None:
                m["params"] = params
            p.stdin.write((json.dumps(m) + "\n").encode())
            p.stdin.flush()
            while True:
                line = p.stdout.readline()
                if not line:
                    raise AssertionError("server exited")
                r = json.loads(line)
                if r.get("id") == n[0]:
                    return r

        try:
            rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                               "clientInfo": {"name": "stripped-live", "version": "1"}})
            p.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            p.stdin.flush()
            res = {}
            for name, args in (("computer", {"action": "screenshot"}), ("clipboard_read", {}),
                               ("list_windows", {}), ("list_applications", {})):
                r = rpc("tools/call", {"name": name, "arguments": args})["result"]
                txt = "\n".join(c.get("text", "") for c in r["content"] if c["type"] == "text")
                self.assertFalse(r.get("isError"), "%s: %s" % (name, txt[:1500]))
                res[name] = (r, txt)
            return res
        finally:
            try:
                p.stdin.close()
                p.wait(15)
            except Exception:  # noqa: BLE001
                p.kill()
                p.wait(5)
            p.stdout.close()

    def check_mcp(self, res):
        r, txt = res["computer"]
        self.assertTrue(any(c["type"] == "image" for c in r["content"]), txt)
        self.assertRegex(txt, r"Screenshot \d+x\d+")
        self.assertTrue(res["list_windows"][1].strip())
        self.assertTrue(res["list_applications"][1].strip())

    def test_mcp_tools_default_sources(self):
        self.check_mcp(self.mcp())

    def test_mcp_tools_without_ancestor_source(self):
        self.check_mcp(self.mcp(STEELHAND_ENV_SOURCES="session,systemd,loginctl"))


if __name__ == "__main__":
    unittest.main()
