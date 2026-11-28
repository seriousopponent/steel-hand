#!/usr/bin/env python3
"""Test helper: one dark fullscreen GTK3 window per monitor that reports every pointer event it
gets as JSON lines on stdout:

  {"t": "ready", "monitors": [{"name", "logical": [x, y, w, h], "pixel": [x, y, w, h]}, ...]}
  {"t": "motion"|"enter"|"press"|"release", "mon": index, "x": local, "y": local, "gx", "gy",
   "button": n, "time": monotonic}

Global logical = window's monitor origin + local (during an implicit grab the coordinates may lie
outside the window).  Stdin lines "hide" / "show" unmap / re-show the windows (acked with {"t": "ack"}).
Exits on stdin EOF or after --max-seconds (watchdog).  Never sends input."""
import json
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from steelhand import calibrate, env  # noqa: E402


def out(d):
    sys.stdout.write(json.dumps(d) + "\n")
    sys.stdout.flush()


def main():
    max_s = float(sys.argv[sys.argv.index("--max-seconds") + 1]) if "--max-seconds" in sys.argv else 300.0
    disp = Gdk.Display.get_default()
    gmons, gidx = calibrate.gdk_target_areas(disp)     # mirrored monitors: one target area
    for k, g in enumerate(gmons):
        g["name"] = f"monitor-{gidx[k]}"
    mons, _src = calibrate._pair_monitors(gmons, env.monitors())  # noqa: SLF001
    ready = set()
    wins = []

    def check_placement(attempt):
        # COSMIC sometimes fullscreens a new window on the active output instead of the requested
        # one: re-request; report where every window really is ("placed": monitor index per window)
        placed = []
        for w in wins:
            m = disp.get_monitor_at_window(w.get_window()) if w.get_window() else None
            g = m.get_geometry() if m is not None else None
            r = [g.x, g.y, g.width, g.height] if g is not None else None
            placed.append(next((k for k, mm in enumerate(mons) if [round(v) for v in mm["logical"]] == r), None))
        if placed != list(range(len(mons))) and attempt < 3:
            for k, w in enumerate(wins):
                if placed[k] != k:
                    w.unfullscreen()
                    w.fullscreen_on_monitor(w.get_screen(), gidx[k])
            GLib.timeout_add(1000, check_placement, attempt + 1)
            return False
        out({"t": "ready", "monitors": mons, "placed": placed})
        return False

    popup = "--popup" in sys.argv     # X11: override-redirect windows on each monitor's rectangle
    place = calibrate.river_placer() if len(mons) > 1 and not popup else None   # river: focused output
    for i, m in enumerate(mons):
        if place is not None:
            place(m["name"])
        w = Gtk.Window(type=Gtk.WindowType.POPUP) if popup else \
            Gtk.Window(title=f"Steel Hand test targets {i + 1}/{len(mons)}")
        w.set_decorated(False)
        area = Gtk.DrawingArea()
        area.add_events(Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.ENTER_NOTIFY_MASK
                        | Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK)

        def emit(kind, e, idx=i, button=None):
            lx, ly = mons[idx]["logical"][0], mons[idx]["logical"][1]
            d = {"t": kind, "mon": idx, "x": e.x, "y": e.y, "gx": lx + e.x, "gy": ly + e.y,
                 "time": time.monotonic()}
            if button is not None:
                d["button"] = button
            out(d)

        area.connect("motion-notify-event", lambda _w, e, f=emit: f("motion", e) or True)
        area.connect("enter-notify-event", lambda _w, e, f=emit: f("enter", e) or False)
        area.connect("button-press-event", lambda _w, e, f=emit: f("press", e, button=e.button) or True)
        area.connect("button-release-event", lambda _w, e, f=emit: f("release", e, button=e.button) or True)

        def draw(_w, cr, idx=i):
            cr.set_source_rgb(0.08, 0.10 + 0.05 * idx, 0.14)
            cr.paint()
            return False
        area.connect("draw", draw)

        def realize(wid):
            gw = wid.get_window()
            if gw is not None:
                gw.set_event_compression(False)
        area.connect("realize", realize)
        w.add(area)

        def on_state(_w, ev, idx=i):
            if ev.new_window_state & Gdk.WindowState.FULLSCREEN and idx not in ready:
                ready.add(idx)
                if len(ready) == len(mons):
                    GLib.timeout_add(500, check_placement, 0)
            return False
        if popup:
            lx, ly, lw, lh = m["logical"]
            w.move(lx, ly)
            w.set_default_size(lw, lh)
            w.resize(lw, lh)

            def on_map(_w, _e, idx=i):
                if idx not in ready:
                    ready.add(idx)
                    if len(ready) == len(mons):
                        GLib.timeout_add(500, check_placement, 3)
                return False
            w.connect("map-event", on_map)
        else:
            w.connect("window-state-event", on_state)
            w.fullscreen_on_monitor(w.get_screen(), gidx[i])
        w.show_all()
        wins.append(w)
        if place is not None:          # one at a time: the next focus-output only once this one is mapped there
            drawn = []
            area.connect_after("draw", lambda *_a, d=drawn: d.append(1) or False)
            end = time.monotonic() + 2.0
            while time.monotonic() < end and not (drawn and i in ready):
                while Gtk.events_pending():
                    Gtk.main_iteration_do(False)
                time.sleep(0.01)
            end = time.monotonic() + calibrate.RIVER_MAP_SETTLE_S
            while time.monotonic() < end:
                while Gtk.events_pending():
                    Gtk.main_iteration_do(False)
                time.sleep(0.01)

    loop = GLib.MainLoop()

    def cmd(c):
        for idx, w in enumerate(wins):
            if c == "hide":
                w.hide()
            elif c == "show":
                if not popup:
                    w.fullscreen_on_monitor(w.get_screen(), gidx[idx])
                w.show_all()
        out({"t": "ack", "cmd": c})
        return False

    def stdin_watch():
        try:
            for line in sys.stdin:
                if line.strip() in ("hide", "show"):
                    GLib.idle_add(cmd, line.strip())
        finally:
            GLib.idle_add(loop.quit)
    threading.Thread(target=stdin_watch, daemon=True).start()
    GLib.timeout_add(int(max_s * 1000), loop.quit)
    loop.run()
    for w in wins:
        w.destroy()


if __name__ == "__main__":
    main()
