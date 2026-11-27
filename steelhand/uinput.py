"""Low-level Linux uinput virtual devices, stdlib only (fcntl/struct/os).

Two (optionally three) virtual devices are created lazily and live for the
whole process:

* an ABSOLUTE pointer (ABS_X/ABS_Y 0..65535 + mouse buttons + wheels), which
  udev tags ID_INPUT_MOUSE and libinput treats as an absolute pointer, the same
  way it treats the QEMU USB tablet;
* a keyboard with KEY_* codes 1..255 (+ a few extras) enabled, plus the
  CapsLock/NumLock LEDs: compositors push the lock state to every keyboard's
  LEDs, so reading our own LED events tells the lock state even on machines
  whose physical keyboard has no LEDs.

The wheel lives on the absolute pointer itself (verified on cosmic-comp: hi-res
and legacy wheel events are combined correctly, one notch == one wheel click),
so no separate relative mouse is needed for scrolling.  A third device, a RELATIVE mouse
(``create_rel_pointer``), is created only on multi-monitor layouts whose compositor maps the
absolute pointer onto the monitor the pointer is on (COSMIC): a few relative steps across the
shared edge switch that monitor (see steelhand.calibrate).

Only the raw kernel ABI is used: UI_DEV_SETUP / UI_ABS_SETUP / UI_DEV_CREATE,
and ``struct input_event`` writes.
"""

from __future__ import annotations

import errno
import fcntl
import os
import struct
import threading
import time

# ---------------------------------------------------------------- constants --
EV_SYN, EV_KEY, EV_REL, EV_ABS, EV_MSC = 0x00, 0x01, 0x02, 0x03, 0x04
EV_LED = 0x11
LED_NUML, LED_CAPSL, LED_SCROLLL = 0x00, 0x01, 0x02
SYN_REPORT = 0

ABS_X, ABS_Y = 0x00, 0x01
REL_X, REL_Y = 0x00, 0x01
REL_HWHEEL, REL_WHEEL = 0x06, 0x08
REL_WHEEL_HI_RES, REL_HWHEEL_HI_RES = 0x0B, 0x0C

BTN_LEFT, BTN_RIGHT, BTN_MIDDLE = 0x110, 0x111, 0x112
BTN_SIDE, BTN_EXTRA = 0x113, 0x114
BUTTONS = {
    "left": BTN_LEFT, "right": BTN_RIGHT, "middle": BTN_MIDDLE,
    "side": BTN_SIDE, "back": BTN_SIDE, "extra": BTN_EXTRA, "forward": BTN_EXTRA,
}

BUS_VIRTUAL = 0x06
ABS_MAX = 65535
HI_RES_PER_NOTCH = 120

# keyboard codes we enable: 1..255 (covers everything on a PC keyboard incl.
# media keys) plus a few common higher ones.
KEYBOARD_CODES = list(range(1, 256)) + [0x161, 0x174, 0x176, 0x1D0, 0x240]

# ioctl numbers (asm-generic encoding, valid for x86/x86_64/arm/arm64)
_IOC_WRITE, _IOC_READ = 1, 2

# The ioctl encoding above, the input_event layout below and the XErrorEvent offsets used by
# steelhand.xtest/_x11 assume a 64-bit (LP64) asm-generic platform.  Anything else is refused
# with a clear message instead of misbehaving.
SUPPORTED_MACHINES = ("x86_64", "amd64", "aarch64", "arm64")


def arch_problem(machine: str | None = None, pointer_size: int | None = None) -> str | None:
    """None on a supported architecture, else a human-readable reason."""
    import platform
    m = (platform.machine() if machine is None else machine) or "unknown"
    ps = struct.calcsize("P") if pointer_size is None else pointer_size
    if ps != 8 or m.lower() not in SUPPORTED_MACHINES:
        return (f"unsupported architecture: {m} with {ps * 8}-bit pointers. Steel Hand's raw kernel "
                "(uinput ioctl / input_event) and Xlib structure layouts are only implemented for "
                "64-bit x86_64 and aarch64")
    return None


ARCH_PROBLEM = arch_problem()      # detected once at import


def _IOC(d, t, nr, size):
    return (d << 30) | (size << 16) | (ord(t) << 8) | nr


def _IO(t, nr):
    return _IOC(0, t, nr, 0)


def _IOW(t, nr, size):
    return _IOC(_IOC_WRITE, t, nr, size)


_SETUP_FMT = "<HHHH80sI"           # struct uinput_setup (input_id, name, ff_effects_max)
_ABS_SETUP_FMT = "<H2xiiiiii"      # struct uinput_abs_setup (code, pad, input_absinfo)

UI_DEV_CREATE = _IO("U", 1)
UI_DEV_DESTROY = _IO("U", 2)
UI_DEV_SETUP = _IOW("U", 3, struct.calcsize(_SETUP_FMT))
UI_ABS_SETUP = _IOW("U", 4, struct.calcsize(_ABS_SETUP_FMT))
UI_SET_EVBIT = _IOW("U", 100, 4)
UI_SET_KEYBIT = _IOW("U", 101, 4)
UI_SET_RELBIT = _IOW("U", 102, 4)
UI_SET_ABSBIT = _IOW("U", 103, 4)
UI_SET_LEDBIT = _IOW("U", 105, 4)
UI_GET_VERSION = _IOC(_IOC_READ, "U", 45, 4)
_SYSNAME_LEN = 64
UI_GET_SYSNAME = _IOC(_IOC_READ, "U", 44, _SYSNAME_LEN)

# struct input_event: struct timeval (2 x long) + u16 type + u16 code + s32 value
_EVENT_FMT = "@llHHi"

UINPUT_PATHS = ("/dev/uinput", "/dev/input/uinput")


class UInputError(OSError):
    pass


READY_GRACE = 0.12   # after the compositor opened our node (libinput device setup)
OPEN_GRACE = 0.25    # after an inotify IN_OPEN by an unknown process (less certain)
RULES_FILE = "60-steel-hand-uinput.rules"
MODULES_LOAD_FILE = "/etc/modules-load.d/steel-hand.conf"     # loads uinput at boot


def input_consumer_pids() -> list[int]:
    """PIDs (other than ours) that hold /dev/input/event* open and whose /proc
    fd table we may read, i.e. the compositor when it runs as our user."""
    me = os.getpid()
    out = []
    try:
        pids = [int(p) for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return out
    for pid in pids:
        if pid == me:
            continue
        d = f"/proc/{pid}/fd"
        try:
            for fd in os.listdir(d):
                try:
                    if os.readlink(f"{d}/{fd}").startswith("/dev/input/event"):
                        out.append(pid)
                        break
                except OSError:
                    continue
        except OSError:
            continue
    return out


def _pid_has_open(pid: int, path: str) -> bool:
    d = f"/proc/{pid}/fd"
    try:
        for fd in os.listdir(d):
            try:
                if os.readlink(f"{d}/{fd}") == path:
                    return True
            except OSError:
                continue
    except OSError:
        pass
    return False


def rules_file_path() -> str:
    """The udev rule shipped with Steel Hand (packaging/60-steel-hand-uinput.rules)."""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(here, "packaging", RULES_FILE)


def grant_commands() -> list[str]:
    """Exact commands (for the user to run) that grant uinput access."""
    return [
        f"sudo install -m 0644 '{rules_file_path()}' /etc/udev/rules.d/{RULES_FILE}",
        "sudo modprobe uinput",
        f"echo uinput | sudo tee {MODULES_LOAD_FILE}",
        "sudo udevadm control --reload-rules && sudo udevadm trigger --name-match=uinput",
    ]


def permission_help(path: str = "/dev/uinput") -> str:
    cmds = "; ".join(grant_commands())
    return (
        f"{path} is not writable by this user (uid {os.getuid()}). Steel Hand injects "
        "input through the kernel uinput device. Install the udev rule shipped as "
        f"{rules_file_path()} (KERNEL==\"uinput\", SUBSYSTEM==\"misc\", TAG+=\"uaccess\", "
        "OPTIONS+=\"static_node=uinput\": access for the user of the active local seat): "
        f"{cmds}. If access still fails, log out and back in (uaccess ACLs are applied "
        "per session). Alternatively add the user to a group that owns /dev/uinput."
    )


def find_uinput() -> str | None:
    for p in UINPUT_PATHS:
        if os.path.exists(p):
            return p
    return None


def check_access() -> tuple[bool, str]:
    if ARCH_PROBLEM:
        return False, ARCH_PROBLEM
    p = find_uinput()
    if p is None:
        return False, ("No /dev/uinput device node: the uinput kernel module is not loaded. "
                       + permission_help())
    if not os.access(p, os.R_OK | os.W_OK):
        return False, permission_help(p)
    return True, ""


def _nap(seconds: float, poll=None) -> None:
    """Sleep in short slices, calling ``poll()`` (which may raise) before each."""
    end = time.monotonic() + seconds
    while True:
        if poll is not None:
            poll()
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(0.01, left))


class _DirOpenWatch:
    """inotify IN_OPEN watch on a directory, filtered to one entry name.

    (Watching the node itself would need read permission on it.)"""
    IN_OPEN, IN_NONBLOCK, IN_CLOEXEC = 0x20, 0o4000, 0o2000000

    def __init__(self, fd: int, name: str):
        self.fd, self.name = fd, name.encode()

    @classmethod
    def create(cls, directory: str, name: str):
        try:
            import ctypes
            libc = ctypes.CDLL(None, use_errno=True)
            fd = libc.inotify_init1(cls.IN_NONBLOCK | cls.IN_CLOEXEC)
            if fd < 0:
                return None
            if libc.inotify_add_watch(fd, directory.encode(), cls.IN_OPEN) < 0:
                os.close(fd)
                return None
            return cls(fd, name)
        except Exception:  # noqa: BLE001 - optional optimisation
            return None

    def poll(self, timeout: float) -> bool:
        import select
        try:
            r, _, _ = select.select([self.fd], [], [], timeout)
            if not r:
                return False
            data = os.read(self.fd, 65536)
        except OSError:
            return False
        off, hit = 0, False
        while off + 16 <= len(data):
            _wd, _mask, _cookie, ln = struct.unpack_from("iIII", data, off)
            nm = data[off + 16:off + 16 + ln].split(b"\0", 1)[0]
            if nm == self.name:
                hit = True
            off += 16 + ln
        return hit

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


class UInputDevice:
    """One virtual evdev device."""

    def __init__(self, name: str, *, keys=(), rels=(), abs_axes=(), leds=(), product=0x0001,
                 settle: float = 0.0, poll=None):
        """``poll()``: called every ~10 ms during the pick-up wait and may raise (kill switch): the
        device is then destroyed again and the exception propagates."""
        path = find_uinput()
        if path is None:
            raise UInputError(errno.ENOENT, check_access()[1])
        try:
            # O_RDWR: LED state changes written by the compositor come back on the fd
            self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
        except PermissionError as e:
            raise UInputError(e.errno, permission_help(path)) from e
        except OSError as e:
            raise UInputError(e.errno, f"cannot open {path}: {e.strerror}. "
                              + permission_help(path)) from e
        self.name = name
        self.sysname: str | None = None
        self.event_node: str | None = None
        self._lock = threading.Lock()
        self._closed = False
        self.leds: dict[int, bool] = {}
        self.led_events = 0
        self.ready_method = "none"
        self.picked_up: bool | None = None
        self._rbuf = b""
        try:
            if keys:
                fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_KEY)
                for k in keys:
                    fcntl.ioctl(self.fd, UI_SET_KEYBIT, k)
            if rels:
                fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_REL)
                for r in rels:
                    fcntl.ioctl(self.fd, UI_SET_RELBIT, r)
            if leds:
                fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_LED)
                for led in leds:
                    fcntl.ioctl(self.fd, UI_SET_LEDBIT, led)
            if abs_axes:
                fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_ABS)
                for code, mn, mx, res in abs_axes:
                    fcntl.ioctl(self.fd, UI_SET_ABSBIT, code)
                    # value, minimum, maximum, fuzz, flat, resolution
                    fcntl.ioctl(self.fd, UI_ABS_SETUP,
                                struct.pack(_ABS_SETUP_FMT, code, 0, mn, mx, 0, 0, res))
            setup = struct.pack(_SETUP_FMT, BUS_VIRTUAL, 0x5348, product, 1,
                                name.encode()[:79], 0)
            fcntl.ioctl(self.fd, UI_DEV_SETUP, setup)
            fcntl.ioctl(self.fd, UI_DEV_CREATE)
        except OSError as e:
            os.close(self.fd)
            raise UInputError(e.errno, f"uinput setup of '{name}' failed: {e.strerror} "
                              "(kernel too old for UI_DEV_SETUP? needs Linux >= 4.5)") from e
        try:
            self._discover_node()
            self._wait_ready(settle, poll)
        except BaseException:
            self.close()
            raise

    # -- device discovery / settle ------------------------------------------
    def _discover_node(self):
        try:
            buf = fcntl.ioctl(self.fd, UI_GET_SYSNAME, bytes(_SYSNAME_LEN))
            self.sysname = buf.split(b"\0", 1)[0].decode()
        except OSError:
            return
        base = f"/sys/devices/virtual/input/{self.sysname}"
        for _ in range(100):
            try:
                for e in os.listdir(base):
                    if e.startswith("event"):
                        self.event_node = "/dev/input/" + e
                        return
            except OSError:
                pass
            time.sleep(0.01)

    def _wait_ready(self, settle: float, poll=None):
        """Wait until the compositor (libinput) has picked the device up.

        1. wait for udev to finish processing the node (/run/udev/data entry);
        2. if the input consumers (compositor) run as our user, poll their
           /proc/PID/fd until one of them has opened our event node, then wait a
           short configuration grace period (``ready_method == "proc"``);
        3. otherwise (compositor/X server runs as another user, /proc hidden)
           watch /dev/input with inotify for an IN_OPEN of our node
           (``"inotify"``), then a slightly longer grace period;
        4. otherwise sleep ``settle`` seconds (``"sleep"``).

        ``picked_up`` is True when an open was observed, False when consumers
        were visible but none opened the node in time (the compositor may ignore
        hot-plugged devices), None when it cannot be known."""
        self.ready_after: float | None = None
        t0 = time.monotonic()
        if not self.event_node:
            if settle > 0:
                _nap(settle, poll)
                self.ready_method = "sleep"
            return
        node = os.path.basename(self.event_node)
        ino = _DirOpenWatch.create(os.path.dirname(self.event_node), node) if settle > 0 else None
        try:
            try:
                with open(f"/sys/class/input/{node}/dev") as f:
                    majmin = f.read().strip()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not os.path.exists(f"/run/udev/data/c{majmin}"):
                    _nap(0.01, poll)
            except OSError:
                pass
            if settle <= 0:
                return
            consumers = input_consumer_pids()
            deadline = t0 + max(settle * 3, 2.0)
            opened_at = None
            while time.monotonic() < deadline:
                if poll is not None:
                    poll()
                if consumers and any(_pid_has_open(pid, self.event_node) for pid in consumers):
                    self.ready_after = time.monotonic() - t0
                    self.ready_method, self.picked_up = "proc", True
                    _nap(READY_GRACE, poll)
                    return
                if ino is not None and opened_at is None:
                    if ino.poll(0.01):
                        opened_at = time.monotonic()
                else:
                    if ino is None and not consumers:
                        break
                    time.sleep(0.01)
                if opened_at is not None and time.monotonic() - opened_at >= OPEN_GRACE:
                    # opened by a process whose fds we cannot see (root compositor/X server)
                    self.ready_after = opened_at - t0
                    self.ready_method, self.picked_up = "inotify", True
                    return
            if opened_at is not None:
                self.ready_after = opened_at - t0
                self.ready_method, self.picked_up = "inotify", True
                return
            if ino is None and not consumers:
                _nap(settle, poll)
                self.ready_method = "sleep"
                return
            # waited long enough and never saw the node opened
            self.ready_method = "timeout"
            self.picked_up = False if consumers and ino is not None else None
        finally:
            if ino is not None:
                ino.close()

    # -- LED state (written back by the compositor) ----------------------------
    def poll_leds(self) -> dict[int, bool]:
        """Drain EV_LED events the consumer wrote to our device -> {led: on}."""
        if self._closed:
            return self.leds
        sz = struct.calcsize(_EVENT_FMT)
        while True:
            try:
                data = os.read(self.fd, sz * 64)
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                break
            if not data:
                break
            self._rbuf += data
            while len(self._rbuf) >= sz:
                _s, _u, ty, code, val = struct.unpack(_EVENT_FMT, self._rbuf[:sz])
                self._rbuf = self._rbuf[sz:]
                if ty == EV_LED:
                    self.leds[code] = bool(val)
                    self.led_events += 1
        return self.leds

    def led(self, code: int) -> bool | None:
        """LED state from events or the kernel LED class device; None if unknown."""
        self.poll_leds()
        if code in self.leds:
            return self.leds[code]
        if self.sysname:
            name = {LED_CAPSL: "capslock", LED_NUML: "numlock", LED_SCROLLL: "scrolllock"}.get(code)
            base = f"/sys/devices/virtual/input/{self.sysname}"
            try:
                for e in os.listdir(base):
                    if e.endswith("::" + str(name)):
                        with open(f"{base}/{e}/brightness") as f:
                            return int(f.read().strip() or 0) > 0
            except (OSError, ValueError):
                pass
        return None

    def udev_properties(self) -> dict[str, str]:
        """Udev properties of the event node (from /run/udev/data)."""
        props: dict[str, str] = {}
        if not self.event_node:
            return props
        try:
            with open(f"/sys/class/input/{os.path.basename(self.event_node)}/dev") as f:
                majmin = f.read().strip()
            with open(f"/run/udev/data/c{majmin}") as f:
                for line in f:
                    if line.startswith("E:") and "=" in line:
                        k, v = line[2:].strip().split("=", 1)
                        props[k] = v
        except OSError:
            pass
        return props

    # -- events --------------------------------------------------------------
    def emit(self, events, syn: bool = True):
        """Write a list of (type, code, value) events, followed by SYN_REPORT."""
        if self._closed:
            raise UInputError(errno.EBADF, f"device '{self.name}' is closed")
        t = time.time()
        sec, usec = int(t), int((t % 1) * 1_000_000)
        data = b"".join(struct.pack(_EVENT_FMT, sec, usec, ty, code, val)
                        for ty, code, val in events)
        if syn:
            data += struct.pack(_EVENT_FMT, sec, usec, EV_SYN, SYN_REPORT, 0)
        with self._lock:
            view = memoryview(data)
            while view:
                try:
                    n = os.write(self.fd, view)
                except BlockingIOError:
                    time.sleep(0.001)
                    continue
                except OSError as e:
                    raise UInputError(e.errno, f"write to uinput device '{self.name}' "
                                      f"failed: {e.strerror}") from e
                view = view[n:]

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            fcntl.ioctl(self.fd, UI_DEV_DESTROY)
        except OSError:
            pass
        try:
            os.close(self.fd)
        except OSError:
            pass


# --------------------------------------------------------------- factories --
def create_pointer(settle: float = 0.6) -> UInputDevice:
    """Absolute pointer, classified like the QEMU USB tablet.

    Deliberately NO BTN_TOUCH / BTN_TOOL_* / INPUT_PROP_DIRECT (that would turn it
    into a touchscreen or tablet).  Resolution is ~ 65535 units over ~ 340 mm.
    """
    return UInputDevice(
        "Steel Hand Virtual Pointer",
        keys=(BTN_LEFT, BTN_RIGHT, BTN_MIDDLE, BTN_SIDE, BTN_EXTRA),
        rels=(REL_WHEEL, REL_HWHEEL, REL_WHEEL_HI_RES, REL_HWHEEL_HI_RES),
        abs_axes=((ABS_X, 0, ABS_MAX, 190), (ABS_Y, 0, ABS_MAX, 190)),
        product=0x0001,
        settle=settle,
    )


def create_rel_pointer(settle: float = 0.6, poll=None) -> UInputDevice:
    """RELATIVE mouse (REL_X/REL_Y).  Used only for short hops across the edge between two
    monitors: compositors that map the absolute pointer onto the monitor the pointer is on
    (cosmic-comp: ``seat.active_output()``) switch that monitor only on relative motion.  The
    buttons are declared so udev/libinput classify it as a mouse; they are never pressed."""
    return UInputDevice(
        "Steel Hand Virtual Mouse",
        keys=(BTN_LEFT, BTN_RIGHT, BTN_MIDDLE),
        rels=(REL_X, REL_Y),
        product=0x0003,
        settle=settle,
        poll=poll,
    )


def create_keyboard(settle: float = 0.6) -> UInputDevice:
    return UInputDevice(
        "Steel Hand Virtual Keyboard",
        keys=KEYBOARD_CODES,
        leds=(LED_NUML, LED_CAPSL, LED_SCROLLL),
        product=0x0002,
        settle=settle,
    )
