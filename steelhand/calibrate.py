"""Pointer calibration for the absolute uinput pointer (multi-monitor aware).

Why: the virtual absolute pointer reports 0..65535 on both axes and the compositor maps that
range onto *something* -- the bounding box of the whole output layout (wlroots, KWin, Mutter,
X11), a fixed output, or (cosmic-comp) THE OUTPUT THE POINTER IS CURRENTLY ON
(``seat.active_output()``; only relative motion across an edge changes that output).  Steel Hand
coordinates are normalized over the full-desktop screenshot image.  With one monitor all of these
agree; with several, or with mixed scale factors, they do not -- uncalibrated, a click on the real
COSMIC host (eDP-1 3200x2000 @1.75 + HDMI-A-1 1920x1080 @1) lands up to ~3100 screenshot px away.

Model (exact for every compositor that maps the device linearly):

* device d in [0,1]^2  --(affine map G, measured)-->  compositor logical coordinates L (the
  global space GDK monitor geometries live in).  ``model: "global"``: one G.  ``model:
  "active_output"``: one G per output (``per_output``), each measured while that output was the
  active one; reaching another output takes a short RELATIVE hop over the shared edge (a second
  uinput device, REL_X/REL_Y), after which the absolute device maps onto the new output;
* screenshot pixel P  --(per-monitor rectangle mapping, from the monitor geometries)-->  L.

So a target point s (normalized in the screenshot) becomes P -> monitor m -> L -> d = G^-1(L).  If
d falls outside the device range (or, active_output model, the monitor has no G), the monitor
cannot be reached and ``device_for`` raises ``Unreachable`` instead of moving to a wrong place.
Positioning never depends on the relative device's gain/acceleration: it only switches the
active output; the steelhand.input runtime checks with the compositor's own cursor position
(ext-image-copy-capture cursor session) that the pointer is where aimed before anything is pressed.

``python3 -m steelhand.calibrate`` opens one fullscreen GTK3 window per monitor, injects a grid of
pointer MOTIONS only (it never presses a button or a key), records which window received each
motion and where, solves G; for monitors the first grid did not reach it moves the pointer to the
shared edge and takes small relative steps across (also motions only, inside the calibration
windows), measures that output's G, records the relative gain (diagnostic), then VERIFIES by moving
through the runtime path (steelhand.input, incl. edge crossings) to points on every reachable
monitor and refuses to store if any landing is more than MAX_VERIFY_PX off.  It stores
$XDG_CONFIG_HOME/steel-hand/calibration.json (default ~/.config/steel-hand) keyed by a fingerprint
of the monitor layout.  Options: --dry-run (do not write), --timeout S, --points N (grid N x N),
--json (machine-readable result), --file PATH, --if-needed (skip when the current layout is already
calibrated), --auto (as run automatically: an unreachable monitor whose crossing was inconclusive
is an error, not stored, so it is retried), --no-verify.  Single flight across processes (lock in
$XDG_RUNTIME_DIR); does nothing while the kill switch is engaged.

Automatic: on a multi-monitor layout without a stored calibration, the first pointer action of the
server runs ``run_child()`` (``python -m steelhand.calibrate --json --if-needed --auto`` in its own
process group, killed with the group on timeout or kill switch); ``STEELHAND_AUTO_CALIBRATE=0``
disables that, pointer actions are then refused on such layouts (never the identity mapping).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import threading
import time

from . import env as _env  # noqa: E402

CONFIG_DIR = _env.config_dir()          # $XDG_CONFIG_HOME/steel-hand or ~/.config/steel-hand
CALIBRATION_FILE = os.path.join(CONFIG_DIR, "calibration.json")


def default_path() -> str:
    """calibration.json in the CURRENT config dir (XDG_CONFIG_HOME may be set after import)."""
    return os.path.join(_env.config_dir(), "calibration.json")
FORMAT_VERSION = 2        # 2: "model" + "per_output" (active-output mapping), verification
MAX_VERIFY_PX = 2.0       # refuse to store when a verification landing is further off (screenshot px)
EDGE_EPS = 0.002          # tolerance (device units) before calling a point unreachable
MAX_RESIDUAL_PX = 2.0     # refuse to store a calibration that does not fit this well


class CalibrationError(Exception):
    pass


class Unreachable(CalibrationError):
    pass


# ---------------------------------------------------------------- geometry --
def _rect(r) -> tuple[float, float, float, float]:
    if isinstance(r, dict):
        return (float(r.get("x", 0)), float(r.get("y", 0)),
                float(r.get("width", r.get("w", 0))), float(r.get("height", r.get("h", 0))))
    x, y, w, h = r
    return float(x), float(y), float(w), float(h)


def bbox(rects) -> tuple[float, float, float, float]:
    rs = [_rect(r) for r in rects]
    x0 = min(r[0] for r in rs)
    y0 = min(r[1] for r in rs)
    x1 = max(r[0] + r[2] for r in rs)
    y1 = max(r[1] + r[3] for r in rs)
    return x0, y0, x1 - x0, y1 - y0


def solve_affine(samples) -> tuple[list, float]:
    """Least squares L = M d + t from [((dx, dy), (Lx, Ly)), ...].

    -> ([[a, b, c], [d, e, f]], max residual in L units).  Needs >= 3
    non-collinear samples."""
    pts = [(float(d[0]), float(d[1]), float(L[0]), float(L[1])) for d, L in samples]
    if len(pts) < 3:
        raise CalibrationError(f"need at least 3 samples, got {len(pts)}")
    # normal equations: A^T A p = A^T b with rows [dx, dy, 1]
    s = [[0.0] * 3 for _ in range(3)]
    bx, by = [0.0] * 3, [0.0] * 3
    for dx, dy, lx, ly in pts:
        row = (dx, dy, 1.0)
        for i in range(3):
            for j in range(3):
                s[i][j] += row[i] * row[j]
            bx[i] += row[i] * lx
            by[i] += row[i] * ly
    px = _solve3(s, bx)
    py = _solve3(s, by)
    m = [px, py]
    res = 0.0
    for dx, dy, lx, ly in pts:
        ex = m[0][0] * dx + m[0][1] * dy + m[0][2] - lx
        ey = m[1][0] * dx + m[1][1] * dy + m[1][2] - ly
        res = max(res, math.hypot(ex, ey))
    return m, res


def _solve3(a, b):
    a = [row[:] + [b[i]] for i, row in enumerate(a)]
    n = 3
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(a[r][c]))
        if abs(a[p][c]) < 1e-12:
            raise CalibrationError("samples are degenerate (collinear); cannot solve the mapping")
        a[c], a[p] = a[p], a[c]
        for r in range(n):
            if r != c:
                f = a[r][c] / a[c][c]
                for k in range(c, n + 1):
                    a[r][k] -= f * a[c][k]
    return [a[i][n] / a[i][i] for i in range(n)]


def invert_affine(m) -> list:
    a, b, c = m[0]
    d, e, f = m[1]
    det = a * e - b * d
    if abs(det) < 1e-12:
        raise CalibrationError("device mapping is singular")
    ia, ib, id_, ie = e / det, -b / det, -d / det, a / det
    return [[ia, ib, -(ia * c + ib * f)], [id_, ie, -(id_ * c + ie * f)]]


def apply_affine(m, x, y) -> tuple[float, float]:
    return (m[0][0] * x + m[0][1] * y + m[0][2], m[1][0] * x + m[1][1] * y + m[1][2])


# ------------------------------------------------------------- fingerprint --
def fingerprint(monitors) -> str | None:
    """Stable id of a monitor layout (names, pixel geometries, scales)."""
    if not monitors:
        return None
    items = sorted((str(m.get("name", "")), round(float(m.get("x", 0))), round(float(m.get("y", 0))),
                    round(float(m.get("width", 0))), round(float(m.get("height", 0))),
                    round(float(m.get("scale", 1) or 1), 3)) for m in monitors)
    return hashlib.sha1(json.dumps(items).encode()).hexdigest()[:16]


def current_monitors() -> list[dict]:
    """Monitors in screenshot pixel space via steelhand.env (defensive)."""
    try:
        from . import env
        mons = env.monitors()
        return [dict(m) for m in mons] if mons else []
    except Exception:  # noqa: BLE001 - optional module owned elsewhere
        return []


# ------------------------------------------------------------ calibration --
def _in_range(dx: float, dy: float) -> bool:
    return -EDGE_EPS <= dx <= 1 + EDGE_EPS and -EDGE_EPS <= dy <= 1 + EDGE_EPS


def maps_differ(m1, m2, tol: float = 2.0) -> bool:
    """Do two device->logical affine maps disagree by more than tol logical px anywhere?"""
    for dx, dy in ((0, 0), (1, 0), (0, 1), (1, 1), (0.5, 0.5)):
        a, b = apply_affine(m1, dx, dy), apply_affine(m2, dx, dy)
        if math.hypot(a[0] - b[0], a[1] - b[1]) > tol:
            return True
    return False


def shared_edge(a, b, touch: float = 2.0):
    """Logical rects a, b (x, y, w, h) that touch along an edge (a gap/overlap of up to ``touch`` px
    is tolerated: COSMIC rounds fractional-scale widths, e.g. 1829 wide at x=0 next to x=1828).
    -> {"axis": "x"|"y" (the axis to move along to cross), "sign": +1|-1 (direction from a to b),
    "a_in": coordinate just inside a, "b_in": just inside b (both clear of the overlap),
    "lo", "hi": the shared interval on the other axis} or None."""
    ax, ay, aw, ah = _rect(a)
    bx, by, bw, bh = _rect(b)
    m = 3.0
    out = None
    # b to the right of a / to the left
    lo, hi = max(ay, by), min(ay + ah, by + bh)
    if hi - lo >= 8:
        if abs((ax + aw) - bx) <= touch:
            out = {"axis": "x", "sign": 1, "a_in": min(ax + aw, bx) - m, "b_in": max(ax + aw, bx) + m,
                   "lo": lo, "hi": hi}
        elif abs((bx + bw) - ax) <= touch:
            out = {"axis": "x", "sign": -1, "a_in": max(ax, bx + bw) + m, "b_in": min(ax, bx + bw) - m,
                   "lo": lo, "hi": hi}
    if out is None:
        lo, hi = max(ax, bx), min(ax + aw, bx + bw)
        if hi - lo >= 8:
            if abs((ay + ah) - by) <= touch:
                out = {"axis": "y", "sign": 1, "a_in": min(ay + ah, by) - m, "b_in": max(ay + ah, by) + m,
                       "lo": lo, "hi": hi}
            elif abs((by + bh) - ay) <= touch:
                out = {"axis": "y", "sign": -1, "a_in": max(ay, by + bh) + m, "b_in": min(ay, by + bh) - m,
                       "lo": lo, "hi": hi}
    return out


class Calibration:
    """Stored mapping; ``device_for(sx, sy)`` -> device-normalized (dx, dy).

    Two models:

    * ``global``: one affine map G (device -> compositor logical) whatever the pointer does --
      wlroots/KWin/Mutter/X11 map the absolute device onto the whole layout (or a fixed output);
    * ``active_output``: the compositor maps the absolute device onto the output the pointer is
      currently on (cosmic-comp: ``seat.active_output()``).  One map per output, measured while
      that output was active (``per_output``); reaching another output first needs a RELATIVE
      motion across the shared edge (that is what makes the compositor switch the active output),
      see ``hops()``.  ``device_for(..., active=name)`` then only accepts points on ``active``."""

    def __init__(self, data: dict):
        self.data = data
        try:
            self.m = [list(map(float, r)) for r in data["device_to_logical"]]
            self.inv = invert_affine(self.m)
            self.monitors = []
            for mon in data["monitors"]:
                self.monitors.append({"name": mon.get("name", ""),
                                      "logical": _rect(mon["logical"]),
                                      "pixel": _rect(mon["pixel"])})
            self.image = (float(data["image"][0]), float(data["image"][1]))
            self.fingerprint = data.get("fingerprint")
            self.model = data.get("model", "global")
            self.per_output: dict = {}
            for name, g in (data.get("per_output") or {}).items():
                gm = [list(map(float, r)) for r in g]
                self.per_output[str(name)] = (gm, invert_affine(gm))
        except (KeyError, TypeError, ValueError, IndexError) as e:
            raise CalibrationError(f"malformed calibration data: {e}") from None
        if not self.monitors or self.image[0] <= 0 or self.image[1] <= 0:
            raise CalibrationError("calibration has no monitors / image size")
        if self.model not in ("global", "active_output"):
            raise CalibrationError(f"unknown calibration model {self.model!r}")
        if self.model == "active_output" and not self.per_output:
            raise CalibrationError("active_output calibration without per-output maps")

    # -- geometry
    def monitor_at(self, px: float, py: float):
        best, bd = None, None
        for mon in self.monitors:
            x, y, w, h = mon["pixel"]
            dx = max(x - px, 0.0, px - (x + w))
            dy = max(y - py, 0.0, py - (y + h))
            d = math.hypot(dx, dy)
            if bd is None or d < bd:
                best, bd = mon, d
        return best, bd

    def monitor(self, name: str):
        for mon in self.monitors:
            if mon["name"] == name:
                return mon
        return None

    def logical_for(self, sx: float, sy: float) -> tuple[float, float, dict]:
        px, py = sx * self.image[0], sy * self.image[1]
        mon, dist = self.monitor_at(px, py)
        if dist is None or dist > 1.0:
            raise Unreachable(f"point ({sx:.4f}, {sy:.4f}) lies outside every monitor of the "
                              "calibrated layout (gap between monitors)")
        x, y, w, h = mon["pixel"]
        lx0, ly0, lw, lh = mon["logical"]
        fx = min(max((px - x) / w, 0.0), 1.0) if w else 0.0
        fy = min(max((py - y) / h, 0.0), 1.0) if h else 0.0
        # keep the very last pixel row/column on this monitor (not the neighbour's first)
        lx = lx0 + min(fx * lw, lw - 0.02)
        ly = ly0 + min(fy * lh, lh - 0.02)
        return lx, ly, mon

    def target_monitor(self, sx: float, sy: float) -> str:
        return self.logical_for(sx, sy)[2]["name"]

    def norm_from_logical(self, lx: float, ly: float, name: str | None = None) -> tuple[float, float] | None:
        """Global logical point -> screenshot-normalized, through monitor ``name`` (else the
        monitor containing it)."""
        mon = self.monitor(name) if name else None
        if mon is None:
            for m in self.monitors:
                x, y, w, h = m["logical"]
                if x <= lx < x + w and y <= ly < y + h:
                    mon = m
                    break
        if mon is None:
            return None
        x, y, w, h = mon["logical"]
        px0, py0, pw, ph = mon["pixel"]
        fx = min(max((lx - x) / w, 0.0), 1.0) if w else 0.0
        fy = min(max((ly - y) / h, 0.0), 1.0) if h else 0.0
        return ((px0 + fx * pw) / self.image[0], (py0 + fy * ph) / self.image[1])

    # -- mapping
    def _check(self, sx, sy, dx, dy, mon, why_tail):
        if not _in_range(dx, dy):
            reach = self.reachable_monitors()
            raise Unreachable(
                f"point ({sx:.4f}, {sy:.4f}) is on monitor {mon['name'] or '?'} which the virtual "
                f"pointer cannot reach{why_tail}: the measured mapping covers "
                f"{', '.join(reach) or 'another area'} only. Moving there would hit the wrong "
                "place, so nothing was done. Map the device to the whole layout in the "
                "compositor settings (or use a single monitor), then re-run "
                "`python3 -m steelhand.calibrate`.")
        return min(max(dx, 0.0), 1.0), min(max(dy, 0.0), 1.0)

    def device_for(self, sx: float, sy: float, active: str | None = None) -> tuple[float, float]:
        lx, ly, mon = self.logical_for(sx, sy)
        if self.model == "active_output":
            if active is None:
                raise Unreachable("the compositor maps the virtual pointer onto the monitor the pointer "
                                  "is on, and that monitor is unknown")
            g = self.per_output.get(active)
            if self.per_output.get(mon["name"]) is None:      # no map for the target's monitor
                return self._check(sx, sy, 9.0, 9.0, mon, "")
            if g is None:
                raise Unreachable(f"the pointer is on monitor {active}, which was not calibrated")
            if mon["name"] != active:
                raise Unreachable(f"point ({sx:.4f}, {sy:.4f}) is on monitor {mon['name']}, not on the "
                                  f"active monitor {active}")
            dx, dy = apply_affine(g[1], lx, ly)
            return self._check(sx, sy, dx, dy, mon, " from that monitor")
        dx, dy = apply_affine(self.inv, lx, ly)
        return self._check(sx, sy, dx, dy, mon, "")

    def reachable_monitors(self) -> list[str]:
        out = []
        for mon in self.monitors:
            x, y, w, h = mon["logical"]
            if self.model == "active_output":
                g = self.per_output.get(mon["name"])
                if g is not None and _in_range(*apply_affine(g[1], x + w / 2, y + h / 2)):
                    out.append(mon["name"] or "?")
                continue
            cx, cy = apply_affine(self.inv, x + w / 2, y + h / 2)
            if _in_range(cx, cy):
                out.append(mon["name"] or "?")
        return out

    def hops(self, src: str, dst: str) -> list[dict] | None:
        """active_output model: the chain of edge crossings src -> ... -> dst (BFS over calibrated
        monitors that share an edge).  Each hop: shared_edge() + {"from", "to"}.  [] when src == dst,
        None when dst cannot be reached."""
        if src == dst:
            return []
        names = [m["name"] for m in self.monitors if m["name"] in self.per_output]
        if src not in names or dst not in names:
            return None
        prev = {src: None}
        queue = [src]
        while queue:
            cur = queue.pop(0)
            if cur == dst:
                break
            for nb in names:
                if nb in prev:
                    continue
                if shared_edge(self.monitor(cur)["logical"], self.monitor(nb)["logical"]):
                    prev[nb] = cur
                    queue.append(nb)
        if dst not in prev:
            return None
        chain = [dst]
        while prev[chain[-1]] is not None:
            chain.append(prev[chain[-1]])
        chain.reverse()
        out = []
        for a, b in zip(chain, chain[1:]):
            e = shared_edge(self.monitor(a)["logical"], self.monitor(b)["logical"])
            out.append(dict(e, **{"from": a, "to": b}))
        return out

    def identity_error_px(self) -> float:
        """How far (screenshot px) the uncalibrated identity mapping would be off."""
        worst = 0.0
        for i in range(11):
            for j in range(11):
                sx, sy = i / 10, j / 10
                try:
                    act = self.target_monitor(sx, sy) if self.model == "active_output" else None
                    dx, dy = self.device_for(sx, sy, active=act)
                except Unreachable:
                    continue
                worst = max(worst, math.hypot((dx - sx) * self.image[0], (dy - sy) * self.image[1]))
        return worst


def hop_anchor(hop: dict, along: float) -> tuple[tuple[float, float], tuple[float, float]]:
    """Logical points A (just inside the hop's source) and B (just inside its target) at
    coordinate ``along`` (clamped into the shared interval, away from its ends)."""
    lo, hi = hop["lo"], hop["hi"]
    margin = min(max(10.0, 0.1 * (hi - lo)), (hi - lo) / 2)
    t = min(max(along, lo + margin), hi - margin)
    if hop["axis"] == "x":
        return (hop["a_in"], t), (hop["b_in"], t)
    return (t, hop["a_in"]), (t, hop["b_in"])


def solve(samples: list[dict], monitors: list[dict], reject_outliers: bool = False) -> dict:
    """samples: [{"d": (dx, dy), "monitor": index, "local": (x, y)}] (window-local
    logical coords); monitors: [{"name", "logical": rect, "pixel": rect}].

    ``reject_outliers``: drop (at most a quarter of) samples that are off by more
    than MAX_RESIDUAL_PX -- e.g. a motion of the user's own mouse that landed
    in the measurement window -- after first dropping every sample that sits on the very edge
    pixel of its window (a clamped pointer, see below).  -> calibration data dict (without
    metadata)."""
    if not monitors:
        raise CalibrationError("no monitors")
    pts, edge = [], []
    for s in samples:
        mon = monitors[s["monitor"]]
        lx0, ly0, w, h = _rect(mon["logical"])
        p = (s["monitor"], s["d"], (lx0 + s["local"][0], ly0 + s["local"][1]))
        x, y = s["local"]
        # on the very first/last pixel of its window: a pointer the compositor clamped because the
        # aimed point lies in a gap of the layout (e.g. right of a smaller monitor stacked above a
        # wider row), not where the device mapping puts it -- seen on KWin 6.8 with a 4x4 grid
        (edge if x < 0.5 or y < 0.5 or x > w - 1.5 or y > h - 1.5 else pts).append(p)
    if edge and reject_outliers and len(pts) >= 6:
        rejected = [{"d": d, "logical": L, "clamped": True} for _i, d, L in edge]
    else:
        pts, rejected = pts + edge, []
    budget = len(rejected) + len(pts) // 4      # stray events beyond the clamped samples
    while True:
        m, res = solve_affine([(d, L) for _i, d, L in pts])
        if not reject_outliers or res <= MAX_RESIDUAL_PX * 0.5 or \
                len(rejected) >= budget or len(pts) <= 6:
            break
        worst = max(pts, key=lambda p: math.dist(apply_affine(m, *p[1]), p[2]))
        pts.remove(worst)
        rejected.append({"d": worst[1], "logical": worst[2]})
    per = {}
    for i, d, L in pts:
        per.setdefault(i, []).append((d, L))
    out_mons = []
    for i, mon in enumerate(monitors):
        lr, pr = _rect(mon["logical"]), _rect(mon["pixel"])
        r = 0.0
        for d, L in per.get(i, []):
            ex, ey = apply_affine(m, *d)
            # residual in screenshot pixels of that monitor
            r = max(r, math.hypot((ex - L[0]) * pr[2] / lr[2], (ey - L[1]) * pr[3] / lr[3]))
        out_mons.append({"name": mon.get("name", ""), "logical": list(lr), "pixel": list(pr),
                         "scale": mon.get("scale"), "samples": len(per.get(i, [])),
                         "residual_px": round(r, 3)})
    img = bbox([m_["pixel"] for m_ in monitors])
    if img[0] or img[1]:
        # screenshot pixel space starts at the layout's top-left corner
        for om in out_mons:
            om["pixel"][0] -= img[0]
            om["pixel"][1] -= img[1]
    data = {"version": FORMAT_VERSION, "device_to_logical": m,
            "monitors": out_mons, "image": [img[2], img[3]],
            "samples": len(pts), "rejected_outliers": rejected,
            "max_residual_px": round(max(o["residual_px"] for o in out_mons), 3)}
    return data


# ------------------------------------------------------------------ store --
def load(path: str = CALIBRATION_FILE) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def save(data: dict, path: str = CALIBRATION_FILE) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def same_layout(entry_mons, mons, tol_px: float = 2.0, tol_scale: float = 0.01) -> bool:
    """A stored entry's monitors describe the same physical layout as ``mons`` (env.monitors() form):
    the same connector names, every pixel rect within ``tol_px`` and every scale within ``tol_scale``.
    The tools behind env.monitors() (cosmic-randr / wlr-randr / xdg-output ...) can round a mixed-scale
    layout 1 px apart; that must not look like another layout (and trigger a recalibration)."""
    try:
        a = {str(m["name"]): m for m in entry_mons or ()}
        b = {str(m["name"]): m for m in mons or ()}
        if not b or len(a) != len(entry_mons) or len(b) != len(mons) or set(a) != set(b):
            return False
        for n, e in a.items():
            m = b[n]
            cur = (float(m["x"]), float(m["y"]), float(m["width"]), float(m["height"]))
            if any(abs(p - c) > tol_px for p, c in zip(_rect(e["pixel"]), cur)):
                return False
            if abs(float(e.get("scale") or 1) - float(m.get("scale") or 1)) > tol_scale:
                return False
        return True
    except (KeyError, TypeError, ValueError, CalibrationError):
        return False


def entry_for(store: dict | None, fp: str | None, backend: str = "uinput", monitors=None) -> dict | None:
    """Pick the stored calibration matching the layout fingerprint and backend (else, with ``monitors``,
    one whose monitors are the same layout within rounding: same_layout).

    Multi-monitor entries written before format 2 are ignored: they hold one map measured while
    the pointer happened to be on one monitor, which is wrong on compositors that map the device
    onto the monitor the pointer is on (COSMIC).  Single-monitor entries of any version stay valid."""
    if not store or not fp:
        return None
    usable = [e for e in store.get("layouts", []) if e.get("backend", "uinput") == backend
              and not (len(e.get("monitors") or []) > 1 and int(e.get("version", 1) or 1) < 2)]
    for e in usable:
        if e.get("fingerprint") == fp:
            return e
    if monitors:
        for e in reversed(usable):                       # newest first
            if same_layout(e.get("monitors"), monitors):
                return e
    return None


def merge(store: dict | None, entry: dict, keep: int = 8) -> dict:
    store = dict(store or {})
    lays = [e for e in store.get("layouts", [])
            if not (e.get("fingerprint") == entry.get("fingerprint")
                    and e.get("backend", "uinput") == entry.get("backend", "uinput"))]
    lays.append(entry)
    store["version"] = FORMAT_VERSION
    store["layouts"] = lays[-keep:]
    return store


_NOSIG = object()


class Resolver:
    """Runtime lookup with caching (file mtime + layout fingerprint re-checked every ``ttl`` s, so
    a monitor plugged in or out while the server runs is noticed within ``ttl``).

    ``signal_fn()`` (optional, cheap, never raising): a hot-plug signal (e.g. DRM connector states);
    when it changes the layout is re-read at once, and while it is available a single-monitor layout is
    re-read only every ``single_ttl`` s.  ``monitors_fn`` runs in a helper thread and a lookup waits at
    most ``budget`` s for it -- ``first_budget`` s while no layout has been read yet in this process
    (the first read must not be cut short: a slow monitor tool would otherwise make every first
    pointer action of a process fail).  A re-read slower than that keeps the last good layout when
    the hot-plug signal has not changed since it was read; otherwise (or with no layout read yet) the
    layout is unknown for that lookup and the late answer is used by the next one.  A failing query
    is retried with a growing interval (up to 20 s; a signal change at once)."""

    def __init__(self, path: str | None = None, ttl: float = 2.0, monitors_fn=None,
                 backend: str = "uinput", signal_fn=None, single_ttl: float | None = None,
                 budget: float = 10.0, first_budget: float | None = None):
        self.path, self.ttl, self.backend = path or default_path(), ttl, backend
        self.single_ttl = ttl if single_ttl is None else single_ttl
        self.budget = budget
        self.first_budget = budget if first_budget is None else max(budget, first_budget)
        self._first_waited = False    # a first_budget wait has run out once (then: budget only)
        self._good_sig = _NOSIG       # hot-plug signal when _last_mons was read
        self._monitors_fn = monitors_fn or current_monitors
        self._signal_fn = signal_fn
        self._sig = _NOSIG
        self._pending = None          # (thread, box) of a monitor query that has not answered yet
        self._fails = 0               # consecutive failed/unanswered queries
        self._mtime = None
        self._store = None
        self._fp = None
        self._fp_at = -1e18
        self._mons: list = []
        self._last_mons: list = []    # last layout that could be read
        self._cal: Calibration | None = None
        self._why = ""
        self._lock = threading.Lock()
        self._clock = time.monotonic      # injectable (tests)

    def invalidate(self) -> None:
        with self._lock:
            self._mtime, self._fp_at = None, -1e18

    def get(self) -> Calibration | None:
        with self._lock:
            return self._get()

    def _due(self, now: float) -> bool:
        sig = _NOSIG
        if self._signal_fn is not None:
            try:
                sig = self._signal_fn()
            except Exception:  # noqa: BLE001
                sig = None
        if sig != self._sig:
            self._sig = sig
            return True
        ttl = self.ttl
        if self._fp is None and self._fails:
            ttl = min(20.0, max(ttl, 0.5) * 2 ** min(self._fails - 1, 6)) if ttl > 0 else 0
        elif sig is not None and sig is not _NOSIG and len(self._mons) == 1:
            ttl = max(ttl, self.single_ttl)
        return now - self._fp_at > ttl

    def _query(self):
        """monitors_fn() bounded by ``budget``: -> list, or None while it has not answered."""
        if self._pending is None:
            box: dict = {}

            def run():
                try:
                    box["r"] = list(self._monitors_fn() or [])
                except Exception:  # noqa: BLE001
                    box["r"] = []
            t = threading.Thread(target=run, name="steelhand-monitors", daemon=True)
            self._pending = (t, box)
            t.start()
            first = not self._last_mons and not self._first_waited
            t.join(self.first_budget if first else self.budget)
            if first and "r" not in box:
                self._first_waited = True
        t, box = self._pending
        if "r" not in box:
            return None
        self._pending = None
        return box["r"]

    def _get(self) -> Calibration | None:
        now = self._clock()
        try:
            mt = os.stat(self.path).st_mtime_ns
        except OSError:
            mt = None
        changed = mt != self._mtime
        if changed:
            self._store, self._mtime = (load(self.path) if mt is not None else None), mt
        if changed or self._pending is not None or self._due(now):
            mons = self._query()
            if (mons is None and self._fp is not None and self._last_mons
                    and self._sig is not _NOSIG and self._sig is not None
                    and self._sig == self._good_sig and not changed):
                # a slow re-read, nothing hot-plugged since the last good layout: keep using it
                # (the late answer is picked up by the next lookup)
                return self._cal
            self._mons = mons or []
            self._fp, self._fp_at = fingerprint(self._mons), self._clock()
            if self._mons:
                self._last_mons, self._fails, self._good_sig = list(self._mons), 0, self._sig
            else:
                self._fails += 1
            e = entry_for(self._store, self._fp, self.backend, self._mons)
            self._cal = None
            if mons is None:
                self._why = (f"monitor layout unknown (steelhand.env.monitors() has not answered within "
                             f"{self.budget:g} s): not applied")
            elif self._fp is None:
                self._why = "monitor layout unknown (steelhand.env.monitors() failed): not applied"
            elif e is None:
                if mt is None:
                    self._why = "no calibration file"
                else:
                    self._why = "no calibration for the current monitor layout"
            else:
                try:
                    self._cal = Calibration(e)
                    self._why = "calibrated"
                except CalibrationError as ex:
                    self._why = f"stored calibration unusable: {ex}"
        return self._cal

    def state(self) -> dict:
        """-> {"cal", "fingerprint", "monitors" (count), "names", "status"} for the current layout."""
        with self._lock:
            cal = self._get()
            return {"cal": cal, "fingerprint": self._fp, "monitors": len(self._mons),
                    "names": [str(m.get("name", "?")) for m in self._mons], "status": self._why,
                    "last_known_monitors": len(self._last_mons)}

    def info(self) -> dict:
        st = self.state()
        cal = st["cal"]
        d = {"file": self.path, "present": self._store is not None, "fingerprint": self._fp,
             "active": cal is not None, "status": self._why, "backend": self.backend,
             "stored_layouts": len((self._store or {}).get("layouts", [])),
             "layout_monitors": st["names"]}
        if cal is not None:
            d.update({"monitors": [{"name": m["name"], "pixel": m["pixel"], "logical": m["logical"]}
                                   for m in cal.monitors],
                      "model": cal.model,
                      "reachable": cal.reachable_monitors(),
                      "unreachable": [m["name"] for m in cal.monitors
                                      if m["name"] not in cal.reachable_monitors()],
                      "max_residual_px": cal.data.get("max_residual_px"),
                      "verify_max_error_px": (cal.data.get("verify") or {}).get("max_error_px"),
                      "identity_error_px": round(cal.identity_error_px(), 3),
                      "created": cal.data.get("created"),
                      "auto": bool(cal.data.get("auto"))})
            if len(cal.monitors) > 1:
                d["summary"] = (f"layout calibrated ({cal.model} mapping); reachable: "
                                f"{', '.join(d['reachable']) or 'none'}"
                                + (f"; NOT reachable (pointer actions there are refused): "
                                   f"{', '.join(d['unreachable'])}" if d["unreachable"] else ""))
            else:
                d["summary"] = "single monitor, calibrated"
        elif st["monitors"] > 1:
            d["summary"] = (f"{st['monitors']} monitors ({', '.join(st['names'])}) and NO calibration for "
                            "this layout: the first pointer action calibrates automatically (motions only, a "
                            "few seconds) unless STEELHAND_AUTO_CALIBRATE=0, in which case pointer actions are "
                            "refused until `python3 -m steelhand.calibrate` is run")
        elif st["monitors"] == 1:
            d["summary"] = "single monitor: no calibration needed (identity mapping)"
        elif st["last_known_monitors"] > 1:
            d["summary"] = (f"monitor layout unknown right now (last known: {st['last_known_monitors']} "
                            "monitors): pointer actions are refused until it can be read again")
        else:
            d["summary"] = ("monitor layout unknown: identity mapping, unless the compositor or the kernel "
                            "report several monitors (then pointer actions are refused)")
        return d


def calibration_info(path: str | None = None) -> dict:
    try:
        return Resolver(path).info()
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}


# ------------------------------------------------------- automatic (child) --
AUTO_TIMEOUT_S = 40.0      # whole child process, incl. start-up (fits the server's ~100 s call budget)


def auto_enabled() -> bool:
    return os.environ.get("STEELHAND_AUTO_CALIBRATE", "1").strip().lower() not in (
        "0", "false", "no", "off")


def popup_fallback(session: str, wanted: list, actual: list) -> list[int]:
    """Indices of calibration windows the window manager did not put on their monitor that are to be
    replaced by override-redirect windows -- X11 only (Wayland has no such windows), [] otherwise."""
    if session != "x11":
        return []
    return [k for k, w in enumerate(wanted)
            if k >= len(actual) or actual[k] is None or [round(v) for v in actual[k]] != [round(v) for v in w]]


VERIFY_MIN_S = 0.08       # verification: look at the motion events no earlier than this after a move,
VERIFY_QUIET_S = 0.06     # ... and only once no new event came for this long,
VERIFY_MAX_S = 0.8        # ... waiting at most this long


def settled_events(read, since_t: float, clock=time.monotonic, sleep=time.sleep,
                   min_s: float = VERIFY_MIN_S, quiet_s: float = VERIFY_QUIET_S,
                   max_s: float = VERIFY_MAX_S) -> list:
    """The events ``read(since_t)`` returns once their stream has gone quiet.

    The calibration windows' main loop can run behind the X server / compositor (seen on Plasma
    5.27 X11 right after monitors were added: the last event read 80 ms after a glide was one of
    its intermediate points, 291 px before the target), so a fixed delay may read a position the
    pointer has already left."""
    start = clock()
    n, changed = -1, start
    while True:
        evs = read(since_t)
        now = clock()
        if len(evs) != n:
            n, changed = len(evs), now
        if evs and now - start >= min_s and now - changed >= quiet_s:
            return evs
        if now - start >= max_s:
            return evs
        sleep(0.01)


COVERED_STALE_MS = 20.0   # last event this long before the move ended: the window stopped seeing it


def covered_landing(rec: dict) -> bool:
    """A verification miss that is really a window ABOVE ours at the aim: the calibration window's
    events stopped before the move ended (``last_event_ms`` < -COVERED_STALE_MS) while the pointer
    position the session itself reports (X server ``x_pointer_px`` / compositor ``locator_px``) is at
    the aim.  Seen on Plasma 5.27 X11: the KScreen "new display" OSD (989x219, centred on the primary
    monitor) appears a few seconds after a monitor is added and hid the verification point there."""
    e = rec.get("error_px")
    if e is not None and e <= MAX_VERIFY_PX:
        return False
    if (rec.get("last_event_ms") is None or rec["last_event_ms"] > -COVERED_STALE_MS
            or rec.get("landed_on") != rec.get("monitor")):
        return False
    real = rec.get("x_pointer_px") or rec.get("locator_px")
    aim = rec.get("aim_px")
    if not real or not aim:
        return False
    return math.hypot(real[0] - aim[0], real[1] - aim[1]) <= MAX_VERIFY_PX


def landing_error_px(k: int, idx: int, aim, got, pixel_rects) -> float | None:
    """Error (screenshot px) of a verification landing aimed at monitor ``k`` whose motion event came
    from the calibration window on monitor ``idx`` (``got`` already in screenshot px), or None for a
    landing on another monitor.  Monitors may overlap (Xfce turns a hot-plugged display into a
    clone at +0+0, e.g. 1920x1080 and 1608x1200 both at the origin): there the topmost of the
    calibration windows sees the motion, and a landing on a monitor that also contains the aim is
    the same place on screen, not a miss."""
    if idx != k:
        x, y, w, h = pixel_rects[idx]
        if not (x <= aim[0] < x + w and y <= aim[1] < y + h):
            return None
    return round(math.hypot(got[0] - aim[0], got[1] - aim[1]), 3)


def verify_retry_due(rec: dict) -> bool:
    """A verification landing that is to be measured once more before it counts as a miss: it was
    observed, on the wrong monitor or more than MAX_VERIFY_PX off, and the move itself did not fail.
    A wrong mapping misses again (and is refused); a one-off disturbance (a late or foreign
    motion) does not refuse a correct calibration."""
    if rec.get("unobserved") or rec.get("covered") or "error" in rec or "first_try" in rec:
        return False
    e = rec.get("error_px")
    return e is None or e > MAX_VERIFY_PX


RIVER_MAP_SETTLE_S = 0.15


def river_placer(globals_fn=None, which=None, runner=None):
    """river (river-classic 0.3) fullscreens every new window on the FOCUSED output, whatever output
    xdg_toplevel.set_fullscreen names.  -> a function name -> bool that focuses output ``name``
    with ``riverctl focus-output <name>`` (so the next calibration window opens there), or None when
    this is not river (no zriver_control_v1 global) or riverctl is missing.  Other compositors are
    never touched by this."""
    import shutil
    import subprocess
    if _env.session_type() != "wayland":
        return None
    globs = (globals_fn or _env.wayland_globals)() or []
    if "zriver_control_v1" not in globs:
        return None
    exe = (which or shutil.which)("riverctl")
    if not exe:
        return None

    def focus(name: str) -> bool:
        try:
            if runner is not None:
                return runner([exe, "focus-output", str(name)]) == 0
            return subprocess.run([exe, "focus-output", str(name)], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  timeout=3.0).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    return focus


def in_layout_hole(d, rects, margin: float = 2.0) -> bool:
    """Would device point d (normalized) land outside every monitor if the compositor maps the
    device onto the layout's bounding box?  Such probe motions may produce no event at all (niri
    26.04 ignores an absolute move off every output; wlroots / KWin clamp it onto the nearest one),
    so a missing event there says nothing about overlapping windows.  rects: logical (x, y, w, h)."""
    rects = [r for r in rects if r and r[2] > 0 and r[3] > 0]
    if not rects:
        return False
    x0 = min(r[0] for r in rects)
    y0 = min(r[1] for r in rects)
    x1 = max(r[0] + r[2] for r in rects)
    y1 = max(r[1] + r[3] for r in rects)
    gx, gy = x0 + d[0] * (x1 - x0), y0 + d[1] * (y1 - y0)
    return not any(r[0] - margin <= gx < r[0] + r[2] + margin and r[1] - margin <= gy < r[1] + r[3] + margin
                   for r in rects)


def run_child(path: str | None = None, timeout: float = AUTO_TIMEOUT_S, poll=None, points: int = 4,
              python: str | None = None) -> dict:
    """Run ``python -m steelhand.calibrate --json --if-needed --auto`` in its own process group (GTK
    gets a clean main loop there) and return its JSON result.  ``poll()`` is called every ~50 ms and
    may raise (kill switch): the child is then killed with its whole process group and the
    exception propagates.  A child still running after ``timeout`` seconds is killed too."""
    import signal
    import subprocess
    import tempfile
    path = path or default_path()
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ)
    env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["STEELHAND_CALIBRATE_CHILD"] = "1"
    inner = max(5.0, timeout - 8.0)
    argv = [python or sys.executable, "-m", "steelhand.calibrate", "--json", "--if-needed", "--auto",
            "--file", path, "--timeout", f"{inner:g}", "--points", str(points)]
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(argv, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                stderr=err, start_new_session=True, close_fds=True)
        timed_out = False
        try:
            end = time.monotonic() + timeout
            while proc.poll() is None:
                if poll is not None:
                    poll()
                if time.monotonic() > end:
                    timed_out = True
                    break
                time.sleep(0.05)
        finally:
            if proc.poll() is None:
                for sig, wait in ((signal.SIGTERM, 1.5), (signal.SIGKILL, 2.0)):
                    try:
                        os.killpg(proc.pid, sig)
                    except (ProcessLookupError, PermissionError):
                        pass
                    try:
                        proc.wait(wait)
                        break
                    except subprocess.TimeoutExpired:
                        continue
            else:
                try:                     # stray grandchildren, if any
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        if timed_out:
            return {"error": f"automatic calibration did not finish within {timeout:g} s (killed)",
                    "written": False}
        out.seek(0)
        err.seek(0)
        raw = out.read().decode("utf-8", "replace")
        tail = err.read().decode("utf-8", "replace")[-600:]
    try:
        res = json.loads(raw)
        if not isinstance(res, dict):
            raise ValueError("not an object")
    except ValueError:
        return {"error": f"calibration process exited with {proc.returncode} without a result: "
                         f"{(raw[-300:] + ' ' + tail).strip() or 'no output'}", "written": False}
    return res


def lock_path(path: str) -> str:
    """Single-flight lock file, one per user (a calibration takes over every monitor, so only one
    may run at a time whatever file it writes): $XDG_RUNTIME_DIR/steel-hand-calibrate.lock (tmpfs,
    ours) when usable; else beside the calibration file."""
    try:
        rd = _env.runtime_dir()
        if rd and os.path.isdir(rd) and os.stat(rd).st_uid == os.getuid():
            return os.path.join(rd, "steel-hand-calibrate.lock")
    except (OSError, AttributeError):
        pass
    return path + ".lock"


class _FileLock:
    """Inter-process single-flight lock (flock on a side file)."""

    def __init__(self, path: str):
        self.path, self.fd = path, None

    def acquire(self, timeout: float, should_stop=None) -> bool:
        import fcntl
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        end = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                if time.monotonic() > end or (should_stop is not None and should_stop()):
                    os.close(self.fd)
                    self.fd = None
                    return False
                time.sleep(0.1)

    def release(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            finally:
                self.fd = None


# ------------------------------------------------------------- GTK runner --
def gdk_target_areas(disp) -> tuple[list[dict], list[int]]:
    """GDK monitors as target areas: mirrored / cloned monitors (a logical rectangle within another's)
    count once, like steelhand.env.merge_mirrored.  -> (monitors, GDK monitor index of each)."""
    gmons: list[dict] = []
    gidx: list[int] = []
    for i in range(disp.get_n_monitors()):
        m = disp.get_monitor(i)
        g = m.get_geometry()
        gmons.append({"name": m.get_model() or f"monitor-{i}", "logical": [g.x, g.y, g.width, g.height],
                      "scale": m.get_scale_factor(), "primary": bool(m.is_primary()), "_gdk": i})
    from . import env
    as_px = [{"name": str(k), "x": gm["logical"][0], "y": gm["logical"][1], "width": gm["logical"][2],
              "height": gm["logical"][3], "primary": gm["primary"], "scale": gm["scale"]} for k, gm in enumerate(gmons)]
    keep = [int(a["name"]) for a in env.merge_mirrored(as_px, tol=0.5)]
    gidx = [gmons[k].pop("_gdk") for k in keep]
    return [gmons[k] for k in keep], gidx


def _pair_monitors(gdk_mons: list[dict], pix_mons: list[dict]) -> tuple[list[dict], str]:
    """Attach screenshot-pixel rectangles to GDK (logical) monitors."""
    if pix_mons and len(pix_mons) == len(gdk_mons):
        g = sorted(range(len(gdk_mons)), key=lambda i: (gdk_mons[i]["logical"][0],
                                                       gdk_mons[i]["logical"][1]))
        p = sorted(pix_mons, key=lambda m: (float(m["x"]), float(m["y"])))
        out = [dict(m) for m in gdk_mons]
        for gi_, pm in zip(g, p):
            out[gi_]["pixel"] = [float(pm["x"]), float(pm["y"]), float(pm["width"]),
                                 float(pm["height"])]
            out[gi_]["name"] = pm.get("name") or out[gi_]["name"]
            out[gi_]["scale"] = pm.get("scale", out[gi_].get("scale"))
        return out, "steelhand.env.monitors()"
    out = [dict(m, pixel=list(m["logical"])) for m in gdk_mons]
    return out, "GDK logical geometry (exact only when all monitors share one scale)"


def misplaced(wanted: list, actual: list) -> list[str]:
    """Calibration windows that are not on the monitor they were fullscreened on.

    wanted[i]: logical rect of monitor i (where window i was asked to go); actual[i]: logical rect
    of the monitor GDK reports window i on (None if unknown).  Samples are attributed to monitor i
    by window index, so a compositor that ignores the requested output (Wayfire 0.8 fullscreens
    every new window on its active output) would otherwise yield a silently WRONG mapping."""
    bad = []
    for i, (w, a) in enumerate(zip(wanted, actual)):
        if a is None:
            continue
        if [round(float(v)) for v in _rect(a)] != [round(float(v)) for v in _rect(w)]:
            bad.append(f"window {i + 1} (asked for the monitor at {[round(float(v)) for v in _rect(w)]}) "
                       f"is on the monitor at {[round(float(v)) for v in _rect(a)]}")
    return bad


REL_STEP_UNITS = 2         # relative units per crossing step
REL_STEP_S = 0.012         # between relative steps (~170 units/s: libinput's flat-gain speed band)
REL_MAX_STEPS = 40


def run(points: int = 5, timeout: float = 10.0, write: bool = True, path: str | None = None,
        log=print, if_needed: bool = False, auto: bool = False, verify: bool = True) -> dict:
    """Measure and (optionally) store the calibration.  Motions only (absolute moves and small
    relative steps inside the calibration windows); never a button or a key."""
    path = path or default_path()
    stop_file = _env.default_stop_file()

    def stopped() -> bool:
        return os.path.exists(stop_file) or os.environ.get("STEELHAND_DISABLED", "").strip().lower() in (
            "1", "true", "yes", "on")

    if stopped():
        raise CalibrationError("Steel Hand is stopped (kill switch engaged): nothing was done")
    lock = _FileLock(lock_path(path))
    if not lock.acquire(max(5.0, timeout), stopped):
        raise CalibrationError("another calibration is still running (lock %s held); try again" % lock.path)
    try:
        if if_needed:
            pix = current_monitors()
            fp = fingerprint(pix)
            e = entry_for(load(path), fp, monitors=pix)
            if e is not None:
                try:
                    c = Calibration(e)
                    return {"error": None, "written": False, "already": True, "fingerprint": fp,
                            "model": c.model, "reachable": c.reachable_monitors()}
                except CalibrationError:
                    pass
        return _run(points, timeout, write, path, stopped, auto, verify)
    finally:
        lock.release()


def _run(points, timeout, write, path, stopped, auto, verify) -> dict:
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk, GLib, Gtk

    from . import uinput as _ui
    from .input import InputController, InputError

    if not Gtk.init_check(sys.argv[:1])[0]:
        raise CalibrationError("cannot initialise GTK (no display?)")
    halt = threading.Event()      # set when the main loop gave up on a worker: it must stop moving
    ctl = InputController(backend="uinput", abort_check=lambda: stopped() or halt.is_set())
    ok, why = ctl.available()
    if not ok:
        raise CalibrationError(f"uinput is not available: {why}")
    disp = Gdk.Display.get_default()
    gmons, gidx = gdk_target_areas(disp)
    if not gmons:
        raise CalibrationError("GDK reports no monitors")
    pix = current_monitors()
    mons, pixel_source = _pair_monitors(gmons, pix)
    fp = fingerprint(pix) if pix else None

    lock = threading.Lock()
    events: list[tuple[float, int, float, float]] = []
    enters: list[tuple[float, int, float, float]] = []
    state = {"ready": set(), "error": None, "sets": [], "missing": [], "crossings": [], "gain": [],
             "verify": None, "holes": []}
    windows = []
    def make_window(i, popup=False):
        """One calibration window for target area i: fullscreened on its monitor, or (popup, X11
        only) an override-redirect window placed on the monitor's rectangle, for window managers
        that put every new window on the focused output (i3 4.25)."""
        if popup:
            w = Gtk.Window(type=Gtk.WindowType.POPUP)
        else:
            w = Gtk.Window(title=f"Steel Hand calibration {i + 1}/{len(gmons)}")
        w.set_decorated(False)
        area = Gtk.DrawingArea()
        area.add_events(Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.ENTER_NOTIFY_MASK)

        def on_motion(_w, e, idx=i):
            with lock:
                events.append((time.monotonic(), idx, e.x, e.y))
            return True

        def on_enter(_w, e, idx=i):
            # verification only: right after an edge crossing, a jump may reach the new window as
            # wl_pointer.enter at the final position with no motion event after it
            with lock:
                enters.append((time.monotonic(), idx, e.x, e.y))
            return False

        def on_draw(_w, cr):
            cr.set_source_rgb(0.10, 0.12, 0.16)
            cr.paint()
            return False

        def on_realize(wid):
            gw = wid.get_window()
            if gw is not None:
                gw.set_event_compression(False)     # every motion, not one per frame

        # motion only: the first crossing event reports the pointer's OLD position
        area.connect("motion-notify-event", on_motion)
        area.connect("enter-notify-event", on_enter)
        area.connect("draw", on_draw)
        area.connect("realize", on_realize)
        w.add(area)

        def on_state(win, ev, idx=i):
            if ev.new_window_state & Gdk.WindowState.FULLSCREEN:
                state["ready"].add(idx)
            return False

        if popup:
            lx, ly, lw, lh = gmons[i]["logical"]
            w.move(lx, ly)
            w.set_default_size(lw, lh)
            w.resize(lw, lh)

            def on_map(_w, _e, idx=i):
                state["ready"].add(idx)
                return False
            w.connect("map-event", on_map)
        else:
            w.connect("window-state-event", on_state)
            # (no present(): COSMIC moves an activated window to the active output)
            w.fullscreen_on_monitor(w.get_screen(), gidx[i])
        w.show_all()
        return w

    place = river_placer() if len(gmons) > 1 else None
    if place is not None:
        # river: one window at a time, each after focusing its output (it fullscreens a new window on
        # the focused output); wait until it is up before the next one
        placed = []
        for i in range(len(gmons)):
            placed.append(place(mons[i]["name"]))
            drawn = []
            win = make_window(i)
            win.get_child().connect_after("draw", lambda *_a, d=drawn: d.append(1) or False)
            windows.append(win)
            # until it has drawn (its first buffer is committed: river picks the output when the
            # view maps, which comes after the fullscreen configure, "ready"), and a moment more
            end = time.monotonic() + 2.0
            while time.monotonic() < end and not (drawn and i in state["ready"]):
                while Gtk.events_pending():
                    Gtk.main_iteration_do(False)
                time.sleep(0.01)
            end = time.monotonic() + RIVER_MAP_SETTLE_S
            while time.monotonic() < end:
                while Gtk.events_pending():
                    Gtk.main_iteration_do(False)
                time.sleep(0.01)
        state["placement"] = "river: focus-output before each window (%d/%d focused)" % (sum(placed), len(placed))
    else:
        for i in range(len(gmons)):
            windows.append(make_window(i))

    loop = GLib.MainLoop()
    t_start = time.monotonic()

    class _Stop(Exception):
        pass

    def check():
        if halt.is_set():
            raise _Stop("stopped: the calibration ran out of time")
        if stopped():
            raise _Stop("stopped by the kill switch")
        if time.monotonic() - t_start > timeout:
            raise _Stop("timed out")

    def since(t):
        with lock:
            return [e for e in events if e[0] >= t]

    def to_global(ev):
        _t, idx, x, y = ev
        lx0, ly0 = mons[idx]["logical"][0], mons[idx]["logical"][1]
        return idx, lx0 + x, ly0 + y

    def probe_grid():
        lo, hi = 0.06, 0.94
        grid = [lo + (hi - lo) * k / (points - 1) for k in range(points)] if points > 1 else [0.5]
        samples, missing = [], []
        for dy in grid:
            for dx in grid:
                check()
                evs = []
                attempt = 0
                for attempt in range(2):      # one retry for a lost event
                    t = time.monotonic()
                    ctl._move_device(dx + attempt * 1e-4, dy)
                    time.sleep(0.07)
                    evs = since(t)
                    if evs:
                        break
                if not evs:
                    if in_layout_hole((dx, dy), [m["logical"] for m in mons]):
                        state["holes"].append((dx, dy))     # (niri ignores moves off every output)
                    else:
                        missing.append((dx, dy))
                    continue
                _t, idx, x, y = evs[0]        # the event caused by OUR move
                samples.append({"d": (dx + attempt * 1e-4, dy), "monitor": idx, "local": (x, y)})
        return samples, missing

    def rel_step(ux, uy, units):
        ctl._rel_move(ux * units, uy * units)

    def measure_gain(hop, j):
        """Relative gain inside monitor j, moving away from the edge just crossed: per-event
        displacement / units for 1- and 2-unit steps (diagnostic; positioning never depends on it)."""
        ux = hop["sign"] if hop["axis"] == "x" else 0
        uy = hop["sign"] if hop["axis"] == "y" else 0
        out = {}
        for tag, units in (("u1", 1), ("u2", 2), ("u1_repeat", 1)):
            gains = []
            prev = None
            evs = since(time.monotonic() - 0.2)
            if evs and evs[-1][1] == j:
                prev = to_global(evs[-1])
            for _k in range(15):
                check()
                t = time.monotonic()
                rel_step(ux, uy, units)
                time.sleep(REL_STEP_S)
                evs = [e for e in since(t) if e[1] == j]
                if not evs:
                    continue
                cur = to_global(evs[-1])
                if prev is not None:
                    d = (cur[1] - prev[1]) if hop["axis"] == "x" else (cur[2] - prev[2])
                    gains.append(abs(d) / units)
                prev = cur
            if gains:
                mean = sum(gains) / len(gains)
                out[tag] = {"n": len(gains), "mean": round(mean, 4), "min": round(min(gains), 4),
                            "max": round(max(gains), 4),
                            "std": round((sum((g - mean) ** 2 for g in gains) / len(gains)) ** 0.5, 4)}
            else:
                out[tag] = {"n": 0}
        return out

    def cross(i, j, ginv):
        """Put the pointer on monitor j coming from monitor i (where the absolute device currently
        maps, inverse map ``ginv``): absolute move to just inside i at the shared edge, then small
        relative steps across.  -> info dict (info["ok"])."""
        hop = shared_edge(mons[i]["logical"], mons[j]["logical"])
        info = {"from": mons[i]["name"], "to": mons[j]["name"], "ok": False}
        if hop is None:
            info["why"] = "no shared edge"
            return info, None
        ux = hop["sign"] if hop["axis"] == "x" else 0
        uy = hop["sign"] if hop["axis"] == "y" else 0
        for frac in (0.5, 0.3, 0.7):
            check()
            A, _B = hop_anchor(hop, hop["lo"] + frac * (hop["hi"] - hop["lo"]))
            d = apply_affine(ginv, *A)
            if not _in_range(*d):
                info["why"] = "edge anchor not reachable with the current mapping"
                continue
            t = time.monotonic()
            ctl._move_device(*d)
            time.sleep(0.08)
            evs = since(t)
            if not evs or evs[-1][1] != i:
                info["why"] = "no motion event at the edge anchor in the source window"
                continue
            units = 0
            quiet = 0
            for k in range(REL_MAX_STEPS):
                check()
                t = time.monotonic()
                rel_step(ux, uy, REL_STEP_UNITS)
                units += REL_STEP_UNITS
                time.sleep(REL_STEP_S)
                evs = since(t)
                if any(e[1] == j for e in evs):
                    time.sleep(0.03)
                    info.update(ok=True, steps=k + 1, units=units, anchor=[round(v, 1) for v in A])
                    return info, hop
                quiet = 0 if evs else quiet + 1
                if quiet >= 3:        # the pointer left our windows: go back now
                    break
            # conclusive only if the pointer stayed observable in our source window throughout
            # (clamped at the layout edge): then the compositor really does not let it onto j
            info["conclusive"] = quiet < 3
            # walk back the way we came (a few units more: the first steps after a pause are
            # decelerated, so the same count back may stop short of the edge), then re-anchor
            for _k in range(units // REL_STEP_UNITS + 3):
                rel_step(-ux, -uy, REL_STEP_UNITS)
                time.sleep(REL_STEP_S)
            time.sleep(0.05)
            t = time.monotonic()
            ctl._move_device(*apply_affine(ginv, *A))
            time.sleep(0.08)
            evs = since(t)
            info.update(why=f"no motion event on {mons[j]['name']} after {units} relative units",
                        back_on_source=bool(evs and evs[-1][1] == i))
            if not info["back_on_source"]:
                raise _Stop("lost the pointer while trying to cross onto %s (it left the calibration "
                            "windows)" % mons[j]["name"])
            break
        return info, None

    trace = os.environ.get("STEELHAND_CALIBRATE_TRACE") == "1"

    def verify_landing(cal):
        """Drive the RUNTIME path (InputController.move with this calibration, incl. edge crossings
        and the landing check) to points on every reachable monitor; compare where the motion
        events say the pointer landed with the aim, in screenshot pixels."""
        ctl._cal_override = cal
        reach = [k for k, m in enumerate(mons) if m["name"] in cal.reachable_monitors()]
        aims = []
        for fx, fy in ((0.3, 0.4), (0.8, 0.75), (0.55, 0.2)):
            for k in reach:
                aims.append((k, fx, fy))
        def read_all(t):
            with lock:
                return sorted([e for e in events if e[0] >= t] + [e for e in enters if e[0] >= t])

        def one(rec, k, tx, ty, nx, ny):
            t = time.monotonic()
            try:
                ctl.move(nx, ny, instant=not rec["glide"])
            except InputError as e:
                rec["error"] = str(e)[:300]
                if ctl._trace:
                    rec["trace"] = ctl._trace
                return
            t_done = time.monotonic()
            if trace and ctl._trace:
                rec["trace"] = ctl._trace
            evs = settled_events(read_all, t)
            if not evs:
                # e.g. under Steel Hand's own indicator banner (a layer above our windows): the
                # runtime's landing check (compositor cursor position) passed, so it is not a miss
                rec["unobserved"] = True
                return
            rec["events"] = len(evs)
            rec["last_event_ms"] = round((evs[-1][0] - t_done) * 1000.0, 1)   # after move() returned
            idx, gx, gy = to_global(evs[-1])
            lx0, ly0, lw, lh = cal.monitors[idx]["logical"]
            qx = cal.monitors[idx]["pixel"]
            got = (qx[0] + (gx - lx0) / lw * qx[2], qx[1] + (gy - ly0) / lh * qx[3])
            rec["landed_on"] = mons[idx]["name"]
            rec["got_px"] = [round(got[0], 2), round(got[1], 2)]
            rec["error_px"] = landing_error_px(k, idx, (tx, ty), got, [m["pixel"] for m in cal.monitors])
            det = ctl._active_detail()
            if det is not None:
                rec["locator_px"] = [round(det[1][0] * cal.image[0], 1), round(det[1][1] * cal.image[1], 1)]
                rec["locator_error_px"] = round(math.hypot(det[1][0] * cal.image[0] - got[0],
                                                           det[1][1] * cal.image[1] - got[1]), 2)
            elif _env.session_type() == "x11":
                p = ctl._query_position(force=True)       # X server's pointer (XQueryPointer), diagnostic
                if p is not None:
                    rec["x_pointer_px"] = [round(p[0] * cal.image[0], 1), round(p[1] * cal.image[1], 1)]
            if covered_landing(rec):
                rec["covered"] = True            # another window above ours there; not a miss

        res = []
        for n, (k, fx, fy) in enumerate(aims):
            ctl._trace = [] if trace else None
            check()
            px0, py0, pw, ph = cal.monitors[k]["pixel"]
            tx, ty = px0 + fx * pw, py0 + fy * ph
            nx, ny = tx / cal.image[0], ty / cal.image[1]
            rec = {"monitor": mons[k]["name"], "aim_px": [round(tx, 2), round(ty, 2)],
                   "glide": (n // len(reach)) % 2 == 0}
            one(rec, k, tx, ty, nx, ny)
            if verify_retry_due(rec):
                first = {k2: rec.pop(k2) for k2 in ("landed_on", "got_px", "error_px", "events", "last_event_ms",
                                                    "x_pointer_px", "locator_px", "locator_error_px", "covered")
                         if k2 in rec}
                check()
                # step aside first (same monitor): a move onto the position the pointer already
                # has produces no motion event at all
                ax = tx + (-0.04 if fx > 0.5 else 0.04) * pw
                try:
                    ctl.move(ax / cal.image[0], ny, instant=True)
                except InputError:
                    pass
                time.sleep(0.05)
                one(rec, k, tx, ty, nx, ny)
                rec["first_try"] = first
                if rec.pop("unobserved", False):
                    rec.update(first)               # not seen again: the first landing counts
            res.append(rec)
        seen = [r for r in res if not r.get("unobserved") and not r.get("covered")]
        errs = [r.get("error_px") for r in seen]
        ok = (bool(seen) and all(e is not None for e in errs) and not any("error" in r for r in res)
              and {r["monitor"] for r in seen} == {mons[k]["name"] for k in reach})
        return {"points": res, "ok": ok and max(errs) <= MAX_VERIFY_PX,
                "max_error_px": max(errs) if ok else None,
                "unobserved": sum(1 for r in res if r.get("unobserved")),
                "covered": sum(1 for r in res if r.get("covered")),
                "locator_max_error_px": max([r["locator_error_px"] for r in res if "locator_error_px" in r],
                                            default=None)}

    def worker():
        try:
            end = t_start + min(4.0, timeout)
            while len(state["ready"]) < len(windows) and time.monotonic() < end:
                time.sleep(0.05)
            if len(state["ready"]) < len(windows):
                missing = sorted(set(range(len(windows))) - state["ready"])
                state["error"] = f"window(s) on monitor(s) {missing} never became fullscreen"
                return
            time.sleep(0.4)            # let the fullscreen configure settle
            # each window must really be on ITS monitor (GDK learns it from wl_surface.enter /
            # the X window position); ask on the GTK thread
            bad = []
            for attempt in range(3):
                done = threading.Event()
                actual: list = []

                def where():
                    try:
                        for w in windows:
                            m = disp.get_monitor_at_window(w.get_window()) if w.get_window() else None
                            g = m.get_geometry() if m is not None else None
                            actual.append([g.x, g.y, g.width, g.height] if g is not None else None)
                    finally:
                        done.set()
                    return False
                GLib.idle_add(where)
                done.wait(2.0)
                bad = misplaced([m["logical"] for m in gmons], actual) if len(gmons) > 1 else []
                if not bad or attempt == 2:
                    break
                # COSMIC sometimes fullscreens a new window on the ACTIVE output instead of the
                # requested one: ask again for the misplaced ones
                wrong = [k for k, (w_, a) in enumerate(zip(gmons, actual))
                         if a is not None and [round(v) for v in a] != [round(v) for v in w_["logical"]]]

                def refix(ks=wrong):
                    for k in ks:
                        windows[k].unfullscreen()
                        windows[k].fullscreen_on_monitor(windows[k].get_screen(), gidx[k])
                    return False
                GLib.idle_add(refix)
                time.sleep(1.0)
            state["placement_attempts"] = attempt + 1
            wrong = popup_fallback(_env.session_type(), [m["logical"] for m in gmons], actual) if bad else []
            if wrong:
                # i3-like WMs: every new window lands on the focused output whatever was asked; on
                # X11 an override-redirect window can be put on each monitor directly
                swapped = threading.Event()

                def to_popups(ks=wrong):
                    try:
                        for k in ks:
                            state["ready"].discard(k)
                            windows[k].destroy()
                            windows[k] = make_window(k, popup=True)
                    finally:
                        swapped.set()
                    return False
                GLib.idle_add(to_popups)
                swapped.wait(2.0)
                end = time.monotonic() + 2.0
                while len(state["ready"]) < len(windows) and time.monotonic() < end:
                    time.sleep(0.05)
                time.sleep(0.3)
                done = threading.Event()
                actual = []

                def where2():
                    try:
                        for w in windows:
                            m = disp.get_monitor_at_window(w.get_window()) if w.get_window() else None
                            g = m.get_geometry() if m is not None else None
                            actual.append([g.x, g.y, g.width, g.height] if g is not None else None)
                    finally:
                        done.set()
                    return False
                GLib.idle_add(where2)
                done.wait(2.0)
                bad = misplaced([m["logical"] for m in gmons], actual)
                state["placement"] = "override-redirect for %d window(s)" % len(wrong)
            if bad:
                state["error"] = ("the compositor did not put each calibration window on the monitor it "
                                  "was fullscreened on (" + "; ".join(bad) + "), so the measurement "
                                  "could not be attributed to monitors -- not stored")
                return
            ctl._pointer()             # one-time compositor pick-up wait
            if len(mons) > 1:
                ctl._rel_pointer()
            for wx, wy in ((0.5, 0.5), (0.52, 0.5)):   # warm-up: enter/focus settle
                ctl._move_device(wx, wy)
                time.sleep(0.08)
            samples, missing = probe_grid()
            state["missing"] += missing
            if len(samples) < 3:
                return
            d0 = solve(samples, mons, reject_outliers=True)
            state["sets"].append({"samples": samples, "data": d0, "via": None})
            cur = d0
            reached = set(_reachable_idx(d0["device_to_logical"], mons))
            tried = set()
            while len(mons) > 1:
                todo = [(i, j) for j in range(len(mons)) if j not in reached
                        for i in sorted(reached) if (i, j) not in tried
                        and shared_edge(mons[i]["logical"], mons[j]["logical"])]
                if not todo:
                    break
                i, j = todo[0]
                tried.add((i, j))
                info, hop = cross(i, j, invert_affine(cur["device_to_logical"]))
                state["crossings"].append(info)
                if not info["ok"]:
                    continue
                state["gain"].append(dict(measure_gain(hop, j), monitor=mons[j]["name"]))
                samples, missing = probe_grid()
                state["missing"] += missing
                if len(samples) < 3:
                    continue
                dj = solve(samples, mons, reject_outliers=True)
                state["sets"].append({"samples": samples, "data": dj, "via": info})
                if maps_differ(dj["device_to_logical"], cur["device_to_logical"]):
                    cur = dj
                    reached |= set(_reachable_idx(dj["device_to_logical"], mons))
                else:
                    info["mapping_changed"] = False
        except _Stop as e:
            state["error"] = str(e)
        except Exception as e:  # noqa: BLE001
            state["error"] = f"{type(e).__name__}: {e}"
        finally:
            GLib.idle_add(loop.quit)

    def build():
        """-> calibration data (not yet verified) from the measured sets, or raises."""
        sets = state["sets"]
        base = dict(sets[0]["data"])
        hits = [{s["monitor"] for s in st["samples"]} for st in sets]
        per_output = {}
        if len(sets) > 1:
            for st, h in zip(sets, hits):
                if len(h) != 1:
                    raise CalibrationError("the mapping changed after crossing to another monitor but does "
                                           "not follow the active monitor (probes landed on %s) -- not stored"
                                           % sorted(mons[k]["name"] for k in h))
                per_output[mons[next(iter(h))]["name"]] = st["data"]["device_to_logical"]
        if per_output:
            base["model"] = "active_output"
            base["per_output"] = per_output
            res = {}
            for st, h in zip(sets, hits):
                k = next(iter(h))
                res[k] = st["data"]["monitors"][k]
            for k, om in enumerate(base["monitors"]):
                if k in res:
                    om.update(samples=res[k]["samples"], residual_px=res[k]["residual_px"])
            base["max_residual_px"] = round(max(st["data"]["max_residual_px"] for st in sets), 3)
            base["samples"] = sum(st["data"]["samples"] for st in sets)
            base["rejected_outliers"] = [r for st in sets for r in st["data"]["rejected_outliers"]]
        else:
            base["model"] = "global"
        return base

    def stop_worker(t, wait: float = 6.0) -> bool:
        """Make a worker stop before its results are read or the windows destroyed: halt (check() and
        the controller's abort check raise in it), then wait for it.  -> True when it has stopped."""
        halt.set()
        t.join(wait)
        if t.is_alive():
            return False
        halt.clear()
        return True

    th = threading.Thread(target=worker, daemon=True)
    fired0 = {"v": False}

    def hard_stop0():
        fired0["v"] = True
        loop.quit()
        return False
    src0 = GLib.timeout_add(int((timeout + 2) * 1000), hard_stop0)   # hard stop, never hang
    th.start()
    verify_res = None
    data = None
    build_err = None
    try:
        loop.run()
        if not fired0["v"]:
            GLib.source_remove(src0)       # must not end the verification loop below
        if not stop_worker(th):
            state["error"] = state["error"] or ("the measurement did not stop in time after the hard "
                                                "stop -- not stored")
        if not state["error"] and state["sets"]:
            try:
                data = build()
            except CalibrationError as e:
                build_err = str(e)
        # verification needs the windows: run it while they are still up (own main loop again)
        if data is not None and verify and len(mons) > 1 and data["max_residual_px"] <= MAX_RESIDUAL_PX:
            data.update({"fingerprint": fp, "backend": "uinput"})
            box: dict = {}

            def vworker():
                try:
                    box["v"] = verify_landing(Calibration(data))
                except _Stop as e:
                    box["err"] = str(e)
                except Exception as e:  # noqa: BLE001
                    box["err"] = f"{type(e).__name__}: {e}"
                finally:
                    GLib.idle_add(loop.quit)
            th2 = threading.Thread(target=vworker, daemon=True)
            fired = {"v": False}

            def hard_stop():
                fired["v"] = True
                loop.quit()
                return False
            src = GLib.timeout_add(int(max(3.0, timeout - (time.monotonic() - t_start) + 3) * 1000), hard_stop)
            th2.start()
            loop.run()
            if not fired["v"]:
                GLib.source_remove(src)
            if not stop_worker(th2):
                box.pop("v", None)         # still moving: its (partial) result is not used
            verify_res = box.get("v") or {"ok": False, "error": box.get("err") or "verification did not finish"}
    finally:
        for w in windows:
            w.destroy()
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        try:
            ctl.close()
        except InputError:
            pass

    unreached = []
    if data is not None:
        try:
            reach_now = set(Calibration(dict(data, fingerprint=fp)).reachable_monitors())
            unreached = [m["name"] for m in mons if m["name"] not in reach_now]
        except CalibrationError:
            pass
    inconclusive = [n for n in unreached
                    if not any(c.get("to") == n and c.get("conclusive") for c in state["crossings"])]
    result = {"monitors": mons, "pixel_source": pixel_source, "fingerprint": fp,
              "samples": sum(len(st["samples"]) for st in state["sets"]), "missing": state["missing"],
              "hole_misses": len(state["holes"]), "placement": state.get("placement"),
              "crossings": state["crossings"], "relative_gain": state["gain"],
              "error": state["error"] or build_err, "written": False}
    changed = layout_changed(fp, mons)
    if changed:
        # e.g. started while a monitor was still being added: the X screen grew under the probes
        # (Plasma 5.27: 8 of 16 probes "missing"); say so, so that it is retried on the new layout
        result["error"] = LAYOUT_CHANGED + f" ({changed}) -- not stored" + (
            f"; the measurement also said: {result['error']}" if result["error"] else "")
        result["layout_changed"] = True
        return result
    if result["error"]:
        return result
    if not state["sets"]:
        result["error"] = "no probe motion produced an event in the calibration windows -- not stored"
        return result
    got = {s["monitor"] for st in state["sets"] for s in st["samples"]}
    result["monitors_without_events"] = [mons[i]["name"] for i in range(len(mons)) if i not in got]
    total = result["samples"] + len(state["missing"])
    if result["samples"] < 3 or len(state["missing"]) > total // 4:
        result["error"] = (f"{len(state['missing'])} of {total} probe motions produced no event "
                           "in the calibration windows (another window above them, or the "
                           "compositor ignores the device?) -- not stored; close overlapping "
                           "windows and retry")
        return result
    data.update({"fingerprint": fp, "backend": "uinput", "pixel_source": pixel_source,
                 "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                 "missing_points": len(state["missing"]), "auto": bool(auto),
                 "crossings": state["crossings"], "relative_gain": state["gain"]})
    if verify_res is not None:
        data["verify"] = verify_res
    cal = Calibration(data)
    result.update({"model": data["model"], "device_to_logical": data["device_to_logical"],
                   "per_output": data.get("per_output"),
                   "rejected_outliers": data["rejected_outliers"],
                   "max_residual_px": data["max_residual_px"],
                   "identity_error_px": round(cal.identity_error_px(), 3),
                   "reachable": cal.reachable_monitors(), "verify": verify_res})
    data["unreachable"] = unreached
    result["unreachable"] = unreached
    if auto and inconclusive:
        result["error"] = (f"could not get the pointer onto monitor(s) {', '.join(inconclusive)} inside the "
                           "calibration windows (it left them: another window above them, or the monitor is "
                           "not part of this input layout) -- not stored, so this is retried later")
        return result
    if data["max_residual_px"] > MAX_RESIDUAL_PX:
        result["error"] = (f"mapping does not fit an affine model (residual "
                           f"{data['max_residual_px']} px > {MAX_RESIDUAL_PX}); not stored")
        return result
    if verify_res is not None and not verify_res.get("ok"):
        result["error"] = ("verification failed: moving through the runtime path did not land within "
                           f"{MAX_VERIFY_PX} px on every reachable monitor -- not stored "
                           f"({json.dumps(verify_res, default=str)[:600]})")
        return result
    if fp is None:
        result["error"] = ("monitor layout fingerprint unavailable (steelhand.env.monitors() "
                           "failed); the calibration could never be matched at runtime -- not stored")
        return result
    if write:
        save(merge(load(path), data), path)
        result["written"] = path
    return result


LAYOUT_CHANGED = "the monitor layout changed during the calibration"


def layout_changed(fp, mons, monitors_fn=None) -> str | None:
    """Description of how the layout differs now from the one measured (fingerprint ``fp`` of
    ``current_monitors()`` at the start, ``mons`` the target areas with their pixel rects), or None."""
    now = (monitors_fn or current_monitors)()
    if fp is None or fp == fingerprint(now):
        return None
    if same_layout(mons, now):
        return None
    return "%d monitor(s) at the start, now %d: %s" % (
        len(mons), len(now), ", ".join("%s %sx%s+%s+%s" % (m.get("name"), m.get("width"), m.get("height"),
                                                          m.get("x"), m.get("y")) for m in now))


def _reachable_idx(m, mons) -> list[int]:
    inv = invert_affine(m)
    out = []
    for k, mon in enumerate(mons):
        x, y, w, h = _rect(mon["logical"])
        if _in_range(*apply_affine(inv, x + w / 2, y + h / 2)):
            out.append(k)
    return out


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "-h" in argv or "--help" in argv:
        print(__doc__)
        return 0
    dry = "--dry-run" in argv
    as_json = "--json" in argv

    def opt(name, conv, default):
        if name in argv:
            try:
                return conv(argv[argv.index(name) + 1])
            except (IndexError, ValueError):
                raise SystemExit(f"{name} needs a value")
        return default
    timeout = opt("--timeout", float, 10.0)
    points = opt("--points", int, 5)
    path = opt("--file", str, None)
    try:
        res = run(points=max(2, min(9, points)), timeout=timeout, write=not dry, path=path,
                  if_needed="--if-needed" in argv, auto="--auto" in argv,
                  verify="--no-verify" not in argv)
    except CalibrationError as e:
        res = {"error": str(e), "written": False}
    if as_json:
        print(json.dumps(res, indent=1, default=str))
    else:
        if res.get("error"):
            print(f"calibration FAILED: {res['error']}")
        elif res.get("already"):
            print(f"already calibrated for this layout ({res.get('model')}); reachable: {res.get('reachable')}")
        else:
            v = res.get("verify") or {}
            print(f"model: {res.get('model')}; samples: {res['samples']} (missing {len(res['missing'])}), "
                  f"max residual {res['max_residual_px']} px, identity would be off by "
                  f"{res['identity_error_px']} px, reachable monitors: {res['reachable']}"
                  + (f", verified landing error <= {v.get('max_error_px')} px" if v else ""))
            print(f"written: {res['written'] or 'no (dry run)'}")
    return 1 if res.get("error") else 0


if __name__ == "__main__":
    # `python3 -m steelhand.calibrate` runs this file as __main__, a second copy of the module:
    # steelhand.input catches steelhand.calibrate.Unreachable, which a Calibration made here would
    # not raise (seen: the automatic calibration's verification failed on every layout with a gap
    # between monitors).  Run the canonical module's main instead.
    from steelhand import calibrate as _canonical
    sys.exit(_canonical.main())
