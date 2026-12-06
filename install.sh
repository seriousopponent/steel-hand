#!/usr/bin/env bash
# Steel Hand installer / uninstaller (uninstall.sh is a thin wrapper around `install.sh --uninstall`).
# Run `./install.sh --help` for usage. Safe to re-run. Never runs sudo unless --udev is given.
set -euo pipefail

SELF="$(readlink -f "${BASH_SOURCE[0]}")"
SRC="$(dirname "$SELF")"
NAME="steel-hand"

MODE=install
DEV=0
DRY=0
DO_CC=1
DO_CD=1
DO_CX=1
DO_SKILL=1
DO_UDEV=0
DO_GNOME_EXT=0
DO_SELFTEST=1
PURGE=0

SUMMARY=()
NOTES=()

# --------------------------------------------------------------------------- helpers
say() { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }
add_summary() { SUMMARY+=("$*"); }
add_note() { NOTES+=("$*"); }

quote_cmd() { local out="" a; for a in "$@"; do out+="$(printf '%q' "$a") "; done; printf '%s' "${out% }"; }

# run: execute, or only print under --dry-run.
run() {
  if [ "$DRY" = 1 ]; then
    say "[dry-run] $(quote_cmd "$@")"
    return 0
  fi
  "$@"
}

usage_install() {
  cat <<'EOF'
Usage: install.sh [options]

Installs Steel Hand (a Linux computer-use MCP server) for your user and registers
it with Claude Code, Claude Desktop and Codex / ChatGPT desktop.

  --dev                 Link to this source checkout in place instead of copying it
  --dry-run             Print every action; change nothing
  --no-claude-code      Skip Claude Code CLI registration
  --no-claude-desktop   Skip Claude Desktop registration
  --no-codex            Skip Codex / ChatGPT desktop registration
  --only <client>       Register only one client: claude-code | claude-desktop | codex
  --no-skill            Do not install the agent skill into ~/.claude/skills
  --udev                Run the sudo commands that grant access to /dev/uinput
                        (otherwise they are only printed when access is missing).
                        Without /dev/uinput, Steel Hand falls back to X11 XTEST on X11 sessions.
  --no-selftest         Do not run `steel-hand --selftest` at the end
  --gnome-extension     Also install and enable the OPTIONAL Steel Hand GNOME Shell extension
                        (window list, focus_window and the real pointer position on GNOME Wayland,
                        where Mutter offers apps no other way). Never installed without this flag.
                        Takes effect after logging out and back in.
  -h, --help            This help

Environment: HOME, XDG_DATA_HOME, XDG_CONFIG_HOME, CODEX_HOME are honoured.
Supported architectures: x86_64, aarch64.
EOF
}

usage_uninstall() {
  cat <<'EOF'
Usage: uninstall.sh [options]

Removes Steel Hand registrations, the installed copy, the ~/.local/bin symlink
and the agent skill.

  --dry-run             Print every action; change nothing
  --no-claude-code      Leave Claude Code registration alone
  --no-claude-desktop   Leave Claude Desktop registration alone
  --no-codex            Leave Codex / ChatGPT desktop registration alone
  --only <client>       Unregister only one client: claude-code | claude-desktop | codex
  --no-skill            Leave the agent skill in place
                        (the optional GNOME Shell extension is removed when present)
  --purge               Also delete ${XDG_CONFIG_HOME:-~/.config}/steel-hand (kill-switch file,
                        calibration) and ~/.local/state/steel-hand (action log, server logs: the
                        server always writes there; $XDG_STATE_HOME/steel-hand too if set)
  --udev                Also run the sudo commands that remove the udev rule and
                        the modules-load.d entry (otherwise they are only printed)
  -h, --help            This help
EOF
}

parse_args() {
  while [ $# -gt 0 ]; do
    case "$1" in
      --uninstall) MODE=uninstall ;;
      --dev) DEV=1 ;;
      --dry-run) DRY=1 ;;
      --no-claude-code) DO_CC=0 ;;
      --no-claude-desktop) DO_CD=0 ;;
      --no-codex) DO_CX=0 ;;
      --only)
        [ $# -ge 2 ] || die "--only needs a client name (claude-code | claude-desktop | codex)"
        shift
        DO_CC=0; DO_CD=0; DO_CX=0
        case "$1" in
          claude-code|claude|cli) DO_CC=1 ;;
          claude-desktop|desktop) DO_CD=1 ;;
          codex|chatgpt) DO_CX=1 ;;
          *) die "unknown client '$1' for --only (use claude-code, claude-desktop or codex)" ;;
        esac
        ;;
      --no-skill) DO_SKILL=0 ;;
      --udev) DO_UDEV=1 ;;
      --no-selftest) DO_SELFTEST=0 ;;
      --gnome-extension) DO_GNOME_EXT=1 ;;
      --purge) PURGE=1 ;;
      -h|--help)
        if [ "$MODE" = uninstall ]; then usage_uninstall; else usage_install; fi
        exit 0
        ;;
      *) die "unknown option: $1 (try --help)" ;;
    esac
    shift
  done
}

# --------------------------------------------------------------------------- paths
setup_paths() {
  [ -n "${HOME:-}" ] || die "HOME is not set"
  DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
  CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
  STATE_HOME="${XDG_STATE_HOME:-$HOME/.local/state}"
  CODEX_DIR="${CODEX_HOME:-$HOME/.codex}"
  BIN_DIR="$HOME/.local/bin"
  CLAUDE_DIR="$HOME/.claude"
  DESKTOP_DIR="$CONFIG_HOME/Claude"
  DESKTOP_CFG="$DESKTOP_DIR/claude_desktop_config.json"
  CODEX_CFG="$CODEX_DIR/config.toml"
  UINPUT_DEV="${STEELHAND_INSTALL_UINPUT_DEV:-/dev/uinput}"
  RULE_NAME="60-steel-hand-uinput.rules"
  RULE_DST="/etc/udev/rules.d/$RULE_NAME"
  MODLOAD_DST="/etc/modules-load.d/steel-hand.conf"
  MODLOAD_LEGACY="/etc/modules-load.d/steel-hand-uinput.conf"   # name used by early pre-release builds
  if [ "$DEV" = 1 ]; then
    DEST="$SRC"
  else
    DEST="$DATA_HOME/$NAME"
  fi
  LAUNCHER="$DEST/bin/steel-hand"
  LINK="$BIN_DIR/steel-hand"
  SKILL_SRC="$SRC/skills/steel-hand"
  SKILL_DST="$CLAUDE_DIR/skills/steel-hand"
  GEXT_UUID="steel-hand@steelhand.local"
  GEXT_SRC="$SRC/extensions/gnome/$GEXT_UUID"
  GEXT_DST="$DATA_HOME/gnome-shell/extensions/$GEXT_UUID"
}

# --------------------------------------------------------------------------- python
_distro_family() {
  local id="" like=""
  if [ -r /etc/os-release ]; then
    # shellcheck disable=SC1091
    id="$(. /etc/os-release; printf '%s' "${ID:-}")"
    # shellcheck disable=SC1091
    like="$(. /etc/os-release; printf '%s' "${ID_LIKE:-}")"
  fi
  case " $id $like " in
    *" debian "*|*" ubuntu "*) echo debian ;;
    *" fedora "*|*" rhel "*) echo fedora ;;
    *" arch "*) echo arch ;;
    *" suse "*|*" opensuse "*) echo suse ;;
    *) echo unknown ;;
  esac
}

distro_hint() {
  case "$(_distro_family)" in
    debian) say "  Debian/Ubuntu/Pop!_OS:  sudo apt install python3-gi gir1.2-gtk-3.0" ;;
    fedora) say "  Fedora:                 sudo dnf install python3-gobject gtk3" ;;
    arch) say "  Arch:                   sudo pacman -S python-gobject gtk3" ;;
    suse) say "  openSUSE:               sudo zypper install python3-gobject typelib-1_0-Gtk-3_0" ;;
    *)
      say "  Debian/Ubuntu: python3-gi gir1.2-gtk-3.0   Fedora: python3-gobject gtk3"
      say "  Arch: python-gobject gtk3                  openSUSE: python3-gobject typelib-1_0-Gtk-3_0"
      ;;
  esac
}

# Packages for the on-screen indicator (pycairo + GTK 3 typelib).
overlay_hint() {
  case "$(_distro_family)" in
    debian) say "  Debian/Ubuntu/Pop!_OS:  sudo apt install python3-cairo python3-gi-cairo gir1.2-gtk-3.0" ;;
    fedora) say "  Fedora:                 sudo dnf install python3-cairo python3-gobject gtk3" ;;
    arch) say "  Arch:                   sudo pacman -S python-cairo python-gobject gtk3" ;;
    suse) say "  openSUSE:               sudo zypper install python3-cairo python3-gobject typelib-1_0-Gtk-3_0" ;;
    *)
      say "  Debian/Ubuntu: python3-cairo python3-gi-cairo gir1.2-gtk-3.0   Fedora: python3-cairo python3-gobject gtk3"
      say "  Arch: python-cairo python-gobject gtk3   openSUSE: python3-cairo python3-gobject typelib-1_0-Gtk-3_0"
      ;;
  esac
}

# The launcher always runs /usr/bin/python3, so that is the interpreter we must verify.
check_requirements() {
  [ "$(uname -s)" = Linux ] || die "Steel Hand only supports Linux (found $(uname -s))"
  case "$(uname -m)" in
    x86_64|aarch64) ;;
    *) warn "unsupported CPU architecture '$(uname -m)': Steel Hand supports x86_64 and aarch64 (the uinput struct layouts are only verified there); continuing anyway" ;;
  esac
  PYBIN=/usr/bin/python3
  [ -x "$PYBIN" ] || die "/usr/bin/python3 not found (the launcher requires it)"
  if ! "$PYBIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
    die "/usr/bin/python3 is older than 3.10 ($("$PYBIN" -c 'import sys; print(sys.version.split()[0])'))"
  fi
  local err
  if ! err="$("$PYBIN" -c 'import gi
gi.require_version("Gio", "2.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gio, GdkPixbuf' 2>&1)"; then
    warn "/usr/bin/python3 cannot import PyGObject with Gio + GdkPixbuf:"
    printf '%s\n' "$err" | sed 's/^/    /' >&2
    say "Install the system packages that provide it:"
    distro_hint
    die "missing PyGObject; install the packages above and re-run"
  fi
  say "python: $("$PYBIN" -c 'import sys; print(sys.version.split()[0])') at $PYBIN with PyGObject: ok"
  # Importing Gtk runs Gdk.init_check(); with XDG_RUNTIME_DIR unset GLib falls back to the user
  # cache dir and mkdirs it (~/.cache), so point the probe at a throwaway one.
  local oerr probe_cache
  probe_cache="$(mktemp -d)"
  if ! oerr="$(XDG_CACHE_HOME="$probe_cache" "$PYBIN" -c 'import cairo
import gi
gi.require_foreign("cairo")
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk' 2>&1)"; then
    warn "pycairo, PyGObject's cairo bridge (python3-gi-cairo) and/or the GTK 3 typelib are missing for /usr/bin/python3:"
    printf '%s\n' "$oerr" | tail -n 3 | sed 's/^/    /' >&2
    warn "the on-screen overlay (glowing border, Stop button) will fall back to a desktop notification, or may not appear at all."
    say "To get the overlay, install:"
    overlay_hint
  fi
  rm -rf -- "$probe_cache"
  local h missing=()
  for h in gio xdg-open; do
    command -v "$h" >/dev/null 2>&1 || missing+=("$h")
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    warn "optional helpers not found: ${missing[*]} (open_application / open_path may be limited)"
  fi
  if ! command -v grim >/dev/null 2>&1 && ! command -v gnome-screenshot >/dev/null 2>&1 \
     && ! command -v spectacle >/dev/null 2>&1 && ! command -v cosmic-screenshot >/dev/null 2>&1 \
     && ! command -v scrot >/dev/null 2>&1 && ! command -v maim >/dev/null 2>&1; then
    say "note: no screenshot CLI helper found; Steel Hand will try the desktop portal / native X11 capture."
  fi
}

# --------------------------------------------------------------------------- config editing helper
IFS= read -r -d '' PY_EDIT <<'PYEOF' || true
import copy, json, os, re, shutil, sys, tempfile, time

try:
    import tomllib
except ImportError:  # Python 3.10: skip structural validation
    tomllib = None

kind, action, path = sys.argv[1:4]
launcher = sys.argv[4] if len(sys.argv) > 4 else ""
NAME = "steel-hand"
MANAGED = ("command", "args", "startup_timeout_sec", "tool_timeout_sec")
DRY = os.environ.get("SH_DRY_RUN") == "1"


def die(msg):
    print("error: " + msg, file=sys.stderr)
    sys.exit(2)


def backup(real):
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dst = "%s.bak-steel-hand-%s" % (real, stamp)
    n = 1
    while os.path.exists(dst):
        n += 1
        dst = "%s.bak-steel-hand-%s-%d" % (real, stamp, n)
    shutil.copy2(real, dst)
    print("backup: " + dst, file=sys.stderr)


def write_atomic(p, data):
    real = os.path.realpath(p)
    try:
        mode = os.stat(real).st_mode & 0o7777
        existed = True
    except FileNotFoundError:
        mode, existed = 0o600, False
    if existed:
        backup(real)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(real), prefix="." + os.path.basename(real) + ".")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, real)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read(p):
    try:
        with open(p, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def finish(new_bytes, old_bytes):
    if new_bytes == old_bytes:
        print("unchanged")
        return
    if DRY:
        print("would-change")
        return
    write_atomic(path, new_bytes)
    print("changed")


# ------------------------------------------------------------------ JSON (Claude Desktop)
def do_json():
    raw = read(path)
    if raw is None:
        if action == "remove":
            print("unchanged")
            return
        data, had_nl = {}, True
    else:
        text = raw.decode("utf-8-sig")
        had_nl = text.endswith("\n") or not text.strip()
        try:
            data = json.loads(text) if text.strip() else {}
        except ValueError as e:
            die("%s is not valid JSON (%s); leaving it untouched" % (path, e))
        if not isinstance(data, dict):
            die("%s: top level is not a JSON object" % path)
    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
    if not isinstance(servers, dict):
        die("%s: 'mcpServers' is not an object" % path)
    if action == "add":
        old = servers.get(NAME)
        merged = dict(old) if isinstance(old, dict) else {}
        merged.update({"command": launcher, "args": []})
        if old == merged and "mcpServers" in data:
            print("unchanged")
            return
        servers[NAME] = merged
        data["mcpServers"] = servers
    else:
        if NAME not in servers:
            print("unchanged")
            return
        del servers[NAME]
    out = json.dumps(data, indent=2, ensure_ascii=False) + ("\n" if had_nl else "")
    finish(out.encode("utf-8"), raw)


# ------------------------------------------------------------------ TOML (Codex)
def parse_key(s, i):
    """Parse a dotted key starting at s[i]; return (parts, next_index) or None."""
    parts, n = [], len(s)
    while True:
        while i < n and s[i] in " \t":
            i += 1
        if i >= n:
            return None
        c = s[i]
        if c == '"':
            j = i + 1
            while j < n and s[j] != '"':
                j += 2 if s[j] == "\\" else 1
            if j >= n:
                return None
            try:
                parts.append(json.loads(s[i:j + 1]))
            except ValueError:
                parts.append(s[i + 1:j])
            i = j + 1
        elif c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                return None
            parts.append(s[i + 1:j])
            i = j + 1
        else:
            m = re.compile(r"[A-Za-z0-9_-]+").match(s, i)
            if not m:
                return None
            parts.append(m.group(0))
            i = m.end()
        while i < n and s[i] in " \t":
            i += 1
        if i < n and s[i] == ".":
            i += 1
            continue
        return parts, i


def header_of(line):
    s = line.rstrip("\r\n")
    t = s.lstrip(" \t")
    if not t.startswith("["):
        return None
    arr = t.startswith("[[")
    r = parse_key(t, 2 if arr else 1)
    if not r:
        return None
    parts, i = r
    close = "]]" if arr else "]"
    if not t.startswith(close, i):
        return None
    rest = t[i + len(close):].strip()
    if rest and not rest.startswith("#"):
        return None
    return parts, arr


def scan_free(lines):
    """For each line: True when it starts outside any multi-line string / array / inline table."""
    in_ml, depth, flags = None, 0, []
    for line in lines:
        flags.append(in_ml is None and depth == 0)
        j, n = 0, len(line)
        while j < n:
            if in_ml:
                k = line.find(in_ml, j)
                if k < 0:
                    break
                if in_ml == '"""':
                    b = 0
                    while k - 1 - b >= 0 and line[k - 1 - b] == "\\":
                        b += 1
                    if b % 2:
                        j = k + 1
                        continue
                in_ml = None
                j = k + 3
                continue
            c = line[j]
            if c == "#":
                break
            if c in "\"'":
                if line.startswith(c * 3, j):
                    in_ml = c * 3
                    j += 3
                    continue
                j += 1
                while j < n and line[j] != c:
                    j += 2 if (c == '"' and line[j] == "\\") else 1
                j += 1
                continue
            if c == "[":
                depth += 1
            elif c == "]":
                depth = max(0, depth - 1)
            j += 1
    return flags


def find_headers(lines):
    """Return [(line_index, parts, is_array_table)] for real table headers only."""
    out = []
    for idx, free in enumerate(scan_free(lines)):
        if free:
            h = header_of(lines[idx])
            if h:
                out.append((idx, h[0], h[1]))
    return out


def preserved_lines(body):
    """Lines of the old [mcp_servers.steel-hand] table body that we do not manage:
    every `key = value` entry (with its leading comments and any continuation lines)
    whose top-level key is not one of MANAGED."""
    flags = scan_free(body)
    keep, pending, i, n = [], [], 0, len(body)
    while i < n:
        line = body[i]
        t = line.strip()
        if not flags[i] or t == "" or t.startswith("#"):
            pending.append(line)
            i += 1
            continue
        r = parse_key(line, 0)
        j = i + 1
        while j < n and not flags[j]:
            j += 1
        if r:
            parts, k = r
            managed = parts[0] in MANAGED and len(parts) == 1
            if not managed:
                keep.extend(pending + body[i:j])
        else:  # unrecognised line: keep it rather than lose user data
            keep.extend(pending + body[i:j])
        pending = []
        i = j
    return keep


def block_bounds(lines, headers, pos):
    start = headers[pos][0]
    end = headers[pos + 1][0] if pos + 1 < len(headers) else len(lines)
    while end - 1 > start and (lines[end - 1].strip() == "" or lines[end - 1].lstrip().startswith("#")):
        end -= 1
    return start, end


def toml_str(s):
    return json.dumps(s, ensure_ascii=False)


def do_toml():
    raw = read(path)
    if raw is None:
        if action == "remove":
            print("unchanged")
            return
        die("%s does not exist" % path)
    text = raw.decode("utf-8")
    nl = "\r\n" if "\r\n" in text else "\n"
    before = None
    if tomllib:
        try:
            before = tomllib.loads(text)
        except Exception as e:  # noqa: BLE001
            die("%s is not valid TOML (%s); leaving it untouched" % (path, e))
    desired = {"command": launcher, "args": [], "startup_timeout_sec": 30, "tool_timeout_sec": 150}
    lines = text.split("\n")
    headers = find_headers(lines)
    target = ["mcp_servers", NAME]
    mine = [k for k, h in enumerate(headers) if h[1][:2] == target and not h[2]]
    main = [k for k in mine if headers[k][1] == target]
    block = ["[mcp_servers.%s]" % NAME, "command = " + toml_str(launcher), "args = []",
             "startup_timeout_sec = 30", "tool_timeout_sec = 150"]

    if action == "add":
        if before is not None:
            cur_entry = before.get("mcp_servers", {}).get(NAME)
            if isinstance(cur_entry, dict) and {k: cur_entry.get(k) for k in desired} == desired:
                print("unchanged")
                return
        if len(main) > 1:
            die("%s has several [mcp_servers.%s] tables; fix it by hand" % (path, NAME))
        if main:
            s, e = block_bounds(lines, headers, main[0])
            cur = [x.rstrip("\r") for x in lines[s:e]]
            if before is None and cur == block:
                print("unchanged")
                return
            extra = preserved_lines(lines[s + 1:e])   # user-added keys survive a re-install
            new_lines = (lines[:s] + [b + ("\r" if nl == "\r\n" else "") for b in block]
                         + extra + lines[e:])
            new_text = "\n".join(new_lines)
        else:
            body = text
            if body and not body.endswith("\n"):
                body += nl
            if body.strip():
                body += nl
            body += nl.join(block) + nl
            new_text = body
    else:
        if not mine:
            print("unchanged")
            return
        new_lines = list(lines)
        for k in sorted(mine, reverse=True):
            s, e = block_bounds(lines, headers, k)
            del new_lines[s:e]
            if s > 0 and new_lines[s - 1].strip() == "" and (s >= len(new_lines) or new_lines[s].strip() == ""):
                del new_lines[s - 1]
        new_text = "\n".join(new_lines)

    if before is not None:
        try:
            after = tomllib.loads(new_text)
        except Exception as e:  # noqa: BLE001
            die("refusing to write: result would not parse (%s); %s untouched" % (e, path))
        exp = copy.deepcopy(before)
        ms = exp.setdefault("mcp_servers", {})
        if action == "add":
            entry = dict(desired)
            old = ms.get(NAME, {})
            for k, v in old.items():
                if k not in entry:
                    entry[k] = v
            ms[NAME] = entry
        else:
            ms.pop(NAME, None)
        for d in (exp, after):
            if d.get("mcp_servers") == {}:
                d.pop("mcp_servers")
        if exp != after:
            die("refusing to write: result differs from the original in more than the %s entry; %s untouched"
                % (NAME, path))
    finish(new_text.encode("utf-8"), raw)


if kind == "json":
    do_json()
elif kind == "toml":
    do_toml()
else:
    die("unknown kind " + kind)
PYEOF

# edit_config <json|toml> <add|remove> <file> [launcher]; prints status to stdout, sets EDIT_STATUS.
edit_config() {
  EDIT_STATUS=""
  if EDIT_STATUS="$(SH_DRY_RUN="$DRY" "$EDIT_PY" -c "$PY_EDIT" "$@")"; then
    return 0
  fi
  EDIT_STATUS="failed"
  return 1
}

# --------------------------------------------------------------------------- install steps
install_copy() {
  if [ "$DEV" = 1 ]; then
    say "dev mode: using the checkout at $SRC in place (no copy)"
    add_summary "install:        dev link to $SRC"
  elif [ "$(readlink -f "$DEST" 2>/dev/null || true)" = "$SRC" ]; then
    say "already running from the install dir $DEST; not copying"
    add_summary "install:        $DEST (unchanged)"
  else
    say "installing a copy into $DEST"
    local stage="$DEST.new.$$" item
    run mkdir -p "$DATA_HOME"
    run rm -rf "$stage"
    run mkdir "$stage"
    for item in steelhand bin packaging skills extensions README.md README.tr.md LICENSE install.sh uninstall.sh; do
      if [ -e "$SRC/$item" ]; then
        run cp -R "$SRC/$item" "$stage/"
      else
        warn "source item missing, not copied: $item"
      fi
    done
    run find "$stage" -name __pycache__ -type d -prune -exec rm -rf {} +
    run chmod +x "$stage/bin/steel-hand"
    [ ! -e "$SRC/install.sh" ] || run chmod +x "$stage/install.sh"
    [ ! -e "$SRC/uninstall.sh" ] || run chmod +x "$stage/uninstall.sh"
    if [ -e "$DEST" ] || [ -L "$DEST" ]; then
      run mv "$DEST" "$DEST.old.$$"
    fi
    run mv "$stage" "$DEST"
    run rm -rf "$DEST.old.$$"
    add_summary "install:        copied to $DEST"
  fi
  if [ "$DRY" = 0 ] && [ ! -x "$LAUNCHER" ]; then
    die "launcher $LAUNCHER is missing or not executable"
  fi

  verify_install
  run mkdir -p "$BIN_DIR"
  if [ -e "$LINK" ] && [ ! -L "$LINK" ]; then
    warn "$LINK exists and is not a symlink; leaving it alone"
    add_summary "symlink:        SKIPPED ($LINK is a regular file)"
  else
    run ln -sfn "$LAUNCHER" "$LINK"
    add_summary "symlink:        $LINK -> $LAUNCHER"
  fi
  case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) add_note "$BIN_DIR is not on your PATH. Registrations use the absolute launcher path, so they work anyway; add it to PATH only if you want to type 'steel-hand' yourself." ;;
  esac
}

# The installed copy must contain every runtime module and start from where it lives.
verify_install() {
  [ "$DRY" = 0 ] || return 0
  local f missing=()
  for f in "$SRC"/steelhand/*.py; do
    [ -e "$f" ] || continue
    [ -f "$DEST/steelhand/$(basename "$f")" ] || missing+=("steelhand/$(basename "$f")")
  done
  for f in bin/steel-hand packaging/60-steel-hand-uinput.rules skills/steel-hand/SKILL.md; do
    if [ -e "$SRC/$f" ] && [ ! -e "$DEST/$f" ]; then missing+=("$f"); fi
  done
  [ "${#missing[@]}" -eq 0 ] || die "installed copy at $DEST is incomplete, missing: ${missing[*]}"
  local ver
  if ! ver="$("$LAUNCHER" --version 2>&1)"; then
    die "the installed launcher does not start ($LAUNCHER --version): $ver"
  fi
  say "installed copy verified: $ver"
}

report_status() { # label status
  case "$2" in
    changed) add_summary "${1}registered" ;;
    would-change) add_summary "${1}would be registered (dry-run)" ;;
    unchanged) add_summary "${1}already up to date" ;;
    *) add_summary "${1}FAILED (see messages above)" ;;
  esac
}

register_claude_code() {
  local label="claude-code:    "
  if [ "$DO_CC" = 0 ]; then add_summary "${label}skipped (flag)"; return; fi
  if ! command -v claude >/dev/null 2>&1; then
    add_summary "${label}skipped ('claude' not on PATH)"
    return
  fi
  say "registering with Claude Code (user scope)"
  if [ "$DRY" = 1 ]; then
    say "[dry-run] claude mcp remove -s user $NAME"
    say "[dry-run] $(quote_cmd claude mcp add -s user "$NAME" -- "$LAUNCHER")"
    add_summary "${label}would be registered (dry-run)"
    return
  fi
  claude mcp remove -s user "$NAME" >/dev/null 2>&1 || true
  if claude mcp add -s user "$NAME" -- "$LAUNCHER"; then
    add_summary "${label}registered (claude mcp add -s user)"
  else
    add_summary "${label}FAILED (claude mcp add returned an error)"
  fi
}

register_claude_desktop() {
  local label="claude-desktop: "
  if [ "$DO_CD" = 0 ]; then add_summary "${label}skipped (flag)"; return; fi
  if [ ! -d "$DESKTOP_DIR" ]; then
    add_summary "${label}skipped (Claude Desktop not installed: no $DESKTOP_DIR)"
    return
  fi
  say "registering with Claude Desktop ($DESKTOP_CFG)"
  edit_config json add "$DESKTOP_CFG" "$LAUNCHER" || true
  report_status "$label" "$EDIT_STATUS"
}

register_codex() {
  local label="codex:          "
  if [ "$DO_CX" = 0 ]; then add_summary "${label}skipped (flag)"; return; fi
  if [ ! -f "$CODEX_CFG" ]; then
    add_summary "${label}skipped (no $CODEX_CFG)"
    return
  fi
  say "registering with Codex / ChatGPT desktop ($CODEX_CFG)"
  edit_config toml add "$CODEX_CFG" "$LAUNCHER" || true
  report_status "$label" "$EDIT_STATUS"
}

install_skill() {
  local label="skill:          "
  if [ "$DO_SKILL" = 0 ]; then add_summary "${label}skipped (flag)"; return; fi
  if [ ! -d "$CLAUDE_DIR" ]; then add_summary "${label}skipped (no $CLAUDE_DIR)"; return; fi
  if [ ! -f "$SKILL_SRC/SKILL.md" ]; then add_summary "${label}skipped (no $SKILL_SRC/SKILL.md)"; return; fi
  say "installing the agent skill into $SKILL_DST"
  run mkdir -p "$CLAUDE_DIR/skills"
  run rm -rf "$SKILL_DST"
  run mkdir -p "$SKILL_DST"
  run cp -R "$SKILL_SRC/." "$SKILL_DST/"
  add_summary "${label}$SKILL_DST"
}

# --------------------------------------------------------------------------- GNOME extension (opt-in)
# gsettings list edit: gext_list add|remove UUID  (prints the new GVariant string array)
gext_list() {
  local cur
  cur="$(gsettings get org.gnome.shell enabled-extensions 2>/dev/null || true)"
  "$EDIT_PY" - "$1" "$2" "$cur" <<'PYEOF'
import ast, sys
op, uuid, cur = sys.argv[1], sys.argv[2], sys.argv[3].strip()
if cur.startswith("@as "):
    cur = cur[4:]
try:
    items = [str(x) for x in ast.literal_eval(cur or "[]")]
except (ValueError, SyntaxError):
    sys.exit(3)
items = [x for x in items if x != uuid] + ([uuid] if op == "add" else [])
print("[" + ", ".join("'%s'" % x.replace("\\", "\\\\").replace("'", "\\'") for x in items) + "]")
PYEOF
}

gnome_extension_step() {
  local label="gnome ext:      "
  if [ "$DO_GNOME_EXT" = 0 ]; then
    if [ -d "$GEXT_DST" ]; then add_summary "${label}installed earlier ($GEXT_DST), left as it is"; fi
    return
  fi
  [ -f "$GEXT_SRC/metadata.json" ] && [ -f "$GEXT_SRC/extension.js" ] || die "extension sources missing: $GEXT_SRC"
  say "installing the Steel Hand GNOME Shell extension into $GEXT_DST"
  run mkdir -p "$(dirname "$GEXT_DST")"
  run rm -rf "$GEXT_DST"
  run mkdir -p "$GEXT_DST"
  run cp "$GEXT_SRC/metadata.json" "$GEXT_SRC/extension.js" "$GEXT_DST/"
  local how=""
  if command -v gnome-extensions >/dev/null 2>&1 && [ "$DRY" = 0 ] \
      && gnome-extensions enable "$GEXT_UUID" >/dev/null 2>&1; then
    how="enabled"
  elif command -v gsettings >/dev/null 2>&1; then
    local new
    if new="$(gext_list add "$GEXT_UUID")"; then
      run gsettings set org.gnome.shell enabled-extensions "$new"
      how="enabled in org.gnome.shell enabled-extensions"
    fi
  fi
  if [ -z "$how" ]; then
    add_summary "${label}copied to $GEXT_DST, NOT enabled (no gnome-extensions / gsettings)"
    add_note "Enable the GNOME extension after logging in again: gnome-extensions enable $GEXT_UUID"
    return
  fi
  add_summary "${label}$GEXT_DST ($how; active after you log out and back in)"
  if [ "$(gsettings get org.gnome.shell disable-user-extensions 2>/dev/null || true)" = "true" ]; then
    add_note "GNOME has user extensions switched off (org.gnome.shell disable-user-extensions); the Steel Hand extension stays inactive until you switch them on (Extensions app)."
  fi
  add_note "GNOME Shell on Wayland loads a newly installed extension only at login: log out and back in, then check with: steel-hand --doctor"
}

remove_gnome_extension() {
  local label="gnome ext:      "
  if [ ! -f "$GEXT_DST/metadata.json" ] || ! grep -q "\"$GEXT_UUID\"" "$GEXT_DST/metadata.json"; then
    add_summary "${label}not present"
    return
  fi
  if command -v gnome-extensions >/dev/null 2>&1 && [ "$DRY" = 0 ]; then
    gnome-extensions disable "$GEXT_UUID" >/dev/null 2>&1 || true
  fi
  if command -v gsettings >/dev/null 2>&1; then
    local new
    if new="$(gext_list remove "$GEXT_UUID")"; then
      run gsettings set org.gnome.shell enabled-extensions "$new"
    fi
  fi
  run rm -rf "$GEXT_DST"
  add_summary "${label}removed $GEXT_DST"
}

uinput_writable() { [ -r "$UINPUT_DEV" ] && [ -w "$UINPUT_DEV" ]; }

udev_commands() { # prints the commands, one per line
  local rule="$DEST/packaging/$RULE_NAME"
  printf '%s\n' \
    "sudo install -D -m 0644 $(printf '%q' "$rule") $RULE_DST" \
    "sudo modprobe uinput" \
    "echo uinput | sudo tee $MODLOAD_DST" \
    "sudo udevadm control --reload-rules && sudo udevadm trigger --name-match=uinput"
}

uinput_step() {
  local label="uinput:         "
  local rule="$DEST/packaging/$RULE_NAME"
  if [ "$DO_UDEV" = 1 ]; then
    say "granting /dev/uinput access (sudo)"
    if [ "$DRY" = 0 ] && [ ! -f "$rule" ]; then
      add_summary "${label}FAILED (udev rule $rule not found)"
      return
    fi
    run sudo install -D -m 0644 "$rule" "$RULE_DST"
    run sudo modprobe uinput
    if [ "$DRY" = 1 ]; then
      say "[dry-run] printf 'uinput\\n' | sudo tee $MODLOAD_DST"
    else
      printf 'uinput\n' | sudo tee "$MODLOAD_DST" >/dev/null
    fi
    run sudo udevadm control --reload-rules
    run sudo udevadm trigger --name-match=uinput
    if [ "$DRY" = 1 ]; then
      add_summary "${label}udev rule + modules-load would be installed (dry-run)"
    else
      add_summary "${label}udev rule + modules-load installed (re-login if $UINPUT_DEV is still not writable)"
    fi
    return
  fi
  if uinput_writable; then
    add_summary "${label}$UINPUT_DEV is writable"
    return
  fi
  add_summary "${label}$UINPUT_DEV NOT writable: run the sudo commands below, or re-run with --udev"
  add_note "Steel Hand injects input through $UINPUT_DEV, which your user cannot write yet (on an X11 session it falls back to the XTEST backend; on Wayland there is no fallback). Run:
$(udev_commands | sed 's/^/    /')
  Then log out and back in if the permission does not apply immediately."
}

selftest_step() {
  local label="selftest:       "
  if [ "$DO_SELFTEST" = 0 ]; then add_summary "${label}skipped (--no-selftest)"; return; fi
  if [ "$DRY" = 1 ]; then
    say "[dry-run] $(quote_cmd "$LAUNCHER" --selftest)"
    add_summary "${label}would run (dry-run)"
    return
  fi
  say ""
  say "running $LAUNCHER --selftest"
  if "$LAUNCHER" --selftest; then
    add_summary "${label}OK"
  else
    add_summary "${label}reported problems (see output above)"
  fi
}

print_summary() {
  say ""
  say "=== Steel Hand $MODE summary$( [ "$DRY" = 1 ] && printf ' (dry-run: nothing was changed)' ) ==="
  local s n
  for s in ${SUMMARY[@]+"${SUMMARY[@]}"}; do say "  $s"; done
  for n in ${NOTES[@]+"${NOTES[@]}"}; do say ""; say "note: $n"; done
  if [ "$MODE" = install ]; then
    say ""
    say "How to try it:"
    say "  1. Restart Claude Desktop / ChatGPT, and start a new Claude Code / Codex session, so the new server appears."
    say "  2. Ask the assistant: \"Use steel-hand to take a screenshot of my screen.\""
    say "  3. Stop at any time: press Stop on the on-screen banner, or run: touch \"$CONFIG_HOME/steel-hand/STOP\" (delete the file, or hold Resume for 1 s, to continue)."
  fi
}

# --------------------------------------------------------------------------- uninstall steps
safe_remove_install_dir() {
  local label="install dir:    "
  if [ "$DEST" = "$SRC" ] && [ "$DEV" = 1 ]; then return; fi
  if [ ! -e "$DEST" ] && [ ! -L "$DEST" ]; then
    add_summary "${label}not present ($DEST)"
    return
  fi
  case "$DEST" in
    */"$NAME") ;;
    *) add_summary "${label}SKIPPED (refusing to delete unexpected path $DEST)"; return ;;
  esac
  if [ ! -f "$DEST/bin/steel-hand" ] || [ ! -d "$DEST/steelhand" ]; then
    add_summary "${label}SKIPPED ($DEST does not look like a Steel Hand install)"
    return
  fi
  run rm -rf "$DEST"
  add_summary "${label}removed $DEST"
}

unlink_launcher() {
  local label="symlink:        "
  if [ -L "$LINK" ]; then
    local tgt
    tgt="$(readlink "$LINK")"
    case "$tgt" in
      "$DEST/bin/steel-hand"|"$SRC/bin/steel-hand"|*/steel-hand/bin/steel-hand)
        run rm -f "$LINK"
        add_summary "${label}removed $LINK"
        ;;
      *) add_summary "${label}SKIPPED ($LINK points elsewhere: $tgt)" ;;
    esac
  elif [ -e "$LINK" ]; then
    add_summary "${label}SKIPPED ($LINK is not a symlink)"
  else
    add_summary "${label}not present"
  fi
}

unregister_claude_code() {
  local label="claude-code:    "
  if [ "$DO_CC" = 0 ]; then add_summary "${label}left alone (flag)"; return; fi
  if ! command -v claude >/dev/null 2>&1; then add_summary "${label}skipped ('claude' not on PATH)"; return; fi
  if [ "$DRY" = 1 ]; then
    say "[dry-run] claude mcp remove -s user $NAME"
    add_summary "${label}would be unregistered (dry-run)"
    return
  fi
  if claude mcp remove -s user "$NAME" >/dev/null 2>&1; then
    add_summary "${label}unregistered"
  else
    add_summary "${label}nothing to remove (or claude mcp remove failed)"
  fi
}

unregister_claude_desktop() {
  local label="claude-desktop: "
  if [ "$DO_CD" = 0 ]; then add_summary "${label}left alone (flag)"; return; fi
  if [ ! -f "$DESKTOP_CFG" ]; then add_summary "${label}nothing to do (no $DESKTOP_CFG)"; return; fi
  edit_config json remove "$DESKTOP_CFG" || true
  case "$EDIT_STATUS" in
    changed) add_summary "${label}entry removed" ;;
    would-change) add_summary "${label}entry would be removed (dry-run)" ;;
    unchanged) add_summary "${label}no entry present" ;;
    *) add_summary "${label}FAILED (see messages above)" ;;
  esac
}

unregister_codex() {
  local label="codex:          "
  if [ "$DO_CX" = 0 ]; then add_summary "${label}left alone (flag)"; return; fi
  if [ ! -f "$CODEX_CFG" ]; then add_summary "${label}nothing to do (no $CODEX_CFG)"; return; fi
  edit_config toml remove "$CODEX_CFG" || true
  case "$EDIT_STATUS" in
    changed) add_summary "${label}table removed" ;;
    would-change) add_summary "${label}table would be removed (dry-run)" ;;
    unchanged) add_summary "${label}no table present" ;;
    *) add_summary "${label}FAILED (see messages above)" ;;
  esac
}

remove_skill() {
  local label="skill:          "
  if [ "$DO_SKILL" = 0 ]; then add_summary "${label}left alone (flag)"; return; fi
  if [ -f "$SKILL_DST/SKILL.md" ] && grep -q '^name: steel-hand' "$SKILL_DST/SKILL.md"; then
    run rm -rf "$SKILL_DST"
    add_summary "${label}removed $SKILL_DST"
  else
    add_summary "${label}not present"
  fi
}

purge_data() {
  local label="data:           "
  local dirs=("$CONFIG_HOME/steel-hand" "$STATE_HOME/steel-hand")
  # the code may write below the default locations whatever XDG_* says: cover both
  [ "$HOME/.config/steel-hand" = "$CONFIG_HOME/steel-hand" ] || dirs+=("$HOME/.config/steel-hand")
  [ "$HOME/.local/state/steel-hand" = "$STATE_HOME/steel-hand" ] || dirs+=("$HOME/.local/state/steel-hand")
  if [ "$PURGE" = 1 ]; then
    run rm -rf "${dirs[@]}"
    add_summary "${label}purged (kill-switch file, calibration, action log, server log)"
  else
    add_summary "${label}kept (${dirs[*]}; --purge to delete)"
  fi
}

udev_removal() {
  local label="udev:           "
  local cmds
  cmds="sudo rm -f $RULE_DST $MODLOAD_DST $MODLOAD_LEGACY
  sudo udevadm control --reload-rules"
  if [ ! -e "$RULE_DST" ] && [ ! -e "$MODLOAD_DST" ] && [ ! -e "$MODLOAD_LEGACY" ]; then
    add_summary "${label}no system files to remove"
    return
  fi
  if [ "$DO_UDEV" = 1 ]; then
    run sudo rm -f "$RULE_DST" "$MODLOAD_DST" "$MODLOAD_LEGACY"
    run sudo udevadm control --reload-rules
    add_summary "${label}rule and modules-load entry removed"
  else
    add_summary "${label}system files remain (use --udev, or run the command below)"
    add_note "To remove the udev rule and boot-time module entry:
    $cmds"
  fi
}

# --------------------------------------------------------------------------- main
main() {
  parse_args "$@"
  setup_paths
  if [ -x /usr/bin/python3 ]; then EDIT_PY=/usr/bin/python3; else EDIT_PY="$(command -v python3 || true)"; fi
  [ -n "$EDIT_PY" ] || die "python3 not found"

  if [ "$MODE" = install ]; then
    check_requirements
    install_copy
    register_claude_code
    register_claude_desktop
    register_codex
    install_skill
    gnome_extension_step
    uinput_step
    selftest_step
  else
    unregister_claude_code
    unregister_claude_desktop
    unregister_codex
    remove_skill
    remove_gnome_extension
    unlink_launcher
    purge_data
    udev_removal
    safe_remove_install_dir
  fi
  print_summary
}

main "$@"; exit $?
