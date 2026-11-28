"""Pure unit tests for steelhand.keymap (no input is injected).

Run from the project root:  python3 -m unittest tests.test_keymap -v
"""

import ctypes
import json
import math
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from steelhand import keymap as km  # noqa: E402

TR = km.build_keymap(km.RMLVO(layout="tr", options="lv3:ralt_switch,compose:rctrl"))
US = km.build_keymap(km.RMLVO(layout="us"))

SHIFT, ALTGR = frozenset({"shift"}), frozenset({"altgr"})
NONE = frozenset()


class TestLayoutMap(unittest.TestCase):
    def check(self, keymap, ch, code, mods):
        ks = keymap.lookup(ch)
        self.assertIsNotNone(ks, ch)
        self.assertEqual((ks.code, ks.mods), (code, mods), ch)

    def test_turkish_letters(self):
        self.check(TR, "ı", 23, NONE)      # US 'i' position gives dotless i
        self.check(TR, "I", 23, SHIFT)
        self.check(TR, "i", 40, NONE)      # US apostrophe position
        self.check(TR, "İ", 40, SHIFT)
        self.check(TR, "ğ", 26, NONE)
        self.check(TR, "Ğ", 26, SHIFT)
        self.check(TR, "ş", 39, NONE)
        self.check(TR, "Ş", 39, SHIFT)
        self.check(TR, "ü", 27, NONE)
        self.check(TR, "ö", 51, NONE)
        self.check(TR, "ç", 52, NONE)

    def test_turkish_altgr(self):
        self.check(TR, "@", 16, ALTGR)     # AltGr+q
        self.check(TR, "€", 18, ALTGR)     # AltGr+e (not the exotic KEY_EURO code)
        self.check(TR, "#", 4, ALTGR)
        self.check(TR, "$", 5, ALTGR)
        self.check(TR, "{", 8, ALTGR)
        self.check(TR, "}", 11, ALTGR)
        self.check(TR, "[", 9, ALTGR)
        self.check(TR, "]", 10, ALTGR)
        self.check(TR, "\\", 12, ALTGR)
        self.check(TR, "|", 13, ALTGR)     # lowest keycode wins (LSGT also has |)
        self.check(TR, "~", 27, ALTGR)

    def test_turkish_punctuation_prefers_main_block(self):
        self.check(TR, "(", 9, SHIFT)      # not KEY_KPLEFTPAREN
        self.check(TR, "/", 8, SHIFT)      # not KP_Divide
        self.check(TR, "*", 12, NONE)
        self.check(TR, "-", 13, NONE)
        self.check(TR, "+", 5, SHIFT)
        self.check(TR, "\"", 41, NONE)
        self.check(TR, " ", 57, NONE)
        for d in "1234567890":
            self.assertEqual(TR.lookup(d).mods, NONE)
            self.assertNotIn(TR.lookup(d).code, km.KEYPAD_CODES)

    def test_us(self):
        self.check(US, "a", 30, NONE)
        self.check(US, "A", 30, SHIFT)
        self.check(US, "@", 3, SHIFT)
        self.check(US, "i", 23, NONE)
        self.check(US, "{", 26, SHIFT)
        self.assertIsNone(US.lookup("ğ"))

    def test_modifier_keys(self):
        self.assertEqual(TR.level3_code, 100)   # Right Alt
        self.assertEqual(TR.compose_key, 97)    # compose:rctrl
        self.assertIsNone(US.compose_key)

    def test_compose_sequences(self):
        seq = TR.compose.get("→")
        self.assertIsNotNone(seq)
        self.assertEqual(seq[0].code, 97)       # starts with the Compose key
        self.assertTrue(all(s.code not in km.KEYPAD_CODES for s in TR.compose["ø"]))
        self.assertIn("á", TR.compose)          # dead_acute + a
        self.assertNotIn("ж", TR.compose)
        self.assertNotIn("ğ", TR.compose)       # directly typeable -> not in compose


class TestCombos(unittest.TestCase):
    def p(self, s, keymap=TR):
        c = km.parse_combo(s, keymap)
        return c.mods, c.key

    def test_basic(self):
        self.assertEqual(self.p("ctrl+shift+t"), (("ctrl", "shift"), 20))
        self.assertEqual(self.p("Return"), ((), 28))
        self.assertEqual(self.p("alt+F4"), (("alt",), 62))
        self.assertEqual(self.p("Page_Down"), ((), 109))
        self.assertEqual(self.p("ctrl+a"), (("ctrl",), 30))
        self.assertEqual(self.p("BackSpace"), ((), 14))
        self.assertEqual(self.p("Tab"), ((), 15))
        self.assertEqual(self.p("Delete"), ((), 111))
        self.assertEqual(self.p("Home"), ((), 102))
        self.assertEqual(self.p("End"), ((), 107))
        self.assertEqual(self.p("space"), ((), 57))
        self.assertEqual(self.p("Print"), ((), 99))
        self.assertEqual(self.p("Menu"), ((), 127))
        self.assertEqual(self.p("Escape"), ((), 1))
        for name, code in (("Up", 103), ("Down", 108), ("Left", 105), ("Right", 106)):
            self.assertEqual(self.p(name), ((), code))

    def test_function_keys(self):
        want = [59, 60, 61, 62, 63, 64, 65, 66, 67, 68, 87, 88]
        for i, code in enumerate(want, 1):
            self.assertEqual(self.p(f"F{i}"), ((), code))
            self.assertEqual(self.p(f"f{i}"), ((), code))

    def test_bare_modifiers(self):
        self.assertEqual(self.p("super"), ((), 125))
        self.assertEqual(self.p("shift"), ((), 42))
        self.assertEqual(self.p("ctrl"), ((), 29))
        self.assertEqual(self.p("Control_L"), ((), 29))
        self.assertEqual(self.p("ctrl+shift"), (("ctrl", "shift"), None))

    def test_aliases_and_case(self):
        self.assertEqual(self.p("cmd+a"), (("super",), 30))
        self.assertEqual(self.p("META+a"), (("super",), 30))
        self.assertEqual(self.p("win+e"), (("super",), 18))
        self.assertEqual(self.p("control+a"), (("ctrl",), 30))
        self.assertEqual(self.p("option+x"), (("alt",), 45))
        self.assertEqual(self.p("enter"), ((), 28))
        self.assertEqual(self.p("RETURN"), ((), 28))
        self.assertEqual(self.p("esc"), ((), 1))
        self.assertEqual(self.p("del"), ((), 111))
        self.assertEqual(self.p("pgup"), ((), 104))
        self.assertEqual(self.p("pgdn"), ((), 109))
        self.assertEqual(self.p("Prior"), ((), 104))
        self.assertEqual(self.p("Next"), ((), 109))
        self.assertEqual(self.p("Shift+Ctrl+T"), (("ctrl", "shift"), 20))  # ordered

    def test_media(self):
        self.assertEqual(self.p("XF86AudioPlay"), ((), 164))
        self.assertEqual(self.p("XF86AudioRaiseVolume"), ((), 115))
        self.assertEqual(self.p("XF86AudioMute"), ((), 113))

    def test_layout_resolution_without_implicit_mods(self):
        # 'i'/'ı' differ between tr and us
        self.assertEqual(self.p("ctrl+i", TR), (("ctrl",), 40))
        self.assertEqual(self.p("ctrl+ı", TR), (("ctrl",), 23))
        self.assertEqual(self.p("ctrl+i", US), (("ctrl",), 23))
        self.assertEqual(self.p("ctrl+shift+ı", TR), (("ctrl", "shift"), 23))
        # upper-case letter: same physical key, NO shift added
        self.assertEqual(self.p("ctrl+A", TR), (("ctrl",), 30))
        self.assertEqual(self.p("ctrl+İ", TR), (("ctrl",), 40))
        # AltGr symbol: physical key only, no AltGr added
        self.assertEqual(self.p("ctrl+@", TR), (("ctrl",), 16))
        self.assertEqual(self.p("ctrl+@", US), (("ctrl",), 3))
        # keysym names go through the layout too
        self.assertEqual(self.p("ctrl+minus", TR), (("ctrl",), 13))
        self.assertEqual(self.p("ctrl+minus", US), (("ctrl",), 12))
        self.assertEqual(self.p("udiaeresis", TR), ((), 27))

    def test_plus_key(self):
        self.assertEqual(self.p("ctrl++", US), (("ctrl",), 13))
        self.assertEqual(self.p("ctrl++", TR), (("ctrl",), 5))
        self.assertEqual(self.p("+", US), ((), 13))

    def test_split(self):
        self.assertEqual(km.split_combos("ctrl+a ctrl+c"), ["ctrl+a", "ctrl+c"])
        self.assertEqual(km.split_combos("  Return  "), ["Return"])

    def test_errors(self):
        for bad in ("", "ctrl+", "foo+a", "ctrl+nosuchkey", "ctrl+ж", "a+b"):
            with self.assertRaises(km.ComboError, msg=bad):
                km.parse_combo(bad, TR)
        with self.assertRaises(km.ComboError):
            km.parse_key_name("ctrl+a", TR)

    def test_key_names(self):
        self.assertEqual(km.parse_key_name("shift", TR), 42)
        self.assertEqual(km.parse_key_name("altgr", TR), 100)
        self.assertEqual(km.parse_key_name("a", TR), 30)
        self.assertEqual(km.parse_key_name("ğ", TR), 26)
        self.assertEqual(km.parse_key_name("Return", TR), 28)


class TestRMLVO(unittest.TestCase):
    def setUp(self):
        # isolate the chain from this machine's real configuration
        self.patches = [mock.patch.object(km, "_run", return_value=None),
                        mock.patch.object(km, "KXKBRC", "/nonexistent/kxkbrc"),
                        mock.patch.object(km, "ETC_DEFAULT_KEYBOARD", "/nonexistent/keyboard"),
                        mock.patch.dict(os.environ, {"STEELHAND_DESKTOP": "cosmic"})]
        for p in self.patches:
            p.start()
        for k in [k for k in os.environ if k.startswith("XKB_DEFAULT_")]:
            os.environ.pop(k)

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def write(self, text):
        f = tempfile.NamedTemporaryFile("w", delete=False, suffix=".ron")
        f.write(text)
        f.close()
        self.addCleanup(os.unlink, f.name)
        return f.name

    def test_cosmic_file(self):
        p = self.write('(\n    rules: "",\n    model: "",\n    layout: "tr",\n    variant: "",\n'
                       '    options: Some("lv3:ralt_switch,compose:rctrl"),\n'
                       '    repeat_delay: 600,\n    repeat_rate: 25,\n)')
        r = km.detect_rmlvo(p)
        self.assertEqual((r.layout, r.variant, r.options), ("tr", "", "lv3:ralt_switch,compose:rctrl"))

    def test_multi_layout_keeps_all_groups(self):
        p = self.write('(rules: "", model: "pc105", layout: "de,us", variant: "nodeadkeys,",'
                       ' options: None)')
        r = km.detect_rmlvo(p)
        self.assertEqual((r.layout, r.variant, r.options, r.model), ("de,us", "nodeadkeys,", "", "pc105"))
        self.assertEqual(r.all_layouts, "de,us")
        k = km.build_keymap(r)
        self.assertEqual(k.num_groups, 2)
        self.assertFalse(k.group_known)

    def test_fallback_env_then_us(self):
        self.assertEqual(km.detect_rmlvo("/nonexistent").layout, "us")
        os.environ["XKB_DEFAULT_LAYOUT"] = "fr"
        r = km.detect_rmlvo("/nonexistent")
        self.assertEqual((r.layout, r.source), ("fr", "env"))

    def test_chain_order_gnome_kde_localectl_etc(self):
        os.environ["STEELHAND_DESKTOP"] = "gnome"
        outs = {"sources": "[('xkb', 'us'), ('xkb', 'tr+f')]", "mru-sources": "[('xkb', 'tr+f')]",
                "xkb-options": "['compose:ralt']"}
        with mock.patch.object(km.shutil, "which", return_value="/usr/bin/gsettings"), \
                mock.patch.object(km, "_run", side_effect=lambda a, **k: outs.get(a[-1])):
            r, g, src = km._detect_rmlvo_chain(cosmic_path="/nonexistent")
        self.assertEqual((r.layout, r.variant, r.options, g), ("us,tr", ",f", "compose:ralt", 1))
        os.environ["STEELHAND_DESKTOP"] = "unknown"
        with mock.patch.object(km, "_run", side_effect=lambda a, **k: (
                "   System Locale: LANG=en_US.UTF-8\n       X11 Layout: de\n      X11 Model: pc105\n"
                "    X11 Variant: nodeadkeys\n" if a[0] == "localectl" else None)):
            r, g, src = km._detect_rmlvo_chain(cosmic_path="/nonexistent")
        self.assertEqual((r.layout, r.variant, r.source), ("de", "nodeadkeys", "localectl"))


class TestParsers(unittest.TestCase):
    def test_gnome(self):
        src = "[('xkb', 'us'), ('xkb', 'tr+f'), ('ibus', 'anthy')]"
        r, g = km.parse_gnome(src, "[('xkb', 'tr+f'), ('xkb', 'us')]", "['lv3:ralt_switch']")
        self.assertEqual((r.layout, r.variant, r.options, g), ("us,tr", ",f", "lv3:ralt_switch", 1))
        r, g = km.parse_gnome(src, "@a(ss) []", "@as []")
        self.assertEqual((r.layout, g), ("us,tr", 0))
        r, g = km.parse_gnome(src, "[('ibus', 'anthy')]", None)   # IME active: group unknown
        self.assertEqual((r.layout, g), ("us,tr", None))
        self.assertEqual(km.parse_gnome("@a(ss) []", None, None), (None, None))
        six = "[" + ", ".join(f"('xkb', '{l}')" for l in ("us", "de", "fr", "es", "it", "tr")) + "]"
        r, g = km.parse_gnome(six, "[('xkb', 'tr')]", None)          # GNOME: 4 per keymap
        self.assertEqual((r.layout, g), ("it,tr", 1))
        r, g = km.parse_gnome(src, "", None, current="uint32 1")
        self.assertEqual(g, 1)

    def test_kxkbrc(self):
        r = km.parse_kxkbrc("[Layout]\nDisplayNames=,\nLayoutList=us,ru\nOptions=grp:alt_shift_toggle\n"
                            "ResetOldOptions=true\nUse=true\nVariantList=,phonetic\n")
        self.assertEqual((r.layout, r.variant, r.options), ("us,ru", ",phonetic", "grp:alt_shift_toggle"))
        self.assertIsNone(km.parse_kxkbrc("[Layout]\nUse=false\nLayoutList=us\n"))
        self.assertIsNone(km.parse_kxkbrc("[General]\nfoo=1\n"))

    def test_sway(self):
        data = json.dumps([
            {"identifier": "1:1:AT_Translated_Set_2_keyboard", "name": "AT Translated Set 2 keyboard",
             "type": "keyboard", "xkb_layout_names": ["English (US)", "Turkish"],
             "xkb_active_layout_index": 1},
            {"identifier": "21320:2:Steel_Hand_Virtual_Keyboard", "name": "Steel Hand Virtual Keyboard",
             "type": "keyboard", "xkb_layout_names": ["English (US)", "Turkish"],
             "xkb_active_layout_index": 0},
            {"identifier": "x", "name": "mouse", "type": "pointer"}])
        info = km.parse_sway_inputs(data)
        self.assertEqual((info["index"], info["ours"]), (0, True))   # OUR device's own group
        info = km.parse_sway_inputs(data, device_name="nothing")
        self.assertEqual((info["index"], info["ours"]), (1, False))
        self.assertIsNone(km.parse_sway_inputs("not json"))

    def test_hyprland(self):
        data = json.dumps({"mice": [], "keyboards": [
            {"name": "at-translated-set-2-keyboard", "rules": "", "model": "", "layout": "us,tr",
             "variant": "", "options": "grp:win_space_toggle", "active_keymap": "Turkish", "main": True},
            {"name": "steel-hand-virtual-keyboard", "rules": "", "model": "", "layout": "us",
             "variant": "", "options": "", "active_keymap": "English (US)", "main": False}]})
        info = km.parse_hyprctl_devices(data)
        self.assertTrue(info["ours"])
        self.assertEqual(info["rmlvo"].layout, "us")
        info = km.parse_hyprctl_devices(data, device_name="other")
        self.assertEqual((info["rmlvo"].layout, info["active"]), ("us,tr", "Turkish"))

    def test_misc_parsers(self):
        r = km.parse_default_keyboard('XKBMODEL="pc105"\nXKBLAYOUT="de,us"\nXKBVARIANT=""\n'
                                      'XKBOPTIONS="grp:alt_shift_toggle"\nBACKSPACE="guess"\n')
        self.assertEqual((r.layout, r.model, r.options), ("de,us", "pc105", "grp:alt_shift_toggle"))
        self.assertIsNone(km.parse_default_keyboard("BACKSPACE=guess\n"))
        r = km.parse_setxkbmap_query("rules:      evdev\nmodel:      pc105\nlayout:     us,tr\n"
                                     "options:    grp:alt_shift_toggle\n")
        self.assertEqual((r.rules, r.layout, r.options), ("evdev", "us,tr", "grp:alt_shift_toggle"))
        self.assertIsNone(km.parse_localectl("   X11 Layout: n/a\n"))
        r = km.parse_cosmic('(layout: "us,tr", variant: ",f", options: None)')
        self.assertEqual((r.layout, r.variant), ("us,tr", ",f"))

    def test_layout_descriptions(self):
        lst = ("! layout\n  us              English (US)\n  tr              Turkish\n"
               "! variant\n  f               tr: Turkish (F)\n  intl            us: English (US, intl., with dead keys)\n")
        r = km.layouts_from_descriptions(["English (US)", "Turkish (F)"], lst)
        self.assertEqual((r.layout, r.variant), ("us,tr", ",f"))
        self.assertIsNone(km.layouts_from_descriptions(["Klingon"], lst))


class TestGroups(unittest.TestCase):
    USTR = km.RMLVO(layout="us,tr", options="lv3:ralt_switch,compose:rctrl")

    def test_all_groups_scanned_and_selected(self):
        g1 = km.build_keymap(self.USTR, group=1)
        self.assertEqual((g1.layouts, g1.group, g1.group_known), (["English (US)", "Turkish"], 1, True))
        self.assertEqual(g1.lookup("ğ").code, 26)
        self.assertEqual(g1.lookup("i").code, 40)
        g0 = km.build_keymap(self.USTR, group=0)
        self.assertIsNone(g0.lookup("ğ"))
        self.assertEqual(g0.lookup("i").code, 23)
        self.assertEqual(g0.lookup("@").mods, frozenset({"shift"}))
        self.assertEqual(g1.lookup("@").mods, frozenset({"altgr"}))

    def test_unknown_group_types_only_common_chars(self):
        k = km.build_keymap(self.USTR)                  # group=None, 2 groups
        self.assertFalse(k.group_known)
        self.assertEqual(k.lookup("a").code, 30)        # same key in us and tr
        for ch in ("ğ", "i", "ı", "@", '"', "ş"):     # differ (or missing) between groups
            self.assertIsNone(k.lookup(ch), ch)
        self.assertTrue(k.notes)
        self.assertEqual(k.info()["active_group"], None)
        self.assertEqual(k.code_for_char("i"), 23)       # combos still resolve (group 0)

    def test_override_env(self):
        with mock.patch.dict(os.environ, {"STEELHAND_XKB_GROUP": "1"}):
            g, src = km.active_group(["English (US)", "Turkish"])
        self.assertEqual((g, src), (1, "STEELHAND_XKB_GROUP"))

    def test_gnome_shell_group_with_locale_layout(self):
        # Seen on Fedora 45 / gnome-shell 51: sources [tr] with an en_US locale -> keymap "tr,us"
        self.assertEqual(km.gnome_shell_group("[('xkb', 'tr')]", "@a(ss) []", 2), 0)
        self.assertEqual(km.gnome_shell_group("[('xkb', 'tr')]", "@a(ss) []", 1), 0)   # locale = tr
        us_tr = "[('xkb', 'us'), ('xkb', 'tr')]"
        self.assertEqual(km.gnome_shell_group(us_tr, "[('xkb', 'tr'), ('xkb', 'us')]", 2), 1)
        self.assertEqual(km.gnome_shell_group(us_tr, "[('xkb', 'tr'), ('xkb', 'us')]", 3), 1)  # gs 46
        de_fr = "[('xkb', 'de'), ('xkb', 'fr')]"
        self.assertEqual(km.gnome_shell_group(de_fr, "[('xkb', 'fr')]", 3), 1)
        # four sources, locale layout not among them: gnome-shell 51 -> "de,tr,fr,us" + "it,us"
        four = "[('xkb', 'de'), ('xkb', 'tr'), ('xkb', 'fr'), ('xkb', 'it')]"
        self.assertEqual(km.gnome_shell_group(four, "[('xkb', 'it')]", 2), 0)
        self.assertEqual(km.gnome_shell_group(four, "[('xkb', 'fr')]", 4), 2)
        # mru-sources still lists removed sources (seen after switching sources [us, de] -> [tr]):
        # gnome-shell uses the first MRU entry that still exists, else the first source
        self.assertEqual(km.gnome_shell_group("[('xkb', 'tr')]", "[('xkb', 'de'), ('xkb', 'us')]", 2), 0)
        self.assertEqual(km.gnome_shell_group(us_tr, "[('xkb', 'de'), ('xkb', 'tr')]", 2), 1)
        r, g = km.parse_gnome(us_tr, "[('xkb', 'de'), ('xkb', 'tr')]", None)
        self.assertEqual((r.layout, g), ("us,tr", 1))
        # an IME source is current, or a layout count no model produces: unknown, never a guess
        self.assertIsNone(km.gnome_shell_group("[('xkb', 'us'), ('ibus', 'anthy')]", "[('ibus', 'anthy')]", 2))
        self.assertIsNone(km.gnome_shell_group(us_tr, "[('xkb', 'tr')]", 5))
        self.assertIsNone(km.gnome_shell_group("@a(ss) []", None, 2))

    def test_active_group_gnome_shell_keymap(self):
        def run(a, **k):
            return {"sources": "[('xkb', 'tr')]", "mru-sources": "@a(ss) []"}.get(a[-1])
        with mock.patch.dict(os.environ, {"STEELHAND_DESKTOP": "gnome"}), \
                mock.patch.object(km.shutil, "which", return_value="/usr/bin/gsettings"), \
                mock.patch.object(km, "_run", side_effect=run):
            self.assertEqual(km.active_group(["Turkish", "English (US)"]), (0, "gsettings mru-sources"))

    def test_active_group_sources(self):
        lay = ["English (US)", "Turkish"]
        env = {"STEELHAND_DESKTOP": "kde"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(km, "_run", return_value="(uint32 1,)\n"):
            self.assertEqual(km.active_group(lay)[0], 1)
        sway = json.dumps([{"name": "Steel Hand Virtual Keyboard", "type": "keyboard",
                            "xkb_layout_names": lay, "xkb_active_layout_index": 1}])
        with mock.patch.dict(os.environ, {"STEELHAND_DESKTOP": "sway"}), \
                mock.patch.object(km, "_run", return_value=sway):
            self.assertEqual(km.active_group(lay), (1, "swaymsg (our device)"))
        with mock.patch.dict(os.environ, {"STEELHAND_DESKTOP": "cosmic"}), \
                mock.patch.object(km, "_run", return_value=None):
            self.assertEqual(km.active_group(lay), (None, ""))     # COSMIC: not exposed

    def test_active_group_niri(self):
        # niri 26.04 (Arch, tr,us): no source knew the active layout, so only the characters common
        # to both layouts were typed directly ('i' went through the clipboard)
        lay = ["Turkish", "English (US)"]
        calls = []

        def run(argv, *a, **k):
            calls.append(argv)
            return '{"names":["Turkish","English (US)"],"current_idx":1}'
        with mock.patch.dict(os.environ, {"NIRI_SOCKET": "/run/user/1000/niri.sock", "STEELHAND_DESKTOP": ""}), \
                mock.patch.object(km, "_run", side_effect=run):
            self.assertEqual(km.desktop(), "niri")
            self.assertEqual(km.active_group(lay), (1, "niri msg keyboard-layouts"))
            notes = []
            self.assertEqual(km.active_group(["English (US)", "German"], notes=notes), (None, ""))
            self.assertIn("differ", notes[0])
        self.assertEqual(calls[0], ["niri", "msg", "--json", "keyboard-layouts"])
        self.assertIsNone(km.parse_niri_layouts("Error: error connecting to the niri socket"))
        self.assertEqual(km.parse_niri_layouts('{"names":["a"],"current_idx":null}'), {"names": ["a"], "index": None})

    def test_numlock_never_needed(self):
        # digits/symbols never come from keypad keys (whose meaning depends on NumLock)
        for k in (TR, US, km.build_keymap(self.USTR, group=1)):
            for ch, ks in k.chars.items():
                if ch.isdigit():
                    self.assertNotIn(ks.code, km.KEYPAD_CODES, ch)
                self.assertTrue(ks.mods <= {"shift", "altgr"})


class FakeCompositor:
    """Minimal Wayland server: wl_registry with one wl_seat; wl_keyboard.keymap."""

    def __init__(self, keymap_text, mode="normal"):
        self.dir = tempfile.mkdtemp(prefix="sh-fakewl-")
        self.path = os.path.join(self.dir, "wayland-test")
        self.srv = socket.socket(socket.AF_UNIX)
        self.srv.bind(self.path)
        self.srv.listen(1)
        self.text, self.mode = keymap_text, mode
        self.th = threading.Thread(target=self.serve, daemon=True)
        self.th.start()

    def serve(self):
        c, _ = self.srv.accept()
        buf = b""
        reg = seat = None

        def send(oid, op, payload=b"", fds=()):
            m = struct.pack("<II", oid, ((8 + len(payload)) << 16) | op) + payload
            if fds:
                socket.send_fds(c, [m], list(fds))
            else:
                c.sendall(m)
        try:
            while True:
                try:
                    d = c.recv(4096)
                except OSError:
                    return
                if not d:
                    return
                buf += d
                while len(buf) >= 8:
                    oid, so = struct.unpack_from("<II", buf)
                    sz, op = so >> 16, so & 0xFFFF
                    if len(buf) < sz:
                        break
                    body, buf = buf[8:sz], buf[sz:]
                    if oid == 1 and op == 1:
                        reg = struct.unpack_from("<I", body)[0]
                        send(reg, 0, struct.pack("<I", 7) + km._wl_str("wl_seat") + struct.pack("<I", 7))
                    elif oid == 1 and op == 0:
                        send(struct.unpack_from("<I", body)[0], 0, struct.pack("<I", 1))
                    elif oid == reg and op == 0:
                        seat = struct.unpack_from("<I", body, len(body) - 4)[0]
                        caps = 1 if self.mode == "nokbd" else 3
                        send(seat, 0, struct.pack("<I", caps))
                        send(seat, 1, km._wl_str("seat0"))
                    elif oid == seat and op == 1:
                        kbd = struct.unpack_from("<I", body)[0]
                        if self.mode == "silent":
                            continue
                        data = self.text.encode() + b"\0"
                        fd = os.memfd_create("km")
                        os.write(fd, data)
                        send(kbd, 0, struct.pack("<II", 1, len(data)), fds=[fd])
                        os.close(fd)
                        send(kbd, 5, struct.pack("<ii", 25, 600))
        finally:
            c.close()

    def close(self):
        self.srv.close()
        shutil.rmtree(self.dir, ignore_errors=True)


def _keymap_text(rmlvo):
    lib = km._xkb()
    ctx = lib.xkb_context_new(0)
    names = km._RuleNames(*(s.encode() if s else None for s in
                            (rmlvo.rules, rmlvo.model, rmlvo.layout, rmlvo.variant, rmlvo.options)))
    k = lib.xkb_keymap_new_from_names(ctx, ctypes.byref(names), 0)
    raw = lib.xkb_keymap_get_as_string(k, 1)
    text = ctypes.string_at(raw).decode()
    km._libc().free(raw)
    lib.xkb_keymap_unref(k)
    lib.xkb_context_unref(ctx)
    return text


class TestWaylandKeymap(unittest.TestCase):
    def run_with(self, mode, rmlvo=km.RMLVO(layout="tr", options="lv3:ralt_switch,compose:rctrl"),
                 timeout=1.0):
        fc = FakeCompositor(_keymap_text(rmlvo), mode)
        try:
            with mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": fc.path}):
                return km.wayland_keymap(timeout=timeout)
        finally:
            fc.close()

    def test_keymap_received_and_identical(self):
        w = self.run_with("normal")
        self.assertEqual(w["seat"], "seat0")
        k = km.build_keymap(text=w["text"], source="wayland")
        self.assertEqual(k.chars, TR.chars)
        self.assertEqual(k.compose, TR.compose)
        self.assertEqual(k.level3_code, TR.level3_code)

    def test_no_keymap_times_out_cleanly(self):
        t0 = time.monotonic()
        with self.assertRaises(km.KeymapSourceError) as cm:
            self.run_with("silent", timeout=0.4)
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertIn("did not send", str(cm.exception))

    def test_seat_without_keyboard(self):
        with self.assertRaises(km.KeymapSourceError) as cm:
            self.run_with("nokbd")
        self.assertIn("no keyboard", str(cm.exception))

    def test_load_keymap_falls_through_to_config(self):
        with mock.patch.object(km, "wayland_keymap", side_effect=km.KeymapSourceError("nope")), \
                mock.patch.object(km, "_detect_rmlvo_chain",
                                  return_value=(km.RMLVO(layout="de", source="t"), None, "")):
            k = km.load_keymap(session="wayland")
        self.assertEqual((k.source, k.layout_name), ("rmlvo", "German"))
        self.assertTrue(any("wayland: nope" in n for n in k.notes))

    def test_load_keymap_wayland_multi_group_with_gnome_group(self):
        text = _keymap_text(km.RMLVO(layout="us,tr"))
        outs = {"sources": "[('xkb', 'us'), ('xkb', 'tr')]", "mru-sources": "[('xkb', 'tr')]"}
        with mock.patch.object(km, "wayland_keymap", return_value={"text": text, "group": None,
                                                                  "seat": "s"}), \
                mock.patch.dict(os.environ, {"STEELHAND_DESKTOP": "gnome"}), \
                mock.patch.object(km.shutil, "which", return_value="/usr/bin/gsettings"), \
                mock.patch.object(km, "_run", side_effect=lambda a, **k: outs.get(a[-1])):
            k = km.load_keymap(session="wayland")
        self.assertEqual((k.source, k.group, k.group_known, k.group_source),
                         ("wayland", 1, True, "gsettings mru-sources"))
        self.assertEqual(k.lookup("ğ").code, 26)


class TestProvider(unittest.TestCase):
    def test_ttl_refresh(self):
        calls = []

        def loader(dev, **kw):
            calls.append(dev)
            return km.build_keymap(km.RMLVO(layout="us" if len(calls) == 1 else "tr"))
        p = km.KeymapProvider(ttl=0.05, loader=loader)
        self.assertEqual(p.get().layout_name, "English (US)")
        self.assertEqual(p.get().layout_name, "English (US)")      # cached
        self.assertEqual(len(calls), 1)
        time.sleep(0.07)
        self.assertEqual(p.get().layout_name, "Turkish")           # layout switched
        self.assertEqual(p.changes, 1)
        self.assertIn("ttl_s", p.info())


class TestControllerNoInjection(unittest.TestCase):
    def test_contract_without_devices(self):
        from steelhand.input import InputController, InputError
        c = InputController()
        ok, why = c.available()
        self.assertIsInstance(ok, bool)
        self.assertIsInstance(why, str)
        self.assertIsNone(c.position())
        for bad in ((float("nan"), 0.5), (1.5, 0.5), ("x", 0.5)):
            with self.assertRaises(InputError):
                c.move(*bad)
        with self.assertRaises(InputError):
            c.button_down("nosuchbutton")
        with self.assertRaises(InputError):
            c.key("ctrl+nosuchkey")
        with self.assertRaises(InputError):
            c.click(0.5, 0.5, modifiers=["hyperdrive"])
        self.assertIsNone(c._ptr)     # validation failed before any device was created
        self.assertIsNone(c._kbd)
        c.release_all()               # safe with no devices
        c.close()
        with self.assertRaises(InputError):
            c.move(0.1, 0.1)
        self.assertTrue(math.isfinite(0.0))

    def test_key_up_releases_what_key_down_pressed(self):
        from steelhand.input import InputController

        class Dev:
            def __init__(self):
                self.ev = []

            def emit(self, events, syn=True):
                self.ev.extend(events)

            def close(self):
                pass
        c = InputController(backend="uinput")
        c._backend = "uinput"
        c._kbd = Dev()
        maps = {"m": TR}
        c._get_keymap = lambda refresh=False: maps["m"]
        c.key_down("i")                   # tr: the 'i' key is evdev 40
        maps["m"] = US                    # user switches layout meanwhile (us: 'i' = 23)
        c.key_up("i")
        self.assertEqual(c._kbd.ev, [(1, 40, 1), (1, 40, 0)])
        self.assertEqual(c._keys_down, [])
        c._kbd = None
        c.close()

    def test_typed_keys_are_never_held_long(self):
        from steelhand import input as inp
        gaps = []
        c = inp.InputController(backend="uinput")
        c._tap_codes = lambda codes, hold=0.0, gap=0.0: gaps.append(gap)
        c._type_stroke(TR.lookup("a"), 1.0, TR)       # delay=1s between chars
        self.assertLessEqual(gaps[0], inp._KEY_HOLD_MAX)
        c.close()

    def test_paste_shortcut_table(self):
        from steelhand.input import paste_shortcut
        for app in ("com.system76.CosmicTerm", "org.gnome.Terminal", "org.gnome.Console", "kitty",
                    "Alacritty", "foot", "org.wezfurlong.wezterm", "org.kde.konsole",
                    "com.mitchellh.ghostty", "xfce4-terminal", "org.gnome.Ptyxis", "st-256color",
                    "terminator", "com.gexperts.Tilix"):
            self.assertEqual(paste_shortcut(app)[0], "ctrl+shift+v", app)
        for app in ("xterm", "URxvt", "UXTerm"):
            self.assertIsNone(paste_shortcut(app)[0], app)
        for app in ("org.gnome.TextEditor", "google-chrome", "firefox", "", None):
            self.assertEqual(paste_shortcut(app)[0], "ctrl+v", app)

    def test_paste_fallback_flow(self):
        from steelhand import input as inp
        clip = {"v": "previous"}
        fake = mock.MagicMock()
        fake.get_text.side_effect = lambda: clip["v"]
        fake.set_text.side_effect = lambda t: clip.update(v=t) or True
        fake.release_owned.side_effect = lambda: clip.update(v=None) or True
        sent = []
        c = inp.InputController(backend="uinput")
        c._backend = "uinput"
        c._get_keymap = lambda refresh=False: TR
        c._tap_codes = lambda codes, hold=0.0, gap=0.0: sent.append((list(codes), clip["v"]))
        with mock.patch.dict(sys.modules, {"steelhand.clipboard": fake}), \
                mock.patch("steelhand.clipboard", fake, create=True), \
                mock.patch.object(inp, "focused_app", return_value=("kitty", "test")), \
                mock.patch.object(inp, "_PASTE_SETTLE", 0):
            self.assertTrue(c._paste_fallback("ж"))
            self.assertEqual(sent, [([29, 42, 47], "ж")])     # ctrl+shift+v while "ж" is owned
            self.assertEqual(clip["v"], "previous")           # restored
            self.assertTrue(c._last_paste["restored"])
            sent.clear()
            with mock.patch.object(inp, "focused_app", return_value=("xterm", "test")):
                self.assertFalse(c._paste_fallback("ж"))      # unsupported: refuse, no keys
            self.assertEqual(sent, [])
            clip["v"] = None                                   # empty / non-text before
            with mock.patch.object(inp, "focused_app", return_value=(None, "unknown")):
                self.assertTrue(c._paste_fallback("😀"))
            self.assertEqual(sent[-1][0], [29, 47])            # ctrl+v
            self.assertEqual(c._last_paste["restored"], "released")
            self.assertIsNone(clip["v"])                      # our chunk not left behind...
            self.assertNotIn(mock.call(""), fake.set_text.call_args_list)   # ...nor an empty-string owner
        c.close()


if __name__ == "__main__":
    unittest.main()


class TestReviewFixes(unittest.TestCase):
    """Dangerous keys (F2), spaces around '+' (F3), a lone capital letter (F15)."""

    def p(self, s, keymap=US):
        c = km.parse_combo(s, keymap)
        return c.mods, c.key

    def test_dangerous_keysyms_and_aliases_refused(self):
        for keymap in (US, TR, None):
            for name in ("XF86PowerOff", "XF86Sleep", "XF86Suspend", "XF86WakeUp", "xf86poweroff",
                         "XF86Hibernate", "XF86Standby", "XF86LogOff", "XF86Switch_VT_1", "XF86_Switch_VT_12",
                         "Terminate_Server", "power", "Power", "poweroff", "shutdown", "sleep", "suspend",
                         "hibernate", "wakeup", "ctrl+XF86PowerOff", "shift+XF86Sleep"):
                with self.assertRaises(km.UnsafeKeyError, msg=(name, keymap and keymap.layout_name)):
                    km.parse_combo(name, keymap)
        for name in ("XF86PowerOff", "XF86Suspend", "power"):
            with self.assertRaises(km.UnsafeKeyError, msg=name):
                km.parse_key_name(name, US)

    def test_dangerous_codes_whatever_the_route(self):
        for code in (116, 142, 143, 205, 356, 408):
            self.assertIsNotNone(km.unsafe_chord([code]), code)
        # a keysym the layout maps onto KEY_POWER is refused by its CODE too
        fake = km.Keymap(rmlvo=km.RMLVO(layout="us"), keysyms={km.keysym_from_name("XF86PowerOff"): km.KeyStroke(116)})
        with mock.patch.object(km, "_unsafe_name_reason", return_value=None):
            with self.assertRaises(km.UnsafeKeyError):
                km.resolve_key_name("XF86PowerOff", fake)

    def test_dangerous_chords_refused(self):
        for combo in ("alt+Print", "alt+Sys_Req", "alt+SysRq", "altgr+Print", "alt+shift+Print", "ctrl+alt+Print",
                      "ctrl+alt+F1", "ctrl+alt+F7", "ctrl+alt+f12", "ctrl+alt+shift+F2", "control+option+F3",
                      "ctrl+alt+Delete", "ctrl+alt+Del", "ctrl+alt+KP_Delete", "ctrl+alt+BackSpace",
                      "ctrl+altgr+F1"):
            with self.assertRaises(km.UnsafeKeyError, msg=combo):
                km.parse_combo(combo, US)
        with self.assertRaisesRegex(km.ComboError, "dangerous"):
            km.parse_combo("alt+Print", US)
        # neighbours stay allowed
        for combo, want in (("Print", ((), 99)), ("shift+Print", (("shift",), 99)), ("ctrl+Print", (("ctrl",), 99)),
                            ("alt+F4", (("alt",), 62)), ("ctrl+F1", (("ctrl",), 59)), ("alt+F2", (("alt",), 60)),
                            ("ctrl+alt+t", (("ctrl", "alt"), 20)), ("ctrl+shift+Delete", (("ctrl", "shift"), 111)),
                            ("ctrl+BackSpace", (("ctrl",), 14)), ("ctrl+alt+Left", (("ctrl", "alt"), 105)),
                            ("super+l", (("super",), 38))):
            self.assertEqual(self.p(combo), want, combo)

    def test_spaces_around_plus(self):
        for spec in ("ctrl + a", "ctrl +a", "ctrl+ a", " ctrl  +  a ", "ctrl+a"):
            self.assertEqual(km.split_combos(spec), ["ctrl+a"], spec)
            self.assertEqual(self.p(spec), (("ctrl",), 30), spec)
        self.assertEqual(km.split_combos("ctrl + a ctrl+c"), ["ctrl+a", "ctrl+c"])
        self.assertEqual(km.split_combos("ctrl + shift + t  Return"), ["ctrl+shift+t", "Return"])
        self.assertEqual(km.split_combos("ctrl + +"), ["ctrl++"])
        self.assertEqual(self.p("ctrl + +"), (("ctrl",), 13))
        self.assertEqual(self.p("+"), ((), 13))                 # unchanged: a lone '+' token
        self.assertEqual(self.p("ctrl++"), (("ctrl",), 13))
        self.assertEqual(self.p("plus"), ((), 13))              # the plus key by name
        self.assertEqual(self.p("ctrl+plus"), (("ctrl",), 13))
        self.assertEqual(self.p("ctrl+plus", TR), (("ctrl",), 5))
        for bad in ("ctrl + a +", "a + b", "ctrl + nosuchkey", "ctrl a"):
            with self.assertRaises(km.ComboError, msg=bad):
                for part in km.split_combos(bad):
                    km.parse_combo(part, US)
                km.parse_combo(bad, US)

    def test_lone_capital_letter_means_shift(self):
        self.assertEqual(self.p("A"), (("shift",), 30))
        self.assertEqual(self.p("a"), ((), 30))
        self.assertEqual(self.p("Z"), (("shift",), 44))
        self.assertEqual(self.p("Ğ", TR), (("shift",), 26))
        self.assertEqual(self.p("ctrl+A"), (("ctrl",), 30))     # inside a combo case is ignored
        self.assertEqual(self.p("shift+A"), (("shift",), 30))
        self.assertEqual(self.p("F"), (("shift",), 33))         # a letter, not F-key
        self.assertEqual(self.p("1"), ((), 2))
        self.assertEqual(self.p("Return"), ((), 28))
