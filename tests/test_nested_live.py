#!/usr/bin/env python3
"""LIVE tests of Steel Hand's Wayland code paths against REAL compositors running nested as
windows in the current session (sway / labwc / Wayfire = wlroots, KWin, Mutter, Weston).

    STEELHAND_LIVE=1 python3 -m unittest tests.test_nested_live -v
    STEELHAND_NESTED_KINDS=sway,kwin  ... (subset)
    STEELHAND_NESTED_MULTI=0          ... skip the two-output classes (TestNestedMulti_*, wlroots)

Skipped unless STEELHAND_LIVE=1, a host Wayland session, and the root-less test prefix exists
(~/.local/share/steel-hand-testenv, see tests/nested_compositors.py).  Sends NO input: only
screenshots, zoom, clipboard (inside the nested session only), window list / focus, app launch
and the indicator helper.  Uses a scratch HOME and a scratch STEELHAND_STOP_FILE.
"""
from __future__ import annotations

import base64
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
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tests import nested_compositors as nc  # noqa: E402

LIVE = os.environ.get("STEELHAND_LIVE") == "1"
WANT = [k for k in (os.environ.get("STEELHAND_NESTED_KINDS") or ",".join(nc.KINDS)).split(",") if k]
BIN = {"sway": "sway", "labwc": "labwc", "wayfire": "wayfire", "weston": "weston", "kwin": "kwin_wayland", "mutter": "mutter",
       "gnome-shell": "gnome-shell"}
MAGENTA = (255, 0, 255)
ORANGE = (255, 122, 26)   # indicator default accent #ff7a1a
RESULTS: dict = {}

# What each nested compositor can be expected to support (real protocol / service availability,
# as found on 2026-11-27 with the noble packages): a capability marked False must fail GRACEFULLY
# (a clear tool error), never hang or return a wrong image.
CAPTURE = {"sway": True, "labwc": True, "wayfire": True, "gnome-shell": True,        # grim / gnome-screenshot
           "kwin": False,      # spectacle is refused by KWin's ScreenShot2 caller check in the prefix
           "mutter": False,    # bare mutter: no org.gnome.Shell.Screenshot, no screencopy, no portal
           "weston": False}    # weston: no screencopy protocol, no portal
WINLIST = {"sway": True, "labwc": True, "wayfire": True}   # zwlr_foreign_toplevel_manager_v1; KWin 5.27/Mutter/Weston: none
OVERLAY = {"sway": True, "labwc": True, "wayfire": True, "kwin": True}   # zwlr_layer_shell_v1
CLIP_WRITE = {"sway", "labwc", "wayfire", "kwin", "mutter", "gnome-shell"}   # weston: see test_04


def have(kind):
    return os.path.exists(os.path.join(nc.PREFIX, "usr", "bin", BIN[kind]))


def pixbuf_from(data=None, path=None):
    import gi
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf
    if path:
        return GdkPixbuf.Pixbuf.new_from_file(path)
    ld = GdkPixbuf.PixbufLoader()
    ld.write(data)
    ld.close()
    return ld.get_pixbuf()


def frac_color(pb, rgb, region=None, tol=40, step=3):
    """Fraction of sampled pixels within tol of rgb in region (x0, y0, x1, y1)."""
    W, H, n, rs = pb.get_width(), pb.get_height(), pb.get_n_channels(), pb.get_rowstride()
    px = pb.get_pixels()
    x0, y0, x1, y1 = region or (0, 0, W, H)
    hits = tot = 0
    for y in range(max(0, y0), min(H, y1), step):
        row = y * rs
        for x in range(max(0, x0), min(W, x1), step):
            o = row + x * n
            tot += 1
            if all(abs(px[o + i] - rgb[i]) <= tol for i in range(3)):
                hits += 1
    return hits / tot if tot else 0.0


class Server:
    """Steel Hand MCP server over stdio, inside the nested session."""

    def __init__(self, env):
        self.p = subprocess.Popen([sys.executable, "-m", "steelhand"], cwd=ROOT, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                                  start_new_session=True)
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.n = 0
        self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                "clientInfo": {"name": "nested-live", "version": "1"}})

    def _read(self):
        for line in self.p.stdout:
            self.q.put(json.loads(line))
        self.q.put(None)

    def rpc(self, method, params=None, timeout=90):
        self.n += 1
        msg = {"jsonrpc": "2.0", "id": self.n, "method": method}
        if params is not None:
            msg["params"] = params
        self.p.stdin.write((json.dumps(msg) + "\n").encode())
        self.p.stdin.flush()
        end = time.monotonic() + timeout
        while True:
            m = self.q.get(timeout=max(0.01, end - time.monotonic()))
            if m is None:
                raise AssertionError("server exited")
            if m.get("id") == self.n:
                return m

    def tool(self, tool_name, **args):
        r = self.rpc("tools/call", {"name": tool_name, "arguments": args})
        if "error" in r:
            raise AssertionError("rpc error: %r" % r["error"])
        return r["result"]

    def close(self):
        try:
            self.p.stdin.close()
            self.p.wait(10)
        except Exception:  # noqa: BLE001
            self.p.kill()
            self.p.wait(5)


def text(r):
    return "\n".join(c["text"] for c in r["content"] if c["type"] == "text")


def _wins(listing):
    """list_windows text -> {title: focused} ('* "title" | app: ...' marks the focused one)."""
    out = {}
    for ln in listing.splitlines():
        m = re.match(r'^([* ]) (".*?") \|', ln)
        if m:
            out[json.loads(m.group(2))] = m.group(1) == "*"
    return out


def images(r):
    return [base64.b64decode(c["data"]) for c in r["content"] if c["type"] == "image"]


class _NestedBase:
    KIND = ""

    @classmethod
    def setUpClass(cls):
        cls.res = RESULTS.setdefault(cls.KIND, {})
        cls.tmp = tempfile.mkdtemp(prefix="steelhand-nested-%s-" % cls.KIND)
        cls.home = os.path.join(cls.tmp, "home")
        data = os.path.join(cls.home, ".local", "share", "applications")
        os.makedirs(data)
        with open(os.path.join(data, "steelhand-nested-green.desktop"), "w") as f:
            f.write("[Desktop Entry]\nType=Application\nName=Steel Hand Nested Green\n"
                    "Exec=%s \"%s\" client lime SH-NESTED-GREEN steelhand-nested-green\n"
                    "Comment=nested live test window\n" % (sys.executable, os.path.abspath(nc.__file__)))
        with open(os.path.join(data, "steelhand-nested-broken.desktop"), "w") as f:
            f.write("[Desktop Entry]\nType=Application\nName=Steel Hand Nested Broken\n"
                    "Exec=sh -c 'echo nested-broken-start-failure >&2; exit 4'\n")
        cls.n = nc.Nested(cls.KIND, logdir=cls.tmp)
        cls.c = cls.srv = None
        try:
            cls.n.start()
            cls.c = cls.n.client("#ff00ff", "SH-NESTED-MAGENTA", "steelhand-nested-magenta")
            time.sleep(1.0)
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        for o in (cls.srv, cls.c):
            if o is not None:
                try:
                    o.close()
                except Exception:  # noqa: BLE001
                    pass
        cls.n.stop()
        if os.environ.get("NESTED_KEEP_TMP") != "1":
            shutil.rmtree(cls.tmp, ignore_errors=True)

    # helpers
    def senv(self, **extra):
        e = self.n.env(HOME=self.home, STEELHAND_STOP_FILE=os.path.join(self.tmp, "STOP"),
                       XDG_CONFIG_HOME=os.path.join(self.home, ".config"),
                       XDG_DATA_HOME=os.path.join(self.home, ".local", "share"),
                       XDG_STATE_HOME=os.path.join(self.home, ".local", "state"),
                       NESTED_CLIENT_TIMEOUT="300")
        e.update(extra)
        return e

    def server(self):
        if type(self).srv is None:
            type(self).srv = Server(self.senv())
        return type(self).srv

    def grim(self, name):
        return pixbuf_from(path=self.n.capture(os.path.join(self.tmp, name + ".png")))

    def keep(self, name, data):
        with open(os.path.join(self.tmp, name + ".jpg"), "wb") as f:
            f.write(data)

    def note(self, key, val):
        self.res[key] = val

    # tests (numbered: unittest runs them alphabetically)
    def test_01_doctor(self):
        r = subprocess.run([sys.executable, "-m", "steelhand", "--doctor"], cwd=ROOT, env=self.senv(),
                           capture_output=True, text=True, timeout=120)
        out = r.stdout
        with open(os.path.join(self.tmp, "doctor.txt"), "w") as f:
            f.write(out + r.stderr)
        m = re.search(r'"desktop": "(\w+)"', out)
        sb = out[out.find("screen.backend_info()"):]
        bk = re.search(r'"active": "?([^",]+)"?,', sb)
        self.note("doctor", {"rc": r.returncode, "desktop": m and m.group(1),
                             "screenshot_backend": bk and bk.group(1),
                             "keymap_source": (re.search(r'"source_detail": "([^"]+)"', out) or [None, None])[1],
                             "indicator": (re.search(r'"backend": "([^"]+)"\s*}\s*$', out, re.M) or [None, None])[1],
                             "monitors": (re.search(r"^monitors: (.*)$", out, re.M) or [None, None])[1],
                             "lines": [ln for ln in out.splitlines() if ln.startswith(("[", "RESULT"))]})
        self.assertIn("RESULT:", out)

    def test_02_screenshot(self):
        s = self.server()
        t0 = time.monotonic()
        r = s.tool("computer", action="screenshot")
        imgs = images(r)
        if not CAPTURE.get(self.KIND):
            secs = time.monotonic() - t0
            self.note("screenshot", {"is_error": r.get("isError", False), "text": text(r)[:900],
                                     "seconds": round(secs, 1)})
            self.assertFalse(imgs)
            self.assertTrue(r.get("isError"), "capture failure must be a tool error")
            self.assertLess(secs, 5.0, "a capture that cannot succeed must fail fast")
            self.assertIn("tried ", text(r))
            return
        self.assertTrue(imgs, text(r))
        self.keep("mcp-screenshot", imgs[0])
        pb = pixbuf_from(imgs[0])
        ref = self.grim("ref") if self.KIND in nc.WLROOTS_KINDS else None
        f = frac_color(pb, MAGENTA)
        self.note("screenshot", {"text": text(r)[:300], "image": [pb.get_width(), pb.get_height()],
                                 "grim": ref and [ref.get_width(), ref.get_height()], "magenta_frac": round(f, 3)})
        self.assertGreater(f, 0.05, "the nested magenta client is not in the screenshot")
        if ref is not None:
            self.assertEqual((pb.get_width(), pb.get_height()), (ref.get_width(), ref.get_height()))

    def test_03_zoom(self):
        if not CAPTURE.get(self.KIND):
            self.skipTest("no capture backend on this compositor (see test_02)")
        s = self.server()
        r = s.tool("computer", action="screenshot")
        pb = pixbuf_from(images(r)[0])
        W, H = pb.get_width(), pb.get_height()
        z = s.tool("computer", action="zoom", region=[0, 0, W // 2, H // 2])
        zi = images(z)
        self.assertTrue(zi, text(z))
        self.keep("mcp-zoom", zi[0])
        zp = pixbuf_from(zi[0])
        self.note("zoom", {"text": text(z)[:200], "image": [zp.get_width(), zp.get_height()],
                           "magenta_frac": round(frac_color(zp, MAGENTA), 3)})

    def test_04_clipboard_roundtrip(self):
        """Client -> Steel Hand first: once Steel Hand (data-control) owns the selection, a client
        can only take it back with a NEWER input serial (wlroots rejects a set_selection whose serial
        is superseded), and this phase sends no input, so the order matters."""
        s = self.server()
        tok2 = "client->steelhand %s" % uuid.uuid4().hex[:8]
        st = self.c.set_clipboard(tok2)
        time.sleep(0.3)
        rd = text(s.tool("clipboard_read"))
        tok = "steelhand->nested %s ğüş✓" % uuid.uuid4().hex[:8]
        w = s.tool("clipboard_write", text=tok)
        got_client = self.c.get_clipboard()
        rd2 = text(s.tool("clipboard_read"))
        self.note("clipboard", {"client_set_active": st.get("active"), "server_read_of_client_text": rd[:120],
                                "write": text(w)[:120], "write_is_error": w.get("isError", False),
                                "client_read_of_server_text": got_client, "server_read_back": rd2[:120]})
        self.assertEqual(rd, tok2, "clipboard_read did not return the nested client's clipboard")
        self.assertFalse(w.get("isError"), text(w))
        self.assertEqual(rd2, tok, "clipboard_read did not read back clipboard_write's text")
        if self.KIND not in CLIP_WRITE:
            # weston has no data-control: wl-copy takes the selection with a briefly focused surface;
            # the (now unfocused) GTK client then answers request_text with "" until it is focused
            # again, which needs real input (phase 2)
            return
        self.assertEqual(got_client, tok, "the nested GTK client did not see clipboard_write's text")

    def test_05_list_and_focus_windows(self):
        s = self.server()
        if not WINLIST.get(self.KIND):
            lw = text(s.tool("list_windows"))
            fw = s.tool("focus_window", query="SH-NESTED-MAGENTA")
            self.note("windows", {"list": lw[:600], "focus": text(fw)[:300], "focus_is_error": fw.get("isError", False)})
            self.assertIn("not supported", lw)
            self.assertTrue(fw.get("isError"))
            self.assertIn("not supported", text(fw))
            return
        # wlroots: a second window takes focus when it maps; focus_window must move focus back
        # (zwlr_foreign_toplevel_handle_v1.activate) -- confirmed by the compositor's state AND by
        # the GTK client itself (notify::is-active), not only by Steel Hand's own report
        c2 = self.n.client("#00ffff", "SH-NESTED-CYAN", "steelhand-nested-cyan")
        try:
            time.sleep(1.0)
            fb = _wins(text(s.tool("list_windows")))
            while not self.c.q.empty():   # drop focus events from before the request
                self.c.q.get_nowait()
            fw = s.tool("focus_window", query="SH-NESTED-MAGENTA", screenshot=False)
            ev, end = {}, time.monotonic() + 5
            while not ev.get("active") and time.monotonic() < end:
                ev = self.c.expect("focus", max(0.1, end - time.monotonic()))
            fa = _wins(text(s.tool("list_windows")))
            back = s.tool("focus_window", query="SH-NESTED-CYAN", screenshot=False)
            fc = _wins(text(s.tool("list_windows")))
        finally:
            c2.close()
        self.note("windows", {"before": fb, "focus": text(fw)[:300], "focus_is_error": fw.get("isError", False),
                              "client_focus_event": ev, "after": fa, "focus_back": text(back)[:200], "after_back": fc})
        self.assertEqual((fb.get("SH-NESTED-MAGENTA"), fb.get("SH-NESTED-CYAN")), (False, True), fb)
        self.assertFalse(fw.get("isError"), text(fw))
        self.assertIn("wlr-foreign-toplevel", text(fw))
        self.assertTrue(ev.get("active"), ev)
        self.assertEqual((fa.get("SH-NESTED-MAGENTA"), fa.get("SH-NESTED-CYAN")), (True, False), fa)
        self.assertFalse(back.get("isError"), text(back))
        self.assertEqual((fc.get("SH-NESTED-MAGENTA"), fc.get("SH-NESTED-CYAN")), (False, True), fc)
        if self.KIND in ("labwc", "wayfire"):   # these implement minimise (sway has no such state)
            self._minimise_and_restore(s)

    def _minimise_and_restore(self, s):
        """set_minimized (wlr op 2) from a separate client inside the nested session, then
        focus_window must un-minimise (op 3) and focus it."""
        prog = ("import struct,sys,time; sys.path.insert(0, %r)\n"
                "from steelhand import apps\n"
                "ww = apps._WlWindows(); ww.load()\n"
                "h = [h for h, d in ww.entries() if d['title'] == 'SH-NESTED-MAGENTA'][0]\n"
                "ww.w.send(h, 2); ww.w.roundtrip(lambda *a: None); time.sleep(0.5); ww.close()\n") % ROOT
        subprocess.run([sys.executable, "-c", prog], env=self.senv(), check=True, timeout=20)
        time.sleep(0.5)
        lw = text(s.tool("list_windows"))
        fw = s.tool("focus_window", query="SH-NESTED-MAGENTA", screenshot=False)
        lw2 = text(s.tool("list_windows"))
        self.res["windows"]["minimise"] = {"list_minimised": lw[:400], "focus": text(fw)[:200], "list_after": lw2[:400]}
        mag = [ln for ln in lw.splitlines() if "SH-NESTED-MAGENTA" in ln]
        self.assertTrue(mag and "minimized" in mag[0], lw)
        self.assertFalse(fw.get("isError"), text(fw))
        mag2 = [ln for ln in lw2.splitlines() if "SH-NESTED-MAGENTA" in ln]
        self.assertTrue(mag2 and mag2[0].startswith("*") and "minimized" not in mag2[0], lw2)

    def test_06_apps(self):
        s = self.server()
        la = text(s.tool("list_applications", query="Steel Hand Nested"))
        oa = s.tool("open_application", name="Steel Hand Nested Green", screenshot=False)
        time.sleep(2.5)
        lw = text(s.tool("list_windows"))
        green = 0.0
        if CAPTURE.get(self.KIND):
            r = s.tool("computer", action="screenshot")
            self.keep("mcp-after-launch", images(r)[0])
            green = frac_color(pixbuf_from(images(r)[0]), (0, 255, 0))
        bad = s.tool("open_application", name="Steel Hand Nested Broken", screenshot=False)
        self.note("apps", {"list": la[:300], "open": text(oa)[:300], "open_is_error": oa.get("isError", False),
                           "green_in_shot": round(green, 3), "windows_after": lw[:600],
                           "broken": text(bad)[:300], "broken_is_error": bad.get("isError", False)})
        self.assertIn("steelhand-nested-green", la)
        self.assertFalse(oa.get("isError"), text(oa))
        self.assertIn('"status": "running"', text(oa))
        self.assertTrue(bad.get("isError"), "a program that exits at once with status 4 was reported as launched")
        self.assertIn("exited immediately with status 4", text(bad))
        self.assertIn("nested-broken-start-failure", text(bad))
        alive = subprocess.run(["pgrep", "-f", "SH-NESTED-GREEN"], capture_output=True).returncode == 0
        self.res["apps"]["green_process_alive"] = alive
        self.assertTrue(alive, "launched app is not running")
        if WINLIST.get(self.KIND) or CAPTURE.get(self.KIND):
            self.assertTrue("SH-NESTED-GREEN" in lw or green > 0.02, "launched app did not appear")

    def test_07_indicator(self):
        """Overlay visible in an independent capture, absent from the server's capture."""
        if self.KIND not in nc.WLROOTS_KINDS:
            self.skipTest("independent capture (grim) only on wlroots; see test_08 for the helper itself")
        s = self.server()
        s.tool("computer", action="wait", duration=0.2)  # starts the indicator helper (an 'action')
        time.sleep(1.0)
        g = self.grim("ind-visible")
        W, H = g.get_width(), g.get_height()
        vis_border = frac_color(g, ORANGE, (0, 0, W, 12), tol=70, step=1)
        vis_banner = frac_color(g, ORANGE, (W // 3, 0, 2 * W // 3, 45), tol=70, step=1)
        r = s.tool("computer", action="screenshot")
        self.keep("mcp-with-indicator", images(r)[0])
        pb = pixbuf_from(images(r)[0])
        sw, sh = pb.get_width(), pb.get_height()
        srv_border = frac_color(pb, ORANGE, (0, 0, sw, max(4, 12 * sh // H)), tol=70, step=1)
        g2 = self.grim("ind-after")
        after = frac_color(g2, ORANGE, (0, 0, W, 12), tol=70, step=1)
        log = ""
        lp = os.path.join(self.home, ".local", "state", "steel-hand", "indicator.log")
        if os.path.exists(lp):
            with open(lp, errors="replace") as f:
                log = f.read()[-1500:]
        self.note("indicator_overlay", {"grim_top_orange": round(vis_border, 3), "grim_banner_orange": round(vis_banner, 3),
                                        "server_shot_top_orange": round(srv_border, 3),
                                        "grim_after_show_orange": round(after, 3), "log_tail": log})
        self.assertGreater(vis_border, 0.2, "indicator border not visible in an independent capture")
        self.assertLess(srv_border, 0.02, "indicator leaked into the server's screenshot")

    def test_08_indicator_helper(self):
        """The helper directly: backend, ready, hitboxes (Stop button), hide->ack handshake timing."""
        from steelhand import indicator as ind
        if type(self).srv is not None:   # the server's own indicator would pollute the captures
            type(self).srv.close()
            type(self).srv = None
            time.sleep(0.5)
        c = ind.Client(backend="auto", stop_path=os.path.join(self.tmp, "STOP"),
                       log_path=os.path.join(self.tmp, "ind-helper.log"), env=self.senv())
        try:
            ok = c.start()
            info = {"started": ok, "backend": getattr(c, "backend", None), "errors": list(c.errors),
                    "failures": getattr(c, "failures", None)}
            if ok:
                c.send({"t": "action", "kind": "click"})
                time.sleep(1.0)
                info["hitboxes"] = getattr(c, "hitboxes", None)
                acks = []
                for _ in range(5):
                    with c.hidden() as hid:
                        acks.append(hid)
                    time.sleep(0.1)
                info["hide_acks"] = acks
                info["hide_ms"] = list(c.hide_stats)
                if self.KIND in nc.WLROOTS_KINDS:
                    with c.hidden() as hid:
                        gh = self.grim("helper-hidden")
                    gv = self.grim("helper-visible")
                    W = gv.get_width()
                    info["orange_hidden"] = round(frac_color(gh, ORANGE, (0, 0, W, 12), tol=70, step=1), 3)
                    info["orange_visible"] = round(frac_color(gv, ORANGE, (0, 0, W, 12), tol=70, step=1), 3)
            self.note("indicator_helper", info)
            if not OVERLAY.get(self.KIND):
                self.assertFalse(ok, "expected no overlay and no notification daemon here")
                return
            self.assertTrue(ok, info)
            self.assertTrue(info["hitboxes"], "no Stop-button hitbox reported")
            self.assertTrue(all(info["hide_acks"]), "hide handshake not acknowledged")
        finally:
            c.close()

    def test_09_notify_backend(self):
        """The notification fallback against a REAL daemon (mako, inside wlroots only)."""
        if self.KIND not in nc.WLROOTS_KINDS or not os.path.exists(os.path.join(nc.PREFIX, "usr", "bin", "mako")):
            self.skipTest("needs mako (layer-shell notification daemon) in a wlroots session")
        from steelhand import indicator as ind
        if type(self).srv is not None:
            type(self).srv.close()
            type(self).srv = None
        mako = subprocess.Popen(["mako"], env=self.senv(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        c = None
        try:
            time.sleep(1.0)
            c = ind.Client(backend="notify", stop_path=os.path.join(self.tmp, "STOP"),
                           log_path=os.path.join(self.tmp, "ind-notify.log"), env=self.senv())
            ok = c.start()
            c.send({"t": "action", "kind": "click"})
            time.sleep(1.5)
            lst = subprocess.run(["makoctl", "list"], env=self.senv(), capture_output=True, text=True).stdout
            g = self.grim("notify")
            with c.hidden() as hid:
                pass
            self.note("notify_backend", {"started": ok, "backend": c.backend, "errors": c.errors,
                                         "makoctl_list": lst[:800], "hide_ack": hid,
                                         "orange_frac": round(frac_color(g, ORANGE, tol=70), 4)})
            self.assertTrue(ok)
            self.assertIn("Steel Hand", lst)
        finally:
            if c is not None:
                c.close()
            mako.terminate()
            mako.wait(5)

    def test_10_fractional_scale_geometry(self):
        """monitors() must describe the capture's pixel space exactly, also at a fractional scale
        (scale 1.5: the mode is WxH but grim's capture is one row shorter)."""
        if self.KIND not in nc.WLROOTS_KINDS:
            self.skipTest("output scale is set with swaymsg / wlr-randr (wlroots only)")
        if type(self).srv is not None:
            type(self).srv.close()
            type(self).srv = None
        setter = (["swaymsg", "output", "*", "scale"] if self.KIND == "sway"
                  else ["wlr-randr", "--output", "WL-1", "--scale"])
        code = ("import sys, json; sys.path.insert(0, %r)\n"
                "from steelhand import env, screen\n"
                "pb = screen._capture_pixbuf()\n"
                "print(json.dumps({'monitors': env.monitors(), 'capture': [pb.get_width(), pb.get_height()]}))" % ROOT)
        got = {}
        try:
            for sc in ("1.5", "1.25", "2"):
                r = self.n.run(setter + [sc])
                self.assertEqual(r.returncode, 0, r.stderr)
                time.sleep(0.8)
                p = subprocess.run([sys.executable, "-c", code], env=self.senv(), capture_output=True, text=True,
                                   timeout=60)
                d = json.loads(p.stdout)
                m = d["monitors"]
                got[sc] = {"monitors": m, "capture": d["capture"]}
                self.assertEqual(len(m), 1, d)
                self.assertEqual([m[0]["width"], m[0]["height"]], d["capture"], "scale %s: %r" % (sc, d))
        finally:
            self.n.run(setter + ["1"])
            self.note("fractional_scale", got)


def _make(kind):
    name = "TestNested_" + kind.replace("-", "_")
    skip = None
    if not LIVE:
        skip = "live nested-compositor test: set STEELHAND_LIVE=1"
    elif not nc.available():
        skip = "test prefix %s missing" % nc.PREFIX
    elif kind not in WANT:
        skip = "not in STEELHAND_NESTED_KINDS"
    elif not have(kind):
        skip = "%s not installed in the test prefix" % BIN[kind]
    elif kind not in ("mutter", "gnome-shell") and not nc.host_wayland():
        skip = "no host Wayland session"
    cls = type(name, (_NestedBase, unittest.TestCase), {"KIND": kind})
    if skip:
        cls = unittest.skip(skip)(cls)
    globals()[name] = cls


for _k in nc.KINDS:
    _make(_k)


class TestX11NestedSwapInterval(unittest.TestCase):
    """Unit (no compositor started): the X11-nested GNOME kinds must run with GL swap interval 0.
    With interval 1 their main thread blocks on the host Xwayland's Present completion, which only
    comes ~1/s while the nested window is hidden/covered on the host; test_04's clipboard round trip
    then timed out ("Could not set the clipboard") -- see Nested._x11_nested_gl."""

    def test_gnome_kinds_disable_vblank_wait(self):
        from unittest import mock
        for kind in ("mutter", "gnome-shell"):
            n = nc.Nested(kind, logdir=tempfile.mkdtemp(prefix="steelhand-unit-nested-"))
            try:
                with mock.patch.dict(os.environ, {"DISPLAY": ":99"}), \
                        mock.patch.object(nc.Nested, "_spawn") as sp:
                    getattr(n, "_start_" + kind.replace("-", "_"))({"WAYLAND_DISPLAY": "x"})
                env = sp.call_args[0][1]
                self.assertEqual(env.get("vblank_mode"), "0", kind)
                self.assertEqual(env.get("__GL_SYNC_TO_VBLANK"), "0", kind)
                self.assertNotIn("WAYLAND_DISPLAY", env, kind)
            finally:
                shutil.rmtree(n.logdir, ignore_errors=True)


# ------------------------------------------------------------------ multiple outputs (wlroots)
BLUE, GREEN = (0, 0, 255), (0, 255, 0)
MULTI_WANT = os.environ.get("STEELHAND_NESTED_MULTI", "1") != "0"


def _color_box(pb, rgb, tol=40):
    """Bounding box [x0, y0, x1, y1) of the solid rgb area: coarse grid to find it, then exact
    scans along its centre row and column (so a glow at the very edge cannot pull it in)."""
    W, H, n, rs, px = pb.get_width(), pb.get_height(), pb.get_n_channels(), pb.get_rowstride(), pb.get_pixels()

    def hit(x, y):
        o = y * rs + x * n
        return all(abs(px[o + i] - rgb[i]) <= tol for i in range(3))
    xs, ys = [], []
    for y in range(0, H, 6):
        for x in range(0, W, 6):
            if hit(x, y):
                xs.append(x)
                ys.append(y)
    if len(xs) < 20:
        return None
    cx, cy = (min(xs) + max(xs)) // 2, (min(ys) + max(ys)) // 2
    row = [x for x in range(W) if hit(x, cy)]
    col = [y for y in range(H) if hit(cx, y)]
    return [row[0], col[0], row[-1] + 1, col[-1] + 1]


class _MultiBase:
    """Two nested outputs (WLR_WL_OUTPUTS=2: two windows on the host, NOT fullscreen there), each
    covered by a solid-colour client that is fullscreen INSIDE the nested session.  For every
    layout: env.monitors() vs the compositor's own report and vs where the colours really are in an
    independent grim capture; Steel Hand's capture size; MCP screenshot + zoom; the screenshot ->
    normalized -> absolute-device mapping (InputController._abs_from_device, what uinput reports),
    replayed through the NESTED compositor's zwlr_virtual_pointer (absolute motion is mapped onto the
    output-layout box exactly like an absolute libinput device) and checked against the button
    presses the clients receive; window list / focus across outputs; the indicator on every output,
    its Stop hitboxes, and its absence from Steel Hand's capture.  Sends no input to the host."""
    KIND = ""

    @classmethod
    def setUpClass(cls):
        cls.res = RESULTS.setdefault(cls.KIND + "-2outputs", {})
        cls.tmp = tempfile.mkdtemp(prefix="steelhand-multi-%s-" % cls.KIND)
        cls.home = os.path.join(cls.tmp, "home")
        os.makedirs(os.path.join(cls.home, ".config"))
        cls.n = nc.Nested(cls.KIND, logdir=cls.tmp, max_seconds=600, config={"outputs": 2})
        try:
            cls.n.start()
            cls._settle()
            cls.base = {o["name"]: o for o in cls.n.outputs()}
        except BaseException:
            cls.n.stop()
            raise
        if sorted(cls.base) != ["WL-1", "WL-2"]:
            cls.n.stop()
            raise AssertionError("expected outputs WL-1, WL-2: %r" % sorted(cls.base))

    @classmethod
    def _settle(cls, timeout=12.0):
        """The host may still be placing / resizing the two new windows (and with them the nested
        outputs, e.g. when it tiles them or has several monitors): wait until the outputs' real
        sizes stayed the same for 2 s."""
        end = time.monotonic() + timeout
        last, since = None, time.monotonic()
        while time.monotonic() < end:
            cur = cls.n._real_modes()
            if cur != last:
                last, since = cur, time.monotonic()
            elif time.monotonic() - since >= 2.0:
                return cur
            time.sleep(0.3)
        return last

    @classmethod
    def tearDownClass(cls):
        cls.n.stop()
        if os.environ.get("NESTED_KEEP_TMP") != "1":
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def senv(self, **extra):
        e = self.n.env(HOME=self.home, STEELHAND_STOP_FILE=os.path.join(self.tmp, "STOP"),
                       XDG_CONFIG_HOME=os.path.join(self.home, ".config"), NESTED_CLIENT_TIMEOUT="120")
        e.update(extra)
        return e

    def _probe(self, name):
        path = os.path.join(self.tmp, name + "-steelhand.png")
        code = ("import sys, json; sys.path.insert(0, %r)\nfrom steelhand import env, screen\n"
                "pb = screen._capture_pixbuf(); pb.savev(%r, 'png', [], [])\n"
                "print(json.dumps({'monitors': env.monitors(), 'capture': [pb.get_width(), pb.get_height()],"
                " 'backend': screen.backend_info().get('active')}))" % (ROOT, path))
        r = subprocess.run([sys.executable, "-c", code], env=self.senv(), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])
        d = json.loads(r.stdout.strip().splitlines()[-1])
        d["pixbuf"] = pixbuf_from(path=path)
        return d

    def _layout(self, name, cfg):
        """cfg: {output: {"pos", "scale", "transform"}} -- every property set explicitly."""
        out = {"config": {k: dict(v) for k, v in cfg.items()}}
        self.res[name] = out
        full = {o: {"pos": tuple(c["pos"]), "scale": c.get("scale", 1), "transform": c.get("transform", "normal")}
                for o, c in cfg.items()}
        self.n.set_layout(full)
        time.sleep(0.8)
        outs = self.n.outputs()
        out["compositor"] = outs
        for o in outs:
            want = cfg[o["name"]]
            self.assertEqual((o["x"], o["y"]), tuple(want["pos"]), "compositor did not apply %s: %r" % (name, outs))
            self.assertAlmostEqual(o["scale"], want.get("scale", 1), places=2)
        colors = {"WL-1": ("#0000ff", BLUE), "WL-2": ("#00ff00", GREEN)}
        clients = {}
        bx0, by0 = min(o["x"] for o in outs), min(o["y"] for o in outs)
        bw = max(o["x"] + o["logical"][0] for o in outs) - bx0
        bh = max(o["y"] + o["logical"][1] for o in outs) - by0
        try:
            for o in outs:
                # Wayfire 0.8 ignores the output in xdg_toplevel.set_fullscreen and maps a new window
                # on its active output, which follows clicks (not motion): click the NESTED desktop
                # background of the target output first (its client is not there yet)
                cx, cy = o["x"] + o["logical"][0] / 2 - bx0, o["y"] + o["logical"][1] / 2 - by0
                self.n.vpointer([["click" if self.KIND == "wayfire" else "move",
                                  int(cx / bw * 65536), int(cy / bh * 65536)]])
                clients[o["name"]] = self.n.client(colors[o["name"]][0], "SH-MULTI-" + o["name"],
                                                   "steelhand-multi-" + o["name"].lower(),
                                                   fullscreen_at=(o["x"], o["y"]))
            time.sleep(0.8)
            self._require_presenting(name)
            for c in clients.values():
                c.geom = c.latest("geom") or c.geom
            out["client_geom"] = {k: c.geom for k, c in clients.items()}
            for o in outs:
                g = clients[o["name"]].geom
                self.assertEqual(g["monitor"][:2], [o["x"], o["y"]])
                self.assertLessEqual(abs(g["size"][0] - o["logical"][0]), 1, (g, o))
                self.assertLessEqual(abs(g["size"][1] - o["logical"][1]), 1, (g, o))
            modes0 = self.n._real_modes()
            try:
                self._check_geometry(name, outs, colors, out)
                self._check_mapping(outs, clients, out)
                self._check_mcp(outs, clients, out)
            except AssertionError:
                modes1 = self.n._real_modes()
                if modes1 != modes0:
                    self.skipTest("DISTURBED: the host resized the nested output windows during the check "
                                  "(%r -> %r)" % (modes0, modes1))
                raise
        finally:
            for c in clients.values():
                c.close()

    def _require_presenting(self, name):
        """The nested outputs only render while the HOST sends their windows frame callbacks, i.e.
        while those windows are shown on the host.  If the human switches workspace (or covers /
        minimises them) every capture and every client redraw stalls: report that as DISTURBED (an
        environment state, checked with grim, independent of Steel Hand), not as a product failure."""
        try:
            self.n.capture(os.path.join(self.tmp, name + "-presenting.png"), timeout=5)
        except subprocess.TimeoutExpired:
            self.skipTest("DISTURBED: the host stopped presenting the nested outputs (grim waited > 5 s for a "
                          "frame: their host windows are hidden -- another workspace, covered or minimised)")

    def _check_geometry(self, name, outs, colors, out):
        d = self._probe(name)
        grim = self.grim(name)
        mons = {m["name"]: m for m in d["monitors"]}
        out.update(monitors=d["monitors"], capture=d["capture"], backend=d["backend"],
                   grim=[grim.get_width(), grim.get_height()])
        self.assertEqual(d["capture"], out["grim"], "Steel Hand's capture is not the whole layout")
        self.assertEqual(sorted(mons), ["WL-1", "WL-2"], d["monitors"])
        # pixel space as grim builds it: logical layout relative to its top-left, times k
        k = max(o["mode"][0 if o["transform"] in ("normal", "180") else 1] / o["logical"][0] for o in outs)
        x0 = min(o["x"] for o in outs)
        y0 = min(o["y"] for o in outs)
        out["expected_k"] = round(k, 4)
        boxes = {}
        for o in outs:
            m = mons[o["name"]]
            box = _color_box(grim, colors[o["name"]][1])
            boxes[o["name"]] = box
            exp = [(o["x"] - x0) * k, (o["y"] - y0) * k, (o["x"] - x0 + o["logical"][0]) * k,
                   (o["y"] - y0 + o["logical"][1]) * k]
            got = [m["x"], m["y"], m["x"] + m["width"], m["y"] + m["height"]]
            self.assertIsNotNone(box, "client colour of %s not found in the grim capture" % o["name"])
            for a, b in zip(got, box):
                self.assertLessEqual(abs(a - b), 2, "%s: monitors() %r vs colour in capture %r" % (o["name"], got, box))
            for a, b in zip(got, exp):
                self.assertLessEqual(abs(a - b), 2, "%s: monitors() %r vs compositor layout %r" % (o["name"], got, exp))
        out["colour_boxes"] = boxes
        W, H = d["capture"]
        self.assertGreaterEqual(W, max(b[2] for b in boxes.values()))
        self.assertGreaterEqual(H, max(b[3] for b in boxes.values()))
        self.mons, self.W, self.H = mons, W, H

    def _check_mapping(self, outs, clients, out):
        from steelhand.input import InputController
        res = []
        for o in outs:
            m = self.mons[o["name"]]
            for fx, fy in ((0.2, 0.3), (0.8, 0.7), (0.5, 0.1)):
                px, py = m["x"] + fx * m["width"], m["y"] + fy * m["height"]
                nx, ny = px / self.W, py / self.H
                ax, ay = InputController._abs_from_device(nx, ny)
                for c in clients.values():
                    while not c.q.empty():
                        c.q.get_nowait()
                self.n.vpointer([["click", ax, ay]])
                got = {}
                for nm, c in clients.items():
                    try:
                        got[nm] = c.expect("btn", 1.5 if nm == o["name"] else 0.3)
                    except queue.Empty:
                        pass
                want = (fx * o["logical"][0], fy * o["logical"][1])
                r = {"output": o["name"], "f": [fx, fy], "shot_px": [round(px, 1), round(py, 1)],
                     "device": [ax, ay], "want_local": [round(want[0], 1), round(want[1], 1)],
                     "got": {k: [round(v["x"], 1), round(v["y"], 1)] for k, v in got.items()}}
                res.append(r)
                self.assertEqual(sorted(got), [o["name"]], r)
                tol = 1.5 + 1.0 / out["expected_k"]   # one capture pixel in logical px, plus rounding
                self.assertLessEqual(abs(got[o["name"]]["x"] - want[0]), tol, r)
                self.assertLessEqual(abs(got[o["name"]]["y"] - want[1]), tol, r)
        out["mapping"] = res

    def _check_mcp(self, outs, clients, out):
        s = Server(self.senv())
        try:
            r = s.tool("computer", action="screenshot")
            im = images(r)
            self.assertTrue(im, text(r))
            pb = pixbuf_from(im[0])
            sw, sh = pb.get_width(), pb.get_height()
            m = re.search(r"Screenshot (\d+)x(\d+)", text(r))
            mc = {"image": [sw, sh], "text": text(r)[:160]}
            out["mcp"] = mc
            self.assertLessEqual(abs(sw / sh - self.W / self.H), 0.01, mc)
            if m:
                self.assertEqual([int(m.group(1)), int(m.group(2))], [sw, sh])
            # zoom onto WL-2 (screenshot coordinates): must show WL-2's colour only
            m2 = self.mons["WL-2"]
            fx, fy = sw / self.W, sh / self.H
            reg = [int(m2["x"] * fx) + 4, int(m2["y"] * fy) + 4, int((m2["x"] + m2["width"]) * fx) - 4,
                   int((m2["y"] + m2["height"]) * fy) - 4]
            z = s.tool("computer", action="zoom", region=reg)
            zp = pixbuf_from(images(z)[0])
            mc["zoom_wl2"] = {"region": reg, "green": round(frac_color(zp, GREEN), 3), "blue": round(frac_color(zp, BLUE), 3)}
            self.assertGreater(mc["zoom_wl2"]["green"], 0.9, mc)
            self.assertLess(mc["zoom_wl2"]["blue"], 0.02, mc)
            # window list / focus across outputs
            lw = _wins(text(s.tool("list_windows")))
            mc["windows"] = lw
            self.assertIn("SH-MULTI-WL-1", lw)
            self.assertIn("SH-MULTI-WL-2", lw)
            for target in ("SH-MULTI-WL-1", "SH-MULTI-WL-2", "SH-MULTI-WL-1"):
                c = clients[target[len("SH-MULTI-"):]]
                fw = s.tool("focus_window", query=target, screenshot=False)
                self.assertFalse(fw.get("isError"), text(fw))
                after = _wins(text(s.tool("list_windows")))
                mc.setdefault("focus", []).append({target: after})
                self.assertTrue(after.get(target), after)
                self.assertEqual(sum(1 for v in after.values() if v), 1, after)
            # indicator: on every output in an independent capture, never in Steel Hand's
            s.tool("computer", action="wait", duration=0.2)
            # the helper process starts asynchronously (slower while the host is busy): poll the
            # independent capture for up to 6 s (the indicator stays up for 8 s after an action)
            end = time.monotonic() + 6
            while True:
                time.sleep(0.5)
                g = self.grim("ind")
                gk = g.get_width() / self.W
                vis = {}
                for nm, mm in self.mons.items():
                    x0, y0 = int(mm["x"] * gk), int(mm["y"] * gk)
                    vis[nm] = round(frac_color(g, ORANGE, (x0, y0, x0 + int(mm["width"] * gk), y0 + 10), tol=70,
                                               step=1), 3)
                if min(vis.values()) > 0.2 or time.monotonic() > end:
                    break
            r2 = s.tool("computer", action="screenshot")
            p2 = pixbuf_from(images(r2)[0])
            leak = round(frac_color(p2, ORANGE, tol=70, step=2), 4)
            mc["indicator"] = {"grim_top_orange": vis, "server_shot_orange": leak}
            lp = os.path.join(self.home, ".local", "state", "steel-hand", "indicator.log")
            if min(vis.values()) <= 0.2 and os.path.exists(lp):
                with open(lp, errors="replace") as f:
                    mc["indicator"]["log_tail"] = f.read()[-1500:]
            for nm, v in vis.items():
                self.assertGreater(v, 0.2, "indicator border missing on %s: %r" % (nm, vis))
            self.assertLess(leak, 0.002, "indicator leaked into Steel Hand's screenshot")
        finally:
            s.close()
        self._check_hitboxes(out)

    def _check_hitboxes(self, out):
        """The helper's Stop hitboxes (normalized over the layout) must each sit on the orange Stop
        button actually drawn on one output."""
        from steelhand import indicator as ind
        time.sleep(0.5)
        c = ind.Client(backend="auto", stop_path=os.path.join(self.tmp, "STOP"),
                       log_path=os.path.join(self.tmp, "ind-multi.log"), env=self.senv())
        try:
            self.assertTrue(c.start(), c.errors)
            c.send({"t": "action", "kind": "click"})
            time.sleep(1.2)
            g = self.grim("hitbox")
            W, H = g.get_width(), g.get_height()
            hb = []
            for b in c.hitboxes:
                x0, y0, x1, y1 = b[0] * W, b[1] * H, b[2] * W, b[3] * H
                on = [nm for nm, m in self.mons.items()
                      if m["x"] * W / self.W <= (x0 + x1) / 2 < (m["x"] + m["width"]) * W / self.W
                      and m["y"] * H / self.H <= (y0 + y1) / 2 < (m["y"] + m["height"]) * H / self.H]
                fr = frac_color(g, ORANGE, (int(x0), int(y0), int(x1), int(y1)), tol=40, step=1)
                hb.append({"norm": b, "px": [round(v) for v in (x0, y0, x1, y1)], "on": on, "orange": round(fr, 3)})
            out["hitboxes"] = hb
            self.assertEqual(len(hb), 2, hb)
            self.assertEqual(sorted(sum((h["on"] for h in hb), [])), ["WL-1", "WL-2"], hb)
            for h in hb:
                self.assertGreater(h["orange"], 0.25, "hitbox not on the drawn Stop button: %r" % hb)
        finally:
            c.close()

    def grim(self, name):
        return pixbuf_from(path=self.n.capture(os.path.join(self.tmp, name + "-grim.png")))

    # ---- layouts (each sets every property of both outputs)
    def _w(self, o):
        return int(self.base[o]["mode"][0])

    def _h(self, o):
        return int(self.base[o]["mode"][1])

    def test_m1_side_by_side(self):
        self._layout("side_by_side", {"WL-1": {"pos": (0, 0)}, "WL-2": {"pos": (self._w("WL-1"), 0)}})

    def test_m2_stacked(self):
        self._layout("stacked", {"WL-1": {"pos": (0, 0)}, "WL-2": {"pos": (0, self._h("WL-1"))}})

    def test_m3_mixed_scale(self):
        self._layout("scale_1_and_1.5", {"WL-1": {"pos": (0, 0)}, "WL-2": {"pos": (self._w("WL-1"), 0), "scale": 1.5}})

    def test_m4_rotated(self):
        self._layout("wl2_rotated_90", {"WL-1": {"pos": (0, 0)}, "WL-2": {"pos": (self._w("WL-1"), 0), "transform": "90"}})

    def test_m5_negative_origin(self):
        self._layout("negative_origin", {"WL-1": {"pos": (0, 0)}, "WL-2": {"pos": (-self._w("WL-2"), -120)}})

    def test_m6_offset_origin_with_gap(self):
        self._layout("offset_origin_gap", {"WL-1": {"pos": (300, 200)},
                                           "WL-2": {"pos": (300 + self._w("WL-1") + 100, 260)}})


def _make_multi(kind):
    name = "TestNestedMulti_" + kind.replace("-", "_")
    skip = None
    if not LIVE:
        skip = "live nested-compositor test: set STEELHAND_LIVE=1"
    elif not MULTI_WANT:
        skip = "STEELHAND_NESTED_MULTI=0"
    elif not nc.available():
        skip = "test prefix %s missing" % nc.PREFIX
    elif kind not in WANT:
        skip = "not in STEELHAND_NESTED_KINDS"
    elif not have(kind):
        skip = "%s not installed in the test prefix" % BIN[kind]
    elif not nc.host_wayland():
        skip = "no host Wayland session"
    cls = type(name, (_MultiBase, unittest.TestCase), {"KIND": kind})
    if skip:
        cls = unittest.skip(skip)(cls)
    globals()[name] = cls


for _k in nc.WLROOTS_KINDS:
    _make_multi(_k)


def setUpModule():
    # `timeout` / Ctrl-C: turn SIGTERM into SystemExit so tearDownClass still stops the nested
    # compositor and everything it spawned (otherwise gnome-shell & co. outlive the test)
    import signal

    def _term(_sig, _frm):
        raise SystemExit(143)
    signal.signal(signal.SIGTERM, _term)


def tearDownModule():
    if RESULTS:
        print("\nNESTED LIVE RESULTS:\n" + json.dumps(RESULTS, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
