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
from steelhand import apps, env  # noqa: E402
from tests import x11_harness  # noqa: E402
from tests.wl_fake import FakeCompositor  # noqa: E402


class Listing(unittest.TestCase):
    def test_list_shape_sorted(self):
        a = apps.list_applications()
        self.assertGreater(len(a), 3)
        for d in a:
            self.assertEqual(set(d), {"id", "name", "comment", "exec"})
            self.assertTrue(d["id"].endswith(".desktop"))
        names = [d["name"].casefold() for d in a]
        self.assertEqual(names, sorted(names))

    def test_filter(self):
        all_ = apps.list_applications()
        pick = all_[0]["name"][:4].upper()
        got = apps.list_applications(pick)
        self.assertIn(all_[0]["id"], [d["id"] for d in got])
        self.assertEqual(apps.list_applications("zzzz-no-such-app-zzzz"), [])


class Resolve(unittest.TestCase):
    def test_by_id_and_name(self):
        d = apps.list_applications()[0]
        self.assertEqual(apps._resolve(d["id"]).get_id(), d["id"])
        self.assertEqual(apps._resolve(d["id"][:-8]).get_id(), d["id"])
        self.assertEqual(apps._resolve(d["name"].upper()).get_id(), d["id"])

    def test_no_match_suggests(self):
        with self.assertRaises(apps.AppError) as cm:
            apps._resolve("qqqqzzzzxxxx")
        self.assertIn("no application matches", str(cm.exception))


class Launch(unittest.TestCase):
    def test_open_application_uses_the_observing_launcher(self):
        d = apps.list_applications()[0]
        with mock.patch.object(apps, "_launch_observed", return_value=({"status": "running", "pid": 42}, "")) as m:
            r = apps.open_application(d["id"])
        self.assertEqual((r["launched"], r["status"], r["pid"], r["id"]), (True, "running", 42, d["id"]))
        self.assertTrue(m.call_args[0][0].endswith(".desktop"))

    def _desktop(self, name, exec_line):
        d = tempfile.mkdtemp(prefix="sh-launch-")
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "sh-test-%s.desktop" % name)
        with open(path, "w") as f:
            f.write("[Desktop Entry]\nType=Application\nName=SH Test %s\nExec=%s\n" % (name, exec_line))
        info = apps.Gio.DesktopAppInfo.new_from_filename(path)
        return mock.patch.object(apps, "_resolve", return_value=info)

    def test_launch_that_exits_at_once_with_error_is_reported(self):
        # `gio launch` returned 0 for this (the old code said launched: true)
        with self._desktop("fail", "sh -c 'echo boom >&2; exit 3'"):
            with self.assertRaises(apps.AppError) as cm:
                apps.open_application("x")
        self.assertIn("exited immediately with status 3", str(cm.exception))
        self.assertIn("boom", str(cm.exception))

    def test_launch_that_exits_cleanly_is_not_claimed_running(self):
        with self._desktop("ok0", "true"):
            r = apps.open_application("x")
        self.assertEqual((r["launched"], r["status"]), (True, "exited"))
        self.assertIn("already-running instance", r["note"])

    def test_launch_still_running_is_confirmed_and_detached(self):
        with self._desktop("run", "sleep 4"):
            t = time.monotonic()
            r = apps.open_application("x")
        self.assertEqual(r["status"], "running")
        self.assertGreaterEqual(time.monotonic() - t, apps._LAUNCH_WATCH - 0.05)
        pid = r["pid"]
        self.addCleanup(lambda: os.kill(pid, 9) if os.path.exists("/proc/%d" % pid) else None)
        time.sleep(0.3)
        with open("/proc/%d/stat" % pid) as f:
            st = f.read().split()
        self.assertNotEqual(st[2], "Z")
        self.assertNotEqual(int(st[3]), os.getpid(), "the app must not be our child")

    def test_open_path_missing(self):
        with self.assertRaises(apps.AppError):
            apps.open_path("/definitely/not/here/xyz")

    def test_open_path_url_and_file(self):
        with mock.patch.object(apps, "_detached") as m:
            r = apps.open_path("https://example.com/x")
            self.assertEqual(r["kind"], "url")
            r = apps.open_path("/etc/hostname")
            self.assertEqual(r["kind"], "path")
        self.assertEqual(m.call_count, 2)

    def test_detached_live_no_stdout_no_zombie(self):
        # tiny real launch: a shell that prints to stdout/stderr then sleeps in the background
        code = ("import sys; sys.path.insert(0, %r); from steelhand import apps; "
                "apps._detached(['sh','-c','echo OUT; echo ERR >&2; (sleep 1 &) ; exit 0'])" % ROOT)
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=30)
        self.assertEqual(p.stdout, b"")
        self.assertEqual(p.returncode, 0)

    def test_detached_failure_raises(self):
        with self.assertRaises(apps.AppError):
            apps._detached(["sh", "-c", "echo bad >&2; exit 3"])


class Windows(unittest.TestCase):
    def test_list_windows(self):
        try:
            ws = apps.list_windows()
        except apps.AppError as e:
            self.skipTest(str(e))
        self.assertIsInstance(ws, list)
        for w in ws:
            self.assertEqual({"title", "app_id", "focused", "minimized", "maximized", "fullscreen"} - set(w), set())
        self.assertLessEqual(sum(1 for w in ws if w["focused"]), 1)



# --------------------------------------------------------------------------- app discovery variations
class ExtraDataDirs(unittest.TestCase):
    def test_flatpak_snap_style_exports_outside_xdg_data_dirs(self):
        d = tempfile.mkdtemp(prefix="sh-apps-")
        self.addCleanup(shutil.rmtree, d, True)
        fp = os.path.join(d, "flatpak/exports/share/applications")
        sn = os.path.join(d, "snapd/desktop/applications")
        os.makedirs(fp)
        os.makedirs(sn)
        with open(os.path.join(fp, "org.example.FlatThing.desktop"), "w") as f:
            f.write("[Desktop Entry]\nType=Application\nName=Flat Thing\nExec=flatpak run org.example.FlatThing\n")
        with open(os.path.join(sn, "snapthing_snapthing.desktop"), "w") as f:
            f.write("[Desktop Entry]\nType=Application\nName=Snap Thing\nExec=sh\n")
        with open(os.path.join(sn, "hidden.desktop"), "w") as f:
            f.write("[Desktop Entry]\nType=Application\nName=Hidden One\nExec=x\nNoDisplay=true\n")
        with mock.patch.object(apps, "_standard_app_dirs", return_value=[os.path.join(d, "flatpak/exports/share"),
                                                                           os.path.join(d, "snapd/desktop")]):
            ids = {a["id"] for a in apps.list_applications()}
            self.assertIn("org.example.FlatThing.desktop", ids)
            self.assertIn("snapthing_snapthing.desktop", ids)
            self.assertNotIn("hidden.desktop", ids)
            self.assertEqual([a["name"] for a in apps.list_applications("flat thing")], ["Flat Thing"])
            with mock.patch.object(apps, "_launch_observed", return_value=({"status": "running", "pid": 7}, "")) as m:
                r = apps.open_application("Snap Thing")
            self.assertEqual(r["id"], "snapthing_snapthing.desktop")
            self.assertTrue(m.call_args[0][0].endswith("snapthing_snapthing.desktop"))

    def test_launch_env_has_no_de_assumptions(self):
        with mock.patch.dict(os.environ, {"GDK_BACKEND": "x11", "PYTHONPATH": "/x"}):
            e = apps._env()
        self.assertNotIn("GDK_BACKEND", e)
        self.assertNotIn("PYTHONPATH", e)
        self.assertIn("XDG_DATA_DIRS", e)


class Pick(unittest.TestCase):
    ENT = [(1, {"title": "Inbox - Mail", "app_id": "firefox"}), (2, {"title": "Terminal", "app_id": "org.gnome.Terminal"}),
           (3, {"title": "Notes", "app_id": "firefox"})]

    def test_exact_beats_substring(self):
        self.assertEqual(apps._pick(self.ENT, "terminal")[0], 2)
        self.assertEqual(apps._pick(self.ENT, "inbox")[0], 1)

    def test_ambiguous_and_missing(self):
        with self.assertRaises(apps.AppError) as cm:
            apps._pick(self.ENT, "firefox")
        self.assertIn("matches 2 windows", str(cm.exception))
        with self.assertRaises(apps.AppError):
            apps._pick(self.ENT, "nothing-like-this")


class WindowIds(unittest.TestCase):
    """Two windows identical in title and app id (e.g. two Chrome profiles) can only be told apart by id."""
    TWINS = [(1, {"id": "wa", "title": "To-do - Classroom - Google Chrome", "app_id": "google-chrome"}),
             (2, {"id": "wb", "title": "To-do - Classroom - Google Chrome", "app_id": "google-chrome"}),
             (3, {"id": "wc", "title": "Terminal", "app_id": "org.gnome.Terminal"})]

    def test_identical_titles_disambiguated_by_id(self):
        with self.assertRaises(apps.AppError):
            apps._select(self.TWINS, "To-do - Classroom - Google Chrome", None)
        self.assertEqual(apps._select(self.TWINS, None, "wb")[0], 2)
        self.assertEqual(apps._select(self.TWINS, None, "wa")[0], 1)

    def test_ambiguity_message_lists_ids(self):
        with self.assertRaises(apps.AppError) as cm:
            apps._pick(self.TWINS, "classroom")
        m = str(cm.exception)
        self.assertIn("matches 2 windows", m)
        self.assertIn("id=wa 'To-do - Classroom - Google Chrome' (google-chrome)", m)
        self.assertIn("id=wb ", m)
        self.assertIn("pass one of these ids", m)
        self.assertNotIn("id=wc", m)

    def test_stale_or_unknown_id(self):
        for bad in ("wzz", "", "WA", "0x1"):
            with self.assertRaises(apps.AppError) as cm:
                apps._select(self.TWINS, None, bad)
            self.assertIn("no open window has id", str(cm.exception))
            self.assertIn("list_windows", str(cm.exception))

    def test_query_behaviour_unchanged(self):
        self.assertEqual(apps._select(self.TWINS, "terminal", None)[0], 3)
        self.assertEqual(apps._select(Pick.ENT, "inbox", None)[0], 1)

    def test_argument_validation(self):
        for kw in ({}, {"query": "  "}, {"id": " "}, {"query": "a", "id": "b"}):
            with self.assertRaises(apps.AppError):
                apps.focus_window(**kw)

    def test_positional_ids_change_when_window_set_changes(self):
        a = [{"title": "T", "app_id": "x"}, {"title": "T", "app_id": "x"}, {"title": "U", "app_id": "y"}]
        b = [dict(d) for d in a]
        apps._positional_ids(a)
        apps._positional_ids(b)
        self.assertEqual([d["id"] for d in a], [d["id"] for d in b])          # deterministic
        self.assertEqual(len({d["id"] for d in a}), 3)
        self.assertTrue(all(d["id_scope"] == "listing" for d in a))
        c = [dict(title="T", app_id="x"), dict(title="U", app_id="y")]        # one twin closed
        apps._positional_ids(c)
        self.assertNotIn(c[1]["id"], {d["id"] for d in a})
        e = [dict(title="T", app_id="x"), dict(title="T2", app_id="x"), dict(title="U", app_id="y")]
        apps._positional_ids(e)                                              # second twin retitled
        self.assertNotEqual(e[1]["id"], a[1]["id"])
        self.assertEqual(e[0]["id"], a[0]["id"])


# --------------------------------------------------------------------------- Wayland protocol decoding (fake compositor)
def _wl_env(path, desktop="COSMIC"):
    return mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": path, "XDG_SESSION_TYPE": "wayland",
                                        "XDG_CURRENT_DESKTOP": desktop, "STEELHAND_SESSION_TYPE": "wayland"})


class FakeWayland(unittest.TestCase):
    WINS = [{"title": "One", "app_id": "app.one", "states": [2]},
            {"title": "Two", "app_id": "app.two", "states": [0, 1]},
            {"title": "Three", "app_id": "app.three", "states": [3]},
            {"title": "Four", "app_id": "app.four", "states": []}]

    def run_flavour(self, flavour, desktop="COSMIC"):
        fc = FakeCompositor(flavour, self.WINS)
        self.addCleanup(fc.close)
        p = _wl_env(fc.path, desktop)
        p.start()
        self.addCleanup(p.stop)
        from steelhand import deskbridge     # never ask a real KWin / gnome-shell on the session bus
        b = mock.patch.object(deskbridge, "get", return_value=None)
        b.start()
        self.addCleanup(b.stop)
        return fc

    def states(self, ws):
        return {w["title"]: (w["focused"], w["minimized"], w["maximized"], w["fullscreen"]) for w in ws}

    def test_cosmic_state_arrives_after_roundtrip(self):
        self.run_flavour("cosmic")
        ws = apps.list_windows()
        self.assertEqual(self.states(ws), {"One": (True, False, False, False), "Two": (False, True, True, False),
                                           "Three": (False, False, False, True), "Four": (False, False, False, False)})
        self.assertEqual([w["app_id"] for w in ws], ["app.one", "app.two", "app.three", "app.four"])

    def test_wlr_foreign_toplevel(self):
        self.run_flavour("wlr", "sway")
        self.assertEqual(self.states(apps.list_windows())["Two"], (False, True, True, False))

    def test_ext_only_reports_unknown_state_not_false(self):
        self.run_flavour("ext", "KDE")
        ws = apps.list_windows()
        self.assertEqual([w["title"] for w in ws], ["One", "Two", "Three", "Four"])
        for w in ws:
            for k in ("focused", "minimized", "maximized", "fullscreen"):
                self.assertIsNone(w[k])

    def test_gnome_wayland_is_honestly_unsupported(self):
        self.run_flavour("none", "GNOME")
        with self.assertRaises(apps.AppError) as cm:
            apps.list_windows()
        self.assertIn("not supported on GNOME Wayland", str(cm.exception))

    def test_other_compositor_without_protocol(self):
        self.run_flavour("none", "KDE")
        with self.assertRaises(apps.AppError) as cm:
            apps.list_windows()
        self.assertIn("not supported", str(cm.exception))

    def test_focus_refuses_without_a_focus_protocol(self):
        self.run_flavour("ext", "KDE")
        with self.assertRaises(apps.AppError) as cm:
            apps.focus_window("Two")
        self.assertIn("not supported", str(cm.exception))

    def test_wlr_activate_unminimises_then_activates_and_is_confirmed(self):
        wins = [dict(w, states=list(w["states"])) for w in self.WINS]
        fc = FakeCompositor("wlr", wins, focus_follows=True)
        self.addCleanup(fc.close)
        p = _wl_env(fc.path, "sway")
        p.start()
        self.addCleanup(p.stop)
        r = apps.focus_window("Two")   # "Two" is maximized + minimized
        self.assertEqual((r["focused"], r["title"], r["app_id"], r["method"]),
                         (True, "Two", "app.two", "wlr-foreign-toplevel"))
        self.assertEqual(fc.wlr_requests, [("unset_minimized", "Two"), ("activate", "Two")])
        st = self.states(apps.list_windows())
        self.assertEqual(st["Two"], (True, False, True, False))
        self.assertFalse(st["One"][0])
        apps.focus_window("app.four")  # not minimised: activate only
        self.assertEqual(fc.wlr_requests[2:], [("activate", "Four")])
        self.assertTrue(self.states(apps.list_windows())["Four"][0])

    def test_wlr_activate_not_honoured_is_an_error(self):
        fc = self.run_flavour("wlr", "sway")   # the fake ignores the request: focus never moves
        with self.assertRaises(apps.AppError) as cm:
            apps.focus_window("Two")
        self.assertIn("did not report", str(cm.exception))
        self.assertEqual(fc.wlr_requests, [("unset_minimized", "Two"), ("activate", "Two")])

    def test_cosmic_activate_sends_request_and_needs_confirmation(self):
        fc = self.run_flavour("cosmic")
        with self.assertRaises(apps.AppError) as cm:  # fake compositor never changes focus -> must not claim success
            apps.focus_window("Two")  # polls ~2.5 s for the compositor to report focus
        self.assertIn("did not report", str(cm.exception))
        self.assertEqual(len(fc.activated), 1)

    TWINS = [{"title": "To-do - Classroom - Google Chrome", "app_id": "google-chrome", "states": [2]},
             {"title": "To-do - Classroom - Google Chrome", "app_id": "google-chrome", "states": []},
             {"title": "Claude", "app_id": "com.anthropic.Claude", "states": []}]

    def twins(self, flavour, desktop, **kw):
        fc = FakeCompositor(flavour, [dict(w, states=list(w["states"])) for w in self.TWINS], **kw)
        self.addCleanup(fc.close)
        p = _wl_env(fc.path, desktop)
        p.start()
        self.addCleanup(p.stop)
        from steelhand import deskbridge     # never ask a real KWin / gnome-shell on the session bus
        b = mock.patch.object(deskbridge, "get", return_value=None)
        b.start()
        self.addCleanup(b.stop)
        return fc

    def test_ext_identifier_ids_are_short_distinct_and_stable(self):
        self.twins("cosmic", "COSMIC")
        a, b = apps.list_windows(), apps.list_windows()
        ids = [w["id"] for w in a]
        self.assertEqual(ids, [w["id"] for w in b])
        self.assertEqual(len(set(ids)), 3)
        for i, w in enumerate(a):
            self.assertRegex(w["id"], r"^w[0-9a-f]{8}$")
            self.assertEqual(w["id"], "w" + apps._hash("id-%d" % i, 8))   # derived from the protocol identifier
            self.assertNotIn("id_scope", w)

    def test_cosmic_focus_by_id_picks_the_right_twin(self):
        fc = self.twins("cosmic", "COSMIC")
        second = apps.list_windows()[1]["id"]
        with self.assertRaises(apps.AppError) as cm:
            apps.focus_window("Classroom")
        self.assertIn("id=" + second, str(cm.exception))
        self.assertEqual(fc.activated, [])
        with self.assertRaises(apps.AppError) as cm:   # fake never reports focus; the request is what we check
            apps.focus_window(id=second)
        self.assertIn("did not report", str(cm.exception))
        self.assertEqual(len(fc.activated), 1)

    def test_stale_id_focuses_nothing(self):
        fc = self.twins("cosmic", "COSMIC")
        with self.assertRaises(apps.AppError) as cm:
            apps.focus_window(id="w00000000")
        self.assertIn("no open window has id 'w00000000'", str(cm.exception))
        self.assertEqual(fc.activated, [])
        fc = self.twins("wlr", "sway")
        with self.assertRaises(apps.AppError):
            apps.focus_window(id="i7-0000")
        self.assertEqual(fc.wlr_requests, [])

    def test_wlr_positional_ids_focus_the_right_twin(self):
        fc = self.twins("wlr", "sway", focus_follows=True)
        ws = apps.list_windows()
        self.assertEqual([w["id_scope"] for w in ws], ["process"] * 3)
        self.assertEqual([w["id"] for w in ws], [w["id"] for w in apps.list_windows()])
        self.assertEqual(len({w["id"] for w in ws}), 3)
        for w in ws:
            self.assertRegex(w["id"], r"^i[0-9]+-[0-9a-f]{4}$")
        r = apps.focus_window(id=ws[1]["id"])
        self.assertEqual((r["focused"], r["id"], r["method"]), (True, ws[1]["id"], "wlr-foreign-toplevel"))
        self.assertEqual(fc.activated, [0xFF000001])      # handle of the 2nd toplevel on that connection
        self.assertEqual([w["focused"] for w in apps.list_windows()], [False, True, False])
        r = apps.focus_window(id=ws[0]["id"])
        self.assertEqual([w["focused"] for w in apps.list_windows()], [True, False, False])
        self.assertEqual(apps.focus_window("claude")["app_id"], "com.anthropic.Claude")  # query still works

    def test_wlr_id_of_a_closed_twin_never_names_its_identical_replacement(self):
        # review finding: twin 1 closes, an identical twin opens -- the same title/app-id order as before,
        # so an id built from position + title would silently name the OTHER twin now
        fc = self.twins("wlr", "sway", focus_follows=True)
        a = apps.list_windows()
        fc.replace_window(0, dict(self.TWINS[0], states=[]))
        time.sleep(0.1)                                     # the fake sends the events from its thread
        b = apps.list_windows()
        self.assertEqual([w["title"] for w in b], [w["title"] for w in a[1:]] + [a[0]["title"]])
        self.assertEqual(b[0]["id"], a[1]["id"])            # the surviving twin keeps its id
        self.assertNotIn(a[0]["id"], [w["id"] for w in b])  # the closed one's id is gone ...
        self.assertNotIn(b[2]["id"], [w["id"] for w in a])  # ... and the newcomer did not inherit it
        with self.assertRaises(apps.AppError) as cm:
            apps.focus_window(id=a[0]["id"])
        self.assertIn("no open window has id", str(cm.exception))
        self.assertEqual(fc.wlr_requests, [])
        r = apps.focus_window(id=b[2]["id"])
        self.assertEqual((r["focused"], r["id"]), (True, b[2]["id"]))
        self.assertEqual(fc.activated, [0xFF000003])        # the new toplevel's handle

    def test_wlr_focus_confirmed_when_the_title_changes_on_focus(self):
        fc = self.twins("wlr", "sway", focus_follows=True, retitle_on_focus="(1) To-do - Classroom - Google Chrome")
        ws = apps.list_windows()
        r = apps.focus_window(id=ws[1]["id"])
        self.assertEqual((r["focused"], r["id"], r["title"]),
                         (True, ws[1]["id"], "(1) To-do - Classroom - Google Chrome"))
        after = apps.list_windows()
        self.assertEqual(after[1]["id"], ws[1]["id"])       # a title change keeps the id
        self.assertTrue(after[1]["focused"])

    def test_unreachable_compositor(self):
        with mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "/nonexistent/wl", "STEELHAND_SESSION_TYPE": "wayland"}):
            with self.assertRaises(apps.AppError):
                apps.list_windows()


# --------------------------------------------------------------------------- X11 (real Xlib against a nested server)
_REASON = x11_harness.unavailable_reason()


@unittest.skipIf(_REASON, _REASON or "")
class NestedXWindows(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.x = x11_harness.NestedX(800, 600)
        try:
            cls.a = cls.x.client("Alpha win", 50, 60, w=400, h=300)
            cls.b = cls.x.client("Beta win", 500, 200, w=250, h=200)
            time.sleep(0.5)
        except BaseException:
            cls.x.stop()
            raise
        cls.patch = mock.patch.dict(os.environ, {"DISPLAY": cls.x.display, "STEELHAND_SESSION_TYPE": "x11"})
        cls.patch.start()

    @classmethod
    def tearDownClass(cls):
        cls.patch.stop()
        cls.x.stop()

    def by_title(self):
        return {w["title"]: w for w in apps.list_windows()}

    def test_1_no_ewmh_wm_tree_walk_and_geometry(self):
        ws = self.by_title()
        self.assertEqual(set(ws), {"Alpha win", "Beta win"})
        a = ws["Alpha win"]
        self.assertEqual((a["x"], a["y"], a["width"], a["height"]), (50, 60, 400, 300))
        self.assertEqual(a["app_id"], "SteelhandTest")
        self.assertFalse(a["minimized"])

    def test_2_focus_without_wm_uses_xsetinputfocus_and_is_verified(self):
        r = apps.focus_window("beta")
        self.assertEqual((r["focused"], r["method"], r["title"]), (True, "xsetinputfocus", "Beta win"))
        self.assertEqual({t: w["focused"] for t, w in self.by_title().items()}, {"Alpha win": False, "Beta win": True})
        apps.focus_window("Alpha win")
        self.assertTrue(self.by_title()["Alpha win"]["focused"])
        with self.assertRaises(apps.AppError) as cm:
            apps.focus_window("win")  # ambiguous
        self.assertIn("id=0x", str(cm.exception))
        with self.assertRaises(apps.AppError):
            apps.focus_window("no such window")
        ws = self.by_title()
        self.assertEqual(ws["Beta win"]["id"], "0x%x" % int(ws["Beta win"]["id"], 16))
        r = apps.focus_window(id=ws["Beta win"]["id"])
        self.assertEqual((r["title"], r["id"]), ("Beta win", ws["Beta win"]["id"]))
        self.assertTrue(self.by_title()["Beta win"]["focused"])
        with self.assertRaises(apps.AppError) as cm:
            apps.focus_window(id="0x1")
        self.assertIn("no open window has id", str(cm.exception))
        self.assertTrue(self.by_title()["Beta win"]["focused"])
        apps.focus_window("Alpha win")

    def test_3_ewmh_path_with_fake_wm(self):
        self.x.start_fake_wm()
        time.sleep(0.5)
        ws = self.by_title()
        self.assertEqual(set(ws), {"Alpha win", "Beta win"})
        self.assertFalse(any(w["focused"] for w in ws.values()))
        r = apps.focus_window("Beta win")
        self.assertEqual(r["method"], "ewmh")
        self.assertEqual({t: w["focused"] for t, w in self.by_title().items()}, {"Alpha win": False, "Beta win": True})
        apps.focus_window("alpha")
        self.assertTrue(self.by_title()["Alpha win"]["focused"])



# --------------------------------------------------------------------------- live COSMIC (opt-in: it moves focus)
@unittest.skipUnless(os.environ.get("STEELHAND_LIVE_WINDOWS") == "1" and env.desktop() == "cosmic"
                     and env.session_type() == "wayland",
                     "set STEELHAND_LIVE_WINDOWS=1 on a COSMIC session (this test briefly takes focus)")
class LiveCosmicFocus(unittest.TestCase):
    CODE = ("import gi; gi.require_version('Gtk','3.0')\nfrom gi.repository import Gtk\n"
            "w=Gtk.Window(title='SHLIVE-A'); w.set_default_size(240,120); w.connect('destroy',Gtk.main_quit)\n"
            "w.show_all(); Gtk.main()")

    def test_focus_flag_follows_activation_and_focus_is_restored(self):
        prev = [w for w in apps.list_windows() if w["focused"]]
        env_ = dict(os.environ, GDK_BACKEND="wayland")
        p = subprocess.Popen([sys.executable, "-c", self.CODE], env=env_, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        try:
            deadline = time.time() + 10
            while time.time() < deadline and not any(w["title"] == "SHLIVE-A" for w in apps.list_windows()):
                time.sleep(0.2)
            r = apps.focus_window("SHLIVE-A")
            self.assertTrue(r["focused"])
            now = {w["title"]: w["focused"] for w in apps.list_windows()}
            self.assertTrue(now["SHLIVE-A"])
            self.assertEqual(sum(now.values()), 1)
        finally:
            p.terminate()
            p.wait(timeout=5)
            if prev:
                try:
                    apps.focus_window(prev[0]["title"])
                except apps.AppError:
                    pass


if __name__ == "__main__":
    unittest.main()


# --------------------------------------------------------------------------- review fixes (F19)
class _App:
    def __init__(self, aid, name, exe="", kws=(), gen=""):
        self._id, self._name, self._exe, self._kws, self._gen = aid, name, exe, list(kws), gen

    def get_id(self):
        return self._id

    def get_name(self):
        return self._name

    def get_executable(self):
        return self._exe

    def get_keywords(self):
        return self._kws

    def get_generic_name(self):
        return self._gen

    def get_filename(self):
        return "/usr/share/applications/" + self._id


APPS = [_App("firefox.desktop", "Firefox", "firefox", ["browser", "web"], "Web Browser"),
        _App("org.gnome.Nautilus.desktop", "Files", "nautilus"),
        _App("org.gnome.Terminal.desktop", "Terminal", "gnome-terminal"),
        _App("com.system76.CosmicTerm.desktop", "COSMIC Terminal", "cosmic-term"),
        _App("google-chrome.desktop", "Google Chrome", "google-chrome-stable"),
        _App("org.gnome.TextEditor.desktop", "Text Editor", "gnome-text-editor"),
        _App("libreoffice-writer.desktop", "LibreOffice Writer", "libreoffice"),
        _App("libreoffice-calc.desktop", "LibreOffice Calc", "libreoffice")]


class StrictResolve(unittest.TestCase):
    def r(self, q):
        with mock.patch.object(apps, "_visible_apps", return_value=APPS):
            return apps._resolve(q).get_id()

    def err(self, q):
        with mock.patch.object(apps, "_visible_apps", return_value=APPS):
            with self.assertRaises(apps.AppError) as cm:
                apps._resolve(q)
        return str(cm.exception)

    def test_exact_and_unique_matches_launch(self):
        self.assertEqual(self.r("firefox"), "firefox.desktop")             # exact name, any case
        self.assertEqual(self.r("FIREFOX"), "firefox.desktop")
        self.assertEqual(self.r("org.gnome.Nautilus"), "org.gnome.Nautilus.desktop")   # id without .desktop
        self.assertEqual(self.r("nautilus"), "org.gnome.Nautilus.desktop")  # executable / last id part
        self.assertEqual(self.r("chrome"), "google-chrome.desktop")         # last id component
        self.assertEqual(self.r("Text Ed"), "org.gnome.TextEditor.desktop")  # unique prefix
        self.assertEqual(self.r("writer"), "libreoffice-writer.desktop")    # unique part of a name
        self.assertEqual(self.r("cosmic"), "com.system76.CosmicTerm.desktop")

    def test_near_misses_are_suggested_not_launched(self):
        msg = self.err("firefx")                      # typo
        self.assertIn("no application matches", msg)
        self.assertIn("Firefox (firefox.desktop)", msg)
        self.assertIn("Firefox", self.err("browser"))     # keyword / generic name: suggestion only
        self.assertIn("no application matches", self.err("qqqqzzzz"))

    def test_ambiguous_is_refused_with_candidates(self):
        msg = self.err("libreoffice")
        self.assertIn("matches 2 applications", msg)
        self.assertIn("LibreOffice Calc", msg)
        self.assertIn("LibreOffice Writer", msg)
        msg = self.err("term")                        # Terminal / COSMIC Terminal
        self.assertIn("be more specific", msg)

    def test_open_application_never_launches_a_guess(self):
        with mock.patch.object(apps, "_visible_apps", return_value=APPS), \
                mock.patch.object(apps, "_launch_observed") as m:
            with self.assertRaises(apps.AppError):
                apps.open_application("firefx")
        m.assert_not_called()


class OpenPathSchemes(unittest.TestCase):
    def test_allowed(self):
        with mock.patch.object(apps, "_detached") as m:
            self.assertEqual(apps.open_path("https://example.com/a?b=1")["kind"], "url")
            self.assertEqual(apps.open_path("http://example.com")["kind"], "url")
            self.assertEqual(apps.open_path("mailto:someone@example.com")["kind"], "url")
            r = apps.open_path("file:///etc/hostname")
            self.assertEqual((r["kind"], r["target"]), ("path", "/etc/hostname"))
            r = apps.open_path("file://localhost/etc/hostname")
            self.assertEqual(r["target"], "/etc/hostname")
            self.assertEqual(apps.open_path("/etc")["kind"], "path")
        self.assertEqual(m.call_count, 6)

    def test_refused(self):
        with mock.patch.object(apps, "_detached") as m:
            for bad in ("steam://run/123", "vscode://file/x", "javascript:alert(1)", "smb://host/share",
                        "ftp://example.com", "apt:foo", "x-scheme-handler:z", "tel:123"):
                with self.assertRaisesRegex(apps.AppError, "not allowed", msg=bad):
                    apps.open_path(bad)
            for bad in ("file:///no/such/file/xyz", "file://otherhost/etc/hostname", "https://", "http://exa mple.com"):
                with self.assertRaises(apps.AppError, msg=bad):
                    apps.open_path(bad)
        m.assert_not_called()


class X11ClientListGaps(unittest.TestCase):
    """_x11_collect with a scripted X connection (no X server)."""

    class Conn:
        root = 1

        def __init__(self, client_list, active):
            self.client_list, self.active = client_list, active

        def get_window_list(self, win, prop):
            return {"_NET_CLIENT_LIST": self.client_list, "_NET_ACTIVE_WINDOW": [self.active],
                    "_NET_WM_WINDOW_TYPE": [], "_NET_WM_STATE": [77]}.get(prop)

        def attrs(self, win):
            from steelhand import _x11
            return mock.Mock(map_state=_x11.IsViewable, override_redirect=False, width=1920, height=1080)

        def atom_name(self, a):
            return "_NET_WM_STATE_FULLSCREEN" if a == 77 else "UTF8_STRING"

        def get_text_property(self, win, prop):
            return "Steel Hand input harness"

        def get_wm_class(self, win):
            return ("input_harness.py", "Input_harness.py")

        def root_origin(self, win):
            return (0, 0)

        def take_errors(self):
            return []

    def test_active_fullscreen_window_missing_from_the_client_list(self):
        out, ewmh = apps._x11_collect(self.Conn([], 0xa00003))
        self.assertTrue(ewmh)
        self.assertEqual([(d["id"], d["focused"], d["fullscreen"]) for _w, d in out], [("0xa00003", True, True)])
        out, _ = apps._x11_collect(self.Conn([0xa00003, 0xc0000c], 0xc0000c))     # normal case unchanged
        self.assertEqual([d["id"] for _w, d in out], ["0xa00003", "0xc0000c"])
