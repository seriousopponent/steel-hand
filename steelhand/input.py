"""Steel Hand high-level input API (pointer + keyboard).

All coordinates are normalized (0..1) over the full-desktop screenshot image.

Backends (``backend_info()`` tells which one is in use and why):

* ``uinput`` -- kernel virtual devices (absolute pointer + keyboard).  Works on
  every Wayland compositor and on X11.  Chosen whenever /dev/uinput is writable.
  With several monitors a calibration (steelhand.calibrate) maps screenshot coordinates onto
  the device range; it is REQUIRED there: without one for the current layout the first pointer
  action runs it automatically (``STEELHAND_AUTO_CALIBRATE=0``: refuse instead).  On compositors
  that map the absolute device onto the monitor the pointer is on (COSMIC) a relative mouse hops
  across monitor edges and every landing is checked against the compositor's cursor position
  before a press.  ``STEELHAND_NO_CALIBRATION=1`` forces the identity mapping (explicit opt-out).
* ``xtest``  -- X11 XTEST (libXtst) when uinput is not accessible and the
  session is X11.  Exact root-window coordinates; whole wheel notches only.

``STEELHAND_INPUT_BACKEND=uinput|xtest`` forces one.  On a Wayland session
XTEST would only reach XWayland clients, so it is never chosen there.

Pointer motion is a visible, human-like glide (minimum-jerk easing with a
slight arc, ~120 Hz, 0.12 s for short hops up to ~0.45 s across the screen),
ending exactly on the target.  ``STEELHAND_POINTER_SPEED`` (multiplier,
default 1.0) and ``STEELHAND_POINTER_INSTANT=1`` (teleport) tune it; every
pointer method also takes ``instant=True``.

Real pointer position: right before a glide the controller asks where the
cursor really is (the human may have moved the mouse), so the glide starts
there instead of jumping back to the last point WE moved to:

* X11 (XTEST backend, or uinput in an X11 session): XQueryPointer on the root window;
* Wayland: an ext-image-copy-capture-v1 cursor session (steelhand._wl.CursorLocator;
  ~0.05-0.5 ms, no focus change, nothing captured) -- COSMIC, recent wlroots/niri; where the
  compositor lacks it: KWin scripting (KDE Plasma, ~1.5 ms) or the optional Steel Hand GNOME
  Shell extension, both over D-Bus (steelhand.deskbridge.CursorLocator);
* ``set_position_provider(fn)`` replaces the built-in query (fn() -> (nx, ny) or None,
  must be fast and must not raise); ``set_position_provider(None)`` or
  ``STEELHAND_POINTER_QUERY=0`` disables it.
The query is skipped when our own last move/query is < 150 ms old.  Where the real
position cannot be learned (GNOME Wayland without the extension), the glide starts from the last
point we moved to (the screen centre before the first move): if the human moved the
mouse meanwhile, the first glide sample jumps back to that point -- unavoidable there.

Click separation: the first press of every click action (click, drag, button_down)
waits until ``STEELHAND_CLICK_SEPARATION_MS`` (default 550) have passed since the
previous release of the same button, so consecutive actions never chain into
double/triple clicks (some toolkits ignore distance).  Clicks inside one
``click(count=2/3)`` are not slowed.

Kill switch: ``set_abort_check(fn)`` (fn() -> True when the human pressed Stop) is
polled every ~20 ms inside typing, glides, drags, holds, scroll bursts and waits; on
abort every key/button is released and ``InputAborted`` is raised.

Releasing (``button_up``, ``key_up``, ``release_all``) is never blocked by the kill switch.
Dangerous keys/chords (power/sleep/suspend/wake, Alt+SysRq, Ctrl+Alt+F1..F12/Delete/BackSpace)
are refused by steelhand.keymap and, as a backstop, on every single key press.
``type_text`` uses at most MAX_PASTE_FALLBACKS (20) clipboard pastes per call (a run of
consecutive untypable characters is one paste) and raises ``TypeIncomplete`` beyond that.

Forbidden rectangles (the indicator's Stop button): ``set_forbidden_rects(rects)``;
no press/release ever happens inside one, and paths travelled with a button held
are routed around them (or refused before pressing).
"""

from __future__ import annotations

import atexit
import contextlib
import glob
import math
import os
import subprocess
import threading
import time
import weakref

from . import keymap as _km
from . import uinput as _ui


class InputError(Exception):
    pass


class TypeIncomplete(InputError):
    """type_text stopped before the end: the per-call paste-fallback limit was hit
    (``reason`` "paste_limit"), or new key presses were held back too long because the human's
    pointer rested on the Stop button (``reason`` "hover_hold", see HoverHoldTimeout).

    ``done``: characters delivered; ``total``: requested (after CRLF -> LF);
    ``stopped_at``: index of the first character NOT attempted; ``failed``: characters
    that were skipped before that point."""
    steelhand_incomplete = True

    def __init__(self, msg: str, done: int, total: int, stopped_at: int, failed: list,
                 pastes: int, reason: str = "paste_limit"):
        super().__init__(msg)
        self.done, self.total, self.stopped_at, self.failed, self.pastes = (
            done, total, stopped_at, list(failed), pastes)
        self.reason = reason


class HoverHoldTimeout(InputError):
    """New key presses were held back (the human's pointer rested on the indicator's Stop button,
    see InputController.set_hover_hooks) for longer than HOVER_HOLD_MAX_S."""


class InputAborted(InputError):
    """The kill switch fired while an action was running; everything was released.

    ``done`` / ``total``: characters typed so far / requested (type_text), else None."""
    steelhand_abort = True

    def __init__(self, msg: str = "stopped by the kill switch", what: str | None = None,
                 done: int | None = None, total: int | None = None):
        super().__init__(msg)
        self.what, self.done, self.total = what, done, total


# timing (seconds)
_CREATE_SETTLE = 0.6       # fallback wait after UI_DEV_CREATE if pick-up cannot be observed
_MOVE_SETTLE = 0.04        # after moving before pressing
_PRESS_HOLD = 0.035        # button held down per click
_INTER_CLICK = 0.07        # between clicks of a double/triple click (well < 400 ms)
_KEY_GAP = 0.012           # between key events of a combo
_KEY_HOLD_MAX = 0.03       # never hold a typed key longer (repeat delay is >= 200 ms)
HOVER_HOLD_MAX_S = 8.0     # longest pause of new key presses while the human hovers over Stop
RELEASE_WAIT_MAX_S = 1.0   # longest wait for the user's window to get the focus back before releasing
_SCROLL_GAP = 0.025        # between wheel notches
_PRIME_GAP = 0.012         # after the 1/120-notch lead-in wheel event (see _prime_valuator)
_LOCATOR_RETRY_S = 30.0    # an unavailable cursor query is tried again after this long (extension enabled)
_PASTE_SETTLE = 0.6        # after the paste shortcut, before restoring the clipboard
_KEYMAP_TTL = 2.0          # re-detect the layout this often (cheap; catches layout switches)
_X11_MAX_EVDEV = 247       # X11 keycodes are 8..255
_GLIDE_MIN_S = 0.12        # short hop
_GLIDE_MAX_S = 0.45        # across the whole screen
_GLIDE_HZ = 120
_GLIDE_MAX_STEPS = 64
_GLIDE_ARC = 0.04          # sideways bulge as a fraction of the distance
_ABORT_POLL_S = 0.02       # kill-switch poll interval inside long operations
_SLEEP_SLICE_S = 0.02      # abortable sleeps are cut into slices this long
_POS_FRESH_S = 0.15        # our own last move/query younger than this: skip the position query
_CLICK_SEPARATION_MS = 550
_FORBID_MARGIN = 0.006     # clearance (normalized) kept from forbidden rects when routing around
_REL_STEP_UNITS = 2        # relative units per edge-crossing step (active-output compositors)
_REL_STEP_S = 0.012        # between those steps
_REL_MAX_STEPS = 40
_LAND_TOL_PX = 8.0         # landing check (screenshot px; the cursor query is exact to 1 buffer px)
_AUTO_RETRY_S = 60.0       # after a failed automatic calibration, refuse this long before retrying
_LAYOUT_TTL_S = 2.0        # monitor layout re-read at most this often without a change signal
_LAYOUT_SINGLE_TTL_S = 30.0   # ... on one monitor while a cheap change signal (DRM / wl_output) is watched
_LAYOUT_BUDGET_S = 2.5     # a pointer action waits at most this long for the monitor query
# ... except for the first read of a process (nothing to fall back on): env.monitors()'s worst
# case is ~27 s (registry probe 2 s + xdg-output 7 s + each applicable tool's 5 s timeout + D-Bus 3 s), normally
# well under 1 s; this plus an automatic calibration (calibrate.AUTO_TIMEOUT_S, 40 s) fits the
# server's ~100 s call budget.
_LAYOUT_FIRST_BUDGET_S = 30.0
MAX_PASTE_FALLBACKS = 20   # clipboard-paste fallbacks per type_text call (each costs ~1 s)

_MOD_KEYS = {"shift": _km.KEY["leftshift"], "ctrl": _km.KEY["leftctrl"],
             "alt": _km.KEY["leftalt"], "super": _km.KEY["leftmeta"],
             "altgr": _km.KEY["rightalt"]}

# Focused-application aware paste shortcut for the clipboard fallback.
# Keys are lower-cased Wayland app_ids / X11 WM_CLASS names.
TERMINALS_CTRL_SHIFT_V = {
    "org.gnome.terminal", "gnome-terminal", "gnome-terminal-server",
    "org.gnome.console", "kgx", "org.gnome.ptyxis", "app.devsuite.ptyxis", "ptyxis",
    "org.kde.konsole", "konsole", "alacritty", "kitty", "foot", "footclient",
    "org.wezfurlong.wezterm", "wezterm", "wezterm-gui", "com.gexperts.tilix", "tilix",
    "terminator", "com.system76.cosmicterm", "cosmic-term", "xfce4-terminal",
    "com.mitchellh.ghostty", "ghostty", "st", "st-256color", "terminology", "lxterminal",
    "mate-terminal", "qterminal", "deepin-terminal", "com.raggesilver.blackbox", "blackbox",
    "io.elementary.terminal", "contour", "org.contourterminal.contour", "rio", "tabby",
    "hyper", "dev.warp.warp", "warp", "kermit", "sakura", "guake", "tilda", "yakuake",
    "org.kde.yakuake", "cool-retro-term", "eterm", "zutty", "wayst",
}
# terminals whose default bindings only paste the PRIMARY selection (no
# CLIPBOARD paste key by default): the fallback refuses rather than guessing
TERMINALS_UNSUPPORTED = {"xterm", "uxterm", "urxvt", "rxvt", "urxvt-256color", "rxvt-unicode",
                         "aterm", "lxterm"}

_instances: "weakref.WeakSet[InputController]" = weakref.WeakSet()
_AUTO_LOCK = threading.Lock()          # single-flight automatic calibration (this process)
_AUTO_FAIL: dict = {}                  # layout fingerprint -> (monotonic time, error)
_AUTO_LAST: dict = {}                  # last automatic calibration (diagnostics)


class _LandingMismatch(Exception):
    pass


class _PasteLimit(Exception):
    def __init__(self, at: int):
        super().__init__(at)
        self.at = at


def _cleanup_all():
    for c in list(_instances):
        try:
            c.close()
        except Exception:
            pass


atexit.register(_cleanup_all)


def _norm(v, name) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise InputError(f"{name} must be a number in 0..1, got {v!r}") from None
    if not math.isfinite(f):
        raise InputError(f"{name} must be finite, got {v!r}")
    if f < -0.001 or f > 1.001:
        raise InputError(f"{name}={f} is outside the normalized range 0..1")
    return min(1.0, max(0.0, f))


def release_text(info, where=None) -> str:
    """One sentence on how a held button was let go after a failed drag (cancel_held_buttons' info).
    ``where(p)`` formats a normalized point (default: normalized coordinates)."""
    if not info:
        return ""
    p = info.get("released_at")
    at = (where(p) if where else f"normalized ({p[0]:.4f}, {p[1]:.4f})") if p else "an unknown position"
    if info.get("stopped"):
        return f"The mouse button was released where the pointer was, at {at} (kill switch: no key, no motion)."
    if info.get("at_start"):
        return (("Escape was pressed to cancel the drag, then the" if info.get("escape") else "The")
                + f" pointer was moved back to where the button went down and the button was released there, at {at}.")
    return (("Escape was pressed to cancel the drag, but the" if info.get("escape") else "The")
            + " pointer could not be moved back to where the button went down, so the button was released where "
            f"the pointer was, at {at}: something may have been dropped there.")


def capslock_on() -> bool | None:
    """CapsLock LED state as set by the compositor on any keyboard (None if unknown)."""
    states = []
    for p in glob.glob("/sys/class/leds/*::capslock/brightness"):
        try:
            with open(p) as f:
                states.append(int(f.read().strip() or 0) > 0)
        except (OSError, ValueError):
            pass
    if not states:
        return None
    return any(states)


def paste_shortcut(app_id: str | None) -> tuple[str | None, str]:
    """-> (combo or None if pasting is unsupported there, reason)."""
    a = (app_id or "").strip().lower()
    if not a:
        return "ctrl+v", "focused app unknown: ctrl+v"
    base = a.rsplit("/", 1)[-1]
    if base.endswith(".desktop"):
        base = base[:-8]
    if base in TERMINALS_UNSUPPORTED:
        return None, (f"{app_id} pastes only the PRIMARY selection by default "
                      "(no clipboard paste key)")
    if base in TERMINALS_CTRL_SHIFT_V or base.endswith("terminal") or base.endswith("-term"):
        return "ctrl+shift+v", f"{app_id} is a terminal: ctrl+shift+v"
    return "ctrl+v", f"{app_id}: ctrl+v"


def focused_app() -> tuple[str | None, str]:
    """(app_id / WM_CLASS of the focused window, how it was found) -- defensive."""
    try:
        from . import apps
        wins = apps.list_windows()
        foc = [w for w in wins if w.get("focused")]
        if len(foc) == 1:
            return foc[0].get("app_id") or None, "apps.list_windows"
    except Exception:  # noqa: BLE001 - optional module owned elsewhere
        pass
    if os.environ.get("DISPLAY") and _km.session_type() == "x11":
        try:
            out = subprocess.run(["xprop", "-root", "_NET_ACTIVE_WINDOW"], capture_output=True,
                                 text=True, timeout=1.5).stdout
            wid = out.strip().split()[-1]
            if wid.startswith("0x") and int(wid, 16):
                cls = subprocess.run(["xprop", "-id", wid, "WM_CLASS"], capture_output=True,
                                     text=True, timeout=1.5).stdout
                parts = [p.strip().strip('"') for p in cls.split("=", 1)[-1].split(",")]
                if parts and parts[-1]:
                    return parts[-1], "xprop WM_CLASS"
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            pass
    return None, "unknown"


def pointer_speed() -> float:
    try:
        v = float(os.environ.get("STEELHAND_POINTER_SPEED", "1") or 1)
    except ValueError:
        v = 1.0
    return min(20.0, max(0.1, v)) if math.isfinite(v) else 1.0


def pointer_instant() -> bool:
    return os.environ.get("STEELHAND_POINTER_INSTANT", "").strip().lower() in ("1", "true", "yes")


def _min_jerk(t: float) -> float:
    return t * t * t * (10 - 15 * t + 6 * t * t)


def glide_path(start: tuple[float, float], end: tuple[float, float], speed: float = 1.0,
               hz: float = _GLIDE_HZ) -> list[tuple[float, float, float]]:
    """Human-like path start -> end in normalized coords.

    -> [(nx, ny, t_seconds_from_start), ...]; the last point is exactly ``end``.
    Progress along the line is monotonic (minimum-jerk easing); a small
    sideways arc (sin-shaped, zero at both ends) makes it look natural."""
    (x0, y0), (x1, y1) = start, end
    dx, dy = x1 - x0, y1 - y0
    dist = math.hypot(dx, dy)
    if dist < 1e-6:
        return [(x1, y1, 0.0)]
    speed = max(0.1, speed)
    dur = (_GLIDE_MIN_S + (_GLIDE_MAX_S - _GLIDE_MIN_S) * min(1.0, dist / 1.2) ** 0.5) / speed
    steps = max(2, min(_GLIDE_MAX_STEPS, int(round(dur * hz))))
    # perpendicular unit vector; fixed side (deterministic, looks like a wrist arc)
    px, py = -dy / dist, dx / dist
    if py < 0:
        px, py = -px, -py
    bulge = _GLIDE_ARC * dist
    out = []
    for i in range(1, steps + 1):
        t = i / steps
        e = _min_jerk(t)
        off = bulge * math.sin(math.pi * e)
        x = min(1.0, max(0.0, x0 + dx * e + px * off))
        y = min(1.0, max(0.0, y0 + dy * e + py * off))
        out.append((x, y, dur * t))
    out[-1] = (x1, y1, dur)
    return out


def click_separation() -> float:
    """Seconds between the last release of a button and the next action's first press."""
    try:
        v = float(os.environ.get("STEELHAND_CLICK_SEPARATION_MS", _CLICK_SEPARATION_MS))
    except ValueError:
        v = _CLICK_SEPARATION_MS
    if not math.isfinite(v):
        v = _CLICK_SEPARATION_MS
    return min(5000.0, max(0.0, v)) / 1000.0


def pointer_query_enabled() -> bool:
    return os.environ.get("STEELHAND_POINTER_QUERY", "").strip().lower() not in (
        "0", "off", "false", "no")


# ------------------------------------------------------------------ geometry (pure) --
def point_in_rect(p, r, pad: float = 0.0) -> bool:
    return r[0] - pad <= p[0] <= r[2] + pad and r[1] - pad <= p[1] <= r[3] + pad


def segment_hits_rect(p0, p1, r, pad: float = 0.0) -> bool:
    """Does the segment p0-p1 touch the rect [x0, y0, x1, y1] (grown by pad)?  Liang-Barsky."""
    x0, y0, x1, y1 = r[0] - pad, r[1] - pad, r[2] + pad, r[3] + pad
    dx, dy = p1[0] - p0[0], p1[1] - p0[1]
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, p0[0] - x0), (dx, x1 - p0[0]), (-dy, p0[1] - y0), (dy, y1 - p0[1])):
        if p == 0:
            if q < 0:
                return False
        else:
            t = q / p
            if p < 0:
                if t > t1:
                    return False
                t0 = max(t0, t)
            else:
                if t < t0:
                    return False
                t1 = min(t1, t)
    return t0 <= t1


def _clear_path(pts, rects, pad=0.0) -> bool:
    return not any(segment_hits_rect(a, b, r, pad) for a, b in zip(pts, pts[1:]) for r in rects)


def route_around(p0, p1, rects, margin: float = _FORBID_MARGIN):
    """Polyline p0 -> p1 (list of points) that keeps clear of every rect, or None.

    Straight when nothing is in the way; otherwise via one or two corner waypoints of the
    rects (grown by ``margin``), shortest first.  None when an endpoint is inside a rect or
    no such detour exists inside the screen."""
    p0, p1 = tuple(p0), tuple(p1)
    rects = [tuple(r) for r in rects or () if r and r[2] > r[0] and r[3] > r[1]]
    if any(point_in_rect(p0, r) or point_in_rect(p1, r) for r in rects):
        return None
    if _clear_path([p0, p1], rects):
        return [p0, p1]
    corners = []
    for r in rects:
        for cx in (r[0] - margin, r[2] + margin):
            for cy in (r[1] - margin, r[3] + margin):
                if 0.0 <= cx <= 1.0 and 0.0 <= cy <= 1.0:
                    corners.append((cx, cy))

    def length(pts):
        return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:]))

    best = None
    cands = [[p0, c, p1] for c in corners]
    cands += [[p0, a, b, p1] for a in corners for b in corners if a != b]
    for pts in cands:
        if (best is None or length(pts) < best[0]) and _clear_path(pts, rects):
            best = (length(pts), pts)
    return best[1] if best else None


def polyline_at(pts, f: float):
    """Point at arc-length fraction f (0..1) along the polyline pts."""
    segs = [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:])]
    total = sum(segs)
    if total <= 0:
        return pts[-1]
    d = min(1.0, max(0.0, f)) * total
    for i, L in enumerate(segs):
        a, b = pts[i], pts[i + 1]
        if d <= L or i == len(segs) - 1:
            k = min(1.0, d / L) if L else 1.0
            return (a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k)
        d -= L
    return pts[-1]


def polyline_path(pts, speed: float = 1.0, hz: float = _GLIDE_HZ) -> list[tuple[float, float, float]]:
    """Eased (minimum-jerk) motion along a polyline, timed like glide_path; no arc.

    Used while a button is held, where the exact route matters (forbidden rects)."""
    total = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:]))
    end = tuple(pts[-1])
    if total < 1e-6:
        return [(end[0], end[1], 0.0)]
    speed = max(0.1, speed)
    dur = (_GLIDE_MIN_S + (_GLIDE_MAX_S - _GLIDE_MIN_S) * min(1.0, total / 1.2) ** 0.5) / speed
    steps = max(2, min(_GLIDE_MAX_STEPS, int(round(dur * hz))))
    out = []
    for i in range(1, steps + 1):
        x, y = polyline_at(pts, _min_jerk(i / steps))
        out.append((min(1.0, max(0.0, x)), min(1.0, max(0.0, y)), dur * i / steps))
    out[-1] = (end[0], end[1], dur)
    return out


def _env_backend() -> str:
    return os.environ.get("STEELHAND_INPUT_BACKEND", "").strip().lower()


_AUTO = object()


def _compositor() -> str:
    try:
        from . import env
        return env.compositor()
    except Exception:  # noqa: BLE001
        return ""


def lead_in_counts(compositor: str | None) -> bool:
    """Whether the 1/120-notch lead-in of every scroll (InputController._prime_valuator) is taken out
    of the amount instead of added to it.  Hyprland (0.57.2) gives a GTK3 window, which reads whole
    notches only, the running total ROUNDED UP to whole notches (measured in 1/120 units: 1 -> 1
    notch, 60 -> 1, 60+60 -> 1, 1+120 -> 2, 1+3*120 -> 4): the lead-in made 3 notches arrive as 4.
    With the lead-in counted, 3 notches are sent as 1 + 120 + 120 + 119 high-resolution units:
    3 there and exactly 3 everywhere else."""
    return (compositor or "").lower() == "hyprland"


class InputController:
    def __init__(self, backend: str | None = None, display: str | None = None, *,
                 abort_check=None, position_provider=_AUTO, forbidden_rects=None):
        """``backend``: None (auto) | "uinput" | "xtest"; ``display``: X display
        for the xtest backend (default $DISPLAY).  ``abort_check``, ``position_provider``
        and ``forbidden_rects``: see the setters."""
        self._lock = threading.RLock()
        self._ptr = None
        self._kbd = None
        self._xt = None
        self._req_backend = (backend or "").lower() or None
        self._display = display
        self._backend: str | None = None
        self._backend_why = ""
        self._keymaps: _km.KeymapProvider | None = None
        self.keyboard_settle: dict | None = None    # X11: wait for the new keyboard's layouts
        self._keys_down: list[int] = []
        self._held_names: dict[str, int] = {}
        self._hover_hold = None        # fn() -> True while new key presses must wait (see set_hover_hooks)
        self._release_ok = None        # fn(timeout) -> blocks until a key release reaches the user's window
        self._buttons_down: set[int] = set()
        self._pos: tuple[float, float] | None = None
        self._last_abs: tuple[int, int] | None = None
        self._cal_resolver = None
        self._cal = None
        self._cal_override = None     # a Calibration to use instead of the stored one (calibrate)
        self._calibrated_now = False  # this pointer op ran an automatic calibration (pointer moved)
        self._last_layout_n = 0       # monitor count of the last layout that could be read
        self._down_at = None          # where the first held button went down (drag cancel)
        self._down_mon: str | None = None
        self._rel = None              # relative mouse (edge crossings, active-output compositors)
        self._active_out: str | None = None   # monitor the absolute device maps onto right now
        self._active_provider = None  # tests: fn() -> (monitor name, (nx, ny)) | None
        self._trace: list | None = None   # diagnostics of crossings/landings (calibrate sets [])
        self._last_paste: dict = {}
        self._closed = False
        # injectable clock (tests)
        self._clock = time.monotonic
        self._raw_sleep = time.sleep
        # kill switch
        self._abort_check = abort_check
        self._abort_next = 0.0
        # real pointer position
        self._pos_provider = position_provider
        self._pos_t = -1e9            # when _pos was last confirmed (our move or a query)
        self._locator = None          # steelhand._wl.CursorLocator / deskbridge.CursorLocator (Wayland)
        self._locator_method = ""
        self._locator_err_t = 0.0     # when the last attempt failed (retried after _LOCATOR_RETRY_S)
        self._locator_err: str | None = None
        self._xq = None               # query-only X connection (uinput on X11)
        self._xwc = None              # XTEST connection for whole wheel notches (uinput on X11), False: none
        self._xw = None
        self._xw_why = ""
        self._pos_stats: dict = {"queries": 0, "hits": 0, "skipped_fresh": 0, "last_ms": None,
                                 "method": None, "error": None}
        # click separation: button code -> monotonic time of its last release
        self._last_release: dict[int, float] = {}
        self._forbidden: list[tuple] = []
        if forbidden_rects:
            self.set_forbidden_rects(forbidden_rects)
        _instances.add(self)

    # ------------------------------------------------------------- hooks --
    _motion_hook = None
    _pos_v = None

    @property
    def _pos(self):
        """Last pointer position we moved to or learned (normalized); every change is reported to
        the motion hook (see set_motion_hook)."""
        return self._pos_v

    @_pos.setter
    def _pos(self, p):
        self._pos_v = p
        fn = self._motion_hook
        if fn is not None and p is not None:
            try:
                fn(p)
            except Exception:  # noqa: BLE001 - a display hook must never disturb input
                pass

    def set_motion_hook(self, fn) -> None:
        """fn((nx, ny)) on every pointer position change, glide samples included (the on-screen
        indicator's hand follows the pointer).  Called on the input thread: must be fast and never
        block (the server rate-limits and drops)."""
        self._motion_hook = fn

    def set_abort_check(self, fn) -> None:
        """fn() -> truthy when the human engaged the kill switch (cheap, polled ~every 20 ms)."""
        self._abort_check = fn
        self._abort_next = 0.0

    def set_hover_hooks(self, hold=None, release_ok=None) -> None:
        """Plasma 5.27 Wayland: KWin gives the indicator's Stop button the keyboard focus the moment the
        human presses it, so a key in flight at that moment went to the indicator (the app saw a press
        without its release, or lost a character).  ``hold()`` -> True while the human's pointer is on
        the Stop button: no NEW key stroke starts then (a stroke already begun is finished), bounded by
        HOVER_HOLD_MAX_S.  ``release_ok(timeout)`` blocks until the user's window has the focus back
        after a Stop press (keys still held are released only then, so their release reaches it)."""
        self._hover_hold = hold
        self._release_ok = release_ok

    def set_position_provider(self, fn) -> None:
        """fn() -> (nx, ny) | None: the REAL pointer position, normalized like every other
        coordinate.  Must be fast (< ~50 ms) and never raise.  None disables the query."""
        self._pos_provider = fn

    def set_forbidden_rects(self, rects) -> None:
        """Normalized [x0, y0, x1, y1] rectangles (the indicator's Stop/Resume button):
        no press or release inside them, and no button-held path through them."""
        out = []
        for r in rects or ():
            try:
                x0, y0, x1, y1 = (float(v) for v in r)
            except (TypeError, ValueError):
                continue
            if all(math.isfinite(v) for v in (x0, y0, x1, y1)) and x1 > x0 and y1 > y0:
                out.append((x0, y0, x1, y1))
        self._forbidden = out

    def forbidden_rects(self) -> list:
        return list(self._forbidden)

    # ---------------------------------------------------------- kill switch --
    def _poll_abort(self, force: bool = False):
        fn = self._abort_check
        if fn is None:
            return
        now = self._clock()
        if not force and now < self._abort_next:
            return
        self._abort_next = now + _ABORT_POLL_S
        try:
            hit = fn()
        except Exception:  # noqa: BLE001 - a broken check must not break input
            hit = False
        if hit:
            raise InputAborted()

    def _sleep(self, seconds: float):
        """Sleep that the kill switch can interrupt (raises InputAborted)."""
        if seconds <= 0:
            self._poll_abort()
            return
        end = self._clock() + seconds
        while True:
            self._poll_abort()
            left = end - self._clock()
            if left <= 0:
                return
            self._raw_sleep(min(_SLEEP_SLICE_S, left))

    @contextlib.contextmanager
    def _op(self, what: str):
        """One public operation: kill-switch check first; on abort release everything."""
        with self._lock:
            try:
                self._poll_abort(force=True)
                yield
            except InputAborted as e:
                e.what = e.what or what
                try:
                    self._release_everything()
                except Exception:  # noqa: BLE001
                    pass
                raise

    def _release_everything(self):
        self._release_keys()
        self._held_names.clear()
        if self._ptr is not None:
            for b in list(self._buttons_down):
                try:
                    self._ptr.emit([(_ui.EV_KEY, b, 0)])
                except OSError:
                    pass
                self._last_release[b] = self._clock()
            self._buttons_down.clear()

    # ---------------------------------------------------- real pointer position --
    def _builtin_position(self):
        """(nx, ny) from the session itself, or None."""
        if self._backend == "xtest" and self._xt is not None:
            self._pos_stats["method"] = "XQueryPointer (XTEST display)"
            return self._x11_norm(self._xt)
        sess = _km.session_type()
        if sess == "x11" and os.environ.get("DISPLAY"):
            if self._xq is None:
                from . import xtest
                try:
                    self._xq = xtest.XTest(None, require_xtest=False)
                except xtest.XTestError as e:
                    self._pos_stats["error"] = f"X query connection: {e.strerror or e}"
                    return None
            self._pos_stats["method"] = "XQueryPointer"
            return self._x11_norm(self._xq)
        if sess == "wayland":
            d = self._locator_detail()
            if d is None:
                return None
            if self._cal is not None:
                m = self._detail_on_cal(d)
                if m is not None:
                    return m[1]
            return d["norm"]
        return None

    def _get_locator(self):
        """The Wayland CursorLocator, or None where it is not supported.  Never raises."""
        if self._locator is None:
            if self._locator_err is not None and self._clock() - self._locator_err_t < _LOCATOR_RETRY_S:
                return None
            from . import _wl
            try:
                self._locator = _wl.CursorLocator()
                self._locator_method = "ext-image-copy-capture cursor session"
            except Exception as e:  # noqa: BLE001 - not supported here: try the D-Bus bridges
                try:
                    from . import deskbridge
                    self._locator = deskbridge.CursorLocator()
                    self._locator_method = self._locator.br.method + " (D-Bus)"
                except Exception as e2:  # noqa: BLE001 - not supported here: remember why
                    self._locator_err = f"{type(e).__name__}: {e}; D-Bus bridge: {e2}"
                    self._locator_err_t = self._clock()
                    self._pos_stats["error"] = ("Wayland cursor query unavailable: "
                                                + self._locator_err)
                    return None
        return self._locator

    def _drop_locator(self, why: str):
        self._pos_stats["error"] = why
        try:
            self._locator.close()
        except Exception:  # noqa: BLE001
            pass
        self._locator = None

    def _locator_detail(self):
        """CursorLocator.query_detail() (Wayland), or None.  Never raises."""
        if self._get_locator() is None:
            return None
        self._pos_stats["method"] = self._locator_method
        try:
            d = self._locator.query_detail()
        except Exception as e:  # noqa: BLE001 - connection lost: retry with a new one later
            self._drop_locator(f"cursor query failed: {e}")
            return None
        if d is None:
            why = getattr(self._locator, "last_reason", "")
            if why:                          # e.g. stale positions (wlroots software cursor): unreadable
                self._pos_stats["error"] = "cursor position unreadable: " + str(why)
        return d

    def _locator_outputs(self) -> int | None:
        """Number of wl_output globals the compositor advertises right now (one per enabled monitor),
        through the cursor locator's connection; None where that is not available.  Never raises."""
        if (self._pos_provider is not _AUTO or not pointer_query_enabled()
                or _km.session_type() != "wayland"):
            return None
        if not self._lock.acquire(blocking=False):  # (diagnostics from another thread mid-action)
            return None
        try:
            if self._get_locator() is None:
                return None
            return self._locator.output_count()
        except Exception as e:  # noqa: BLE001
            self._drop_locator(f"output count failed: {e}")
            return None
        finally:
            self._lock.release()

    def _detail_on_cal(self, d):
        """Locator detail -> (calibrated monitor name, screenshot-normalized position) or None."""
        cal = self._cal
        mon = cal.monitor(d.get("output") or "") if d.get("output") else None
        if mon is None and d.get("rect"):
            want = [round(float(v)) for v in d["rect"]]
            for m in cal.monitors:
                if [round(v) for v in m["logical"]] == want:
                    mon = m
                    break
        if mon is None:
            return None
        n = cal.norm_from_logical(d["global"][0], d["global"][1], mon["name"])
        return (mon["name"], n, tuple(d["global"])) if n is not None else None

    def _active_detail(self):
        """(monitor name, screenshot-normalized position) of the REAL pointer on a calibrated
        layout, or None when it cannot be learned.  Never raises."""
        fn = self._active_provider
        if fn is not None:
            try:
                r = fn()
                if not r:
                    return None
                g = (float(r[2][0]), float(r[2][1])) if len(r) > 2 and r[2] is not None else None
                return (str(r[0]), (float(r[1][0]), float(r[1][1])), g)
            except Exception:  # noqa: BLE001
                return None
        if self._cal is None or self._pos_provider is not _AUTO or _km.session_type() != "wayland":
            return None
        d = self._locator_detail()
        if d is None:
            return None
        return self._detail_on_cal(d)

    @staticmethod
    def _x11_norm(xt):
        p = xt.pointer_position()
        if p is None:
            return None
        w, h = xt.screen_size()
        return ((p[0] + 0.5) / w, (p[1] + 0.5) / h)

    def _query_position(self, force: bool = False):
        """The real pointer position (normalized) or None if unknown.  Never raises."""
        if not force and self._pos is not None and self._clock() - self._pos_t < _POS_FRESH_S:
            self._pos_stats["skipped_fresh"] += 1
            return None
        fn = self._pos_provider
        if fn is None or not pointer_query_enabled():
            return None
        t0 = time.perf_counter()
        try:
            r = self._builtin_position() if fn is _AUTO else fn()
        except Exception as e:  # noqa: BLE001 - must never break input
            self._pos_stats["error"] = f"{type(e).__name__}: {e}"
            r = None
        finally:
            self._pos_stats["queries"] += 1
            self._pos_stats["last_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
        try:
            x, y = float(r[0]), float(r[1])
        except (TypeError, ValueError, IndexError):
            return None
        if not (math.isfinite(x) and math.isfinite(y)):
            return None
        self._pos_stats["hits"] += 1
        return (min(1.0, max(0.0, x)), min(1.0, max(0.0, y)))

    def pointer_position(self, refresh: bool = True) -> tuple[float, float] | None:
        """Real pointer position if it can be learned, else the last position we moved to."""
        with self._lock:
            if refresh:
                try:
                    self._ensure_backend()
                except InputError:
                    pass
                # map the compositor's answer with the calibration stored for the CURRENT layout (the
                # one of the last pointer action may be stale or missing); never calibrates
                prev = self._cal
                if self._pos_provider is _AUTO and _km.session_type() == "wayland":
                    self._cal = self._stored_cal()
                try:
                    p = self._query_position(force=True)
                finally:
                    self._cal = prev
                if p is not None:
                    self._set_pos(p)
            return self._pos

    def _set_pos(self, p):
        self._pos = p
        self._pos_t = self._clock()

    def _learn_pos(self, p):
        """Like _set_pos, without telling the motion hook: a position read back after a refused
        landing is where the next glide starts from, but the on-screen hand stays where the AI's
        pointer was last sent (a wrong reading must not drag the hand to a wrong place)."""
        self._pos_v = p
        self._pos_t = self._clock()

    # ------------------------------------------------------------ backend --
    def _choose_backend(self) -> tuple[str, str]:
        """-> (backend, reason); raises InputError with an actionable message."""
        want = self._req_backend or _env_backend() or None
        if want not in (None, "uinput", "xtest"):
            raise InputError(f"unknown input backend {want!r} (STEELHAND_INPUT_BACKEND must be "
                             "uinput or xtest)")
        sess = _km.session_type()
        ok_u, why_u = _ui.check_access()
        if ok_u:
            try:
                fd = os.open(_ui.find_uinput(), os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
                os.close(fd)
            except OSError as e:
                ok_u, why_u = False, f"cannot open uinput: {e.strerror}. " + _ui.permission_help()
        if want == "uinput":
            if not ok_u:
                raise InputError(why_u)
            return "uinput", "requested"
        if want == "xtest":
            if sess == "wayland" and not self._display:
                raise InputError("STEELHAND_INPUT_BACKEND=xtest on a Wayland session: XTEST "
                                 "events would only reach XWayland clients, not the desktop. "
                                 "Use uinput instead. " + (why_u if not ok_u else ""))
            ok, why = self._xtest_ok()
            if not ok:
                raise InputError(f"XTEST backend unavailable: {why}")
            return "xtest", "requested"
        if ok_u:
            return "uinput", "/dev/uinput is writable"
        if sess == "x11":
            ok, why = self._xtest_ok()
            if ok:
                return "xtest", "uinput not accessible; X11 session with XTEST"
            raise InputError(f"{why_u} The X11 XTEST fallback is not usable either: {why}")
        extra = "" if sess != "wayland" else (" (Wayland session: there is no other way to "
                                              "inject input system-wide without uinput)")
        raise InputError(why_u + extra)

    def _xtest_ok(self) -> tuple[bool, str]:
        try:
            from . import xtest
        except Exception as e:  # noqa: BLE001
            return False, f"cannot load steelhand.xtest: {e}"
        return xtest.available(self._display)

    def _ensure_backend(self) -> str:
        if self._closed:
            raise InputError("InputController is closed")
        if self._backend is None:
            self._backend, self._backend_why = self._choose_backend()
        return self._backend

    def available(self) -> tuple[bool, str]:
        try:
            with self._lock:
                try:
                    self._ensure_backend()
                except InputError as e:
                    return False, str(e)
                try:
                    self._get_keymap()
                except InputError as e:
                    return False, str(e)
                return True, ""
        except Exception as e:  # must not raise
            return False, f"input check failed: {e}"

    def _x(self):
        if self._xt is None:
            from . import xtest
            try:
                self._xt = xtest.XTest(self._display)
            except xtest.XTestError as e:
                raise InputError(f"XTEST: {e.strerror or e}") from e
        return self._xt

    def _keyboard_device_name(self) -> str:
        return _km.XTEST_KEYBOARD_NAME if self._backend == "xtest" else _km.VIRTUAL_KEYBOARD_NAME

    def _provider(self) -> _km.KeymapProvider:
        if self._keymaps is None:
            self._ensure_backend()
            disp = self._display if self._backend == "xtest" else None
            sess = "x11" if (self._backend == "xtest" and self._display) else None
            self._keymaps = _km.KeymapProvider(self._keyboard_device_name(), ttl=_KEYMAP_TTL,
                                               x11_display=disp, session=sess)
        return self._keymaps

    def _get_keymap(self, refresh: bool = False) -> _km.Keymap:
        try:
            return self._provider().get(refresh=refresh)
        except InputError:
            raise
        except Exception as e:
            raise InputError(f"cannot build keyboard layout map via libxkbcommon: {e}") from e

    @property
    def _keymap(self) -> _km.Keymap | None:     # backwards-compatible attribute
        return self._keymaps._km if self._keymaps is not None else None

    def _pointer(self):
        backend = self._ensure_backend()
        if self._ptr is None:
            if backend == "xtest":
                from . import xtest
                self._ptr = xtest.XTestPointer(self._x())
            else:
                try:
                    self._ptr = _ui.create_pointer(settle=_CREATE_SETTLE)
                except OSError as e:
                    raise InputError(f"cannot create virtual pointer: {e.strerror or e}") from e
        return self._ptr

    def _keyboard(self):
        backend = self._ensure_backend()
        if self._kbd is None:
            if backend == "xtest":
                from . import xtest
                self._kbd = xtest.XTestKeyboard(self._x())
            else:
                try:
                    self._kbd = _ui.create_keyboard(settle=_CREATE_SETTLE)
                except OSError as e:
                    raise InputError(f"cannot create virtual keyboard: {e.strerror or e}") from e
                if _km.session_type() == "x11":
                    # the new X device starts with the server's default keymap until the desktop
                    # applies the session layouts to it: type only once it has them
                    st = _km.wait_x11_device_keymap(_km.VIRTUAL_KEYBOARD_NAME, sleep=self._raw_sleep)
                    if not st.get("settled") and st.get("device") and st.get("core") \
                            and st["device"] != st["core"]:
                        # nobody gives new keyboards the session layouts (i3 / Openbox via startx):
                        # give OUR device the user's keyboard's keymap, as `setxkbmap -device` would
                        st["assigned"] = _km.x11_assign_device_keymap(_km.VIRTUAL_KEYBOARD_NAME,
                                                                      source_id=st.get("reference_id"))
                        if st["assigned"].get("assigned"):
                            st2 = _km.wait_x11_device_keymap(_km.VIRTUAL_KEYBOARD_NAME, timeout=1.0,
                                                             sleep=self._raw_sleep)
                            st.update(settled=st2.get("settled"), device=st2.get("device"))
                    self.keyboard_settle = st
                if self._keymaps is not None:
                    # per-device keymaps (X11 slave devices, sway/Hyprland): re-read now
                    self._keymaps.invalidate()
        return self._kbd

    def _emit(self, dev, events):
        try:
            dev.emit(events)
        except OSError as e:
            raise InputError(f"input injection failed: {e.strerror or e}") from e

    # --------------------------------------------------------------- keys --
    def _check_code(self, code: int):
        if code > _X11_MAX_EVDEV and (self._backend == "xtest" or _km.session_type() == "x11"):
            raise InputError(f"key code {code} cannot be delivered on X11 (X keycodes stop at "
                             "255 = evdev 247)")

    def _wait_hover_hold(self):
        fn = self._hover_hold
        try:
            if fn is None or not fn():
                return
        except Exception:  # noqa: BLE001 - a broken hook must not block input
            return
        t0 = self._clock()
        while True:
            self._poll_abort(force=True)             # Stop pressed meanwhile: abort, nothing in flight
            try:
                if not fn():
                    return
            except Exception:  # noqa: BLE001
                return
            if self._clock() - t0 >= HOVER_HOLD_MAX_S:
                raise HoverHoldTimeout(
                    f"the human's pointer has rested on Steel Hand's Stop button for {HOVER_HOLD_MAX_S:g} s, "
                    "so no further keys were sent (on this desktop a key pressed at the moment they click "
                    "Stop would reach the wrong window). Ask the human, or retry once the pointer is away "
                    "from the Stop button.")
            self._raw_sleep(0.01)

    def _press(self, code: int):
        self._check_code(code)
        if not [c for c in self._keys_down if c not in self._held_names.values()]:
            self._wait_hover_hold()                  # only before a NEW stroke, never inside one
        # backstop for every path (key, hold, key_down, click modifiers, typing): never hold a
        # dangerous chord (power/sleep keys, Alt+SysRq, Ctrl+Alt+F<n>/Delete/BackSpace)
        try:
            _km.check_codes_safe(list(self._keys_down) + [code], "this key press")
        except _km.ComboError as e:
            raise InputError(str(e)) from None
        self._emit(self._keyboard(), [(_ui.EV_KEY, code, 1)])
        self._keys_down.append(code)

    def _release(self, code: int):
        try:
            if self._kbd is not None:
                self._kbd.emit([(_ui.EV_KEY, code, 0)])
        except OSError as e:
            raise InputError(f"key release failed: {e.strerror or e}") from e
        finally:
            while code in self._keys_down:
                self._keys_down.remove(code)

    def _tap_codes(self, codes: list[int], hold: float = 0.0, gap: float = _KEY_GAP):
        """Press codes in order, release in reverse; always releases.

        The short gaps between the events of one stroke are not interruptible (a stroke
        is atomic, so typed-character counts stay exact); a ``hold`` is."""
        pressed = []
        aborted = False
        try:
            for c in codes:
                self._press(c)
                pressed.append(c)
                self._raw_sleep(gap)
            if hold:
                self._sleep(hold)
        except InputAborted:
            aborted = True
            raise
        finally:
            err = None
            for c in reversed(pressed):
                try:
                    self._release(c)
                except InputError as e:
                    err = err or e
                if not aborted:
                    self._raw_sleep(gap)
            if err and not aborted:
                raise err

    def _combo(self, text: str) -> _km.Combo:
        try:
            return _km.parse_combo(text, self._get_keymap())
        except _km.ComboError as e:
            raise InputError(str(e)) from None

    def check_combo(self, combo: str, single: bool = False) -> None:
        """Validate a key spec without pressing anything: one or several space-separated
        combos (``single``: exactly one, as hold() takes).  Unknown names and dangerous keys
        raise InputError."""
        if not isinstance(combo, str) or not combo.strip():
            raise InputError("empty key combo")
        with self._lock:
            if single:
                self._combo(combo.strip())
                return
            parts = _km.split_combos(combo)
            if not parts:
                raise InputError("empty key combo")
            for c in parts:
                self._combo(c)

    def key(self, combo: str) -> None:
        if not isinstance(combo, str) or not combo.strip():
            raise InputError("key(): empty key combo")
        with self._op("key"):
            combos = [self._combo(c) for c in _km.split_combos(combo)]  # validate all first
            if not combos:
                raise InputError("key(): empty key combo")
            for i, c in enumerate(combos):
                if i:
                    self._poll_abort()
                self._tap_codes(c.codes())
                self._raw_sleep(_KEY_GAP)

    def key_down(self, name: str) -> None:
        with self._op("key_down"):
            try:
                code = _km.parse_key_name(name, self._get_keymap())
            except _km.ComboError as e:
                raise InputError(str(e)) from None
            self._press(code)
            self._held_names[name.strip()] = code

    def key_up(self, name: str) -> None:
        with self._lock:
            held = self._held_names.pop(name.strip(), None)
            if held is not None and held in self._keys_down:
                # release the key that was pressed, even if the layout changed since
                self._release(held)
                return
            try:
                code = _km.parse_key_name(name, self._get_keymap())
            except _km.ComboError as e:
                raise InputError(str(e)) from None
            self._release(code)

    def hold(self, combo: str, seconds: float) -> None:
        try:
            seconds = float(seconds)
        except (TypeError, ValueError):
            raise InputError(f"hold(): seconds must be a number, got {seconds!r}") from None
        if not math.isfinite(seconds) or seconds < 0 or seconds > 60:
            raise InputError("hold(): seconds must be within 0..60")
        if not isinstance(combo, str) or not combo.strip():
            raise InputError("hold(): empty key combo")
        with self._op("hold"):
            c = self._combo(combo.strip())
            self._tap_codes(c.codes(), hold=seconds)

    # --------------------------------------------------------------- text --
    def _mods_codes(self, mods, km: _km.Keymap) -> list[int]:
        out = []
        if "shift" in mods:
            out.append(_MOD_KEYS["shift"])
        if "altgr" in mods:
            out.append(km.level3_code)
        return out

    def _type_stroke(self, ks: _km.KeyStroke, delay: float, km: _km.Keymap):
        # short, bounded hold: a long press would trigger client/server key repeat
        self._tap_codes(self._mods_codes(ks.mods, km) + [ks.code],
                        gap=min(_KEY_HOLD_MAX, max(0.002, delay / 2)))

    def _caps_state(self) -> bool | None:
        if self._backend == "xtest" and self._xt is not None:
            try:
                return self._x11_caps()
            except Exception:  # noqa: BLE001
                return None
        kbd = self._kbd
        if kbd is not None and getattr(kbd, "led_events", 0):
            v = kbd.led(_ui.LED_CAPSL)     # the compositor synced LEDs onto our device
            if v is not None:
                return v
        return capslock_on()

    def _x11_caps(self) -> bool | None:
        import ctypes
        x = self._xt.x

        class _St(ctypes.Structure):
            _fields_ = [("group", ctypes.c_ubyte), ("locked_group", ctypes.c_ubyte),
                        ("base_group", ctypes.c_ushort), ("latched_group", ctypes.c_ushort),
                        ("mods", ctypes.c_ubyte), ("base_mods", ctypes.c_ubyte),
                        ("latched_mods", ctypes.c_ubyte), ("locked_mods", ctypes.c_ubyte),
                        ("compat_state", ctypes.c_ubyte), ("grab_mods", ctypes.c_ubyte),
                        ("compat_grab_mods", ctypes.c_ubyte), ("lookup_mods", ctypes.c_ubyte),
                        ("compat_lookup_mods", ctypes.c_ubyte), ("ptr_buttons", ctypes.c_ushort)]
        st = _St()
        with self._xt._lock:
            self._xt._check_alive()
            if x.XkbGetState(ctypes.c_void_p(self._xt.dpy), 0x100, ctypes.byref(st)) != 0:
                return None
        return bool(st.locked_mods & 0x02)          # LockMask

    @staticmethod
    def _clip_settle(clipboard, sleep) -> None:
        """Wait until keys reach the focused app again after a focus-stealing clipboard access
        (clipboard.settle; wl-clipboard without data-control, e.g. on Weston)."""
        fn = getattr(clipboard, "settle", None)
        if callable(fn):
            fn(sleep)

    def _paste_fallback(self, chunk: str) -> bool:
        """Last resort (see _paste_fallback_once), then wait until the restored clipboard has
        given the keyboard focus back, so the next typed characters are not lost."""
        ok = self._paste_fallback_once(chunk)
        if ok:
            try:
                from . import clipboard
            except Exception:  # noqa: BLE001
                return ok
            self._clip_settle(clipboard, self._sleep)
        return ok

    def _paste_fallback_once(self, chunk: str) -> bool:
        """Put chunk on the clipboard, paste with the focused app's
        paste shortcut, restore the previous clipboard text."""
        info = {"chars": len(chunk), "ok": False}
        self._last_paste = info
        try:
            from . import clipboard  # optional module owned by another component
        except Exception as e:  # noqa: BLE001
            info["error"] = f"no clipboard module: {e}"
            return False
        app, how = focused_app()
        combo, why = paste_shortcut(app)
        info.update(app=app, app_source=how, shortcut=combo, reason=why)
        if combo is None:
            return False
        try:
            old = clipboard.get_text()
        except Exception:  # noqa: BLE001
            old = None
        info["previous_clipboard"] = "text" if old is not None else "empty or non-text"
        try:
            try:
                if not clipboard.set_text(chunk):
                    info["error"] = "clipboard.set_text failed"
                    return False
            except Exception as e:  # noqa: BLE001
                info["error"] = f"clipboard.set_text: {e}"
                return False
            # do not paste before our text really is the selection
            end = time.monotonic() + 1.5
            while True:
                try:
                    if clipboard.get_text() == chunk:
                        break
                except Exception:  # noqa: BLE001
                    pass
                if time.monotonic() > end:
                    info["error"] = "clipboard ownership could not be confirmed"
                    return False
                self._sleep(0.03)         # kill switch: abort before pasting (clipboard restored)
            c = self._combo(combo)
            self._clip_settle(clipboard, self._sleep)   # the app must have its keyboard focus back
            self._tap_codes(c.codes())
            # the app reads the selection asynchronously: NOT interruptible, restoring the
            # clipboard early could paste the human's previous clipboard content instead
            self._raw_sleep(_PASTE_SETTLE)
            info["ok"] = True
            return True
        except InputError as e:
            info["error"] = str(e)
            return False
        finally:
            if old is not None:
                try:
                    info["restored"] = bool(clipboard.set_text(old))
                except Exception:  # noqa: BLE001
                    info["restored"] = False
            else:
                # previous selection was empty or not text (we cannot recreate non-text
                # content): do not leave our chunk behind -- end OUR selection owner instead
                # of replacing it with an empty-string owner
                rel = getattr(clipboard, "release_owned", None)
                try:
                    info["restored"] = "released" if (callable(rel) and rel()) else False
                except Exception:  # noqa: BLE001
                    info["restored"] = False

    def type_text(self, text: str, delay: float = 0.006) -> list[str]:
        if not isinstance(text, str):
            raise InputError("type_text(): text must be a string")
        try:
            delay = max(0.0, min(1.0, float(delay)))
        except (TypeError, ValueError):
            raise InputError("type_text(): delay must be a number") from None
        failed: list[str] = []
        # characters delivered so far (after "\r\n" -> "\n"), for the kill-switch report
        prog = {"typed": 0, "total": 0, "pastes": 0}
        self.last_type_progress = prog
        incomplete = None
        with self._op("type"):
            self._keyboard()
            km = self._get_keymap()
            caps = self._caps_state()
            toggled = False
            try:
                if caps:
                    # type with a known lock state; restored in finally (also after an abort:
                    # it gives the human back the lock state they had)
                    self._tap_codes([_km.KEY["capslock"]])
                    toggled = True
                    self._raw_sleep(0.02)
                text = text.replace("\r\n", "\n")
                prog["total"] = len(text)
                pending: list[str] = []      # a run of consecutive untypable chars: ONE paste
                start = [0]                  # index of the run's first character

                def flush():
                    if pending:
                        if prog["pastes"] >= MAX_PASTE_FALLBACKS:
                            raise _PasteLimit(start[0])
                        prog["pastes"] += 1
                        chunk = "".join(pending)
                        pending.clear()
                        if self._paste_fallback(chunk):
                            prog["typed"] += len(chunk)
                        else:
                            failed.extend(chunk)

                try:
                    for i, ch in enumerate(text):
                        prog["at"] = i
                        self._poll_abort()
                        if self._type_char(ch, i, delay, km, pending, start, flush):
                            prog["typed"] += 1
                            if delay:
                                self._sleep(delay)
                    flush()
                except HoverHoldTimeout as e:
                    incomplete = TypeIncomplete(
                        f"{e} {prog['typed']} of {prog['total']} characters were typed; the rest were NOT",
                        done=prog["typed"], total=prog["total"], stopped_at=prog.get("at", 0), failed=failed,
                        pastes=prog["pastes"], reason="hover_hold")
                except _PasteLimit as lim:
                    incomplete = TypeIncomplete(
                        f"typing stopped after {prog['pastes']} clipboard-paste fallbacks (the limit "
                        f"per call is {MAX_PASTE_FALLBACKS}): {prog['typed']} of {prog['total']} "
                        f"characters were typed; the {prog['total'] - lim.at} characters from "
                        f"position {lim.at} on were NOT typed",
                        done=prog["typed"], total=prog["total"], stopped_at=lim.at, failed=failed,
                        pastes=prog["pastes"])
            except InputAborted as e:
                e.done, e.total = prog["typed"], prog["total"]
                raise
            finally:
                if toggled:
                    self._tap_codes([_km.KEY["capslock"]])
                self._release_keys()
        if incomplete is not None:
            raise incomplete
        return failed

    def _type_char(self, ch, i, delay, km, pending, start, flush) -> bool:
        """Type one character; True if it was delivered now, False if it was queued for the
        paste fallback (``pending``)."""
        gap = min(_KEY_HOLD_MAX, max(0.002, delay / 2))
        if ch in ("\n", "\r"):
            flush()
            self._tap_codes([_km.KEY["enter"]], gap=gap)
        elif ch == "\t":
            flush()
            self._tap_codes([_km.KEY["tab"]], gap=gap)
        elif (ks := km.lookup(ch)) is not None:
            flush()
            self._type_stroke(ks, delay, km)
        elif (seq := km.compose.get(ch)) is not None:
            flush()
            for ks in seq:
                self._type_stroke(ks, delay, km)
        else:
            if not pending:
                start[0] = i
            pending.append(ch)
            return False
        return True

    # ------------------------------------------------------------ pointer --
    def _resolver(self, calibrate):
        if self._cal_resolver is None:
            self._cal_resolver = calibrate.Resolver(ttl=_LAYOUT_TTL_S, single_ttl=_LAYOUT_SINGLE_TTL_S,
                                                    budget=_LAYOUT_BUDGET_S, first_budget=_LAYOUT_FIRST_BUDGET_S,
                                                    signal_fn=self._layout_signal)
        return self._cal_resolver

    def _layout_signal(self):
        """Cheap monitor hot-plug signal (compared between pointer actions; a change forces a re-read
        of the layout): DRM connector status/enabled from sysfs plus the compositor's wl_output count.
        None when neither can be read.  Never raises."""
        from . import env
        drm = env.drm_connectors()
        outs = self._locator_outputs()
        return None if drm is None and outs is None else (drm, outs)

    def _monitor_hints(self) -> dict:
        """Monitor counts known without the layout query: {source: count} (count >= 1 only).

        The session's own count (the compositor's wl_output globals, or X RandR/Xinerama) wins; the
        kernel's DRM connectors are consulted only when that is unavailable, since they describe the
        machine, not the session (a nested compositor on a two-monitor host has one output)."""
        from . import env
        hints = {"the last layout that could be read": self._last_layout_n}
        own = self._locator_outputs() or None
        if own is not None:
            hints["the compositor's wl_output list"] = own
        else:
            own = env.session_output_count()
            if own is not None:
                hints["the session's own output list" if env.session_type() == "wayland"
                      else "the X server's monitor list"] = own
        if own is None:
            hints["the kernel's active display connectors"] = env.drm_active_count(env.drm_connectors())
        return {k: v for k, v in hints.items() if v}

    def _layout_unknown(self, why: str):
        """The monitor layout cannot be read right now.  Identity only where nothing says there is more
        than one monitor (a single-monitor session with a failing query keeps working); else refuse."""
        many = {k: v for k, v in self._monitor_hints().items() if v > 1}
        if not many:
            return None
        raise InputError("Refused: the monitor layout cannot be read right now (" + str(why)[:300] + "), but "
                         + "; ".join(f"{k} has {v} monitors" for k, v in many.items())
                         + ". With several monitors an unchecked mapping can land a whole monitor away from "
                         "the aimed point, so nothing was sent. Retry in a moment; keyboard actions and "
                         "screenshots keep working.")

    def _stored_cal(self):
        """The stored calibration for the current layout, or None.  Never calibrates, never raises."""
        if self._backend != "uinput" or os.environ.get("STEELHAND_NO_CALIBRATION") == "1":
            return None
        if self._cal_override is not None:
            return self._cal_override
        try:
            from . import calibrate
            return self._resolver(calibrate).state()["cal"]
        except Exception:  # noqa: BLE001
            return None

    def _calibration(self):
        """Calibration for the current monitor layout (uinput only).

        One monitor: None (identity is exact).  Several monitors and nothing stored for this
        layout: calibrate automatically now (``_auto_calibrate``), or refuse with InputError --
        never guess with the identity mapping there.  Layout unreadable right now: identity only
        when nothing says there are several monitors (``_layout_unknown``).
        ``STEELHAND_NO_CALIBRATION=1`` forces the identity mapping (explicit opt-out)."""
        if self._backend != "uinput" or os.environ.get("STEELHAND_NO_CALIBRATION") == "1":
            return None
        if self._cal_override is not None:
            return self._cal_override
        try:
            from . import calibrate
        except Exception as e:  # noqa: BLE001
            return self._layout_unknown(f"steelhand.calibrate cannot be loaded: {type(e).__name__}: {e}")
        try:
            st = self._resolver(calibrate).state()
        except Exception as e:  # noqa: BLE001 - a broken file must not break input
            return self._layout_unknown(f"the calibration lookup failed: {type(e).__name__}: {e}")
        if st["fingerprint"] is None:
            return self._layout_unknown(st["status"])
        self._last_layout_n = st["monitors"]
        if st["cal"] is not None or st["monitors"] <= 1:
            return st["cal"]
        return self._auto_calibrate(calibrate, st)

    def _auto_calibrate(self, calibrate, st):
        fp, n = st["fingerprint"], st["monitors"]
        base = (f"Refused: {n} monitors ({', '.join(st['names'])}) and no pointer calibration for this "
                "monitor layout, so a pointer action could land up to a whole monitor away from the aimed "
                "point; nothing was sent. ")
        how = ("Run `python3 -m steelhand.calibrate` (it shows a dark full-screen window on every monitor "
               "for a few seconds and moves the pointer; it never clicks or types), then retry. Keyboard "
               "actions and screenshots keep working.")
        if os.environ.get("STEELHAND_CALIBRATE_CHILD") == "1" or not calibrate.auto_enabled():
            raise InputError(base + "Automatic calibration is off (STEELHAND_AUTO_CALIBRATE=0). " + how)

        def recent_failure(f):
            fail = _AUTO_FAIL.get(f)
            if fail and time.monotonic() - fail[0] < _AUTO_RETRY_S:
                raise InputError(base + f"Automatic calibration failed {int(time.monotonic() - fail[0])} s "
                                 f"ago: {fail[1]} " + how)
        recent_failure(fp)
        if self._buttons_down or self._keys_down:
            # the calibration moves the pointer: with a button held that is a drag, with a key held
            # (e.g. ctrl) every motion goes to the app with that modifier
            raise InputError(base + "A mouse button or key is still held (left_mouse_down / key_down), and the "
                             "automatic calibration moves the pointer, which would turn into a drag; release it "
                             "first (left_mouse_up / key_up), then retry.")
        if not _AUTO_LOCK.acquire(blocking=False):
            self._calibrated_now = True                  # another controller's calibration moves the pointer
            while not _AUTO_LOCK.acquire(timeout=0.05):  # single flight within this process
                self._poll_abort(force=True)
        try:
            self._cal_resolver.invalidate()
            st = self._cal_resolver.state()                # another thread may have done it
            if st["cal"] is not None or st["monitors"] <= 1:
                return st["cal"]
            fp = st["fingerprint"]
            recent_failure(fp)
            _AUTO_LAST.clear()
            _AUTO_LAST.update(started=time.strftime("%Y-%m-%dT%H:%M:%S%z"), fingerprint=fp,
                              monitors=st["names"])
            t0 = time.monotonic()
            res = {}
            try:
                for attempt in range(2):
                    # the child process takes the inter-process lock; the kill switch kills it
                    res = calibrate.run_child(path=self._cal_resolver.path,
                                              poll=lambda: self._poll_abort(force=True))
                    if not res.get("layout_changed") or attempt:
                        break
                    # the layout changed while it measured (a monitor was still being added):
                    # once more, on the layout as it is now
                    self._cal_resolver.invalidate()
                    st = self._cal_resolver.state()
                    if st["cal"] is not None or st["monitors"] <= 1 or st["fingerprint"] is None:
                        break
                    fp = st["fingerprint"]
                    _AUTO_LAST.update(fingerprint=fp, monitors=st["names"], retried_after_layout_change=True)
            finally:
                self._pos, self._pos_t = None, -1e9        # the pointer moved meanwhile
                if not res.get("already"):               # "already": stored meanwhile, nothing moved
                    self._calibrated_now = True
                _AUTO_LAST["seconds"] = round(time.monotonic() - t0, 2)
            _AUTO_LAST.update(error=res.get("error"), written=res.get("written"),
                              already=res.get("already"), model=res.get("model"),
                              reachable=res.get("reachable"),
                              verify_max_error_px=(res.get("verify") or {}).get("max_error_px"))
            self._cal_resolver.invalidate()
            st = self._cal_resolver.state()
            if st["cal"] is None and st["monitors"] <= 1 and st["fingerprint"] is not None:
                return None                              # down to one monitor meanwhile: identity is exact
            if res.get("error") or st["cal"] is None:
                msg = str(res.get("error") or "the calibration ran but nothing usable is stored for this "
                          f"layout ({st['status']})")[:500]
                _AUTO_FAIL[fp] = (time.monotonic(), msg)
                raise InputError(base + f"Automatic calibration failed: {msg} " + how)
            _AUTO_FAIL.pop(fp, None)
            return st["cal"]
        finally:
            _AUTO_LOCK.release()

    def _abs_from_norm(self, nx: float, ny: float, mon: str | None = None) -> tuple[int, int]:
        if self._cal is not None:
            from . import calibrate
            try:
                if self._cal.model == "active_output":
                    nx, ny = self._cal.device_for(nx, ny, active=mon or self._active_out)
                else:
                    nx, ny = self._cal.device_for(nx, ny)
            except calibrate.Unreachable as e:
                raise InputError(str(e)) from None
        return self._abs_from_device(nx, ny)

    @staticmethod
    def _abs_from_device(dx: float, dy: float) -> tuple[int, int]:
        # libinput maps v -> v * W / (max - min + 1), so v = n * 65536 lands on n * W.
        return (min(_ui.ABS_MAX, max(0, int(round(dx * (_ui.ABS_MAX + 1))))),
                min(_ui.ABS_MAX, max(0, int(round(dy * (_ui.ABS_MAX + 1))))))

    def _move_abs(self, ax: int, ay: int):
        dev = self._pointer()
        if self._last_abs == (ax, ay):
            # the kernel drops unchanged ABS values; nudge so the compositor gets
            # a motion event even if another device moved the cursor meanwhile
            self._emit(dev, [(_ui.EV_ABS, _ui.ABS_X, ax + (1 if ax < _ui.ABS_MAX else -1))])
        self._emit(dev, [(_ui.EV_ABS, _ui.ABS_X, ax), (_ui.EV_ABS, _ui.ABS_Y, ay)])
        self._last_abs = (ax, ay)

    def _begin_pointer_op(self) -> bool:
        """-> True when an automatic calibration moved the pointer just now (see _refuse_at_cursor)."""
        self._ensure_backend()
        self._cal = None
        self._active_out = None
        self._calibrated_now = False
        self._cal = self._calibration()
        return self._calibrated_now

    def _refuse_at_cursor(self, what: str):
        """After an automatic calibration the pointer is wherever the calibration left it: an action
        meant for "the current position" would happen somewhere the caller never saw."""
        if self._calibrated_now:
            raise InputError(f"refused: the pointer calibration for this monitor layout ran just now and moved "
                             f"the pointer, so the current pointer position is not where it was; nothing was "
                             f"{what}. Take a screenshot and retry with a coordinate.")

    def _per_output(self) -> bool:
        return self._cal is not None and self._cal.model == "active_output"

    def _rel_pointer(self):
        if self._rel is None:
            try:
                # the compositor pick-up wait can take ~2 s: the kill switch is polled meanwhile
                self._rel = _ui.create_rel_pointer(settle=_CREATE_SETTLE, poll=self._poll_abort)
            except OSError as e:
                raise InputError(f"cannot create the virtual relative mouse: {e.strerror or e}") from e
        return self._rel

    def _rel_move(self, dx: int, dy: int) -> None:
        ev = []
        if dx:
            ev.append((_ui.EV_REL, _ui.REL_X, int(dx)))
        if dy:
            ev.append((_ui.EV_REL, _ui.REL_Y, int(dy)))
        if ev:
            self._emit(self._rel_pointer(), ev)

    def _move_device(self, dx: float, dy: float) -> None:
        """Raw device-normalized move (no calibration) -- used by steelhand.calibrate."""
        with self._lock:
            self._ensure_backend()
            self._move_abs(*self._abs_from_device(dx, dy))
            self._pos = None

    def _move_now(self, nx: float, ny: float):
        self._move_abs(*self._abs_from_norm(nx, ny))
        self._set_pos((nx, ny))

    def _forbidden_at(self, p) -> bool:
        return any(point_in_rect(p, r) for r in self._forbidden)

    def _refuse_forbidden(self, p, what: str):
        if p is not None and self._forbidden_at(p):
            raise InputError(f"refused: the {what} ({p[0]:.4f}, {p[1]:.4f}) is on Steel Hand's "
                             "on-screen Stop button; no press or release may happen there")

    def _separate(self, code: int):
        """Wait so this press cannot chain with the previous action's clicks."""
        self.last_separation_wait = 0.0
        sep = click_separation()
        last = self._last_release.get(code)
        if sep <= 0 or last is None:
            return
        wait = last + sep - self._clock()
        if wait > 0:
            self.last_separation_wait = wait
            self._sleep(wait)

    def _glide(self, nx: float, ny: float, instant: bool = False):
        """Move to (nx, ny): eased glide from the REAL pointer position (when it can be
        learned), or a jump when instant/configured.

        The target is validated (calibration reachability, forbidden rects while a button is
        held) before any motion; the kill switch can interrupt the glide."""
        pressed = bool(self._buttons_down)
        if pressed:
            self._refuse_forbidden((nx, ny), "target of a button-held move")
        if self._per_output():
            self._glide_po(nx, ny, instant, pressed)
            return
        self._glide_global(nx, ny, instant, pressed)
        if self._cal is not None and len(self._cal.monitors) > 1:
            self._verify_global(nx, ny)

    def _verify_global(self, nx, ny):
        """Multi-monitor layout with one global map: when the compositor's cursor position can be
        read, the pointer must be where aimed before anything is pressed (catches a compositor whose
        mapping follows the active monitor after all, a layout change, the human's mouse)."""
        from . import calibrate
        try:
            target = self._cal.target_monitor(nx, ny)
        except calibrate.Unreachable:
            return
        if self._active_detail() is None:
            return                              # cannot be read here: nothing to compare
        try:
            self._check_landing(nx, ny, target)
        except _LandingMismatch as e:
            raise InputError(f"refused: the pointer did not land where aimed ({e}). Nothing was pressed. "
                             "The monitor layout, the mouse or the compositor's mapping changed; re-run "
                             "`python3 -m steelhand.calibrate` if this repeats.") from None

    def _glide_global(self, nx, ny, instant, pressed):
        end_abs = self._abs_from_norm(nx, ny)
        if instant or pointer_instant():
            self._move_abs(*end_abs)
            self._set_pos((nx, ny))
            return
        real = self._query_position()
        start = real or self._pos or (0.5, 0.5)
        if pressed and self._forbidden:
            pts = route_around(start, (nx, ny), self._forbidden)
            if pts is None:
                raise InputError("refused: moving with a mouse button held from "
                                 f"({start[0]:.4f}, {start[1]:.4f}) to ({nx:.4f}, {ny:.4f}) would "
                                 "cross Steel Hand's on-screen Stop button and cannot be routed "
                                 "around it")
            path = polyline_path(pts, pointer_speed())
        else:
            path = glide_path(start, (nx, ny), pointer_speed())
        moves = []
        last = self._last_abs
        for x, y, t in path[:-1]:
            try:
                a = self._abs_from_norm(x, y)
            except InputError:      # intermediate point in a gap between monitors
                continue
            if a != last:
                moves.append((a, t, (x, y)))
                last = a
        moves.append((end_abs, path[-1][2], (nx, ny)))
        t0 = self._clock()
        try:
            for i, (a, t, p) in enumerate(moves):
                wait = t0 + t - self._clock()
                if wait > 0:
                    self._sleep(wait)
                if i == len(moves) - 1 or a != self._last_abs:
                    self._move_abs(*a)
                self._pos = p
        finally:
            self._pos_t = self._clock()

    # -------------------------------------------- active-output compositors (COSMIC) --
    # The absolute device maps onto the monitor the pointer is on; crossing to another monitor
    # takes a short RELATIVE hop over the shared edge.  Every pointer path is planned (and
    # validated) first, executed with the kill switch polled, and the landing is checked with the
    # compositor's cursor position before anything is pressed.
    def _po_plan(self, start, start_mon: str, end, held: bool | None = None) -> tuple[list, list, str]:
        """-> (waypoints [start, A0, B0, A1, B1, ..., end] in screenshot-normalized coords, hops,
        target monitor).  Raises InputError when the target cannot be reached."""
        from . import calibrate
        cal = self._cal
        try:
            target = cal.target_monitor(*end)
        except calibrate.Unreachable as e:
            raise InputError(str(e)) from None
        if start_mon not in cal.per_output:
            raise InputError(f"refused: the pointer is on monitor {start_mon}, which the pointer calibration "
                             "has no mapping for; nothing was done. Re-run `python3 -m steelhand.calibrate`.")
        if target not in cal.reachable_monitors():
            try:
                cal.device_for(*end, active=target)
            except calibrate.Unreachable as e:
                raise InputError(str(e)) from None
            raise InputError(f"refused: monitor {target} cannot be reached by the virtual pointer; nothing "
                             "was done")
        hops = cal.hops(start_mon, target)
        if hops is None:
            raise InputError(f"refused: monitor {target} does not share an edge path with monitor {start_mon} "
                             "that the pointer can cross, so it cannot be reached; nothing was done")
        pts = [tuple(start)]
        lend = cal.logical_for(*end)
        cur = cal.logical_for(*start)
        for hop in hops:
            # cross where the straight line to the target meets the edge (clamped into the shared part)
            ax = 0 if hop["axis"] == "x" else 1
            edge = (hop["a_in"] + hop["b_in"]) / 2
            den = lend[ax] - cur[ax]
            k = (edge - cur[ax]) / den if abs(den) > 1e-9 else 0.5
            k = min(max(k, 0.0), 1.0)
            along = cur[1 - ax] + (lend[1 - ax] - cur[1 - ax]) * k
            A, B = calibrate.hop_anchor(hop, along)
            an, bn = cal.norm_from_logical(*A, hop["from"]), cal.norm_from_logical(*B, hop["to"])
            if an is None or bn is None:
                raise InputError("refused: cannot place the monitor-edge crossing; nothing was done")
            pts += [an, bn]
            cur = (B[0], B[1], None)
        pts.append(tuple(end))
        held = bool(self._buttons_down) if held is None else held
        if held and self._forbidden and not hops and not _clear_path(pts, self._forbidden):
            pts = route_around(pts[0], pts[-1], self._forbidden)
            if pts is None:
                raise InputError("refused: moving with a mouse button held to ({:.4f}, {:.4f}) would cross "
                                 "Steel Hand's on-screen Stop button and cannot be routed around it"
                                 .format(*end))
            return [tuple(p) for p in pts], hops, target
        if held and self._forbidden and not _clear_path(pts, self._forbidden, _FORBID_MARGIN):
            raise InputError("refused: moving with a mouse button held across the monitor edge would pass "
                             "Steel Hand's on-screen Stop button; nothing was done")
        return pts, hops, target

    def _tr(self, *what):
        if self._trace is not None and len(self._trace) < 400:
            self._trace.append((round(time.monotonic(), 4),) + what)

    @staticmethod
    def _past_edge(det, hop) -> bool:
        """The cursor query rounds to whole buffer pixels (cosmic-comp: a new cursor session gets
        the pointer location ROUNDED), so right at the edge it may name the next monitor while the
        compositor still has the pointer on the old one.  Trust it only >= 1 px past the edge."""
        if len(det) < 3 or det[2] is None:
            return True
        v = det[2][0 if hop["axis"] == "x" else 1]
        far = hop["b_in"] - 3.0 * hop["sign"]          # the far side of any overlap
        return (v - far) * hop["sign"] >= 1.0

    def _cross_hop(self, hop) -> None:
        """Relative steps over the edge until the compositor reports the pointer on hop["to"]."""
        ux = hop["sign"] if hop["axis"] == "x" else 0
        uy = hop["sign"] if hop["axis"] == "y" else 0
        self._rel_pointer()
        units, still, last = 0, 0, None
        self._tr("cross-start", hop["from"], hop["to"], self._active_detail())
        for _k in range(_REL_MAX_STEPS):
            self._poll_abort()
            self._rel_move(ux * _REL_STEP_UNITS, uy * _REL_STEP_UNITS)
            units += _REL_STEP_UNITS
            self._sleep(_REL_STEP_S)
            det = self._active_detail()
            self._tr("step", units, det)
            if det is not None and det[0] == hop["to"] and self._past_edge(det, hop):
                self._active_out = hop["to"]
                self._set_pos(det[1])
                return
            p = det[1] if det is not None else None
            still = still + 1 if (p is not None and p == last) else 0
            last = p
            if still >= 5:
                break
        for _k in range(units // _REL_STEP_UNITS + 3):   # walk back (a little further: the first
            # steps after a pause are decelerated, the same count back can stop short of the edge)
            self._rel_move(-ux * _REL_STEP_UNITS, -uy * _REL_STEP_UNITS)
            self._raw_sleep(_REL_STEP_S)
        det = self._active_detail()
        self._active_out = det[0] if det is not None else None
        raise InputError(f"refused: the pointer could not be moved from monitor {hop['from']} onto monitor "
                         f"{hop['to']} (the compositor did not switch monitors after {units} relative "
                         "units); nothing was pressed. Re-run `python3 -m steelhand.calibrate`.")

    def _po_execute(self, pts, hops, target, instant: bool, duration: float | None = None):
        self._tr("plan", [tuple(round(v, 5) for v in p) for p in pts], target, instant)
        if instant:
            for k, hop in enumerate(hops):
                self._move_abs(*self._abs_from_norm(*pts[1 + 2 * k], mon=hop["from"]))
                self._tr("abs-anchor", self._last_abs)
                self._sleep(0.01)
                self._cross_hop(hop)
            self._move_abs(*self._abs_from_norm(*pts[-1], mon=target))
            self._set_pos(pts[-1])
            return
        segs = [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:])]
        cum = [0.0]
        for L in segs:
            cum.append(cum[-1] + L)
        total = cum[-1]
        if duration is None:
            speed = max(0.1, pointer_speed())
            dur = (_GLIDE_MIN_S + (_GLIDE_MAX_S - _GLIDE_MIN_S) * min(1.0, total / 1.2) ** 0.5) / speed
            steps = max(2, min(_GLIDE_MAX_STEPS + 16 * len(hops), int(round(dur * _GLIDE_HZ))))
        else:
            dur = duration
            steps = max(12, int(duration * 90))
        done = 0
        t0 = self._clock()
        try:
            for i in range(1, steps + 1):
                f = _min_jerk(i / steps) * total if i < steps else total
                while done < len(hops) and f >= cum[1 + 2 * done]:
                    hop = hops[done]
                    self._move_abs(*self._abs_from_norm(*pts[1 + 2 * done], mon=hop["from"]))
                    self._pos = pts[1 + 2 * done]
                    self._sleep(0.008)
                    self._cross_hop(hop)
                    done += 1
                if done and f < cum[2 * done] and i < steps:
                    continue                       # inside the hop just crossed
                p = polyline_at(pts, f / total) if total > 0 else pts[-1]
                if i == steps:
                    p = pts[-1]
                mon = hops[done - 1]["to"] if done else (hops[0]["from"] if hops else target)
                try:
                    a = self._abs_from_norm(p[0], p[1], mon=mon)
                except InputError:
                    continue                       # an eased sample just outside the monitor
                wait = t0 + dur * i / steps - self._clock()
                if wait > 0:
                    self._sleep(wait)
                if i == steps or a != self._last_abs:
                    self._move_abs(*a)
                self._pos = p
        finally:
            self._pos_t = self._clock()

    def _check_landing(self, nx, ny, target):
        """The compositor's own cursor position must be on ``target`` near (nx, ny)."""
        cal = self._cal
        det = None
        for k in range(6):                 # the compositor reads our events asynchronously
            self._sleep(0.012 if k else 0.006)
            det = self._active_detail()
            self._tr("land", target, det)
            if det is not None and det[0] == target and math.hypot(
                    (det[1][0] - nx) * cal.image[0], (det[1][1] - ny) * cal.image[1]) <= _LAND_TOL_PX:
                self._active_out = target
                self._set_pos((nx, ny))
                return
        if det is None:
            raise _LandingMismatch("the pointer position could not be read back")
        self._active_out = det[0]
        self._learn_pos(det[1])          # (a refused landing does not move the on-screen hand)
        raise _LandingMismatch(f"the pointer is on {det[0]} at "
                               f"({det[1][0] * cal.image[0]:.0f}, {det[1][1] * cal.image[1]:.0f}) px, "
                               f"aimed at {target} ({nx * cal.image[0]:.0f}, {ny * cal.image[1]:.0f}) px")

    def _glide_po(self, nx: float, ny: float, instant: bool, pressed: bool,
                  duration: float | None = None):
        last_err = None
        for attempt in range(2):
            det = self._active_detail()
            for _k in range(16):             # transient: no cursor image yet (new surface), busy
                if det is not None:
                    break
                self._sleep(0.03)
                det = self._active_detail()
            if det is None:
                raise InputError("refused: this compositor maps the virtual pointer onto the monitor the "
                                 "pointer is on, and the pointer's monitor cannot be read right now (the "
                                 "compositor reports no cursor position, e.g. while an app hides the mouse "
                                 "pointer); nothing was done. Retry in a moment; if it persists, the human can "
                                 "move the mouse a little.")
            self._active_out = det[0]
            pts, hops, target = self._po_plan(det[1], det[0], (nx, ny))
            self._po_execute(pts, hops, target, instant or pointer_instant(),
                             duration if attempt == 0 else None)
            try:
                self._check_landing(nx, ny, target)
                return
            except _LandingMismatch as e:
                last_err = e
                if pressed and attempt == 0 and hops:
                    break                      # do not wander around with a button held
        raise InputError(f"refused: the pointer did not land where aimed ({last_err}); the monitor layout "
                         "or the mouse changed meanwhile. Nothing was pressed. Take a new screenshot and "
                         "retry.")

    def move(self, nx: float, ny: float, *, instant: bool = False) -> None:
        nx, ny = _norm(nx, "nx"), _norm(ny, "ny")
        with self._op("move"):
            self._begin_pointer_op()
            self._glide(nx, ny, instant)

    def position(self) -> tuple[float, float] | None:
        """Last position WE moved to (or learned); see pointer_position() for the real one."""
        return self._pos

    def _button_code(self, button: str) -> int:
        code = _ui.BUTTONS.get(str(button).lower())
        if code is None:
            raise InputError(f"unknown mouse button {button!r} (use left, right or middle)")
        return code

    def _btn(self, code: int, down: bool):
        dev = self._pointer()
        if down:
            if not self._buttons_down:
                self._down_at, self._down_mon = self._pos, self._active_out
            try:
                self._emit(dev, [(_ui.EV_KEY, code, 1)])
            except InputError:
                try:                                    # it may have been half-delivered
                    dev.emit([(_ui.EV_KEY, code, 0)])
                except OSError:
                    pass
                raise
            self._buttons_down.add(code)
        else:
            try:
                self._emit(dev, [(_ui.EV_KEY, code, 0)])
            finally:
                self._buttons_down.discard(code)
                self._last_release[code] = self._clock()

    def _current_for_press(self):
        """Where a press/release without a move would happen (real position if known)."""
        p = self._query_position()
        if p is not None:
            self._set_pos(p)
        return self._pos

    def button_down(self, button: str = "left") -> None:
        code = self._button_code(button)
        with self._op("button_down"):
            self._begin_pointer_op()
            self._refuse_at_cursor("pressed")
            self._refuse_forbidden(self._current_for_press(), "pointer position")
            if self._per_output() and len(self._cal.reachable_monitors()) > 1:
                self._rel_pointer()     # ready BEFORE pressing: a later held move may cross monitors
            self._separate(code)
            self._btn(code, True)

    # ------------------------------------------------ failed drags: cancel, then release --
    def _return_to_down(self) -> bool:
        """Jump back to where the held button went down, when the mapping allows it (on an active-output
        compositor only while the pointer is still on that monitor).  Never raises."""
        p = self._down_at
        if p is None or self._abort_hit():
            return False
        try:
            if self._per_output():
                det = self._active_detail()
                if det is None or det[0] != self._down_mon:
                    return False                # back would need an edge crossing: not with a button held
                self._move_abs(*self._abs_from_norm(*p, mon=det[0]))
            else:
                self._move_abs(*self._abs_from_norm(*p))
            self._set_pos(p)
            self._raw_sleep(_MOVE_SETTLE)
            return True
        except Exception:  # noqa: BLE001
            return False

    def cancel_held_buttons(self) -> dict | None:
        """After a failed action with a mouse button still held (a drag that could not be finished): try
        to cancel the drag -- Escape (toolkits cancel drag-and-drop on it), then back to where the button
        went down -- and release every button, always, even when a step fails.  With the kill switch
        engaged: release only (no key, no motion).  Not gated by the kill switch, never raises.
        -> {"released_at": (nx, ny) | None, "at_start", "escape", "stopped"}, or None if nothing was held."""
        with self._lock:
            if not self._buttons_down:
                return None
            info = {"released_at": None, "at_start": False, "escape": False, "stopped": self._abort_hit()}
            try:
                if not info["stopped"]:
                    try:
                        self._tap_codes([_km.KEY["esc"]])
                        info["escape"] = True
                    except Exception:  # noqa: BLE001
                        pass
                    info["at_start"] = self._return_to_down()
            finally:
                for b in list(self._buttons_down):
                    try:
                        self._btn(b, False)
                    except Exception:  # noqa: BLE001 - _btn forgets it anyway
                        pass
            p = self._down_at if info["at_start"] else None
            if p is None:
                try:
                    p = self._query_position(force=True) or self._pos
                except Exception:  # noqa: BLE001
                    p = self._pos
            info["released_at"] = tuple(p) if p is not None else None
            return info

    def _drag_failed(self, e: BaseException, info) -> InputError:
        err = InputError(f"{e} {release_text(info)}".strip())
        err.release, err.reason = info, str(e)      # (the server words the release in screenshot pixels)
        return err

    def button_up(self, button: str = "left") -> None:
        """Release a button.  Deliberately NOT gated by the kill switch: releasing what is held
        must always work (the human may have pressed Stop while a button was down)."""
        code = self._button_code(button)
        with self._lock:
            if self._forbidden and code in self._buttons_down and not self._abort_hit():
                self._refuse_forbidden(self._current_for_press(), "pointer position")
            self._btn(code, False)

    def _abort_hit(self) -> bool:
        fn = self._abort_check
        if fn is None:
            return False
        try:
            return bool(fn())
        except Exception:  # noqa: BLE001
            return False

    def _hold_mods(self, modifiers):
        codes = []
        for m in modifiers or []:
            name = _km.MOD_ALIASES.get(str(m).lower())
            if name is None:
                raise InputError(f"unknown modifier {m!r} (use shift, ctrl, alt, super)")
            c = _MOD_KEYS[name]
            if c not in codes:
                codes.append(c)
        return codes

    def click(self, nx: float, ny: float, button: str = "left", count: int = 1,
              modifiers: list[str] | None = None, *, instant: bool = False,
              at_cursor: bool = False) -> None:
        """``at_cursor``: (nx, ny) is the pointer position the caller read, not an aimed target (refused
        when an automatic calibration moves the pointer first)."""
        code = self._button_code(button)
        try:
            count = int(count)
        except (TypeError, ValueError):
            raise InputError(f"click(): count must be an integer, got {count!r}") from None
        if not 1 <= count <= 10:
            raise InputError("click(): count must be within 1..10")
        mods = self._hold_mods(modifiers)
        nx, ny = _norm(nx, "nx"), _norm(ny, "ny")
        with self._op("click"):
            if self._begin_pointer_op() and at_cursor:
                self._refuse_at_cursor("clicked")
            self._refuse_forbidden((nx, ny), "click target")
            self._glide(nx, ny, instant)    # raises before any press if unreachable
            self._sleep(_MOVE_SETTLE)
            self._separate(code)
            pressed = []
            try:
                for c in mods:
                    self._press(c)
                    pressed.append(c)
                    self._raw_sleep(_KEY_GAP)
                for i in range(count):
                    if i:
                        self._sleep(_INTER_CLICK)
                    self._btn(code, True)
                    try:
                        self._raw_sleep(_PRESS_HOLD)
                    finally:
                        self._btn(code, False)
                self._raw_sleep(_KEY_GAP)
            finally:
                if code in self._buttons_down:
                    self._btn(code, False)
                for c in reversed(pressed):
                    self._release(c)

    def drag(self, nx1: float, ny1: float, nx2: float, ny2: float, button: str = "left",
             duration: float = 0.5, *, instant: bool = False, at_cursor: bool = False) -> None:
        """``at_cursor``: (nx1, ny1) is the pointer position the caller read (see click).  When the drag
        fails with the button held, it is cancelled (Escape, back to the start) before the release, and
        the error says where the button was released (``err.release``)."""
        code = self._button_code(button)
        nx1, ny1, nx2, ny2 = (_norm(v, n) for v, n in
                              ((nx1, "nx1"), (ny1, "ny1"), (nx2, "nx2"), (ny2, "ny2")))
        try:
            duration = max(0.05, min(30.0, float(duration)))
        except (TypeError, ValueError):
            raise InputError("drag(): duration must be a number") from None
        with self._op("drag"):
            if self._begin_pointer_op() and at_cursor:
                self._refuse_at_cursor("dragged")
            self._refuse_forbidden((nx1, ny1), "drag start")
            self._refuse_forbidden((nx2, ny2), "drop point")
            if self._per_output():
                self._drag_po(nx1, ny1, nx2, ny2, code, duration, instant)
                return
            pts = route_around((nx1, ny1), (nx2, ny2), self._forbidden)
            if pts is None:
                raise InputError("refused: the drag path crosses Steel Hand's on-screen Stop "
                                 "button and cannot be routed around it; drag along another "
                                 "path (e.g. in two moves with left_mouse_down/up)")
            steps = max(12, int(duration * 90))
            # validate the whole path before pressing anything
            path = []
            for i in range(1, steps + 1):
                p = polyline_at(pts, _min_jerk(i / steps))     # eased: gentle start/end
                path.append((self._abs_from_norm(*p), p))
            end_abs = self._abs_from_norm(nx2, ny2)
            self._glide(nx1, ny1, instant)
            self._sleep(0.06)                   # dwell before press
            self._separate(code)

            def held():
                self._sleep(0.08)
                dt = duration / steps
                for (ax, ay), p in path:
                    self._move_abs(ax, ay)
                    self._pos = p
                    self._sleep(dt)
                self._move_abs(*end_abs)
                self._set_pos((nx2, ny2))
                self._sleep(0.1)                # dwell before release
            self._held_drag(code, held)

    def _held_drag(self, code: int, held):
        """Press, run held(), release.  A failure with the button down (other than the kill switch) cancels
        the drag before the release (cancel_held_buttons); the button is never left held."""
        self._btn(code, True)
        try:
            held()
        except InputAborted:
            raise                               # finally: release only, no key, no motion
        except Exception as e:  # noqa: BLE001
            raise self._drag_failed(e, self.cancel_held_buttons()) from None
        finally:
            self._pos_t = self._clock()
            if code in self._buttons_down:
                self._btn(code, False)

    def _drag_po(self, nx1, ny1, nx2, ny2, code, duration, instant):
        from . import calibrate
        try:
            m1 = self._cal.target_monitor(nx1, ny1)
        except calibrate.Unreachable as e:
            raise InputError(str(e)) from None
        # validate the button-held leg before anything moves
        if self._forbidden and route_around((nx1, ny1), (nx2, ny2), self._forbidden) is None:
            raise InputError("refused: the drag path crosses Steel Hand's on-screen Stop button and "
                             "cannot be routed around it; drag along another path (e.g. in two moves "
                             "with left_mouse_down/up)")
        _pts, hops, _target = self._po_plan((nx1, ny1), m1, (nx2, ny2), held=True)
        if hops:
            self._rel_pointer()             # created (compositor pick-up wait) BEFORE the button goes down
        self._glide(nx1, ny1, instant)
        self._sleep(0.06)                   # dwell before press
        self._separate(code)

        def held():
            self._sleep(0.08)
            self._glide_po(nx2, ny2, False, True, duration=duration)
            self._sleep(0.1)                # dwell before release
        self._held_drag(code, held)

    def scroll(self, nx: float, ny: float, dx: float = 0, dy: float = 0, *,
               instant: bool = False, at_cursor: bool = False) -> dict:
        """``at_cursor``: see click.  -> what was really sent: {"dx", "dy" (notches, after rounding to
        1/120 or, without high-resolution wheel support, to whole notches), "hires": bool,
        "path": "uinput" | "xtest-buttons" | "xtest"}."""
        try:
            dx, dy = float(dx or 0), float(dy or 0)
        except (TypeError, ValueError):
            raise InputError("scroll(): dx/dy must be numbers") from None
        if not (math.isfinite(dx) and math.isfinite(dy)) or abs(dx) > 200 or abs(dy) > 200:
            raise InputError("scroll(): dx/dy must be finite and within +-200 notches")
        nx, ny = _norm(nx, "nx"), _norm(ny, "ny")
        with self._op("scroll"):
            if self._begin_pointer_op() and at_cursor:
                self._refuse_at_cursor("scrolled")
            dev = self._pointer()
            hires = getattr(dev, "supports_hires", True)
            # evdev: REL_WHEEL > 0 is "up", REL_HWHEEL > 0 is "right"
            plan = []
            for axis_lo, axis_hi, amount in ((_ui.REL_WHEEL, _ui.REL_WHEEL_HI_RES, -dy),
                                             (_ui.REL_HWHEEL, _ui.REL_HWHEEL_HI_RES, dx)):
                if not hires and amount:
                    # X11 core: whole notches only (at least one for any non-zero request)
                    amount = math.copysign(max(1, round(abs(amount))), amount)
                plan.append((axis_lo, axis_hi, int(round(amount * _ui.HI_RES_PER_NOTCH))))
            if (dx or dy) and not any(t for _lo, _hi, t in plan):
                raise InputError(f"scroll amount too small: it rounds to zero wheel steps (the smallest "
                                 f"step is 1/{_ui.HI_RES_PER_NOTCH} notch)")
            # X11 + uinput: whole notches go through XTEST as core wheel buttons 4-7.  The uinput
            # wheel reaches X clients as XI2 smooth-scroll valuators, and GTK3 takes the FIRST
            # valuator event of a device after it entered a window (or after the master switched
            # slave devices) only as the baseline for later deltas: one notch per axis was lost
            # (3 notches arrived as 2, Xfce 4.20 / Xorg).  Wheel buttons are counted exactly by
            # every X client.  Fractions of a notch need the valuators, so they stay on uinput.
            wheel = dev
            if (hires and self._backend == "uinput" and _km.session_type() == "x11"
                    and all(t % _ui.HI_RES_PER_NOTCH == 0 for _lo, _hi, t in plan)):
                wheel = self._x11_wheel() or dev
            self._glide(nx, ny, instant)
            self._sleep(_MOVE_SETTLE)
            via_xtest = wheel is not dev
            if via_xtest:
                self._x11_pointer_settled(wheel)
                dev = wheel
            count_lead_in = lead_in_counts(_compositor())
            for axis_lo, axis_hi, total in plan:
                if not total:
                    continue
                sign = 1 if total > 0 else -1
                remaining = abs(total)
                acc = 0
                if hires and not via_xtest:
                    self._prime_valuator(dev, axis_hi, sign)
                    if count_lead_in:
                        # the lead-in is part of the amount here (see lead_in_counts)
                        remaining -= 1
                        acc = 1
                while remaining > 0:
                    step = min(_ui.HI_RES_PER_NOTCH, remaining)
                    remaining -= step
                    acc += step
                    ev = [(_ui.EV_REL, axis_hi, sign * step)]
                    if acc >= _ui.HI_RES_PER_NOTCH:
                        acc -= _ui.HI_RES_PER_NOTCH
                        ev.append((_ui.EV_REL, axis_lo, sign))
                    self._emit(dev, ev)
                    if remaining:
                        self._sleep(_SCROLL_GAP)
            sent = {axis: t / _ui.HI_RES_PER_NOTCH for axis, _hi, t in plan}
            return {"dy": -sent[_ui.REL_WHEEL], "dx": sent[_ui.REL_HWHEEL], "hires": hires,
                    "path": "xtest-buttons" if via_xtest else ("uinput" if hires else "xtest")}

    def _prime_valuator(self, dev, axis_hi: int, sign: int):
        """X11 clients that read the wheel as XI2 smooth-scroll valuators (GTK3 on Xorg, and on Wayland
        through Xwayland) take the FIRST valuator event after the pointer entered their window, or
        after the master device switched slaves, only as the baseline for later deltas: that event's
        amount is lost (measured: every scroll action's first event, 1 whole notch or a fraction,
        arrived as 0 in an Xwayland GTK3 window on GNOME 51).  So each axis starts with a lead-in
        of ONE high-resolution unit (1/120 notch) in the scroll direction: such a client drops the
        lead-in instead of real scrolling, every other client gets 1/120 notch extra.  (A +1/-1 pair
        would net zero there but reverses the direction, which resets Mutter's whole-notch
        accumulator for GTK3 Wayland windows: 0.5 then became 1 every time instead of 1, 0, 1...)"""
        self._emit(dev, [(_ui.EV_REL, axis_hi, sign)])
        self._sleep(_PRIME_GAP)

    def _x11_wheel(self):
        """XTEST pointer used for whole wheel notches next to the uinput devices (X11 only), or
        None when this X server has no XTEST (the uinput wheel is used then)."""
        if self._xwc is None:
            from . import xtest
            try:
                self._xwc = xtest.XTest(self._display)
                self._xw = xtest.XTestPointer(self._xwc)
            except Exception as e:  # noqa: BLE001
                self._xwc, self._xw = False, None
                self._xw_why = "%s: %s" % (type(e).__name__, e)
        return self._xw

    def _x11_pointer_settled(self, wheel, timeout: float = 0.25):
        """The XTEST buttons act wherever the X server's pointer is NOW, while the glide went
        through the kernel (uinput -> libinput -> X server): wait until the X server reports the
        same position twice in a row, so the wheel does not overtake the last motion events."""
        last = None
        end = self._clock() + timeout
        while True:
            try:
                pos = wheel.xt.pointer_position()
            except Exception:  # noqa: BLE001
                return
            if pos is not None and pos == last:
                return
            last = pos
            if self._clock() >= end:
                return
            self._sleep(0.01)

    # -------------------------------------------------------- diagnostics --
    def backend_info(self) -> dict:
        """Which injection backend is used and why (never raises)."""
        d = {"backend": None, "reason": "", "session": _km.session_type(),
             "desktop": _km.desktop(), "uinput": None}
        try:
            ok, why = _ui.check_access()
            d["uinput"] = {"path": _ui.find_uinput(), "accessible": ok, "problem": why or None,
                           "rules_file": _ui.rules_file_path()}
        except Exception as e:  # noqa: BLE001
            d["uinput"] = {"error": str(e)}
        try:
            with self._lock:
                d["backend"] = self._ensure_backend()
                d["reason"] = self._backend_why
        except InputError as e:
            d["reason"] = str(e)
        for name, dev in (("pointer", self._ptr), ("keyboard", self._kbd)):
            if dev is not None:
                d[name] = {"name": getattr(dev, "name", ""), "node": getattr(dev, "event_node", None),
                           "ready_method": getattr(dev, "ready_method", None),
                           "picked_up": getattr(dev, "picked_up", None),
                           "ready_after_s": getattr(dev, "ready_after", None)}
        if self._xwc is not None:
            d["x11_wheel"] = ("XTEST wheel buttons (whole notches)" if self._xwc else
                              "uinput wheel valuators (no XTEST: %s)" % self._xw_why)
        if self._last_paste:
            d["last_paste_fallback"] = dict(self._last_paste)
        prov = self._pos_provider
        d["pointer_position_query"] = dict(
            self._pos_stats,
            provider=("builtin" if prov is _AUTO else "disabled" if prov is None else "custom"),
            enabled=pointer_query_enabled() and prov is not None)
        d["click_separation_ms"] = round(click_separation() * 1000)
        d["forbidden_rects"] = [list(r) for r in self._forbidden]
        d["kill_switch_hook"] = self._abort_check is not None
        return d

    def keymap_info(self) -> dict:
        """Keymap source, layouts, active group, mapped chars (never raises)."""
        try:
            with self._lock:
                self._get_keymap()
                return self._provider().info()
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}

    def layout_fingerprint(self) -> str | None:
        """Fingerprint of the current monitor layout (the same cached, hot-plug-aware lookup the
        pointer path uses), or None when it cannot be read.  Never raises."""
        try:
            from . import calibrate
            return self._resolver(calibrate).state()["fingerprint"]
        except Exception:  # noqa: BLE001
            return None

    def calibration_info(self) -> dict:
        """Pointer calibration status for the current monitor layout (never raises)."""
        try:
            from . import calibrate
            if self._backend == "xtest":
                return {"active": False, "backend": "xtest",
                        "status": "XTEST uses exact root-window coordinates (no calibration)",
                        "summary": "XTEST: exact coordinates on every monitor, no calibration needed"}
            if self._cal_resolver is not None:
                try:
                    d = self._cal_resolver.info()
                except Exception as e:  # noqa: BLE001
                    d = {"error": f"{type(e).__name__}: {e}"}
            else:
                d = calibrate.calibration_info()
            d["auto_calibrate"] = calibrate.auto_enabled()
            if os.environ.get("STEELHAND_NO_CALIBRATION") == "1":
                d["summary"] = "STEELHAND_NO_CALIBRATION=1: identity mapping forced (calibration ignored)"
            if _AUTO_LAST:
                d["last_auto_calibration"] = dict(_AUTO_LAST)
            fail = _AUTO_FAIL.get(d.get("fingerprint"))
            if fail:
                d["auto_calibration_failed"] = {"seconds_ago": round(time.monotonic() - fail[0], 1),
                                                "error": fail[1]}
            return d
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}

    # ------------------------------------------------------------ cleanup --
    def _release_keys(self):
        held = list(dict.fromkeys(self._keys_down))
        self._keys_down.clear()
        if held and self._kbd is not None and self._release_ok is not None:
            try:
                self._release_ok(RELEASE_WAIT_MAX_S)
            except Exception:  # noqa: BLE001 - release anyway
                pass
        if self._kbd is not None:
            for c in reversed(held):
                try:
                    self._kbd.emit([(_ui.EV_KEY, c, 0)])
                except OSError:
                    pass

    def release_all(self) -> None:
        # NOTE: deliberately not _op(): releasing must work even while the kill switch is on
        with self._lock:
            self._release_keys()
            self._held_names.clear()
            if self._kbd is not None:
                # belt and braces: modifiers we might have pressed
                for c in set(_MOD_KEYS.values()) | {self._get_level3_safe()}:
                    try:
                        self._kbd.emit([(_ui.EV_KEY, c, 0)])
                    except OSError:
                        pass
            if self._ptr is not None:
                for b in list(self._buttons_down):
                    try:
                        self._ptr.emit([(_ui.EV_KEY, b, 0)])
                    except OSError:
                        pass
                    self._last_release[b] = self._clock()
                self._buttons_down.clear()

    def _get_level3_safe(self) -> int:
        km = self._keymap
        return km.level3_code if km else _MOD_KEYS["altgr"]

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self.release_all()
            finally:
                self._closed = True
                for d in (self._ptr, self._kbd):
                    if d is not None:
                        try:
                            d.close()
                        except Exception:  # noqa: BLE001
                            pass
                self._ptr = self._kbd = None
                if self._rel is not None:
                    try:
                        self._rel.close()
                    except Exception:  # noqa: BLE001
                        pass
                    self._rel = None
                self._xw = None
                for attr in ("_xt", "_xq", "_xwc", "_locator"):
                    o = getattr(self, attr)
                    if o is not None and o is not False:
                        try:
                            o.close()
                        except Exception:  # noqa: BLE001
                            pass
                        setattr(self, attr, None)

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
