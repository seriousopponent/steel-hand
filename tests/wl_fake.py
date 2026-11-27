"""A minimal fake Wayland compositor (unix socket, in a thread) for protocol-decoding tests.

It speaks just enough wire protocol for steelhand.apps: wl_display (sync, get_registry),
wl_registry (globals, bind), and the toplevel-listing protocols in three flavours:
"cosmic" (ext_foreign_toplevel_list_v1 + zcosmic_toplevel_info_v1 with *delayed* state events,
like cosmic-comp), "wlr" (zwlr_foreign_toplevel_manager_v1) and "ext" (list only).
"""
from __future__ import annotations

import os
import select
import socket
import struct
import tempfile
import threading
import time


def pstr(s: str) -> bytes:
    b = s.encode() + b"\0"
    return struct.pack("<I", len(b)) + b + b"\0" * ((-len(b)) % 4)


def parr(vals) -> bytes:
    raw = struct.pack("<%dI" % len(vals), *vals)
    return struct.pack("<I", len(raw)) + raw


def msg(oid: int, op: int, payload: bytes = b"") -> bytes:
    return struct.pack("<II", oid, ((8 + len(payload)) << 16) | op) + payload


FLAVOURS = {
    "cosmic": [("wl_seat", 9), ("ext_foreign_toplevel_list_v1", 1), ("zcosmic_toplevel_info_v1", 3),
               ("zcosmic_toplevel_manager_v1", 4)],
    "wlr": [("wl_seat", 9), ("zwlr_foreign_toplevel_manager_v1", 3)],
    "ext": [("wl_seat", 9), ("ext_foreign_toplevel_list_v1", 1)],
    "none": [("wl_seat", 9), ("wl_compositor", 6)],
}


class FakeCompositor:
    """windows: list of dicts {title, app_id, states:[ints]}"""

    def __init__(self, flavour: str, windows: list[dict], focus_follows: bool = False,
                 retitle_on_focus: str | None = None):
        """focus_follows: a wlr activate(seat) really moves the 'activated' state (2) to that
        window (and unset_minimized clears 'minimized' (1)), as sway/labwc do; the connected
        client gets the new states (state + done events, like wlroots), later connections see them too.
        retitle_on_focus: the activated window changes its title to this (apps that show focus in
        their title)."""
        self.flavour, self.windows = flavour, windows
        self.focus_follows = focus_follows
        self.retitle_on_focus = retitle_on_focus
        self._inject: list = []                 # callables(ctx) -> bytes, run in the serving thread
        self._ilock = threading.Lock()
        self.wlr_requests: list[tuple[str, str]] = []   # (request, window title) in arrival order
        self.dir = tempfile.mkdtemp(prefix="sh-fakewl-")
        self.path = os.path.join(self.dir, "wl-fake")
        self.srv = socket.socket(socket.AF_UNIX)
        self.srv.bind(self.path)
        self.srv.listen(2)
        self.stop_flag = False
        self.activated: list[int] = []
        self.t = threading.Thread(target=self._serve, daemon=True)
        self.t.start()

    def replace_window(self, idx: int, window: dict):
        """wlr: window idx closes and `window` opens (appended), announced to the connected client."""
        def ev(ctx):
            h = ctx["handles"].pop(idx)
            self.windows.pop(idx)
            out = msg(h, 6)                                   # closed
            nh = ctx["next"][0]
            ctx["next"][0] += 1
            ctx["handles"].append(nh)
            self.windows.append(window)
            out += msg(ctx["mgr"], 0, struct.pack("<I", nh)) + msg(nh, 0, pstr(window["title"])) \
                + msg(nh, 1, pstr(window["app_id"])) + msg(nh, 4, parr(window.get("states", []))) + msg(nh, 5)
            return out
        with self._ilock:
            self._inject.append(ev)

    def close(self):
        self.stop_flag = True
        try:
            self.srv.close()
        except OSError:
            pass
        self.t.join(timeout=3)
        try:
            os.unlink(self.path)
            os.rmdir(self.dir)
        except OSError:
            pass

    # ---- server
    def _serve(self):
        self.srv.settimeout(0.2)
        while not self.stop_flag:
            try:
                c, _ = self.srv.accept()
            except (socket.timeout, OSError):
                continue
            try:
                self._client(c)
            except OSError:
                pass
            finally:
                c.close()

    def _client(self, c):
        globs = FLAVOURS[self.flavour]
        buf = b""
        bound: dict[int, str] = {}
        delayed: list[tuple[float, bytes]] = []
        next_srv = [0xFF000000]
        reg = [0]
        handles: list[int] = []
        ctx = {"handles": handles, "next": next_srv, "mgr": 0}
        c.settimeout(0.05)
        end = time.time() + 20
        while not self.stop_flag and time.time() < end:
            with self._ilock:
                todo, self._inject[:] = list(self._inject), []
            for fn in todo:
                c.sendall(fn(ctx))
            now = time.time()
            for item in [d for d in delayed if d[0] <= now]:
                delayed.remove(item)
                c.sendall(item[1])
            try:
                d = c.recv(65536)
                if not d:
                    return
                buf += d
            except socket.timeout:
                pass
            while len(buf) >= 8:
                oid, so = struct.unpack("<II", buf[:8])
                sz = so >> 16
                if len(buf) < sz:
                    break
                body, op, buf = buf[8:sz], so & 0xFFFF, buf[sz:]
                out = b""
                if oid == 1 and op == 1:  # get_registry
                    reg[0] = struct.unpack("<I", body)[0]
                    for i, (name, ver) in enumerate(globs, 1):
                        out += msg(reg[0], 0, struct.pack("<I", i) + pstr(name) + struct.pack("<I", ver))
                elif oid == 1 and op == 0:  # sync
                    cb = struct.unpack("<I", body)[0]
                    out += msg(cb, 0, struct.pack("<I", 0)) + msg(1, 1, struct.pack("<I", cb))
                elif oid == reg[0] and op == 0:  # bind(name, iface, ver, id)
                    name = struct.unpack_from("<I", body, 0)[0]
                    n = struct.unpack_from("<I", body, 4)[0]
                    iface = body[8:8 + n - 1].decode()
                    off = 8 + ((n + 3) & ~3)
                    _ver, nid = struct.unpack_from("<II", body, off)
                    bound[nid] = iface
                    if iface == "zwlr_foreign_toplevel_manager_v1":
                        ctx["mgr"] = nid
                    if iface in ("ext_foreign_toplevel_list_v1", "zwlr_foreign_toplevel_manager_v1"):
                        for i, w in enumerate(self.windows):
                            h = next_srv[0]
                            next_srv[0] += 1
                            handles.append(h)
                            out += msg(nid, 0, struct.pack("<I", h))
                            if iface.startswith("zwlr"):
                                out += msg(h, 0, pstr(w["title"])) + msg(h, 1, pstr(w["app_id"]))
                                if "states" in w:
                                    out += msg(h, 4, parr(w["states"]))
                                out += msg(h, 5)
                            else:
                                out += msg(h, 2, pstr(w["title"])) + msg(h, 3, pstr(w["app_id"])) \
                                    + msg(h, 4, pstr("id-%d" % i)) + msg(h, 1)
                elif bound.get(oid) == "zcosmic_toplevel_info_v1" and op == 1:  # get_cosmic_toplevel(new, foreign)
                    nid, fh = struct.unpack("<II", body)
                    bound[nid] = "cosmic_handle"
                    idx = handles.index(fh)
                    # cosmic-comp answers *after* the client's next roundtrip: delay the state event
                    delayed.append((time.time() + 0.3, msg(nid, 8, parr(self.windows[idx].get("states", [])))))
                elif bound.get(oid) == "zcosmic_toplevel_manager_v1" and op == 2:  # activate(toplevel, seat)
                    self.activated.append(struct.unpack("<II", body)[0])
                elif self.flavour == "wlr" and oid in handles and op in (3, 4):
                    w = self.windows[handles.index(oid)]
                    if op == 3:  # zwlr_foreign_toplevel_handle_v1.unset_minimized
                        self.wlr_requests.append(("unset_minimized", w["title"]))
                        if self.focus_follows:
                            w["states"] = [x for x in w.get("states", []) if x != 1]
                    else:        # activate(seat)
                        seat = struct.unpack("<I", body)[0]
                        self.wlr_requests.append(("activate", w["title"]))
                        self.activated.append(oid)
                        if self.focus_follows and bound.get(seat) == "wl_seat":
                            for o in self.windows:
                                o["states"] = [x for x in o.get("states", []) if x != 2]
                            w["states"] = w.get("states", []) + [2]
                            if self.retitle_on_focus:
                                w["title"] = self.retitle_on_focus
                                out += msg(oid, 0, pstr(w["title"]))
                    if self.focus_follows:            # wlroots: state + done to the connected client
                        for hh, o in zip(handles, self.windows):
                            out += msg(hh, 4, parr(o.get("states", []))) + msg(hh, 5)
                if out:
                    c.sendall(out)
