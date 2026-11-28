"""Window list, window activation and the real pointer position on Wayland desktops whose
compositor offers normal clients no protocol for them, over the session D-Bus.

  KDE Plasma (KWin 5.27 / 6.x)  KWin's scripting interface (org.kde.KWin /Scripting): a tiny script
            written by this module (never from caller input) is loaded under a unique plugin name,
            run, and unloaded again.  It sends its answer with callDBus() to a one-shot object that
            this process registers on its OWN unique bus name (no well-known name is owned) under
            a random path; the answer is accepted only from the connection that owns org.kde.KWin
            and only with the random per-call token.  The script file lives in the private
            runtime dir (0700, never ~/.config) and is deleted right after the call.
  GNOME Shell (optional extension extensions/gnome/steel-hand@steelhand.local, never installed
            automatically)  the extension exports local.steelhand.Bridge1 on gnome-shell's own bus
            connection (org.gnome.Shell, /local/steelhand/Bridge): ListWindows, Activate(id),
            Pointer, Version and nothing else.  Without the extension GNOME behaves as before.

Both bridges are used only when the D-Bus peer is the compositor of this session's Wayland socket
(its pid, or its parent's, is the socket's listener), so another desktop's KWin / gnome-shell on
the same bus is never asked.  Window titles come back as JSON data and are treated as data.
Every call is bounded (CALL_TIMEOUT_S)."""
from __future__ import annotations

import itertools
import json
import os
import re
import threading
import time

from . import env

CALL_TIMEOUT_S = 1.5
KWIN_NAME = "org.kde.KWin"
SHELL_NAME = "org.gnome.Shell"
EXT_PATH = "/local/steelhand/Bridge"
EXT_IFACE = "local.steelhand.Bridge1"
EXT_UUID = "steel-hand@steelhand.local"
EXT_API = 1
_REPLY_IFACE = "local.steelhand.KWinReply1"
_REPLY_XML = ("<node><interface name='%s'><method name='Reply'><arg type='s' direction='in'/>"
              "<arg type='s' direction='in'/></method></interface></node>" % _REPLY_IFACE)
_UUID_RE = re.compile(r"\{[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\}")
_EXT_ID_RE = re.compile(r"[0-9]{1,20}")

_LOCK = threading.RLock()
_SEQ = itertools.count(1)
_CACHE: dict = {}          # (kind, wayland socket) -> (monotonic time, bridge or None, why)
_CACHE_S = 5.0


class BridgeError(Exception):
    pass


class Unavailable(BridgeError):
    pass


def _gio():
    import gi
    try:
        gi.require_version("Gio", "2.0")
    except ValueError:
        pass
    from gi.repository import Gio, GLib
    return Gio, GLib


def _bus():
    Gio, _GLib = _gio()
    try:
        return Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except Exception as e:  # noqa: BLE001
        raise Unavailable("no session D-Bus: %s" % e)


def _dbus(bus, method: str, arg: str, timeout_ms: int = 1000):
    Gio, GLib = _gio()
    try:
        return bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", method,
                             GLib.Variant("(s)", (arg,)), None, Gio.DBusCallFlags.NONE, timeout_ms, None).unpack()[0]
    except Exception:  # noqa: BLE001
        return None


def _ppid(pid: int) -> int | None:
    try:
        with open("/proc/%d/stat" % pid, "rb") as f:
            return int(f.read().rsplit(b")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return None


def is_session_compositor(owner_pid: int | None, peer_pid: int | None) -> bool:
    """The D-Bus owner is this session's compositor: it listens on the Wayland socket itself, or its
    parent does (kwin_wayland_wrapper creates the socket and hands it to kwin_wayland)."""
    if not owner_pid or not peer_pid:
        return False
    return owner_pid == peer_pid or _ppid(owner_pid) == peer_pid


def _owner_checked(bus, name: str) -> str:
    """Unique bus name of `name`'s owner if it is this session's compositor, else Unavailable."""
    owner = _dbus(bus, "GetNameOwner", name)
    if not owner:
        raise Unavailable("%s is not on the session bus" % name)
    sock = env.wayland_socket()
    peer = env._socket_peer(sock, os.getuid()) if sock else None
    pid = _dbus(bus, "GetConnectionUnixProcessID", owner)
    if not is_session_compositor(pid, peer):
        raise Unavailable("%s (pid %s) is not the compositor of this session's Wayland socket (%s, pid %s)"
                          % (name, pid, sock, peer))
    return owner


def _private_dir() -> str:
    base = env.runtime_dir()
    if not base or not os.path.isdir(base):
        raise Unavailable("no private runtime directory for the KWin script")
    d = os.path.join(base, "steel-hand")
    os.makedirs(d, mode=0o700, exist_ok=True)
    st = os.stat(d)
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise Unavailable("%s is not private" % d)
    return d


# ---------------------------------------------------------------------------- KWin scripting
# The script prelude: works on KWin 6 (windowList, activeWindow, Output objects) and on KWin 5.27
# (clientList, activeClient, screens as numbers, QByteArray resourceClass).
_KW_PRELUDE = r"""
function S(v) {
  if (v === undefined || v === null) return "";
  if (typeof v === "string") return v;
  try {
    if (typeof ArrayBuffer !== "undefined" && v instanceof ArrayBuffer) {
      var a = new Uint8Array(v), s = "";
      for (var i = 0; i < a.length; i++) s += String.fromCharCode(a[i]);
      try { return decodeURIComponent(escape(s)); } catch (e) { return s; }
    }
  } catch (e) {}
  return String(v);
}
function B(v) { return v === undefined || v === null ? null : !!v; }
function wins() { return typeof workspace.windowList === "function" ? workspace.windowList() : workspace.clientList(); }
function act() { return workspace.activeWindow !== undefined ? workspace.activeWindow : workspace.activeClient; }
function setAct(w) { if (workspace.activeWindow !== undefined) workspace.activeWindow = w; else workspace.activeClient = w; }
function R(g) { return g ? [g.x, g.y, g.width, g.height] : null; }
"""

_KW_LIST = r"""
var a = act(), aid = a ? S(a.internalId) : "", out = [];
var L = wins();
for (var i = 0; i < L.length; i++) {
  var w = L[i];
  var mm = w.maximizeMode;
  out.push({id: S(w.internalId), title: S(w.caption), rc: S(w.resourceClass), df: S(w.desktopFileName),
            active: aid !== "" && S(w.internalId) === aid, minimized: B(w.minimized), fullscreen: B(w.fullScreen),
            maximized: (typeof mm === "number") ? mm === 3 : null,
            normal: B(w.normalWindow), dialog: B(w.dialog), special: B(w.specialWindow),
            skipTaskbar: B(w.skipTaskbar), skipSwitcher: B(w.skipSwitcher), deleted: B(w.deleted),
            managed: w.managed === undefined ? true : !!w.managed, geo: R(w.frameGeometry)});
}
r = {wins: out};
"""

_KW_ACTIVATE = r"""
var t = null, L = wins();
for (var i = 0; i < L.length; i++) if (S(L[i].internalId) === TARGET) t = L[i];
if (!t) { r = {found: false}; } else {
  if (t.minimized) t.minimized = false;
  setAct(t);
  var a = act();
  r = {found: true, active: a ? S(a.internalId) : ""};
}
"""

_KW_CURSOR = r"""
var p = workspace.cursorPos, scr = [], at = null;
if (workspace.screens !== undefined && workspace.screens.length !== undefined && typeof workspace.screens[0] === "object") {
  for (var i = 0; i < workspace.screens.length; i++) { var o = workspace.screens[i]; scr.push([S(o.name)].concat(R(o.geometry))); }
  try { var so = workspace.screenAt(p); if (so && so.name !== undefined) at = S(so.name); } catch (e) {}
} else {
  var n = workspace.numScreens;
  for (var i = 0; i < n; i++) scr.push([""].concat(R(workspace.clientArea(KWin.ScreenArea, i, 1))));
  try { var si = workspace.screenAt(p); if (typeof si === "number") at = si; } catch (e) {}
}
r = {x: p.x, y: p.y, at: at, screens: scr};
"""


class KWin:
    """KWin's scripting D-Bus interface (see the module docstring)."""

    kind = "kwin-script"
    method = "kwin-scripting"

    def __init__(self, bus=None):
        self.bus = bus if bus is not None else _bus()
        self.owner = _owner_checked(self.bus, KWIN_NAME)
        self.stats = {"calls": 0, "last_ms": None, "max_ms": 0.0}

    # -- one script run
    def run(self, body: str, consts: dict | None = None, timeout: float = CALL_TIMEOUT_S) -> dict:
        """Run `body` (one of this module's constant scripts) with `consts` bound as JSON literals; the
        script sets `r`.  -> r (a dict).  Raises BridgeError / Unavailable; never leaves the script
        loaded or its file behind."""
        Gio, GLib = _gio()
        t0 = time.monotonic()
        deadline = t0 + timeout
        n = next(_SEQ)
        token = os.urandom(16).hex()
        path = "/local/steelhand/kwin/r%d_%d_%s" % (os.getpid(), n, token[:8])
        plugin = "steelhand_%d_%d_%s" % (os.getpid(), n, token[:8])
        decl = "".join("var %s = %s;\n" % (k, json.dumps(v)) for k, v in (consts or {}).items())
        src = ("(function () {\n%s%s\nvar r;\ntry {\n%s\n} catch (e) { r = {error: String(e)}; }\n"
               "callDBus(%s, %s, %s, 'Reply', %s, JSON.stringify(r));\n})();\n"
               % (_KW_PRELUDE, decl, body, json.dumps(self.bus.get_unique_name()), json.dumps(path),
                  json.dumps(_REPLY_IFACE), json.dumps(token)))
        fn = os.path.join(_private_dir(), plugin + ".js")
        ctx = GLib.MainContext.new()
        ctx.push_thread_default()
        reg = 0
        loaded = False
        got: dict = {}
        try:
            fd = os.open(fn, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(src)
            node = Gio.DBusNodeInfo.new_for_xml(_REPLY_XML)

            def on_call(_conn, sender, _p, _i, _m, params, inv):
                try:
                    tok, data = params.unpack()
                except Exception:  # noqa: BLE001
                    tok, data = None, None
                if sender == self.owner and tok == token and "data" not in got:
                    got["data"] = data
                inv.return_value(None)

            reg = self.bus.register_object(path, node.interfaces[0], on_call, None, None)

            def call(p, iface, m, args, sig=None):
                left = deadline - time.monotonic()
                if left <= 0:
                    raise BridgeError("timed out")
                return self.bus.call_sync(self.owner, p, iface, m, args,
                                          GLib.VariantType(sig) if sig else None, Gio.DBusCallFlags.NONE,
                                          max(1, int(left * 1000)), None)
            try:
                sid = call("/Scripting", "org.kde.kwin.Scripting", "loadScript",
                           GLib.Variant("(ss)", (fn, plugin)), "(i)").unpack()[0]
            except GLib.Error as e:
                raise Unavailable("KWin scripting refused loadScript: %s" % e.message)
            loaded = True
            if sid < 0:
                raise BridgeError("KWin did not load the script (id %d)" % sid)
            try:   # KWin 6: /Scripting/Script<id>;  KWin 5: /<id>
                call("/Scripting/Script%d" % sid, "org.kde.kwin.Script", "run", None)
            except GLib.Error:
                call("/%d" % sid, "org.kde.kwin.Script", "run", None)
            while "data" not in got:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise BridgeError("KWin script did not answer within %.1f s" % timeout)
                if not ctx.pending():
                    src_t = GLib.timeout_source_new(max(1, int(min(left, 0.05) * 1000)))
                    src_t.set_callback(lambda *_a: False)
                    src_t.attach(ctx)
                    ctx.iteration(True)
                    src_t.destroy()
                else:
                    ctx.iteration(False)
        except GLib.Error as e:
            raise BridgeError("KWin D-Bus call failed: %s" % e.message)
        finally:
            if loaded:
                try:
                    self.bus.call_sync(self.owner, "/Scripting", "org.kde.kwin.Scripting", "unloadScript",
                                       GLib.Variant("(s)", (plugin,)), None, Gio.DBusCallFlags.NONE, 1000, None)
                except Exception:  # noqa: BLE001
                    pass
            if reg:
                self.bus.unregister_object(reg)
            try:
                os.unlink(fn)
            except OSError:
                pass
            ctx.pop_thread_default()
            ms = (time.monotonic() - t0) * 1000.0
            self.stats["calls"] += 1
            self.stats["last_ms"] = round(ms, 2)
            self.stats["max_ms"] = max(self.stats["max_ms"], round(ms, 2))
        try:
            r = json.loads(got["data"])
        except (ValueError, TypeError):
            raise BridgeError("KWin script sent an unreadable answer")
        if not isinstance(r, dict):
            raise BridgeError("KWin script sent an unexpected answer")
        if r.get("error"):
            raise BridgeError("KWin script failed: %s" % str(r["error"])[:200])
        return r

    # -- the bridge API
    def windows(self) -> list[dict]:
        return kwin_windows(self.run(_KW_LIST))

    def activate(self, raw_id: str) -> bool:
        if not isinstance(raw_id, str) or not _UUID_RE.fullmatch(raw_id):
            raise BridgeError("bad KWin window id")
        r = self.run(_KW_ACTIVATE, {"TARGET": raw_id})
        return bool(r.get("found"))

    def pointer(self) -> dict | None:
        return kwin_pointer(self.run(_KW_CURSOR))


def _listed(w: dict) -> bool:
    """A window a user would call a window (what a taskbar / alt-tab shows)."""
    if w.get("deleted") or w.get("managed") is False or w.get("special"):
        return False
    if not (w.get("normal") or w.get("dialog")):
        return False
    if w.get("skipTaskbar") and w.get("skipSwitcher"):
        return False          # hidden helper windows (e.g. the Xwayland video bridge)
    return True


def kwin_windows(r: dict) -> list[dict]:
    """KWin list answer -> [{"raw", "title", "app_id", focused/minimized/maximized/fullscreen}]."""
    out = []
    for w in r.get("wins") or ():
        if not isinstance(w, dict) or not _listed(w):
            continue
        raw = str(w.get("id") or "")
        if not _UUID_RE.fullmatch(raw):
            continue
        app = str(w.get("df") or "") or str(w.get("rc") or "")
        out.append({"raw": raw, "title": str(w.get("title") or ""), "app_id": app,
                    "focused": bool(w.get("active")), "minimized": w.get("minimized"),
                    "maximized": w.get("maximized"), "fullscreen": w.get("fullscreen")})
    return out


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) < 1e7 else None


def _union(rects):
    if not rects:
        return None
    x0 = min(r[0] for r in rects)
    y0 = min(r[1] for r in rects)
    x1 = max(r[0] + r[2] for r in rects)
    y1 = max(r[1] + r[3] for r in rects)
    return (x0, y0, x1 - x0, y1 - y0)


def locator_detail(gx, gy, screens, at=None) -> dict | None:
    """(global logical point, [(name, x, y, w, h)], the compositor's screen at the point (name or
    index)) -> the CursorLocator.query_detail() shape: {"output", "rect", "global", "inside", "norm"}."""
    gx, gy = _num(gx), _num(gy)
    if gx is None or gy is None:
        return None
    scr = []
    for s in screens or ():
        try:
            name, x, y, w, h = str(s[0] or ""), float(s[1]), float(s[2]), float(s[3]), float(s[4])
        except (TypeError, ValueError, IndexError):
            continue
        if w > 0 and h > 0:
            scr.append((name, x, y, w, h))
    if not scr:
        return None
    hit = None
    if isinstance(at, str) and at:
        hit = next((s for s in scr if s[0] == at), None)
    elif isinstance(at, int) and not isinstance(at, bool) and 0 <= at < len(scr):
        hit = scr[at]
    if hit is None:
        hit = next((s for s in scr if s[1] <= gx < s[1] + s[3] and s[2] <= gy < s[2] + s[4]), None)
    if hit is None:
        return None
    u = _union([s[1:] for s in scr])
    inside = hit[1] <= gx < hit[1] + hit[3] and hit[2] <= gy < hit[2] + hit[4]
    return {"output": hit[0], "rect": hit[1:], "global": (gx, gy), "inside": inside,
            "norm": (min(1.0, max(0.0, (gx - u[0]) / u[2])), min(1.0, max(0.0, (gy - u[1]) / u[3])))}


def kwin_pointer(r: dict) -> dict | None:
    return locator_detail(r.get("x"), r.get("y"), r.get("screens"), r.get("at"))


# ---------------------------------------------------------------------------- GNOME extension
class GnomeExtension:
    """The optional Steel Hand GNOME Shell extension (see the module docstring)."""

    kind = "gnome-extension"
    method = "steel-hand-gnome-extension"

    def __init__(self, bus=None):
        self.bus = bus if bus is not None else _bus()
        self.owner = _owner_checked(self.bus, SHELL_NAME)
        self.stats = {"calls": 0, "last_ms": None, "max_ms": 0.0}
        try:
            v = self._call("Version", None, "(u)")[0]
        except BridgeError as e:
            raise Unavailable(str(e))
        if v != EXT_API:
            raise Unavailable("the Steel Hand GNOME extension speaks API %s, this server needs %d "
                              "(re-run ./install.sh --gnome-extension and log in again)" % (v, EXT_API))
        self.version = v

    def _call(self, method, args, sig, timeout: float = CALL_TIMEOUT_S):
        Gio, GLib = _gio()
        t0 = time.monotonic()
        try:
            return self.bus.call_sync(self.owner, EXT_PATH, EXT_IFACE, method, args, GLib.VariantType(sig),
                                      Gio.DBusCallFlags.NONE, int(timeout * 1000), None).unpack()
        except GLib.Error as e:
            raise BridgeError("%s.%s failed: %s" % (EXT_IFACE, method, e.message))
        finally:
            ms = (time.monotonic() - t0) * 1000.0
            self.stats["calls"] += 1
            self.stats["last_ms"] = round(ms, 2)
            self.stats["max_ms"] = max(self.stats["max_ms"], round(ms, 2))

    def _json(self, method, args=None):
        try:
            r = json.loads(self._call(method, args, "(s)")[0])
        except ValueError:
            raise BridgeError("the GNOME extension sent an unreadable answer")
        if not isinstance(r, (dict, list)):
            raise BridgeError("the GNOME extension sent an unexpected answer")
        return r

    def windows(self) -> list[dict]:
        return gnome_windows(self._json("ListWindows"))

    def activate(self, raw_id: str) -> bool:
        if not isinstance(raw_id, str) or not _EXT_ID_RE.fullmatch(raw_id):
            raise BridgeError("bad GNOME window id")
        _Gio, GLib = _gio()
        return bool(self._call("Activate", GLib.Variant("(s)", (raw_id,)), "(b)")[0])

    def pointer(self) -> dict | None:
        r = self._json("Pointer")
        if not isinstance(r, dict):
            return None
        return locator_detail(r.get("x"), r.get("y"), r.get("monitors"), r.get("at"))


def gnome_windows(r) -> list[dict]:
    out = []
    for w in r if isinstance(r, list) else ():
        if not isinstance(w, dict):
            continue
        raw = str(w.get("id") or "")
        if not _EXT_ID_RE.fullmatch(raw):
            continue

        def b(k):
            v = w.get(k)
            return None if v is None else bool(v)
        out.append({"raw": raw, "title": str(w.get("title") or ""), "app_id": str(w.get("app_id") or ""),
                    "focused": bool(w.get("focused")), "minimized": b("minimized"),
                    "maximized": b("maximized"), "fullscreen": b("fullscreen")})
    return out


# ---------------------------------------------------------------------------- selection
def _make(kind: str):
    if kind == "kwin":
        return KWin()
    if kind == "gnome":
        return GnomeExtension()
    raise Unavailable(kind)


def get(kind: str | None = None):
    """The bridge for this session (KWin scripting or the GNOME extension), or None.  `kind` limits
    the choice ("kwin" / "gnome").  A negative answer is cached for _CACHE_S (the extension may be
    enabled meanwhile), a positive one while the compositor's bus owner stays the same."""
    kinds = [kind] if kind else (["kwin", "gnome"] if env.desktop() != "gnome" else ["gnome", "kwin"])
    sock = env.wayland_socket()
    with _LOCK:
        why = []
        for k in kinds:
            key = (k, sock)
            now = time.monotonic()
            hit = _CACHE.get(key)
            if hit is not None:
                t, br, w = hit
                if br is not None:
                    name = KWIN_NAME if k == "kwin" else SHELL_NAME
                    if _dbus(br.bus, "GetNameOwner", name) == br.owner:
                        return br
                elif now - t < _CACHE_S:
                    why.append(w)
                    continue
            try:
                br = _make(k)
            except Unavailable as e:
                _CACHE[key] = (now, None, str(e))
                why.append(str(e))
                continue
            except Exception as e:  # noqa: BLE001
                _CACHE[key] = (now, None, "%s: %s" % (type(e).__name__, e))
                why.append(_CACHE[key][2])
                continue
            _CACHE[key] = (now, br, "")
            return br
        return None


def why_unavailable(kind: str) -> str:
    with _LOCK:
        for (k, _s), (_t, br, w) in _CACHE.items():
            if k == kind and br is None:
                return w
    return ""


def reset() -> None:
    with _LOCK:
        _CACHE.clear()


class CursorLocator:
    """steelhand._wl.CursorLocator's interface (query / query_detail / output_count / close) over a
    bridge, for compositors without ext-image-copy-capture.  output_count() is None: the caller then
    uses its other monitor-count sources."""

    def __init__(self, bridge=None):
        self.br = bridge if bridge is not None else get()
        if self.br is None:
            raise Unavailable("no KWin scripting or Steel Hand GNOME extension on the session bus")
        self.last_ms = None

    def query_detail(self):
        t0 = time.monotonic()
        try:
            return self.br.pointer()
        finally:
            self.last_ms = (time.monotonic() - t0) * 1000.0

    def query(self):
        d = self.query_detail()
        return d["norm"] if d else None

    def output_count(self):
        return None

    def close(self):
        pass


def extension_dirs() -> list[str]:
    """Where GNOME Shell looks for the extension (user dir first)."""
    data = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    dirs = [data] + [d for d in (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":") if d]
    return [os.path.join(d, "gnome-shell", "extensions", EXT_UUID) for d in dirs]


def doctor_line() -> tuple[str, str] | None:
    """(level, text) for --doctor on GNOME / KDE Wayland, else None.  level: ok | warn | info."""
    if env.session_type() != "wayland":
        return None
    d = env.desktop()
    if d == "gnome":
        installed = next((p for p in extension_dirs() if os.path.isfile(os.path.join(p, "metadata.json"))), None)
        reset()
        br = get("gnome")
        if br is not None:
            return ("ok", "GNOME extension %s active (API %d, %s): list_windows, focus_window and the real "
                    "pointer position use it" % (EXT_UUID, br.version, installed or "installed"))
        if installed:
            return ("warn", "GNOME extension %s is installed at %s but not active (%s); enable it with "
                    "`gnome-extensions enable %s` and log out and back in"
                    % (EXT_UUID, installed, why_unavailable("gnome")[:160], EXT_UUID))
        return ("info", "GNOME extension %s not installed (optional): without it GNOME Wayland has no "
                "list_windows / focus_window / real pointer position; install with ./install.sh --gnome-extension"
                % EXT_UUID)
    if d == "kde":
        reset()
        br = get("kwin")
        if br is None:
            return ("warn", "KWin scripting unavailable: %s" % why_unavailable("kwin")[:200])
        try:
            n = len(br.windows())
            return ("ok", "KWin scripting answers (%d windows, %.1f ms): used where KWin offers no window / "
                    "cursor protocol" % (n, br.stats["last_ms"] or 0.0))
        except BridgeError as e:
            return ("warn", "KWin scripting failed: %s" % e)
    return None
