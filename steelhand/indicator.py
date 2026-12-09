"""On-screen "AI is controlling this computer" indicator for Steel Hand.

Runs as a detached helper process owned by the MCP server
(``python3 -m steelhand.indicator``); the server talks to it with newline-delimited
JSON on the helper's stdin/stdout (see ``Client`` at the bottom of this file).

What the human sees while the AI acts:
  * a soft glowing border around every monitor, gently "breathing";
  * a small pill-shaped banner (top centre by default) "Steel Hand - AI is controlling
    this computer - <what it is doing>" with a Stop button;
  * a short ripple wherever the AI clicked / scrolled / dropped;
  * a small steel pointing hand at the AI's pointer while it moves, clicks, drags or scrolls
    ({"t":"hand","x":nx,"y":ny[,"press":1]} from the server, one per glide step (capped at HAND_RATE_HZ
    per second), dropped rather than waited for; "press" = a click: the hand dips to 0.9 and back).
Clicking Stop creates the kill-switch file (STEELHAND_STOP_FILE, else
$XDG_CONFIG_HOME/steel-hand/STOP, default ~/.config/steel-hand/STOP) and tells the server at
once; the banner turns red ("stopped by you") and offers *press-and-hold 1 s* to resume (which
deletes the file).  If the file cannot be written the stop still holds (the server keeps an
in-memory latch until the human resumes) and the banner says so.
Everything except the button passes input through to the apps underneath.

Backends (first that works):
  wayland-layer-shell  raw Wayland client (steelhand._wl) on zwlr_layer_shell_v1, OVERLAY
                       layer, exclusive zone -1, wl_shm buffers drawn with cairo, fractional
                       scale via wp_fractional_scale_v1 + wp_viewporter, pulse/fade through
                       wp_alpha_modifier_v1 (no redraw).  COSMIC, sway, Hyprland, KDE, niri, ...
  x11-overlay          GTK3 override-redirect popup windows with an XShape input region
                       (ARGB + glow with a compositing manager, opaque thin strips without).
  notification         org.freedesktop.Notifications (critical/resident, "Stop" action)
                       where no overlay is possible (GNOME Wayland, ...).

Screenshots stay clean: before every capture the server sends {"t":"hide"} and waits (hard
timeout) for {"t":"hidden"}; the helper makes every surface invisible, waits until the
compositor has processed it (wl_display.sync + frame callback, capped) and acks; after the
capture the server sends {"t":"show"}.  The helper exits on stdin EOF, on parent death
(PR_SET_PDEATHSIG + ppid polling) and on {"t":"quit"}.

GNOME Shell (notification backend): a critical banner with Stop would sit over the top centre of
the screen for as long as the AI works (GNOME never auto-hides critical banners, and auto-hides
normal ones only after user activity and while the pointer is not on them).  So at the start of a
control session (and on every state change) the helper shows that banner for
STEELHAND_INDICATOR_BANNER_S (default 3 s), then closes it and posts the same text with Stop as a
low-urgency notification: GNOME never shows a banner for low urgency, keeps it in the message tray
(the clock menu, Stop under the expand arrow) and marks the clock with a dot.  While the banner is
up the helper answers the server's {"t":"sync"} only when it is gone ({"t":"clear"}), and the server
neither acts nor captures before that.

Environment: STEELHAND_INDICATOR=auto|0|off|notify, STEELHAND_INDICATOR_IDLE_S (default 8),
STEELHAND_INDICATOR_COLOR (#rrggbb), STEELHAND_INDICATOR_POSITION=top|bottom,
STEELHAND_INDICATOR_BANNER_S (GNOME notification banner time, default 3, 0 = tray only),
STEELHAND_INDICATOR_HAND=0 (no steel hand at the pointer).
Only stdlib is imported at module level; cairo / gi are imported lazily.
"""
from __future__ import annotations

import contextlib
import ctypes
import json
import math
import mmap
import os
import select
import signal
import struct
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

# --------------------------------------------------------------------------- tunables
IDLE_DEFAULT_S = 8.0
FADE_S = 0.6
STOPPED_S = 30.0          # how long the "stopped by you" banner stays up
HOLD_S = 1.0              # press-and-hold time for Resume
RIPPLE_S = 0.38
PULSE_PERIOD_S = 2.4     # one "breath" of the border after each action, then a static frame
PULSE_FPS = 8            # (a continuous pulse costs the compositor ~6% of a core at 175%: not worth it)
ANIM_FPS = 30
CAPTURE_AUTOSHOW_S = 90.0  # helper re-shows by itself if the server never says "show" (>= the
                          # longest capture timeout: a first portal capture may take 75 s)
FRAME_WAIT_S = 0.06       # max wait for the compositor's frame callback after hiding
X11_SETTLE_S = 0.04       # X11: let the windows underneath repaint after unmapping
HIDE_TIMEOUT_S = 0.15     # server side: hard cap on the hide handshake
STARTUP_TIMEOUT_S = 3.0   # server side: wait for the helper's "ready"
SEND_TIMEOUT_S = 0.25     # server side: a command that cannot be written this fast = stuck helper
LOG_MAX_BYTES = 1 << 20   # indicator.log is rotated (one .1 generation) beyond this
NOTIFY_MIN_IDLE_S = 60.0  # notification mode: do not re-pop a critical notification every few seconds
GNOME_BANNER_S = 3.0      # GNOME Shell: how long the session-start banner stays before it is moved to the tray
BANNER_SETTLE_S = 0.15    # after closing that banner: let the compositor drop it before the AI acts / captures
BANNER_WAIT_PAD_S = 2.0   # server side: the banner wait gives up after banner_s + this

# geometry (logical pixels)
BORDER_T = 22   # strip thickness: crisp core line + inner glow
CORE_W = 3
OPAQUE_T = 5    # X11 without compositing manager: solid strips
BANNER_H = 34
BANNER_MARGIN = 4
BTN_H = 24
HITBOX_PAD = 4
RIPPLE_SIZE = 84
FONT_PX = 13
GLYPH_PX = 16    # the steel-hand glyph at the start of the banner
STOP_GLYPH = 8   # the rounded "stop" square before the Stop label
STOP_GAP = 6

# the steel hand at the AI's pointer ("AI cursor")
HAND_PX = 34              # drawn height (tilted hand, fingertip to cuff)
HAND_TILT = -0.50         # radians: the index finger points up-left
HAND_SURF = 52            # square surface it is drawn on (room for glow and shadow)
HAND_TIP_AT = (8, 7)      # where the fingertip sits inside that surface (unclamped)
HAND_NUDGE = (2, 1)       # fingertip offset from the pointer: touches it, the system cursor stays readable
HAND_PRESS_S = 0.16       # one press (down to HAND_PRESS_SCALE and back) on a click
HAND_PRESS_SCALE = 0.9
# server side: at most this many position updates per second.  Above the glide's step rate
# (steelhand.input._GLIDE_HZ = 120) so EVERY glide step is sent: at 30/s the hand showed a position up
# to 33 ms old and trailed a fast glide by 30..130 px; the cap only thins bursts.
HAND_RATE_HZ = 240
STEEL_LIGHT = (0xE9 / 255.0, 0xED / 255.0, 0xF2 / 255.0)
STEEL_MID = (0x9A / 255.0, 0xA4 / 255.0, 0xB1 / 255.0)
STEEL_DARK = (0x4B / 255.0, 0x55 / 255.0, 0x63 / 255.0)
STEEL_LINE = (0x1B / 255.0, 0x1F / 255.0, 0x26 / 255.0)

NAMESPACE = "steel-hand-indicator"
STOPPED_RGB = (229 / 255.0, 72 / 255.0, 77 / 255.0)   # #E5484D
DEFAULT_RGB = (1.0, 122 / 255.0, 26 / 255.0)          # #FF7A1A

HIDDEN, ACTIVE, FADING, STOPPED = "hidden", "active", "fading", "stopped"


class Unavailable(Exception):
    pass


# --------------------------------------------------------------------------- config
def _truthy(v) -> bool:
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def mode() -> str:
    """'off' | 'notify' | 'auto'."""
    v = os.environ.get("STEELHAND_INDICATOR", "").strip().lower()
    if v in ("0", "off", "false", "no", "none", "disabled"):
        return "off"
    if v in ("notify", "notification", "notifications"):
        return "notify"
    return "auto"


def idle_seconds() -> float:
    try:
        v = float(os.environ.get("STEELHAND_INDICATOR_IDLE_S", IDLE_DEFAULT_S))
    except ValueError:
        v = IDLE_DEFAULT_S
    return max(1.0, min(3600.0, v)) if math.isfinite(v) else IDLE_DEFAULT_S


def banner_seconds() -> float:
    """GNOME notification mode: seconds the session-start banner stays (0 = straight to the tray)."""
    try:
        v = float(os.environ.get("STEELHAND_INDICATOR_BANNER_S", GNOME_BANNER_S))
    except ValueError:
        return GNOME_BANNER_S
    return min(30.0, max(0.0, v)) if math.isfinite(v) else GNOME_BANNER_S


def position() -> str:
    return "bottom" if os.environ.get("STEELHAND_INDICATOR_POSITION", "").strip().lower() == "bottom" else "top"


def hand_enabled() -> bool:
    """STEELHAND_INDICATOR_HAND=0 turns the steel hand at the AI's pointer off (default on)."""
    v = os.environ.get("STEELHAND_INDICATOR_HAND", "").strip().lower()
    return v not in ("0", "off", "false", "no", "none", "disabled")


def parse_color(s, default=DEFAULT_RGB):
    """'#rrggbb' | 'rrggbb' | '#rgb' | 'r,g,b' (0-255) -> (r, g, b) floats; default on garbage."""
    if not s:
        return default
    s = str(s).strip()
    try:
        if "," in s:
            parts = [float(p) for p in s.split(",")]
            if len(parts) == 3 and all(0 <= p <= 255 for p in parts):
                return tuple(p / 255.0 for p in parts)
            return default
        h = s.lstrip("#")
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        if len(h) == 6:
            return tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
    except ValueError:
        pass
    return default


def accent() -> tuple:
    return parse_color(os.environ.get("STEELHAND_INDICATOR_COLOR"))


def lang() -> str:
    for var in ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE"):
        v = os.environ.get(var, "")
        if v:
            return "tr" if v.lower().startswith("tr") else "en"
    return "en"


def default_stop_path() -> str:
    """STEELHAND_STOP_FILE, else $XDG_CONFIG_HOME/steel-hand/STOP (default ~/.config/steel-hand/STOP)."""
    from . import env
    return env.default_stop_file()


def env_disabled() -> bool:
    return _truthy(os.environ.get("STEELHAND_DISABLED"))


STRINGS = {
    "en": {
        "brand": "Steel Hand",
        "active": "AI is controlling this computer",
        "stop": "Stop",
        "stopped_user": "Stopped by you · AI control is off",
        "stopped_user_nofile": "Stopped by you · AI control is off (stop file could not be saved)",
        "stopped_file": "AI control is off (stop file present)",
        "disabled": "AI control is disabled (STEELHAND_DISABLED)",
        "resume": "Hold to resume",
        "notify_summary": "Steel Hand: AI is controlling this computer",
        "notify_body": "Press Stop to halt it immediately. Kill switch: create {stop}",
        "notify_stopped": "Steel Hand stopped · AI control is off",
        "notify_stopped_body": "Delete {stop} to allow AI control again.",
        "hints": {
            "click": "clicking", "double_click": "double-clicking", "right_click": "right-clicking",
            "move": "moving the pointer", "drag": "dragging", "down": "pressing the mouse button",
            "up": "releasing the mouse button", "scroll": "scrolling", "type": "typing",
            "key": "pressing keys", "hold_key": "holding a key", "wait": "waiting",
            "open_app": "opening an app", "open_path": "opening a file or link",
            "focus_window": "switching windows", "clipboard_write": "writing to the clipboard",
            "clipboard_read": "reading the clipboard", "resumed": "resumed",
            "stop_failed": "STOP FAILED",
        },
    },
    "tr": {
        "brand": "Steel Hand",
        "active": "AI bilgisayarı kontrol ediyor",
        "stop": "Durdur",
        "stopped_user": "Sizin tarafınızdan durduruldu · AI kontrolü kapalı",
        "stopped_user_nofile": "Sizin tarafınızdan durduruldu · AI kontrolü kapalı (STOP dosyası yazılamadı)",
        "stopped_file": "AI kontrolü kapalı (STOP dosyası mevcut)",
        "disabled": "AI kontrolü devre dışı (STEELHAND_DISABLED)",
        "resume": "Devam için basılı tutun",
        "notify_summary": "Steel Hand: AI bilgisayarı kontrol ediyor",
        "notify_body": "Hemen durdurmak için Durdur'a basın. Acil durdurma: {stop} dosyasını oluşturun",
        "notify_stopped": "Steel Hand durduruldu · AI kontrolü kapalı",
        "notify_stopped_body": "AI kontrolüne yeniden izin vermek için {stop} dosyasını silin.",
        "hints": {
            "click": "tıklıyor", "double_click": "çift tıklıyor", "right_click": "sağ tıklıyor",
            "move": "imleci taşıyor", "drag": "sürüklüyor", "down": "fare tuşuna basıyor",
            "up": "fare tuşunu bırakıyor", "scroll": "kaydırıyor", "type": "yazıyor",
            "key": "tuşlara basıyor", "hold_key": "tuşu basılı tutuyor", "wait": "bekliyor",
            "open_app": "uygulama açıyor", "open_path": "dosya/bağlantı açıyor",
            "focus_window": "pencereye geçiyor", "clipboard_write": "panoya yazıyor",
            "clipboard_read": "panoyu okuyor", "resumed": "devam ediyor",
            "stop_failed": "DURDURMA BAŞARISIZ",
        },
    },
}
POINTER_KINDS = ("click", "double_click", "right_click", "move", "drag", "down", "up", "scroll")
MAX_DETAIL = 24


def strings(lng: str | None = None) -> dict:
    return STRINGS.get(lng or lang(), STRINGS["en"])


def hint_text(kind, detail, S) -> str:
    if not kind:
        return ""
    h = S["hints"].get(kind, "")
    if h and detail:
        d = str(detail)
        if len(d) > MAX_DETAIL:
            d = d[:MAX_DETAIL - 1] + "…"
        h = "%s: %s" % (h, d)
    return h


# --------------------------------------------------------------------------- kill-switch file
def engage_stop(path: str) -> bool:
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write("stopped by the user via the Steel Hand on-screen indicator at %s\n"
                    % datetime.now(timezone.utc).isoformat(timespec="seconds"))
        return True
    except OSError:
        return False


def clear_stop(path: str) -> bool:
    try:
        os.remove(path)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------- geometry (pure)
def buffer_px(logical: int, scale120: int) -> int:
    """Buffer size for a surface of `logical` px at a fractional scale given in 120ths
    (wp_fractional_scale_v1: round half away from zero)."""
    return max(1, int(math.floor(logical * scale120 / 120.0 + 0.5)))


def strip_rect(side: str, W: int, H: int, T: int = BORDER_T) -> tuple:
    """Output-local logical rectangle (x, y, w, h) of one border strip."""
    T = min(T, W // 2, H // 2)
    return {"top": (0, 0, W, T), "bottom": (0, H - T, W, T),
            "left": (0, T, T, max(1, H - 2 * T)), "right": (W - T, T, T, max(1, H - 2 * T))}[side]


SIDES = ("top", "bottom", "left", "right")


def banner_layout(text_w: float, btn_label_w: float, out_w: int) -> dict:
    """Banner geometry (logical px, relative to the banner): w, h, text_x, text_w, btn (x, y, w, h),
    glyph (centre of the steel-hand glyph).  ``btn_label_w``: the widest button content (label, plus
    the stop glyph where there is one).  The single source of the banner's geometry: the Stop
    hit-box the server refuses pointer actions on is derived from ``btn`` (hitbox_rect)."""
    h = BANNER_H
    pad = 13
    glyph_cx = pad + GLYPH_PX / 2.0
    text_x = pad + GLYPH_PX + 8
    inset = (h - BTN_H) // 2
    bw = int(math.ceil(btn_label_w)) + 2 * 12
    text_w = int(math.ceil(text_w))
    w = text_x + text_w + 14 + bw + inset
    maxw = max(160, out_w - 32)
    if w > maxw:
        text_w = max(40, text_w - (w - maxw))
        w = text_x + text_w + 14 + bw + inset
    btn = (w - inset - bw, inset, bw, BTN_H)
    return {"w": int(w), "h": h, "text_x": text_x, "text_w": text_w, "btn": btn, "glyph": (glyph_cx, h / 2.0)}


def banner_origin(out_w: int, out_h: int, bw: int, bh: int, pos: str = "top") -> tuple:
    """Where a layer surface anchored to one edge (centred) lands, output-local."""
    x = (out_w - bw) // 2
    y = BANNER_MARGIN if pos != "bottom" else out_h - BANNER_MARGIN - bh
    return x, y


def banner_area(geom, workarea) -> tuple:
    """X11: the part of a monitor the banner is placed in -- its work area (without the struts of
    top / bottom panels) when the window manager reports a sane one, else the whole monitor.
    GNOME Shell on Xorg takes every click on its top bar for itself, even over an override-redirect
    window stacked above it: a banner drawn there showed a Stop button nobody could press (Ubuntu
    24.04).  (Wayland layer surfaces already avoid other surfaces' exclusive zones.)"""
    gx, gy, gw, gh = geom
    try:
        wx, wy, ww, wh = (int(v) for v in workarea)
    except (TypeError, ValueError):
        return tuple(geom)
    x0, y0 = max(gx, wx), max(gy, wy)
    x1, y1 = min(gx + gw, wx + ww), min(gy + gh, wy + wh)
    if x1 - x0 < gw * 0.5 or y1 - y0 < gh * 0.5:
        return tuple(geom)                 # nonsense or a work area of another monitor
    return (x0, y0, x1 - x0, y1 - y0)


def union_rect(rects) -> tuple | None:
    rects = [r for r in rects if r and r[2] > 0 and r[3] > 0]
    if not rects:
        return None
    x0 = min(r[0] for r in rects)
    y0 = min(r[1] for r in rects)
    x1 = max(r[0] + r[2] for r in rects)
    y1 = max(r[1] + r[3] for r in rects)
    return (x0, y0, x1 - x0, y1 - y0)


def to_norm(rect, union) -> list:
    """Global logical rect (x, y, w, h) -> normalized [x0, y0, x1, y1] in screenshot space (clamped)."""
    ux, uy, uw, uh = union
    x, y, w, h = rect
    c = lambda v: round(min(1.0, max(0.0, v)), 6)  # noqa: E731
    return [c((x - ux) / uw), c((y - uy) / uh), c((x + w - ux) / uw), c((y + h - uy) / uh)]


def from_norm(nx: float, ny: float, union) -> tuple:
    ux, uy, uw, uh = union
    return ux + nx * uw, uy + ny * uh


def hitbox_rect(out_rect, lay: dict, pos: str = "top", pad: int = HITBOX_PAD) -> tuple:
    """Global logical rect of an output's Stop/Resume button, padded."""
    ox, oy, ow, oh = out_rect
    bx, by = banner_origin(ow, oh, lay["w"], lay["h"], pos)
    x, y, w, h = lay["btn"]
    return (ox + bx + x - pad, oy + by + y - pad, w + 2 * pad, h + 2 * pad)


def in_box(nx: float, ny: float, box) -> bool:
    return box[0] <= nx <= box[2] and box[1] <= ny <= box[3]


def ripple_origin(lx: float, ly: float, out_w: int, out_h: int, size: int = RIPPLE_SIZE) -> tuple:
    """Top-left (output-local) of the ripple surface kept fully on the output, and the ripple
    centre inside it."""
    sx = int(round(min(max(0, lx - size / 2.0), max(0, out_w - size))))
    sy = int(round(min(max(0, ly - size / 2.0), max(0, out_h - size))))
    return sx, sy, lx - sx, ly - sy


def ring_rects(cx: float, cy: float, r_out: float, r_in: float) -> list:
    """Row spans approximating an annulus (for an X11 bounding shape without ARGB)."""
    out = []
    r_out = max(1.0, r_out)
    r_in = max(0.0, min(r_in, r_out - 1))
    for dy in range(-int(r_out), int(r_out) + 1):
        y = int(round(cy + dy))
        xo = math.sqrt(max(0.0, r_out * r_out - dy * dy))
        if abs(dy) < r_in:
            xi = math.sqrt(max(0.0, r_in * r_in - dy * dy))
            out.append((int(round(cx - xo)), y, max(1, int(round(xo - xi))), 1))
            out.append((int(round(cx + xi)), y, max(1, int(round(xo - xi))), 1))
        else:
            out.append((int(round(cx - xo)), y, max(1, int(round(2 * xo))), 1))
    return out


def pill_rects(w: int, h: int) -> list:
    """Row spans of a w x h pill (rounded ends), for an X11 bounding shape."""
    r = h / 2.0
    out = []
    for y in range(h):
        dy = abs(y + 0.5 - r)
        dx = r - math.sqrt(max(0.0, r * r - dy * dy))
        x0 = int(math.floor(dx))
        out.append((x0, y, max(1, w - 2 * x0), 1))
    return out


def hand_origin(lx: float, ly: float, out_w: int, out_h: int, size: int = HAND_SURF) -> tuple:
    """Pointer at output-local (lx, ly) -> top-left (output-local) of the hand surface, kept on the
    output, and the fingertip (the hot spot) inside that surface.  The fingertip snaps to whole pixels,
    so away from the output's edges it sits at HAND_TIP_AT whatever the position: a glide step is a
    move of the surface, never a repaint (sub-pixel tips repainted the hand on ~9 of 10 steps)."""
    tx, ty = round(lx) + HAND_NUDGE[0], round(ly) + HAND_NUDGE[1]
    sx = int(round(min(max(0, tx - HAND_TIP_AT[0]), max(0, out_w - size))))
    sy = int(round(min(max(0, ty - HAND_TIP_AT[1]), max(0, out_h - size))))
    return sx, sy, tx - sx, ty - sy


def output_at(gx: float, gy: float, rects) -> int | None:
    """Index of the output (global logical rect) containing the point, None if it is in no output."""
    for i, r in enumerate(rects):
        if r and r[0] <= gx < r[0] + r[2] and r[1] <= gy < r[1] + r[3]:
            return i
    return None


def press_scale(dt: float) -> float:
    """Scale of the hand ``dt`` s after a click: down to HAND_PRESS_SCALE and back over HAND_PRESS_S."""
    if not 0.0 <= dt < HAND_PRESS_S:
        return 1.0
    return 1.0 - (1.0 - HAND_PRESS_SCALE) * math.sin(math.pi * dt / HAND_PRESS_S)


class RateLimiter:
    """At most ``hz`` sends per second (server side, hand positions during a glide).  ``offer`` says
    whether to send now; the newest value it declined is kept so ``flush`` can deliver the final
    position once the motion ends."""

    def __init__(self, hz: float = HAND_RATE_HZ):
        self.min_dt = 1.0 / hz
        self.t_last = -1e9
        self.pending = None
        self.last = None

    def offer(self, value, now: float) -> bool:
        if value == self.last:
            self.pending = None
            return False
        if now - self.t_last >= self.min_dt:
            self.t_last, self.last, self.pending = now, value, None
            return True
        self.pending = value
        return False

    def flush(self, now: float, value=None):
        """-> the value to send now (``value``, else the pending one) unless it was already sent."""
        v = self.pending if value is None else value
        self.pending = None
        if v is None or v == self.last:
            return None
        self.t_last, self.last = now, v
        return v

    def reset(self):
        self.t_last, self.pending, self.last = -1e9, None, None


# --------------------------------------------------------------------------- drawing (pure cairo)
class TextEngine:
    """Pango (markup, ellipsizing, shaping) when available, cairo toy text otherwise."""

    def __init__(self):
        import cairo
        self.cairo = cairo
        self.pango = None
        try:
            # PangoCairo takes a pycairo context only through PyGObject's cairo bridge
            # (python3-gi-cairo on Debian/Ubuntu, a separate package there): without it every
            # layout call raises "could not find foreign type Context" -> cairo toy text instead
            if gi_cairo_problem():
                raise ImportError("no PyGObject cairo bridge")
            import gi
            gi.require_version("Pango", "1.0")
            gi.require_version("PangoCairo", "1.0")
            from gi.repository import Pango, PangoCairo
            self.pango, self.pc = Pango, PangoCairo
        except Exception:  # noqa: BLE001
            self.pango = None
        self._probe = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 4, 4))

    @staticmethod
    def plain(markup: str) -> str:
        import html
        import re
        return html.unescape(re.sub(r"<[^>]+>", "", markup))

    def _layout(self, ctx, markup, px, max_w=None):
        P = self.pango
        lay = self.pc.create_layout(ctx)
        fd = P.FontDescription.from_string("Sans")
        fd.set_absolute_size(px * P.SCALE)
        lay.set_font_description(fd)
        lay.set_markup(markup, -1)
        if max_w:
            lay.set_width(int(max_w * P.SCALE))
            lay.set_ellipsize(P.EllipsizeMode.END)
        return lay

    def measure(self, markup: str, px: float = FONT_PX) -> float:
        if self.pango:
            return self._layout(self._probe, markup, px).get_pixel_size()[0]
        c = self._probe
        c.select_font_face("Sans", self.cairo.FONT_SLANT_NORMAL, self.cairo.FONT_WEIGHT_BOLD)
        c.set_font_size(px)
        return c.text_extents(self.plain(markup)).x_advance

    def draw(self, ctx, markup, x, yc, px=FONT_PX, rgba=(1, 1, 1, 1), max_w=None):
        ctx.set_source_rgba(*rgba)
        if self.pango:
            lay = self._layout(ctx, markup, px, max_w)
            _w, h = lay.get_pixel_size()
            ctx.move_to(x, yc - h / 2.0)
            self.pc.show_layout(ctx, lay)
            return
        ctx.select_font_face("Sans", self.cairo.FONT_SLANT_NORMAL, self.cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(px)
        t = self.plain(markup)
        if max_w:
            while t and ctx.text_extents(t + "…").x_advance > max_w:
                t = t[:-1]
        ext = ctx.text_extents(t)
        ctx.move_to(x, yc - ext.y_bearing - ext.height / 2.0)
        ctx.show_text(t)


def _clear(ctx):
    import cairo
    ctx.save()
    ctx.set_operator(cairo.OPERATOR_SOURCE)
    ctx.set_source_rgba(0, 0, 0, 0)
    ctx.paint()
    ctx.restore()


def draw_border(ctx, W, H, rgb, alpha=1.0, T=BORDER_T, core=CORE_W):
    """The whole glowing frame of a W x H output in logical px (strips are clipped views of it)."""
    import cairo
    r, g, b = rgb
    T = min(T, W / 2.0, H / 2.0)
    sides = (
        ([(0, 0), (W, 0), (W - T, T), (T, T)], (0, 0, 0, T)),
        ([(0, H), (W, H), (W - T, H - T), (T, H - T)], (0, H, 0, H - T)),
        ([(0, 0), (0, H), (T, H - T), (T, T)], (0, 0, T, 0)),
        ([(W, 0), (W, H), (W - T, H - T), (W - T, T)], (W, 0, W - T, 0)),
    )
    for pts, (x0, y0, x1, y1) in sides:
        grad = cairo.LinearGradient(x0, y0, x1, y1)
        grad.add_color_stop_rgba(0.0, r, g, b, 0.55 * alpha)
        grad.add_color_stop_rgba(0.3, r, g, b, 0.24 * alpha)
        grad.add_color_stop_rgba(1.0, r, g, b, 0.0)
        ctx.move_to(*pts[0])
        for p in pts[1:]:
            ctx.line_to(*p)
        ctx.close_path()
        ctx.set_source(grad)
        ctx.fill()
    ctx.set_source_rgba(r, g, b, 0.95 * alpha)
    ctx.set_line_width(core)
    ctx.rectangle(core / 2.0, core / 2.0, W - core, H - core)
    ctx.stroke()


def draw_strip(ctx, side, W, H, rgb, alpha=1.0, T=BORDER_T):
    """Draw one strip (in strip-local logical coordinates) of the border of a W x H output."""
    x, y, w, h = strip_rect(side, W, H, T)
    _clear(ctx)
    ctx.save()
    ctx.rectangle(0, 0, w, h)
    ctx.clip()
    ctx.translate(-x, -y)
    draw_border(ctx, W, H, rgb, alpha, T)
    ctx.restore()


def draw_strip_opaque(ctx, w, h, rgb, side):
    """X11 without a compositing manager: solid accent strip with a darker inner edge."""
    r, g, b = rgb
    ctx.set_source_rgb(r, g, b)
    ctx.paint()
    ctx.set_source_rgb(r * 0.55, g * 0.55, b * 0.55)
    if side == "top":
        ctx.rectangle(0, h - 1, w, 1)
    elif side == "bottom":
        ctx.rectangle(0, 0, w, 1)
    elif side == "left":
        ctx.rectangle(w - 1, 0, 1, h)
    else:
        ctx.rectangle(0, 0, 1, h)
    ctx.fill()


def _pill(ctx, x, y, w, h):
    r = h / 2.0
    ctx.new_sub_path()
    ctx.arc(x + w - r, y + r, r, -math.pi / 2, math.pi / 2)
    ctx.arc(x + r, y + r, r, math.pi / 2, 3 * math.pi / 2)
    ctx.close_path()


def _esc(s: str) -> str:
    import html
    return html.escape(s or "", quote=False)


def _hex(rgb) -> str:
    return "#%02x%02x%02x" % tuple(int(round(max(0, min(1, c)) * 255)) for c in rgb)


def banner_markup(view: dict) -> str:
    m = "<b>%s</b>  ·  %s" % (_esc(view["brand"]), _esc(view["title"]))
    if view.get("hint"):
        tint = tuple(0.55 + 0.45 * c for c in view["accent"])
        m += "<span foreground='%s'>  —  %s</span>" % (_hex(tint), _esc(view["hint"]))
    return m


def draw_banner(ctx, lay: dict, view: dict, te: TextEngine, opaque: bool = False):
    """view: state ('active'|'stopped'|'disabled'), brand, title, hint, button, hover, hold (0..1|None), accent."""
    import cairo
    w, h = lay["w"], lay["h"]
    acc = view["accent"]
    stopped = view["state"] in ("stopped", "disabled")
    _clear(ctx)
    if opaque:
        ctx.set_source_rgb(*((0.40, 0.06, 0.08) if stopped else (0x1B / 255.0, 0x1E / 255.0, 0x24 / 255.0)))
        ctx.paint()
    else:
        # soft shadow in the 1 px the surface has around the body, then the body itself
        _pill(ctx, 0.5, 1.0, w - 1, h - 1)
        ctx.set_source_rgba(0, 0, 0, 0.30)
        ctx.fill()
        bx0, by0, bw0, bh0 = 1.5, 1.0, w - 3.0, h - 2.0
        g = cairo.LinearGradient(0, by0, 0, by0 + bh0)
        if stopped:
            g.add_color_stop_rgba(0, 0.47, 0.08, 0.10, 0.95)
            g.add_color_stop_rgba(1, 0.34, 0.04, 0.06, 0.95)
        else:
            g.add_color_stop_rgba(0, 0x23 / 255.0, 0x27 / 255.0, 0x2E / 255.0, 0.94)
            g.add_color_stop_rgba(1, 0x14 / 255.0, 0x16 / 255.0, 0x1A / 255.0, 0.94)
        _pill(ctx, bx0, by0, bw0, bh0)
        ctx.set_source(g)
        ctx.fill()
        ctx.save()                       # 1 px inner highlight along the top
        _pill(ctx, bx0, by0, bw0, bh0)
        ctx.clip()
        _pill(ctx, bx0 + 0.5, by0 + 1.5, bw0 - 1, bh0 - 1)
        ctx.set_source_rgba(1, 1, 1, 0.10)
        ctx.set_line_width(1.0)
        ctx.stroke()
        ctx.restore()
        _pill(ctx, bx0 + 0.5, by0 + 0.5, bw0 - 1, bh0 - 1)
        edge = STOPPED_RGB if stopped else acc
        ctx.set_source_rgba(edge[0], edge[1], edge[2], 0.55 if not stopped else 0.8)
        ctx.set_line_width(1.0)
        ctx.stroke()
    draw_hand_glyph(ctx, lay["glyph"][0], lay["glyph"][1], acc)
    te.draw(ctx, banner_markup(view), lay["text_x"], h / 2.0, FONT_PX, (1, 1, 1, 0.96), lay["text_w"])
    if not view.get("button"):
        return
    bx, by, bw, bh = lay["btn"]
    label = "<b>%s</b>" % _esc(view["button"])
    lw = te.measure(label, FONT_PX - 1)
    if stopped:
        _pill(ctx, bx, by, bw, bh)
        ctx.set_source_rgba(1, 1, 1, 0.20 if view.get("hover") else 0.12)
        ctx.fill()
        hold = view.get("hold")
        if hold:
            ctx.save()
            _pill(ctx, bx, by, bw, bh)
            ctx.clip()
            ctx.rectangle(bx, by, bw * min(1.0, hold), bh)
            ctx.set_source_rgba(1, 1, 1, 0.42)
            ctx.fill()
            ctx.restore()
        _pill(ctx, bx + 0.5, by + 0.5, bw - 1, bh - 1)
        ctx.set_source_rgba(1, 1, 1, 0.7)
        ctx.set_line_width(1.0)
        ctx.stroke()
        te.draw(ctx, label, bx + (bw - lw) / 2.0, by + bh / 2.0, FONT_PX - 1, (1, 1, 1, 1))
        return
    k = 1.12 if view.get("hover") else 1.0
    _pill(ctx, bx, by, bw, bh)
    ctx.set_source_rgb(min(1, acc[0] * k), min(1, acc[1] * k), min(1, acc[2] * k))
    ctx.fill_preserve()
    sheen = cairo.LinearGradient(0, by, 0, by + bh)
    sheen.add_color_stop_rgba(0, 1, 1, 1, 0.22)
    sheen.add_color_stop_rgba(0.55, 1, 1, 1, 0.0)
    ctx.set_source(sheen)
    ctx.fill()
    ink = (0.08, 0.08, 0.09, 1)
    x = bx + (bw - (STOP_GLYPH + STOP_GAP + lw)) / 2.0
    gy = by + (bh - STOP_GLYPH) / 2.0
    _rounded_rect(ctx, x, gy, STOP_GLYPH, STOP_GLYPH, 1.8)
    ctx.set_source_rgba(*ink)
    ctx.fill()
    te.draw(ctx, label, x + STOP_GLYPH + STOP_GAP, by + bh / 2.0, FONT_PX - 1, ink)


def _rounded_rect(ctx, x, y, w, h, r):
    ctx.new_sub_path()
    ctx.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    ctx.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    ctx.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    ctx.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    ctx.close_path()


# tilted design: horizontal / vertical extent and where the fingertip sits in that box (units)
HAND_BOX_UNITS = (31.6, 30.6, 1.7, 0.4)


def draw_hand_glyph(ctx, cx, cy, rgb, px=GLYPH_PX):
    """The steel hand, simplified, ``px`` tall, centred on (cx, cy) (the banner's status glyph)."""
    bw, bh, left, top = HAND_BOX_UNITS
    k = px / bh
    draw_hand(ctx, cx - (bw / 2.0 - left) * k, cy - (bh / 2.0 - top) * k, rgb, k=k, simple=True)


def draw_ripple(ctx, items, now, rgb, size=RIPPLE_SIZE):
    """items: [(cx, cy, t0)] in surface-local logical px."""
    import cairo
    _clear(ctx)
    r, g, b = rgb
    for cx, cy, t0 in items:
        p = (now - t0) / RIPPLE_S
        if not 0.0 <= p < 1.0:
            continue
        e = 1 - (1 - p) ** 3
        rad = 6 + e * (size / 2.0 - 8)
        a = 1.0 - p
        halo = cairo.RadialGradient(cx, cy, 0, cx, cy, rad)
        halo.add_color_stop_rgba(0, r, g, b, 0.30 * a)
        halo.add_color_stop_rgba(1, r, g, b, 0.0)
        ctx.arc(cx, cy, rad, 0, 2 * math.pi)
        ctx.set_source(halo)
        ctx.fill()
        ctx.arc(cx, cy, rad, 0, 2 * math.pi)
        ctx.set_source_rgba(r, g, b, 0.95 * a)
        ctx.set_line_width(1.0 + 2.5 * a)
        ctx.stroke()
        ctx.arc(cx, cy, 1.5 + 3 * a, 0, 2 * math.pi)
        ctx.set_source_rgba(1, 1, 1, 0.9 * a)
        ctx.fill()


# The steel hand.  Designed upright in its own units (fingertip at the origin, y down, a pointing
# right hand seen from the back: index finger up, three curled fingers to its right, thumb to the
# left, a gauntlet cuff at the wrist), 32 units from the fingertip to the cuff, then tilted by
# HAND_TILT about the fingertip and scaled to HAND_PX.
HAND_FIST_Y = 14.4         # where the fist starts below the fingertip (design units)
HAND_UNITS_H = 30.6        # height of the tilted design (units), measured: HAND_PX / this = scale
HAND_K = HAND_PX / HAND_UNITS_H


def _hand_outline(ctx):
    """Silhouette path in design units (clockwise from the left side of the fingertip)."""
    r, f = 3.2, HAND_FIST_Y
    ctx.move_to(-r, r)
    ctx.arc(0, r, r, math.pi, 2 * math.pi)                 # fingertip: (0, 0) is the hot spot
    ctx.curve_to(r, 7.0, r + 0.15, 11.0, r + 0.2, f + 1.2)  # index finger, right edge
    ctx.arc(6.25, f + 2.2, 2.85, math.pi, 2 * math.pi)     # middle finger (curled), knuckle
    ctx.arc(11.45, f + 3.7, 2.45, math.pi + 0.2, 2 * math.pi)       # ring finger
    ctx.arc(15.6, f + 5.3, 1.95, math.pi + 0.3, 2 * math.pi + 0.2)  # little finger
    ctx.curve_to(17.6, f + 8.6, 17.0, f + 11.6, 15.4, f + 14.2)     # outer edge of the hand
    ctx.line_to(15.7, f + 14.6)                             # cuff
    ctx.line_to(15.7, f + 19.0)
    ctx.arc(14.2, f + 19.0, 1.5, 0, math.pi / 2)
    ctx.line_to(1.3, f + 20.5)
    ctx.arc(1.3, f + 19.0, 1.5, math.pi / 2, math.pi)
    ctx.line_to(-0.2, f + 14.6)
    ctx.curve_to(-0.8, f + 13.4, -1.5, f + 12.3, -2.5, f + 11.4)    # heel of the hand -> thumb
    ctx.curve_to(-3.9, f + 10.5, -5.4, f + 9.9, -6.6, f + 9.4)      # thumb, underside
    ctx.arc(-6.9, f + 7.35, 2.05, math.pi / 2 + 0.15, 3 * math.pi / 2 - 0.3)   # thumb tip
    ctx.curve_to(-5.5, f + 4.7, -4.3, f + 4.3, -r - 0.2, f + 4.1)   # thumb, upper edge
    ctx.curve_to(-r - 0.2, 12.0, -r - 0.1, 7.5, -r, r)    # index finger, left edge
    ctx.close_path()


def _hand_details(ctx, u):
    """Engraved lines (darker, with a light lower lip) and rivets, in design units; ``u`` = one
    device pixel in design units."""
    f = HAND_FIST_Y
    lines = [
        ((-1.6, 7.5), (0.0, 7.8), (1.6, 7.5)),            # index finger joints
        ((-1.7, 11.8), (0.0, 12.1), (1.7, 11.8)),
        ((3.4, f + 2.6), (3.55, f + 4.3), (3.7, f + 6.1)),   # between the curled fingers
        ((9.0, f + 4.4), (9.1, f + 5.7), (9.1, f + 7.1)),
        ((13.75, f + 6.1), (13.75, f + 7.1), (13.65, f + 8.1)),
        ((-2.9, f + 6.6), (-4.0, f + 7.5), (-5.2, f + 8.0)),  # thumb crease
    ]
    for dy, rgba in ((u, (1, 1, 1, 0.38)), (0.0, STEEL_LINE + (0.55,))):
        ctx.set_source_rgba(*rgba)
        ctx.set_line_width(0.9 * u)
        ctx.set_line_cap(1)          # round
        for a, b, c in lines:
            ctx.move_to(a[0], a[1] + dy)
            ctx.curve_to(b[0], b[1] + dy, b[0], b[1] + dy, c[0], c[1] + dy)
            ctx.stroke()
    # the cuff seam: a dark groove with a bright bevel under it
    ctx.set_line_width(1.0 * u)
    ctx.set_source_rgba(*STEEL_LINE, 0.7)
    ctx.move_to(-0.1, f + 14.6)
    ctx.line_to(15.6, f + 14.6)
    ctx.stroke()
    ctx.set_source_rgba(1, 1, 1, 0.45)
    ctx.move_to(0.1, f + 14.6 + 1.1 * u)
    ctx.line_to(15.4, f + 14.6 + 1.1 * u)
    ctx.stroke()
    for cx, cy in ((4.8, f + 11.2), (11.0, f + 11.6)):     # rivets on the back of the hand
        ctx.arc(cx, cy, 1.15, 0, 2 * math.pi)
        ctx.set_source_rgba(*STEEL_LINE, 0.55)
        ctx.fill()
        ctx.arc(cx - 0.25, cy - 0.25, 0.75, 0, 2 * math.pi)
        ctx.set_source_rgba(*STEEL_LIGHT, 0.95)
        ctx.fill()


def _steel_gradient(cairo_mod):
    g = cairo_mod.LinearGradient(-6.0, 2.0, 16.0, 35.0)
    g.add_color_stop_rgb(0.0, *STEEL_LIGHT)
    g.add_color_stop_rgb(0.22, 0.97, 0.98, 0.99)      # a soft sheen across the knuckles
    g.add_color_stop_rgb(0.52, *STEEL_MID)
    g.add_color_stop_rgb(1.0, *STEEL_DARK)
    return g


def _hand_space(ctx, tx, ty, k):
    ctx.translate(tx, ty)
    ctx.rotate(HAND_TILT)
    ctx.scale(k, k)


def draw_hand(ctx, tx, ty, rgb, scale=1.0, k=None, simple=False):
    """The steel hand with its fingertip at (tx, ty) (logical px).  ``scale``: press animation;
    ``k``: design units -> px (default HAND_K); ``simple``: no shadow / glow / engraving (small
    sizes, e.g. the banner glyph)."""
    import cairo
    k = (HAND_K if k is None else k) * scale
    u = 1.0 / k
    if not simple:
        # accent glow, then a soft drop shadow (several widening passes), under the hand
        ctx.save()
        _hand_space(ctx, tx, ty, k)
        _hand_outline(ctx)
        ctx.set_line_join(1)
        for w, a in ((8.0, 0.03), (6.5, 0.04), (5.0, 0.05), (3.6, 0.06), (2.2, 0.07)):
            ctx.set_source_rgba(rgb[0], rgb[1], rgb[2], a)
            ctx.set_line_width(w * u)
            ctx.stroke_preserve()
        ctx.new_path()
        ctx.restore()
        ctx.save()
        ctx.translate(1.0, 2.0)
        _hand_space(ctx, tx, ty, k)
        _hand_outline(ctx)
        for w, a in ((4.5, 0.03), (3.5, 0.035), (2.5, 0.04), (1.5, 0.05)):
            ctx.set_source_rgba(0, 0, 0, a)
            ctx.set_line_width(w * u)
            ctx.stroke_preserve()
        ctx.set_source_rgba(0, 0, 0, 0.26)
        ctx.fill()
        ctx.restore()
    ctx.save()
    _hand_space(ctx, tx, ty, k)
    _hand_outline(ctx)
    ctx.set_source(_steel_gradient(cairo))
    ctx.fill_preserve()
    ctx.clip()
    # bright inner edge along the top-left: the outline shifted down-right (device px), seen
    # through the clip
    m = ctx.get_matrix()
    ctx.set_matrix(m.multiply(cairo.Matrix(x0=0.85, y0=0.85)))
    _hand_outline(ctx)
    ctx.set_matrix(m)
    ctx.set_source_rgba(1, 1, 1, 0.75 if not simple else 0.5)
    ctx.set_line_width(1.3 * u)
    ctx.stroke()
    if not simple:
        _hand_details(ctx, u)
    ctx.reset_clip()
    _hand_outline(ctx)
    ctx.set_source_rgba(*STEEL_LINE, 0.85)
    ctx.set_line_width(1.0 * u)
    ctx.set_line_join(1)
    ctx.stroke()
    ctx.restore()


def draw_hand_surface(ctx, tx, ty, rgb, scale=1.0):
    _clear(ctx)
    draw_hand(ctx, tx, ty, rgb, scale)


def hand_rects(tx: float, ty: float, scale: float = 1.0, size: int = HAND_SURF) -> list:
    """Row spans of the hand's silhouette on a size x size surface (X11 bounding shape without ARGB)."""
    import cairo
    surf = cairo.ImageSurface(cairo.FORMAT_A8, size, size)
    ctx = cairo.Context(surf)
    ctx.set_antialias(cairo.ANTIALIAS_NONE)
    _hand_space(ctx, tx, ty, HAND_K * scale)
    _hand_outline(ctx)
    ctx.set_source_rgba(0, 0, 0, 1)
    ctx.fill()
    surf.flush()
    data, stride = surf.get_data(), surf.get_stride()
    out = []
    for y in range(size):
        row = data[y * stride:y * stride + size]
        x = 0
        while x < size:
            if row[x] >= 128:
                x0 = x
                while x < size and row[x] >= 128:
                    x += 1
                out.append((x0, y, x - x0, 1))
            else:
                x += 1
    return out


def draw_hand_opaque(ctx, w, h, tx, ty, scale=1.0):
    """X11 without compositing: flat steel inside the silhouette's bounding shape, dark outline."""
    ctx.set_source_rgb(*STEEL_MID)
    ctx.paint()
    ctx.save()
    _hand_space(ctx, tx, ty, HAND_K * scale)
    _hand_outline(ctx)
    ctx.restore()
    ctx.set_source_rgb(*STEEL_LINE)
    ctx.set_line_width(2.0)
    ctx.stroke()


# --------------------------------------------------------------------------- state machine
class Model:
    """Backend-independent indicator state.  All times are monotonic seconds passed in."""

    def __init__(self, idle_s=IDLE_DEFAULT_S, stop_path=None, fade_s=FADE_S, stopped_s=STOPPED_S,
                 hold_s=HOLD_S, now=0.0):
        self.idle_s, self.fade_s, self.stopped_s, self.hold_s = idle_s, fade_s, stopped_s, hold_s
        self.stop_path = stop_path
        self.phase = HIDDEN
        self.prev = ACTIVE          # what a fading banner shows
        self.reason = None          # stopped: 'user' | 'file' | 'env'
        self.stop_file_ok = True    # stopped: the stop file exists / could be written
        self.kind = self.detail = None
        self.t_active = now
        self.t_action = -1e9
        self.idle_at = self.fade_t0 = self.stopped_until = 0.0
        self.ripples: list[tuple] = []   # (nx, ny, t0)
        self.hold_t0 = None
        self.hover = False
        self._file_check_at = 0.0
        self.hand = None            # (nx, ny): the AI's pointer, while a steel hand is shown there
        self.hand_t0 = -1e9         # last click ("press" animation)

    # -- queries
    @property
    def visible(self) -> bool:
        return self.phase != HIDDEN

    def shown_state(self) -> str:
        return self.prev if self.phase == FADING else self.phase

    def stop_present(self) -> bool:
        try:
            return bool(self.stop_path) and os.path.exists(self.stop_path)
        except OSError:
            return False

    def fade_alpha(self, now) -> float:
        if self.phase == FADING and self.fade_s > 0:
            return max(0.0, 1.0 - (now - self.fade_t0) / self.fade_s)
        return 0.0 if self.phase == HIDDEN else 1.0

    def pulsing(self, now) -> bool:
        return self.phase == ACTIVE and 0 <= now - self.t_action < PULSE_PERIOD_S

    def border_alpha(self, now) -> float:
        """1.0 at rest; one smooth dip to 0.5 and back over PULSE_PERIOD_S after each action."""
        if self.pulsing(now):
            ph = (now - self.t_action) / PULSE_PERIOD_S
            return 0.5 + 0.5 * (0.5 + 0.5 * math.cos(2 * math.pi * ph))
        return 1.0

    def hold_progress(self, now):
        if self.hold_t0 is None:
            return None
        return max(0.0, min(1.0, (now - self.hold_t0) / self.hold_s))

    def live_ripples(self, now) -> list:
        return [r for r in self.ripples if 0 <= now - r[2] < RIPPLE_S]

    def hand_scale(self, now) -> float:
        return press_scale(now - self.hand_t0)

    def hand_pressing(self, now) -> bool:
        return self.hand is not None and 0 <= now - self.hand_t0 < HAND_PRESS_S

    # -- transitions
    def _activate(self, now):
        if self.phase != ACTIVE:
            self.t_active = now
        self.phase, self.reason, self.prev = ACTIVE, None, ACTIVE

    def action(self, kind, detail=None, dur=0.0, now=0.0) -> bool:
        """The AI is acting.  Returns False (and keeps showing 'stopped') while the kill switch holds."""
        if self.phase == STOPPED or (self.phase == FADING and self.prev == STOPPED):
            if (self.stop_present() or (self.reason == "env" and env_disabled())
                    or (self.reason == "user" and not self.stop_file_ok)):
                self.phase, self.prev = STOPPED, STOPPED
                self.stopped_until = now + self.stopped_s
                return False
        self._activate(now)
        if not self.pulsing(now):
            self.t_action = now
        self.kind, self.detail = kind, detail
        try:
            dur = float(dur or 0)
        except (TypeError, ValueError):
            dur = 0.0
        self.idle_at = now + max(0.0, min(dur, 900.0)) + self.idle_s
        return True

    def ripple(self, nx, ny, count=1, now=0.0):
        if self.phase != ACTIVE:
            return
        for i in range(max(1, min(3, int(count or 1)))):
            self.ripples.append((nx, ny, now + 0.11 * i))
        self.ripples = self.ripples[-8:]

    def hand_at(self, nx, ny, press=False, now=0.0) -> bool:
        """The AI's pointer is at (nx, ny): the steel hand follows it (only while active: never while
        stopped, never brought back by a late update after a fade)."""
        if self.phase != ACTIVE:
            return False
        self.hand = (nx, ny)
        if press:
            self.hand_t0 = now
        return True

    def refresh(self, now):
        if self.phase == ACTIVE:
            self.idle_at = max(self.idle_at, now + self.idle_s)

    def idle(self, now):
        if self.phase in (ACTIVE, STOPPED) and self.hold_t0 is None:
            self._fade(now)

    def stop(self, reason, now, file_ok=None):
        """``file_ok``: the stop file exists / was written (None: look).  A user stop whose file
        could not be written is NOT ended by the file's absence, only by hold-to-resume (the
        server holds an in-memory latch meanwhile)."""
        if file_ok is None:
            file_ok = self.stop_present()
        self.stop_file_ok = bool(file_ok)
        self.phase, self.prev, self.reason = STOPPED, STOPPED, reason
        self.stopped_until = now + self.stopped_s
        self.hold_t0 = None
        self.ripples = []
        self.hand = None

    def _fade(self, now):
        if self.phase in (ACTIVE, STOPPED):
            self.prev = self.phase
        self.phase, self.fade_t0 = FADING, now
        if self.fade_s <= 0:
            self._hide()

    def _hide(self):
        self.phase = HIDDEN
        self.ripples, self.hold_t0, self.hover = [], None, False
        self.hand = None

    def press(self, now):
        """Human pressed the banner button.  -> 'user_stop' | 'hold' | None."""
        st = self.shown_state()
        if st == ACTIVE and self.phase != HIDDEN:
            ok = engage_stop(self.stop_path) if self.stop_path else False
            self.stop("user", now, file_ok=ok)
            return "user_stop"
        if st == STOPPED and self.phase != HIDDEN and self.reason != "env":
            self.phase = STOPPED
            self.stopped_until = max(self.stopped_until, now + 5.0)
            self.hold_t0 = now
            return "hold"
        return None

    def release(self, now):
        self.hold_t0 = None

    def stop_not_engaged(self, now):
        """A Stop press that neither wrote the file nor reached the server: do not pretend."""
        self._activate(now)
        self.kind, self.detail = "stop_failed", None
        self.idle_at = now + self.idle_s

    def tick(self, now) -> list:
        ev = []
        if self.hold_t0 is not None and now - self.hold_t0 >= self.hold_s:
            self.hold_t0 = None
            if self.stop_path:
                clear_stop(self.stop_path)
            self._activate(now)
            self.kind, self.detail = "resumed", None
            self.idle_at = now + self.idle_s
            ev.append("user_resume")
        if self.phase != HIDDEN and now >= self._file_check_at:
            self._file_check_at = now + 1.0
            present = self.stop_present()
            if self.phase == STOPPED and present:
                self.stop_file_ok = True      # (re)created: its later deletion resumes
            if self.phase == ACTIVE and present:
                self.stop("file", now)
                ev.append("stop_file_seen")
            elif (self.phase == STOPPED and self.reason in ("user", "file") and not present
                  and self.stop_file_ok and self.hold_t0 is None):
                self._activate(now)
                self.kind, self.detail = "resumed", None
                self.idle_at = now + min(self.idle_s, 4.0)
                ev.append("resumed_external")
        if self.phase == ACTIVE and now >= self.idle_at:
            self._fade(now)
        elif self.phase == STOPPED and now >= self.stopped_until and self.hold_t0 is None:
            self._fade(now)
        if self.phase == FADING and now - self.fade_t0 >= self.fade_s:
            self._hide()
        self.ripples = [r for r in self.ripples if now - r[2] < RIPPLE_S]
        return ev

    def next_wake(self, now, anim=True) -> float:
        if self.phase == HIDDEN:
            return 5.0
        c = [1.0]
        if self.phase == ACTIVE:
            c.append(self.idle_at - now)
            if anim and self.pulsing(now):
                # next pulse frame, or exactly the end of the breath so the border settles at alpha 1.0
                c.append(min(1.0 / PULSE_FPS, self.t_action + PULSE_PERIOD_S - now + 0.001))
        elif self.phase == STOPPED:
            c.append(self.stopped_until - now)
        elif self.phase == FADING:
            c.append(1.0 / ANIM_FPS if anim else 0.0)
        if self.ripples or self.hold_t0 is not None or self.hand_pressing(now):
            c.append(1.0 / ANIM_FPS)
        return max(0.0, min(c))


# --------------------------------------------------------------------------- protocol
def parse_message(line):
    """One command line from the server -> dict with a string 't', or None (ignored)."""
    if isinstance(line, bytes):
        try:
            line = line.decode("utf-8")
        except UnicodeDecodeError:
            return None
    line = line.strip()
    if not line:
        return None
    try:
        m = json.loads(line)
    except ValueError:
        return None
    if not isinstance(m, dict) or not isinstance(m.get("t"), str):
        return None
    return m


def _num01(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return min(1.0, max(0.0, float(v)))


class Controller:
    """Glue between the server's commands, the Model and one backend."""

    def __init__(self, out_fd=1, stop_path=None, idle_s=None, lng=None, parent=None, clock=time.monotonic):
        self.out_fd = out_fd
        self.clock = clock
        self.S = strings(lng)
        self.accent = accent()
        self.stop_path = stop_path or default_stop_path()
        self.model = Model(idle_s if idle_s is not None else idle_seconds(), self.stop_path, now=clock())
        self.backend = None
        self.running = True
        self.parent = parent
        self._inbuf = b""
        self._parent_check_at = 0.0
        self.capture = False
        self.capture_until = 0.0
        self.hitboxes: list = []
        self.hand_on = hand_enabled()

    # -- output
    def emit(self, obj) -> bool:
        try:
            os.write(self.out_fd, (json.dumps(obj, separators=(",", ":")) + "\n").encode())
            return True
        except OSError:
            self.running = False
            return False

    def set_hitboxes(self, boxes):
        boxes = [list(b) for b in boxes]
        if boxes != self.hitboxes:
            self.hitboxes = boxes
            self.emit({"t": "hitbox", "boxes": boxes})

    def attach(self, backend):
        self.backend = backend
        if getattr(backend, "min_idle_s", 0):
            self.model.idle_s = max(self.model.idle_s, backend.min_idle_s)
        if not getattr(backend, "can_alpha", False):
            self.model.fade_s = 0.0

    # -- input
    def feed(self, data: bytes):
        if not data:
            self.running = False
            return
        self._inbuf += data
        while b"\n" in self._inbuf:
            line, self._inbuf = self._inbuf.split(b"\n", 1)
            m = parse_message(line)
            if m is not None:
                self.handle(m)
        if len(self._inbuf) > 1 << 20:
            self._inbuf = b""

    def handle(self, m: dict):
        now = self.clock()
        t = m["t"]
        mod = self.model
        if t == "action":
            kind = str(m.get("kind") or "")[:32] or None
            det = m.get("detail")
            det = str(det)[:80] if isinstance(det, (str, int, float)) and det != "" else None
            mod.action(kind, det, m.get("dur") or 0, now)
            x, y = _num01(m.get("x")), _num01(m.get("y"))
            if x is not None and y is not None:   # spec-compatible: action with coordinates = ripple too
                x2, y2 = _num01(m.get("x2")), _num01(m.get("y2"))
                if x2 is not None and y2 is not None:
                    x, y = x2, y2
                mod.ripple(x, y, m.get("count", 1), now)
        elif t == "ripple":
            x, y = _num01(m.get("x")), _num01(m.get("y"))
            if x is not None and y is not None:
                mod.ripple(x, y, m.get("count", 1), now)
        elif t == "hand":
            x, y = _num01(m.get("x")), _num01(m.get("y"))
            if not self.hand_on or x is None or y is None:
                return
            mod.hand_at(x, y, bool(m.get("press")), now)
        elif t == "refresh":
            mod.refresh(now)
        elif t == "idle":
            mod.idle(now)
        elif t == "stopped":
            r = m.get("reason")
            r = r if r in ("user", "file", "env") else "file"
            if r == "user" and mod.phase == STOPPED and mod.reason == "user":
                mod.stop(r, now, file_ok=mod.stop_file_ok or None)    # keep the file state
            else:
                mod.stop(r, now)
        elif t == "hide":
            mod.refresh(now)
            hid = m.get("id")
            self.capture, self.capture_until = True, now + CAPTURE_AUTOSHOW_S
            if self.backend is None:
                self.emit({"t": "hidden", "id": hid})
            else:
                self.backend.hide_for_capture(lambda hid=hid: self.emit({"t": "hidden", "id": hid}))
            return
        elif t == "show":
            self._show()
        elif t == "sync":
            # answered once nothing of ours covers the screen (GNOME: the session-start banner)
            sid = m.get("id")
            fn = getattr(self.backend, "when_clear", None)
            cb = lambda sid=sid: self.emit({"t": "clear", "id": sid})   # noqa: E731
            if fn is None:
                cb()
            else:
                fn(cb)
        elif t == "quit":
            self.running = False
            return
        elif t == "ping":
            self.emit({"t": "pong", "id": m.get("id"), "phase": mod.phase, "capture": self.capture})
            return
        else:
            return
        self.update(now)

    def _show(self):
        if self.capture:
            self.capture = False
            if self.backend is not None:
                self.backend.show_after_capture()

    # -- from the backend (human input)
    def on_press(self):
        now = self.clock()
        r = self.model.press(now)
        if r == "user_stop":
            self._report_user_stop(now)
        self.update(now)

    def _report_user_stop(self, now):
        sent = self.emit({"t": "user_stop", "stop_file": self.stop_path,
                          "file_written": self.model.stop_file_ok})
        if not sent and not self.model.stop_file_ok:
            self.model.stop_not_engaged(now)      # neither the file nor the server got it

    def on_release(self):
        now = self.clock()
        self.model.release(now)
        self.update(now)

    def on_hover(self, v: bool):
        if self.model.hover != bool(v):
            self.model.hover = bool(v)
            self.update(self.clock())

    def user_stop(self):
        """Notification 'Stop' action: stop regardless of hold logic."""
        now = self.clock()
        ok = engage_stop(self.stop_path)
        self.model.stop("user", now, file_ok=ok)
        self._report_user_stop(now)
        self.update(now)

    # -- time
    def update(self, now=None):
        now = self.clock() if now is None else now
        for ev in self.model.tick(now):
            self.emit({"t": ev})
        if self.capture and now >= self.capture_until:
            self._show()
        if self.parent and now >= self._parent_check_at:
            self._parent_check_at = now + 1.0
            if os.getppid() != self.parent:
                self.running = False
        if self.backend is not None:
            try:
                self.backend.render(now)
            except Unavailable:
                raise
            except Exception as e:  # noqa: BLE001 - a drawing bug must not kill the indicator
                self.emit({"t": "error", "msg": "render: %s: %s" % (type(e).__name__, e)})

    def next_wake(self, now=None) -> float:
        now = self.clock() if now is None else now
        c = [self.model.next_wake(now, getattr(self.backend, "can_alpha", False))]
        if self.capture:
            c.append(self.capture_until - now)
        if self.parent:
            c.append(1.0)
        bw = getattr(self.backend, "next_wake", None)
        if bw:
            v = bw(now)
            if v is not None:
                c.append(v)
        return max(0.0, min(c))

    def banner_view(self, now) -> dict:
        mod, S = self.model, self.S
        st = mod.shown_state()
        hint = None
        if st == STOPPED:
            if mod.reason == "env":
                state, title, button = "disabled", S["disabled"], None
            elif mod.reason == "user":
                state, button = "stopped", S["resume"]
                title = S["stopped_user"] if mod.stop_file_ok else S["stopped_user_nofile"]
            else:
                state, title, button = "stopped", S["stopped_file"], S["resume"]
        else:
            state, title, button = "active", S["active"], S["stop"]
            hint = hint_text(mod.kind, mod.detail, S) or None
        hold = mod.hold_progress(now)
        if hold is not None:
            hold = round(hold * 32) / 32.0
        return {"state": state, "brand": S["brand"], "title": title, "hint": hint, "button": button,
                "hover": mod.hover, "hold": hold, "accent": self.accent}

    @staticmethod
    def view_key(v: dict) -> tuple:
        return (v["state"], v["title"], v["hint"], v["button"], v["hover"], v["hold"], v["accent"])

    def measure_banner(self, te: TextEngine, out_w: int) -> dict:
        """Fixed banner layout wide enough for every state, so it never resizes."""
        S = self.S
        base = {"brand": S["brand"], "accent": self.accent}
        longest_hint = max((hint_text(k, "ctrl+shift+alt+Delete", S) for k in ("key", "hold_key")), key=len)
        cands = [banner_markup(dict(base, title=S["active"], hint=h))
                 for h in [longest_hint] + list(S["hints"].values())]
        cands += [banner_markup(dict(base, title=S[k], hint=None))
                  for k in ("stopped_user", "stopped_user_nofile", "stopped_file", "disabled")]
        text_w = max(te.measure(c) for c in cands)
        btn_w = max(te.measure("<b>%s</b>" % _esc(S["stop"]), FONT_PX - 1) + STOP_GLYPH + STOP_GAP,
                    te.measure("<b>%s</b>" % _esc(S["resume"]), FONT_PX - 1))
        return banner_layout(text_w, btn_w, out_w)

    def color(self):
        return STOPPED_RGB if self.model.shown_state() == STOPPED else self.accent

    def hand_view(self, now):
        """(nx, ny, press scale) of the steel hand to draw, or None."""
        mod = self.model
        if not self.hand_on or mod.hand is None or mod.phase == HIDDEN or self.capture:
            return None
        if mod.shown_state() != ACTIVE:
            return None
        return mod.hand[0], mod.hand[1], round(mod.hand_scale(now), 3)


# --------------------------------------------------------------------------- Wayland backend
class _Buf:
    def __init__(self, ov, w, h):
        import cairo
        self.ov, self.w, self.h = ov, w, h
        stride = w * 4
        size = stride * h
        fd = os.memfd_create("steelhand-indicator", getattr(os, "MFD_CLOEXEC", 1))
        try:
            os.ftruncate(fd, size)
            self.mm = mmap.mmap(fd, size)
            pool = ov.w.new_id()
            ov.w.send(ov.shm, 0, struct.pack("<Ii", pool, size), fds=[fd])
            self.id = ov.w.new_id()
            ov.w.send(pool, 0, struct.pack("<Iiiiii", self.id, 0, w, h, stride, 0))  # ARGB8888
            ov.w.send(pool, 1)
        finally:
            os.close(fd)
        self.surf = cairo.ImageSurface.create_for_data(self.mm, cairo.FORMAT_ARGB32, w, h, stride)
        self.busy = False
        self.look = None            # what its pixels show (see WlOverlay._paint), None = unknown
        ov.h[self.id] = self._ev

    def _ev(self, op, body):
        if op == 0:
            self.busy = False

    def destroy(self):
        self.ov.h.pop(self.id, None)
        try:
            self.ov.w.send(self.id, 0)
        except OSError:
            pass
        try:
            self.surf.finish()
        except Exception:  # noqa: BLE001
            pass
        self.surf = None
        try:
            self.mm.close()
        except (BufferError, ValueError):
            pass


class _Surf:
    def __init__(self, role, out):
        self.role, self.out = role, out
        self.sid = self.lsid = self.vp = self.fs = self.am = 0
        self.cw = self.ch = 0
        self.want = (0, 0)
        self.scale120 = 0
        self.configured = False
        self.bufs: list[_Buf] = []
        self.blank: _Buf | None = None
        self.key = None
        self.alpha_sent = None
        self.margin = None
        self.origin = (0, 0)
        self.look = None            # (look key, pixels) of the last drawing with a look key


class _Out:
    def __init__(self, gname, oid, ver):
        self.gname, self.id, self.ver = gname, oid, ver
        self.geo_xy = (0, 0)
        self.mode = None
        self.transform = 0
        self.scale = 1
        self.lpos = self.lsize = None
        self.xdg = 0
        self.ready = False
        self.name = ""
        self.surfs: dict[str, _Surf] = {}
        self.closed = 0
        self.lay = None

    def rect(self):
        if self.lsize and self.lsize[0] > 0:
            w, h = self.lsize
        elif self.mode:
            w, h = self.mode
            if self.transform in (1, 3, 5, 7):
                w, h = h, w
            w, h = int(math.ceil(w / max(1, self.scale))), int(math.ceil(h / max(1, self.scale)))
        else:
            return None
        x, y = self.lpos if self.lpos is not None else self.geo_xy
        return (x, y, w, h)


_KW_REMEMBER = r"""
var a = act();
r = {id: a ? S(a.internalId) : "", ours: a ? a.pid === PID : false};
"""

# KWin activates the layer surface the human clicked although it asks for no keyboard
# interactivity (measured on Plasma 5.27.5 Wayland: after a click on Stop the active window was
# Steel Hand's indicator, the user's window had lost keyboard focus): give it back -- only when the
# active window is OURS, to the window that was active when the pointer reached the button (else
# the topmost normal window that is not ours).
_KW_RESTORE = r"""
var a = act();
if (!a || a.pid !== PID) { r = {restored: false, why: a ? "active window is not ours" : "no active window"}; } else {
  var t = null, L = wins();
  if (TARGET) for (var i = 0; i < L.length; i++) if (S(L[i].internalId) === TARGET && L[i].pid !== PID) t = L[i];
  if (t && (t.minimized || t.deleted)) t = null;
  var via = "remembered";
  if (!t) {
    via = "stacking order";
    var so = workspace.stackingOrder;
    for (var i = so.length - 1; i >= 0; i--) {
      var w = so[i];
      if (w.pid !== PID && (w.normalWindow || w.dialog) && !w.minimized && !w.deleted) { t = w; break; }
    }
  }
  if (t) setAct(t);
  var b = act();
  r = {restored: !!t && !!b && b.pid !== PID, via: via, to: t ? S(t.caption) : ""};
}
"""


_KW_PROBE = r"""
r = {kwin6: workspace.activeWindow !== undefined};
"""


def kwin_focus_guard_wanted(desktop: str | None = None) -> bool:
    """Plasma (KWin) only: other compositors honour keyboard_interactivity none."""
    d = (desktop if desktop is not None else os.environ.get("XDG_CURRENT_DESKTOP", "")).lower()
    return "kde" in d.split(":") or d == "kde"


class KWinFocusGuard:
    """Remember the active window when the pointer reaches the Stop button, give the keyboard focus
    back to it after the press (see _KW_RESTORE).  Runs the KWin scripts on worker threads: the
    overlay's event loop never waits for D-Bus.  ``bridge_fn`` -> a deskbridge.KWin (tests: a fake)."""

    def __init__(self, bridge_fn=None, pid: int | None = None, delay: float = 0.05, on_restored=None):
        self.bridge_fn = bridge_fn
        self.pid = os.getpid() if pid is None else pid
        self.delay = delay
        self.target = ""
        self.t_remember = -1e9
        self.last: dict | None = None
        self._lock = threading.Lock()
        self._br = None
        self.dead = False
        self.on_restored = on_restored
        # does this KWin give the clicked layer surface the keyboard focus?  Measured: 5.27 yes, 6.8 no.
        # None until probe() answered (no hold before that)
        self.steals: bool | None = None

    def probe(self, sync: bool = False):
        def job():
            br = self._bridge()
            if br is None:
                return
            try:
                r = br.run(_KW_PROBE)
            except Exception:  # noqa: BLE001
                return
            self.steals = not r.get("kwin6")
        return self._go(job, sync)

    def _bridge(self):
        if self._br is None and not self.dead:
            try:
                if self.bridge_fn is not None:
                    self._br = self.bridge_fn()
                else:
                    from . import deskbridge
                    self._br = deskbridge.get("kwin")
            except Exception:  # noqa: BLE001
                self._br = None
            if self._br is None:
                self.dead = True          # no KWin scripting here: never try again
        return self._br

    def remember(self, now: float, sync: bool = False):
        if now - self.t_remember < 1.0:
            return None
        self.t_remember = now

        def job():
            br = self._bridge()
            if br is None:
                return
            try:
                r = br.run(_KW_REMEMBER, {"PID": self.pid})
            except Exception:  # noqa: BLE001
                return
            if r.get("id") and not r.get("ours"):
                with self._lock:
                    self.target = r["id"]
        return self._go(job, sync)

    def restore(self, sync: bool = False):
        def job():
            time.sleep(self.delay)          # KWin activates on the press: after it
            br = self._bridge()
            if br is None:
                return
            with self._lock:
                target = self.target
            try:
                self.last = br.run(_KW_RESTORE, {"PID": self.pid, "TARGET": target})
            except Exception as e:  # noqa: BLE001
                self.last = {"restored": False, "why": str(e)[:200]}
            finally:
                if self.on_restored is not None:
                    try:
                        self.on_restored()
                    except Exception:  # noqa: BLE001
                        pass
        return self._go(job, sync)

    @staticmethod
    def _go(job, sync):
        if sync:
            job()
            return None
        t = threading.Thread(target=job, daemon=True)
        t.start()
        return t


# Hyprland animates every geometry change of a layer surface: the hand (moved by its margins at each glide
# step) slid after the pointer, 175..300 px behind it mid-glide (Hyprland 0.57.2, default animations).  A
# runtime layer rule for our namespace only switches that off (gone on a config reload; set again by the
# next helper).  One syntax per Hyprland generation, the first one answered "ok" wins.  Checked with hyprctl
# on 0.57.2 (eval), 0.54.1 (match:namespace; "noanim" -> "invalid field noanim: missing a value") and
# 0.49.0 (noanim; match:namespace -> "Invalid rule found"); eval -> "unknown request" before Lua config.
HYPR_NO_ANIM = (
    ["eval", 'hl.layer_rule({ match = { namespace = "%s" }, no_anim = true })' % NAMESPACE],   # Lua config
    ["keyword", "layerrule", "match:namespace ^(%s)$, no_anim on" % NAMESPACE],                # 0.53+
    ["keyword", "layerrule", "noanim, ^(%s)$" % NAMESPACE],                                    # older
)


def hyprland_no_anim(env=None, run=subprocess.run, which=None) -> str | None:
    """On Hyprland, ask it not to animate our layer surfaces.  Returns the syntax that worked, None."""
    env = os.environ if env is None else env
    if not env.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return None
    import shutil
    exe = (which or shutil.which)("hyprctl")
    if not exe:
        return None
    for args in HYPR_NO_ANIM:
        try:
            r = run([exe] + args, capture_output=True, text=True, timeout=2.0)
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode == 0 and (r.stdout or "").strip().lower().startswith("ok"):
            return args[0] if args[0] == "eval" else args[2].split(",")[0]
    return None


class WlOverlay:
    name = "wayland-layer-shell"

    def __init__(self):
        from . import _wl
        self._wl = _wl
        try:
            self.w = _wl.Wl()
        except _wl.Unavailable as e:
            raise Unavailable(str(e))
        g = self.w.globals
        missing = [i for i in ("wl_compositor", "wl_shm", "zwlr_layer_shell_v1") if i not in g]
        if missing:
            self.w.close()
            raise Unavailable("compositor lacks %s" % ", ".join(missing))
        import cairo  # noqa: F401 - fail early if cairo is missing
        self.ctl = None
        self.h: dict = {}
        w = self.w
        self.comp_v = min(4, w.version_of("wl_compositor"))
        self.comp = w.bind("wl_compositor", self.comp_v)
        self.shm = w.bind("wl_shm", 1)
        self.h[self.shm] = lambda op, b: None
        self.lsh = w.bind("zwlr_layer_shell_v1", min(4, w.version_of("zwlr_layer_shell_v1")))
        opt = lambda iface, v: w.bind(iface, min(v, w.version_of(iface))) if iface in g else 0  # noqa: E731
        self.vpm = opt("wp_viewporter", 1)
        self.fsm = opt("wp_fractional_scale_manager_v1", 1)
        self.amm = opt("wp_alpha_modifier_v1", 1)
        self.csm = opt("wp_cursor_shape_manager_v1", 1)
        self.xdgm = opt("zxdg_output_manager_v1", 3)
        self.seat_v = min(5, w.version_of("wl_seat"))
        self.seat = opt("wl_seat", 5)
        if self.seat:
            self.h[self.seat] = self._on_seat
        self.can_alpha = bool(self.amm)
        self.ptr = self.touch = self.cdev = 0
        self.ptr_surf = 0
        self.ptr_xy = (0.0, 0.0)
        self.touch_ids: set = set()
        self.focus_guard = None
        self.holding = False
        if kwin_focus_guard_wanted():
            self.focus_guard = KWinFocusGuard(on_restored=self._focus_back)
            self.focus_guard.probe()
        self.outputs: dict[int, _Out] = {}
        for name, iface, ver in list(w.global_list):
            if iface == "wl_output":
                self._add_output(name, ver)
        self.capture = False
        self.pending = None
        self.te = None
        try:
            w.roundtrip(self._dispatch)
            w.roundtrip(self._dispatch)
        except (_wl.Unavailable, OSError, EOFError) as e:
            self.w.close()
            raise Unavailable("initial roundtrip failed: %s" % e)
        self.te = TextEngine()

    # -- plumbing
    def _dispatch(self, oid, op, body):
        if oid == self.w.reg:
            if op == 0:
                name, iface, ver = self._wl.parse_global(body)
                self.w.globals[iface] = (name, ver)
                self.w.global_list.append((name, iface, ver))
                if iface == "wl_output":
                    self._add_output(name, ver)
            elif op == 1:
                self._remove_output(struct.unpack_from("<I", body)[0])
            return
        fn = self.h.get(oid)
        if fn:
            fn(op, body)

    def _pump(self):
        for oid, op, body in self.w.events():
            self._dispatch(oid, op, body)

    def info(self) -> dict:
        return {"backend": self.name, "outputs": [dict(name=o.name, rect=o.rect(), scale=o.scale)
                                                   for o in self.outputs.values() if o.ready],
                "fractional_scale": bool(self.fsm and self.vpm), "alpha_modifier": bool(self.amm),
                "cursor_shape": bool(self.csm), "pointer": bool(self.seat)}

    # -- outputs
    def _add_output(self, gname, ver):
        if gname in self.outputs:
            return
        oid = self.w.bind_name(gname, "wl_output", min(4, ver))
        o = _Out(gname, oid, min(4, ver))
        self.outputs[gname] = o
        self.h[oid] = lambda op, b, o=o: self._on_output(o, op, b)
        if self.xdgm:
            o.xdg = self.w.new_id()
            self.w.send(self.xdgm, 1, struct.pack("<II", o.xdg, oid))
            self.h[o.xdg] = lambda op, b, o=o: self._on_xdg(o, op, b)

    def _remove_output(self, gname):
        o = self.outputs.pop(gname, None)
        if not o:
            return
        for s in list(o.surfs.values()):
            self._destroy_surf(s)
        o.surfs.clear()
        self.h.pop(o.id, None)
        self.h.pop(o.xdg, None)
        if o.xdg:
            self.w.send(o.xdg, 0)
        if o.ver >= 3:
            self.w.send(o.id, 0)
        self._layout_changed()

    def _on_output(self, o, op, body):
        if op == 0:
            x, y, _pw, _ph, _sub = struct.unpack_from("<iiiii", body, 0)
            off = 20
            _make, off = self._wl.rstr(body, off)
            _model, off = self._wl.rstr(body, off)
            o.geo_xy = (x, y)
            o.transform = struct.unpack_from("<i", body, off)[0]
        elif op == 1:
            flags, mw, mh, _r = struct.unpack_from("<Iiii", body, 0)
            if flags & 1:
                o.mode = (mw, mh)
        elif op == 2:
            o.ready = True
            self._layout_changed()
        elif op == 3:
            o.scale = max(1, struct.unpack_from("<i", body, 0)[0])
        elif op == 4:
            o.name = self._wl.rstr(body, 0)[0] or ""

    def _on_xdg(self, o, op, body):
        if op == 0:
            o.lpos = struct.unpack_from("<ii", body, 0)
        elif op == 1:
            o.lsize = struct.unpack_from("<ii", body, 0)
        elif op == 3 and not o.name:
            o.name = self._wl.rstr(body, 0)[0] or ""

    def _ready_outputs(self):
        return [o for o in self.outputs.values() if o.ready and o.rect()]

    def _layout_changed(self):
        if self.te is None or self.ctl is None:
            return
        outs = self._ready_outputs()
        u = union_rect([o.rect() for o in outs])
        boxes = []
        for o in outs:
            lay = self.ctl.measure_banner(self.te, o.rect()[2])
            if o.lay and o.lay != lay and "banner" in o.surfs:
                self._destroy_surf(o.surfs.pop("banner"))
            o.lay = lay
            if u:
                boxes.append(to_norm(hitbox_rect(o.rect(), lay, position()), u))
        self.ctl.set_hitboxes(boxes)

    # -- seat / pointer
    def _on_seat(self, op, body):
        if op != 0:
            return
        caps = struct.unpack_from("<I", body)[0]
        if caps & 1 and not self.ptr:
            self.ptr = self.w.new_id()
            self.w.send(self.seat, 0, struct.pack("<I", self.ptr))
            self.h[self.ptr] = self._on_ptr
            if self.csm:
                self.cdev = self.w.new_id()
                self.w.send(self.csm, 1, struct.pack("<II", self.cdev, self.ptr))
        if caps & 4 and not self.touch:
            self.touch = self.w.new_id()
            self.w.send(self.seat, 2, struct.pack("<I", self.touch))
            self.h[self.touch] = self._on_touch

    def _banner_of(self, sid):
        for o in self.outputs.values():
            s = o.surfs.get("banner")
            if s and s.sid == sid:
                return s
        return None

    def _in_btn(self, s, x, y) -> bool:
        lay = s.out.lay
        if not lay:
            return False
        bx, by, bw, bh = lay["btn"]
        return bx - 2 <= x <= bx + bw + 2 and by - 2 <= y <= by + bh + 2

    def _focus_back(self):
        """(guard thread) the focus was handed back after a Stop press: keys may be released now."""
        if self.focus_guard is not None and self.focus_guard.steals and self.ctl is not None:
            self.ctl.emit({"t": "focus_back"})

    def _hold(self, on: bool):
        """Tell the server to start no new key stroke while the human's pointer is on the Stop button --
        only where a press there takes the keyboard focus (KWin 5.27)."""
        fg = getattr(self, "focus_guard", None)
        if on and (fg is None or not fg.steals or self.ctl.model.phase == STOPPED):
            return                 # (stopped: nothing to protect; after Resume no hold until it re-enters)
        if bool(on) != getattr(self, "holding", False):
            self.holding = bool(on)
            self.ctl.emit({"t": "hold_on" if on else "hold_off"})

    def _on_ptr(self, op, body):
        if op == 0:  # enter(serial, surface, x, y)
            serial, sid, fx, fy = struct.unpack_from("<IIii", body)
            self.ptr_surf, self.ptr_xy = sid, (fx / 256.0, fy / 256.0)
            s = self._banner_of(sid)
            if s:
                if self.cdev:
                    self.w.send(self.cdev, 1, struct.pack("<II", serial, 4))  # shape: pointer (hand)
                self.ctl.on_hover(self._in_btn(s, *self.ptr_xy))
                fg = getattr(self, "focus_guard", None)
                if fg is not None:
                    fg.remember(time.monotonic())
                self._hold(True)       # (the banner's input region is the button only)
        elif op == 1:  # leave
            if self._banner_of(self.ptr_surf):
                self.ctl.on_hover(False)
                self.ctl.on_release()
            self._hold(False)
            self.ptr_surf = 0
        elif op == 2:  # motion(time, x, y)
            _t, fx, fy = struct.unpack_from("<Iii", body)
            self.ptr_xy = (fx / 256.0, fy / 256.0)
            s = self._banner_of(self.ptr_surf)
            if s:
                inside = self._in_btn(s, *self.ptr_xy)
                self.ctl.on_hover(inside)
                if not inside and self.ctl.model.hold_t0 is not None:
                    self.ctl.on_release()
        elif op == 3:  # button(serial, time, button, state)
            _s, _t, btn, state = struct.unpack_from("<IIII", body)
            s = self._banner_of(self.ptr_surf)
            if s and btn == 0x110:  # BTN_LEFT
                if state == 1 and self._in_btn(s, *self.ptr_xy):
                    self.ctl.on_press()
                    if self.ctl.model.phase == STOPPED:
                        self._hold(False)          # stopped now: the server aborts; no hold after Resume
                    fg = getattr(self, "focus_guard", None)
                    if fg is not None:
                        fg.restore()
                elif state == 0:
                    self.ctl.on_release()

    def _on_touch(self, op, body):
        if op == 0:  # down(serial, time, surface, id, x, y)
            _s, _t, sid, tid, fx, fy = struct.unpack_from("<IIIiii", body)
            s = self._banner_of(sid)
            if s and self._in_btn(s, fx / 256.0, fy / 256.0):
                self.touch_ids.add(tid)
                self.ctl.on_press()
        elif op == 1:  # up(serial, time, id)
            tid = struct.unpack_from("<IIi", body)[2]
            if tid in self.touch_ids:
                self.touch_ids.discard(tid)
                self.ctl.on_release()
        elif op == 4:  # cancel
            if self.touch_ids:
                self.touch_ids.clear()
                self.ctl.on_release()

    # -- surfaces
    def _placement(self, o, role):
        W, H = o.rect()[2:]
        T = min(BORDER_T, W // 2, H // 2)
        if role == "top":
            return 1 | 4 | 8, (0, T), (0, 0, 0, 0)
        if role == "bottom":
            return 2 | 4 | 8, (0, T), (0, 0, 0, 0)
        if role == "left":
            return 4 | 1 | 2, (T, 0), (T, 0, T, 0)
        if role == "right":
            return 8 | 1 | 2, (T, 0), (T, 0, T, 0)
        if role == "banner":
            lay = o.lay
            if position() == "bottom":
                return 2, (lay["w"], lay["h"]), (0, 0, BANNER_MARGIN, 0)
            return 1, (lay["w"], lay["h"]), (BANNER_MARGIN, 0, 0, 0)
        if role == "hand":
            return 1 | 4, (HAND_SURF, HAND_SURF), (0, 0, 0, 0)  # margins set per position
        return 1 | 4, (RIPPLE_SIZE, RIPPLE_SIZE), (0, 0, 0, 0)  # ripple: margins set per frame

    def _create(self, o, role):
        w = self.w
        s = _Surf(role, o)
        s.sid = w.new_id()
        w.send(self.comp, 0, struct.pack("<I", s.sid))
        self.h[s.sid] = lambda op, b: None
        if self.fsm and self.vpm:
            s.fs = w.new_id()
            w.send(self.fsm, 1, struct.pack("<II", s.fs, s.sid))
            self.h[s.fs] = lambda op, b, s=s: self._on_frac(s, op, b)
        if self.vpm:
            s.vp = w.new_id()
            w.send(self.vpm, 1, struct.pack("<II", s.vp, s.sid))
        if self.amm:
            s.am = w.new_id()
            w.send(self.amm, 1, struct.pack("<II", s.am, s.sid))
        reg = w.new_id()
        w.send(self.comp, 1, struct.pack("<I", reg))
        if role == "banner" and o.lay:
            bx, by, bw, bh = o.lay["btn"]
            w.send(reg, 1, struct.pack("<iiii", bx, by, bw, bh))
        w.send(s.sid, 5, struct.pack("<I", reg))  # input region: button only / empty = click-through
        w.send(reg, 0)
        s.lsid = w.new_id()
        w.send(self.lsh, 0, struct.pack("<III", s.lsid, s.sid, o.id) + struct.pack("<I", 3) + self._wl.pstr(NAMESPACE))
        self.h[s.lsid] = lambda op, b, s=s: self._on_ls(s, op, b)
        anchor, size, margin = self._placement(o, role)
        s.want, s.margin = size, margin
        w.send(s.lsid, 0, struct.pack("<II", *size))
        w.send(s.lsid, 1, struct.pack("<I", anchor))
        w.send(s.lsid, 2, struct.pack("<i", -1))   # never reserve space, never move windows
        w.send(s.lsid, 3, struct.pack("<iiii", *margin))
        w.send(s.lsid, 4, struct.pack("<I", 0))    # keyboard_interactivity: none
        w.send(s.sid, 6)
        o.surfs[role] = s
        return s

    def _on_frac(self, s, op, body):
        if op == 0:
            v = struct.unpack_from("<I", body)[0]
            if v != s.scale120:
                s.scale120, s.key = v, None

    def _on_ls(self, s, op, body):
        if op == 0:
            serial, cw, ch = struct.unpack_from("<III", body)
            self.w.send(s.lsid, 6, struct.pack("<I", serial))
            cw, ch = cw or s.want[0], ch or s.want[1]
            if (cw, ch) != (s.cw, s.ch) or not s.configured:
                s.key = None
            s.cw, s.ch, s.configured = cw, ch, True
        elif op == 1:  # closed by the compositor
            s.out.closed += 1
            if s.out.surfs.get(s.role) is s:
                del s.out.surfs[s.role]
            self._destroy_surf(s)

    def _destroy_surf(self, s):
        w = self.w
        if s.role == "banner" and getattr(self, "ptr_surf", 0) == s.sid:
            self._hold(False)                  # no leave event may come for a destroyed surface
        for oid in (s.sid, s.lsid, s.fs):
            self.h.pop(oid, None)
        try:
            if s.lsid:
                w.send(s.lsid, 7)
            for oid in (s.vp, s.fs, s.am):
                if oid:
                    w.send(oid, 0)
            w.send(s.sid, 0)
        except OSError:
            pass
        for b in s.bufs + ([s.blank] if s.blank else []):
            b.destroy()
        s.bufs, s.blank = [], None

    def _all_surfs(self):
        return [s for o in self.outputs.values() for s in o.surfs.values()]

    def _destroy_all(self):
        for o in self.outputs.values():
            for s in list(o.surfs.values()):
                self._destroy_surf(s)
            o.surfs.clear()

    def _scale(self, s):
        return s.scale120 or s.out.scale * 120

    def _buf_size(self, s):
        sc = self._scale(s)
        if s.fs and s.vp:
            return buffer_px(s.cw, sc), buffer_px(s.ch, sc), 1
        k = max(1, int(round(sc / 120.0)))
        return s.cw * k, s.ch * k, k

    def _free_buf(self, s, bw, bh):
        for b in list(s.bufs):
            if not b.busy and (b.w, b.h) != (bw, bh):
                b.destroy()
                s.bufs.remove(b)
        for b in s.bufs:
            if not b.busy:
                return b
        if len(s.bufs) < 2:
            b = _Buf(self, bw, bh)
            s.bufs.append(b)
            return b
        return None

    def _alpha_req(self, s, a):
        a = max(0.0, min(1.0, a))
        self.w.send(s.am, 1, struct.pack("<I", int(a * 0xFFFFFFFF)))
        s.alpha_sent = a

    def _paint(self, s, draw, key, alpha, look=None):
        """Draw into a free buffer, attach, damage, commit.  ``look``: a key of the drawing alone; a
        buffer of the same size whose pixels had that look is copied instead of drawn again (the
        hand: every glide step attaches a buffer, the drawing changes only near an edge or on a press)."""
        import cairo
        bw, bh, k = self._buf_size(s)
        b = self._free_buf(s, bw, bh)
        if b is None:
            return False
        if look is not None and b.look == look:
            pass                                    # this buffer already holds exactly that
        elif look is not None and s.look is not None and s.look[0] == look and len(s.look[1]) == len(b.mm):
            b.surf.flush()
            b.mm[:] = s.look[1]
            b.surf.mark_dirty()
        else:
            ctx = cairo.Context(b.surf)
            _clear(ctx)
            ctx.scale(bw / float(s.cw), bh / float(s.ch))
            draw(ctx)
            del ctx
            b.surf.flush()
            if look is not None:
                s.look = (look, bytes(b.mm))
        b.look = look
        w = self.w
        if s.vp:
            w.send(s.vp, 2, struct.pack("<ii", s.cw, s.ch))
        if self.comp_v >= 3:
            w.send(s.sid, 8, struct.pack("<i", k))
        w.send(s.sid, 1, struct.pack("<Iii", b.id, 0, 0))
        if self.comp_v >= 4:
            w.send(s.sid, 9, struct.pack("<iiii", 0, 0, bw, bh))
        else:
            w.send(s.sid, 2, struct.pack("<iiii", 0, 0, s.cw, s.ch))
        if s.am:
            self._alpha_req(s, alpha)
        w.send(s.sid, 6)
        b.busy = True
        s.key = key
        return True

    def render(self, now):
        ctl = self.ctl
        m = ctl.model
        if m.phase == HIDDEN:
            if self._all_surfs():
                self._destroy_all()
            return
        if self.capture:
            return
        fade = m.fade_alpha(now)
        balpha = m.border_alpha(now) * fade if self.amm else 1.0
        color = ctl.color()
        view = ctl.banner_view(now)
        vkey = ctl.view_key(view)
        u = union_rect([o.rect() for o in self._ready_outputs()])
        live = m.live_ripples(now)
        hv = ctl.hand_view(now)
        hand_out = None
        if hv and u:
            hg = from_norm(hv[0], hv[1], u)
            outs = self._ready_outputs()
            i = output_at(hg[0], hg[1], [o.rect() for o in outs])
            hand_out = outs[i] if i is not None else None
        for o in self._ready_outputs():
            if o.lay is None:
                self._layout_changed()
            if o.closed > 3:
                continue  # the compositor keeps closing our surfaces on this output: give up there
            r = o.rect()
            for role in SIDES + ("banner",):
                if role not in o.surfs:
                    self._create(o, role)
            mine = []
            if u:
                for nx, ny, t0 in live:
                    gx, gy = from_norm(nx, ny, u)
                    if r[0] <= gx < r[0] + r[2] and r[1] <= gy < r[1] + r[3]:
                        mine.append((gx - r[0], gy - r[1], t0))
            if mine and "ripple" not in o.surfs:
                self._create(o, "ripple")
            if hand_out is o and "hand" not in o.surfs:
                self._create(o, "hand")
            for role, s in list(o.surfs.items()):
                if not s.configured:
                    continue
                moved, look = False, None
                if role in SIDES:
                    key = ("strip", color, s.cw, s.ch, self._scale(s), r[2], r[3])
                    alpha = balpha
                    draw = lambda ctx, role=role, r=r: draw_strip(ctx, role, r[2], r[3], color)  # noqa: E731
                elif role == "banner":
                    key = ("banner", vkey, s.cw, s.ch, self._scale(s))
                    alpha = fade
                    lay = o.lay
                    draw = lambda ctx, lay=lay: draw_banner(ctx, lay, view, self.te)  # noqa: E731
                elif role == "hand":
                    alpha = fade
                    if hand_out is o:
                        sx, sy, tx, ty = hand_origin(hg[0] - r[0], hg[1] - r[1], r[2], r[3])
                        # every move attaches a freshly drawn buffer (52x52 px: cheap): Wayfire 0.11
                        # repaints nothing for a margin-only commit, so the hand left ghosts at its old
                        # places (one per swapchain buffer, flickering).  With no free buffer the move
                        # is still committed, margin only (below).
                        tx, ty = round(tx * 2) / 2.0, round(ty * 2) / 2.0
                        look = ("hand", tx, ty, hv[2], ctl.accent, s.cw, s.ch, self._scale(s))
                        key = look + (sx, sy)
                        if s.margin != (sy, 0, 0, sx):
                            s.margin = (sy, 0, 0, sx)
                            self.w.send(s.lsid, 3, struct.pack("<iiii", *s.margin))
                            moved = True
                        draw = lambda ctx, tx=tx, ty=ty, sc=hv[2]: draw_hand_surface(ctx, tx, ty, ctl.accent, sc)  # noqa: E731
                    else:
                        key = ("hand-empty",)
                        draw = _clear
                else:
                    alpha = fade
                    if mine:
                        lx, ly, _t = mine[-1]
                        sx, sy, _cx, _cy = ripple_origin(lx, ly, r[2], r[3])
                        items = [(x - sx, y - sy, t0) for x, y, t0 in mine]
                        # one paint per animation frame: buffer-release events must not drive extra paints
                        key = ("ripple", int(now * ANIM_FPS))
                        if s.margin != (sy, 0, 0, sx):
                            s.margin = (sy, 0, 0, sx)
                            self.w.send(s.lsid, 3, struct.pack("<iiii", *s.margin))
                        draw = lambda ctx, items=items: draw_ripple(ctx, items, now, ctl.accent)  # noqa: E731
                    else:
                        key = ("ripple-empty",)
                        draw = _clear
                if s.key != key:
                    if not self._paint(s, draw, key, alpha, look) and moved:
                        self.w.send(s.sid, 6)
                else:
                    commit = moved
                    if s.am and (s.alpha_sent is None or abs(s.alpha_sent - alpha) > 1.0 / 128):
                        self._alpha_req(s, alpha)
                        commit = True
                    if commit:
                        self.w.send(s.sid, 6)

    # -- capture handshake
    def hide_for_capture(self, done):
        surfs = [s for s in self._all_surfs() if s.configured and s.key is not None]
        self.capture = True
        if not surfs:
            done()
            return
        w = self.w
        now = time.monotonic()
        st = {"done": done, "need": {"sync", "frame"}, "deadline": now + FRAME_WAIT_S, "t0": now}
        fcb = w.new_id()
        w.send(surfs[0].sid, 3, struct.pack("<I", fcb))
        self.h[fcb] = lambda op, b: self._hide_progress("frame", fcb)
        for s in surfs:
            if s.am:
                self._alpha_req(s, 0.0)
            else:
                bw, bh, _k = self._buf_size(s)
                if s.blank is None or (s.blank.w, s.blank.h) != (bw, bh):
                    if s.blank:
                        s.blank.destroy()
                    s.blank = _Buf(self, bw, bh)   # zero-filled memfd = fully transparent
                w.send(s.sid, 1, struct.pack("<Iii", s.blank.id, 0, 0))
                if self.comp_v >= 4:
                    w.send(s.sid, 9, struct.pack("<iiii", 0, 0, bw, bh))
                else:
                    w.send(s.sid, 2, struct.pack("<iiii", 0, 0, s.cw, s.ch))
                s.key = None   # real content is re-drawn on show
            w.send(s.sid, 6)
        scb = w.sync()
        self.h[scb] = lambda op, b: self._hide_progress("sync", scb)
        self.pending = st

    def _hide_progress(self, what, oid):
        self.h.pop(oid, None)
        if self.pending:
            self.pending["need"].discard(what)
            self._hide_check(time.monotonic())

    def _hide_check(self, now):
        p = self.pending
        if not p:
            return
        if not p["need"] or ("sync" not in p["need"] and now >= p["deadline"]) or now >= p["t0"] + 0.5:
            self.pending = None
            self.hide_ms = (now - p["t0"]) * 1000.0
            p["done"]()

    def show_after_capture(self):
        self.capture = False
        if self.pending:      # server gave up waiting; ack anyway so ids stay in step
            p, self.pending = self.pending, None
            p["done"]()
        for s in self._all_surfs():
            s.alpha_sent = None
        self.render(time.monotonic())

    def next_wake(self, now):
        if self.pending:
            return max(0.0, self.pending["deadline"] - now)
        return None

    # -- loop
    def prepare(self, ctl):
        self.ctl = ctl
        self._layout_changed()

    def run(self, ctl):
        self.ctl = ctl
        threading.Thread(target=hyprland_no_anim, name="hypr-no-anim", daemon=True).start()
        self._layout_changed()
        ctl.update()
        fd = self.w.fileno()
        while ctl.running:
            self._pump()
            if self.pending:
                self._hide_check(time.monotonic())
            timeout = ctl.next_wake()
            try:
                r, _, _ = select.select([0, fd], [], [], timeout)
            except InterruptedError:
                continue
            if 0 in r:
                try:
                    data = os.read(0, 65536)
                except OSError:
                    data = b""
                ctl.feed(data)
            if fd in r:
                try:
                    self.w.read(0)
                except EOFError:
                    raise Unavailable("compositor closed the connection")
                self._pump()
            if self.pending:
                self._hide_check(time.monotonic())
            ctl.update()

    def close(self):
        try:
            self._destroy_all()
            if self.ptr and self.seat_v >= 3:
                self.w.send(self.ptr, 1)
            self.w.roundtrip(lambda *a: None, timeout=1.0)
        except Exception:  # noqa: BLE001
            pass
        self.w.close()


# --------------------------------------------------------------------------- GLib-driven backends
class _GLibLoop:
    """stdin + timers on a GLib main loop (for the GTK/X11 and notification backends)."""
    can_alpha = False

    def run(self, ctl):
        from gi.repository import GLib
        self.ctl = ctl
        self.GLib = GLib
        self.loop = GLib.MainLoop()
        self._timer = None

        def on_stdin(_fd, cond):
            try:
                data = os.read(0, 65536) if cond & GLib.IO_IN else b""
            except OSError:
                data = b""
            ctl.feed(data)
            self._kick()
            return ctl.running

        GLib.io_add_watch(0, GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, on_stdin)
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, self._on_signal)
        self.setup()
        ctl.update()
        self._kick()
        self.loop.run()

    def _on_signal(self):
        self.ctl.running = False
        self.loop.quit()
        return False

    def _kick(self):
        if not self.ctl.running:
            self.loop.quit()
            return
        if self._timer is not None:
            self.GLib.source_remove(self._timer)
        delay = self.ctl.next_wake()
        self._timer = self.GLib.timeout_add(max(1, int(delay * 1000)), self._on_timer)

    def _on_timer(self):
        self._timer = None
        self.ctl.update()
        self._kick()
        return False

    def setup(self):
        pass


class GtkOverlay(_GLibLoop):
    """X11: override-redirect GTK popups with an XShape input region (click-through)."""
    name = "x11-overlay"

    def __init__(self):
        why = gi_cairo_problem()
        if why:   # GTK's "draw" handler gets its cairo context through this bridge: nothing would draw
            raise Unavailable("PyGObject's cairo bridge is missing (%s; Debian/Ubuntu: python3-gi-cairo)" % why)
        os.environ["GDK_BACKEND"] = "x11"
        try:
            import gi
            gi.require_version("Gtk", "3.0")
            gi.require_version("Gdk", "3.0")
            from gi.repository import Gdk, Gtk
        except Exception as e:  # noqa: BLE001
            raise Unavailable("GTK 3 unavailable: %s" % e)
        ok = Gtk.init_check(None)
        ok = ok[0] if isinstance(ok, tuple) else ok
        if not ok:
            raise Unavailable("cannot open the X display with GTK")
        self.Gtk, self.Gdk = Gtk, Gdk
        import cairo
        self.cairo = cairo
        self.disp = Gdk.Display.get_default()
        if self.disp is None or "X11" not in type(self.disp).__name__:
            raise Unavailable("GDK did not open an X11 display")
        self.screen = self.disp.get_default_screen()
        self.rgba = self.screen.get_rgba_visual()
        self.argb = bool(self.rgba) and self.screen.is_composited()
        self.can_alpha = self.argb
        self.te = TextEngine()
        self.wins: dict = {}
        self.mons: list = []
        self.capture = False
        self.ctl = None
        self._keys: dict = {}
        self._raise_src = None

    def info(self):
        return {"backend": self.name, "argb": self.argb, "composited": self.screen.is_composited(),
                "monitors": self.mons}

    def prepare(self, ctl):
        self.ctl = ctl
        self._rebuild()

    def setup(self):
        self.disp.connect("monitor-added", lambda *a: self._rebuild())
        self.disp.connect("monitor-removed", lambda *a: self._rebuild())
        self.screen.connect("composited-changed", lambda *a: self._rebuild())
        self._rebuild()
        self._raise_src = self.GLib.timeout_add(1500, self._raise_all)

    def _monitors(self):
        out = []
        for i in range(self.disp.get_n_monitors()):
            g = self.disp.get_monitor(i).get_geometry()
            out.append((g.x, g.y, g.width, g.height))
        return out

    def _banner_areas(self):
        out = []
        for i, m in enumerate(self.mons):
            try:
                w = self.disp.get_monitor(i).get_workarea()
                out.append(banner_area(m, (w.x, w.y, w.width, w.height)))
            except Exception:  # noqa: BLE001
                out.append(m)
        return out

    def _rebuild(self):
        self.argb = bool(self.rgba) and self.screen.is_composited()
        self.can_alpha = self.argb
        if self.ctl is not None:
            self.ctl.model.fade_s = FADE_S if self.argb else 0.0
        self._destroy_all()
        self.mons = self._monitors()
        self.areas = self._banner_areas()
        u = union_rect(self.mons)
        self.lays = [self.ctl.measure_banner(self.te, a[2]) for a in self.areas]
        if u:
            self.ctl.set_hitboxes([to_norm(hitbox_rect(a, lay, position()), u) for a, lay in zip(self.areas, self.lays)])
        self.ctl.update()
        return False

    def _T(self):
        return BORDER_T if self.argb else OPAQUE_T

    def _geom(self, mi, role):
        x, y, W, H = self.mons[mi]
        if role in SIDES:
            sx, sy, sw, sh = strip_rect(role, W, H, self._T())
            return x + sx, y + sy, sw, sh
        lay = self.lays[mi]
        x, y, W, H = self.areas[mi]
        bx, by = banner_origin(W, H, lay["w"], lay["h"], position())
        return x + bx, y + by, lay["w"], lay["h"]

    def _mk(self, mi, role):
        Gtk, Gdk, cairo = self.Gtk, self.Gdk, self.cairo
        win = Gtk.Window(type=Gtk.WindowType.POPUP)
        win.set_app_paintable(True)
        win.set_decorated(False)
        win.set_accept_focus(False)
        if self.argb:
            win.set_visual(self.rgba)
        if role == "ripple":
            x, y, w, h = self.mons[mi][0], self.mons[mi][1], RIPPLE_SIZE, RIPPLE_SIZE
        elif role == "hand":
            x, y, w, h = self.mons[mi][0], self.mons[mi][1], HAND_SURF, HAND_SURF
        else:
            x, y, w, h = self._geom(mi, role)
        win.set_default_size(w, h)
        win.resize(w, h)
        win.move(x, y)
        win.connect("draw", self._on_draw, mi, role)
        if role == "banner":
            win.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
                           | Gdk.EventMask.ENTER_NOTIFY_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK
                           | Gdk.EventMask.POINTER_MOTION_MASK)
            win.connect("button-press-event", self._on_button, mi, True)
            win.connect("button-release-event", self._on_button, mi, False)
            win.connect("motion-notify-event", self._on_motion, mi)
            win.connect("leave-notify-event", self._on_leave)
        win.realize()
        if role == "banner":
            bx, by, bw, bh = self.lays[mi]["btn"]
            win.input_shape_combine_region(cairo.Region(cairo.RectangleInt(bx, by, bw, bh)))
            try:
                win.get_window().set_cursor(Gdk.Cursor.new_from_name(self.disp, "pointer"))
            except Exception:  # noqa: BLE001
                pass
            if not self.argb:
                win.shape_combine_region(cairo.Region([cairo.RectangleInt(*r) for r in pill_rects(w, h)]))
        else:
            win.input_shape_combine_region(cairo.Region())   # empty: every click passes through
        win.size = (w, h)
        self.wins[(mi, role)] = win
        return win

    def _in_btn(self, mi, x, y):
        bx, by, bw, bh = self.lays[mi]["btn"]
        return bx - 2 <= x <= bx + bw + 2 and by - 2 <= y <= by + bh + 2

    def _on_button(self, _w, ev, mi, down):
        if ev.button != 1:
            return True
        if down and self._in_btn(mi, ev.x, ev.y):
            self.ctl.on_press()
        elif not down:
            self.ctl.on_release()
        self._kick()
        return True

    def _on_leave(self, *_a):
        self.ctl.on_hover(False)
        self.ctl.on_release()
        self._kick()
        return False

    def _on_motion(self, _w, ev, mi):
        inside = self._in_btn(mi, ev.x, ev.y)
        self.ctl.on_hover(inside)
        if not inside and self.ctl.model.hold_t0 is not None:
            self.ctl.on_release()
        self._kick()
        return True

    def _on_draw(self, win, ctx, mi, role):
        now = time.monotonic()
        m = self.ctl.model
        x, y, W, H = self.mons[mi]
        fade = m.fade_alpha(now) if self.argb else 1.0
        if role in SIDES:
            if self.argb:
                draw_strip(ctx, role, W, H, self.ctl.color(), m.border_alpha(now) * fade, BORDER_T)
            else:
                w, h = win.size
                draw_strip_opaque(ctx, w, h, self.ctl.color(), role)
        elif role == "banner":
            if self.argb and fade < 1.0:
                ctx.push_group()
                draw_banner(ctx, self.lays[mi], self.ctl.banner_view(now), self.te)
                ctx.pop_group_to_source()
                ctx.paint_with_alpha(fade)
            else:
                draw_banner(ctx, self.lays[mi], self.ctl.banner_view(now), self.te, opaque=not self.argb)
        elif role == "hand":
            tx, ty, sc = getattr(win, "hand", (HAND_TIP_AT[0], HAND_TIP_AT[1], 1.0))
            if not self.argb:
                draw_hand_opaque(ctx, HAND_SURF, HAND_SURF, tx, ty, sc)
            elif fade < 1.0:
                ctx.push_group()
                draw_hand_surface(ctx, tx, ty, self.ctl.accent, sc)
                ctx.pop_group_to_source()
                _clear(ctx)
                ctx.paint_with_alpha(fade)
            else:
                draw_hand_surface(ctx, tx, ty, self.ctl.accent, sc)
        else:
            items = getattr(win, "items", [])
            if self.argb:
                draw_ripple(ctx, items, now, self.ctl.accent)
            else:
                acc = self.ctl.accent
                ctx.set_source_rgb(*acc)
                ctx.paint()
        return True

    def _destroy_all(self):
        for win in self.wins.values():
            win.destroy()
        self.wins.clear()
        self._keys.clear()

    def _raise_all(self):
        if not self.capture and self.ctl is not None and self._banner_areas() != getattr(self, "areas", None):
            self._rebuild()            # a panel appeared / moved: the work area changed
        if not self.capture:
            for win in self.wins.values():
                gw = win.get_window()
                if gw is not None and win.get_visible():
                    gw.raise_()
        return True

    def render(self, now):
        m = self.ctl.model
        if m.phase == HIDDEN:
            if self.wins:
                self._destroy_all()
            return
        if self.capture or not self.mons:
            return
        u = union_rect(self.mons)
        live = m.live_ripples(now)
        hv = self.ctl.hand_view(now)
        hand_mi, hg = None, None
        if hv and u:
            hg = from_norm(hv[0], hv[1], u)
            hand_mi = output_at(hg[0], hg[1], self.mons)
        for mi, r in enumerate(self.mons):
            for role in SIDES + ("banner",):
                win = self.wins.get((mi, role)) or self._mk(mi, role)
                if not win.get_visible():
                    win.show()
                    win.get_window().raise_()
                if role in SIDES:
                    key = (self.ctl.color(), round(m.border_alpha(now) * m.fade_alpha(now), 2) if self.argb else 1)
                else:
                    key = (self.ctl.view_key(self.ctl.banner_view(now)), round(m.fade_alpha(now), 2) if self.argb else 1)
                if self._keys.get((mi, role)) != key:
                    self._keys[(mi, role)] = key
                    win.queue_draw()
            mine = []
            for nx, ny, t0 in live:
                gx, gy = from_norm(nx, ny, u)
                if r[0] <= gx < r[0] + r[2] and r[1] <= gy < r[1] + r[3]:
                    mine.append((gx - r[0], gy - r[1], t0))
            rw = self.wins.get((mi, "ripple"))
            if mine:
                rw = rw or self._mk(mi, "ripple")
                lx, ly, _t = mine[-1]
                sx, sy, cx, cy = ripple_origin(lx, ly, r[2], r[3])
                rw.move(r[0] + sx, r[1] + sy)
                rw.items = [(x - sx, y - sy, t0) for x, y, t0 in mine]
                if not self.argb:
                    p = min(0.999, max(0.0, (now - mine[-1][2]) / RIPPLE_S))
                    rad = 6 + (1 - (1 - p) ** 3) * (RIPPLE_SIZE / 2.0 - 8)
                    rects = ring_rects(cx, cy, rad, rad - 3) or [(0, 0, 1, 1)]
                    rw.shape_combine_region(self.cairo.Region([self.cairo.RectangleInt(*q) for q in rects]))
                if not rw.get_visible():
                    rw.show()
                rw.get_window().raise_()
                rw.queue_draw()
            elif rw is not None and rw.get_visible():
                rw.hide()
            self._render_hand(mi, r, hg if hand_mi == mi else None, hv, m.fade_alpha(now))

    def _render_hand(self, mi, r, hg, hv, fade):
        """The steel hand's window on monitor ``mi``: moved / redrawn only when something changed."""
        hw = self.wins.get((mi, "hand"))
        if hg is None:
            if hw is not None and hw.get_visible():
                hw.hide()
            return
        hw = hw or self._mk(mi, "hand")
        sx, sy, tx, ty = hand_origin(hg[0] - r[0], hg[1] - r[1], r[2], r[3])
        pos = (r[0] + sx, r[1] + sy)
        if getattr(hw, "pos", None) != pos:
            hw.move(*pos)
            hw.pos = pos
        tx, ty = round(tx * 2) / 2.0, round(ty * 2) / 2.0
        look = (tx, ty, hv[2])
        if getattr(hw, "hand", None) != look:
            hw.hand = look
            if not self.argb:
                rects = hand_rects(tx, ty, hv[2]) or [(0, 0, 1, 1)]
                hw.shape_combine_region(self.cairo.Region([self.cairo.RectangleInt(*q) for q in rects]))
            hw.queue_draw()
        key = round(fade, 2) if self.argb else 1
        if self._keys.get((mi, "hand")) != key:
            self._keys[(mi, "hand")] = key
            hw.queue_draw()
        if not hw.get_visible():
            hw.show()
            hw.get_window().raise_()

    def hide_for_capture(self, done):
        self.capture = True
        vis = [w for w in self.wins.values() if w.get_visible()]
        if not vis:
            done()
            return
        for w in vis:
            w.hide()
        self.disp.flush()
        self.disp.sync()
        self.GLib.timeout_add(int(X11_SETTLE_S * 1000), lambda: (done(), False)[1])

    def show_after_capture(self):
        self.capture = False
        self._keys.clear()
        self.render(time.monotonic())

    def close(self):
        self._destroy_all()
        try:
            self.disp.flush()
        except Exception:  # noqa: BLE001
            pass


class NotifyIndicator(_GLibLoop):
    """Desktop notification fallback (no overlay possible).  `bus` may be injected for tests.

    On GNOME Shell the notification is a short critical banner (with Stop) at the start of each
    control session / state change, then a low-urgency copy in the message tray (see the module
    docstring); ``when_clear`` lets the server wait until that banner is gone."""
    name = "notification"
    min_idle_s = NOTIFY_MIN_IDLE_S
    BUS = "org.freedesktop.Notifications"
    PATH = "/org/freedesktop/Notifications"

    def __init__(self, bus=None, banner_s=None):
        try:
            import gi
            gi.require_version("Gio", "2.0")
            from gi.repository import Gio, GLib
        except Exception as e:  # noqa: BLE001
            raise Unavailable("PyGObject unavailable: %s" % e)
        self.Gio, self.GLib = Gio, GLib
        try:
            self.bus = bus or Gio.bus_get_sync(Gio.BusType.SESSION, None)
            caps = self._call("GetCapabilities", None)[0]
        except Exception as e:  # noqa: BLE001
            raise Unavailable("no notification daemon on the session bus: %s" % e)
        self.caps = list(caps)
        self.has_actions = "actions" in self.caps
        try:
            self.server_name = str(self._call("GetServerInformation", None)[0])
        except Exception:  # noqa: BLE001
            self.server_name = ""
        self.gnome = self.server_name == "gnome-shell"
        self.banner_s = banner_seconds() if banner_s is None else banner_s
        self.nid = 0
        self.shown = None
        self.dismissed = None
        self.ctl = None
        self.capture = False
        self.content = None          # (summary, body, actions) of what is shown
        self.banner_until = None     # GNOME: the banner is up until then (monotonic), then -> tray
        self.clear_at = 0.0          # GNOME: nothing of ours covers the screen from then on
        self._waiters: list = []
        self.bus.signal_subscribe(self.BUS, self.BUS, "ActionInvoked", self.PATH, None, 0, self._on_signal_cb)
        self.bus.signal_subscribe(self.BUS, self.BUS, "NotificationClosed", self.PATH, None, 0, self._on_signal_cb)

    def info(self):
        i = {"backend": self.name, "capabilities": self.caps, "stop_action": self.has_actions,
             "server": self.server_name,
             "note": "no overlay is possible here; the notification may appear in screenshots"}
        if self.gnome:
            i["banner_gate"] = self.banner_s > 0
            i["banner_s"] = self.banner_s
            i["note"] = ("GNOME: a %.0f s banner with Stop at the start of each control session (the AI waits "
                         "until it is gone), then a low-urgency notification in the message tray (clock menu, "
                         "Stop under its expand arrow)" % self.banner_s)
        return i

    def _call(self, method, params, timeout=2000):
        r = self.bus.call_sync(self.BUS, self.PATH, self.BUS, method, params, None, 0, timeout, None)
        return r.unpack() if r is not None else ()

    def _now(self):
        return self.ctl.clock() if self.ctl is not None else time.monotonic()

    def _on_signal_cb(self, _conn, _sender, _path, _iface, signal_name, params, *_ud):
        args = params.unpack() if hasattr(params, "unpack") else tuple(params)
        self.on_signal(signal_name, args)

    def on_signal(self, name, args):
        if name == "ActionInvoked":
            nid, key = args[0], args[1]
            if nid == self.nid and key == "stop" and self.ctl is not None:
                self.ctl.user_stop()
        elif name == "NotificationClosed":
            nid = args[0]
            reason = args[1] if len(args) > 1 else 0
            if nid == self.nid:
                if self.banner_until is not None:
                    # the human closed the GNOME banner: it is gone, but keep Stop reachable in the
                    # tray (a low-urgency copy never pops up a banner)
                    self.nid = 0
                    self._to_tray(self._now())
                    if self.ctl is not None:
                        self.ctl.update()
                    return
                if reason == 2:        # dismissed by the user: don't nag until the state changes
                    self.dismissed = self.shown
                self.shown = None

    def want(self):
        m = self.ctl.model
        if m.phase in (HIDDEN, FADING):
            return None
        if m.phase == STOPPED:
            return ("stopped", m.reason)
        return ("active",)

    # -- GNOME banner gate
    def is_clear(self, now) -> bool:
        return self.banner_until is None and now >= self.clear_at

    def when_clear(self, cb):
        """Call cb() as soon as no banner of ours covers the screen (at once if none does)."""
        if self.is_clear(self._now()):
            cb()
        else:
            self._waiters.append(cb)

    def _fire_clear(self, now):
        if self._waiters and self.is_clear(now):
            w, self._waiters = self._waiters, []
            for cb in w:
                cb()

    def next_wake(self, now):
        if self.banner_until is not None:
            return max(0.0, self.banner_until - now)
        if self._waiters:
            return max(0.0, self.clear_at - now)
        return None

    def _notify(self, urgency, rid=0):
        summary, body, actions = self.content
        GLib = self.GLib
        hints = {"urgency": GLib.Variant("y", urgency), "resident": GLib.Variant("b", True),
                 "category": GLib.Variant("s", "device")}
        params = GLib.Variant("(susssasa{sv}i)", ("Steel Hand", rid, "input-mouse", summary, body,
                                                  actions, hints, 0))
        return self._call("Notify", params)[0]

    def _close(self, nid):
        if nid:
            try:
                self._call("CloseNotification", self.GLib.Variant("(u)", (nid,)))
            except Exception:  # noqa: BLE001
                pass

    def _to_tray(self, now):
        """GNOME: drop the banner, re-post the same notification with low urgency (no banner)."""
        old, self.nid = self.nid, 0
        self.banner_until = None
        self.clear_at = now + BANNER_SETTLE_S
        self._close(old)     # a closed banner vanishes at once (no hide animation)
        try:
            self.nid = self._notify(0)
        except Exception as e:  # noqa: BLE001
            self.ctl.emit({"t": "error", "msg": "Notify (tray) failed: %s" % e})

    def render(self, now):
        try:
            self._render(now)
        finally:
            self._fire_clear(now)

    def _render(self, now):
        want = self.want()
        if want is None:
            self.dismissed = None   # a new session may notify again
        if want == self.shown:
            if self.banner_until is not None and now >= self.banner_until:
                self._to_tray(now)
            return
        GLib = self.GLib
        if want is None:
            if self.nid and self.shown is not None:
                self._close(self.nid)
            self.shown, self.dismissed = None, None
            if self.banner_until is not None:
                self.banner_until, self.clear_at = None, now + BANNER_SETTLE_S
            return
        if want == self.dismissed:
            return
        S = self.ctl.S
        stop = self.ctl.stop_path
        if want[0] == "active":
            summary, body = S["notify_summary"], S["notify_body"].format(stop=stop)
            actions = ["stop", S["stop"]] if self.has_actions else []
        else:
            summary = S["notify_stopped"] if want[1] != "env" else S["disabled"]
            body = S["notify_stopped_body"].format(stop=stop) if want[1] != "env" else ""
            actions = []
        self.content = (summary, body, list(actions))
        try:
            if self.gnome:
                # a replaced GNOME notification pops its banner again: start afresh, banner first
                old, self.nid = self.nid, 0
                self._close(old)
                if self.banner_s > 0:
                    self.nid = self._notify(2)
                    self.banner_until = now + self.banner_s
                else:
                    self.nid = self._notify(0)
                    self.banner_until = None
            else:
                self.nid = self._notify(2, self.nid)
            self.shown = want
        except Exception as e:  # noqa: BLE001
            self.ctl.emit({"t": "error", "msg": "Notify failed: %s" % e})
            self.shown = want   # do not retry in a tight loop
            self.banner_until = None

    def hide_for_capture(self, done):
        done()   # a notification cannot be hidden from a capture (the server waits for "clear" first)

    def show_after_capture(self):
        pass

    def close(self):
        if self.nid and self.shown is not None:
            try:
                self._call("CloseNotification", self.GLib.Variant("(u)", (self.nid,)), timeout=500)
            except Exception:  # noqa: BLE001
                pass


# --------------------------------------------------------------------------- helper entry point
def _set_pdeathsig():
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(1, int(signal.SIGTERM), 0, 0, 0)  # PR_SET_PDEATHSIG
    except Exception:  # noqa: BLE001
        pass


def _session():
    try:
        from . import env
        return env.session_type()
    except Exception:  # noqa: BLE001
        return "tty"


def candidates(backend: str = "auto", session: str | None = None) -> list:
    if backend != "auto":
        return [backend]   # explicit choice (unknown names fail in make_backend)
    if mode() == "notify":
        return ["notify"]
    session = session or _session()
    if session == "wayland":
        return ["wayland", "notify"]
    if session == "x11":
        return ["x11", "notify"]
    return ["notify"]


def make_backend(name):
    if name == "wayland":
        return WlOverlay()
    if name == "x11":
        return GtkOverlay()
    if name == "notify":
        return NotifyIndicator()
    if name == "fake":
        from . import _fakes
        return _fakes.FakeIndicatorBackend()
    raise Unavailable("unknown backend %r" % name)


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    def opt(name, default=None):
        if name in argv:
            i = argv.index(name)
            if i + 1 < len(argv):
                return argv[i + 1]
        return default

    parent = opt("--parent")
    parent = int(parent) if parent and parent.isdigit() else None
    _set_pdeathsig()
    if parent and os.getppid() != parent:
        return 0   # the server died before we even started
    out_fd = os.dup(1)
    os.dup2(2, 1)          # nothing but protocol lines may reach the server
    sys.stdout = sys.stderr

    def on_term(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    signal.signal(signal.SIGHUP, on_term)
    ctl = Controller(out_fd=out_fd, stop_path=opt("--stop-file"), parent=parent)
    failures = {}
    backend = None
    for name in candidates(opt("--backend", "auto")):
        try:
            backend = make_backend(name)
            break
        except Exception as e:  # noqa: BLE001
            failures[name] = "%s: %s" % (type(e).__name__, e)
    if backend is None:
        ctl.emit({"t": "error", "msg": "no indicator backend works here", "failures": failures})
        return 2
    backend.ctl = ctl
    ctl.attach(backend)
    prep = getattr(backend, "prepare", None)
    if prep:
        try:
            prep(ctl)   # reports hit-boxes before "ready", so the server never acts without them
        except Exception as e:  # noqa: BLE001
            ctl.emit({"t": "error", "msg": "prepare: %s: %s" % (type(e).__name__, e)})
    try:
        info = backend.info()
    except Exception as e:  # noqa: BLE001
        info = {"error": str(e)}
    ctl.emit({"t": "ready", "backend": backend.name, "info": info, "failures": failures})
    rc = 0
    try:
        backend.run(ctl)
    except SystemExit:
        pass
    except Exception as e:  # noqa: BLE001
        ctl.emit({"t": "error", "msg": "%s crashed: %s: %s" % (backend.name, type(e).__name__, e)})
        rc = 3
    finally:
        try:
            backend.close()
        except Exception:  # noqa: BLE001
            pass
    return rc


# --------------------------------------------------------------------------- server-side client
class Client:
    """Owns one helper process.  Thread-safe enough for the single-threaded server plus the
    reader thread it starts."""

    def __init__(self, backend="auto", stop_path=None, log_path=None, env=None, python=None, on_event=None):
        """``on_event(t)``: called from the reader thread for every helper event that is not part of
        the request/ack plumbing (e.g. "user_stop" the instant the human clicks Stop)."""
        self.on_event = on_event
        self.backend_req = backend
        self.stop_path = stop_path or default_stop_path()
        self.log_path = log_path
        self.env = env
        self.python = python or sys.executable
        self.proc = None
        self.backend = None
        self.info: dict = {}
        self.failures: dict = {}
        self.hitboxes: list = []
        self.errors: list = []
        self.events: list = []
        self.last_hide_ms = None
        self.last_banner_wait_ms = None
        self.hide_stats: list = []
        self._cv = threading.Condition()
        self._ready = False
        self._dead = False
        self._acked: set = set()
        self._seq = 0
        self._wlock = threading.Lock()
        self.started_at = None
        self.stuck = False

    @property
    def alive(self) -> bool:
        return self.proc is not None and not self._dead and self.proc.poll() is None

    def start(self, timeout=STARTUP_TIMEOUT_S) -> bool:
        pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(self.env if self.env is not None else os.environ)
        env["PYTHONPATH"] = pkg_parent + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
        argv = [self.python, "-m", "steelhand.indicator", "--backend", self.backend_req,
                "--parent", str(os.getpid()), "--stop-file", self.stop_path]
        err = subprocess.DEVNULL
        logf = None
        if self.log_path:
            logf = open_private_log(self.log_path, LOG_MAX_BYTES)
            if logf is not None:
                err = logf
        try:
            self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
                                         env=env, cwd="/", close_fds=True)
        except OSError as e:
            self.errors.append("spawn failed: %s" % e)
            return False
        finally:
            if logf:
                logf.close()
        try:
            os.set_blocking(self.proc.stdin.fileno(), False)   # send() must never block the server
        except (OSError, ValueError):
            pass
        self.started_at = time.monotonic()
        threading.Thread(target=self._reader, name="indicator-reader", daemon=True).start()
        deadline = time.monotonic() + timeout
        with self._cv:
            while not self._ready and not self._dead:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._cv.wait(left)
            ok = self._ready and not self._dead
        if not ok:
            self.errors.append("helper did not become ready (%s)" % ("exited" if self._dead else "timeout"))
            self.close(timeout=0.5)
        return ok

    def _reader(self):
        try:
            for line in self.proc.stdout:
                m = parse_message(line)
                if m is None:
                    continue
                t = m["t"]
                with self._cv:
                    if t == "ready":
                        self.backend, self.info = m.get("backend"), m.get("info") or {}
                        self.failures = m.get("failures") or {}
                        self._ready = True
                    elif t == "hitbox":
                        boxes = m.get("boxes")
                        if isinstance(boxes, list):
                            self.hitboxes = [b for b in boxes if isinstance(b, list) and len(b) == 4
                                             and all(isinstance(v, (int, float)) for v in b)]
                    elif t in ("hidden", "clear"):
                        self._acked.add(m.get("id"))
                    elif t == "error":
                        self.errors.append(str(m.get("msg"))[:300])
                        if m.get("failures"):
                            self.failures = m["failures"]
                    else:
                        self.events.append(t)
                        del self.events[:-50]
                    self._cv.notify_all()
                if t not in ("ready", "hitbox", "hidden", "clear", "error", "pong") and self.on_event is not None:
                    try:
                        self.on_event(t)
                    except Exception:  # noqa: BLE001 - never kill the reader
                        pass
        except (OSError, ValueError):
            pass
        finally:
            with self._cv:
                self._dead = True
                self._cv.notify_all()
            if self.on_event is not None:
                try:
                    self.on_event("helper_gone")     # e.g. drop a hover hold the helper can no longer end
                except Exception:  # noqa: BLE001
                    pass

    def send(self, obj, timeout=SEND_TIMEOUT_S) -> bool:
        """Write one command without ever blocking for long: the pipe is non-blocking; if the
        helper stops reading (stalled compositor, hung helper) and the line cannot be written
        within ``timeout``, the helper is treated as dead and killed (the server respawns one
        per its policy)."""
        if not self.alive:
            return False
        data = memoryview((json.dumps(obj, separators=(",", ":")) + "\n").encode())
        try:
            with self._wlock:
                fd = self.proc.stdin.fileno()
                deadline = time.monotonic() + timeout
                while data:
                    try:
                        n = os.write(fd, data)
                        data = data[n:]
                    except BlockingIOError:
                        left = deadline - time.monotonic()
                        if left <= 0:
                            self._stuck()
                            return False
                        select.select([], [fd], [], min(left, 0.05))
            return True
        except (OSError, ValueError):
            with self._cv:
                self._dead = True
                self._cv.notify_all()
            return False

    def try_send(self, obj) -> bool:
        """A non-critical command (the hand's position during a glide): written only if that can be
        done at once, else dropped -- never waits for the pipe or for another sender, and a full pipe
        is not taken for a stuck helper here (the next critical command decides that)."""
        if not self.alive:
            return False
        data = (json.dumps(obj, separators=(",", ":")) + "\n").encode()
        if len(data) > 512:              # PIPE_BUF: only short lines are written atomically
            return False
        if not self._wlock.acquire(blocking=False):
            return False
        try:
            fd = self.proc.stdin.fileno()
            try:
                n = os.write(fd, data)
            except BlockingIOError:
                self.dropped = getattr(self, "dropped", 0) + 1
                return False
            return n == len(data)        # (a pipe write <= PIPE_BUF is all or nothing)
        except (OSError, ValueError):
            with self._cv:
                self._dead = True
                self._cv.notify_all()
            return False
        finally:
            self._wlock.release()

    def _stuck(self):
        self.stuck = True
        self.errors.append("helper stopped reading its commands (pipe full): killed")
        with self._cv:
            self._dead = True
            self._cv.notify_all()
        try:
            self.proc.kill()
        except OSError:
            pass

    @property
    def banner_gate(self) -> bool:
        """The helper shows a banner that covers the screen for a while (GNOME notification mode)."""
        return bool(self.info.get("banner_gate"))

    def wait_clear(self, timeout=None, abort=None) -> bool:
        """Block until no banner of the indicator covers the screen (GNOME: the session-start
        notification banner), at most ``timeout`` s (default: the helper's banner time + a pad).
        ``abort()`` returning true ends the wait early (kill switch, cancel).  True = clear.
        Returns at once for every backend that never covers the screen."""
        if not self.banner_gate or not self.alive:
            return True
        if timeout is None:
            try:
                timeout = float(self.info.get("banner_s") or 0) + BANNER_WAIT_PAD_S
            except (TypeError, ValueError):
                timeout = GNOME_BANNER_S + BANNER_WAIT_PAD_S
        with self._cv:
            self._seq += 1
            sid = self._seq
        t0 = time.monotonic()
        ok = False
        if self.send({"t": "sync", "id": sid}):
            deadline = t0 + timeout
            with self._cv:
                while sid not in self._acked and not self._dead:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break
                    if abort is not None:
                        try:
                            if abort():
                                break
                        except Exception:  # noqa: BLE001
                            pass
                        left = min(left, 0.05)
                    self._cv.wait(left)
                ok = sid in self._acked
                self._acked.discard(sid)
        self.last_banner_wait_ms = (time.monotonic() - t0) * 1000.0
        return ok

    @contextlib.contextmanager
    def hidden(self, timeout=HIDE_TIMEOUT_S):
        """Hide the overlay for a capture: yields True if the helper confirmed in time."""
        if not self.alive:
            yield False
            return
        with self._cv:
            self._seq += 1
            sid = self._seq
        t0 = time.monotonic()
        ok = False
        if self.send({"t": "hide", "id": sid}):
            deadline = t0 + timeout
            with self._cv:
                while sid not in self._acked and not self._dead:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break
                    self._cv.wait(left)
                ok = sid in self._acked
                self._acked.discard(sid)
        self.last_hide_ms = (time.monotonic() - t0) * 1000.0
        self.hide_stats.append(round(self.last_hide_ms, 2))
        del self.hide_stats[:-100]
        try:
            yield ok
        finally:
            self.send({"t": "show", "id": sid})
            with self._cv:
                self._acked.discard(sid)

    def close(self, timeout=1.0):
        p = self.proc
        if p is None:
            return
        self.send({"t": "quit"})
        try:
            p.stdin.close()
        except OSError:
            pass
        try:
            p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            try:
                p.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        try:
            p.stdout.close()
        except OSError:
            pass
        with self._cv:
            self._dead = True
            self._cv.notify_all()


def open_private_log(path, max_bytes):
    """Open a log file for appending, created 0600 (an existing one is chmod-ed 0600), after
    rotating it to <path>.1 once it is larger than max_bytes.  None if impossible."""
    try:
        os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
        try:
            if os.path.getsize(path) > max_bytes:
                os.replace(path, path + ".1")
        except OSError:
            pass
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        return os.fdopen(fd, "ab")
    except OSError:
        return None


def pycairo_problem():
    """None if pycairo imports, else why (the overlay backends need it)."""
    try:
        import cairo  # noqa: F401
        return None
    except Exception as e:  # noqa: BLE001
        return "%s: %s" % (type(e).__name__, e)


def gi_cairo_problem():
    """None if PyGObject can hand cairo contexts to GTK / PangoCairo (gi.require_foreign("cairo")),
    else why.  Debian/Ubuntu ship that bridge separately (python3-gi-cairo); without it the X11
    overlay cannot draw (seen on Debian 12 Plasma: pycairo installed, bridge missing)."""
    try:
        import gi
        gi.require_foreign("cairo")
        return None
    except Exception as e:  # noqa: BLE001
        return "%s: %s" % (type(e).__name__, e)


# --------------------------------------------------------------------------- diagnostics
def backend_info() -> dict:
    """What the indicator would use here and why (never draws anything)."""
    info = {"mode": mode(), "idle_s": idle_seconds(), "position": position(), "lang": lang(),
            "color": _hex(accent()), "session_type": _session(),
            "capture_cleanliness": "hide -> ack -> capture -> show handshake (hard timeout %d ms)"
                                   % int(HIDE_TIMEOUT_S * 1000)}
    if info["mode"] == "off":
        info["backend"] = "disabled"
        info["note"] = "STEELHAND_INDICATOR=off: the human gets NO on-screen sign of AI control"
        return info
    probes = {}
    order = candidates()
    cairo_err = pycairo_problem()
    info["pycairo"] = cairo_err is None
    for name in order:
        try:
            if name in ("wayland", "x11") and cairo_err:
                probes[name] = {"ok": False, "missing": ["pycairo (python3-cairo / python3-gi-cairo)"],
                                "error": "pycairo is not installed: " + cairo_err}
                continue
            if name == "wayland":
                from . import _wl
                w = _wl.Wl()
                try:
                    g = w.globals
                    missing = [i for i in ("wl_compositor", "wl_shm", "zwlr_layer_shell_v1") if i not in g]
                    probes[name] = {"ok": not missing, "missing": missing,
                                    "outputs": sum(1 for _n, i, _v in w.global_list if i == "wl_output"),
                                    "fractional_scale": "wp_fractional_scale_manager_v1" in g and "wp_viewporter" in g,
                                    "alpha_modifier (pulse/fade)": "wp_alpha_modifier_v1" in g}
                finally:
                    w.close()
            elif name == "x11":
                from . import env
                import importlib.util
                probes[name] = {"ok": bool(env.x11_display()) and importlib.util.find_spec("gi") is not None,
                                "display": env.x11_display()}
                gerr = gi_cairo_problem()
                if gerr:
                    probes[name].update(ok=False, missing=["python3-gi-cairo (PyGObject's cairo bridge)"],
                                        error="PyGObject's cairo bridge is missing: " + gerr)
            elif name == "notify":
                import gi
                gi.require_version("Gio", "2.0")
                from gi.repository import Gio
                bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
                r = bus.call_sync(NotifyIndicator.BUS, NotifyIndicator.PATH, NotifyIndicator.BUS, "GetCapabilities",
                                  None, None, 0, 1000, None)
                caps = list(r.unpack()[0])
                probes[name] = {"ok": True, "capabilities": caps, "stop_action": "actions" in caps}
                try:
                    r = bus.call_sync(NotifyIndicator.BUS, NotifyIndicator.PATH, NotifyIndicator.BUS,
                                      "GetServerInformation", None, None, 0, 1000, None)
                    probes[name]["server"] = str(r.unpack()[0])
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001
            probes[name] = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    info["probes"] = probes
    chosen = next((n for n in order if probes.get(n, {}).get("ok")), None)
    info["backend"] = {"wayland": WlOverlay.name, "x11": GtkOverlay.name, "notify": NotifyIndicator.name,
                       None: "none"}[chosen]
    if cairo_err and any(n in ("wayland", "x11") for n in order):
        info["overlay_unavailable"] = ("pycairo is NOT installed, so the on-screen overlay (glowing border "
                                       "+ Stop button) is unavailable; install python3-cairo (Debian/Ubuntu: "
                                       "python3-cairo / python3-gi-cairo, Fedora: python3-cairo, Arch: "
                                       "python-cairo)")
    elif "x11" in order and probes.get("x11", {}).get("missing"):
        info["overlay_unavailable"] = ("PyGObject's cairo bridge is NOT installed, so the X11 overlay (glowing "
                                       "border + Stop button) is unavailable; install python3-gi-cairo "
                                       "(Debian/Ubuntu)")
    if chosen == "notify" and probes["notify"].get("server") == "gnome-shell":
        info["note"] = ("no overlay possible in this session: GNOME shows a %.0f s notification banner with Stop at "
                        "the start of each control session (the AI waits until it is gone, so it never covers what "
                        "the AI clicks or sees), then keeps a low-urgency notification with Stop in the message "
                        "tray (clock menu)" % banner_seconds())
    elif chosen == "notify":
        info["note"] = ("no overlay possible in this session: a desktop notification is shown instead "
                        "(it may appear in screenshots; Stop is a notification action if the daemon supports actions)")
    elif chosen is None:
        info["note"] = "no indicator backend works here: the human gets no on-screen sign of AI control"
    return info


if __name__ == "__main__":
    sys.exit(main())
