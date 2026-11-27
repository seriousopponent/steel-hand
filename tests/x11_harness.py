"""Test harness: a private rootful nested X server (Xwayland) with GTK3 X11 clients.

Used by the X11 code-path tests (screen / apps / clipboard / xtest / Qt).  Everything is
created per test class and torn down in tearDownClass; nothing outlives the test run.
The nested server opens as one window on the running Wayland desktop for the
duration of the test class (no input is ever injected into the desktop).

Isolation from the REAL desktop's input: a rootful Xwayland is an ordinary Wayland client, and
if it sees the compositor's wl_seat it turns the human's keyboard and pointer into
"xwayland-*" X devices of the nested server.  Its window takes keyboard focus when it opens, so
a key the human presses (seen: the Alt of an Alt+Tab, whose release then went to the next
window) stays applied to the nested core keyboard -- every later XTEST key arrived with Alt
(Alt+Return, Ctrl+Alt+V do nothing in Qt, Alt+F opens a menu) -- and the human's pointer
entering the window moved the nested core pointer and ate an XTEST button release.  So Xwayland
is started behind a tiny Wayland proxy (SEATLESS_PROXY_CODE) that hides every wl_seat global:
the nested server then has no host input devices at all, only XTEST.
"""
from __future__ import annotations

import ast
import os
import select
import shutil
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CLIENT_CODE = r'''
import sys, threading
import gi
gi.require_version("Gtk", "3.0"); gi.require_version("Gdk", "3.0")
from gi.repository import Gtk, Gdk, GLib
title, x, y, w, h, color = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5]), sys.argv[6]
win = Gtk.Window(title=title)
win.set_default_size(w, h)
win.set_wmclass("steelhand-test", "SteelhandTest")
css = Gtk.CssProvider(); css.load_from_data(("window { background: %s; }" % color).encode())
Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
win.add(Gtk.Label(label=title))
win.connect("destroy", Gtk.main_quit)
win.show_all()
win.move(x, y)
clip = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
def handle(line):
    if line.startswith("set "):
        clip.set_text(line[4:].replace("\\n", "\n"), -1)
        print("OK", flush=True)
    elif line.startswith("setbig "):
        clip.set_text("abcdefghij" * (int(line[7:]) // 10), -1); print("OK", flush=True)
    elif line == "get":
        print("GET", repr(clip.wait_for_text()), flush=True)
    elif line == "quit":
        Gtk.main_quit()
    return False
def reader():
    for line in sys.stdin:
        GLib.idle_add(handle, line.rstrip("\n"))
    GLib.idle_add(Gtk.main_quit)
threading.Thread(target=reader, daemon=True).start()
GLib.timeout_add(300, lambda: (print("READY", flush=True), False)[1])
Gtk.main()
'''

FAKE_WM_CODE = r'''
import ctypes, sys, time
sys.path.insert(0, %r)
from steelhand import _x11
L_, UL_, I_, P_ = ctypes.c_long, ctypes.c_ulong, ctypes.c_int, ctypes.c_void_p
class XMapRequestEvent(ctypes.Structure):
    _fields_ = [("type", I_), ("serial", UL_), ("send_event", I_), ("display", P_),
                ("parent", UL_), ("window", UL_)]
class XConfigureRequestEvent(ctypes.Structure):
    _fields_ = [("type", I_), ("serial", UL_), ("send_event", I_), ("display", P_),
                ("parent", UL_), ("window", UL_), ("x", I_), ("y", I_), ("width", I_), ("height", I_),
                ("border_width", I_), ("above", UL_), ("detail", I_), ("value_mask", UL_)]
class XWindowChanges(ctypes.Structure):
    _fields_ = [("x", I_), ("y", I_), ("width", I_), ("height", I_), ("border_width", I_),
                ("sibling", UL_), ("stack_mode", I_)]
MapRequest, ConfigureRequest = 20, 23
c = _x11.Conn.open()
c.L.XMapRaised.argtypes = [P_, UL_]
c.L.XConfigureWindow.argtypes = [P_, UL_, ctypes.c_uint, ctypes.POINTER(XWindowChanges)]
chk = c.L.XCreateSimpleWindow(c.dpy, c.root, 0, 0, 1, 1, 0, 0, 0)
for w in (c.root, chk):
    c.change_property(w, "_NET_SUPPORTING_WM_CHECK", "WINDOW", 32, [chk])
c.change_property(c.root, "_NET_SUPPORTED", "ATOM", 32, [c.atom("_NET_ACTIVE_WINDOW"), c.atom("_NET_CLIENT_LIST")])
c.L.XSelectInput(c.dpy, c.root, _x11.SubstructureRedirectMask | _x11.SubstructureNotifyMask)
def clients():
    out = []
    for t in c.query_tree(c.root):
        a = c.attrs(t)
        if a and a.map_state == 2 and not a.override_redirect and t != chk and c.get_property(t, "WM_CLASS")[2] is not None:
            out.append(t)
    return out
last = None
print("READY", flush=True)
while True:
    cl = clients()
    if cl != last:
        c.change_property(c.root, "_NET_CLIENT_LIST", "WINDOW", 32, cl); last = cl; c.flush()
    ev = c.wait_event(0.1)
    if ev is None: continue
    if ev.type == _x11.ClientMessage and c.atom_name(ev.xclient.message_type) == "_NET_ACTIVE_WINDOW":
        c.change_property(c.root, "_NET_ACTIVE_WINDOW", "WINDOW", 32, [ev.xclient.window]); c.flush()
    elif ev.type == MapRequest:
        # the window to map is xmaprequest.window (xclient.window is the PARENT, i.e. the root)
        c.L.XMapRaised(c.dpy, ctypes.cast(ctypes.byref(ev), ctypes.POINTER(XMapRequestEvent)).contents.window)
        c.flush()
    elif ev.type == ConfigureRequest:
        # redirected configure requests are only applied if the WM does it: grant them as asked
        cr = ctypes.cast(ctypes.byref(ev), ctypes.POINTER(XConfigureRequestEvent)).contents
        wc = XWindowChanges(cr.x, cr.y, cr.width, cr.height, cr.border_width, cr.above, cr.detail)
        c.L.XConfigureWindow(c.dpy, cr.window, cr.value_mask & 0x7f, ctypes.byref(wc))
        c.flush()
''' % ROOT

# Wayland proxy for the nested Xwayland: forwards everything (bytes and fds, both ways) between
# Xwayland and the real compositor unchanged, except that wl_registry.global / global_remove
# events announcing a wl_seat are dropped, so Xwayland never binds a seat and gets no host input.
# argv: LISTEN_PATH HOST_SOCKET_PATH.  Prints READY once listening.
SEATLESS_PROXY_CODE = r"""
import array, os, select, socket, struct, sys
listen_path, host_path = sys.argv[1], sys.argv[2]
HIDE = {b"wl_seat"}
MAXFD = 28
srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(listen_path)
srv.listen(8)
print("READY", flush=True)

class Pipe:
    def __init__(self, c, h):
        self.c, self.h = c, h
        self.registries = set()      # wl_registry object ids created by the client
        self.hidden = set()          # global names we hid
        self.cbuf = b""              # client->host bytes not yet parsed (forwarded already)
        self.hbuf = b""              # host->client bytes not yet complete
        self.hfds = []               # fds received from the host, not yet forwarded

def recv(sock):
    fds = array.array("i")
    data, anc, _flags, _a = sock.recvmsg(1 << 16, socket.CMSG_LEN(MAXFD * fds.itemsize))
    for level, typ, d in anc:
        if level == socket.SOL_SOCKET and typ == socket.SCM_RIGHTS:
            fds.frombytes(d[:len(d) - (len(d) % fds.itemsize)])
    return data, list(fds)

def send(sock, data, fds):
    while fds:                      # ancillary data must ride on at least one byte
        n = sock.sendmsg([data[:1]], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", fds[:MAXFD]))])
        for fd in fds[:MAXFD]:
            os.close(fd)
        fds = fds[MAXFD:]
        data = data[n:]
        if not data and fds:
            raise RuntimeError("fds without bytes")
    if data:
        sock.sendall(data)

def messages(buf):
    out = []
    while len(buf) >= 8:
        oid, word = struct.unpack_from("<II", buf, 0)
        size, op = word >> 16, word & 0xffff
        if size < 8 or len(buf) < size:
            break
        out.append((oid, op, buf[:size]))
        buf = buf[size:]
    return out, buf

pipes = {}
def close(p):
    for s in (p.c, p.h):
        pipes.pop(s.fileno(), None)
        s.close()

while True:
    r, _, _ = select.select([srv] + [s for p in set(pipes.values()) for s in (p.c, p.h)], [], [])
    for s in r:
        if s is srv:
            c, _ = srv.accept()
            h = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            h.connect(host_path)
            p = Pipe(c, h)
            pipes[c.fileno()] = pipes[h.fileno()] = p
            continue
        p = pipes.get(s.fileno())
        if p is None:
            continue
        try:
            data, fds = recv(s)
        except OSError:
            data, fds = b"", []
        if not data:
            for fd in fds:
                os.close(fd)
            close(p)
            continue
        try:
            if s is p.c:                                    # client -> host: forward as is, watch get_registry
                send(p.h, data, fds)
                msgs, p.cbuf = messages(p.cbuf + data)
                for oid, op, m in msgs:
                    if oid == 1 and op == 1 and len(m) >= 12:   # wl_display.get_registry(new_id)
                        p.registries.add(struct.unpack_from("<I", m, 8)[0])
            else:                                           # host -> client: drop seat globals
                p.hfds += fds
                msgs, p.hbuf = messages(p.hbuf + data)
                out = []
                for oid, op, m in msgs:
                    if oid in p.registries and op == 0 and len(m) >= 16:     # global(name, interface, version)
                        name, ln = struct.unpack_from("<II", m, 8)
                        iface = m[16:16 + ln].rstrip(b"\0")
                        if iface in HIDE:
                            p.hidden.add(name)
                            continue
                    elif oid in p.registries and op == 1 and len(m) >= 12:   # global_remove(name)
                        if struct.unpack_from("<I", m, 8)[0] in p.hidden:
                            continue
                    out.append(m)
                if out:
                    send(p.c, b"".join(out), p.hfds)
                    p.hfds = []
        except OSError:
            close(p)
"""


def unavailable_reason() -> str | None:
    """None if the harness can run, else why it cannot."""
    if not shutil.which("Xwayland"):
        return "Xwayland not installed"
    if not (os.environ.get("WAYLAND_DISPLAY") or os.path.exists("/run/user/%d/wayland-1" % os.getuid())):
        return "no Wayland compositor to host a nested X server"
    try:
        import gi
        gi.require_version("Gtk", "3.0")
    except (ImportError, ValueError):
        return "GTK 3 not available"
    return None


def host_wayland_socket() -> str:
    """Absolute path of the real compositor's socket."""
    name = os.environ.get("WAYLAND_DISPLAY") or "wayland-1"
    if os.path.isabs(name):
        return name
    return os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid(), name)


class SeatlessProxy:
    """SEATLESS_PROXY_CODE as a child process; .path is the socket to give Xwayland as
    WAYLAND_DISPLAY (an absolute path)."""

    def __init__(self):
        import tempfile
        self.dir = tempfile.mkdtemp(prefix="steelhand-wlproxy-")      # 0700
        self.path = os.path.join(self.dir, "wayland-seatless")
        self.p = subprocess.Popen([sys.executable, "-c", SEATLESS_PROXY_CODE, self.path, host_wayland_socket()],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  text=True, start_new_session=True)
        r, _, _ = select.select([self.p.stdout], [], [], 10)
        if not r or self.p.stdout.readline().strip() != "READY":
            self.stop()
            raise RuntimeError("the seat-hiding Wayland proxy did not start")

    def stop(self):
        if self.p.poll() is None:
            self.p.kill()
        self.p.wait()
        self.p.stdout.close()
        shutil.rmtree(self.dir, ignore_errors=True)


def host_input_devices(display: str) -> list[dict]:
    """XInput devices of ``display`` that carry the real desktop's input (Xwayland's own
    "xwayland-*" seat devices); [] when the server is isolated."""
    sys.path.insert(0, ROOT)
    from steelhand import keymap
    return [d for d in keymap.x11_devices(display) if d["name"].startswith("xwayland-")]


class Client:
    def __init__(self, display: str, title: str, x: int, y: int, w: int = 300, h: int = 200, color: str = "#cc2222"):
        env = dict(os.environ, DISPLAY=display, GDK_BACKEND="x11")
        env.pop("WAYLAND_DISPLAY", None)
        self.p = subprocess.Popen([sys.executable, "-c", CLIENT_CODE, title, str(x), str(y), str(w), str(h), color],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  env=env, text=True, start_new_session=True)
        if self.readline(15) != "READY":
            self.stop()
            raise RuntimeError("GTK client did not start")

    def readline(self, timeout: float = 10.0) -> str:
        r, _, _ = select.select([self.p.stdout], [], [], timeout)
        return self.p.stdout.readline().strip() if r else ""

    def cmd(self, line: str, timeout: float = 10.0) -> str:
        self.p.stdin.write(line + "\n")
        self.p.stdin.flush()
        return self.readline(timeout)

    def clipboard_get(self):
        r = self.cmd("get")
        return ast.literal_eval(r[4:]) if r.startswith("GET ") else r

    def stop(self):
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            self.p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait()
        self.p.stdout.close()


class NestedX:
    """Xwayland rootful on a free display number; .display like ':7'."""

    def __init__(self, width: int = 800, height: int = 600):
        r, w = os.pipe()
        env = dict(os.environ)
        env.pop("DISPLAY", None)
        self.clients: list[Client] = []
        self.wm = None
        self.proxy = SeatlessProxy()          # no wl_seat: the real desktop's input cannot reach it
        env["WAYLAND_DISPLAY"] = self.proxy.path
        # opt-in debugging: STEELHAND_TEST_XWAYLAND_LOG=path traces the nested server's Wayland
        # traffic with the host compositor (wl_keyboard enter/leave/modifiers/keymap ...)
        logpath = os.environ.get("STEELHAND_TEST_XWAYLAND_LOG")
        err = open(logpath, "a") if logpath else subprocess.DEVNULL
        if logpath:
            env["WAYLAND_DEBUG"] = "client"
        self.p = subprocess.Popen(["Xwayland", "-displayfd", str(w), "-geometry", "%dx%d" % (width, height),
                                   "-decorate", "-ac", "-noreset"],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                                  pass_fds=(w,), env=env, start_new_session=True)
        if logpath:
            err.close()
        os.close(w)
        rr, _, _ = select.select([r], [], [], 20)
        line = os.read(r, 64).decode().strip() if rr else ""
        os.close(r)
        if not line.isdigit():
            self.stop()
            raise RuntimeError("Xwayland did not start")
        self.display = ":" + line
        self.width, self.height = width, height
        deadline = time.time() + 10
        while time.time() < deadline and not os.path.exists("/tmp/.X11-unix/X" + line):
            time.sleep(0.1)
        time.sleep(0.3)

    def client(self, title: str, x: int, y: int, **kw) -> Client:
        c = Client(self.display, title, x, y, **kw)
        self.clients.append(c)
        return c

    def start_fake_wm(self):
        env = dict(os.environ, DISPLAY=self.display)
        self.wm = subprocess.Popen([sys.executable, "-c", FAKE_WM_CODE], stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, env=env, text=True, start_new_session=True)
        r, _, _ = select.select([self.wm.stdout], [], [], 10)
        if not r or self.wm.stdout.readline().strip() != "READY":
            raise RuntimeError("fake WM did not start")

    def stop(self):
        for c in self.clients:
            c.stop()
        if self.wm is not None:
            self.wm.kill()
            self.wm.wait()
            self.wm.stdout.close()
        self.p.terminate()
        try:
            self.p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait()
        self.proxy.stop()
