"""In-memory fake backends, used only when STEELHAND_FAKE_BACKENDS=1 (tests).

Every call is appended as a JSON line to the file named by STEELHAND_FAKE_LOG
so a test can assert on exactly what the server asked the backends to do.
STEELHAND_FAKE_FAIL="key,click" makes those InputController methods raise.
STEELHAND_FAKE_SHOT_KB=N makes every fake screenshot/zoom image N KB (padded PNG);
screen.reencode(data, quality) shrinks it to quality% of its size (records "reencode").
STEELHAND_FAKE_TYPE_INCOMPLETE=1: type_text stops like the real one at the paste-fallback limit.
check_combo() rejects key names starting with "bad" (unknown key) and "XF86PowerOff" (dangerous).
"""
import base64
import json
import os
import struct
import types
import zlib

PHYS_W, PHYS_H = 3200, 2000


def _rec(call, *args, **kw):
    path = os.environ.get("STEELHAND_FAKE_LOG")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"call": call, "args": list(args), "kw": kw}) + "\n")


def _png(w=1, h=1):
    def chunk(t, d):
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + b"\x80\x80\x80" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class InputError(Exception):
    pass


class TypeIncomplete(InputError):
    steelhand_incomplete = True

    def __init__(self, msg, done, total, stopped_at, failed, pastes, reason="paste_limit"):
        super().__init__(msg)
        self.done, self.total, self.stopped_at, self.failed, self.pastes = done, total, stopped_at, failed, pastes
        self.reason = reason


class InputAborted(InputError):
    steelhand_abort = True

    def __init__(self, msg="stopped by the kill switch", what=None, done=None, total=None):
        super().__init__(msg)
        self.what, self.done, self.total = what, done, total


class ScreenError(Exception):
    pass


class AppError(Exception):
    pass


def _fail(name):
    if name in os.environ.get("STEELHAND_FAKE_FAIL", "").split(","):
        raise InputError("fake failure in " + name)


def _cur(at_cursor):
    return {"at_cursor": True} if at_cursor else {}


class InputController:
    """STEELHAND_FAKE_TYPE_MS=N: type_text takes N ms per character and honours the kill switch
    (abort check polled per character) like the real controller.
    STEELHAND_FAKE_REAL_POS="nx,ny": pointer_position() reports this (the human moved the mouse)."""

    def __init__(self):
        self._pos = None
        self._abort = None
        self.forbidden = []

    def available(self):
        return True, "fake"

    def set_abort_check(self, fn):
        self._abort = fn

    def set_forbidden_rects(self, rects):
        rects = [list(r) for r in rects or ()]
        if rects != self.forbidden:
            self.forbidden = rects
            _rec("set_forbidden_rects", rects)

    def pointer_position(self):
        v = os.environ.get("STEELHAND_FAKE_REAL_POS")
        if v:
            return tuple(float(x) for x in v.split(","))
        return self._pos

    def move(self, nx, ny):
        _fail("move"); _rec("move", nx, ny); self._pos = (nx, ny)

    def position(self):
        return self._pos

    def button_down(self, button="left"):
        _fail("button_down"); _rec("button_down", button)

    def button_up(self, button="left"):
        _fail("button_up"); _rec("button_up", button)

    # at_cursor (the target is the position read from pointer_position()) is recorded only when set
    def click(self, nx, ny, button="left", count=1, modifiers=None, at_cursor=False):
        _fail("click"); _rec("click", nx, ny, button, count, modifiers, **_cur(at_cursor)); self._pos = (nx, ny)

    def drag(self, nx1, ny1, nx2, ny2, button="left", duration=0.5, at_cursor=False):
        _fail("drag"); _rec("drag", nx1, ny1, nx2, ny2, button, duration, **_cur(at_cursor))
        self._pos = (nx2, ny2)

    def scroll(self, nx, ny, dx=0, dy=0, at_cursor=False):
        _fail("scroll"); _rec("scroll", nx, ny, dx, dy, **_cur(at_cursor)); self._pos = (nx, ny)

    def check_combo(self, combo, single=False):
        for part in ([combo] if single else combo.split()):
            if part.lower().startswith("bad"):
                raise InputError(f"unknown key name {part!r}")
            if part.lower() == "xf86poweroff":
                raise InputError(f"refused: {part!r} is a dangerous key or combination")

    def key(self, combo):
        _fail("key"); _rec("key", combo)

    def key_down(self, name):
        _rec("key_down", name)

    def key_up(self, name):
        _rec("key_up", name)

    def hold(self, combo, seconds):
        _fail("hold"); _rec("hold", combo, seconds)

    def type_text(self, text, delay=0.006):
        _fail("type_text")
        if os.environ.get("STEELHAND_FAKE_TYPE_INCOMPLETE"):
            _rec("type_text_incomplete", len(text))
            if os.environ["STEELHAND_FAKE_TYPE_INCOMPLETE"] == "hover":
                raise TypeIncomplete("hover hold", done=7, total=len(text), stopped_at=7, failed=[], pastes=0,
                                     reason="hover_hold")
            raise TypeIncomplete("paste limit", done=7, total=len(text), stopped_at=9, failed=[], pastes=20)
        ms = float(os.environ.get("STEELHAND_FAKE_TYPE_MS", "0") or 0)
        if ms:
            import time as _t
            for i in range(len(text)):
                if self._abort is not None and self._abort():
                    _rec("type_text_aborted", text[:i])
                    _rec("release_all")
                    raise InputAborted(what="type", done=i, total=len(text))
                _t.sleep(ms / 1000.0)
        _rec("type_text", text)
        return [c for c in text if c == "☃"]

    def release_all(self):
        _rec("release_all")

    def close(self):
        _rec("close")


def _scaled(max_long_edge=1568):
    s = min(1.0, max_long_edge / max(PHYS_W, PHYS_H))
    return max(1, round(PHYS_W * s)), max(1, round(PHYS_H * s))


def _img():
    data = _png()
    kb = float(os.environ.get("STEELHAND_FAKE_SHOT_KB", "0") or 0)
    if kb:
        data += b"\0" * max(0, int(kb * 1024) - len(data))
    return data


def _screenshot(max_long_edge=1568, fmt="jpeg", quality=80):
    _rec("screenshot", max_long_edge)
    if os.environ.get("STEELHAND_FAKE_SHOT_FAIL"):
        raise ScreenError("fake capture failure")
    w, h = _scaled(max_long_edge)
    return _img(), "image/png", w, h


def _zoom(x0, y0, x1, y1, max_long_edge=1568, fmt="jpeg", quality=85):
    _rec("zoom", x0, y0, x1, y1, max_long_edge)
    pw, ph = (x1 - x0) * PHYS_W, (y1 - y0) * PHYS_H
    s = min(1.0, max_long_edge / max(pw, ph))
    return _img(), "image/png", max(1, round(pw * s)), max(1, round(ph * s))


def _reencode(data, quality=60):
    _rec("reencode", len(data), quality)
    return data[:max(1, len(data) * quality // 100)], "image/jpeg"


_APPS = [
    {"id": "firefox.desktop", "name": "Firefox", "comment": "Web Browser", "exec": "firefox %u"},
    {"id": "org.gnome.Nautilus.desktop", "name": "Files", "comment": "Access and organize files", "exec": "nautilus"},
]


def _list_applications(query=None):
    _rec("list_applications", query)
    q = (query or "").lower()
    return [a for a in _APPS if q in (a["name"] + a["id"] + a["comment"]).lower()]


def _open_application(name):
    _rec("open_application", name)
    if name == "nonexistent":
        raise AppError("no such application: nonexistent")
    return {"launched": True, "status": "running", "id": name, "name": name, "pid": 1234}


def _open_path(target):
    _rec("open_path", target)
    return {"opened": target}


def _list_windows():
    _rec("list_windows")
    if os.environ.get("STEELHAND_FAKE_NO_WINDOWS"):
        raise AppError("not supported on this desktop session")
    if os.environ.get("STEELHAND_FAKE_WINDOWS_JSON"):
        return json.loads(os.environ["STEELHAND_FAKE_WINDOWS_JSON"])
    return [{"title": "Fake Window", "app_id": "fake", "focused": True, "minimized": False,
             "maximized": False, "fullscreen": False}]


def _focus_window(query=None, id=None):  # noqa: A002
    if id is not None:
        _rec("focus_window", id=id)
    else:
        _rec("focus_window", query)
    if os.environ.get("STEELHAND_FAKE_NO_WINDOWS"):
        raise AppError("not supported: focusing windows needs zcosmic_toplevel_manager_v1 (COSMIC) or zwlr_foreign_toplevel_manager_v1 (wlroots) on Wayland")
    if id is not None:
        if id != "w0000fake":
            raise AppError("no open window has id %r (closed, or the id is stale or unknown); nothing was focused. "
                           "Call list_windows for current ids. Open windows: id=w0000fake 'Fake Window' (fake)" % id)
        return {"focused": True, "title": "Fake Window", "app_id": "fake", "id": id, "method": "fake"}
    if query == "ambiguous":
        raise AppError("'ambiguous' matches 2 windows, be more specific or pass one of these ids as focus_window's "
                       "id: id=0x1 'A' (a); id=0x2 'B' (b)")
    if query == "nonexistent":
        raise AppError("no window matches 'nonexistent'. Open windows: 'Fake Window' (fake)")
    return {"focused": True, "title": "Fake Window", "app_id": "fake", "method": "fake"}


_clip = {"text": None}


def _get_text():
    _rec("clip_get")
    return _clip["text"]


def _set_text(text):
    _rec("clip_set", text)
    _clip["text"] = text
    return True


def _release_owned():
    _rec("clip_release")
    _clip["text"] = None
    return True


MODULES = {
    "input": types.SimpleNamespace(InputError=InputError, InputController=InputController),
    "screen": types.SimpleNamespace(ScreenError=ScreenError, screen_size=lambda: (PHYS_W, PHYS_H),
                                    scaled_size=_scaled, screenshot=_screenshot, zoom=_zoom,
                                    reencode=_reencode),
    "apps": types.SimpleNamespace(AppError=AppError, list_applications=_list_applications,
                                  open_application=_open_application, open_path=_open_path,
                                  list_windows=_list_windows, focus_window=_focus_window),
    "clipboard": types.SimpleNamespace(get_text=_get_text, set_text=_set_text, release_owned=_release_owned),
}


class FakeIndicatorBackend:
    """`python3 -m steelhand.indicator --backend fake`: records every command it receives
    (as {"call": "ind", "args": [msg]}) in STEELHAND_FAKE_LOG and acks hides.

    STEELHAND_FAKE_IND_HITBOX="x0,y0,x1,y1"  normalized hit-box to report
    STEELHAND_FAKE_IND_HIDE_MS=N             delay before acking a hide (simulate a slow helper)
    STEELHAND_FAKE_IND_DIE_ON=<t>            exit (simulate a crash) when a command of type t arrives
    STEELHAND_FAKE_IND_USER_STOP="kind,ms"   simulate the human clicking Stop ms after an action of that kind
    STEELHAND_FAKE_IND_RESUME_MS=N           ...and pressing-and-holding Resume N ms after that Stop click
    STEELHAND_FAKE_IND_STALL=1               never read stdin after "ready" (a hung helper)
    """
    name = "fake"
    can_alpha = True

    def __init__(self):
        self.ctl = None
        self._phase = None

    def info(self):
        return {"backend": "fake"}

    def prepare(self, ctl):
        self.ctl = ctl
        hb = os.environ.get("STEELHAND_FAKE_IND_HITBOX")
        if hb:
            ctl.set_hitboxes([[float(v) for v in hb.split(",")]])

    def run(self, ctl):
        import select
        import time as _t
        from . import indicator
        self.ctl = ctl
        die_on = os.environ.get("STEELHAND_FAKE_IND_DIE_ON")
        us = os.environ.get("STEELHAND_FAKE_IND_USER_STOP", "")
        stop_kind, stop_ms = (us.split(",") + ["0"])[:2] if us else (None, "0")
        stop_at = None
        resume_ms = float(os.environ.get("STEELHAND_FAKE_IND_RESUME_MS", "0") or 0)
        resume_at = release_at = None
        buf = b""
        if os.environ.get("STEELHAND_FAKE_IND_STALL"):
            while ctl.running:
                _t.sleep(0.5)            # hung: never reads its commands again
                ctl.update()
        while ctl.running:
            now = _t.monotonic()
            if stop_at is not None and now >= stop_at:
                stop_at = None
                _rec("ind_user_stop")
                ctl.user_stop()          # what a click on the Stop button does
                if resume_ms:
                    resume_at = _t.monotonic() + resume_ms / 1000.0
            if resume_at is not None and now >= resume_at:
                resume_at = None
                _rec("ind_resume_press")
                ctl.on_press()           # press on "Hold to resume"...
                release_at = _t.monotonic() + indicator.HOLD_S + 0.05
            if release_at is not None and now >= release_at:
                release_at = None
                ctl.update()             # ...held long enough: tick emits user_resume
                ctl.on_release()
                _rec("ind_resume_release")
            wake = min(0.5, ctl.next_wake())
            for at in (stop_at, resume_at, release_at):
                if at is not None:
                    wake = max(0.0, min(wake, at - _t.monotonic()))
            r, _, _ = select.select([0], [], [], wake)
            if r:
                data = os.read(0, 65536)
                if not data:
                    break
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    m = indicator.parse_message(line)
                    if m is None:
                        continue
                    _rec("ind", m)
                    if die_on and m["t"] == die_on:
                        os._exit(9)
                    if stop_kind and m["t"] == "action" and m.get("kind") == stop_kind:
                        stop_at = _t.monotonic() + float(stop_ms) / 1000.0
                        stop_kind = None
                    ctl.handle(m)
            ctl.update()
            _ = _t

    def render(self, now):
        ph = self.ctl.model.phase
        if ph != self._phase:
            self._phase = ph
            _rec("ind_phase", ph, self.ctl.model.reason)

    def hide_for_capture(self, done):
        import time as _t
        ms = float(os.environ.get("STEELHAND_FAKE_IND_HIDE_MS", "0") or 0)
        if ms:
            _t.sleep(ms / 1000.0)
        _rec("ind_hidden")
        done()

    def show_after_capture(self):
        _rec("ind_shown")

    def close(self):
        pass


# --------------------------------------------------------------------------- fake xdg portal (tests only)
_portal_n = [0]


def fake_portal_capture(timeout, call_timeout):
    """Test-only stand-in for screen._portal_capture_inproc, chosen by screen._portal_impl() when
    STEELHAND_FAKE_PORTAL is set (tests/test_portal_broker.py).  It never touches D-Bus.
    Files go to STEELHAND_FAKE_PORTAL_DIR (playing ~/Pictures); calls are logged via STEELHAND_FAKE_LOG.
      ok     write a PNG, return its path
      deny   raise the portal's denied/cancelled ScreenError
      late   raise the portal's timeout ScreenError and leave a pending "late reply" (registered in
             screen._late_threads): once <dir>/approve exists it writes Screenshot-late-*.png and
             hands it to screen._delete_portal_file, like the real reaper; gives up after
             screen._LATE_REPLY_WAIT_S
      crash  inside the broker: exit at once (in-process: like ok)
      hang   inside the broker: sleep STEELHAND_FAKE_PORTAL_HANG_S, then like ok"""
    import threading
    import time
    import urllib.parse
    from . import screen
    mode = os.environ.get("STEELHAND_FAKE_PORTAL", "ok")
    d = os.environ["STEELHAND_FAKE_PORTAL_DIR"]
    helper = screen._IN_HELPER
    _portal_n[0] += 1
    n = _portal_n[0]
    _rec("portal_capture", mode, timeout, call_timeout, pid=os.getpid(), helper=helper)
    if mode == "crash" and helper:
        os._exit(70)
    if mode == "hang" and helper:
        time.sleep(float(os.environ.get("STEELHAND_FAKE_PORTAL_HANG_S", "5")))
    if mode == "deny":
        raise screen.ScreenError("portal Screenshot denied/cancelled (response=1); if a permission dialog "
                                 "appeared, approve the screenshot permission dialog and retry")
    if mode == "late":
        wait_s = screen._LATE_REPLY_WAIT_S

        def late():
            end = time.monotonic() + wait_s
            while time.monotonic() < end:
                if os.path.exists(os.path.join(d, "approve")):
                    p = os.path.join(d, "Screenshot-late-%d-%d.png" % (os.getpid(), n))
                    with open(p, "wb") as f:
                        f.write(_png(4, 3))
                    _rec("portal_late_written", p, pid=os.getpid())
                    screen._delete_portal_file(0, {"uri": "file://" + urllib.parse.quote(p)})
                    _rec("portal_late_reaped", p, gone=not os.path.exists(p))
                    return
                time.sleep(0.05)
            _rec("portal_late_gave_up", pid=os.getpid())

        t = threading.Thread(target=late, name="fake-portal-late-reply", daemon=True)
        t.start()
        screen._late_threads.append(t)
        raise screen.ScreenError("portal Screenshot timed out after %.0fs (if a permission dialog is showing, "
                                 "approve the screenshot permission dialog, then retry)" % timeout)
    p = os.path.join(d, "Screenshot-%d-%d.png" % (os.getpid(), n))
    with open(p, "wb") as f:
        f.write(_png(4, 3))
    return p
