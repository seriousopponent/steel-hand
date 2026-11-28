"""steelhand.input controller logic with fake devices and a fake clock (no real input).

Covers: real-pointer-position provider, click separation, the cooperative kill switch
(InputAborted) and forbidden rectangles (the indicator's Stop button) on pressed paths.
"""

from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from steelhand import input as inp  # noqa: E402
from steelhand import keymap as km  # noqa: E402
from steelhand import uinput as ui  # noqa: E402
from steelhand.input import (InputAborted, InputController, InputError, point_in_rect,  # noqa: E402
                             polyline_at, route_around, segment_hits_rect)

US = km.build_keymap(km.RMLVO(layout="us"))
FULL = ui.ABS_MAX + 1


class Clock:
    def __init__(self):
        self.t = 1000.0
        self.slept = 0.0

    def now(self):
        return self.t

    def sleep(self, dt):
        dt = max(0.0, dt)
        self.t += dt
        self.slept += dt


class Dev:
    supports_hires = True

    def __init__(self, clock):
        self.clock = clock
        self.ev = []          # (t, type, code, value)

    def emit(self, events, syn=True):
        for ty, code, val in events:
            self.ev.append((self.clock.t, ty, code, val))
        self.ev.append((self.clock.t, ui.EV_SYN, 0, 0))

    def close(self):
        pass

    # helpers
    def buttons(self, code=ui.BTN_LEFT):
        return [(t, v) for t, ty, c, v in self.ev if ty == ui.EV_KEY and c == code]

    def positions(self):
        """Absolute positions after every ABS event, normalized."""
        x = y = None
        out = []
        moved = False
        for t, ty, c, v in self.ev:
            if ty == ui.EV_ABS:
                if c == ui.ABS_X:
                    x = v
                else:
                    y = v
                moved = True
            elif ty == ui.EV_SYN and moved:      # one report = one pointer position
                moved = False
                if x is not None and y is not None:
                    out.append((t, x / FULL, y / FULL))
        return out


def make(provider=None, **kw):
    clock = Clock()
    c = InputController(backend="uinput", position_provider=provider, **kw)
    c._backend, c._backend_why = "uinput", "test"
    c._clock, c._raw_sleep = clock.now, clock.sleep
    c._ptr, c._kbd = Dev(clock), Dev(clock)
    c._calibration = lambda: None
    c._get_keymap = lambda refresh=False: US
    c._caps_state = lambda: False
    return c, clock


def done(c):
    c._ptr = c._kbd = None
    c.close()


class TestX11Wheel(unittest.TestCase):
    """X11 + uinput: whole wheel notches go out as XTEST wheel buttons.  Through uinput they reach X
    clients as XI2 smooth-scroll valuators, and GTK3 uses the first valuator event of a device after
    it entered a window only as a baseline: 3 notches arrived as 2 (Xfce 4.20 / Xorg)."""

    class XW:
        def __init__(self):
            self.ev = []

            class XT:
                @staticmethod
                def pointer_position():
                    return (10, 20)
            self.xt = XT()

        def emit(self, events, syn=True):
            self.ev.extend(events)

    def make(self, session="x11", xtest=True):
        c, clock = make()
        p = mock.patch.object(inp._km, "session_type", return_value=session)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(done, c)
        c._xw = self.XW() if xtest else None
        c._xwc = object() if xtest else False
        return c

    @staticmethod
    def rel(events):
        return [(code, val) for ty, code, val in ((e[-3], e[-2], e[-1]) for e in events) if ty == ui.EV_REL]

    def test_whole_notches_use_xtest_wheel_buttons(self):
        c = self.make()
        c.scroll(0.5, 0.5, dy=3, instant=True)
        c.scroll(0.5, 0.5, dx=-2, instant=True)
        self.assertEqual([(code, v) for code, v in self.rel(c._xw.ev) if code in (ui.REL_WHEEL, ui.REL_HWHEEL)],
                         [(ui.REL_WHEEL, -1)] * 3 + [(ui.REL_HWHEEL, -1)] * 2)
        self.assertEqual(self.rel(c._ptr.ev), [])               # nothing through the uinput wheel
        self.assertTrue(any(ty == ui.EV_ABS for _t, ty, _c, _v in c._ptr.ev))   # the move did use uinput

    def test_fractions_stay_on_the_uinput_wheel(self):
        c = self.make()
        c.scroll(0.5, 0.5, dy=0.5, instant=True)
        self.assertEqual(c._xw.ev, [])
        # a 1/120 lead-in first: XI2 clients that take the first valuator event as a baseline drop it
        self.assertEqual(self.rel(c._ptr.ev), [(ui.REL_WHEEL_HI_RES, -1), (ui.REL_WHEEL_HI_RES, -60)])

    def test_wayland_and_missing_xtest_use_uinput(self):
        for kw in ({"session": "wayland"}, {"xtest": False}):
            c = self.make(**kw)
            c.scroll(0.5, 0.5, dy=2, instant=True)
            self.assertEqual(self.rel(c._ptr.ev),
                             [(ui.REL_WHEEL_HI_RES, -1)] + [(ui.REL_WHEEL_HI_RES, -120), (ui.REL_WHEEL, -1)] * 2, kw)

    def test_scroll_reports_what_was_sent(self):
        c = self.make()
        self.assertEqual(c.scroll(0.5, 0.5, dy=3, instant=True),
                         {"dy": 3.0, "dx": 0.0, "hires": True, "path": "xtest-buttons"})
        r = self.make(session="wayland").scroll(0.5, 0.5, dx=-0.5, instant=True)
        self.assertEqual((r["dx"], r["path"]), (-0.5, "uinput"))


class TestPositionProvider(unittest.TestCase):
    def test_glide_starts_at_real_position(self):
        real = {"p": None}
        calls = []

        def prov():
            calls.append(1)
            return real["p"]
        c, clock = make(prov)
        c.move(0.2, 0.2)                            # A (provider unknown -> from centre)
        clock.sleep(1.0)
        real["p"] = (0.8, 0.7)                      # the human moved the mouse to B
        n0 = len(c._ptr.positions())
        c.move(0.3, 0.9)                            # -> C
        path = c._ptr.positions()[n0:]
        first = path[0]
        self.assertLess(abs(first[1] - 0.8) + abs(first[2] - 0.7), 0.01, first)   # starts at B
        self.assertFalse(any(abs(x - 0.2) < 0.02 and abs(y - 0.2) < 0.02 for _t, x, y in path))
        self.assertAlmostEqual(path[-1][1], 0.3, delta=1 / FULL)
        self.assertEqual(c.position(), (0.3, 0.9))
        self.assertEqual(len(calls), 2)
        done(c)

    def test_query_skipped_when_fresh(self):
        calls = []
        c, clock = make(lambda: calls.append(1) or (0.5, 0.5))
        c.move(0.1, 0.1)
        self.assertEqual(len(calls), 1)
        clock.sleep(0.05)                           # < 150 ms after our own move
        c.move(0.2, 0.2)
        self.assertEqual(len(calls), 1)
        self.assertEqual(c._pos_stats["skipped_fresh"], 1)
        clock.sleep(0.5)
        c.move(0.3, 0.3)
        self.assertEqual(len(calls), 2)
        done(c)

    def test_bad_providers_fall_back(self):
        for prov in (lambda: 1 / 0, lambda: "garbage", lambda: (float("nan"), 0.2), lambda: None):
            c, clock = make(prov)
            c._set_pos((0.25, 0.25))
            clock.sleep(1)
            c.move(0.75, 0.25)
            first = c._ptr.positions()[0]
            self.assertLess(abs(first[1] - 0.25), 0.02, prov)    # from our last point
            done(c)

    def test_disabled(self):
        calls = []
        c, clock = make(lambda: calls.append(1) or (0.9, 0.9))
        c.set_position_provider(None)
        c.move(0.1, 0.1)
        c.set_position_provider(lambda: calls.append(1) or (0.9, 0.9))
        clock.sleep(1)
        with mock.patch.dict(os.environ, {"STEELHAND_POINTER_QUERY": "0"}):
            c.move(0.2, 0.2)
        self.assertEqual(calls, [])
        done(c)

    def test_pointer_position_queries(self):
        c, clock = make(lambda: (0.4, 0.6))
        self.assertEqual(c.pointer_position(), (0.4, 0.6))
        c.set_position_provider(None)
        self.assertEqual(c.pointer_position(), (0.4, 0.6))     # last known
        done(c)

    def test_builtin_x11_query(self):
        class XT:
            def pointer_position(self):
                return (99, 49)

            def screen_size(self):
                return (200, 100)

            def close(self):
                pass
        c, clock = make()
        c.set_position_provider(inp._AUTO)
        c._backend, c._xt = "xtest", XT()
        self.assertEqual(c._query_position(force=True), (0.4975, 0.495))
        c._xt = None
        done(c)

    def test_builtin_x11_session_with_uinput(self):
        class XQ:
            def pointer_position(self):
                return None                         # pointer on another X screen

            def screen_size(self):
                return (200, 100)

            def close(self):
                pass
        c, clock = make()
        c.set_position_provider(inp._AUTO)
        c._xq = XQ()
        with mock.patch.object(km, "session_type", return_value="x11"), \
                mock.patch.dict(os.environ, {"DISPLAY": ":99"}):
            self.assertIsNone(c._query_position(force=True))
            self.assertEqual(c._pos_stats["method"], "XQueryPointer")
        done(c)


class TestClickSeparation(unittest.TestCase):
    def presses(self, c, code=ui.BTN_LEFT):
        return [t for t, v in c._ptr.buttons(code) if v == 1]

    def releases(self, c, code=ui.BTN_LEFT):
        return [t for t, v in c._ptr.buttons(code) if v == 0]

    def test_click_then_double_click_elsewhere(self):
        """The COSMIC Text Editor bug: click, then 0.4 s later a double click elsewhere = triple."""
        c, clock = make()
        c.click(0.2, 0.2, instant=True)
        rel = self.releases(c)[-1]
        c.click(0.6, 0.6, count=2, instant=True)
        p = self.presses(c)
        self.assertGreaterEqual(p[1] - rel, 0.55 - 1e-9)
        self.assertLess(p[2] - p[1], 0.15)          # the double click itself is not slowed
        done(c)

    def test_repeated_single_clicks_same_spot_stay_single(self):
        c, clock = make()
        for _ in range(3):
            c.click(0.5, 0.5, instant=True)
        p, r = self.presses(c), self.releases(c)
        self.assertGreaterEqual(p[1] - r[0], 0.55 - 1e-9)
        self.assertGreaterEqual(p[2] - r[1], 0.55 - 1e-9)
        done(c)

    def test_after_multi_click(self):
        c, clock = make()
        c.click(0.5, 0.5, count=3, instant=True)
        r = self.releases(c)[-1]
        c.click(0.5, 0.5, instant=True)
        self.assertGreaterEqual(self.presses(c)[-1] - r, 0.55 - 1e-9)
        done(c)

    def test_no_wait_when_time_already_passed(self):
        c, clock = make()
        c.click(0.2, 0.2, instant=True)
        clock.sleep(2.0)
        c.click(0.6, 0.6, instant=True)
        self.assertEqual(c.last_separation_wait, 0.0)
        done(c)

    def test_glide_time_counts(self):
        c, clock = make()
        c.click(0.1, 0.1, instant=True)
        c.click(0.9, 0.9)                           # long glide (~0.45 s) + settle
        self.assertLess(c.last_separation_wait, 0.1)
        self.assertGreaterEqual(self.presses(c)[1] - self.releases(c)[0], 0.55 - 1e-9)
        done(c)

    def test_other_button_not_delayed(self):
        c, clock = make()
        c.click(0.5, 0.5, instant=True)
        c.click(0.5, 0.5, button="right", instant=True)
        self.assertEqual(c.last_separation_wait, 0.0)
        done(c)

    def test_button_down_and_drag_are_separated(self):
        c, clock = make()
        c.click(0.5, 0.5, instant=True)
        r = self.releases(c)[-1]
        c.button_down()
        self.assertGreaterEqual(self.presses(c)[-1] - r, 0.55 - 1e-9)
        c.button_up()
        r = self.releases(c)[-1]
        c.drag(0.5, 0.5, 0.6, 0.6, duration=0.1, instant=True)
        self.assertGreaterEqual(self.presses(c)[-1] - r, 0.55 - 1e-9)
        done(c)

    def test_env(self):
        for val, want in (("0", 0.0), ("300", 0.3), ("junk", 0.55), ("99999", 5.0)):
            with mock.patch.dict(os.environ, {"STEELHAND_CLICK_SEPARATION_MS": val}):
                self.assertAlmostEqual(inp.click_separation(), want)
        with mock.patch.dict(os.environ, {"STEELHAND_CLICK_SEPARATION_MS": "0"}):
            c, clock = make()
            c.click(0.5, 0.5, instant=True)
            c.click(0.5, 0.5, instant=True)
            p, r = self.presses(c), self.releases(c)
            self.assertLess(p[1] - r[0], 0.1)
            done(c)


class TestAbort(unittest.TestCase):
    def balanced(self, dev):
        state = {}
        for _t, ty, code, v in dev.ev:
            if ty == ui.EV_KEY:
                state[code] = v
        return {k: v for k, v in state.items() if v}

    def test_type_aborts_and_reports_progress(self):
        flag = {"on": False}
        c, clock = make(abort_check=lambda: flag["on"])
        text = "Hello World! " * 10
        orig = c._type_stroke
        n = {"strokes": 0}

        def stroke(ks, delay, kmap):
            orig(ks, delay, kmap)
            n["strokes"] += 1
            if n["strokes"] == 37:
                flag["on"] = True
        c._type_stroke = stroke
        with self.assertRaises(InputAborted) as cm:
            c.type_text(text)
        e = cm.exception
        self.assertEqual(e.what, "type")
        self.assertEqual(e.total, len(text))
        # every character whose key went down was counted; nothing after it was typed
        downs = [code for _t, ty, code, v in c._kbd.ev if ty == ui.EV_KEY and v == 1
                 and code not in (ui.EV_KEY, km.KEY["leftshift"])]
        self.assertEqual(e.done, len(downs))
        self.assertLessEqual(37, e.done)
        self.assertLessEqual(e.done, 37 + 3)        # reacted within the ~20 ms poll interval
        self.assertEqual(self.balanced(c._kbd), {})  # no key left down
        done(c)

    def test_abort_check_is_rate_limited(self):
        calls = []
        c, clock = make(abort_check=lambda: calls.append(clock.t) and False)
        c.type_text("a" * 200, delay=0.001)
        gaps = [b - a for a, b in zip(calls, calls[1:])]
        self.assertTrue(all(g >= 0.0199 for g in gaps[1:]), gaps[:5])
        done(c)

    def test_hold_is_interrupted(self):
        c, clock = make()
        t0 = clock.t
        c.set_abort_check(lambda: clock.t - t0 > 0.3)
        with self.assertRaises(InputAborted) as cm:
            c.hold("shift", 5.0)
        self.assertEqual(cm.exception.what, "hold")
        self.assertLess(clock.t - t0, 0.4)
        self.assertEqual(self.balanced(c._kbd), {})
        done(c)

    def test_drag_is_interrupted_and_released(self):
        c, clock = make()
        c.move(0.1, 0.1, instant=True)
        t0 = clock.t
        c.set_abort_check(lambda: clock.t - t0 > 0.9)
        with self.assertRaises(InputAborted):
            c.drag(0.1, 0.1, 0.9, 0.9, duration=3.0, instant=True)
        self.assertEqual(c._ptr.buttons()[-1][1], 0)          # released
        self.assertEqual(c._buttons_down, set())
        self.assertLess(clock.t - t0, 1.0)
        done(c)

    def test_glide_is_interrupted(self):
        c, clock = make()
        c.move(0.1, 0.1, instant=True)
        t0 = clock.t
        c.set_abort_check(lambda: clock.t - t0 > 0.1)
        with self.assertRaises(InputAborted):
            c.move(0.9, 0.9)
        x, y = c.position()
        self.assertTrue(0.1 < x < 0.9, c.position())          # stopped part-way, position known
        done(c)

    def test_scroll_is_interrupted(self):
        c, clock = make()
        t0 = clock.t
        c.set_abort_check(lambda: clock.t - t0 > 0.2)
        with self.assertRaises(InputAborted):
            c.scroll(0.5, 0.5, dy=100, instant=True)
        notches = [v for _t, ty, code, v in c._ptr.ev if ty == ui.EV_REL and code == ui.REL_WHEEL]
        self.assertLess(len(notches), 10)
        done(c)

    def test_abort_releases_keys_held_by_key_down(self):
        c, clock = make()
        c.key_down("ctrl")
        c.button_down()
        c.set_abort_check(lambda: True)
        with self.assertRaises(InputAborted):
            c.key("a")
        self.assertEqual(self.balanced(c._kbd), {})
        self.assertEqual(c._ptr.buttons()[-1][1], 0)
        self.assertEqual(c._held_names, {})
        # releasing still works while the kill switch is on
        c.release_all()
        done(c)

    def test_no_check_no_effect(self):
        c, clock = make()
        self.assertEqual(c.type_text("abc"), [])
        done(c)


class TestGeometry(unittest.TestCase):
    R = (0.4, 0.4, 0.6, 0.5)

    def test_segment_hits_rect(self):
        R = self.R
        self.assertTrue(segment_hits_rect((0.0, 0.45), (1.0, 0.45), R))
        self.assertTrue(segment_hits_rect((0.5, 0.0), (0.5, 1.0), R))
        self.assertTrue(segment_hits_rect((0.45, 0.42), (0.46, 0.43), R))      # fully inside
        self.assertTrue(segment_hits_rect((0.3, 0.3), (0.7, 0.6), R))          # diagonal
        self.assertFalse(segment_hits_rect((0.0, 0.3), (1.0, 0.3), R))
        self.assertFalse(segment_hits_rect((0.3, 0.3), (0.39, 0.6), R))
        self.assertFalse(segment_hits_rect((0.0, 0.0), (0.39, 0.39), R))
        self.assertTrue(segment_hits_rect((0.0, 0.0), (0.39, 0.39), R, pad=0.02))
        self.assertTrue(segment_hits_rect((0.4, 0.3), (0.4, 0.3), (0.39, 0.29, 0.41, 0.31)))  # point

    def test_route_straight_when_clear(self):
        self.assertEqual(route_around((0.1, 0.1), (0.9, 0.2), [self.R]), [(0.1, 0.1), (0.9, 0.2)])
        self.assertEqual(route_around((0.1, 0.1), (0.9, 0.9), []), [(0.1, 0.1), (0.9, 0.9)])

    def test_route_around_blocking_rect(self):
        pts = route_around((0.2, 0.45), (0.8, 0.45), [self.R])
        self.assertIsNotNone(pts)
        self.assertGreater(len(pts), 2)
        for a, b in zip(pts, pts[1:]):
            self.assertFalse(segment_hits_rect(a, b, self.R))
        for f in [i / 200 for i in range(201)]:
            self.assertFalse(point_in_rect(polyline_at(pts, f), self.R))
        self.assertEqual(pts[0], (0.2, 0.45))
        self.assertEqual(pts[-1], (0.8, 0.45))

    def test_route_refused(self):
        self.assertIsNone(route_around((0.5, 0.45), (0.9, 0.9), [self.R]))      # starts inside
        self.assertIsNone(route_around((0.1, 0.1), (0.45, 0.45), [self.R]))     # ends inside
        wall = (0.0, 0.4, 1.0, 0.5)                                              # full-width band
        self.assertIsNone(route_around((0.5, 0.1), (0.5, 0.9), [wall]))

    def test_polyline_at(self):
        pts = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0)]
        self.assertEqual(polyline_at(pts, 0), (0.0, 0.0))
        self.assertEqual(polyline_at(pts, 1), (1.0, 1.0))
        self.assertEqual(polyline_at(pts, 0.5), (1.0, 0.0))
        self.assertEqual(polyline_at(pts, 0.75), (1.0, 0.5))
        self.assertEqual(polyline_at([(0.3, 0.3), (0.3, 0.3)], 0.5), (0.3, 0.3))


class TestForbiddenRects(unittest.TestCase):
    STOP = [0.45, 0.0, 0.55, 0.04]          # a Stop button at the top centre

    def pressed_positions(self, dev):
        down = False
        out = []
        x = y = None
        moved = False
        for _t, ty, code, v in dev.ev:
            if ty == ui.EV_KEY and code == ui.BTN_LEFT:
                down = bool(v)
                out.append(("press" if v else "release", x, y))
            elif ty == ui.EV_ABS:
                if code == ui.ABS_X:
                    x = v / FULL
                else:
                    y = v / FULL
                moved = True
            elif ty == ui.EV_SYN and moved:
                moved = False
                if down:
                    out.append(("move", x, y))
        return out

    def test_drag_routed_around(self):
        c, clock = make(forbidden_rects=[self.STOP])
        c.drag(0.3, 0.02, 0.7, 0.02, duration=0.3, instant=True)
        evs = self.pressed_positions(c._ptr)
        self.assertEqual([e[0] for e in evs if e[0] != "move"], ["press", "release"])
        for kind, x, y in evs:
            self.assertFalse(point_in_rect((x, y), self.STOP), (kind, x, y))
        self.assertAlmostEqual(evs[-1][1], 0.7, delta=1e-4)
        done(c)

    def test_drag_unroutable_refused_before_press(self):
        c, clock = make(forbidden_rects=[[0.0, 0.4, 1.0, 0.5]])
        with self.assertRaises(InputError) as cm:
            c.drag(0.5, 0.1, 0.5, 0.9, instant=True)
        self.assertIn("Stop button", str(cm.exception))
        self.assertEqual(c._ptr.ev, [])
        done(c)

    def test_drag_endpoints_refused(self):
        c, clock = make(forbidden_rects=[self.STOP])
        for a in ((0.5, 0.02, 0.9, 0.9), (0.9, 0.9, 0.5, 0.02)):
            with self.assertRaises(InputError):
                c.drag(*a, instant=True)
        self.assertEqual(c._ptr.ev, [])
        done(c)

    def test_click_inside_refused(self):
        c, clock = make(forbidden_rects=[self.STOP])
        with self.assertRaises(InputError):
            c.click(0.5, 0.02)
        self.assertEqual(c._ptr.ev, [])
        c.click(0.5, 0.2, instant=True)                       # elsewhere fine
        done(c)

    def test_unpressed_glide_may_cross(self):
        c, clock = make(forbidden_rects=[self.STOP])
        c.move(0.3, 0.02, instant=True)
        c.move(0.7, 0.02)                                     # hover over the button is harmless
        self.assertEqual(c.position(), (0.7, 0.02))
        done(c)

    def test_pressed_glide_routed_and_refused(self):
        c, clock = make(forbidden_rects=[self.STOP])
        c.move(0.3, 0.02, instant=True)
        c.button_down()
        c.move(0.7, 0.02)                                     # routed around while held
        with self.assertRaises(InputError):
            c.move(0.5, 0.02)                                 # target inside while held
        c.button_up()
        for kind, x, y in self.pressed_positions(c._ptr):
            self.assertFalse(point_in_rect((x, y), self.STOP), (kind, x, y))
        done(c)

    def test_button_down_at_real_position_inside_refused(self):
        c, clock = make(lambda: (0.5, 0.02), forbidden_rects=[self.STOP])
        with self.assertRaises(InputError):
            c.button_down()
        self.assertEqual(c._ptr.buttons(), [])
        done(c)

    def test_set_forbidden_rects_validates(self):
        c, clock = make()
        c.set_forbidden_rects([[0, 0, 1, 1], "junk", [0.5, 0.5, 0.4, 0.6], [0, 0, float("nan"), 1]])
        self.assertEqual(c.forbidden_rects(), [(0.0, 0.0, 1.0, 1.0)])
        c.set_forbidden_rects(None)
        self.assertEqual(c.forbidden_rects(), [])
        done(c)


if __name__ == "__main__":
    unittest.main()


class TestReviewFixes(unittest.TestCase):
    def test_dangerous_chord_backstop_on_every_press_path(self):
        c, _clock = make()
        c.key_down("alt")
        with self.assertRaisesRegex(InputError, "dangerous"):
            c.key_down("Print")                     # alt held + Print -> magic SysRq: refused
        with self.assertRaisesRegex(InputError, "dangerous"):
            c.key("Print")                          # ... also via key() while alt is held
        c.key_up("alt")
        c.key("Print")                              # alone it is fine
        for bad in ("XF86PowerOff", "ctrl+alt+F2", "alt+Print"):
            with self.assertRaisesRegex(InputError, "dangerous"):
                c.key(bad)
            with self.assertRaisesRegex(InputError, "dangerous"):
                c.check_combo(bad)
            with self.assertRaisesRegex(InputError, "dangerous"):
                c.hold(bad, 0.1)
        with self.assertRaisesRegex(InputError, "dangerous"):
            c.key_down("XF86Sleep")
        pressed = [code for _t, ty, code, v in c._kbd.ev if ty == ui.EV_KEY and v == 1]
        self.assertNotIn(116, pressed)
        self.assertNotIn(142, pressed)
        self.assertEqual(pressed.count(99), 1)      # only the harmless lone Print
        self.assertEqual(c._keys_down, [])
        done(c)

    def test_check_combo_presses_nothing(self):
        c, _clock = make()
        c.check_combo("ctrl+a ctrl+c")
        c.check_combo("ctrl + a", single=True)
        for bad in ("nosuchkey", "ctrl+a nosuchkey", ""):
            with self.assertRaises(InputError, msg=bad):
                c.check_combo(bad)
        with self.assertRaises(InputError):
            c.check_combo("ctrl+a ctrl+c", single=True)
        self.assertEqual(c._kbd.ev, [])
        done(c)

    def test_button_up_works_while_the_kill_switch_is_on(self):
        stop = {"v": False}
        c, _clock = make(abort_check=lambda: stop["v"])
        c.set_forbidden_rects([[0.4, 0.0, 0.6, 0.1]])
        c.button_down("left")
        stop["v"] = True
        with self.assertRaises(InputAborted):
            c.move(0.9, 0.9)                        # everything else is refused ...
        c.button_up("left")                         # ... but releasing works (no InputAborted)
        self.assertEqual([v for _t, v in c._ptr.buttons()][-1], 0)
        self.assertEqual(c._buttons_down, set())
        done(c)

    def test_scroll_too_small_is_an_error_before_any_motion(self):
        c, _clock = make()
        with self.assertRaisesRegex(InputError, "too small"):
            c.scroll(0.5, 0.5, dy=0.001)
        self.assertEqual(c._ptr.ev, [])
        c.scroll(0.5, 0.5, dy=0.01)                 # 1.2 -> 1 hi-res step: fine
        self.assertTrue(any(ty == ui.EV_REL for _t, ty, _c, _v in c._ptr.ev))
        c.scroll(0.5, 0.5)                          # nothing requested: no error, nothing sent
        done(c)

    def _paste_env(self, c):
        calls = []

        def fake_paste(chunk):
            calls.append(chunk)
            return True
        c._paste_fallback = fake_paste
        return calls

    def test_paste_fallback_limit_per_call(self):
        c, _clock = make()
        calls = self._paste_env(c)
        text = "a€" * 30                           # 30 separate untypable runs on a US layout
        with self.assertRaises(inp.TypeIncomplete) as cm:
            c.type_text(text, delay=0)
        e = cm.exception
        self.assertEqual(len(calls), inp.MAX_PASTE_FALLBACKS)
        self.assertEqual(e.pastes, 20)
        self.assertEqual(e.stopped_at, 41)          # the 21st run starts at index 41
        self.assertEqual(e.done, 41)                # 21 'a' typed + 20 pasted '€'
        self.assertEqual(e.total, 60)
        self.assertIn("NOT typed", str(e))
        self.assertEqual(c._keys_down, [])
        done(c)

    def test_consecutive_untypable_chars_are_one_paste(self):
        c, _clock = make()
        calls = self._paste_env(c)
        self.assertEqual(c.type_text("x€€€y☃☃z", delay=0), [])
        self.assertEqual(calls, ["€€€", "☃☃"])
        done(c)

    def test_paste_fallback_failure_is_reported_not_retried(self):
        c, _clock = make()
        c._paste_fallback = lambda chunk: False
        self.assertEqual(c.type_text("a€b", delay=0), ["€"])
        done(c)


class TestDeviceReadyWait(unittest.TestCase):
    def test_pick_up_wait_polls_the_kill_switch(self):
        # review finding: the relative mouse's pick-up wait (up to ~2 s, inside a drag) ignored the kill switch
        import time as _t
        dev = object.__new__(ui.UInputDevice)       # no real device: only the wait logic
        dev.event_node = None
        n = {"polls": 0}

        def poll():
            n["polls"] += 1
            if n["polls"] >= 3:
                raise InputAborted()
        t0 = _t.monotonic()
        with self.assertRaises(InputAborted):
            dev._wait_ready(5.0, poll)
        self.assertLess(_t.monotonic() - t0, 0.5)
        self.assertEqual(n["polls"], 3)
        dev._wait_ready(0.02)                        # no poll: just the settle
        self.assertEqual(dev.ready_method, "sleep")

    def test_controller_passes_its_kill_switch_to_the_relative_mouse(self):
        c, _clock = make(abort_check=lambda: True)
        with mock.patch.object(ui, "create_rel_pointer", side_effect=lambda settle, poll: poll()):
            with self.assertRaises(InputAborted):
                c._rel_pointer()
        self.assertIsNone(c._rel)
        done(c)


class TestPlatformAndHelp(unittest.TestCase):
    def test_arch_detection(self):
        self.assertIsNone(ui.arch_problem("x86_64", 8))
        self.assertIsNone(ui.arch_problem("aarch64", 8))
        self.assertIsNone(ui.arch_problem("arm64", 8))
        for m, ps in (("i686", 4), ("armv7l", 4), ("ppc64le", 8), ("mips64", 8), ("riscv64", 8), ("x86_64", 4)):
            msg = ui.arch_problem(m, ps)
            self.assertIsNotNone(msg, m)
            self.assertIn("unsupported architecture", msg)
        self.assertIsNone(ui.ARCH_PROBLEM)          # this machine

    def test_unsupported_arch_is_reported_not_attempted(self):
        from steelhand import xtest
        from steelhand import _x11
        msg = ui.arch_problem("ppc64le", 8)
        with mock.patch.object(ui, "ARCH_PROBLEM", msg):
            ok, why = ui.check_access()
            self.assertFalse(ok)
            self.assertIn("unsupported architecture", why)
            with mock.patch.object(xtest, "_libs", None):
                ok, why = xtest.available(":0")
                self.assertFalse(ok)
                self.assertIn("unsupported architecture", why)
            with mock.patch.object(_x11, "_lib", None):
                with self.assertRaisesRegex(_x11.X11Error, "unsupported architecture"):
                    _x11._load()
            c = InputController(backend="uinput")
            ok, why = c.available()
            self.assertFalse(ok)
            self.assertIn("unsupported architecture", why)
            c.close()

    def test_canonical_install_commands(self):
        cmds = ui.grant_commands()
        self.assertIn("echo uinput | sudo tee /etc/modules-load.d/steel-hand.conf", cmds)
        self.assertIn("sudo udevadm control --reload-rules && sudo udevadm trigger --name-match=uinput", cmds)
        self.assertFalse(any("steel-hand-uinput.conf" in c or "sysname-match" in c for c in cmds))
        with open(ui.rules_file_path()) as f:
            rules = f.read()
        self.assertIn("/etc/modules-load.d/steel-hand.conf", rules)
        self.assertIn("sudo udevadm control --reload-rules && sudo udevadm trigger --name-match=uinput", rules)
        self.assertNotIn("steel-hand-uinput.conf", rules)
        self.assertIn("steel-hand.conf", ui.permission_help())


class TestX11NewKeyboardLayoutWait(unittest.TestCase):
    """Debian 12 Plasma X11 with tr,us: a freshly created virtual keyboard had the X server's default
    "us" keymap for ~0.5 s before KDE gave it tr,us; typing right away turned 'i' into 'ı'."""

    US_TXT = 'xkb_symbols "pc_us_inet(evdev)" { name[Group1]="English (US)"; };'
    TR_TXT = ('xkb_symbols "pc_tr_us_2_inet(evdev)" { name[Group1]="Turkish"; '
              'name[Group2]="English (US)"; };')

    def reader(self, device_states):
        it = iter(device_states)
        cur = {"t": None}

        def rd(display, device):
            if device is None:
                return {"text": self.TR_TXT, "device": "core keyboard"}
            cur["t"] = next(it, cur["t"])
            if cur["t"] is None:
                return {"text": self.TR_TXT, "device": "core keyboard"}   # our device not there
            return {"text": cur["t"], "device": device}
        return rd

    def test_waits_until_the_device_has_the_session_layouts(self):
        clock = Clock()
        r = km.wait_x11_device_keymap("Steel Hand Virtual Keyboard", clock=clock.now, sleep=clock.sleep,
                                      reader=self.reader([self.US_TXT] * 4 + [self.TR_TXT]))
        self.assertTrue(r["settled"])
        self.assertAlmostEqual(r["waited_s"], 0.2, places=3)
        self.assertEqual(r["device"][1], ("Turkish", "English (US)"))

    def test_gives_up_after_the_timeout(self):
        clock = Clock()
        r = km.wait_x11_device_keymap("Steel Hand Virtual Keyboard", timeout=1.0, clock=clock.now,
                                      sleep=clock.sleep, reader=self.reader([self.US_TXT] * 1000))
        self.assertFalse(r["settled"])
        self.assertGreaterEqual(r["waited_s"], 1.0)
        self.assertLess(r["waited_s"], 1.2)

    def test_unreadable_keymaps_do_not_wait(self):
        clock = Clock()

        def bad(display, device):
            raise km.KeymapSourceError("no X")
        r = km.wait_x11_device_keymap("x", clock=clock.now, sleep=clock.sleep, reader=bad)
        self.assertFalse(r["settled"])
        self.assertEqual(clock.slept, 0.0)

    def test_controller_waits_after_creating_the_keyboard_on_x11(self):
        c, _clock = make()
        c._kbd = None
        calls = []
        with mock.patch.object(ui, "create_keyboard", return_value=Dev(_clock)), \
                mock.patch.object(km, "session_type", return_value="x11"), \
                mock.patch.object(km, "wait_x11_device_keymap",
                                  side_effect=lambda *a, **k: calls.append(a) or {"settled": True}):
            c._keyboard()
            c._keyboard()                     # only once per device
        self.assertEqual(calls, [(km.VIRTUAL_KEYBOARD_NAME,)])
        self.assertEqual(c.keyboard_settle, {"settled": True})
        done(c)

    def test_no_wait_on_wayland(self):
        c, _clock = make()
        c._kbd = None
        with mock.patch.object(ui, "create_keyboard", return_value=Dev(_clock)), \
                mock.patch.object(km, "session_type", return_value="wayland"), \
                mock.patch.object(km, "wait_x11_device_keymap") as w:
            c._keyboard()
        w.assert_not_called()
        done(c)
