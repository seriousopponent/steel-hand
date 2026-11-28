"""Application discovery / launching / toplevel-window listing for Steel Hand.

Applications are launched by a small helper process (`python -m steelhand.apps --launch`)
through GLib's own launcher (the same Exec= expansion, Terminal=, DBusActivatable=,
flatpak/snap exports as `gio launch`) in a detached session with all stdio on /dev/null, so
nothing ever reaches the caller's stdout; the helper watches the new process for ~1 s so the
result says whether it is running, exited, or (D-Bus activation) was only requested.
open_path() uses `gio open` / `xdg-open`.  Desktop files in
standard locations that GLib was not told about (a minimal XDG_DATA_DIRS in a
service environment: flatpak / snap export dirs, ~/.local/share, /usr/local/share)
are discovered as well.

list_windows() / focus_window():
  X11      EWMH over ctypes Xlib (_NET_CLIENT_LIST ...), or an XQueryTree walk when no
           EWMH window manager runs; includes x/y/width/height.
  Wayland  raw wire protocol: ext_foreign_toplevel_list_v1 (+ zcosmic_toplevel_info_v1 on COSMIC
           for state) or zwlr_foreign_toplevel_manager_v1 (wlroots).  Without either (KDE Plasma 6,
           GNOME): steelhand.deskbridge -- KWin scripting over D-Bus, or the optional Steel Hand
           GNOME Shell extension; GNOME without it -> AppError("not supported ...").
  Every window carries an "id" that focus_window(id=...) accepts (see _WIN_ID_DOC).
"""
from __future__ import annotations

import difflib
import hashlib
import itertools
import json
import os
import re
import shutil
import select
import struct
import subprocess
import sys
import tempfile
import threading
import time

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from . import _wl, env  # noqa: E402


class AppError(Exception):
    pass


# --------------------------------------------------------------------------- listing
class _Extra:
    """A .desktop file found outside GLib's data-dir list, exposing the AppInfo methods we use."""

    def __init__(self, info, app_id: str):
        self._i, self._id = info, app_id

    def get_id(self):
        return self._id

    def __getattr__(self, n):
        return getattr(self._i, n)


def _standard_app_dirs() -> list[str]:
    """Locations that normally hold applications/*.desktop (flatpak, snap, local, distro)."""
    home = os.path.expanduser("~")
    return [
        os.path.join(home, ".local/share"),
        "/usr/local/share", "/usr/share",
        "/var/lib/flatpak/exports/share",
        os.path.join(home, ".local/share/flatpak/exports/share"),
        "/var/lib/snapd/desktop",
        os.path.join(home, ".nix-profile/share"), "/run/current-system/sw/share",
    ]


def _known_dirs() -> set[str]:
    try:
        ds = [GLib.get_user_data_dir()] + list(GLib.get_system_data_dirs())
    except Exception:  # noqa: BLE001
        ds = []
    return {os.path.realpath(d) for d in ds}


def _extra_apps(have_ids: set[str]) -> list:
    out = []
    known = _known_dirs()
    seen_dirs = set()
    for base in _standard_app_dirs():
        rb = os.path.realpath(base)
        if rb in known or rb in seen_dirs:
            continue
        seen_dirs.add(rb)
        appdir = os.path.join(base, "applications")
        try:
            names = sorted(os.listdir(appdir))
        except OSError:
            continue
        for n in names:
            if not n.endswith(".desktop") or n in have_ids:
                continue
            try:
                info = Gio.DesktopAppInfo.new_from_filename(os.path.join(appdir, n))
            except Exception:  # noqa: BLE001
                info = None
            if info is None or info.get_nodisplay() or info.get_is_hidden():
                continue
            have_ids.add(n)
            out.append(_Extra(info, n))
    return out


def _visible_apps() -> list:
    out = []
    ids: set[str] = set()
    for a in Gio.AppInfo.get_all():
        if not isinstance(a, Gio.DesktopAppInfo):
            continue
        if a.get_nodisplay() or a.get_is_hidden():
            continue
        if not a.get_id():
            continue
        out.append(a)
        ids.add(a.get_id())
    out.extend(_extra_apps(ids))
    return out


def _keywords(a) -> list[str]:
    try:
        return list(a.get_keywords() or [])
    except Exception:  # noqa: BLE001
        return []


def _info(a) -> dict:
    return {
        "id": a.get_id(),
        "name": a.get_name() or a.get_id(),
        "comment": a.get_description() or "",
        "exec": a.get_string("Exec") or "",
    }


def list_applications(query: str | None = None) -> list[dict]:
    q = (query or "").strip().casefold()
    res = []
    for a in _visible_apps():
        if q:
            hay = [a.get_name() or "", a.get_id() or "", a.get_generic_name() or ""] + _keywords(a)
            if not any(q in h.casefold() for h in hay):
                continue
        res.append(_info(a))
    res.sort(key=lambda d: (d["name"].casefold(), d["id"]))
    return res


# --------------------------------------------------------------------------- launching
def _env() -> dict:
    e = dict(os.environ)
    e["XDG_RUNTIME_DIR"] = env.runtime_dir() if "XDG_RUNTIME_DIR" not in e else e["XDG_RUNTIME_DIR"]
    rd = e["XDG_RUNTIME_DIR"]
    if "WAYLAND_DISPLAY" not in e:
        ws = env.wayland_socket()
        if ws:
            e["WAYLAND_DISPLAY"] = os.path.basename(ws) if os.path.dirname(ws) == rd else ws
    if "DISPLAY" not in e:
        d = env.x11_display()
        if d:
            e["DISPLAY"] = d
    if "DBUS_SESSION_BUS_ADDRESS" not in e and os.path.exists(os.path.join(rd, "bus")):
        e["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=" + os.path.join(rd, "bus")
    e.setdefault("HOME", os.path.expanduser("~"))
    # make flatpak/snap exports visible to the launched app's own lookups too
    dirs = [d for d in e.get("XDG_DATA_DIRS", "").split(":") if d]
    if not dirs:
        dirs = ["/usr/local/share", "/usr/share"]
    for extra in ("/var/lib/flatpak/exports/share", os.path.join(e["HOME"], ".local/share/flatpak/exports/share"),
                  "/var/lib/snapd/desktop"):
        if extra not in dirs and os.path.isdir(extra):
            dirs.append(extra)
    e["XDG_DATA_DIRS"] = ":".join(dirs)
    # variables that belong to our own (possibly embedded) interpreter, not to the app
    for k in ("GDK_BACKEND", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUNBUFFERED"):
        e.pop(k, None)
    return e


def _detached(argv: list[str], wait: float = 10.0) -> None:
    """Run a launcher command fully detached; raise AppError if it fails fast."""
    # stderr goes to an unlinked temp file (not a pipe: the launched app inherits it and
    # would keep a pipe open forever, blocking us on read).
    errf = tempfile.TemporaryFile()
    try:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=errf, start_new_session=True, close_fds=True,
                             env=_env(), cwd=os.path.expanduser("~"))
    except OSError as e:
        errf.close()
        raise AppError("cannot run %s: %s" % (argv[0], e))
    try:
        rc = p.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        # launcher still running (e.g. xdg-open handing over); reap it in the background
        threading.Thread(target=p.wait, daemon=True).start()
        errf.close()
        return
    err = b""
    try:
        errf.seek(0)
        err = errf.read(2000)
    finally:
        errf.close()
    if rc != 0:
        raise AppError("%s failed (exit %d): %s" % (argv[0], rc, err.decode("utf-8", "replace").strip()[:300]))


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.casefold()).strip()


def _resolve(name_or_id: str):
    q = (name_or_id or "").strip()
    if not q:
        raise AppError("empty application name")
    apps = _visible_apps()
    by_id = {a.get_id(): a for a in apps}
    for cand in (q, q + ".desktop"):
        if cand in by_id:
            return by_id[cand]
    ql = q.casefold()
    for a in apps:  # case-insensitive id / exact name
        if a.get_id().casefold() in (ql, ql + ".desktop") or (a.get_name() or "").casefold() == ql:
            return a
    qn = _norm(q)
    if not qn:
        raise AppError("no application matches %r" % q)

    def fields(a):
        name = _norm(a.get_name() or "")
        aid = _norm(re.sub(r"\.desktop$", "", a.get_id()))
        exe = _norm(os.path.basename((a.get_executable() or "")))
        return name, aid, exe

    rows = [(a,) + fields(a) for a in apps]

    def ambiguous(amb):
        amb = sorted(amb, key=lambda a: ((a.get_name() or "").casefold(), a.get_id()))
        return AppError("%r matches %d applications, be more specific (use the exact name or id): %s"
                        % (q, len(amb), ", ".join("%s (%s)" % (a.get_name(), a.get_id()) for a in amb[:8])))

    # 1. exact (normalized) name or id
    exact = [a for a, name, aid, exe in rows if qn in (name, aid)]
    if exact:
        return sorted(exact, key=lambda a: (len(a.get_name() or ""), a.get_id()))[0]
    # 2. exact executable or last component of a reverse-DNS id -- if unique
    exact = [a for a, name, aid, exe in rows if qn == exe or (aid.split() and qn == aid.split()[-1])]
    if len(exact) == 1:
        return exact[0]
    if exact:
        raise ambiguous(exact)
    # 3. a UNIQUE word-prefix of the name or id ('text ed', 'writer'), else 4. a UNIQUE substring
    at_word = re.compile(r"(?:^| )" + re.escape(qn))
    prefix = [a for a, name, aid, exe in rows if at_word.search(name) or at_word.search(aid)]
    if len(prefix) == 1:
        return prefix[0]
    if prefix:
        raise ambiguous(prefix)
    sub = [a for a, name, aid, exe in rows if qn in name or qn in aid]
    if len(sub) == 1:
        return sub[0]
    if sub:
        raise ambiguous(sub)
    # near misses (keywords, generic name, similar spelling): suggested, never launched
    scored: list[tuple[float, str, Gio.DesktopAppInfo]] = []
    for a, name, aid, exe in rows:
        kws = [_norm(k) for k in _keywords(a)]
        gen = _norm(a.get_generic_name() or "")
        if qn in kws or (gen and qn in gen):
            sc = 0.65
        else:
            sc = max(difflib.SequenceMatcher(None, qn, name).ratio(),
                     difflib.SequenceMatcher(None, qn, aid).ratio()) * 0.7
        scored.append((sc, name, a))
    scored.sort(key=lambda t: (-t[0], len(t[1]), t[1]))
    sugg = ["%s (%s)" % (a.get_name(), a.get_id()) for sc, _n, a in scored[:5] if sc >= 0.3]
    raise AppError("no application matches %r (only an exact name/id or a unique part of a name is launched). "
                   "Close matches: %s" % (q, ", ".join(sugg) if sugg else "none"))


_LAUNCH_WATCH = 1.2   # seconds the launched process is watched before "running" is reported


def _launch_main(argv: list[str]) -> int:
    """`python -m steelhand.apps --launch STATUS_FD DESKTOP_FILE_OR_ID WATCH_SECONDS` (internal).

    Launches the app through GLib (the same Exec=/Terminal=/DBusActivatable= handling as
    `gio launch`), but as the app's PARENT: it watches the spawned process for WATCH_SECONDS and
    reports on STATUS_FD one JSON object: {"status": "running", "pid"} / {"status": "exited",
    "pid", "code"} / {"status": "requested"} (D-Bus activation: no process of ours to watch) /
    {"error"}.  Then it exits; a still-running app is re-parented and keeps running."""
    fd, target, watch = int(argv[0]), argv[1], float(argv[2])
    os.set_inheritable(fd, False)

    def report(d: dict) -> int:
        try:
            os.write(fd, json.dumps(d).encode())
        finally:
            os.close(fd)
        return 0

    try:
        os.chdir(os.path.expanduser("~"))
    except OSError:
        pass
    try:
        info = Gio.DesktopAppInfo.new_from_filename(target) if os.path.isabs(target) else Gio.DesktopAppInfo.new(target)
    except Exception as e:  # noqa: BLE001
        return report({"error": "cannot load %s: %s" % (target, e)})
    if info is None:
        return report({"error": "cannot load %s" % target})
    pids: list[int] = []
    try:
        info.launch_uris_as_manager([], None, GLib.SpawnFlags.SEARCH_PATH | GLib.SpawnFlags.DO_NOT_REAP_CHILD,
                                    None, None, lambda _ai, pid, *_a: pids.append(pid), None)
    except GLib.Error as e:
        return report({"error": e.message})
    if not pids:
        return report({"status": "requested"})
    pid = pids[0]
    end = time.monotonic() + watch
    while time.monotonic() < end:
        try:
            got, st = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return report({"status": "exited", "pid": pid, "code": None})
        if got == pid:
            return report({"status": "exited", "pid": pid, "code": os.waitstatus_to_exitcode(st)})
        time.sleep(0.05)
    return report({"status": "running", "pid": pid})


def _launch_observed(target: str, watch: float = _LAUNCH_WATCH) -> tuple[dict, str]:
    """Run the --launch helper detached (own session, stdio on /dev/null, stderr to an unlinked
    temp file the app inherits); -> (status dict, first stderr bytes of the helper/app)."""
    errf = tempfile.TemporaryFile()
    r, w = os.pipe()
    try:
        p = subprocess.Popen([sys.executable, "-m", "steelhand.apps", "--launch", str(w), target, str(watch)],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errf, pass_fds=(w,),
                             start_new_session=True, close_fds=True, env=_env(),
                             cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    except OSError as e:
        os.close(r)
        errf.close()
        raise AppError("cannot run the launcher: %s" % e)
    finally:
        os.close(w)
    try:
        chunks = []
        end = time.monotonic() + watch + 15.0
        while time.monotonic() < end:
            rr, _, _ = select.select([r], [], [], max(0.0, end - time.monotonic()))
            if not rr:
                break
            b = os.read(r, 65536)
            if not b:
                break
            chunks.append(b)
    finally:
        os.close(r)
    try:
        p.wait(timeout=5)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait(2)
    try:
        errf.seek(0)
        err = errf.read(2000).decode("utf-8", "replace").strip()
    finally:
        errf.close()
    try:
        st = json.loads(b"".join(chunks) or b"{}")
    except ValueError:
        st = {}
    if not st:
        st = {"error": "launcher exited (%s) without a report" % p.returncode}
    return st, err


def open_application(name_or_id: str) -> dict:
    """Launch an application; the result says what was actually observed:
    status "running" (its process is still alive after ~1 s), "exited" with code 0 (it handed
    over to an already-running instance, or quit by itself -- not an error, but not proof that a
    window appeared), "requested" (D-Bus activation: nothing to observe).  A process that exits
    at once with a non-zero status raises AppError."""
    a = _resolve(name_or_id)
    target = a.get_filename() or a.get_id()
    st, err = _launch_observed(target)
    base = {"id": a.get_id(), "name": a.get_name() or a.get_id()}
    if "error" in st:
        raise AppError("could not launch %s: %s%s" % (base["name"], st["error"], (" (%s)" % err[:300]) if err else ""))
    status = st.get("status")
    if status == "exited" and st.get("code") not in (0, None):
        raise AppError("%s exited immediately with status %s%s" % (
            base["name"], st["code"], (": " + err[:300]) if err else " (no error output)"))
    res = dict(base, launched=status in ("running", "exited", "requested"), status=status)
    if st.get("pid"):
        res["pid"] = st["pid"]
    if status == "exited":
        res["note"] = ("its process exited at once (status 0): normal when it hands over to an already-running "
                       "instance, otherwise it quit by itself -- check the screenshot")
    elif status == "requested":
        res["note"] = "started through D-Bus activation; not confirmed -- check the screenshot"
    return res


def open_path(target: str) -> dict:
    t = (target or "").strip()
    if not t:
        raise AppError("empty target")
    m = re.match(r"^([a-zA-Z][a-zA-Z0-9+.\-]*):", t)
    scheme = m.group(1).lower() if m else None
    if scheme is not None and os.path.exists(t):
        scheme = None                      # a relative local path that merely contains ':'
    if scheme in ("http", "https"):
        if not re.match(r"^https?://[^\s/?#]+", t, re.I) or re.search(r"\s", t):
            raise AppError("malformed URL: %r" % t)
        uri, kind = t, "url"
    elif scheme == "mailto":
        if re.search(r"\s", t):
            raise AppError("malformed mailto: URL: %r" % t)
        uri, kind = t, "url"
    elif scheme == "file":
        from urllib.parse import unquote, urlsplit
        u = urlsplit(t)
        if u.netloc not in ("", "localhost"):
            raise AppError("only local file:// URLs can be opened, not %r" % t)
        p = os.path.abspath(unquote(u.path))
        if not os.path.exists(p):
            raise AppError("path does not exist: %s" % p)
        uri, kind = p, "path"
    elif scheme is not None:
        raise AppError("refused: the URL scheme %r is not allowed. open_path opens local files/folders, "
                       "existing file:// URLs, http://, https:// and mailto: links only." % (scheme + ":"))
    else:
        p = os.path.abspath(os.path.expanduser(t))
        if not os.path.exists(p):
            raise AppError("path does not exist: %s" % p)
        uri, kind = p, "path"
    opener = shutil.which("gio")
    argv = [opener, "open", uri] if opener else None
    if argv is None:
        x = shutil.which("xdg-open")
        if not x:
            raise AppError("neither gio nor xdg-open found")
        argv = [x, uri]
    _detached(argv)
    return {"opened": True, "target": uri, "kind": kind}


# --------------------------------------------------------------------------- windows
_STATE_KEYS = ("focused", "minimized", "maximized", "fullscreen")


_WIN_ID_DOC = """Window ids, per backend:
  X11                "0x..." : the X window id; valid for the window's lifetime.
  Wayland with ext-foreign-toplevel identifiers (COSMIC, KDE, ...)
                     "w" + 8 hex : hash of the protocol's toplevel identifier, which the
                     compositor keeps for the toplevel's lifetime and never reuses, so the id is
                     the same in every listing and across Steel Hand restarts.
  KWin scripting / GNOME extension (steelhand.deskbridge)
                     "w" + 8 hex : hash of KWin's window UUID / Mutter's window id (both kept for
                     the window's lifetime, never reused while the session runs).
  wlroots (zwlr_foreign_toplevel, no identifier in the protocol; handles are per connection)
                     "i<n>-" + 4 hex : n is a creation counter of this server process, given to a
                     toplevel when the server's (kept-open) toplevel connection first sees it, plus a
                     per-process hash.  A title change keeps it; a window that closes takes its id
                     with it (an identical new window gets a new n), so an old id is rejected, never
                     silently another window.  When that connection is re-opened (idle > 5 min, lost,
                     another compositor) every such id goes stale.  Entries carry "id_scope": "process"."""


def _public(title: str, app_id: str, states: dict | None) -> dict:
    d = {"title": title, "app_id": app_id}
    for k in _STATE_KEYS:
        d[k] = None if states is None else bool(states.get(k, False))
    return d


def _hash(s: str, n: int) -> str:
    return hashlib.sha256(s.encode("utf-8", "surrogatepass")).hexdigest()[:n]


_SERIAL = itertools.count(1)              # toplevel creation counter (wlroots ids)
_TOKEN = os.urandom(8).hex()              # per server process: ids of an earlier process never match
_WLR = {"ww": None, "path": None, "used": 0.0}   # the kept-open wlroots toplevel connection
_WLR_LOCK = threading.RLock()
_WLR_IDLE_S = 300.0                       # re-opened after this long unused (ids then go stale)


def _wlr_id(serial: int) -> str:
    return "i%d-%s" % (serial, _hash("%s:%d" % (_TOKEN, serial), 4))


def _positional_ids(ents: list[dict]):
    """Fallback ids for windows without a stable protocol identifier (see _WIN_ID_DOC)."""
    order = "\0".join(d["app_id"] for d in ents)
    for i, d in enumerate(ents):
        if not d.get("id"):
            d["id"] = "i%d-%s" % (i, _hash(order + "\1" + d["title"], 4))
            d["id_scope"] = "listing"


def list_windows() -> list[dict]:
    """Open top-level windows.

    Every entry has id, title, app_id, focused, minimized, maximized, fullscreen
    (a state is None when the compositor protocol cannot report it, never a guess).
    Entries whose id is only a list position also have "id_scope": "listing" (_WIN_ID_DOC).
    X11 entries also carry x, y, width, height (screen pixels of the client area).
    """
    return [d for _h, d in _entries()]


def _entries() -> list[tuple]:
    st = env.session_type()
    if st == "x11":
        return _x11_entries()
    if st == "wayland":
        return _wl_entries()
    raise AppError("not supported: no graphical session detected")


# ------------------------------------------------------------------ Wayland
class _NoToplevelProtocol(AppError):
    """The compositor offers no toplevel protocol (GNOME, KDE Plasma 6): the D-Bus bridges are tried."""


def _no_protocol_msg() -> str:
    from . import deskbridge
    d = env.desktop()
    if d == "gnome":
        why = deskbridge.why_unavailable("gnome")
        return ("not supported on GNOME Wayland: Mutter exposes no toplevel-window protocol (neither "
                "ext-foreign-toplevel-list nor wlr-foreign-toplevel) and the optional Steel Hand GNOME "
                "extension is not active%s (install it with ./install.sh --gnome-extension, then log out and in)"
                % ((": " + why[:200]) if why else ""))
    why = deskbridge.why_unavailable("kwin") if d == "kde" else ""
    return ("not supported: this Wayland compositor (%s) exposes neither ext_foreign_toplevel_list_v1 nor "
            "zwlr_foreign_toplevel_manager_v1%s" % (env.compositor() or "unknown",
                                                    (" and KWin scripting is unavailable: " + why[:200]) if why else ""))


def _bridge():
    from . import deskbridge
    return deskbridge.get()


def _bridge_id(br, raw: str) -> str:
    return "w" + _hash("%s:%s" % (br.kind, raw), 8)


def _bridge_entries(br) -> list[tuple]:
    from . import deskbridge
    try:
        wins = br.windows()
    except deskbridge.BridgeError as e:
        raise AppError("list_windows failed (%s): %s" % (br.method, e))
    out = []
    for w in wins:
        d = _public(w["title"], w["app_id"], {k: w.get(k) for k in _STATE_KEYS})
        for k in _STATE_KEYS:                # the bridge may not know a state: None, never a guess
            if w.get(k) is None:
                d[k] = None
        d["id"] = _bridge_id(br, w["raw"])
        out.append((w["raw"], d))
    return out


def _bridge_focus(br, query: str | None, wid: str | None) -> dict:
    from . import deskbridge
    raw, d = _select(_bridge_entries(br), query, wid)
    try:
        if not br.activate(raw):
            raise AppError("asked the compositor to focus %r, but the window closed before it could be "
                           "focused" % d["title"])
    except deskbridge.BridgeError as e:
        raise AppError("focus_window failed (%s): %s" % (br.method, e))
    deadline = time.monotonic() + 2.5
    while True:
        for raw2, d2 in _bridge_entries(br):
            if raw2 == raw and d2["focused"]:
                return {"focused": True, "title": d2["title"], "app_id": d2["app_id"], "id": d2["id"],
                        "method": br.method}
        if time.monotonic() > deadline:
            raise AppError("asked the compositor to focus %r but it did not report the window as focused"
                           % d["title"])
        time.sleep(0.05)


class _WlWindows:
    """One snapshot of the compositor's toplevel list."""

    def __init__(self):
        try:
            self.w = _wl.Wl()
        except _wl.Unavailable as e:
            raise AppError("list_windows: cannot connect to Wayland compositor: %s" % e)
        self.mode = ""
        self.tl: dict[int, dict] = {}
        self.order: list[int] = []
        self.cos: dict[int, int] = {}      # cosmic handle id -> ext handle id
        self.cos_of: dict[int, int] = {}   # ext handle id -> cosmic handle id
        self.cos_seen: set[int] = set()
        self.lst = self.info = self.wlr = 0
        self.seat = 0
        self.finished = False

    def close(self):
        self.w.close()

    def load(self):
        w, g = self.w, self.w.globals
        try:
            if "ext_foreign_toplevel_list_v1" in g and "zcosmic_toplevel_info_v1" in g and g["zcosmic_toplevel_info_v1"][1] >= 2:
                self.mode = "cosmic"
                self.lst = w.bind("ext_foreign_toplevel_list_v1", 1)
                self.info = w.bind("zcosmic_toplevel_info_v1", 3)
                w.roundtrip(self._on_ev)
                for h in list(self.order):
                    c = w.new_id()
                    self.cos[c] = h
                    self.cos_of[h] = c
                    w.send(self.info, 1, struct.pack("<II", c, h))  # get_cosmic_toplevel
                self._wait_states()
            elif "zwlr_foreign_toplevel_manager_v1" in g:
                self.mode = "wlr"
                self.wlr = w.bind("zwlr_foreign_toplevel_manager_v1", 3)
                w.roundtrip(self._on_ev)
                w.roundtrip(self._on_ev)
            elif "ext_foreign_toplevel_list_v1" in g:
                self.mode = "ext"
                self.lst = w.bind("ext_foreign_toplevel_list_v1", 1)
                w.roundtrip(self._on_ev)
                w.roundtrip(self._on_ev)
            else:
                self._unsupported()
        except (_wl.Unavailable, OSError, EOFError, struct.error) as e:
            raise AppError("list_windows failed: %s" % e)

    def _wait_states(self, timeout: float = 2.0):
        """cosmic-comp answers get_cosmic_toplevel asynchronously (after the roundtrip), so wait
        until every handle has delivered its state event (always sent, possibly empty)."""
        deadline = time.monotonic() + timeout
        self.w.roundtrip(self._on_ev)
        while len(self.cos_seen) < len(self.cos):
            for oid, op, body in self.w.events():
                self._on_ev(oid, op, body)
            if len(self.cos_seen) >= len(self.cos):
                break
            left = deadline - time.monotonic()
            if left <= 0:
                break  # remaining windows keep states=None (unknown), never a guess
            self.w.read(left)

    def _unsupported(self):
        raise _NoToplevelProtocol(_no_protocol_msg())

    def _new(self, h):
        self.tl[h] = {"title": "", "app_id": "", "closed": False, "states": None, "identifier": "",
                      "serial": next(_SERIAL)}
        self.order.append(h)

    def refresh(self):
        """Kept-open connection (wlroots): apply what changed since the last look (new / closed toplevels,
        titles, states) and forget closed handles.  Raises AppError when the connection is gone."""
        try:
            self.w.roundtrip(self._on_ev)
        except (_wl.Unavailable, OSError, EOFError, struct.error) as e:
            raise AppError("the toplevel connection was lost: %s" % e)
        if self.finished:
            raise AppError("the compositor stopped the toplevel list")
        for h in [h for h in self.order if self.tl[h]["closed"]]:
            try:
                self.w.send(h, 7)                    # zwlr_foreign_toplevel_handle_v1.destroy
            except OSError:
                pass
            del self.tl[h]
            self.order.remove(h)

    def _on_ev(self, oid, op, body):
        tl = self.tl
        if self.mode in ("cosmic", "ext") and oid == self.lst and op == 0:
            self._new(struct.unpack("<I", body)[0])
        elif self.mode == "wlr" and oid == self.wlr and op == 0:
            self._new(struct.unpack("<I", body)[0])
        elif self.mode == "wlr" and oid == self.wlr and op == 1:
            self.finished = True                     # zwlr_foreign_toplevel_manager_v1.finished
        elif oid in tl:
            t = tl[oid]
            if self.mode == "wlr":  # zwlr_foreign_toplevel_handle_v1
                if op == 0:
                    t["title"] = _wl.rstr(body, 0)[0] or ""
                elif op == 1:
                    t["app_id"] = _wl.rstr(body, 0)[0] or ""
                elif op == 4:
                    t["states"] = set(_wl.rarray_u32(body, 0))
                elif op == 6:
                    t["closed"] = True
            else:  # ext_foreign_toplevel_handle_v1
                if op == 2:
                    t["title"] = _wl.rstr(body, 0)[0] or ""
                elif op == 3:
                    t["app_id"] = _wl.rstr(body, 0)[0] or ""
                elif op == 4:
                    t["identifier"] = _wl.rstr(body, 0)[0] or ""
                elif op == 0:
                    t["closed"] = True
        elif oid in self.cos and op == 8:  # zcosmic_toplevel_handle_v1.state
            tl[self.cos[oid]]["states"] = set(_wl.rarray_u32(body, 0))
            self.cos_seen.add(oid)

    # state enum (identical in zwlr_foreign_toplevel_handle_v1 and zcosmic_toplevel_handle_v1):
    # maximized=0 minimized=1 activated=2 fullscreen=3
    def entries(self) -> list[tuple]:
        out = []
        for h in self.order:
            t = self.tl[h]
            if t["closed"]:
                continue
            st = t["states"]
            states = None
            if st is not None:
                states = {"focused": 2 in st, "minimized": 1 in st, "maximized": 0 in st, "fullscreen": 3 in st}
            d = _public(t["title"], t["app_id"], states)
            if t["identifier"]:
                d["id"] = "w" + _hash(t["identifier"], 8)
            elif self.mode == "wlr":
                d["id"], d["id_scope"] = _wlr_id(t["serial"]), "process"
            out.append((h, d))
        _positional_ids([d for _h, d in out])
        return out


    METHOD = {"cosmic": "cosmic-toplevel-manager", "wlr": "wlr-foreign-toplevel"}

    def activate(self, h: int) -> str:
        """Ask the compositor to focus toplevel `h`; returns the method name.

        COSMIC: zcosmic_toplevel_manager_v1.activate(toplevel, seat).
        wlroots: zwlr_foreign_toplevel_handle_v1.unset_minimized (op 3, only when the window is
        reported minimised) then activate(seat) (op 4).  Both are only *requests*: the caller
        confirms the result from the compositor's own state events."""
        g = self.w.globals
        ok = "wl_seat" in g and (
            (self.mode == "cosmic" and "zcosmic_toplevel_manager_v1" in g and h in self.cos_of)
            or (self.mode == "wlr" and h in self.tl))
        if not ok:
            raise AppError("not supported: focusing windows needs zcosmic_toplevel_manager_v1 (COSMIC) or "
                           "zwlr_foreign_toplevel_manager_v1 (wlroots) on Wayland "
                           "(%s compositor, protocol mode %r)" % (env.compositor(), self.mode or "none"))
        minimized = 1 in (self.tl[h]["states"] or ())
        try:
            if not self.seat:
                self.seat = self.w.bind("wl_seat", 1)
            seat = self.seat
            if self.mode == "cosmic":
                mgr = self.w.bind("zcosmic_toplevel_manager_v1", 4)
                self.w.send(mgr, 2, struct.pack("<II", self.cos_of[h], seat))
            else:
                if minimized:
                    self.w.send(h, 3)                            # unset_minimized
                self.w.send(h, 4, struct.pack("<I", seat))       # activate(seat)
            self.w.roundtrip(self._on_ev)        # (kept-open connection: no event may be dropped)
        except (_wl.Unavailable, OSError, EOFError) as e:
            raise AppError("focus_window failed: %s" % e)
        return self.METHOD[self.mode]


def _wlr_drop():
    ww = _WLR["ww"]
    _WLR.update(ww=None, path=None)
    if ww is not None:
        try:
            ww.close()
        except OSError:
            pass


def _wl_snapshot() -> tuple:
    """-> (listing, kept).  On wlroots the connection is kept open (module-level): its toplevel handles,
    and with them the "i<n>" ids, stay valid while it lives (see _WIN_ID_DOC).  Other protocols: a
    fresh snapshot (kept False: the caller closes it).  Caller holds _WLR_LOCK."""
    ww, path = _WLR["ww"], env.wayland_socket()
    if ww is not None:
        if _WLR["path"] == path and time.monotonic() - _WLR["used"] <= _WLR_IDLE_S:
            try:
                ww.refresh()
                _WLR["used"] = time.monotonic()
                return ww, True
            except AppError:
                pass
        _wlr_drop()
    ww = _WlWindows()
    try:
        ww.load()
    except BaseException:
        ww.close()
        raise
    if ww.mode == "wlr":
        _WLR.update(ww=ww, path=path, used=time.monotonic())
        return ww, True
    return ww, False


def _wl_entries() -> list[tuple]:
    with _WLR_LOCK:
        try:
            ww, kept = _wl_snapshot()
        except _NoToplevelProtocol:
            br = _bridge()
            if br is None:
                raise AppError(_no_protocol_msg())
            return _bridge_entries(br)
        try:
            return ww.entries()
        finally:
            if not kept:
                ww.close()


# ------------------------------------------------------------------ X11 (EWMH)
def _x11_open():
    from . import _x11
    try:
        return _x11.Conn.open()
    except _x11.X11Error as e:
        raise AppError("list_windows: %s" % e)


def _x_title(c, win: int) -> str:
    t = c.get_text_property(win, "_NET_WM_NAME")
    if t:
        return t
    atype, fmt, v = c.get_property(win, "WM_NAME")
    if v is None or fmt != 8:
        return ""
    raw = bytes(v).split(b"\0")[0]
    return raw.decode("latin-1") if c.atom_name(atype) == "STRING" else raw.decode("utf-8", "replace")


def _x_client_of(c, top: int):
    """The client window under a root child (handles reparenting WMs without _NET_CLIENT_LIST)."""
    wm_state = c.atom("WM_STATE")
    if c.get_property(top, wm_state)[2] is not None:
        return top
    for kid in c.query_tree(top):
        if c.get_property(kid, wm_state)[2] is not None:
            return kid
    if c.get_property(top, "WM_CLASS")[2] is not None or c.get_property(top, "WM_NAME")[2] is not None \
            or c.get_property(top, "_NET_WM_NAME")[2] is not None:
        return top
    return None


def _x_subtree(c, win: int, depth: int = 2) -> set:
    out = {win}
    if depth:
        for k in c.query_tree(win):
            out |= _x_subtree(c, k, depth - 1)
    return out


def _x_has_ewmh_wm(c) -> bool:
    return c.get_window_list(c.root, "_NET_SUPPORTING_WM_CHECK") is not None \
        and c.get_window_list(c.root, "_NET_CLIENT_LIST") is not None


def _x11_collect(c):
    """-> (entries [(winid, dict)], ewmh: bool)"""
    from . import _x11
    ewmh_list = c.get_window_list(c.root, "_NET_CLIENT_LIST")
    ewmh = ewmh_list is not None
    if ewmh:
        wins = list(ewmh_list)
        active = (c.get_window_list(c.root, "_NET_ACTIVE_WINDOW") or [0])[0]
        if active > 1 and active not in wins:
            # i3 4.25 left a fullscreen client out of _NET_CLIENT_LIST (the list was empty while
            # that window was _NET_ACTIVE_WINDOW): list_windows said "No windows reported"
            a = c.attrs(active)
            if a is not None and a.map_state == _x11.IsViewable and not a.override_redirect:
                wins.append(active)
    else:  # no EWMH window manager (bare X server / minimal WM): walk the window tree
        wins = []
        for top in c.query_tree(c.root):
            a = c.attrs(top)
            if a is None or a.map_state != _x11.IsViewable or a.override_redirect:
                continue
            cl = _x_client_of(c, top)
            if cl is not None:
                wins.append(cl)
        active = 0
    focus_set = set()
    if not ewmh:
        f = c.input_focus()
        if f > 1:  # 0=None, 1=PointerRoot
            focus_set = {f}
    out = []
    for win in wins:
        a = c.attrs(win)
        if a is None:
            continue
        if ewmh:
            types = {c.atom_name(x) for x in (c.get_window_list(win, "_NET_WM_WINDOW_TYPE") or [])}
            if types & {"_NET_WM_WINDOW_TYPE_DOCK", "_NET_WM_WINDOW_TYPE_DESKTOP"}:
                continue
            ws = {c.atom_name(x) for x in (c.get_window_list(win, "_NET_WM_STATE") or [])}
            st = {
                "focused": win == active,
                "minimized": "_NET_WM_STATE_HIDDEN" in ws,
                "maximized": {"_NET_WM_STATE_MAXIMIZED_VERT", "_NET_WM_STATE_MAXIMIZED_HORZ"} <= ws,
                "fullscreen": "_NET_WM_STATE_FULLSCREEN" in ws,
            }
        else:
            _t, _f, wm_state = c.get_property(win, "WM_STATE")
            st = {
                "focused": bool(focus_set & _x_subtree(c, win)) if focus_set else False,
                "minimized": bool(wm_state) and wm_state[0] == 3,  # IconicState
                "maximized": False, "fullscreen": False,
            }
        inst, cls = c.get_wm_class(win)
        d = _public(_x_title(c, win), cls or inst, st)
        d["id"] = "0x%x" % win
        x, y = c.root_origin(win)
        d.update({"x": x, "y": y, "width": a.width, "height": a.height})
        out.append((win, d))
    c.take_errors()  # windows that vanished mid-walk raise X errors we deliberately ignore
    return out, ewmh


def _x11_entries() -> list[tuple]:
    c = _x11_open()
    try:
        return _x11_collect(c)[0]
    finally:
        c.close()


# ------------------------------------------------------------------ focus
def _pick(entries: list[tuple], query: str):
    q = query.strip().casefold()
    best, cands = 0, []
    for h, d in entries:
        title, app = d["title"].casefold(), d["app_id"].casefold()
        if q in (title, app):
            sc = 3
        elif title.startswith(q) or app.startswith(q):
            sc = 2
        elif q in title or q in app:
            sc = 1
        else:
            continue
        if sc > best:
            best, cands = sc, []
        if sc == best:
            cands.append((h, d))
    if not cands:
        raise AppError("no window matches %r. Open windows: %s" % (query, _cands(entries, 12)))
    if len(cands) > 1:
        raise AppError("%r matches %d windows, be more specific or pass one of these ids as focus_window's "
                       "id: %s" % (query, len(cands), _cands(cands, 8)))
    return cands[0]


def _cands(entries: list[tuple], n: int) -> str:
    return "; ".join("id=%s %r (%s)" % (d.get("id", "?"), d["title"], d["app_id"])
                     for _h, d in entries[:n]) or "none"


def _by_id(entries: list[tuple], wid: str):
    hits = [e for e in entries if e[1].get("id") == wid]
    if len(hits) != 1:
        raise AppError("no open window has id %r (closed, or the id is stale or unknown); nothing was focused. "
                       "Call list_windows for current ids. Open windows: %s" % (wid, _cands(entries, 12)))
    return hits[0]


def _select(entries: list[tuple], query: str | None, wid: str | None):
    return _by_id(entries, wid) if wid is not None else _pick(entries, query)


def focus_window(query: str | None = None, *, id: str | None = None) -> dict:  # noqa: A002
    """Bring a window to the foreground and give it focus: the one whose title or app_id matches
    `query`, or the one whose list_windows "id" equals `id` (exactly one of the two).

    Matching is case-insensitive (exact > prefix > substring); more than one best match
    raises AppError listing the candidates with their ids.  An id that matches no current window
    raises AppError and nothing is focused.  Returns {"focused": True, "title", "app_id", "id",
    "method"} only after the window manager / compositor has *reported* the window as focused;
    otherwise AppError.  Supported: X11 (EWMH _NET_ACTIVE_WINDOW, or XSetInputFocus without a WM),
    COSMIC, wlroots compositors with zwlr_foreign_toplevel_manager_v1 (sway, labwc and Wayfire
    verified; Hyprland and others untested), KDE Plasma through KWin scripting, and GNOME with the
    optional Steel Hand extension (steelhand.deskbridge; a minimised window is un-minimised).
    """
    if id is not None:
        if query is not None:
            raise AppError("pass either a window query or an id, not both")
        if not isinstance(id, str) or not id.strip():
            raise AppError("empty window id")
        id = id.strip()
    elif not isinstance(query, str) or not query.strip():
        raise AppError("empty window query")
    st = env.session_type()
    if st == "x11":
        return _x11_focus(query, id)
    if st == "wayland":
        return _wl_focus(query, id)
    raise AppError("not supported: no graphical session detected")


def _x11_focus(query: str | None, wid: str | None = None) -> dict:
    from . import _x11
    c = _x11_open()
    try:
        entries, ewmh = _x11_collect(c)
        win, d = _select(entries, query, wid)
        if ewmh and c.atom("_NET_ACTIVE_WINDOW", only_if_exists=True):
            cur = (c.get_window_list(c.root, "_NET_ACTIVE_WINDOW") or [0])[0]
            # source indication 2 = pager: honoured by WMs that block focus stealing from "applications"
            c.send_client_message(win, "_NET_ACTIVE_WINDOW", [2, _x11.CurrentTime, cur])
            method = "ewmh"
        else:
            c.L.XRaiseWindow(c.dpy, win)
            c.L.XSetInputFocus(c.dpy, win, _x11.RevertToParent, _x11.CurrentTime)
            c.flush()
            method = "xsetinputfocus"
        deadline = time.monotonic() + 2.0
        ok = False
        while True:
            c.take_errors()
            if method == "ewmh":
                ok = (c.get_window_list(c.root, "_NET_ACTIVE_WINDOW") or [0])[0] == win
            else:
                ok = c.input_focus() in _x_subtree(c, win)
            if ok or time.monotonic() > deadline:
                break
            time.sleep(0.05)
        if not ok:
            raise AppError("asked the window manager to focus %r but it did not become the active window "
                           "(focus-stealing prevention?)" % d["title"])
        return {"focused": True, "title": d["title"], "app_id": d["app_id"], "id": d["id"], "method": method}
    finally:
        c.close()


def _wl_focus(query: str | None, wid: str | None = None) -> dict:
    with _WLR_LOCK:
        try:
            ww, kept = _wl_snapshot()
        except _NoToplevelProtocol:
            br = _bridge()
            if br is None:
                raise AppError(_no_protocol_msg())
            return _bridge_focus(br, query, wid)
        try:
            ents = ww.entries()
            h, d = _select(ents, query, wid)
            method = ww.activate(h)
        finally:
            if not kept:
                ww.close()
    deadline = time.monotonic() + 2.5
    while True:
        with _WLR_LOCK:
            if kept:
                # wlroots: watch the SAME handle on the kept connection (the title may change on focus)
                cur, _k = _wl_snapshot()
                t = cur.tl.get(h) if cur is ww else None
                if t is None:
                    raise AppError("asked the compositor to focus %r, but the window closed (or the toplevel "
                                   "connection was lost) before it was reported as focused" % d["title"])
                if 2 in (t["states"] or ()):
                    return {"focused": True, "title": t["title"], "app_id": t["app_id"], "id": d["id"],
                            "method": method}
            else:
                cur = _WlWindows()
                try:
                    cur.load()
                    for _h2, d2 in cur.entries():
                        # handle numbers are per connection: re-find the window by its id (a hash of the
                        # protocol's stable identifier, not of the title)
                        if d2["id"] == d["id"] and d2["focused"]:
                            return {"focused": True, "title": d2["title"], "app_id": d2["app_id"],
                                    "id": d2["id"], "method": method}
                finally:
                    cur.close()
        if time.monotonic() > deadline:
            raise AppError("asked the compositor to focus %r but it did not report the window as focused" % d["title"])
        time.sleep(0.1)


if __name__ == "__main__":
    if len(sys.argv) >= 5 and sys.argv[1] == "--launch":
        sys.exit(_launch_main(sys.argv[2:]))
    sys.exit(2)
