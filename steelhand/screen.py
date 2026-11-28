"""Screen capture for Steel Hand (any Linux desktop, stdlib + PyGObject only).

A chain of capture backends is tried in a per-environment order; the first one that
yields a decodable full-desktop image wins and is remembered (it is tried first
next time; if it fails later the whole chain is re-probed).

  portal            org.freedesktop.portal.Screenshot over D-Bus (GNOME/KDE/COSMIC/...)
  gnome-shell       org.gnome.Shell.Screenshot D-Bus (often restricted on recent GNOME)
  gnome-screenshot  CLI (Wayland: GNOME with gnome-shell's Screenshot service only; X11: any)
  spectacle         KDE CLI, background, no notification (Wayland: KDE only; X11: any)
  grim              wlroots (and others with wlr-screencopy)
  ext-image-copy    built in: ext-image-copy-capture-v1 output frames over the raw Wayland socket
                    (Mir/Miriway = Fedora's LXQt Wayland session, sway >= 1.12, niri, cosmic-comp)
  cosmic-screenshot COSMIC CLI (COSMIC Wayland only)
  xlib              native ctypes XGetImage on the root window (X11 sessions only!)
  import / scrot / maim / xfce4-screenshooter   X11 CLI tools (X11 sessions only)
  custom            STEELHAND_SCREENSHOT_CMD="cmd ... {file}"

Overrides: STEELHAND_SCREENSHOT_BACKEND=<name> forces one backend,
STEELHAND_SCREENSHOT_CMD adds a user command that is tried first.
The portal backend runs in a separate "portal broker" process (see _broker_main), so a
permission dialog answered after the server exited still has its screenshot deleted;
STEELHAND_PORTAL_BROKER=0 keeps the portal calls in-process.
The X11 backends are never used in a Wayland session (the XWayland root window is
black or partial there).  Every backend has a short timeout and the chain shares one
budget (_CHAIN_BUDGET), so a capture that cannot succeed fails fast with an error that
names each backend tried and why it failed.  Nothing here ever writes to stdout.
"""
from __future__ import annotations

import json
import os
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, Gio, GLib  # noqa: E402

from . import env  # noqa: E402


class ScreenError(Exception):
    pass


# Time limits.  A capture that cannot succeed must fail within seconds, never stall the model
# (each tool call has a ~100 s budget): every backend gets a short timeout, and the whole chain
# shares one budget -- backends left when it is used up are skipped (and named in the error).
_PORTAL_TIMEOUT = 10.0          # steady state: the portal answers in well under a second
_PORTAL_FIRST_TIMEOUT = 30.0    # GNOME/KDE may show a one-time permission dialog on the first call
_PORTAL_CALL_TIMEOUT = 5.0      # the Screenshot() D-Bus call itself (no portal -> fails at once)
_CLI_TIMEOUT = 6.0              # one CLI tool (grim ~0.1 s, spectacle/gnome-screenshot ~1-2 s)
_DBUS_TIMEOUT = 5.0             # org.gnome.Shell.Screenshot
_CHAIN_BUDGET = 35.0            # everything together (covers a first-call portal dialog + one tool)
_lock = threading.Lock()
_size_cache: tuple[int, int] | None = None
_counter = 0
_portal_ok_once = False

# backend bookkeeping (guarded by _lock)
_active: str | None = None
_tried: dict[str, str] = {}
_budget_end: float | None = None   # monotonic deadline of the capture in progress


# --------------------------------------------------------------------------- helpers
def _private_dir() -> str:
    base = os.environ.get("XDG_RUNTIME_DIR")
    if not base or not os.path.isdir(base):
        base = None
    return tempfile.mkdtemp(prefix="steelhand-shot-", dir=base)


def _portal_timeout() -> float:
    if not _portal_ok_once and env.desktop() in ("gnome", "kde", "unknown"):
        return _PORTAL_FIRST_TIMEOUT
    return _PORTAL_TIMEOUT


def _within_budget(timeout: float) -> float:
    """timeout, shortened to what is left of the current capture's budget (>= 0.5 s)."""
    if _budget_end is None:
        return timeout
    return max(0.5, min(timeout, _budget_end - time.monotonic()))


def _tool_env() -> dict:
    e = dict(os.environ)
    e.pop("GDK_BACKEND", None)
    e.setdefault("XDG_RUNTIME_DIR", env.runtime_dir())
    if env.session_type() == "x11":
        d = env.x11_display()
        if d:
            e["DISPLAY"] = d
    else:
        ws = env.wayland_socket()
        if ws and "WAYLAND_DISPLAY" not in e:
            e["WAYLAND_DISPLAY"] = os.path.basename(ws)
    return e


def _run_tool(argv: list[str], timeout: float | None = None) -> tuple[int, str, str]:
    timeout = _within_budget(_CLI_TIMEOUT if timeout is None else timeout)
    try:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, errors="replace", env=_tool_env(), start_new_session=True)
    except OSError as e:
        raise ScreenError("cannot run %s: %s" % (argv[0], e))
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # the tool runs in its own session: end the whole group (helpers it started too), so a
        # hung capture leaves nothing behind
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            p.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        raise ScreenError("%s timed out after %.1f s" % (os.path.basename(argv[0]), timeout))
    return p.returncode, out or "", err or ""


def _file_tool(argv_tpl: list[str], tmpdir: str, ext: str = "png") -> str:
    """Run argv with {file} replaced by a fresh path inside tmpdir; return that path."""
    global _counter
    _counter += 1
    out = os.path.join(tmpdir, "shot-%d.%s" % (_counter, ext))
    argv = [out if a == "{file}" else a for a in argv_tpl]
    exe = shutil.which(argv[0])
    if not exe:
        raise ScreenError("%s not found" % argv[0])
    argv[0] = exe
    rc, _o, err = _run_tool(argv)
    if rc != 0 or not os.path.exists(out) or os.path.getsize(out) == 0:
        raise ScreenError("%s failed (rc=%s): %s" % (os.path.basename(exe), rc, err.strip()[:300] or "no output file"))
    return out


_LATE_REPLY_WAIT_S = 900.0
_PROBE_LATE_REPLY_WAIT_S = 3600.0   # the --doctor probe process lingers this long for a late answer
_late_threads: list = []


def _uri_path(uri) -> str | None:
    if not isinstance(uri, str) or not uri.startswith("file:"):
        return None
    return urllib.parse.unquote(urllib.parse.urlparse(uri).path)


def _delete_portal_file(code, data) -> None:
    """Delete the file a (late, unwanted) portal Response points at."""
    path = _uri_path(data.get("uri")) if code == 0 and isinstance(data, dict) else None
    if path:
        try:
            os.unlink(path)
        except OSError:
            pass


def _reap_late_portal_reply(bus, handle: str, wait_s: float | None = None) -> threading.Thread:
    """A timed-out portal request stays open (its permission dialog must stay answerable).  When
    the human approves it later, the portal still writes the screenshot -- on GNOME into
    ~/Pictures -- and nobody would read or delete it.  Wait for that late reply in the background
    and delete the file.  Returns once the thread listens, so no reply can slip through."""
    ready = threading.Event()
    if wait_s is None:
        wait_s = _LATE_REPLY_WAIT_S

    def run():
        ctx = GLib.MainContext.new()
        ctx.push_thread_default()
        sub = None
        try:
            loop = GLib.MainLoop.new(ctx, False)

            def on_response(_c, _s, _p, _i, _sig, params):
                try:
                    _delete_portal_file(*params.unpack())
                except Exception:  # noqa: BLE001
                    pass
                loop.quit()

            sub = bus.signal_subscribe("org.freedesktop.portal.Desktop", "org.freedesktop.portal.Request",
                                       "Response", handle, None, Gio.DBusSignalFlags.NONE, on_response)
            tsrc = GLib.timeout_source_new(int(wait_s * 1000))
            tsrc.set_callback(lambda *_a: loop.quit() or False)
            tsrc.attach(ctx)
            ready.set()
            loop.run()
            tsrc.destroy()
        finally:
            ready.set()
            if sub is not None:
                bus.signal_unsubscribe(sub)
            ctx.pop_thread_default()

    t = threading.Thread(target=run, name="steelhand-portal-late-reply", daemon=True)
    t.start()
    _late_threads[:] = [x for x in _late_threads if x.is_alive()] + [t]
    ready.wait(5)
    return t


def pending_late_replies() -> int:
    """Timed-out portal requests whose answer is still awaited (e.g. an open permission dialog):
    this process's reapers plus those of the portal broker (asked with a short, bounded status
    request; its last reported count when it is busy or does not answer) and of brokers already
    let go that are still alive."""
    n = sum(1 for t in _late_threads if t.is_alive())
    if _IN_HELPER:
        return n
    for ob in list(_old_brokers):
        if ob.proc.poll() is None:
            n += ob.pending
    b = _broker
    if b is not None and b.proc.poll() is None:
        if _broker_lock.acquire(timeout=1.0):
            try:
                if _broker is b:
                    try:
                        r = b.call({"op": "status"}, time.monotonic() + 2.0)
                        b.pending = int(r.get("pending") or 0)
                    except (_BrokerUnavailable, TimeoutError):
                        _broker_drop()
            finally:
                _broker_lock.release()
        n += b.pending
    return n


# --------------------------------------------------------------------------- portal broker
# xdg-desktop-portal sends Request.Response as a unicast signal to the *requesting connection*,
# and Request.Close is blocked on GNOME until the dialog is answered.  So a reaper for a request
# whose permission dialog is still open has to live in the process that made the request -- and
# an in-process reaper dies with the server (stdin EOF, SIGTERM, SIGKILL...), after which a late
# approval leaves ~/Pictures/Screenshot*.png behind.  Hence the server makes its portal calls
# through a lazily started child in its own session (no terminal, only a socket to the server):
# when the socket hits EOF the broker exits at once if nothing is pending, otherwise it stays
# until every late reply arrived (deleting its file) or _LATE_REPLY_WAIT_S passed.  If it cannot
# start or dies, the capture falls back to the in-process path; the next capture starts it anew.
_BROKER_START_TIMEOUT = 5.0     # python + gi startup; the broker says hello when ready
_BROKER_START_COOLDOWN = 30.0   # after a start that timed out (with full time), skip the broker
_BROKER_REPLY_SLACK = 1.0       # broker: a capture finished later than this past its limit is dropped
_BROKER_REPLY_GRACE = 2.0       # server: waits this long past reply_by for the (error) reply
_BROKER_PARENT_POLL_S = 5.0     # broker: also checks that the server is still its parent
_IN_HELPER = False              # True inside the --doctor probe child and the broker (no recursion)
_broker_lock = threading.Lock()  # serialises the socket protocol
_broker = None                  # _Broker | None
_old_brokers: list = []         # let go (socket closed) but maybe still reaping late replies
_broker_seq = 0
_broker_cooldown_until = 0.0


class _BrokerUnavailable(Exception):
    """The broker could not be started or went away: use the in-process path."""


class _Broker:
    def __init__(self, proc, sock):
        self.proc, self.sock, self.buf, self.pending = proc, sock, b"", 0

    def send(self, msg: dict, deadline: float) -> None:
        left = deadline - time.monotonic()
        if left <= 0:
            raise _BrokerUnavailable("no time left to reach the portal broker")
        try:
            self.sock.settimeout(left)
            self.sock.sendall((json.dumps(msg) + "\n").encode())
        except (OSError, AttributeError) as e:
            raise _BrokerUnavailable("the portal broker is unreachable: %s" % e)

    def recv(self, deadline: float) -> dict:
        """Next message.  TimeoutError at the deadline, _BrokerUnavailable on EOF/garbage."""
        while b"\n" not in self.buf:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            try:
                if not select.select([self.sock], [], [], left)[0]:
                    continue
                self.sock.settimeout(max(0.05, left))
                chunk = self.sock.recv(65536)
            except socket.timeout:
                continue
            except (OSError, ValueError, AttributeError) as e:
                raise _BrokerUnavailable("the portal broker is unreachable: %s" % e)
            if not chunk:
                raise _BrokerUnavailable("the portal broker (pid %d) exited" % self.proc.pid)
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        try:
            msg = json.loads(line.decode())
        except ValueError:
            msg = None
        if not isinstance(msg, dict):
            raise _BrokerUnavailable("the portal broker sent a garbled reply")
        return msg

    def call(self, msg: dict, deadline: float) -> dict:
        global _broker_seq
        _broker_seq += 1
        msg = dict(msg, id=_broker_seq)
        self.send(msg, deadline)
        while True:
            r = self.recv(deadline)
            if r.get("id") == msg["id"]:
                return r
            if isinstance(r.get("path"), str):   # a stale answer nobody waits for any more
                _delete_portal_file(0, {"uri": "file://" + urllib.parse.quote(r["path"])})

    def close(self) -> None:
        s, self.sock = self.sock, None
        if s is not None:
            try:
                s.close()
            except OSError:
                pass

    def kill(self) -> None:
        """Only for a broker that never got a capture request (nothing can be pending)."""
        self.close()
        try:
            self.proc.kill()
            self.proc.wait(1)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _helper_env() -> dict:
    """Environment for a helper `python -m steelhand.screen ...` child (finds this package)."""
    pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    penv = dict(os.environ)
    penv["PYTHONPATH"] = pkg_parent + (os.pathsep + penv["PYTHONPATH"] if penv.get("PYTHONPATH") else "")
    return penv


def _broker_wanted() -> bool:
    return (not _IN_HELPER and os.environ.get("STEELHAND_PORTAL_BROKER", "1") != "0"
            and time.monotonic() >= _broker_cooldown_until)


def _broker_start() -> _Broker:
    global _broker_cooldown_until
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        cfd = child.fileno()
        proc = subprocess.Popen(
            [sys.executable, "-m", "steelhand.screen", "--portal-broker", str(cfd), repr(float(_LATE_REPLY_WAIT_S))],
            pass_fds=(cfd,), close_fds=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, env=_helper_env(), cwd="/", start_new_session=True)
    except OSError as e:
        parent.close()
        raise _BrokerUnavailable("could not start the portal broker: %s" % e)
    finally:
        child.close()
    b = _Broker(proc, parent)
    wait = _within_budget(_BROKER_START_TIMEOUT)
    try:
        hello = b.recv(time.monotonic() + wait)
        if not hello.get("hello"):
            raise _BrokerUnavailable("the portal broker sent no hello")
    except TimeoutError:
        b.kill()
        if wait >= _BROKER_START_TIMEOUT:
            _broker_cooldown_until = time.monotonic() + _BROKER_START_COOLDOWN
        raise _BrokerUnavailable("the portal broker did not start within %.1f s" % wait)
    except _BrokerUnavailable:
        b.kill()
        raise
    return b


def _broker_drop() -> None:
    """Let the current broker go (caller holds _broker_lock).  Never kills it: it may still be
    waiting for a late portal reply, and it exits on its own once its socket is closed."""
    global _broker
    b, _broker = _broker, None
    if b is not None:
        b.close()
        _old_brokers.append(b)


def _reap_old_brokers() -> None:
    _old_brokers[:] = [b for b in _old_brokers if b.proc.poll() is None]


def _broker_capture(timeout: float, call_timeout: float) -> str:
    """One portal capture through the broker.  ScreenError for a portal failure (same messages as
    the in-process path), _BrokerUnavailable when the broker cannot be used."""
    global _broker
    with _broker_lock:
        _reap_old_brokers()
        if _broker is not None and (_broker.sock is None or _broker.proc.poll() is not None):
            _broker_drop()
        if _broker is None:
            _broker = _broker_start()
        b = _broker
        reply_by = time.monotonic() + call_timeout + timeout + _BROKER_REPLY_SLACK
        try:
            r = b.call({"op": "capture", "timeout": timeout, "call_timeout": call_timeout,
                        "reply_by": reply_by}, reply_by + _BROKER_REPLY_GRACE)
        except _BrokerUnavailable:
            _broker_drop()
            raise
        except TimeoutError:
            _broker_drop()
            raise ScreenError("the portal broker (pid %d) did not answer within %.0f s"
                              % (b.proc.pid, call_timeout + timeout + _BROKER_REPLY_SLACK + _BROKER_REPLY_GRACE))
        b.pending = int(r.get("pending") or 0)
        if isinstance(r.get("path"), str) and r["path"]:
            return r["path"]
        raise ScreenError(str(r.get("error") or "the portal broker returned no result"))


def close_broker() -> None:
    """Non-blocking: tell the broker the server is going away (it then exits, or first waits for
    pending late replies).  Optional -- process exit closes the socket just the same."""
    b = _broker
    s = b.sock if b is not None else None
    if s is not None:
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def _broker_handle(msg: dict) -> dict:
    op = msg.get("op")
    out: dict = {}
    if op == "capture":
        try:
            timeout, call_timeout = float(msg["timeout"]), float(msg["call_timeout"])
            reply_by = float(msg.get("reply_by") or 0)
            path = _portal_impl()(timeout, call_timeout)
            if reply_by and time.monotonic() > reply_by:   # the server has (nearly) given up
                _delete_portal_file(0, {"uri": "file://" + urllib.parse.quote(path)})
                out["error"] = "portal Screenshot answered too late (after %.0fs); retry" % timeout
            else:
                out["path"] = path
        except ScreenError as e:
            out["error"] = str(e)
        except Exception as e:  # noqa: BLE001
            out["error"] = "%s: %s" % (type(e).__name__, e)
    elif op != "status":
        out["error"] = "unknown broker request %r" % (op,)
    out["id"] = msg.get("id")
    out["pending"] = pending_late_replies()
    return out


def _broker_main(fd: int, late_wait_s: float) -> int:
    """The portal broker process: serve capture/status requests on the socket fd until EOF (the
    server exited, however) or the server stops being our parent; then wait at most late_wait_s
    for pending late replies (their reapers delete the files) and exit."""
    global _IN_HELPER, _LATE_REPLY_WAIT_S
    _IN_HELPER = True
    _LATE_REPLY_WAIT_S = late_wait_s
    sock = socket.socket(fileno=fd)
    sock.setblocking(True)
    ppid = os.getppid()

    def send(m: dict) -> bool:
        try:
            sock.sendall((json.dumps(m) + "\n").encode())
            return True
        except OSError:
            return False

    alive = send({"hello": 1, "pid": os.getpid()})
    buf = b""
    while alive:
        try:
            ready = select.select([sock], [], [], _BROKER_PARENT_POLL_S)[0]
            if not ready:
                if os.getppid() != ppid:
                    break
                continue
            chunk = sock.recv(65536)
        except OSError:
            break
        if not chunk:
            break
        buf += chunk
        while alive and b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            try:
                msg = json.loads(line.decode())
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            reply = _broker_handle(msg)
            if not send(reply):
                if reply.get("path"):   # nobody will read (and delete) it
                    _delete_portal_file(0, {"uri": "file://" + urllib.parse.quote(reply["path"])})
                alive = False
    try:
        sock.close()
    except OSError:
        pass
    # every reaper ends by itself late_wait_s after its request timed out (before this EOF); the
    # deadline here is only a safety net, with a little grace so a reaper is not cut off mid-delete
    end = time.monotonic() + late_wait_s + 2.0
    for t in list(_late_threads):
        t.join(max(0.0, end - time.monotonic()))
    return 0


# --------------------------------------------------------------------------- backends
def _portal_impl():
    """The in-process portal capture.  STEELHAND_FAKE_PORTAL (test-only, tests/test_portal_broker.py)
    selects the fixed fake steelhand._fakes.fake_portal_capture instead -- nothing else can be named."""
    if os.environ.get("STEELHAND_FAKE_PORTAL"):
        from . import _fakes
        return _fakes.fake_portal_capture
    return _portal_capture_inproc


def _portal_capture() -> str:
    """Returns path of PNG written by the portal backend (caller deletes it).  Runs through the
    portal broker when possible (see above), else in this process."""
    global _portal_ok_once
    timeout = _within_budget(_portal_timeout())
    call_timeout = _within_budget(_PORTAL_CALL_TIMEOUT)
    path = None
    if _broker_wanted():
        try:
            path = _broker_capture(timeout, call_timeout)
        except _BrokerUnavailable:
            path = None
    if path is None:
        path = _portal_impl()(_within_budget(timeout), _within_budget(call_timeout))
    _portal_ok_once = True
    return path


def _portal_capture_inproc(timeout: float, call_timeout: float) -> str:
    """The portal Screenshot call on this process's own D-Bus connection."""
    global _counter
    _counter += 1
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    sender = bus.get_unique_name()[1:].replace(".", "_")
    token = "steelhand_%d_%d_%d" % (os.getpid(), int(time.time() * 1000), _counter)
    req_path = "/org/freedesktop/portal/desktop/request/%s/%s" % (sender, token)

    ctx = GLib.MainContext.new()
    ctx.push_thread_default()
    sub = None
    try:
        loop = GLib.MainLoop.new(ctx, False)
        result: dict = {}

        def on_response(_c, _s, _p, _i, _sig, params):
            result["r"] = params.unpack()
            loop.quit()

        sub = bus.signal_subscribe(
            "org.freedesktop.portal.Desktop", "org.freedesktop.portal.Request",
            "Response", req_path, None, Gio.DBusSignalFlags.NONE, on_response)
        opts = {
            "handle_token": GLib.Variant("s", token),
            "interactive": GLib.Variant("b", False),
            "modal": GLib.Variant("b", False),
        }
        try:
            ret = bus.call_sync(
                "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
                "org.freedesktop.portal.Screenshot", "Screenshot",
                GLib.Variant("(sa{sv})", ("", opts)), GLib.VariantType("(o)"),
                Gio.DBusCallFlags.NONE, int(max(0.1, call_timeout) * 1000), None)
        except GLib.Error as e:
            raise ScreenError("portal Screenshot call failed: %s" % e.message)
        handle = ret.unpack()[0]
        if handle != req_path:  # older portals ignore handle_token; resubscribe
            bus.signal_unsubscribe(sub)
            sub = bus.signal_subscribe(
                "org.freedesktop.portal.Desktop", "org.freedesktop.portal.Request",
                "Response", handle, None, Gio.DBusSignalFlags.NONE, on_response)
        timed_out = []

        def on_timeout():
            timed_out.append(1)
            loop.quit()
            return False

        # the source must live on *our* context (timeout_add_seconds would use the global default one)
        tsrc = GLib.timeout_source_new(max(100, int(timeout * 1000)))
        tsrc.set_callback(lambda *_a: on_timeout())
        tsrc.attach(ctx)
        if "r" not in result:
            loop.run()
        tsrc.destroy()
        if "r" not in result:
            try:
                _reap_late_portal_reply(bus, handle)
            except Exception:  # noqa: BLE001
                pass
            raise ScreenError("portal Screenshot timed out after %.0fs (if a permission dialog is showing, "
                              "approve the screenshot permission dialog, then retry)" % timeout)
        code, data = result["r"]
        if code != 0:
            raise ScreenError("portal Screenshot denied/cancelled (response=%d); if a permission dialog "
                              "appeared, approve the screenshot permission dialog and retry" % code)
        uri = data.get("uri")
        if not uri or not uri.startswith("file:"):
            raise ScreenError("portal Screenshot returned no file uri: %r" % (data,))
        return urllib.parse.unquote(urllib.parse.urlparse(uri).path)
    finally:
        if sub is not None:
            bus.signal_unsubscribe(sub)
        ctx.pop_thread_default()


def _cli_capture(tmpdir: str) -> str:
    """cosmic-screenshot CLI (same backend as the portal on COSMIC)."""
    exe = shutil.which("cosmic-screenshot")
    if not exe:
        raise ScreenError("cosmic-screenshot not found")
    rc, out, err = _run_tool([exe, "--interactive=false", "--modal=false", "--notify=false", "-s", tmpdir])
    path = out.strip().splitlines()[-1].strip() if out.strip() else ""
    if rc != 0 or not path or not os.path.exists(path):
        files = [os.path.join(tmpdir, f) for f in os.listdir(tmpdir)]
        if files:
            return files[0]
        raise ScreenError("cosmic-screenshot failed (rc=%s): %s" % (rc, err.strip()[:300]))
    return path


def _gnome_shell_capture(tmpdir: str) -> str:
    out = os.path.join(tmpdir, "gnome-shell.png")
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        r = bus.call_sync("org.gnome.Shell.Screenshot", "/org/gnome/Shell/Screenshot",
                          "org.gnome.Shell.Screenshot", "Screenshot",
                          GLib.Variant("(bbs)", (False, False, out)), GLib.VariantType("(bs)"),
                          Gio.DBusCallFlags.NONE, int(_within_budget(_DBUS_TIMEOUT) * 1000), None)
    except GLib.Error as e:
        raise ScreenError("org.gnome.Shell.Screenshot: %s" % e.message)
    ok, used = r.unpack()
    used = used or out
    if not ok or not os.path.exists(used):
        raise ScreenError("org.gnome.Shell.Screenshot reported failure")
    return used


def _spectacle_capture(tmpdir: str) -> str:
    try:
        return _file_tool(["spectacle", "-b", "-n", "-f", "-o", "{file}"], tmpdir)
    except ScreenError as e:
        if "not authorized" in str(e).lower() or "notauthorized" in str(e).lower():
            raise ScreenError("%s -- KWin only lets the spectacle binary named in an installed "
                              "org.kde.spectacle.desktop (X-KDE-DBUS-Restricted-Interfaces) take screenshots" % e)
        raise


def _custom_capture(tmpdir: str) -> str:
    cmd = os.environ.get("STEELHAND_SCREENSHOT_CMD", "").strip()
    if not cmd:
        raise ScreenError("STEELHAND_SCREENSHOT_CMD is not set")
    try:
        argv = shlex.split(cmd)
    except ValueError as e:
        raise ScreenError("STEELHAND_SCREENSHOT_CMD: %s" % e)
    if "{file}" not in " ".join(argv):
        raise ScreenError("STEELHAND_SCREENSHOT_CMD must contain {file} (the output image path)")
    global _counter
    _counter += 1
    out = os.path.join(tmpdir, "custom-%d.png" % _counter)
    argv = [a.replace("{file}", out) for a in argv]
    rc, _o, err = _run_tool(argv)
    if rc != 0 or not os.path.exists(out) or os.path.getsize(out) == 0:
        raise ScreenError("custom command failed (rc=%s): %s" % (rc, err.strip()[:300] or "no output file"))
    return out


def _xlib_capture(_tmpdir: str):
    if env.session_type() != "x11":
        raise ScreenError("X11 capture refused: not an X11 session (XWayland root windows are black/partial)")
    from . import _x11
    try:
        c = _x11.Conn.open()
    except _x11.X11Error as e:
        raise ScreenError("xlib: %s" % e)
    try:
        w, h, rgb = c.capture_root()
    except _x11.X11Error as e:
        raise ScreenError("xlib: %s" % e)
    finally:
        c.close()
    return GdkPixbuf.Pixbuf.new_from_bytes(GLib.Bytes.new(rgb), GdkPixbuf.Colorspace.RGB, False, 8, w, h, w * 3)


_ICC_CACHE: dict = {}       # wayland socket -> (monotonic time, offered?)


def _image_copy_available() -> bool:
    """The compositor offers ext-image-copy-capture + output capture sources (cached 30 s)."""
    if env.session_type() != "wayland":
        return False
    from . import _wl
    key = env.wayland_socket()
    hit = _ICC_CACHE.get(key)
    if hit is not None and time.monotonic() - hit[0] < 30.0:
        return hit[1]
    globs = env.wayland_globals() or []
    ok = _wl.ICM in globs and _wl.OSM in globs and "wl_shm" in globs
    _ICC_CACHE[key] = (time.monotonic(), ok)
    return ok


def _image_copy_capture(_tmpdir: str):
    """Every output through ext-image-copy-capture-v1 (no helper program, no dialog), stitched like a
    full-desktop capture: the logical layout at the largest output scale."""
    from . import _wl
    try:
        outs = _wl.capture_outputs(timeout=_within_budget(_CLI_TIMEOUT))
    except _wl.Unavailable as e:
        raise ScreenError("ext-image-copy-capture: %s" % e)

    def pixbuf(o):
        bw, bh = o["size"]
        rgb = _wl.to_rgb(o["data"], o["order"], o["stride"], bw, bh)
        return GdkPixbuf.Pixbuf.new_from_bytes(GLib.Bytes.new(rgb), GdkPixbuf.Colorspace.RGB, False, 8, bw, bh, bw * 3)
    if len(outs) == 1:
        return pixbuf(outs[0])
    k = max(o["size"][0] / float(o["rect"][2]) for o in outs)
    ux = min(o["rect"][0] for o in outs)
    uy = min(o["rect"][1] for o in outs)
    uw = max(o["rect"][0] + o["rect"][2] for o in outs) - ux
    uh = max(o["rect"][1] + o["rect"][3] for o in outs) - uy
    canvas = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, int(round(uw * k)), int(round(uh * k)))
    canvas.fill(0)
    for o in outs:
        pb = pixbuf(o)
        lx, ly, lw, lh = o["rect"]
        dx, dy = int(round((lx - ux) * k)), int(round((ly - uy) * k))
        dw = min(int(round(lw * k)), canvas.get_width() - dx)
        dh = min(int(round(lh * k)), canvas.get_height() - dy)
        if (pb.get_width(), pb.get_height()) == (dw, dh):
            pb.copy_area(0, 0, dw, dh, canvas, dx, dy)
        else:
            pb.scale(canvas, dx, dy, dw, dh, dx, dy, dw / float(pb.get_width()), dh / float(pb.get_height()),
                     GdkPixbuf.InterpType.BILINEAR)
    return canvas


def _x11_only(fn):
    def run(tmpdir):
        if env.session_type() != "x11":
            raise ScreenError("X11 tool refused: not an X11 session")
        return fn(tmpdir)
    return run


def _bus_name_owned(name: str) -> bool:
    """Does `name` have an owner on the session bus right now?  (True if that cannot be asked.)"""
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        r = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "NameHasOwner",
                          GLib.Variant("(s)", (name,)), GLib.VariantType("(b)"), Gio.DBusCallFlags.NONE, 1000, None)
        return bool(r.unpack()[0])
    except Exception:  # noqa: BLE001
        return True


def _desktop_tool(name: str, family: str, needs_bus_name: str | None = None):
    """A desktop's own CLI screenshot tool: usable on X11 anywhere (it reads the X root window),
    but on Wayland only inside that desktop.  Elsewhere it cannot work and only costs time:
    gnome-screenshot needs org.gnome.Shell.Screenshot (else it falls back to X11 and, on Weston /
    KWin, hung until its timeout); spectacle needs KWin's ScreenShot2; cosmic-screenshot
    is a front end for COSMIC's portal backend."""
    def available():
        if not env.which(name):
            return False
        if env.session_type() == "x11":
            return True
        if env.desktop() != family:
            return False
        # gnome-screenshot on Wayland is only a client of gnome-shell's Screenshot service: under a
        # bare Mutter (no shell) it hangs instead of failing
        return needs_bus_name is None or _bus_name_owned(needs_bus_name)
    return available


# name -> (capture(tmpdir) -> path | Pixbuf, available() -> bool)
# Entries look up module globals at call time so tests can patch them.
_REGISTRY = {
    "custom": (lambda t: _custom_capture(t), lambda: bool(os.environ.get("STEELHAND_SCREENSHOT_CMD", "").strip())),
    "portal": (lambda t: _portal_capture(), lambda: True),
    "gnome-shell": (lambda t: _gnome_shell_capture(t), lambda: env.desktop() in ("gnome", "unknown")),
    "gnome-screenshot": (lambda t: _file_tool(["gnome-screenshot", "-f", "{file}"], t),
                         _desktop_tool("gnome-screenshot", "gnome", needs_bus_name="org.gnome.Shell.Screenshot")),
    "spectacle": (lambda t: _spectacle_capture(t), _desktop_tool("spectacle", "kde")),
    "grim": (lambda t: _file_tool(["grim", "{file}"], t), lambda: bool(env.which("grim"))),
    "ext-image-copy": (lambda t: _image_copy_capture(t), lambda: _image_copy_available()),
    "cosmic-screenshot": (lambda t: _cli_capture(t), lambda: bool(env.which("cosmic-screenshot"))
                          and env.session_type() == "wayland" and env.desktop() == "cosmic"),
    "xlib": (lambda t: _xlib_capture(t), lambda: env.session_type() == "x11"),
    "import": (_x11_only(lambda t: _file_tool(["import", "-window", "root", "{file}"], t)),
               lambda: env.session_type() == "x11" and bool(env.which("import"))),
    "scrot": (_x11_only(lambda t: _file_tool(["scrot", "{file}"], t)),
              lambda: env.session_type() == "x11" and bool(env.which("scrot"))),
    "maim": (_x11_only(lambda t: _file_tool(["maim", "{file}"], t)),
             lambda: env.session_type() == "x11" and bool(env.which("maim"))),
    "xfce4-screenshooter": (_x11_only(lambda t: _file_tool(["xfce4-screenshooter", "-f", "-s", "{file}"], t)),
                            lambda: env.session_type() == "x11" and bool(env.which("xfce4-screenshooter"))),
}
BACKEND_NAMES = tuple(_REGISTRY)

_X11_CHAIN = ["xlib", "import", "scrot", "maim", "xfce4-screenshooter", "gnome-screenshot", "spectacle", "portal"]
_WAYLAND_CHAINS = {
    "cosmic": ["portal", "cosmic-screenshot", "grim"],
    "gnome": ["portal", "gnome-screenshot", "gnome-shell"],
    # KDE: the portal first -- xdg-desktop-portal-kde is itself authorised for KWin's ScreenShot2;
    # spectacle only works when KWin finds its installed .desktop file (X-KDE-DBUS-Restricted-
    # Interfaces), and is a heavier Qt start-up.  -b -n: background, no notification.
    "kde": ["portal", "spectacle", "grim"],
    "wlroots": ["grim", "ext-image-copy", "portal"],
}
# other Wayland compositors (Weston, unknown): only generic backends; the desktop-specific tools
# are filtered out by their availability checks anyway (see _desktop_tool)
_WAYLAND_REST = ["ext-image-copy", "portal", "grim", "gnome-shell"]


def _candidates() -> list[str]:
    """Every backend this session's chain would consider, available or not (for error messages)."""
    st = env.session_type()
    if st == "x11":
        return ["custom"] + _X11_CHAIN
    if st == "wayland":
        return ["custom"] + list(_WAYLAND_CHAINS.get(env.desktop(), [])) + _WAYLAND_REST
    return []


def _order() -> list[str]:
    """Candidate backends (available ones only) in the order they should be tried."""
    forced = (os.environ.get("STEELHAND_SCREENSHOT_BACKEND") or "").strip().lower()
    if forced:
        if forced not in _REGISTRY:
            raise ScreenError("unknown STEELHAND_SCREENSHOT_BACKEND %r (valid: %s)" % (forced, ", ".join(BACKEND_NAMES)))
        return [forced]
    st = env.session_type()
    if st == "x11":
        chain = list(_X11_CHAIN)
    elif st == "wayland":
        chain = list(_WAYLAND_CHAINS.get(env.desktop(), [])) + _WAYLAND_REST
    else:
        raise ScreenError("no graphical session detected (XDG_SESSION_TYPE=%r, no WAYLAND_DISPLAY/DISPLAY)"
                          % os.environ.get("XDG_SESSION_TYPE", ""))
    seen: list[str] = []
    for n in (["custom"] + chain):
        if n not in seen and _REGISTRY[n][1]():
            seen.append(n)
    return seen


def backend_info() -> dict:
    """Diagnostics: active backend, probe order, and why earlier backends failed."""
    try:
        order = _order()
    except ScreenError as e:
        order = []
        err = str(e)
    else:
        err = None
    return {"active": _active, "order": order, "failures": dict(_tried), "error": err,
            "session_type": env.session_type(), "desktop": env.desktop()}


def _all_black(pb) -> bool:
    """True if a 64x64 grid of sample pixels is entirely black (cheap; no full-frame scan)."""
    try:
        px = pb.get_pixels()
        w, h, rs, nc = pb.get_width(), pb.get_height(), pb.get_rowstride(), pb.get_n_channels()
        for j in range(64):
            row = min(h - 1, j * h // 64) * rs
            for i in range(64):
                o = row + min(w - 1, i * w // 64) * nc
                if px[o] or px[o + 1] or px[o + 2]:
                    return False
        return True
    except Exception:  # noqa: BLE001
        return False


def _load_pixbuf(res) -> "GdkPixbuf.Pixbuf":
    if isinstance(res, GdkPixbuf.Pixbuf):
        return res
    return GdkPixbuf.Pixbuf.new_from_file(res)


def _capture_pixbuf() -> "GdkPixbuf.Pixbuf":
    """Full-resolution frame as a Pixbuf. Serialised across threads."""
    global _size_cache, _active, _budget_end
    with _lock:
        order = _order()
        if _active in order:
            order = [_active] + [n for n in order if n != _active]
        if not order:
            raise ScreenError("no screenshot backend available for this session (%s/%s); install one of "
                              "grim, spectacle, gnome-screenshot, scrot, maim or set STEELHAND_SCREENSHOT_CMD"
                              % (env.session_type(), env.desktop()))
        tmpdir = _private_dir()
        paths: list[str] = []
        t0 = time.monotonic()
        _budget_end = t0 + _CHAIN_BUDGET
        try:
            errors = []
            black = None  # (name, pixbuf) of an all-black frame, used only if nothing better turns up
            for name in order:
                if time.monotonic() >= _budget_end - 0.5:
                    errors.append("%s: not tried, the %g s capture budget was used up" % (name, _CHAIN_BUDGET))
                    continue
                try:
                    res = _REGISTRY[name][0](tmpdir)
                    if isinstance(res, str):
                        paths.append(res)
                    pb = _load_pixbuf(res)
                    if pb.get_width() < 1 or pb.get_height() < 1:
                        raise ScreenError("empty image")
                except ScreenError as e:
                    errors.append("%s: %s" % (name, e))
                    _tried[name] = str(e)
                    continue
                except GLib.Error as e:
                    errors.append("%s: cannot decode image: %s" % (name, e.message))
                    _tried[name] = "cannot decode image: %s" % e.message
                    continue
                except Exception as e:  # noqa: BLE001
                    errors.append("%s: %s: %s" % (name, type(e).__name__, e))
                    _tried[name] = "%s: %s" % (type(e).__name__, e)
                    continue
                if _all_black(pb) and len(order) > 1:
                    black = black or (name, pb)
                    _tried[name] = "returned an entirely black frame"
                    errors.append("%s: entirely black frame" % name)
                    continue
                _tried.pop(name, None)
                _active = name
                _size_cache = (pb.get_width(), pb.get_height())
                return pb
            if black is not None:  # nothing better: the screen really may be black (locked / blanked)
                _active = black[0]
                _size_cache = (black[1].get_width(), black[1].get_height())
                return black[1]
            _active = None
            seen = set(order)
            missing = [n for n in _candidates() if n not in seen and n != "custom" and not seen.add(n)]
            raise ScreenError("screen capture failed after %.1f s on %s/%s; tried %s (%s)%s" % (
                time.monotonic() - t0, env.session_type(), env.desktop(), ", ".join(order), "; ".join(errors),
                "; not usable here (not installed, or not for this desktop): " + ", ".join(missing) if missing else ""))
        finally:
            _budget_end = None
            for p in paths:
                try:
                    os.unlink(p)
                except OSError:
                    pass
            shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------- sizing
def _fit(w: int, h: int, max_long_edge: int, allow_upscale: float = 1.0) -> tuple[int, int]:
    if max_long_edge < 1:
        raise ScreenError("max_long_edge must be >= 1")
    long = max(w, h)
    s = min(max_long_edge / long, allow_upscale)
    if s == 1.0:
        return w, h
    return max(1, round(w * s)), max(1, round(h * s))


def screen_size() -> tuple[int, int]:
    """Physical pixel size (w, h) of the captured desktop image. Cached."""
    if _size_cache is None:
        _capture_pixbuf()
    assert _size_cache is not None
    return _size_cache


def scaled_size(max_long_edge: int = 1568) -> tuple[int, int]:
    w, h = screen_size()
    return _fit(w, h, max_long_edge)


# --------------------------------------------------------------------------- encode
def _flatten(pb):
    """RGBA -> RGB (on black).  JPEG has no alpha, and gdk-pixbuf 2.44 with glycin (Fedora 45)
    writes an RGBA pixbuf as a GRAYSCALE JPEG, so JPEG encoding always gets an RGB pixbuf."""
    if not pb.get_has_alpha():
        return pb
    flat = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, pb.get_width(), pb.get_height())
    flat.fill(0x000000FF)
    pb.composite(flat, 0, 0, pb.get_width(), pb.get_height(), 0, 0, 1, 1,
                 GdkPixbuf.InterpType.NEAREST, 255)
    return flat


def _encode(pb, fmt: str, quality: int) -> tuple[bytes, str]:
    fmt = (fmt or "jpeg").lower()
    try:
        if fmt in ("jpeg", "jpg"):
            pb = _flatten(pb)
            ok, data = pb.save_to_bufferv("jpeg", ["quality"], [str(int(max(1, min(100, quality))))])
            mime = "image/jpeg"
        elif fmt == "png":
            ok, data = pb.save_to_bufferv("png", [], [])
            mime = "image/png"
        else:
            raise ScreenError("unsupported fmt %r (use 'jpeg' or 'png')" % fmt)
    except GLib.Error as e:
        raise ScreenError("image encode failed: %s" % e.message)
    if not ok:
        raise ScreenError("image encode failed")
    return bytes(data), mime


def _scale(pb, tw: int, th: int):
    if (tw, th) == (pb.get_width(), pb.get_height()):
        return pb
    shrinking = tw < pb.get_width() or th < pb.get_height()
    interp = GdkPixbuf.InterpType.HYPER if shrinking else GdkPixbuf.InterpType.BILINEAR
    out = pb.scale_simple(tw, th, interp)
    if out is None:
        raise ScreenError("image scale failed")
    return out


# --------------------------------------------------------------------------- public API
def screenshot(max_long_edge: int = 1568, fmt: str = "jpeg", quality: int = 80) -> tuple[bytes, str, int, int]:
    pb = _capture_pixbuf()
    tw, th = _fit(pb.get_width(), pb.get_height(), max_long_edge)
    out = _scale(pb, tw, th)
    data, mime = _encode(out, fmt, quality)
    return data, mime, out.get_width(), out.get_height()


def zoom(x0: float, y0: float, x1: float, y1: float, max_long_edge: int = 1568,
         fmt: str = "jpeg", quality: int = 85) -> tuple[bytes, str, int, int]:
    x0, x1 = sorted((float(x0), float(x1)))
    y0, y1 = sorted((float(y0), float(y1)))
    x0, y0 = max(0.0, x0), max(0.0, y0)
    x1, y1 = min(1.0, x1), min(1.0, y1)
    if x1 - x0 <= 0 or y1 - y0 <= 0:
        raise ScreenError("zoom rectangle is empty or outside 0..1")
    pb = _capture_pixbuf()
    W, H = pb.get_width(), pb.get_height()
    px0, py0 = int(round(x0 * W)), int(round(y0 * H))
    px1, py1 = int(round(x1 * W)), int(round(y1 * H))
    px1, py1 = min(W, max(px1, px0 + 1)), min(H, max(py1, py0 + 1))
    px0, py0 = min(px0, px1 - 1), min(py0, py1 - 1)
    sub = pb.new_subpixbuf(px0, py0, px1 - px0, py1 - py0)
    tw, th = _fit(sub.get_width(), sub.get_height(), max_long_edge, allow_upscale=2.0)
    out = _scale(sub, tw, th)
    data, mime = _encode(out, fmt, quality)
    return data, mime, out.get_width(), out.get_height()


def reencode(data: bytes, quality: int = 60) -> tuple[bytes, str, int, int]:
    """Re-encode an image (JPEG/PNG bytes) as JPEG at ``quality``, same pixel size -- used by the
    server to keep a tool result under its size budget without changing coordinates."""
    try:
        ld = GdkPixbuf.PixbufLoader()
        ld.write(data)
        ld.close()
        pb = ld.get_pixbuf()
    except GLib.Error as e:
        raise ScreenError("image decode failed: %s" % e.message)
    if pb is None:
        raise ScreenError("image decode failed")
    out, mime = _encode(pb, "jpeg", quality)
    return out, mime, pb.get_width(), pb.get_height()


# --------------------------------------------------------------------------- --doctor probe
def doctor_probe(max_long_edge: int = 1568, timeout: float | None = None) -> dict:
    """The --doctor capture check, run in a separate process that may outlive the doctor.

    A first portal capture on GNOME/KDE shows a permission dialog.  If nobody answers it before the
    capture times out, the request stays open; when the human approves it later the portal writes
    a screenshot (GNOME: ~/Pictures/Screenshot.png) for a request whose sender is gone.  In-process
    reapers die with the doctor, and org.freedesktop.portal.Request.Close does not help (GNOME's
    portal blocks it until the dialog is answered).  So the probe runs in a child that reports its
    result at once and, if a request is still open, stays alive (own session, no terminal I/O)
    until the dialog is answered -- deleting that file -- or _PROBE_LATE_REPLY_WAIT_S passes.
    Returns {"size", "scaled", "shot": {...}, "backend_info", "late_pending", "pid"} or "error"."""
    if timeout is None:
        timeout = 2 * _CHAIN_BUDGET + 10.0
    penv = _helper_env()
    r, w = os.pipe()
    try:
        p = subprocess.Popen([sys.executable, "-m", "steelhand.screen", "--probe", str(int(max_long_edge)), str(w)],
                             pass_fds=(w,), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, env=penv, cwd="/", start_new_session=True)
    except OSError as e:
        os.close(r)
        os.close(w)
        return {"error": "could not start the capture probe: %s" % e}
    os.close(w)
    buf = b""
    end = time.monotonic() + timeout
    try:
        while b"\n" not in buf:
            left = end - time.monotonic()
            if left <= 0:
                return {"error": "the capture probe (pid %d) did not answer within %.0f s" % (p.pid, timeout),
                        "pid": p.pid}
            if not select.select([r], [], [], left)[0]:
                continue
            chunk = os.read(r, 65536)
            if not chunk:
                break
            buf += chunk
    finally:
        os.close(r)
    try:
        res = json.loads(buf.split(b"\n", 1)[0].decode())
    except ValueError:
        return {"error": "the capture probe exited without a result (rc=%s)" % p.poll(), "pid": p.pid}
    if not res.get("late_pending"):
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            pass
    return res


def _probe_main(out_fd: int, max_long_edge: int) -> int:
    """Child side of doctor_probe(): capture, report one JSON line on out_fd, close it, then wait
    for the late answer of a request that timed out (the reaper deletes the file it brings)."""
    global _LATE_REPLY_WAIT_S, _IN_HELPER
    _LATE_REPLY_WAIT_S = _PROBE_LATE_REPLY_WAIT_S
    _IN_HELPER = True   # this child is the long-lived process: capture in-process, no broker
    res: dict = {"pid": os.getpid()}
    try:
        res["size"] = list(screen_size())
        res["scaled"] = list(scaled_size(max_long_edge))
        t0 = time.monotonic()
        data, mime, w, h = screenshot(max_long_edge)
        res["shot"] = {"w": w, "h": h, "mime": mime, "bytes": len(data), "s": round(time.monotonic() - t0, 2)}
    except Exception as e:  # noqa: BLE001
        res["error"] = "%s: %s" % (type(e).__name__, e)
    try:
        res["backend_info"] = backend_info()
    except Exception:  # noqa: BLE001
        pass
    res["late_pending"] = pending_late_replies()
    try:
        os.write(out_fd, (json.dumps(res, default=str) + "\n").encode())
    except OSError:
        pass
    finally:
        os.close(out_fd)
    for t in list(_late_threads):
        t.join()
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--probe":
        sys.exit(_probe_main(int(sys.argv[3]), int(sys.argv[2])))
    if len(sys.argv) == 4 and sys.argv[1] == "--portal-broker":
        # own session already (start_new_session); a stray ^C/hangup must not end it while a late
        # reply is pending -- it exits on socket EOF (+ at most the late-reply wait); SIGTERM works
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        from steelhand import screen as _canonical   # one module instance (the fakes import it too)
        sys.exit(_canonical._broker_main(int(sys.argv[2]), float(sys.argv[3])))
    sys.exit(2)
