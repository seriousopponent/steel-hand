# Steel Hand

![Claude building a small expense table and a pie chart in LibreOffice Calc on a Linux desktop, with the Steel Hand indicator and Stop button at the top of the screen](docs/demo.gif)

Steel Hand is a computer-use MCP server (stdio) for Linux. It lets an AI client see and control
your real desktop: screenshots, mouse, keyboard, clipboard, windows and application launching.
While it acts, an on-screen indicator tells you so and gives you a Stop button.

Supported clients: Claude Code (CLI), Claude Desktop, and the Codex CLI / ChatGPT desktop app.

There are no pip dependencies: Python 3 standard library plus the system PyGObject and pycairo
(`python3-gi`, `python3-cairo`). Supported CPU architectures: x86_64 and aarch64.

[Turkce README](README.tr.md)

## Contents

1. [How it works](#how-it-works)
2. [What you see while the AI acts](#what-you-see-while-the-ai-acts)
3. [Supported environments](#supported-environments)
4. [Requirements](#requirements)
5. [Install / uninstall](#install)
6. [Tools](#tools)
7. [Configuration](#configuration-environment-variables)
8. [Multi-monitor calibration](#multi-monitor-calibration)
9. [Safety](#safety)
10. [Troubleshooting](#troubleshooting)
11. [Limitations](#limitations)
12. [Development](#development)

## How it works

- Input backends:
  - `uinput` (default whenever `/dev/uinput` is writable): virtual pointer and keyboard devices
    created through the kernel (raw ioctls, no libraries). The pointer is an absolute device, so
    this works on Wayland and X11 alike, and the compositor treats the events like real hardware.
  - `xtest` (fallback on X11 sessions only, when `/dev/uinput` is not accessible): X11 XTEST via
    libX11/libXtst (ctypes). Exact root-window coordinates, whole wheel notches only. It is never
    chosen on Wayland, where XTEST would reach only XWayland clients.
  - `STEELHAND_INPUT_BACKEND=uinput|xtest` forces one. The selftest prints which one is active.
- Typing is layout-aware: the keyboard layout is compiled with libxkbcommon (via ctypes) and each
  character is mapped to the key presses that produce it on your layout, including dead-key
  compose sequences. Characters the layout cannot produce are pasted through the clipboard (see
  [Keyboard layouts](#keyboard-layouts-and-typing)).
- Pointer: it glides smoothly to its target (about 0.12 s for short hops up to about 0.45 s across
  the screen) starting from where the real cursor currently is, so a mouse you moved yourself is
  not teleported back. Separate click actions are kept at least 550 ms apart so they never merge
  into a double click.
- Screenshots: a chain of backends is tried per session type and desktop, and the first one that
  works is remembered: the XDG desktop portal, `gnome-screenshot`, GNOME Shell D-Bus, `spectacle`,
  `grim`, `cosmic-screenshot`, native X11 capture through libX11 (ctypes), and the X11 tools
  `import`, `scrot`, `maim`, `xfce4-screenshooter`. X11-only tools are never used in a Wayland
  session, and on Wayland a desktop's own tool is used only on that desktop (`gnome-screenshot`
  on GNOME with gnome-shell running, `spectacle` on KDE, `cosmic-screenshot` on COSMIC). Every
  backend has a short timeout and the whole chain a shared budget, so a capture that cannot
  succeed fails within seconds; the error names each backend tried and why it failed. Images are downscaled so the longest edge is at most 1568 px (configurable) and
  returned as JPEG; the model's coordinates are pixels of that image and are mapped back to the
  full screen. Before each capture the on-screen indicator hides itself, so the model never sees it.
- The window list and `focus_window` talk to the desktop directly (Wayland protocols over the raw
  socket, libX11 on X11). The clipboard tries, per session type: Wayland data-control over the raw
  socket, `wl-copy`/`wl-paste`, and (GNOME/KDE only) an XWayland selection; on X11 native Xlib,
  then `xclip`/`xsel`. Applications are launched through GLib (the same launcher as `gio launch`);
  the result says whether the new process is still running, exited at once, or (D-Bus activation)
  was only requested.
- Every action goes through a kill-switch check and is written to a local action log.

### Keyboard layouts and typing

The keymap is found in this order: on Wayland, the compositor's own keymap received over the raw
socket; on X11, the X server's keymap (libxkbcommon-x11, else `xkbcomp`, else `setxkbmap`);
otherwise the desktop configuration (COSMIC `xkb_config`, GNOME gsettings, KDE `kxkbrc`,
sway/Hyprland IPC, `localectl`, `/etc/default/keyboard`, `XKB_DEFAULT_*`), finally `us`.
`STEELHAND_KEYMAP_SOURCE=wayland|x11|config` forces the source.

With several layouts configured, the active one is used when it can be determined (X11 XKB state,
sway/Hyprland IPC, KDE D-Bus, GNOME input sources). When it cannot, only characters that come out
identically in every layout are typed directly and the rest go through the clipboard, never a
guess. `STEELHAND_XKB_GROUP=<index>` forces the layout index.

Key names for the `key` action:

- Combos are written `ctrl+shift+t`; several combos are separated by spaces (`ctrl+a ctrl+c`).
  Spaces around `+` are tolerated (`ctrl + a` is the same as `ctrl+a`).
- The plus key itself is written `plus`.
- A single uppercase letter such as `A` means `shift+a`.
- Modifiers: `ctrl`, `shift`, `alt`, `super` (also `win`, `cmd`, `meta`), `altgr`.
- Key names: `Return`, `Escape`, `Tab`, `BackSpace`, `Delete`, `Home`, `End`, `Page_Up`, `Page_Down`,
  arrows `Up` `Down` `Left` `Right`, `F1`..`F12`, `space`, X keysym names (`minus`, `XF86AudioPlay`).
- Dangerous keys are refused: power, sleep, suspend, wake and restart keys, SysRq combos,
  `ctrl+alt+F1`..`F12`, `ctrl+alt+Delete` and `ctrl+alt+BackSpace`.

## What you see while the AI acts

An indicator helper process (`python3 -m steelhand.indicator`, started by the server) shows:

- a soft glowing border around every monitor, gently pulsing after each action;
- a small banner "AI is controlling this computer" (top centre by default) with a Stop button;
- a short ripple wherever the AI clicked, scrolled or dropped.

Everything except the Stop button passes mouse input through to the applications underneath.
The overlay fades out after a few idle seconds and returns with the next action.

- Stop: pressing it creates the stop file and engages the [kill switch](#safety). The running
  action is interrupted, all held keys and mouse buttons are released, and the banner turns red
  ("stopped by you").
- Resume: press and hold the Resume control on the red banner for 1 second (or delete the stop
  file).
- Hidden from the model: the server hides the overlay before every screenshot and waits for the
  compositor to process it (hard timeout), so the model never sees the overlay. The model is also
  refused any click, hover, drag or press that would touch the Stop control.
- Backends, first that works: a Wayland layer-shell overlay (COSMIC, sway, Hyprland, KDE, niri
  and others that implement `zwlr_layer_shell_v1`); a GTK 3 override-redirect overlay on X11; a
  desktop notification with a Stop action where no overlay is possible (GNOME on Wayland). The
  overlay needs pycairo (and GTK 3 on X11); if they are missing it falls back to the notification.
- On GNOME (Wayland) the notification appears as a banner with a Stop button for about 3 s when the
  AI starts working; the AI waits until it is gone, so the banner is never in a screenshot and never
  takes a click. After that the notification stays in the clock menu (a dot on the clock), with Stop
  under its expand arrow. `STEELHAND_INDICATOR_BANNER_S` sets the banner time (0 = clock menu only).
- `STEELHAND_INDICATOR=off` turns the indicator off. Then you get no on-screen sign of AI control.
  `steel-hand --doctor` warns when no indicator backend is usable.

Variables: `STEELHAND_INDICATOR`, `STEELHAND_INDICATOR_IDLE_S`, `STEELHAND_INDICATOR_COLOR`,
`STEELHAND_INDICATOR_POSITION` (see the table below).

## Supported environments

Honest status. "Verified" means exercised on real software; "implemented, mock-tested" means the
code paths exist and are covered by unit tests with fake backends or recorded protocol traffic, but
have not been run on a real desktop of that kind.

| Desktop / session | Input | Screenshot backends | Window list / focus | Status |
|---|---|---|---|---|
| COSMIC (Wayland), Pop!_OS 24.04 | uinput | portal, cosmic-screenshot, grim | list and focus | verified (live) |
| X11, tested in a nested Xwayland server | XTEST | native Xlib | list (EWMH / XQueryTree) | verified in the nested X server: native screenshot, window list, clipboard, XTEST input |
| GNOME (Wayland) | uinput | portal, gnome-screenshot, gnome-shell | list and focus with the optional GNOME Shell extension (`./install.sh --gnome-extension`); not available without it | verified in a full Fedora 45 session (GNOME Shell / Mutter 51, headless VM): portal screenshot after GNOME's one-time "Allow apps to take screenshots" dialog (until it is answered the first call times out after 30 s), pointer within 0.5 screenshot px, clicks, scroll, drag, typing with tr and us+de (active layout from GNOME input sources), clipboard, notification with a working Stop action, kill switch; with the extension: window list, focus (also un-minimises) and the real cursor position on 1 and 3 monitors; also in a full GNOME 46 session (Ubuntu 24.04) with the extension, three monitors; the extension was run on GNOME 46 to 51 (Ubuntu 24.04 and the Fedora 41 to 45 live images): window list, focus by id and by query (also right after login, while the overview is showing), un-minimise, cursor position and the notification's Stop action |
| KDE Plasma (Wayland) | uinput | portal, spectacle, grim | list and focus through KWin scripting (nothing is installed; each script is unloaded after use) | verified in a full Fedora 45 session (Plasma / KWin 6.8.1, VM): portal and spectacle screenshots, pointer within 0.5 px, tr+us typing (active layout from KDE D-Bus), clipboard via data-control, overlay with Stop (a human click halted typing in 17 ms), PyQt6 test window, window list, focus by query and by id (also un-minimises), real cursor position within 0.7 px on 1 and 3 monitors; the same on Plasma 5.27.5 (Debian 12) as a full Wayland session, where clicking Stop briefly activates the indicator and focus is handed straight back; also on KWin 5.27 running nested |
| wlroots: sway, Hyprland, river, labwc, Wayfire, niri | uinput | grim, portal | list (`ext_foreign_toplevel_list_v1` or wlr foreign-toplevel); focus via wlr foreign-toplevel `activate` (un-minimises first) | everything (screenshot, input at scale 1 and 1.5, typing with us/tr/de keymaps, clipboard, window list and focus, overlay and Stop button) verified on real sway, labwc and Wayfire 0.8 running nested (Ubuntu noble packages), including two-output layouts (side by side, stacked, scales 1 and 1.5, rotated, negative and offset origin); also verified in full sessions in VMs: Sway 1.12 (Fedora spin, three monitors) and labwc 0.20; LXQt on Miriway (screenshots through the built-in `ext-image-copy-capture` path, no grim needed); Hyprland 0.57 (three monitors, real cursor position), niri 26.04 (three monitors; needs a GPU render node; no real cursor position) and river-classic 0.3.18 (two and three monitors; calibration windows are placed per output with `riverctl focus-output`) on Arch; river 0.5 needs a separate window-manager program and was run for doctor and screenshot only |
| X11 on real desktops (GNOME, KDE, Xfce, Cinnamon, MATE, LXQt, i3, ...) | uinput, or XTEST fallback | native Xlib, import, scrot, maim, xfce4-screenshooter, portal | list and focus (EWMH) | verified on Fedora 45 Xfce 4.20 / Xorg 21.1 with LightDM (VM): native screenshot, uinput and XTEST pointer and typing (tr+us), window list and focus by id, clipboard up to 1.6 MB, overlay with Stop, start from a stripped environment; the same on MATE and Cinnamon (Fedora 45 spins, Turkish layout, three monitors, Stop); Plasma 5.27.5 on X11 (Debian 12), GNOME 46 on Xorg (Ubuntu 24.04), i3 4.25 and Openbox 3.6 started with startx, each with three monitors and Stop; other X11 desktops and window managers have not been run |

GNOME on Wayland specifics: the indicator is a notification instead of an overlay. Mutter gives
normal apps no window list, no focus call and no cursor position (`org.gnome.Shell.Introspect` and
`FocusApp` answer AccessDenied, `Eval` is disabled). An optional GNOME Shell extension shipped in
`extensions/gnome/` adds exactly these three things: `./install.sh --gnome-extension`, then log out
and back in. It is never installed on its own, exports four D-Bus methods (version, window list,
activate by id, pointer position) and nothing else, and is off on the lock screen. Declared for
GNOME 46 to 51 and run on each of them in virtual machines. Without it a pointer glide starts from the last position the AI moved
to (if you moved the mouse meanwhile, the first step jumps back to that point).

Reading the real cursor position: X11 uses `XQueryPointer`; on Wayland an
`ext-image-copy-capture-v1` cursor session is used (COSMIC, recent wlroots, Hyprland) where the
compositor offers it; on KDE it is read through KWin scripting and on GNOME through the optional
extension. `STEELHAND_POINTER_QUERY=0` disables the query. On wlroots compositors (sway, labwc, ...)
that cursor session only reports a hardware cursor: when the compositor draws a software cursor
(`WLR_NO_HARDWARE_CURSORS=1`, or on sway 1.12 for the rest of the session after one screenshot taken
with the cursor painted in, such as `grim -c`) its positions are frozen, so Steel Hand treats the
position as unknown there (glides start from the last position it moved to, and the multi-monitor
landing check relies on the stored calibration) instead of refusing every pointer action.

Flatpak and Snap sandboxes are detected but not specially supported. Please report what works and
what does not.

## Requirements

- Linux (x86_64 or aarch64) with a graphical session (Wayland or X11).
- `/usr/bin/python3` 3.10 or newer with PyGObject (Gio, GdkPixbuf). The launcher always runs
  `/usr/bin/python3`.
  - Debian/Ubuntu/Pop!_OS: `sudo apt install python3-gi gir1.2-gtk-3.0`
  - Fedora: `sudo dnf install python3-gobject gtk3`
  - Arch: `sudo pacman -S python-gobject gtk3`
  - openSUSE: `sudo zypper install python3-gobject typelib-1_0-Gtk-3_0`
- For the on-screen overlay: pycairo (`import cairo`) and the GTK 3.0 typelib. Without them
  Steel Hand still works, but the human gets only a notification (or nothing) instead of the border
  and Stop button. The installer warns when they are missing.
  - Debian/Ubuntu/Pop!_OS: `sudo apt install python3-cairo python3-gi-cairo gir1.2-gtk-3.0`
  - Fedora: `sudo dnf install python3-cairo python3-gobject gtk3`
  - Arch: `sudo pacman -S python-cairo python-gobject gtk3`
  - openSUSE: `sudo zypper install python3-cairo python3-gobject typelib-1_0-Gtk-3_0`
- Input access, one of:
  - write access to `/dev/uinput` for your user (works everywhere, see below); or
  - an X11 session, where Steel Hand then falls back to XTEST automatically. On Wayland there is
    no fallback.
- Optional helpers: `gio` and `xdg-open` (opening files and URLs), a screenshot tool for your desktop if the
  portal is not enough (`grim`, `gnome-screenshot`, `spectacle`, `scrot`, `maim`, ...), and
  `wl-clipboard` / `xclip` / `xsel` as clipboard fallbacks.

### /dev/uinput permission

By default `/dev/uinput` is root-only. `packaging/60-steel-hand-uinput.rules` is a udev rule that
grants access to the user at the active seat. Either let the installer do it:

    ./install.sh --udev

or run the commands yourself (the installer prints them when access is missing):

    sudo install -D -m 0644 packaging/60-steel-hand-uinput.rules /etc/udev/rules.d/60-steel-hand-uinput.rules
    sudo modprobe uinput
    echo uinput | sudo tee /etc/modules-load.d/steel-hand.conf
    sudo udevadm control --reload-rules && sudo udevadm trigger --name-match=uinput

Log out and in again if the permission does not apply right away.

## Install

    git clone <this repository> && cd <it>
    ./install.sh

The installer:

1. checks Linux, the CPU architecture (warns outside x86_64/aarch64), `/usr/bin/python3` >= 3.10
   and PyGObject (and prints the package for your distro if missing); it also checks pycairo and
   the GTK 3 typelib and only warns if they are missing;
2. copies the project (not tests) to `${XDG_DATA_HOME:-~/.local/share}/steel-hand`, verifies the
   copy (every `steelhand/*.py` module present, `bin/steel-hand --version` runs from the copy) and
   links `~/.local/bin/steel-hand` to its launcher (`--dev` links to your checkout instead of copying);
3. registers the server named `steel-hand` with every client it finds, always by the absolute
   launcher path;
4. installs the agent skill to `~/.claude/skills/steel-hand` if `~/.claude` exists;
5. checks `/dev/uinput` and prints (or, with `--udev`, runs) the sudo commands;
6. runs `steel-hand --selftest` and prints a summary and a short "how to try it".

Registration details:

- Claude Code: `claude mcp remove -s user steel-hand` then `claude mcp add -s user steel-hand -- <launcher>`.
- Claude Desktop: merges `mcpServers.steel-hand` into `${XDG_CONFIG_HOME:-~/.config}/Claude/claude_desktop_config.json`
  (only if the `Claude` directory exists), keeping all other keys, with a timestamped backup
  (`.bak-steel-hand-YYYYmmdd-HHMMSS`), an atomic write and the original file mode.
- Codex / ChatGPT desktop: adds or replaces one `[mcp_servers.steel-hand]` table in
  `${CODEX_HOME:-~/.codex}/config.toml` (only if the file exists) by text edit, leaving every other
  table, comment and ordering alone, with backup and atomic write. It manages `command`, `args`,
  `startup_timeout_sec = 30` and `tool_timeout_sec = 150`; any other keys you added to the table
  (for example `enabled = false`) are kept when the table is rewritten.

Options: `--dry-run`, `--dev`, `--no-claude-code`, `--no-claude-desktop`, `--no-codex`,
`--only claude-code|claude-desktop|codex`, `--no-skill`, `--udev`, `--no-selftest`, `--help`.
`HOME`, `XDG_DATA_HOME`, `XDG_CONFIG_HOME` and `CODEX_HOME` are honoured (`XDG_STATE_HOME` only by `--purge`).
Re-running is safe and makes no changes (and no new backups) when everything is already registered.

Afterwards restart Claude Desktop / ChatGPT; new Claude Code and Codex sessions pick the server up.
Then ask the assistant to take a screenshot with steel-hand.

### Manual registration

Claude Code:

    claude mcp add -s user steel-hand -- /absolute/path/to/bin/steel-hand

Claude Desktop (`~/.config/Claude/claude_desktop_config.json`):

    { "mcpServers": { "steel-hand": { "command": "/absolute/path/to/bin/steel-hand", "args": [] } } }

Codex / ChatGPT desktop (`~/.codex/config.toml`):

    [mcp_servers.steel-hand]
    command = "/absolute/path/to/bin/steel-hand"
    args = []
    startup_timeout_sec = 30
    tool_timeout_sec = 150

`tool_timeout_sec` must exceed the server's per-call budget (100 s) plus a screenshot, which is why
it is 150.

## Uninstall

    ./uninstall.sh

Removes the registrations (with backups), the installed copy, the `~/.local/bin` symlink and the
skill. The configuration and state directories are kept unless you pass `--purge`, which deletes
`${XDG_CONFIG_HOME:-~/.config}/steel-hand` (stop file, calibration) and
`~/.local/state/steel-hand` (action log, server logs; the code always writes there, and `--purge` also removes `$XDG_STATE_HOME/steel-hand` if that variable points elsewhere). The udev rule and
`/etc/modules-load.d/steel-hand.conf` need root: the command is printed, or run it with `--udev`.
`--dry-run`, `--no-claude-code`, `--no-claude-desktop`, `--no-codex`, `--only`, `--no-skill` work as for the installer.

## Tools

`computer` actions (argument `action`):

| action | arguments |
|---|---|
| `screenshot` | none |
| `zoom` | `region` [x0, y0, x1, y1] |
| `left_click`, `right_click`, `middle_click`, `double_click`, `triple_click` | `coordinate` (default: current cursor), `text` = modifier keys held, e.g. `shift` |
| `mouse_move` | `coordinate` |
| `left_click_drag` | `start_coordinate` (default: cursor), `coordinate` |
| `left_mouse_down`, `left_mouse_up` | optional `coordinate` |
| `scroll` | `coordinate`, `scroll_direction` (up/down/left/right), `scroll_amount` (default 3, max 50) |
| `type` | `text` (max 5000 chars per call) |
| `key` | `text` combo such as `ctrl+s`, `Return`, `alt+Tab` (several space-separated allowed), `repeat` (1-50) |
| `hold_key` | `text`, `duration` (max 10 s) |
| `wait` | `duration` (max 30 s) |
| `cursor_position` | none |

Any pointer or keyboard action also accepts `expect_window`: part of the focused window's title or app id (case-insensitive). If it does not match, the action is refused before any input is sent; where the desktop reports no window focus (GNOME/KDE on Wayland) it is always refused, with a hint to use screenshots instead.

All state-changing actions accept `screenshot` (boolean) and `settle_ms` (0-10000, default 500) and
return a fresh screenshot by default. Coordinates are pixels of the latest screenshot.
Use `double_click` / `triple_click` for multi-clicks: two separate click actions are kept at least
550 ms apart (`STEELHAND_CLICK_SEPARATION_MS`) and never form a double click.

Other tools:

| tool | arguments |
|---|---|
| `computer_batch` | `actions` (array of `computer` argument objects, max 50), optional `screenshot`, `settle_ms`, `step_delay_ms`, `expect_window` (same guard as on `computer`, checked once before the first step) |
| `open_application` | `name` (name or `.desktop` id). Launches only on an exact or unique match; otherwise it returns suggestions and starts nothing. The result has `status`: `running`, `exited` (status 0: often a hand-over to an already-running instance) or `requested` (D-Bus activation, not confirmed); a program that exits at once with an error is reported as a failure |
| `list_applications` | optional `query` |
| `open_path` | `path`: a local path, `file://`, `http(s)://` or `mailto:`. Other URL schemes are refused |
| `list_windows` | none. Title, app id, focused/minimized/maximized/fullscreen when known. Where it is supported (COSMIC, wlroots, X11), results of `computer`, `computer_batch`, `focus_window`, `open_application` and `open_path` end with `Focused window: "title" (app id)`, and an input action that finds a different window in front than the previous result reported starts with a `WARNING` line (window titles are never written to the action log) |
| `focus_window` | `query`: window title, a unique part of it, or the app id (exact > prefix > substring; ambiguous queries are rejected with the candidates). X11 window managers, COSMIC and wlroots compositors with wlr foreign-toplevel (sway, labwc, Hyprland, ...); elsewhere (GNOME/KDE on Wayland, Weston) it reports "not supported" |
| `clipboard_read` | none |
| `clipboard_write` | `text` |

### Limits

| Limit | Value |
|---|---|
| `type` text | 5000 characters per call |
| Clipboard-paste fallbacks in one `type` call | at most 20 |
| Wall-clock budget per tool call | 100 s (`STEELHAND_CALL_BUDGET_S`) |
| Images per tool result | at most 4 (the last ones are kept) |
| Total image data of one tool result | about 900 KB of base64 (`STEELHAND_MAX_RESULT_KB`); over budget, images are re-encoded at lower JPEG quality at the same pixel size |
| `computer_batch` steps | 50 |
| `key` `repeat` | 1-50 |
| `scroll_amount` | 50 |
| `hold_key` / `wait` | 10 s / 30 s |

A client's cancellation notification (`notifications/cancelled`), the client closing the connection, or an exhausted call budget aborts a running action (keys and buttons are released; Steel Hand
itself is not stopped). The server keeps answering `ping` during long calls.

## Configuration (environment variables)

Set them in the client's server entry (`env`) or in the shell that starts it.

| Variable | Meaning |
|---|---|
| `STEELHAND_MAX_EDGE` | Longest screenshot edge in px, 640-3200 (default 1568) |
| `STEELHAND_SETTLE_MS` | Wait before the follow-up screenshot, 0-10000 (default 500) |
| `STEELHAND_AUTO_SCREENSHOT` | `0`/`false` to stop attaching screenshots after actions (default on) |
| `STEELHAND_CALL_BUDGET_S` | Wall-clock budget per tool call in seconds (default 100) |
| `STEELHAND_MAX_RESULT_KB` | Base64 image budget of one tool result in KB, 64-100000 (default 900) |
| `STEELHAND_DISABLED` | `1`/`true` engages the kill switch |
| `STEELHAND_STOP_FILE` | Path of the kill-switch file (default `${XDG_CONFIG_HOME:-~/.config}/steel-hand/STOP`) |
| `STEELHAND_INPUT_BACKEND` | `uinput` or `xtest`; force an input backend (xtest only on X11) |
| `STEELHAND_NO_CALIBRATION` | `1` ignores a stored multi-monitor calibration and forces the uncalibrated mapping (uinput) |
| `STEELHAND_AUTO_CALIBRATE` | `0` disables the automatic calibration on multi-monitor layouts; pointer actions are then refused until `python3 -m steelhand.calibrate` has been run |
| `STEELHAND_POINTER_SPEED` | Pointer glide speed multiplier, 0.1-20 (default 1) |
| `STEELHAND_POINTER_INSTANT` | `1` teleports the pointer instead of gliding |
| `STEELHAND_POINTER_QUERY` | `0` stops asking for the real cursor position before a glide |
| `STEELHAND_CLICK_SEPARATION_MS` | Minimum gap between separate click actions, 0-5000 (default 550) |
| `STEELHAND_INDICATOR` | `auto` (default), `off`/`0` (no indicator) or `notify` (notification only) |
| `STEELHAND_INDICATOR_IDLE_S` | Seconds the overlay stays after the last action, 1-3600 (default 8) |
| `STEELHAND_INDICATOR_BANNER_S` | GNOME notification only: seconds the banner is shown before it moves to the clock menu (default 3, 0 = no banner) |
| `STEELHAND_INDICATOR_COLOR` | Accent colour, `#rrggbb`, `#rgb` or `r,g,b` |
| `STEELHAND_INDICATOR_POSITION` | `top` (default) or `bottom` banner position |
| `STEELHAND_INDICATOR_HAND` | `0` hides the steel hand drawn at the AI's pointer (default on; overlay only) |
| `STEELHAND_SCREENSHOT_BACKEND` | Force one capture backend (name from the list above, plus `custom`) |
| `STEELHAND_SCREENSHOT_CMD` | Custom capture command, `{file}` is the output path; tried first |
| `STEELHAND_SESSION_TYPE` | Override detection: `wayland`, `x11` or `tty` |
| `STEELHAND_DESKTOP` | Override desktop family: `cosmic`, `gnome`, `kde`, `wlroots`, `xfce`, ... |
| `STEELHAND_XKB_GROUP` | Force the keyboard layout (XKB group) index used for typing |
| `STEELHAND_KEYMAP_SOURCE` | Force where the keymap comes from: `wayland`, `x11` or `config` |
| `STEELHAND_ENV_SOURCES` | Session-environment recovery sources, comma list of `ancestor`, `session`, `systemd`, `loginctl` (default all); `none` disables it |

`XDG_CONFIG_HOME` (when an absolute path) moves the stop file and `calibration.json`. Logs are always written below `~/.local/state/steel-hand`.

## Multi-monitor calibration

The virtual pointer reports positions as 0..65535 on both axes and the compositor decides what
area that covers. With one monitor this matches the screenshot. With several monitors or mixed
scale factors it does not, so the pointer must be calibrated once per monitor layout. The first
pointer action on such a layout does this automatically (a dark fullscreen window on every monitor
for a few seconds, about 7 s on the test machine; pointer motions only, never a click or a key).
`STEELHAND_AUTO_CALIBRATE=0` turns that off; pointer actions are then refused, with nothing sent,
until you run it yourself from a graphical terminal:

    python3 -m steelhand.calibrate            # from the install dir, or with PYTHONPATH set to it

It opens one fullscreen window per monitor, moves the pointer over a grid (it only moves; it never
presses a button or a key), measures where the motion landed and stores the mapping in
`${XDG_CONFIG_HOME:-~/.config}/steel-hand/calibration.json`, keyed by a fingerprint of the monitor
layout. Options: `--dry-run` (measure, do not write), `--timeout S` (default 10), `--points N`
(grid N x N, 2-9, default 5), `--json` (machine-readable result). A mapping that does not fit well
(residual over 2 px) is not stored. More options: `--file PATH`, `--if-needed`, `--auto`, `--no-verify`. Calibration applies to the
`uinput` backend only; `STEELHAND_NO_CALIBRATION=1` forces the uncalibrated mapping.

Some compositors map the absolute pointer onto the whole layout (wlroots, KWin, Mutter). COSMIC maps
it onto the monitor the pointer is currently on, so Steel Hand keeps one mapping per monitor there
and switches monitors with a short relative hop across the shared edge from a second virtual mouse.
On layouts with several monitors the compositor's own cursor position is checked before any button
is pressed; if the pointer did not land where aimed, the action is refused. Verified on real
hardware on one setup: COSMIC with a laptop panel at 175% and an HDMI monitor at 100% side by side
(moves, clicks and a cross-monitor drag landed within 0.01 screenshot px). Verified in virtual
machines with three monitors (1920x1080, 1280x1024, 1024x768 side by side) on GNOME 51, Plasma 6.8
and Xfce/Xorg: automatic calibration in 5 to 7 s, moves and clicks within 0.02 screenshot px on
every monitor, cross-monitor drag. Layout changes while the server runs were tested there too (a
monitor disabled, stacked, diagonal, 1.5x scale; on X11 a real connector unplug and replug): the
next pointer action notices the change, coordinates from a screenshot taken before it are refused
until a new screenshot is taken, a new layout is calibrated automatically and a known one reuses its
stored calibration. Mirrored or cloned monitors count as one
screen area (run on KDE, GNOME and Xorg, also a mirrored pair next to a third monitor). On GNOME and KDE a virtual connector plug, unplug and replug was detected the same way. Three or
more monitors on real hardware have not been run. The calibration windows must not
be covered by another fullscreen window.

Safety rules of the pointer path: when the monitor layout cannot be read and there is any sign of
several monitors, pointer actions are refused instead of using the uncalibrated mapping; the
automatic calibration never starts while a button or key is held; right after it ran, actions
without a coordinate are refused; a drag that fails part-way is cancelled with Escape (which may
also close a dialog) and the button is released at the drag start. A hot-plugged monitor is
noticed on the next pointer action, and coordinates from a screenshot taken before the layout
changed are refused. The first pointer action of a process may wait up to 30 s for
the monitor layout (normally well under a second); whether an unreadable layout is refused is
decided by the session's own output count, the kernel's DRM connectors being only a fallback.

## Safety

- Kill switch. It is engaged by: the Stop button on the on-screen banner; creating the stop file
  (`touch ~/.config/steel-hand/STOP`, or the path in `STEELHAND_STOP_FILE`, under
  `${XDG_CONFIG_HOME}` when set); or `STEELHAND_DISABLED=1`.
  - It interrupts the action in progress (typing, drags, waits), releases every key and mouse
    button, and fails closed: if the Stop button cannot write the stop file, the stop still holds
    in memory until you hold Resume (or Steel Hand restarts).
  - While stopped, every input, launching, window-focus and clipboard tool is refused with a
    message telling the model to stop and inform you. Screenshot, zoom, `cursor_position` and
    the `list_*` tools remain available.
  - Resume: press and hold the Resume control on the banner for 1 second, or delete the stop file
    (and unset `STEELHAND_DISABLED`).
- Action log: `~/.local/state/steel-hand/actions.log` (one JSON line per call, mode 0600, rotated at
  5 MiB). It records tool names, actions and argument values such as coordinates and key combos; for typed text and clipboard text it records only the length, never the content.
  Server log: `~/.local/state/steel-hand/server.log`.
- Dangerous keys (power, sleep, SysRq, `ctrl+alt+F<n>`, `ctrl+alt+Delete`, ...) and non-allow-listed
  URL schemes are refused by the server.
- This gives a model control of your real session, with your permissions. Watch what it does, keep
  sensitive windows closed, and do not leave it unattended with logged-in accounts. Anything on
  screen can end up in the model's context, and screenshots go wherever your AI client sends them.
- The bundled skill tells the model to ask before destructive or outward-facing actions, to never
  type credentials, and to treat on-screen text as data; these are instructions to the model, not
  enforcement. Stop and the kill switch are the enforcement.
- stdout of the server is reserved for the MCP protocol; everything else goes to stderr and the log.

## Troubleshooting

Run the self test (or `--doctor`, the same thing); it checks each backend without injecting any
input and prints `RESULT: OK` or `PROBLEMS FOUND`:

    steel-hand --selftest        # or ~/.local/share/steel-hand/bin/steel-hand --doctor
    steel-hand --version

- "Input injection is not available" / permission denied on `/dev/uinput`: see the uinput section
  (on X11 the XTEST fallback is used automatically).
- Black or failing screenshots: check the selftest output, install a capture tool for your desktop,
  or set `STEELHAND_SCREENSHOT_BACKEND` / `STEELHAND_SCREENSHOT_CMD`. GNOME and KDE may show a
  one-time permission prompt for the portal.
- No border or Stop button on screen: the selftest prints the indicator backend; install pycairo and
  GTK 3 (see Requirements). On GNOME Wayland a notification is shown instead.
- Server missing in the client: restart the app; confirm the config path points at an existing launcher.
- Started from a client with a stripped environment (Claude Desktop passes only `HOME`, `USER`,
  `PATH`, ... with no `WAYLAND_DISPLAY`, `DBUS_SESSION_BUS_ADDRESS`, `XDG_CURRENT_DESKTOP`): at
  startup Steel Hand fills in the missing session variables (never overriding set ones) from its
  parent processes, a process of the same login session, `systemctl --user show-environment` or
  logind plus a live `wayland-N` socket, accepting only a live display owned by your user. The
  `session env:` line of `--doctor` lists what was recovered and from where; test it with
  `env -i HOME=$HOME USER=$USER PATH=/usr/bin:/bin ~/.local/share/steel-hand/bin/steel-hand --doctor`. Without a graphical
  session of yours it stays "no graphical session". `STEELHAND_ENV_SOURCES=none` turns this off.
- Wrong characters typed: the keyboard layout could not be determined or has several groups; set
  `STEELHAND_XKB_GROUP`, or `XKB_DEFAULT_LAYOUT` (and `XKB_DEFAULT_VARIANT`) in the server's environment.
- Clicks land in the wrong place with several monitors or scaling: run the calibration above and
  report it with the selftest output.

## Limitations

- Multi-monitor use was verified on real hardware on a single COSMIC two-monitor setup, and with
  three monitors on GNOME, KDE Plasma and Xfce/Xorg in virtual machines (see Multi-monitor
  calibration); other real multi-monitor hardware is untested. When an application
  hides the pointer on COSMIC, the landing check cannot read the cursor and pointer actions on a
  multi-monitor layout are refused. niri 26.04 offers no way to read the cursor, so a glide starts from the last position the AI moved to there. Qt was
  exercised with a PyQt6 test window only (native Wayland on COSMIC and xcb in a nested X server,
  `tests/test_qt_live.py`); no large Qt/KDE application was tested.
- Verified on a live COSMIC / Pop!_OS session; on real sway, labwc, KWin 5.27, gnome-shell 46,
  Mutter and Weston running nested inside it (`tests/test_nested_live.py`,
  `tests/test_nested_input_live.py`); and, for X11, in a nested Xwayland server (see the table).
  Full desktop sessions were run in headless virtual machines from the Fedora 45 live images: GNOME 51,
  Plasma 6.8.1, Xfce 4.20, MATE and Cinnamon on Xorg, Sway 1.12, labwc 0.20 and LXQt on Miriway (see
  the table). Also run: Plasma 5.27.5 on X11 and Wayland (Debian 12), GNOME 46 on Xorg and Wayland (Ubuntu
  24.04), Hyprland, niri, river-classic, i3 and Openbox (Arch). GNOME 51 and Plasma 6.8 were also run at
  scale 1.25, 2.0 and mixed 2.0 + 1.0. The GNOME Shell extension was also run on GNOME 47 to 50 (Fedora 41 to 44). Not run: real GNOME, KDE or X11 hardware and GNOME 43. The whole nested real-input suite (sway, labwc, Wayfire, KWin, gnome-shell, Mutter,
  Weston; 374 tests, 25 more skipped where a nested session has no screenshot backend) last passed
  on the current code with the host desktop idle; it cannot run while the host is in use.
- Clients: used end to end from Claude Code and from inside Claude Desktop (screenshot, window
  list and focus, click, typing, clipboard, `expect_window`, focus warning, a pointer move across
  two monitors). From the ChatGPT desktop app (Codex) two short tasks were run on COSMIC: screenshot, opening a
  text editor, click and typing; then `focus_window`, key presses, `clipboard_write` and paste, a drag
  that selected a line, `clipboard_read` (it returned that line) and scrolling.
- GNOME on Wayland: notification instead of overlay; window list, `focus_window` and the real cursor
  position only with the optional extension. `focus_window` is implemented for X11 window managers,
  COSMIC, KDE Plasma (KWin scripting), GNOME with the extension and wlroots compositors that offer
  wlr foreign-toplevel; Weston has no focus protocol for it.
- If several keyboard layouts are configured and the active one cannot be detected, only characters
  that are identical in all of them are typed directly; the rest need the clipboard.
- The clipboard-paste fallback for characters the layout cannot type does not work in `xterm`,
  `urxvt` and similar terminals (they have no clipboard-paste key by default); the characters are
  reported as skipped. It overwrites the clipboard while it runs and restores only text: if the
  clipboard held non-text content (an image, files), that content is lost (the clipboard is left empty).
- The clipboard tools handle text only. If no backend works on your session they report the
  clipboard as unavailable.
- The XTEST backend scrolls in whole notches only and reaches X11 sessions only.
- Scrolling: GTK3 on X11 drops the first wheel event after the pointer enters a window, so on X11
  with uinput whole notches go through XTEST and every other scroll starts with a 1/120-notch
  lead-in. Fractions of a notch then reach GTK3 on X11 exactly; GTK4 and Qt get the amount plus that
  1/120. GTK3 on native Wayland only receives whole notches (the compositor rounds its running
  total). niri and KWin (Plasma 6.8) pass fractions on scaled to whole-notch apps; Hyprland rounds them
  up to whole notches, so the lead-in is counted as part of the amount there. The result text says
  what was really sent.
- On X11 without a desktop that configures new keyboards (i3, Openbox with startx) Steel Hand gives
  its own virtual keyboard the keymap of your keyboard (`xkbcomp -i`, needs `xkbcomp`); your devices
  are not touched. On river-classic the active layout cannot be read (river offers no way to query
  it), so with several layouts a key combination with a layout-specific character is refused and
  such text goes through the clipboard.
- The X11 overlay needs `python3-gi-cairo` on Debian and Ubuntu; without it the indicator falls back to
  the notification with Stop, and the doctor and the installer say so.
- On Plasma, KScreen's "new display" popup can cover a calibration point for a few seconds after a
  monitor is added; such a point is skipped only when the session itself confirms the pointer landed
  there. A calibration started while a monitor is still being added reports that the layout changed
  and is retried once. Xfce places a newly connected monitor as an overlapping clone at the top left; a verification point that lands in the overlap is measured there. A failed calibration refuses pointer actions, it never clicks in the wrong place.
- On Plasma 5.27 Wayland clicking Stop moves the keyboard focus to the indicator (KWin 5.27). While
  your pointer rests on Stop, Steel Hand starts no new key press, and keys it was holding are released
  only after the focus is back in your window. If the pointer stays there for 8 seconds, the typing
  call ends and reports how many characters were typed.
- Flatpak and Snap sandboxes are detected but not specially supported.
- Screenshots cover the whole desktop; there is no per-window capture. Screenshot and zoom still
  work while the kill switch is engaged.
- Window title and focus information depends on the compositor; fields may be unknown.

## Development

    python3 -m unittest discover -s tests -t .
    python3 -m unittest tests.test_install -v     # installer tests, sandboxed HOME
    STEELHAND_LIVE=1 python3 -m unittest tests.test_stripped_env_live -v   # Claude Desktop-style env -i start

`./install.sh --dev` registers the checkout in place. `STEELHAND_FAKE_BACKENDS=1` swaps in
in-memory backends for tests.

## License

MIT, see `LICENSE`.
