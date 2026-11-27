#!/usr/bin/env python3
"""Run real Wayland compositors nested as windows inside the current session, for live tests.

The compositors and tools come from a root-less test prefix (debs fetched with
``apt-get download`` and unpacked with ``dpkg -x``), default
``~/.local/share/steel-hand-testenv/root`` (override: STEELHAND_TESTENV).  Nothing here
needs root, and nothing touches the host session's clipboard, portal or D-Bus bus:

* every nested session gets its own XDG_RUNTIME_DIR under /run/user/UID/shtest/<name>
  (short on purpose: a Wayland socket path must fit in sun_path, 108 bytes) and its own
  private D-Bus session bus (so a portal / notification call cannot reach the host);
* ``Nested.env()`` is the environment a process inside that session would have
  (WAYLAND_DISPLAY, XDG_CURRENT_DESKTOP, XDG_SESSION_TYPE, SWAYSOCK, ...);
* ``Nested.client()`` starts a solid-colour GTK3 window in it that can also set / read the
  nested clipboard on request (``python3 tests/nested_compositors.py client ...``).

Kinds: sway, labwc, wayfire (wlroots), weston (no wlr protocols), kwin (KWin 5.27 --windowed),
mutter (``mutter --nested --wayland``: the X11-nested backend, a window on the host's
Xwayland).  ``python3 tests/nested_compositors.py probe`` prints which kinds can start.

CLI:  nested_compositors.py probe
      nested_compositors.py shell KIND        (start KIND, print its env, wait for Ctrl-C)
      nested_compositors.py client COLOR TITLE APPID  (internal: the GTK test client)
"""
from __future__ import annotations

import glob
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTENV = os.environ.get("STEELHAND_TESTENV") or os.path.expanduser("~/.local/share/steel-hand-testenv")
PREFIX = os.path.join(TESTENV, "root")
RUNBASE = "/run/user/%d/shtest" % os.getuid()
ARCH = "x86_64-linux-gnu"
KINDS = ("sway", "labwc", "wayfire", "weston", "kwin", "mutter", "gnome-shell")
DESKTOP = {"sway": "sway", "labwc": "wlroots:labwc", "wayfire": "Wayfire", "weston": "weston", "kwin": "KDE",
           "mutter": "GNOME", "gnome-shell": "GNOME"}
WLROOTS_KINDS = ("sway", "labwc", "wayfire")   # wlroots wayland backend: WLR_WL_OUTPUTS, grim, wlr-randr


def available() -> bool:
    return os.path.isdir(os.path.join(PREFIX, "usr", "bin"))


def host_wayland() -> str | None:
    """Absolute path of the HOST compositor socket (what a nested compositor connects to)."""
    d = os.environ.get("WAYLAND_DISPLAY")
    rd = os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid()
    if not d:
        return None
    p = d if os.path.isabs(d) else os.path.join(rd, d)
    return p if os.path.exists(p) else None


def prefix_env() -> dict:
    """PATH / library / data / plugin variables pointing into the test prefix (prefix first)."""
    u = os.path.join(PREFIX, "usr")
    libdir = os.path.join(u, "lib", ARCH)
    e = {
        "PATH": os.pathsep.join([os.path.join(u, "bin"), os.path.join(u, "games"), "/usr/local/bin", "/usr/bin", "/bin"]),
        "LD_LIBRARY_PATH": os.pathsep.join([libdir, os.path.join(libdir, "mutter-14"), os.path.join(libdir, "weston"),
                                            os.path.join(u, "lib", "gnome-shell")]),
        "XDG_DATA_DIRS": os.pathsep.join([os.path.join(u, "share"), "/usr/local/share", "/usr/share"]),
        "QT_PLUGIN_PATH": os.pathsep.join([os.path.join(libdir, "qt5", "plugins"), "/usr/lib/%s/qt5/plugins" % ARCH]),
        "QML2_IMPORT_PATH": os.pathsep.join([os.path.join(libdir, "qt5", "qml"), "/usr/lib/%s/qt5/qml" % ARCH]),
        "GI_TYPELIB_PATH": os.pathsep.join([os.path.join(libdir, "girepository-1.0"), os.path.join(libdir, "mutter-14"),
                                            os.path.join(libdir, "gjs", "girepository-1.0"),
                                            os.path.join(u, "lib", "gnome-shell"), os.path.join(u, "lib", "gnome-shell", "girepository-1.0"),
                                            "/usr/lib/%s/girepository-1.0" % ARCH]),
    }
    schemas = os.path.join(TESTENV, "schemas")
    if os.path.isfile(os.path.join(schemas, "gschemas.compiled")):
        e["GSETTINGS_SCHEMA_DIR"] = schemas
    return e


def _base_env(home: str) -> dict:
    """Minimal environment with a SCRATCH home: KWin, Mutter, GTK, ... write their config and
    caches there (kwinrc, kglobalshortcutsrc, ksycoca, dconf, mesa shader cache), never in the
    user's real ~/.config or ~/.cache."""
    keep = ("USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "SHELL")
    e = {k: os.environ[k] for k in keep if k in os.environ}
    e.update(HOME=home, XDG_CONFIG_HOME=os.path.join(home, ".config"), XDG_CACHE_HOME=os.path.join(home, ".cache"),
             XDG_DATA_HOME=os.path.join(home, ".local", "share"), XDG_STATE_HOME=os.path.join(home, ".local", "state"))
    for k in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
        os.makedirs(e[k], exist_ok=True)
    e.update(prefix_env())
    return e


def _dbus_config(logdir: str) -> str:
    """Session-bus config = the system's session.conf plus a service dir with the prefix's
    D-Bus services rewritten to run from the prefix (e.g. gnome-shell's
    org.gnome.Shell.Notifications, which provides org.freedesktop.Notifications).

    KNOWN LIMITATION: that gjs service still fails in the prefix (its compiled-in config loads
    /usr/share/gnome-shell/*.gresource; redirecting Gio.Resource.load breaks gjs' own package
    loader), so org.freedesktop.Notifications stays unowned in the nested gnome-shell and the
    indicator's notification backend cannot be exercised here."""
    sdir = os.path.join(logdir, "dbus-services")
    os.makedirs(sdir, exist_ok=True)
    u = os.path.join(PREFIX, "usr")
    script = os.path.join(u, "share", "gnome-shell", "org.gnome.Shell.Notifications")
    if os.path.exists(script) and os.path.exists(os.path.join(u, "bin", "gjs")):
        with open(script) as f:
            src = f.read()
        src = src.replace("prefix: '/usr'", "prefix: %r" % u).replace("libdir: '/usr/lib'", "libdir: %r" % os.path.join(u, "lib"))
        local = os.path.join(sdir, "org.gnome.Shell.Notifications")  # gjs derives the .gresource name from this
        with open(local, "w") as f:
            f.write(src)
        with open(os.path.join(sdir, "org.gnome.Shell.Notifications.service"), "w") as f:
            f.write("[D-BUS Service]\nName=org.gnome.Shell.Notifications\nExec=%s -m %s\n"
                    % (os.path.join(u, "bin", "gjs"), local))
    conf = os.path.join(logdir, "dbus-session.conf")
    with open(conf, "w") as f:
        f.write('<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"\n'
                ' "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">\n'
                "<busconfig><servicedir>%s</servicedir><include>/usr/share/dbus-1/session.conf</include></busconfig>\n"
                % sdir)
    return conf


class Nested:
    """One nested compositor.  Use as a context manager; stop() kills everything it started."""

    def __init__(self, kind: str, width: int = 1024, height: int = 640, logdir: str | None = None,
                 max_seconds: float | None = None, config: dict | None = None):
        """max_seconds: hard watchdog -- the compositor is started under `timeout`, so it (and with it
        its window on the host) is killed after that long even if the test process hangs or dies.
        config: per-kind options, e.g. {"xkb_layout": "tr", "scale": 1.5}."""
        if kind not in KINDS:
            raise ValueError(kind)
        self.kind, self.width, self.height = kind, width, height
        self.max_seconds = max_seconds
        self.config = dict(config or {})
        self.rt = os.path.join(RUNBASE, kind)
        self.logdir = logdir or tempfile.mkdtemp(prefix="nested-%s-" % kind)
        os.makedirs(self.logdir, exist_ok=True)
        self.home = os.path.join(self.logdir, "home")
        self.procs: list[subprocess.Popen] = []
        self.socket = None
        self.extra: dict = {}
        self.bus = None

    # -------------------------------------------------------------- lifecycle
    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_a):
        self.stop()

    def _spawn(self, argv, env, name, stdin=subprocess.DEVNULL, stdout=None, watchdog=False):
        if watchdog and self.max_seconds:
            argv = ["timeout", "-k", "3", "%d" % int(self.max_seconds)] + list(argv)
        log = open(os.path.join(self.logdir, name + ".log"), "ab")
        try:
            p = subprocess.Popen(argv, env=env, stdin=stdin, stdout=stdout or log, stderr=log,
                                 start_new_session=True, cwd=self.logdir)
        finally:
            log.close()  # the child keeps its own copy of the fd
        p._sh_name = name  # noqa: SLF001
        self.procs.append(p)
        return p

    def start(self, timeout: float = 25.0):
        host = host_wayland()
        if not host and self.kind not in ("mutter", "gnome-shell"):
            raise RuntimeError("no host Wayland socket (WAYLAND_DISPLAY) to nest in")
        shutil.rmtree(self.rt, ignore_errors=True)
        os.makedirs(self.rt, mode=0o700, exist_ok=True)
        os.chmod(RUNBASE, 0o700)
        busaddr = "unix:path=" + os.path.join(self.rt, "bus")
        e = _base_env(self.home)
        e["XDG_RUNTIME_DIR"] = self.rt
        self._spawn(["dbus-daemon", "--config-file=" + _dbus_config(self.logdir), "--nofork", "--nopidfile",
                     "--address=" + busaddr], e, "dbus")
        self._wait(lambda: os.path.exists(os.path.join(self.rt, "bus")), 5, "private dbus")
        self.bus = busaddr
        e["DBUS_SESSION_BUS_ADDRESS"] = busaddr
        e["XDG_SESSION_TYPE"] = "wayland"
        e["XDG_CURRENT_DESKTOP"] = DESKTOP[self.kind]
        if host:
            e["WAYLAND_DISPLAY"] = host
        getattr(self, "_start_" + self.kind.replace("-", "_"))(e)
        self._wait(self._find_socket, timeout, "%s Wayland socket" % self.kind)
        if self.kind == "sway":
            self._wait(lambda: glob.glob(os.path.join(self.rt, "sway-ipc.*.sock")), 5, "sway IPC socket")
            self.extra["SWAYSOCK"] = glob.glob(os.path.join(self.rt, "sway-ipc.*.sock"))[0]
        time.sleep(0.5)
        if self.kind == "wayfire" and int(self.config.get("outputs", 1)) + int(self.config.get("headless", 0)) > 1:
            self.pin_modes()
        if self.kind == "labwc" and self.config.get("scale"):
            # labwc 0.7 has no output-scale config: set it at runtime (wlr-output-management)
            subprocess.run(["wlr-randr", "--output", "WL-1", "--scale", str(self.config["scale"])],
                           env=self.env(), capture_output=True, timeout=10)
        if self.kind == "gnome-shell":
            # the shell starts in the overview, where no window has keyboard focus (so no clipboard
            # events either); leave it via the writable org.gnome.Shell.OverviewActive property
            time.sleep(2.0)
            subprocess.run(["gdbus", "call", "--session", "-d", "org.gnome.Shell", "-o", "/org/gnome/Shell", "-m",
                            "org.freedesktop.DBus.Properties.Set", "org.gnome.Shell", "OverviewActive", "<false>"],
                           env=self.env(), capture_output=True, timeout=10)
            time.sleep(0.5)
        return self

    def _wait(self, cond, timeout, what):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return
            dead = [p for p in self.procs if p.poll() is not None and p._sh_name != "dbus"]  # noqa: SLF001
            if dead:
                raise RuntimeError("%s exited (%s) before %s appeared; log: %s" % (
                    dead[0]._sh_name, dead[0].returncode, what,  # noqa: SLF001
                    os.path.join(self.logdir, dead[0]._sh_name + ".log")))  # noqa: SLF001
            time.sleep(0.1)
        raise RuntimeError("timed out waiting for " + what)

    def _find_socket(self):
        for n in sorted(os.listdir(self.rt)):
            p = os.path.join(self.rt, n)
            if n.startswith("wayland-") and not n.endswith(".lock") and os.path.exists(p):
                self.socket = n
                return True
        return False

    def _headless(self, e):
        """config {"headless": N}: N extra off-screen outputs (HEADLESS-1, ...) next to the window
        output(s).  They render on their own clock, never depending on the host presenting a window,
        and no host input can ever reach them."""
        if int(self.config.get("headless", 0)):
            e.update(WLR_BACKENDS="wayland,headless", WLR_HEADLESS_OUTPUTS=str(int(self.config["headless"])))

    def _start_sway(self, e):
        cfg = os.path.join(self.logdir, "sway.cfg")
        with open(cfg, "w") as f:
            f.write("xwayland disable\noutput * bg #202020 solid_color\ndefault_border none\n")
            if self.config.get("xkb_layout"):
                f.write("input type:keyboard xkb_layout %s\n" % self.config["xkb_layout"])
            if self.config.get("scale"):
                f.write("output * scale %s\n" % self.config["scale"])
        e.update(WLR_BACKENDS="wayland", WLR_LIBINPUT_NO_DEVICES="1", WLR_WL_OUTPUTS=str(int(self.config.get("outputs", 1))))
        self._headless(e)
        self._spawn(["sway", "--unsupported-gpu", "-c", cfg], e, "sway", watchdog=True)

    def _start_labwc(self, e):
        cfg = os.path.join(self.logdir, "labwc")
        os.makedirs(cfg, exist_ok=True)
        with open(os.path.join(cfg, "rc.xml"), "w") as f:
            f.write('<?xml version="1.0"?>\n<labwc_config><core><xwaylandPersistence>no</xwaylandPersistence>'
                    '</core></labwc_config>\n')
        e.update(WLR_BACKENDS="wayland", WLR_LIBINPUT_NO_DEVICES="1", WLR_WL_OUTPUTS=str(int(self.config.get("outputs", 1))))
        self._headless(e)
        if self.config.get("xkb_layout"):
            e["XKB_DEFAULT_LAYOUT"] = self.config["xkb_layout"]
        self._spawn(["labwc", "-C", cfg], e, "labwc", watchdog=True)

    def _start_wayfire(self, e):
        # Wayfire 0.8 (wlroots 0.17): plugins and their XML metadata load from compiled-in /usr
        # paths; WAYFIRE_PLUGIN_PATH / WAYFIRE_PLUGIN_XML_PATH redirect them into the prefix
        libdir = os.path.join(PREFIX, "usr", "lib", ARCH, "wayfire")
        e.update(WAYFIRE_PLUGIN_PATH=libdir, WAYFIRE_PLUGIN_XML_PATH=os.path.join(PREFIX, "usr", "share", "wayfire", "metadata"))
        cfg = os.path.join(self.logdir, "wayfire.ini")
        with open(cfg, "w") as f:
            f.write("[core]\nplugins = foreign-toplevel gtk-shell xdg-activation place\nxwayland = false\n"
                    "background_color = \\#202020FF\n")
            if self.config.get("xkb_layout"):
                f.write("[input]\nxkb_layout = %s\n" % self.config["xkb_layout"])
            for i in range(1, int(self.config.get("outputs", 1)) + 1):
                if self.config.get("scale"):
                    f.write("[output:WL-%d]\nscale = %s\n" % (i, self.config["scale"]))
        e.update(WLR_BACKENDS="wayland", WLR_LIBINPUT_NO_DEVICES="1",
                 WLR_WL_OUTPUTS=str(int(self.config.get("outputs", 1))), WAYFIRE_CONFIG_FILE=cfg)
        self._headless(e)
        self._spawn(["wayfire", "-c", cfg, "-B", os.path.join(libdir, "libdefault-config-backend.so")], e, "wayfire",
                    watchdog=True)

    def _start_weston(self, e):
        # libweston loads backends / shells / helper clients from compiled-in /usr paths;
        # WESTON_MODULE_MAP (name=path;...) redirects them into the prefix
        libdir = os.path.join(PREFIX, "usr", "lib", ARCH)
        mods = glob.glob(os.path.join(libdir, "libweston-13", "*.so")) + glob.glob(os.path.join(libdir, "weston", "*.so"))
        mods += glob.glob(os.path.join(PREFIX, "usr", "libexec", "weston-*"))
        e["WESTON_MODULE_MAP"] = ";".join("%s=%s" % (os.path.basename(m), m) for m in mods)
        self._spawn(["weston", "--backend=wayland", "--socket=wayland-w", "--width=%d" % self.width,
                     "--height=%d" % self.height, "--idle-time=0"], e, "weston", watchdog=True)

    def _start_kwin(self, e):
        e.update(QT_QPA_PLATFORM="wayland", KDE_FULL_SESSION="true", KDE_SESSION_VERSION="5",
                 )
        # libkwin 5.27 exports its own (v1) wl_shm_interface, which interposes on the host's
        # libwayland-server >= 1.23 (wl_shm v2): wl_display_init_shm then fails and clients get no
        # wl_shm.  Ubuntu noble's libwayland-server 1.22 (what KWin was built against) fixes it.
        compat = os.path.join(TESTENV, "kwin-compat", "usr", "lib", ARCH)
        if os.path.isdir(compat):
            e["LD_LIBRARY_PATH"] = compat + os.pathsep + e["LD_LIBRARY_PATH"]
        # KWin authorizes org.kde.KWin.ScreenShot2 callers by matching their executable against the
        # Exec= of a .desktop file carrying X-KDE-DBUS-Restricted-Interfaces; the packaged file says
        # /usr/bin/spectacle, so give the prefix binary its own copy (scratch XDG_DATA_HOME).
        spec = os.path.join(PREFIX, "usr", "share", "applications", "org.kde.spectacle.desktop")
        if os.path.exists(spec):
            appdir = os.path.join(e["XDG_DATA_HOME"], "applications")
            os.makedirs(appdir, exist_ok=True)
            with open(spec) as f:
                txt = f.read().replace("Exec=/usr/bin/spectacle", "Exec=" + os.path.join(PREFIX, "usr", "bin", "spectacle"))
            with open(os.path.join(appdir, "org.kde.spectacle.desktop"), "w") as f:
                f.write(txt)
        if self.config.get("xkb_layout"):
            with open(os.path.join(e["XDG_CONFIG_HOME"], "kxkbrc"), "w") as f:
                f.write("[Layout]\nLayoutList=%s\nUse=true\n" % self.config["xkb_layout"])
        extra = ["--scale", str(self.config["scale"])] if self.config.get("scale") else []
        self._spawn(["kwin_wayland", "--socket", "wayland-k", "--width", str(self.width), "--height",
                     str(self.height), "--no-lockscreen", "--no-global-shortcuts", *extra], e, "kwin", watchdog=True)

    @staticmethod
    def _x11_nested_gl(e):
        """X11-nested Mutter / gnome-shell paint their stage with GLX on the HOST Xwayland.  With the
        default swap interval 1, Mesa's glXSwapBuffers blocks the compositor's main thread (poll on
        the host X connection, no timeout) until Xwayland reports the previous Present complete --
        and Xwayland completes a flip only on the host compositor's frame callback, or after its
        1 s fallback timer when the host sends none (window minimised, hidden or fully covered:
        COSMIC throttles it).  Every repaint then freezes the nested compositor for ~1 s, so Wayland
        clients inside it (wl-copy / wl-paste map a surface = a repaint, several times per call)
        are served at ~1 Hz and the nested clipboard round trip times out.  A real GNOME session
        (KMS backend) has no such host dependency; swap interval 0 removes it here (measured:
        minimised nested gnome-shell, wl-copy write 5.8 s timeout -> 0.03 s).
        STEELHAND_NESTED_KEEP_VSYNC=1 keeps the driver default (for A/B runs)."""
        if os.environ.get("STEELHAND_NESTED_KEEP_VSYNC") == "1":
            return
        e["vblank_mode"] = "0"            # Mesa driconf: swap interval 0
        e["__GL_SYNC_TO_VBLANK"] = "0"    # the same for the NVIDIA GLX driver

    def _start_mutter(self, e):
        # mutter 46: --nested is the X11-nested backend: needs the host's X server (Xwayland)
        disp = os.environ.get("DISPLAY")
        if not disp:
            raise RuntimeError("mutter --nested needs the host DISPLAY (Xwayland)")
        e.pop("WAYLAND_DISPLAY", None)
        e["DISPLAY"] = disp
        self._x11_nested_gl(e)
        e["MUTTER_DEBUG_DUMMY_MODE_SPECS"] = "%dx%d" % (self.width, self.height)
        plugin = os.path.join(PREFIX, "usr", "lib", ARCH, "mutter-14", "plugins", "libdefault.so")
        self._spawn(["mutter", "--nested", "--wayland", "--no-x11", "--wayland-display=wayland-m",
                     "--mutter-plugin=" + plugin], e, "mutter", watchdog=True)

    def _start_gnome_shell(self, e):
        # gnome-shell 46 --nested: like mutter, the X11-nested backend on the host's Xwayland
        disp = os.environ.get("DISPLAY")
        if not disp:
            raise RuntimeError("gnome-shell --nested needs the host DISPLAY (Xwayland)")
        e.pop("WAYLAND_DISPLAY", None)
        e.update(DISPLAY=disp, MUTTER_DEBUG_DUMMY_MODE_SPECS="%dx%d" % (self.width, self.height),
                 XDG_SESSION_DESKTOP="gnome", GNOME_SHELL_SESSION_MODE="user",
                 GNOME_SHELL_DATADIR=os.path.join(PREFIX, "usr", "share", "gnome-shell"),
                 LIBGWEATHER_LOCATIONS_PATH=os.path.join(PREFIX, "usr", "lib", ARCH, "libgweather-4", "Locations.bin"))
        self._x11_nested_gl(e)
        self._spawn(["gnome-shell", "--nested", "--wayland", "--no-x11", "--wayland-display=wayland-g"], e, "gnome-shell", watchdog=True)

    def stop(self):
        for p in reversed(self.procs):
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                except OSError:
                    pass
        end = time.monotonic() + 4
        for p in self.procs:
            try:
                p.wait(max(0.1, end - time.monotonic()))
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except OSError:
                    pass
                p.wait(2)
        self._kill_strays()
        self.procs.clear()
        # FUSE mounts left by services activated on the private bus (xdg-document-portal: rt/doc)
        try:
            with open("/proc/self/mounts") as f:
                mnts = [ln.split()[1] for ln in f if ln.split()[1].startswith(self.rt + "/")]
        except OSError:
            mnts = []
        for m in mnts:
            subprocess.run(["fusermount3", "-u", "-z", m], capture_output=True)
        shutil.rmtree(self.rt, ignore_errors=True)
        try:
            os.rmdir(RUNBASE)
        except OSError:
            pass

    def _kill_strays(self):
        """Processes (ours) that still carry this session's runtime dir, e.g. a Steel Hand clipboard
        owner spawned for the nested session (detached on purpose).  Matches only XDG_RUNTIME_DIR ==
        our private dir, which no host process has."""
        me = os.getuid()
        needle = ("XDG_RUNTIME_DIR=" + self.rt).encode()
        found: list[int] = []
        for d in os.listdir("/proc"):
            if not d.isdigit() or int(d) == os.getpid():
                continue
            try:
                if os.stat("/proc/" + d).st_uid != me:
                    continue
                with open("/proc/%s/environ" % d, "rb") as f:
                    envb = f.read().split(b"\0")
            except OSError:
                continue
            if needle in envb:
                found.append(int(d))
        for sig in (signal.SIGTERM, signal.SIGKILL):   # TERM first: document-portal unmounts itself
            for pid in found:
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass
            if sig == signal.SIGTERM and found:
                time.sleep(0.5)

    # -------------------------------------------------------------- inside the session
    def env(self, **extra) -> dict:
        """Environment of a process running inside the nested session (scratch HOME)."""
        e = _base_env(self.home)
        e.update(XDG_RUNTIME_DIR=self.rt, WAYLAND_DISPLAY=self.socket, XDG_SESSION_TYPE="wayland",
                 XDG_CURRENT_DESKTOP=DESKTOP[self.kind], DBUS_SESSION_BUS_ADDRESS=self.bus,
                 GDK_BACKEND="wayland", QT_QPA_PLATFORM="wayland")
        if self.kind == "kwin":
            e.update(KDE_FULL_SESSION="true", KDE_SESSION_VERSION="5")
        if self.kind in ("mutter", "gnome-shell"):
            e.update(XDG_SESSION_DESKTOP="gnome", DESKTOP_SESSION="gnome")
        e.update(self.extra)
        e.update(extra)
        return e

    def run(self, argv, timeout=30, **kw) -> subprocess.CompletedProcess:
        return subprocess.run(argv, env=self.env(), stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=timeout, **kw)

    def client(self, color="#ff00ff", title="SH-NESTED-CLIENT", app_id="steelhand-nested-client",
               fullscreen_at: tuple | None = None) -> "Client":
        """fullscreen_at=(x, y): make the window fullscreen (INSIDE the nested session) on the nested
        output whose logical top-left is (x, y); it then reports every button press ("btn": x, y
        surface-local logical px) and its geometry ("geom")."""
        argv = [sys.executable, os.path.abspath(__file__), "client", color, title, app_id]
        if fullscreen_at is not None:
            argv += ["--fs-at", "%d,%d" % tuple(fullscreen_at)]
        p = self._spawn(argv, self.env(), "client-" + app_id, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        c = Client(p)
        c.ready = c.expect("ready", 15)
        if fullscreen_at is not None:
            c.geom = c.expect("geom", 15)
        return c

    # -------------------------------------------------------------- outputs (wlroots kinds)
    def outputs(self) -> list[dict]:
        """The compositor's own report of its outputs (sway IPC; otherwise wlr-output-management via
        wlr-randr, whose 0.3 has no --json): [{"name", "x", "y" (logical), "mode": (w, h) px,
        "scale", "transform", "logical": (w, h)}]."""
        import re
        out = []
        if self.kind == "sway":
            r = self.run(["swaymsg", "-r", "-t", "get_outputs"])
            for o in json.loads(r.stdout):
                if not o.get("active", True):
                    continue
                m = o["current_mode"]
                out.append({"name": o["name"], "x": o["rect"]["x"], "y": o["rect"]["y"],
                            "mode": (m["width"], m["height"]), "scale": float(o["scale"]),
                            "transform": str(o.get("transform", "normal")),
                            "logical": (o["rect"]["width"], o["rect"]["height"])})
            return sorted(out, key=lambda o: o["name"])
        r = self.run(["wlr-randr"])
        if r.returncode != 0:
            raise RuntimeError("wlr-randr failed: %s" % r.stderr.decode(errors="replace"))
        cur = None
        for line in r.stdout.decode().splitlines():
            if line and not line[0].isspace():
                cur = {"name": line.split()[0], "x": 0, "y": 0, "mode": None, "scale": 1.0,
                       "transform": "normal", "enabled": True}
                out.append(cur)
                continue
            t = line.strip()
            if t.startswith("Enabled:"):
                cur["enabled"] = t.endswith("yes")
            elif t.startswith("Position:"):
                x, y = re.search(r"(-?\d+)\s*,\s*(-?\d+)", t).groups()
                cur["x"], cur["y"] = int(x), int(y)
            elif t.startswith("Scale:"):
                cur["scale"] = float(t.split(":", 1)[1])
            elif t.startswith("Transform:"):
                cur["transform"] = t.split(":", 1)[1].strip()
            elif "current" in t and re.match(r"\d+x\d+", t):
                cur["mode"] = tuple(int(v) for v in re.match(r"(\d+)x(\d+)", t).groups())
        out = [o for o in out if o.pop("enabled") and o["mode"]]
        for o in out:
            w, h = o["mode"]
            if o["transform"] in ("90", "270", "flipped-90", "flipped-270"):
                w, h = h, w
            # wlroots' effective resolution: int(mode / scale)
            o["logical"] = (int(w / o["scale"]), int(h / o["scale"]))
        return sorted(out, key=lambda o: o["name"])

    def _real_modes(self) -> dict:
        """{output: (w, h)}: the size each nested output really has right now (its window on the host),
        from wl_output / xdg-output inside the session, untransformed."""
        code = ("import sys, json; sys.path.insert(0, %r)\nfrom steelhand import _wl\n"
                "print(json.dumps(_wl.output_layout()))" % ROOT)
        r = subprocess.run([sys.executable, "-c", code], env=self.env(), capture_output=True, text=True, timeout=30)
        lay = json.loads(r.stdout)
        tr = {o["name"]: o["transform"] for o in self.outputs()}
        out = {}
        for o in lay:
            w, h = o["buffer"]
            if tr.get(o["name"]) in ("90", "270", "flipped-90", "flipped-270"):
                w, h = h, w
            out[o["name"]] = (w, h)
        return out

    def pin_modes(self) -> None:
        """Wayfire 0.8 keeps the mode it first configured (1280x720) as the output's 'current' mode
        although the host sized the window differently, and re-applies it on every output change
        (the output then no longer matches its window).  Pin the real size as a custom mode."""
        if self.kind == "wayfire":
            self.modes = self._real_modes()
            self.set_layout({n: {} for n in self.modes})

    def set_layout(self, cfg: dict, tries: int = 3) -> list[dict]:
        """Apply {output: {"pos": (x, y), "scale": s, "transform": t}} in ONE configuration
        (sway: one IPC command list; else one wlr-output-management apply) and verify it with
        outputs().  labwc 0.7.1 sometimes moves an output it was told to keep (e.g. stacking two
        outputs at (0,0) / (0,h) puts the first at (w,h)); a second identical apply fixes it, so the
        apply is repeated (at most `tries` times) until the compositor reports what was asked."""
        for _ in range(tries):
            if self.kind == "sway":
                cmds = []
                for n, c in cfg.items():
                    part = "output %s" % n
                    if "scale" in c:
                        part += " scale %s" % c["scale"]
                    if "transform" in c:
                        part += " transform %s" % c["transform"]
                    if "pos" in c:
                        part += " pos %d %d" % tuple(c["pos"])
                    cmds.append(part)
                r = self.run(["swaymsg", "--", "; ".join(cmds)])
                if r.returncode != 0:
                    raise RuntimeError("swaymsg %r failed: %s" % (cmds, (r.stdout + r.stderr).decode(errors="replace")))
            else:
                argv = ["wlr-randr"]
                for n, c in cfg.items():
                    argv += ["--output", n]
                    if self.kind == "wayfire" and getattr(self, "modes", None):
                        argv += ["--custom-mode", "%dx%d" % self.modes[n]]
                    if "pos" in c:
                        argv += ["--pos", "%d,%d" % tuple(c["pos"])]
                    if "scale" in c:
                        argv += ["--scale", str(c["scale"])]
                    if "transform" in c:
                        argv += ["--transform", c["transform"]]
                r = self.run(argv)
                if r.returncode != 0:
                    raise RuntimeError("%r failed: %s" % (argv, r.stderr.decode(errors="replace")))
            time.sleep(0.6)
            outs = self.outputs()
            ok = all((o["x"], o["y"]) == tuple(cfg[o["name"]].get("pos", (o["x"], o["y"])))
                     and abs(o["scale"] - float(cfg[o["name"]].get("scale", o["scale"]))) < 0.01
                     and o["transform"] == cfg[o["name"]].get("transform", o["transform"])
                     for o in outs if o["name"] in cfg)
            if ok:
                return outs
        return outs

    def vpointer(self, ops: list, timeout: float = 30) -> None:
        """Drive the NESTED compositor's pointer through zwlr_virtual_pointer_v1 (never the host):
        ops = [["move", ax, ay], ["click", ax, ay], ...] with ax, ay in the same 0..65535 absolute
        device range Steel Hand's uinput pointer reports (motion_absolute with extent 65536, which
        wlroots maps exactly like an absolute libinput device: onto the output-layout box)."""
        code = r'''
import json, struct, sys, time
sys.path.insert(0, %r)
from steelhand import _wl
w = _wl.Wl()
seat = w.bind("wl_seat", 1)
mgr = w.bind("zwlr_virtual_pointer_manager_v1", 1)
vp = w.new_id()
w.send(mgr, 0, struct.pack("<II", seat, vp))       # create_virtual_pointer(seat, id)
w.roundtrip(lambda *a: None)
def ms():
    return int(time.monotonic() * 1000) & 0xFFFFFFFF
for op in json.loads(sys.argv[1]):
    kind, ax, ay = op[0], int(op[1]), int(op[2])
    w.send(vp, 1, struct.pack("<IIIII", ms(), ax, ay, 65536, 65536))   # motion_absolute
    w.send(vp, 4)                                                       # frame
    w.roundtrip(lambda *a: None)
    time.sleep(0.08)
    if kind == "click":
        for st in (1, 0):
            w.send(vp, 2, struct.pack("<III", ms(), 0x110, st))         # button BTN_LEFT
            w.send(vp, 4)
            w.roundtrip(lambda *a: None)
            time.sleep(0.05)
        time.sleep(0.25)
w.send(vp, 8)                                                           # destroy
w.roundtrip(lambda *a: None)
w.close()
''' % ROOT
        r = subprocess.run([sys.executable, "-c", code, json.dumps(ops)], env=self.env(), capture_output=True,
                           text=True, timeout=timeout)
        if r.returncode != 0:
            raise RuntimeError("virtual pointer failed: %s" % r.stderr[-800:])

    def capture(self, path: str, timeout: float = 30) -> str:
        """Independent capture of the nested output with grim (wlroots / any wlr-screencopy compositor).
        A capture waits for the outputs' next frame: when the host stops sending frame callbacks to a
        nested output's window (hidden: another workspace, covered, minimised), it never completes."""
        r = self.run(["grim", path], timeout=timeout)
        if r.returncode != 0:
            raise RuntimeError("grim failed: %s" % r.stderr.decode(errors="replace").strip())
        return path


# ------------------------------------------------------------------ the nested window on the HOST
def host_x_size() -> tuple[int, int]:
    """Pixel size of the host's X screen (Xwayland), where the X11-nested mutter window lives."""
    import re
    out = subprocess.run(["xdpyinfo"], env=dict(os.environ), capture_output=True, text=True, timeout=10).stdout
    m = re.search(r"dimensions:\s+(\d+)x(\d+) pixels", out)
    if not m:
        raise RuntimeError("cannot read the host X screen size (DISPLAY=%r)" % os.environ.get("DISPLAY"))
    return int(m.group(1)), int(m.group(2))


def host_x_monitor(name: str) -> tuple[int, int] | None:
    """Pixel size, on the host's X screen (Xwayland), of the host monitor `name` (a wl_output
    name such as "eDP-1"; Xwayland's RandR monitors carry the same names), or None."""
    import re
    try:
        out = subprocess.run(["xrandr", "--listmonitors"], env=dict(os.environ), capture_output=True,
                             text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for ln in out.splitlines():
        m = re.match(r"\s*\d+:\s+\S+\s+(\d+)/\d+x(\d+)/\d+[+-]\d+[+-]\d+\s+(\S+)\s*$", ln)
        if m and m.group(3) == name:
            return int(m.group(1)), int(m.group(2))
    return None


def host_toplevels() -> dict:
    """{identifier: {"title", "app_id", "focused", "fullscreen", ...}} of the HOST desktop's toplevels
    (COSMIC: ext-foreign-toplevel-list + zcosmic_toplevel_info).  Must run with the host's env."""
    from steelhand import apps
    ww = apps._WlWindows()  # noqa: SLF001
    try:
        ww.load()
        if ww.mode != "cosmic":
            raise RuntimeError("host toplevel control needs COSMIC (mode %r)" % ww.mode)
        out = {}
        for h, d in ww.entries():
            out[ww.tl[h]["identifier"] or str(h)] = d
        return out
    finally:
        ww.close()


# zcosmic_toplevel_manager_v1 requests: destroy 0, close 1, activate 2, set_maximized 3,
# unset_maximized 4, set_minimized 5, unset_minimized 6, set_fullscreen 7 (toplevel, output|null),
# unset_fullscreen 8
_COSMIC_OPS = {"activate": 2, "fullscreen": 7, "unfullscreen": 8}


def host_request(identifier: str, what: str) -> None:
    """Ask the HOST compositor to activate / fullscreen / unfullscreen one of its toplevels."""
    import struct
    from steelhand import apps
    ww = apps._WlWindows()  # noqa: SLF001
    try:
        ww.load()
        h = next((h for h in ww.order if ww.tl[h]["identifier"] == identifier), None)
        if h is None or h not in ww.cos_of:
            raise RuntimeError("host toplevel %r not found" % identifier)
        mgr = ww.w.bind("zcosmic_toplevel_manager_v1", min(4, ww.w.version_of("zcosmic_toplevel_manager_v1")))
        op = _COSMIC_OPS[what]
        if what == "activate":
            seat = ww.w.bind("wl_seat", 1)
            ww.w.send(mgr, op, struct.pack("<II", ww.cos_of[h], seat))
        elif what == "fullscreen":
            ww.w.send(mgr, op, struct.pack("<II", ww.cos_of[h], 0))
        else:
            ww.w.send(mgr, op, struct.pack("<I", ww.cos_of[h]))
        ww.w.roundtrip(lambda *a: None)
    finally:
        ww.close()


def host_toplevel_outputs(identifier: str) -> list[str] | None:
    """Names (wl_output.name, e.g. "eDP-1") of the HOST outputs the host toplevel `identifier` is
    shown on (zcosmic_toplevel_handle_v1.output_enter / output_leave), or None if unknown."""
    import struct
    from steelhand import _wl, apps
    ww = apps._WlWindows()  # noqa: SLF001
    try:
        names: dict[int, str | None] = {}    # our wl_output object id -> its name
        for gname, iface, ver in list(ww.w.global_list):
            if iface == "wl_output" and ver >= 4:
                names[ww.w.bind_name(gname, "wl_output", 4)] = None
        on: dict[int, set] = {}              # cosmic handle id -> wl_output object ids
        plain = ww._on_ev  # noqa: SLF001

        def on_ev(oid, op, body):
            if oid in names:
                if op == 4:                  # wl_output.name (v4)
                    names[oid] = _wl.rstr(body, 0)[0]
            elif oid in ww.cos and op in (4, 5):   # zcosmic_toplevel_handle_v1.output_enter / _leave
                o = struct.unpack_from("<I", body, 0)[0]
                s = on.setdefault(oid, set())
                if op == 4:
                    s.add(o)
                else:
                    s.discard(o)
            else:
                plain(oid, op, body)
        ww._on_ev = on_ev  # noqa: SLF001
        ww.load()
        ww.w.roundtrip(on_ev)
        h = next((h for h in ww.order if ww.tl[h]["identifier"] == identifier), None)
        if h is None or h not in ww.cos_of:
            return None
        outs = sorted(names.get(o) or "" for o in on.get(ww.cos_of[h], ()))
        return outs if outs and all(outs) else None
    except Exception:  # noqa: BLE001
        return None
    finally:
        ww.close()


class HostWindow:
    """The nested compositor's window on the host desktop, found as the toplevel that appeared
    after the compositor started (never by title alone: the user may have look-alike windows)."""

    def __init__(self, before: dict, timeout: float = 10.0, title: str | None = None):
        """title: pick the new toplevel with exactly this title among several (a nested compositor
        with WLR_WL_OUTPUTS=2 opens one host window per output: "wlroots - WL-1", ...)."""
        end = time.monotonic() + timeout
        while True:
            new = {k: v for k, v in host_toplevels().items() if k not in before}
            if title is not None:
                new = {k: v for k, v in new.items() if v.get("title") == title}
            if len(new) == 1:
                self.ident, self.info = next(iter(new.items()))
                return
            if time.monotonic() > end:
                raise RuntimeError("cannot identify the nested compositor's host window (new: %r)" % new)
            time.sleep(0.2)

    def state(self) -> dict | None:
        return host_toplevels().get(self.ident)

    def ok_for_input(self) -> tuple[bool, str]:
        """(True, "") only while the nested compositor's host window is focused AND fullscreen."""
        st = self.state()
        if st is None:
            return False, "the nested compositor's host window is gone"
        if not st.get("focused"):
            try:
                who = [v.get("app_id") or "?" for v in host_toplevels().values() if v.get("focused")]
            except Exception:  # noqa: BLE001
                who = "?"
            return False, "host focus is elsewhere (nested window not focused on the host; focused: %s)" % (who,)
        if not st.get("fullscreen"):
            return False, "nested window is not fullscreen on the host"
        return True, ""

    def fullscreen(self, on: bool = True, timeout: float = 5.0) -> dict:
        host_request(self.ident, "fullscreen" if on else "unfullscreen")
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            st = self.state()
            if st and bool(st.get("fullscreen")) == on:
                return st
            time.sleep(0.1)
        raise RuntimeError("host did not %sfullscreen the nested window" % ("" if on else "un"))

    def activate(self):
        host_request(self.ident, "activate")


class Client:
    """The GTK test client process (JSON lines on stdout, commands on stdin)."""

    def __init__(self, p):
        self.p = p
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.p.stdout:
            try:
                self.q.put(json.loads(line))
            except ValueError:
                pass
        self.q.put(None)

    def expect(self, kind, timeout=10.0) -> dict:
        end = time.monotonic() + timeout
        while True:
            m = self.q.get(timeout=max(0.01, end - time.monotonic()))
            if m is None:
                raise RuntimeError("test client exited")
            if m.get("t") == kind:
                return m

    def latest(self, kind, settle=0.3):
        """The newest queued message of this kind (waits `settle` s for more); others are dropped."""
        last = None
        end = time.monotonic() + settle
        while True:
            try:
                m = self.q.get(timeout=max(0.01, end - time.monotonic()))
            except queue.Empty:
                return last
            if m is None:
                return last
            if m.get("t") == kind:
                last = m

    def cmd(self, obj):
        self.p.stdin.write((json.dumps(obj) + "\n").encode())
        self.p.stdin.flush()

    def set_clipboard(self, text: str) -> dict:
        self.cmd({"t": "set", "text": text})
        return self.expect("set")

    def get_clipboard(self) -> str | None:
        self.cmd({"t": "get"})
        return self.expect("clip").get("text")

    def close(self):
        try:
            self.cmd({"t": "quit"})
            self.p.wait(3)
        except Exception:  # noqa: BLE001
            self.p.kill()


# ------------------------------------------------------------------ the GTK client itself
def _client_main(color, title, app_id, fs_at=None):
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk, GLib, Gtk

    GLib.set_prgname(app_id)
    out = sys.stdout

    def emit(**kw):
        out.write(json.dumps(kw) + "\n")
        out.flush()

    css = Gtk.CssProvider()
    css.load_from_data(("window, window * { background: %s; }" % color).encode())
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css, 800)
    w = Gtk.Window(title=title)
    w.set_default_size(640, 420)
    w.connect("destroy", lambda *_: Gtk.main_quit())
    cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
    state = {"ready": False}

    def on_focus(*_a):
        emit(t="focus", active=w.is_active())

    w.connect("notify::is-active", on_focus)

    def on_map(*_a):
        if not state["ready"]:
            state["ready"] = True
            GLib.timeout_add(300, lambda: emit(t="ready", active=w.is_active(),
                                               size=list(w.get_size()), scale=w.get_scale_factor()) and False)

    w.connect("map-event", on_map)
    if fs_at is not None:
        disp = Gdk.Display.get_default()
        idx = None
        mons = []
        for i in range(disp.get_n_monitors()):
            g = disp.get_monitor(i).get_geometry()
            mons.append([g.x, g.y, g.width, g.height])
            if (g.x, g.y) == tuple(fs_at):
                idx = i
        if idx is None:
            emit(t="error", error="no monitor at %r (GDK: %r)" % (fs_at, mons))
            return 3
        w.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)

        def on_btn(_w, ev):
            if ev.type == Gdk.EventType.BUTTON_PRESS:
                emit(t="btn", x=ev.x, y=ev.y, button=ev.button)
            return False
        w.connect("button-press-event", on_btn)
        state["fs"] = False

        def on_state(_w, ev):
            if ev.new_window_state & Gdk.WindowState.FULLSCREEN and not state["fs"]:
                state["fs"] = True

                def report():
                    a = w.get_allocation()
                    emit(t="geom", monitor=mons[idx], size=[a.width, a.height], scale=w.get_scale_factor())
                    return False
                GLib.timeout_add(500, report)
                w.connect("size-allocate", lambda *_a: GLib.idle_add(report) and None)
            return False
        w.connect("window-state-event", on_state)
        w.fullscreen_on_monitor(w.get_screen(), idx)
    w.show_all()

    def on_line(ch, _cond):
        line = ch.readline()
        if not line:
            if stdin_is_pipe:
                Gtk.main_quit()
            return False
        try:
            m = json.loads(line)
        except ValueError:
            return True
        if m.get("t") == "set":
            cb.set_text(m["text"], -1)
            cb.store()
            emit(t="set", active=w.is_active())
        elif m.get("t") == "get":
            cb.request_text(lambda _c, txt: emit(t="clip", text=txt))
        elif m.get("t") == "quit":
            Gtk.main_quit()
        return True

    import stat
    try:
        stdin_is_pipe = stat.S_ISFIFO(os.fstat(0).st_mode)
    except OSError:
        stdin_is_pipe = False
    if stdin_is_pipe:  # launched by a test; via a .desktop file (gio) stdin is /dev/null
        ch = GLib.IOChannel.unix_new(sys.stdin.fileno())
        GLib.io_add_watch(ch, GLib.IO_IN | GLib.IO_HUP, on_line)
    GLib.timeout_add_seconds(int(os.environ.get("NESTED_CLIENT_TIMEOUT", "600")),
                             lambda: Gtk.main_quit() or False)  # safety net
    Gtk.main()
    return 0


def _probe():
    res = {}
    for k in KINDS:
        try:
            with Nested(k) as n:
                c = n.client()
                res[k] = {"ok": True, "socket": n.socket, "client": "ready"}
                c.close()
        except Exception as e:  # noqa: BLE001
            res[k] = {"ok": False, "error": str(e)}
    print(json.dumps(res, indent=1))


def main(argv):
    if len(argv) >= 5 and argv[1] == "client":
        fs = None
        if "--fs-at" in argv:
            fs = tuple(int(v) for v in argv[argv.index("--fs-at") + 1].split(","))
        return _client_main(argv[2], argv[3], argv[4], fs)
    if len(argv) >= 2 and argv[1] == "probe":
        _probe()
        return 0
    if len(argv) >= 3 and argv[1] == "shell":
        with Nested(argv[2]) as n:
            print(json.dumps({k: v for k, v in n.env().items() if k not in os.environ or os.environ[k] != v},
                             indent=1), flush=True)
            try:
                signal.pause()
            except KeyboardInterrupt:
                pass
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
