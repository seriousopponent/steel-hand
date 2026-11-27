#!/usr/bin/env python3
"""Regression: keys sent right after a focus-stealing clipboard access were lost.

Found live (tests/test_nested_input_live.py, Weston nested): where the compositor has no
data-control protocol, wl-copy / wl-paste read and take the selection through a briefly focused
surface of their own; Weston gives the keyboard focus back to the app only ~0.95 s after the tool
exits.  `type "x😀y"` then reported "Typed 3 of 3" while the app received only "x": the paste
fallback's ctrl+v and the following "y" went to no one.  Fix: clipboard.focus_settle_s()/settle(),
waited out before the paste shortcut, after the paste fallback and after the MCP clipboard tools.
"""
from __future__ import annotations

import os
import sys
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from steelhand import clipboard  # noqa: E402
from steelhand import input as inp  # noqa: E402
from tests.test_input_unit import done, make  # noqa: E402


class TestFocusSettle(unittest.TestCase):
    def setUp(self):
        self._saved = clipboard._wlclip_last
        clipboard._wlclip_last = 0.0

    def tearDown(self):
        clipboard._wlclip_last = self._saved

    def test_nothing_to_wait_without_a_wl_clipboard_access(self):
        with mock.patch.dict(os.environ, {"STEELHAND_DESKTOP": "unknown"}):
            self.assertEqual(clipboard.focus_settle_s(), 0.0)

    def test_wait_after_wl_paste_except_on_gnome(self):
        with mock.patch.object(clipboard.shutil, "which", return_value="/usr/bin/wl-paste"), \
                mock.patch.object(clipboard, "_tool", return_value=(0, b"hi", "")):
            self.assertEqual(clipboard._wlclip_get(), "hi")
        with mock.patch.dict(os.environ, {"STEELHAND_DESKTOP": "unknown"}):
            left = clipboard.focus_settle_s()
            self.assertGreater(left, clipboard.WLCLIP_FOCUS_SETTLE_S - 0.2)
            self.assertLessEqual(left, clipboard.WLCLIP_FOCUS_SETTLE_S)
        with mock.patch.dict(os.environ, {"STEELHAND_DESKTOP": "gnome"}):
            self.assertEqual(clipboard.focus_settle_s(), 0.0)
        with mock.patch.dict(os.environ, {"STEELHAND_DESKTOP": "unknown", "STEELHAND_WLCLIP_SETTLE_S": "0"}):
            self.assertEqual(clipboard.focus_settle_s(), 0.0)

    def test_wl_copy_counts_too_even_when_it_fails(self):
        with mock.patch.object(clipboard.shutil, "which", return_value="/usr/bin/wl-copy"), \
                mock.patch.object(clipboard, "_set_with_retry", return_value=False):
            self.assertFalse(clipboard._wlclip_set("x"))
        with mock.patch.dict(os.environ, {"STEELHAND_DESKTOP": "wlroots"}):
            self.assertGreater(clipboard.focus_settle_s(), 0.5)

    def test_settle_sleeps_the_remaining_time(self):
        clipboard._wlclip_last = time.monotonic()
        slept = []
        with mock.patch.dict(os.environ, {"STEELHAND_DESKTOP": "unknown"}):
            clipboard.settle(slept.append)
        self.assertEqual(len(slept), 1)
        self.assertGreater(slept[0], 1.0)


class TestPasteFallbackWaitsForFocus(unittest.TestCase):
    def test_paste_shortcut_and_next_keys_only_after_settle(self):
        c, _clock = make()
        order = []
        sel = {"t": "old"}
        real_tap = c._tap_codes

        def tap(codes, *a, **kw):
            order.append(("tap", tuple(codes)))
            return real_tap(codes, *a, **kw)

        def fake_set(t):
            sel["t"] = t
            return True
        c._tap_codes = tap
        with mock.patch.object(inp, "focused_app", return_value=(None, "test")), \
                mock.patch.object(clipboard, "get_text", side_effect=lambda: sel["t"]), \
                mock.patch.object(clipboard, "set_text", side_effect=fake_set), \
                mock.patch.object(clipboard, "settle", side_effect=lambda sleep=None: order.append(("settle",))):
            self.assertEqual(c.type_text("x€y", delay=0), [])
        kinds = [o[0] for o in order]
        # x, settle, ctrl+v, settle (after the restore), y
        self.assertEqual(kinds, ["tap", "settle", "tap", "settle", "tap"], order)
        self.assertEqual(sel["t"], "old")             # previous clipboard restored
        done(c)


class TestServerClipboardToolsSettle(unittest.TestCase):
    def test_clipboard_tools_return_only_after_settle(self):
        from steelhand import server
        calls = []

        class FakeCb:
            def get_text(self):
                calls.append("get")
                return "t"

            def set_text(self, t):
                calls.append("set")
                return True

            def settle(self, sleep=None):
                calls.append("settle")
        with mock.patch.object(server, "_mod", return_value=FakeCb()), \
                mock.patch.object(server, "_check_kill"), mock.patch.object(server, "_ind_action"):
            server.tool_clipboard_write({"text": "x"})
            server.tool_clipboard_read({})
        self.assertEqual(calls, ["set", "settle", "get", "settle"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
