#!/usr/bin/env python3
"""GTK3 fullscreen harness that records every input event it receives.

Usage: input_harness.py LOG.jsonl STATE.json [--timeout SECONDS]

* LOG: one JSON object per line (motion, button, scroll, key, text, dnd, focus...).
* STATE: rewritten atomically whenever focus/geometry changes:
  {"active": bool, "width": W, "height": H, "scale": s, "widgets": {...}, ...}
* stdin commands (one per line): "clear" (empty the text view), "focus-text",
  "quit".
The window quits by itself after --timeout seconds (default 120) as a safety net.
--geometry WxH+X+Y: instead of fullscreen, place the window explicitly (for X
servers without a window manager, e.g. a nested Xwayland); "fullscreen" in the
state then means "has the requested geometry".
"""

import json
import os
import sys
import time

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

LOG, STATE = sys.argv[1], sys.argv[2]
TIMEOUT = 120.0
if "--timeout" in sys.argv:
    TIMEOUT = float(sys.argv[sys.argv.index("--timeout") + 1])
GEOMETRY = None
if "--geometry" in sys.argv:
    import re as _re
    _m = _re.fullmatch(r"(\d+)x(\d+)\+(\d+)\+(\d+)", sys.argv[sys.argv.index("--geometry") + 1])
    GEOMETRY = tuple(int(v) for v in _m.groups())

_log = open(LOG, "a", buffering=1, encoding="utf-8")
T0 = time.monotonic()


def log(kind, **kw):
    kw["kind"] = kind
    kw["t"] = round(time.monotonic(), 4)   # CLOCK_MONOTONIC, comparable across processes
    _log.write(json.dumps(kw, ensure_ascii=False) + "\n")


EVTYPE = {
    Gdk.EventType.BUTTON_PRESS: "press",
    Gdk.EventType._2BUTTON_PRESS: "2press",
    Gdk.EventType._3BUTTON_PRESS: "3press",
    Gdk.EventType.BUTTON_RELEASE: "release",
}
SCROLLDIR = {
    Gdk.ScrollDirection.UP: "up", Gdk.ScrollDirection.DOWN: "down",
    Gdk.ScrollDirection.LEFT: "left", Gdk.ScrollDirection.RIGHT: "right",
    Gdk.ScrollDirection.SMOOTH: "smooth",
}


def state_names(state):
    names = []
    for flag, n in ((Gdk.ModifierType.SHIFT_MASK, "shift"), (Gdk.ModifierType.CONTROL_MASK, "ctrl"),
                    (Gdk.ModifierType.MOD1_MASK, "alt"), (Gdk.ModifierType.SUPER_MASK, "super"),
                    (Gdk.ModifierType.MOD4_MASK, "mod4"), (Gdk.ModifierType.MOD5_MASK, "mod5"),
                    (Gdk.ModifierType.LOCK_MASK, "lock"),
                    (Gdk.ModifierType.BUTTON1_MASK, "b1"), (Gdk.ModifierType.BUTTON2_MASK, "b2"),
                    (Gdk.ModifierType.BUTTON3_MASK, "b3")):
        if state & flag:
            names.append(n)
    return names


class Harness(Gtk.Window):
    def __init__(self):
        super().__init__(title="Steel Hand input harness")
        self.set_decorated(False)
        overlay = Gtk.Overlay()
        self.add(overlay)

        self.area = Gtk.DrawingArea()
        self.area.set_can_focus(False)
        self.area.add_events(Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.BUTTON_PRESS_MASK
                             | Gdk.EventMask.BUTTON_RELEASE_MASK | Gdk.EventMask.SCROLL_MASK
                             | Gdk.EventMask.SMOOTH_SCROLL_MASK | Gdk.EventMask.ENTER_NOTIFY_MASK
                             | Gdk.EventMask.LEAVE_NOTIFY_MASK)
        self.area.connect("enter-notify-event", lambda w, e: log("enter", x=e.x, y=e.y) and False)
        self.area.connect("leave-notify-event", lambda w, e: log("leave", x=e.x, y=e.y) and False)
        self.area.connect("motion-notify-event", self.on_motion)
        self.area.connect("button-press-event", self.on_button)
        self.area.connect("button-release-event", self.on_button)
        self.area.connect("scroll-event", self.on_scroll)
        self.area.connect("draw", self.on_draw)
        overlay.add(self.area)
        self.last = None

        # centre panel: text view + DnD source/target
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        # bottom-left, so the screen centre and corners stay on the drawing area
        panel.set_halign(Gtk.Align.START)
        panel.set_valign(Gtk.Align.END)
        panel.set_margin_start(100)
        panel.set_margin_bottom(100)
        panel.set_size_request(520, 300)
        sw = Gtk.ScrolledWindow()
        sw.set_size_request(520, 180)
        self.tv = Gtk.TextView()
        self.tv.set_accepts_tab(True)
        self.tv.get_buffer().connect("changed", self.on_text)
        sw.add(self.tv)
        panel.pack_start(sw, True, True, 0)
        row = Gtk.Box(spacing=40)
        self.src = Gtk.EventBox()
        self.src.add(Gtk.Label(label="  DRAG SOURCE  "))
        self.src.drag_source_set(Gdk.ModifierType.BUTTON1_MASK, [], Gdk.DragAction.COPY)
        self.src.drag_source_add_text_targets()
        self.src.connect("drag-data-get", lambda w, c, sel, i, t: sel.set_text("steelhand-dnd", -1))
        self.src.connect("drag-begin", lambda *a: log("dnd-begin"))
        self.src.set_size_request(200, 80)
        self.dst = Gtk.EventBox()
        self.dst.add(Gtk.Label(label="  DROP TARGET  "))
        self.dst.drag_dest_set(Gtk.DestDefaults.ALL, [], Gdk.DragAction.COPY)
        self.dst.drag_dest_add_text_targets()
        self.dst.connect("drag-data-received", self.on_drop)
        self.dst.set_size_request(200, 80)
        row.pack_start(self.src, False, False, 0)
        row.pack_end(self.dst, False, False, 0)
        panel.pack_start(row, False, False, 0)
        overlay.add_overlay(panel)
        self.panel = panel
        try:      # a small logical screen (e.g. 1920x1080 at scale 2 = 960x540): keep the panel clear of
            #       the drawing-area points the tests click and scroll at (x >= 0.6, y 0.2..0.6)
            mon = Gdk.Display.get_default().get_monitor(0).get_geometry()
            if mon.width < 1300 or mon.height < 760:
                panel.set_margin_start(10)
                panel.set_margin_bottom(10)
                panel.set_size_request(min(300, mon.width // 3), min(200, mon.height * 2 // 5))
                sw.set_size_request(min(300, mon.width // 3), 90)
                row.set_spacing(10)
                for b in (self.src, self.dst):
                    b.set_size_request(min(140, mon.width // 7), 50)
        except Exception:  # noqa: BLE001
            pass

        self.connect("key-press-event", self.on_key)
        self.connect("key-release-event", self.on_key)
        self.connect("notify::is-active", self.on_active)
        self.connect("size-allocate", lambda *a: GLib.idle_add(self.write_state))
        self.connect("destroy", Gtk.main_quit)
        GLib.timeout_add(int(TIMEOUT * 1000), self.timeout)
        GLib.io_add_watch(GLib.IOChannel.unix_new(sys.stdin.fileno()),
                          GLib.IO_IN | GLib.IO_HUP, self.on_stdin)
        if GEOMETRY:
            w, h, x, y = GEOMETRY
            self.set_default_size(w, h)
            self.move(x, y)
            self.show_all()
            self.get_window().move_resize(x, y, w, h)
            GLib.timeout_add(150, self._focus_nested)
        else:
            self.fullscreen()
            self.show_all()
        self.tv.grab_focus()
        log("start", pid=os.getpid())

    # ------------------------------------------------------------- events --
    def on_draw(self, w, cr):
        cr.set_source_rgb(0.12, 0.14, 0.18)
        cr.paint()
        cr.set_source_rgb(0.9, 0.5, 0.1)
        if self.last:
            cr.arc(self.last[0], self.last[1], 6, 0, 6.3)
            cr.fill()
        return False

    def on_motion(self, w, e):
        log("motion", x=e.x, y=e.y, state=state_names(e.state))
        self.last = (e.x, e.y)
        w.queue_draw()
        return True

    def on_button(self, w, e):
        log("button", type=EVTYPE.get(e.type, str(e.type)), button=e.button, x=e.x, y=e.y,
            state=state_names(e.state))
        return True

    def on_scroll(self, w, e):
        d = {"direction": SCROLLDIR.get(e.direction, str(e.direction)), "x": e.x, "y": e.y}
        if e.direction == Gdk.ScrollDirection.SMOOTH:
            ok, dx, dy = e.get_scroll_deltas()
            d.update(dx=dx, dy=dy)
        try:
            d["stop"] = bool(e.is_scroll_stop_event())
        except Exception:
            pass
        try:
            d["emulated"] = bool(e.get_pointer_emulated())   # X11: legacy buttons made from valuators
        except Exception:
            pass
        log("scroll", **d)
        return True

    def on_key(self, w, e):
        uc = Gdk.keyval_to_unicode(e.keyval)
        log("key", type="press" if e.type == Gdk.EventType.KEY_PRESS else "release",
            keyval=Gdk.keyval_name(e.keyval), unicode=chr(uc) if uc else "",
            hw=e.hardware_keycode, state=state_names(e.state))
        return False

    def on_text(self, buf):
        log("text", text=buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True))

    def on_drop(self, w, ctx, x, y, sel, info, t):
        log("dnd-drop", data=sel.get_text(), x=x, y=y)

    def on_active(self, *a):
        log("focus", active=self.is_active())
        self.write_state()

    def on_stdin(self, src, cond):
        line = sys.stdin.readline()
        if not line:
            Gtk.main_quit()
            return False
        cmd = line.strip()
        if cmd == "clear":
            self.tv.get_buffer().set_text("")
        elif cmd == "focus-text":
            self.tv.grab_focus()
        elif cmd == "quit":
            Gtk.main_quit()
            return False
        log("cmd", cmd=cmd)
        return True

    def _focus_nested(self):
        # no window manager: take the X input focus ourselves
        gw = self.get_window()
        if gw is not None:
            gw.focus(Gdk.CURRENT_TIME)
        GLib.timeout_add(100, self.write_state)
        return False

    def timeout(self):
        log("timeout")
        Gtk.main_quit()
        return False

    # -------------------------------------------------------------- state --
    def alloc(self, w):
        x, y = w.translate_coordinates(self, 0, 0) or (0, 0)
        a = w.get_allocation()
        return {"x": x, "y": y, "w": a.width, "h": a.height}

    def write_state(self):
        gw = self.get_window()
        disp = Gdk.Display.get_default()
        mon = disp.get_monitor_at_window(gw) if gw else disp.get_monitor(0)
        g = mon.get_geometry()
        st = {
            "active": bool(self.is_active()),
            "width": self.get_allocated_width(), "height": self.get_allocated_height(),
            "scale": self.get_scale_factor(),
            "monitor": {"x": g.x, "y": g.y, "w": g.width, "h": g.height,
                        "scale": mon.get_scale_factor()},
            "fullscreen": (bool(gw and gw.get_state() & Gdk.WindowState.FULLSCREEN) if not GEOMETRY
                           else (self.get_allocated_width(), self.get_allocated_height())
                           == GEOMETRY[:2]),
            "widgets": {"text": self.alloc(self.tv.get_parent()), "src": self.alloc(self.src),
                        "dst": self.alloc(self.dst), "panel": self.alloc(self.panel)},
            "backend": type(disp).__name__,
        }
        tmp = STATE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, STATE)
        return False


if __name__ == "__main__":
    Harness()
    try:
        Gtk.main()
    finally:
        log("exit")
        _log.close()
