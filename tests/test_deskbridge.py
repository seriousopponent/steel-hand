"""steelhand.deskbridge: KWin scripting / GNOME extension bridges (no real D-Bus, no real compositor)."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from steelhand import apps, deskbridge, env  # noqa: E402
from tests.wl_fake import FakeCompositor  # noqa: E402

try:
    from gi.repository import GLib  # noqa: F401
    HAVE_GI = True
except Exception:  # noqa: BLE001
    HAVE_GI = False

U1 = "{11111111-1111-1111-1111-111111111111}"
U2 = "{22222222-2222-2222-2222-222222222222}"
U3 = "{33333333-3333-3333-3333-333333333333}"


def kw(id_, title, **kw_):
    d = {"id": id_, "title": title, "rc": "rc." + title.lower(), "df": "", "active": False, "minimized": False,
         "fullscreen": False, "maximized": False, "normal": True, "dialog": False, "special": False,
         "skipTaskbar": False, "skipSwitcher": False, "deleted": False, "managed": True}
    d.update(kw_)
    return d


class KWinAnswers(unittest.TestCase):
    def test_window_filter_and_app_id(self):
        r = {"wins": [kw(U1, "Editor", df="org.kde.kate", active=True),
                      kw(U2, "", normal=False, special=True),                       # panel
                      kw(U3, "Bridge", skipTaskbar=True, skipSwitcher=True),          # hidden helper
                      kw("{bad}", "Bad uuid"),
                      kw("{44444444-4444-4444-4444-444444444444}", "Dlg", normal=False, dialog=True, maximized=None),
                      kw("{55555555-5555-5555-5555-555555555555}", "Gone", deleted=True)]}
        ws = deskbridge.kwin_windows(r)
        self.assertEqual([w["title"] for w in ws], ["Editor", "Dlg"])
        self.assertEqual(ws[0]["app_id"], "org.kde.kate")        # desktop file name wins
        self.assertEqual(ws[1]["app_id"], "rc.dlg")              # else the resource class
        self.assertTrue(ws[0]["focused"])
        self.assertIsNone(ws[1]["maximized"])                    # KWin 5.27: no maximizeMode property

    def test_pointer_kwin6_output_names(self):
        d = deskbridge.kwin_pointer({"x": 2000, "y": 100, "at": "B",
                                     "screens": [["A", 0, 0, 1920, 1080], ["B", 1920, 0, 1280, 1024]]})
        self.assertEqual(d["output"], "B")
        self.assertEqual(d["rect"], (1920.0, 0.0, 1280.0, 1024.0))
        self.assertEqual(d["global"], (2000.0, 100.0))
        self.assertAlmostEqual(d["norm"][0], 2000 / 3200)
        self.assertAlmostEqual(d["norm"][1], 100 / 1080)

    def test_pointer_kwin527_screen_index(self):
        d = deskbridge.kwin_pointer({"x": 10, "y": 1500, "at": 1,
                                     "screens": [["", 0, 0, 1920, 1080], ["", 0, 1080, 1920, 1080]]})
        self.assertEqual(d["rect"], (0.0, 1080.0, 1920.0, 1080.0))
        self.assertTrue(d["inside"])

    def test_pointer_falls_back_to_containment_and_rejects_garbage(self):
        d = deskbridge.kwin_pointer({"x": 5, "y": 5, "at": None, "screens": [["A", 0, 0, 100, 100]]})
        self.assertEqual(d["output"], "A")
        self.assertIsNone(deskbridge.kwin_pointer({"x": "nan?", "y": 1, "screens": [["A", 0, 0, 9, 9]]}))
        self.assertIsNone(deskbridge.kwin_pointer({"x": 1, "y": 1, "screens": []}))

    def test_session_compositor_check(self):
        self.assertTrue(deskbridge.is_session_compositor(10, 10))
        with mock.patch.object(deskbridge, "_ppid", return_value=7):
            self.assertTrue(deskbridge.is_session_compositor(10, 7))     # kwin_wayland_wrapper owns the socket
            self.assertFalse(deskbridge.is_session_compositor(10, 8))
        self.assertFalse(deskbridge.is_session_compositor(None, 8))
        self.assertFalse(deskbridge.is_session_compositor(10, None))

    def test_gnome_answers(self):
        ws = deskbridge.gnome_windows([{"id": "123", "title": "T", "app_id": "a", "focused": True, "minimized": False,
                                        "maximized": None, "fullscreen": False},
                                       {"id": "x; rm", "title": "evil"}, "junk"])
        self.assertEqual(len(ws), 1)
        self.assertIsNone(ws[0]["maximized"])
        self.assertTrue(ws[0]["focused"])


class _Inv:
    def return_value(self, _v):
        pass


@unittest.skipUnless(HAVE_GI, "needs PyGObject")
class KWinScriptRun(unittest.TestCase):
    """KWin.run against a fake bus: the answer is accepted only from KWin with the token, the script
    file lives in the private runtime dir and is gone afterwards, and the script is always unloaded."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.chmod(self.tmp, 0o700)
        p = mock.patch.object(env, "runtime_dir", return_value=self.tmp)
        p.start()
        self.addCleanup(p.stop)

    def make(self, answer="kwin", reply=None, new_path=True):
        from gi.repository import GLib
        calls = []
        regs = {}
        tc = self

        class Bus:
            def get_unique_name(self):
                return ":1.50"

            def register_object(self, path, iface, cb, *_a):
                regs[path] = cb
                return 7

            def unregister_object(self, rid):
                calls.append(("unregister", rid))

            def call_sync(self, dest, path, iface, method, args, *_a):
                calls.append((dest, path, method))
                if method == "loadScript":
                    fn, plugin = args.unpack()
                    with open(fn) as f:
                        tc.src = f.read()
                    tc.fn = fn
                    tc.assertEqual(os.stat(fn).st_mode & 0o777, 0o600)
                    return GLib.Variant("(i)", (3,))
                if method == "run":
                    if new_path and path != "/Scripting/Script3":
                        raise GLib.Error("no such object")
                    if not new_path and path == "/Scripting/Script3":
                        raise GLib.Error("no such object")
                    token = json.loads(tc.src.split("'Reply', ", 1)[1].split(",", 1)[0])
                    rpath = list(regs)[0]
                    sender = ":1.9" if answer == "kwin" else ":1.66"
                    data = json.dumps(reply if reply is not None else {"ok": 1})
                    regs[rpath](None, sender, rpath, "", "Reply", GLib.Variant("(ss)", (token, data)), _Inv())
                    if answer == "forged-token":
                        pass
                    return None
                return None
        b = deskbridge.KWin.__new__(deskbridge.KWin)
        b.bus, b.owner, b.stats = Bus(), ":1.9", {"calls": 0, "last_ms": None, "max_ms": 0.0}
        return b, calls

    def test_round_trip_kwin6_and_cleanup(self):
        b, calls = self.make(reply={"x": 1})
        self.assertEqual(b.run("r = {x: 1};"), {"x": 1})
        self.assertFalse(os.path.exists(self.fn))
        self.assertTrue(self.fn.startswith(os.path.join(self.tmp, "steel-hand")))
        self.assertIn((":1.9", "/Scripting", "unloadScript"), calls)
        self.assertIn(("unregister", 7), calls)
        self.assertTrue(all(c[0] == ":1.9" for c in calls if len(c) == 3))   # only the checked owner

    def test_kwin5_script_path(self):
        b, calls = self.make(new_path=False)
        b.run("r = {};")
        self.assertIn((":1.9", "/3", "run"), calls)

    def test_answer_from_another_sender_is_ignored(self):
        b, calls = self.make(answer="other")
        with self.assertRaises(deskbridge.BridgeError):
            b.run("r = {};", timeout=0.3)
        self.assertIn((":1.9", "/Scripting", "unloadScript"), calls)
        self.assertFalse(os.path.exists(self.fn))

    def test_script_error_is_reported(self):
        b, _ = self.make(reply={"error": "TypeError: boom"})
        with self.assertRaises(deskbridge.BridgeError) as cm:
            b.run("r = {};")
        self.assertIn("boom", str(cm.exception))

    def test_consts_are_json_literals_and_ids_validated(self):
        b, _ = self.make(reply={"found": True})
        self.assertTrue(b.activate(U1))
        self.assertIn('var TARGET = "%s";' % U1, self.src)
        with self.assertRaises(deskbridge.BridgeError):
            b.activate('"); evil(); ("')


class FakeBridge:
    kind = "kwin-script"
    method = "kwin-scripting"

    def __init__(self, wins):
        self.wins = wins
        self.activated = []

    def windows(self):
        return [dict(w) for w in self.wins]

    def activate(self, raw):
        self.activated.append(raw)
        for w in self.wins:
            w["focused"] = w["raw"] == raw
            if w["raw"] == raw:
                w["minimized"] = False
        return any(w["raw"] == raw for w in self.wins)

    def pointer(self):
        return {"output": "A", "rect": (0, 0, 100, 100), "global": (25.0, 50.0), "inside": True, "norm": (0.25, 0.5)}


def _wl_env(path, desktop):
    return mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": path, "XDG_SESSION_TYPE": "wayland",
                                        "XDG_CURRENT_DESKTOP": desktop, "STEELHAND_SESSION_TYPE": "wayland"})


class AppsOverBridge(unittest.TestCase):
    WINS = [{"raw": U1, "title": "Konsole", "app_id": "org.kde.konsole", "focused": False, "minimized": True,
             "maximized": False, "fullscreen": False},
            {"raw": U2, "title": "Dolphin", "app_id": "org.kde.dolphin", "focused": True, "minimized": False,
             "maximized": None, "fullscreen": False}]

    def setUp(self):
        fc = FakeCompositor("none", [])
        self.addCleanup(fc.close)
        p = _wl_env(fc.path, "KDE")
        p.start()
        self.addCleanup(p.stop)
        self.br = FakeBridge([dict(w) for w in self.WINS])

    def test_list_falls_back_to_the_bridge(self):
        with mock.patch.object(deskbridge, "get", return_value=self.br):
            ws = apps.list_windows()
        self.assertEqual([w["title"] for w in ws], ["Konsole", "Dolphin"])
        self.assertEqual(ws[0]["minimized"], True)
        self.assertIsNone(ws[1]["maximized"])                     # unknown stays unknown
        self.assertTrue(ws[0]["id"].startswith("w") and len(ws[0]["id"]) == 9)
        self.assertNotIn("id_scope", ws[0])

    def test_focus_by_query_and_id_over_the_bridge(self):
        with mock.patch.object(deskbridge, "get", return_value=self.br):
            r = apps.focus_window("konsole")
            self.assertEqual((r["focused"], r["title"], r["method"]), (True, "Konsole", "kwin-scripting"))
            self.assertEqual(self.br.activated, [U1])
            wid = [w for w in apps.list_windows() if w["title"] == "Dolphin"][0]["id"]
            r = apps.focus_window(id=wid)
            self.assertEqual(r["title"], "Dolphin")
            with self.assertRaises(apps.AppError):
                apps.focus_window(id="w00000000")

    def test_focus_not_confirmed_is_an_error(self):
        br = FakeBridge([dict(w) for w in self.WINS])
        br.activate = lambda raw: True                             # asked, but nothing changes
        with mock.patch.object(deskbridge, "get", return_value=br):      # (waits the 2.5 s confirmation window)
            with self.assertRaises(apps.AppError) as cm:
                apps.focus_window("Konsole")
        self.assertIn("did not report", str(cm.exception))

    def test_gnome_without_extension_says_how_to_get_it(self):
        with _wl_env(os.environ["WAYLAND_DISPLAY"], "GNOME"), mock.patch.object(deskbridge, "get", return_value=None):
            with self.assertRaises(apps.AppError) as cm:
                apps.list_windows()
        self.assertIn("not supported on GNOME Wayland", str(cm.exception))
        self.assertIn("--gnome-extension", str(cm.exception))


class InputLocatorFallback(unittest.TestCase):
    def test_bridge_locator_used_when_image_copy_capture_is_missing(self):
        from steelhand import _wl, input as inp
        c = inp.InputController(backend="uinput")
        self.addCleanup(c.close)
        br = FakeBridge([])
        with mock.patch.object(_wl, "CursorLocator", side_effect=_wl.Unavailable("no icm")), \
                mock.patch.object(deskbridge, "get", return_value=br):
            d = c._locator_detail()
        self.assertEqual(d["global"], (25.0, 50.0))
        self.assertIn("kwin", c._pos_stats["method"])
        self.assertIsNone(c._locator.output_count())

    def test_unavailable_is_retried_later(self):
        from steelhand import _wl, input as inp
        c = inp.InputController(backend="uinput")
        self.addCleanup(c.close)
        now = [100.0]
        c._clock = lambda: now[0]
        with mock.patch.object(_wl, "CursorLocator", side_effect=_wl.Unavailable("no icm")), \
                mock.patch.object(deskbridge, "get", return_value=None) as g:
            self.assertIsNone(c._get_locator())
            self.assertIsNone(c._get_locator())
            self.assertEqual(g.call_count, 1)
            now[0] += inp._LOCATOR_RETRY_S + 1
            self.assertIsNone(c._get_locator())
            self.assertEqual(g.call_count, 2)


class Mirrored(unittest.TestCase):
    def mon(self, name, x, y, w, h, scale=1.0, primary=False):
        return {"name": name, "x": x, "y": y, "width": w, "height": h, "scale": scale, "primary": primary, "source": "t"}

    def test_identical_rects_are_one_target_area(self):
        out = env.merge_mirrored([self.mon("VGA-1", 0, 0, 1920, 1080), self.mon("HDMI-1", 0, 0, 1920, 1080, 2.0, True),
                                  self.mon("DP-1", 1920, 0, 1280, 1024)])
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["name"], "HDMI-1")               # the primary names the area
        self.assertEqual(out[0]["mirrors"], ["VGA-1"])
        self.assertEqual(out[0]["scale"], 2.0)
        self.assertTrue(out[0]["primary"])
        self.assertNotIn("mirrors", out[1])

    def test_a_smaller_clone_folds_into_its_container(self):
        # Mir / Xorg clone a new head at 0,0 in its own (smaller) mode
        out = env.merge_mirrored([self.mon("A", 0, 0, 1280, 1024), self.mon("B", 0, 0, 1920, 1080, primary=True),
                                  self.mon("C", 0, 0, 1024, 768)])
        self.assertEqual([(m["name"], m["mirrors"]) for m in out], [("B", ["A", "C"])])

    def test_partly_overlapping_rects_stay_separate(self):
        out = env.merge_mirrored([self.mon("A", 0, 0, 1920, 1080), self.mon("B", 1000, 0, 1920, 1080)])
        self.assertEqual(len(out), 2)

    def test_monitors_merges(self):
        with mock.patch.object(env, "session_type", return_value="x11"), \
                mock.patch.object(env, "_mons_xrandr", return_value=[self.mon("A", 0, 0, 800, 600, primary=True),
                                                                     self.mon("B", 0, 0, 800, 600)]):
            out = env.monitors()
        self.assertEqual([m["name"] for m in out], ["A"])

    def test_calibration_targets_skip_mirrored_gdk_monitors(self):
        from steelhand import calibrate

        class G:
            def __init__(self, x, y, w, h):
                self.x, self.y, self.width, self.height = x, y, w, h

        class M:
            def __init__(self, g, model):
                self.g, self.model = g, model

            def get_geometry(self):
                return self.g

            def get_model(self):
                return self.model

            def get_scale_factor(self):
                return 1

            def is_primary(self):
                return False

        class D:
            ms = [M(G(0, 0, 1920, 1080), "a"), M(G(0, 0, 1920, 1080), "b"), M(G(1920, 0, 1024, 768), "c")]

            def get_n_monitors(self):
                return 3

            def get_monitor(self, i):
                return self.ms[i]

        gm, gidx = calibrate.gdk_target_areas(D())
        self.assertEqual([m["name"] for m in gm], ["a", "c"])
        self.assertEqual(gidx, [0, 2])


if __name__ == "__main__":
    unittest.main()


class CursorSessionChoice(unittest.TestCase):
    """_wl.CursorLocator: the output whose cursor session got `enter` wins over other outputs' stale
    in-range positions (sway 1.12 sends every session a position; measured in a 3-output guest)."""

    def locate(self, script):
        import struct
        import threading
        from steelhand import _wl

        class Out:
            def __init__(self, oid, name, rect):
                self.id, self.name, self._r, self.done = oid, name, rect, True

            def rect(self):
                return self._r

            def buffer_size(self):
                return (int(self._r[2]), int(self._r[3]))

        class W:
            def __init__(self):
                self.n = 1000

            def new_id(self):
                self.n += 1
                return self.n

            def send(self, *_a):
                pass

            def sync(self):
                return 1

        L = _wl.CursorLocator.__new__(_wl.CursorLocator)
        L.w, L.osm, L.icm, L.ptr, L.h, L.timeout, L.lock, L.last_ms = W(), 1, 2, 3, {}, 0.1, threading.Lock(), None
        L.outs = {1: Out(11, "A", (0, 0, 1920, 1080)), 2: Out(12, "B", (1920, 0, 1280, 1024)),
                  3: Out(13, "C", (3200, 0, 1024, 768))}

        def pump(_cb, _deadline):
            sessions = sorted(k for k in L.h)
            for cs, name in zip(sessions, ("A", "B", "C")):
                for op, xy in script.get(name, ()):
                    L.h[cs](op, struct.pack("<ii", *xy) if xy else b"")
            return True
        L._pump_until = pump
        return L.query_detail()

    def test_entered_output_wins(self):
        d = self.locate({"A": [(2, (500, 500))], "B": [(2, (580, 400))], "C": [(0, None), (2, (400, 300))]})
        self.assertEqual(d["output"], "C")
        self.assertEqual(d["global"], (3600.0, 300.0))

    def test_without_enter_an_inside_position_still_counts(self):
        d = self.locate({"A": [(2, (-5, 10))], "B": [(2, (100, 100))]})
        self.assertEqual(d["output"], "B")
