#!/usr/bin/env python3
"""LIVE end-to-end test of steelhand.input against the GTK harness window.

This injects REAL input on the running desktop.  It only runs when
STEELHAND_LIVE=1 (or when executed directly as a script):

    python3 tests/test_input_live.py            # from the project root
    STEELHAND_LIVE=1 python3 -m unittest tests.test_input_live -v

Safety: every click/key burst is preceded by a check that the harness window is
the active (focused) window; otherwise the test aborts.  No window-manager or
app-closing shortcuts are pressed.  Everything is released in finally blocks and
the harness quits by itself after a timeout.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from steelhand.input import InputController, InputError, capslock_on  # noqa: E402

LIVE = os.environ.get("STEELHAND_LIVE") == "1" or __name__ == "__main__"
RESULTS: dict = {}


class NotActive(RuntimeError):
    pass


class Harness:
    def __init__(self, timeout=90, extra_args=(), env=None):
        self.dir = tempfile.mkdtemp(prefix="steelhand-harness-")
        self.log = os.path.join(self.dir, "events.jsonl")
        self.state = os.path.join(self.dir, "state.json")
        open(self.log, "w").close()
        self.proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "tests", "input_harness.py"), self.log, self.state,
             "--timeout", str(timeout), *extra_args],
            stdin=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env)
        self.offset = 0

    def wait_ready(self, timeout=6.0) -> dict:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            st = self.read_state()
            if st and st.get("active") and st.get("fullscreen") and st["width"] > 200:
                time.sleep(0.3)        # let the fullscreen configure settle
                return self.read_state()
            time.sleep(0.05)
        raise NotActive("harness window never became active+fullscreen")

    def read_state(self):
        try:
            with open(self.state) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def require_active(self):
        st = self.read_state()
        if not (st and st.get("active")):
            raise NotActive("harness window is not focused -- aborting to avoid stray input")
        return st

    def cmd(self, c):
        self.proc.stdin.write(c + "\n")
        self.proc.stdin.flush()

    def mark(self) -> float:
        """Return a timestamp; events after it belong to the next step."""
        time.sleep(0.05)
        return time.monotonic()

    def events(self, since: float = 0.0, kind: str | None = None):
        out = []
        with open(self.log, encoding="utf-8") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d["t"] >= since and (kind is None or d["kind"] == kind):
                    out.append(d)
        return out

    def text(self) -> str:
        t = self.events(kind="text")
        return t[-1]["text"] if t else ""

    def close(self):
        try:
            self.cmd("quit")
        except Exception:
            pass
        try:
            self.proc.wait(3)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(2)
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)


class mock_env:
    def __init__(self, **kw):
        self.kw, self.old = kw, {}

    def __enter__(self):
        for k, v in self.kw.items():
            self.old[k] = os.environ.get(k)
            os.environ[k] = v

    def __exit__(self, *a):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def inside(r, x, y, pad=4):
    return r["x"] - pad <= x <= r["x"] + r["w"] + pad and r["y"] - pad <= y <= r["y"] + r["h"] + pad


@unittest.skipUnless(LIVE, "live input test: set STEELHAND_LIVE=1 (injects real input!)")
class TestInputLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = InputController()
        ok, why = cls.c.available()
        if not ok:
            raise unittest.SkipTest(why)
        cls.h = Harness()
        try:
            cls.st = cls.h.wait_ready()
        except NotActive:
            cls.h.close()
            raise
        cls.W, cls.H = cls.st["width"], cls.st["height"]
        cls.wid = cls.st["widgets"]
        # create devices now (one-time compositor pick-up wait)
        cls.c.move(0.6, 0.3)
        cls.c._keyboard()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.c.close()
        finally:
            cls.h.close()
            print("\nLIVE RESULTS:\n" + json.dumps(RESULTS, indent=1, ensure_ascii=False))

    def tearDown(self):
        self.c.release_all()

    # ------------------------------------------------------------ helpers --
    def nxy(self, x, y):
        return x / self.W, y / self.H

    def center(self, name):
        r = self.wid[name]
        return self.nxy(r["x"] + r["w"] / 2, r["y"] + r["h"] / 2)

    def type_checked(self, text, chunk=16):
        failed = []
        for i in range(0, len(text), chunk):
            self.h.require_active()
            failed += self.c.type_text(text[i:i + chunk])
        time.sleep(0.15)
        return failed

    def clear_text(self):
        self.h.cmd("clear")
        self.h.cmd("focus-text")
        time.sleep(0.1)

    # -------------------------------------------------------------- tests --
    def test_01_pointer_accuracy(self):
        pts = [(x / 4, y / 4) for y in range(5) for x in range(5)]
        pts += [(0.5, 0.5), (0.123, 0.877), (0.987, 0.031), (0.333, 0.111), (0.71, 0.62)]
        errs, details = [], []
        for nx, ny in pts:
            ex, ey = nx * self.W, ny * self.H
            if inside(self.wid["panel"], ex, ey, pad=10):
                continue
            t = self.h.mark()
            self.c.move(nx, ny)
            time.sleep(0.09)
            evs = [e for e in self.h.events(t) if e["kind"] in ("motion", "enter")]
            if not evs:
                details.append({"n": (nx, ny), "got": None})
                errs.append(float("inf"))
                continue
            e = min(evs, key=lambda e: abs(e["x"] - ex) + abs(e["y"] - ey))
            err = max(abs(e["x"] - ex), abs(e["y"] - ey))
            errs.append(err)
            details.append({"n": (nx, ny), "exp": (round(ex, 2), round(ey, 2)),
                            "got": (e["x"], e["y"]), "err": round(err, 3)})
        RESULTS["pointer"] = {"screen_logical": (self.W, self.H), "points": len(errs),
                              "max_err_px": round(max(errs), 3), "details": details}
        self.assertLess(max(errs), 1.0, details)
        self.assertEqual(self.c.position(), pts[-1])

    def _click_events(self, nx, ny, **kw):
        self.h.require_active()
        t = self.h.mark()
        self.c.click(nx, ny, **kw)
        time.sleep(0.12)
        return [e for e in self.h.events(t) if e["kind"] == "button"]

    def test_02_clicks(self):
        res = {}
        evs = self._click_events(0.62, 0.2)
        res["single"] = [(e["type"], e["button"]) for e in evs]
        self.assertEqual(res["single"], [("press", 1), ("release", 1)])
        self.assertAlmostEqual(evs[0]["x"], 0.62 * self.W, delta=1)
        time.sleep(0.5)  # > double-click time so clicks don't chain
        evs = self._click_events(0.62, 0.25, count=2)
        res["double"] = [e["type"] for e in evs]
        self.assertIn("2press", res["double"])
        time.sleep(0.5)
        evs = self._click_events(0.62, 0.3, count=3)
        res["triple"] = [e["type"] for e in evs]
        self.assertIn("3press", res["triple"])
        time.sleep(0.5)
        evs = self._click_events(0.66, 0.2, button="right")
        res["right"] = [(e["type"], e["button"]) for e in evs]
        self.assertEqual(res["right"], [("press", 3), ("release", 3)])
        time.sleep(0.5)
        evs = self._click_events(0.70, 0.2, button="middle")
        res["middle"] = [(e["type"], e["button"]) for e in evs]
        self.assertEqual(res["middle"], [("press", 2), ("release", 2)])
        time.sleep(0.5)
        evs = self._click_events(0.74, 0.2, modifiers=["shift"])
        res["shift_click_state"] = evs[0]["state"]
        self.assertIn("shift", evs[0]["state"])
        time.sleep(0.5)
        evs = self._click_events(0.78, 0.2, modifiers=["ctrl"])
        res["ctrl_click_state"] = evs[0]["state"]
        self.assertIn("ctrl", evs[0]["state"])
        # manual down/up
        self.h.require_active()
        t = self.h.mark()
        self.c.move(0.8, 0.25)
        time.sleep(0.05)
        self.c.button_down("left")
        time.sleep(0.05)
        self.c.button_up("left")
        time.sleep(0.1)
        res["down_up"] = [e["type"] for e in self.h.events(t, "button")]
        self.assertEqual(res["down_up"], ["press", "release"])
        RESULTS["clicks"] = res

    def test_03_drag(self):
        self.h.require_active()
        t = self.h.mark()
        x1, y1, x2, y2 = 0.55, 0.15, 0.85, 0.35
        self.c.drag(x1, y1, x2, y2, duration=0.4)
        time.sleep(0.15)
        evs = self.h.events(t)
        btn = [e for e in evs if e["kind"] == "button"]
        mot = [e for e in evs if e["kind"] == "motion" and "b1" in e["state"]]
        self.assertEqual([e["type"] for e in btn], ["press", "release"])
        self.assertGreater(len(mot), 10)
        rel = btn[-1]
        r = {"press": (btn[0]["x"], btn[0]["y"]), "release": (rel["x"], rel["y"]),
             "expected_release": (x2 * self.W, y2 * self.H), "motions_with_b1": len(mot)}
        self.assertAlmostEqual(rel["x"], x2 * self.W, delta=1)
        self.assertAlmostEqual(rel["y"], y2 * self.H, delta=1)
        # real GTK drag-and-drop between two widgets
        time.sleep(0.3)
        self.h.require_active()
        t = self.h.mark()
        sx, sy = self.center("src")
        dx, dy = self.center("dst")
        self.c.drag(sx, sy, dx, dy, duration=0.8)
        time.sleep(0.5)
        drops = self.h.events(t, "dnd-drop")
        r["gtk_dnd_begin"] = bool(self.h.events(t, "dnd-begin"))
        r["gtk_dnd_drop"] = drops[0]["data"] if drops else None
        RESULTS["drag"] = r
        self.assertTrue(drops and drops[0]["data"] == "steelhand-dnd", r)

    def _scroll(self, **kw):
        t = self.h.mark()
        self.c.scroll(0.6, 0.6, **kw)
        time.sleep(0.25)
        # what GTK widgets act on: X11 also delivers legacy wheel buttons emulated from the
        # smooth-scroll valuators, flagged as emulated -- widgets ignore those
        evs = [e for e in self.h.events(t, "scroll") if not e.get("emulated")]
        sx = sum(e.get("dx", 0) for e in evs)
        sy = sum(e.get("dy", 0) for e in evs)
        dirs = sorted({e["direction"] for e in evs})
        return {"events": len(evs), "sum_dx": round(sx, 3), "sum_dy": round(sy, 3), "dirs": dirs,
                "clicks": [e["direction"] for e in evs if e["direction"] != "smooth"]}

    def test_04_scroll(self):
        r = {}
        r["dy=+3"] = self._scroll(dy=3)
        r["dy=-2"] = self._scroll(dy=-2)
        r["dx=+2"] = self._scroll(dx=2)
        r["dx=-1"] = self._scroll(dx=-1)
        r["dy=+0.5"] = self._scroll(dy=0.5)
        RESULTS["scroll"] = r
        if str(self.c.backend_info().get("x11_wheel", "")).startswith("XTEST"):
            # X11 + uinput: whole notches are XTEST wheel clicks, which GTK counts one by one
            for k, want in (("dy=+3", ["down"] * 3), ("dy=-2", ["up"] * 2), ("dx=+2", ["right"] * 2),
                            ("dx=-1", ["left"])):
                self.assertEqual(r[k]["clicks"], want, (k, r[k]))
                self.assertEqual(r[k]["events"], len(want), (k, r[k]))
            return   # half a notch needs the uinput valuators (GTK3 may take it as a baseline only)
        # GTK3-on-Wayland reports smooth deltas of (wl axis value / 10); libinput's
        # default wheel click is 15 degrees, so ONE notch shows up as 1.5 in GTK --
        # the same as a physical wheel click.  Check sign, count and constant ratio.
        per = r["dy=+3"]["sum_dy"] / 3
        r["gtk_units_per_notch"] = per
        self.assertGreater(per, 0)                      # dy>0 => scroll down
        # spread: one event per notch, plus (where the compositor passes it on) the 1/120-notch lead-in
        # that every scroll action starts with (input._prime_valuator)
        self.assertIn(r["dy=+3"]["events"], (3, 4))
        self.assertAlmostEqual(r["dy=-2"]["sum_dy"], -2 * per, delta=0.05)
        self.assertAlmostEqual(r["dx=+2"]["sum_dx"], 2 * per, delta=0.05)   # dx>0 => right
        self.assertAlmostEqual(r["dx=-1"]["sum_dx"], -1 * per, delta=0.05)
        # GTK3 on Wayland binds wl_seat < 8 (no axis_value120): the compositor turns the high-resolution
        # wheel into whole-notch steps from its running total (GNOME: rounded at half a notch, wlroots:
        # once a whole notch built up), so half a notch arrives as 0 or 1 notch there, never as 0.5 --
        # except niri 26.04, which passes the fraction on scaled (0.5 notch + the 1/120 lead-in),
        # Hyprland 0.57.2, which rounds the running total UP (exactly 1 notch), and KWin (Plasma 6.8),
        # which passes the fraction on in whole axis units of 1/15 notch (61/120 notch -> 7/15)
        half = r["dy=+0.5"]["sum_dy"]
        from steelhand import env
        comp = env.compositor() if os.environ.get("WAYLAND_DISPLAY") else "x11"
        want = {"x11": (0.5,), "niri": (0.5 + 1 / 120,), "hyprland": (1,), "kde": (7 / 15,)}.get(comp, (0, 1))
        r["half_expected_notches"] = want
        self.assertTrue(any(abs(half - k * per) <= 0.05 for k in want), (half, per, comp))
        self.assertAlmostEqual(r["dy=-2"]["sum_dx"], 0, delta=0.01)
        self.assertAlmostEqual(r["dx=+2"]["sum_dy"], 0, delta=0.01)

    def _keys(self, combo):
        self.h.require_active()
        t = self.h.mark()
        self.c.key(combo)
        time.sleep(0.08)
        return [(e["keyval"], e["state"]) for e in self.h.events(t, "key") if e["type"] == "press"]

    def test_05_key_combos(self):
        self.clear_text()
        r = {}
        cases = {
            "Return": "Return", "Tab": "Tab", "BackSpace": "BackSpace", "Delete": "Delete",
            "Home": "Home", "End": "End", "Page_Up": "Page_Up", "pgdn": "Page_Down",
            "Up": "Up", "Down": "Down", "Left": "Left", "Right": "Right", "F5": "F5",
            "F12": "F12", "esc": "Escape", "space": "space",
        }
        for combo, want in cases.items():
            got = self._keys(combo)
            r[combo] = got
            self.assertEqual(got[-1][0], want, (combo, got))
        got = self._keys("ctrl+a")
        r["ctrl+a"] = got
        self.assertEqual(got[-1], ("a", ["ctrl"]))
        got = self._keys("ctrl+i")              # through the tr layout: the 'i' key
        r["ctrl+i"] = got
        self.assertEqual(got[-1][0], "i")
        got = self._keys("ctrl+shift+ı")        # dotless-i key, shift held -> 'I'
        r["ctrl+shift+ı"] = got
        self.assertEqual(got[-1], ("I", ["shift", "ctrl"]))
        got = self._keys("shift+Tab")
        r["shift+Tab"] = got
        self.assertEqual(got[-1][1], ["shift"])
        got = self._keys("ctrl+End Home")
        r["ctrl+End Home"] = got
        self.assertEqual([g[0] for g in got if g[0] not in ("Control_L",)], ["End", "Home"])
        # hold / key_down / key_up
        self.clear_text()
        self.h.require_active()
        t = self.h.mark()
        self.c.hold("shift", 0.3)
        time.sleep(0.05)
        ks = self.h.events(t, "key")
        r["hold_shift_s"] = round(ks[-1]["t"] - ks[0]["t"], 3) if len(ks) >= 2 else None
        self.assertTrue(r["hold_shift_s"] and r["hold_shift_s"] >= 0.28)
        self.h.require_active()
        self.c.key_down("shift")
        try:
            self.c.key("ğ")
        finally:
            self.c.key_up("shift")
        time.sleep(0.15)
        r["key_down_shift+ğ"] = self.h.text()
        self.assertEqual(self.h.text(), "Ğ")
        RESULTS["keys"] = r

    def test_06_type_text(self):
        self.clear_text()
        text = ("Merhaba Dünya! ğüşıöç ĞÜŞİÖÇ iİıI @€#{}[]\\|~ ABCxyz 0123456789 "
                ".,;:!?'\"()<>=+-*/_%&$^`é ß½\nikinci satır\tsekme\n")
        t0 = time.monotonic()
        failed = self.type_checked(text)
        dt = time.monotonic() - t0
        got = self.h.text()
        RESULTS["type_text"] = {"ok": got == text, "failed": failed, "chars": len(text),
                                "seconds": round(dt, 2), "got": got}
        self.assertEqual(failed, [])
        self.assertEqual(got, text)

    def test_07_compose_and_unmapped(self):
        self.clear_text()
        text = "→ø–ãáàčñœ…"
        failed = self.type_checked(text, chunk=4)
        got = self.h.text()
        RESULTS["compose"] = {"want": text, "got": got, "failed": failed}
        self.assertEqual(failed, [])
        self.assertEqual(got, text)
        self.clear_text()
        import hashlib
        try:
            from steelhand import clipboard as clip
            before = clip.get_text()
        except Exception:
            clip, before = None, None
        failed = self.type_checked("aжb😀c")
        if clip is not None:
            time.sleep(0.3)
            after = clip.get_text()
            h = lambda v: hashlib.sha1((v or "").encode()).hexdigest()[:8]  # noqa: E731
            RESULTS["clipboard_restored"] = h(before) == h(after)
        got = self.h.text()
        RESULTS["unmapped"] = {"got": got, "failed": failed}
        try:
            import steelhand.clipboard  # noqa: F401
            have_clip = True
        except Exception:
            have_clip = False
        RESULTS["unmapped"]["clipboard_module"] = have_clip
        if not have_clip:
            self.assertEqual(failed, ["ж", "😀"])
            self.assertEqual(got, "abc")

    def test_08_capslock_safe(self):
        before = capslock_on()
        if before is None:
            self.skipTest("no capslock LED in sysfs")
        self.clear_text()
        try:
            self.h.require_active()
            self.c.key("Caps_Lock")
            time.sleep(0.2)
            on = capslock_on()
            failed = self.type_checked("aB1ğ")
            got = self.h.text()
        finally:
            if capslock_on() != before:
                self.c.key("Caps_Lock")
                time.sleep(0.2)
        RESULTS["capslock"] = {"before": before, "led_after_toggle": on, "got": got,
                               "restored": capslock_on() == before}
        self.assertEqual(got, "aB1ğ")
        self.assertEqual(capslock_on(), before)

    def test_10_glide(self):
        """A long move is a visible glide (many motions over time) that lands exactly."""
        r = {}
        self.h.require_active()
        self.c.move(0.05, 0.08, instant=True)
        time.sleep(0.1)
        for name, (nx, ny) in (("long", (0.95, 0.92)), ("short", (0.93, 0.9))):
            t = self.h.mark()
            self.c._glide_from = self.c.position()
            t0 = time.monotonic()
            self.c.move(nx, ny)
            dur = time.monotonic() - t0
            time.sleep(0.1)
            mot = [e for e in self.h.events(t, "motion")]
            ex, ey = nx * self.W, ny * self.H
            last = mot[-1] if mot else None
            from steelhand.input import glide_path
            r[name] = {"seconds": round(dur, 3), "motion_events": len(mot),
                       "device_steps_sent": len(glide_path(self.c._glide_from, (nx, ny))),
                       "spread_s": round(mot[-1]["t"] - mot[0]["t"], 3) if mot else None,
                       "end_err_px": (round(max(abs(last["x"] - ex), abs(last["y"] - ey)), 3)
                                      if last else None)}
        RESULTS["glide"] = r
        # GTK coalesces motion to its frame clock, so fewer than the sent steps arrive
        self.assertGreater(r["long"]["motion_events"], 10)
        self.assertGreater(r["long"]["spread_s"], 0.3)
        self.assertLess(r["long"]["end_err_px"], 1.0)
        self.assertLess(r["short"]["end_err_px"], 1.0)
        self.assertLess(r["short"]["seconds"], 0.25)

    def test_11_glide_starts_where_the_human_left_the_pointer(self):
        """Defect 1: a SECOND virtual pointer plays the human's mouse; our glide must start there."""
        from steelhand import uinput as ui
        import statistics
        A, B, C = (0.62, 0.15), (0.9, 0.3), (0.7, 0.45)
        self.h.require_active()
        self.c.move(*A)
        human = ui.create_pointer(settle=0.6)          # another device: not tracked by us
        r = {}
        try:
            time.sleep(0.3)
            for _ in range(3):
                human.emit([(ui.EV_ABS, ui.ABS_X, int(B[0] * 65536)), (ui.EV_ABS, ui.ABS_Y, int(B[1] * 65536))])
                time.sleep(0.05)
            time.sleep(0.2)
            self.assertEqual(self.c.position(), A)       # we still believe it is at A
            bx, by, ax, ay = B[0] * self.W, B[1] * self.H, A[0] * self.W, A[1] * self.H
            self.h.require_active()
            t = self.h.mark()
            self.c.move(*C)
            time.sleep(0.1)
            mot = self.h.events(t, "motion")
            first = mot[0]
            r["first_sample_px_from_B"] = round(max(abs(first["x"] - bx), abs(first["y"] - by)), 2)
            r["closest_sample_px_to_A"] = round(min(max(abs(e["x"] - ax), abs(e["y"] - ay)) for e in mot), 1)
            r["end_err_px"] = round(max(abs(mot[-1]["x"] - C[0] * self.W), abs(mot[-1]["y"] - C[1] * self.H)), 3)
            r["query"] = dict(self.c._pos_stats)
            if self.c._query_position(force=True) is None:
                # e.g. niri 26.04: no ext-image-copy-capture, no D-Bus bridge -- the glide can only
                # start from the last position we moved to (documented); nothing more to measure
                RESULTS["real_position"] = r
                self.skipTest("no real pointer position source here: %s" % r["query"].get("error"))
            # query latency / accuracy against a known position
            lat, err = [], []
            for i in range(40):
                p = (0.55 + 0.01 * (i % 10), 0.2 + 0.01 * (i // 10))
                human.emit([(ui.EV_ABS, ui.ABS_X, int(round(p[0] * 65536))),
                            (ui.EV_ABS, ui.ABS_Y, int(round(p[1] * 65536)))])
                time.sleep(0.03)
                t0 = time.perf_counter()
                q = self.c._query_position(force=True)
                lat.append((time.perf_counter() - t0) * 1000)
                err.append(max(abs(q[0] - p[0]) * self.W, abs(q[1] - p[1]) * self.H))
            lat.sort()
            r["query_ms"] = {"n": len(lat), "median": round(statistics.median(lat), 3),
                             "p95": round(lat[int(len(lat) * 0.95) - 1], 3), "max": round(lat[-1], 3)}
            r["query_err_px"] = {"median": round(statistics.median(err), 3), "max": round(max(err), 3)}
        finally:
            human.close()
        RESULTS["real_position"] = r
        self.assertLess(r["first_sample_px_from_B"], 4.0, r)
        self.assertGreater(r["closest_sample_px_to_A"], 50, r)
        self.assertLess(r["end_err_px"], 1.0)
        self.assertLess(r["query_err_px"]["max"], 1.5, r)
        self.assertLess(r["query_ms"]["p95"], 20, r)

    def test_12_click_separation_prevents_bleed(self):
        """Defect 2: separate click actions never merge into a multi-click."""
        r = {}
        P = (0.66, 0.4)
        time.sleep(0.6)
        # old behaviour (no separation): a click followed by a double click at the same spot
        with mock_env(STEELHAND_CLICK_SEPARATION_MS="0"):
            evs = self._click_seq([(P, 1), (P, 2)])
        r["separation_0ms"] = [e["type"] for e in evs]
        time.sleep(0.6)
        evs = self._click_seq([(P, 1), (P, 2)])
        r["separation_default"] = [e["type"] for e in evs]
        time.sleep(0.6)
        evs = self._click_seq([((0.6, 0.35), 1), ((0.75, 0.45), 2)])
        rel = [e for e in evs if e["type"] == "release"][0]
        press2 = [e for e in evs if e["type"] == "press"][1]
        r["gap_release_to_next_press_s"] = round(press2["t"] - rel["t"], 3)
        dbl = [e for e in evs if e["type"] in ("press", "2press")][1:]
        r["double_click_internal_gap_s"] = round(dbl[-1]["t"] - dbl[0]["t"], 3)
        time.sleep(0.6)
        evs = self._click_seq([(P, 1), (P, 1), (P, 1)])
        r["three_single_clicks"] = [e["type"] for e in evs]
        RESULTS["click_separation"] = r
        self.assertIn("3press", r["separation_0ms"])                 # the bug, reproduced
        self.assertNotIn("3press", r["separation_default"])          # fixed
        self.assertIn("2press", r["separation_default"])             # the double click still works
        self.assertGreaterEqual(r["gap_release_to_next_press_s"], 0.54)
        self.assertLess(r["double_click_internal_gap_s"], 0.2)
        self.assertEqual([t for t in r["three_single_clicks"] if t != "release"], ["press"] * 3)

    def _click_seq(self, seq):
        self.h.require_active()
        t = self.h.mark()
        for (x, y), n in seq:
            self.c.click(x, y, count=n)
        time.sleep(0.15)
        return self.h.events(t, "button")

    def test_13_kill_switch_interrupts_typing(self):
        """Defect 3: the STOP file stops a long type within ~150 ms; nothing stays pressed."""
        import threading
        d = tempfile.mkdtemp(prefix="steelhand-stop-")
        stop = os.path.join(d, "STOP")
        self.clear_text()
        self.h.require_active()
        text = "abcdefghijklmnopqrstuvwxyz0123456789" * 30       # ~1080 chars, ~12 s
        stamp = {}

        def engage():
            time.sleep(0.3)
            open(stop, "w").close()
            stamp["t"] = time.monotonic()
        self.c.set_abort_check(lambda: os.path.exists(stop))
        th = threading.Thread(target=engage)
        t = self.h.mark()
        th.start()
        try:
            with self.assertRaises(Exception) as cm:
                self.c.type_text(text)
            t_ret = time.monotonic()
        finally:
            th.join()
            self.c.set_abort_check(None)
            import shutil
            shutil.rmtree(d, ignore_errors=True)
        e = cm.exception
        time.sleep(0.4)
        keys = self.h.events(t, "key")
        last_key = max(k["t"] for k in keys)
        bal = {}
        for k in keys:
            bal[k["keyval"]] = bal.get(k["keyval"], 0) + (1 if k["type"] == "press" else -1)
        got = self.h.text()
        r = {"exception": type(e).__name__, "done": getattr(e, "done", None), "total": getattr(e, "total", None),
             "harness_chars": len(got), "returned_after_stop_s": round(t_ret - stamp["t"], 3),
             "last_key_event_after_stop_s": round(last_key - stamp["t"], 3),
             "unbalanced_keys": {k: v for k, v in bal.items() if v}}
        RESULTS["kill_switch_typing"] = r
        self.assertEqual(r["exception"], "InputAborted")
        self.assertEqual(r["done"], r["harness_chars"], r)
        self.assertEqual(got, text[:r["done"]])
        self.assertLess(r["returned_after_stop_s"], 0.15, r)
        self.assertLess(r["last_key_event_after_stop_s"], 0.15, r)
        self.assertEqual(r["unbalanced_keys"], {})
        self.assertGreater(r["done"], 5)

    def test_09_release_all(self):
        self.h.require_active()
        t = self.h.mark()
        self.c.move(0.6, 0.12)
        self.c.key_down("ctrl")
        self.c.button_down("left")
        time.sleep(0.05)
        self.c.release_all()
        time.sleep(0.1)
        evs = self.h.events(t)
        kinds = [(e["kind"], e.get("type"), e.get("keyval", e.get("button"))) for e in evs
                 if e["kind"] in ("key", "button")]
        RESULTS["release_all"] = kinds
        self.assertIn(("key", "release", "Control_L"), kinds)
        self.assertIn(("button", "release", 1), kinds)
        # balance check over the whole session: every key we pressed was released
        pressed = {}
        for e in self.h.events(0, "key"):
            pressed[e["keyval"]] = pressed.get(e["keyval"], 0) + (1 if e["type"] == "press" else -1)
        stuck = {k: v for k, v in pressed.items() if v > 0}
        RESULTS["stuck_keys"] = stuck
        self.assertEqual(stuck, {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
