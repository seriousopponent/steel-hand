import json
import os
import subprocess
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from steelhand import env  # noqa: E402

COSMIC_RANDR = (
    "\x1b[1meDP-1\x1b[0m \x1b[1;32m(enabled)\x1b[1;33m\n"
    "  \x1b[1;33mModel: \x1b[0m\n"
    "  Physical Size: 340 x 220 mm\n"
    "  Position: 0,0\n"
    "  Scale: 175%\n"
    "  Transform: normal\n"
    "  Xwayland primary: true\n"
    "\n  Modes:\n"
    "    3200x2000 @ 165.000 Hz (current)\n"
    "    3200x2000 @  60.001 Hz (preferred)\n"
    "HDMI-A-1 (disabled)\n"
    "  Position: 0,0\n  Scale: 100%\n  Transform: normal\n"
)


def clean_env(**kw):
    """patch.dict with every desktop-related variable removed, then kw applied."""
    keep = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "XDG_RUNTIME_DIR")}
    keep.update(kw)
    return mock.patch.dict(os.environ, keep, clear=True)


class X11DisplayProbe(unittest.TestCase):
    """x11_display() without DISPLAY: only our own, live, same-session X server is adopted."""

    def setUp(self):
        import shutil
        import subprocess
        import tempfile
        self.tmp = tempfile.mkdtemp(prefix="sh-x11probe-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.sock = os.path.join(self.tmp, ".X11-unix")
        os.mkdir(self.sock)
        self.rt = os.path.join(self.tmp, "rt")
        os.mkdir(self.rt)
        self.other_rt = os.path.join(self.tmp, "other-rt")
        os.mkdir(self.other_rt)
        for p in (mock.patch.object(env, "_X11_DIR", self.sock),
                  mock.patch.object(env, "_X11_LOCK", os.path.join(self.tmp, ".X%d-lock"))):
            p.start()
            self.addCleanup(p.stop)
        self.foreign: set[str] = set()   # paths that pretend to belong to another uid
        real = env._uid_of
        p = mock.patch.object(env, "_uid_of", side_effect=lambda path: 0 if path in self.foreign else real(path))
        p.start()
        self.addCleanup(p.stop)
        # a live process of ours in ANOTHER runtime dir (stands in for the outer session's compositor)
        self.outer = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                      env=dict(os.environ, XDG_RUNTIME_DIR=self.other_rt))
        self.addCleanup(lambda: (self.outer.kill(), self.outer.wait()))
        self.patch_env = clean_env(XDG_RUNTIME_DIR=self.rt)
        self.patch_env.start()
        self.addCleanup(self.patch_env.stop)
        self.logind: dict = {}         # session id -> properties (scripted logind)
        p = mock.patch.object(env, "_loginctl", side_effect=self.fake_loginctl)
        p.start()
        self.addCleanup(p.stop)

    def fake_loginctl(self, args, base):
        if args[0] == "show-user":
            return {"Sessions": " ".join(self.logind)} if args[1] == str(os.getuid()) else {}
        if args[0] == "show-session":
            return dict(self.logind.get(args[1], {}))
        return {}

    def server(self, n, pid, foreign=False):
        sp, lp = os.path.join(self.sock, "X%d" % n), os.path.join(self.tmp, ".X%d-lock" % n)
        open(sp, "w").close()
        with open(lp, "w") as f:
            f.write("%10d\n" % pid)
        if foreign:
            self.foreign |= {sp, lp}

    def test_display_env_wins(self):
        self.server(0, os.getpid(), foreign=True)
        with mock.patch.dict(os.environ, {"DISPLAY": ":7"}):
            self.assertEqual(env.x11_display(), ":7")

    def test_other_users_server_is_skipped_for_our_own(self):
        # the greeter's :0 (other uid) must never be picked; our XWayland :1 (a live process of
        # ours in OUR runtime dir) must be
        import subprocess
        ours = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                env=dict(os.environ, XDG_RUNTIME_DIR=self.rt))
        self.addCleanup(lambda: (ours.kill(), ours.wait()))
        self.server(0, ours.pid, foreign=True)
        self.server(1, ours.pid)
        self.assertEqual(env.x11_display(), ":1")

    def test_only_foreign_server_gives_none(self):
        self.server(0, os.getpid(), foreign=True)
        self.assertIsNone(env.x11_display())
        self.assertEqual(env.session_type(), "tty")

    def test_stale_lock_is_skipped(self):
        import subprocess
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        self.server(2, dead.pid)
        self.assertIsNone(env.x11_display())

    def test_display_manager_server_of_our_x11_session(self):
        # Fedora 45 Xfce (LightDM): Xorg :0 runs as root, socket and lock are root's; logind says
        # our session 2 is Type=x11 on Display=:0 -- that server is ours (it was rejected before,
        # so a stripped-environment start found no session at all)
        me = str(os.getuid())
        self.server(0, os.getpid(), foreign=True)          # root-owned, live
        self.assertIsNone(env.x11_display())               # logind knows nothing yet
        self.logind = {"2": {"User": me, "Type": "x11", "Display": ":0", "Remote": "no", "State": "active"}}
        self.assertEqual(env.x11_display(), ":0")
        for bad in ({"User": "975"}, {"Type": "wayland"}, {"Display": ":1"}, {"Remote": "yes"},
                    {"State": "closing"}):
            self.logind["2"] = {"User": me, "Type": "x11", "Display": ":0", "Remote": "no", "State": "active", **bad}
            self.assertIsNone(env.x11_display(), bad)

    def test_display_manager_server_without_lock_file(self):
        # Debian 12 Plasma (SDDM): root's Xorg :0 started with -displayfd leaves NO /tmp/.X0-lock;
        # a stripped-environment start found no session ("DISPLAY=:0 is not an X server of ours").
        # Without a lock the socket must accept a connection.
        import socket
        me = str(os.getuid())
        sp = os.path.join(self.sock, "X0")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sp)
        srv.listen(1)
        self.addCleanup(srv.close)
        self.foreign.add(sp)
        self.logind = {"1": {"User": me, "Type": "x11", "Display": ":0", "Remote": "no", "State": "active"}}
        self.assertEqual(env.x11_display(), ":0")
        self.logind["1"]["User"] = "975"                  # still never another user's session
        self.assertIsNone(env.x11_display())
        self.logind["1"]["User"] = me
        srv.close()                                       # socket file left behind, server gone
        self.assertIsNone(env.x11_display())

    def test_own_server_without_lock_file(self):
        # Ubuntu 24.04 GNOME on Xorg: GDM starts Xorg as the user with -displayfd and no
        # /tmp/.X0-lock; every source was rejected ("DISPLAY=:0 is not an X server of ours")
        import subprocess
        ours = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                env=dict(os.environ, XDG_RUNTIME_DIR=self.rt))
        self.addCleanup(lambda: (ours.kill(), ours.wait()))
        sp = os.path.join(self.sock, "X0")
        open(sp, "w").close()
        peer = {"pid": ours.pid}
        with mock.patch.object(env, "_socket_peer", side_effect=lambda path, uid: peer["pid"] if path == sp else None):
            self.assertEqual(env.x11_display(), ":0")
            peer["pid"] = self.outer.pid               # a server of ours in ANOTHER session: no
            self.assertIsNone(env.x11_display())
            peer["pid"] = None                         # nobody listening (stale socket)
            self.assertIsNone(env.x11_display())

    def test_display_manager_server_stale_lock_is_skipped(self):
        import subprocess
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        self.server(0, dead.pid, foreign=True)
        self.logind = {"2": {"User": str(os.getuid()), "Type": "x11", "Display": ":0", "Remote": "no",
                             "State": "active"}}
        self.assertIsNone(env.x11_display())

    def test_server_of_another_session_runtime_dir_is_skipped(self):
        # e.g. Steel Hand inside a nested compositor (scratch XDG_RUNTIME_DIR) must not adopt
        # the outer session's XWayland
        self.server(1, self.outer.pid)
        self.assertIsNone(env.x11_display())
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": self.other_rt}):
            self.assertEqual(env.x11_display(), ":1")   # ...but inside that session it is the right one


class WlrootsGeometry(unittest.TestCase):
    """Monitor geometry must equal what the capture (grim) produces, not the raw mode size."""

    def out(self, name, bw, bh, lx, ly, lw, lh):
        return {"name": name, "buffer": (bw, bh), "logical": (lx, ly, lw, lh), "scale": 2}

    def test_fractional_scale_matches_grim_capture(self):
        # measured on nested sway: mode 1218x662, xdg-output logical size -> grim image size
        for lw, lh, want in ((812, 441, (1218, 661)),    # scale 1.5 (the mode says 662)
                             (974, 529, (1218, 661)),    # 1.25
                             (913, 496, (1218, 661)),    # 4/3
                             (696, 378, (1218, 661)),    # 1.75
                             (609, 331, (1218, 662)),    # 2
                             (1218, 662, (1218, 662))):  # 1
            m = env._grim_pixel_space([self.out("WL-1", 1218, 662, 0, 0, lw, lh)])[0]
            self.assertEqual((m["width"], m["height"]), want, (lw, lh))
            self.assertTrue(m["primary"])
            self.assertNotIn("approximate", m)

    def test_two_outputs_use_the_largest_scale(self):
        ms = env._grim_pixel_space([self.out("A", 1920, 1080, 0, 0, 1920, 1080),
                                    self.out("B", 2560, 1440, 1920, 0, 1280, 720)])
        self.assertEqual([(m["x"], m["width"], m["height"]) for m in ms], [(0, 3840, 2160), (3840, 2560, 1440)])
        self.assertTrue(all(m.get("approximate") for m in ms))

    def test_negative_origin_is_relative_to_the_layout_corner(self):
        # measured on nested sway, 2 outputs: WL-2 at (-1218, -120); grim's capture starts at the
        # layout's top-left, so WL-2 is at (0, 0) and WL-1 at (1218, 120) in the screenshot
        ms = env._grim_pixel_space([self.out("WL-1", 1218, 662, 0, 0, 1218, 662),
                                    self.out("WL-2", 1218, 662, -1218, -120, 1218, 662)])
        self.assertEqual([(m["name"], m["x"], m["y"]) for m in ms], [("WL-1", 1218, 120), ("WL-2", 0, 0)])

    def test_offset_origin_with_gap(self):
        # both outputs at positive coordinates, none at (0, 0): the capture still starts at (300, 200)
        ms = env._grim_pixel_space([self.out("WL-1", 1218, 662, 300, 200, 1218, 662),
                                    self.out("WL-2", 1218, 662, 1618, 260, 1218, 662)])
        self.assertEqual([(m["x"], m["y"]) for m in ms], [(0, 0), (1318, 60)])

    def test_negative_origin_mixed_scale(self):
        # WL-2 (scale 1.5, 812x441 logical) left of WL-1: k = 1.5 for the whole capture
        ms = env._grim_pixel_space([self.out("WL-1", 1218, 662, 0, 0, 1218, 662),
                                    self.out("WL-2", 1218, 662, -812, 0, 812, 441)])
        self.assertEqual([(m["x"], m["y"], m["width"]) for m in ms], [(1218, 0, 1827), (0, 0, 1218)])

    def test_logical_sources_are_rebased_too(self):
        # cosmic-randr / kscreen-doctor / mutter report logical positions, possibly negative
        ms = env._to_pixel_space([env._mon("A", 0, 0, 1920, 1080, 1, True, "t"),
                                  env._mon("B", -1280, -200, 2560, 1440, 2, False, "t")], logical=True)
        self.assertEqual([(m["x"], m["y"]) for m in ms], [(2560, 400), (0, 0)])
        ms = env._to_pixel_space([env._mon("A", 1920, 0, 1920, 1080, 1, True, "t"),
                                  env._mon("B", 3840, 100, 1920, 1080, 1, False, "t")], logical=True)
        self.assertEqual([(m["x"], m["y"]) for m in ms], [(0, 0), (1920, 100)])
        self.assertEqual([(m["x"], m["y"]) for m in env._rebase([env._mon("A", -5, 7, 1, 1, 1, True, "t")])], [(0, 0)])

    def test_wlroots_prefers_xdg_output(self):
        with clean_env(XDG_SESSION_TYPE="wayland", XDG_CURRENT_DESKTOP="sway"), \
                mock.patch.object(env, "wayland_globals", return_value=None), \
                mock.patch("steelhand._wl.output_layout", return_value=[self.out("WL-1", 1218, 662, 0, 0, 812, 441)]), \
                mock.patch.object(env, "_mons_wlr", return_value=[{"width": 1218, "height": 662}]):
            m = env.monitors()
        self.assertEqual((m[0]["source"], m[0]["width"], m[0]["height"]), ("xdg-output", 1218, 661))


class SessionAndDesktop(unittest.TestCase):
    def test_session_type(self):
        with clean_env(XDG_SESSION_TYPE="wayland"):
            self.assertEqual(env.session_type(), "wayland")
        with clean_env(XDG_SESSION_TYPE="x11", WAYLAND_DISPLAY="wayland-0"):
            self.assertEqual(env.session_type(), "x11")
        with clean_env(WAYLAND_DISPLAY="wayland-0"):
            self.assertEqual(env.session_type(), "wayland")
        with clean_env(DISPLAY=":0"), mock.patch.object(env, "wayland_socket", return_value=None):
            self.assertEqual(env.session_type(), "x11")
        with clean_env(XDG_SESSION_TYPE="x11", STEELHAND_SESSION_TYPE="wayland"):
            self.assertEqual(env.session_type(), "wayland")
        with clean_env(XDG_SESSION_TYPE="tty"):
            with mock.patch.object(env, "x11_display", return_value=None):
                self.assertEqual(env.session_type(), "tty")

    def test_desktop_families(self):
        table = {
            "COSMIC": "cosmic", "GNOME": "gnome", "ubuntu:GNOME": "gnome", "GNOME-Classic:GNOME": "gnome",
            "KDE": "kde", "X-Cinnamon": "cinnamon", "XFCE": "xfce", "MATE": "mate", "LXQt": "lxqt",
            "sway": "wlroots", "Hyprland": "wlroots", "river": "wlroots", "labwc:wlroots": "wlroots",
            "Wayfire": "wlroots", "niri": "wlroots", "Budgie:GNOME": "unknown", "Pantheon": "unknown",
            "": "unknown", "SomethingNew": "unknown",
        }
        for raw, want in table.items():
            with clean_env(XDG_CURRENT_DESKTOP=raw):
                self.assertEqual(env.desktop(), want, raw)

    def test_desktop_fallback_variables(self):
        with clean_env(DESKTOP_SESSION="plasma"):
            self.assertEqual(env.desktop(), "kde")
        with clean_env(XDG_SESSION_DESKTOP="xfce"):
            self.assertEqual(env.desktop(), "xfce")
        with clean_env(SWAYSOCK="/run/user/1/sway-ipc.sock"):
            self.assertEqual(env.desktop(), "wlroots")
            self.assertEqual(env.compositor(), "sway")
        with clean_env(XDG_CURRENT_DESKTOP="Hyprland"):
            self.assertEqual(env.compositor(), "hyprland")

    def test_override_desktop(self):
        with clean_env(XDG_CURRENT_DESKTOP="GNOME", STEELHAND_DESKTOP="kde"):
            self.assertEqual(env.desktop(), "kde")

    def test_sandbox(self):
        with clean_env():
            with mock.patch("os.path.exists", return_value=False):
                self.assertIsNone(env.sandbox())
        with clean_env(FLATPAK_ID="org.x.Y"):
            self.assertEqual(env.sandbox(), "flatpak")
        with clean_env(SNAP="/snap/x/1", SNAP_NAME="x"):
            with mock.patch("os.path.exists", return_value=False):
                self.assertEqual(env.sandbox(), "snap")

    def test_which_is_cached_and_reset(self):
        with mock.patch("shutil.which", return_value="/bin/fake") as m:
            env.reset()
            self.assertEqual(env.which("zzz-tool"), "/bin/fake")
            self.assertEqual(env.which("zzz-tool"), "/bin/fake")
            self.assertEqual(m.call_count, 1)
            env.reset()
            env.which("zzz-tool")
            self.assertEqual(m.call_count, 2)
        env.reset()

    def test_wayland_socket_explicit_never_falls_back(self):
        with clean_env(WAYLAND_DISPLAY="definitely-missing"):
            self.assertIsNone(env.wayland_socket())

    def test_describe_never_raises_and_is_json(self):
        d = env.describe()
        json.dumps(d)
        for k in ("session_type", "desktop", "helpers", "sandbox"):
            self.assertIn(k, d)


class MonitorParsing(unittest.TestCase):
    def run_with(self, fn, out, tools=("cosmic-randr",)):
        with mock.patch.object(env, "_run", return_value=out), \
                mock.patch.object(env, "which", side_effect=lambda n: "/bin/" + n if n in tools else None):
            return fn()

    def test_cosmic_randr(self):
        m = self.run_with(env._mons_cosmic, env._ANSI.sub("", COSMIC_RANDR))  # _run strips ANSI in real use
        self.assertEqual(len(m), 1)  # disabled output skipped
        self.assertEqual((m[0]["name"], m[0]["width"], m[0]["height"], m[0]["scale"], m[0]["primary"]),
                         ("eDP-1", 3200, 2000, 1.75, True))

    def test_cosmic_two_outputs_pixel_space(self):
        out = ("A (enabled)\n  Position: 0,0\n  Scale: 200%\n  Transform: normal\n  Xwayland primary: true\n"
               "  Modes:\n    3840x2160 @ 60 Hz (current)\n"
               "B (enabled)\n  Position: 1920,0\n  Scale: 200%\n  Transform: normal\n  Xwayland primary: false\n"
               "  Modes:\n    2560x1440 @ 60 Hz (current)\n")
        m = self.run_with(env._mons_cosmic, out)
        self.assertEqual([(x["name"], x["x"], x["y"]) for x in m], [("A", 0, 0), ("B", 3840, 0)])
        self.assertNotIn("approximate", m[0])

    def test_cosmic_mixed_scale_keeps_each_monitors_share(self):
        # real host, 2026-11-27: eDP-1 3200x2000 @ 175% at 0,0 + HDMI-A-1 1920x1080 @ 100% at
        # 1828,0; COSMIC's portal capture of that layout measured 3748x1143 (the logical layout).
        # Monitor rects must have the capture's proportions (they were 3200 + 1920 wide at x 0 /
        # 3199: eDP-1 = 62.5% of the width instead of 48.8%).
        out = ("eDP-1 (enabled)\n  Position: 0,0\n  Scale: 175%\n  Transform: normal\n  Xwayland primary: true\n"
               "  Modes:\n    3200x2000 @ 165.000 Hz (current)\n"
               "HDMI-A-1 (enabled)\n  Position: 1828,0\n  Scale: 100%\n  Transform: normal\n"
               "  Xwayland primary: false\n  Modes:\n    1920x1080 @ 143.999 Hz (current)\n")
        m = {x["name"]: x for x in self.run_with(env._mons_cosmic, out)}
        W = max(x["x"] + x["width"] for x in m.values())
        H = max(x["y"] + x["height"] for x in m.values())
        cap_w, cap_h = 3748, 1143
        self.assertAlmostEqual(m["eDP-1"]["width"] / W, 1828.57 / cap_w, places=3)
        self.assertAlmostEqual(m["HDMI-A-1"]["x"] / W, 1828 / cap_w, places=3)
        self.assertAlmostEqual(m["HDMI-A-1"]["width"] / W, 1920 / cap_w, places=3)
        self.assertAlmostEqual(m["HDMI-A-1"]["height"] / H, 1080 / cap_h, places=3)
        self.assertTrue(all(x.get("approximate") for x in m.values()))
        self.assertEqual((m["eDP-1"]["width"], m["eDP-1"]["height"]), (3200, 2000))   # largest scale kept

    def test_cosmic_rotated(self):
        out = "A (enabled)\n  Position: 0,0\n  Scale: 100%\n  Transform: rotate90\n  Modes:\n    1920x1080 @ 60 Hz (current)\n"
        m = self.run_with(env._mons_cosmic, out.replace("rotate90", "90"))
        self.assertEqual((m[0]["width"], m[0]["height"]), (1080, 1920))

    def test_wlr_json(self):
        j = json.dumps([{"name": "DP-1", "enabled": True, "scale": 1.5, "transform": "normal",
                         "position": {"x": 0, "y": 0},
                         "modes": [{"width": 1920, "height": 1080, "current": False},
                                   {"width": 2560, "height": 1440, "current": True}]},
                        {"name": "off", "enabled": False, "modes": []}])
        m = self.run_with(env._mons_wlr, j, tools=("wlr-randr",))
        self.assertEqual([(x["name"], x["width"], x["height"], x["scale"]) for x in m], [("DP-1", 2560, 1440, 1.5)])

    def test_wlr_text(self):
        t = ("DP-1 \"Dell\"\n  Enabled: yes\n  Modes:\n    1920x1080 px, 60.000000 Hz (preferred, current)\n"
             "  Position: 1920,0\n  Transform: normal\n  Scale: 1.000000\n")
        with mock.patch.object(env, "_run", side_effect=[None, t]), \
                mock.patch.object(env, "which", return_value="/bin/wlr-randr"):
            m = env._mons_wlr()
        # the only output sits at 1920,0 in the compositor's space, but the capture starts there
        self.assertEqual((m[0]["name"], m[0]["x"], m[0]["width"]), ("DP-1", 0, 1920))

    def test_xrandr(self):
        out = ("Monitors: 2\n 0: +*DP-1 2560/597x1440/336+0+0  DP-1\n 1: +HDMI-1 1920/527x1080/296+2560+360  HDMI-1\n")
        m = self.run_with(env._mons_xrandr, out, tools=("xrandr",))
        self.assertEqual([(x["name"], x["x"], x["y"], x["width"], x["height"], x["primary"]) for x in m],
                         [("DP-1", 0, 0, 2560, 1440, True), ("HDMI-1", 2560, 360, 1920, 1080, False)])

    def test_kscreen_json(self):
        j = json.dumps({"outputs": [{"name": "eDP-1", "enabled": True, "connected": True, "priority": 1,
                                     "scale": 2.0, "pos": {"x": 0, "y": 0}, "size": {"width": 2880, "height": 1800}}]})
        m = self.run_with(env._mons_kde, j, tools=("kscreen-doctor",))
        self.assertEqual((m[0]["width"], m[0]["height"], m[0]["scale"], m[0]["primary"]), (2880, 1800, 2.0, True))

    def test_kscreen_text(self):
        t = "Output: 1 eDP-1 enabled connected priority 1 Panel Modes: 0:1920x1080@60*!\n  Geometry: 0,0 960x540\n  Scale: 2\n"
        with mock.patch.object(env, "_run", side_effect=[None, t]), \
                mock.patch.object(env, "which", return_value="/bin/kscreen-doctor"):
            m = env._mons_kde()
        self.assertEqual((m[0]["name"], m[0]["width"], m[0]["height"]), ("eDP-1", 1920, 1080))

    def test_gnome_mutter_state(self):
        monitors = [(("eDP-1", "AUO", "x", "1"), [("1920x1080@60", 1920, 1080, 60.0, 1.0, [1.0, 2.0], {"is-current": True}),
                                              ("1280x720@60", 1280, 720, 60.0, 1.0, [1.0], {})], {})]
        logical = [(0, 0, 1.0, 0, True, [("eDP-1", "AUO", "x", "1")], {})]
        m = env._gnome_parse(monitors, logical)
        self.assertEqual((m[0]["name"], m[0]["width"], m[0]["height"], m[0]["primary"]), ("eDP-1", 1920, 1080, True))

    def test_tools_whose_protocol_the_compositor_lacks_are_skipped(self):
        # nested KWin / Weston on a COSMIC host: cosmic-randr is installed but waits for
        # zwlr_output_manager_v1 until killed (measured 5.03 s, its whole timeout, per read)
        ran = []
        gdk = [env._mon("WL-0", 0, 0, 1024, 640, 1, True, "gdk")]

        def run(argv, timeout=5.0):
            ran.append(argv[0])
            return None
        kwin = ["wl_compositor", "wl_output", "zxdg_output_manager_v1", "org_kde_kwin_outputdevice"]
        for desk, globs, want in (("KDE", kwin, ["kscreen-doctor"]),
                                  ("weston", ["wl_compositor", "wl_output", "zxdg_output_manager_v1"], []),
                                  ("weston", None, ["wlr-randr", "kscreen-doctor", "cosmic-randr"])):
            ran.clear()
            with clean_env(XDG_SESSION_TYPE="wayland", XDG_CURRENT_DESKTOP=desk), \
                    mock.patch.object(env, "wayland_globals", return_value=globs), \
                    mock.patch.object(env, "_run", side_effect=run), \
                    mock.patch.object(env, "which", side_effect=lambda n: "/bin/" + n), \
                    mock.patch.object(env, "_mons_gnome", return_value=[]), \
                    mock.patch.object(env, "_mons_xdg_output", return_value=[]), \
                    mock.patch.object(env, "_mons_gdk", return_value=gdk):
                self.assertEqual(env.monitors(), gdk)
            self.assertEqual(sorted(set(ran)), sorted(want), (desk, globs))   # None: unknown -> all tried

    def test_unknown_wayland_desktop_uses_xdg_output_before_gdk(self):
        # river 0.3 (no XDG_CURRENT_DESKTOP, no wlr-randr): GDK named all three heads "Unknown"
        xdg = [env._mon("Virtual-%d" % (i + 1), 1920 * i, 0, 1920, 1080, 1, i == 0, "xdg-output") for i in range(3)]
        gdk = [env._mon("Unknown", 1920 * i, 0, 1920, 1080, 1, i == 0, "gdk") for i in range(3)]
        with clean_env(XDG_SESSION_TYPE="wayland"), \
                mock.patch.object(env, "wayland_globals", return_value=["wl_compositor", "wl_output",
                                                                         "zxdg_output_manager_v1"]), \
                mock.patch.object(env, "which", return_value=None), \
                mock.patch.object(env, "_mons_xdg_output", return_value=xdg), \
                mock.patch.object(env, "_mons_gdk", return_value=gdk):
            self.assertEqual([m["name"] for m in env.monitors()], ["Virtual-1", "Virtual-2", "Virtual-3"])
        mons = [dict(m) for m in gdk] + [env._mon("DELL", 0, 1080, 10, 10, 1, False, "gdk")]
        env._unique_names(mons)
        self.assertEqual([m["name"] for m in mons], ["Unknown-1", "Unknown-2", "Unknown-3", "DELL"])

    def test_a_tool_that_timed_out_is_not_run_again_in_another_form(self):
        calls = []

        def hang(argv, **kw):
            calls.append(argv)
            raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
        for fn, tool in ((env._mons_wlr, "wlr-randr"), (env._mons_kde, "kscreen-doctor")):
            calls.clear()
            with mock.patch.object(env, "which", return_value="/bin/" + tool), \
                    mock.patch("subprocess.run", side_effect=hang):
                self.assertEqual(fn(), [])
            self.assertEqual(len(calls), 1, calls)

    def test_session_output_count(self):
        with clean_env(XDG_SESSION_TYPE="wayland"):
            with mock.patch.object(env, "wayland_globals", return_value=["wl_seat", "wl_output", "wl_output"]):
                self.assertEqual(env.session_output_count(), 2)
            with mock.patch.object(env, "wayland_globals", return_value=["wl_seat"]):
                self.assertIsNone(env.session_output_count())
            with mock.patch.object(env, "wayland_globals", return_value=None):
                self.assertIsNone(env.session_output_count())
        from steelhand import _x11
        with clean_env(XDG_SESSION_TYPE="x11", DISPLAY=":9"), \
                mock.patch.object(_x11, "monitor_count", return_value=3):
            self.assertEqual(env.session_output_count(), 3)
        with clean_env(XDG_SESSION_TYPE="x11", DISPLAY=":9"), \
                mock.patch.object(_x11, "monitor_count", side_effect=RuntimeError("x")):
            self.assertIsNone(env.session_output_count())

    def test_monitors_never_raises_and_falls_through(self):
        with clean_env(XDG_SESSION_TYPE="wayland", XDG_CURRENT_DESKTOP="GNOME"), \
                mock.patch.object(env, "wayland_globals", return_value=None), \
                mock.patch.object(env, "_mons_xdg_output", return_value=[]):
            with mock.patch.object(env, "which", return_value=None), \
                    mock.patch.object(env, "_mons_gnome", return_value=[]), \
                    mock.patch.object(env, "_mons_gdk", return_value=[]):
                self.assertEqual(env.monitors(), [])
            gdk = [env._mon("gdk-1", 0, 0, 10, 10, 1, True, "gdk")]
            with mock.patch.object(env, "_mons_gnome", side_effect=RuntimeError("boom")), \
                    mock.patch.object(env, "which", return_value=None), \
                    mock.patch.object(env, "_mons_gdk", return_value=gdk):
                self.assertEqual(env.monitors(), gdk)


class LiveMonitors(unittest.TestCase):
    def test_live_monitors_shape(self):
        m = env.monitors()
        if not m:
            self.skipTest("no monitor source on this machine")
        for x in m:
            self.assertEqual({"name", "x", "y", "width", "height", "scale", "primary"} - set(x), set())
            self.assertGreater(x["width"], 0)
            self.assertGreater(x["height"], 0)
        self.assertEqual(sum(1 for x in m if x["primary"]), 1)

    def test_live_monitor_matches_screenshot_on_single_screen(self):
        m = env.monitors()
        if len(m) != 1 or env.session_type() != "wayland":
            self.skipTest("needs exactly one monitor on Wayland")
        from steelhand import screen
        self.assertEqual((m[0]["width"], m[0]["height"]), screen.screen_size())


if __name__ == "__main__":
    unittest.main()


class ConfigDir(unittest.TestCase):
    def test_xdg_config_home_and_override(self):
        from unittest import mock as _m
        from steelhand import env as _e
        home = os.path.expanduser("~")
        with _m.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/x/conf"}, clear=False):
            os.environ.pop("STEELHAND_STOP_FILE", None)
            self.assertEqual(_e.config_dir(), "/x/conf/steel-hand")
            self.assertEqual(_e.default_stop_file(), "/x/conf/steel-hand/STOP")
            os.environ["STEELHAND_STOP_FILE"] = "/elsewhere/MYSTOP"
            self.assertEqual(_e.default_stop_file(), "/elsewhere/MYSTOP")
        with _m.patch.dict(os.environ, {"XDG_CONFIG_HOME": "relative/conf"}, clear=False):
            os.environ.pop("STEELHAND_STOP_FILE", None)
            self.assertEqual(_e.config_dir(), os.path.join(home, ".config", "steel-hand"))   # relative: ignored
        with _m.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("XDG_CONFIG_HOME", None)
            os.environ.pop("STEELHAND_STOP_FILE", None)
            self.assertEqual(_e.default_stop_file(), os.path.join(home, ".config", "steel-hand", "STOP"))
            from steelhand import indicator, server
            self.assertEqual(indicator.default_stop_path(), server.stop_file())

    def test_calibration_uses_the_same_dir(self):
        import subprocess as _sp
        code = "import steelhand.calibrate as c; print(c.CONFIG_DIR)"
        r = _sp.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30,
                    env=dict(os.environ, XDG_CONFIG_HOME="/x/conf", PYTHONPATH=ROOT))
        self.assertEqual(r.stdout.strip(), "/x/conf/steel-hand")


class SessionEnvRecovery(unittest.TestCase):
    """recover_session_env(): a stripped MCP-client environment (Claude Desktop passes only HOME USER
    LOGNAME SHELL TERM PATH) is completed from the user's own session.  Fake /proc, runtime dir and
    systemctl/loginctl; real unix sockets stand in for the compositor and the session bus."""

    UID = os.getuid()

    def setUp(self):
        import shutil
        import tempfile
        # unix socket paths are limited to 108 bytes: keep the tree short
        self.tmp = tempfile.mkdtemp(prefix="shrec-", dir="/tmp" if os.path.isdir("/tmp") else None)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.proc = os.path.join(self.tmp, "p")
        self.run_user = os.path.join(self.tmp, "r")
        self.rt = os.path.join(self.run_user, str(self.UID))
        os.makedirs(os.path.join(self.proc, "self"))
        os.makedirs(self.rt)
        self.x11 = os.path.join(self.tmp, "x")      # no X servers at all
        os.mkdir(self.x11)
        self.socks = []
        self.bus = self.listen(os.path.join(self.rt, "bus"))
        self.foreign: set[str] = set()              # paths that pretend to belong to another uid
        self.commands: list[list[str]] = []
        self.systemd: dict | None = None            # systemctl --user show-environment result
        self.sessions: dict[str, dict] = {}          # loginctl show-session ID -> properties
        self.user_display = ""                       # loginctl show-user UID -p Display
        self.user_sessions: list[str] = []           # loginctl show-user UID -p Sessions
        real_uid_of = env._uid_of
        self.ppid = 9001
        for p in (mock.patch.object(env, "_PROC", self.proc), mock.patch.object(env, "_RUN_USER", self.run_user),
                  mock.patch.object(env, "_X11_DIR", self.x11),
                  mock.patch.object(env, "_X11_LOCK", os.path.join(self.tmp, ".X%d-lock")),
                  mock.patch.object(env, "_uid_of",
                                    side_effect=lambda path: 0 if path in self.foreign else real_uid_of(path)),
                  mock.patch.object(env, "_cmd", side_effect=self.fake_cmd),
                  mock.patch("os.getppid", side_effect=lambda: self.ppid),
                  mock.patch.object(env, "_recovery", {"ran": False})):
            p.start()
            self.addCleanup(p.stop)
        # exactly what Claude Desktop passes (+ the launcher's PYTHONPATH and Python's PEP 538 LC_CTYPE)
        self.stripped = {"HOME": "/home/u", "USER": "u", "LOGNAME": "u", "SHELL": "/bin/bash", "TERM": "linux",
                         "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONPATH": "/x", "LC_CTYPE": "C.UTF-8"}

    def listen(self, path):
        import socket
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(path)
        s.listen(8)
        self.socks.append(s)
        self.addCleanup(s.close)
        return path

    def process(self, pid, environ, uid=None, ppid=1, sessionid=None, name="proc"):
        d = os.path.join(self.proc, str(pid))
        os.makedirs(d, exist_ok=True)
        uid = self.UID if uid is None else uid
        with open(os.path.join(d, "status"), "w") as f:
            f.write("Name:\t%s\nPPid:\t%d\nUid:\t%d\t%d\t%d\t%d\n" % (name, ppid, uid, uid, uid, uid))
        with open(os.path.join(d, "environ"), "wb") as f:
            f.write(environ if isinstance(environ, bytes) else
                    b"".join(("%s=%s" % kv).encode() + b"\0" for kv in environ.items()))
        with open(os.path.join(d, "stat"), "w") as f:
            f.write("%d (%s) S %d 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 %d 0 0\n" % (pid, name, ppid, pid * 10))
        if sessionid is not None:
            with open(os.path.join(d, "sessionid"), "w") as f:
                f.write(str(sessionid))

    def own_session(self, sid):
        with open(os.path.join(self.proc, "self", "sessionid"), "w") as f:
            f.write(str(sid))

    def fake_cmd(self, argv, env_, timeout=3.0):
        self.commands.append(list(argv))
        if argv[0] == "systemctl":
            if self.systemd is None or not env_.get("XDG_RUNTIME_DIR"):
                return None
            return json.dumps(self.systemd) if "json" in argv else \
                "".join("%s=%s\n" % kv for kv in self.systemd.items())
        if argv[0] == "loginctl":
            a = argv[2:]
            if a[0] == "show-user":
                if "Sessions" in a:
                    return "Sessions=%s\n" % " ".join(self.user_sessions) if self.user_sessions else None
                return "Display=%s\n" % self.user_display if self.user_display else None
            if a[0] == "show-session" and a[1] in self.sessions:
                return "".join("%s=%s\n" % kv for kv in self.sessions[a[1]].items())
            return None
        raise AssertionError("unexpected command %r" % argv)

    def session_env(self, **kw):
        e = {"XDG_RUNTIME_DIR": self.rt, "WAYLAND_DISPLAY": "wayland-0", "XDG_SESSION_TYPE": "wayland",
             "XDG_CURRENT_DESKTOP": "COSMIC", "XDG_SESSION_DESKTOP": "COSMIC", "LANG": "tr_TR.UTF-8",
             "DBUS_SESSION_BUS_ADDRESS": "unix:path=" + self.bus, "CLAUDE_CODE_MESSAGING_TOKEN": "secret",
             "GDK_BACKEND": "wayland", "XDG_CONFIG_HOME": "/elsewhere"}
        e.update(kw)
        return {k: v for k, v in e.items() if v is not None}

    def recover(self, start=None):
        with mock.patch.dict(os.environ, self.stripped if start is None else start, clear=True):
            info = env.recover_session_env()
            snap = dict(os.environ)
            facts = {"session_type": env.session_type(), "desktop": env.desktop()}
            from steelhand import indicator
            facts["lang"] = indicator.lang()
        return info, snap, facts

    # ------------------------------------------------------------------ cases
    def test_full_environment_is_untouched(self):
        full = dict(self.session_env(), HOME="/home/u", PATH="/usr/bin", DISPLAY=":0", LC_CTYPE="C.UTF-8")
        info, snap, _ = self.recover(full)
        self.assertEqual(snap, full)
        self.assertFalse(info["ran"])
        self.assertEqual(self.commands, [])

    def test_stripped_env_recovered_from_ancestor(self):
        self.listen(os.path.join(self.rt, "wayland-0"))
        self.process(9001, {"HOME": "/home/u", "PATH": "/bin"}, ppid=9000, name="disclaimer")
        self.process(9000, self.session_env(DISPLAY=":5"), ppid=1, name="claude")
        info, e, facts = self.recover()
        self.assertEqual(facts, {"session_type": "wayland", "desktop": "cosmic", "lang": "tr"})
        self.assertEqual((e["XDG_RUNTIME_DIR"], e["WAYLAND_DISPLAY"], e["DBUS_SESSION_BUS_ADDRESS"], e["LANG"]),
                         (self.rt, "wayland-0", "unix:path=" + self.bus, "tr_TR.UTF-8"))
        self.assertNotIn("LC_CTYPE", e)            # Python's C.UTF-8 fallback gives way to the session locale
        for k in ("CLAUDE_CODE_MESSAGING_TOKEN", "GDK_BACKEND", "XDG_CONFIG_HOME"):
            self.assertNotIn(k, e)                 # never adopted: client secrets, per-app overrides, config dir
        self.assertNotIn("DISPLAY", e)             # :5 has no X server of ours: dropped, the rest kept
        self.assertEqual(info["source"], "ancestor pid 9000 (claude)")
        self.assertTrue(info["recovered"]["WAYLAND_DISPLAY"].startswith("ancestor pid 9000"))

    def test_set_variables_are_never_overridden(self):
        self.listen(os.path.join(self.rt, "wayland-0"))
        self.process(9001, self.session_env(), ppid=1)
        info, e, facts = self.recover(dict(self.stripped, XDG_CURRENT_DESKTOP="KDE", LANG="en_US.UTF-8"))
        self.assertEqual((e["XDG_CURRENT_DESKTOP"], e["LANG"], e["LC_CTYPE"]), ("KDE", "en_US.UTF-8", "C.UTF-8"))
        self.assertEqual(e["WAYLAND_DISPLAY"], "wayland-0")
        self.assertNotIn("XDG_CURRENT_DESKTOP", info["recovered"])

    def test_ancestor_of_another_session_is_skipped(self):
        # nearest ancestor lives in another runtime dir (e.g. a nested compositor): not ours
        other = os.path.join(self.tmp, "o")
        os.mkdir(other)
        self.listen(os.path.join(other, "wayland-0"))
        self.listen(os.path.join(self.rt, "wayland-0"))
        self.process(9001, self.session_env(XDG_RUNTIME_DIR=other, XDG_CURRENT_DESKTOP="sway"), ppid=9000)
        self.process(9000, self.session_env(), ppid=1, name="shell")
        info, e, facts = self.recover(dict(self.stripped, XDG_RUNTIME_DIR=self.rt))
        self.assertEqual((facts["desktop"], info["source"]), ("cosmic", "ancestor pid 9000 (shell)"))
        self.assertTrue(any("9001" in r and "runtime dir" in r for r in info["rejected"]))

    def test_recovered_from_systemd_when_ancestors_have_nothing(self):
        # Claude Desktop: the Electron main process overwrites its /proc environ with its title
        self.listen(os.path.join(self.rt, "wayland-0"))
        self.process(9001, {"HOME": "/home/u"}, ppid=9000, name="disclaimer")
        self.process(9000, b"/usr/lib/claude-desktop/claude-desktop" + b"\0" * 300, ppid=1, name="claude-desktop")
        self.systemd = self.session_env(DBUS_SESSION_BUS_ADDRESS=None, LANG="en_US.UTF-8")
        info, e, facts = self.recover()
        self.assertEqual(facts, {"session_type": "wayland", "desktop": "cosmic", "lang": "en"})
        self.assertEqual(info["source"], "systemd user environment")
        self.assertEqual(info["recovered"]["XDG_RUNTIME_DIR"], "%s/<uid> (owned by us)" % self.run_user)
        self.assertEqual(info["recovered"]["DBUS_SESSION_BUS_ADDRESS"], "$XDG_RUNTIME_DIR/bus socket")
        self.assertNotIn("CLAUDE_CODE_MESSAGING_TOKEN", e)

    def test_systemd_text_output_fallback(self):
        self.listen(os.path.join(self.rt, "wayland-0"))
        self.systemd = self.session_env()
        real = self.fake_cmd
        with mock.patch.object(env, "_cmd", side_effect=lambda a, e, timeout=3.0: None if "json" in a else real(a, e)):
            info, e, facts = self.recover()
        self.assertEqual((facts["desktop"], info["source"]), ("cosmic", "systemd user environment"))

    def test_recovered_from_a_process_of_our_login_session(self):
        self.listen(os.path.join(self.rt, "wayland-1"))
        self.own_session(4)
        self.sessions["4"] = {"Id": "4", "User": str(self.UID), "Type": "wayland", "Desktop": "COSMIC"}
        self.process(3000, self.session_env(WAYLAND_DISPLAY="wayland-1"), sessionid=4, name="cosmic-panel")
        self.process(3001, self.session_env(WAYLAND_DISPLAY="wayland-1"), sessionid=4, name="cosmic-files")
        # same session id but another uid, and our uid in another session: both ignored
        self.process(3002, self.session_env(WAYLAND_DISPLAY="wayland-1", XDG_CURRENT_DESKTOP="GNOME"), uid=0,
                     sessionid=4)
        self.process(3003, self.session_env(WAYLAND_DISPLAY="wayland-1", XDG_CURRENT_DESKTOP="KDE"), sessionid=7)
        self.systemd = self.session_env(WAYLAND_DISPLAY="wayland-1", XDG_CURRENT_DESKTOP="sway",
                                        SWAYSOCK=self.bus)
        info, e, facts = self.recover()
        self.assertEqual((facts["desktop"], e["WAYLAND_DISPLAY"]), ("cosmic", "wayland-1"))
        self.assertIn("login session 4 process pid 3000 (cosmic-panel, 2 alike)", info["source"])
        # the systemd environment names the same display, so it may fill gaps, never override
        self.assertEqual((e["XDG_CURRENT_DESKTOP"], e["SWAYSOCK"]), ("COSMIC", self.bus))

    def test_recovered_from_logind_and_sockets(self):
        self.listen(os.path.join(self.rt, "wayland-1"))
        open(os.path.join(self.rt, "wayland-0"), "w").close()   # stale file: not a live socket
        self.user_display = "2"
        self.sessions["2"] = {"Id": "2", "User": str(self.UID), "Type": "wayland", "Desktop": "COSMIC"}
        info, e, facts = self.recover()
        self.assertEqual((facts["session_type"], facts["desktop"]), ("wayland", "cosmic"))
        self.assertEqual((e["WAYLAND_DISPLAY"], e["XDG_SESSION_ID"]), ("wayland-1", "2"))
        self.assertEqual(info["source"], "loginctl/sockets")
        self.assertEqual(info["login_session"], "the user's graphical session 2")

    def gnome_like_sessions(self):
        """GNOME 51 / Plasma 6 (systemd startup), as seen on Fedora 45: the graphical login session
        holds only the session leader (no display in its environment); the shell and everything
        it starts run under the user manager, whose logind session is Class=manager.  logind has
        no Desktop for the GDM autologin session."""
        self.own_session(5)                                   # e.g. an ssh login: not graphical
        self.user_display = "1"
        self.user_sessions = ["1", "2", "5"]
        self.sessions["1"] = {"Id": "1", "User": str(self.UID), "Type": "wayland", "Class": "user"}
        self.sessions["2"] = {"Id": "2", "User": str(self.UID), "Type": "unspecified", "Class": "manager"}
        self.sessions["5"] = {"Id": "5", "User": str(self.UID), "Type": "tty", "Class": "user"}
        gnome = self.session_env(XDG_CURRENT_DESKTOP="GNOME", XDG_SESSION_DESKTOP="gnome")
        self.process(1974, {"XDG_SESSION_TYPE": "wayland", "XDG_RUNTIME_DIR": self.rt}, sessionid=1,
                     name="gdm-wayland-ses")
        self.process(2282, dict(gnome, WAYLAND_DISPLAY=""), sessionid=2, name="gnome-shell")
        self.process(3273, gnome, sessionid=2, name="gsd-xsettings")
        self.process(3300, gnome, sessionid=2, name="nautilus")
        return gnome

    def test_session_source_finds_the_shell_under_the_user_manager(self):
        self.listen(os.path.join(self.rt, "wayland-0"))
        self.gnome_like_sessions()
        info, e, facts = self.recover(dict(self.stripped, STEELHAND_ENV_SOURCES="session"))
        self.assertEqual((facts["session_type"], facts["desktop"], e["WAYLAND_DISPLAY"]), ("wayland", "gnome", "wayland-0"))
        self.assertIn("user manager session 2 process pid 3273 (gsd-xsettings, 2 alike)", info["source"])

    def test_session_source_rejects_a_manager_process_of_the_wrong_display_kind(self):
        self.listen(os.path.join(self.rt, "wayland-0"))
        gnome = self.gnome_like_sessions()
        for pid in (3273, 3300):                              # only an X11 display: not this wayland session
            self.process(pid, dict(gnome, WAYLAND_DISPLAY="", DISPLAY=":0"), sessionid=2)
        info, e, facts = self.recover(dict(self.stripped, STEELHAND_ENV_SOURCES="session"))
        self.assertNotIn("WAYLAND_DISPLAY", e)
        self.assertTrue(any(r.startswith("user manager session 2 process") for r in info["rejected"]),
                        info["rejected"])

    def test_session_source_finds_plasma_under_an_old_user_manager(self):
        # Debian 12 Plasma 5.27 Wayland (systemd 252): no Class=manager session exists; the login
        # session holds only startplasma-wayland (no display), kwin_wayland / plasmashell run under
        # `systemd --user`, whose audit session (15) is not a logind session.  The session source
        # found nothing ("no live graphical session").
        self.listen(os.path.join(self.rt, "wayland-0"))
        self.own_session(10)
        self.user_display = "14"
        self.user_sessions = ["16", "14"]
        self.sessions["14"] = {"Id": "14", "User": str(self.UID), "Type": "wayland", "Class": "user",
                               "Desktop": "KDE"}
        self.sessions["16"] = {"Id": "16", "User": str(self.UID), "Type": "tty", "Class": "user"}
        kde = self.session_env(XDG_CURRENT_DESKTOP="KDE", XDG_SESSION_DESKTOP="KDE")
        self.process(9908, dict(kde, WAYLAND_DISPLAY=None), sessionid=14, name="startplasma-way")
        self.process(9891, {"HOME": "/home/u"}, sessionid=15, name="systemd")
        with open(os.path.join(self.proc, "9891", "cmdline"), "wb") as f:
            f.write(b"/lib/systemd/systemd\0--user\0")
        self.process(10063, kde, sessionid=15, name="plasmashell")
        self.process(10070, kde, sessionid=15, name="kded5")
        info, e, facts = self.recover(dict(self.stripped, STEELHAND_ENV_SOURCES="session"))
        self.assertEqual((facts["session_type"], facts["desktop"], e["WAYLAND_DISPLAY"]), ("wayland", "kde", "wayland-0"))
        self.assertIn("user manager session 15 process pid 10063 (plasmashell, 2 alike)", info["source"])

    def test_loginctl_source_takes_the_desktop_from_the_compositor(self):
        self.listen(os.path.join(self.rt, "wayland-0"))      # served by this process: SO_PEERCRED -> us
        self.gnome_like_sessions()
        self.process(os.getpid(), {"XDG_CURRENT_DESKTOP": "GNOME", "XDG_SESSION_DESKTOP": "gnome",
                                   "DESKTOP_SESSION": "gnome", "SECRET": "x"}, name="gnome-shell")
        info, e, facts = self.recover(dict(self.stripped, STEELHAND_ENV_SOURCES="loginctl"))
        self.assertEqual((facts["session_type"], facts["desktop"]), ("wayland", "gnome"))
        self.assertEqual(info["source"], "loginctl/sockets")
        self.assertEqual(info["recovered"]["XDG_CURRENT_DESKTOP"],
                         "compositor pid %d (gnome-shell) of wayland-0" % os.getpid())
        self.assertNotIn("SECRET", e)

    def test_compositor_started_on_a_vt_after_an_ssh_login(self):
        # Arch, river 0.3 started from tty1 (libseat made session 22 Type=wayland); logind's user
        # Display was 21, the user's earlier ssh login: "no graphical login session" -- the session
        # and loginctl sources found nothing
        self.listen(os.path.join(self.rt, "wayland-1"))
        self.own_session(23)
        self.user_display = "21"
        self.user_sessions = ["22", "21", "20"]
        self.sessions["20"] = {"Id": "20", "User": str(self.UID), "Type": "unspecified", "Class": "manager"}
        self.sessions["21"] = {"Id": "21", "User": str(self.UID), "Type": "tty", "Class": "user", "Remote": "yes",
                               "State": "online"}
        self.sessions["22"] = {"Id": "22", "User": str(self.UID), "Type": "wayland", "Class": "user", "Remote": "no",
                               "Active": "yes", "State": "active"}
        self.sessions["23"] = {"Id": "23", "User": str(self.UID), "Type": "tty", "Class": "user", "Remote": "yes"}
        self.process(8975, self.session_env(WAYLAND_DISPLAY="wayland-1", XDG_CURRENT_DESKTOP="river",
                                            XDG_SESSION_DESKTOP=None), sessionid=22, name="rivertile")
        info, e, facts = self.recover(dict(self.stripped, STEELHAND_ENV_SOURCES="session"))
        self.assertEqual(e.get("WAYLAND_DISPLAY"), "wayland-1", info)
        self.assertEqual(info["login_session"], "the user's local graphical session 22")
        self.assertIn("login session 22 process pid 8975 (rivertile", info["source"])
        info, e, facts = self.recover(dict(self.stripped, STEELHAND_ENV_SOURCES="loginctl"))
        self.assertEqual((e.get("WAYLAND_DISPLAY"), e.get("XDG_SESSION_TYPE")), ("wayland-1", "wayland"), info)

    def test_startx_from_a_console_login(self):
        # Arch, `startx ~/.xinitrc` (i3) on tty1: logind session 29 stays Type=tty, Display unset;
        # the doctor warned "no live graphical session" (screenshots worked only via the later probe)
        import subprocess
        self.own_session(30)
        self.user_display = "21"
        self.user_sessions = ["29", "21"]
        self.sessions["21"] = {"Id": "21", "User": str(self.UID), "Type": "tty", "Remote": "yes", "State": "online"}
        self.sessions["29"] = {"Id": "29", "User": str(self.UID), "Type": "tty", "Seat": "seat0", "Remote": "no",
                               "Active": "yes", "State": "active"}
        ours = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                env=dict(os.environ, XDG_RUNTIME_DIR=self.rt))
        self.addCleanup(lambda: (ours.kill(), ours.wait()))
        open(os.path.join(self.x11, "X0"), "w").close()
        with open(os.path.join(self.tmp, ".X0-lock"), "w") as f:
            f.write("%10d\n" % ours.pid)
        self.process(11060, {"DISPLAY": ":0", "XDG_RUNTIME_DIR": self.rt, "XDG_SESSION_TYPE": "tty",
                             "PATH": "/bin"}, sessionid=29, name="i3")
        info, e, facts = self.recover(dict(self.stripped, STEELHAND_ENV_SOURCES="session"))
        self.assertEqual((e.get("DISPLAY"), facts["session_type"]), (":0", "x11"), info)
        self.assertIn("active seat session 29", info["login_session"])
        info, e, facts = self.recover(dict(self.stripped, STEELHAND_ENV_SOURCES="loginctl"))
        self.assertEqual((e.get("DISPLAY"), e.get("XDG_SESSION_TYPE")), (":0", "x11"), info)

    def test_loginctl_source_takes_the_desktop_from_our_x_server(self):
        # Ubuntu 24.04 GNOME on Xorg (GDM autologin): logind has Type=x11 but no Desktop; GDM's
        # rootless Xorg (ours, no lock file) carries XDG_CURRENT_DESKTOP=ubuntu:GNOME
        self.own_session(5)
        self.user_display = "1"
        self.user_sessions = ["1"]
        self.sessions["1"] = {"Id": "1", "User": str(self.UID), "Type": "x11", "Class": "user", "Display": ":0"}
        xs = self.listen(os.path.join(self.x11, "X0"))         # served by this process: SO_PEERCRED -> us
        self.process(os.getpid(), {"XDG_CURRENT_DESKTOP": "ubuntu:GNOME", "XDG_SESSION_DESKTOP": "ubuntu",
                                   "XDG_RUNTIME_DIR": self.rt, "SECRET": "x"}, name="Xorg")
        with mock.patch.object(env, "_proc_env_var", side_effect=lambda pid, k: self.rt):   # real /proc
            info, e, facts = self.recover(dict(self.stripped, STEELHAND_ENV_SOURCES="loginctl"))
        self.assertEqual(e.get("DISPLAY"), ":0", info)
        self.assertEqual((facts["session_type"], facts["desktop"]), ("x11", "gnome"))
        self.assertEqual(info["recovered"]["XDG_CURRENT_DESKTOP"], "X server pid %d (Xorg) of :0" % os.getpid())
        self.assertNotIn("SECRET", e)
        self.assertTrue(xs)

    def test_socket_only_without_logind(self):
        self.listen(os.path.join(self.rt, "wayland-0"))
        info, e, facts = self.recover()
        self.assertEqual((e["WAYLAND_DISPLAY"], facts["session_type"], facts["desktop"]),
                         ("wayland-0", "wayland", "unknown"))

    def test_other_uid_data_is_ignored(self):
        sock = self.listen(os.path.join(self.rt, "wayland-0"))
        self.foreign |= {self.rt, sock, self.bus}               # /run/user/<uid> is not ours
        self.process(9001, self.session_env(), uid=0, ppid=9000, name="sudo")   # walk stops here
        self.process(9000, self.session_env(), ppid=1, name="behind-foreign")
        self.own_session(4)
        self.sessions["4"] = {"Id": "4", "User": "0", "Type": "wayland", "Desktop": "GNOME"}
        self.user_display = "4"
        self.process(3000, self.session_env(), uid=0, sessionid=4)
        info, e, facts = self.recover()
        for k in ("XDG_RUNTIME_DIR", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "XDG_CURRENT_DESKTOP", "LANG"):
            self.assertNotIn(k, e)
        self.assertEqual(facts["session_type"], "tty")

    def test_foreign_socket_in_our_runtime_dir_is_rejected(self):
        sock = self.listen(os.path.join(self.rt, "wayland-0"))
        self.foreign.add(sock)
        self.systemd = self.session_env()
        info, e, facts = self.recover()
        self.assertNotIn("WAYLAND_DISPLAY", e)
        self.assertTrue(any("systemd" in r and "not a live socket" in r for r in info["rejected"]))

    def test_headless_stays_headless(self):
        # an ssh/service start: runtime dir and bus exist, the user manager still remembers a
        # session that has ended (stale WAYLAND_DISPLAY file), no graphical login session
        dead = self.listen(os.path.join(self.rt, "wayland-0"))
        self.socks.pop().close()                             # socket file left behind, nobody listening
        self.assertTrue(os.path.exists(dead))
        open(os.path.join(self.rt, "wayland-1"), "w").close()
        self.systemd = self.session_env(LANG="en_US.UTF-8")
        self.own_session(3)
        self.sessions["3"] = {"Id": "3", "User": str(self.UID), "Type": "tty", "Desktop": ""}
        self.process(9001, {"HOME": "/home/u", "SSH_CONNECTION": "x"}, ppid=1, name="sshd")
        info, e, facts = self.recover()
        for k in ("WAYLAND_DISPLAY", "DISPLAY", "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP"):
            self.assertNotIn(k, e)
        self.assertEqual((facts["session_type"], facts["desktop"]), ("tty", "unknown"))
        self.assertEqual(e["LANG"], "en_US.UTF-8")          # the per-user locale is still fine to take
        self.assertIn("no live graphical session", info["note"])
        from steelhand import screen
        with mock.patch.dict(os.environ, e, clear=True):
            with self.assertRaisesRegex(screen.ScreenError, "no graphical session"):
                screen._order()

    def test_sources_switch(self):
        self.listen(os.path.join(self.rt, "wayland-0"))
        self.process(9001, self.session_env(XDG_CURRENT_DESKTOP="Hyprland"), ppid=1)
        self.systemd = self.session_env()
        info, e, facts = self.recover(dict(self.stripped, STEELHAND_ENV_SOURCES="systemd"))
        self.assertEqual((facts["desktop"], info["source"]), ("cosmic", "systemd user environment"))
        info, e, facts = self.recover(dict(self.stripped, STEELHAND_ENV_SOURCES="none"))
        self.assertNotIn("WAYLAND_DISPLAY", e)
        self.assertFalse(info["ran"])

    def test_never_raises(self):
        with mock.patch.object(env, "_ancestors", side_effect=RuntimeError("boom")):
            info, e, facts = self.recover()
        self.assertIn("boom", info["error"])

    def test_children_inherit(self):
        import subprocess
        self.listen(os.path.join(self.rt, "wayland-0"))
        self.process(9001, self.session_env(), ppid=1)
        with mock.patch.dict(os.environ, self.stripped, clear=True):
            env.recover_session_env()
            out = subprocess.run([sys.executable, "-c", "import os; print(os.environ.get('WAYLAND_DISPLAY'), "
                                  "os.environ.get('XDG_CURRENT_DESKTOP'))"], capture_output=True, text=True,
                                 timeout=30).stdout.split()
        self.assertEqual(out, ["wayland-0", "COSMIC"])
