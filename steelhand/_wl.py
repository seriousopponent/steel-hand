"""Tiny raw Wayland wire client (stdlib only), shared by apps and clipboard.

Not a general toolkit: connect, list globals, bind, send requests (with optional
fds), receive events.  Object ids are allocated client-side; the caller owns the
protocol semantics.
"""
from __future__ import annotations

import os
import select
import socket
import struct
import time

from . import env


class Unavailable(Exception):
    pass


def pstr(s: str) -> bytes:
    b = s.encode() + b"\0"
    return struct.pack("<I", len(b)) + b + b"\0" * ((-len(b)) % 4)


def rstr(body: bytes, off: int):
    n = struct.unpack_from("<I", body, off)[0]
    s = body[off + 4:off + 4 + n - 1].decode("utf-8", "replace") if n else None
    return s, off + 4 + ((n + 3) & ~3)


def rarray_u32(body: bytes, off: int) -> list[int]:
    n = struct.unpack_from("<I", body, off)[0]
    return list(struct.unpack_from("<%dI" % (n // 4), body, off + 4))


class Wl:
    def __init__(self, timeout: float = 5.0):
        path = env.wayland_socket()
        if not path:
            raise Unavailable("no Wayland socket (WAYLAND_DISPLAY=%r)" % os.environ.get("WAYLAND_DISPLAY"))
        self.s = socket.socket(socket.AF_UNIX)
        try:
            self.s.settimeout(timeout)
            self.s.connect(path)
            self.s.settimeout(None)
        except OSError as e:
            self.s.close()
            raise Unavailable("cannot connect to Wayland socket %s: %s" % (path, e))
        self.buf = b""
        self.fds: list[int] = []
        self.nid = 1
        self.globals: dict[str, tuple[int, int]] = {}
        # every advertised global, including several of the same interface (e.g. one wl_output per monitor)
        self.global_list: list[tuple[int, str, int]] = []
        try:
            self.reg = self.new_id()
            self.send(1, 1, struct.pack("<I", self.reg))
            self.roundtrip(self._on_global, timeout=timeout)
        except BaseException:
            self.close()
            raise

    def close(self):
        for fd in self.fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self.fds = []
        self.s.close()

    def new_id(self) -> int:
        self.nid += 1
        return self.nid

    def send(self, oid: int, op: int, payload: bytes = b"", fds=()):
        m = struct.pack("<II", oid, ((8 + len(payload)) << 16) | op) + payload
        if fds:
            socket.send_fds(self.s, [m], list(fds))
        else:
            self.s.sendall(m)

    def read(self, timeout: float) -> bool:
        r, _, _ = select.select([self.s], [], [], max(0.0, timeout))
        if not r:
            return False
        data, fds, _, _ = socket.recv_fds(self.s, 65536, 16)
        if not data:
            raise EOFError("Wayland connection closed")
        self.buf += data
        self.fds += fds
        return True

    def events(self):
        while len(self.buf) >= 8:
            oid, so = struct.unpack("<II", self.buf[:8])
            sz = so >> 16
            if len(self.buf) < sz:
                break
            body = self.buf[8:sz]
            self.buf = self.buf[sz:]
            if oid == 1 and (so & 0xFFFF) == 0:  # wl_display.error
                obj, code = struct.unpack_from("<II", body, 0)
                msg, _ = rstr(body, 8)
                raise Unavailable("wayland protocol error on object %d code %d: %s" % (obj, code, msg))
            yield oid, so & 0xFFFF, body

    def _on_global(self, oid, op, body):
        if oid == self.reg and op == 0:
            name = struct.unpack_from("<I", body, 0)[0]
            iface, off = rstr(body, 4)
            ver = struct.unpack_from("<I", body, off)[0]
            self.globals[iface] = (name, ver)
            self.global_list.append((name, iface, ver))

    def roundtrip(self, handler, timeout: float = 5.0):
        cb = self.new_id()
        self.send(1, 0, struct.pack("<I", cb))
        deadline = time.monotonic() + timeout
        while True:
            for oid, op, body in self.events():
                if oid == cb:
                    return
                handler(oid, op, body)
            if time.monotonic() > deadline:
                raise Unavailable("Wayland roundtrip timed out")
            self.read(deadline - time.monotonic())

    def bind(self, iface: str, ver: int) -> int:
        name, v = self.globals[iface]
        ver = min(ver, v)
        nid = self.new_id()
        self.send(self.reg, 0, struct.pack("<I", name) + pstr(iface) + struct.pack("<II", ver, nid))
        return nid

    # ---- additions for long-lived clients (steelhand.indicator)
    def bind_name(self, name: int, iface: str, ver: int) -> int:
        """Bind one specific global by registry name (for interfaces advertised several times)."""
        nid = self.new_id()
        self.send(self.reg, 0, struct.pack("<I", name) + pstr(iface) + struct.pack("<II", ver, nid))
        return nid

    def version_of(self, iface: str) -> int:
        return self.globals.get(iface, (0, 0))[1]

    def fileno(self) -> int:
        return self.s.fileno()

    def sync(self) -> int:
        """Send wl_display.sync; returns the wl_callback id whose done event (op 0) marks the reply."""
        cb = self.new_id()
        self.send(1, 0, struct.pack("<I", cb))
        return cb


def fixed(v: int) -> float:
    """wl_fixed_t (signed 24.8) -> float."""
    if v >= 1 << 31:
        v -= 1 << 32
    return v / 256.0


def parse_global(body: bytes) -> tuple[int, str, int]:
    """wl_registry.global event body -> (name, interface, version)."""
    name = struct.unpack_from("<I", body, 0)[0]
    iface, off = rstr(body, 4)
    return name, iface or "", struct.unpack_from("<I", body, off)[0]


# ---------------------------------------------------------------------------------------------
# Pointer position without touching input focus: ext-image-copy-capture-v1 cursor sessions.
#
# A cursor session is created for an output capture source; the compositor immediately sends
# enter + hotspot + position(x, y) (cursor hotspot, output buffer pixels) when the pointer is on
# that output, and nothing otherwise.  No frame is ever captured, no surface is mapped and no
# client sees a leave/enter, so the query is invisible to the human and to the apps.
# Measured on cosmic-comp: ~0.4 ms per query, accurate to 1 buffer pixel.
# (The alternative -- briefly giving an overlay surface a full input region and waiting for
# wl_pointer.enter -- was measured too: enter arrived after 1.5..147 ms, only when the compositor
# happened to re-evaluate focus, and it makes the app under the pointer see leave/enter.)

ICM = "ext_image_copy_capture_manager_v1"
OSM = "ext_output_image_capture_source_manager_v1"


class _LocOut:
    def __init__(self, gname, oid):
        self.gname, self.id = gname, oid
        self.xdg = 0
        self.geo_xy = (0, 0)
        self.transform = 0
        self.mode = None
        self.scale = 1
        self.lpos = self.lsize = None
        self.done = False
        self.name = ""

    def buffer_size(self):
        if not self.mode:
            return None
        w, h = self.mode
        return (h, w) if self.transform in (1, 3, 5, 7) else (w, h)

    def rect(self):
        """Global logical rect (x, y, w, h) or None."""
        bs = self.buffer_size()
        if self.lsize and self.lsize[0] > 0 and self.lsize[1] > 0:
            w, h = self.lsize
        elif bs:
            w, h = -(-bs[0] // max(1, self.scale)), -(-bs[1] // max(1, self.scale))
        else:
            return None
        x, y = self.lpos if self.lpos is not None else self.geo_xy
        return (x, y, w, h)


def output_layout(timeout: float = 1.0) -> list[dict]:
    """The compositor's outputs: [{"name", "buffer": (w, h) incl. transform, "logical": (x, y, w, h)
    from xdg-output (None without zxdg_output_manager_v1), "scale": wl_output integer scale}].
    One short-lived connection; raises Unavailable."""
    w = Wl()
    try:
        g = w.globals
        xdgm = w.bind("zxdg_output_manager_v1", 3) if "zxdg_output_manager_v1" in g else 0
        outs: dict[int, _LocOut] = {}
        names: dict[int, str] = {}
        h: dict = {}
        for gname, iface, ver in list(w.global_list):
            if iface != "wl_output":
                continue
            oid = w.bind_name(gname, "wl_output", min(4, ver))
            o = _LocOut(gname, oid)
            outs[oid] = o
            if xdgm:
                o.xdg = w.new_id()
                w.send(xdgm, 1, struct.pack("<II", o.xdg, oid))
                h[o.xdg] = o

        def on(oid, op, body):
            if oid in outs:
                o = outs[oid]
                if op == 4:
                    names[oid] = rstr(body, 0)[0] or ""
                else:
                    CursorLocator._on_output(o, op, body)
            elif oid in h:
                CursorLocator._on_xdg(h[oid], op, body)
        w.roundtrip(on, timeout=timeout)
        w.roundtrip(on, timeout=timeout)
        res = []
        for oid, o in outs.items():
            bs = o.buffer_size()
            if not bs:
                continue
            lg = None
            if o.lsize and o.lsize[0] > 0 and o.lsize[1] > 0:
                x, y = o.lpos if o.lpos is not None else o.geo_xy
                lg = (x, y, o.lsize[0], o.lsize[1])
            res.append({"name": names.get(oid) or "output-%d" % o.gname, "buffer": bs, "logical": lg,
                        "scale": o.scale})
        return res
    finally:
        w.close()


# Compositors whose cursor sessions are wlroots' (types/ext_image_capture_source_v1): `enter` is sent
# exactly while the output shows the pointer as a HARDWARE cursor.  When wlroots draws software
# cursors instead (WLR_NO_HARDWARE_CURSORS=1, or -- seen on sway 1.12 / wlroots 0.20.2 -- for the rest
# of the session after one screenshot with the cursor painted in, e.g. `grim -c`), no session gets
# `enter` and every session keeps repeating the LAST hardware-cursor position: frozen, not current.
WLROOTS_CURSOR_SESSIONS = ("sway", "swayfx", "labwc", "river", "wayfire", "dwl", "mango", "scroll")


def pick_cursor(results, strict: bool):
    """Which cursor-session answer is the pointer?  results: [(output, {"in": bool, "pos": (x, y)})]
    with only the sessions that reported a position.  -> (output, (px, py), entered, inside, reason):
    output None when no answer can be trusted (reason says why).

    The session of the output the pointer is on gets `enter`; some compositors (sway 1.12) also send
    every OTHER output's session a stale in-range `position` (where the pointer last was on it), so
    `enter` decides, and a position inside the output only breaks ties.  Without any `enter`:
    ``strict`` (the compositor is known to send it) -> nothing is current; otherwise (a compositor
    that may never send `enter`) the best position, preferring one inside its output, as before."""
    best = None
    for o, st in results:
        bw, bh = o.buffer_size()
        px, py = st["pos"]
        inside = 0 <= px < bw and 0 <= py < bh
        rank = (bool(st.get("in")), inside)
        if best is None or rank > best[0]:
            best = (rank, o, (px, py))
    if best is None:
        return None, None, False, False, "no output reported a cursor position"
    (entered, inside), o, pos = best
    if not entered:
        if strict:
            return (None, None, False, inside,
                    "the compositor reports the pointer on no output (it draws a software cursor, or the "
                    "pointer is hidden); its cursor positions are stale")
    return o, pos, entered, inside, ""


class CursorLocator:
    """Where is the pointer?  ``query()`` -> (nx, ny) normalized over the union of all outputs
    (the full-desktop screenshot), or None.  Raises ``Unavailable`` from the constructor when the
    compositor lacks the protocols (GNOME, older compositors)."""

    enter_seen = False       # (class defaults: set per instance in __init__)
    strict_enter = False
    last_reason = ""

    def __init__(self, timeout: float = 0.06):
        import threading
        self.timeout = timeout
        # a compositor that sends `enter` (seen once on this connection, or wlroots) never reports a
        # current position without it: positions without `enter` are then stale (see pick_cursor)
        self.enter_seen = False
        self.strict_enter = env.compositor() in WLROOTS_CURSOR_SESSIONS
        self.last_reason = ""
        self.w = Wl()
        g = self.w.globals
        missing = [i for i in (ICM, OSM, "wl_seat") if i not in g]
        if missing:
            self.w.close()
            raise Unavailable("compositor lacks %s" % ", ".join(missing))
        self.lock = threading.Lock()
        self.icm = self.w.bind(ICM, 1)
        self.osm = self.w.bind(OSM, 1)
        self.seat = self.w.bind("wl_seat", min(5, self.w.version_of("wl_seat")))
        self.xdgm = self.w.bind("zxdg_output_manager_v1", 3) if "zxdg_output_manager_v1" in g else 0
        self.ptr = 0
        self.outs: dict[int, _LocOut] = {}
        self.h: dict = {}
        self.last_ms: float | None = None
        for name, iface, ver in list(self.w.global_list):
            if iface == "wl_output":
                self._add_output(name, ver)
        try:
            self.w.roundtrip(self._dispatch, timeout=2.0)
            self.w.roundtrip(self._dispatch, timeout=2.0)
        except (Unavailable, OSError, EOFError) as e:
            self.w.close()
            raise Unavailable("initial roundtrip failed: %s" % e)
        if not self.ptr:
            self.w.close()
            raise Unavailable("the seat has no pointer")

    # -- plumbing
    def _dispatch(self, oid, op, body):
        if oid == self.w.reg:
            if op == 0:
                name, iface, ver = parse_global(body)
                self.w.globals[iface] = (name, ver)
                self.w.global_list.append((name, iface, ver))
                if iface == "wl_output":
                    self._add_output(name, ver)
            elif op == 1:
                o = self.outs.pop(struct.unpack_from("<I", body)[0], None)
                if o is not None:
                    self.h.pop(o.id, None)
                    self.h.pop(o.xdg, None)
            return
        if oid == self.seat:
            if op == 0 and struct.unpack_from("<I", body)[0] & 1 and not self.ptr:
                self.ptr = self.new_ptr()
            return
        fn = self.h.get(oid)
        if fn:
            fn(op, body)

    def new_ptr(self) -> int:
        p = self.w.new_id()
        self.w.send(self.seat, 0, struct.pack("<I", p))
        self.h[p] = lambda op, b: None
        return p

    def _add_output(self, gname, ver):
        if gname in self.outs:
            return
        oid = self.w.bind_name(gname, "wl_output", min(4, ver))
        o = _LocOut(gname, oid)
        self.outs[gname] = o
        self.h[oid] = lambda op, b, o=o: self._on_output(o, op, b)
        if self.xdgm:
            o.xdg = self.w.new_id()
            self.w.send(self.xdgm, 1, struct.pack("<II", o.xdg, oid))
            self.h[o.xdg] = lambda op, b, o=o: self._on_xdg(o, op, b)

    @staticmethod
    def _on_output(o, op, body):
        if op == 0:
            x, y = struct.unpack_from("<ii", body, 0)
            off = 20
            _make, off = rstr(body, off)
            _model, off = rstr(body, off)
            o.geo_xy = (x, y)
            o.transform = struct.unpack_from("<i", body, off)[0]
        elif op == 1:
            flags, mw, mh = struct.unpack_from("<Iii", body, 0)
            if flags & 1:
                o.mode = (mw, mh)
        elif op == 2:
            o.done = True
        elif op == 3:
            o.scale = max(1, struct.unpack_from("<i", body, 0)[0])
        elif op == 4:
            o.name = rstr(body, 0)[0] or ""

    @staticmethod
    def _on_xdg(o, op, body):
        if op == 0:
            o.lpos = struct.unpack_from("<ii", body, 0)
        elif op == 1:
            o.lsize = struct.unpack_from("<ii", body, 0)

    def _pump_until(self, cb: int, deadline: float) -> bool:
        while True:
            for oid, op, body in self.w.events():
                if oid == cb:
                    return True
                self._dispatch(oid, op, body)
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            self.w.read(left)

    def output_count(self) -> int | None:
        """wl_output globals advertised right now (the compositor adds/removes one per enabled monitor):
        a cheap hot-plug signal (~one roundtrip).  None if the roundtrip did not complete in time."""
        with self.lock:
            cb = self.w.sync()
            if not self._pump_until(cb, time.monotonic() + self.timeout):
                return None
            return len(self.outs)

    # -- the query
    def query(self):
        d = self.query_detail()
        return d["norm"] if d else None

    def query_detail(self):
        """-> {"output": wl_output name ("" if unknown), "rect": that output's global logical rect,
        "global": (gx, gy) global logical position, "norm": like query()} or None.  The output is
        the one whose cursor session reports the pointer inside it (the compositor sends a position
        only for the output the pointer is on)."""
        with self.lock:
            t0 = time.monotonic()
            try:
                return self._query(t0)
            finally:
                self.last_ms = (time.monotonic() - t0) * 1000.0

    def _query(self, t0):
        outs = [o for o in self.outs.values() if o.done and o.rect() and o.buffer_size()]
        if not outs or not self.ptr:
            return None
        sess = []
        for o in outs:
            src = self.w.new_id()
            self.w.send(self.osm, 0, struct.pack("<II", src, o.id))
            cs = self.w.new_id()
            self.w.send(self.icm, 1, struct.pack("<III", cs, src, self.ptr))
            st: dict = {}
            sess.append((o, src, cs, st))

            def on_cs(op, body, st=st):
                if op == 0:
                    st["in"] = True
                    self.enter_seen = True
                elif op == 1:
                    st.pop("in", None)
                    st.pop("pos", None)
                elif op == 2:
                    st["pos"] = struct.unpack_from("<ii", body)
            self.h[cs] = on_cs
        cb = self.w.sync()
        try:
            ok = self._pump_until(cb, t0 + self.timeout)
        finally:
            for _o, src, cs, _st in sess:
                self.h.pop(cs, None)
                self.w.send(cs, 0)    # ext_image_copy_capture_cursor_session_v1.destroy
                self.w.send(src, 0)   # ext_image_capture_source_v1.destroy
        if not ok:
            self.last_reason = "the compositor did not answer in time"
            return None
        u = None
        rects = [o.rect() for o in self.outs.values() if o.done and o.rect()]
        if rects:
            x0 = min(r[0] for r in rects)
            y0 = min(r[1] for r in rects)
            x1 = max(r[0] + r[2] for r in rects)
            y1 = max(r[1] + r[3] for r in rects)
            u = (x0, y0, x1 - x0, y1 - y0)
        o, pos, _entered, _inside, why = pick_cursor(
            [(o, st) for o, _src, _cs, st in sess if "pos" in st], self.strict_enter or self.enter_seen)
        self.last_reason = why
        if o is None or u is None or u[2] <= 0 or u[3] <= 0:
            return None
        px, py = pos
        bw, bh = o.buffer_size()
        ox, oy, lw, lh = o.rect()
        gx = ox + min(max(px, 0), bw - 1) * lw / float(bw)
        gy = oy + min(max(py, 0), bh - 1) * lh / float(bh)
        return {"output": o.name, "rect": (ox, oy, lw, lh), "global": (gx, gy), "inside": _inside,
                "norm": (min(1.0, max(0.0, (gx - u[0]) / u[2])), min(1.0, max(0.0, (gy - u[1]) / u[3])))}

    def close(self):
        try:
            self.w.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------------------------
# Full-desktop screenshot without any helper program: ext-image-copy-capture-v1 frames of every
# output (ext-output-image-capture-source-v1) into wl_shm buffers.  Offered to normal clients by
# Mir/Miriway (Fedora's LXQt Wayland session), sway >= 1.12, niri, cosmic-comp ...  (KWin and
# Mutter do not offer it to normal clients; they keep using the portal / their own tools.)

SHM_XRGB = {0: "bgra", 1: "bgra",                 # wl_shm argb8888 / xrgb8888: B,G,R,A bytes
            0x34324241: "rgba", 0x34324258: "rgba"}   # abgr8888 'AB24' / xbgr8888 'XB24': R,G,B,A


class _CapOut(_LocOut):
    pass


def _memfd(size: int) -> int:
    fd = os.memfd_create("steelhand-shot", getattr(os, "MFD_CLOEXEC", 1))
    os.ftruncate(fd, size)
    return fd


def capture_outputs(timeout: float = 3.0) -> list[dict]:
    """-> [{"name", "rect": global logical (x, y, w, h), "size": (bw, bh), "order": "bgra"|"rgba",
    "stride", "data": bytes}] for every output, or Unavailable.  Only untransformed frames are
    accepted (a rotated output raises Unavailable, so the caller falls back to another backend)."""
    import mmap
    w = Wl(timeout=timeout)
    deadline = time.monotonic() + timeout
    fds: list[int] = []
    try:
        g = w.globals
        missing = [i for i in (ICM, OSM, "wl_shm") if i not in g]
        if missing:
            raise Unavailable("compositor lacks %s" % ", ".join(missing))
        icm = w.bind(ICM, 1)
        osm = w.bind(OSM, 1)
        shm = w.bind("wl_shm", 1)
        xdgm = w.bind("zxdg_output_manager_v1", 3) if "zxdg_output_manager_v1" in g else 0
        outs: dict[int, _CapOut] = {}
        h: dict = {}
        for name, iface, ver in list(w.global_list):
            if iface != "wl_output":
                continue
            oid = w.bind_name(name, "wl_output", min(4, ver))
            o = _CapOut(name, oid)
            outs[oid] = o
            h[oid] = lambda op, b, o=o: CursorLocator._on_output(o, op, b)
            if xdgm:
                o.xdg = w.new_id()
                w.send(xdgm, 1, struct.pack("<II", o.xdg, oid))
                h[o.xdg] = lambda op, b, o=o: CursorLocator._on_xdg(o, op, b)

        def disp(oid, op, body):
            fn = h.get(oid)
            if fn:
                fn(op, body)
        w.roundtrip(disp, timeout=max(0.1, deadline - time.monotonic()))
        w.roundtrip(disp, timeout=max(0.1, deadline - time.monotonic()))
        outs_ok = [o for o in outs.values() if o.done and o.rect()]
        if not outs_ok:
            raise Unavailable("no wl_output with a known geometry")
        # one capture session per output: it announces buffer size + shm formats, then done
        sess = []
        for o in outs_ok:
            src, cs = w.new_id(), w.new_id()
            w.send(osm, 0, struct.pack("<II", src, o.id))
            w.send(icm, 0, struct.pack("<III", cs, src, 0))
            st: dict = {"fmts": []}

            def on_cs(op, body, st=st):
                if op == 0:
                    st["size"] = struct.unpack_from("<II", body)
                elif op == 1:
                    st["fmts"].append(struct.unpack_from("<I", body)[0])
                elif op == 4:
                    st["done"] = True
                elif op == 5:
                    st["stopped"] = True
            h[cs] = on_cs
            sess.append((o, src, cs, st))

        def pump(cond):
            while not cond():
                for oid, op, body in w.events():
                    disp(oid, op, body)
                if cond():
                    return
                left = deadline - time.monotonic()
                if left <= 0:
                    raise Unavailable("the compositor did not answer the capture in time")
                w.read(left)
        pump(lambda: all(st.get("done") or st.get("stopped") for _o, _s, _c, st in sess))
        frames = []
        for o, src, cs, st in sess:
            if st.get("stopped") or "size" not in st:
                raise Unavailable("capture session of output %s stopped" % (o.name or o.gname))
            fmt = next((f for f in (1, 0, 0x34324258, 0x34324241) if f in st["fmts"]), None)
            if fmt is None:
                raise Unavailable("no supported shm format offered (%s)" % st["fmts"])
            bw, bh = st["size"]
            stride = bw * 4
            size = stride * bh
            fd = _memfd(size)
            fds.append(fd)
            pool, buf, fr = w.new_id(), w.new_id(), w.new_id()
            w.send(shm, 0, struct.pack("<Ii", pool, size), fds=[fd])
            w.send(pool, 0, struct.pack("<IiiiiI", buf, 0, bw, bh, stride, fmt))
            w.send(pool, 1)                                   # wl_shm_pool.destroy (buffer keeps it)
            w.send(cs, 0, struct.pack("<I", fr))              # session.create_frame
            fst: dict = {}

            def on_fr(op, body, fst=fst):
                if op == 0:
                    fst["transform"] = struct.unpack_from("<I", body)[0]
                elif op == 3:
                    fst["ready"] = True
                elif op == 4:
                    fst["failed"] = struct.unpack_from("<I", body)[0]
            h[fr] = on_fr
            w.send(fr, 1, struct.pack("<I", buf))             # attach_buffer
            w.send(fr, 2, struct.pack("<iiii", 0, 0, bw, bh))  # damage_buffer (whole buffer)
            w.send(fr, 3)                                     # capture
            frames.append((o, src, cs, fr, buf, fd, bw, bh, stride, fmt, fst))
        pump(lambda: all(f[-1].get("ready") or "failed" in f[-1] for f in frames))
        out = []
        for o, src, cs, fr, buf, fd, bw, bh, stride, fmt, fst in frames:
            if "failed" in fst:
                raise Unavailable("the compositor failed to capture output %s (reason %d)"
                                  % (o.name or o.gname, fst["failed"]))
            if fst.get("transform", 0) != 0:
                raise Unavailable("output %s is transformed (%d): not supported here"
                                  % (o.name or o.gname, fst["transform"]))
            with mmap.mmap(fd, stride * bh, mmap.MAP_SHARED, mmap.PROT_READ) as m:
                data = bytes(m)
            out.append({"name": o.name, "rect": o.rect(), "size": (bw, bh), "order": SHM_XRGB[fmt],
                        "stride": stride, "data": data})
        for o, src, cs, fr, buf, *_r in frames:
            for oid, op in ((fr, 0), (cs, 1), (src, 0), (buf, 0)):
                try:
                    w.send(oid, op)
                except OSError:
                    pass
        return out
    except (OSError, EOFError, struct.error) as e:
        raise Unavailable("capture failed: %s" % e)
    finally:
        for fd in fds:
            try:
                os.close(fd)
            except OSError:
                pass
        w.close()


def to_rgb(data: bytes, order: str, stride: int, width: int, height: int) -> bytes:
    """BGRA/RGBA rows (with stride) -> packed RGB."""
    if stride != width * 4:
        data = b"".join(data[r * stride:r * stride + width * 4] for r in range(height))
    n = width * height
    rgb = bytearray(n * 3)
    if order == "bgra":
        rgb[0::3], rgb[1::3], rgb[2::3] = data[2::4], data[1::4], data[0::4]
    else:
        rgb[0::3], rgb[1::3], rgb[2::3] = data[0::4], data[1::4], data[2::4]
    return bytes(rgb)
