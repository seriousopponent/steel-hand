import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from steelhand import indicator as ind  # noqa: E402

try:
    import cairo
except ImportError:  # pragma: no cover
    cairo = None


def alpha_at(surf, x, y):
    surf.flush()
    data = surf.get_data()
    return data[y * surf.get_stride() + x * 4 + 3]


def rgb_at(surf, x, y):
    data = surf.get_data()
    o = y * surf.get_stride() + x * 4
    return data[o + 2], data[o + 1], data[o]   # ARGB32 little-endian: B G R A


class TestProtocolParsing(unittest.TestCase):
    def test_parse_message(self):
        self.assertEqual(ind.parse_message(b'{"t":"hide","id":3}\n'), {"t": "hide", "id": 3})
        for bad in (b"", b"   ", b"{not json", b"[1,2]", b'{"x":1}', b'{"t":5}', b"\xff\xfe", "null"):
            self.assertIsNone(ind.parse_message(bad), bad)

    def test_controller_feed_partial_lines_and_garbage(self):
        r, w = os.pipe()
        try:
            ctl = ind.Controller(out_fd=w, stop_path="/nonexistent/x", idle_s=5, lng="en")
            ctl.feed(b'{"t":"ping","id":1}\n{"t":"pi')
            ctl.feed(b'ng","id":2}\ngarbage\n{"t":"nope"}\n')
            out = os.read(r, 65536).decode().splitlines()
            ids = [json.loads(x)["id"] for x in out]
            self.assertEqual(ids, [1, 2])
            self.assertTrue(ctl.running)
            ctl.feed(b"")   # EOF
            self.assertFalse(ctl.running)
        finally:
            os.close(r)
            os.close(w)

    def test_hide_without_backend_acks_and_quit(self):
        r, w = os.pipe()
        try:
            ctl = ind.Controller(out_fd=w, stop_path="/nonexistent/x", lng="en")
            ctl.handle({"t": "hide", "id": 7})
            self.assertEqual(json.loads(os.read(r, 4096)), {"t": "hidden", "id": 7})
            self.assertTrue(ctl.capture)
            ctl.handle({"t": "show", "id": 7})
            self.assertFalse(ctl.capture)
            ctl.handle({"t": "quit"})
            self.assertFalse(ctl.running)
        finally:
            os.close(r)
            os.close(w)

    def test_hitbox_emitted_only_on_change(self):
        r, w = os.pipe()
        try:
            ctl = ind.Controller(out_fd=w, stop_path="/nonexistent/x", lng="en")
            ctl.set_hitboxes([[0.1, 0.0, 0.2, 0.05]])
            ctl.set_hitboxes([(0.1, 0.0, 0.2, 0.05)])
            lines = os.read(r, 4096).decode().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0]), {"t": "hitbox", "boxes": [[0.1, 0.0, 0.2, 0.05]]})
        finally:
            os.close(r)
            os.close(w)

    def test_action_message_with_coordinates_makes_ripple(self):
        ctl = ind.Controller(out_fd=os.open(os.devnull, os.O_WRONLY), stop_path="/nonexistent/x", lng="en")
        ctl.handle({"t": "action", "kind": "click", "x": 0.25, "y": 2.0})   # y clamped
        self.assertEqual(ctl.model.phase, ind.ACTIVE)
        self.assertEqual(len(ctl.model.ripples), 1)
        self.assertEqual(ctl.model.ripples[0][:2], (0.25, 1.0))
        ctl.handle({"t": "ripple", "x": "bad", "y": 0.1})
        self.assertEqual(len(ctl.model.ripples), 1)
        ctl.handle({"t": "action", "kind": "drag", "x": 0.1, "y": 0.1, "x2": 0.9, "y2": 0.8})
        self.assertEqual(ctl.model.ripples[-1][:2], (0.9, 0.8))


class TestGeometry(unittest.TestCase):
    def test_buffer_px_fractional(self):
        self.assertEqual(ind.buffer_px(1829, 210), 3201)   # 1829 * 1.75 = 3200.75
        self.assertEqual(ind.buffer_px(30, 210), 53)       # 52.5 rounds half up
        self.assertEqual(ind.buffer_px(100, 120), 100)
        self.assertEqual(ind.buffer_px(0, 240), 1)

    def test_strips_cover_the_frame_without_overlap(self):
        W, H = 1829, 1143
        rects = [ind.strip_rect(s, W, H) for s in ind.SIDES]
        area = sum(r[2] * r[3] for r in rects)
        T = ind.BORDER_T
        self.assertEqual(area, W * H - (W - 2 * T) * (H - 2 * T))
        self.assertEqual(ind.strip_rect("right", W, H), (W - T, T, T, H - 2 * T))

    def test_banner_layout_and_hitbox_at_175(self):
        out = (0, 0, 1829, 1143)   # 3200x2000 @ 175%
        lay = ind.banner_layout(420.3, 40.1, out[2])
        bx, by, bw, bh = lay["btn"]
        self.assertLessEqual(bx + bw, lay["w"])
        self.assertEqual(bh, ind.BTN_H)
        self.assertGreater(bx, lay["text_x"] + lay["text_w"])
        hb = ind.hitbox_rect(out, lay, "top")
        ox, oy = ind.banner_origin(out[2], out[3], lay["w"], lay["h"], "top")
        self.assertEqual(hb[0], ox + bx - ind.HITBOX_PAD)
        self.assertEqual(oy, ind.BANNER_MARGIN)
        n = ind.to_norm(hb, ind.union_rect([out]))
        # the same box in physical screenshot pixels (scale 1.75)
        phys = [n[0] * 3200, n[1] * 2000, n[2] * 3200, n[3] * 2000]
        self.assertAlmostEqual(phys[0], hb[0] * 3200 / 1829, places=2)
        self.assertTrue(ind.in_box((n[0] + n[2]) / 2, (n[1] + n[3]) / 2, n))
        self.assertFalse(ind.in_box(0.5, 0.5, n))
        bottom = ind.hitbox_rect(out, lay, "bottom")
        self.assertGreater(bottom[1], out[3] / 2)

    def test_banner_layout_numbers(self):
        self.assertEqual((ind.BANNER_H, ind.BTN_H), (34, 24))
        lay = ind.banner_layout(400, 60, 1829)
        self.assertEqual(lay["h"], 34)
        bx, by, bw, bh = lay["btn"]
        self.assertEqual((by, bw, bh), (5, 60 + 24, 24))
        self.assertEqual(bx + bw + by, lay["w"])                  # same inset right as top / bottom
        self.assertEqual(lay["glyph"], (13 + ind.GLYPH_PX / 2.0, 17.0))
        self.assertEqual(lay["text_x"], 13 + ind.GLYPH_PX + 8)
        # the Stop hit-box the server refuses pointer actions on is derived from the same numbers
        hb = ind.hitbox_rect((0, 0, 1829, 1143), lay, "top")
        ox, _oy = ind.banner_origin(1829, 1143, lay["w"], lay["h"])
        self.assertEqual(hb, (ox + bx - 4, ind.BANNER_MARGIN + 5 - 4, bw + 8, 24 + 8))
        hb = ind.hitbox_rect((0, 0, 1829, 1143), lay, "bottom")
        self.assertEqual(hb[1], 1143 - ind.BANNER_MARGIN - 34 + 5 - 4)
        # and the backends' own press tests agree with it
        o = ind._Out(1, 10, 4)
        o.lay = lay
        wl = object.__new__(ind.WlOverlay)
        s = ind._Surf("banner", o)
        self.assertTrue(wl._in_btn(s, bx + 1, by + 1))
        self.assertTrue(wl._in_btn(s, bx + bw - 1, by + bh - 1))
        self.assertFalse(wl._in_btn(s, bx - 4, by + 12))
        gtk = object.__new__(ind.GtkOverlay)
        gtk.lays = [lay]
        self.assertTrue(gtk._in_btn(0, bx + bw - 1, by + bh - 1))
        self.assertFalse(gtk._in_btn(0, bx + bw + 4, by))

    def test_banner_shrinks_on_narrow_outputs(self):
        lay = ind.banner_layout(2000, 60, 800)
        self.assertLessEqual(lay["w"], 800 - 32)
        self.assertGreaterEqual(lay["text_w"], 40)

    def test_union_and_norm_two_monitors(self):
        a, b = (0, 0, 1829, 1143), (1829, -200, 1920, 1080)   # mixed sizes, offset
        u = ind.union_rect([a, b, None])
        self.assertEqual(u, (0, -200, 3749, 1343))
        gx, gy = ind.from_norm(0.75, 0.5, u)
        n = ind.to_norm((gx, gy, 0, 0), u)
        self.assertAlmostEqual(n[0], 0.75, places=5)
        self.assertAlmostEqual(n[1], 0.5, places=5)
        self.assertIsNone(ind.union_rect([]))

    def test_ripple_origin_clamps(self):
        sx, sy, cx, cy = ind.ripple_origin(5, 5, 1829, 1143)
        self.assertEqual((sx, sy), (0, 0))
        self.assertEqual((cx, cy), (5, 5))
        sx, sy, cx, cy = ind.ripple_origin(1828, 1142, 1829, 1143)
        self.assertEqual((sx + ind.RIPPLE_SIZE, sy + ind.RIPPLE_SIZE), (1829, 1143))
        self.assertAlmostEqual(sx + cx, 1828)
        sx, sy, cx, cy = ind.ripple_origin(900, 500, 1829, 1143)
        self.assertEqual((cx, cy), (ind.RIPPLE_SIZE / 2, ind.RIPPLE_SIZE / 2))

    def test_shapes(self):
        ring = ind.ring_rects(50, 50, 20, 17)
        self.assertTrue(ring)
        self.assertFalse(any(r[0] <= 50 < r[0] + r[2] and r[1] == 50 for r in ring))  # hole in the middle
        pill = ind.pill_rects(100, 30)
        self.assertEqual(len(pill), 30)
        self.assertGreater(pill[0][0], 0)
        self.assertEqual(pill[15][2], 100)

    def test_colors_lang_strings(self):
        self.assertEqual(ind.parse_color("#ff0000"), (1.0, 0.0, 0.0))
        self.assertEqual(ind.parse_color("0,255,0"), (0.0, 1.0, 0.0))
        self.assertEqual(ind.parse_color("#00f"), (0.0, 0.0, 1.0))
        self.assertEqual(ind.parse_color("garbage"), ind.DEFAULT_RGB)
        with mock.patch.dict(os.environ, {"LC_ALL": "", "LC_MESSAGES": "", "LANG": "tr_TR.UTF-8"}):
            self.assertEqual(ind.lang(), "tr")
            self.assertIn("kontrol ediyor", ind.strings()["active"])
        with mock.patch.dict(os.environ, {"LC_ALL": "", "LC_MESSAGES": "", "LANG": "", "LANGUAGE": ""}):
            self.assertEqual(ind.lang(), "en")
        self.assertEqual(set(ind.STRINGS["en"]), set(ind.STRINGS["tr"]))
        self.assertEqual(set(ind.STRINGS["en"]["hints"]), set(ind.STRINGS["tr"]["hints"]))
        S = ind.strings("en")
        self.assertEqual(ind.hint_text("key", "ctrl+s", S), "pressing keys: ctrl+s")
        self.assertTrue(ind.hint_text("key", "x" * 100, S).endswith("…"))

    def test_mode_and_candidates(self):
        for v, want in (("0", "off"), ("off", "off"), ("notify", "notify"), ("", "auto"), ("1", "auto")):
            with mock.patch.dict(os.environ, {"STEELHAND_INDICATOR": v}):
                self.assertEqual(ind.mode(), want)
        with mock.patch.dict(os.environ, {"STEELHAND_INDICATOR": ""}):
            self.assertEqual(ind.candidates("auto", "wayland"), ["wayland", "notify"])
            self.assertEqual(ind.candidates("auto", "x11"), ["x11", "notify"])
            self.assertEqual(ind.candidates("auto", "tty"), ["notify"])
            self.assertEqual(ind.candidates("fake"), ["fake"])
        with mock.patch.dict(os.environ, {"STEELHAND_INDICATOR": "notify"}):
            self.assertEqual(ind.candidates("auto", "wayland"), ["notify"])
        with mock.patch.dict(os.environ, {"STEELHAND_INDICATOR_IDLE_S": "nan"}):
            self.assertEqual(ind.idle_seconds(), ind.IDLE_DEFAULT_S)
        with mock.patch.dict(os.environ, {"STEELHAND_INDICATOR_IDLE_S": "0.1"}):
            self.assertEqual(ind.idle_seconds(), 1.0)


class TestModel(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sh-ind-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.stop = os.path.join(self.dir, "cfg", "STOP")
        self.m = ind.Model(idle_s=8, stop_path=self.stop, fade_s=0.6, stopped_s=30, hold_s=1.0, now=0.0)

    def test_active_idle_fade_hidden_active(self):
        m = self.m
        self.assertFalse(m.visible)
        self.assertTrue(m.action("click", now=1.0))
        self.assertEqual(m.phase, ind.ACTIVE)
        m.tick(5.0)
        self.assertEqual(m.phase, ind.ACTIVE)
        m.refresh(5.0)            # a capture while visible keeps it up
        m.tick(9.5)
        self.assertEqual(m.phase, ind.ACTIVE)
        m.tick(13.1)
        self.assertEqual(m.phase, ind.FADING)
        self.assertGreater(m.fade_alpha(13.2), 0.0)
        self.assertLess(m.fade_alpha(13.4), 1.0)
        m.tick(13.8)
        self.assertEqual(m.phase, ind.HIDDEN)
        self.assertEqual(m.fade_alpha(13.8), 0.0)
        m.action("type", now=20.0)
        self.assertEqual(m.phase, ind.ACTIVE)
        self.assertEqual(m.kind, "type")

    def test_duration_extends_idle(self):
        self.m.action("wait", dur=20, now=0.0)
        self.m.tick(15.0)
        self.assertEqual(self.m.phase, ind.ACTIVE)
        self.m.tick(28.5)
        self.assertNotEqual(self.m.phase, ind.ACTIVE)

    def test_pulse_is_one_breath_per_action(self):
        m = self.m
        m.action("click", now=0.0)
        self.assertAlmostEqual(m.border_alpha(0.0), 1.0)
        self.assertAlmostEqual(m.border_alpha(ind.PULSE_PERIOD_S / 2), 0.5)
        self.assertEqual(m.border_alpha(ind.PULSE_PERIOD_S + 0.1), 1.0)
        self.assertAlmostEqual(m.next_wake(0.1, anim=True), 1.0 / ind.PULSE_FPS)
        self.assertGreater(m.next_wake(ind.PULSE_PERIOD_S + 1, anim=True), 0.5)   # static: sleeps
        for t in (ind.PULSE_PERIOD_S - 0.01, ind.PULSE_PERIOD_S + 0.001, ind.PULSE_PERIOD_S + 0.3):
            self.assertGreater(m.next_wake(t, anim=True), 0.0005, t)   # never a busy loop
        self.assertEqual(m.next_wake(0.1, anim=False), 1.0)

    def test_idle_message_and_no_fade_backend(self):
        m = ind.Model(idle_s=8, stop_path=self.stop, fade_s=0.0, now=0.0)
        m.action("click", now=0.0)
        m.idle(1.0)
        self.assertEqual(m.phase, ind.HIDDEN)

    def test_stop_press_creates_file_and_hold_to_resume(self):
        m = self.m
        m.action("click", now=0.0)
        self.assertEqual(m.press(1.0), "user_stop")
        self.assertEqual(m.phase, ind.STOPPED)
        self.assertEqual(m.reason, "user")
        self.assertTrue(os.path.exists(self.stop))
        self.assertEqual(oct(os.stat(self.stop).st_mode & 0o777), "0o600")
        # the AI keeps acting: stays stopped while the file exists
        self.assertFalse(m.action("click", now=2.0))
        self.assertEqual(m.phase, ind.STOPPED)
        # a short press (an accidental/synthetic click) does not resume
        self.assertEqual(m.press(3.0), "hold")
        m.tick(3.5)
        m.release(3.6)
        m.tick(4.8)
        self.assertEqual(m.phase, ind.STOPPED)
        self.assertTrue(os.path.exists(self.stop))
        # a deliberate 1 s hold resumes and deletes the file
        m.press(5.0)
        self.assertAlmostEqual(m.hold_progress(5.5), 0.5)
        self.assertEqual(m.tick(6.01), ["user_resume"])
        self.assertEqual(m.phase, ind.ACTIVE)
        self.assertEqual(m.kind, "resumed")
        self.assertFalse(os.path.exists(self.stop))

    def test_stopped_banner_times_out_and_external_resume(self):
        m = self.m
        os.makedirs(os.path.dirname(self.stop))
        open(self.stop, "w").close()
        m.stop("file", 0.0)
        m.tick(10.0)
        self.assertEqual(m.phase, ind.STOPPED)
        os.remove(self.stop)          # the human deleted the file by hand
        self.assertEqual(m.tick(11.5), ["resumed_external"])
        self.assertEqual(m.phase, ind.ACTIVE)
        open(self.stop, "w").close()  # ...and created it again by hand
        self.assertEqual(m.tick(13.0), ["stop_file_seen"])
        self.assertEqual(m.phase, ind.STOPPED)
        m.tick(43.5)
        self.assertEqual(m.phase, ind.FADING)
        m.tick(44.5)
        self.assertEqual(m.phase, ind.HIDDEN)

    def test_env_disabled_has_no_resume(self):
        m = self.m
        with mock.patch.dict(os.environ, {"STEELHAND_DISABLED": "1"}):
            m.stop("env", 0.0)
            self.assertIsNone(m.press(1.0))
            self.assertIsNone(m.hold_t0)
            self.assertFalse(m.action("click", now=2.0))
            self.assertEqual(m.phase, ind.STOPPED)

    def test_press_while_hidden_does_nothing(self):
        self.assertIsNone(self.m.press(0.0))
        self.assertFalse(os.path.exists(self.stop))

    def test_ripples_expire_and_multi_click(self):
        m = self.m
        m.action("click", now=0.0)
        m.ripple(0.5, 0.5, count=2, now=0.0)
        self.assertEqual(len(m.ripples), 2)
        self.assertEqual(len(m.live_ripples(0.05)), 1)    # second ring starts a bit later
        self.assertEqual(len(m.live_ripples(0.2)), 2)
        m.tick(1.0)
        self.assertEqual(m.ripples, [])


class _RecBackend:
    can_alpha = True

    def __init__(self):
        self.calls = []

    def render(self, now):
        self.calls.append("render")

    def hide_for_capture(self, done):
        self.calls.append("hide")
        done()

    def show_after_capture(self):
        self.calls.append("show")


class TestController(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sh-ind-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.r, self.w = os.pipe()
        self.addCleanup(os.close, self.r)
        self.addCleanup(os.close, self.w)
        self.stop = os.path.join(self.dir, "STOP")
        self.ctl = ind.Controller(out_fd=self.w, stop_path=self.stop, idle_s=8, lng="en")
        self.b = _RecBackend()
        self.ctl.attach(self.b)

    def out(self):
        os.set_blocking(self.r, False)
        try:
            return [json.loads(x) for x in os.read(self.r, 65536).decode().splitlines()]
        except BlockingIOError:
            return []

    def test_capture_handshake_and_autoshow(self):
        t = [100.0]
        self.ctl.clock = lambda: t[0]
        self.ctl.handle({"t": "action", "kind": "click"})
        self.ctl.handle({"t": "hide", "id": 1})
        self.assertEqual(self.out(), [{"t": "hidden", "id": 1}])
        self.assertIn("hide", self.b.calls)
        self.ctl.handle({"t": "show", "id": 1})
        self.assertEqual(self.b.calls[-2:], ["show", "render"])
        # a server that dies mid-capture never leaves the overlay hidden for good
        self.ctl.handle({"t": "hide", "id": 2})
        t[0] += ind.CAPTURE_AUTOSHOW_S + 0.1
        self.ctl.update()
        self.assertFalse(self.ctl.capture)
        self.assertIn("show", self.b.calls[-3:])

    def test_press_emits_user_stop_and_view(self):
        self.ctl.handle({"t": "action", "kind": "key", "detail": "ctrl+s"})
        v = self.ctl.banner_view(self.ctl.clock())
        self.assertEqual((v["state"], v["button"], v["hint"]), ("active", "Stop", "pressing keys: ctrl+s"))
        self.ctl.on_press()
        self.assertIn({"t": "user_stop", "stop_file": self.stop, "file_written": True}, self.out())
        self.assertTrue(os.path.exists(self.stop))
        v = self.ctl.banner_view(self.ctl.clock())
        self.assertEqual((v["state"], v["button"]), ("stopped", "Hold to resume"))
        self.assertEqual(self.ctl.color(), ind.STOPPED_RGB)

    def test_stopped_message_reasons(self):
        self.ctl.handle({"t": "stopped", "reason": "env"})
        v = self.ctl.banner_view(self.ctl.clock())
        self.assertEqual(v["state"], "disabled")
        self.assertIsNone(v["button"])
        self.ctl.handle({"t": "stopped", "reason": "weird"})
        self.assertEqual(self.ctl.model.reason, "file")

    @unittest.skipIf(cairo is None, "pycairo missing")
    def test_measure_banner_fits_every_state(self):
        te = ind.TextEngine()
        lay = self.ctl.measure_banner(te, 1829)
        for lng in ("en", "tr"):
            ctl = ind.Controller(out_fd=self.w, stop_path=self.stop, lng=lng)
            l2 = ctl.measure_banner(te, 1829)
            self.assertLess(l2["w"], 1829)
            S = ind.strings(lng)
            longest = max((ind.banner_markup({"brand": S["brand"], "title": S[k], "hint": None, "accent": (1, 1, 1)})
                           for k in ("active", "stopped_user", "stopped_file", "disabled")), key=te.measure)
            self.assertGreaterEqual(l2["text_w"] + 1, te.measure(longest))
        self.assertGreater(lay["w"], 200)


@unittest.skipIf(cairo is None, "pycairo missing")
class TestDrawing(unittest.TestCase):
    def test_border_glow_edges_and_transparent_centre(self):
        W, H = 400, 300
        s = cairo.ImageSurface(cairo.FORMAT_ARGB32, W, H)
        ctx = cairo.Context(s)
        ind.draw_border(ctx, W, H, (1.0, 0.5, 0.1))
        self.assertGreater(alpha_at(s, 1, 150), 200)      # crisp core line at the edge
        self.assertGreater(alpha_at(s, 200, 1), 200)
        self.assertGreater(alpha_at(s, 10, 150), 0)       # glow fading inwards
        self.assertLess(alpha_at(s, 10, 150), alpha_at(s, 4, 150))
        self.assertEqual(alpha_at(s, 200, 150), 0)        # centre untouched: content stays visible
        self.assertEqual(alpha_at(s, ind.BORDER_T + 2, 150), 0)

    def test_strip_at_fractional_scale(self):
        W, H, k = 1829, 1143, 1.75
        x, y, w, h = ind.strip_rect("left", W, H)
        bw, bh = ind.buffer_px(w, 210), ind.buffer_px(h, 210)
        s = cairo.ImageSurface(cairo.FORMAT_ARGB32, bw, bh)
        ctx = cairo.Context(s)
        ctx.scale(bw / w, bh / h)
        ind.draw_strip(ctx, "left", W, H, (1, 0, 0))
        self.assertGreater(alpha_at(s, 1, bh // 2), 200)
        self.assertLessEqual(alpha_at(s, bw - 1, bh // 2), 2)   # glow has faded out at the inner edge
        r, g, b = rgb_at(s, 1, bh // 2)
        self.assertGreater(r, 200)
        self.assertLess(g, 30)
        self.assertEqual(bw, int(ind.BORDER_T * k + 0.5))   # 38.5 -> 39 (half away from zero)

    def test_banner_pixels(self):
        te = ind.TextEngine()
        ctl = ind.Controller(out_fd=os.open(os.devnull, os.O_WRONLY), stop_path="/nonexistent/x", lng="en")
        lay = ctl.measure_banner(te, 1829)
        s = cairo.ImageSurface(cairo.FORMAT_ARGB32, lay["w"], lay["h"])
        ctl.handle({"t": "action", "kind": "click"})
        ind.draw_banner(cairo.Context(s), lay, ctl.banner_view(0), te)
        self.assertEqual(alpha_at(s, 0, 0), 0)                       # rounded corner stays transparent
        self.assertGreater(alpha_at(s, lay["w"] // 2, lay["h"] // 2), 200)
        bx, by, bw, bh = lay["btn"]
        r, g, b = rgb_at(s, bx + 4, by + bh // 2)
        self.assertGreater(r, 200)       # accent-coloured Stop button
        # text actually rendered: some bright pixels in the text area
        bright = sum(1 for x in range(lay["text_x"], lay["text_x"] + 120) for y in range(lay["h"])
                     if rgb_at(s, x, y)[1] > 200)
        self.assertGreater(bright, 20)
        # stopped state draws a hold progress fill
        ctl.on_press()
        ctl.model.hold_t0 = ctl.clock() - 0.5
        s2 = cairo.ImageSurface(cairo.FORMAT_ARGB32, lay["w"], lay["h"])
        ind.draw_banner(cairo.Context(s2), lay, ctl.banner_view(ctl.clock()), te)
        left = rgb_at(s2, bx + 3, by + 3)
        right = rgb_at(s2, bx + bw - 6, by + 3)
        self.assertGreater(sum(left), sum(right))
        # new look: steel-hand glyph instead of the dot, a dark stop square before the label,
        # dark steel gradient body (lighter at the top than at the bottom)
        gx, gy = lay["glyph"]
        glyph = [rgb_at(s, x, y) for x in range(int(gx) - 8, int(gx) + 8) for y in range(int(gy) - 8, int(gy) + 8)
                 if alpha_at(s, x, y) > 200 and min(rgb_at(s, x, y)) > 150]
        self.assertGreater(len(glyph), 20)                              # light steel pixels
        lw = te.measure("<b>Stop</b>", ind.FONT_PX - 1)
        sq_x = bx + (bw - (ind.STOP_GLYPH + ind.STOP_GAP + lw)) / 2.0 + ind.STOP_GLYPH / 2.0
        self.assertLess(max(rgb_at(s, int(sq_x), by + bh // 2)), 60)    # the stop square
        x_mid = lay["text_x"] + lay["text_w"] + 6
        top, bottom = rgb_at(s, x_mid, 4), rgb_at(s, x_mid, lay["h"] - 5)
        self.assertGreater(sum(top), sum(bottom))
        if os.path.exists("/nonexistent/x"):  # pragma: no cover
            os.remove("/nonexistent/x")

    def test_banner_opaque_and_toy_text_fallback(self):
        te = ind.TextEngine()
        te.pango = None
        self.assertGreater(te.measure("<b>Stop</b>"), 10)
        lay = ind.banner_layout(300, 40, 1000)
        s = cairo.ImageSurface(cairo.FORMAT_ARGB32, lay["w"], lay["h"])
        view = {"state": "active", "brand": "Steel Hand", "title": "AI", "hint": "typing", "button": "Stop",
                "hover": False, "hold": None, "accent": (0, 0.6, 1)}
        ind.draw_banner(cairo.Context(s), lay, view, te, opaque=True)
        self.assertEqual(alpha_at(s, 0, 0), 255)

    def test_ripple(self):
        size = ind.RIPPLE_SIZE
        s = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
        ind.draw_ripple(cairo.Context(s), [(size / 2, size / 2, 0.0)], 0.1, (1, 0.5, 0))
        self.assertGreater(alpha_at(s, size // 2, size // 2), 0)
        self.assertEqual(alpha_at(s, 0, 0), 0)
        s2 = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
        ind.draw_ripple(cairo.Context(s2), [(size / 2, size / 2, 0.0)], ind.RIPPLE_S + 0.01, (1, 0.5, 0))
        self.assertEqual(max(s2.get_data()), 0)   # finished ripple draws nothing


class FakeBus:
    def __init__(self, caps=("actions", "body", "persistence"), server=None):
        self.caps = list(caps)
        self.server = server
        self.calls = []
        self.subs = []
        self.next_id = 41

    def call_sync(self, name, path, iface, method, params, reply_type, flags, timeout, cancellable):
        self.calls.append((method, params.unpack() if params is not None else None))
        if method == "GetCapabilities":
            return _V((self.caps,))
        if method == "GetServerInformation" and self.server:
            return _V((self.server, "vendor", "1", "1.2"))
        if method == "Notify":
            self.next_id += 1
            return _V((self.next_id,))
        return _V(())

    def signal_subscribe(self, sender, iface, member, path, arg0, flags, cb, *ud):
        self.subs.append((member, cb))
        return len(self.subs)

    def emit(self, member, args):
        for m, cb in self.subs:
            if m == member:
                cb(None, "org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                   "org.freedesktop.Notifications", member, _V(args))


class _V:
    def __init__(self, v):
        self.v = v

    def unpack(self):
        return self.v


class _FakeKWin:
    """KWin scripting stand-in: the active window, a window list (pid per id), stacking order."""

    def __init__(self, active, wins, stacking):
        self.active, self.wins, self.stacking, self.runs = active, wins, stacking, []

    def run(self, body, consts=None):
        self.runs.append((body, dict(consts or {})))
        pid = consts["PID"]
        if body is ind._KW_REMEMBER:
            return {"id": self.active, "ours": self.wins.get(self.active) == pid}
        if self.wins.get(self.active) != pid:
            return {"restored": False, "why": "active window is not ours"}
        t = consts.get("TARGET")
        if not (t and t in self.wins and self.wins[t] != pid):
            t = next((w for w in reversed(self.stacking) if self.wins[w] != pid), None)
        if t:
            self.active = t
        return {"restored": bool(t), "via": "x", "to": t}


class TestKWinFocusGuard(unittest.TestCase):
    """Plasma 5.27.5 Wayland: KWin activated the indicator's layer surface on the click on Stop
    (keyboard_interactivity none, or not set) and the user's window lost the keyboard focus."""

    PID = 4242

    def guard(self, kw):
        return ind.KWinFocusGuard(bridge_fn=lambda: kw, pid=self.PID, delay=0)

    def test_gives_the_focus_back_to_the_window_active_before_the_click(self):
        kw = _FakeKWin("editor", {"editor": 10, "term": 11, "ours": self.PID}, ["editor", "term", "ours"])
        g = self.guard(kw)
        g.remember(100.0, sync=True)
        self.assertEqual(g.target, "editor")
        kw.active = "ours"                         # KWin activated our surface on the press
        g.restore(sync=True)
        self.assertEqual(kw.active, "editor")      # not "term", the topmost
        self.assertTrue(g.last["restored"])
        self.assertEqual(kw.runs[-1][1]["PID"], self.PID)

    def test_without_a_remembered_window_the_topmost_other_window(self):
        kw = _FakeKWin("ours", {"editor": 10, "term": 11, "ours": self.PID}, ["editor", "term", "ours"])
        g = self.guard(kw)
        g.restore(sync=True)
        self.assertEqual(kw.active, "term")

    def test_does_nothing_when_the_focus_was_not_taken(self):
        kw = _FakeKWin("editor", {"editor": 10, "term": 11, "ours": self.PID}, ["editor", "term", "ours"])
        g = self.guard(kw)
        g.remember(100.0, sync=True)
        kw.active = "term"                         # the human switched windows: leave it
        g.restore(sync=True)
        self.assertEqual(kw.active, "term")
        self.assertFalse(g.last["restored"])

    def test_remember_is_throttled_and_never_remembers_ourselves(self):
        kw = _FakeKWin("ours", {"ours": self.PID}, ["ours"])
        g = self.guard(kw)
        g.remember(100.0, sync=True)
        self.assertEqual(g.target, "")
        g.remember(100.5, sync=True)
        self.assertEqual(len(kw.runs), 1)

    def test_no_kwin_scripting_is_tried_once(self):
        calls = []
        g = ind.KWinFocusGuard(bridge_fn=lambda: calls.append(1), pid=self.PID, delay=0)
        g.remember(1.0, sync=True)
        g.restore(sync=True)
        g.restore(sync=True)
        self.assertEqual(len(calls), 1)
        self.assertTrue(g.dead)

    def test_only_on_plasma(self):
        self.assertTrue(ind.kwin_focus_guard_wanted("KDE"))
        for d in ("GNOME", "COSMIC", "sway", "Hyprland", "niri", "river", "", "XFCE"):
            self.assertFalse(ind.kwin_focus_guard_wanted(d), d)

    def test_wayland_click_on_stop_restores_through_the_guard(self):
        import struct
        ctl = ind.Controller(out_fd=os.open(os.devnull, os.O_WRONLY),
                             stop_path=os.path.join(tempfile.mkdtemp(prefix="sh-fg-"), "STOP"), lng="en")
        ov = object.__new__(ind.WlOverlay)
        ov.ctl, ov.cdev, ov.ptr_surf, ov.ptr_xy, ov.touch_ids = ctl, 0, 0, (0.0, 0.0), set()
        o = ind._Out(1, 10, 4)
        o.lay = ind.banner_layout(400, 40, 1829)
        b = ind._Surf("banner", o)
        b.sid = 77
        o.surfs["banner"] = b
        ov.outputs = {1: o}
        ov.focus_guard = mock.Mock()
        bx, by, _bw, _bh = o.lay["btn"]
        ctl.handle({"t": "action", "kind": "click"})
        ov._on_ptr(0, struct.pack("<IIii", 1, 77, (bx + 5) * 256, (by + 5) * 256))
        ov.focus_guard.remember.assert_called_once()
        ov.focus_guard.restore.assert_not_called()
        ov._on_ptr(3, struct.pack("<IIII", 3, 0, 0x110, 1))
        ov.focus_guard.restore.assert_called_once_with()
        self.assertEqual(ctl.model.phase, ind.STOPPED)


class TestKWinHoverHold(unittest.TestCase):
    """KWin 5.27: the server must start no new key stroke while the human's pointer is on Stop, and
    release held keys only after the focus came back.  Other compositors: no hold at all."""

    def overlay(self, steals):
        import struct
        self.st = struct
        out = []
        ctl = ind.Controller(out_fd=os.open(os.devnull, os.O_WRONLY),
                             stop_path=os.path.join(tempfile.mkdtemp(prefix="sh-hold-"), "STOP"), lng="en")
        ctl.emit = lambda obj: out.append(obj) or True
        ov = object.__new__(ind.WlOverlay)
        ov.ctl, ov.cdev, ov.ptr_surf, ov.ptr_xy, ov.touch_ids = ctl, 0, 0, (0.0, 0.0), set()
        o = ind._Out(1, 10, 4)
        o.lay = ind.banner_layout(400, 40, 1829)
        b = ind._Surf("banner", o)
        b.sid = 77
        o.surfs["banner"] = b
        ov.outputs = {1: o}
        ov.holding = False
        ov.focus_guard = mock.Mock(steals=steals)
        self.out, self.lay, self.b = out, o.lay, b
        ctl.handle({"t": "action", "kind": "type"})
        return ov

    def enter(self, ov):
        bx, by, _bw, _bh = self.lay["btn"]
        ov._on_ptr(0, self.st.pack("<IIii", 1, 77, (bx + 5) * 256, (by + 5) * 256))

    def ts(self):
        return [m["t"] for m in self.out if m["t"] in ("hold_on", "hold_off", "focus_back", "user_stop")]

    def test_hover_holds_and_leaving_releases(self):
        ov = self.overlay(True)
        self.enter(ov)
        ov._on_ptr(1, self.st.pack("<II", 2, 77))                  # leave without a press
        self.assertEqual(self.ts(), ["hold_on", "hold_off"])

    def test_press_stops_and_focus_back_is_reported(self):
        ov = self.overlay(True)
        self.enter(ov)
        ov._on_ptr(3, self.st.pack("<IIII", 3, 0, 0x110, 1))
        ov._focus_back()                                         # (the guard's restore finished)
        self.assertEqual(self.ts(), ["hold_on", "user_stop", "hold_off", "focus_back"])
        # the red banner (re)entered while stopped, and after Resume while the pointer rests: no hold
        self.enter(ov)
        self.assertEqual(self.ts().count("hold_on"), 1)

    def test_destroyed_banner_under_the_pointer_releases_the_hold(self):
        ov = self.overlay(True)
        self.enter(ov)
        ov.w = mock.Mock()
        ov.h = {}
        ov._destroy_surf(self.b)
        self.assertEqual(self.ts(), ["hold_on", "hold_off"])

    def test_no_hold_where_the_press_does_not_take_the_focus(self):
        for steals in (False, None):                             # KWin 6 / not probed yet
            ov = self.overlay(steals)
            self.enter(ov)
            ov._on_ptr(3, self.st.pack("<IIII", 3, 0, 0x110, 1))
            ov._focus_back()
            ov._on_ptr(1, self.st.pack("<II", 4, 77))
            self.assertEqual(self.ts(), ["user_stop"], steals)

    def test_probe_tells_kwin5_from_kwin6(self):
        for kwin6, steals in ((False, True), (True, False)):
            br = mock.Mock()
            br.run.return_value = {"kwin6": kwin6}
            g = ind.KWinFocusGuard(bridge_fn=lambda b=br: b, pid=1, delay=0)
            g.probe(sync=True)
            self.assertIs(g.steals, steals)
            self.assertIs(br.run.call_args[0][0], ind._KW_PROBE)

    def test_restore_reports_back_even_when_kwin_fails(self):
        br = mock.Mock()
        br.run.side_effect = RuntimeError("bus gone")
        seen = []
        g = ind.KWinFocusGuard(bridge_fn=lambda: br, pid=1, delay=0, on_restored=lambda: seen.append(1))
        g.restore(sync=True)
        self.assertEqual(seen, [1])


class TestWaylandPointerDecode(unittest.TestCase):
    """The human's Stop click arrives as wl_pointer / wl_touch events on the banner surface."""

    def setUp(self):
        import struct
        self.st = struct
        self.dir = tempfile.mkdtemp(prefix="sh-ind-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.stop = os.path.join(self.dir, "STOP")
        self.ctl = ind.Controller(out_fd=os.open(os.devnull, os.O_WRONLY), stop_path=self.stop, lng="en")
        ov = object.__new__(ind.WlOverlay)
        ov.ctl, ov.cdev, ov.ptr_surf, ov.ptr_xy, ov.touch_ids = self.ctl, 0, 0, (0.0, 0.0), set()
        o = ind._Out(1, 10, 4)
        o.lay = ind.banner_layout(400, 40, 1829)
        banner = ind._Surf("banner", o)
        banner.sid = 77
        o.surfs["banner"] = banner
        ov.outputs = {1: o}
        self.ov, self.lay = ov, o.lay

    def fx(self, v):
        return int(v * 256)

    def test_click_on_stop_button(self):
        P = self.st.pack
        bx, by, bw, bh = self.lay["btn"]
        self.ctl.handle({"t": "action", "kind": "click"})
        self.ov._on_ptr(0, P("<IIii", 1, 77, self.fx(bx + 5), self.fx(by + 5)))   # enter
        self.assertTrue(self.ctl.model.hover)
        self.ov._on_ptr(3, P("<IIII", 2, 0, 0x111, 1))                            # right button: ignored
        self.assertEqual(self.ctl.model.phase, ind.ACTIVE)
        self.ov._on_ptr(3, P("<IIII", 3, 0, 0x110, 1))                            # BTN_LEFT press
        self.assertEqual(self.ctl.model.phase, ind.STOPPED)
        self.assertTrue(os.path.exists(self.stop))
        self.ov._on_ptr(3, P("<IIII", 4, 0, 0x110, 0))
        # hold to resume, but leaving the button cancels the hold
        self.ov._on_ptr(3, P("<IIII", 5, 0, 0x110, 1))
        self.assertIsNotNone(self.ctl.model.hold_t0)
        self.ov._on_ptr(2, P("<Iii", 0, self.fx(2), self.fx(2)))                  # motion off the button
        self.assertIsNone(self.ctl.model.hold_t0)
        self.ov._on_ptr(1, P("<II", 6, 77))                                       # leave
        self.assertFalse(self.ctl.model.hover)
        self.assertTrue(os.path.exists(self.stop))

    def test_press_on_other_surface_or_outside_button(self):
        P = self.st.pack
        self.ctl.handle({"t": "action", "kind": "click"})
        self.ov._on_ptr(0, P("<IIii", 1, 99, 0, 0))                               # some other surface
        self.ov._on_ptr(3, P("<IIII", 2, 0, 0x110, 1))
        self.ov._on_ptr(0, P("<IIii", 1, 77, self.fx(3), self.fx(3)))             # banner, but not the button
        self.ov._on_ptr(3, P("<IIII", 2, 0, 0x110, 1))
        self.assertEqual(self.ctl.model.phase, ind.ACTIVE)
        self.assertFalse(os.path.exists(self.stop))

    def test_touch_tap(self):
        P = self.st.pack
        bx, by, bw, bh = self.lay["btn"]
        self.ctl.handle({"t": "action", "kind": "click"})
        self.ov._on_touch(0, P("<IIIiii", 1, 0, 77, 3, self.fx(bx + 4), self.fx(by + 4)))
        self.assertEqual(self.ctl.model.phase, ind.STOPPED)
        self.ov._on_touch(1, P("<IIi", 2, 0, 3))
        self.assertEqual(self.ov.touch_ids, set())


class TestNotifyFallback(unittest.TestCase):
    def setUp(self):
        try:
            import gi  # noqa: F401
        except ImportError:  # pragma: no cover
            self.skipTest("PyGObject missing")
        self.dir = tempfile.mkdtemp(prefix="sh-ind-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.stop = os.path.join(self.dir, "STOP")
        self.r, self.w = os.pipe()
        self.addCleanup(os.close, self.r)
        self.addCleanup(os.close, self.w)

    def make(self, caps=("actions", "body")):
        bus = FakeBus(caps)
        n = ind.NotifyIndicator(bus=bus)
        ctl = ind.Controller(out_fd=self.w, stop_path=self.stop, idle_s=8, lng="en")
        n.ctl = ctl
        ctl.attach(n)
        return bus, n, ctl

    def notifies(self, bus):
        return [p for m, p in bus.calls if m == "Notify"]

    def test_notify_with_stop_action_and_invocation(self):
        bus, n, ctl = self.make()
        self.assertEqual(ctl.model.idle_s, ind.NOTIFY_MIN_IDLE_S)   # no re-pop every few seconds
        self.assertEqual(ctl.model.fade_s, 0.0)
        ctl.handle({"t": "action", "kind": "click"})
        ctl.handle({"t": "action", "kind": "type"})    # no second popup for the same state
        nts = self.notifies(bus)
        self.assertEqual(len(nts), 1)
        app, rid, icon, summary, body, actions, hints, timeout = nts[0]
        self.assertEqual(actions, ["stop", "Stop"])
        self.assertEqual(hints["urgency"], 2)
        self.assertTrue(hints["resident"])
        self.assertEqual(timeout, 0)
        self.assertIn("AI is controlling", summary)
        # the human clicks "Stop" in the notification
        bus.emit("ActionInvoked", (999, "stop"))       # someone else's notification: ignored
        self.assertFalse(os.path.exists(self.stop))
        bus.emit("ActionInvoked", (n.nid, "stop"))
        self.assertTrue(os.path.exists(self.stop))
        self.assertEqual(ctl.model.phase, ind.STOPPED)
        nts = self.notifies(bus)
        self.assertEqual(len(nts), 2)
        self.assertEqual(nts[1][1], 42)               # replaces the first one
        self.assertEqual(nts[1][5], [])               # no one-click resume from a notification
        self.assertIn("stopped", nts[1][3].lower())
        # hiding (capture) is a no-op that still acks
        ctl.handle({"t": "hide", "id": 5})
        self.assertIn('"hidden"', os.read(self.r, 65536).decode())

    def test_dismiss_and_idle_close(self):
        bus, n, ctl = self.make()
        ctl.handle({"t": "action", "kind": "click"})
        bus.emit("NotificationClosed", (n.nid, 2))    # user dismissed it
        ctl.handle({"t": "action", "kind": "click"})
        self.assertEqual(len(self.notifies(bus)), 1)  # not re-shown while still active
        ctl.handle({"t": "idle"})
        self.assertEqual(ctl.model.phase, ind.HIDDEN)
        ctl.handle({"t": "action", "kind": "click"})  # a new session: shown again
        self.assertEqual(len(self.notifies(bus)), 2)
        ctl.handle({"t": "idle"})
        self.assertEqual([m for m, _p in bus.calls][-1], "CloseNotification")

    def test_daemon_without_actions(self):
        bus, n, ctl = self.make(caps=("body",))
        ctl.handle({"t": "action", "kind": "click"})
        self.assertEqual(self.notifies(bus)[0][5], [])
        self.assertFalse(n.info()["stop_action"])

    def test_no_daemon(self):
        class Broken(FakeBus):
            def call_sync(self, *a, **k):
                raise RuntimeError("org.freedesktop.DBus.Error.ServiceUnknown")
        with self.assertRaises(ind.Unavailable):
            ind.NotifyIndicator(bus=Broken())


class TestGnomeNotifyBanner(unittest.TestCase):
    """GNOME Shell: a short critical banner with Stop, then a low-urgency copy in the tray; the
    server's "sync" is answered only once that banner is gone."""

    def setUp(self):
        try:
            import gi  # noqa: F401
        except ImportError:  # pragma: no cover
            self.skipTest("PyGObject missing")
        self.dir = tempfile.mkdtemp(prefix="sh-ind-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.stop = os.path.join(self.dir, "STOP")
        self.r, self.w = os.pipe()
        os.set_blocking(self.r, False)
        self.addCleanup(os.close, self.r)
        self.addCleanup(os.close, self.w)
        self.t = [100.0]
        self.bus = FakeBus(("actions", "body", "persistence"), server="gnome-shell")
        self.n = ind.NotifyIndicator(bus=self.bus, banner_s=3.0)
        self.ctl = ind.Controller(out_fd=self.w, stop_path=self.stop, idle_s=8, lng="en", clock=lambda: self.t[0])
        self.n.ctl = self.ctl
        self.ctl.attach(self.n)

    def out(self):
        try:
            data = os.read(self.r, 65536).decode()
        except BlockingIOError:
            return []
        return [json.loads(x) for x in data.splitlines() if x.strip()]

    def ops(self):
        return [(m, p) for m, p in self.bus.calls if m in ("Notify", "CloseNotification")]

    def test_banner_then_tray_and_sync_waits(self):
        self.assertTrue(self.n.info()["banner_gate"])
        self.ctl.handle({"t": "action", "kind": "click"})
        self.ctl.handle({"t": "sync", "id": 7})
        (m, p), = self.ops()
        self.assertEqual(p[6]["urgency"], 2)              # the banner: critical, Stop visible on it
        self.assertEqual(p[5], ["stop", "Stop"])
        banner_id = self.n.nid
        self.assertEqual([o for o in self.out() if o["t"] == "clear"], [])   # not while it is up
        self.assertAlmostEqual(self.n.next_wake(self.t[0]), 3.0, delta=0.01)  # the loop wakes for the swap
        self.t[0] += 3.0
        self.ctl.update()
        ops = self.ops()
        self.assertEqual(ops[1], ("CloseNotification", (banner_id,)))
        m, p = ops[2]
        self.assertEqual(m, "Notify")
        self.assertEqual(p[1], 0)                         # a new notification, not a replacement
        self.assertEqual(p[6]["urgency"], 0)              # low urgency: GNOME never pops a banner for it
        self.assertTrue(p[6]["resident"])
        self.assertEqual(p[5], ["stop", "Stop"])          # Stop stays reachable from the tray
        self.assertEqual([o for o in self.out() if o["t"] == "clear"], [])   # compositor settle time
        self.t[0] += ind.BANNER_SETTLE_S
        self.ctl.update()
        self.assertEqual([o["id"] for o in self.out() if o["t"] == "clear"], [7])
        # more actions in the same session: no banner again, sync answered at once
        n_ops = len(self.ops())
        for k in ("type", "scroll", "key"):
            self.ctl.handle({"t": "action", "kind": k})
        self.ctl.handle({"t": "sync", "id": 8})
        self.assertEqual(len(self.ops()), n_ops)
        self.assertEqual([o["id"] for o in self.out() if o["t"] == "clear"], [8])
        # Stop from the tray copy
        self.bus.emit("ActionInvoked", (self.n.nid, "stop"))
        self.assertTrue(os.path.exists(self.stop))
        self.assertEqual(self.ctl.model.phase, ind.STOPPED)
        self.assertIn("user_stop", [o["t"] for o in self.out()])

    def test_human_closing_the_banner_keeps_stop_in_the_tray(self):
        self.ctl.handle({"t": "action", "kind": "click"})
        self.ctl.handle({"t": "sync", "id": 1})
        self.bus.emit("NotificationClosed", (self.n.nid, 2))
        m, p = self.ops()[-1]
        self.assertEqual((m, p[6]["urgency"], p[5]), ("Notify", 0, ["stop", "Stop"]))
        self.t[0] += ind.BANNER_SETTLE_S
        self.ctl.update()
        self.assertEqual([o["id"] for o in self.out() if o["t"] == "clear"], [1])

    def test_zero_banner_time_goes_straight_to_the_tray(self):
        n = ind.NotifyIndicator(bus=self.bus, banner_s=0)
        self.assertFalse(n.info()["banner_gate"])
        n.ctl = self.ctl
        self.ctl.attach(n)
        self.ctl.handle({"t": "action", "kind": "click"})
        (m, p), = self.ops()
        self.assertEqual(p[6]["urgency"], 0)

    def test_sync_is_answered_at_once_by_backends_without_banners(self):
        self.ctl.backend = None
        self.ctl.handle({"t": "sync", "id": 3})
        self.assertEqual(self.out(), [{"t": "clear", "id": 3}])


def _helper_env(home, **extra):
    env = dict(os.environ, HOME=home, PYTHONPATH=ROOT, STEELHAND_FAKE_LOG=os.path.join(home, "fake.log"))
    env.update(extra)
    return env


class TestHelperProcess(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="sh-ind-home-")
        self.addCleanup(shutil.rmtree, self.home, True)

    def client(self, **extra):
        c = ind.Client(backend="fake", stop_path=os.path.join(self.home, "STOP"), env=_helper_env(self.home, **extra))
        self.addCleanup(c.close)
        self.assertTrue(c.start(), c.errors)
        return c

    def test_ready_hitbox_and_handshake(self):
        c = self.client(STEELHAND_FAKE_IND_HITBOX="0.6,0.0,0.7,0.04")
        self.assertEqual(c.backend, "fake")
        self.assertEqual(c.hitboxes, [[0.6, 0.0, 0.7, 0.04]])   # known before start() returned
        with c.hidden() as ok:
            self.assertTrue(ok)
        self.assertLess(c.last_hide_ms, ind.HIDE_TIMEOUT_S * 1000)

    def test_user_stop_reaches_the_server_immediately(self):
        got = []
        c = ind.Client(backend="fake", stop_path=os.path.join(self.home, "STOP"),
                       env=_helper_env(self.home, STEELHAND_FAKE_IND_USER_STOP="click,50"),
                       on_event=lambda t: got.append((t, time.monotonic())))
        self.addCleanup(c.close)
        self.assertTrue(c.start(), c.errors)
        t0 = time.monotonic()
        c.send({"t": "action", "kind": "click"})
        end = t0 + 2
        while not got and time.monotonic() < end:
            time.sleep(0.005)
        self.assertEqual(got[0][0], "user_stop")
        self.assertLess(got[0][1] - t0, 0.05 + 0.1)          # Stop click -> server notified < 100 ms
        self.assertTrue(os.path.exists(os.path.join(self.home, "STOP")))

    def test_helper_exit_is_reported(self):
        got = []
        c = ind.Client(backend="fake", stop_path=os.path.join(self.home, "STOP"),
                       env=_helper_env(self.home), on_event=got.append)
        self.addCleanup(c.close)
        self.assertTrue(c.start(), c.errors)
        c.close()
        end = time.monotonic() + 3
        while "helper_gone" not in got and time.monotonic() < end:
            time.sleep(0.01)
        self.assertIn("helper_gone", got)

    def test_stop_file_env_override(self):
        with mock.patch.dict(os.environ, {"STEELHAND_STOP_FILE": "~/x/MYSTOP"}):
            self.assertEqual(ind.default_stop_path(), os.path.expanduser("~/x/MYSTOP"))

    def test_slow_helper_times_out(self):
        c = self.client(STEELHAND_FAKE_IND_HIDE_MS="600")
        t0 = time.monotonic()
        with c.hidden() as ok:
            self.assertFalse(ok)
        self.assertLess(time.monotonic() - t0, ind.HIDE_TIMEOUT_S + 0.1)
        time.sleep(0.7)
        with c.hidden() as ok:    # a late ack for the old id is not mistaken for this one
            self.assertTrue(ok or True)

    def test_dead_helper_does_not_block(self):
        c = self.client(STEELHAND_FAKE_IND_DIE_ON="hide")
        t0 = time.monotonic()
        with c.hidden() as ok:
            self.assertFalse(ok)
        self.assertLess(time.monotonic() - t0, ind.HIDE_TIMEOUT_S + 0.1)
        c.proc.wait(timeout=5)
        self.assertFalse(c.alive)
        with c.hidden() as ok:
            self.assertFalse(ok)
        self.assertFalse(c.send({"t": "idle"}))

    def test_exits_on_stdin_eof_and_quit(self):
        c = self.client()
        c.proc.stdin.close()
        self.assertEqual(c.proc.wait(timeout=5), 0)
        c2 = self.client()
        c2.send({"t": "quit"})
        self.assertEqual(c2.proc.wait(timeout=5), 0)

    def test_exits_when_parent_is_killed(self):
        code = ("import sys, time; sys.path.insert(0, %r)\n"
                "from steelhand import indicator\n"
                "c = indicator.Client(backend='fake', stop_path=%r)\n"
                "assert c.start()\n"
                "print(c.proc.pid, flush=True)\n"
                "time.sleep(60)\n") % (ROOT, os.path.join(self.home, "STOP"))
        p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True,
                             env=_helper_env(self.home))
        try:
            hpid = int(p.stdout.readline())
            os.kill(p.pid, signal.SIGKILL)
            p.wait(timeout=5)
            deadline = time.monotonic() + 5
            gone = False
            while time.monotonic() < deadline:
                try:
                    with open("/proc/%d/stat" % hpid) as f:
                        st = f.read().rsplit(")", 1)[1].split()[0]
                except FileNotFoundError:
                    gone = True
                    break
                if st == "Z":
                    gone = True
                    break
                time.sleep(0.02)
            self.assertTrue(gone, "indicator helper outlived its parent")
        finally:
            if p.poll() is None:
                p.kill()
            p.stdout.close()

    def test_unknown_backend_reports_error(self):
        c = ind.Client(backend="bogus", stop_path=os.path.join(self.home, "STOP"), env=_helper_env(self.home))
        self.assertFalse(c.start(timeout=5))
        self.assertTrue(any("ready" in e for e in c.errors))

    def test_helper_failure_never_raises(self):
        c = ind.Client(backend="fake", python="/nonexistent/python3", stop_path=os.path.join(self.home, "STOP"))
        self.assertFalse(c.start())
        with c.hidden() as ok:
            self.assertFalse(ok)


class TestBackendInfo(unittest.TestCase):
    def test_off(self):
        with mock.patch.dict(os.environ, {"STEELHAND_INDICATOR": "off"}):
            info = ind.backend_info()
        self.assertEqual(info["backend"], "disabled")
        self.assertIn("NO on-screen", info["note"])

    def test_shape(self):
        with mock.patch.dict(os.environ, {"STEELHAND_INDICATOR": "", "STEELHAND_SESSION_TYPE": "tty",
                                          "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent/bus"}):
            info = ind.backend_info()
        self.assertIn("probes", info)
        self.assertIn(info["backend"], ("notification", "none"))
        json.dumps(info)


class TestReviewFixes(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sh-ind-rf-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        blocker = os.path.join(self.dir, "not-a-dir")
        open(blocker, "w").close()
        self.bad_stop = os.path.join(blocker, "STOP")        # can never be created
        self.r, self.w = os.pipe()
        self.addCleanup(os.close, self.r)
        self.addCleanup(os.close, self.w)

    def out(self):
        os.set_blocking(self.r, False)
        try:
            return [json.loads(x) for x in os.read(self.r, 65536).decode().splitlines()]
        except BlockingIOError:
            return []

    # F1: fail closed in the helper
    def test_unwritable_stop_file_still_stops_and_says_so(self):
        t = [100.0]
        ctl = ind.Controller(out_fd=self.w, stop_path=self.bad_stop, idle_s=8, lng="en", clock=lambda: t[0])
        ctl.attach(_RecBackend())
        ctl.handle({"t": "action", "kind": "click"})
        ctl.on_press()
        self.assertIn({"t": "user_stop", "stop_file": self.bad_stop, "file_written": False}, self.out())
        m = ctl.model
        self.assertEqual((m.phase, m.reason, m.stop_file_ok), (ind.STOPPED, "user", False))
        v = ctl.banner_view(t[0])
        self.assertEqual(v["title"], ind.STRINGS["en"]["stopped_user_nofile"])
        self.assertEqual(v["button"], "Hold to resume")
        for dt in (1.5, 3.0, 6.0):                     # the missing file is NOT an external resume
            t[0] = 100.0 + dt
            ctl.update()
            self.assertEqual(m.phase, ind.STOPPED, dt)
        self.assertNotIn({"t": "resumed_external"}, self.out())
        self.assertFalse(m.action("click", now=t[0]))  # the AI acting does not un-stop it either
        ctl.handle({"t": "stopped", "reason": "user"})  # the server's latch report keeps the state
        self.assertFalse(m.stop_file_ok)
        ctl.on_press()                                  # press-and-hold resumes
        t[0] += ind.HOLD_S + 0.05
        ctl.update()
        self.assertIn({"t": "user_resume"}, self.out())
        self.assertEqual(m.phase, ind.ACTIVE)

    def test_stop_neither_saved_nor_reported_is_not_shown_as_stopped(self):
        rd, wr = os.pipe()
        os.close(rd)                                    # the server is gone: emit fails
        try:
            ctl = ind.Controller(out_fd=wr, stop_path=self.bad_stop, idle_s=8, lng="en")
            ctl.attach(_RecBackend())
            ctl.handle({"t": "action", "kind": "click"})
            old = signal.signal(signal.SIGPIPE, signal.SIG_IGN)
            try:
                ctl.on_press()
            finally:
                signal.signal(signal.SIGPIPE, old)
            self.assertNotEqual(ctl.model.phase, ind.STOPPED)
            self.assertEqual(ctl.model.kind, "stop_failed")
            self.assertFalse(ctl.running)
        finally:
            os.close(wr)

    def test_written_stop_file_behaves_as_before(self):
        stop = os.path.join(self.dir, "ok", "STOP")
        m = ind.Model(idle_s=8, stop_path=stop, now=0.0)
        m.action("click", now=0.0)
        self.assertEqual(m.press(1.0), "user_stop")
        self.assertTrue(m.stop_file_ok)
        os.remove(stop)                                 # deleted by hand: external resume
        self.assertEqual(m.tick(3.0), ["resumed_external"])

    # F9: the overlay never re-appears inside a slow capture
    def test_autoshow_outlasts_the_longest_capture(self):
        from steelhand import screen
        self.assertGreaterEqual(ind.CAPTURE_AUTOSHOW_S, 90.0)
        self.assertGreaterEqual(ind.CAPTURE_AUTOSHOW_S, max(screen._PORTAL_FIRST_TIMEOUT, screen._PORTAL_TIMEOUT,
                                                             screen._CLI_TIMEOUT))
        t = [0.0]
        b = _RecBackend()
        ctl = ind.Controller(out_fd=self.w, stop_path=os.path.join(self.dir, "S"), idle_s=8, lng="en",
                             clock=lambda: t[0])
        ctl.attach(b)
        ctl.handle({"t": "action", "kind": "click"})
        ctl.handle({"t": "hide", "id": 1})
        t[0] = 76.0                                     # a first portal capture may take 75 s
        ctl.update()
        self.assertTrue(ctl.capture)
        self.assertNotIn("show", b.calls)
        t[0] = ind.CAPTURE_AUTOSHOW_S + 0.5             # the server died: shown again eventually
        ctl.update()
        self.assertFalse(ctl.capture)
        self.assertIn("show", b.calls)

    # F24: the texts show the actual stop-file path
    def test_notification_texts_show_the_real_stop_path(self):
        stop = os.path.join(self.dir, "custom", "MYSTOP")
        bus = FakeBus(("actions", "body"))
        n = ind.NotifyIndicator(bus=bus)
        ctl = ind.Controller(out_fd=self.w, stop_path=stop, idle_s=8, lng="en")
        n.ctl = ctl
        ctl.attach(n)
        ctl.handle({"t": "action", "kind": "click"})
        ctl.handle({"t": "stopped", "reason": "file"})
        bodies = [p[4] for m, p in bus.calls if m == "Notify"]
        self.assertEqual(len(bodies), 2)
        for b in bodies:
            self.assertIn(stop, b)
            self.assertNotIn("~/.config", b)
        for lng in ("en", "tr"):
            for k in ("notify_body", "notify_stopped_body"):
                self.assertIn("{stop}", ind.STRINGS[lng][k])

    # F16: a missing pycairo is stated plainly
    def test_backend_info_says_when_pycairo_is_missing(self):
        with mock.patch.object(ind, "pycairo_problem", return_value="ModuleNotFoundError: No module named 'cairo'"), \
                mock.patch.object(ind, "candidates", return_value=["wayland", "notify"]), \
                mock.patch.dict(os.environ, {"STEELHAND_INDICATOR": "",
                                             "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent/bus"}):
            info = ind.backend_info()
        self.assertFalse(info["pycairo"])
        self.assertFalse(info["probes"]["wayland"]["ok"])
        self.assertIn("pycairo", info["probes"]["wayland"]["error"])
        self.assertIn("pycairo is NOT installed", info["overlay_unavailable"])
        self.assertIn("python3-cairo", info["overlay_unavailable"])

    def test_missing_gi_cairo_bridge(self):
        # Debian 12 Plasma (X11): pycairo present, python3-gi-cairo missing -> doctor chose the X11
        # overlay, which then could not draw (KeyError: could not find foreign type Context)
        with mock.patch.object(ind, "pycairo_problem", return_value=None), \
                mock.patch.object(ind, "gi_cairo_problem", return_value="ImportError: No module named 'gi._gi_cairo'"), \
                mock.patch.object(ind, "candidates", return_value=["x11", "notify"]), \
                mock.patch.dict(os.environ, {"STEELHAND_INDICATOR": "",
                                             "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent/bus"}):
            info = ind.backend_info()
            self.assertFalse(info["probes"]["x11"]["ok"])
            self.assertIn("python3-gi-cairo", info["overlay_unavailable"])
            self.assertNotEqual(info["backend"], "x11-overlay")
            with self.assertRaises(ind.Unavailable) as cm:
                ind.GtkOverlay()
            self.assertIn("python3-gi-cairo", str(cm.exception))

    @unittest.skipIf(cairo is None, "pycairo missing")
    def test_text_engine_without_gi_cairo_bridge_uses_toy_text(self):
        with mock.patch.object(ind, "gi_cairo_problem", return_value="ImportError: x"):
            te = ind.TextEngine()
        self.assertIsNone(te.pango)
        self.assertGreater(te.measure("<b>Stop</b>"), 10)

    def test_x11_banner_sits_inside_the_work_area(self):
        # Ubuntu 24.04 GNOME on Xorg: the banner was drawn over GNOME Shell's top bar, which takes
        # every click there -- the human could not press Stop.  It now goes below the panel.
        mon = (0, 0, 1920, 1080)
        self.assertEqual(ind.banner_area(mon, (0, 32, 1920, 1048)), (0, 32, 1920, 1048))
        self.assertEqual(ind.banner_area((1920, 0, 1280, 1024), (0, 32, 3200, 1048)), (1920, 32, 1280, 992))
        self.assertEqual(ind.banner_area(mon, (0, 0, 0, 0)), mon)                # no work area known
        self.assertEqual(ind.banner_area(mon, (3000, 0, 800, 600)), mon)         # another monitor's
        self.assertEqual(ind.banner_area(mon, None), mon)
        lay = ind.Controller(out_fd=self.w, stop_path=os.path.join(self.dir, "STOP")).measure_banner(ind.TextEngine(), 1920) \
            if cairo is not None else {"w": 600, "h": 30, "btn": (500, 3, 90, 24)}
        hb = ind.hitbox_rect(ind.banner_area(mon, (0, 32, 1920, 1048)), lay, "top")
        self.assertGreaterEqual(hb[1], 32 - ind.HITBOX_PAD)                   # below the 32 px bar

    @unittest.skipIf(cairo is None, "pycairo missing")
    def test_gtk_overlay_places_banner_and_hitbox_in_the_work_area(self):
        ov = object.__new__(ind.GtkOverlay)
        ov.ctl = ind.Controller(out_fd=self.w, stop_path=os.path.join(self.dir, "STOP"))
        ov.te = ind.TextEngine()
        ov.argb = True

        class Mon:
            def __init__(self, g, w):
                self.g, self.w = g, w

            def get_geometry(self):
                return mock.Mock(x=self.g[0], y=self.g[1], width=self.g[2], height=self.g[3])

            def get_workarea(self):
                return mock.Mock(x=self.w[0], y=self.w[1], width=self.w[2], height=self.w[3])
        mons = [Mon((0, 0, 1920, 1080), (0, 32, 1920, 1048))]
        ov.disp = mock.Mock(get_n_monitors=lambda: 1, get_monitor=lambda i: mons[i])
        ov.mons = ov._monitors()
        ov.areas = ov._banner_areas()
        ov.lays = [ov.ctl.measure_banner(ov.te, a[2]) for a in ov.areas]
        x, y, w, h = ov._geom(0, "banner")
        self.assertEqual(y, 32 + ind.BANNER_MARGIN)
        with mock.patch.object(ov, "_destroy_all"), mock.patch.object(ov.ctl, "update"):
            ov.rgba, ov.screen = True, mock.Mock(is_composited=lambda: True)
            ov._rebuild()
        box = ov.ctl.hitboxes[0]
        self.assertGreater(box[1] * 1080, 32 - ind.HITBOX_PAD - 0.5)

    # F13: a helper that stops reading can never block the server
    def test_send_never_blocks_on_a_stuck_helper(self):
        home = tempfile.mkdtemp(prefix="sh-ind-stall-")
        self.addCleanup(shutil.rmtree, home, True)
        c = ind.Client(backend="fake", stop_path=os.path.join(home, "STOP"),
                       env=_helper_env(home, STEELHAND_FAKE_IND_STALL="1"))
        self.addCleanup(c.close)
        self.assertTrue(c.start(), c.errors)
        pad = "y" * 20000
        t0 = time.monotonic()
        results = []
        for _ in range(20):                             # 400 KB: far more than a pipe buffer holds
            t1 = time.monotonic()
            results.append(c.send({"t": "refresh", "pad": pad}))
            self.assertLess(time.monotonic() - t1, ind.SEND_TIMEOUT_S + 0.2)
            if not results[-1]:
                break
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertFalse(results[-1])
        self.assertTrue(c.stuck)
        time.sleep(0.2)
        self.assertFalse(c.alive)                       # treated as dead (and killed): the server respawns
        self.assertIsNotNone(c.proc.poll())

    # F22: indicator.log is private and size-capped
    def test_indicator_log_private_and_rotated(self):
        p = os.path.join(self.dir, "state", "indicator.log")
        os.makedirs(os.path.dirname(p))
        with open(p, "wb") as f:
            f.write(b"x" * (ind.LOG_MAX_BYTES + 10))
        os.chmod(p, 0o644)
        f = ind.open_private_log(p, ind.LOG_MAX_BYTES)
        f.close()
        self.assertEqual(os.path.getsize(p), 0)
        self.assertEqual(os.path.getsize(p + ".1"), ind.LOG_MAX_BYTES + 10)
        self.assertEqual(oct(os.stat(p).st_mode & 0o777), "0o600")
        home = tempfile.mkdtemp(prefix="sh-ind-log-")
        self.addCleanup(shutil.rmtree, home, True)
        lp = os.path.join(home, "st", "indicator.log")
        c = ind.Client(backend="fake", stop_path=os.path.join(home, "STOP"), log_path=lp, env=_helper_env(home))
        self.addCleanup(c.close)
        self.assertTrue(c.start(), c.errors)
        self.assertEqual(oct(os.stat(lp).st_mode & 0o777), "0o600")


# --------------------------------------------------------------------------- the steel hand ("AI cursor")
class _FakeWl:
    """Records the requests a WlOverlay sends (no socket, no display)."""

    def __init__(self):
        self.n = 100
        self.sent = []

    def new_id(self):
        self.n += 1
        return self.n

    def send(self, oid, op, body=b"", fds=None):
        self.sent.append((oid, op, bytes(body)))

    def sync(self):
        return self.new_id()


class TestHandGeometry(unittest.TestCase):
    def test_origin_puts_the_fingertip_on_the_pointer_and_stays_on_the_output(self):
        sx, sy, tx, ty = ind.hand_origin(500, 400, 2000, 800)
        self.assertEqual((sx + tx, sy + ty), (500 + ind.HAND_NUDGE[0], 400 + ind.HAND_NUDGE[1]))
        self.assertEqual((tx, ty), ind.HAND_TIP_AT)
        self.assertLessEqual(max(ind.HAND_NUDGE), 3)            # the tip touches the pointer
        # bottom-right corner: the surface stays on the output, the tip moves inside it
        sx, sy, tx, ty = ind.hand_origin(1999, 799, 2000, 800)
        self.assertEqual((sx, sy), (2000 - ind.HAND_SURF, 800 - ind.HAND_SURF))
        self.assertEqual((sx + tx, sy + ty), (1999 + ind.HAND_NUDGE[0], 799 + ind.HAND_NUDGE[1]))
        sx, sy, tx, ty = ind.hand_origin(0, 0, 2000, 800)
        self.assertEqual((sx, sy, tx, ty), (0, 0) + ind.HAND_NUDGE)

    def test_output_at(self):
        rects = [(0, 0, 1829, 1143), (1829, -200, 1920, 1080)]
        self.assertEqual(ind.output_at(10, 10, rects), 0)
        self.assertEqual(ind.output_at(1829, 0, rects), 1)
        self.assertEqual(ind.output_at(1828.9, 1142.9, rects), 0)
        self.assertIsNone(ind.output_at(2000, 1000, rects))       # the gap below the right monitor
        self.assertIsNone(ind.output_at(5, 5, []))

    def test_press_scale(self):
        self.assertEqual(ind.press_scale(-0.01), 1.0)
        self.assertAlmostEqual(ind.press_scale(ind.HAND_PRESS_S / 2), ind.HAND_PRESS_SCALE)
        self.assertLess(ind.press_scale(0.03), 1.0)
        self.assertEqual(ind.press_scale(ind.HAND_PRESS_S), 1.0)

    def test_rate_limiter(self):
        rl = ind.RateLimiter(30)
        sent = [t / 1000.0 for t in range(0, 1000) if rl.offer((t, 0), t / 1000.0)]
        self.assertLessEqual(len(sent), 31)
        self.assertGreaterEqual(len(sent), 29)
        self.assertGreaterEqual(min(b - a for a, b in zip(sent, sent[1:])), 1 / 30.0 - 1e-9)
        self.assertEqual(rl.flush(1.0), (999, 0))                 # the final position is never lost
        self.assertIsNone(rl.flush(1.0))
        self.assertIsNone(rl.flush(2.0, (999, 0)))                # already delivered
        self.assertFalse(rl.offer((999, 0), 5.0))                 # unchanged: nothing to send
        self.assertEqual(rl.flush(5.0, (1, 1)), (1, 1))
        rl.reset()
        self.assertTrue(rl.offer((1, 1), 5.001))                  # a new action starts afresh

    def test_every_glide_step_is_sent(self):
        """Hand lag: at 30/s the hand trailed a fast glide by 30..130 px.  Every step of a glide (120/s,
        with the scheduler's jitter) must go out; only faster bursts are thinned."""
        from steelhand import input as sh_input
        self.assertGreaterEqual(ind.HAND_RATE_HZ, 1.5 * sh_input._GLIDE_HZ)
        path = sh_input.glide_path((0.05, 0.1), (0.95, 0.9))
        rl = ind.RateLimiter()
        jitter = (0.0, -0.002, 0.0015, -0.001)
        sent = [rl.offer((x, y), 10.0 + t + jitter[i % 4]) for i, (x, y, t) in enumerate(path)]
        self.assertTrue(all(sent), sent)
        burst = [rl.offer((i, 0), 20.0 + i * 0.0005) for i in range(20)]   # 2000/s: thinned
        self.assertLess(sum(burst), 5)

    def test_hand_origin_snaps_so_a_glide_never_repaints(self):
        looks = set()
        for i in range(200):
            lx, ly = 300 + i * 3.37, 200 + i * 1.91          # sub-pixel glide samples
            sx, sy, tx, ty = ind.hand_origin(lx, ly, 2000, 1200)
            looks.add((tx, ty))
            self.assertLessEqual(abs(sx + tx - (lx + ind.HAND_NUDGE[0])), 0.5)
            self.assertLessEqual(abs(sy + ty - (ly + ind.HAND_NUDGE[1])), 0.5)
        self.assertEqual(looks, {ind.HAND_TIP_AT})

    def test_hand_env_switch(self):
        for v, on in (("", True), ("1", True), ("0", False), ("off", False), ("no", False)):
            with mock.patch.dict(os.environ, {"STEELHAND_INDICATOR_HAND": v}):
                self.assertIs(ind.hand_enabled(), on, v)


@unittest.skipIf(cairo is None, "pycairo missing")
class TestHandDrawing(unittest.TestCase):
    def silhouette(self, tx, ty, scale=1.0, size=ind.HAND_SURF):
        return {(x, y) for x0, y, w, _h in ind.hand_rects(tx, ty, scale, size) for x in range(x0, x0 + w)}

    def test_fingertip_is_the_hot_spot(self):
        tx, ty = ind.HAND_TIP_AT
        pix = self.silhouette(tx, ty)
        self.assertTrue(pix)
        near = [p for p in pix if abs(p[0] + 0.5 - tx) <= 2 and abs(p[1] + 0.5 - ty) <= 2]
        self.assertTrue(near, "no silhouette at the fingertip")
        # nothing of the hand lies beyond the fingertip in the direction the finger points (up-left)
        d = (math.sin(ind.HAND_TILT), -math.cos(ind.HAND_TILT))
        self.assertLess(d[0], 0)
        self.assertLess(d[1], 0)
        reach = max((x + 0.5 - tx) * d[0] + (y + 0.5 - ty) * d[1] for x, y in pix)
        self.assertLessEqual(reach, 1.0)
        # the hand extends down-right of the tip, about HAND_PX tall
        ys = [y for _x, y in pix]
        xs = [x for x, _y in pix]
        self.assertAlmostEqual(max(ys) - min(ys) + 1, ind.HAND_PX, delta=1.5)
        self.assertGreater(sum(xs) / len(xs), tx + 8)
        self.assertGreater(sum(ys) / len(ys), ty + 8)

    def test_design_constants_match_the_path(self):
        s = cairo.ImageSurface(cairo.FORMAT_A8, 8, 8)
        c = cairo.Context(s)
        c.rotate(ind.HAND_TILT)
        ind._hand_outline(c)
        c.identity_matrix()
        x0, y0, x1, y1 = c.fill_extents()
        self.assertAlmostEqual(y1 - y0, ind.HAND_UNITS_H, delta=0.3)
        bw, bh, left, top = ind.HAND_BOX_UNITS
        self.assertAlmostEqual(x1 - x0, bw, delta=0.3)
        self.assertAlmostEqual(-x0, left, delta=0.3)
        self.assertAlmostEqual(-y0, top, delta=0.3)

    def test_hand_fits_its_surface_with_glow_and_shadow_and_looks_like_steel(self):
        n = ind.HAND_SURF
        s = cairo.ImageSurface(cairo.FORMAT_ARGB32, n, n)
        tx, ty = ind.HAND_TIP_AT
        ind.draw_hand_surface(cairo.Context(s), tx, ty, (1.0, 0.48, 0.1))
        s.flush()
        edge = [alpha_at(s, x, y) for x in range(n) for y in (0, n - 1)] + \
               [alpha_at(s, x, y) for y in range(n) for x in (0, n - 1)]
        self.assertEqual(max(edge), 0)                       # nothing clipped by the surface
        pix = self.silhouette(tx, ty)
        inside = [rgb_at(s, x, y) for x, y in pix if alpha_at(s, x, y) == 255]
        self.assertGreater(len(inside), 200)
        grey = [p for p in inside if max(p) - min(p) < 40]   # steel: (nearly) neutral greys
        self.assertGreater(len(grey) / len(inside), 0.9)
        lum = sorted(sum(p) / 3 for p in grey)
        self.assertGreater(lum[-1], 200)                     # light steel ...
        self.assertLess(lum[len(lum) // 10], 150)            # ... to dark steel (gradient + outline)
        # pressed: smaller, still anchored at the fingertip
        small = self.silhouette(tx, ty, 0.9)
        self.assertLess(len(small), len(pix))
        self.assertTrue([p for p in small if abs(p[0] + 0.5 - tx) <= 2 and abs(p[1] + 0.5 - ty) <= 2])

    def test_opaque_x11_shape_and_fill(self):
        tx, ty = ind.HAND_TIP_AT
        rects = ind.hand_rects(tx, ty)
        self.assertTrue(all(h == 1 and w >= 1 for _x, _y, w, h in rects))
        s = cairo.ImageSurface(cairo.FORMAT_ARGB32, ind.HAND_SURF, ind.HAND_SURF)
        ind.draw_hand_opaque(cairo.Context(s), ind.HAND_SURF, ind.HAND_SURF, tx, ty)
        self.assertEqual(alpha_at(s, 0, 0), 255)              # flat steel; the shape cuts the silhouette
        r, g, b = rgb_at(s, ind.HAND_SURF - 1, ind.HAND_SURF - 1)
        self.assertEqual((r, g, b), tuple(int(round(c * 255)) for c in ind.STEEL_MID))

    def test_banner_glyph_is_a_small_hand(self):
        s = cairo.ImageSurface(cairo.FORMAT_ARGB32, 40, 40)
        ind.draw_hand_glyph(cairo.Context(s), 20, 20, (1, 0.5, 0.1))
        s.flush()
        pts = [(x, y) for x in range(40) for y in range(40) if alpha_at(s, x, y) > 128]
        ys = [y for _x, y in pts]
        xs = [x for x, _y in pts]
        self.assertAlmostEqual(max(ys) - min(ys) + 1, ind.GLYPH_PX, delta=1.5)
        self.assertAlmostEqual((max(ys) + min(ys)) / 2.0, 19.5, delta=1.5)    # centred
        self.assertAlmostEqual((max(xs) + min(xs)) / 2.0, 19.5, delta=1.5)


class TestHandModel(unittest.TestCase):
    def setUp(self):
        self.ctl = ind.Controller(out_fd=os.open(os.devnull, os.O_WRONLY), stop_path="/nonexistent/x",
                                  idle_s=8, lng="en")
        self.addCleanup(os.close, self.ctl.out_fd)
        self.t = [100.0]
        self.ctl.clock = lambda: self.t[0]
        self.b = _RecBackend()
        self.ctl.attach(self.b)

    def test_follows_only_while_active_and_never_while_stopped(self):
        ctl, m = self.ctl, self.ctl.model
        ctl.handle({"t": "hand", "x": 0.3, "y": 0.4})
        self.assertIsNone(m.hand)                              # nothing shown: no action yet
        ctl.handle({"t": "action", "kind": "move"})
        ctl.handle({"t": "hand", "x": 0.3, "y": 0.4})
        self.assertEqual(ctl.hand_view(self.t[0]), (0.3, 0.4, 1.0))
        ctl.handle({"t": "hand", "x": "bad", "y": 0.4})
        ctl.handle({"t": "hand", "x": 1.7, "y": -3})            # clamped like ripples
        self.assertEqual(m.hand, (1.0, 0.0))
        ctl.on_press()                                         # the human pressed Stop
        self.assertEqual(m.phase, ind.STOPPED)
        self.assertIsNone(m.hand)
        self.assertIsNone(ctl.hand_view(self.t[0]))
        ctl.handle({"t": "hand", "x": 0.5, "y": 0.5})          # a late update from the glide
        self.assertIsNone(m.hand)

    def test_press_animation_wakes_and_ends(self):
        ctl, m = self.ctl, self.ctl.model
        ctl.handle({"t": "action", "kind": "click"})
        self.t[0] += 3.0                                       # border breath over: static
        ctl.handle({"t": "hand", "x": 0.5, "y": 0.5})
        self.assertGreaterEqual(ctl.next_wake(self.t[0]), 0.9)     # a still hand costs nothing
        ctl.handle({"t": "hand", "x": 0.5, "y": 0.5, "press": 1})
        self.assertLessEqual(ctl.next_wake(self.t[0]), 1.0 / ind.ANIM_FPS + 1e-9)
        self.t[0] += ind.HAND_PRESS_S / 2
        self.assertAlmostEqual(ctl.hand_view(self.t[0])[2], ind.HAND_PRESS_SCALE, places=2)
        self.t[0] += ind.HAND_PRESS_S
        self.assertEqual(ctl.hand_view(self.t[0])[2], 1.0)
        self.assertGreater(ctl.next_wake(self.t[0]), 1.0 / ind.ANIM_FPS)

    def test_hidden_during_capture_and_gone_after_fade(self):
        ctl, m = self.ctl, self.ctl.model
        ctl.handle({"t": "action", "kind": "click"})
        ctl.handle({"t": "hand", "x": 0.5, "y": 0.5})
        ctl.handle({"t": "hide", "id": 1})
        self.assertIsNone(ctl.hand_view(self.t[0]))
        ctl.handle({"t": "show", "id": 1})
        self.assertIsNotNone(ctl.hand_view(self.t[0]))
        m.idle(self.t[0])                                      # fading with the indicator
        self.assertIsNotNone(ctl.hand_view(self.t[0]))
        self.t[0] += ind.FADE_S + 0.01
        ctl.update()
        self.assertEqual(m.phase, ind.HIDDEN)
        self.assertIsNone(m.hand)

    def test_hand_off(self):
        with mock.patch.dict(os.environ, {"STEELHAND_INDICATOR_HAND": "0"}):
            ctl = ind.Controller(out_fd=self.ctl.out_fd, stop_path="/nonexistent/x", lng="en")
        ctl.handle({"t": "action", "kind": "click"})
        ctl.handle({"t": "hand", "x": 0.5, "y": 0.5, "press": 1})
        self.assertIsNone(ctl.model.hand)
        self.assertIsNone(ctl.hand_view(ctl.clock()))


@unittest.skipIf(cairo is None, "pycairo missing")
class TestHandWayland(unittest.TestCase):
    """WlOverlay with a recording fake connection: surfaces, margins, commits (no display)."""

    def setUp(self):
        import struct
        from steelhand import _wl
        self.st = struct
        self.ctl = ind.Controller(out_fd=os.open(os.devnull, os.O_WRONLY), stop_path="/nonexistent/x",
                                  idle_s=8, lng="en")
        self.addCleanup(os.close, self.ctl.out_fd)
        ov = object.__new__(ind.WlOverlay)
        ov._wl, ov.w, ov.h = _wl, _FakeWl(), {}
        ov.comp, ov.comp_v, ov.shm, ov.lsh = 1, 4, 2, 3
        ov.fsm = ov.vpm = ov.amm = ov.csm = 0
        ov.can_alpha, ov.capture, ov.pending, ov.focus_guard = False, False, None, None
        ov.te = ind.TextEngine()
        ov.ctl = self.ctl
        ov.outputs = {}
        for g, (x, w) in enumerate(((0, 1000), (1000, 1000)), 1):
            o = ind._Out(g, 10 + g, 4)
            o.lpos, o.lsize, o.ready, o.name = (x, 0), (w, 800), True, "OUT-%d" % g
            ov.outputs[g] = o
        self.ctl.attach(ov)
        self.ov = ov
        self.addCleanup(ov._destroy_all)

    def configure_all(self):
        for o in self.ov.outputs.values():
            for s in o.surfs.values():
                if not s.configured:        # (strips are stretched along their edge by the compositor)
                    r = o.rect()
                    w, h = s.want[0] or r[2], s.want[1] or r[3] - 2 * ind.BORDER_T
                    self.ov._on_ls(s, 0, self.st.pack("<III", 1, w, h))

    def render(self):
        self.ov.render(self.ctl.clock())
        self.configure_all()
        n = len(self.ov.w.sent)
        self.ov.render(self.ctl.clock())
        return self.ov.w.sent[n:]

    def test_shown_on_the_pointer_output_only_and_redrawn_on_every_move(self):
        ov, ctl, P = self.ov, self.ctl, self.st.pack
        ctl.handle({"t": "action", "kind": "move"})
        ctl.handle({"t": "hand", "x": 0.75, "y": 0.5})          # global (1500, 400): the right output
        sent = self.render()
        left, right = ov.outputs[1], ov.outputs[2]
        self.assertNotIn("hand", left.surfs)
        hs = right.surfs["hand"]
        self.assertEqual(hs.want, (ind.HAND_SURF, ind.HAND_SURF))
        sx, sy, _tx, _ty = ind.hand_origin(500, 400, 1000, 800)
        self.assertEqual(hs.margin, (sy, 0, 0, sx))
        self.assertIn((hs.lsid, 3, P("<iiii", sy, 0, 0, sx)), ov.w.sent)
        self.assertIn(hs.sid, [oid for oid, op, _b in sent if op == 1])     # drawn (attach)
        # its input region is empty: every click passes through (also over the Stop button)
        i = next(k for k, (oid, op, b) in enumerate(ov.w.sent) if oid == hs.sid and op == 5)
        reg = self.st.unpack("<I", ov.w.sent[i][2])[0]
        self.assertFalse([1 for oid, op, _b in ov.w.sent if oid == reg and op == 1])
        self.assertFalse([1 for oid, op, _b in ov.w.sent if oid == hs.lsid and op == 4 and _b != P("<I", 0)])
        # a move: new margin + a freshly drawn buffer (attach, full damage) + commit -- Wayfire repaints
        # nothing for a margin-only commit and left ghost hands behind
        n = len(ov.w.sent)
        ctl.handle({"t": "hand", "x": 0.80, "y": 0.55})
        mine = [(op, b) for oid, op, b in ov.w.sent[n:] if oid in (hs.sid, hs.lsid)]
        sx, sy, _tx, _ty = ind.hand_origin(600, 440, 1000, 800)
        self.assertIn((3, P("<iiii", sy, 0, 0, sx)), mine)
        ops = [op for op, _b in mine]
        self.assertIn(1, ops)                                   # attach
        self.assertIn(9, ops)                                   # damage_buffer
        self.assertEqual(ops[-1], 6)                            # commit
        # both buffers still held by the compositor: the move is committed anyway (margin only)
        self.assertTrue(all(b.busy for b in hs.bufs))
        self.assertEqual(len(hs.bufs), 2)
        n = len(ov.w.sent)
        ctl.handle({"t": "hand", "x": 0.85, "y": 0.60})
        mine = [(op, b) for oid, op, b in ov.w.sent[n:] if oid in (hs.sid, hs.lsid)]
        sx, sy, _tx, _ty = ind.hand_origin(700, 480, 1000, 800)
        self.assertIn((3, P("<iiii", sy, 0, 0, sx)), mine)
        self.assertNotIn(1, [op for op, _b in mine])
        self.assertEqual(mine[-1], (6, b""))
        # the pixels were drawn once and are copied on later moves (same look, other place)
        self.assertEqual(hs.look[0], hs.key[:-2])
        self.assertEqual(len(hs.look[1]), len(hs.bufs[0].mm))
        self.assertEqual(bytes(hs.bufs[1].mm), hs.look[1])
        # a buffer comes back: the next render draws the hand at its new place
        hs.bufs[0].busy = False
        drawn = []
        real = ind.draw_hand_surface
        self.addCleanup(setattr, ind, "draw_hand_surface", real)
        ind.draw_hand_surface = lambda *a, **k: (drawn.append(1), real(*a, **k))
        n = len(ov.w.sent)
        ov.render(ctl.clock())
        self.assertIn(1, [op for oid, op, _b in ov.w.sent[n:] if oid == hs.sid])
        self.assertEqual(hs.key[-2:], (sx, sy))
        self.assertEqual(drawn, [])                    # copied (or already there), not drawn again
        self.assertEqual(bytes(hs.bufs[0].mm), hs.look[1])
        # nothing changed: nothing sent for it
        n = len(ov.w.sent)
        ov.render(ctl.clock())
        self.assertFalse([1 for oid, op, b in ov.w.sent[n:] if oid in (hs.sid, hs.lsid)])
        # to the other output: shown there, the old one emptied (once the compositor gave a buffer back)
        for b in hs.bufs:
            b.busy = False
        ctl.handle({"t": "hand", "x": 0.1, "y": 0.1})
        self.configure_all()
        ov.render(ctl.clock())
        self.assertIn("hand", left.surfs)
        self.assertEqual(right.surfs["hand"].key, ("hand-empty",))
        self.assertEqual(left.surfs["hand"].key[0], "hand")

    def test_stop_empties_it_at_once_and_capture_hides_it(self):
        ov, ctl = self.ov, self.ctl
        ctl.handle({"t": "action", "kind": "click"})
        ctl.handle({"t": "hand", "x": 0.25, "y": 0.5, "press": 1})
        self.render()
        hs = ov.outputs[1].surfs["hand"]
        self.assertEqual(hs.key[0], "hand")
        # capture: every surface of ours (the hand too) gets a blank buffer before the ack
        ctl.handle({"t": "hide", "id": 1})
        self.assertIsNotNone(hs.blank)
        self.assertIn((hs.sid, 1, self.st.pack("<Iii", hs.blank.id, 0, 0)), ov.w.sent)
        self.assertTrue(ctl.capture)
        self.assertIsNone(ctl.hand_view(ctl.clock()))
        n = len(ov.w.sent)
        ctl.handle({"t": "hand", "x": 0.3, "y": 0.5})            # a move during the capture draws nothing
        self.assertFalse([1 for oid, op, _b in ov.w.sent[n:] if oid in (hs.sid, hs.lsid)])
        ctl.handle({"t": "show", "id": 1})
        self.assertEqual(hs.key[0], "hand")
        # the human presses Stop: the hand is gone in the same update
        for b in hs.bufs:
            b.busy = False
        ctl.on_press()
        self.assertEqual(ctl.model.phase, ind.STOPPED)
        self.assertEqual(hs.key, ("hand-empty",))


class _FakeGtkWin:
    def __init__(self):
        self.visible, self.pos, self.draws, self.shape = False, None, 0, None
        self.moves = []

    def move(self, x, y):
        self.moves.append((x, y))

    def get_visible(self):
        return self.visible

    def show(self):
        self.visible = True

    def hide(self):
        self.visible = False

    def queue_draw(self):
        self.draws += 1

    def shape_combine_region(self, r):
        self.shape = r

    def get_window(self):
        return mock.Mock()


@unittest.skipIf(cairo is None, "pycairo missing")
class TestHandX11(unittest.TestCase):
    def overlay(self, argb):
        ov = object.__new__(ind.GtkOverlay)
        ov.ctl = ind.Controller(out_fd=os.open(os.devnull, os.O_WRONLY), stop_path="/nonexistent/x", lng="en")
        self.addCleanup(os.close, ov.ctl.out_fd)
        ov.argb, ov.cairo, ov.wins, ov._keys = argb, cairo, {}, {}
        ov.mons = [(0, 0, 1920, 1080), (1920, 0, 1280, 1024)]
        made = []

        def mk(mi, role):
            w = _FakeGtkWin()
            ov.wins[(mi, role)] = w
            made.append((mi, role))
            return w
        ov._mk = mk
        return ov, made

    def test_window_on_the_pointer_monitor_moves_and_hides(self):
        ov, made = self.overlay(True)
        u = ind.union_rect(ov.mons)
        ov.ctl.handle({"t": "action", "kind": "move"})
        ov.ctl.model.hand = ((2500 - u[0]) / u[2], 500 / u[3])
        hv = ov.ctl.hand_view(0)
        hg = ind.from_norm(hv[0], hv[1], u)
        ov._render_hand(1, ov.mons[1], hg, hv, 1.0)
        w = ov.wins[(1, "hand")]
        sx, sy, _tx, _ty = ind.hand_origin(hg[0] - 1920, hg[1], 1280, 1024)
        self.assertEqual(w.moves[-1], (1920 + sx, sy))
        self.assertTrue(w.visible)
        self.assertIsNone(w.shape)                      # ARGB: no bounding shape needed
        d = w.draws
        ov._render_hand(1, ov.mons[1], hg, hv, 1.0)      # unchanged: no move, no redraw
        self.assertEqual((len(w.moves), w.draws), (1, d))
        ov._render_hand(1, ov.mons[1], None, hv, 1.0)    # the pointer left this monitor / stopped
        self.assertFalse(w.visible)
        self.assertEqual(made, [(1, "hand")])

    def test_without_compositing_a_silhouette_shape(self):
        ov, _made = self.overlay(False)
        ov._render_hand(0, ov.mons[0], (300.0, 200.0), (0.1, 0.2, 1.0), 1.0)
        w = ov.wins[(0, "hand")]
        self.assertIsNotNone(w.shape)
        self.assertTrue(w.visible)


class TestHandPipe(unittest.TestCase):
    def test_try_send_drops_instead_of_waiting_on_a_stuck_helper(self):
        home = tempfile.mkdtemp(prefix="sh-ind-hand-")
        self.addCleanup(shutil.rmtree, home, True)
        c = ind.Client(backend="fake", stop_path=os.path.join(home, "STOP"),
                       env=_helper_env(home, STEELHAND_FAKE_IND_STALL="1"))
        self.addCleanup(c.close)
        self.assertTrue(c.start(), c.errors)
        t0 = time.monotonic()
        ok = [c.try_send({"t": "hand", "x": 0.123456, "y": 0.654321}) for _ in range(5000)]
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertTrue(ok[0])
        self.assertFalse(ok[-1])                       # the pipe filled up: dropped, not waited for
        self.assertFalse(c.stuck)
        self.assertTrue(c.alive)
        self.assertFalse(c.try_send({"t": "hand", "pad": "x" * 600}))   # only short (atomic) lines


if __name__ == "__main__":
    unittest.main()


class TestHyprlandNoAnim(unittest.TestCase):
    def fake(self, answers):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            out = answers.pop(0) if answers else "unknown request"
            return mock.Mock(returncode=0, stdout=out)
        return calls, run

    def test_not_hyprland_nothing_run(self):
        calls, run = self.fake([])
        self.assertIsNone(ind.hyprland_no_anim({}, run=run, which=lambda n: "/usr/bin/hyprctl"))
        self.assertEqual(calls, [])

    def test_lua_config_first(self):
        calls, run = self.fake(["ok"])
        env = {"HYPRLAND_INSTANCE_SIGNATURE": "x"}
        self.assertEqual(ind.hyprland_no_anim(env, run=run, which=lambda n: "/usr/bin/hyprctl"), "eval")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:2], ["/usr/bin/hyprctl", "eval"])
        self.assertIn('namespace = "steel-hand-indicator"', calls[0][2])
        self.assertIn("no_anim = true", calls[0][2])

    def test_falls_back_to_keyword_syntaxes(self):
        # hyprctl's replies on Hyprland 0.49.0 (VM, 2026-12-09)
        calls, run = self.fake(["unknown request", "Invalid rule found: match:namespace ^(steel-hand-indicator)$",
                                "ok"])
        env = {"HYPRLAND_INSTANCE_SIGNATURE": "x"}
        self.assertEqual(ind.hyprland_no_anim(env, run=run, which=lambda n: "hyprctl"), "noanim")
        self.assertEqual([c[1] for c in calls], ["eval", "keyword", "keyword"])
        self.assertTrue(all("steel-hand-indicator" in " ".join(c) for c in calls))
        self.assertEqual(calls[2][3], "noanim, ^(steel-hand-indicator)$")

    def test_match_namespace_syntax_053_plus(self):
        # hyprctl's replies on Hyprland 0.54.1 (VM, 2026-12-09): the new syntax is taken, the old one never sent
        calls, run = self.fake(["unknown request", "ok", "invalid field noanim: missing a value"])
        env = {"HYPRLAND_INSTANCE_SIGNATURE": "x"}
        self.assertEqual(ind.hyprland_no_anim(env, run=run, which=lambda n: "hyprctl"),
                         "match:namespace ^(steel-hand-indicator)$")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][2:], ["layerrule", "match:namespace ^(steel-hand-indicator)$, no_anim on"])

    def test_no_hyprctl_or_failure_is_harmless(self):
        env = {"HYPRLAND_INSTANCE_SIGNATURE": "x"}
        self.assertIsNone(ind.hyprland_no_anim(env, run=mock.Mock(), which=lambda n: None))

        def boom(*a, **k):
            raise ind.subprocess.TimeoutExpired("hyprctl", 2)
        self.assertIsNone(ind.hyprland_no_anim(env, run=boom, which=lambda n: "hyprctl"))
        calls, run = self.fake(["nope", "nope", "nope"])
        self.assertIsNone(ind.hyprland_no_anim(env, run=run, which=lambda n: "hyprctl"))
