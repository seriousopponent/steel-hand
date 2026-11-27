"""X11 XTEST input backend (ctypes on libX11 + libXtst), stdlib only.

Used when /dev/uinput is not writable but the session is X11.  Events are
injected into the X server as if they came from the "Virtual core XTEST"
devices, so they reach every X client -- but nothing outside that X server (on
a Wayland session XTEST only reaches XWayland clients, which is why the
controller never picks it there on its own).

``XTestPointer`` / ``XTestKeyboard`` mimic the ``emit([(type, code, value)])``
interface of ``uinput.UInputDevice`` so the controller code is shared:

* EV_KEY with an evdev key code  -> XTestFakeKeyEvent(keycode = code + 8)
* EV_KEY BTN_LEFT/MIDDLE/RIGHT/SIDE/EXTRA -> buttons 1/2/3/8/9
* EV_ABS ABS_X/ABS_Y (0..65535)  -> XTestFakeMotionEvent in root pixels
* EV_REL REL_WHEEL +-n / REL_HWHEEL +-n -> buttons 4/5 and 6/7, n clicks
  (hi-res wheel axes are ignored: the X core protocol has whole notches only)
"""

from __future__ import annotations

import ctypes
import ctypes.util
import errno
import os
import select
import socket
import threading
import time

from . import uinput as _ui

X_KEYCODE_MAX = 255
EVDEV_OFFSET = 8

BUTTON_MAP = {_ui.BTN_LEFT: 1, _ui.BTN_MIDDLE: 2, _ui.BTN_RIGHT: 3,
              _ui.BTN_SIDE: 8, _ui.BTN_EXTRA: 9}
WHEEL_UP, WHEEL_DOWN, WHEEL_LEFT, WHEEL_RIGHT = 4, 5, 6, 7


class XTestError(OSError):
    pass


_libs = None
_XErrorHandler = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
_last_x_error = {"code": 0}


def _on_x_error(_dpy, ev):
    try:
        # XErrorEvent: int type; Display*; XID resourceid; ulong serial; uchar error_code ...
        _last_x_error["code"] = ctypes.cast(ev, ctypes.POINTER(ctypes.c_ubyte))[32]
    except Exception:  # noqa: BLE001
        _last_x_error["code"] = -1
    return 0


_x_error_cb = _XErrorHandler(_on_x_error)


def _load():
    global _libs
    if _libs is not None:
        return _libs
    if _ui.ARCH_PROBLEM:
        raise XTestError(errno.ENOTSUP, _ui.ARCH_PROBLEM)
    try:
        x = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
        t = ctypes.CDLL(ctypes.util.find_library("Xtst") or "libXtst.so.6")
    except OSError as e:
        raise XTestError(errno.ENOENT, f"libX11/libXtst not available: {e}") from None
    P, I, U, UL = ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_ulong
    x.XOpenDisplay.restype, x.XOpenDisplay.argtypes = P, [ctypes.c_char_p]
    x.XCloseDisplay.restype, x.XCloseDisplay.argtypes = I, [P]
    x.XFlush.restype, x.XFlush.argtypes = I, [P]
    x.XSync.restype, x.XSync.argtypes = I, [P, I]
    x.XDefaultScreen.restype, x.XDefaultScreen.argtypes = I, [P]
    x.XRootWindow.restype, x.XRootWindow.argtypes = UL, [P, I]
    x.XConnectionNumber.restype, x.XConnectionNumber.argtypes = I, [P]
    x.XSetErrorHandler.restype, x.XSetErrorHandler.argtypes = P, [P]
    x.XGetGeometry.restype = I
    x.XGetGeometry.argtypes = [P, UL, ctypes.POINTER(UL), ctypes.POINTER(I), ctypes.POINTER(I),
                               ctypes.POINTER(U), ctypes.POINTER(U), ctypes.POINTER(U),
                               ctypes.POINTER(U)]
    x.XQueryPointer.restype = I
    x.XQueryPointer.argtypes = [P, UL, ctypes.POINTER(UL), ctypes.POINTER(UL), ctypes.POINTER(I),
                                ctypes.POINTER(I), ctypes.POINTER(I), ctypes.POINTER(I),
                                ctypes.POINTER(U)]
    t.XTestQueryExtension.restype = I
    t.XTestQueryExtension.argtypes = [P, ctypes.POINTER(I), ctypes.POINTER(I), ctypes.POINTER(I),
                                      ctypes.POINTER(I)]
    t.XTestFakeMotionEvent.restype, t.XTestFakeMotionEvent.argtypes = I, [P, I, I, I, UL]
    t.XTestFakeButtonEvent.restype, t.XTestFakeButtonEvent.argtypes = I, [P, U, I, UL]
    t.XTestFakeKeyEvent.restype, t.XTestFakeKeyEvent.argtypes = I, [P, U, I, UL]
    _libs = (x, t)
    return _libs


def _display_name(display: str | None) -> str:
    return display or os.environ.get("DISPLAY") or ""


def available(display: str | None = None) -> tuple[bool, str]:
    """(True, "") when an X server with XTEST is reachable on ``display``."""
    name = _display_name(display)
    if not name:
        return False, "no X display (DISPLAY is not set)"
    try:
        x = XTest(name)
    except XTestError as e:
        return False, e.strerror or str(e)
    x.close()
    return True, ""


class XTest:
    """One Xlib connection used only for XTEST injection (thread-safe)."""

    def __init__(self, display: str | None = None, require_xtest: bool = True):
        """``require_xtest=False``: a plain connection used only for queries
        (``pointer_position`` / ``screen_size``), e.g. for the uinput backend on X11."""
        self.x, self.t = _load()
        self.display_name = _display_name(display)
        if not self.display_name:
            raise XTestError(errno.ENOENT, "no X display (DISPLAY is not set)")
        # never let a stray X error kill the process (the default handler exits)
        self.x.XSetErrorHandler(ctypes.cast(_x_error_cb, ctypes.c_void_p))
        self.dpy = self.x.XOpenDisplay(self.display_name.encode())
        if not self.dpy:
            raise XTestError(errno.ECONNREFUSED, f"cannot open X display {self.display_name!r}")
        I = ctypes.c_int
        a, b, c, d = I(), I(), I(), I()
        if not self.t.XTestQueryExtension(self.dpy, ctypes.byref(a), ctypes.byref(b),
                                          ctypes.byref(c), ctypes.byref(d)) and require_xtest:
            self.x.XCloseDisplay(self.dpy)
            self.dpy = None
            raise XTestError(errno.ENOTSUP, f"X server {self.display_name!r} has no XTEST extension")
        self.version = (c.value, d.value)
        self.screen = self.x.XDefaultScreen(self.dpy)
        self.root = self.x.XRootWindow(self.dpy, self.screen)
        self._fd = self.x.XConnectionNumber(self.dpy)
        self._lock = threading.RLock()
        self._size: tuple[int, int] | None = None
        self._size_at = 0.0
        self._closed = False

    # -- connection health (Xlib's IO error handler would exit the process) --
    def _check_alive(self):
        if self._closed or not self.dpy:
            raise XTestError(errno.EBADF, "XTEST connection is closed")
        try:
            r, _, x = select.select([self._fd], [], [self._fd], 0)
            if x:
                raise OSError("exceptional condition")
            if r:
                s = socket.socket(fileno=os.dup(self._fd))
                try:
                    s.setblocking(False)
                    if s.recv(1, socket.MSG_PEEK) == b"":
                        raise OSError("X server closed the connection")
                except BlockingIOError:
                    pass
                finally:
                    s.close()
        except OSError as e:
            self._closed = True     # never touch the Display again (Xlib would exit())
            raise XTestError(errno.EPIPE, f"X server {self.display_name!r} went away: {e}") from None

    def screen_size(self) -> tuple[int, int]:
        """Root window size in pixels (cached for 1 s; follows RandR changes)."""
        with self._lock:
            now = time.monotonic()
            if self._size is None or now - self._size_at > 1.0:
                self._check_alive()
                UL, I, U = ctypes.c_ulong, ctypes.c_int, ctypes.c_uint
                r, xx, yy, w, h, bw, dep = UL(), I(), I(), U(), U(), U(), U()
                if not self.x.XGetGeometry(self.dpy, self.root, ctypes.byref(r), ctypes.byref(xx),
                                           ctypes.byref(yy), ctypes.byref(w), ctypes.byref(h),
                                           ctypes.byref(bw), ctypes.byref(dep)):
                    raise XTestError(errno.EIO, "XGetGeometry(root) failed")
                self._size, self._size_at = (int(w.value), int(h.value)), now
            return self._size

    def pointer_position(self) -> tuple[int, int] | None:
        """Root-window pointer position in pixels (XQueryPointer), or None when the pointer
        is on another screen of this display."""
        with self._lock:
            self._check_alive()
            UL, I, U = ctypes.c_ulong, ctypes.c_int, ctypes.c_uint
            r, c, rx, ry, wx, wy, m = UL(), UL(), I(), I(), I(), I(), U()
            same = self.x.XQueryPointer(self.dpy, self.root, ctypes.byref(r), ctypes.byref(c),
                                        ctypes.byref(rx), ctypes.byref(ry), ctypes.byref(wx),
                                        ctypes.byref(wy), ctypes.byref(m))
            if not same:
                return None
            return rx.value, ry.value

    def motion(self, x: int, y: int):
        with self._lock:
            self._check_alive()
            self.t.XTestFakeMotionEvent(self.dpy, -1, int(x), int(y), 0)
            self.x.XFlush(self.dpy)

    def button(self, button: int, down: bool):
        with self._lock:
            self._check_alive()
            self.t.XTestFakeButtonEvent(self.dpy, int(button), 1 if down else 0, 0)
            self.x.XFlush(self.dpy)

    def key(self, x_keycode: int, down: bool):
        if not 8 <= x_keycode <= X_KEYCODE_MAX:
            raise XTestError(errno.EINVAL, f"X keycode {x_keycode} is outside 8..255 (X11 cannot "
                             "deliver evdev key codes above 247)")
        with self._lock:
            self._check_alive()
            self.t.XTestFakeKeyEvent(self.dpy, int(x_keycode), 1 if down else 0, 0)
            self.x.XFlush(self.dpy)

    def sync(self):
        with self._lock:
            self._check_alive()
            self.x.XSync(self.dpy, 0)

    def close(self):
        with self._lock:
            if self.dpy and not self._closed:
                try:
                    self.x.XSync(self.dpy, 0)
                except Exception:  # noqa: BLE001
                    pass
                self.x.XCloseDisplay(self.dpy)
            self._closed = True
            self.dpy = None


class _Adapter:
    supports_hires = False

    def __init__(self, xt: XTest, name: str):
        self.xt = xt
        self.name = name
        self.event_node = None
        self.sysname = None
        self.ready_method = "xtest"
        self.picked_up = True
        self.ready_after = 0.0
        self._closed = False

    def led(self, code):  # LEDs: use the XKB state instead (keymap module)
        return None

    def poll_leds(self):
        return {}

    def udev_properties(self):
        return {}

    def close(self):
        self._closed = True

    def _guard(self):
        if self._closed:
            raise XTestError(errno.EBADF, f"device '{self.name}' is closed")


class XTestKeyboard(_Adapter):
    def __init__(self, xt: XTest):
        super().__init__(xt, "XTEST keyboard")

    def emit(self, events, syn: bool = True):
        self._guard()
        for ty, code, val in events:
            if ty == _ui.EV_KEY and val in (0, 1):
                self.xt.key(code + EVDEV_OFFSET, bool(val))


class XTestPointer(_Adapter):
    def __init__(self, xt: XTest):
        super().__init__(xt, "XTEST pointer")
        self._abs = [None, None]

    def to_pixels(self, ax: int, ay: int) -> tuple[int, int]:
        w, h = self.xt.screen_size()
        return (min(w - 1, max(0, ax * w // (_ui.ABS_MAX + 1))),
                min(h - 1, max(0, ay * h // (_ui.ABS_MAX + 1))))

    def emit(self, events, syn: bool = True):
        self._guard()
        moved = False
        for ty, code, val in events:
            if ty == _ui.EV_ABS and code in (_ui.ABS_X, _ui.ABS_Y):
                self._abs[code] = int(val)
                moved = True
            elif ty == _ui.EV_KEY:
                b = BUTTON_MAP.get(code)
                if b is None:
                    raise XTestError(errno.EINVAL, f"button code {code:#x} has no X11 equivalent")
                if moved:
                    self._flush_motion()
                    moved = False
                self.xt.button(b, bool(val))
            elif ty == _ui.EV_REL and code in (_ui.REL_WHEEL, _ui.REL_HWHEEL) and val:
                if moved:
                    self._flush_motion()
                    moved = False
                if code == _ui.REL_WHEEL:
                    b = WHEEL_UP if val > 0 else WHEEL_DOWN
                else:
                    b = WHEEL_RIGHT if val > 0 else WHEEL_LEFT
                for _ in range(abs(int(val))):
                    self.xt.button(b, True)
                    self.xt.button(b, False)
        if moved:
            self._flush_motion()

    def _flush_motion(self):
        if None in self._abs:
            return
        self.xt.motion(*self.to_pixels(self._abs[0], self._abs[1]))
