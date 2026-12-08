import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
W, H = 1568, 980


class Client:
    def __init__(self, **env_over):
        self.home = tempfile.mkdtemp(prefix="sh-home-")
        self.fakelog = os.path.join(self.home, "fake.log")
        env = dict(os.environ, HOME=self.home, STEELHAND_FAKE_BACKENDS="1", STEELHAND_FAKE_LOG=self.fakelog,
                   STEELHAND_SETTLE_MS="0", PYTHONPATH=ROOT)
        for k in ("STEELHAND_DISABLED", "STEELHAND_AUTO_SCREENSHOT", "STEELHAND_MAX_EDGE", "STEELHAND_STOP_FILE",
                  "XDG_CONFIG_HOME", "STEELHAND_CALL_BUDGET_S", "STEELHAND_MAX_RESULT_KB"):
            env.pop(k, None)
        env.update(env_over)
        self.p = subprocess.Popen([sys.executable, "-m", "steelhand"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=ROOT)
        self.q = queue.Queue()
        self.raw = []
        threading.Thread(target=self._read, daemon=True).start()
        self.n = 0

    def _read(self):
        for line in self.p.stdout:
            self.raw.append(line)
            self.q.put(line)
        self.q.put(None)

    def send_raw(self, b):
        self.p.stdin.write(b)
        self.p.stdin.flush()

    def send(self, obj):
        self.send_raw(json.dumps(obj).encode() + b"\n")

    def recv(self, timeout=15):
        line = self.q.get(timeout=timeout)
        return None if line is None else json.loads(line)

    def rpc(self, method, params=None):
        self.n += 1
        self.send({"jsonrpc": "2.0", "id": self.n, "method": method, **({"params": params} if params is not None else {})})
        r = self.recv()
        self.last = r
        return r

    def init(self):
        r = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return r

    def call(self, name, args=None):
        r = self.rpc("tools/call", {"name": name, "arguments": args if args is not None else {}})
        return r

    def comp(self, **a):
        return self.call("computer", a)["result"]

    def calls(self):
        if not os.path.exists(self.fakelog):
            return []
        with open(self.fakelog) as f:
            return [json.loads(x) for x in f if x.strip()]

    def calls_named(self, name):
        return [c for c in self.calls() if c["call"] == name]

    def close(self):
        try:
            self.p.stdin.close()
        except Exception:
            pass
        try:
            self.p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.p.kill()
        self.p.stdout.close()
        self.p.stderr.close()
        shutil.rmtree(self.home, ignore_errors=True)


def types(res):
    return [c["type"] for c in res["content"]]


def text(res):
    return "\n".join(c["text"] for c in res["content"] if c["type"] == "text")


class Base(unittest.TestCase):
    ENV = {}

    def setUp(self):
        self.c = Client(**self.ENV)
        self.c.init()
        self.addCleanup(self.c.close)


class TestProtocol(unittest.TestCase):
    def test_initialize_negotiation(self):
        for v in ("2024-11-05", "2025-03-26", "2025-06-18"):
            c = Client()
            try:
                r = c.rpc("initialize", {"protocolVersion": v})
                self.assertEqual(r["result"]["protocolVersion"], v)
            finally:
                c.close()
        c = Client()
        try:
            r = c.rpc("initialize", {"protocolVersion": "1999-01-01"})
            self.assertEqual(r["result"]["protocolVersion"], "2025-11-25")
            res = r["result"]
            self.assertEqual(res["serverInfo"], {"name": "steel-hand", "version": "0.1.0"})
            self.assertIn("tools", res["capabilities"])
            self.assertIn("screenshot", res["instructions"])
            self.assertEqual(r["jsonrpc"], "2.0")
        finally:
            c.close()

    def test_version_flag(self):
        out = subprocess.run([sys.executable, "-m", "steelhand", "--version"], cwd=ROOT, capture_output=True,
                             text=True, env=dict(os.environ, PYTHONPATH=ROOT))
        self.assertEqual(out.stdout.strip(), "steel-hand 0.1.0")

    def test_launcher_from_other_cwd(self):
        out = subprocess.run([os.path.join(ROOT, "bin", "steel-hand"), "--version"], cwd="/", capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "steel-hand 0.1.0", out.stderr)


class TestServer(Base):
    def test_ping_and_misc_methods(self):
        self.assertEqual(self.c.rpc("ping")["result"], {})
        self.assertEqual(self.c.rpc("resources/list")["result"], {"resources": []})
        self.assertEqual(self.c.rpc("prompts/list")["result"], {"prompts": []})

    def test_unknown_method(self):
        r = self.c.rpc("does/not/exist")
        self.assertEqual(r["error"]["code"], -32601)
        # unknown notification gets no reply; next request still answered in order
        self.c.send({"jsonrpc": "2.0", "method": "notifications/weird"})
        self.assertEqual(self.c.rpc("ping")["result"], {})

    def test_malformed_json(self):
        self.c.send_raw(b"{not json\n")
        r = self.c.recv()
        self.assertEqual(r["error"]["code"], -32700)
        self.assertIsNone(r["id"])
        self.c.send_raw(b"\xff\xfe\n")
        self.assertEqual(self.c.recv()["error"]["code"], -32700)
        self.assertEqual(self.c.rpc("ping")["result"], {})

    def test_batch_array(self):
        self.c.send([{"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"jsonrpc": "2.0", "method": "notifications/initialized"},
                     {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}])
        r = self.c.recv()
        self.assertEqual([x["id"] for x in r], [1, 2])
        self.c.send([])
        self.assertEqual(self.c.recv()["error"]["code"], -32600)

    def test_tools_list_schemas(self):
        tools = self.c.rpc("tools/list")["result"]["tools"]
        names = {t["name"] for t in tools}
        self.assertEqual(names, {"computer", "computer_batch", "open_application", "list_applications", "open_path",
                                 "list_windows", "focus_window", "clipboard_read", "clipboard_write"})
        for t in tools:
            self.assertTrue(t["description"])
            self.assertEqual(t["inputSchema"]["type"], "object")
            self.assertIsInstance(t["inputSchema"].get("properties"), dict)
            json.dumps(t)
        comp = next(t for t in tools if t["name"] == "computer")
        self.assertIn("left_click_drag", comp["inputSchema"]["properties"]["action"]["enum"])
        self.assertEqual(comp["inputSchema"]["required"], ["action"])

    def test_unknown_tool(self):
        self.assertEqual(self.c.call("nope")["error"]["code"], -32602)
        self.assertEqual(self.c.rpc("tools/call", {})["error"]["code"], -32602)

    def test_missing_invalid_args(self):
        for args in ({}, {"action": "bogus"}, {"action": "type"}, {"action": "key"}, {"action": "zoom"},
                     {"action": "zoom", "region": [1, 2, 3]}, {"action": "left_click", "coordinate": "abc"},
                     {"action": "left_click", "coordinate": [1]}, {"action": "scroll", "coordinate": [5, 5]},
                     {"action": "hold_key", "text": "a"}, {"action": "mouse_move"},
                     {"action": "key", "text": "a", "repeat": 0}, {"action": "left_click_drag", "start_coordinate": [1, 1]}):
            r = self.c.comp(**args)
            self.assertTrue(r["isError"], args)
            self.assertEqual(types(r), ["text"], args)
        r = self.c.call("computer", None)["result"]
        self.assertTrue(r["isError"])
        self.assertTrue(self.c.call("clipboard_write", {})["result"]["isError"])
        self.assertTrue(self.c.call("open_application", {})["result"]["isError"])
        self.assertEqual(self.c.calls_named("click"), [])

    def test_out_of_range(self):
        for coord in ([W, 10], [10, H], [-1, 5], [5000, 5000]):
            r = self.c.comp(action="left_click", coordinate=coord)
            self.assertTrue(r["isError"])
            self.assertIn(f"{W}x{H}", text(r))
        r = self.c.comp(action="zoom", region=[0, 0, W + 1, 100])
        self.assertTrue(r["isError"])
        r = self.c.comp(action="zoom", region=[10, 10, 10, 50])
        self.assertTrue(r["isError"])
        self.assertEqual(self.c.calls_named("click"), [])

    def test_click_conversion_and_autoshot(self):
        r = self.c.comp(action="left_click", coordinate=[100, 200])
        self.assertFalse(r["isError"])
        self.assertEqual(types(r), ["text", "text", "image"])
        self.assertIn(f"Screenshot {W}x{H}", r["content"][1]["text"])
        self.assertEqual(r["content"][2]["mimeType"], "image/png")
        c = self.c.calls_named("click")[0]
        self.assertAlmostEqual(c["args"][0], 100.5 / W, places=9)
        self.assertAlmostEqual(c["args"][1], 200.5 / H, places=9)
        self.assertEqual(c["args"][2:], ["left", 1, None])
        # corners clamp inside [0,1]
        self.c.comp(action="left_click", coordinate=[W - 1, H - 1], screenshot=False)
        c = self.c.calls_named("click")[1]
        self.assertLessEqual(c["args"][0], 1.0)
        self.assertAlmostEqual(c["args"][0], (W - 0.5) / W)

    def test_button_variants_and_modifiers(self):
        for act, btn, cnt in (("left_click", "left", 1), ("right_click", "right", 1), ("middle_click", "middle", 1),
                              ("double_click", "left", 2), ("triple_click", "left", 3)):
            self.c.comp(action=act, coordinate=[10, 10], screenshot=False)
        got = [tuple(c["args"][2:4]) for c in self.c.calls_named("click")]
        self.assertEqual(got, [("left", 1), ("right", 1), ("middle", 1), ("left", 2), ("left", 3)])
        self.c.comp(action="left_click", coordinate=[10, 10], text="ctrl+shift", screenshot=False)
        self.assertEqual(self.c.calls_named("click")[-1]["args"][4], ["ctrl", "shift"])

    def test_click_without_coordinate(self):
        r = self.c.comp(action="left_click")
        self.assertTrue(r["isError"])
        self.assertIn("unknown", text(r))
        self.c.comp(action="mouse_move", coordinate=[784, 490], screenshot=False)
        mv = self.c.calls_named("move")[0]["args"]
        self.assertAlmostEqual(mv[0], 784.5 / W)
        self.c.comp(action="left_click", screenshot=False)
        cl = self.c.calls_named("click")[0]["args"]
        self.assertAlmostEqual(cl[0], mv[0])
        self.assertAlmostEqual(cl[1], mv[1])

    def test_cursor_position(self):
        self.assertIn("unknown", text(self.c.comp(action="cursor_position")))
        self.c.comp(action="mouse_move", coordinate=[300, 400], screenshot=False)
        r = self.c.comp(action="cursor_position")
        self.assertIn("(300, 400)", text(r))
        self.assertEqual(types(r), ["text"])

    def test_drag(self):
        self.c.comp(action="left_click_drag", start_coordinate=[10, 20], coordinate=[300, 400], screenshot=False)
        a = self.c.calls_named("drag")[0]["args"]
        self.assertAlmostEqual(a[0], 10.5 / W)
        self.assertAlmostEqual(a[1], 20.5 / H)
        self.assertAlmostEqual(a[2], 300.5 / W)
        self.assertAlmostEqual(a[3], 400.5 / H)

    def test_mouse_down_up(self):
        self.c.comp(action="left_mouse_down", coordinate=[50, 60], screenshot=False)
        self.c.comp(action="left_mouse_up", screenshot=False)
        names = [c["call"] for c in self.c.calls() if c["call"] in ("move", "button_down", "button_up")]
        self.assertEqual(names, ["move", "button_down", "button_up"])

    def test_scroll(self):
        self.c.comp(action="scroll", coordinate=[100, 100], scroll_direction="down", screenshot=False)
        self.c.comp(action="scroll", coordinate=[100, 100], scroll_direction="up", scroll_amount=5, screenshot=False)
        self.c.comp(action="scroll", coordinate=[100, 100], scroll_direction="right", scroll_amount=2, screenshot=False)
        self.c.comp(action="scroll", coordinate=[100, 100], scroll_direction="left", scroll_amount=500, screenshot=False)
        s = [(c["args"][2], c["args"][3]) for c in self.c.calls_named("scroll")]
        self.assertEqual(s, [(0, 3), (0, -5), (2, 0), (-50, 0)])

    def test_type(self):
        r = self.c.comp(action="type", text="hello ☃ world")
        self.assertFalse(r["isError"])
        self.assertIn("☃", text(r))
        self.assertIn("could NOT", text(r))
        self.assertEqual(self.c.calls_named("type_text")[0]["args"], ["hello ☃ world"])
        r = self.c.comp(action="type", text="x" * 10001)
        self.assertTrue(r["isError"])

    def test_key_hold_wait(self):
        self.c.comp(action="key", text="ctrl+s", screenshot=False)
        self.c.comp(action="key", text="Down", repeat=3, screenshot=False)
        self.assertEqual([c["args"][0] for c in self.c.calls_named("key")], ["ctrl+s", "Down", "Down", "Down"])
        self.c.comp(action="hold_key", text="shift", duration=0.1, screenshot=False)
        self.assertEqual(self.c.calls_named("hold")[0]["args"], ["shift", 0.1])
        r = self.c.comp(action="wait", duration=0.1)
        self.assertEqual(types(r), ["text", "text", "image"])
        self.assertTrue(self.c.comp(action="wait", duration=-1)["isError"])

    def test_screenshot_and_zoom(self):
        r = self.c.comp(action="screenshot")
        self.assertEqual(types(r), ["text", "text", "image"])
        self.assertIn(f"{W}x{H}", text(r))
        import base64
        self.assertTrue(base64.b64decode(r["content"][2]["data"]).startswith(b"\x89PNG"))
        r = self.c.comp(action="zoom", region=[0, 0, 784, 490])
        self.assertEqual(types(r), ["text", "text", "image"])
        z = self.c.calls_named("zoom")[0]["args"]
        self.assertEqual(z[:4], [0, 0, 784 / W, 490 / H])

    def test_auto_screenshot_off_per_call(self):
        r = self.c.comp(action="key", text="a", screenshot=False)
        self.assertEqual(types(r), ["text"])
        self.assertEqual(self.c.calls_named("screenshot"), [])

    def test_backend_error_releases(self):
        c = Client(STEELHAND_FAKE_FAIL="key")
        try:
            c.init()
            r = c.comp(action="key", text="a")
            self.assertTrue(r["isError"])
            self.assertIn("fake failure", text(r))
            self.assertEqual(len(c.calls_named("release_all")), 1)
            self.assertFalse(c.comp(action="cursor_position")["isError"])  # server survived
        finally:
            c.close()

    def test_screenshot_failure_is_soft(self):
        c = Client(STEELHAND_FAKE_SHOT_FAIL="1")
        try:
            c.init()
            r = c.comp(action="key", text="a")
            self.assertFalse(r["isError"])
            self.assertIn("Could not capture", text(r))
            self.assertTrue(c.comp(action="screenshot")["isError"])
        finally:
            c.close()

    def test_batch_ok(self):
        r = self.c.call("computer_batch", {"actions": [
            {"action": "left_click", "coordinate": [10, 10]},
            {"action": "type", "text": "hi"},
            {"action": "screenshot"},
            {"action": "key", "text": "Return"}]})["result"]
        self.assertFalse(r["isError"])
        self.assertEqual(types(r).count("image"), 2)  # explicit shot + final
        self.assertIn("Ran 4 step(s)", r["content"][0]["text"])
        self.assertEqual(len(self.c.calls_named("screenshot")), 2)

    def test_batch_no_duplicate_final_shot(self):
        r = self.c.call("computer_batch", {"actions": [{"action": "key", "text": "a"}, {"action": "screenshot"}]})["result"]
        self.assertEqual(types(r).count("image"), 1)

    def test_batch_failure(self):
        # a step with invalid arguments is refused before ANY step runs
        r = self.c.call("computer_batch", {"actions": [
            {"action": "key", "text": "a"},
            {"action": "left_click", "coordinate": [99999, 1]},
            {"action": "key", "text": "b"}]})["result"]
        self.assertTrue(r["isError"])
        t = text(r)
        self.assertIn("step 2/3", t)
        self.assertIn("Nothing was executed", t)
        self.assertEqual(self.c.calls_named("key"), [])
        self.assertEqual(types(r), ["text"])
        # a step that fails while running: what already ran is reported
        r = self.c.call("computer_batch", {"actions": [
            {"action": "key", "text": "a"},
            {"action": "zoom", "region": [0, 0, 10, 10]},
            {"action": "left_click"},                       # no coordinate and the cursor is unknown
            {"action": "key", "text": "b"}]})["result"]
        self.assertTrue(r["isError"])
        t = text(r)
        self.assertIn("step 3/4", t)
        self.assertIn("1. key", t)
        self.assertEqual([c["args"][0] for c in self.c.calls_named("key")], ["a"])
        self.assertEqual(types(r).count("image"), 1)        # the zoom (nothing changed after it)

    def test_batch_limits(self):
        for a in ([], "x", [{"action": "key", "text": "a"}] * 51, [1]):
            self.assertTrue(self.c.call("computer_batch", {"actions": a})["result"]["isError"])
        self.assertTrue(self.c.call("computer_batch", {})["result"]["isError"])

    def test_batch_screenshot_false(self):
        r = self.c.call("computer_batch", {"actions": [{"action": "key", "text": "a"}], "screenshot": False})["result"]
        self.assertEqual(types(r), ["text"])

    def test_other_tools(self):
        r = self.c.call("list_applications", {"query": "fire"})["result"]
        self.assertIn("Firefox", text(r))
        self.assertNotIn("Files", text(r))
        r = self.c.call("open_application", {"name": "Firefox"})["result"]
        self.assertEqual(types(r), ["text", "text", "image"])
        self.assertTrue(self.c.call("open_application", {"name": "nonexistent"})["result"]["isError"])
        r = self.c.call("open_path", {"path": "https://example.com", "screenshot": False})["result"]
        self.assertEqual(types(r), ["text"])
        self.assertIn("Fake Window", text(self.c.call("list_windows")["result"]))
        self.assertIn("empty", text(self.c.call("clipboard_read")["result"]))
        self.assertFalse(self.c.call("clipboard_write", {"text": "héllo"})["result"]["isError"])
        self.assertEqual(text(self.c.call("clipboard_read")["result"]), "héllo")

    def test_list_windows_unsupported(self):
        c = Client(STEELHAND_FAKE_NO_WINDOWS="1")
        try:
            c.init()
            r = c.call("list_windows")["result"]
            self.assertFalse(r["isError"])
            self.assertIn("not supported", text(r))
        finally:
            c.close()

    def test_action_log(self):
        self.c.comp(action="type", text="super secret password that is long", screenshot=False)
        self.c.comp(action="key", text="a", screenshot=False)
        path = os.path.join(self.c.home, ".local", "state", "steel-hand", "actions.log")
        with open(path) as f:
            raw = f.read()
        lines = [json.loads(x) for x in raw.splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["action"], "type")
        self.assertEqual(lines[0]["args"]["text"], {"len": 34})       # typed text is never logged
        self.assertNotIn("super", raw)
        self.assertEqual(lines[1]["args"]["text"], "a")                # key combos are
        self.assertTrue(lines[0]["ok"])
        self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")

    def test_kill_switch_file(self):
        d = os.path.join(self.c.home, ".config", "steel-hand")
        os.makedirs(d)
        open(os.path.join(d, "STOP"), "w").close()
        for args in ({"action": "left_click", "coordinate": [1, 1]}, {"action": "type", "text": "a"},
                     {"action": "key", "text": "a"}, {"action": "wait", "duration": 0.1}):
            r = self.c.comp(**args)
            self.assertTrue(r["isError"], args)
            self.assertIn("DISABLED", text(r))
        r = self.c.call("computer_batch", {"actions": [{"action": "screenshot"}, {"action": "key", "text": "a"}]})["result"]
        self.assertTrue(r["isError"])
        self.assertIn("step 2/2", text(r))
        for tool, a in (("open_application", {"name": "x"}), ("open_path", {"path": "/"}), ("clipboard_write", {"text": "x"})):
            self.assertTrue(self.c.call(tool, a)["result"]["isError"], tool)
        # read-only things still work
        self.assertFalse(self.c.comp(action="screenshot")["isError"])
        self.assertFalse(self.c.comp(action="zoom", region=[0, 0, 10, 10])["isError"])
        self.assertFalse(self.c.comp(action="cursor_position")["isError"])
        self.assertFalse(self.c.call("list_applications")["result"]["isError"])
        self.assertFalse(self.c.call("list_windows")["result"]["isError"])
        self.assertEqual(self.c.calls_named("key"), [])
        os.remove(os.path.join(d, "STOP"))
        self.assertFalse(self.c.comp(action="key", text="a", screenshot=False)["isError"])

    def test_stdout_purity_and_clean_exit(self):
        self.c.comp(action="left_click", coordinate=[5, 5])
        self.c.call("nope")
        self.c.send_raw(b"garbage\n")
        self.c.recv()
        self.c.p.stdin.close()
        self.assertIsNone(self.c.recv())  # EOF on stdout
        self.assertEqual(self.c.p.wait(timeout=10), 0)
        self.assertTrue(self.c.raw)
        for line in self.c.raw:
            self.assertTrue(line.endswith(b"\n"))
            obj = json.loads(line)
            self.assertEqual(obj["jsonrpc"], "2.0")
            self.assertTrue("result" in obj or "error" in obj)
        self.assertEqual(len(self.c.calls_named("close")), 1)

    def test_sigterm(self):
        self.c.comp(action="key", text="a", screenshot=False)
        self.c.p.terminate()
        self.assertEqual(self.c.p.wait(timeout=10), 0)      # clean exit, no interpreter abort
        self.assertEqual(len(self.c.calls_named("close")), 1)


class TestWindows(Base):
    def test_focus_window_ok(self):
        r = self.c.call("focus_window", {"query": "fake"})["result"]
        self.assertFalse(r["isError"])
        self.assertIn("Focused window 'Fake Window'", text(r))
        self.assertEqual(types(r), ["text", "text", "image"])
        self.assertEqual(self.c.calls_named("focus_window")[0]["args"], ["fake"])
        r = self.c.call("focus_window", {"query": "fake", "screenshot": False})["result"]
        self.assertEqual(types(r), ["text"])

    def test_focus_window_errors(self):
        r = self.c.call("focus_window", {"query": "ambiguous"})["result"]
        self.assertTrue(r["isError"])
        self.assertIn("Ambiguous", text(r))
        self.assertIn("'A' (a)", text(r))
        r = self.c.call("focus_window", {"query": "nonexistent"})["result"]
        self.assertTrue(r["isError"])
        self.assertIn("no window matches", text(r))
        for bad in ({}, {"query": ""}, {"query": 5}):
            self.assertTrue(self.c.call("focus_window", bad)["result"]["isError"], bad)

    def test_focus_window_not_supported(self):
        c = Client(STEELHAND_FAKE_NO_WINDOWS="1")
        try:
            c.init()
            r = c.call("focus_window", {"query": "x"})["result"]
            self.assertTrue(r["isError"])
            self.assertIn("not supported on this desktop", text(r))
            self.assertIn("alt+Tab", text(r))
        finally:
            c.close()

    def test_focus_window_kill_switch(self):
        d = os.path.join(self.c.home, ".config", "steel-hand")
        os.makedirs(d)
        open(os.path.join(d, "STOP"), "w").close()
        r = self.c.call("focus_window", {"query": "fake"})["result"]
        self.assertTrue(r["isError"])
        self.assertIn("DISABLED", text(r))
        self.assertEqual(self.c.calls_named("focus_window"), [])

    def test_list_windows_formatting(self):
        wins = [
            {"title": "Editor - notes.txt", "app_id": "org.gnome.TextEditor", "focused": True, "minimized": False,
             "maximized": True, "fullscreen": False, "x": 1600, "y": 1000, "width": 800, "height": 400},
            {"title": "Mystery", "app_id": "mystery", "focused": None, "minimized": None, "maximized": None,
             "fullscreen": None},
            {"title": "", "app_id": "", "focused": False, "minimized": True, "maximized": False, "fullscreen": False},
            {"title": "Legacy", "app": "old"},
            "not a dict",
        ]
        c = Client(STEELHAND_FAKE_WINDOWS_JSON=json.dumps(wins))
        try:
            c.init()
            r = c.call("list_windows")["result"]
            self.assertFalse(r["isError"])
            lines = text(r).splitlines()
            self.assertIn("4 window(s); * = focused.", lines[0])
            self.assertTrue(lines[1].startswith('* "Editor - notes.txt" | app: org.gnome.TextEditor | maximized'))
            self.assertIn("at (784, 490) size 392x196 (screenshot px)", lines[1])
            self.assertEqual(lines[2], '  "Mystery" | app: mystery | state unknown')
            self.assertEqual(lines[3], '  "(untitled)" | app: ? | minimized')
            self.assertEqual(lines[4], '  "Legacy" | app: old')
        finally:
            c.close()

    def test_list_windows_shows_ids(self):
        t = "To-do - Classroom - Google Chrome"
        wins = [{"id": "w1a2b3c4d", "title": t, "app_id": "google-chrome", "focused": True},
                {"id": "w5e6f7a8b", "title": t, "app_id": "google-chrome", "focused": False}]
        c = Client(STEELHAND_FAKE_WINDOWS_JSON=json.dumps(wins))
        try:
            c.init()
            out = text(c.call("list_windows")["result"])
            lines = out.splitlines()
            self.assertEqual(lines[1], f'* "{t}" | app: google-chrome | id: w1a2b3c4d')
            self.assertEqual(lines[2], f'  "{t}" | app: google-chrome | id: w5e6f7a8b')
            self.assertIn("window's id as id", lines[0])
            self.assertNotIn("list positions", out)
            wins = [dict(w, id="i%d-abcd" % i, id_scope="listing") for i, w in enumerate(wins)]
        finally:
            c.close()
        c = Client(STEELHAND_FAKE_WINDOWS_JSON=json.dumps(wins))
        try:
            c.init()
            self.assertIn("window ids are list positions", text(c.call("list_windows")["result"]))
        finally:
            c.close()

    def test_focus_window_by_id(self):
        r = self.c.call("focus_window", {"id": "w0000fake", "screenshot": False})["result"]
        self.assertFalse(r["isError"])
        self.assertIn("Focused window 'Fake Window' (app fake, id w0000fake, via fake)", text(r))
        self.assertEqual(self.c.calls_named("focus_window")[0]["kw"], {"id": "w0000fake"})
        r = self.c.call("focus_window", {"id": "wdeadbeef"})["result"]       # stale / unknown
        self.assertTrue(r["isError"])
        self.assertIn("no open window has id 'wdeadbeef'", text(r))
        self.assertIn("nothing was focused", text(r))
        self.assertEqual(types(r), ["text"])
        n = len(self.c.calls_named("focus_window"))
        for bad in ({"query": "fake", "id": "w0000fake"}, {"id": ""}, {"id": 5}, {"id": "x" * 65}):
            r = self.c.call("focus_window", bad)["result"]
            self.assertTrue(r["isError"], bad)
        self.assertEqual(len(self.c.calls_named("focus_window")), n)   # refused before reaching the backend

    def test_ambiguous_query_points_to_ids(self):
        r = self.c.call("focus_window", {"query": "ambiguous"})["result"]
        self.assertTrue(r["isError"])
        self.assertIn("with id set to one of these ids", text(r))
        self.assertIn("id=0x1 'A' (a); id=0x2 'B' (b)", text(r))


HB = "0.6,0.0,0.7,0.04"   # normalized Stop-button hit-box reported by the fake indicator


def ind_msgs(c, t=None):
    return [x["args"][0] for x in c.calls_named("ind") if t is None or x["args"][0]["t"] == t]


def ind_sync(c):
    """A capture round-trips through the helper, so everything sent before it has been recorded."""
    c.comp(action="screenshot")


class TestIndicatorWiring(Base):
    ENV = {"STEELHAND_FAKE_INDICATOR": "1", "STEELHAND_FAKE_IND_HITBOX": HB}

    def test_disabled_by_default_in_fake_mode(self):
        c = Client()
        try:
            c.init()
            c.comp(action="left_click", coordinate=[10, 10])
            self.assertEqual(c.calls_named("ind"), [])
        finally:
            c.close()

    def test_events_per_action_kind(self):
        c = self.c
        c.comp(action="left_click", coordinate=[100, 200], screenshot=False)
        c.comp(action="double_click", coordinate=[100, 200], screenshot=False)
        c.comp(action="type", text="hello", screenshot=False)
        c.comp(action="key", text="ctrl+s", screenshot=False)
        c.comp(action="scroll", coordinate=[50, 60], scroll_direction="down", screenshot=False)
        c.comp(action="wait", duration=0.1, screenshot=False)
        c.comp(action="left_click_drag", start_coordinate=[10, 300], coordinate=[300, 400], screenshot=False)
        c.call("open_application", {"name": "Firefox", "screenshot": False})
        c.call("open_path", {"path": "/tmp/secret-file.txt", "screenshot": False})
        c.call("focus_window", {"query": "fake", "screenshot": False})
        c.call("clipboard_write", {"text": "x"})
        c.call("clipboard_read")
        c.comp(action="cursor_position")
        ind_sync(c)
        acts = [(m["kind"], m.get("detail")) for m in ind_msgs(c, "action")]
        self.assertEqual(acts, [("click", None), ("double_click", None), ("type", None), ("key", "ctrl+s"),
                                ("scroll", "down"), ("wait", None), ("drag", None), ("open_app", "Firefox"),
                                ("open_path", None), ("focus_window", "fake"), ("clipboard_write", None),
                                ("clipboard_read", None)])
        a = ind_msgs(c, "action")
        self.assertAlmostEqual(a[2]["dur"], 0.075, delta=0.006)   # typing time estimate keeps it visible
        self.assertAlmostEqual(a[5]["dur"], 0.1)
        rip = ind_msgs(c, "ripple")
        self.assertEqual(len(rip), 4)               # click, double click, scroll, drop point
        self.assertAlmostEqual(rip[0]["x"], 100.5 / W)
        self.assertAlmostEqual(rip[0]["y"], 200.5 / H)
        self.assertEqual(rip[1]["count"], 2)
        self.assertAlmostEqual(rip[3]["x"], 300.5 / W)
        self.assertNotIn("secret", json.dumps(ind_msgs(c)))   # paths/typed text never reach the banner

    def test_steel_hand_follows_pointer_actions(self):
        c = self.c
        c.comp(action="left_click", coordinate=[100, 200], screenshot=False)
        c.comp(action="mouse_move", coordinate=[300, 310], screenshot=False)
        c.comp(action="key", text="a", screenshot=False)
        c.comp(action="scroll", coordinate=[50, 60], scroll_direction="down", screenshot=False)
        c.comp(action="left_click_drag", start_coordinate=[10, 300], coordinate=[400, 410], screenshot=False)
        c.comp(action="cursor_position")
        ind_sync(c)
        hand = ind_msgs(c, "hand")
        self.assertEqual([(round(m["x"] * W - 0.5), round(m["y"] * H - 0.5), m.get("press")) for m in hand],
                         [(100, 200, 1), (300, 310, None), (50, 60, None), (400, 410, None)])
        seq = [m["t"] for m in ind_msgs(c)]
        # the click: action (the hand appears) ... hand with press, then the ripple
        i = seq.index("hand")
        self.assertEqual(seq[i - 1:i + 2], ["action", "hand", "ripple"])

    def test_steel_hand_off(self):
        c = Client(STEELHAND_FAKE_INDICATOR="1", STEELHAND_INDICATOR_HAND="0")
        try:
            c.init()
            c.comp(action="left_click", coordinate=[100, 200], screenshot=False)
            c.comp(action="mouse_move", coordinate=[300, 310], screenshot=False)
            ind_sync(c)
            self.assertEqual(ind_msgs(c, "hand"), [])
            self.assertEqual(len(ind_msgs(c, "ripple")), 1)       # the rest of the indicator is unchanged
        finally:
            c.close()

    def test_capture_handshake_order(self):
        c = self.c
        c.comp(action="screenshot")      # indicator not started yet: nothing to hide
        c.comp(action="left_click", coordinate=[100, 200])        # starts it; auto screenshot
        c.comp(action="screenshot")
        c.comp(action="zoom", region=[0, 0, 100, 100])
        ind_sync(c)
        seq = []
        for x in c.calls():
            if x["call"] == "ind" and x["args"][0]["t"] in ("hide", "show"):
                seq.append(x["args"][0]["t"])
            elif x["call"] in ("ind_hidden", "screenshot", "zoom"):
                seq.append(x["call"])
        self.assertEqual(seq[:13], ["screenshot"] + ["hide", "ind_hidden", "screenshot", "show"] * 2
                         + ["hide", "ind_hidden", "zoom", "show"])

    def test_capture_proceeds_when_indicator_is_slow(self):
        c = Client(STEELHAND_FAKE_INDICATOR="1", STEELHAND_FAKE_IND_HIDE_MS="700")
        try:
            c.init()
            c.comp(action="key", text="a", screenshot=False)   # starts the helper
            import time as _t
            t0 = _t.monotonic()
            r = c.comp(action="screenshot")
            self.assertLess(_t.monotonic() - t0, 0.6)
            self.assertFalse(r["isError"])
            self.assertEqual(types(r), ["text", "text", "image"])
        finally:
            c.close()

    def test_capture_proceeds_when_indicator_is_dead(self):
        c = Client(STEELHAND_FAKE_INDICATOR="1", STEELHAND_FAKE_IND_DIE_ON="hide")
        try:
            c.init()
            c.comp(action="key", text="a", screenshot=False)
            self.assertFalse(c.comp(action="screenshot")["isError"])
            self.assertFalse(c.comp(action="screenshot")["isError"])
            self.assertFalse(c.comp(action="key", text="b")["isError"])   # respawned, still fine
            self.assertEqual([x["args"][0] for x in c.calls_named("key")], ["a", "b"])
        finally:
            c.close()

    def test_hitbox_refusal(self):
        c = self.c
        inside, outside = [1000, 10], [1000, 100]
        for args in ({"action": "left_click", "coordinate": inside},
                     {"action": "right_click", "coordinate": inside},
                     {"action": "mouse_move", "coordinate": inside},
                     {"action": "scroll", "coordinate": inside, "scroll_direction": "down"},
                     {"action": "left_click_drag", "start_coordinate": [10, 10], "coordinate": inside},
                     {"action": "left_click_drag", "start_coordinate": inside, "coordinate": [10, 10]},
                     {"action": "left_mouse_down", "coordinate": inside}):
            r = c.comp(**args)
            self.assertTrue(r["isError"], args)
            self.assertIn("Stop button", text(r))
            self.assertIn("[940, 0, 1098, 40]", text(r))
        for name in ("click", "move", "scroll", "drag", "button_down"):
            self.assertEqual(c.calls_named(name), [], name)
        self.assertFalse(c.comp(action="left_click", coordinate=outside, screenshot=False)["isError"])
        # clicking at the *current* cursor position is guarded too
        r = c.call("computer_batch", {"actions": [{"action": "mouse_move", "coordinate": [1000, 60]},
                                                  {"action": "left_click", "coordinate": [1000, 30]}]})["result"]
        self.assertTrue(r["isError"])
        self.assertIn("step 2/2", text(r))

    def test_kill_switch_sends_stopped(self):
        d = os.path.join(self.c.home, ".config", "steel-hand")
        os.makedirs(d)
        open(os.path.join(d, "STOP"), "w").close()
        self.assertTrue(self.c.comp(action="key", text="a")["isError"])
        ind_sync(self.c)
        self.assertEqual(ind_msgs(self.c, "stopped"), [{"t": "stopped", "reason": "file"}])
        self.assertEqual(ind_msgs(self.c, "action"), [])
        c = Client(STEELHAND_FAKE_INDICATOR="1", STEELHAND_DISABLED="1")
        try:
            c.init()
            c.comp(action="key", text="a")
            ind_sync(c)
            self.assertEqual(ind_msgs(c, "stopped"), [{"t": "stopped", "reason": "env"}])
        finally:
            c.close()

    def test_shutdown_quits_indicator(self):
        self.c.comp(action="key", text="a", screenshot=False)
        self.c.p.stdin.close()
        self.assertEqual(self.c.p.wait(timeout=10), 0)
        import time as _t
        _t.sleep(0.3)
        self.assertEqual(ind_msgs(self.c, "quit"), [{"t": "quit"}])


class TestEnv(unittest.TestCase):
    def test_auto_screenshot_env_off(self):
        c = Client(STEELHAND_AUTO_SCREENSHOT="0")
        try:
            c.init()
            self.assertEqual(types(c.comp(action="key", text="a")), ["text"])
            self.assertEqual(types(c.comp(action="key", text="a", screenshot=True)), ["text", "text", "image"])
        finally:
            c.close()

    def test_disabled_env(self):
        c = Client(STEELHAND_DISABLED="1")
        try:
            c.init()
            self.assertTrue(c.comp(action="key", text="a")["isError"])
        finally:
            c.close()

    def test_max_edge(self):
        c = Client(STEELHAND_MAX_EDGE="800")
        try:
            c.init()
            self.assertIn("800x500", text(c.comp(action="screenshot")))
            self.assertTrue(c.comp(action="left_click", coordinate=[900, 10])["isError"])
        finally:
            c.close()



class TestLayoutChangedSinceScreenshot(unittest.TestCase):
    """Seen on GNOME 51 (VM, 3 monitors -> 2 with gdctl): a mouse_move with the coordinates of the
    screenshot taken BEFORE the change was mapped onto the new layout and landed about 1000 px away
    on another monitor, reported as success.  Coordinates of a stale frame must be refused."""

    def setUp(self):
        from unittest import mock
        sys.path.insert(0, ROOT)
        from steelhand import server
        self.s = server
        self.home = tempfile.mkdtemp(prefix="sh-frame-")
        self.addCleanup(shutil.rmtree, self.home, True)
        self.fakelog = os.path.join(self.home, "fake.log")
        p = mock.patch.dict(os.environ, {"HOME": self.home, "STEELHAND_FAKE_BACKENDS": "1",
                                         "STEELHAND_FAKE_LOG": self.fakelog, "STEELHAND_SETTLE_MS": "0"})
        p.start()
        self.addCleanup(p.stop)
        for k in ("STEELHAND_DISABLED", "STEELHAND_STOP_FILE", "XDG_CONFIG_HOME"):
            os.environ.pop(k, None)
        server._WIN.update(last=None, unsupported=False, busy=False)
        server._INPUT = None
        self.addCleanup(setattr, server, "_INPUT", None)
        server._FRAME["fp"] = None
        self.addCleanup(server._FRAME.update, fp=None)
        self.fp = "three-monitors"
        inp = server._inp()
        inp.layout_fingerprint = lambda: self.fp

    def call(self, **a):
        r = self.s.call_tool("computer", a)
        return r, "\n".join(c["text"] for c in r["content"] if c["type"] == "text")

    def moves(self):
        if not os.path.exists(self.fakelog):
            return 0
        with open(self.fakelog) as f:
            return sum(1 for x in f if x.strip() and json.loads(x)["call"] in ("move", "click", "drag"))

    def test_stale_coordinates_refused_until_a_new_screenshot(self):
        r, t = self.call(action="screenshot")
        self.assertFalse(r["isError"], t)
        r, t = self.call(action="mouse_move", coordinate=[100, 100], screenshot=False)
        self.assertFalse(r["isError"], t)
        n = self.moves()
        self.fp = "two-monitors"                              # a monitor was unplugged / disabled
        for a in ({"action": "mouse_move", "coordinate": [100, 100]},
                  {"action": "left_click", "coordinate": [100, 100]},
                  {"action": "left_click_drag", "start_coordinate": [1, 1], "coordinate": [100, 100]},
                  {"action": "scroll", "coordinate": [10, 10], "scroll_direction": "down"}):
            r, t = self.call(screenshot=False, **a)
            self.assertTrue(r["isError"], (a, t))
            self.assertIn("monitor layout changed since your last screenshot", t)
        r = self.s.call_tool("computer_batch", {"actions": [{"action": "key", "text": "a"},
                                                            {"action": "left_click", "coordinate": [5, 5]}],
                                                "screenshot": False})
        self.assertTrue(r["isError"])
        self.assertEqual(self.moves(), n)                     # nothing was sent
        r, t = self.call(action="key", text="a", screenshot=False)     # keyboard is unaffected
        self.assertFalse(r["isError"], t)
        r, t = self.call(action="screenshot")
        r, t = self.call(action="mouse_move", coordinate=[100, 100], screenshot=False)
        self.assertFalse(r["isError"], t)
        self.assertEqual(self.moves(), n + 1)

    def test_auto_screenshot_after_an_action_also_counts_and_unknown_layout_is_not_refused(self):
        r, t = self.call(action="mouse_move", coordinate=[100, 100])   # no screenshot yet: no frame
        self.assertFalse(r["isError"], t)                     # its follow-up screenshot sets the frame
        self.fp = "other"
        r, t = self.call(action="mouse_move", coordinate=[100, 100], screenshot=False)
        self.assertTrue(r["isError"], t)
        self.fp = None                                        # layout unreadable now: not refused here
        r, t = self.call(action="mouse_move", coordinate=[100, 100], screenshot=False)
        self.assertFalse(r["isError"], t)

    def test_release_while_stopped_is_never_refused(self):
        self.call(action="screenshot")
        self.fp = "changed"
        os.environ["STEELHAND_DISABLED"] = "1"
        r, t = self.call(action="left_mouse_up", coordinate=[100, 100], screenshot=False)
        self.assertFalse(r["isError"], t)

if __name__ == "__main__":
    unittest.main()


class TestKillSwitchInterrupts(unittest.TestCase):
    """The kill switch stops actions that are already running (fake input backend)."""

    def client(self, **env):
        c = Client(**env)
        c.init()
        self.addCleanup(c.close)
        return c

    def stop_later(self, path, delay):
        import time as _t

        def go():
            _t.sleep(delay)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w").close()
            stamp["t"] = _t.monotonic()
        stamp = {}
        threading.Thread(target=go, daemon=True).start()
        return stamp

    def test_type_interrupted_by_stop_file(self):
        import time as _t
        c = self.client(STEELHAND_FAKE_TYPE_MS="20")
        stop = os.path.join(c.home, ".config", "steel-hand", "STOP")
        stamp = self.stop_later(stop, 0.3)
        r = c.comp(action="type", text="x" * 200, screenshot=False)
        t_end = _t.monotonic()
        self.assertTrue(r["isError"])
        msg = text(r)
        self.assertIn("Stopped by the user via the kill switch after typing", msg)
        self.assertIn("of 200 characters", msg)
        typed = c.calls_named("type_text_aborted")[0]["args"][0]
        self.assertIn(f"after typing {len(typed)} of 200", msg)     # the count is what was delivered
        self.assertTrue(8 <= len(typed) <= 20, len(typed))
        self.assertLess(t_end - stamp["t"], 0.25)
        self.assertEqual(c.calls_named("type_text"), [])
        self.assertTrue(c.comp(action="key", text="a")["isError"])   # stays stopped
        self.assertEqual(c.calls_named("key"), [])

    def test_wait_interrupted(self):
        import time as _t
        c = self.client()
        stamp = self.stop_later(os.path.join(c.home, ".config", "steel-hand", "STOP"), 0.3)
        t0 = _t.monotonic()
        r = c.comp(action="wait", duration=10, screenshot=False)
        self.assertTrue(r["isError"])
        self.assertIn("during a wait", text(r))
        self.assertLess(_t.monotonic() - stamp["t"], 0.2)
        self.assertLess(_t.monotonic() - t0, 1.5)

    def test_batch_interrupted(self):
        c = self.client(STEELHAND_FAKE_TYPE_MS="20")
        self.stop_later(os.path.join(c.home, ".config", "steel-hand", "STOP"), 0.3)
        r = c.call("computer_batch", {"actions": [{"action": "key", "text": "a"},
                                                  {"action": "type", "text": "y" * 100},
                                                  {"action": "key", "text": "b"}],
                                      "screenshot": False})["result"]
        self.assertTrue(r["isError"])
        self.assertIn("step 2/3 (type) failed: Stopped by the user", text(r))
        self.assertEqual([x["args"][0] for x in c.calls_named("key")], ["a"])

    def test_stop_file_env_override(self):
        d = tempfile.mkdtemp(prefix="sh-stop-")
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "MYSTOP")
        c = self.client(STEELHAND_STOP_FILE=path)
        self.assertFalse(c.comp(action="key", text="a", screenshot=False)["isError"])
        open(path, "w").close()
        r = c.comp(action="key", text="b", screenshot=False)
        self.assertTrue(r["isError"])
        self.assertIn(path, text(r))

    def test_indicator_stop_button_interrupts(self):
        """Human clicks Stop on the indicator: the helper's user_stop message stops typing at once."""
        import time as _t
        c = self.client(STEELHAND_FAKE_TYPE_MS="20", STEELHAND_FAKE_INDICATOR="1",
                        STEELHAND_FAKE_IND_USER_STOP="type,300")
        t0 = _t.monotonic()
        r = c.comp(action="type", text="z" * 200, screenshot=False)
        dt = _t.monotonic() - t0
        self.assertTrue(r["isError"])
        self.assertIn("Stopped by the user", text(r))
        self.assertLess(dt, 0.6)
        self.assertTrue(os.path.exists(os.path.join(c.home, ".config", "steel-hand", "STOP")))
        ind_sync(c)
        self.assertIn({"t": "stopped", "reason": "user"}, ind_msgs(c, "stopped"))

    def test_resume_clears_fast_stop_flag(self):
        c = self.client(STEELHAND_FAKE_TYPE_MS="5", STEELHAND_FAKE_INDICATOR="1",
                        STEELHAND_FAKE_IND_USER_STOP="type,100")
        self.assertTrue(c.comp(action="type", text="q" * 200, screenshot=False)["isError"])
        os.remove(os.path.join(c.home, ".config", "steel-hand", "STOP"))     # the human resumes
        r = c.comp(action="type", text="ok", screenshot=False)
        self.assertFalse(r["isError"], text(r))


class TestPointerWiring(Base):
    ENV = {"STEELHAND_FAKE_INDICATOR": "1", "STEELHAND_FAKE_IND_HITBOX": "0.6,0.0,0.7,0.04",
           "STEELHAND_FAKE_REAL_POS": "0.25,0.5"}

    def test_forbidden_rects_and_real_cursor(self):
        c = self.c
        c.comp(action="key", text="a", screenshot=False)     # starts the indicator
        ind_sync(c)
        r = c.comp(action="left_click", screenshot=False)    # no coordinate: the REAL cursor position
        self.assertFalse(r["isError"], text(r))
        self.assertEqual(c.calls_named("set_forbidden_rects")[-1]["args"][0], [[0.6, 0.0, 0.7, 0.04]])
        self.assertEqual(c.calls_named("click")[-1]["args"][:2], [0.25, 0.5])
        r = c.comp(action="cursor_position")
        self.assertIn(f"({round(0.25 * W - 0.5)}, {round(0.5 * H - 0.5)})", text(r))

    def test_tool_description_recommends_multi_click_actions(self):
        tools = {t["name"]: t for t in self.c.rpc("tools/list")["result"]["tools"]}
        self.assertIn("ALWAYS use double_click/triple_click", tools["computer"]["description"])


# --------------------------------------------------------------------------- review fixes
import base64 as _b64  # noqa: E402
import signal as _signal  # noqa: E402
import time as _time  # noqa: E402


def _req(c, rid, name, args):
    c.send({"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": name, "arguments": args}})


def _recv_id(c, rid, timeout=15):
    """Next message with this id (others are kept in c.other)."""
    end = _time.monotonic() + timeout
    while True:
        m = c.recv(timeout=max(0.01, end - _time.monotonic()))
        if m is None:
            raise AssertionError("server closed stdout")
        if isinstance(m, dict) and m.get("id") == rid:
            return m
        c.__dict__.setdefault("other", []).append(m)


class TestReviewFixes(unittest.TestCase):
    def client(self, **env):
        c = Client(**env)
        c.init()
        self.addCleanup(c.close)
        return c

    def stop_path(self, c):
        return os.path.join(c.home, ".config", "steel-hand", "STOP")

    def make_stop(self, c):
        os.makedirs(os.path.dirname(self.stop_path(c)), exist_ok=True)
        open(self.stop_path(c), "w").close()

    # F1 -- the Stop button fails closed
    def test_stop_latch_holds_when_stop_file_cannot_be_written(self):
        d = tempfile.mkdtemp(prefix="sh-ro-")
        self.addCleanup(shutil.rmtree, d, True)
        blocker = os.path.join(d, "not-a-dir")
        open(blocker, "w").close()                       # a FILE where the stop file's directory should be
        stop = os.path.join(blocker, "STOP")
        c = self.client(STEELHAND_FAKE_TYPE_MS="20", STEELHAND_FAKE_INDICATOR="1", STEELHAND_STOP_FILE=stop,
                        STEELHAND_FAKE_IND_USER_STOP="type,150")
        r = c.comp(action="type", text="z" * 200, screenshot=False)
        self.assertTrue(r["isError"])
        self.assertIn("Stopped by the user", text(r))
        self.assertFalse(os.path.exists(stop))
        for _ in range(3):                                # still stopped: no file, but the latch holds
            r = c.comp(action="key", text="a", screenshot=False)
            self.assertTrue(r["isError"])
            self.assertIn("could NOT be written", text(r))
        self.assertEqual(c.calls_named("key"), [])
        ind_sync(c)
        self.assertIn({"t": "stopped", "reason": "user"}, ind_msgs(c, "stopped"))

    def test_stop_latch_cleared_only_by_hold_to_resume(self):
        d = tempfile.mkdtemp(prefix="sh-ro-")
        self.addCleanup(shutil.rmtree, d, True)
        blocker = os.path.join(d, "not-a-dir")
        open(blocker, "w").close()
        c = self.client(STEELHAND_FAKE_TYPE_MS="20", STEELHAND_FAKE_INDICATOR="1",
                        STEELHAND_STOP_FILE=os.path.join(blocker, "STOP"),
                        STEELHAND_FAKE_IND_USER_STOP="type,100", STEELHAND_FAKE_IND_RESUME_MS="300")
        self.assertTrue(c.comp(action="type", text="z" * 100, screenshot=False)["isError"])
        self.assertTrue(c.comp(action="key", text="a", screenshot=False)["isError"])
        end = _time.monotonic() + 5
        while _time.monotonic() < end and not c.calls_named("ind_resume_release"):
            _time.sleep(0.05)
        _time.sleep(0.2)
        r = c.comp(action="key", text="b", screenshot=False)
        self.assertFalse(r["isError"], text(r))
        self.assertEqual([x["args"][0] for x in c.calls_named("key")], ["b"])

    # F4 -- the kill switch releases what is held; releasing stays possible
    def test_kill_switch_releases_held_button_and_allows_mouse_up(self):
        c = self.client()
        self.assertFalse(c.comp(action="left_mouse_down", coordinate=[50, 60], screenshot=False)["isError"])
        self.make_stop(c)
        r = c.comp(action="left_mouse_up", coordinate=[500, 500], screenshot=False)
        self.assertFalse(r["isError"], text(r))
        names = [x["call"] for x in c.calls() if x["call"] in ("move", "button_down", "button_up", "release_all")]
        self.assertEqual(names, ["move", "button_down", "release_all", "button_up"])   # no move while stopped
        self.assertTrue(c.comp(action="left_mouse_down", screenshot=False)["isError"])
        self.assertEqual(len(c.calls_named("button_down")), 1)

    def test_kill_switch_releases_while_idle(self):
        c = self.client()
        c.comp(action="left_mouse_down", coordinate=[50, 60], screenshot=False)
        self.make_stop(c)
        end = _time.monotonic() + 3
        while _time.monotonic() < end and not c.calls_named("release_all"):
            _time.sleep(0.05)
        self.assertEqual(len(c.calls_named("release_all")), 1)   # no tool call needed
        c.comp(action="key", text="a", screenshot=False)
        self.assertEqual(len(c.calls_named("release_all")), 1)   # once per kill-switch episode

    # F5 -- the action log never holds typed or clipboard text
    def test_action_log_never_contains_text(self):
        c = self.client()
        secret = "hunter2-secret"
        c.call("computer_batch", {"actions": json.dumps([{"action": "type", "text": secret},
                                                         {"action": "key", "text": "Return"}]),
                                  "screenshot": False})
        c.call("clipboard_write", {"text": secret + "-clip"})
        c.comp(action="type", text=secret, screenshot=False)
        c.send_raw(b'{"jsonrpc":"2.0","id":99,"method":"tools/call","params":{"name":"computer","arguments":'
                   b'{"action":"type","text":"x\\ud800y","screenshot":false}}}\n')
        _recv_id(c, 99)
        c.send_raw(b'{"jsonrpc":"2.0","id":98,"method":"tools/call","params":{"name":"computer","arguments":'
                   b'{"action":"key","text":"\\udfff","screenshot":false}}}\n')
        _recv_id(c, 98)
        path = os.path.join(c.home, ".local", "state", "steel-hand", "actions.log")
        with open(path, encoding="utf-8") as f:
            raw = f.read()
        self.assertNotIn("hunter2", raw)
        recs = [json.loads(x) for x in raw.splitlines()]
        self.assertEqual(len(recs), 5)                     # the surrogate records were NOT dropped
        self.assertEqual(recs[0]["args"]["actions"][0]["text"], {"len": len(secret)})
        self.assertEqual(recs[0]["args"]["actions"][1]["text"], "Return")
        self.assertEqual(recs[1]["args"]["text"], {"len": len(secret) + 5})
        self.assertEqual(recs[3]["args"]["text"], {"len": 3})
        self.assertEqual(recs[4]["args"]["text"], "\udfff")
        self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
        slog = os.path.join(c.home, ".local", "state", "steel-hand", "server.log")
        self.assertEqual(oct(os.stat(slog).st_mode & 0o777), "0o600")

    # F6 -- the paste-fallback limit is reported honestly
    def test_type_incomplete_is_an_honest_error(self):
        c = self.client(STEELHAND_FAKE_TYPE_INCOMPLETE="1")
        r = c.comp(action="type", text="abcdefghijklmnop", screenshot=False)
        self.assertTrue(r["isError"])
        t = text(r)
        self.assertIn("7 of 16 characters were typed", t)
        self.assertIn("remaining 7 characters (from position 9", t)
        self.assertIn("clipboard_write", t)

    def test_type_held_by_a_parked_pointer_says_so(self):
        c = self.client(STEELHAND_FAKE_TYPE_INCOMPLETE="hover")
        r = c.comp(action="type", text="abcdefghijklmnop", screenshot=False)
        self.assertTrue(r["isError"])
        t = text(r)
        self.assertIn("7 of 16 characters were typed", t)
        self.assertIn("remaining 9 characters (from position 7", t)
        self.assertIn("Stop button", t)
        self.assertNotIn("clipboard-paste", t)

    # F7 -- cancellation, ping during a call, queued calls, EOF, call budget
    def test_cancel_running_type(self):
        c = self.client(STEELHAND_FAKE_TYPE_MS="20")
        _req(c, 501, "computer", {"action": "type", "text": "c" * 300, "screenshot": False})
        _time.sleep(0.4)
        t0 = _time.monotonic()
        c.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 501, "reason": "x"}})
        r = _recv_id(c, 501)["result"]
        self.assertLess(_time.monotonic() - t0, 0.15)
        self.assertTrue(r["isError"])
        self.assertIn("Cancelled by client", text(r))
        self.assertRegex(text(r), r"after typing \d+ of 300 characters")
        self.assertEqual(c.calls_named("type_text"), [])
        self.assertTrue(c.calls_named("release_all"))
        self.assertFalse(c.comp(action="key", text="a", screenshot=False)["isError"])   # not a kill switch

    def test_ping_answered_during_long_wait_and_calls_stay_in_order(self):
        c = self.client()
        _req(c, 601, "computer", {"action": "wait", "duration": 1.5, "screenshot": False})
        _req(c, 602, "computer", {"action": "key", "text": "q", "screenshot": False})
        _time.sleep(0.2)
        t0 = _time.monotonic()
        c.send({"jsonrpc": "2.0", "id": 603, "method": "ping"})
        m = c.recv(timeout=5)
        self.assertEqual(m, {"jsonrpc": "2.0", "id": 603, "result": {}})
        self.assertLess(_time.monotonic() - t0, 0.2)
        self.assertEqual(c.calls_named("key"), [])           # the queued call has not started yet
        self.assertFalse(c.recv(timeout=5)["result"]["isError"])   # 601 first ...
        m2 = c.recv(timeout=5)
        self.assertEqual(m2["id"], 602)                       # ... then 602
        self.assertEqual(c.calls_named("key")[0]["args"], ["q"])

    def test_cancel_queued_call_never_runs(self):
        c = self.client()
        _req(c, 701, "computer", {"action": "wait", "duration": 0.6, "screenshot": False})
        _req(c, 702, "computer", {"action": "key", "text": "w", "screenshot": False})
        _time.sleep(0.1)
        c.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 702}})
        self.assertFalse(_recv_id(c, 701)["result"]["isError"])
        r = _recv_id(c, 702)["result"]
        self.assertTrue(r["isError"])
        self.assertIn("Cancelled by client", text(r))
        self.assertEqual(c.calls_named("key"), [])

    def test_stdin_eof_aborts_running_call_and_exits(self):
        c = Client(STEELHAND_FAKE_TYPE_MS="20")
        self.addCleanup(c.close)
        c.init()
        _req(c, 801, "computer", {"action": "type", "text": "e" * 500, "screenshot": False})
        _time.sleep(0.3)
        t0 = _time.monotonic()
        c.p.stdin.close()
        self.assertEqual(c.p.wait(timeout=5), 0)
        self.assertLess(_time.monotonic() - t0, 1.5)
        self.assertTrue(c.calls_named("type_text_aborted"))
        self.assertEqual(len(c.calls_named("close")), 1)

    def test_call_budget(self):
        c = self.client(STEELHAND_CALL_BUDGET_S="1", STEELHAND_FAKE_TYPE_MS="20")
        t0 = _time.monotonic()
        r = c.comp(action="wait", duration=5, screenshot=False)
        self.assertLess(_time.monotonic() - t0, 1.6)
        self.assertTrue(r["isError"])
        self.assertIn("Time budget exceeded during a wait", text(r))
        self.assertIn("STEELHAND_CALL_BUDGET_S", text(r))
        r = c.comp(action="type", text="b" * 200, screenshot=False)
        self.assertTrue(r["isError"])
        self.assertRegex(text(r), r"Time budget exceeded after typing \d+ of 200 characters")
        r = c.call("computer_batch", {"actions": [{"action": "wait", "duration": 0.7},
                                                  {"action": "wait", "duration": 0.7},
                                                  {"action": "key", "text": "x"}], "screenshot": False})["result"]
        self.assertTrue(r["isError"])
        self.assertIn("1. wait", text(r))
        self.assertEqual(c.calls_named("key"), [])
        self.assertFalse(c.comp(action="key", text="ok", screenshot=False)["isError"])   # fresh budget

    def test_type_limit_is_5000(self):
        c = self.client()
        self.assertFalse(c.comp(action="type", text="x" * 5000, screenshot=False)["isError"])
        r = c.comp(action="type", text="x" * 5001, screenshot=False)
        self.assertTrue(r["isError"])
        self.assertIn("limit is 5000", text(r))

    # F8 -- every argument is validated before anything happens
    def test_arguments_validated_before_side_effects(self):
        c = self.client()
        for extra in ({"settle_ms": -5}, {"settle_ms": "soon"}, {"screenshot": "maybe"}, {"screenshot": [1]}):
            r = c.comp(action="left_click", coordinate=[10, 10], **extra)
            self.assertTrue(r["isError"], extra)
            r = c.comp(action="type", text="hi", **extra)
            self.assertTrue(r["isError"], extra)
        self.assertEqual(c.calls_named("click"), [])
        self.assertEqual(c.calls_named("type_text"), [])
        for tool, a in (("open_application", {"name": "Firefox"}), ("open_path", {"path": "/"}),
                        ("focus_window", {"query": "fake"})):
            self.assertTrue(c.call(tool, dict(a, settle_ms=-1))["result"]["isError"], tool)
        self.assertEqual(c.calls_named("open_application") + c.calls_named("open_path")
                         + c.calls_named("focus_window"), [])
        r = c.call("computer_batch", {"actions": [{"action": "key", "text": "a"}, {"action": "type", "text": "b"},
                                                  {"action": "key", "text": "badkey"}]})["result"]
        self.assertTrue(r["isError"])
        self.assertIn("step 3/3", text(r))
        self.assertEqual(c.calls_named("key") + c.calls_named("type_text"), [])
        r = c.call("computer_batch", {"actions": [{"action": "key", "text": "a"}], "settle_ms": -3})["result"]
        self.assertTrue(r["isError"])
        self.assertEqual(c.calls_named("key"), [])
        self.assertFalse(c.comp(action="left_click", coordinate=[10, 10], settle_ms=0, screenshot="false")["isError"])

    # F2 (server side) -- dangerous keys refused before anything is pressed
    def test_dangerous_key_refused(self):
        c = self.client()
        r = c.comp(action="key", text="XF86PowerOff", screenshot=False)
        self.assertTrue(r["isError"])
        self.assertIn("dangerous", text(r))
        self.assertEqual(c.calls_named("key"), [])

    # F10 -- result size
    def test_result_image_cap(self):
        c = self.client()
        r = c.call("computer_batch", {"actions": [{"action": "screenshot"}] * 6 + [{"action": "key", "text": "a"}]})
        r = r["result"]
        self.assertFalse(r["isError"])
        self.assertEqual(types(r).count("image"), 4)
        t = text(r)
        self.assertIn("3 earlier image(s) were omitted", t)
        self.assertIn("Step 6: Screenshot", t)                # the kept ones say which step they are
        self.assertTrue(r["content"][-1]["type"] == "image")   # the final auto-screenshot is kept

    def test_result_size_budget(self):
        c = self.client(STEELHAND_FAKE_SHOT_KB="400")
        r = c.comp(action="screenshot")                       # one image (~533 KB base64): untouched
        self.assertEqual(c.calls_named("reencode"), [])
        self.assertNotIn("re-encoded", text(r))
        r = c.call("computer_batch", {"actions": [{"action": "screenshot"}, {"action": "zoom", "region": [0, 0, 9, 9]},
                                                  {"action": "key", "text": "a"}]})["result"]
        imgs = [x for x in r["content"] if x["type"] == "image"]
        self.assertEqual(len(imgs), 3)
        self.assertLessEqual(sum(len(x["data"]) for x in imgs), 900 * 1024)
        self.assertTrue(c.calls_named("reencode"))
        self.assertIn("re-encoded at JPEG quality", text(r))
        self.assertTrue(all(x["mimeType"] == "image/jpeg" for x in imgs))

    # F12 -- SIGHUP, and input is released before the indicator is closed
    def test_sighup_cleans_up_input_first(self):
        c = Client(STEELHAND_FAKE_INDICATOR="1")
        self.addCleanup(c.close)
        c.init()
        c.comp(action="key", text="a", screenshot=False)       # starts the indicator helper
        ind_sync(c)
        c.p.send_signal(_signal.SIGHUP)
        self.assertEqual(c.p.wait(timeout=10), 0)
        _time.sleep(0.3)
        seq = [x["call"] if x["call"] != "ind" else "ind:" + x["args"][0]["t"] for x in c.calls()]
        self.assertIn("close", seq)
        self.assertIn("ind:quit", seq)
        self.assertLess(seq.index("close"), seq.index("ind:quit"))

    # F14 -- absurd nesting is a parse error, the server survives
    def test_deeply_nested_json(self):
        c = self.client()
        c.send_raw(b"[" * 200000 + b"\n")
        r = c.recv()
        self.assertEqual(r["error"]["code"], -32700)
        self.assertEqual(c.rpc("ping")["result"], {})
        c.send_raw(b'{"jsonrpc":"2.0","id":5,"method":"ping","params":' + b"[" * 50000 + b"]" * 50000 + b"}\n")
        self.assertIn(c.recv()["error"]["code"], (-32700,))
        self.assertEqual(c.rpc("ping")["result"], {})

    # F25 -- a scroll that rounds to nothing is an error
    def test_scroll_too_small(self):
        c = self.client()
        r = c.comp(action="scroll", coordinate=[5, 5], scroll_direction="down", scroll_amount=0.001)
        self.assertTrue(r["isError"])
        self.assertIn("too small", text(r))
        self.assertEqual(c.calls_named("scroll"), [])
        self.assertFalse(c.comp(action="scroll", coordinate=[5, 5], scroll_direction="down", scroll_amount=0.01,
                                screenshot=False)["isError"])

    # F24 -- XDG_CONFIG_HOME is honoured for the stop file
    def test_stop_file_follows_xdg_config_home(self):
        d = tempfile.mkdtemp(prefix="sh-xdg-")
        self.addCleanup(shutil.rmtree, d, True)
        c = self.client(XDG_CONFIG_HOME=d)
        os.makedirs(os.path.join(d, "steel-hand"))
        open(os.path.join(d, "steel-hand", "STOP"), "w").close()
        r = c.comp(action="key", text="a", screenshot=False)
        self.assertTrue(r["isError"])
        self.assertIn(os.path.join(d, "steel-hand", "STOP"), text(r))


class TestServerInProcess(unittest.TestCase):
    """Pure helpers of steelhand.server (imported in-process; nothing is executed for real)."""

    def setUp(self):
        sys.path.insert(0, ROOT)
        from steelhand import server
        self.s = server

    def test_log_files_rotate_and_are_private(self):
        d = tempfile.mkdtemp(prefix="sh-log-")
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "x.log")
        with open(p, "w") as f:
            f.write("z" * 2000)
        os.chmod(p, 0o644)
        with self.s._private_open(p, 1000) as f:
            f.write("new\n")
        self.assertTrue(os.path.exists(p + ".1"))
        self.assertEqual(oct(os.stat(p).st_mode & 0o777), "0o600")
        h = self.s._PrivateRotatingHandler(os.path.join(d, "server.log"), maxBytes=200, backupCount=1)
        import logging
        lg = logging.getLogger("sh-test-rot")
        lg.addHandler(h)
        for _ in range(20):
            lg.warning("x" * 50)
        h.close()
        self.assertTrue(os.path.exists(os.path.join(d, "server.log.1")))
        for n in ("server.log", "server.log.1"):
            self.assertEqual(oct(os.stat(os.path.join(d, n)).st_mode & 0o777), "0o600", n)

    def test_sanitize(self):
        s = self.s._sanitize
        self.assertEqual(s("computer", {"action": "type", "text": "pw"})["text"], {"len": 2})
        self.assertEqual(s("clipboard_write", {"text": "pw"})["text"], {"len": 2})
        self.assertEqual(s("computer", {"action": "key", "text": "ctrl+s"})["text"], "ctrl+s")
        self.assertEqual(s("computer", {"action": "left_click", "text": "shift"})["text"], "shift")
        self.assertEqual(s("computer_batch", {"actions": "[not json"})["actions"], {"unparsed_len": 9})
        self.assertEqual(s("computer_batch", {"actions": '[{"action":"type","text":"abc"}]'})["actions"],
                         [{"action": "type", "text": {"len": 3}}])

    def test_indicator_respawn_counter_resets_after_healthy_run(self):
        from unittest import mock
        from steelhand import indicator
        s = self.s
        made = []

        class FakeClient:
            def __init__(self, **kw):
                self.alive, self.backend, self.errors, self.failures, self.hitboxes = False, "x", [], {}, []
                self.started_at = None
                made.append(self)

            def start(self):
                self.alive = True
                self.started_at = _time.monotonic()
                return True

        saved = dict(s._IND)
        self.addCleanup(s._IND.update, saved)
        s._IND.update(client=None, spawns=0, gave_up=False, warned=False)
        with mock.patch.object(indicator, "Client", FakeClient), mock.patch.object(s, "_ind_mode", lambda: "auto"), \
                mock.patch.object(s, "_fake", lambda: False), mock.patch.object(s, "IND_HEALTHY_S", 0.05), \
                self.assertLogs("steelhand", "INFO"):
            for i in range(6):                     # six helpers that each ran "long enough", then died
                c = s._indicator()
                self.assertIsNotNone(c, i)
                self.assertEqual(s._IND["spawns"], 1, i)
                _time.sleep(0.06)
                c.alive = False
            self.assertFalse(s._IND["gave_up"])
            s._IND.update(client=None, spawns=0)
            for i in range(3):                     # helpers that die at once DO use up the budget
                c = s._indicator()
                c.alive = False
            self.assertEqual(s._IND["spawns"], 3)
            with mock.patch.object(s, "_oneshot_notify", lambda: None):
                self.assertIsNone(s._indicator())
            self.assertTrue(s._IND["gave_up"])


class TestCancelBookkeeping(unittest.TestCase):
    def test_cancel_of_finished_or_unknown_id_is_ignored(self):
        c = Client()
        self.addCleanup(c.close)
        c.init()
        _req(c, 901, "computer", {"action": "key", "text": "a", "screenshot": False})
        self.assertFalse(_recv_id(c, 901)["result"]["isError"])
        c.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 901}})
        c.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "nope"}})
        c.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}})
        _req(c, 902, "computer", {"action": "key", "text": "b", "screenshot": False})
        self.assertFalse(_recv_id(c, 902)["result"]["isError"])
        self.assertEqual([x["args"][0] for x in c.calls_named("key")], ["a", "b"])


class TestFocusAwareness(unittest.TestCase):
    """The 'Focused window' line, the focus-change warning and expect_window (in-process, scripted windows)."""

    def setUp(self):
        from unittest import mock
        sys.path.insert(0, ROOT)
        from steelhand import server, _fakes
        self.s = server
        self.home = tempfile.mkdtemp(prefix="sh-focus-")
        self.addCleanup(shutil.rmtree, self.home, True)
        self.fakelog = os.path.join(self.home, "fake.log")
        env = {"HOME": self.home, "STEELHAND_FAKE_BACKENDS": "1", "STEELHAND_FAKE_LOG": self.fakelog,
               "STEELHAND_SETTLE_MS": "0"}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        for k in ("STEELHAND_FAKE_NO_WINDOWS", "STEELHAND_FAKE_WINDOWS_JSON", "STEELHAND_DISABLED",
                  "STEELHAND_STOP_FILE", "XDG_CONFIG_HOME"):
            os.environ.pop(k, None)
        server._INPUT = None
        server._WIN.update(last=None, unsupported=False, busy=False)
        self.focused = ("Inbox - Mail", "mail")
        self.mode = "ok"                      # ok | unsupported | fail | slow
        self.lookups = 0

        def list_windows():
            self.lookups += 1
            if self.mode == "unsupported":
                raise _fakes.AppError("not supported on GNOME Wayland")
            if self.mode == "fail":
                raise _fakes.AppError("compositor went away")
            if self.mode == "slow":
                _time.sleep(1.0)
            return [{"title": "Other", "app_id": "other", "focused": False},
                    {"title": self.focused[0], "app_id": self.focused[1], "focused": True}]

        old = _fakes.MODULES["apps"].list_windows
        _fakes.MODULES["apps"].list_windows = list_windows
        self.addCleanup(setattr, _fakes.MODULES["apps"], "list_windows", old)
        self.addCleanup(setattr, server, "_INPUT", None)

    def call(self, tool="computer", **a):
        r = self.s.call_tool(tool, a)
        return r, "\n".join(c["text"] for c in r["content"] if c["type"] == "text")

    def first(self, r):
        return r["content"][0]["text"]

    def fake_calls(self, name):
        if not os.path.exists(self.fakelog):
            return []
        with open(self.fakelog) as f:
            return [json.loads(x) for x in f if x.strip() and json.loads(x)["call"] == name]

    def test_line_after_actions_and_screenshot(self):
        for a in ({"action": "screenshot"}, {"action": "key", "text": "a"},
                  {"action": "left_click", "coordinate": [5, 5], "screenshot": False}):
            r, t = self.call(**a)
            self.assertFalse(r["isError"], a)
            self.assertTrue(self.first(r).endswith('Focused window: "Inbox - Mail" (mail)'), (a, t))
        self.assertNotIn("Focused window", self.call(action="cursor_position")[1])
        self.assertNotIn("Focused window", self.call(action="zoom", region=[0, 0, 10, 10])[1])
        for tool, a in (("open_application", {"name": "Firefox"}), ("open_path", {"path": "/tmp"}),
                        ("focus_window", {"query": "fake"})):
            self.assertIn('Focused window: "Inbox - Mail" (mail)', self.call(tool, **a)[1], tool)
        r, t = self.call("computer_batch", actions=[{"action": "key", "text": "a"}, {"action": "key", "text": "b"}])
        self.assertTrue(self.first(r).splitlines()[-1].startswith("Focused window:") and "WARNING" not in t)

    def test_line_is_sanitized_and_truncated(self):
        self.focused = ("evil\x1b[31m\ntitle‮" + "x" * 300 + '"q"', "app\x00id")
        line = self.first(self.call(action="screenshot")[0]).splitlines()[-1]
        self.assertTrue(line.startswith('Focused window: "evil [31m title'), line)
        self.assertNotRegex(line, r"[\x00-\x1f‮]")
        self.assertLess(len(line), 200)
        self.assertIn("…", line)

    def test_omitted_when_unsupported_and_cached(self):
        self.mode = "unsupported"
        for _ in range(3):
            r, t = self.call(action="key", text="a")
            self.assertFalse(r["isError"])
            self.assertNotIn("Focused window", t)
            self.assertNotIn("WARNING", t)
        self.assertEqual(self.lookups, 1)                  # structural: not asked again
        self.assertEqual(len(self.fake_calls("key")), 3)

    def test_lookup_failure_does_not_fail_action(self):
        self.mode = "fail"
        r, t = self.call(action="key", text="a")
        self.assertFalse(r["isError"])
        self.assertNotIn("Focused window", t)
        self.assertEqual(len(self.fake_calls("key")), 1)
        self.mode = "ok"                                    # a transient failure is not cached
        self.assertIn("Focused window", self.call(action="screenshot")[1])

    def test_slow_lookup_is_bounded(self):
        self.mode = "slow"
        self.s.WIN_LOOKUP_S = 0.05
        self.addCleanup(setattr, self.s, "WIN_LOOKUP_S", 0.4)
        t0 = _time.monotonic()
        r, t = self.call(action="key", text="a", screenshot=False)
        self.assertLess(_time.monotonic() - t0, 0.5)
        self.assertFalse(r["isError"])
        self.assertNotIn("Focused window", t)
        self.assertEqual(len(self.fake_calls("key")), 1)

    def test_no_focused_window_is_unknown_not_guessed(self):
        from steelhand import _fakes
        _fakes.MODULES["apps"].list_windows = lambda: [{"title": "A", "app_id": "a", "focused": None}]
        self.assertNotIn("Focused window", self.call(action="screenshot")[1])
        _fakes.MODULES["apps"].list_windows = lambda: [{"title": "A", "app_id": "a", "focused": True},
                                                       {"title": "B", "app_id": "b", "focused": True}]
        self.assertNotIn("Focused window", self.call(action="screenshot")[1])

    def test_warning_on_change_only(self):
        self.call(action="screenshot")
        r, t = self.call(action="key", text="a", screenshot=False)
        self.assertNotIn("WARNING", t)                      # unchanged
        self.focused = ("Terminal", "term")                 # the human switched windows
        r, t = self.call(action="left_click", coordinate=[5, 5], screenshot=False)
        self.assertFalse(r["isError"])
        self.assertTrue(t.startswith("WARNING: the focused window changed"), t)
        self.assertIn('was "Inbox - Mail" (mail), now "Terminal" (term)', t)
        self.assertIn("take a screenshot", t)
        self.assertTrue(self.first(r).splitlines()[-1].endswith('"Terminal" (term)'))
        self.assertEqual(len(self.fake_calls("click")), 1)  # it still ran, in the current window
        self.assertNotIn("WARNING", self.call(action="key", text="b", screenshot=False)[1])   # told once

    def test_title_change_in_same_app_is_a_note(self):
        self.call(action="screenshot")
        self.focused = ("Compose - Mail", "mail")
        t = self.call(action="key", text="a", screenshot=False)[1]
        self.assertTrue(t.startswith("NOTE:") and "WARNING" not in t, t)

    def test_no_warning_without_prior_result_or_for_readonly(self):
        self.assertNotIn("WARNING", self.call(action="key", text="a", screenshot=False)[1])
        self.call(action="screenshot")
        self.focused = ("Terminal", "term")
        self.assertNotIn("WARNING", self.call(action="cursor_position")[1])
        self.assertIn("WARNING", self.call(action="key", text="a", screenshot=False)[1])

    def test_batch_warns_at_start_only(self):
        self.call(action="screenshot")
        n = self.lookups
        self.focused = ("Terminal", "term")
        r, t = self.call("computer_batch", actions=[{"action": "key", "text": "a"}, {"action": "key", "text": "b"}])
        self.assertTrue(t.startswith("WARNING:"), t)
        self.assertEqual(t.count("WARNING"), 1)
        self.assertEqual(len(self.fake_calls("key")), 2)
        self.assertEqual(self.lookups - n, 2)               # one pre-check, one closing line: none between steps
        # a batch of read-only steps never warns
        self.focused = ("Third", "third")
        self.assertNotIn("WARNING", self.call("computer_batch", actions=[{"action": "screenshot"}])[1])

    def test_expect_window_match_and_mismatch(self):
        r, t = self.call(action="key", text="a", expect_window="INBOX")        # title, case-insensitive
        self.assertFalse(r["isError"], t)
        r, t = self.call(action="key", text="b", expect_window="Mail")         # app id
        self.assertFalse(r["isError"], t)
        n = len(self.fake_calls("key"))
        for a in ({"action": "key", "text": "c"}, {"action": "type", "text": "x"},
                  {"action": "left_click", "coordinate": [5, 5]}, {"action": "scroll", "coordinate": [5, 5],
                                                                   "scroll_direction": "down"},
                  {"action": "left_click_drag", "coordinate": [9, 9]}, {"action": "mouse_move", "coordinate": [9, 9]}):
            r, t = self.call(expect_window="firefox", **a)
            self.assertTrue(r["isError"], a)
            self.assertIn("Nothing was sent", t)
            self.assertIn('"Inbox - Mail"', t)
        self.assertEqual(len(self.fake_calls("key")), n)
        for name in ("type_text", "click", "scroll", "drag", "move"):
            self.assertEqual(self.fake_calls(name), [], name)
        # read-only actions are not guarded
        self.assertFalse(self.call(action="screenshot", expect_window="firefox")[0]["isError"])

    def test_expect_window_batch(self):
        steps = [{"action": "left_click", "coordinate": [5, 5]}, {"action": "key", "text": "a"}]
        r, t = self.call("computer_batch", actions=steps, expect_window="firefox")
        self.assertTrue(r["isError"])
        self.assertIn("Nothing was sent", t)
        self.assertEqual(self.fake_calls("click") + self.fake_calls("key"), [])
        r, t = self.call("computer_batch", actions=steps, expect_window="mail")
        self.assertFalse(r["isError"], t)
        self.assertEqual(len(self.fake_calls("click")), 1)
        # per-step expect_window would be silently weaker than it looks: refused
        r, t = self.call("computer_batch", actions=[{"action": "key", "text": "a", "expect_window": "mail"}])
        self.assertTrue(r["isError"])
        self.assertIn("top level", t)

    def test_expect_window_unsupported_or_unknown(self):
        self.mode = "unsupported"
        r, t = self.call(action="key", text="a", expect_window="mail")
        self.assertTrue(r["isError"])
        self.assertIn("use screenshots", t)
        self.assertIn("Nothing was sent", t)
        self.assertEqual(self.fake_calls("key"), [])
        self.assertFalse(self.call(action="key", text="a")[0]["isError"])      # without it: unaffected
        self.mode = "ok"
        self.s._WIN["unsupported"] = False
        self.mode = "fail"
        r, t = self.call(action="key", text="a", expect_window="mail")
        self.assertTrue(r["isError"])
        self.assertIn("could not be checked", t)

    def test_expect_window_validated_before_anything_runs(self):
        for bad in (5, "", "   ", "x" * 201, ["a"]):
            r, t = self.call(action="key", text="a", expect_window=bad)
            self.assertTrue(r["isError"], bad)
            self.assertIn("expect_window", t)
            r, t = self.call("computer_batch", actions=[{"action": "key", "text": "a"}], expect_window=bad)
            self.assertTrue(r["isError"], bad)
        self.assertEqual(self.fake_calls("key"), [])
        self.assertEqual(self.lookups, 0)

    def test_schema_documents_expect_window(self):
        tools = {t["name"]: t for t in self.s.tools_list()}
        self.assertEqual(tools["computer"]["inputSchema"]["properties"]["expect_window"]["type"], "string")
        self.assertEqual(tools["computer_batch"]["inputSchema"]["properties"]["expect_window"]["type"], "string")
        self.assertNotIn("expect_window", tools["computer_batch"]["inputSchema"]["properties"]["actions"]["items"]["properties"])
        self.assertIn("expect_window", self.s.INSTRUCTIONS)

    def test_action_log_never_holds_window_titles(self):
        self.focused = ("Secret: salary offer", "mail")
        self.call(action="screenshot")
        self.focused = ("Payroll - Private", "mail")
        self.call(action="key", text="a", screenshot=False)                      # NOTE path
        self.call(action="key", text="a", expect_window="Secret: salary offer")  # refused (log_msg)
        self.call("computer_batch", actions=[{"action": "key", "text": "a"}], expect_window="Secret: salary")
        path = os.path.join(self.home, ".local", "state", "steel-hand", "actions.log")
        with open(path) as f:
            raw = f.read()
        recs = [json.loads(x) for x in raw.splitlines()]
        self.assertEqual(len(recs), 4)
        for needle in ("salary", "Payroll", "Private", "Secret"):
            self.assertNotIn(needle, raw)
        self.assertEqual(recs[2]["args"]["expect_window"], {"len": 20})
        self.assertFalse(recs[2]["ok"])
        self.assertIn("Refused", recs[2]["error"])


def c_w(server):
    return server._dims()[0]


class TestReviewFixes2(unittest.TestCase):
    """In-process: a real InputController on fake devices behind the server (nothing reaches the desktop)."""

    def setUp(self):
        from unittest import mock
        sys.path.insert(0, ROOT)
        from steelhand import server
        self.s, self.mock = server, mock
        self.home = tempfile.mkdtemp(prefix="sh-rf2-")
        self.addCleanup(shutil.rmtree, self.home, True)
        env = {"HOME": self.home, "STEELHAND_FAKE_BACKENDS": "1", "STEELHAND_FAKE_LOG": os.path.join(self.home, "f.log"),
               "STEELHAND_SETTLE_MS": "0", "STEELHAND_POINTER_INSTANT": "1"}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        for k in ("STEELHAND_DISABLED", "STEELHAND_STOP_FILE", "XDG_CONFIG_HOME"):
            os.environ.pop(k, None)
        server._WIN.update(last=None, unsupported=False, busy=False)
        self.addCleanup(setattr, server, "_INPUT", None)

    def controller(self):
        from steelhand import input as inp
        from steelhand import keymap as km
        log = []

        class Dev:
            supports_hires = True

            def __init__(self, tag):
                self.tag = tag

            def emit(self, events, syn=True):
                log.append((self.tag, list(events)))

            def close(self):
                pass
        c = inp.InputController(backend="uinput", position_provider=None)
        c._backend, c._backend_why = "uinput", "test"
        c._ptr, c._kbd = Dev("ptr"), Dev("kbd")
        c._calibration = lambda: None
        us = km.build_keymap(km.RMLVO(layout="us"))
        c._get_keymap = lambda refresh=False: us
        c.set_abort_check(self.s.abort_requested)
        self.s._INPUT = c
        self.addCleanup(lambda: (setattr(c, "_ptr", None), setattr(c, "_kbd", None), c.close()))
        return c, log

    def call(self, tool="computer", **a):
        r = self.s.call_tool(tool, a)
        return r, "\n".join(x["text"] for x in r["content"] if x["type"] == "text")

    def test_failed_held_move_is_cancelled_and_reports_where_it_was_released(self):
        # left_mouse_down, then a mouse_move that fails with the button held (e.g. a refused monitor-edge
        # crossing): Escape, back to where the button went down, release there -- and say so
        from steelhand import keymap as km
        from steelhand import uinput as ui
        from steelhand.input import InputError
        c, log = self.controller()
        r, _t = self.call(action="left_mouse_down", coordinate=[400, 300], screenshot=False)
        self.assertFalse(r["isError"])

        def refused(*_a, **_k):
            raise InputError("refused: the pointer could not be moved from monitor A onto monitor B")
        c._glide = refused
        r, text = self.call(action="mouse_move", coordinate=[1200, 500], screenshot=False)
        self.assertTrue(r["isError"])
        self.assertIn("could not be moved", text)
        self.assertIn("Escape was pressed", text)
        self.assertIn("released there, at (400, 300) in screenshot coordinates", text)
        flat = [(tag, e) for tag, evs in log for e in evs]
        esc = flat.index(("kbd", (ui.EV_KEY, km.KEY["esc"], 1)))
        down = flat.index(("ptr", (ui.EV_KEY, ui.BTN_LEFT, 1)))
        up = flat.index(("ptr", (ui.EV_KEY, ui.BTN_LEFT, 0)))
        self.assertLess(down, esc)
        self.assertLess(esc, up)
        self.assertEqual(c._buttons_down, set())

    def test_failed_held_move_after_stop_only_releases(self):
        from steelhand import uinput as ui
        c, log = self.controller()
        self.call(action="left_mouse_down", coordinate=[400, 300], screenshot=False)
        with self.mock.patch.object(self.s, "kill_reason", lambda: "stop"):
            self.assertIsNone(self.s._safe_release(cancel=True))      # server side: no cancel at all
        flat = [(tag, e) for tag, evs in log for e in evs]
        self.assertIn(("ptr", (ui.EV_KEY, ui.BTN_LEFT, 0)), flat)
        self.assertFalse([e for tag, e in flat if tag == "kbd" and e[2] == 1])   # no key pressed
        self.assertEqual(c._buttons_down, set())
        # controller side: the kill switch engaged -> release only, no key, no motion
        self.call(action="left_mouse_down", coordinate=[400, 300], screenshot=False)
        n = len(log)
        c.set_abort_check(lambda: True)
        info = c.cancel_held_buttons()
        self.assertTrue(info["stopped"])
        self.assertEqual(log[n:], [("ptr", [(ui.EV_KEY, ui.BTN_LEFT, 0)])])

    def _fake_indicator(self):
        sent = []

        class FakeInd:
            alive, banner_gate, hitboxes = True, False, []

            def send(self, m, timeout=None):
                sent.append((time.monotonic(), dict(m), "send"))
                return True

            def try_send(self, m):
                sent.append((time.monotonic(), dict(m), "try"))
                return True
        self.s._HAND.update(on=None, rl=None, armed=False)
        self.addCleanup(self.s._HAND.update, on=None, rl=None, armed=False)
        return FakeInd(), sent

    def test_steel_hand_follows_the_glide_rate_limited_and_never_blocking(self):
        c, _log = self.controller()
        c.set_motion_hook(self.s._hand_motion)
        fake, sent = self._fake_indicator()
        c._pos = (0.05, 0.05)                      # not during a pointer action: nothing is sent
        with self.mock.patch.dict(os.environ, {"STEELHAND_POINTER_INSTANT": "0", "STEELHAND_FAKE_INDICATOR": "1"}), \
                self.mock.patch.object(self.s, "_indicator", lambda start=True: fake):
            r, _t = self.call(action="mouse_move", coordinate=[1200, 800], screenshot=False)
            self.assertFalse(r["isError"])
            n = len(sent)
            self.call(action="key", text="a", screenshot=False)
            self.call(action="cursor_position")
        hand = [x for x in sent[:n] if x[1]["t"] == "hand"]
        glide = [x for x in hand if x[2] == "try"]
        self.assertGreaterEqual(len(glide), 3)                        # it followed the glide ...
        from steelhand import indicator as ind
        hz = ind.HAND_RATE_HZ
        gaps = [b[0] - a[0] for a, b in zip(glide, glide[1:])]
        self.assertGreaterEqual(min(gaps), 1 / hz - 0.004)              # ... at most HAND_RATE_HZ per second
        span = glide[-1][0] - glide[0][0]
        self.assertLessEqual(len(glide), span * hz + 2)
        self.assertGreaterEqual(len(glide), span * 120 * 0.6)          # ~every glide step (120/s), not 30/s
        # the final position is delivered exactly once (by the glide, else by the action's end)
        self.assertAlmostEqual(hand[-1][1]["x"], 1200.5 / c_w(self.s), places=4)
        self.assertEqual(len([x for x in hand if abs(x[1]["x"] - hand[-1][1]["x"]) < 1e-9
                              and abs(x[1]["y"] - hand[-1][1]["y"]) < 1e-9]), 1)
        self.assertFalse([x for x in sent[n:] if x[1]["t"] == "hand"])   # keys / reads move no hand
        self.assertFalse(self.s._HAND["armed"])

    def test_motion_hook_is_installed_on_the_input_controller(self):
        made = self.mock.Mock()
        made.available.return_value = (True, "")
        mod = self.mock.Mock(InputController=lambda: made)
        with self.mock.patch.object(self.s, "_mod", lambda name: mod), \
                self.mock.patch.object(self.s, "_INPUT", None):
            self.s._inp()
        made.set_motion_hook.assert_called_once_with(self.s._hand_motion)

    def test_coordinate_less_pointer_actions_are_marked_at_cursor(self):
        c, _log = self.controller()
        seen = []
        for name in ("click", "scroll", "drag"):
            setattr(c, name, (lambda n: lambda *a, **k: seen.append((n, k.get("at_cursor"))))(name))
        c._pos = (0.5, 0.5)
        self.call(action="left_click", screenshot=False)
        self.call(action="left_click", coordinate=[10, 10], screenshot=False)
        self.call(action="scroll", scroll_direction="down", screenshot=False)
        self.call(action="left_click_drag", coordinate=[10, 10], screenshot=False)
        self.call(action="left_click_drag", start_coordinate=[5, 5], coordinate=[10, 10], screenshot=False)
        self.assertEqual(seen, [("click", True), ("click", False), ("scroll", True), ("drag", True), ("drag", False)])

    def test_explicit_settle_ms_of_open_application_is_not_tripled(self):
        # review finding: settle_ms=6000 waited 18 s (x3 meant for the default settle)
        waits = []
        with self.mock.patch.object(self.s, "_sleep_unless_aborted", lambda s: waits.append(round(s, 3)) or True), \
                self.mock.patch.dict(os.environ, {"STEELHAND_SETTLE_MS": "200"}):
            self.call("open_application", name="gedit", settle_ms=300)
            self.call("open_application", name="gedit")
            self.call("open_path", path=self.home, settle_ms=100)
        self.assertEqual(waits, [0.3, 0.6, 0.1])

    def test_drag_failing_mid_way_says_where_the_button_was_released(self):
        from steelhand.input import InputError
        c, log = self.controller()
        orig = c._btn

        def btn(code, down):
            orig(code, down)
            if down:                                    # the device dies right after the press

                def dead(*_a):
                    raise InputError("input injection failed: No such device")
                c._move_abs = dead
        c._btn = btn
        r, text = self.call(action="left_click_drag", start_coordinate=[100, 200], coordinate=[900, 600],
                            screenshot=False)
        self.assertTrue(r["isError"])
        self.assertIn("No such device", text)
        self.assertIn("could not be moved back", text)
        self.assertIn("released where the pointer was, at (100, 200) in screenshot coordinates", text)
        self.assertNotIn("normalized", text)                # worded once, in screenshot pixels
        self.assertEqual(c._buttons_down, set())


class TestIndicatorBannerGate(unittest.TestCase):
    """GNOME notification mode: no action and no capture while the indicator's banner is up, and a
    Stop pressed on that banner during the wait still stops the pending action."""

    def setUp(self):
        from unittest import mock
        sys.path.insert(0, ROOT)
        from steelhand import server
        self.s = server
        self.home = tempfile.mkdtemp(prefix="sh-gate-")
        self.addCleanup(shutil.rmtree, self.home, True)
        self.fakelog = os.path.join(self.home, "fake.log")
        self.stop = os.path.join(self.home, "STOP")
        env = {"HOME": self.home, "STEELHAND_FAKE_BACKENDS": "1", "STEELHAND_FAKE_LOG": self.fakelog,
               "STEELHAND_SETTLE_MS": "0", "STEELHAND_STOP_FILE": self.stop}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        for k in ("STEELHAND_DISABLED", "XDG_CONFIG_HOME"):
            os.environ.pop(k, None)
        server._INPUT = None
        saved = dict(server._IND)
        self.addCleanup(server._IND.update, saved)
        self.addCleanup(setattr, server, "_INPUT", None)
        self.events = []
        test = self

        class GateClient:
            alive, banner_gate, hitboxes = True, True, []

            def send(self, obj):
                test.events.append(("send", obj.get("t")))
                return True

            def wait_clear(self, timeout=None, abort=None):
                test.events.append(("wait_clear",))
                if test.press_stop_during_wait:
                    open(test.stop, "w").close()
                return True

            import contextlib

            @contextlib.contextmanager
            def hidden(self, timeout=0.15):
                test.events.append(("hidden",))
                yield True

        self.press_stop_during_wait = False
        server._IND.update(client=GateClient(), gave_up=False)

    def keys_pressed(self):
        if not os.path.exists(self.fakelog):
            return []
        with open(self.fakelog) as f:
            return [json.loads(x) for x in f if x.strip() and json.loads(x)["call"] == "key"]

    def test_action_waits_for_the_banner(self):
        self.s.run_action({"action": "key", "text": "a", "screenshot": False})
        self.assertEqual(self.events[:2], [("send", "action"), ("wait_clear",)])
        self.assertEqual(len(self.keys_pressed()), 1)

    def test_stop_pressed_while_the_banner_is_up_stops_the_action(self):
        self.press_stop_during_wait = True
        with self.assertRaises(self.s.ActionError) as cm:
            self.s.run_action({"action": "key", "text": "a", "screenshot": False})
        self.assertIn("DISABLED", str(cm.exception))
        self.assertEqual(self.keys_pressed(), [])

    def test_capture_waits_for_the_banner_before_hiding(self):
        self.s._capture(lambda: self.events.append(("capture",)))
        self.assertEqual(self.events, [("wait_clear",), ("hidden",), ("capture",)])


class ScrollText(unittest.TestCase):
    """The scroll reply says what really went out (A3)."""

    def setUp(self):
        global server
        from steelhand import server

    def test_whole_notches_only_path_says_so(self):
        t = server._scroll_text("down", 0.5, "", {"dy": 1.0, "dx": 0.0, "hires": False, "path": "xtest"})
        self.assertIn("by 1 whole notch ", t)
        self.assertIn("asked 0.5", t)
        self.assertNotIn("by 0.5", t)

    def test_fraction_names_the_high_resolution_steps(self):
        t = server._scroll_text("up", 0.25, "", {"dy": -0.25, "dx": 0.0, "hires": True, "path": "uinput"})
        self.assertIn("sent as 30/120 high-resolution", t)
        self.assertIn("whole notches", t)

    def test_niri_and_hyprland_say_what_whole_notch_apps_get(self):
        sent = {"dy": 0.5, "dx": 0.0, "hires": True, "path": "uinput"}
        niri = server._scroll_text("down", 0.5, "", sent, "niri")
        self.assertIn("sent as 60/120", niri)
        self.assertIn("niri passes it on", niri)
        self.assertNotIn("0.5 can arrive as 1 or as nothing", niri)
        hypr = server._scroll_text("down", 0.5, "", sent, "hyprland")
        self.assertIn("rounded up", hypr)
        self.assertIn("1 whole notch", hypr)
        self.assertNotIn("0.5 can arrive as 1 or as nothing", hypr)
        self.assertIn("KWin passes it on", server._scroll_text("down", 0.5, "", sent, "kde"))
        for comp in ("", "sway", "gnome", "cosmic"):
            self.assertIn("0.5 can arrive as 1 or as nothing", server._scroll_text("down", 0.5, "", sent, comp))
        self.assertEqual(server._scroll_text("down", 2, "", {"dy": 2.0, "dx": 0.0, "hires": True}, "niri"),
                         "Scrolled down by 2 notches.")

    def test_whole_notch_plain(self):
        self.assertEqual(server._scroll_text("left", 2, "", {"dx": -2.0, "dy": 0.0, "hires": True, "path": "uinput"}),
                         "Scrolled left by 2 notches.")
        self.assertEqual(server._scroll_text("left", 2, "", None), "Scrolled left by 2 notches.")


class HoverHoldEvents(unittest.TestCase):
    """Indicator events -> the input hooks (KWin 5.27 Stop-while-typing)."""

    def setUp(self):
        global server
        from steelhand import server
        self.saved = dict(server._HOVER)
        server._HOVER.update(on=False, seen=False, stop_t=None)
        server._HOVER["back"] = __import__("threading").Event()
        self.addCleanup(server._HOVER.update, self.saved)

    def test_hold_on_off(self):
        server._on_indicator_event("hold_on")
        self.assertTrue(server._hover_hold())
        server._on_indicator_event("hold_off")
        self.assertFalse(server._hover_hold())

    def test_a_dead_helper_ends_the_hold(self):
        server._on_indicator_event("hold_on")
        server._on_indicator_event("helper_gone")
        self.assertFalse(server._hover_hold())

    def test_release_waits_for_focus_back_only_after_a_held_stop(self):
        import time as _t
        t0 = _t.monotonic()
        server._focus_back_wait(0.5)                    # no hold ever seen (other desktops): no wait
        self.assertLess(_t.monotonic() - t0, 0.1)
        server._on_indicator_event("hold_on")
        with mock.patch.object(server, "_latch_set"), mock.patch.object(server, "_file_exists", return_value=True), \
                mock.patch.object(server, "_safe_release"), mock.patch.object(server, "_LATCH", {"file_seen": True}):
            server._on_indicator_event("user_stop")
        t0 = _t.monotonic()
        server._focus_back_wait(0.3)                    # nothing came back: bounded wait
        self.assertGreaterEqual(_t.monotonic() - t0, 0.25)
        server._on_indicator_event("focus_back")
        t0 = _t.monotonic()
        server._focus_back_wait(0.3)
        self.assertLess(_t.monotonic() - t0, 0.1)
