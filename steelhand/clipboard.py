"""Clipboard access for Steel Hand on any Linux session (text only).

Backends, tried in this order per session type (the first that works is remembered):

 Wayland   wayland-data-control   raw ext_/zwlr_data_control protocol (needs no focus)
           wl-clipboard           `wl-copy` / `wl-paste` if installed (they take keyboard focus
                                  for a moment through a 1x1 surface)
           xwayland               GNOME/KDE only: X11 selection owner under XWayland, which the
                                  compositor bridges to Wayland clients (GNOME: before
                                  wl-clipboard, as it needs no focus; KDE: last resort)
 X11       x11-native             ctypes Xlib selection owner/reader (UTF8_STRING, TARGETS; INCR both
                                  ways: the owner chunks payloads above one X request / 1 MiB)
           xclip / xsel          if installed

* get_text(): short-lived client, reads the current selection.
* set_text(): spawns a detached helper process (`python3 -m steelhand.clipboard --serve ...`)
  that owns the selection and serves paste requests; it exits when another client takes the
  selection or after _SERVE_TIMEOUT seconds (1 h).  The helper's stdout/stdin are private pipes;
  the caller's stdout is never touched.  A helper whose read-back verification fails is killed.
* release_owned(): end the selection owner(s) THIS process started (the clipboard becomes
  empty instead of holding our text) -- used to undo a paste when nothing could be restored.

get_text() returns None and set_text() returns False -- rather than guessing -- when no backend
works.  set_text() is True only if a fresh read-back through the same backend returns exactly
the text.  Payloads larger than _MAX_BYTES (32 MB, the readers' cap) are refused on X11.
"""
from __future__ import annotations

import ctypes
import os
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

from . import _wl, env

_SERVE_TIMEOUT = 3600
_TEXT_MIMES = ["text/plain;charset=utf-8", "UTF8_STRING", "text/plain", "TEXT", "STRING"]
_OFFER_MIMES = ["text/plain;charset=utf-8", "text/plain", "UTF8_STRING", "STRING", "TEXT"]
_MAX_BYTES = 32 * 1024 * 1024

_Unavailable = _wl.Unavailable
_pstr = _wl.pstr
_rstr = _wl.rstr
_Wl = _wl.Wl
_UNAVAIL = (_Unavailable, OSError, EOFError, struct.error, KeyError)


class _DataControl:
    """Connected client with a data-device bound to the first seat."""

    def __init__(self):
        self.w = _Wl()
        g = self.w.globals
        if "wl_seat" not in g:
            raise _Unavailable("no wl_seat")
        if "ext_data_control_manager_v1" in g:
            self.kind = "ext"
            mgr = self.w.bind("ext_data_control_manager_v1", 1)
        elif "zwlr_data_control_manager_v1" in g:
            self.kind = "wlr"
            mgr = self.w.bind("zwlr_data_control_manager_v1", 2)
        else:
            raise _Unavailable("compositor exposes neither ext_data_control_manager_v1 nor zwlr_data_control_manager_v1")
        self.mgr = mgr
        seat = self.w.bind("wl_seat", 1)
        self.dev = self.w.new_id()
        self.w.send(mgr, 1, struct.pack("<II", self.dev, seat))  # get_data_device
        self.offers: dict[int, list[str]] = {}
        self.selection: int = 0
        self.have_selection = False
        self.sources: dict[int, str] = {}  # source id -> text (set by serve)
        self.cancelled = False
        self.sent = 0
        self.text_bytes: dict[int, bytes] = {}

    def handle(self, oid, op, body):
        if oid == self.dev:
            if op == 0:  # data_offer(new_id)
                self.offers[struct.unpack("<I", body)[0]] = []
            elif op == 1:  # selection(offer|null)
                self.selection = struct.unpack("<I", body)[0]
                self.have_selection = True
        elif oid in self.offers and op == 0:
            self.offers[oid].append(_rstr(body, 0)[0])
        elif oid in self.sources:
            if op == 0:  # send(mime, fd)
                if self.w.fds:
                    fd = self.w.fds.pop(0)
                    self._write_fd(fd, self.text_bytes[oid])
                    self.sent += 1
            elif op == 1:  # cancelled
                self.cancelled = True

    @staticmethod
    def _write_fd(fd: int, data: bytes):
        try:
            os.set_blocking(fd, True)
            mv = memoryview(data)
            deadline = time.monotonic() + 10
            os.set_blocking(fd, False)
            while mv and time.monotonic() < deadline:
                try:
                    n = os.write(fd, mv)
                    mv = mv[n:]
                except BlockingIOError:
                    select.select([], [fd], [], 0.5)
                except (BrokenPipeError, OSError):
                    break
        finally:
            os.close(fd)

    def sync(self, timeout=5.0):
        self.w.roundtrip(self.handle, timeout)

    def close(self):
        self.w.close()


def _dc_get(timeout: float = 4.0) -> str | None:
    dc = _DataControl()
    try:
        dc.sync(timeout)
        if not dc.have_selection:
            dc.sync(timeout)
        if not dc.have_selection or dc.selection == 0:
            return None
        offer = dc.selection
        mimes = dc.offers.get(offer, [])
        mime = next((m for m in _TEXT_MIMES if m in mimes), None)
        if mime is None:
            mime = next((m for m in mimes if m.startswith("text/")), None)
        if mime is None:
            return None
        rfd, wfd = os.pipe()
        try:
            dc.w.send(offer, 0, _pstr(mime), fds=[wfd])  # receive(mime, fd)
        finally:
            os.close(wfd)
        try:
            dc.sync(timeout)  # make sure the compositor forwarded the request
            chunks = []
            total = 0
            deadline = time.monotonic() + timeout
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise _Unavailable("timed out reading clipboard from owner")
                r, _, _ = select.select([rfd], [], [], left)
                if not r:
                    continue
                b = os.read(rfd, 65536)
                if not b:
                    break
                chunks.append(b)
                total += len(b)
                if total > _MAX_BYTES:
                    break
        finally:
            os.close(rfd)
        data = b"".join(chunks)
        if mime in ("STRING", "TEXT"):
            try:
                return data.decode("utf-8")
            except UnicodeDecodeError:
                return data.decode("latin-1")
        return data.decode("utf-8", "replace")
    finally:
        dc.close()




def _dc_serve(text: str, status_fd: int) -> int:
    """Helper-process body: own the selection until cancelled or timed out."""
    def status(msg: str):
        try:
            os.write(status_fd, (msg + "\n").encode())
            os.close(status_fd)
        except OSError:
            pass

    try:
        dc = _DataControl()
        src = dc.w.new_id()
        dc.sources[src] = text
        dc.text_bytes[src] = text.encode("utf-8")
        dc.w.send(dc.mgr, 0, struct.pack("<I", src))  # create_data_source
        for m in _OFFER_MIMES:
            dc.w.send(src, 0, _pstr(m))  # offer
        dc.w.send(dc.dev, 0, struct.pack("<I", src))  # set_selection
        dc.sync(5.0)
        if dc.cancelled:
            status("err: selection cancelled immediately")
            return 1
    except Exception as e:  # noqa: BLE001
        status("err: %s" % e)
        return 1
    status("ok")
    deadline = time.monotonic() + _SERVE_TIMEOUT
    try:
        while not dc.cancelled and time.monotonic() < deadline:
            if dc.w.read(min(5.0, deadline - time.monotonic())):
                for oid, op, body in dc.w.events():
                    dc.handle(oid, op, body)
    except Exception:  # noqa: BLE001
        pass
    return 0



# ------------------------------------------------------------------- X11 (native Xlib)
_X_TARGETS_TEXT = ("UTF8_STRING", "text/plain;charset=utf-8", "text/plain", "STRING", "TEXT")


def _x_conn():
    from . import _x11
    try:
        return _x11.Conn.open()
    except _x11.X11Error as e:
        raise _Unavailable(str(e))


def _x_get(timeout: float = 4.0) -> str | None:
    from . import _x11
    c = _x_conn()
    try:
        L = c.L
        sel, prop = c.atom("CLIPBOARD"), c.atom("STEELHAND_SELECTION")
        if L.XGetSelectionOwner(c.dpy, sel) == 0:
            return None
        win = L.XCreateSimpleWindow(c.dpy, c.root, 0, 0, 1, 1, 0, 0, 0)
        try:
            L.XSelectInput(c.dpy, win, _x11.PropertyChangeMask)
            incr = c.atom("INCR")
            for target in ("UTF8_STRING", "text/plain;charset=utf-8", "STRING"):
                tgt = c.atom(target)
                L.XConvertSelection(c.dpy, sel, tgt, prop, win, _x11.CurrentTime)
                c.flush()
                deadline = time.monotonic() + timeout
                reply = None
                while reply is None:
                    ev = c.wait_event(max(0.0, deadline - time.monotonic()))
                    if ev is None:
                        raise _Unavailable("timed out waiting for the clipboard owner")
                    if ev.type == _x11.SelectionNotify and ev.xselection.requestor == win:
                        reply = ev.xselection
                if reply.property == 0:
                    continue  # owner refused this target
                atype, fmt, val = c.get_property(win, prop, delete=True)
                if val is None:
                    continue
                if atype == incr:
                    val = _x_read_incr(c, win, prop, timeout)
                elif fmt != 8:
                    continue
                data = bytes(val)
                if target == "STRING":
                    return data.decode("latin-1")
                return data.decode("utf-8", "replace")
            return None
        finally:
            L.XDestroyWindow(c.dpy, win)
            c.take_errors()
    finally:
        c.close()


def _x_read_incr(c, win: int, prop: int, timeout: float) -> bytes:
    from . import _x11
    chunks, total = [], 0
    while True:
        deadline = time.monotonic() + timeout
        while True:
            ev = c.wait_event(max(0.0, deadline - time.monotonic()))
            if ev is None:
                raise _Unavailable("INCR transfer stalled")
            if ev.type == _x11.PropertyNotify and ev.xproperty.window == win and ev.xproperty.atom == prop \
                    and ev.xproperty.state == _x11.PropertyNewValue:
                break
        _t, fmt, val = c.get_property(win, prop, delete=True)
        if not val:
            return b"".join(chunks)
        chunks.append(bytes(val))
        total += len(val)
        if total > _MAX_BYTES:
            raise _Unavailable("clipboard too large")


# INCR (ICCCM 2.7.2) owner side.  Payloads above _x_single_limit() go out in chunks of that size.
_X_SINGLE_CAP = 1 << 20      # never put more than 1 MiB into one property write, even with BIG-REQUESTS
_X_REQ_MARGIN = 4096         # bytes of request header / slack kept below the server's maximum request size
_INCR_STALL = 10.0           # seconds a transfer may wait for the requestor before it is dropped
_PropertyDelete = 1
_DestroyNotify = 17
_BadWindow = 3

# (error_code, resource_id) of X errors raised while serving; filled by _x_on_error (helper process only)
_x_errors: list[tuple[int, int]] = []


def _x_on_error(_dpy, ev):
    # XErrorEvent (LP64, which _x11 enforces): type, display, resourceid@16, serial@24, error_code@32 ...
    try:
        raw = ctypes.string_at(ev, 40)
        _x_errors.append((raw[32], struct.unpack_from("@L", raw, 16)[0]))
    except Exception:  # noqa: BLE001
        _x_errors.append((-1, 0))
    return 0


_x_errh_ref = None  # keeps the ctypes callback alive


def _x_single_limit(L, dpy) -> int:
    """Largest payload (bytes) written as one property: what one X request can carry, less a margin."""
    words = L.XExtendedMaxRequestSize(dpy) or L.XMaxRequestSize(dpy)
    return max(4096, min(_X_SINGLE_CAP, words * 4 - _X_REQ_MARGIN))


class _IncrTransfer:
    __slots__ = ("win", "prop", "ptype", "data", "off", "armed", "deadline")

    def __init__(self, win, prop, ptype, data):
        self.win, self.prop, self.ptype, self.data = win, prop, ptype, memoryview(data)
        self.off = 0            # bytes already written
        self.armed = False      # our last write was seen (PropertyNewValue); a later delete means "next"
        self.deadline = time.monotonic() + _INCR_STALL


def _x_serve(text: str, status_fd: int) -> int:
    """Helper-process body: own CLIPBOARD and answer requests until cleared or timed out."""
    from . import _x11
    global _x_errh_ref

    def status(msg: str):
        try:
            os.write(status_fd, (msg + "\n").encode())
            os.close(status_fd)
        except OSError:
            pass

    try:
        c = _x_conn()
    except Exception as e:  # noqa: BLE001
        status("err: %s" % e)
        return 1
    L = c.L
    # our own handler: like _x11's it never exits, but it also records which window failed
    _x_errh_ref = _x11._ERRH(_x_on_error)
    L.XSetErrorHandler(_x_errh_ref)
    data = text.encode("utf-8")
    if len(data) > _MAX_BYTES:
        status("err: text larger than %d bytes" % _MAX_BYTES)
        return 1
    single = _x_single_limit(L, c.dpy)
    try:
        latin1 = text.encode("latin-1")
    except UnicodeEncodeError:
        latin1 = None
    win = L.XCreateSimpleWindow(c.dpy, c.root, 0, 0, 1, 1, 0, 0, 0)
    sel = c.atom("CLIPBOARD")
    A = {n: c.atom(n) for n in ("TARGETS", "UTF8_STRING", "STRING", "TEXT", "text/plain;charset=utf-8",
                                "text/plain", "MULTIPLE", "TIMESTAMP", "INCR")}
    L.XSetSelectionOwner(c.dpy, sel, win, _x11.CurrentTime)
    c.flush()
    if L.XGetSelectionOwner(c.dpy, sel) != win:
        status("err: could not become CLIPBOARD owner")
        return 1
    status("ok")
    offered = [A["TARGETS"]] + [A[n] for n in ("UTF8_STRING", "text/plain;charset=utf-8", "text/plain", "TEXT")] \
        + ([A["STRING"]] if latin1 is not None else [])
    transfers: dict[tuple[int, int], _IncrTransfer] = {}
    watched: set[int] = set()   # requestor windows we selected PropertyChange/StructureNotify on

    def drop(key):
        transfers.pop(key, None)
        w = key[0]
        if w in watched and not any(k[0] == w for k in transfers):
            watched.discard(w)
            L.XSelectInput(c.dpy, w, _x11.NoEventMask)  # BadWindow if it is gone: recorded, harmless

    def send_next(t: _IncrTransfer):
        chunk = t.data[t.off:t.off + single]
        c.change_property(t.win, t.prop, t.ptype, 8, bytes(chunk))  # zero-length chunk ends the transfer
        t.off += len(chunk)
        t.armed = False
        t.deadline = time.monotonic() + _INCR_STALL
        if not chunk:
            drop((t.win, t.prop))

    def answer(rq) -> int:
        """Write the reply property for one SelectionRequest; the property atom, or 0 to refuse."""
        prop = rq.property or rq.target
        if rq.selection != sel:
            return 0
        t = rq.target
        if t == A["TARGETS"]:
            c.change_property(rq.requestor, prop, "ATOM", 32, offered)
            return prop
        if t in (A["UTF8_STRING"], A["text/plain;charset=utf-8"], A["text/plain"], A["TEXT"]):
            payload, ptype = data, (A["UTF8_STRING"] if t != A["text/plain"] else t)
        elif t == A["STRING"] and latin1 is not None:
            payload, ptype = latin1, _x11.XA_STRING
        else:
            return 0
        if len(payload) <= single:
            c.change_property(rq.requestor, prop, ptype, 8, payload)
            return prop
        key = (rq.requestor, prop)
        transfers.pop(key, None)  # a requestor that restarts on the same property starts over
        if rq.requestor not in watched:
            L.XSelectInput(c.dpy, rq.requestor, _x11.PropertyChangeMask | _x11.StructureNotifyMask)
            watched.add(rq.requestor)
        transfers[key] = _IncrTransfer(rq.requestor, prop, ptype, payload)
        c.change_property(rq.requestor, prop, A["INCR"], 32, [len(payload)])
        return prop

    deadline = time.monotonic() + _SERVE_TIMEOUT
    try:
        while True:
            now = time.monotonic()
            if now >= deadline:
                break
            for key in [k for k, t in transfers.items() if t.deadline <= now]:
                drop(key)  # stalled requestor: forget it
            wait = min(5.0, deadline - now, *(t.deadline - now for t in transfers.values()))
            ev = c.wait_event(max(0.0, wait))
            if ev is None:
                c.flush()
                del _x_errors[:]   # only late BadWindow from deselecting a vanished requestor
                continue
            if ev.type == _x11.SelectionClear:
                break
            if ev.type == _x11.SelectionRequest:
                rq = ev.xselectionrequest
                reply = _x11.XEvent()
                r = reply.xselection
                r.type, r.requestor, r.selection, r.target, r.time = \
                    _x11.SelectionNotify, rq.requestor, rq.selection, rq.target, rq.time
                r.property = answer(rq)
                L.XSendEvent(c.dpy, rq.requestor, 0, _x11.NoEventMask, ctypes.byref(reply))
            elif ev.type == _x11.PropertyNotify:
                pe = ev.xproperty
                t = transfers.get((pe.window, pe.atom))
                if t is None:
                    continue
                if pe.state == _x11.PropertyNewValue:
                    t.armed = True            # our write landed; wait for the requestor to delete it
                elif pe.state == _PropertyDelete and t.armed:
                    send_next(t)
            elif ev.type == _DestroyNotify:
                gone = struct.unpack_from("@L", ctypes.string_at(ctypes.addressof(ev), 48), 40)[0]
                for key in [k for k in transfers if k[0] == gone]:
                    transfers.pop(key, None)
                watched.discard(gone)
                continue
            else:
                continue
            c.flush()
            L.XSync(c.dpy, 0)
            errs, _x_errors[:] = list(_x_errors), []
            for code, rid in errs:
                if code == _BadWindow:   # requestor vanished: end its transfers, keep serving the rest
                    for key in [k for k in transfers if k[0] == rid]:
                        transfers.pop(key, None)
                    watched.discard(rid)
    except Exception:  # noqa: BLE001
        pass
    return 0


# ------------------------------------------------------------ helper-process machinery
def _helper_env():
    e = dict(os.environ)
    e.pop("GDK_BACKEND", None)
    e.setdefault("XDG_RUNTIME_DIR", env.runtime_dir())
    if "WAYLAND_DISPLAY" not in e:
        ws = env.wayland_socket()
        if ws:
            e["WAYLAND_DISPLAY"] = os.path.basename(ws)
    d = env.x11_display()
    if d and "DISPLAY" not in e:
        e["DISPLAY"] = d
    return e


def _reap(p, kill=False):
    try:
        if kill and p.poll() is None:
            p.kill()
        p.wait(timeout=2)
    except Exception:  # noqa: BLE001
        pass


def threading_reap(p):
    """Wait for the helper in a daemon thread so it never becomes a zombie."""
    threading.Thread(target=p.wait, daemon=True).start()


# selection owners started by this process: (Popen, kill the whole process group?)
_owners: list = []
_owners_lock = threading.Lock()


def _kill_owner(p, group: bool = False):
    """Terminate one owner (and, for CLI tools that fork into the background, its group)."""
    try:
        if group:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                p.kill()
    except Exception:  # noqa: BLE001
        pass


def _remember(p, group: bool = False):
    with _owners_lock:
        _owners[:] = [(q, g) for q, g in _owners if q.poll() is None or g]
        _owners.append((p, group))


def release_owned() -> bool:
    """End every selection owner this process started.  True when none of ours is left
    (the selection then has no owner, i.e. the clipboard is empty, unless someone else
    owns it already)."""
    with _owners_lock:
        owners, _owners[:] = list(_owners), []
    for p, group in owners:
        _kill_owner(p, group)
    return all(p.poll() is not None for p, _g in owners)


def _spawn_owner(mode: str, text: str):
    """Start `python3 -m steelhand.clipboard <mode> <status_fd>`; the Popen once it reports ok
    (else None)."""
    r, w = os.pipe()
    try:
        p = subprocess.Popen(
            [sys.executable, "-m", "steelhand.clipboard", mode, str(w)],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            pass_fds=(w,), start_new_session=True, close_fds=True,
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            env=_helper_env())
    finally:
        os.close(w)
    try:
        p.stdin.write(text.encode("utf-8"))
        p.stdin.close()
    except OSError:
        pass
    try:
        rr, _, _ = select.select([r], [], [], 6.0)
        msg = os.read(r, 4096).decode(errors="replace").strip() if rr else "timeout"
    finally:
        os.close(r)
    if msg != "ok":
        _reap(p, kill=True)
        return None
    threading_reap(p)
    return p


# Read-back verification.  A write only counts once a FRESH read returns exactly the text.
# The new owner is not visible instantly (gnome-shell: wl-copy maps a 1x1 surface, waits for
# keyboard focus, sets the selection, then a roundtrip; under load the first read 0.1 s later
# still shows the old text), so poll against a deadline instead of a fixed number of reads.
_VERIFY_DEADLINE = 1.5      # seconds from spawn to a matching read-back, per attempt
_SETTLE_MAX = 0.8           # max wait for a forking CLI owner's parent to exit before reading
_WRITE_ATTEMPTS = 3         # a write the compositor undid (owner cancelled) is retried


def _verified(getter, text: str, deadline: float = _VERIFY_DEADLINE, settled=None, lost=None) -> bool:
    """Poll getter() until it returns text (True) or the deadline passes / the owner is lost (False).

    settled(): True once the owner has taken the selection (wl-copy's parent exits only after
    set_selection + a roundtrip).  Reading before that is not just early: on gnome-shell 46 the
    reader (wl-paste maps its own focus surface) racing that handshake made the write undo itself
    -- wl-copy got keyboard leave, then wl_data_source.cancelled, and the OLD text stayed for good
    (WAYLAND_DEBUG trace; 2-3 of 40 writes even with a 4 s read deadline; the old 3-read check
    failed 8 of 40 under CPU load).  Waiting for the parent first removed it (0 of 160), so the first read waits for it (bounded by _SETTLE_MAX).
    lost(): True when the owner is gone; with the text still absent the write was undone, so
    stop early instead of waiting for the deadline."""
    end = time.monotonic() + deadline
    if settled is not None:
        settle_end = min(end, time.monotonic() + _SETTLE_MAX)
        while not settled() and time.monotonic() < settle_end:
            time.sleep(0.02)
    while True:
        try:
            if getter() == text:
                return True
        except _UNAVAIL:
            pass
        if lost is not None and lost():
            return False
        if time.monotonic() >= end:
            return False
        time.sleep(0.05)


# ------------------------------------------------------------------- CLI tool backends
def _tool(argv, stdin_text: str | None = None, timeout: float = 4.0):
    try:
        p = subprocess.run(argv, input=stdin_text.encode("utf-8") if stdin_text is not None else None,
                           stdin=None if stdin_text is not None else subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
                           env=_helper_env(), start_new_session=True)
    except (OSError, subprocess.SubprocessError) as e:
        raise _Unavailable("%s: %s" % (argv[0], e))
    return p.returncode, p.stdout, p.stderr.decode("utf-8", "replace")


def _spawn_tool_owner(argv: list[str], text: str):
    """For tools that fork into the background to own the selection (wl-copy, xclip, xsel).
    -> the Popen (its process group holds the owner), or None."""
    try:
        p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True, close_fds=True, env=_helper_env())
    except OSError:
        return None
    try:
        p.stdin.write(text.encode("utf-8"))
        p.stdin.close()
    except OSError:
        pass
    threading_reap(p)
    return p


def _group_alive(p) -> bool:
    try:
        os.killpg(p.pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _verify_owner(p, getter, text: str, group: bool = False) -> str:
    """Keep the owner p only if a fresh read-back returns exactly text; otherwise kill it.
    -> "ok" (owner kept), "lost" (the owner went away: the write was undone) or "failed"."""
    if p is None:
        return "failed"
    if group:   # wl-copy / xclip / xsel: the Popen parent exits once the background owner is set up
        settled = lambda: p.returncode is not None or p.poll() is not None  # noqa: E731
        lost = lambda: settled() and not _group_alive(p)                    # noqa: E731
    else:       # our own --serve helper reported "ok" already; it exits only when replaced/killed
        settled, lost = None, (lambda: p.poll() is not None)
    if _verified(getter, text, settled=settled, lost=lost):
        _remember(p, group)
        return "ok"
    gone = lost()
    _kill_owner(p, group)
    return "lost" if gone else "failed"


def _set_with_retry(spawn, getter, text: str, group: bool = False) -> bool:
    """spawn() -> a new owner Popen (or None).  Retried only when the compositor undid the write
    (owner gone, old text still there); a write that simply never shows up is not retried."""
    for _ in range(_WRITE_ATTEMPTS):
        r = _verify_owner(spawn(), getter, text, group)
        if r == "ok":
            return True
        if r == "failed":
            return False
    return False


# wl-clipboard (wl-copy / wl-paste) is only used where the compositor has no data-control
# protocol.  There it takes / reads the selection through a briefly FOCUSED surface of its own, so
# the user's focused application loses keyboard focus for a moment.  Mutter hands it back at once,
# but e.g. Weston only ~0.95 s after the tool exits (measured): keys sent meanwhile (the ctrl+v of a
# paste fallback, the next typed characters, the model's next key action) are lost although every
# call "succeeds".  Input therefore waits until this much time has passed since the last such access.
WLCLIP_FOCUS_SETTLE_S = 1.2
_wlclip_last = 0.0


def _note_wlclip() -> None:
    global _wlclip_last
    _wlclip_last = time.monotonic()


def focus_settle_s() -> float:
    """Seconds input should still wait before keys reach the focused app again (0 = now)."""
    if not _wlclip_last or env.desktop() == "gnome":      # Mutter refocuses immediately (measured)
        return 0.0
    try:
        total = float(os.environ.get("STEELHAND_WLCLIP_SETTLE_S", WLCLIP_FOCUS_SETTLE_S))
    except ValueError:
        total = WLCLIP_FOCUS_SETTLE_S
    return max(0.0, _wlclip_last + total - time.monotonic())


def settle(sleep=time.sleep) -> float:
    """Wait out focus_settle_s() with ``sleep`` (which may raise, e.g. on the kill switch)."""
    left = focus_settle_s()
    if left > 0:
        sleep(left)
    return left


def _wlclip_get() -> str | None:
    exe = shutil.which("wl-paste")
    if not exe:
        raise _Unavailable("wl-paste not installed")
    rc, out, err = _tool([exe, "--no-newline"])
    _note_wlclip()
    if rc == 0:
        return out.decode("utf-8", "replace") or None
    low = err.lower()
    if "nothing is copied" in low or "no selection" in low or "no suitable type" in low:
        return None
    raise _Unavailable("wl-paste: %s" % err.strip()[:200])


def _wlclip_set(text: str) -> bool:
    exe = shutil.which("wl-copy")
    if not exe:
        return False
    try:
        return _set_with_retry(lambda: _spawn_tool_owner([exe, "--type", "text/plain;charset=utf-8"], text),
                               _wlclip_get, text, group=True)
    finally:
        _note_wlclip()


def _xtool_get() -> str | None:
    for exe, args in (("xclip", ["-selection", "clipboard", "-o"]), ("xsel", ["--clipboard", "--output"])):
        path = shutil.which(exe)
        if not path:
            continue
        rc, out, err = _tool([path] + args)
        if rc == 0:
            return out.decode("utf-8", "replace") or None
        if "open display" in err.lower() or "cannot open display" in err.lower():
            raise _Unavailable("%s: %s" % (exe, err.strip()[:200]))
        return None  # empty / no text target
    raise _Unavailable("neither xclip nor xsel installed")


def _xtool_set(text: str) -> bool:
    for exe, args in (("xclip", ["-selection", "clipboard", "-i"]), ("xsel", ["--clipboard", "--input"])):
        path = shutil.which(exe)
        if not path:
            continue
        p = _spawn_tool_owner([path] + args, text)
        if p is not None:
            first = [p]
            return _set_with_retry(lambda: first.pop() if first else _spawn_tool_owner([path] + args, text),
                                   _xtool_get, text, group=True)
    return False


# ------------------------------------------------------------------- backend table
def _dc_set(text: str) -> bool:
    return _set_with_retry(lambda: _spawn_owner("--serve", text), _dc_get, text)


def _x_set(text: str) -> bool:
    return _set_with_retry(lambda: _spawn_owner("--serve-x11", text), _x_get, text)


_BACKENDS = {
    "wayland-data-control": (lambda: _dc_get(), lambda t: _dc_set(t)),
    "wl-clipboard": (lambda: _wlclip_get(), lambda t: _wlclip_set(t)),
    "xwayland": (lambda: _x_get(), lambda t: _x_set(t)),
    "x11-native": (lambda: _x_get(), lambda t: _x_set(t)),
    "xclip/xsel": (lambda: _xtool_get(), lambda t: _xtool_set(t)),
}
_active: str | None = None


def _chain() -> list[str]:
    st = env.session_type()
    if st == "wayland":
        chain = ["wayland-data-control", "wl-clipboard"]
        if env.desktop() in ("gnome", "kde") and env.x11_display():
            if env.desktop() == "gnome":
                # Mutter has no data-control protocol, and wl-copy / wl-paste each map a 1x1
                # surface to get keyboard focus: every read or write took the focus away from the
                # user's window and gave it back (6 focus changes per write+read, GNOME 51).  The
                # X11 selection under XWayland, which Mutter bridges both ways, needs no focus.
                chain.insert(1, "xwayland")
            else:
                chain.append("xwayland")
        return chain
    if st == "x11":
        return ["x11-native", "xclip/xsel"]
    return []


def _ordered() -> list[str]:
    chain = _chain()
    if _active in chain:
        chain = [_active] + [n for n in chain if n != _active]
    return chain


def backend_info() -> dict:
    return {"active": _active, "order": _chain(), "session_type": env.session_type(), "desktop": env.desktop()}


def get_text() -> str | None:
    """Current clipboard text, or None if empty / non-text / unavailable."""
    global _active
    for name in _ordered():
        try:
            res = _BACKENDS[name][0]()
        except _UNAVAIL:
            continue
        _active = name
        return res
    return None


def set_text(text: str) -> bool:
    """Put text on the clipboard. True only if a fresh read-back returns exactly that text."""
    global _active
    if not isinstance(text, str):
        return False
    for name in _ordered():
        try:
            if _BACKENDS[name][1](text):
                _active = name
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _main(argv):
    if len(argv) >= 3 and argv[1] in ("--serve", "--serve-x11"):
        text = sys.stdin.buffer.read().decode("utf-8", "replace")
        return (_dc_serve if argv[1] == "--serve" else _x_serve)(text, int(argv[2]))
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
