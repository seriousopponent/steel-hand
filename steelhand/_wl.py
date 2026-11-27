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


class CursorLocator:
    """Where is the pointer?  ``query()`` -> (nx, ny) normalized over the union of all outputs
    (the full-desktop screenshot), or None.  Raises ``Unavailable`` from the constructor when the
    compositor lacks the protocols (GNOME, older compositors)."""

    def __init__(self, timeout: float = 0.06):
        import threading
        self.timeout = timeout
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
            return None
        u = None
        rects = [o.rect() for o in self.outs.values() if o.done and o.rect()]
        if rects:
            x0 = min(r[0] for r in rects)
            y0 = min(r[1] for r in rects)
            x1 = max(r[0] + r[2] for r in rects)
            y1 = max(r[1] + r[3] for r in rects)
            u = (x0, y0, x1 - x0, y1 - y0)
        best = None
        for o, _src, _cs, st in sess:
            if "pos" not in st:
                continue
            bw, bh = o.buffer_size()
            px, py = st["pos"]
            inside = 0 <= px < bw and 0 <= py < bh
            if best is None or (inside and not best[0]):
                best = (inside, o, px, py, bw, bh)
        if best is None or u is None or u[2] <= 0 or u[3] <= 0:
            return None
        _inside, o, px, py, bw, bh = best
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
