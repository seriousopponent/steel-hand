"""Tests for install.sh / uninstall.sh, run entirely inside a temporary HOME.

Nothing here touches the real ~/.config/Claude, ~/.codex or ~/.claude, and the
real `claude` is never executed: a fake `claude` (and `sudo`) that only record
their argv are placed first on PATH.

    cd "<root>" && python3 -m unittest tests.test_install -v
"""
import glob
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

try:
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DESKTOP_JSON = {
    "theme": "dark",
    "locale": "tr-TR",
    "note": "Merhaba üğşıöç ☃ \U0001F600",
    "preferences": {"menuBarEnabled": False, "list": [1, 2.5, None, True]},
    "mcpServers": {
        "other": {"command": "/usr/bin/other", "args": ["--x", "ü"], "env": {"A": "b"}},
    },
}

CODEX_TOML = '''\
# Codex config (fabricated, modelled on a real one)
model = "gpt-test"
model_reasoning_effort = "medium"

[marketplaces.openai-bundled]
source_type = "local"
source = "/home/u/.codex/.tmp/bundled-marketplaces/openai-bundled"

[plugins."documents@openai-primary-runtime"]
enabled = true

[plugins."pdf@openai-primary-runtime"]
enabled = false  # keep off

[mcp_servers.node_repl]
args = []
command = "/usr/lib/chatgpt/resources/cua_node/bin/node_repl"
env_vars = ["A", "B"]
startup_timeout_sec = 120

[mcp_servers.node_repl.env]
NODE_REPL_PATH = "/usr/bin/node"
NOTE = """
[mcp_servers.steel-hand]
this line lives inside a multi-line string
"""
LIST = [
  "x",
]

# a comment between tables
[mcp_servers.other]
command = "other"
args = [
    "a",
    "b",
]

[projects."/path with spaces/GTA VI"]
trust_level = "trusted"

[desktop]
theme = "x"
'''


def snapshot(base):
    out = {}
    for dp, dns, fns in os.walk(base):
        for n in dns + fns:
            p = os.path.join(dp, n)
            rel = os.path.relpath(p, base)
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                out[rel] = ("link", os.readlink(p))
            elif stat.S_ISDIR(st.st_mode):
                out[rel] = ("dir", stat.S_IMODE(st.st_mode))
            else:
                with open(p, "rb") as f:
                    out[rel] = ("file", stat.S_IMODE(st.st_mode), f.read())
    return out


class InstallBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sh-install-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home dir")
        os.makedirs(self.home)
        self.fakebin = os.path.join(self.tmp, "fakebin")
        os.makedirs(self.fakebin)
        self.claude_log = os.path.join(self.tmp, "claude.log")
        self.sudo_log = os.path.join(self.tmp, "sudo.log")
        self._fake("claude", self.claude_log)
        self._fake("sudo", self.sudo_log)
        # a source tree in a path with spaces
        self.src = os.path.join(self.tmp, "source tree with spaces")
        self._copy_source(self.src)
        self.uinput_dev = os.path.join(self.tmp, "fake-uinput")
        open(self.uinput_dev, "w").close()

    def _fake(self, name, log):
        p = os.path.join(self.fakebin, name)
        with open(p, "w") as f:
            f.write('#!/bin/bash\nprintf "%%s\\0" "$@" >> %s\nprintf "\\n" >> %s\nexit 0\n' % (
                _sq(log), _sq(log)))
        os.chmod(p, 0o755)

    def _copy_source(self, dst):
        os.makedirs(dst)
        for item in ("install.sh", "uninstall.sh", "README.md", "README.tr.md", "LICENSE"):
            s = os.path.join(ROOT, item)
            if os.path.exists(s):
                shutil.copy2(s, dst)
        for d in ("steelhand", "bin", "skills", "packaging", "extensions"):
            s = os.path.join(ROOT, d)
            if os.path.isdir(s):
                shutil.copytree(s, os.path.join(dst, d), ignore=shutil.ignore_patterns("__pycache__"))
        os.makedirs(os.path.join(dst, "tests"), exist_ok=True)
        open(os.path.join(dst, "tests", "marker.py"), "w").close()
        os.makedirs(os.path.join(dst, "steelhand", "__pycache__"), exist_ok=True)
        open(os.path.join(dst, "steelhand", "__pycache__", "x.pyc"), "w").close()

    # ---- fabricated client state
    @property
    def desktop_cfg(self):
        return os.path.join(self.home, ".config", "Claude", "claude_desktop_config.json")

    @property
    def codex_cfg(self):
        return os.path.join(self.home, ".codex", "config.toml")

    def make_desktop(self, mode=0o600):
        os.makedirs(os.path.dirname(self.desktop_cfg))
        text = json.dumps(DESKTOP_JSON, indent=2, ensure_ascii=False) + "\n"
        with open(self.desktop_cfg, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(self.desktop_cfg, mode)
        return text

    def make_codex(self, mode=0o600, text=CODEX_TOML):
        os.makedirs(os.path.dirname(self.codex_cfg))
        with open(self.codex_cfg, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(self.codex_cfg, mode)
        return text

    def make_claude_dir(self):
        os.makedirs(os.path.join(self.home, ".claude"))

    # ---- running
    def env(self, with_fake_claude=True, **extra):
        e = {k: v for k, v in os.environ.items()
             if not k.startswith(("XDG_", "CODEX_", "STEELHAND")) and k != "HOME"}
        e["HOME"] = self.home
        e["STEELHAND_INSTALL_UINPUT_DEV"] = self.uinput_dev
        base = "/usr/bin:/bin"
        e["PATH"] = (self.fakebin + os.pathsep + base) if with_fake_claude else base
        e.update(extra)
        return e

    def run_script(self, script, *args, cwd=None, env=None, ok=True, src=None):
        src = src or self.src
        r = subprocess.run(["bash", os.path.join(src, script), *args], cwd=cwd or self.tmp,
                           env=env or self.env(), stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=120)
        if ok and r.returncode != 0:
            self.fail("%s %s failed (%d)\nSTDOUT:\n%s\nSTDERR:\n%s" % (script, args, r.returncode, r.stdout, r.stderr))
        return r

    def install(self, *args, **kw):
        return self.run_script("install.sh", "--no-selftest", *args, **kw)

    def uninstall(self, *args, **kw):
        return self.run_script("uninstall.sh", *args, **kw)

    # ---- inspection
    @property
    def launcher(self):
        return os.path.join(self.home, ".local", "share", "steel-hand", "bin", "steel-hand")

    def claude_calls(self):
        if not os.path.exists(self.claude_log):
            return []
        with open(self.claude_log) as f:
            data = f.read()
        calls = []
        for chunk in data.split("\n"):
            if chunk:
                calls.append([a for a in chunk.split("\0") if a != ""])
        return calls

    def backups(self, path):
        return sorted(glob.glob(path + ".bak-steel-hand-*"))

    def load_desktop(self):
        with open(self.desktop_cfg, encoding="utf-8") as f:
            return json.load(f)

    def load_codex(self):
        with open(self.codex_cfg, "rb") as f:
            return tomllib.loads(f.read().decode("utf-8"))


def _sq(s):
    return "'" + s.replace("'", "'\\''") + "'"


class TestInstall(InstallBase):
    def test_full_install(self):
        orig_desktop = self.make_desktop()
        orig_codex = self.make_codex()
        self.make_claude_dir()
        r = self.install()
        launcher = self.launcher

        # installed copy
        self.assertTrue(os.access(launcher, os.X_OK))
        root = os.path.dirname(os.path.dirname(launcher))
        self.assertTrue(os.path.isdir(os.path.join(root, "steelhand")))
        self.assertFalse(os.path.exists(os.path.join(root, "tests")))
        self.assertEqual([], glob.glob(os.path.join(root, "**", "__pycache__"), recursive=True))
        link = os.path.join(self.home, ".local", "bin", "steel-hand")
        self.assertTrue(os.path.islink(link))
        self.assertEqual(launcher, os.readlink(link))
        self.assertIn("restart claude desktop", r.stdout.lower())
        self.assertIn("How to try it:", r.stdout)
        self.assertIn("take a screenshot", r.stdout)
        self.assertIn("Stop", r.stdout)
        self.assertIn(os.path.join(self.home, ".config", "steel-hand", "STOP"), r.stdout)
        self.assertIn("installed copy verified: steel-hand ", r.stdout)

        # Claude Code
        calls = self.claude_calls()
        self.assertIn(["mcp", "remove", "-s", "user", "steel-hand"], calls)
        self.assertIn(["mcp", "add", "-s", "user", "steel-hand", "--", launcher], calls)

        # Claude Desktop
        d = self.load_desktop()
        expected = json.loads(json.dumps(DESKTOP_JSON))
        expected["mcpServers"]["steel-hand"] = {"command": launcher, "args": []}
        self.assertEqual(expected, d)
        self.assertEqual("Merhaba üğşıöç ☃ \U0001F600", d["note"])
        self.assertEqual(0o600, stat.S_IMODE(os.stat(self.desktop_cfg).st_mode))
        bk = self.backups(self.desktop_cfg)
        self.assertEqual(1, len(bk))
        with open(bk[0], encoding="utf-8") as f:
            self.assertEqual(orig_desktop, f.read())

        # Codex
        with open(self.codex_cfg, encoding="utf-8") as f:
            new_text = f.read()
        self.assertTrue(new_text.startswith(orig_codex), "existing text must be untouched (append only)")
        self.assertEqual(1, new_text.count("[mcp_servers.steel-hand]\ncommand"))
        if tomllib:
            before = tomllib.loads(orig_codex)
            after = self.load_codex()
            before["mcp_servers"]["steel-hand"] = {"command": launcher, "args": [],
                                                   "startup_timeout_sec": 30, "tool_timeout_sec": 150}
            self.assertEqual(before, after)
        self.assertEqual(0o600, stat.S_IMODE(os.stat(self.codex_cfg).st_mode))
        bk = self.backups(self.codex_cfg)
        self.assertEqual(1, len(bk))
        with open(bk[0], encoding="utf-8") as f:
            self.assertEqual(orig_codex, f.read())

        # skill
        skill = os.path.join(self.home, ".claude", "skills", "steel-hand", "SKILL.md")
        self.assertTrue(os.path.isfile(skill))

    def test_idempotent(self):
        self.make_desktop()
        self.make_codex()
        self.make_claude_dir()
        self.install()
        d1 = open(self.desktop_cfg, "rb").read()
        c1 = open(self.codex_cfg, "rb").read()
        r = self.install()
        self.assertEqual(d1, open(self.desktop_cfg, "rb").read())
        self.assertEqual(c1, open(self.codex_cfg, "rb").read())
        self.assertEqual(1, len(self.backups(self.desktop_cfg)))
        self.assertEqual(1, len(self.backups(self.codex_cfg)))
        self.assertEqual(1, c1.decode().count("[mcp_servers.steel-hand]\ncommand"))
        self.assertIn("already up to date", r.stdout)
        self.assertEqual(stat.S_IMODE(os.stat(self.codex_cfg).st_mode), 0o600)

    def test_codex_replaces_stale_entry_in_place(self):
        stale = CODEX_TOML.replace(
            "# a comment between tables\n",
            '[mcp_servers.steel-hand]  # old\ncommand = "/old/path"\nargs = ["x"]\nstartup_timeout_sec = 5\n\n'
            "# a comment between tables\n")
        self.make_codex(text=stale)
        self.install()
        with open(self.codex_cfg, encoding="utf-8") as f:
            new_text = f.read()
        # one occurrence is the lookalike inside the multi-line string of the fixture
        self.assertEqual(stale.count("[mcp_servers.steel-hand]"), new_text.count("[mcp_servers.steel-hand]"))
        self.assertNotIn("/old/path", new_text)
        # everything outside the replaced block is byte-identical
        head, _, tail = stale.rpartition("[mcp_servers.steel-hand]  # old")
        _, _, stale_tail = tail.partition("[mcp_servers.other]")
        self.assertTrue(new_text.startswith(head))
        self.assertTrue(new_text.endswith("\n[mcp_servers.other]" + stale_tail))
        if tomllib:
            after = self.load_codex()
            self.assertEqual(self.launcher, after["mcp_servers"]["steel-hand"]["command"])
            self.assertEqual(150, after["mcp_servers"]["steel-hand"]["tool_timeout_sec"])
            self.assertEqual(30, after["mcp_servers"]["steel-hand"]["startup_timeout_sec"])
            self.assertEqual([], after["mcp_servers"]["steel-hand"]["args"])

    # ---- installed copy
    def test_installed_copy_is_complete_and_runs(self):
        self.install("--only", "codex")
        root = os.path.dirname(os.path.dirname(self.launcher))
        src_mods = sorted(os.path.basename(p) for p in glob.glob(os.path.join(ROOT, "steelhand", "*.py")))
        inst_mods = sorted(os.path.basename(p) for p in glob.glob(os.path.join(root, "steelhand", "*.py")))
        self.assertEqual(src_mods, inst_mods)
        for must in ("server.py", "input.py", "indicator.py", "_wl.py", "_x11.py", "env.py", "xtest.py",
                     "calibrate.py", "keymap.py", "uinput.py", "screen.py", "clipboard.py", "apps.py", "__main__.py"):
            self.assertIn(must, inst_mods)
        for rel in ("bin/steel-hand", "packaging/60-steel-hand-uinput.rules", "skills/steel-hand/SKILL.md",
                    "README.md", "README.tr.md", "LICENSE", "install.sh", "uninstall.sh"):
            self.assertTrue(os.path.exists(os.path.join(root, rel)), rel)
        r = subprocess.run([self.launcher, "--version"], cwd="/", env=self.env(), capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(0, r.returncode, r.stderr)
        self.assertRegex(r.stdout.strip(), r"^steel-hand \d+\.\d+\.\d+")
        # runs from the installed copy, not from the source tree
        self.assertEqual([], glob.glob(os.path.join(root, "**", "__pycache__"), recursive=True))

    # ---- requirement warnings
    def test_missing_cairo_is_a_warning_not_a_failure(self):
        block = os.path.join(self.tmp, "blockcairo")
        os.makedirs(block)
        with open(os.path.join(block, "cairo.py"), "w") as f:
            f.write('raise ImportError("cairo blocked by test")\n')
        r = self.install("--only", "codex", env=self.env(PYTHONPATH=block))
        self.assertEqual(0, r.returncode)
        self.assertIn("pycairo", r.stderr)
        self.assertIn("overlay", r.stderr)
        self.assertIn("python3-cairo", r.stdout)
        self.assertTrue(os.access(self.launcher, os.X_OK))

    def test_missing_gi_cairo_bridge_is_a_warning(self):
        # Debian 12 Plasma live: python3-cairo installed but python3-gi-cairo not -> the X11 overlay
        # could not draw; the installer said nothing
        block = os.path.join(self.tmp, "blockgicairo")
        os.makedirs(block)
        with open(os.path.join(block, "sitecustomize.py"), "w") as f:
            f.write('import sys\nsys.modules["gi._gi_cairo"] = None\n')
        r = self.install("--only", "codex", env=self.env(PYTHONPATH=block))
        self.assertEqual(0, r.returncode)
        self.assertIn("python3-gi-cairo", r.stderr)
        self.assertIn("python3-gi-cairo", r.stdout)
        self.assertTrue(os.access(self.launcher, os.X_OK))

    def test_cairo_present_no_overlay_warning(self):
        try:
            subprocess.run(["/usr/bin/python3", "-c", "import cairo, gi; gi.require_version('Gtk','3.0'); "
                            "from gi.repository import Gtk"], check=True, capture_output=True)
        except (subprocess.CalledProcessError, OSError):
            self.skipTest("pycairo / Gtk 3 typelib not available here")
        r = self.install("--only", "codex")
        self.assertNotIn("pycairo", r.stderr)

    def test_unsupported_architecture_warns(self):
        p = os.path.join(self.fakebin, "uname")
        with open(p, "w") as f:
            f.write('#!/bin/bash\ncase "$1" in -s) echo Linux;; -m) echo ppc64le;; *) echo Linux;; esac\n')
        os.chmod(p, 0o755)
        r = self.install("--only", "codex")
        self.assertIn("x86_64 and aarch64", r.stderr)

    # ---- codex: user keys survive a re-install
    def test_codex_user_keys_survive_reinstall(self):
        stale = CODEX_TOML.replace(
            "# a comment between tables\n",
            '[mcp_servers.steel-hand]  # old\ncommand = "/old/path"\nargs = [\n  "x",\n  "y",\n]\n'
            'enabled = false  # user switched it off\n'
            'startup_timeout_sec = 5\ntool_timeout_sec = 1\n'
            '# keep this note\nenv_vars = [\n  "A",\n  "B",\n]\n'
            'notes = """\nmulti\nline\n"""\n\n'
            '[mcp_servers.steel-hand.env]\nSTEELHAND_INDICATOR = "notify"\n\n'
            "# a comment between tables\n")
        self.make_codex(text=stale)
        self.install("--only", "codex")
        after = self.load_codex()["mcp_servers"]["steel-hand"]
        self.assertEqual(self.launcher, after["command"])
        self.assertEqual([], after["args"])
        self.assertEqual(30, after["startup_timeout_sec"])
        self.assertEqual(150, after["tool_timeout_sec"])
        self.assertIs(False, after["enabled"])
        self.assertEqual(["A", "B"], after["env_vars"])
        self.assertEqual("multi\nline\n", after["notes"])
        self.assertEqual({"STEELHAND_INDICATOR": "notify"}, after["env"])
        text = open(self.codex_cfg, encoding="utf-8").read()
        self.assertIn("# keep this note", text)
        self.assertNotIn("/old/path", text)
        # second run: nothing changes, no extra backup
        before = open(self.codex_cfg, "rb").read()
        nb = len(self.backups(self.codex_cfg))
        r = self.install("--only", "codex")
        self.assertEqual(before, open(self.codex_cfg, "rb").read())
        self.assertEqual(nb, len(self.backups(self.codex_cfg)))
        self.assertIn("already up to date", r.stdout)
        # uninstall removes the table including the user's extra keys
        self.uninstall("--only", "codex")
        self.assertNotIn("steel-hand", self.load_codex().get("mcp_servers", {}))

    def test_codex_enabled_false_alone_survives(self):
        self.make_codex(text='[mcp_servers.steel-hand]\ncommand = "/x"\nargs = []\nenabled = false\n')
        self.install("--only", "codex")
        t = self.load_codex()["mcp_servers"]["steel-hand"]
        self.assertIs(False, t["enabled"])
        self.assertEqual(self.launcher, t["command"])

    def test_dry_run_changes_nothing(self):
        self.make_desktop()
        self.make_codex()
        self.make_claude_dir()
        before = snapshot(self.home)
        r = self.install("--dry-run", "--udev")
        self.assertEqual(before, snapshot(self.home))
        self.assertFalse(os.path.exists(self.claude_log))
        self.assertFalse(os.path.exists(self.sudo_log), "sudo must not run under --dry-run")
        self.assertIn("[dry-run]", r.stdout)
        self.assertIn("sudo udevadm trigger --name-match=uinput", r.stdout)
        self.assertIn("claude mcp add -s user steel-hand --", r.stdout)

    def test_flags(self):
        self.make_desktop()
        self.make_codex()
        self.make_claude_dir()
        orig_d, orig_c = open(self.desktop_cfg, "rb").read(), open(self.codex_cfg, "rb").read()

        self.install("--only", "claude-code", "--no-skill")
        self.assertTrue(self.claude_calls())
        self.assertEqual(orig_d, open(self.desktop_cfg, "rb").read())
        self.assertEqual(orig_c, open(self.codex_cfg, "rb").read())
        self.assertFalse(os.path.exists(os.path.join(self.home, ".claude", "skills")))

        os.remove(self.claude_log)
        self.install("--only", "codex")
        self.assertFalse(os.path.exists(self.claude_log))
        self.assertEqual(orig_d, open(self.desktop_cfg, "rb").read())
        self.assertNotEqual(orig_c, open(self.codex_cfg, "rb").read())

        self.install("--only", "claude-desktop")
        self.assertIn("steel-hand", self.load_desktop()["mcpServers"])

    def test_no_flags_skip_each_client(self):
        self.make_desktop()
        self.make_codex()
        orig_d, orig_c = open(self.desktop_cfg, "rb").read(), open(self.codex_cfg, "rb").read()
        self.install("--no-claude-desktop", "--no-codex", "--no-claude-code")
        self.assertEqual(orig_d, open(self.desktop_cfg, "rb").read())
        self.assertEqual(orig_c, open(self.codex_cfg, "rb").read())
        self.assertFalse(os.path.exists(self.claude_log))

    def test_absent_clients_are_skipped(self):
        r = self.install(env=self.env(with_fake_claude=False))
        if shutil.which("claude", path="/usr/bin:/bin"):
            self.skipTest("a real claude is on the minimal PATH")
        self.assertIn("skipped ('claude' not on PATH)", r.stdout)
        self.assertIn("Claude Desktop not installed", r.stdout)
        self.assertIn("no %s" % self.codex_cfg, r.stdout)
        self.assertFalse(os.path.exists(self.desktop_cfg))
        self.assertFalse(os.path.exists(self.codex_cfg))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".claude")))
        self.assertTrue(os.access(self.launcher, os.X_OK))

    def test_claude_dir_exists_without_config_creates_it(self):
        os.makedirs(os.path.join(self.home, ".config", "Claude"))
        self.install()
        self.assertEqual({"mcpServers": {"steel-hand": {"command": self.launcher, "args": []}}},
                         self.load_desktop())
        self.assertEqual(0o600, stat.S_IMODE(os.stat(self.desktop_cfg).st_mode))
        self.assertEqual([], self.backups(self.desktop_cfg))

    def test_invalid_desktop_json_left_untouched(self):
        os.makedirs(os.path.dirname(self.desktop_cfg))
        with open(self.desktop_cfg, "w") as f:
            f.write("{ not json")
        r = self.install()
        self.assertEqual("{ not json", open(self.desktop_cfg).read())
        self.assertEqual([], self.backups(self.desktop_cfg))
        self.assertIn("FAILED", r.stdout)

    def test_codex_multiline_string_lookalike_header(self):
        # The fabricated config already embeds '[mcp_servers.steel-hand]' inside a multi-line
        # string; installing must append a real table rather than "replace" the fake one.
        text = self.make_codex()
        self.install("--only", "codex")
        with open(self.codex_cfg, encoding="utf-8") as f:
            new = f.read()
        self.assertTrue(new.startswith(text))
        self.assertEqual(self.launcher, self.load_codex()["mcp_servers"]["steel-hand"]["command"])
        self.assertIn("this line lives inside a multi-line string", self.load_codex()["mcp_servers"]["node_repl"]["env"]["NOTE"])

    def test_codex_without_trailing_newline(self):
        self.make_codex(text='[desktop]\ntheme = "x"')
        self.install("--only", "codex")
        self.assertEqual("x", self.load_codex()["desktop"]["theme"])
        self.assertEqual(self.launcher, self.load_codex()["mcp_servers"]["steel-hand"]["command"])

    def test_symlinked_config_is_followed(self):
        os.makedirs(os.path.dirname(self.codex_cfg))
        real = os.path.join(self.tmp, "dotfiles-config.toml")
        with open(real, "w") as f:
            f.write(CODEX_TOML)
        os.symlink(real, self.codex_cfg)
        self.install("--only", "codex")
        self.assertTrue(os.path.islink(self.codex_cfg))
        self.assertIn("[mcp_servers.steel-hand]", open(real).read())

    def test_dev_mode_links_checkout(self):
        self.make_desktop()
        self.install("--dev", "--only", "claude-desktop")
        launcher = os.path.join(self.src, "bin", "steel-hand")
        self.assertEqual(launcher, self.load_desktop()["mcpServers"]["steel-hand"]["command"])
        self.assertFalse(os.path.exists(os.path.join(self.home, ".local", "share", "steel-hand")))
        self.assertEqual(launcher, os.readlink(os.path.join(self.home, ".local", "bin", "steel-hand")))

    def test_xdg_and_codex_home_overrides(self):
        cx = os.path.join(self.tmp, "custom codex")
        os.makedirs(cx)
        with open(os.path.join(cx, "config.toml"), "w") as f:
            f.write(CODEX_TOML)
        data = os.path.join(self.tmp, "xdg data")
        conf = os.path.join(self.tmp, "xdg conf")
        os.makedirs(os.path.join(conf, "Claude"))
        e = self.env(CODEX_HOME=cx, XDG_DATA_HOME=data, XDG_CONFIG_HOME=conf)
        self.install(env=e)
        launcher = os.path.join(data, "steel-hand", "bin", "steel-hand")
        self.assertTrue(os.access(launcher, os.X_OK))
        with open(os.path.join(cx, "config.toml")) as f:
            self.assertIn(launcher, f.read())
        with open(os.path.join(conf, "Claude", "claude_desktop_config.json")) as f:
            self.assertEqual(launcher, json.load(f)["mcpServers"]["steel-hand"]["command"])

    def test_uinput_instructions_and_no_sudo_without_flag(self):
        os.remove(self.uinput_dev)  # missing device -> not writable
        r = self.install()
        self.assertIn("sudo udevadm control --reload-rules && sudo udevadm trigger --name-match=uinput", r.stdout)
        self.assertIn("sudo modprobe uinput", r.stdout)
        self.assertIn("60-steel-hand-uinput.rules", r.stdout)
        self.assertIn("/etc/modules-load.d/steel-hand.conf", r.stdout)
        self.assertFalse(os.path.exists(self.sudo_log))

    def test_uinput_writable_no_instructions(self):
        r = self.install()
        self.assertNotIn("sudo udevadm", r.stdout)

    def test_udev_flag_runs_sudo(self):
        rule_dir = os.path.join(self.src, "packaging")
        os.makedirs(rule_dir, exist_ok=True)
        rule = os.path.join(rule_dir, "60-steel-hand-uinput.rules")
        if not os.path.exists(rule):
            with open(rule, "w") as f:
                f.write('KERNEL=="uinput", TAG+="uaccess"\n')
        self.install("--udev", "--only", "codex")
        with open(self.sudo_log) as f:
            log = f.read().replace("\0", " ")
        self.assertIn("modprobe uinput", log)
        self.assertIn("udevadm trigger --name-match=uinput", log)
        self.assertIn("/etc/udev/rules.d/60-steel-hand-uinput.rules", log)

    def test_help_and_bad_option(self):
        r = self.run_script("install.sh", "--help")
        self.assertIn("--dry-run", r.stdout)
        r = self.run_script("uninstall.sh", "--help")
        self.assertIn("--purge", r.stdout)
        r = self.run_script("install.sh", "--bogus", ok=False)
        self.assertNotEqual(0, r.returncode)

    def test_works_from_other_cwd_and_real_root(self):
        # the real project root (which has spaces in its path) can be used as the source
        self.make_desktop()
        self.install("--only", "claude-desktop", src=ROOT, cwd="/")
        self.assertEqual(self.launcher, self.load_desktop()["mcpServers"]["steel-hand"]["command"])


class TestUninstall(InstallBase):
    def test_uninstall_restores_equivalence(self):
        orig_desktop = self.make_desktop()
        orig_codex = self.make_codex()
        self.make_claude_dir()
        self.install()
        state = os.path.join(self.home, ".local", "state", "steel-hand")
        conf = os.path.join(self.home, ".config", "steel-hand")
        os.makedirs(state)
        os.makedirs(conf)
        open(os.path.join(state, "actions.log"), "w").write("x\n")
        open(os.path.join(conf, "STOP"), "w").close()
        os.remove(self.claude_log)

        r = self.uninstall()
        self.assertEqual(orig_codex, open(self.codex_cfg, encoding="utf-8").read())
        self.assertEqual(json.loads(orig_desktop), self.load_desktop())
        self.assertEqual(0o600, stat.S_IMODE(os.stat(self.desktop_cfg).st_mode))
        self.assertEqual(0o600, stat.S_IMODE(os.stat(self.codex_cfg).st_mode))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".local", "share", "steel-hand")))
        self.assertFalse(os.path.lexists(os.path.join(self.home, ".local", "bin", "steel-hand")))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".claude", "skills", "steel-hand")))
        self.assertIn(["mcp", "remove", "-s", "user", "steel-hand"], self.claude_calls())
        self.assertTrue(os.path.exists(os.path.join(state, "actions.log")), "logs kept without --purge")
        self.assertTrue(os.path.exists(os.path.join(conf, "STOP")))
        self.assertFalse(os.path.exists(self.sudo_log))
        self.assertIn("udev", r.stdout.lower() if os.path.exists("/etc/udev/rules.d/60-steel-hand-uinput.rules") else "udev")

        # second uninstall is a no-op
        self.uninstall()
        self.assertEqual(orig_codex, open(self.codex_cfg, encoding="utf-8").read())

    def test_purge(self):
        state = os.path.join(self.home, ".local", "state", "steel-hand")
        conf = os.path.join(self.home, ".config", "steel-hand")
        os.makedirs(state)
        os.makedirs(conf)
        open(os.path.join(state, "actions.log"), "w").write("x\n")
        self.install()
        self.uninstall("--purge")
        self.assertFalse(os.path.exists(state))
        self.assertFalse(os.path.exists(conf))

    def test_purge_honours_xdg_dirs(self):
        conf = os.path.join(self.tmp, "xdg conf")
        state = os.path.join(self.tmp, "xdg state")
        e = self.env(XDG_CONFIG_HOME=conf, XDG_STATE_HOME=state)
        os.makedirs(os.path.join(conf, "steel-hand"))
        os.makedirs(os.path.join(state, "steel-hand"))
        open(os.path.join(conf, "steel-hand", "STOP"), "w").close()
        open(os.path.join(conf, "steel-hand", "calibration.json"), "w").write("{}")
        open(os.path.join(state, "steel-hand", "actions.log"), "w").write("x\n")
        os.makedirs(os.path.join(conf, "other"))
        self.install(env=e)
        self.uninstall(env=e)
        self.assertTrue(os.path.exists(os.path.join(conf, "steel-hand", "STOP")))
        self.uninstall("--purge", env=e)
        self.assertFalse(os.path.exists(os.path.join(conf, "steel-hand")))
        self.assertFalse(os.path.exists(os.path.join(state, "steel-hand")))
        self.assertTrue(os.path.isdir(os.path.join(conf, "other")), "only steel-hand dirs are removed")

    def test_uninstall_dry_run_changes_nothing(self):
        self.make_desktop()
        self.make_codex()
        self.make_claude_dir()
        self.install()
        before = snapshot(self.home)
        self.uninstall("--dry-run", "--purge")
        self.assertEqual(before, snapshot(self.home))

    def test_uninstall_flags_leave_clients_alone(self):
        self.make_codex()
        self.install("--only", "codex")
        mid = open(self.codex_cfg, "rb").read()
        self.uninstall("--no-codex")
        self.assertEqual(mid, open(self.codex_cfg, "rb").read())
        self.assertFalse(os.path.exists(os.path.join(self.home, ".local", "share", "steel-hand")))

    def test_uninstall_keeps_foreign_entries_and_dev_checkout(self):
        self.make_desktop()
        self.install("--dev", "--only", "claude-desktop")
        self.uninstall()
        self.assertEqual(DESKTOP_JSON["mcpServers"], self.load_desktop()["mcpServers"])
        self.assertTrue(os.path.isfile(os.path.join(self.src, "bin", "steel-hand")), "checkout must survive")
        self.assertFalse(os.path.lexists(os.path.join(self.home, ".local", "bin", "steel-hand")))

    def test_uninstall_codex_table_with_trailing_content(self):
        # steel-hand table in the middle of the file, with a blank line either side
        mid = CODEX_TOML.replace(
            "# a comment between tables\n",
            '[mcp_servers.steel-hand]\ncommand = "/x"\nargs = []\n\n# a comment between tables\n')
        self.make_codex(text=mid)
        self.uninstall("--only", "codex")
        self.assertEqual(CODEX_TOML, open(self.codex_cfg, encoding="utf-8").read())


if __name__ == "__main__":
    unittest.main()


class GnomeExtensionInstall(InstallBase):
    """--gnome-extension (opt-in only): copies the extension, enables it through fakes of gsettings /
    gnome-extensions (the real ones are never run), and uninstall removes it again."""
    UUID = "steel-hand@steelhand.local"

    def setUp(self):
        super().setUp()
        self.gs_state = os.path.join(self.tmp, "gsettings-enabled")
        with open(self.gs_state, "w") as f:
            f.write("['other@x.org']")
        self.gs_log = os.path.join(self.tmp, "gsettings.log")
        gs = os.path.join(self.fakebin, "gsettings")
        with open(gs, "w") as f:
            f.write('#!/bin/bash\necho "$*" >> %s\n'
                    'if [ "$1 $3" = "get enabled-extensions" ]; then cat %s; echo; exit 0; fi\n'
                    'if [ "$1 $3" = "set enabled-extensions" ]; then printf "%%s" "$4" > %s; exit 0; fi\n'
                    'if [ "$1 $3" = "get disable-user-extensions" ]; then echo false; exit 0; fi\nexit 1\n'
                    % (_sq(self.gs_log), _sq(self.gs_state), _sq(self.gs_state)))
        os.chmod(gs, 0o755)
        ge = os.path.join(self.fakebin, "gnome-extensions")
        with open(ge, "w") as f:       # like a running shell that does not know a just-copied extension yet
            f.write('#!/bin/bash\necho "Extension does not exist" >&2\nexit 2\n')
        os.chmod(ge, 0o755)
        self.dst = os.path.join(self.home, ".local", "share", "gnome-shell", "extensions", self.UUID)

    def enabled(self):
        with open(self.gs_state) as f:
            return f.read()

    def test_not_installed_without_the_flag(self):
        self.install()
        self.assertFalse(os.path.exists(self.dst))
        self.assertFalse(os.path.exists(self.gs_log))

    def test_install_enable_and_uninstall(self):
        r = self.install("--gnome-extension")
        self.assertTrue(os.path.isfile(os.path.join(self.dst, "metadata.json")))
        self.assertTrue(os.path.isfile(os.path.join(self.dst, "extension.js")))
        self.assertEqual(self.enabled(), "['other@x.org', '%s']" % self.UUID)
        self.assertIn("log out and back in", r.stdout)
        self.install("--gnome-extension")                       # idempotent: listed once
        self.assertEqual(self.enabled().count(self.UUID), 1)
        self.uninstall()
        self.assertFalse(os.path.exists(self.dst))
        self.assertEqual(self.enabled(), "['other@x.org']")

    def test_dry_run_changes_nothing(self):
        r = self.install("--gnome-extension", "--dry-run")
        self.assertFalse(os.path.exists(self.dst))
        self.assertEqual(self.enabled(), "['other@x.org']")
        self.assertIn("[dry-run]", r.stdout)


class GnomeExtensionSource(unittest.TestCase):
    """The extension exposes exactly four methods and no way to run code."""
    DIR = os.path.join(ROOT, "extensions", "gnome", "steel-hand@steelhand.local")

    def test_interface_is_minimal(self):
        import re
        from steelhand import deskbridge
        with open(os.path.join(self.DIR, "extension.js")) as f:
            js = f.read()
        with open(os.path.join(self.DIR, "metadata.json")) as f:
            meta = json.load(f)
        self.assertEqual(meta["uuid"], deskbridge.EXT_UUID)
        self.assertNotIn("session-modes", meta)                 # never active on the lock screen
        self.assertEqual(set(re.findall(r'<method name="(\w+)"', js)), {"Version", "ListWindows", "Activate", "Pointer"})
        self.assertIn('<interface name="%s">' % deskbridge.EXT_IFACE, js)
        self.assertIn("const PATH = '%s';" % deskbridge.EXT_PATH, js)
        for bad in ("eval(", "Function(", "Shell.Eval", "spawn", "GLib.spawn", "Clutter.VirtualInputDevice"):
            self.assertNotIn(bad, js)

    # The Bridge's Activate() run under node with stand-ins for GNOME Shell's modules (skipped
    # without node): on GNOME 47 the overview shown at login hid at once inside
    # Main.activateWindow() and then focused the topmost window, so the first focus_window after
    # login failed.
    _HARNESS = r"""
const Meta = {WindowType: {NORMAL: 0, DIALOG: 1, MODAL_DIALOG: 2}, MaximizeFlags: {BOTH: 3}};
const Gio = {}, Shell = {}, GLib = {};
class Extension {}
function win(id) {
    return {id, get_id: () => id, is_override_redirect: () => false, get_window_type: () => 0,
            is_skip_taskbar: () => false};
}
const W = [win(11), win(22)];
const calls = [];
const display = {focus_window: null};
const overview = {visible: OVERVIEW};
const Main = {
    overview,
    activateWindow(w) {
        calls.push(w.get_id());
        display.focus_window = w;
        if (overview.visible) {            // login overview: hides at once, focuses the topmost
            overview.visible = false;
            display.focus_window = W[1];
        }
    },
};
globalThis.global = {get_window_actors: () => W.map(w => ({meta_window: w})), display};
"""

    def _activate(self, overview):
        import re
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        with open(os.path.join(self.DIR, "extension.js")) as f:
            js = f.read()
        js = re.sub(r"(?m)^import .*$", "", js).replace("export default class", "class")
        code = (self._HARNESS.replace("OVERVIEW", "true" if overview else "false") + js +
                "\nconst ok = new Bridge().Activate('11');\n"
                "console.log(JSON.stringify({ok, calls, focus: display.focus_window && display.focus_window.get_id()}));\n")
        r = subprocess.run([node, "-"], input=code, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_activate_after_the_login_overview_focuses_the_window(self):
        r = self._activate(overview=True)
        self.assertTrue(r["ok"])
        self.assertEqual(r["focus"], 11)

    def test_activate_without_overview_activates_once(self):
        r = self._activate(overview=False)
        self.assertEqual((r["ok"], r["focus"], r["calls"]), (True, 11, [11]))
