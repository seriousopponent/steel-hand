"""Keyboard layout knowledge via libxkbcommon (ctypes) + key-combo parser.

* ``load_keymap()`` / ``KeymapProvider`` find the keymap the session really uses,
  in this order of preference:

  1. Wayland session: the compositor's own keymap, received like any client
     does (wl_seat.get_keyboard -> wl_keyboard.keymap fd) over the raw socket
     -- exact for GNOME, KDE, sway, Hyprland, COSMIC, ...
  2. X11 session: libxkbcommon-x11 reading the server keymap of our virtual
     device (or the core keyboard) + the active group from the XKB state;
     else ``xkbcomp $DISPLAY -``; else ``setxkbmap -query``.
  3. Desktop configuration (RMLVO): COSMIC xkb_config, GNOME gsettings, KDE
     kxkbrc, sway/Hyprland IPC, ``localectl``, /etc/default/keyboard,
     ``XKB_DEFAULT_*``, finally "us".

* Every group (layout) of the keymap is scanned.  The active group comes from
  X11 XKB state, sway/Hyprland IPC (per device), KDE D-Bus, GNOME mru-sources,
  or ``STEELHAND_XKB_GROUP``.  When several groups exist and the active one
  cannot be known, only characters that come out identically in EVERY group
  are typed directly (the rest goes to the caller's fallback) -- never guessed.
* ``Keymap.lookup(ch)`` -> ``KeyStroke(evdev_code, mods)``;
  ``parse_combo("ctrl+shift+t", keymap)`` -> ``Combo(mods, key)``.

Modifier names used everywhere: "shift", "ctrl", "alt", "super", "altgr".
"""

from __future__ import annotations

import ast
import ctypes
import ctypes.util
import hashlib
import json
import mmap
import os
import re
import select
import shutil
import socket
import struct
import subprocess
import threading
import time
from dataclasses import dataclass, field

# ------------------------------------------------------------ evdev codes --
KEY = {
    "esc": 1, "1": 2, "2": 3, "3": 4, "4": 5, "5": 6, "6": 7, "7": 8, "8": 9, "9": 10,
    "0": 11, "minus": 12, "equal": 13, "backspace": 14, "tab": 15,
    "leftctrl": 29, "enter": 28, "leftshift": 42, "rightshift": 54, "kpasterisk": 55,
    "leftalt": 56, "space": 57, "capslock": 58,
    "f1": 59, "f2": 60, "f3": 61, "f4": 62, "f5": 63, "f6": 64, "f7": 65, "f8": 66,
    "f9": 67, "f10": 68, "numlock": 69, "scrolllock": 70,
    "kp7": 71, "kp8": 72, "kp9": 73, "kpminus": 74, "kp4": 75, "kp5": 76, "kp6": 77,
    "kpplus": 78, "kp1": 79, "kp2": 80, "kp3": 81, "kp0": 82, "kpdot": 83,
    "102nd": 86, "f11": 87, "f12": 88, "kpenter": 96, "rightctrl": 97, "kpslash": 98,
    "sysrq": 99, "rightalt": 100, "home": 102, "up": 103, "pageup": 104, "left": 105,
    "right": 106, "end": 107, "down": 108, "pagedown": 109, "insert": 110, "delete": 111,
    "mute": 113, "volumedown": 114, "volumeup": 115, "power": 116, "kpequal": 117,
    "pause": 119, "kpcomma": 121, "leftmeta": 125, "rightmeta": 126, "compose": 127,
    "stop": 128, "again": 129, "undo": 131, "copy": 133, "open": 134, "paste": 135,
    "find": 136, "cut": 137, "help": 138, "calc": 140, "sleep": 142, "www": 150,
    "mail": 155, "bookmarks": 156, "computer": 157, "back": 158, "forward": 159,
    "nextsong": 163, "playpause": 164, "previoussong": 165, "stopcd": 166,
    "refresh": 173, "f13": 183, "f14": 184, "f15": 185, "f16": 186, "f17": 187,
    "f18": 188, "f19": 189, "f20": 190, "f21": 191, "f22": 192, "f23": 193, "f24": 194,
    "search": 217, "brightnessdown": 224, "brightnessup": 225, "media": 226,
    "micmute": 248,
}
KEYPAD_CODES = {55, 71, 72, 73, 74, 75, 76, 77, 78, 79, 80, 81, 82, 83, 95, 96, 98, 117,
                118, 121, 179, 180}
# The ordinary alphanumeric block of a PC keyboard (ESC..CAPS, 102nd key).
MAIN_BLOCK = set(range(1, 59)) | {86}


def _key_class(evcode: int, symname: str) -> int:
    """Preference class for a physical key producing a char: lower is better."""
    if evcode > 255:
        return 9          # exotic (KEY_EURO, KEY_DOLLAR ...): not on real keyboards
    if evcode in KEYPAD_CODES or symname.startswith("KP_"):
        return 2
    if evcode in MAIN_BLOCK:
        return 0
    return 1

MODIFIER_CODES = {
    "ctrl": KEY["leftctrl"],
    "shift": KEY["leftshift"],
    "alt": KEY["leftalt"],
    "super": KEY["leftmeta"],
    "altgr": KEY["rightalt"],     # level-3 chooser with lv3:ralt_switch (most layouts)
}
MOD_ORDER = ("ctrl", "alt", "super", "shift", "altgr")

MOD_ALIASES = {
    "ctrl": "ctrl", "control": "ctrl", "ctl": "ctrl", "control_l": "ctrl",
    "control_r": "ctrl", "ctrl_l": "ctrl", "ctrl_r": "ctrl", "lctrl": "ctrl", "rctrl": "ctrl",
    "shift": "shift", "shift_l": "shift", "shift_r": "shift", "lshift": "shift",
    "rshift": "shift",
    "alt": "alt", "alt_l": "alt", "option": "alt", "opt": "alt", "lalt": "alt", "meta_l": "super",
    "super": "super", "super_l": "super", "super_r": "super", "win": "super",
    "windows": "super", "cmd": "super", "command": "super", "meta": "super",
    "logo": "super", "hyper": "super",
    "altgr": "altgr", "alt_r": "altgr", "ralt": "altgr", "iso_level3_shift": "altgr",
    "mode_switch": "altgr",
}

# xdotool / X keysym style names (lower-cased) -> evdev code
NAMED_KEYS = {
    "return": 28, "enter": 28, "ret": 28, "kp_enter": 96,
    "escape": 1, "esc": 1,
    "tab": 15, "iso_left_tab": 15,
    "backspace": 14, "back_space": 14, "bksp": 14,
    "delete": 111, "del": 111, "insert": 110, "ins": 110,
    "home": 102, "end": 107,
    "page_up": 104, "pageup": 104, "pgup": 104, "prior": 104,
    "page_down": 109, "pagedown": 109, "pgdn": 109, "pgdown": 109, "next": 109,
    "up": 103, "down": 108, "left": 105, "right": 106,
    "arrowup": 103, "arrowdown": 108, "arrowleft": 105, "arrowright": 106,
    "space": 57, "spacebar": 57,
    "print": 99, "printscreen": 99, "print_screen": 99, "prtsc": 99, "sys_req": 99, "sysrq": 99,
    "menu": 127, "apps": 127, "contextmenu": 127,
    "pause": 119, "break": 119, "scroll_lock": 70, "scrolllock": 70,
    "caps_lock": 58, "capslock": 58, "num_lock": 69, "numlock": 69,
    "kp_add": 78, "kp_subtract": 74, "kp_multiply": 55, "kp_divide": 98,
    "kp_decimal": 83, "kp_equal": 117,
    "kp_0": 82, "kp_1": 79, "kp_2": 80, "kp_3": 81, "kp_4": 75, "kp_5": 76,
    "kp_6": 77, "kp_7": 71, "kp_8": 72, "kp_9": 73,
    # media / XF86
    "xf86audioraisevolume": 115, "volumeup": 115, "volume_up": 115,
    "xf86audiolowervolume": 114, "volumedown": 114, "volume_down": 114,
    "xf86audiomute": 113, "mute": 113, "volumemute": 113,
    "xf86audioplay": 164, "xf86audiopause": 164, "playpause": 164, "play_pause": 164,
    "mediaplaypause": 164,
    "xf86audionext": 163, "medianext": 163, "nexttrack": 163,
    "xf86audioprev": 165, "mediaprev": 165, "prevtrack": 165,
    "xf86audiostop": 166, "mediastop": 166,
    "xf86monbrightnessup": 225, "brightnessup": 225,
    "xf86monbrightnessdown": 224, "brightnessdown": 224,
    "xf86audiomicmute": 248, "micmute": 248,
    "xf86back": 158, "browserback": 158, "xf86forward": 159, "browserforward": 159,
    "xf86reload": 173, "xf86search": 217, "xf86calculator": 140, "xf86mail": 155,
    "xf86homepage": 172, "xf86copy": 133, "xf86paste": 135, "xf86cut": 137,
    "undo": 131, "help": 138, "find": 136,
}
for _i in range(1, 13):
    NAMED_KEYS[f"f{_i}"] = KEY[f"f{_i}"]
for _i in range(13, 25):
    NAMED_KEYS[f"f{_i}"] = KEY[f"f{_i}"]
# bare modifiers used as keys ("super", "shift_l", ...)
for _alias, _mod in MOD_ALIASES.items():
    NAMED_KEYS.setdefault(_alias, MODIFIER_CODES[_mod])
NAMED_KEYS["control_r"] = KEY["rightctrl"]
NAMED_KEYS["shift_r"] = KEY["rightshift"]
NAMED_KEYS["super_r"] = KEY["rightmeta"]

# Characters that, when given as a combo key, should be named rather than
# looked up through the layout.
_CHAR_TO_NAMED = {"\n": 28, "\r": 28, "\t": 15, " ": 57, "\b": 14, "\x1b": 1}



# ------------------------------------------------------- layout discovery --
COSMIC_XKB = os.path.expanduser("~/.config/cosmic/com.system76.CosmicComp/v1/xkb_config")
KXKBRC = os.path.expanduser("~/.config/kxkbrc")
ETC_DEFAULT_KEYBOARD = "/etc/default/keyboard"
EVDEV_LST = ("/usr/share/X11/xkb/rules/evdev.lst", "/usr/share/xkeyboard-config-2/rules/evdev.lst",
             "/usr/share/X11/xkb/rules/base.lst")
VIRTUAL_KEYBOARD_NAME = "Steel Hand Virtual Keyboard"     # must match uinput.create_keyboard
XTEST_KEYBOARD_NAME = "Virtual core XTEST keyboard"


class KeymapSourceError(RuntimeError):
    pass


@dataclass
class RMLVO:
    rules: str = ""
    model: str = ""
    layout: str = "us"        # comma list for several groups ("us,tr")
    variant: str = ""         # comma list aligned with layout
    options: str = ""
    source: str = "default"
    all_layouts: str = "us"

    def __post_init__(self):
        if self.all_layouts == "us" and self.layout != "us":
            self.all_layouts = self.layout

    def key(self):
        return ("rmlvo", self.rules, self.model, self.layout, self.variant, self.options)


def _run(argv: list[str], timeout: float = 2.0, env: dict | None = None) -> str | None:
    exe = shutil.which(argv[0])
    if not exe:
        return None
    try:
        e = dict(os.environ)
        e["LC_ALL"] = "C"
        if env:
            e.update(env)
        p = subprocess.run([exe] + argv[1:], capture_output=True, text=True, timeout=timeout,
                           env=e, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0:
        return None
    return p.stdout


def _ron_field(text: str, name: str) -> str | None:
    m = re.search(rf'\b{name}\s*:\s*(Some\(\s*"((?:[^"\\]|\\.)*)"\s*\)|"((?:[^"\\]|\\.)*)"|None)',
                  text)
    if not m:
        return None
    if m.group(1) == "None":
        return ""
    return m.group(2) if m.group(2) is not None else (m.group(3) or "")


def parse_cosmic(text: str, source: str = COSMIC_XKB) -> RMLVO | None:
    r = RMLVO(source=source)
    for fld in ("rules", "model", "layout", "variant", "options"):
        v = _ron_field(text, fld)
        if v is not None:
            setattr(r, fld, v)
    if not r.layout:
        return None
    r.all_layouts = r.layout
    return r


def _gvariant(text: str | None):
    """Parse the subset of GVariant text gsettings prints for a(ss) / as / u."""
    if text is None:
        return None
    t = text.strip()
    t = re.sub(r"^@[a-z()]+\s+", "", t)
    t = re.sub(r"^uint32\s+", "", t)
    try:
        return ast.literal_eval(t)
    except (ValueError, SyntaxError):
        return None


def _gnome_current_source(ids: list, mru: str | None, current: str | None = None) -> tuple | None:
    """The input source GNOME Shell has active: the first mru-sources entry that is still among
    the sources (gnome-shell rebuilds its MRU list that way: mru-sources keeps entries of
    removed sources until the user switches), else the legacy `current` index, else the first
    source."""
    if not ids:
        return None
    for m in _gvariant(mru) or []:
        if isinstance(m, (tuple, list)) and len(m) == 2 and tuple(m) in ids:
            return tuple(m)
    if current is not None:
        ci = _gvariant(current)
        if isinstance(ci, int) and 0 <= ci < len(ids):
            return ids[ci]
    return ids[0]


def parse_gnome(sources: str | None, mru: str | None, options: str | None,
                current: str | None = None) -> tuple[RMLVO | None, int | None]:
    """org.gnome.desktop.input-sources -> (RMLVO, active group within the keymap).

    GNOME Shell puts at most 4 xkb layouts in one keymap (keyboardManager.js
    MAX_LAYOUTS_PER_GROUP) -- the chunk that contains the current source -- and
    locks the group to the current source's index within that chunk."""
    src = _gvariant(sources)
    if not src:
        return None, None
    xkb = [s[1] for s in src if isinstance(s, (tuple, list)) and len(s) == 2 and s[0] == "xkb"]
    if not xkb:
        return None, None
    cur = _gnome_current_source([tuple(s) for s in src if isinstance(s, (tuple, list)) and len(s) == 2],
                                mru, current) or tuple(src[0])
    group = None
    chunk = xkb[:4]
    if cur[0] == "xkb" and cur[1] in xkb:
        i = xkb.index(cur[1])
        start = (i // 4) * 4
        chunk = xkb[start:start + 4]
        group = i - start
    lays, vars_ = [], []
    for s in chunk:
        lay, _, var = s.partition("+")
        lays.append(lay)
        vars_.append(var)
    opts = _gvariant(options) or []
    r = RMLVO(layout=",".join(lays), variant=",".join(vars_) if any(vars_) else "",
              options=",".join(o for o in opts if isinstance(o, str)), source="gsettings")
    return r, group


def gnome_shell_group(sources: str | None, mru: str | None, n_layouts: int,
                      current: str | None = None) -> int | None:
    """Active group of the keymap GNOME Shell installed, from org.gnome.desktop.input-sources.

    GNOME Shell adds the UI locale's layout to the keymap (keyboardManager.js
    _buildGroupStrings), so a single "tr" source gives the keymap "tr,us".  How it chunks the
    sources changed between releases: gnome-shell 46 uses chunks of 3 and always appends the
    locale layout; gnome-shell 51 fills chunks of up to 4 and appends the locale layout only to
    a chunk that lacks it (keeping a slot free for it).  Which source is the locale's layout is
    not known here, so every model and every locale position is tried; the group is returned
    only when all the models that produce `n_layouts` layouts agree, never a guess."""
    src = _gvariant(sources)
    if not src or n_layouts < 1:
        return None
    ids = [tuple(s) for s in src if isinstance(s, (tuple, list)) and len(s) == 2]
    xkb = [s[1] for s in ids if s[0] == "xkb"]
    if not xkb:
        return None
    cur = _gnome_current_source(ids, mru, current)
    if cur is None or cur[0] != "xkb" or cur[1] not in xkb:
        return None
    i = xkb.index(cur[1])
    found = set()
    # chunks of 4, nothing appended (what parse_gnome models)
    start = (i // 4) * 4
    found.add((len(xkb[start:start + 4]), i - start))
    # gnome-shell 46: chunks of 3, locale layout always appended
    start = (i // 3) * 3
    found.add((len(xkb[start:start + 3]) + 1, i - start))
    # gnome-shell 51: locale-aware chunks of up to 4; locale at any position, or not a source
    for loc in [None] + list(range(len(xkb))):
        group, chunk_of = [], {}
        for j in range(len(xkb)):
            is_loc, has_loc = j == loc, loc in group
            if len(group) == 4 or (len(group) == 3 and not has_loc and not is_loc):
                group = []
            group.append(j)
            chunk_of[j] = group
        chunk = chunk_of[i]
        found.add((len(chunk) + (0 if loc in chunk else 1), chunk.index(i)))
    groups = {g for n, g in found if n == n_layouts}
    return groups.pop() if len(groups) == 1 else None


def _ini_section(text: str, section: str) -> dict:
    out, cur = {}, None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            cur = line[1:-1]
            continue
        if cur == section and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def parse_kxkbrc(text: str) -> RMLVO | None:
    sec = _ini_section(text, "Layout")
    if sec.get("Use", "true").lower() == "false":
        return None
    lays = sec.get("LayoutList", "")
    if not lays:
        return None
    return RMLVO(layout=lays, variant=sec.get("VariantList", ""), options=sec.get("Options", ""),
                 model=sec.get("Model", ""), source=KXKBRC)


def _strip_ident(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def parse_sway_inputs(text: str, device_name: str = VIRTUAL_KEYBOARD_NAME) -> dict | None:
    """swaymsg -t get_inputs -> {"names": [...], "index": int|None, "ours": bool}."""
    try:
        data = json.loads(text)
    except ValueError:
        return None
    kbds = [d for d in data if isinstance(d, dict) and d.get("type") == "keyboard"
            and d.get("xkb_layout_names")]
    if not kbds:
        return None
    want = _strip_ident(device_name)
    ours = [d for d in kbds if _strip_ident(d.get("name", "")) == want]
    d = ours[0] if ours else kbds[0]
    idx = d.get("xkb_active_layout_index")
    return {"names": list(d["xkb_layout_names"]), "index": idx if isinstance(idx, int) else None,
            "ours": bool(ours), "device": d.get("identifier") or d.get("name")}


def parse_hyprctl_devices(text: str, device_name: str = VIRTUAL_KEYBOARD_NAME) -> dict | None:
    """hyprctl devices -j -> {"rmlvo": RMLVO, "active": description, "ours": bool}."""
    try:
        data = json.loads(text)
    except ValueError:
        return None
    kbds = [k for k in (data.get("keyboards") or []) if isinstance(k, dict)]
    if not kbds:
        return None
    want = _strip_ident(device_name)
    ours = [k for k in kbds if _strip_ident(k.get("name", "")) == want]
    k = ours[0] if ours else ([m for m in kbds if m.get("main")] or kbds)[0]
    r = RMLVO(rules=k.get("rules", "") or "", model=k.get("model", "") or "",
              layout=k.get("layout", "") or "us", variant=k.get("variant", "") or "",
              options=k.get("options", "") or "", source="hyprctl")
    idx = k.get("active_layout_index")
    return {"rmlvo": r, "active": k.get("active_keymap") or "",
            "index": idx if isinstance(idx, int) else None, "ours": bool(ours),
            "device": k.get("name")}


def parse_niri_layouts(text: str) -> dict | None:
    """niri msg --json keyboard-layouts -> {"names": [...], "index": int|None}.  niri's layouts are
    global (not per device)."""
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("names"), list):
        return None
    idx = data.get("current_idx")
    return {"names": [str(n) for n in data["names"]],
            "index": idx if isinstance(idx, int) and not isinstance(idx, bool) else None}


def parse_localectl(text: str) -> RMLVO | None:
    f = {}
    for line in text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            f[k.strip()] = v.strip()
    lay = f.get("X11 Layout", "")
    if not lay or lay in ("n/a", "(unset)"):
        return None
    return RMLVO(layout=lay, model=f.get("X11 Model", ""), variant=f.get("X11 Variant", ""),
                 options=f.get("X11 Options", ""), source="localectl")


def parse_shell_vars(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        m = re.match(r'\s*([A-Z_]+)\s*=\s*"?([^"#\n]*)"?', line)
        if m:
            out[m.group(1)] = m.group(2).strip()
    return out


def parse_default_keyboard(text: str, source: str = ETC_DEFAULT_KEYBOARD) -> RMLVO | None:
    v = parse_shell_vars(text)
    if not v.get("XKBLAYOUT"):
        return None
    return RMLVO(layout=v["XKBLAYOUT"], model=v.get("XKBMODEL", ""), variant=v.get("XKBVARIANT", ""),
                 options=v.get("XKBOPTIONS", ""), source=source)


def parse_setxkbmap_query(text: str) -> RMLVO | None:
    f = {}
    for line in text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            f[k.strip()] = v.strip()
    if not f.get("layout"):
        return None
    return RMLVO(rules=f.get("rules", ""), model=f.get("model", ""), layout=f["layout"],
                 variant=f.get("variant", ""), options=f.get("options", ""),
                 source="setxkbmap -query")


def rmlvo_from_env() -> RMLVO | None:
    env = os.environ
    if not env.get("XKB_DEFAULT_LAYOUT"):
        return None
    return RMLVO(rules=env.get("XKB_DEFAULT_RULES", ""), model=env.get("XKB_DEFAULT_MODEL", ""),
                 layout=env["XKB_DEFAULT_LAYOUT"], variant=env.get("XKB_DEFAULT_VARIANT", ""),
                 options=env.get("XKB_DEFAULT_OPTIONS", ""), source="env")


def layouts_from_descriptions(names: list[str], lst_text: str | None = None) -> RMLVO | None:
    """Layout descriptions ("English (US)", "Turkish (F)") -> RMLVO via evdev.lst."""
    if lst_text is None:
        for p in EVDEV_LST:
            try:
                with open(p, encoding="utf-8") as f:
                    lst_text = f.read()
                break
            except OSError:
                continue
    if not lst_text:
        return None
    table: dict[str, tuple[str, str]] = {}
    section = None
    for line in lst_text.splitlines():
        if line.startswith("! "):
            section = line[2:].strip()
            continue
        m = re.match(r"\s+(\S+)\s+(.*\S)", line)
        if not m:
            continue
        code, desc = m.groups()
        if section == "layout":
            table.setdefault(desc, (code, ""))
        elif section == "variant" and ":" in desc:
            lay, d = desc.split(":", 1)
            table.setdefault(d.strip(), (lay.strip(), code))
    lays, vars_ = [], []
    for n in names:
        if n not in table:
            return None
        lays.append(table[n][0])
        vars_.append(table[n][1])
    return RMLVO(layout=",".join(lays), variant=",".join(vars_) if any(vars_) else "",
                 source="layout descriptions")


def session_type() -> str:
    o = os.environ.get("STEELHAND_SESSION_TYPE", "").lower()
    if o in ("wayland", "x11", "tty"):
        return o
    if _wayland_socket_path():
        return "wayland"
    if os.environ.get("DISPLAY"):
        return "x11"
    return "tty"


def desktop() -> str:
    o = os.environ.get("STEELHAND_DESKTOP", "").lower()
    if o:
        return o
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return "hyprland"
    if os.environ.get("SWAYSOCK"):
        return "sway"
    if os.environ.get("NIRI_SOCKET"):
        return "niri"
    toks = re.split(r"[:;]", (os.environ.get("XDG_CURRENT_DESKTOP", "") + ":"
                              + os.environ.get("XDG_SESSION_DESKTOP", "")).lower())
    for t in toks:
        if t == "cosmic":
            return "cosmic"
        if t in ("kde", "plasma"):
            return "kde"
        if t in ("gnome", "ubuntu", "gnome-classic", "pop", "unity", "budgie", "cinnamon"):
            return "gnome" if t != "cinnamon" else "cinnamon"
        if t == "sway":
            return "sway"
        if t == "hyprland":
            return "hyprland"
        if t == "niri":
            return "niri"
    return "unknown"


def detect_rmlvo(path: str = COSMIC_XKB) -> RMLVO:
    """Configured layout from desktop config files/tools (no compositor query).

    ``path`` is the COSMIC config file (tests pass a temp file).  Layout lists
    (several groups) are kept in full."""
    return _detect_rmlvo_chain(cosmic_path=path)[0]


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def _detect_rmlvo_chain(cosmic_path: str = COSMIC_XKB, notes: list | None = None,
                        device_name: str = VIRTUAL_KEYBOARD_NAME) -> tuple[RMLVO, int | None, str]:
    """-> (RMLVO, active group or None, group source)."""
    notes = notes if notes is not None else []
    de = desktop()

    def cosmic():
        t = _read(cosmic_path)
        return (parse_cosmic(t, cosmic_path), None, "") if t else None

    def gnome():
        if not shutil.which("gsettings"):
            return None
        s = _run(["gsettings", "get", "org.gnome.desktop.input-sources", "sources"])
        if s is None:
            return None
        r, g = parse_gnome(s, _run(["gsettings", "get", "org.gnome.desktop.input-sources",
                                    "mru-sources"]),
                           _run(["gsettings", "get", "org.gnome.desktop.input-sources",
                                 "xkb-options"]))
        return (r, g, "gsettings mru-sources") if r else None

    def kde():
        t = _read(KXKBRC)
        r = parse_kxkbrc(t) if t else None
        return (r, None, "") if r else None

    def sway():
        t = _run(["swaymsg", "-t", "get_inputs", "-r"])
        info = parse_sway_inputs(t, device_name) if t else None
        if not info:
            return None
        r = layouts_from_descriptions(info["names"])
        if r:
            r.source = "swaymsg get_inputs"
        return (r, info["index"], "swaymsg") if r else None

    def hypr():
        t = _run(["hyprctl", "devices", "-j"])
        info = parse_hyprctl_devices(t, device_name) if t else None
        return (info["rmlvo"], None, "") if info else None

    def localectl():
        t = _run(["localectl", "status"])
        r = parse_localectl(t) if t else None
        return (r, None, "") if r else None

    def etc_default():
        t = _read(ETC_DEFAULT_KEYBOARD)
        r = parse_default_keyboard(t) if t else None
        return (r, None, "") if r else None

    def env():
        r = rmlvo_from_env()
        return (r, None, "") if r else None

    by_de = {"cosmic": cosmic, "gnome": gnome, "kde": kde, "sway": sway, "hyprland": hypr}
    order = [by_de[de]] if de in by_de else []
    # env first for wlroots-style compositors (they honour XKB_DEFAULT_*)
    order += [env] if de in ("sway", "hyprland", "unknown") else []
    order += [cosmic, gnome, kde, env, localectl, etc_default]
    seen = set()
    for fn in order:
        if fn in seen:
            continue
        seen.add(fn)
        try:
            res = fn()
        except Exception as e:  # noqa: BLE001 - a broken source must not stop the chain
            notes.append(f"{fn.__name__}: {type(e).__name__}: {e}")
            res = None
        if res and res[0]:
            res[0].all_layouts = res[0].layout
            return res
    return RMLVO(source="default"), None, ""


# -------------------------------------------------- Wayland wl_keyboard ----
def _wayland_socket_path() -> str | None:
    disp = os.environ.get("WAYLAND_DISPLAY")
    if not disp:
        return None
    if os.path.isabs(disp):
        path = disp
    else:
        rd = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        path = os.path.join(rd, disp)
    return path if os.path.exists(path) else None


def _wl_str(s: str) -> bytes:
    b = s.encode() + b"\0"
    return struct.pack("<I", len(b)) + b + b"\0" * ((-len(b)) % 4)


def _wl_rstr(body: bytes, off: int):
    n = struct.unpack_from("<I", body, off)[0]
    s = body[off + 4:off + 4 + n - 1].decode("utf-8", "replace") if n else ""
    return s, off + 4 + ((n + 3) & ~3)


def wayland_keymap(timeout: float = 1.0, wait_modifiers: float = 0.0) -> dict:
    """The compositor's keymap, as sent to any client binding wl_keyboard.

    -> {"text": keymap string, "group": int|None (from wl_keyboard.modifiers if the
       compositor happened to send one), "seat": name}.  Raises KeymapSourceError."""
    path = _wayland_socket_path()
    if not path:
        raise KeymapSourceError("no Wayland socket (WAYLAND_DISPLAY unset or missing)")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
    fds: list[int] = []
    try:
        s.settimeout(timeout)
        try:
            s.connect(path)
        except OSError as e:
            raise KeymapSourceError(f"cannot connect to {path}: {e}") from None
        buf = bytearray()
        nid = [1]

        def new_id():
            nid[0] += 1
            return nid[0]

        def send(oid, op, payload=b""):
            s.sendall(struct.pack("<II", oid, ((8 + len(payload)) << 16) | op) + payload)

        deadline = time.monotonic() + timeout

        def pump(handler, stop, until=None):
            """Dispatch events until stop() is true; False on timeout."""
            end = deadline if until is None else min(deadline, until)
            while True:
                while len(buf) >= 8:
                    oid, so = struct.unpack_from("<II", buf, 0)
                    sz = so >> 16
                    if sz < 8:
                        raise KeymapSourceError("corrupt Wayland message")
                    if len(buf) < sz:
                        break
                    body = bytes(buf[8:sz])
                    del buf[:sz]
                    op = so & 0xFFFF
                    if oid == 1 and op == 0:
                        _o, code = struct.unpack_from("<II", body, 0)
                        msg, _ = _wl_rstr(body, 8)
                        raise KeymapSourceError(f"Wayland protocol error {code}: {msg}")
                    handler(oid, op, body)
                    if stop():
                        return True
                if stop():
                    return True
                left = end - time.monotonic()
                if left <= 0:
                    return False
                r, _, _ = select.select([s], [], [], left)
                if not r:
                    return False
                data, newfds, _f, _a = socket.recv_fds(s, 65536, 8)
                if not data:
                    raise KeymapSourceError("compositor closed the connection")
                buf.extend(data)
                fds.extend(newfds)

        reg = new_id()
        send(1, 1, struct.pack("<I", reg))
        cb = new_id()
        send(1, 0, struct.pack("<I", cb))
        seats: list[tuple[int, int]] = []
        done = {"cb": False}

        def on_reg(oid, op, body):
            if oid == reg and op == 0:
                name = struct.unpack_from("<I", body, 0)[0]
                iface, off = _wl_rstr(body, 4)
                if iface == "wl_seat":
                    seats.append((name, struct.unpack_from("<I", body, off)[0]))
            elif oid == cb:
                done["cb"] = True

        if not pump(on_reg, lambda: done["cb"]):
            raise KeymapSourceError("Wayland registry roundtrip timed out")
        if not seats:
            raise KeymapSourceError("compositor advertises no wl_seat")
        sname, sver = seats[0]
        seat = new_id()
        send(reg, 0, struct.pack("<I", sname) + _wl_str("wl_seat")
             + struct.pack("<II", min(sver, 7), seat))
        cb2 = new_id()
        send(1, 0, struct.pack("<I", cb2))
        st = {"caps": None, "name": "", "cb": False, "km": None, "group": None}

        def on_seat(oid, op, body):
            if oid == seat and op == 0:
                st["caps"] = struct.unpack_from("<I", body, 0)[0]
            elif oid == seat and op == 1:
                st["name"] = _wl_rstr(body, 0)[0]
            elif oid == cb2:
                st["cb"] = True

        if not pump(on_seat, lambda: st["cb"]):
            raise KeymapSourceError("wl_seat roundtrip timed out")
        if not (st["caps"] or 0) & 2:
            raise KeymapSourceError("the Wayland seat has no keyboard (yet)")
        kbd = new_id()
        send(seat, 1, struct.pack("<I", kbd))

        def on_kbd(oid, op, body):
            if oid != kbd:
                return
            if op == 0:
                fmt, size = struct.unpack_from("<II", body, 0)
                if not fds:
                    raise KeymapSourceError("wl_keyboard.keymap arrived without an fd")
                fd = fds.pop(0)
                try:
                    if fmt != 1:
                        raise KeymapSourceError(f"compositor sent keymap format {fmt} (not xkb_v1)")
                    if size <= 0 or size > 64 * 1024 * 1024:
                        raise KeymapSourceError(f"implausible keymap size {size}")
                    with mmap.mmap(fd, size, mmap.MAP_PRIVATE, mmap.PROT_READ) as m:
                        st["km"] = m[:size].split(b"\0", 1)[0].decode("utf-8", "replace")
                finally:
                    os.close(fd)
            elif op == 4 and len(body) >= 20:
                st["group"] = struct.unpack_from("<5I", body, 0)[4]

        if not pump(on_kbd, lambda: st["km"] is not None):
            raise KeymapSourceError(
                f"compositor did not send wl_keyboard.keymap within {timeout:.1f}s "
                "(some compositors only send it on keyboard focus)")
        if wait_modifiers > 0:
            pump(on_kbd, lambda: st["group"] is not None, until=time.monotonic() + wait_modifiers)
        if not st["km"].lstrip().startswith("xkb_keymap"):
            raise KeymapSourceError("compositor keymap is not an xkb_keymap text")
        return {"text": st["km"], "group": st["group"], "seat": st["name"]}
    finally:
        for fd in fds:
            try:
                os.close(fd)
            except OSError:
                pass
        s.close()


# ------------------------------------------------------------ X11 XKB ------
class _XIDeviceInfo(ctypes.Structure):
    _fields_ = [("deviceid", ctypes.c_int), ("name", ctypes.c_char_p), ("use", ctypes.c_int),
                ("attachment", ctypes.c_int), ("enabled", ctypes.c_int),
                ("num_classes", ctypes.c_int), ("classes", ctypes.c_void_p)]


_XI_SLAVE_KEYBOARD = 4
_XErrorHandler = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
_x_ignore_errors = _XErrorHandler(lambda d, e: 0)
_x11_libs = None


def _x11():
    """(libX11, libX11-xcb, libXi or None, libxkbcommon-x11) -- raise if missing."""
    global _x11_libs
    if _x11_libs is not None:
        return _x11_libs
    P, I = ctypes.c_void_p, ctypes.c_int
    x = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
    xx = ctypes.CDLL(ctypes.util.find_library("X11-xcb") or "libX11-xcb.so.1")
    try:
        xi = ctypes.CDLL(ctypes.util.find_library("Xi") or "libXi.so.6")
    except OSError:
        xi = None
    kx = ctypes.CDLL(ctypes.util.find_library("xkbcommon-x11") or "libxkbcommon-x11.so.0")
    x.XOpenDisplay.restype, x.XOpenDisplay.argtypes = P, [ctypes.c_char_p]
    x.XCloseDisplay.restype, x.XCloseDisplay.argtypes = I, [P]
    x.XSetErrorHandler.restype, x.XSetErrorHandler.argtypes = P, [P]
    x.XSync.restype, x.XSync.argtypes = I, [P, I]
    x.XQueryExtension.restype = I
    x.XQueryExtension.argtypes = [P, ctypes.c_char_p, ctypes.POINTER(I), ctypes.POINTER(I),
                                  ctypes.POINTER(I)]
    xx.XGetXCBConnection.restype, xx.XGetXCBConnection.argtypes = P, [P]
    if xi is not None:
        xi.XIQueryVersion.restype = I
        xi.XIQueryVersion.argtypes = [P, ctypes.POINTER(I), ctypes.POINTER(I)]
        xi.XIQueryDevice.restype = ctypes.POINTER(_XIDeviceInfo)
        xi.XIQueryDevice.argtypes = [P, I, ctypes.POINTER(I)]
        xi.XIFreeDeviceInfo.restype, xi.XIFreeDeviceInfo.argtypes = None, [P]
    kx.xkb_x11_setup_xkb_extension.restype = I
    kx.xkb_x11_setup_xkb_extension.argtypes = [P, ctypes.c_uint16, ctypes.c_uint16, I, P, P, P, P]
    kx.xkb_x11_get_core_keyboard_device_id.restype = ctypes.c_int32
    kx.xkb_x11_get_core_keyboard_device_id.argtypes = [P]
    kx.xkb_x11_keymap_new_from_device.restype = P
    kx.xkb_x11_keymap_new_from_device.argtypes = [P, P, ctypes.c_int32, I]
    kx.xkb_x11_state_new_from_device.restype = P
    kx.xkb_x11_state_new_from_device.argtypes = [P, P, ctypes.c_int32]
    _x11_libs = (x, xx, xi, kx)
    return _x11_libs


def x11_devices(display: str | None = None) -> list[dict]:
    """XInput2 devices of the X server: [{"id","name","use","attachment","enabled"}]."""
    x, _xx, xi, _kx = _x11()
    if xi is None:
        return []
    dpy = x.XOpenDisplay(display.encode() if display else None)
    if not dpy:
        raise KeymapSourceError(f"cannot open X display {display or os.environ.get('DISPLAY')}")
    old = x.XSetErrorHandler(ctypes.cast(_x_ignore_errors, ctypes.c_void_p))
    try:
        return _xi_devices(x, xi, dpy)
    finally:
        x.XSync(dpy, 0)
        x.XSetErrorHandler(old)
        x.XCloseDisplay(dpy)


def _xi_devices(x, xi, dpy) -> list[dict]:
    I = ctypes.c_int
    op, ev, er = I(), I(), I()
    if not x.XQueryExtension(dpy, b"XInputExtension", ctypes.byref(op), ctypes.byref(ev),
                             ctypes.byref(er)):
        return []
    maj, mnr = I(2), I(0)
    if xi.XIQueryVersion(dpy, ctypes.byref(maj), ctypes.byref(mnr)) != 0:
        return []
    n = I()
    arr = xi.XIQueryDevice(dpy, 0, ctypes.byref(n))     # XIAllDevices
    if not arr:
        return []
    try:
        return [{"id": arr[i].deviceid, "name": (arr[i].name or b"").decode("utf-8", "replace"),
                 "use": arr[i].use, "attachment": arr[i].attachment, "enabled": bool(arr[i].enabled)}
                for i in range(n.value)]
    finally:
        xi.XIFreeDeviceInfo(arr)


def x11_keymap(display: str | None = None, device_name: str | None = None) -> dict:
    """Server keymap of ``device_name`` (a slave keyboard) or the core keyboard
    via libxkbcommon-x11, plus its effective group.
    -> {"text", "group", "device", "device_id"}.  Raises KeymapSourceError."""
    try:
        x, xx, xi, kx = _x11()
    except OSError as e:
        raise KeymapSourceError(f"X11 libraries unavailable: {e}") from None
    lib = _xkb()
    dpy = x.XOpenDisplay(display.encode() if display else None)
    if not dpy:
        raise KeymapSourceError(f"cannot open X display {display or os.environ.get('DISPLAY')!r}")
    old = x.XSetErrorHandler(ctypes.cast(_x_ignore_errors, ctypes.c_void_p))
    ctx = km = state = None
    try:
        conn = xx.XGetXCBConnection(dpy)
        if not conn or not kx.xkb_x11_setup_xkb_extension(conn, 1, 0, 0, None, None, None, None):
            raise KeymapSourceError("X server lacks the XKB extension")
        dev_id, dev_name = kx.xkb_x11_get_core_keyboard_device_id(conn), "core keyboard"
        if dev_id < 0:
            raise KeymapSourceError("no XKB core keyboard device")
        if device_name and xi is not None:
            for d in _xi_devices(x, xi, dpy):
                if d["name"] == device_name and d["use"] == _XI_SLAVE_KEYBOARD:
                    dev_id, dev_name = d["id"], d["name"]
                    break
        ctx = lib.xkb_context_new(0)
        km = kx.xkb_x11_keymap_new_from_device(ctx, conn, dev_id, 0)
        if not km:
            raise KeymapSourceError(f"xkb_x11_keymap_new_from_device({dev_id}) failed")
        state = kx.xkb_x11_state_new_from_device(km, conn, dev_id)
        group = None
        if state:
            group = int(lib.xkb_state_serialize_layout(state, 1 << 7))   # EFFECTIVE
        raw = lib.xkb_keymap_get_as_string(km, 1)
        if not raw:
            raise KeymapSourceError("xkb_keymap_get_as_string failed")
        try:
            text = ctypes.string_at(raw).decode("utf-8", "replace")
        finally:
            _libc().free(raw)
        return {"text": text, "group": group, "device": dev_name, "device_id": dev_id}
    finally:
        if state:
            lib.xkb_state_unref(state)
        if km:
            lib.xkb_keymap_unref(km)
        if ctx:
            lib.xkb_context_unref(ctx)
        x.XSync(dpy, 0)
        x.XSetErrorHandler(old)
        x.XCloseDisplay(dpy)


def _x11_layout_signature(text: str) -> tuple:
    """What decides which character a key gives: the symbols line and the group names."""
    sym = re.findall(r'xkb_symbols\s+"([^"]*)"', text or "")
    names = re.findall(r'name\[(?:Group|group)\d\]\s*=\s*"([^"]*)"', text or "")
    return (tuple(sym), tuple(names))


_NOT_USER_KEYBOARDS = ("xtest", "power button", "sleep button", "video bus", "lid switch")


def x11_user_keyboard(device_name: str, devices: list[dict]) -> dict | None:
    """The user's own keyboard among the X input devices: a slave keyboard that is not ours
    (``device_name``), not an XTEST device and not a button-only device (power / sleep button,
    video bus).  The CORE keyboard is no reference: it takes the keymap of the slave that typed
    last -- after Steel Hand typed, that is ours (measured on i3 4.25: core "us" while the user's
    keyboard and setxkbmap said "tr,us")."""
    cands = [d for d in devices if d.get("use") == _XI_SLAVE_KEYBOARD and d.get("name") != device_name]
    real = [d for d in cands if not any(k in (d.get("name") or "").lower() for k in _NOT_USER_KEYBOARDS)]
    return real[0] if real else None


def wait_x11_device_keymap(device_name: str, display: str | None = None, timeout: float = 1.5,
                           poll: float = 0.05, clock=time.monotonic, sleep=time.sleep,
                           reader=None, reference: str | None = None) -> dict:
    """A keyboard that just appeared on X11 starts with the X server's default keymap; desktops
    (KDE's keyboard daemon, GNOME / Xfce settings daemons) give it the session's layouts a moment
    later.  Typing in between used the wrong layout (Debian 12 Plasma X11, tr,us: a new device
    was "us" for ~0.5 s, then "tr,us"; an 'i' came out as the Turkish dotless 'ı').
    Wait (bounded) until our device's layouts equal the user's keyboard's (``reference``: that
    device's name; by default looked up with x11_user_keyboard(), else the core keyboard).
    -> {"settled": bool, "waited_s", "device": signature, "core": signature (the reference's),
    "reference", "reference_id"}.  Never raises."""
    rd = reader or x11_keymap
    ref_id = None
    if reference is None and reader is None:
        try:
            u = x11_user_keyboard(device_name, x11_devices(display))
        except Exception:  # noqa: BLE001
            u = None
        if u is not None:
            reference, ref_id = u["name"], u["id"]
    t0 = clock()
    dev = core = None
    while True:
        try:
            core = _x11_layout_signature(rd(display, reference)["text"])
            d = rd(display, device_name)
            dev = _x11_layout_signature(d["text"]) if d.get("device") == device_name else None
        except Exception:  # noqa: BLE001 - no X keymap access: nothing to wait for
            return {"settled": False, "waited_s": round(clock() - t0, 3), "device": dev, "core": core,
                    "error": "cannot read the X keymaps"}
        if dev is not None and dev == core:
            return {"settled": True, "waited_s": round(clock() - t0, 3), "device": dev, "core": core,
                    "reference": reference or "core keyboard", "reference_id": ref_id}
        if clock() - t0 >= timeout:
            return {"settled": False, "waited_s": round(clock() - t0, 3), "device": dev, "core": core,
                    "reference": reference or "core keyboard", "reference_id": ref_id}
        sleep(poll)


def x11_assign_device_keymap(device_name: str, display: str | None = None, devices_fn=None,
                             runner=None, source_id: int | None = None) -> dict:
    """Give OUR slave keyboard ``device_name`` the keymap of the user's keyboard (X device
    ``source_id``; None: the core keyboard).

    On X11 without a desktop that configures new keyboards (i3, Openbox via startx), a device
    created after ``setxkbmap`` keeps the X server's default layout for good.  This is what
    ``setxkbmap -device <id>`` / ``xkbcomp -i <id>`` do: read the user's keyboard's keymap
    (``xkbcomp [-i <source>] -xkb $DISPLAY -``) and upload it to that one device.  Only our device is changed (it
    disappears with the process: nothing to restore); the user's devices are never touched.
    -> {"assigned": bool, "device_id", "why"}.  Never raises."""
    import subprocess
    disp = display or os.environ.get("DISPLAY", "")
    exe = shutil.which("xkbcomp")
    if not disp:
        return {"assigned": False, "why": "no X display"}
    if not exe and runner is None:
        return {"assigned": False, "why": "xkbcomp is not installed"}
    try:
        devs = (devices_fn or x11_devices)(display)
    except Exception as e:  # noqa: BLE001
        return {"assigned": False, "why": f"cannot list the X input devices: {e}"}
    ours = [d for d in devs if d.get("name") == device_name and d.get("use") == _XI_SLAVE_KEYBOARD]
    if len(ours) != 1:
        return {"assigned": False, "why": f"{len(ours)} slave keyboards named {device_name!r}"}
    dev_id = int(ours[0]["id"])

    def run(argv, data=None):
        if runner is not None:
            return runner(argv, data)
        e = dict(os.environ, LC_ALL="C", DISPLAY=disp)
        p = subprocess.run([exe] + argv[1:], input=data, capture_output=True, text=True, timeout=5.0,
                           env=e, stdin=None if data is not None else subprocess.DEVNULL)
        return p.returncode, p.stdout, p.stderr

    try:
        rc, src, err = run(["xkbcomp"] + (["-i", str(int(source_id))] if source_id is not None else [])
                           + ["-xkb", disp, "-"])
        if rc != 0 or "xkb_keymap" not in (src or ""):
            return {"assigned": False, "device_id": dev_id,
                    "why": f"xkbcomp could not read the core keymap: {(err or '').strip()[:200]}"}
        rc, _out, err = run(["xkbcomp", "-w", "0", "-i", str(dev_id), "-", disp], src)
    except (OSError, subprocess.SubprocessError) as e:
        return {"assigned": False, "device_id": dev_id, "why": f"xkbcomp failed: {e}"}
    if rc != 0:
        return {"assigned": False, "device_id": dev_id,
                "why": f"xkbcomp -i {dev_id} failed: {(err or '').strip()[:200]}"}
    return {"assigned": True, "device_id": dev_id, "source_id": source_id,
            "why": "the %s keymap uploaded with xkbcomp -i %d" % (
                "core keyboard's" if source_id is None else "X device %d's" % int(source_id), dev_id)}


_libc_h = None


def _libc():
    global _libc_h
    if _libc_h is None:
        _libc_h = ctypes.CDLL(None)
        _libc_h.free.argtypes, _libc_h.free.restype = [ctypes.c_void_p], None
    return _libc_h


# ---------------------------------------------------------- libxkbcommon --
class _RuleNames(ctypes.Structure):
    _fields_ = [(n, ctypes.c_char_p) for n in ("rules", "model", "layout", "variant", "options")]


_lib = None


def _xkb():
    global _lib
    if _lib is not None:
        return _lib
    name = ctypes.util.find_library("xkbcommon") or "libxkbcommon.so.0"
    lib = ctypes.CDLL(name)
    P, U32, I = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
    sig = {
        "xkb_context_new": (P, [I]),
        "xkb_context_unref": (None, [P]),
        "xkb_keymap_new_from_names": (P, [P, ctypes.POINTER(_RuleNames), I]),
        "xkb_keymap_new_from_string": (P, [P, ctypes.c_char_p, I, I]),
        "xkb_keymap_get_as_string": (P, [P, I]),
        "xkb_keymap_unref": (None, [P]),
        "xkb_keymap_min_keycode": (U32, [P]),
        "xkb_keymap_max_keycode": (U32, [P]),
        "xkb_keymap_num_layouts": (U32, [P]),
        "xkb_keymap_num_layouts_for_key": (U32, [P, U32]),
        "xkb_keymap_num_levels_for_key": (U32, [P, U32, U32]),
        "xkb_keymap_key_get_syms_by_level": (I, [P, U32, U32, U32,
                                                  ctypes.POINTER(ctypes.POINTER(U32))]),
        "xkb_keymap_key_get_mods_for_level": (ctypes.c_size_t, [P, U32, U32, U32,
                                                                ctypes.POINTER(U32),
                                                                ctypes.c_size_t]),
        "xkb_keymap_mod_get_index": (U32, [P, ctypes.c_char_p]),
        "xkb_keymap_num_mods": (U32, [P]),
        "xkb_keymap_mod_get_name": (ctypes.c_char_p, [P, U32]),
        "xkb_keymap_layout_get_name": (ctypes.c_char_p, [P, U32]),
        "xkb_keysym_to_utf32": (U32, [U32]),
        "xkb_keysym_from_name": (U32, [ctypes.c_char_p, I]),
        "xkb_keysym_get_name": (I, [U32, ctypes.c_char_p, ctypes.c_size_t]),
        "xkb_state_new": (P, [P]),
        "xkb_state_unref": (None, [P]),
        "xkb_state_update_mask": (I, [P, U32, U32, U32, U32, U32, U32]),
        "xkb_state_key_get_one_sym": (U32, [P, U32]),
        "xkb_state_serialize_layout": (U32, [P, I]),
    }
    optional = {
        # libxkbcommon-compose lives in the same .so; the iterator needs >= 1.6
        "xkb_compose_table_new_from_locale": (P, [P, ctypes.c_char_p, I]),
        "xkb_compose_table_unref": (None, [P]),
        "xkb_compose_table_iterator_new": (P, [P]),
        "xkb_compose_table_iterator_next": (P, [P]),
        "xkb_compose_table_iterator_free": (None, [P]),
        "xkb_compose_table_entry_sequence": (ctypes.POINTER(U32),
                                             [P, ctypes.POINTER(ctypes.c_size_t)]),
        "xkb_compose_table_entry_utf8": (ctypes.c_char_p, [P]),
    }
    for fn, (res, args) in sig.items():
        f = getattr(lib, fn)
        f.restype, f.argtypes = res, args
    for fn, (res, args) in optional.items():
        f = getattr(lib, fn, None)
        if f is not None:
            f.restype, f.argtypes = res, args
    _lib = lib
    return lib


def keysym_name(sym: int) -> str:
    buf = ctypes.create_string_buffer(64)
    n = _xkb().xkb_keysym_get_name(sym, buf, 64)
    return buf.value.decode() if n > 0 else ""


def keysym_from_name(name: str, case_insensitive: bool = False) -> int:
    return _xkb().xkb_keysym_from_name(name.encode(), 1 if case_insensitive else 0)


def keysym_to_char(sym: int) -> str:
    cp = _xkb().xkb_keysym_to_utf32(sym)
    return chr(cp) if cp else ""


@dataclass(frozen=True)
class KeyStroke:
    code: int                      # evdev keycode
    mods: frozenset = frozenset()  # subset of {"shift", "altgr"}
    level: int = 0
    keysym: int = 0


@dataclass
class Keymap:
    rmlvo: RMLVO
    chars: dict = field(default_factory=dict)      # char -> KeyStroke (selected group)
    keysyms: dict = field(default_factory=dict)    # keysym -> KeyStroke (lowest level)
    dead: dict = field(default_factory=dict)       # dead keysym name -> KeyStroke
    compose: dict = field(default_factory=dict)    # char -> tuple[KeyStroke, ...]
    layout_name: str = ""
    level3_code: int = 100                         # key that selects level 3 (AltGr)
    compose_key: int | None = None                 # key producing Multi_key, if any
    # --- provenance / groups -------------------------------------------------
    source: str = "rmlvo"                          # wayland | x11 | xkbcomp | rmlvo
    source_detail: str = ""
    layouts: list = field(default_factory=list)    # layout (group) names
    group: int = 0                                 # group the maps were built for
    group_known: bool = True
    group_source: str = ""
    typing: dict | None = None                     # chars safe in EVERY group (group unknown)
    notes: list = field(default_factory=list)

    @property
    def num_groups(self) -> int:
        return max(1, len(self.layouts))

    def lookup(self, ch: str) -> KeyStroke | None:
        """Stroke for typing ``ch``.  With several groups and an unknown active
        group only characters that are identical in every group are returned."""
        if self.typing is not None:
            return self.typing.get(ch)
        return self.chars.get(ch)

    def code_for_char(self, ch: str) -> int | None:
        """Physical key producing ``ch`` (any level) -- used for combo keys."""
        ks = self.chars.get(ch)
        if ks is None and len(ch) == 1:
            alt = ch.lower() if ch != ch.lower() else ch.upper()
            # only a true case pair: Turkish dotless 'ı' upper-cases to 'I', whose key is 'i' --
            # "ctrl+ı" on a US layout pressed ctrl+i (measured, i3 with the X default layout)
            back = alt.upper() if alt != alt.upper() else alt.lower()
            if len(alt) == 1 and back == ch:
                ks = self.chars.get(alt)
        return ks.code if ks else None

    def info(self) -> dict:
        return {
            "source": self.source, "source_detail": self.source_detail,
            "layouts": list(self.layouts) or [self.layout_name],
            "rmlvo": ({k: getattr(self.rmlvo, k) for k in ("rules", "model", "layout", "variant",
                                                          "options", "source")}
                      if self.source == "rmlvo" else None),
            "num_groups": self.num_groups, "active_group": self.group if self.group_known else None,
            "assumed_group": self.group, "group_known": self.group_known,
            "group_source": self.group_source,
            "mapped_chars": len(self.typing if self.typing is not None else self.chars),
            "compose_chars": len(self.compose), "level3_code": self.level3_code,
            "compose_key": self.compose_key, "notes": list(self.notes),
        }


@dataclass
class _GroupScan:
    keymap: Keymap
    stroke_sym: dict       # (code, mods) -> keysym


@dataclass
class _Compiled:
    key: tuple
    layouts: list
    groups: list           # [_GroupScan]


_COMPILED: dict = {}       # small LRU of compiled+scanned keymaps
_COMPILED_MAX = 8


def _compile(spec_key: tuple, text: str | None, rmlvo: RMLVO) -> _Compiled:
    hit = _COMPILED.get(spec_key)
    if hit is not None:
        return hit
    lib = _xkb()
    ctx = lib.xkb_context_new(0)
    if not ctx:
        raise RuntimeError("xkb_context_new failed")
    try:
        if text is not None:
            km = lib.xkb_keymap_new_from_string(ctx, text.encode(), 1, 0)
            if not km:
                raise RuntimeError("cannot compile the keymap text received from the session")
        else:
            names = _RuleNames(*(s.encode() if s else None for s in
                                 (rmlvo.rules, rmlvo.model, rmlvo.layout, rmlvo.variant,
                                  rmlvo.options)))
            km = lib.xkb_keymap_new_from_names(ctx, ctypes.byref(names), 0)
            if not km:
                raise RuntimeError(f"cannot compile xkb keymap for layout={rmlvo.layout!r} "
                                   f"variant={rmlvo.variant!r} options={rmlvo.options!r}")
        try:
            n = max(1, lib.xkb_keymap_num_layouts(km))
            layouts = []
            for g in range(n):
                nm = lib.xkb_keymap_layout_get_name(km, g)
                layouts.append(nm.decode("utf-8", "replace") if nm else f"group{g + 1}")
            groups = []
            table = _compose_table(lib, ctx)
            try:
                for g in range(n):
                    res, ss = _scan(lib, km, rmlvo, g)
                    res.layouts = layouts
                    res.layout_name = layouts[g]
                    try:
                        res.compose = _scan_compose(lib, table, res) if table else {}
                    except Exception:   # compose is a best-effort extra
                        res.compose = {}
                    groups.append(_GroupScan(res, ss))
            finally:
                if table:
                    lib.xkb_compose_table_unref(table)
        finally:
            lib.xkb_keymap_unref(km)
    finally:
        lib.xkb_context_unref(ctx)
    c = _Compiled(spec_key, layouts, groups)
    if len(_COMPILED) >= _COMPILED_MAX:
        _COMPILED.pop(next(iter(_COMPILED)))
    _COMPILED[spec_key] = c
    return c


def _same_everywhere(c: _Compiled, ks: KeyStroke) -> bool:
    sym = c.groups[0].stroke_sym.get((ks.code, ks.mods))
    return sym is not None and all(g.stroke_sym.get((ks.code, ks.mods)) == sym for g in c.groups)


def _select(c: _Compiled, group: int | None, group_source: str = "") -> Keymap:
    """Keymap view for one group (copy, so callers may annotate it)."""
    import copy
    n = len(c.groups)
    known = group is not None and 0 <= group < n
    if n == 1:
        known, group = True, 0
    g = group if known else 0
    base = c.groups[g].keymap
    k = copy.copy(base)
    k.group, k.group_known = g, known
    k.group_source = group_source if known and n > 1 else ("single group" if n == 1 else "")
    k.notes = []
    k.typing = None
    if not known:
        # several layouts and we cannot tell which one is active: type only what
        # produces the same character in every group (incl. compose sequences)
        k.typing = {ch: ks for ch, ks in base.chars.items() if _same_everywhere(c, ks)}
        k.compose = {ch: seq for ch, seq in base.compose.items()
                     if ch not in k.typing and all(_same_everywhere(c, s) for s in seq)}
        k.notes.append(f"{n} layouts configured and the active one is unknown: typing only "
                       f"the {len(k.typing)} characters common to all of them directly; set "
                       "STEELHAND_XKB_GROUP=<index> to override")
    return k


def build_keymap(rmlvo: RMLVO | None = None, *, text: str | None = None,
                 group: int | None = None, source: str | None = None,
                 group_source: str = "explicit") -> Keymap:
    """Compile a keymap from RMLVO names or a keymap text and scan it.

    With several groups and ``group=None`` the result is in "unknown group"
    mode (see Keymap.lookup)."""
    if text is None:
        rmlvo = rmlvo or detect_rmlvo()
        key = rmlvo.key()
    else:
        rmlvo = rmlvo or RMLVO(source=source or "keymap text")
        key = ("text", hashlib.sha1(text.encode()).hexdigest())
    c = _compile(key, text, rmlvo)
    k = _select(c, group, group_source)
    k.source = source or ("rmlvo" if text is None else "text")
    if text is None:
        k.source_detail = rmlvo.source
    return k


def _key_has_sym(lib, km, evcode: int, sym: int, group: int = 0) -> bool:
    syms_p = ctypes.POINTER(ctypes.c_uint32)()
    kc = evcode + 8
    nl = lib.xkb_keymap_num_layouts_for_key(km, kc)
    if nl == 0:
        return False
    n = lib.xkb_keymap_key_get_syms_by_level(km, kc, group % nl, 0, ctypes.byref(syms_p))
    return n >= 1 and syms_p[0] == sym


def _scan(lib, km, rmlvo: RMLVO, group: int = 0) -> tuple[Keymap, dict]:
    nmods = lib.xkb_keymap_num_mods(km)
    mod_bits: dict[str, int] = {}
    for i in range(nmods):
        n = lib.xkb_keymap_mod_get_name(km, i)
        if n:
            mod_bits[n.decode()] = 1 << i
    shift = mod_bits.get("Shift", 0)
    lock = mod_bits.get("Lock", 0)
    # The level-3 chooser (RALT) conventionally sets Mod5 (LevelThree in newer maps).
    lv3 = mod_bits.get("Mod5", 0) | mod_bits.get("LevelThree", 0)
    ignorable = lock | mod_bits.get("Mod2", 0) | mod_bits.get("NumLock", 0)

    result = Keymap(rmlvo=rmlvo)
    best: dict[str, tuple] = {}
    best_sym: dict[int, tuple] = {}
    stroke_sym: dict[tuple, int] = {}
    syms_p = ctypes.POINTER(ctypes.c_uint32)()
    masks = (ctypes.c_uint32 * 16)()
    for kc in range(lib.xkb_keymap_min_keycode(km), lib.xkb_keymap_max_keycode(km) + 1):
        evcode = kc - 8
        nl = lib.xkb_keymap_num_layouts_for_key(km, kc)
        if evcode <= 0 or nl == 0:
            continue
        lay = group if group < nl else group % nl     # XKB default: wrap out-of-range groups
        for level in range(lib.xkb_keymap_num_levels_for_key(km, kc, lay)):
            n = lib.xkb_keymap_key_get_syms_by_level(km, kc, lay, level, ctypes.byref(syms_p))
            if n != 1:
                continue
            sym = syms_p[0]
            nm = lib.xkb_keymap_key_get_mods_for_level(km, kc, lay, level, masks, 16)
            mods = None
            for i in range(nm):
                m = masks[i]
                if m & ignorable:
                    continue
                if m & ~(shift | lv3):
                    continue
                cand = set()
                if m & shift:
                    cand.add("shift")
                if m & lv3:
                    cand.add("altgr")
                if mods is None or len(cand) < len(mods):
                    mods = cand
            if mods is None:
                continue
            ks = KeyStroke(evcode, frozenset(mods), level, sym)
            stroke_sym.setdefault((evcode, ks.mods), sym)
            symname = keysym_name(sym)
            cls = _key_class(evcode, symname)
            if cls >= 9:
                continue
            rank = (cls, len(mods), level, evcode)
            if sym not in best_sym or rank < best_sym[sym][0]:
                best_sym[sym] = (rank, ks)
            if symname.startswith("dead_"):
                if symname not in result.dead or rank < result.dead[symname][0]:
                    result.dead[symname] = (rank, ks)
                continue
            ch = keysym_to_char(sym)
            if not ch or (ord(ch) < 0x20 and ch not in "\t\r") or ch == "\x7f":
                continue
            if ch not in best or rank < best[ch][0]:
                best[ch] = (rank, ks)
    result.chars = {c: v[1] for c, v in best.items()}
    lv3sym = keysym_from_name("ISO_Level3_Shift")
    # prefer the real Right-Alt key; <LVL3> (evdev 84) is a virtual key
    ralt_level0 = [ks for ks in (best_sym.get(lv3sym, (None, None))[1],) if ks]
    if _key_has_sym(lib, km, KEY["rightalt"], lv3sym, group):
        result.level3_code = KEY["rightalt"]
    elif ralt_level0:
        result.level3_code = ralt_level0[0].code
    multi = keysym_from_name("Multi_key")
    if multi in best_sym:
        result.compose_key = best_sym[multi][1].code
    result.keysyms = {s: v[1] for s, v in best_sym.items()}
    result.dead = {s: v[1] for s, v in result.dead.items()}
    # the text-typing map must not use Return/Tab via keysym '\r'; handled by caller
    result.chars.pop("\r", None)
    return result, stroke_sym


def _compose_locale() -> str:
    for var in ("LC_ALL", "LC_CTYPE", "LANG"):
        v = os.environ.get(var)
        if v:
            return v
    return "C"


def _compose_table(lib, ctx):
    if not getattr(lib, "xkb_compose_table_iterator_new", None):
        return None
    table = lib.xkb_compose_table_new_from_locale(ctx, _compose_locale().encode(), 0)
    if not table:
        table = lib.xkb_compose_table_new_from_locale(ctx, b"en_US.UTF-8", 0)
    return table or None


def _scan_compose(lib, table, keymap: Keymap) -> dict:
    """char -> keystroke sequence using dead keys / the Compose (Multi_key) key.

    Only sequences whose every keysym is reachable on the layout are kept; the
    shortest one wins (dead-key sequences before Multi_key ones on ties)."""
    out: dict[str, tuple] = {}
    it = lib.xkb_compose_table_iterator_new(table)
    try:
        n = ctypes.c_size_t()
        while True:
            e = lib.xkb_compose_table_iterator_next(it)
            if not e:
                break
            u = lib.xkb_compose_table_entry_utf8(e)
            if not u:
                continue
            try:
                ch = u.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if len(ch) != 1 or ch in keymap.chars:
                continue
            seq = lib.xkb_compose_table_entry_sequence(e, ctypes.byref(n))
            strokes = []
            for i in range(n.value):
                ks = keymap.keysyms.get(seq[i])
                if ks is None:
                    break
                strokes.append(ks)
            else:
                first = keysym_name(seq[0])
                kp = sum(1 for s_ in strokes if s_.code in KEYPAD_CODES)
                rank = (kp, len(strokes), 0 if first.startswith("dead_") else 1,
                        sum(len(s.mods) for s in strokes))
                if ch not in out or rank < out[ch][0]:
                    out[ch] = (rank, tuple(strokes))
    finally:
        lib.xkb_compose_table_iterator_free(it)
    return {c: v[1] for c, v in out.items()}


# ------------------------------------------------------- session keymap ----
def _group_override() -> int | None:
    v = os.environ.get("STEELHAND_XKB_GROUP", "").strip()
    return int(v) if v.isdigit() else None


def _match_layout_index(names: list[str], wanted: str) -> int | None:
    if wanted in names:
        return names.index(wanted)
    return None


def active_group(layouts: list[str], device_name: str = VIRTUAL_KEYBOARD_NAME,
                 notes: list | None = None) -> tuple[int | None, str]:
    """Best knowledge of the active group on a Wayland desktop -> (index|None, source).

    (On X11 the group comes with the keymap from the XKB state.)"""
    notes = notes if notes is not None else []
    o = _group_override()
    if o is not None:
        return o, "STEELHAND_XKB_GROUP"
    if len(layouts) <= 1:
        return 0, "single group"
    de = desktop()
    if de == "sway" or os.environ.get("SWAYSOCK"):
        t = _run(["swaymsg", "-t", "get_inputs", "-r"])
        info = parse_sway_inputs(t, device_name) if t else None
        if info and info["index"] is not None:
            if info["names"] == layouts:
                return info["index"], "swaymsg (%s)" % ("our device" if info["ours"] else info["device"])
            notes.append(f"swaymsg layouts {info['names']} differ from the keymap {layouts}")
    if de == "hyprland" or os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        t = _run(["hyprctl", "devices", "-j"])
        info = parse_hyprctl_devices(t, device_name) if t else None
        if info:
            if info["index"] is not None and info["index"] < len(layouts):
                return info["index"], "hyprctl"
            i = _match_layout_index(layouts, info["active"])
            if i is not None:
                return i, "hyprctl active_keymap"
    if de == "niri" or os.environ.get("NIRI_SOCKET"):
        # niri 26.04 sends no wl_keyboard.modifiers group to a client without focus: ask its IPC
        t = _run(["niri", "msg", "--json", "keyboard-layouts"])
        info = parse_niri_layouts(t) if t else None
        if info and info["index"] is not None:
            if info["names"] == layouts:
                return info["index"], "niri msg keyboard-layouts"
            notes.append(f"niri layouts {info['names']} differ from the keymap {layouts}")
    if de == "kde":
        t = _run(["gdbus", "call", "--session", "--dest", "org.kde.keyboard", "--object-path",
                  "/Layouts", "--method", "org.kde.KeyboardLayouts.getLayout"])
        m = re.search(r"\(\s*(?:uint32\s+)?(\d+)\s*,?\s*\)", t or "")
        if m and int(m.group(1)) < len(layouts):
            return int(m.group(1)), "KDE D-Bus org.kde.KeyboardLayouts"
    if de in ("gnome", "cinnamon") and shutil.which("gsettings"):
        s = _run(["gsettings", "get", "org.gnome.desktop.input-sources", "sources"])
        mru = _run(["gsettings", "get", "org.gnome.desktop.input-sources", "mru-sources"])
        if de == "gnome":
            # GNOME Shell's keymap may carry the locale layout too: model its chunking
            g = gnome_shell_group(s, mru, len(layouts))
            if g is not None:
                return g, "gsettings mru-sources"
        else:
            r, g = parse_gnome(s, mru, None)
            if r is not None and g is not None and len(r.layout.split(",")) == len(layouts):
                return g, "gsettings mru-sources"
    return None, ""


def load_keymap(device_name: str = VIRTUAL_KEYBOARD_NAME, *, x11_display: str | None = None,
                session: str | None = None) -> Keymap:
    """The session's real keymap (see module docstring for the chain)."""
    notes: list[str] = []
    sess = session or session_type()
    forced = os.environ.get("STEELHAND_KEYMAP_SOURCE", "").lower()   # wayland|x11|config
    de = desktop()

    def finish(k: Keymap, detail: str) -> Keymap:
        k.source_detail = detail
        k.notes = notes + k.notes
        return k

    if sess == "wayland" and forced in ("", "wayland"):
        try:
            w = wayland_keymap()
            k = build_keymap(RMLVO(source="wayland"), text=w["text"], source="wayland")
            per_dev = None
            if de == "hyprland" or os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
                # Hyprland keeps a keymap per device; trust OUR device's config
                t = _run(["hyprctl", "devices", "-j"])
                per_dev = parse_hyprctl_devices(t, device_name) if t else None
                if per_dev and per_dev["ours"]:
                    k2 = build_keymap(per_dev["rmlvo"], source="hyprctl")
                    if k2.layouts != k.layouts:
                        notes.append("Hyprland: our virtual keyboard has its own keymap "
                                     f"({per_dev['rmlvo'].layout}); using it")
                        k = k2
            g, gsrc = active_group(k.layouts, device_name, notes)
            if g is None and w.get("group") is not None and len(k.layouts) > 1:
                g, gsrc = w["group"], "wl_keyboard.modifiers"
            if g is not None or len(k.layouts) > 1:
                k = build_keymap(k.rmlvo, text=w["text"] if k.source == "wayland" else None,
                                 group=g, source=k.source, group_source=gsrc)
            return finish(k, f"wl_keyboard.keymap (seat {w.get('seat') or '?'})"
                          if k.source == "wayland" else k.rmlvo.source)
        except Exception as e:  # noqa: BLE001
            notes.append(f"wayland: {e}")
    if (sess == "x11" or forced == "x11") and forced in ("", "x11"):
        try:
            x = x11_keymap(x11_display, device_name)
            k = build_keymap(RMLVO(source="x11"), text=x["text"], group=x["group"], source="x11",
                             group_source="XKB state (%s)" % x["device"])
            return finish(k, f"libxkbcommon-x11 device {x['device_id']} ({x['device']})")
        except Exception as e:  # noqa: BLE001
            notes.append(f"x11: {e}")
        env = {"DISPLAY": x11_display} if x11_display else None
        t = _run(["xkbcomp", "-xkb", x11_display or os.environ.get("DISPLAY", ""), "-"], env=env)
        if t and "xkb_keymap" in t:
            try:
                k = build_keymap(RMLVO(source="xkbcomp"), text=t, source="xkbcomp",
                                 group=_group_override(), group_source="STEELHAND_XKB_GROUP")
                return finish(k, "xkbcomp $DISPLAY -")
            except Exception as e:  # noqa: BLE001
                notes.append(f"xkbcomp: {e}")
        t = _run(["setxkbmap", "-query"], env=env)
        r = parse_setxkbmap_query(t) if t else None
        if r:
            k = build_keymap(r, group=_group_override(), source="rmlvo",
                             group_source="STEELHAND_XKB_GROUP")
            return finish(k, r.source)
    r, g, gsrc = _detect_rmlvo_chain(notes=notes, device_name=device_name)
    if g is None:
        o = _group_override()
        g, gsrc = (o, "STEELHAND_XKB_GROUP") if o is not None else (None, "")
    if g is None and len(r.layout.split(",")) > 1:
        g2, gsrc2 = active_group(r.layout.split(","), device_name, notes)
        # names here are codes, not descriptions -- only overrides/indices apply
        if g2 is not None and gsrc2 not in ("single group",):
            g, gsrc = g2, gsrc2
    k = build_keymap(r, group=g, source="rmlvo", group_source=gsrc)
    return finish(k, r.source)


def _identity(k: Keymap) -> tuple:
    return (k.source, tuple(k.layouts), k.group, k.group_known, len(k.chars))


class KeymapProvider:
    """Caches the session keymap; re-detects when older than ``ttl`` seconds
    (compilation is cached by content, so a refresh costs one compositor
    round trip and possibly a tiny IPC call)."""

    def __init__(self, device_name: str = VIRTUAL_KEYBOARD_NAME, ttl: float = 2.0,
                 x11_display: str | None = None, session: str | None = None, loader=None):
        self.device_name = device_name
        self.ttl = ttl
        self.x11_display = x11_display
        self.session = session
        self._loader = loader or load_keymap
        self._km: Keymap | None = None
        self._at = 0.0
        self._lock = threading.Lock()
        self.changes = 0

    def get(self, refresh: bool = False) -> Keymap:
        with self._lock:
            now = time.monotonic()
            if self._km is None or refresh or now - self._at > self.ttl:
                km = self._loader(self.device_name, x11_display=self.x11_display,
                                  session=self.session)
                if self._km is not None and _identity(km) != _identity(self._km):
                    self.changes += 1
                self._km, self._at = km, now
            return self._km

    def invalidate(self):
        with self._lock:
            self._km = None

    def info(self) -> dict:
        km = self.get()
        d = km.info()
        d["age_s"] = round(time.monotonic() - self._at, 3)
        d["ttl_s"] = self.ttl
        return d


def keymap_info() -> dict:
    """Diagnostics: which source the keymap came from, layouts, active group..."""
    try:
        return load_keymap().info()
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}


# ---------------------------------------------------------------- combos --
class ComboError(ValueError):
    pass


class UnsafeKeyError(ComboError):
    """A key or chord that could power off / suspend the machine, reach the kernel's magic
    SysRq handler, switch the virtual terminal or kill the session: never sent."""


# evdev codes that are refused on their own (whatever name or keysym they were reached by)
DANGEROUS_CODES = {
    116: "KEY_POWER (power button)", 142: "KEY_SLEEP (sleep button)", 143: "KEY_WAKEUP",
    205: "KEY_SUSPEND (suspend button)", 356: "KEY_POWER2", 408: "KEY_RESTART",
}
# names refused even where the layout does not map them to a key (lower-cased)
DANGEROUS_NAMES = {
    "power", "poweroff", "power_off", "powerdown", "shutdown", "reboot", "restart", "sleep",
    "suspend", "hibernate", "standby", "wakeup", "wake", "wake_up", "logoff", "logout",
    "xf86poweroff", "xf86powerdown", "xf86sleep", "xf86suspend", "xf86hibernate",
    "xf86standby", "xf86wakeup", "xf86logoff", "terminate_server",
}
_CTRL_CODES = {29, 97}
_ALT_CODES = {56, 100}          # Alt and Right Alt / AltGr (kernel SysRq accepts either)
_SYSRQ_CODE = 99                # KEY_SYSRQ == the Print key
_VT_FKEYS = {59, 60, 61, 62, 63, 64, 65, 66, 67, 68, 87, 88}   # F1..F12


def _unsafe_name_reason(low: str) -> str | None:
    if low in DANGEROUS_NAMES:
        return "power / sleep / session key"
    if re.fullmatch(r"xf86_?switch_?vt_?\d+", low):
        return "virtual-terminal switch"
    return None


def unsafe_chord(codes) -> str | None:
    """Why pressing all of ``codes`` together is refused, or None when it is safe."""
    s = set(codes)
    for c in sorted(s):
        if c in DANGEROUS_CODES:
            return DANGEROUS_CODES[c]
    alt, ctrl = bool(s & _ALT_CODES), bool(s & _CTRL_CODES)
    if alt and _SYSRQ_CODE in s:
        return "Alt+SysRq/Print (the kernel's magic SysRq emergency commands)"
    if ctrl and alt:
        if s & _VT_FKEYS:
            return "Ctrl+Alt+F1..F12 (switches the virtual terminal away from the desktop)"
        if s & {111, 83}:
            return "Ctrl+Alt+Delete (reboot / log-out dialog)"
        if 14 in s:
            return "Ctrl+Alt+BackSpace (can kill the graphical session)"
    return None


def _refuse(what: str, why: str):
    raise UnsafeKeyError(f"refused: {what!r} is a dangerous key or combination ({why}). Steel Hand never "
                         "sends power, sleep, suspend, SysRq, virtual-terminal-switch or "
                         "Ctrl+Alt+Delete/BackSpace keys; ask the human to do it if it is really needed.")


def check_codes_safe(codes, what: str = "this key combination") -> None:
    """Raise UnsafeKeyError if ``codes`` (all held together) form a dangerous chord."""
    why = unsafe_chord(codes)
    if why:
        _refuse(what, why)


@dataclass(frozen=True)
class Combo:
    mods: tuple          # ordered modifier names
    key: int | None      # evdev code of the main key (None = modifiers only)
    text: str = ""

    def codes(self) -> list[int]:
        out = [MODIFIER_CODES[m] for m in self.mods]
        if self.key is not None and self.key not in out:
            out.append(self.key)
        return out


_PLUS_WS = re.compile(r"\s*\+\s*")


def normalize_combo_spec(spec: str) -> str:
    """Drop whitespace around '+': 'ctrl + a' -> 'ctrl+a', 'ctrl + +' -> 'ctrl++'."""
    return _PLUS_WS.sub("+", spec.strip())


def split_combos(spec: str) -> list[str]:
    """'ctrl+a ctrl+c' -> ['ctrl+a', 'ctrl+c'].  Whitespace separates combos; whitespace
    around '+' is ignored ('ctrl + a' is ONE combo, ctrl+a)."""
    return [p for p in normalize_combo_spec(spec).split() if p]


def _split_plus(combo: str) -> list[str]:
    if combo == "+":
        return ["+"]
    parts = combo.split("+")
    # "ctrl++" -> ['ctrl', '', ''] ; "+" as the key
    if len(parts) >= 3 and parts[-1] == "" and parts[-2] == "":
        parts = parts[:-2] + ["+"]
    if any(p == "" for p in parts):
        raise ComboError(f"malformed key combo {combo!r}")
    return parts


def resolve_key_name(name: str, keymap: Keymap | None) -> int:
    """Name -> evdev code.  Named keys map directly; single characters go
    through the layout (no implicit shift/altgr).  Dangerous keys (power, sleep,
    suspend, wake-up, VT switch ...) raise UnsafeKeyError, whatever name reached them."""
    why = _unsafe_name_reason(name.strip().lower())
    if why:
        _refuse(name, why)
    code = _resolve_key_name(name, keymap)
    if code in DANGEROUS_CODES:
        _refuse(name, DANGEROUS_CODES[code])
    return code


def _resolve_key_name(name: str, keymap: Keymap | None) -> int:
    if len(name) == 1:
        if name in _CHAR_TO_NAMED:
            return _CHAR_TO_NAMED[name]
        if keymap is not None:
            code = keymap.code_for_char(name)
            if code is not None:
                return code
        if name.lower() in NAMED_KEYS:
            return NAMED_KEYS[name.lower()]
        raise ComboError(f"character {name!r} is not on the current keyboard layout"
                         f"{' (' + keymap.layout_name + ')' if keymap else ''}")
    low = name.lower()
    if low in NAMED_KEYS:
        return NAMED_KEYS[low]
    # X keysym names: "minus", "bracketleft", "udiaeresis", "XF86AudioPlay", ...
    try:
        sym = keysym_from_name(name) or keysym_from_name(name, case_insensitive=True)
    except OSError:
        sym = 0
    if sym:
        ch = keysym_to_char(sym)
        if ch and keymap is not None and ch not in _CHAR_TO_NAMED:
            code = keymap.code_for_char(ch)
            if code is not None:
                return code
        if keymap is not None and sym in keymap.keysyms:
            return keymap.keysyms[sym].code
    # "U+00E7" / "0x..." style
    m = re.fullmatch(r"(?:u\+|0x)([0-9a-f]{2,6})", low)
    if m and keymap is not None:
        code = keymap.code_for_char(chr(int(m.group(1), 16)))
        if code is not None:
            return code
    raise ComboError(f"unknown key name {name!r}")


def parse_combo(combo: str, keymap: Keymap | None = None) -> Combo:
    """One combo ('ctrl+shift+t', 'Return', 'ctrl + a').  A lone upper-case letter ('A')
    means shift+a; inside a combo letter case is ignored ('ctrl+A' == 'ctrl+a').
    Dangerous keys/chords raise UnsafeKeyError."""
    combo = normalize_combo_spec(combo)
    if not combo:
        raise ComboError("empty key combo")
    if any(ch.isspace() for ch in combo):
        raise ComboError(f"{combo!r} contains spaces: give ONE key combo such as 'ctrl+a' "
                         "(separate several combos with spaces only where a sequence is allowed)")
    parts = _split_plus(combo)
    mods: list[str] = []
    key = None
    for i, p in enumerate(parts):
        last = i == len(parts) - 1
        m = MOD_ALIASES.get(p.lower())
        if m and not last:
            if m not in mods:
                mods.append(m)
            continue
        if not last:
            raise ComboError(f"{p!r} is not a modifier (in combo {combo!r}); "
                             "modifiers are ctrl, shift, alt, super, altgr")
        if m and len(parts) > 1 and p.lower() in MOD_ALIASES:
            # "ctrl+shift" -> modifiers only
            if m not in mods:
                mods.append(m)
            key = None
            if p.lower() in ("control_r", "shift_r", "super_r"):
                key = NAMED_KEYS[p.lower()]
                mods.remove(m)
            continue
        key = resolve_key_name(p, keymap)
        if len(parts) == 1 and len(p) == 1 and p.isupper() and p.lower() != p:
            mods.append("shift")        # key "A" -> shift+a (a capital A)
    mods.sort(key=MOD_ORDER.index)
    c = Combo(tuple(mods), key, combo)
    check_codes_safe(c.codes(), combo)
    return c


def parse_key_name(name: str, keymap: Keymap | None = None) -> int:
    """Single key (incl. bare modifiers) -> evdev code, for key_down/key_up."""
    name = name.strip()
    if not name:
        raise ComboError("empty key name")
    if "+" in name and name != "+":
        raise ComboError(f"{name!r} is a combo; key_down/key_up take a single key name")
    m = MOD_ALIASES.get(name.lower())
    if m and name.lower() not in NAMED_KEYS:
        return MODIFIER_CODES[m]
    return resolve_key_name(name, keymap)
