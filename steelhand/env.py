"""Environment detection for Steel Hand (pure stdlib, never raises, never prints).

* session_type()   -> "wayland" | "x11" | "tty"
* desktop()        -> "cosmic" | "gnome" | "kde" | "wlroots" | "xfce" | "cinnamon" | "mate" | "lxqt" | "unknown"
* compositor()     -> finer name for wlroots-style compositors ("sway", "hyprland", ...) or the family name
* which(binary)    -> path or None (cached)
* sandbox()        -> "flatpak" | "snap" | None
* describe()       -> dict for diagnostics
* monitors()       -> [{"name","x","y","width","height","scale","primary","source"}]  ([] if unknown)

Overrides (mainly for tests): STEELHAND_SESSION_TYPE=wayland|x11|tty,
STEELHAND_DESKTOP=<family>.  Call reset() after changing environment variables
or PATH inside a process (the binary lookup is cached).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import struct
import subprocess
import threading

_which_cache: dict[str, str | None] = {}

_WLROOTS = ("sway", "hyprland", "river", "labwc", "wayfire", "niri", "dwl", "mango", "miracle", "swayfx", "scroll")
_FAMILIES = ("cosmic", "gnome", "kde", "wlroots", "xfce", "cinnamon", "mate", "lxqt", "unknown")


def reset() -> None:
    """Drop the cached binary lookups."""
    _which_cache.clear()


# --------------------------------------------------------------------------- binaries
def which(name: str) -> str | None:
    if name not in _which_cache:
        try:
            _which_cache[name] = shutil.which(name)
        except Exception:  # noqa: BLE001
            _which_cache[name] = None
    return _which_cache[name]


_HELPERS = ("cosmic-randr", "wlr-randr", "xrandr", "kscreen-doctor", "grim", "spectacle", "gnome-screenshot",
            "cosmic-screenshot", "scrot", "maim", "import", "xfce4-screenshooter", "wl-copy", "wl-paste",
            "xclip", "xsel", "gio", "xdg-open", "flatpak-spawn")


def helpers() -> dict[str, str]:
    return {h: p for h in _HELPERS if (p := which(h))}


# --------------------------------------------------------------------------- session
def config_dir() -> str:
    """Steel Hand's config directory: $XDG_CONFIG_HOME/steel-hand when XDG_CONFIG_HOME is an
    absolute path (the XDG spec ignores relative ones), else ~/.config/steel-hand.  Holds the
    kill-switch file STOP and calibration.json."""
    x = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = x if x and os.path.isabs(x) else os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "steel-hand")


def default_stop_file() -> str:
    """The kill-switch file: STEELHAND_STOP_FILE if set, else <config_dir()>/STOP."""
    v = os.environ.get("STEELHAND_STOP_FILE", "").strip()
    if v:
        return os.path.abspath(os.path.expanduser(v))
    return os.path.join(config_dir(), "STOP")


def runtime_dir() -> str:
    rd = os.environ.get("XDG_RUNTIME_DIR")
    if rd and os.path.isdir(rd):
        return rd
    return "%s/%d" % (_RUN_USER, os.getuid())


def wayland_socket() -> str | None:
    """Path of the Wayland socket this process would connect to, or None.  Without WAYLAND_DISPLAY
    only a live socket of ours counts (a compositor that crashed can leave its socket file behind)."""
    disp = os.environ.get("WAYLAND_DISPLAY")
    rd = runtime_dir()
    if disp:  # explicit: never silently pick another one
        p = disp if os.path.isabs(disp) else os.path.join(rd, disp)
        return p if os.path.exists(p) else None
    for n in ("wayland-0", "wayland-1"):
        p = os.path.join(rd, n)
        if os.path.exists(p) and _live_socket(p, os.getuid()):
            return p
    return None


_X11_DIR = "/tmp/.X11-unix"
_X11_LOCK = "/tmp/.X%d-lock"


def _proc_env_var(pid: int, name: str) -> str | None:
    """Value of `name` in /proc/PID/environ (None when unset); raises OSError if unreadable."""
    with open("/proc/%d/environ" % pid, "rb") as f:
        for item in f.read().split(b"\0"):
            k, sep, v = item.partition(b"=")
            if sep and k.decode("utf-8", "replace") == name:
                return v.decode("utf-8", "replace")
    return None


def _uid_of(path: str) -> int:
    return os.stat(path).st_uid


def _x11_socket_listening(n: int) -> bool:
    """Something accepts connections on /tmp/.X11-unix/X<n> (connect only; nothing is sent)."""
    import socket
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(0.5)
        s.connect(os.path.join(_X11_DIR, "X%d" % n))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _dm_x11_server_of_our_session(n: int) -> bool:
    """A display manager's X server (socket and lock owned by root: LightDM, SDDM or legacy GDM on
    X11 run Xorg as root, seen with LightDM on Fedora 45 Xfce): ours only while it is alive and
    logind says a local X11 login session of OUR uid runs on :n.  The greeter's server (logind
    session of the display manager's user) and another user's session never qualify.
    Alive: the lock names a live process; SDDM's Xorg (-displayfd, seen on Debian 12 Plasma)
    leaves no lock file at all, so without one the socket must accept a connection."""
    try:
        if _uid_of(_X11_LOCK % n) != 0:
            return False
        with open(_X11_LOCK % n) as f:
            pid = int(f.read().strip() or "0")
        if pid <= 0 or not os.path.exists("%s/%d" % (_PROC, pid)):
            return False                        # stale lock: the server is gone
    except FileNotFoundError:
        if not _x11_socket_listening(n):
            return False                        # no lock and nobody listening: the server is gone
    except (OSError, ValueError):
        return False
    me = str(os.getuid())
    base = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"}
    for sid in _loginctl(["show-user", me, "-p", "Sessions"], base).get("Sessions", "").split():
        st = _loginctl(["show-session", sid, "-p", "User", "-p", "Type", "-p", "Display", "-p", "Remote",
                        "-p", "State"], base)
        if (st.get("User") == me and st.get("Type") == "x11" and st.get("Remote") != "yes"
                and st.get("State") in ("active", "online")
                and re.fullmatch(r":%d(?:\.\d+)?" % n, st.get("Display", ""))):
            return True
    return False


def _x11_server_is_ours(n: int) -> bool:
    """True if X display :n is one this process may adopt when DISPLAY is unset (see x11_display)."""
    me = os.getuid()
    try:
        owner = _uid_of(os.path.join(_X11_DIR, "X%d" % n))
        if owner != me:
            # root's: a display manager's server, ours only for our own login session; any other
            # user's server (e.g. the greeter's :0) never
            return owner == 0 and me != 0 and _dm_x11_server_of_our_session(n)
        try:
            lock_uid = _uid_of(_X11_LOCK % n)
        except FileNotFoundError:
            lock_uid = None
        if lock_uid is None:
            # GDM's rootless Xorg (-displayfd; Ubuntu 24.04 "GNOME on Xorg") writes no lock file:
            # the server is the process of ours that accepts on the socket (SO_PEERCRED)
            pid = _socket_peer(os.path.join(_X11_DIR, "X%d" % n), me) or 0
        else:
            if lock_uid != me:
                return False
            with open(_X11_LOCK % n) as f:
                pid = int(f.read().strip() or "0")
        if pid <= 0 or _uid_of("/proc/%d" % pid) != me:
            return False                        # stale lock (server gone) or not our process
        theirs = _proc_env_var(pid, "XDG_RUNTIME_DIR")
    except (OSError, ValueError):
        return False
    if theirs is None:
        return True                             # a server started without a runtime dir: owner check only
    try:
        return os.path.realpath(theirs) == os.path.realpath(runtime_dir())
    except OSError:
        return False


def x11_display() -> str | None:
    """DISPLAY value to use for Xlib: $DISPLAY verbatim when set, else a probed local server.

    Probing rule (only when DISPLAY is unset, e.g. a service started with a stripped environment):
    a socket /tmp/.X11-unix/X<n> is adopted only if
      1. the socket and /tmp/.X<n>-lock are owned by our uid -- never another user's server such
         as the login greeter's :0 (connecting there is wrong even when its access control lets us);
         or both are root's (a display manager's Xorg, e.g. LightDM) and logind says a local X11
         login session of ours runs on :n (_dm_x11_server_of_our_session; rules 2-3 do not apply);
      2. the lock names a live process of ours (the X server, or the Wayland compositor that
         created the socket for on-demand XWayland: cosmic-comp, mutter, wlroots, KWin all write
         their own pid) -- a stale lock means the server is gone;
      3. that process runs with the same XDG_RUNTIME_DIR as we do (when it has one).  The runtime
         dir identifies the session: a real session's compositor, its XWayland and the apps
         under it all share /run/user/UID, so our own XWayland is found as before.  A session
         with its own runtime dir (e.g. a nested compositor with a scratch XDG_RUNTIME_DIR, as
         in the live tests) does not adopt the outer session's display: apps would open on the
         wrong screen and the X clipboard / X11 capture would be the wrong session's.
         Limit: two logins of the same user share /run/user/UID and cannot be told apart.
    Lowest matching display number wins.  None if nothing qualifies.
    """
    d = os.environ.get("DISPLAY")
    if d:
        return d
    try:
        nums = sorted(int(n[1:]) for n in os.listdir(_X11_DIR) if re.fullmatch(r"X\d+", n))
    except OSError:
        return None
    for n in nums:
        if _x11_server_is_ours(n):
            return ":%d" % n
    return None


def session_type() -> str:
    try:
        o = (os.environ.get("STEELHAND_SESSION_TYPE") or "").strip().lower()
        if o in ("wayland", "x11", "tty"):
            return o
        t = (os.environ.get("XDG_SESSION_TYPE") or "").strip().lower()
        if t == "wayland":
            return "wayland"
        if t == "x11":
            return "x11"
        if os.environ.get("WAYLAND_DISPLAY") or (not t and wayland_socket()):
            return "wayland"
        if os.environ.get("DISPLAY"):
            return "x11"
        if t == "tty" or not t:
            return "x11" if x11_display() else "tty"
        return "tty"
    except Exception:  # noqa: BLE001
        return "tty"


def _tokens() -> list[str]:
    out: list[str] = []
    for var in ("XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP", "DESKTOP_SESSION"):
        for t in re.split(r"[:;]", os.environ.get(var, "")):
            t = t.strip().lower()
            if t:
                out.append(t)
    return out


def compositor() -> str:
    """Lower-case name of the shell/compositor family member ("sway", "hyprland", "cosmic", ...)."""
    try:
        o = (os.environ.get("STEELHAND_DESKTOP") or "").strip().lower()
        if o:
            return o
        toks = _tokens()
        for t in toks:
            if t in _WLROOTS:
                return t
        if os.environ.get("SWAYSOCK"):
            return "sway"
        if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
            return "hyprland"
        if os.environ.get("NIRI_SOCKET"):
            return "niri"
        return desktop()
    except Exception:  # noqa: BLE001
        return "unknown"


def _family_of(toks: list[str]) -> str | None:
    joined = " ".join(toks)
    if "budgie" in joined or "pantheon" in joined or "deepin" in joined:
        return "unknown"  # shells with their own WM; generic paths apply
    for t in toks:
        if t == "cosmic":
            return "cosmic"
        if t in ("kde", "plasma", "plasmawayland", "plasmax11") or t.startswith("kde"):
            return "kde"
        if t in ("x-cinnamon", "cinnamon"):
            return "cinnamon"
        if t in ("xfce", "xubuntu", "xfce-session"):
            return "xfce"
        if t == "mate":
            return "mate"
        if t == "lxqt":
            return "lxqt"
        if t in _WLROOTS:
            return "wlroots"
    for t in toks:
        if "gnome" in t or t in ("unity", "ubuntu"):
            return "gnome"
    return None


def desktop() -> str:
    try:
        o = (os.environ.get("STEELHAND_DESKTOP") or "").strip().lower()
        if o in _FAMILIES:
            return o
        if o in _WLROOTS:
            return "wlroots"
        for var in ("XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP", "DESKTOP_SESSION"):
            toks = [t.strip().lower() for t in re.split(r"[:;]", os.environ.get(var, "")) if t.strip()]
            fam = _family_of(toks)
            if fam:
                return fam
        if os.environ.get("SWAYSOCK") or os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or os.environ.get("NIRI_SOCKET"):
            return "wlroots"
        if os.environ.get("KDE_FULL_SESSION") or os.environ.get("KDE_SESSION_VERSION"):
            return "kde"
        if os.environ.get("GNOME_DESKTOP_SESSION_ID"):
            return "gnome"
        return "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def sandbox() -> str | None:
    try:
        if os.path.exists("/.flatpak-info") or os.environ.get("FLATPAK_ID"):
            return "flatpak"
        if os.environ.get("SNAP") and os.environ.get("SNAP_NAME"):
            return "snap"
    except Exception:  # noqa: BLE001
        pass
    return None


def describe() -> dict:
    try:
        return {
            "session_type": session_type(),
            "desktop": desktop(),
            "compositor": compositor(),
            "xdg_current_desktop": os.environ.get("XDG_CURRENT_DESKTOP", ""),
            "wayland_socket": wayland_socket(),
            "x11_display": x11_display(),
            "sandbox": sandbox(),
            "session_env": _recovery_summary(),
            "helpers": helpers(),
        }
    except Exception as e:  # noqa: BLE001
        return {"error": "%s: %s" % (type(e).__name__, e)}


# --------------------------------------------------------------------------- session env recovery
# Some MCP clients start servers with a stripped environment.  Claude Desktop on Linux passes only
# HOME USER LOGNAME SHELL TERM PATH (+ whatever the server config adds): no XDG_RUNTIME_DIR,
# DBUS_SESSION_BUS_ADDRESS, WAYLAND_DISPLAY, DISPLAY, XDG_CURRENT_DESKTOP, XDG_SESSION_TYPE.  Then
# the portal cannot be reached (D-Bus autolaunch needs X11), the desktop is "unknown" and nothing
# works.  recover_session_env() (called once at startup, before anything reads the environment)
# fills in ONLY the variables that are unset, from the user's own graphical session.  Every child
# (capture tools, wl-clipboard, launched apps, the indicator and clipboard helpers) inherits them
# through os.environ.

_PROC = "/proc"
_RUN_USER = "/run/user"
_NO_AUDIT_SESSION = "4294967295"

# Adopted from an accepted source when unset here.  Display, desktop identity, sockets, the
# locations launched apps need (XDG_DATA_DIRS, input methods) and the locale.  Deliberately NOT:
# GDK_BACKEND / QT_QPA_PLATFORM (per-app overrides), XDG_CONFIG_HOME (would move the kill-switch
# file), anything client-specific (tokens, CLAUDE_*, ...).
_LOCALE_VARS = ("LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "LC_NUMERIC", "LC_TIME", "LC_COLLATE",
                "LC_MONETARY", "LC_PAPER", "LC_NAME", "LC_ADDRESS", "LC_TELEPHONE", "LC_MEASUREMENT",
                "LC_IDENTIFICATION")
_DESKTOP_VARS = ("XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP", "DESKTOP_SESSION")
_SESSION_VARS = ("WAYLAND_DISPLAY", "DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "XDG_SESSION_TYPE",
                 *_DESKTOP_VARS, "XDG_SESSION_ID", "XDG_SEAT", "XDG_VTNR",
                 "SWAYSOCK", "I3SOCK", "HYPRLAND_INSTANCE_SIGNATURE", "NIRI_SOCKET",
                 "KDE_FULL_SESSION", "KDE_SESSION_VERSION", "GNOME_DESKTOP_SESSION_ID",
                 "XDG_DATA_DIRS", "XDG_CONFIG_DIRS", "GTK_MODULES", "GTK_IM_MODULE", "QT_IM_MODULE",
                 "XMODIFIERS", "CLUTTER_IM_MODULE", "SDL_IM_MODULE", "QT_QPA_PLATFORMTHEME", "QT_ACCESSIBILITY",
                 "SSH_AUTH_SOCK", *_LOCALE_VARS)
_PATH_VARS = ("XAUTHORITY", "SWAYSOCK", "I3SOCK", "NIRI_SOCKET", "SSH_AUTH_SOCK")
_SOURCES = ("ancestor", "session", "systemd", "loginctl")
_PY_COERCED = ("C.UTF-8", "C.utf8", "UTF-8")   # what PEP 538 puts in LC_CTYPE when no locale is set

_recovery: dict = {"ran": False, "note": "not run"}


def recovery_info() -> dict:
    """What recover_session_env() did: {"ran", "recovered": {VAR: source}, "rejected": [...], ...}."""
    return dict(_recovery)


def _recovery_summary() -> dict:
    r = recovery_info()
    if not r.get("ran"):
        return {"recovered": [], "note": r.get("note") or r.get("error", "")}
    return {"recovered": sorted(r.get("recovered") or {}), "source": r.get("source")}


def _read_text(path: str) -> str | None:
    try:
        with open(path, "rb") as f:
            return f.read().decode("utf-8", "replace")
    except OSError:
        return None


def _proc_status(pid) -> dict | None:
    """{"uid": real uid, "ppid": int, "name": comm} from /proc/PID/status, or None."""
    t = _read_text("%s/%s/status" % (_PROC, pid))
    if t is None:
        return None
    d: dict = {}
    for line in t.splitlines():
        k, _, v = line.partition(":")
        if k == "Uid":
            d["uid"] = int(v.split()[0])
        elif k == "PPid":
            d["ppid"] = int(v.strip())
        elif k == "Name":
            d["name"] = v.strip()
    return d if "uid" in d else None


def _proc_environ(pid) -> dict | None:
    try:
        with open("%s/%s/environ" % (_PROC, pid), "rb") as f:
            raw = f.read()
    except OSError:
        return None
    d = {}
    for item in raw.split(b"\0"):
        k, sep, v = item.partition(b"=")
        if sep and k and re.fullmatch(rb"[A-Za-z_][A-Za-z0-9_]*", k):
            d[k.decode()] = v.decode("utf-8", "replace")
    return d


def _proc_start(pid) -> int:
    t = _read_text("%s/%s/stat" % (_PROC, pid)) or ""
    try:
        return int(t.rsplit(")", 1)[1].split()[19])
    except (IndexError, ValueError):
        return 1 << 62


def _cmd(argv: list[str], env: dict, timeout: float = 3.0) -> str | None:
    """stdout of argv (None on any failure), with a minimal environment and a short timeout."""
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=timeout, env=env, text=True, errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


def _owned_dir(path: str | None, uid: int) -> bool:
    try:
        return bool(path) and os.path.isabs(path) and os.path.isdir(path) and _uid_of(path) == uid
    except OSError:
        return False


def _live_socket(path: str, uid: int) -> bool:
    """path is a unix socket owned by uid that accepts a connection (a live server, not a stale file)."""
    import socket
    import stat as _st
    try:
        if not _st.S_ISSOCK(os.stat(path).st_mode) or _uid_of(path) != uid:
            return False
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(0.5)
            s.connect(path)
            return True
        finally:
            s.close()
    except OSError:
        return False


def _same_dir(a: str | None, b: str | None) -> bool:
    try:
        return bool(a and b) and os.path.realpath(a) == os.path.realpath(b)
    except OSError:
        return False


def _check_source(src: dict, rd: str | None, uid: int, trusted: bool) -> tuple[dict | None, str]:
    """Validate one candidate environment -> (adoptable whitelisted vars, "") or (None, why).

    A source is accepted only if it names a display that is live and ours: a WAYLAND_DISPLAY
    socket owned by us that accepts connections (in OUR runtime dir: a source with another
    runtime dir is another session, e.g. a nested compositor), or, for an X11-only source, a
    DISPLAY that passes the x11_display() ownership rule.  `trusted` (our own ancestor chain)
    also allows a remote DISPLAY such as an ssh-forwarded localhost:10.0.  Display variables
    that are already set here must agree with the source."""
    srd = src.get("XDG_RUNTIME_DIR")
    if srd and rd and not _same_dir(srd, rd):
        return None, "runtime dir %s is not ours (%s)" % (srd, rd)
    for k in ("WAYLAND_DISPLAY", "DISPLAY"):
        if os.environ.get(k) and src.get(k) and src[k] != os.environ[k]:
            return None, "%s=%s disagrees with ours (%s)" % (k, src[k], os.environ[k])
    out = {k: src[k] for k in _SESSION_VARS if src.get(k)}
    wd = out.get("WAYLAND_DISPLAY")
    if wd:
        p = wd if os.path.isabs(wd) else (os.path.join(rd, wd) if rd else None)
        if not p or not _live_socket(p, uid):
            return None, "WAYLAND_DISPLAY=%s is not a live socket of ours" % wd
    d = out.get("DISPLAY")
    if d:
        m = re.fullmatch(r"(?:unix)?:(\d+)(?:\.\d+)?", d)
        if not (_x11_server_is_ours(int(m.group(1))) if m else trusted):
            out.pop("DISPLAY")
            out.pop("XAUTHORITY", None)
            if not wd:
                return None, "DISPLAY=%s is not an X server of ours" % d
    if not wd and not out.get("DISPLAY"):
        return None, "no WAYLAND_DISPLAY/DISPLAY"
    if out.get("XDG_SESSION_TYPE") == "wayland" and not wd and not os.environ.get("WAYLAND_DISPLAY"):
        out.pop("XDG_SESSION_TYPE")
    for k in _PATH_VARS:
        if k in out and not os.path.exists(out[k]):
            out.pop(k)
    b = out.get("DBUS_SESSION_BUS_ADDRESS")
    if b:
        m = re.match(r"unix:path=([^,;]+)", b)
        if (m and not os.path.exists(m.group(1))) or (not m and not trusted):
            out.pop("DBUS_SESSION_BUS_ADDRESS")
    return out, ""


def _ancestors(uid: int):
    """(pid, name, environ) of our ancestors that carry WAYLAND_DISPLAY or DISPLAY, nearest first.
    The walk stops at the first process of another uid (never adopt another user's session)."""
    pid = os.getppid()
    for _ in range(64):
        if pid <= 1:
            return
        st = _proc_status(pid)
        if st is None or st["uid"] != uid:
            return
        e = _proc_environ(pid)
        if e and (e.get("WAYLAND_DISPLAY") or e.get("DISPLAY")):
            yield pid, st.get("name", "?"), e
        pid = st.get("ppid", 0)


def _session_processes(sid: str, uid: int, rd: str | None):
    """Environments of our processes in login (audit) session `sid`, best candidate first: the
    (WAYLAND_DISPLAY, DISPLAY, runtime dir, desktop) combination most processes share, and within
    it the oldest process."""
    groups: dict = {}
    me = os.getpid()
    try:
        pids = [n for n in os.listdir(_PROC) if n.isdigit()]
    except OSError:
        return []
    for pid in pids:
        if int(pid) == me:
            continue
        if (_read_text("%s/%s/sessionid" % (_PROC, pid)) or "").strip() != sid:
            continue
        st = _proc_status(pid)
        if st is None or st["uid"] != uid:
            continue
        e = _proc_environ(pid)
        if not e or not (e.get("WAYLAND_DISPLAY") or e.get("DISPLAY")):
            continue
        if rd and e.get("XDG_RUNTIME_DIR") and not _same_dir(e["XDG_RUNTIME_DIR"], rd):
            continue
        key = tuple(e.get(k, "") for k in ("WAYLAND_DISPLAY", "DISPLAY", "XDG_RUNTIME_DIR", "XDG_CURRENT_DESKTOP"))
        groups.setdefault(key, []).append((_proc_start(pid), int(pid), st.get("name", "?"), e))
    out = []
    for members in sorted(groups.values(), key=len, reverse=True):
        members.sort()
        out.append(members[0][1:] + (len(members),))
    return out


def _systemd_env(base: dict) -> dict | None:
    """`systemctl --user show-environment` (the user manager's environment, which the session
    startup imports WAYLAND_DISPLAY & co into) as a dict, or None."""
    out = _cmd(["systemctl", "--user", "--no-pager", "-o", "json", "show-environment"], base)
    if out:
        try:
            d = json.loads(out)
            if isinstance(d, dict):
                return {str(k): str(v) for k, v in d.items()}
        except ValueError:
            pass
    out = _cmd(["systemctl", "--user", "--no-pager", "show-environment"], base)
    if out is None:
        return None
    d = {}
    for line in out.splitlines():
        k, sep, v = line.partition("=")
        if sep and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k) and not v.startswith("$'"):
            d[k] = v
    return d


def _loginctl(args: list[str], base: dict) -> dict:
    out = _cmd(["loginctl", "--no-pager"] + args, base) or ""
    d = {}
    for line in out.splitlines():
        k, sep, v = line.partition("=")
        if sep:
            d[k.strip()] = v.strip()
    return d


def _target_session(uid: int, base: dict) -> tuple[dict | None, str]:
    """The login session to recover: our own (audit session id, inherited from the login through
    every fork) when it is a graphical session of ours, else the user's primary graphical session
    (logind's "Display" of the user).  -> (properties, how it was chosen)."""
    props = ["-p", "Id", "-p", "User", "-p", "Type", "-p", "Desktop", "-p", "Display", "-p", "Remote",
             "-p", "Active", "-p", "State", "-p", "Seat"]
    own = (_read_text("%s/self/sessionid" % _PROC) or "").strip()
    if own.isdigit() and own != _NO_AUDIT_SESSION:
        s = _loginctl(["show-session", own] + props, base)
        if s.get("User") == str(uid) and s.get("Type") in ("wayland", "x11"):
            return s, "our login session %s" % own
    disp = _loginctl(["show-user", str(uid), "-p", "Display"], base).get("Display", "")
    if disp:
        s = _loginctl(["show-session", disp] + props, base)
        if s.get("User") == str(uid) and s.get("Type") in ("wayland", "x11"):
            return s, "the user's graphical session %s" % disp
    # logind's "Display" is the user's FIRST session; when that one is an ssh / service login, a
    # compositor started later on a VT (river, sway, Hyprland, niri from the console: libseat makes
    # that session Type=wayland) is not it.  Take a local graphical session of ours, active first.
    found = []
    for sid in _loginctl(["show-user", str(uid), "-p", "Sessions"], base).get("Sessions", "").split():
        if sid == disp:
            continue
        s = _loginctl(["show-session", sid] + props, base)
        if s.get("User") == str(uid) and s.get("Type") in ("wayland", "x11") and s.get("Remote") != "yes" \
                and s.get("State") in ("active", "online", ""):
            found.append(s)
    if found:
        found.sort(key=lambda s: s.get("Active") != "yes")
        return found[0], "the user's local graphical session %s" % found[0].get("Id")
    # `startx` (i3, Openbox, ...) from a console login: logind keeps that session Type=tty; take the
    # active seat session (its processes / sockets are still validated by the sources)
    for sid in _loginctl(["show-user", str(uid), "-p", "Sessions"], base).get("Sessions", "").split():
        s = _loginctl(["show-session", sid] + props, base)
        if s.get("User") == str(uid) and s.get("Seat") and s.get("Remote") != "yes" and s.get("Active") == "yes":
            return s, "the user's active seat session %s (Type=%s)" % (sid, s.get("Type") or "?")
    return None, "no graphical login session of uid %d" % uid


def _manager_session(uid: int, base: dict) -> str | None:
    """Id of the user's systemd user-manager session (logind Class=manager), or None.  GNOME and
    Plasma start their session services from `systemd --user`, so those processes carry this
    audit session id, not the graphical login session's."""
    for sid in _loginctl(["show-user", str(uid), "-p", "Sessions"], base).get("Sessions", "").split():
        st = _loginctl(["show-session", sid, "-p", "Class", "-p", "User"], base)
        if st.get("Class") in ("manager", "manager-early") and st.get("User") == str(uid):
            return sid
    # systemd < 256 (Debian 12: 252) registers no Class=manager session, but `systemd --user` still
    # has an audit session of its own that everything it starts inherits (Plasma 5.27's kwin_wayland
    # and plasmashell; the login session holds only startplasma-wayland, without a display)
    return _user_manager_audit_session(uid)


def _user_manager_audit_session(uid: int) -> str | None:
    """Audit session id of our `systemd --user` process, or None."""
    try:
        pids = [n for n in os.listdir(_PROC) if n.isdigit()]
    except OSError:
        return None
    for pid in pids:
        st = _proc_status(pid)
        if st is None or st["uid"] != uid or st.get("name") != "systemd":
            continue
        argv = (_read_text("%s/%s/cmdline" % (_PROC, pid)) or "").split("\0")
        if "--user" not in argv:
            continue
        sid = (_read_text("%s/%s/sessionid" % (_PROC, pid)) or "").strip()
        if sid.isdigit() and sid != "4294967295":        # (unset)
            return sid
    return None


def _socket_peer(path: str, uid: int) -> int | None:
    """PID of the (same-uid) server process listening on unix socket `path`, via SO_PEERCRED."""
    import socket
    import struct
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(0.5)
            s.connect(path)
            pid, puid, _gid = struct.unpack("3i", s.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        finally:
            s.close()
    except OSError:
        return None
    return pid if pid > 0 and puid == uid else None


def _live_wayland_sockets(rd: str | None, uid: int) -> list[str]:
    if not rd:
        return []
    try:
        names = sorted(n for n in os.listdir(rd) if re.fullmatch(r"wayland-\d+", n))
    except OSError:
        return []
    names.sort(key=lambda n: int(n.split("-")[1]))
    return [n for n in names if _live_socket(os.path.join(rd, n), uid)]


def _needs_recovery() -> bool:
    e = os.environ
    return (not e.get("XDG_RUNTIME_DIR") or not e.get("DBUS_SESSION_BUS_ADDRESS")
            or not (e.get("WAYLAND_DISPLAY") or e.get("DISPLAY")) or not e.get("XDG_SESSION_TYPE")
            or not any(e.get(k) for k in _DESKTOP_VARS))


def recover_session_env() -> dict:
    """Fill unset session variables in os.environ from the user's graphical session.  Never
    overrides a variable that is set (one exception: the LC_CTYPE=C.UTF-8 Python itself injects
    when no locale is set at all is replaced by the session's locale).  Never raises.

    Sources, each validated by _check_source, first accepted one wins:
      ancestor  our parent chain (same uid only): the nearest ancestor with WAYLAND_DISPLAY or
                DISPLAY.  Most precise with several sessions of one user.  (Claude Desktop's
                Electron main process overwrites its /proc environ, so there it finds nothing.)
      session   a process of ours in the same login session (audit session id, else logind's
                graphical session of the user), e.g. the panel/launcher the client was started from.
      systemd   `systemctl --user show-environment` (one per user: the last session to start wins).
      loginctl  last resort: the session's Type/Desktop from logind plus a live wayland-N socket
                of ours / the x11_display() rule.
    XDG_RUNTIME_DIR comes from the accepted ancestor or /run/user/UID (owned by us), the bus from
    $XDG_RUNTIME_DIR/bus.  With no live display of ours anywhere nothing display-related is set:
    a genuinely headless start stays "no graphical session".
    STEELHAND_ENV_SOURCES=<comma list of the names above> restricts the sources (tests,
    debugging); "none" disables recovery."""
    global _recovery
    info: dict = {"ran": False, "recovered": {}, "rejected": [], "source": None}
    try:
        _recover(info)
    except Exception as e:  # noqa: BLE001
        info["error"] = "%s: %s" % (type(e).__name__, e)
    _recovery = info
    return dict(info)


def _recover(info: dict) -> None:
    e = os.environ
    raw = (e.get("STEELHAND_ENV_SOURCES") or "").strip().lower()
    allowed = [s for s in _SOURCES if not raw or s in re.split(r"[\s,]+", raw)]
    if raw == "none" or not allowed:
        info["note"] = "disabled by STEELHAND_ENV_SOURCES"
        return
    if not _needs_recovery():
        info["note"] = "session environment complete; nothing recovered"
        return
    info["ran"] = True
    uid = os.getuid()
    rec = info["recovered"]
    coerced = (e.get("LC_CTYPE") in _PY_COERCED and not e.get("LANG") and not e.get("LC_ALL"))
    preset_display = bool(e.get("WAYLAND_DISPLAY") or e.get("DISPLAY"))

    def put(k: str, v: str, src: str) -> None:
        if v and (not e.get(k) or (k == "LC_CTYPE" and coerced)):
            e[k] = v
            rec[k] = src

    def adopt(vals: dict, src: str) -> None:
        for k, v in vals.items():
            put(k, v, src)
        if coerced and "LC_CTYPE" not in vals and (vals.get("LANG") or vals.get("LC_ALL")) \
                and e.get("LC_CTYPE") in _PY_COERCED:
            del e["LC_CTYPE"]               # the session's LANG decides it, as in a normal login
            rec["LC_CTYPE"] = src + " (dropped Python's C.UTF-8 fallback)"

    anc = list(_ancestors(uid)) if "ancestor" in allowed else []

    # 1. runtime dir and session bus
    if not e.get("XDG_RUNTIME_DIR"):
        for pid, name, ae in anc:
            if _owned_dir(ae.get("XDG_RUNTIME_DIR"), uid):
                put("XDG_RUNTIME_DIR", ae["XDG_RUNTIME_DIR"], "ancestor pid %d (%s)" % (pid, name))
                break
        else:
            p = "%s/%d" % (_RUN_USER, uid)
            if _owned_dir(p, uid):
                put("XDG_RUNTIME_DIR", p, "%s/<uid> (owned by us)" % _RUN_USER)
    rd = e.get("XDG_RUNTIME_DIR") or None
    if rd and not e.get("DBUS_SESSION_BUS_ADDRESS"):
        bus = os.path.join(rd, "bus")
        if _live_socket(bus, uid):
            put("DBUS_SESSION_BUS_ADDRESS", "unix:path=" + bus, "$XDG_RUNTIME_DIR/bus socket")
    base = {k: e[k] for k in ("PATH", "HOME", "USER", "LOGNAME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
            if e.get(k)}
    base["LC_ALL"] = "C"

    # 2. the session's environment
    accepted = None
    for pid, name, ae in anc:
        vals, why = _check_source(ae, rd, uid, trusted=True)
        label = "ancestor pid %d (%s)" % (pid, name)
        if vals is None:
            info["rejected"].append("%s: %s" % (label, why))
            continue
        accepted = (vals, label)
        break
    target, how = (None, "")
    if accepted is None and ("session" in allowed or "loginctl" in allowed):
        target, how = _target_session(uid, base)
        info["login_session"] = how
    if accepted is None and "session" in allowed and target:
        sids = [(target.get("Id", ""), "login session %s" % target.get("Id"))]
        mgr = _manager_session(uid, base)
        if mgr and mgr != target.get("Id"):
            # GNOME / Plasma (systemd startup): the shell, the panel and the apps run under the user
            # manager, so the graphical login session itself holds no process with a display
            sids.append((mgr, "user manager session %s" % mgr))
        typ = target.get("Type")
        for sid, what in sids:
            for pid, name, se, n in _session_processes(sid, uid, rd):
                vals, why = _check_source(se, rd, uid, trusted=False)
                label = "%s process pid %d (%s, %d alike)" % (what, pid, name, n)
                if vals is not None and sid == mgr and not vals.get("WAYLAND_DISPLAY" if typ == "wayland" else "DISPLAY"):
                    vals, why = None, "no %s display, but login session %s is %s" % (
                        "Wayland" if typ == "wayland" else "X11", target.get("Id"), typ)
                if vals is None:
                    info["rejected"].append("%s: %s" % (label, why))
                    continue
                accepted = (vals, label)
                break
            if accepted is not None:
                break
    sysenv = _systemd_env(base) if ("systemd" in allowed and rd) else None
    if accepted is None and sysenv is not None:
        vals, why = _check_source(sysenv, rd, uid, trusted=False)
        if vals is None:
            info["rejected"].append("systemd user environment: %s" % why)
        else:
            accepted = (vals, "systemd user environment")
    if accepted is not None:
        info["source"] = accepted[1]
        adopt(accepted[0], accepted[1])
        if sysenv is not None and accepted[1] != "systemd user environment":
            vals, _ = _check_source(sysenv, rd, uid, trusted=False)
            # _check_source rejects a display that disagrees with the adopted one; require one equal
            if vals is not None and any(vals.get(k) and vals[k] == e.get(k) for k in ("WAYLAND_DISPLAY", "DISPLAY")):
                adopt(vals, "systemd user environment")        # same session: fill the gaps
            else:
                adopt({k: v for k, v in sysenv.items() if k in _LOCALE_VARS}, "systemd user environment")
    elif sysenv is not None:
        adopt({k: v for k, v in sysenv.items() if k in _LOCALE_VARS}, "systemd user environment")

    # 3. last resort: logind's session description + a live socket of ours
    if accepted is None and "loginctl" in allowed and not preset_display:
        if target is None and not info.get("login_session"):
            target, how = _target_session(uid, base)
            info["login_session"] = how
        typ = (target or {}).get("Type", "")
        if typ == "tty":
            typ = ""      # a console login running `startx` / a compositor: decide by what is live
        socks = _live_wayland_sockets(rd, uid) if typ in ("wayland", "") else []
        if socks:
            put("WAYLAND_DISPLAY", socks[0], "live socket %s/%s%s" % (rd, socks[0],
                ", 1 of %d" % len(socks) if len(socks) > 1 else ""))
        if typ in ("x11", "wayland") or socks or (not typ and x11_display()):
            d = (target or {}).get("Display", "")
            m = re.fullmatch(r":(\d+)(?:\.\d+)?", d)
            d = d if m and _x11_server_is_ours(int(m.group(1))) else x11_display()
            if d:
                put("DISPLAY", d, "logind session Display" if d == (target or {}).get("Display") else
                    "x11_display() rule")
        if target and (e.get("WAYLAND_DISPLAY") or e.get("DISPLAY")):
            src = "logind session %s" % target.get("Id")
            if typ == "x11" or (typ == "wayland" and e.get("WAYLAND_DISPLAY")):
                put("XDG_SESSION_TYPE", typ, src)
            elif not typ:
                put("XDG_SESSION_TYPE", "wayland" if rec.get("WAYLAND_DISPLAY") else "x11",
                    "live %s of logind session %s" % ("Wayland socket" if rec.get("WAYLAND_DISPLAY") else "X server",
                                                       target.get("Id")))
            if target.get("Desktop"):
                put("XDG_CURRENT_DESKTOP", target["Desktop"], src)
                put("XDG_SESSION_DESKTOP", target["Desktop"], src)
            put("XDG_SESSION_ID", target.get("Id", ""), src)
        if rec.get("WAYLAND_DISPLAY") and not any(e.get(k) for k in _DESKTOP_VARS):
            # logind knows no desktop (seen with GDM autologin on Fedora 45 GNOME): ask the
            # compositor that serves the socket we adopted (same uid, SO_PEERCRED)
            pid = _socket_peer(os.path.join(rd or "", e["WAYLAND_DISPLAY"]), uid)
            ce = _proc_environ(pid) if pid else None
            if ce:
                label = "compositor pid %d (%s) of %s" % (pid, (_proc_status(pid) or {}).get("name", "?"),
                                                          e["WAYLAND_DISPLAY"])
                for k in _DESKTOP_VARS:
                    put(k, ce.get(k, ""), label)
        m = re.fullmatch(r":(\d+)(?:\.\d+)?", e.get("DISPLAY", "")) if rec.get("DISPLAY") else None
        if m and not any(e.get(k) for k in _DESKTOP_VARS):
            # the same for an X server of ours (GDM's rootless Xorg: logind has no Desktop for the
            # autologin session; Xorg itself runs with the session's XDG_CURRENT_DESKTOP)
            pid = _socket_peer(os.path.join(_X11_DIR, "X%s" % m.group(1)), uid)
            ce = _proc_environ(pid) if pid else None
            if ce:
                label = "X server pid %d (%s) of %s" % (pid, (_proc_status(pid) or {}).get("name", "?"), e["DISPLAY"])
                for k in _DESKTOP_VARS:
                    put(k, ce.get(k, ""), label)
        if rec.get("WAYLAND_DISPLAY") or rec.get("DISPLAY"):
            info["source"] = "loginctl/sockets"
    if not (e.get("WAYLAND_DISPLAY") or e.get("DISPLAY")):
        info["note"] = "no live graphical session of uid %d found" % uid


# --------------------------------------------------------------------------- monitors
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


_RUN = threading.local()     # .timed_out: the calling thread's last _run() hit its timeout


def _run(argv: list[str], timeout: float = 5.0) -> str | None:
    _RUN.timed_out = False
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=timeout, text=True, errors="replace")
    except subprocess.TimeoutExpired:
        _RUN.timed_out = True
        return None
    except (OSError, subprocess.SubprocessError):
        return None
    return _ANSI.sub("", p.stdout or "") if p.returncode == 0 else None


def _timed_out() -> bool:
    """Whether this thread's last _run() was cut by its timeout."""
    return bool(getattr(_RUN, "timed_out", False))


def _mon(name, x, y, w, h, scale, primary, source) -> dict:
    return {"name": name, "x": int(x), "y": int(y), "width": int(w), "height": int(h),
            "scale": float(scale), "primary": bool(primary), "source": source}


def _to_pixel_space(mons: list[dict], logical: bool) -> list[dict]:
    """Positions reported in logical units (sizes: the physical mode) -> pixel space of a
    full-desktop capture (best effort).

    With one uniform scale this is exact.  With mixed scales the compositor's stitching of a
    multi-monitor screenshot is not knowable here, so the whole LOGICAL layout -- positions AND
    sizes -- is scaled by one factor (the largest scale) and every entry is flagged approximate:
    the absolute pixel size may differ from the real capture, but every monitor's share of it is
    right, which is what coordinate mapping depends on.  (Measured on COSMIC, eDP-1 3200x2000 @
    175% at 0,0 + HDMI-A-1 1920x1080 @ 100% at 1828,0: the portal capture is 3748x1143, i.e. the
    logical layout at scale 1; keeping each monitor's physical mode size instead made eDP-1 62.5%
    of the width instead of its real 48.8%.)
    """
    if not mons:
        return mons
    if not logical:
        return _rebase(mons)
    scales = {round(m["scale"], 3) for m in mons}
    k = max(m["scale"] for m in mons)
    # a full-desktop capture starts at the layout's top-left corner, wherever that is in the
    # compositor's global space (an output left of / above the primary has negative coordinates)
    x0 = min(m["x"] for m in mons)
    y0 = min(m["y"] for m in mons)
    for m in mons:
        m["x"] = int(round((m["x"] - x0) * k))
        m["y"] = int(round((m["y"] - y0) * k))
        if len(scales) > 1:
            sc = m["scale"] or 1.0
            m["width"] = int(round(m["width"] / sc * k))
            m["height"] = int(round(m["height"] / sc * k))
            m["approximate"] = True
    return mons


def _rebase(mons: list[dict]) -> list[dict]:
    """Pixel-space monitors shifted so the layout's top-left corner is (0, 0), as in the capture."""
    if mons:
        x0 = min(m["x"] for m in mons)
        y0 = min(m["y"] for m in mons)
        for m in mons:
            m["x"] -= x0
            m["y"] -= y0
    return mons


def _f32(v: float) -> float:
    return struct.unpack("f", struct.pack("f", v))[0]


def _wlr_pixel_space(mons: list[dict]) -> list[dict]:
    """Fallback when xdg-output cannot be read (see _grim_pixel_space): wlr-randr's modes are
    physical, the layout logical.  The logical size is estimated as wlroots computes it, mode /
    scale truncated to an int in C float arithmetic (wlr_output_effective_resolution), then laid out
    like grim does.  wlr-randr's scale is a rounded wl_fixed, so with a fractional scale the result
    can be 1 px off: flagged approximate."""
    if not mons:
        return mons
    outs = []
    for m in mons:
        sc = m["scale"] or 1.0
        lw = int(_f32(_f32(float(m["width"])) / _f32(sc)))
        lh = int(_f32(_f32(float(m["height"])) / _f32(sc)))
        outs.append({"name": m["name"], "buffer": (m["width"], m["height"]), "logical": (m["x"], m["y"], max(1, lw), max(1, lh))})
    res = _grim_pixel_space(outs)
    for m, src in zip(res, mons):
        m["scale"], m["source"] = src["scale"], src["source"]
        if src["scale"] != int(src["scale"]):
            m["approximate"] = True
    return res


def _grim_pixel_space(outs: list[dict]) -> list[dict]:
    """Monitors as a full-desktop grim capture lays them out (grim is the wlroots backend, and
    xdg-desktop-portal-wlr runs grim for its screenshots too).  grim guesses each output's scale
    as buffer_width / logical_width (xdg-output), renders the logical layout at k = the largest of
    those, into int(logical * k) pixels -- so at scale 1.5 an output with a 1218x662 mode is
    812x441 logical and the capture is 1218x661, not the mode's 1218x662."""
    outs = [o for o in outs if o.get("logical") and o["buffer"][0] > 0]
    if not outs:
        return []
    ks = [o["buffer"][0] / o["logical"][2] for o in outs]
    k = max(ks)
    # grim captures the layout's bounding box: positions are relative to its top-left corner
    x0 = min(o["logical"][0] for o in outs)
    y0 = min(o["logical"][1] for o in outs)
    res = []
    for o, ko in zip(outs, ks):
        x, y, lw, lh = o["logical"]
        m = _mon(o["name"], int(round((x - x0) * k)), int(round((y - y0) * k)), int(lw * k), int(lh * k),
                 round(ko, 4), False, "xdg-output")
        if len({round(v, 3) for v in ks}) > 1:
            m["approximate"] = True
        res.append(m)
    res[0]["primary"] = True   # wlroots has no notion of primary; first output stands in
    return res


def _mons_xdg_output() -> list[dict]:
    if session_type() != "wayland":
        return []
    from . import _wl
    try:
        return _grim_pixel_space(_wl.output_layout())
    except (_wl.Unavailable, OSError, EOFError, struct.error):
        return []


def _transform_swaps(t: str) -> bool:
    return str(t).lower() in ("90", "270", "flipped-90", "flipped-270", "1", "3", "5", "7")


def _mons_cosmic() -> list[dict]:
    out = _run(["cosmic-randr", "list"]) if which("cosmic-randr") else None
    if not out:
        return []
    mons, cur = [], None
    for line in out.splitlines():
        m = re.match(r"^(\S.*?)\s+\((enabled|disabled)\)\s*$", line)
        if m:
            cur = {"name": m.group(1), "enabled": m.group(2) == "enabled", "x": 0, "y": 0,
                   "scale": 1.0, "w": 0, "h": 0, "primary": False, "transform": "normal"}
            mons.append(cur)
            continue
        if cur is None:
            continue
        s = line.strip()
        if s.startswith("Position:"):
            mm = re.search(r"(-?\d+)\s*,\s*(-?\d+)", s)
            if mm:
                cur["x"], cur["y"] = int(mm.group(1)), int(mm.group(2))
        elif s.startswith("Scale:"):
            mm = re.search(r"([\d.]+)\s*%", s)
            if mm:
                cur["scale"] = float(mm.group(1)) / 100.0
        elif s.startswith("Transform:"):
            cur["transform"] = s.split(":", 1)[1].strip()
        elif s.startswith("Xwayland primary:"):
            cur["primary"] = s.split(":", 1)[1].strip().lower() == "true"
        elif "(current)" in s:
            mm = re.match(r"(\d+)x(\d+)", s)
            if mm:
                cur["w"], cur["h"] = int(mm.group(1)), int(mm.group(2))
    res = []
    for c in mons:
        if not c["enabled"] or not c["w"]:
            continue
        w, h = (c["h"], c["w"]) if _transform_swaps(c["transform"]) else (c["w"], c["h"])
        res.append(_mon(c["name"], c["x"], c["y"], w, h, c["scale"], c["primary"], "cosmic-randr"))
    if res and not any(m["primary"] for m in res):
        res[0]["primary"] = True
    return _to_pixel_space(res, logical=True)


def _mons_wlr() -> list[dict]:
    if not which("wlr-randr"):
        return []
    _RUN.timed_out = False
    out = _run(["wlr-randr", "--json"])
    res = []
    if out:
        try:
            for o in json.loads(out):
                if not o.get("enabled", True):
                    continue
                mode = next((m for m in o.get("modes", []) if m.get("current")), None)
                if not mode:
                    continue
                pos = o.get("position") or {}
                w, h = mode["width"], mode["height"]
                if _transform_swaps(o.get("transform", "normal")):
                    w, h = h, w
                res.append(_mon(o.get("name", "?"), pos.get("x", 0), pos.get("y", 0), w, h,
                                o.get("scale", 1.0), False, "wlr-randr"))
        except (ValueError, KeyError, TypeError):
            res = []
    if not res and not _timed_out():   # a hung wlr-randr hangs without --json too
        out = _run(["wlr-randr"])
        if out:
            cur = None
            for line in out.splitlines():
                if line and not line[0].isspace():
                    cur = {"name": line.split()[0], "x": 0, "y": 0, "w": 0, "h": 0, "scale": 1.0,
                           "enabled": True, "tr": "normal"}
                    res.append(cur)
                    continue
                if cur is None:
                    continue
                s = line.strip()
                if s.startswith("Enabled:"):
                    cur["enabled"] = s.endswith("yes")
                elif s.startswith("Position:"):
                    mm = re.search(r"(-?\d+)\s*,\s*(-?\d+)", s)
                    if mm:
                        cur["x"], cur["y"] = int(mm.group(1)), int(mm.group(2))
                elif s.startswith("Scale:"):
                    try:
                        cur["scale"] = float(s.split(":", 1)[1])
                    except ValueError:
                        pass
                elif s.startswith("Transform:"):
                    cur["tr"] = s.split(":", 1)[1].strip()
                elif "current" in s and re.match(r"\d+x\d+", s):
                    mm = re.match(r"(\d+)x(\d+)", s)
                    cur["w"], cur["h"] = int(mm.group(1)), int(mm.group(2))
            res = [_mon(c["name"], c["x"], c["y"],
                        *((c["h"], c["w"]) if _transform_swaps(c["tr"]) else (c["w"], c["h"])),
                        c["scale"], False, "wlr-randr") for c in res if c["enabled"] and c["w"]]
    if res:
        res[0]["primary"] = True  # wlroots has no notion of primary; first output stands in
    return _wlr_pixel_space(res)


def _mons_xrandr() -> list[dict]:
    if not which("xrandr"):
        return []
    out = _run(["xrandr", "--listmonitors"])
    res = []
    for line in (out or "").splitlines():
        m = re.match(r"\s*\d+:\s+\+?(\*?)\+?(\S+)\s+(\d+)/\d+x(\d+)/\d+([+-]\d+)([+-]\d+)", line)
        if m:
            res.append(_mon(m.group(2), m.group(5), m.group(6), m.group(3), m.group(4), 1.0,
                            bool(m.group(1)), "xrandr"))
    if res and not any(m["primary"] for m in res):
        res[0]["primary"] = True
    return res


def _mons_xlib() -> list[dict]:
    try:
        from . import _x11
        c = _x11.Conn.open()
    except Exception:  # noqa: BLE001
        return []
    try:
        w, h = c.root_size()
        return [_mon("X11", 0, 0, w, h, 1.0, True, "xlib")]
    finally:
        c.close()


def _mons_kde() -> list[dict]:
    """kscreen-doctor: JSON "size" is the physical mode size, "pos" is logical;
    the -o text "Geometry:" is logical (size / scale)."""
    if not which("kscreen-doctor"):
        return []
    res: list[dict] = []
    _RUN.timed_out = False
    out = _run(["kscreen-doctor", "-j"])
    if out:
        try:
            for o in json.loads(out).get("outputs", []):
                if not o.get("enabled") or not o.get("connected", True):
                    continue
                size = o.get("size") or {}
                pos = o.get("pos") or {}
                w, h = size.get("width"), size.get("height")
                if w is None:
                    cm = next((m for m in o.get("modes", []) if m.get("id") == o.get("currentModeId")), None)
                    if not cm:
                        continue
                    w, h = cm["size"]["width"], cm["size"]["height"]
                res.append(_mon(o.get("name", "?"), pos.get("x", 0), pos.get("y", 0), w, h,
                                o.get("scale", 1.0), o.get("priority") == 1, "kscreen-doctor"))
        except (ValueError, KeyError, TypeError, AttributeError):
            res = []
    if not res and not _timed_out():   # a hung kscreen-doctor hangs with -o too
        out = _run(["kscreen-doctor", "-o"])
        cur = None
        raw: list[dict] = []
        for line in (out or "").splitlines():
            m = re.match(r"^Output:\s+\d+\s+(\S+)", line)
            if m:
                cur = {"name": m.group(1), "enabled": "disabled" not in line and "enabled" in line, "scale": 1.0}
                raw.append(cur)
                continue
            if cur is None:
                continue
            g = re.search(r"Geometry:\s*(-?\d+),(-?\d+)\s+(\d+)x(\d+)", line)
            if g:
                cur["x"], cur["y"], cur["w"], cur["h"] = (int(v) for v in g.groups())
            sc = re.search(r"Scale:\s*([\d.]+)", line)
            if sc:
                cur["scale"] = float(sc.group(1))
        for c in raw:
            if c["enabled"] and "w" in c:
                res.append(_mon(c["name"], c["x"], c["y"], round(c["w"] * c["scale"]), round(c["h"] * c["scale"]),
                                c["scale"], False, "kscreen-doctor"))
    if res and not any(m["primary"] for m in res):
        res[0]["primary"] = True
    return _to_pixel_space(res, logical=True)


def _mons_gnome() -> list[dict]:
    try:
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        r = bus.call_sync("org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig",
                          "org.gnome.Mutter.DisplayConfig", "GetCurrentState", None, None,
                          Gio.DBusCallFlags.NONE, 3000, None)
        _serial, monitors, logical, _props = r.unpack()
    except Exception:  # noqa: BLE001
        return []
    return _gnome_parse(monitors, logical)


def _gnome_parse(monitors, logical) -> list[dict]:
    cur_mode: dict[str, tuple[int, int]] = {}
    for spec, modes, _p in monitors:
        for mode in modes:
            if mode[6].get("is-current"):
                cur_mode[spec[0]] = (mode[1], mode[2])
    res = []
    for x, y, scale, transform, primary, mspecs, _p in logical:
        for spec in mspecs:
            w, h = cur_mode.get(spec[0], (0, 0))
            if not w:
                continue
            if transform in (1, 3, 5, 7):
                w, h = h, w
            res.append(_mon(spec[0], x, y, w, h, scale, primary, "mutter"))
    return _to_pixel_space(res, logical=True)


def _unique_names(mons: list[dict]) -> None:
    """Monitor names must tell monitors apart (calibration maps by name): GDK 3 knows only the
    model, "Unknown" for every QEMU head on river -> "Unknown-1", "Unknown-2", ..."""
    names = [m["name"] for m in mons]
    for i, m in enumerate(mons):
        if names.count(m["name"]) > 1:
            m["name"] = "%s-%d" % (m["name"], i + 1)


def _mons_gdk() -> list[dict]:
    try:
        import gi
        gi.require_version("Gdk", "3.0")
        from gi.repository import Gdk
        disp = Gdk.Display.get_default()
        if disp is None:
            return []
        res = []
        prim = disp.get_primary_monitor()
        for i in range(disp.get_n_monitors()):
            m = disp.get_monitor(i)
            g = m.get_geometry()
            s = m.get_scale_factor()
            res.append(_mon(m.get_model() or "monitor-%d" % i, g.x * s, g.y * s, g.width * s, g.height * s,
                            s, m == prim, "gdk"))
        if res and not any(m["primary"] for m in res):
            res[0]["primary"] = True
        _unique_names(res)
        return _rebase(res)
    except Exception:  # noqa: BLE001
        return []


def drm_connectors(root: str = "/sys/class/drm") -> tuple | None:
    """((connector, status, enabled), ...) of every DRM display connector (sysfs, ~0.1 ms), or None
    when there are none to read (no KMS driver, sandbox).  A monitor hot-plug changes ``status``; the
    compositor turning an output on or off changes ``enabled``.  Writeback connectors are skipped."""
    out = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return None
    for n in names:
        if "-" not in n or "Writeback" in n:
            continue
        vals = []
        for f in ("status", "enabled"):
            try:
                with open(os.path.join(root, n, f), encoding="ascii", errors="replace") as fh:
                    vals.append(fh.read().strip())
            except OSError:
                vals.append("")
        if vals[0]:
            out.append((n, vals[0], vals[1]))
    return tuple(out) or None


def drm_active_count(conns) -> int:
    """Connectors that are connected AND driven (enabled) in a drm_connectors() snapshot; 0 = unknown."""
    return sum(1 for _n, st, en in (conns or ()) if st == "connected" and en == "enabled")


def wayland_globals(timeout: float = 1.0) -> list[str] | None:
    """Interface names the compositor Steel Hand is connected to (WAYLAND_DISPLAY) advertises, one
    entry per global (wl_output once per monitor); None when that cannot be read.  One short-lived
    connection (~1 ms), bounded by ``timeout`` (connect + one roundtrip).  Never raises."""
    if session_type() != "wayland":
        return None
    try:
        from . import _wl
        w = _wl.Wl(timeout=timeout)
    except Exception:  # noqa: BLE001
        return None
    try:
        return [iface for _n, iface, _v in w.global_list]
    finally:
        w.close()


def session_output_count() -> int | None:
    """Monitors of THIS session as its own display server reports them: wl_output globals of the
    compositor Steel Hand is connected to (Wayland), RandR monitors / Xinerama screens (X11).  None
    when unknown.  A nested compositor on a two-monitor host has its own count here (the kernel's
    DRM connectors describe the host).  Never raises."""
    try:
        st = session_type()
        if st == "wayland":
            g = wayland_globals()
            n = g.count("wl_output") if g is not None else 0
            return n or None
        if st == "x11":
            from . import _x11
            return _x11.monitor_count()
    except Exception:  # noqa: BLE001
        pass
    return None


# Wayland protocols a monitor tool needs from the compositor; without them the tool cannot work
# there and some just wait for them until killed (cosmic-randr in a KWin or Weston session: 5.0 s,
# its full _run timeout, on every layout read).
_KDE_OUTPUT = ("kde_output_device_v2", "kde_output_management_v2", "org_kde_kwin_outputdevice",
               "org_kde_kwin_outputmanagement")
_TOOL_NEEDS = {"_mons_cosmic": ("zwlr_output_manager_v1",), "_mons_wlr": ("zwlr_output_manager_v1",),
               "_mons_kde": _KDE_OUTPUT, "_mons_xdg_output": ("zxdg_output_manager_v1",)}


def _usable(fn, globs) -> bool:
    need = _TOOL_NEEDS.get(getattr(fn, "__name__", ""))
    return globs is None or not need or any(i in globs for i in need)


def monitors() -> list[dict]:
    """Monitors in full-desktop-screenshot pixel space (the layout's top-left corner is (0, 0),
    also when the compositor puts an output at negative coordinates); [] when nothing can tell."""
    try:
        st = session_type()
        d = desktop()
        order: list = []
        globs = None
        if st == "x11":
            order = [_mons_xrandr, _mons_xlib]
        elif st == "wayland":
            if d == "cosmic":
                order = [_mons_cosmic]
            elif d == "gnome":
                order = [_mons_gnome]
            elif d == "kde":
                order = [_mons_kde]
            elif d == "wlroots":
                order = [_mons_xdg_output]   # exact capture geometry; wlr-randr's scale is a rounded wl_fixed
            # (xdg-output for any other compositor too: river 0.3 sets no XDG_CURRENT_DESKTOP, and
            # without wlr-randr the GDK fallback named all three outputs "Unknown")
            order += [_mons_wlr, _mons_xdg_output, _mons_kde, _mons_cosmic, _mons_gnome]
            globs = wayland_globals()   # skip tools whose protocol this compositor lacks
        order.append(_mons_gdk)
        seen = set()
        for fn in order:
            if fn in seen:
                continue
            seen.add(fn)
            if not _usable(fn, globs):
                continue
            try:
                r = fn()
            except Exception:  # noqa: BLE001
                r = []
            if r:
                return merge_mirrored(r)
        return []
    except Exception:  # noqa: BLE001
        return []


def _inside(a: dict, b: dict, tol: float) -> bool:
    """Pixel rectangle of monitor a lies within b's (a clone showing part of b's area)."""
    return (float(a["x"]) >= float(b["x"]) - tol and float(a["y"]) >= float(b["y"]) - tol
            and float(a["x"]) + float(a["width"]) <= float(b["x"]) + float(b["width"]) + tol
            and float(a["y"]) + float(a["height"]) <= float(b["y"]) + float(b["height"]) + tol)


def merge_mirrored(mons: list[dict], tol: float = 1.0) -> list[dict]:
    """Mirrored / cloned outputs (the same part of the layout shown on several monitors: Xorg clones a
    new head at 0,0 by default, GNOME/KDE "mirror"/"duplicate", Mir puts new outputs at 0,0) are ONE
    target area: a point in the screenshot is the same desktop position on all of them.  A monitor
    whose pixel rectangle lies within another's (within `tol`; equal rectangles included) is folded
    into the larger one, which keeps its name -- the primary's when both are the same size -- and
    lists the others in "mirrors"; scale becomes the largest, primary is kept if any was primary."""
    items = [dict(m) for m in mons or ()]
    # largest first, so a clone always meets its container; the primary first among equals
    order = sorted(range(len(items)), key=lambda i: (-float(items[i]["width"]) * float(items[i]["height"]),
                                                     not items[i].get("primary"), i))
    out: list[dict] = []
    for i in order:
        m = items[i]
        hit = next((o for o in out if _inside(m, o, tol)), None)
        if hit is None:
            m["_i"] = i
            out.append(m)
            continue
        hit["mirrors"] = list(hit.get("mirrors") or []) + [m["name"]]
        hit["scale"] = max(float(hit.get("scale") or 1.0), float(m.get("scale") or 1.0))
        hit["primary"] = bool(hit.get("primary") or m.get("primary"))
    out.sort(key=lambda o: o.pop("_i"))          # keep the source's order
    return out
