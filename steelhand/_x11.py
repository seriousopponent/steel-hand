"""Minimal ctypes binding to libX11 shared by screen / apps / clipboard (stdlib only).

Only what Steel Hand needs: connection, atoms, properties, window tree, root
capture (XGetImage), client messages, focus, and the selection primitives used by
the clipboard.  Nothing here prints.  X protocol errors are recorded (never fatal:
the default Xlib handler would exit() the whole MCP server); a *broken connection*
still ends the process in libX11 itself, which is a documented Xlib limitation.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import select
import time

from . import env


class X11Error(Exception):
    pass


c_ulong, c_long, c_int, c_uint, c_char_p, c_void_p = (
    ctypes.c_ulong, ctypes.c_long, ctypes.c_int, ctypes.c_uint, ctypes.c_char_p, ctypes.c_void_p)
P = ctypes.POINTER

# ---- constants
AnyPropertyType = 0
PropModeReplace = 0
SubstructureNotifyMask = 1 << 19
SubstructureRedirectMask = 1 << 20
PropertyChangeMask = 1 << 22
StructureNotifyMask = 1 << 17
NoEventMask = 0
IsViewable = 2
ClientMessage = 33
SelectionClear = 29
SelectionRequest = 30
SelectionNotify = 31
PropertyNotify = 28
PropertyNewValue = 0
CurrentTime = 0
RevertToParent = 2
ZPixmap = 2
XA_ATOM = 4
XA_STRING = 31
XA_WINDOW = 33
XA_CARDINAL = 6


class XImage(ctypes.Structure):
    _fields_ = [
        ("width", c_int), ("height", c_int), ("xoffset", c_int), ("format", c_int),
        ("data", ctypes.c_void_p), ("byte_order", c_int), ("bitmap_unit", c_int),
        ("bitmap_bit_order", c_int), ("bitmap_pad", c_int), ("depth", c_int),
        ("bytes_per_line", c_int), ("bits_per_pixel", c_int),
        ("red_mask", c_ulong), ("green_mask", c_ulong), ("blue_mask", c_ulong),
    ]


class XWindowAttributes(ctypes.Structure):
    _fields_ = [
        ("x", c_int), ("y", c_int), ("width", c_int), ("height", c_int), ("border_width", c_int),
        ("depth", c_int), ("visual", c_void_p), ("root", c_ulong), ("klass", c_int),
        ("bit_gravity", c_int), ("win_gravity", c_int), ("backing_store", c_int),
        ("backing_planes", c_ulong), ("backing_pixel", c_ulong), ("save_under", c_int),
        ("colormap", c_ulong), ("map_installed", c_int), ("map_state", c_int),
        ("all_event_masks", c_long), ("your_event_mask", c_long), ("do_not_propagate_mask", c_long),
        ("override_redirect", c_int), ("screen", c_void_p),
    ]


class XClientMessageEvent(ctypes.Structure):
    _fields_ = [
        ("type", c_int), ("serial", c_ulong), ("send_event", c_int), ("display", c_void_p),
        ("window", c_ulong), ("message_type", c_ulong), ("format", c_int), ("data", c_long * 5),
    ]


class XSelectionRequestEvent(ctypes.Structure):
    _fields_ = [
        ("type", c_int), ("serial", c_ulong), ("send_event", c_int), ("display", c_void_p),
        ("owner", c_ulong), ("requestor", c_ulong), ("selection", c_ulong), ("target", c_ulong),
        ("property", c_ulong), ("time", c_ulong),
    ]


class XSelectionEvent(ctypes.Structure):
    _fields_ = [
        ("type", c_int), ("serial", c_ulong), ("send_event", c_int), ("display", c_void_p),
        ("requestor", c_ulong), ("selection", c_ulong), ("target", c_ulong), ("property", c_ulong),
        ("time", c_ulong),
    ]


class XPropertyEvent(ctypes.Structure):
    _fields_ = [
        ("type", c_int), ("serial", c_ulong), ("send_event", c_int), ("display", c_void_p),
        ("window", c_ulong), ("atom", c_ulong), ("time", c_ulong), ("state", c_int),
    ]


class XEvent(ctypes.Union):
    _fields_ = [("type", c_int), ("xclient", XClientMessageEvent), ("xselectionrequest", XSelectionRequestEvent),
                ("xselection", XSelectionEvent), ("xproperty", XPropertyEvent), ("pad", c_long * 24)]


_lib = None
_ERRH = ctypes.CFUNCTYPE(c_int, c_void_p, c_void_p)
_last_error: list[int] = []


def _on_error(_dpy, ev):
    # XErrorEvent: type, display, resourceid, serial, error_code (uchar), request_code, minor_code
    try:
        raw = ctypes.string_at(ev, 40)  # XErrorEvent: error_code is the byte at offset 32
        _last_error.append(raw[32])
    except Exception:  # noqa: BLE001
        _last_error.append(-1)
    return 0


_errh_ref = _ERRH(_on_error)


def _load():
    global _lib
    if _lib is not None:
        return _lib
    from . import uinput as _ui
    if _ui.ARCH_PROBLEM:          # XEvent / XErrorEvent layouts here assume LP64
        raise X11Error(_ui.ARCH_PROBLEM)
    name = ctypes.util.find_library("X11") or "libX11.so.6"
    try:
        lib = ctypes.CDLL(name)
    except OSError as e:
        raise X11Error("libX11 not available: %s" % e)
    L = lib
    L.XOpenDisplay.restype, L.XOpenDisplay.argtypes = c_void_p, [c_char_p]
    L.XCloseDisplay.argtypes = [c_void_p]
    L.XSetErrorHandler.restype, L.XSetErrorHandler.argtypes = c_void_p, [_ERRH]
    L.XDefaultRootWindow.restype, L.XDefaultRootWindow.argtypes = c_ulong, [c_void_p]
    L.XDefaultScreen.restype, L.XDefaultScreen.argtypes = c_int, [c_void_p]
    L.XDisplayWidth.restype, L.XDisplayWidth.argtypes = c_int, [c_void_p, c_int]
    L.XDisplayHeight.restype, L.XDisplayHeight.argtypes = c_int, [c_void_p, c_int]
    L.XInternAtom.restype, L.XInternAtom.argtypes = c_ulong, [c_void_p, c_char_p, c_int]
    L.XGetAtomName.restype, L.XGetAtomName.argtypes = c_void_p, [c_void_p, c_ulong]
    L.XFree.argtypes = [c_void_p]
    L.XFlush.argtypes = [c_void_p]
    L.XSync.argtypes = [c_void_p, c_int]
    L.XPending.restype, L.XPending.argtypes = c_int, [c_void_p]
    L.XNextEvent.argtypes = [c_void_p, c_void_p]
    L.XConnectionNumber.restype, L.XConnectionNumber.argtypes = c_int, [c_void_p]
    L.XGetWindowProperty.restype = c_int
    L.XGetWindowProperty.argtypes = [c_void_p, c_ulong, c_ulong, c_long, c_long, c_int, c_ulong,
                                     P(c_ulong), P(c_int), P(c_ulong), P(c_ulong), P(c_void_p)]
    L.XChangeProperty.argtypes = [c_void_p, c_ulong, c_ulong, c_ulong, c_int, c_int, c_void_p, c_int]
    L.XDeleteProperty.argtypes = [c_void_p, c_ulong, c_ulong]
    L.XQueryTree.restype = c_int
    L.XQueryTree.argtypes = [c_void_p, c_ulong, P(c_ulong), P(c_ulong), P(P(c_ulong)), P(c_uint)]
    L.XGetWindowAttributes.restype = c_int
    L.XGetWindowAttributes.argtypes = [c_void_p, c_ulong, P(XWindowAttributes)]
    L.XTranslateCoordinates.restype = c_int
    L.XTranslateCoordinates.argtypes = [c_void_p, c_ulong, c_ulong, c_int, c_int, P(c_int), P(c_int), P(c_ulong)]
    L.XSendEvent.restype = c_int
    L.XSendEvent.argtypes = [c_void_p, c_ulong, c_int, c_long, c_void_p]
    L.XSetInputFocus.argtypes = [c_void_p, c_ulong, c_int, c_ulong]
    L.XGetInputFocus.argtypes = [c_void_p, P(c_ulong), P(c_int)]
    L.XRaiseWindow.argtypes = [c_void_p, c_ulong]
    L.XMapRaised.argtypes = [c_void_p, c_ulong]
    L.XGetImage.restype = P(XImage)
    L.XGetImage.argtypes = [c_void_p, c_ulong, c_int, c_int, c_uint, c_uint, c_ulong, c_int]
    L.XDestroyImage.argtypes = [P(XImage)]
    L.XCreateSimpleWindow.restype = c_ulong
    L.XCreateSimpleWindow.argtypes = [c_void_p, c_ulong, c_int, c_int, c_uint, c_uint, c_uint, c_ulong, c_ulong]
    L.XDestroyWindow.argtypes = [c_void_p, c_ulong]
    L.XSelectInput.argtypes = [c_void_p, c_ulong, c_long]
    L.XSetSelectionOwner.argtypes = [c_void_p, c_ulong, c_ulong, c_ulong]
    L.XGetSelectionOwner.restype, L.XGetSelectionOwner.argtypes = c_ulong, [c_void_p, c_ulong]
    L.XConvertSelection.argtypes = [c_void_p, c_ulong, c_ulong, c_ulong, c_ulong, c_ulong]
    L.XMaxRequestSize.restype, L.XMaxRequestSize.argtypes = c_long, [c_void_p]
    L.XExtendedMaxRequestSize.restype, L.XExtendedMaxRequestSize.argtypes = c_long, [c_void_p]
    _lib = L
    return L


def available() -> bool:
    try:
        _load()
        return True
    except X11Error:
        return False


class Conn:
    """One Xlib display connection (not thread-safe; use one per thread/process)."""

    def __init__(self, dpy, L, name):
        self.L, self.dpy, self.name = L, dpy, name
        self.screen = L.XDefaultScreen(dpy)
        self.root = L.XDefaultRootWindow(dpy)
        self._atoms: dict[str, int] = {}

    @classmethod
    def open(cls, display: str | None = None) -> "Conn":
        L = _load()
        name = display or env.x11_display()
        if not name:
            raise X11Error("no X11 display (DISPLAY unset)")
        L.XSetErrorHandler(_errh_ref)
        dpy = L.XOpenDisplay(name.encode())
        if not dpy:
            raise X11Error("cannot open X display %r" % name)
        return cls(dpy, L, name)

    def close(self):
        if self.dpy:
            self.L.XCloseDisplay(self.dpy)
            self.dpy = None

    def take_errors(self) -> list[int]:
        self.L.XSync(self.dpy, 0)
        errs = list(_last_error)
        del _last_error[:]
        return errs

    # ---- basics
    def root_size(self) -> tuple[int, int]:
        return self.L.XDisplayWidth(self.dpy, self.screen), self.L.XDisplayHeight(self.dpy, self.screen)

    def atom(self, name: str, only_if_exists: bool = False) -> int:
        a = self._atoms.get(name)
        if a is None:
            a = self.L.XInternAtom(self.dpy, name.encode(), 1 if only_if_exists else 0)
            if a:
                self._atoms[name] = a
        return a

    def atom_name(self, a: int) -> str:
        p = self.L.XGetAtomName(self.dpy, a)
        if not p:
            return ""
        try:
            return ctypes.string_at(p).decode("utf-8", "replace")
        finally:
            self.L.XFree(p)

    def flush(self):
        self.L.XFlush(self.dpy)

    # ---- properties
    def get_property(self, win: int, prop, req_type: int = AnyPropertyType, max_bytes: int = 64 << 20,
                     delete: bool = False):
        """-> (type_atom, format, value) ; value is bytes (fmt 8) or list[int] (16/32); (0,0,None) if absent."""
        if isinstance(prop, str):
            prop = self.atom(prop, only_if_exists=False)
        chunks: list[bytes] = []
        offset = 0
        atype, fmt = 0, 0
        while True:
            t, f, n, after = c_ulong(), c_int(), c_ulong(), c_ulong()
            data = c_void_p()
            # delete only on the final chunk
            r = self.L.XGetWindowProperty(self.dpy, win, prop, offset, 1 << 20, 0, req_type,
                                          ctypes.byref(t), ctypes.byref(f), ctypes.byref(n),
                                          ctypes.byref(after), ctypes.byref(data))
            if r != 0 or t.value == 0:
                if data:
                    self.L.XFree(data)
                return 0, 0, None
            atype, fmt = t.value, f.value
            unit = {8: 1, 16: ctypes.sizeof(ctypes.c_short), 32: ctypes.sizeof(c_long)}[fmt]
            raw = ctypes.string_at(data, n.value * unit) if data and n.value else b""
            if data:
                self.L.XFree(data)
            chunks.append(raw)
            offset += (n.value * (4 if fmt == 32 else fmt // 8) + 3) // 4  # protocol units are 32-bit words
            if after.value == 0:
                break
            if sum(len(c) for c in chunks) > max_bytes:
                raise X11Error("property too large")
        if delete:
            self.L.XDeleteProperty(self.dpy, win, prop)
        raw = b"".join(chunks)
        if fmt == 8:
            return atype, fmt, raw
        if fmt == 16:
            return atype, fmt, list(ctypes.cast(raw, P(ctypes.c_ushort * (len(raw) // 2))).contents) if raw else []
        arr = (c_ulong * (len(raw) // ctypes.sizeof(c_ulong))).from_buffer_copy(raw) if raw else []
        return atype, fmt, list(arr)

    def get_text_property(self, win: int, prop: str) -> str | None:
        t, f, v = self.get_property(win, prop)
        if v is None or f != 8:
            return None
        return bytes(v).split(b"\0")[0].decode("utf-8", "replace")

    def get_window_list(self, win: int, prop: str) -> list[int] | None:
        t, f, v = self.get_property(win, prop)
        if v is None or f != 32:
            return None
        return [int(x) for x in v]

    def get_wm_class(self, win: int) -> tuple[str, str]:
        t, f, v = self.get_property(win, "WM_CLASS")
        if v is None or f != 8:
            return "", ""
        parts = bytes(v).split(b"\0")
        inst = parts[0].decode("utf-8", "replace") if parts else ""
        cls = parts[1].decode("utf-8", "replace") if len(parts) > 1 else ""
        return inst, cls

    def change_property(self, win: int, prop, ptype, fmt: int, data, mode: int = PropModeReplace):
        """data: bytes for fmt 8, list[int] for fmt 16/32."""
        if isinstance(prop, str):
            prop = self.atom(prop)
        if isinstance(ptype, str):
            ptype = self.atom(ptype)
        if fmt == 8:
            raw = bytes(data)
            buf = ctypes.create_string_buffer(raw, max(1, len(raw)))
            n = len(raw)
        elif fmt == 32:
            buf = (c_long * max(1, len(data)))(*data)
            n = len(data)
        else:
            buf = (ctypes.c_short * max(1, len(data)))(*data)
            n = len(data)
        self.L.XChangeProperty(self.dpy, win, prop, ptype, fmt, mode, ctypes.cast(buf, c_void_p), n)

    # ---- tree / geometry
    def query_tree(self, win: int) -> list[int]:
        root, parent, n = c_ulong(), c_ulong(), c_uint()
        kids = P(c_ulong)()
        if not self.L.XQueryTree(self.dpy, win, ctypes.byref(root), ctypes.byref(parent),
                                 ctypes.byref(kids), ctypes.byref(n)):
            return []
        try:
            return [int(kids[i]) for i in range(n.value)]
        finally:
            if kids:
                self.L.XFree(ctypes.cast(kids, c_void_p))

    def attrs(self, win: int):
        a = XWindowAttributes()
        if not self.L.XGetWindowAttributes(self.dpy, win, ctypes.byref(a)):
            return None
        return a

    def root_origin(self, win: int) -> tuple[int, int]:
        x, y, child = c_int(), c_int(), c_ulong()
        self.L.XTranslateCoordinates(self.dpy, win, self.root, 0, 0, ctypes.byref(x), ctypes.byref(y),
                                     ctypes.byref(child))
        return x.value, y.value

    # ---- events / focus
    def send_client_message(self, win: int, msg_type: str, data: list[int],
                            mask: int = SubstructureRedirectMask | SubstructureNotifyMask) -> bool:
        ev = XEvent()
        ev.xclient.type = ClientMessage
        ev.xclient.window = win
        ev.xclient.message_type = self.atom(msg_type)
        ev.xclient.format = 32
        for i in range(5):
            ev.xclient.data[i] = data[i] if i < len(data) else 0
        ok = self.L.XSendEvent(self.dpy, self.root, 0, mask, ctypes.byref(ev))
        self.L.XFlush(self.dpy)
        return bool(ok)

    def input_focus(self) -> int:
        w, rev = c_ulong(), c_int()
        self.L.XGetInputFocus(self.dpy, ctypes.byref(w), ctypes.byref(rev))
        return int(w.value)

    def fd(self) -> int:
        return self.L.XConnectionNumber(self.dpy)

    def wait_event(self, timeout: float):
        """Next XEvent (a fresh XEvent instance) or None after timeout."""
        deadline = time.monotonic() + timeout
        while True:
            if self.L.XPending(self.dpy):
                ev = XEvent()
                self.L.XNextEvent(self.dpy, ctypes.byref(ev))
                return ev
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            select.select([self.fd()], [], [], min(left, 1.0))

    # ---- screen capture
    def capture_root(self):
        """-> (width, height, rgb_bytes) of the root window."""
        w, h = self.root_size()
        img = self.L.XGetImage(self.dpy, self.root, 0, 0, w, h, c_ulong(~0 & 0xFFFFFFFFFFFFFFFF), ZPixmap)
        errs = self.take_errors()
        if not img:
            raise X11Error("XGetImage failed (X error codes %s)" % (errs or "none"))
        try:
            im = img.contents
            bpl, bpp = im.bytes_per_line, im.bits_per_pixel
            if bpp != 32 or im.byte_order != 0 or im.depth not in (24, 32):
                raise X11Error("unsupported X visual (depth %d, %d bpp)" % (im.depth, bpp))
            raw = ctypes.string_at(im.data, bpl * h)
            masks = (im.red_mask, im.green_mask, im.blue_mask)
        finally:
            self.L.XDestroyImage(img)
        if bpl != 4 * w:  # strip row padding
            mv = memoryview(raw)
            raw = b"".join(mv[r * bpl:r * bpl + 4 * w] for r in range(h))
        if masks == (0xFF0000, 0x00FF00, 0x0000FF):  # little-endian BGRX
            r_i, g_i, b_i = 2, 1, 0
        elif masks == (0x0000FF, 0x00FF00, 0xFF0000):  # RGBX
            r_i, g_i, b_i = 0, 1, 2
        else:
            raise X11Error("unsupported pixel masks %r" % (masks,))
        n = w * h
        out = bytearray(3 * n)
        out[0::3] = raw[r_i::4]
        out[1::3] = raw[g_i::4]
        out[2::3] = raw[b_i::4]
        return w, h, bytes(out)


def monitor_count(display: str | None = None) -> int | None:
    """Monitors of the X screen as the server reports them: active RandR monitors (libXrandr, RandR
    1.5), else Xinerama screens (libXinerama); None when neither answers.  Never raises."""
    try:
        c = Conn.open(display)
    except Exception:  # noqa: BLE001
        return None
    try:
        for lib, fn in (("Xrandr", "XRRGetMonitors"), ("Xinerama", "XineramaQueryScreens")):
            try:
                L = ctypes.CDLL(ctypes.util.find_library(lib) or "lib%s.so.%d" % (lib, 2 if lib == "Xrandr" else 1))
                f = getattr(L, fn)
            except (OSError, AttributeError):
                continue
            n = c_int(0)
            f.restype = c_void_p
            if fn == "XRRGetMonitors":
                f.argtypes = [c_void_p, c_ulong, c_int, P(c_int)]
                p = f(c.dpy, c.root, 1, ctypes.byref(n))
                if p:
                    L.XRRFreeMonitors.argtypes = [c_void_p]
                    L.XRRFreeMonitors(p)
            else:
                act = getattr(L, "XineramaIsActive")
                act.restype, act.argtypes = c_int, [c_void_p]
                if not act(c.dpy):
                    continue
                f.argtypes = [c_void_p, P(c_int)]
                p = f(c.dpy, ctypes.byref(n))
                if p:
                    c.L.XFree(p)
            if n.value > 0:
                return n.value
        return None
    finally:
        c.close()
