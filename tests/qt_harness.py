#!/usr/bin/env python3
"""PyQt6 test application for the live Qt tests (tests/test_qt_live.py).

Usage: qt_harness.py STATE.json [--title T] [--timeout SECONDS] [--geometry WxH+X+Y|auto]

Without --geometry the window is fullscreen (so on Wayland, where a client cannot know its own
position, window coordinates == screen coordinates).  With --geometry the window is placed
explicitly (for a nested X server without a window manager).

STATE.json is rewritten atomically whenever anything changes (polled every 40 ms and after every
signal).  All rectangles are [x, y, w, h] in GLOBAL logical pixels (as Qt reports them) plus the
screen geometry, so the test can map them to screenshot pixels.  Open popups (menus, combo list,
context menu) are listed under "popups" with the rectangle of each action / item.

stdin commands (one per line):  reset  (back to the initial state), focus-line, quit.
The app quits by itself after --timeout seconds as a safety net.
"""
from __future__ import annotations

import json
import os
import sys

from PyQt6.QtCore import QCoreApplication, QPoint, QRect, Qt, QTimer, QSocketNotifier
from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QFrame, QLabel,
                             QLineEdit, QListWidget, QMainWindow, QMenu, QPlainTextEdit, QPushButton,
                             QSlider, QStyle, QStyleOptionSlider, QVBoxLayout, QWidget, QHBoxLayout)

STATE = sys.argv[1]
TITLE = "SteelHand Qt Harness"
TIMEOUT = 150.0
GEOMETRY = None
if "--title" in sys.argv:
    TITLE = sys.argv[sys.argv.index("--title") + 1]
if "--timeout" in sys.argv:
    TIMEOUT = float(sys.argv[sys.argv.index("--timeout") + 1])
if "--geometry" in sys.argv:
    import re
    _g = sys.argv[sys.argv.index("--geometry") + 1]
    if _g == "auto":       # the whole (first) screen, at its origin: for a nested X server without a WM
        GEOMETRY = "auto"
    else:
        GEOMETRY = tuple(int(v) for v in re.fullmatch(r"(\d+)x(\d+)\+(\d+)\+(\d+)", _g).groups())

LIST_ITEMS = 300
COMBO_ITEMS = ["Alpha", "Beta", "Gamma", "Delta"]
MARKER = "#ff00ff"       # the button is painted this colour so a screenshot check can find it


def rect(r: QRect):
    return [r.x(), r.y(), r.width(), r.height()]


class Win(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(TITLE)
        self.last_json = None
        self.clicks = 0
        self.menu_count = 0
        self.menu_last = ""
        self.ctx_count = 0
        self.ctx_last = ""
        self.checkbox_toggles = 0
        self.list_clicked = ""

        # ---- menu bar (in-window: never the platform's global menu)
        self.file_menu = self.menuBar().addMenu("&File")
        self.act = QAction("Do Thing", self)
        self.act.triggered.connect(self.on_menu)
        self.file_menu.addAction(self.act)
        self.file_menu.addAction(QAction("Other Thing", self))
        self.file_menu.actions()[-1].triggered.connect(self.on_menu_other)

        # ---- central widgets
        c = QWidget()
        self.setCentralWidget(c)
        v = QVBoxLayout(c)
        v.setContentsMargins(24, 16, 24, 130)      # keep clear of a bottom indicator banner
        v.setSpacing(10)
        v.addWidget(QLabel("Steel Hand Qt harness"))

        self.line = QLineEdit()
        self.line.setObjectName("line")
        v.addWidget(self.line)

        self.text = QPlainTextEdit()
        self.text.setObjectName("text")
        self.text.setMinimumHeight(110)
        self.text.setMaximumHeight(160)
        v.addWidget(self.text)

        row = QHBoxLayout()
        self.button = QPushButton("Click me")
        self.button.setObjectName("button")
        self.button.setStyleSheet("QPushButton { background-color: %s; color: black; padding: 8px 40px; "
                                  "border: 2px solid #400040; }" % MARKER)
        self.button.clicked.connect(self.on_click)
        self.check = QCheckBox("Check me")
        self.check.setObjectName("check")
        self.check.toggled.connect(self.on_toggle)
        self.combo = QComboBox()
        self.combo.setObjectName("combo")
        self.combo.addItems(COMBO_ITEMS)
        row.addWidget(self.button)
        row.addWidget(self.check)
        row.addWidget(self.combo)
        row.addStretch(1)
        v.addLayout(row)

        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setObjectName("slider")
        self.slider.setRange(0, 100)
        v.addWidget(self.slider)

        self.ctx = QLabel("Right-click here for the context menu")
        self.ctx.setObjectName("ctx")
        self.ctx.setFrameStyle(QFrame.Shape.Box)
        self.ctx.setMinimumHeight(48)
        self.ctx.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.ctx.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.ctx.customContextMenuRequested.connect(self.on_ctx)
        v.addWidget(self.ctx)

        self.list = QListWidget()
        self.list.setObjectName("list")
        self.list.addItems(["Item %03d" % i for i in range(LIST_ITEMS)])
        self.list.setMinimumHeight(180)
        self.list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerItem)
        self.list.itemClicked.connect(lambda it: self._set("list_clicked", it.text()))
        v.addWidget(self.list, 1)

        self.names = {"line": self.line, "text": self.text, "button": self.button, "check": self.check,
                      "combo": self.combo, "slider": self.slider, "ctx": self.ctx, "list": self.list}
        for w in (self.line, self.text, self.combo, self.slider, self.list, self.check):
            for sig in self._signals(w):
                sig.connect(self.emit_state)

        self.poll = QTimer(self)
        self.poll.timeout.connect(self.emit_state)
        self.poll.start(40)

    @staticmethod
    def _signals(w):
        if isinstance(w, QLineEdit):
            return [w.textChanged, w.selectionChanged, w.cursorPositionChanged]
        if isinstance(w, QPlainTextEdit):
            return [w.textChanged, w.selectionChanged, w.cursorPositionChanged]
        if isinstance(w, QComboBox):
            return [w.currentIndexChanged]
        if isinstance(w, QSlider):
            return [w.valueChanged]
        if isinstance(w, QListWidget):
            return [w.verticalScrollBar().valueChanged, w.currentRowChanged]
        if isinstance(w, QCheckBox):
            return [w.toggled]
        return []

    # ---------------------------------------------------------------- slots
    def _set(self, name, val):
        setattr(self, name, val)
        self.emit_state()

    def on_click(self):
        self.clicks += 1
        self.emit_state()

    def on_toggle(self, _):
        self.checkbox_toggles += 1

    def on_menu(self):
        self.menu_count += 1
        self.menu_last = "Do Thing"
        self.emit_state()

    def on_menu_other(self):
        self.menu_count += 1
        self.menu_last = "Other Thing"
        self.emit_state()

    def on_ctx(self, pos):
        m = QMenu(self.ctx)
        m.setObjectName("ctxmenu")
        for name in ("Ctx One", "Ctx Two", "Ctx Three"):
            a = m.addAction(name)
            a.triggered.connect(lambda _c=False, n=name: self._ctx_done(n))
        m.aboutToHide.connect(m.deleteLater)
        m.popup(self.ctx.mapToGlobal(pos))

    def _ctx_done(self, name):
        self.ctx_count += 1
        self.ctx_last = name
        self.emit_state()

    def reset(self):
        self.line.clear()
        self.text.clear()
        self.check.setChecked(False)
        self.combo.setCurrentIndex(0)
        self.slider.setValue(0)
        self.list.verticalScrollBar().setValue(0)
        self.list.setCurrentRow(-1)
        self.clicks = self.menu_count = self.ctx_count = self.checkbox_toggles = 0
        self.menu_last = self.ctx_last = self.list_clicked = ""
        for m in QApplication.topLevelWidgets():     # close any open popup
            if isinstance(m, QMenu) and m.isVisible():
                m.close()
        pop = QApplication.activePopupWidget()
        if pop is not None:
            pop.close()
        self.emit_state()

    # ---------------------------------------------------------------- state
    def grect(self, w):
        return rect(QRect(w.mapToGlobal(QPoint(0, 0)), w.size()))

    def popups(self):
        out = []
        for w in QApplication.topLevelWidgets():
            if not w.isVisible() or w is self:
                continue
            ent = {"class": type(w).__name__, "name": w.objectName(), "rect": self.grect(w)}
            if isinstance(w, QMenu):
                ent["actions"] = {a.text(): rect(QRect(w.mapToGlobal(w.actionGeometry(a).topLeft()),
                                                       w.actionGeometry(a).size()))
                                  for a in w.actions() if not a.isSeparator()}
            else:
                for view in w.findChildren(QAbstractItemView):
                    if not view.isVisible():
                        continue
                    m = view.model()
                    items = {}
                    for i in range(m.rowCount()):
                        vr = view.visualRect(m.index(i, 0))
                        if view.viewport().rect().intersects(vr):
                            items[str(m.index(i, 0).data())] = rect(
                                QRect(view.viewport().mapToGlobal(vr.topLeft()), vr.size()))
                    ent["items"] = items
            out.append(ent)
        return out

    def slider_geom(self):
        s = self.slider
        o = QStyleOptionSlider()
        s.initStyleOption(o)
        st = s.style()
        h = st.subControlRect(QStyle.ComplexControl.CC_Slider, o, QStyle.SubControl.SC_SliderHandle, s)
        g = st.subControlRect(QStyle.ComplexControl.CC_Slider, o, QStyle.SubControl.SC_SliderGroove, s)
        base = s.mapToGlobal(QPoint(0, 0))
        return {"handle": rect(QRect(base + h.topLeft(), h.size())), "groove": rect(QRect(base + g.topLeft(), g.size()))}

    def char_xs(self, edit: QLineEdit):
        """Approximate global x of every character boundary of the line edit's text (no scrolling)."""
        fm = edit.fontMetrics()
        left = edit.mapToGlobal(QPoint(0, 0)).x() + edit.contentsMargins().left() + edit.textMargins().left() + 2
        t = edit.text()
        return [left + fm.horizontalAdvance(t[:i]) for i in range(len(t) + 1)]

    def build_state(self):
        scr = self.screen()
        sg = scr.geometry()
        fw = QApplication.focusWidget()
        focus = ""
        for n, w in self.names.items():
            if w is fw:
                focus = n
        mb = self.menuBar()
        file_rect = mb.actionGeometry(self.file_menu.menuAction())
        lb = self.list.verticalScrollBar()
        top = self.list.indexAt(QPoint(4, 4))
        return {
            "platform": QApplication.platformName(),
            "pid": os.getpid(),
            "title": self.windowTitle(),
            "active": self.isActiveWindow(),
            "visible": self.isVisible(),
            "fullscreen": self.isFullScreen(),
            "focus": focus,
            "window": {"rect": self.grect(self), "size": [self.width(), self.height()]},
            "screen": {"rect": rect(sg), "dpr": scr.devicePixelRatio(), "name": scr.name()},
            "line": {"text": self.line.text(), "selected": self.line.selectedText(),
                     "cursor": self.line.cursorPosition(), "char_x": self.char_xs(self.line)},
            "text": {"text": self.text.toPlainText(), "selected": self.text.textCursor().selectedText(),
                     "cursor": self.text.textCursor().position()},
            "button_clicks": self.clicks,
            "checked": self.check.isChecked(),
            "check_toggles": self.checkbox_toggles,
            "combo": {"index": self.combo.currentIndex(), "text": self.combo.currentText()},
            "slider": {"value": self.slider.value(), "down": self.slider.isSliderDown(), **self.slider_geom()},
            "mouse_buttons": int(QApplication.mouseButtons().value),
            "menu": {"count": self.menu_count, "last": self.menu_last,
                     "file_rect": rect(QRect(mb.mapToGlobal(file_rect.topLeft()), file_rect.size()))},
            "ctx": {"count": self.ctx_count, "last": self.ctx_last},
            "list": {"scroll": lb.value(), "max": lb.maximum(), "first_visible_row": top.row() if top.isValid() else -1,
                     "current_row": self.list.currentRow(), "clicked": self.list_clicked,
                     "count": self.list.count()},
            "popups": self.popups(),
            "widgets": {n: self.grect(w) for n, w in self.names.items()},
        }

    def emit_state(self, *_):
        try:
            s = json.dumps(self.build_state(), ensure_ascii=False, sort_keys=True)
        except Exception as e:  # noqa: BLE001
            s = json.dumps({"error": repr(e)})
        if s == self.last_json:
            return
        self.last_json = s
        tmp = STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(s)
        os.replace(tmp, STATE)


class EventLog:
    """Opt-in input-event trace (env QT_HARNESS_EVLOG=path): one JSON line per key / mouse /
    focus / activation event the application receives, with wall-clock time, so a failing live
    run shows what really arrived (vs. what the test sent)."""

    KINDS = None

    def __init__(self, path):
        from PyQt6.QtCore import QEvent, QObject

        E = QEvent.Type
        kinds = {E.KeyPress: "kpress", E.KeyRelease: "krelease", E.MouseButtonPress: "mpress",
                 E.MouseButtonRelease: "mrelease", E.MouseButtonDblClick: "mdbl",
                 E.FocusIn: "focusin", E.FocusOut: "focusout", E.WindowActivate: "activate",
                 E.WindowDeactivate: "deactivate", E.Wheel: "wheel"}
        self.f = open(path, "a", encoding="utf-8", buffering=1)
        log = self

        class _Filter(QObject):
            def eventFilter(self, obj, ev):          # noqa: N802 (Qt API)
                k = kinds.get(ev.type())
                if k is not None and (obj.isWidgetType() or k in ("activate", "deactivate")):
                    log.write(k, obj, ev)
                return False

        self.filter = _Filter()

    def note(self, kind, what):
        import time as _t
        self.f.write(json.dumps({"t": round(_t.time(), 4), "kind": kind, "what": what}) + "\n")

    def write(self, kind, obj, ev):
        import time as _t
        rec = {"t": round(_t.time(), 4), "kind": kind, "obj": type(obj).__name__ + ":" + (obj.objectName() or "")}
        try:
            if kind in ("kpress", "krelease"):
                if ev.spontaneous() is False:
                    rec["synthetic"] = True
                rec.update(key=ev.key(), text=ev.text(), mods=int(ev.modifiers().value),
                           nmods=ev.nativeModifiers(), scan=ev.nativeScanCode(),
                           vk=ev.nativeVirtualKey(), auto=ev.isAutoRepeat())
            elif kind in ("mpress", "mrelease", "mdbl"):
                p = ev.globalPosition()
                rec.update(button=int(ev.button().value), mods=int(ev.modifiers().value),
                           x=round(p.x(), 1), y=round(p.y(), 1), dev=ev.pointingDevice().name())
            elif kind in ("focusin", "focusout"):
                rec["reason"] = int(ev.reason().value)
        except Exception as e:  # noqa: BLE001
            rec["err"] = repr(e)
        self.f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _start_watchdog(path, win):
    """Debug aid (with QT_HARNESS_EVLOG): if the Qt event loop stalls for > 3 s, dump the Python
    stacks of all threads and the main thread's kernel wait channel to ``path``."""
    import faulthandler
    import threading
    import time as _t
    last = [_t.monotonic()]
    win.poll.timeout.connect(lambda: last.__setitem__(0, _t.monotonic()))

    def run():
        dumped = 0.0
        while True:
            _t.sleep(0.5)
            stall = _t.monotonic() - last[0]
            if stall > 3 and last[0] != dumped:
                dumped = last[0]
                with open(path, "a") as f:
                    try:
                        wchan = open("/proc/self/wchan").read()
                    except OSError:
                        wchan = "?"
                    f.write("=== stalled %.1fs at %.3f, wchan=%s\n" % (stall, _t.time(), wchan))
                    f.flush()
                    faulthandler.dump_traceback(file=f, all_threads=True)
    threading.Thread(target=run, daemon=True).start()


def x_focus(win):
    """No (real) window manager on the nested X server: take the X input focus ourselves."""
    import ctypes
    try:
        x = ctypes.CDLL("libX11.so.6")
        x.XOpenDisplay.restype = ctypes.c_void_p
        x.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x.XSetInputFocus.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        x.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x.XCloseDisplay.argtypes = [ctypes.c_void_p]
        dpy = x.XOpenDisplay(os.environ["DISPLAY"].encode())
        if dpy:
            x.XSetInputFocus(dpy, int(win.winId()), 2, 0)      # RevertToParent, CurrentTime
            x.XSync(dpy, 0)
            x.XCloseDisplay(dpy)
    except Exception:  # noqa: BLE001
        pass


def main():
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeMenuBar, True)
    app = QApplication(sys.argv[:1])
    evlog = None
    if os.environ.get("QT_HARNESS_EVLOG"):
        evlog = EventLog(os.environ["QT_HARNESS_EVLOG"])
        app.installEventFilter(evlog.filter)
    w = Win()
    if evlog is not None:
        w.slider.valueChanged.connect(lambda v: evlog.note("slider", v))
        _start_watchdog(os.environ["QT_HARNESS_EVLOG"] + ".stall", w)
    if GEOMETRY:
        if GEOMETRY == "auto":
            g = app.primaryScreen().geometry()
            W, H, X, Y = g.width(), g.height(), g.x(), g.y()
        else:
            W, H, X, Y = GEOMETRY
        w.setGeometry(X, Y, W, H)
        w.show()
    else:
        w.showFullScreen()
    w.activateWindow()
    w.raise_()
    w.line.setFocus()
    if GEOMETRY and QApplication.platformName() == "xcb":
        QTimer.singleShot(300, lambda: x_focus(w))

    notifier = QSocketNotifier(sys.stdin.fileno(), QSocketNotifier.Type.Read)

    def on_stdin():
        line = sys.stdin.readline()
        if not line:
            app.quit()
            return
        cmd = line.strip()
        if evlog is not None:
            evlog.note("cmd", cmd)
        if cmd == "quit":
            app.quit()
        elif cmd == "reset":
            w.reset()
        elif cmd == "focus-line":
            w.line.setFocus()
            if GEOMETRY and QApplication.platformName() == "xcb":
                x_focus(w)
    notifier.activated.connect(on_stdin)
    QTimer.singleShot(int(TIMEOUT * 1000), app.quit)
    code = app.exec()
    sys.exit(code)


if __name__ == "__main__":
    main()
