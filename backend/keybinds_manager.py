#!/usr/bin/env python3
"""
Keybindings Manager Backend for Omarchy Hyprland
Provides parsing, catalog discovery, conflict detection, mouse scroll integration, and safe Lua config manipulation.
"""

import os
import errno
import sys
import re
import json
import shutil
import signal
import subprocess
import selectors
import time
from datetime import datetime
from pathlib import Path
import tempfile
import stat
import configparser
import hashlib
import contextlib

try:
    import fcntl
except ImportError:  # pragma: no cover - Linux is the only supported target
    fcntl = None

def _trusted_binary(name: str) -> str:
    """An absolute path to ``name``, or "" when no trustworthy one exists.

    The docstring used to promise that a writable PATH entry could not choose the
    binary while returning ``which(name) or name`` - which is exactly PATH order,
    plus a bare name that execvp re-resolves. Anything the plugin executes (hyprctl
    reload, the luac compile gate) goes through here instead.
    """
    candidates = []
    for entry in (os.environ.get("PATH", "") or "").split(os.pathsep):
        if not entry:
            continue
        cand = os.path.join(entry, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            candidates.append(cand)
    if not candidates:
        return ""
    for found in candidates:
      real = _binary_is_trusted(found)
      if not real:
        continue
      # Return the path that was CHECKED: resolving a second time reopens the
      # window between the check and the exec.
      return real
    return ""


def _binary_is_trusted(found: str) -> str:
    try:
        real = os.path.realpath(found)
        st = os.stat(real)
        # The file we will execute: regular, and not writable by anyone else.
        if not stat.S_ISREG(st.st_mode):
            return ""
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return ""
        if st.st_uid not in (0, os.geteuid()):
            return ""
        # ... and every directory above it: a clean binary inside a world-writable
        # ancestor can be swapped by someone else just the same.
        probe = real
        while True:
            probe = os.path.dirname(probe)
            pst = os.stat(probe)
            if not stat.S_ISDIR(pst.st_mode):
                return ""
            if pst.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                return ""
            # A directory owned by a third party can be re-pointed by that owner
            # even when its mode looks clean.
            if pst.st_uid not in (0, os.geteuid()):
                return ""
            if probe in ("/", ""):
                break
    except OSError:
        return ""
    return real


def _hyprctl() -> str:
    """Absolute path to hyprctl, or "" (the caller then reports the reload skipped)."""
    return _trusted_binary("hyprctl")


def _omarchy_root() -> str:
    """The Omarchy install we read defaults from.

    OMARCHY_PATH is honoured only when it is absolute and the bindings directory
    really exists: the environment of whoever spawns the backend must not be able
    to point every default-binding read (whose rows are copied into edits) at an
    arbitrary tree.
    """
    cand = os.environ.get("OMARCHY_PATH", "")
    if cand and os.path.isabs(cand):
        if os.path.isdir(os.path.join(cand, "default", "hypr", "bindings")):
            return cand
    return "/usr/share/omarchy"


OMARCHY_ROOT = _omarchy_root()
DEFAULT_BINDINGS_DIR = OMARCHY_ROOT + "/default/hypr/bindings"
USER_BINDINGS_PATH = os.path.expanduser("~/.config/hypr/bindings.lua")
CACHE_DIR = os.path.expanduser("~/.cache/omarchy")
# Mirrors o.region() in Omarchy's default/hypr/helpers.lua: this file names the
# region the machine was installed for, and Hyprland loads regions/<name>.lua.
REGION_FILE_PATH = "/etc/omarchy/region"
REGION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
# helpers.lua o.preinstalled_bindings_enabled(): applications.lua only loads
# the region module inside that check, so this marker turns region defaults off.
PREINSTALLS_REMOVED_MARKER = os.path.expanduser(
    "~/.local/state/omarchy/preinstalls-removed")

# Standard modifier weights for consistent ordering
MODIFIER_ORDER = {"SUPER": 1, "SHIFT": 2, "CTRL": 3, "CONTROL": 3, "ALT": 4}
# Reject any chord containing characters that could break out of a Lua literal or command context.
UNSAFE_KEY_RE = re.compile(r'["\'\\()\n\r\t]')
MAX_KEY_LEN = 64
MAX_TEXT_LEN = 200
MAX_CMD_LEN = 2000
MAX_FILE_BYTES = 65_536  # 64 KiB cap on any single config file read
MAX_DIR_FILES = 256  # ceiling on enumerated default-binding files
MAX_TOTAL_READ = 2_097_152  # 2 MiB cumulative cap across the default-bindings dir
MAX_APP_FILES = 1_024  # ceiling on enumerated .desktop entries
MAX_APP_TOTAL_READ = 4_194_304  # 4 MiB cumulative cap across the application dirs
MAX_SUBPROCESS_OUTPUT = 65_536  # shared stdout+stderr budget for one child
MAX_PAYLOAD_BYTES = 131_072  # bounded JSON payload read from stdin

MENU_CONFIG_PATH = os.path.expanduser("~/.config/omarchy/extensions/omarchy-menu.jsonc")
MENU_ENTRY_KEY = "setup.keybindings.gui"
MENU_ENTRY_VALUE = {
    "icon": "\uf464",
    "label": "Keybindings Manager",
    "action": "omarchy-shell shell summon meviusisback.keybinds",
}

def sanitize_lua_str(s: str, max_len: int = MAX_TEXT_LEN) -> str:
    """Escape a string for safe embedding inside a Lua double-quoted literal."""
    # Drop C0 control bytes: Lua tolerates NUL but any C-string reader of
    # bindings.lua truncates at it, and nothing legitimate needs one.
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", s or "")
    s = s.replace("\r", " ").replace("\n", " ")
    if len(s) > max_len:
        s = s[:max_len]
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _hold_tail_is_shaped(tail: str) -> bool:
    """True when a hold tail is exactly: string, string, table.

    o.bind_hold's 4th-6th arguments are the stop description, the stop command and
    the options. Balance alone accepted ``"stop d", os.execute("id"), { locked =
    true }`` and wrote it verbatim - a call evaluated when Hyprland loads the file.
    """
    text = (tail or "").strip()
    parts = []
    i = 0
    depth = 0
    quote = None
    start = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth < 0:
                return False
        elif ch == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
        i += 1
    parts.append(text[start:].strip())
    if len(parts) != 3 or any(not part for part in parts):
        return False
    lit = [parts[0], parts[1]]
    for part in lit:
        _v, end, ok = _read_lua_string(part, 0)
        if not ok or end != len(part):
            return False
    table = parts[2]
    if not (table.startswith("{") and table.endswith("}") and _lua_ast_balanced(table)):
        return False
    return _table_carries_no_code(table)


def _table_carries_no_code(table: str) -> bool:
    """True when an options table only holds literals.

    A call runs when Hyprland loads the file: `{ locked = true, os.execute("id") }`
    passed the old shape check, and `os.execute"id"` / `os.execute[[id]]` passed the
    round-12 one (no parentheses). Only keys, `=`, `,`, numbers, strings, `true`,
    `false` and `nil` may appear.
    """
    masked = _code_mask(table)
    code = "".join(ch if masked[i] else " " for i, ch in enumerate(table))
    if any(ch in code for ch in "();"):
        return False
    if "--" in code or "//" in code:
        return False
    # A name is a KEY only when it is followed by `=`, `,` or the closing brace. A
    # name followed by a dot, a colon or a literal is a call without parentheses
    # (`os.execute"id"`), which runs at load.
    for m in re.finditer(r"[A-Za-z_][\w]*", code):
        rest = code[m.end():].lstrip()
        if rest[:1] not in ("=", ",", "}"):
            return False
        # The RAW text decides: masking blanks a literal, so `dofile "x"` looked
        # like a key. A string, a long bracket or a table right after the name is
        # a call without parentheses, which runs when Hyprland loads the file.
        raw_rest = table[m.end():].lstrip()
        if raw_rest[:1] in ('"', "'", "[", "{"):
            return False
    return True


def _lua_ast_balanced(expr: str) -> bool:
    """Cheap bracket/quote balance check (the luac gate is the real parser)."""
    depth = 0
    quote = None
    long_close = None
    i = 0
    while i < len(expr):
        ch = expr[i]
        if long_close:
            if expr.startswith(long_close, i):
                i += len(long_close)
                long_close = None
                continue
            i += 1
            continue
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "\"'":
            quote = ch
        elif ch == "[":
            m = re.match(r"\[(=*)\[", expr[i:])
            if m:
                long_close = "]" + m.group(1) + "]"
                i += len(m.group(0))
                continue
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth < 0:
                return False
        i += 1
    return depth == 0 and quote is None and long_close is None


def _lua_function_problem(expr: str) -> str:
    """Return why ``function ... end`` cannot be one safe Lua value.

    ``function() end) os.execute("id") -- end`` used to pass with a bare
    end-anchored regex: the first ``end`` closed o.bind early, the injected call
    became a top-level statement and the trailing comment hid the orphan paren, so
    loading bindings.lua ran it. The proof is structural and byte-level: the token
    that empties the block stack must be the outermost function's ``end``, and
    nothing may follow it - not even a literal the token stream masks, which would
    still be a second expression and a file that does not parse.
    """
    masked = _code_mask(expr)
    code = "".join(ch if masked[i] else " " for i, ch in enumerate(expr))
    if "--" in code:
        return "comments are not allowed in a raw dispatcher"
    if ";" in code:
        return "a raw dispatcher may not contain ';'"
    brackets = []
    stack = []
    opened = 0
    last = None
    pending_elseif = False
    pending_if = False
    prev_kw = ""
    end_offset = -1
    for m in re.finditer(r"[A-Za-z_]\w*|[()\[\]{}]|.", code):
        tok = m.group(0)
        if not tok.strip():
            continue
        if end_offset >= 0:
            return "a second expression follows the function"
        if tok in (",", "=") and not stack:
            return "a raw dispatcher may not continue after the function"
        if tok in "([{":
            brackets.append(tok)
        elif tok in ")]}":
            want = {")": "(", "]": "[", "}": "{"}[tok]
            if not brackets or brackets.pop() != want:
                return "a raw dispatcher must keep its brackets balanced"
        elif tok == "function":
            opened += 1
            stack.append("function")
        elif tok == "end":
            if not stack:
                return "a raw dispatcher may not close an 'end' it did not open"
            stack.pop()
            if opened and not stack:
                end_offset = m.end()
        elif tok in ("do", "repeat"):
            stack.append(tok)
        elif tok == "until":
            if not stack or stack[-1] != "repeat":
                return "a raw dispatcher may not close an 'until' it did not open"
            stack.pop()
        elif tok == "then":
            # `elseif ... then` closes with the same `end` as its `if`; a `then`
            # with no `if`/`elseif` before it is not Lua at all (`function() then
            # end end` used to pass and needed luac to catch it).
            if not pending_elseif and not pending_if:
                return "a 'then' without an 'if' is not valid Lua"
            if not pending_elseif:
                stack.append(tok)
            pending_elseif = False
            pending_if = False
        if tok == "elseif":
            pending_elseif = True
            pending_if = True
        elif tok == "if":
            pending_elseif = False
            pending_if = True
        if re.match(r"[A-Za-z_]", tok):
            prev_kw = tok
        last = tok
    if end_offset >= 0:
        if expr[end_offset:].strip():
            return "a second expression follows the function"
        return ""
    if brackets:
        return "a raw dispatcher must keep its brackets balanced"
    if opened == 0:
        return "a function action must start with 'function'"
    if stack:
        return "a function action must close with 'end'"
    if last != "end":
        return "a function action must end with 'end'"
    return ""


def _lua_single_expression_problem(expr: str) -> str:
    """Return why ``expr`` cannot be one Lua expression, or "" when it can.

    A raw dispatcher is written between ``o.bind("<key>", "<desc>", `` and the
    closing ``)``, so anything that ends the statement early, opens a second
    one, or leaves a bracket or string open makes the whole bindings.lua fail to
    compile - and Hyprland then drops every user override in the file. The check
    therefore rejects comments (a trailing ``--`` comments out the closing paren),
    a trailing escape, a top-level ``;`` or ``,`` (a second expression smuggled in
    as o.bind's fourth argument is evaluated at load time), and requires the
    outermost call or table to close exactly at the end of the text.
    """
    # A raw dispatcher starts with a call or a table (the documented forms). A
    # leading long-bracket string is consumed as a literal by the scanner, so
    # "[[x]] os.execute(\"id\")" used to close nothing and pass; refuse it.
    if re.match(r"\s*\[=*\[", expr or ""):
        return "a raw dispatcher must start with a call or a table"

    if "\n" in expr or "\r" in expr:
        return "newlines are not allowed in a raw dispatcher"
    # Control bytes cannot appear in Lua source: ESC/BEL/DEL produced text luac
    # rejects, i.e. a bindings.lua Hyprland drops entire, reported as saved.
    bad = [ch for ch in expr if (ord(ch) < 32 and ch not in "\t\v\f") or ord(ch) == 127]
    if bad:
        return "control characters are not allowed in a raw dispatcher"
    if len(expr) > MAX_CMD_LEN:
        return f"a raw dispatcher may not exceed {MAX_CMD_LEN} characters"
    if re.match(r"^function\b", expr):
        return _lua_function_problem(expr)
    closers = {")": "(", "]": "[", "}": "{"}
    depth = []
    quote = None
    long_close = None
    opened_any = False
    i, n = 0, len(expr)
    while i < n:
        ch = expr[i]
        if long_close is not None:
            if expr.startswith(long_close, i):
                i += len(long_close)
                long_close = None
                continue
            i += 1
            continue
        if quote is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch == "-" and expr.startswith("--", i):
            return "comments are not allowed in a raw dispatcher"
        if ch == "[":
            # Lua long-bracket string: [[ ... ]] or [==[ ... ]==]
            j = i + 1
            level = 0
            while j < n and expr[j] == "=":
                level += 1
                j += 1
            if j < n and expr[j] == "[":
                long_close = "]" + "=" * level + "]"
                i = j + 1
                continue
        if ch in ("'", '"'):
            quote = ch
        elif ch in "([{":
            if not depth:
                opened_any = True
            depth.append(ch)
        elif ch in ")]}":
            if not depth or depth[-1] != closers[ch]:
                return f"unbalanced brackets: unexpected {ch!r}"
            depth.pop()
            if not depth and i != n - 1:
                return "a second expression follows the closed call"
        elif ch in ",;" and not depth:
            return f"a second expression ({ch!r}) is not allowed"
        elif ch == "\\":
            return "a trailing escape is not allowed"
        i += 1
    if quote:
        return "unterminated string literal"
    if long_close:
        return "unterminated long string"
    if depth:
        return f"unbalanced brackets: unclosed {depth[-1]!r}"
    if not opened_any:
        return "a raw dispatcher must be a call or a table"
    return ""


_MODIFIER_NAMES = {"SUPER", "SHIFT", "CTRL", "ALT"}


def _key_is_plausible(norm_key: str) -> bool:
    """True when a normalised chord can actually bind something.

    Hyprland keys are modifiers plus a keysym (``SUPER + RETURN``, ``code:34``,
    ``mouse:272``). Anything else - a leading dash, an empty part, stray
    whitespace - would be written and reported as saved while binding nothing.
    """
    parts = [p.strip() for p in (norm_key or "").split("+")]
    if not parts or any(not p for p in parts):
        return False
    if len(parts) == 1 and parts[0].upper() in _MODIFIER_NAMES:
        # A lone modifier is not a keysym: Hyprland binds nothing, and the panel
        # used to report it saved.
        return False
    for part in parts[:-1]:
        if part.upper() not in _MODIFIER_NAMES:
            return False
    # A keysym may contain spaces and slashes (switch:on:Lid Switch,
    # switch:on:Apple SMC power/lid events, both shipped by Omarchy). Only what can
    # end the Lua literal is refused, plus a leading dash (a chord that binds
    # nothing and would be reported as saved).
    if parts[-1].startswith("-"):
        return False
    return (len(parts[-1]) <= MAX_KEY_LEN
            and not re.search(r"[\"\']|\\\\|[();\x00-\x1f\x7f]", parts[-1]))


def _registers_a_binding(action: str) -> bool:
    """True when the raw action registers another binding in CODE position.

    The anchored check missed a registration inside a table or a function body
    (`{ o.bind(...) }`), which Hyprland evaluates at load time.
    """
    return _bind_head(action or "") is not None


def _is_raw_dispatcher(action: str) -> bool:
    """True for the shapes Omarchy stores as code, not as a command string.

    ``hl.*`` / ``{...}`` are the plain dispatchers; ``o.<name>(...)`` covers the
    shortcut helpers Omarchy's own defaults use (``o.launch_terminal()``), which
    must stay code or editing such a binding would replace the call with a
    literal command string and silently break the shortcut.
    """
    stripped = (action or "").strip()
    if not stripped:
        return False
    if stripped.startswith("{"):
        return True
    # A complete string literal is data, whatever it looks like.
    if _pure_literal(stripped) is not None:
        return False
    # A call with no space before its "(" is code: hl.dsp.*, o.launch_terminal(),
    # but also Omarchy's bare helpers (send_shortcut_once("CTRL", "A")). A shell
    # command like `notify-send (x)` or `sh -c ...` does not match.
    return re.match(r"^[A-Za-z_][A-Za-z0-9_.:]*\(", stripped) is not None


def _code_mask(text: str):
    """Mask of the positions in ``text`` that are Lua code, not string content.

    Detection could not simply search the flattened unit: a bind mentioned inside
    a long string (``[[hl.unbind("SUPER + X")]]``) is data, and an anchored match
    was blind to a bind that follows another statement. Searching the code mask
    gives both: tolerant, and never fooled by a literal.
    """
    mask = [True] * len(text)
    i, n = 0, len(text)
    quote = None
    long_close = None
    while i < n:
        ch = text[i]
        if long_close is not None:
            mask[i] = False
            if text.startswith(long_close, i):
                for k in range(i, min(n, i + len(long_close))):
                    mask[k] = False
                i += len(long_close)
                long_close = None
                continue
            i += 1
            continue
        if quote is not None:
            mask[i] = False
            if ch == "\\":
                if i + 1 < n:
                    mask[i + 1] = False
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "\"'":
            quote = ch
            mask[i] = False
            i += 1
            continue
        if ch == "[":
            m = re.match(r"\[(=*)\[", text[i:])
            if m:
                delimit = len(m.group(1))
                for k in range(i, min(n, i + len(m.group(0)))):
                    mask[k] = False
                long_close = "]" + "=" * delimit + "]"
                i += len(m.group(0))
                continue
        i += 1
    return mask


def _search_in_code(pattern: str, text: str):
    """First match of ``pattern`` whose start is Lua code, or None."""
    mask = _code_mask(text)
    for m in re.finditer(pattern, text):
        if m.start() < len(mask) and mask[m.start()]:
            return m
    return None


def _file_mentions_unbind(content: str, norm_key: str) -> bool:
    """True when a unit calls any unbind form for this chord (code, not text).

    ``hl["unbind"]("K")`` is valid Lua that Hyprland honours but the anchored
    parser does not recognise; "enable" must know the key is still disabled rather
    than reporting success.
    """
    for _unit, text, is_comment in _lua_units(_split_lines(content)[0]):
        if is_comment or not text:
            continue
        mask = _code_mask(text)
        # The token may sit inside a literal (`hl["unbind"]`), so test the mask at
        # the CALL PAREN — that is code in every spelling — then read the chord
        # from the call's own window.
        for m in re.finditer(r'unbind["\']?\s*\]?\s*\(', text):
            at = m.end() - 1
            if at < len(mask) and mask[at]:
                window = text[at:at + 200]
                if re.search(r'["\']' + re.escape(norm_key) + r'["\']', window):
                    return True
    return False


def _unit_is_single_statement(text: str) -> bool:
    """True when ``text`` is exactly one bind/unbind call and nothing else.

    A unit that also carries a second statement (``o.bind(...); if x then``)
    cannot be removed line-wise without taking the other statement with it: the
    caller refuses instead of corrupting the file.
    """
    # Same tolerant head as detection: `o .bind(...)` and `o["bind"](...)` are
    # legal Lua, and a strict spelling here refused to edit rows the scanner had
    # already matched (the write then certified success without removing them).
    head = re.match(r"\s*(?:" + _BIND_HEAD_RE.pattern
                    + r"|hl\s*(?:\.\s*unbind|\[\s*[\"\']unbind[\"\']\s*\])\s*\()", text)
    if not head:
        return False
    i = text.index("(", head.start())
    depth = 0
    quote = None
    while i < len(text):
        ch = text[i]
        if quote is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                rest = text[i + 1:].strip()
                return rest == "" or rest == ";"
        i += 1
    return False


_BIND_HEAD_RE = re.compile(
    r'o\s*\.\s*bind(?:_toggle|_hold)?\s*\(|o\s*\[\s*["\']bind(?:_toggle|_hold)?["\']\s*\]\s*\('
    r'|hl\s*\.\s*bind\s*\(|hl\s*\[\s*["\']bind["\']\s*\]\s*\(')


def _is_last_default_on_chord(default: dict, defaults: list) -> bool:
    """True when no later shipped default uses this default's chord."""
    chord = default.get("key")
    seen = False
    for item in defaults:
        if item is default:
            seen = True
            continue
        if seen and item.get("key") == chord:
            return False
    return True


def _bind_heads_in(text: str) -> list:
    """Every bind head in the unit, so a second statement cannot hide a chord."""
    heads = []
    start = 0
    while True:
        m = _search_in_code(_BIND_HEAD_RE.pattern, text[start:])
        if not m:
            break
        heads.append(start + m.start())
        start = start + m.end()
        if len(heads) > 32:
            break
    return heads


def _chord_of_head(text: str, pos: int) -> str:
    """The chord of the bind whose head starts at ``pos``; "" when unreadable."""
    parsed = _parse_bind_line(text[pos:].split("\n")[0])
    if not parsed:
        return ""
    key = parsed[0] if isinstance(parsed, (tuple, list)) else (
        parsed.get("key") if isinstance(parsed, dict) else "")
    return normalize_key_chord(key) if key else ""


def _has_bare_cr(text: str) -> bool:
    """True for old-Mac line endings (a CR that is not part of CRLF)."""
    return bool(re.search(r"\r(?!\n)", text or ""))


def _call_span(code: str, open_idx: int) -> int:
    """Index just past the balanced ``)`` of the call whose ``(`` is at open_idx."""
    depth = 0
    i = open_idx
    n = len(code)
    while i < n:
        ch = code[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _unit_certification_problem(text: str) -> str:
    r"""Why this unit cannot be certified, or "" when it can.

    ONE predicate for the model and the writer: they used to disagree, so a row
    published a control the other side then refused. The unit certifies only when,
    after removing the calls we understand, nothing is left in code position:

    * a bind head must be the unit's own top-level statement (a bind nested in
      ``if ... then`` or inside ``hl.on(..., function() ... end)`` is invisible to
      ``parse_user_bindings``, so it must make the file unreadable instead);
    * its chord must be one plain literal (\x53 / \83 / \u{53} are a different
      string to us than to Lua);
    * an ``hl.unbind`` we blank must have a chord we can read, or Enable would claim
      to have re-enabled a key it never touched;
    * nothing else may remain: a computed index (``o[k](``), a parenless call
      (``o.helper "x"``), a bracket alias, a second statement, a wrapper or
      ``require`` all make the file unreadable.
    """
    code = _code_only(text)
    if not code.strip():
        return ""
    heads = _bind_heads_in(text)
    if len(heads) > 1:
        return "two statements on one line"
    _unbind_re = re.compile(
        r"\bhl\s*(?:\.\s*unbind|\[\s*[\"']unbind[\"']\s*\])\s*\(")
    _unbinds = [m for m in _unbind_re.finditer(text)]
    if (heads or _unbinds) and not _unit_is_single_statement(text):
        # A second statement in the same unit: the writer refuses to cut the line,
        # so the panel must not offer the control in the first place.
        return "another statement on this line"
    span_free = list(code)
    for pos in heads:
        if "".join(span_free[:pos]).strip():
            # Something precedes the head in code position: an `if`, a `local`
            # alias, or another call. A bind there is invisible to the parser.
            return "a binding registered through an alias"
        if not _chord_of_head(text, pos):
            return "a key Botty cannot read"
        open_idx = code.find("(", pos)
        if open_idx != -1 and _lua_string_has_escapes(text, open_idx):
            return "a key written with escapes"
        end = _call_span(code, open_idx) if open_idx != -1 else len(code)
        # Blank the head from its own start (``o["bind"]`` included), not from a
        # backward scan that stops at the bracket.
        for i in range(pos, min(end, len(code))):
            span_free[i] = " "

    # hl.unbind(...) units are ours to remove, but only when we can read the chord:
    # a computed or escaped chord made Enable answer "re-enabled" about a key it
    # could not find.
    rest = "".join(span_free)
    for m in reversed(_unbinds):
        open_idx = m.end() - 1
        if _lua_string_has_escapes(text, open_idx):
            return "a key written with escapes"
        arg = _read_lua_string(text, open_idx + 1)
        if not arg[2] or not str(arg[0] or "").strip():
            # hl.unbind(k) / hl.unbind(("K")): the chord is not a plain literal.
            return "a key Botty cannot read"
        end = _call_span(rest, open_idx)
        span_free = list(rest)
        for i in range(m.start(), min(end, len(rest))):
            span_free[i] = " "
        rest = "".join(span_free)

    # Chord-free helpers cannot put a binding on a key, so they stay readable.
    for pattern in (
            r"\bhl\s*\.\s*(?:config|env|on|exec|exec_cmd|notify)\s*\(",
            r"\bhl\s*\.\s*dsp(?:\s*\.\s*[A-Za-z_][\w]*)?\s*\(",
    ):
        while True:
            m = re.search(pattern, rest)
            if not m:
                break
            end = _call_span(rest, m.end() - 1)
            rest = rest[:m.start()] + " " * (end - m.start()) + rest[end:]
    rest = re.sub(r"\bfunction\s*\(", " " * 10, rest)

    # What is left must be nothing, or a plain local assignment of a literal.
    if rest.strip() and not re.fullmatch(
            r"\s*local\s+[A-Za-z_]\w*\s*=\s*[-+0-9.eE\s]*", rest):
        if re.search(r"[A-Za-z_][\w.:]*\s*[\[(]", rest):
            return "a call Botty does not model"
        return "a binding registered through an alias"
    return ""


def _lua_string_has_escapes(text: str, open_idx: int) -> bool:
    """True when the first string literal after ``open_idx`` contains an escape."""
    quote_at = -1
    for q in (text.find('"', open_idx), text.find("'", open_idx)):
        if q != -1 and (quote_at == -1 or q < quote_at):
            quote_at = q
    if quote_at == -1:
        return False
    j = quote_at + 1
    while j < len(text) and text[j] != text[quote_at]:
        if text[j] == "\\":
            return True
        j += 1
    return False


def _chord_occupancy() -> dict:
    """For each chord in the file: how many binds it holds and whether an unbind
    is the chord's last statement with no bind after it (what Enable can remove)."""
    out = {}
    try:
        raw = _read_bounded_regular_file(USER_BINDINGS_PATH)
    except Exception:
        return out
    if not raw:
        return out
    lines, _nl = _split_lines(raw)
    last_kind = {}
    for _ul, text, is_comment in _lua_units(lines):
        if is_comment or not text:
            continue
        for pos in _bind_heads_in(text):
            chord = _chord_of_head(text, pos)
            if chord:
                entry = out.setdefault(chord, {"binds": 0, "unbind_only": False,
                                               "rows": []})
                entry["binds"] += 1
                entry["unbind_only"] = False
                parsed = _parse_bind_line(text[pos:].split("\n")[0])
                if parsed:
                    entry["rows"].append(((parsed[1] or "").strip().lower(),
                                          _identity_value(parsed[2])))
        for m in re.finditer(
                r"\bhl\s*(?:\.\s*unbind|\[\s*[\"']unbind[\"']\s*\])\s*\(", text):
            arg = _read_lua_string(text, m.end())
            chord = normalize_key_chord(str(arg[0] or "")) if arg[2] else ""
            if chord:
                entry = out.setdefault(chord, {"binds": 0, "unbind_only": False,
                                               "rows": []})
                entry["unbind_only"] = True
    return out


def _file_unreadable_reason() -> str:
    """The first reason this file cannot be certified, or "" when it can.

    A file we cannot READ is unreadable too: an undecodable byte or an oversized
    file used to certify as fine, and the row then answered with a raw codec message.
    """
    if not os.path.exists(str(USER_BINDINGS_PATH)):
        return ""
    try:
        raw = _read_bounded_regular_file(USER_BINDINGS_PATH)
    except Exception:
        return "a file Botty cannot read"
    if raw is None:
        # The bounded reader refuses an oversized or non-regular file by returning
        # None: that is unreadable, not "empty and fine" (206 dead controls came
        # from this).
        return "a file Botty cannot read"
    if not raw:
        return ""
    if _has_bare_cr(raw):
        # A CR is a statement boundary to Lua but not to our line splitter.
        return "a CR line ending"
    lines, _newline = _split_lines(raw)
    for _unit_lines, text, is_comment in _lua_units(lines):
        if is_comment or not text:
            continue
        problem = _unit_certification_problem(text)
        if problem:
            return problem
    return ""


def _file_has_unreadable_binds() -> bool:
    """True when bindings.lua holds a bind whose chord the parser cannot read.

    The writer refuses to guess in that state (a computed key could be on the chord
    being enabled), so the model must not offer Enable/Reset either.
    """
    return bool(_file_unreadable_reason())


def _chord_has_other_live_bind(chord: str, description: str, action: str,
                               skip_description: str = "",
                               skip_command: str = "") -> bool:
    """True when a DIFFERENT live user binding sits on this chord.

    ``skip_*`` name the row being edited, so renaming it is not mistaken for a
    sibling: the check used to compare the NEW description and then refuse the
    user's own line as "another binding of yours".
    """
    desc = (description or "").strip().lower()
    act = _identity_value(action)
    skip_desc = (skip_description or "").strip().lower()
    skip_cmd = _identity_value(skip_command)
    for ub in parse_user_bindings()["binds"]:
        if ub["key"] != chord:
            continue
        ub_desc = (ub.get("description", "") or "").strip().lower()
        ub_act = _identity_value(ub.get("action"))
        ub_cmd = _identity_value(ub.get("command"))
        if skip_desc and ub_desc == skip_desc and (not skip_cmd or ub_cmd == skip_cmd):
            continue
        if (desc and ub_desc == desc) or (act and ub_act == act):
            continue
        return True
    return False


def _row_identity_matches(row, entry) -> bool:
    """True when ``row`` is the binding ``entry`` describes.

    Compared by value (description + action), not by chord alone: two bindings
    can share a chord, and the one being edited must not count as an obstacle.
    When the caller passed no old action, the old command identifies the row.
    """
    if not row or not entry:
        return False
    row_desc = (row.get("description_raw", row.get("description", "")) or "").strip().lower()
    entry_desc = (entry.get("description", "") or "").strip().lower()
    if row_desc != entry_desc:
        return False
    entry_action = _identity_value(entry.get("action"))
    row_action = _identity_value(row.get("action"))
    if entry_action:
        return row_action == entry_action
    entry_cmd = _identity_value(entry.get("command"))
    if not entry_cmd:
        return not row_action
    return entry_cmd in (_identity_value(row.get("command")), row_action)


def _occupied_bindings(chord: str, previous_entry=None) -> list:
    """Existing bindings that this save would remove or shadow on ``chord``.

    The row being edited is excluded by identity. A shipped default still counts
    when the chord is live (no trailing unbind) and the user's file has not
    already unbound it, because a save on a default chord emits ``hl.unbind``
    and therefore removes it: that is an override and needs the user's separate
    consent. A default the user's own ``hl.unbind`` already removed is not
    occupied any more.
    """
    if not chord:
        return []
    occupied = []
    disabled = _chords_disabled_by_unbind()
    try:
        user_state = parse_user_bindings()
        user_rows = user_state["binds"]
        unbound = user_state["unbinds"]
    except Exception:  # noqa: BLE001 — an unreadable file is already refused elsewhere
        user_rows = []
        unbound = set()
    for row in user_rows:
        if row.get("key") != chord:
            continue
        if previous_entry and _row_identity_matches(row, previous_entry):
            continue
        occupied.append({
            "key": row.get("key", chord),
            "description": row.get("description", ""),
            "command": row.get("command", ""),
            "action": row.get("action", ""),
            "source": "user",
        })
    if chord not in disabled and chord not in unbound:
        for default in parse_default_bindings():
            if normalize_key_chord(default.get("key", "")) != chord:
                continue
            if previous_entry and _row_identity_matches(default, previous_entry):
                continue
            occupied.append({
                "key": chord,
                "description": default.get("description", ""),
                "command": default.get("command", ""),
                "action": default.get("action", ""),
                "source": "default",
            })
    return occupied


_BIND_DECL_RE = re.compile(
    r'\b(?:o|hl)\s*[.:]\s*(?:bind|bind_toggle|bind_hold|unbind)\w*\s*\(')
_CONF_BIND_RE = re.compile(
    r'(?m)^\s*(?:bind|binde|bindm|bindl|bindr|bindt|bindo|bindn|bindd|bindi)\s*=')
_SOURCE_LINE_RE = re.compile(r'(?m)^\s*source\s*=\s*(.+?)\s*$')
_LUA_SOURCE_RE = re.compile(r'\b(?:dofile|require)\s*\(\s*(["\'])(.*?)\1\s*\)')


def _file_registers_bindings(path: str) -> bool:
    """True when ``path`` contains a binding declaration the plugin did not parse.

    Comments and strings are masked for Lua so a commented-out example or a
    description mentioning ``o.bind`` does not count. An unreadable file is
    treated as containing bindings (fail closed).
    """
    try:
        text = _read_bounded_regular_file(path)
    except Exception:  # noqa: BLE001 — unreadable means "cannot certify"
        return True
    if text is None:
        return True
    if not text:
        return False
    if path.lower().endswith(".conf"):
        code = re.sub(r'(?m)#.*$', '', text)
    else:
        code = _code_only(text)
    return bool(_BIND_DECL_RE.search(code) or _CONF_BIND_RE.search(code))


def _resolve_source_path(value: str, config_dir: str) -> str:
    text = (value or "").strip().strip("\"'")
    if not text or "$" in text or "{" in text:
        return ""
    text = os.path.expanduser(os.path.expandvars(text))
    if not os.path.isabs(text):
        text = os.path.join(config_dir, text)
    return text


def _source_paths(text: str, config_dir: str) -> list:
    """Literal files a Lua/conf config pulls in (no shell-expression guessing)."""
    paths = []
    for match in _SOURCE_LINE_RE.finditer(text):
        resolved = _resolve_source_path(match.group(1), config_dir)
        if resolved:
            paths.append(resolved)
    for match in _LUA_SOURCE_RE.finditer(text):
        module = match.group(2)
        if module.startswith("default."):
            continue  # Omarchy's shipped defaults are parsed separately
        if module.startswith("hypr."):
            paths.append(os.path.join(
                config_dir, module[len("hypr."):].replace(".", os.sep) + ".lua"))
        elif os.path.isabs(module) or module.endswith((".lua", ".conf")):
            resolved = _resolve_source_path(module, config_dir)
            if resolved:
                paths.append(resolved)
    return paths


def _unscanned_binding_sources() -> list:
    """Files in the Hyprland config tree that can bind keys but are not parsed.

    The plugin reads ``bindings.lua`` plus Omarchy's defaults only. A user row in
    a sourced/required file (or a hand-written ``bind =`` in another config file)
    is therefore invisible to conflict detection; a plain save could shadow it.
    Fail closed: report those files, and ``set_keybinding`` requires the same
    explicit override consent before adding or moving a binding.
    """
    config_dir = os.path.dirname(os.path.abspath(USER_BINDINGS_PATH))
    parsed = os.path.realpath(USER_BINDINGS_PATH)
    found = []

    def add(path):
        if not path:
            return
        try:
            real = os.path.realpath(path)
        except OSError:
            return
        if real == parsed or not os.path.isfile(real):
            return
        if _file_registers_bindings(real) and real not in found:
            found.append(real)

    try:
        names = sorted(os.listdir(config_dir))[:512]
    except OSError:
        names = []
    for name in names:
        if not name.endswith((".lua", ".conf")):
            continue
        path = os.path.join(config_dir, name)
        if os.path.realpath(path) == parsed:
            continue
        add(path)

    for name in ("hyprland.conf", "hyprland.lua",
                 os.path.basename(USER_BINDINGS_PATH)):
        path = os.path.join(config_dir, name)
        try:
            text = _read_bounded_regular_file(path)
        except Exception:  # noqa: BLE001 — an unreadable entry config is itself a limit
            text = None
        if not text:
            continue
        for target in _source_paths(text, config_dir):
            add(target)
    return found


def _override_consent(confirm_override=False) -> bool:
    """The one place that decides whether removing a binding is authorised.

    A plain save is never consent. The separate CLI verb ``override`` calls this
    with ``confirm_override=True`` after the dialog showed the conflict. There is
    deliberately no ``override_conflicts``/``force`` alias in the generic set
    payload or here: those flags were the finding, and a future caller must not
    re-open the implicit override by passing one.
    """
    return bool(confirm_override)


def _row_in_file(entry) -> bool:
    """True when a bind with this row's description + action is in bindings.lua."""
    if not entry:
        return False
    key = normalize_key_chord(entry.get("key", ""))
    desc = (entry.get("description", "") or "").strip().lower()
    act = _identity_value(entry.get("action"))
    try:
        raw = _read_bounded_regular_file(USER_BINDINGS_PATH)
    except Exception:
        return False
    if not raw:
        return False
    lines, _nl = _split_lines(raw)
    for _ul, text, is_comment in _lua_units(lines):
        if is_comment or not text:
            continue
        chord = _bind_chord_of(text)
        if normalize_key_chord(chord) != key:
            continue
        head = _bind_head(text)
        parsed = _parse_bind_line(text[head.start():].split("\n")[0]) if head else None
        if not parsed:
            continue
        if (parsed[1] or "").strip().lower() == desc and _identity_value(parsed[2]) == act:
            return True
    return False


def _bind_chord_of(text: str) -> str:
    """The chord a bind statement registers, normalised; "" when unreadable.

    Uses the SAME parser the model uses (_parse_bind_line). A second, narrower
    regex here meant a bind with a computed key (`local k = "SUPER + W"`) looked like
    "no bind on that chord", so Enable deleted the user's shadow unbind and left two
    actions live on one keypress.
    """
    head = _bind_head(text)
    if not head:
        return ""
    parsed = _parse_bind_line(text[head.start():].split("\n")[0])
    if not parsed:
        return ""
    # _parse_bind_line returns (key, description, action[, toggle])
    key = parsed[0] if isinstance(parsed, (tuple, list)) else (
        parsed.get("key") if isinstance(parsed, dict) else "")
    return normalize_key_chord(key) if key else ""


def _bind_head(text: str):
    """First bind-call head in CODE position, or None."""
    return _search_in_code(_BIND_HEAD_RE.pattern, text or "")


def _read_lua_string(text: str, pos: int):
    """Read one Lua string literal (or ``nil``) starting at ``pos``.

    Returns ``(value, next_pos, ok)`` and decodes escapes, so a description the
    plugin wrote with ``\\"`` comes back as the user's original text. The old
    ``[^"']+`` header regex stopped at any quote and made every such binding
    invisible to the plugin.
    """
    while pos < len(text) and text[pos].isspace():
        pos += 1
    if text.startswith("nil", pos):
        return None, pos + 3, True
    if pos < len(text) and text[pos] == "[":
        m = re.match(r"\[(=*)\[", text[pos:])
        if m:
            close = "]" + "=" * len(m.group(1)) + "]"
            start = pos + len(m.group(0))
            end = text.find(close, start)
            if end < 0:
                return None, len(text), False
            return text[start:end], end + len(close), True
    if pos >= len(text) or text[pos] not in "\"'":
        return None, pos, False
    quote = text[pos]
    pos += 1
    out = []
    while pos < len(text):
        ch = text[pos]
        if ch == "\\" and pos + 1 < len(text):
            out.append(text[pos + 1])
            pos += 2
            continue
        if ch == quote:
            return "".join(out), pos + 1, True
        out.append(ch)
        pos += 1
    return None, pos, False  # unterminated literal


def _bind_fn(text: str) -> str:
    """The call the statement uses: o.bind, o.bind_toggle or o.bind_hold."""
    m = _BIND_HEAD_RE.match((text or "").lstrip())
    head = m.group(0) if m else ""
    if "toggle" in head:
        return "o.bind_toggle"
    if "hold" in head:
        return "o.bind_hold"
    return "o.bind"


def _parse_bind_line(line: str):
    """Extract (raw_key, desc, action, opts) from an o.bind() or o.bind_toggle() line.

    Uses parenthesis/brace depth tracking instead of a single regex to
    correctly handle actions containing nested parentheses and curly
    braces (e.g. ``hl.dsp.window.move({ direction = "left" })``).
    """
    m = _BIND_HEAD_RE.match(line)
    if not m:
        return None

    pos = m.end()
    key_value, pos, ok = _read_lua_string(line, pos)
    if not ok or key_value is None:
        return None
    while pos < len(line) and line[pos].isspace():
        pos += 1
    if pos >= len(line) or line[pos] != ",":
        return None
    pos += 1
    desc_value, pos, ok = _read_lua_string(line, pos)
    if not ok:
        return None
    while pos < len(line) and line[pos].isspace():
        pos += 1
    if pos >= len(line) or line[pos] != ",":
        return None
    pos += 1
    while pos < len(line) and line[pos].isspace():
        pos += 1

    raw_key = key_value.strip()
    desc = (desc_value or "").strip()

    depth_paren = 0
    depth_brace = 0
    fn_depth = 0
    in_string = None
    escape_next = False
    action_start = pos

    while pos < len(line):
        ch = line[pos]

        if escape_next:
            escape_next = False
            pos += 1
            continue

        if ch == '\\' and in_string:
            escape_next = True
            pos += 1
            continue

        if ch == '"' or ch == "'":
            if not in_string:
                in_string = ch
            elif in_string == ch:
                in_string = None
            pos += 1
            continue

        if in_string:
            pos += 1
            continue

        # Long strings ([[...]], [==[...]==]) may contain parens, braces, commas
        # and quotes; skip their body so they cannot unbalance the scan.
        m_long = re.match(r"\[(=*)\[", line[pos:]) if ch == "[" else None
        if m_long:
            close = "]" + m_long.group(1) + "]"
            pos += m_long.end()
            while pos < len(line) and not line.startswith(close, pos):
                pos += 1
            pos += len(close) if pos < len(line) else 0
            continue

        if line.startswith("function", pos) and not (pos and (line[pos - 1].isalnum() or line[pos - 1] in "_.:")):
            fn_depth += 1
            pos += len("function")
            continue
        if line.startswith("end", pos) and fn_depth and not (pos and (line[pos - 1].isalnum() or line[pos - 1] == "_")):
            nxt = line[pos + 3:pos + 4]
            if not (nxt.isalnum() or nxt == "_"):
                fn_depth -= 1
                pos += 3
                continue
        if ch == '(':
            depth_paren += 1
        elif ch == ')':
            if depth_paren > 0:
                depth_paren -= 1
            else:
                break  # closes o.bind()
        elif ch == '{':
            depth_brace += 1
        elif ch == '}':
            depth_brace -= 1
        elif ch == ',' and depth_paren == 0 and depth_brace == 0 and fn_depth == 0:
            break  # separator before opts

        pos += 1

    action = line[action_start:pos].strip()

    opts = None
    if pos < len(line) and line[pos] == ',':
        opts_start = pos + 1
        opts_text = line[opts_start:].rstrip()
        if opts_text.endswith(')'):
            opts_text = opts_text[:-1].strip()
        if opts_text:
            opts = opts_text

    return raw_key, desc, action, opts


def _lua_units(lines):
    """Group physical lines into logical Lua units.

    Returns ``[(physical_lines, text, is_comment)]``. ``text`` is the unit with
    comments removed and newlines flattened to spaces (string contents are
    preserved), so callers match statements without being fooled by ``--[[ ]]``
    blocks or trailing ``--`` comments. Lines are grouped while a
    paren/brace/bracket or a string is still open, so a hand-formatted
    multi-line ``o.bind`` is one unit and is replaced or removed as a whole
    instead of leaving a dangling continuation line behind.
    """
    units = []
    long_close = None   # terminator of an open long bracket (comment or string)
    is_long_str = False  # True: long string (code), False: long comment
    in_string = None    # quote character of an open short string
    escape = False
    depth = 0
    raw = []
    code = []
    has_code = False

    def flush():
        nonlocal raw, code, has_code
        text = re.sub(r"[ \t]*\r?\n[ \t]*", " ", "".join(code)).strip()
        text = re.sub(r"[ \t]*\r[ \t]*", " ", text).strip()
        units.append((raw, text, not has_code))
        raw, code, has_code = [], [], False

    for line in lines:
        raw.append(line)
        i = 0
        while i < len(line):
            ch = line[i]
            if long_close is not None:
                if line.startswith(long_close, i):
                    if is_long_str:
                        # Keep the closing delimiter: dropping it turned a
                        # long-string action into unquoted text on reparse.
                        code.append(long_close)
                    i += len(long_close)
                    long_close = None
                    is_long_str = False
                else:
                    if is_long_str:
                        code.append(ch)
                    i += 1
                continue
            if in_string is not None:
                code.append(ch)
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == in_string:
                    in_string = None
                i += 1
                continue
            if ch == "-" and line.startswith("--", i):
                m = re.match(r"--\[(=*)\[", line[i:])
                if m:
                    long_close = "]" + m.group(1) + "]"
                    is_long_str = False
                    i += m.end()
                else:
                    break  # line comment: the rest of the physical line is comment
                continue
            m = re.match(r"\[(=*)\[", line[i:]) if ch == "[" else None
            if m:
                code.append(line[i:i + m.end()])  # keep [[ / [==[ as source
                long_close = "]" + m.group(1) + "]"
                is_long_str = True
                has_code = True
                i += m.end()
                continue
            code.append(ch)
            if not ch.isspace():
                has_code = True
            if ch in "\"'":
                in_string = ch
                escape = False
            elif ch in "({[":
                depth += 1
            elif ch in ")}]":
                depth = max(0, depth - 1)
            i += 1
        code.append(
            "\n" if depth or in_string is not None or long_close is not None else " ")
        # A trailing backslash escapes the newline it ends, not the first
        # character of the next physical line.
        escape = False
        if not depth and in_string is None and long_close is None:
            flush()
    if raw:
        flush()
    return units


PRESET_CATALOG = [
    # Window Management
    {
        "id": "win.close",
        "category": "Window Management",
        "name": "Close Window",
        "description": "Close currently focused window",
        "dispatcher": "hl.dsp.window.close()",
        "command": "hyprctl dispatch killactive",
        "default_key": "SUPER + W",
    },
    {
        "id": "win.close_all",
        "category": "Window Management",
        "name": "Close All Windows",
        "description": "Close all open windows on current workspace",
        "dispatcher": "exec",
        "command": "omarchy-hyprland-window-close-all",
        "default_key": "CTRL + ALT + DELETE",
    },
    {
        "id": "win.fullscreen",
        "category": "Window Management",
        "name": "Toggle Fullscreen",
        "description": "Toggle fullscreen state for focused window",
        "dispatcher": "hl.dsp.window.fullscreen()",
        "command": "hyprctl dispatch fullscreen",
        "default_key": "SUPER + F",
    },
    {
        "id": "win.fullwidth",
        "category": "Window Management",
        "name": "Toggle Full Width",
        "description": "Expand window across the full screen width",
        "dispatcher": 'hl.dsp.window.fullscreen({ mode = "maximized" })',
        "command": "hyprctl dispatch fullscreen 2",
        "default_key": "SUPER + ALT + F",
    },
    {
        "id": "win.floating",
        "category": "Window Management",
        "name": "Toggle Window Floating",
        "description": "Toggle between tiling and floating mode",
        "dispatcher": "hl.dsp.window.float({ action = \"toggle\" })",
        "command": "hyprctl dispatch togglefloating",
        "default_key": "SUPER + T",
    },
    {
        "id": "win.split",
        "category": "Window Management",
        "name": "Toggle Split Direction",
        "description": "Toggle window tiling split between horizontal/vertical",
        "dispatcher": "hl.dsp.layout(\"togglesplit\")",
        "command": "hyprctl dispatch layoutmsg togglesplit",
        "default_key": "SUPER + J",
    },
    {
        "id": "win.popout",
        "category": "Window Management",
        "name": "Pop Window Out (Float & Pin)",
        "description": "Float focused window and pin it across workspaces",
        "dispatcher": "exec",
        "command": "omarchy-hyprland-window-pop",
        "default_key": "SUPER + O",
    },
    {
        "id": "win.pin",
        "category": "Window Management",
        "name": "Pin Active Window",
        "description": "Pin focused window across all workspaces",
        "dispatcher": "hl.dsp.window.pin()",
        "command": "hyprctl dispatch pin",
        "default_key": "SUPER + ALT + P",
    },
    {
        "id": "win.transparency",
        "category": "Window Management",
        "name": "Toggle Window Transparency",
        "description": "Toggle transparency for active window",
        "dispatcher": "exec",
        "command": "omarchy-hyprland-window-transparency-toggle",
        "default_key": "SUPER + BACKSPACE",
    },
    {
        "id": "win.gaps",
        "category": "Window Management",
        "name": "Toggle Window Gaps",
        "description": "Toggle inner and outer workspace window gaps",
        "dispatcher": "exec",
        "command": "omarchy-hyprland-window-gaps-toggle",
        "default_key": "SUPER + SHIFT + BACKSPACE",
    },
    {
        "id": "win.focus_left",
        "category": "Window Management",
        "name": "Focus Window Left",
        "description": "Move focus to the window on the left",
        "dispatcher": 'hl.dsp.focus({ direction = "l" })',
        "command": "hyprctl dispatch movefocus l",
        "default_key": "SUPER + LEFT",
    },
    {
        "id": "win.focus_right",
        "category": "Window Management",
        "name": "Focus Window Right",
        "description": "Move focus to the window on the right",
        "dispatcher": 'hl.dsp.focus({ direction = "r" })',
        "command": "hyprctl dispatch movefocus r",
        "default_key": "SUPER + RIGHT",
    },
    {
        "id": "win.focus_up",
        "category": "Window Management",
        "name": "Focus Window Up",
        "description": "Move focus to the window above",
        "dispatcher": 'hl.dsp.focus({ direction = "u" })',
        "command": "hyprctl dispatch movefocus u",
        "default_key": "SUPER + UP",
    },
    {
        "id": "win.focus_down",
        "category": "Window Management",
        "name": "Focus Window Down",
        "description": "Move focus to the window below",
        "dispatcher": 'hl.dsp.focus({ direction = "d" })',
        "command": "hyprctl dispatch movefocus d",
        "default_key": "SUPER + DOWN",
    },
    {
        "id": "mon.focus_next",
        "category": "Window Management",
        "name": "Focus Next Monitor",
        "description": "Switch active focus to the next physical monitor",
        "dispatcher": 'hl.dsp.focus({ monitor = "+1" })',
        "command": "hyprctl dispatch focusmonitor +1",
        "default_key": "CTRL + ALT + TAB",
    },
    {
        "id": "win.move_left",
        "category": "Window Management",
        "name": "Move Window Left",
        "description": "Move active window to the left in tiling layout",
        "dispatcher": "hl.dsp.window.move({ direction = \"left\" })",
        "command": "hyprctl dispatch movewindow l",
        "default_key": "SUPER + ALT + LEFT",
    },
    {
        "id": "win.move_right",
        "category": "Window Management",
        "name": "Move Window Right",
        "description": "Move active window to the right in tiling layout",
        "dispatcher": "hl.dsp.window.move({ direction = \"right\" })",
        "command": "hyprctl dispatch movewindow r",
        "default_key": "SUPER + ALT + RIGHT",
    },
    {
        "id": "win.move_up",
        "category": "Window Management",
        "name": "Move Window Up",
        "description": "Move active window up in tiling layout",
        "dispatcher": "hl.dsp.window.move({ direction = \"up\" })",
        "command": "hyprctl dispatch movewindow u",
        "default_key": "SUPER + ALT + UP",
    },
    {
        "id": "win.move_down",
        "category": "Window Management",
        "name": "Move Window Down",
        "description": "Move active window down in tiling layout",
        "dispatcher": "hl.dsp.window.move({ direction = \"down\" })",
        "command": "hyprctl dispatch movewindow d",
        "default_key": "SUPER + ALT + DOWN",
    },

    # Workspaces
    {
        "id": "ws.next",
        "category": "Workspaces",
        "name": "Next Workspace",
        "description": "Switch to next workspace",
        "dispatcher": "hl.dsp.focus({ workspace = \"e+1\" })",
        "command": "hyprctl dispatch workspace e+1",
        "default_key": "SUPER + TAB",
    },
    {
        "id": "ws.prev",
        "category": "Workspaces",
        "name": "Previous Workspace",
        "description": "Switch to previous workspace",
        "dispatcher": "hl.dsp.focus({ workspace = \"e-1\" })",
        "command": "hyprctl dispatch workspace e-1",
        "default_key": "SUPER + SHIFT + TAB",
    },
    {
        "id": "ws.previous_history",
        "category": "Workspaces",
        "name": "Previous Visited Workspace",
        "description": "Toggle focus back to the previously active workspace",
        "dispatcher": 'hl.dsp.focus({ workspace = "previous" })',
        "command": "hyprctl dispatch workspace previous",
        "default_key": "SUPER + GRAVE",
    },
    {
        "id": "mon.move_ws_left",
        "category": "Workspaces",
        "name": "Move Workspace to Left Monitor",
        "description": "Shift current workspace onto the monitor to the left",
        "dispatcher": 'hl.dsp.workspace.move({ monitor = "l" })',
        "command": "hyprctl dispatch movecurrentworkspacetomonitor l",
        "default_key": "SUPER + SHIFT + ALT + LEFT",
    },
    {
        "id": "ws.scratchpad_toggle",
        "category": "Workspaces",
        "name": "Toggle Special Scratchpad",
        "description": "Toggle overlay special workspace (scratchpad)",
        "dispatcher": 'hl.dsp.workspace.toggle_special("scratchpad")',
        "command": "hyprctl dispatch togglespecialworkspace scratchpad",
        "default_key": "SUPER + S",
    },
    {
        "id": "ws.scratchpad_moveto",
        "category": "Workspaces",
        "name": "Move to Scratchpad",
        "description": "Move focused window into special scratchpad",
        "dispatcher": 'hl.dsp.window.move({ workspace = "special:scratchpad", follow = false })',
        "command": "hyprctl dispatch movetoworkspace special:scratchpad",
        "default_key": "SUPER + ALT + S",
    },

    # Menus & Omarchy Shell
    {
        "id": "menu.root",
        "category": "Menus & System",
        "name": "Omarchy Menu",
        "description": "Summon the primary Omarchy launcher menu",
        "dispatcher": "exec",
        "command": "omarchy-menu toggle",
        "default_key": "SUPER + SPACE",
    },
    {
        "id": "menu.apps",
        "category": "Menus & System",
        "name": "Apps Menu",
        "description": "Summon the applications list menu",
        "dispatcher": "exec",
        "command": "omarchy-menu toggle apps",
        "default_key": "SUPER + ALT + SPACE",
    },
    {
        "id": "menu.system",
        "category": "Menus & System",
        "name": "System / Power Menu",
        "description": "Summon the system power/logout menu",
        "dispatcher": "exec",
        "command": "omarchy-menu toggle system",
        "default_key": "SUPER + ESCAPE",
    },
    {
        "id": "menu.keybindings",
        "category": "Menus & System",
        "name": "Keybindings Helper",
        "description": "Open keybindings quick selector",
        "dispatcher": "exec",
        "command": "omarchy-menu-keybindings",
        "default_key": "SUPER + K",
    },
    {
        "id": "shell.emojis",
        "category": "Menus & System",
        "name": "Emoji Picker",
        "description": "Open full-screen emoji selector overlay",
        "dispatcher": "exec",
        "command": "omarchy-shell shell toggle omarchy.emojis",
        "default_key": "SUPER + CTRL + E",
    },
    {
        "id": "shell.clipboard",
        "category": "Menus & System",
        "name": "Clipboard Manager",
        "description": "Open clipboard history overlay",
        "dispatcher": "exec",
        "command": "omarchy-shell shell toggle omarchy.clipboard",
        "default_key": "SUPER + CTRL + V",
    },
    {
        "id": "shell.theme",
        "category": "Menus & System",
        "name": "Theme Menu",
        "description": "Summon the Omarchy theme switcher",
        "dispatcher": "exec",
        "command": "omarchy-menu toggle theme",
        "default_key": "SUPER + SHIFT + CTRL + SPACE",
    },
    {
        "id": "shell.background",
        "category": "Menus & System",
        "name": "Background Switcher",
        "description": "Summon wallpaper selector overlay",
        "dispatcher": "exec",
        "command": "omarchy-menu toggle background",
        "default_key": "SUPER + CTRL + SPACE",
    },
    {
        "id": "shell.toggle_bar",
        "category": "Menus & System",
        "name": "Toggle Menu Bar",
        "description": "Show or hide the top status bar",
        "dispatcher": "exec",
        "command": "omarchy-toggle-bar",
        "default_key": "SUPER + SHIFT + SPACE",
    },
    {
        "id": "sys.lock",
        "category": "Menus & System",
        "name": "Lock System",
        "description": "Trigger session screen lock",
        "dispatcher": "exec",
        "command": "omarchy-system-lock",
        "default_key": "SUPER + CTRL + L",
    },
    {
        "id": "sys.screensaver",
        "category": "Menus & System",
        "name": "Screensaver",
        "description": "Start the Omarchy screensaver",
        "dispatcher": "exec",
        "command": "omarchy-launch-screensaver force",
        "default_key": "SUPER + ALT + L",
    },

    # Applications
    {
        "id": "app.terminal",
        "category": "Applications",
        "name": "Terminal",
        "description": "Terminal",
        "dispatcher": "{ omarchy = \"terminal\" }",
        "command": "omarchy-launch-terminal",
        "default_key": "SUPER + RETURN",
    },
    {
        "id": "app.browser",
        "category": "Applications",
        "name": "Browser",
        "description": "Browser",
        "dispatcher": "{ omarchy = \"browser\" }",
        "command": "omarchy-launch-browser",
        "default_key": "SUPER + SHIFT + RETURN",
    },
    {
        "id": "app.file_manager",
        "category": "Applications",
        "name": "File Manager",
        "description": "File manager",
        "dispatcher": "{ omarchy = \"nautilus\" }",
        "command": "omarchy-launch-nautilus",
        "default_key": "SUPER + SHIFT + F",
    },
    {
        "id": "app.file_manager_cwd",
        "category": "Applications",
        "name": "File Manager (Active CWD)",
        "description": "File manager (cwd)",
        "dispatcher": "{ omarchy = \"nautilus-cwd\" }",
        "command": "omarchy-launch-nautilus-cwd",
        "default_key": "SUPER + ALT + SHIFT + F",
    },
    {
        "id": "app.editor",
        "category": "Applications",
        "name": "Code Editor",
        "description": "Editor",
        "dispatcher": "{ omarchy = \"editor\" }",
        "command": "omarchy-launch-editor",
        "default_key": "SUPER + SHIFT + N",
    },
    {
        "id": "app.docker",
        "category": "Applications",
        "name": "Docker",
        "description": "Docker",
        "dispatcher": "{ tui = \"lazydocker\" }",
        "command": "lazydocker",
        "default_key": "SUPER + SHIFT + D",
    },
    {
        "id": "app.calculator",
        "category": "Applications",
        "name": "Calculator",
        "description": "Calculator",
        "dispatcher": "exec",
        "command": "omacalc",
        "default_key": "SUPER + CTRL + Q",
    },

    # Media & Screen
    {
        "id": "media.volume_up",
        "category": "Media & Audio",
        "name": "Volume Up",
        "description": "Raise audio output volume",
        "dispatcher": "exec",
        "command": "omarchy-audio-output-volume raise",
        "default_key": "XF86AudioRaiseVolume",
    },
    {
        "id": "media.volume_down",
        "category": "Media & Audio",
        "name": "Volume Down",
        "description": "Lower audio output volume",
        "dispatcher": "exec",
        "command": "omarchy-audio-output-volume lower",
        "default_key": "XF86AudioLowerVolume",
    },
    {
        "id": "media.mute",
        "category": "Media & Audio",
        "name": "Mute Audio",
        "description": "Toggle audio output mute",
        "dispatcher": "exec",
        "command": "omarchy-audio-output-volume mute-toggle",
        "default_key": "XF86AudioMute",
    },
    {
        "id": "media.mic_mute",
        "category": "Media & Audio",
        "name": "Mute Microphone",
        "description": "Toggle audio microphone mute",
        "dispatcher": "exec",
        "command": "omarchy-audio-input-mute",
        "default_key": "XF86AudioMicMute",
    },
    {
        "id": "media.screenshot",
        "category": "Media & Audio",
        "name": "Capture Screenshot",
        "description": "Capture screen or interactive slurp region",
        "dispatcher": "exec",
        "command": "omarchy-capture-screenshot",
        "default_key": "PRINT",
    },
    {
        "id": "media.screenrecord",
        "category": "Media & Audio",
        "name": "Toggle Screenrecording",
        "description": "Start or stop screenrecording",
        "dispatcher": "exec",
        "command": "omarchy-capture-screenrecording --stop-recording || omarchy-menu toggle trigger.capture.screenrecord",
        "default_key": "ALT + PRINT",
    },
    {
        "id": "media.color_picker",
        "category": "Media & Audio",
        "name": "Color Picker",
        "description": "Pick color under cursor to clipboard",
        "dispatcher": "exec",
        "command": "pkill hyprpicker || hyprpicker -a",
        "default_key": "SUPER + PRINT",
    },
    {
        "id": "media.ocr_text",
        "category": "Media & Audio",
        "name": "OCR Text from Screen",
        "description": "Extract text from selected screen area",
        "dispatcher": "exec",
        "command": "omarchy-capture-text",
        "default_key": "SUPER + CTRL + PRINT",
    },
    # Workspaces 1-10 Switching & Window Movement
    *[
        {
            "id": f"ws.switch_{i}",
            "category": "Workspaces",
            "name": f"Switch to Workspace {i}",
            "description": f"Switch active focus to workspace {i}",
            "dispatcher": f'hl.dsp.focus({{ workspace = "{i}" }})',
            "command": f"hyprctl dispatch workspace {i}",
            "default_key": f"SUPER + {i % 10}",
        }
        for i in range(1, 11)
    ],
    *[
        {
            "id": f"ws.move_{i}",
            "category": "Workspaces",
            "name": f"Move Window to Workspace {i}",
            "description": f"Move active window to workspace {i}",
            "dispatcher": f'hl.dsp.window.move({{ workspace = "{i}" }})',
            "command": f"hyprctl dispatch movetoworkspace {i}",
            "default_key": f"SUPER + SHIFT + {i % 10}",
        }
        for i in range(1, 11)
    ],
    *[
        {
            "id": f"ws.movesilent_{i}",
            "category": "Workspaces",
            "name": f"Move Window to Workspace {i} (Silent)",
            "description": f"Move active window to workspace {i} without switching focus",
            "dispatcher": f'hl.dsp.window.move({{ workspace = "{i}", follow = false }})',
            "command": f"hyprctl dispatch movetoworkspacesilent {i}",
            "default_key": f"SUPER + SHIFT + ALT + {i % 10}",
        }
        for i in range(1, 11)
    ],
    # Window Swapping
    {
        "id": "win.swap_left",
        "category": "Window Management",
        "name": "Swap Window Left",
        "description": "Swap active window with the window to the left",
        "dispatcher": 'hl.dsp.window.swap({ direction = "l" })',
        "command": "hyprctl dispatch swapwindow l",
        "default_key": "SUPER + SHIFT + LEFT",
    },
    {
        "id": "win.swap_right",
        "category": "Window Management",
        "name": "Swap Window Right",
        "description": "Swap active window with the window to the right",
        "dispatcher": 'hl.dsp.window.swap({ direction = "r" })',
        "command": "hyprctl dispatch swapwindow r",
        "default_key": "SUPER + SHIFT + RIGHT",
    },
    {
        "id": "win.swap_up",
        "category": "Window Management",
        "name": "Swap Window Up",
        "description": "Swap active window with the window above",
        "dispatcher": 'hl.dsp.window.swap({ direction = "u" })',
        "command": "hyprctl dispatch swapwindow u",
        "default_key": "SUPER + SHIFT + UP",
    },
    {
        "id": "win.swap_down",
        "category": "Window Management",
        "name": "Swap Window Down",
        "description": "Swap active window with the window below",
        "dispatcher": 'hl.dsp.window.swap({ direction = "d" })',
        "command": "hyprctl dispatch swapwindow d",
        "default_key": "SUPER + SHIFT + DOWN",
    },
    # Media Playback Controls
    {
        "id": "media.play_pause",
        "category": "Media & Audio",
        "name": "Play / Pause Media",
        "description": "Toggle media playback",
        "dispatcher": "exec",
        "command": "omarchy-shell media playPause",
        "default_key": "XF86AudioPlay",
    },
    {
        "id": "media.next_track",
        "category": "Media & Audio",
        "name": "Next Track",
        "description": "Skip to next media track",
        "dispatcher": "exec",
        "command": "omarchy-shell media next",
        "default_key": "XF86AudioNext",
    },
    {
        "id": "media.prev_track",
        "category": "Media & Audio",
        "name": "Previous Track",
        "description": "Return to previous media track",
        "dispatcher": "exec",
        "command": "omarchy-shell media previous",
        "default_key": "XF86AudioPrev",
    },
    # Display Brightness
    {
        "id": "media.brightness_up",
        "category": "Media & Audio",
        "name": "Raise Brightness",
        "description": "Increase display brightness by 5%",
        "dispatcher": "exec",
        "command": "omarchy-brightness-display +5%",
        "default_key": "XF86MonBrightnessUp",
    },
    {
        "id": "media.brightness_down",
        "category": "Media & Audio",
        "name": "Lower Brightness",
        "description": "Decrease display brightness by 5%",
        "dispatcher": "exec",
        "command": "omarchy-brightness-display 5%-",
        "default_key": "XF86MonBrightnessDown",
    },
]

_INSTALLED_APPS_CACHE = None

_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


# --- snapshot stamps and the writer lock ------------------------------------
#
# Every write is a compare-and-swap: the editor stamps the snapshot it loaded
# (mtime + size + content hash) and the writer re-reads the file under a lock,
# refusing the write when the bytes changed underneath it. ``mtime_ns`` is sent
# as a string because the panel's JavaScript number cannot represent a
# nanosecond epoch exactly (it is > 2^53), which would make every retry look
# stale.

def _stamp_from_raw(raw: bytes, st=None, truncated=None) -> dict:
    # ``size`` is the real file size from stat (not the bytes we could read):
    # the reader stops at MAX_FILE_BYTES + 1, and an over-cap file must still
    # report how big it really is. ``truncated`` says the SHA-256 covers only
    # that prefix. Writers refuse over-cap files, so this flag is diagnostic,
    # but it keeps the stamp honest instead of implying a full-content hash.
    real_size = int(getattr(st, "st_size", len(raw))) if st is not None else len(raw)
    is_truncated = len(raw) > MAX_FILE_BYTES if truncated is None else bool(truncated)
    return {
        "exists": True,
        "size": real_size,
        "truncated": is_truncated,
        "mtime_ns": str(getattr(st, "st_mtime_ns", 0) or 0),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def _absent_stamp() -> dict:
    return {"exists": False, "size": 0, "truncated": False, "unstable": False,
            "mtime_ns": "0", "sha256": _EMPTY_SHA256}


def _read_fd_stamped(fd, max_bytes: int = MAX_FILE_BYTES):
    """Read an open regular-file fd and prove the bytes did not move.

    ``fstat`` before and after the read catches an in-place rewrite: a changed
    size/mtime, or a short read while the file fit under the cap, means the
    returned bytes are torn. Returns ``(raw, stat, unstable)``.
    """
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("not a regular file")
    chunks = []
    remaining = max_bytes + 1
    while remaining > 0:
        chunk = os.read(fd, min(65536, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    raw = b"".join(chunks)
    st2 = os.fstat(fd)
    unstable = (st2.st_size != st.st_size
                or st2.st_mtime_ns != st.st_mtime_ns
                or (st.st_size <= max_bytes and len(raw) != st.st_size))
    return raw, st, unstable


def compute_file_stamp(path: str) -> dict:
    """Snapshot stamp for ``path``: existence, size, mtime and content hash.

    Read failures fail closed: an unreadable path is reported as absent with an
    ``error`` field, and an in-place rewrite during the read sets ``unstable``
    (which never matches). The writer refuses to CAS against either.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return _absent_stamp()
    except OSError as exc:
        stamp = _absent_stamp()
        stamp["error"] = str(exc)
        return stamp
    try:
        raw, st, unstable = _read_fd_stamped(fd)
    except ValueError:
        stamp = _absent_stamp()
        stamp["error"] = "not a regular file"
        return stamp
    except OSError as exc:
        stamp = _absent_stamp()
        stamp["error"] = str(exc)
        return stamp
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    stamp = _stamp_from_raw(raw, st)
    stamp["unstable"] = unstable
    return stamp


def _stamp_matches(expected, actual) -> bool:
    """True when ``expected`` (from the editor) describes ``actual`` (on disk)."""
    if not isinstance(expected, dict) or not isinstance(actual, dict):
        return False
    if expected.get("unstable") or actual.get("unstable"):
        return False
    if bool(expected.get("exists")) != bool(actual.get("exists")):
        return False
    if not actual.get("exists"):
        return True
    try:
        return (str(expected.get("mtime_ns")) == str(actual.get("mtime_ns"))
                and int(expected.get("size")) == int(actual.get("size"))
                and bool(expected.get("truncated", False))
                == bool(actual.get("truncated", False))
                and str(expected.get("sha256", "")) == str(actual.get("sha256", "")))
    except (TypeError, ValueError):
        return False


def _lock_file_path(path: str) -> str:
    """Stable lock path that never lands beside the user's config file.

    A lock file next to ``bindings.lua`` is permanent by design (removing it
    would reintroduce the classic unlink race), so a dotfile-managed
    ``~/.config/hypr -> ~/dotfiles`` link would leave ``bindings.lua.lock`` in
    the dotfiles repo for ``git add -A``/chezmoi to commit. Keep it in
    ``$XDG_RUNTIME_DIR`` (per-user, tmpfs, cleared on logout) keyed by a hash of
    the resolved target, so a writer following a symlink and one using the link
    share the same lock. Fall back to a per-user temp directory, never the
    config directory.
    """
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime and os.path.isdir(runtime) and os.access(runtime, os.W_OK | os.X_OK):
        lock_dir = os.path.join(runtime, "meviusisback.keybinds")
    else:
        lock_dir = os.path.join(tempfile.gettempdir(),
                                f"meviusisback-keybinds-{os.getuid()}")
    digest = hashlib.sha256(os.path.realpath(path).encode("utf-8")).hexdigest()
    return os.path.join(lock_dir, "bindings-" + digest + ".lock")


class _WriterLock:
    """Identity of the held lock, re-checkable immediately before a commit.

    ``flock`` serialises holders of one inode. A same-user process can unlink or
    replace the lock path, after which a second instance locks a different inode;
    comparing ``(st_dev, st_ino)`` against the path at acquisition and again
    before every commit makes that detectable, so we refuse instead of silently
    running unserialised.
    """

    def __init__(self, fd, path, stat_result):
        self.fd = fd
        self.path = path
        self.dev = stat_result.st_dev
        self.ino = stat_result.st_ino

    def verify(self):
        try:
            current = os.stat(self.path, follow_symlinks=False)
        except OSError as exc:
            raise ValueError(f"the writer lock disappeared; refusing to commit: {exc}")
        if stat.S_ISLNK(current.st_mode) or (current.st_dev, current.st_ino) != (self.dev, self.ino):
            raise ValueError("the writer lock was replaced; refusing to commit")


@contextlib.contextmanager
def _exclusive_file_lock(path: str):
    """Hold an exclusive advisory lock for the whole read-modify-write.

    A separate lock file is used rather than the config file itself because
    every successful write replaces the config inode with ``os.replace``; locking
    the file would leave two writers holding locks on two different inodes. The
    lock lives outside the config tree (see ``_lock_file_path``) so creating it
    for a read, or before a refused stale write returns, leaves nothing for git
    or a dotfile manager to pick up. The yielded token is re-verified right
    before each commit (``os.replace``).
    """
    if fcntl is None:  # pragma: no cover - Linux is the only supported target
        yield None
        return
    lock_path = _lock_file_path(path)
    directory = os.path.dirname(lock_path) or "."
    fd = None
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        # Do not trust a pre-existing shared directory (notably the fallback in
        # /tmp): the lock only serialises our writers if others cannot write it.
        if stat.S_IMODE(os.stat(directory).st_mode) != 0o700:
            os.chmod(directory, 0o700)
        # O_NOFOLLOW: a pre-planted symlink at the lock path must not redirect
        # the open. The fstat/stat identity check below covers unlinking after
        # the open (which O_NOFOLLOW alone cannot).
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        held = os.fstat(fd)
        token = _WriterLock(fd, lock_path, held)
        token.verify()
    except OSError as exc:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        raise ValueError(f"cannot lock {path} for writing: {exc}")
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        raise
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        # Acquire-then-check: an unlink between open and flock would otherwise
        # leave us locked on an inode nobody else can see.
        token.verify()
        yield token
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


class _StaleCommit(Exception):
    """Raised when the last-moment CAS inside an atomic writer loses."""

    def __init__(self, stamp, proposed):
        super().__init__("stale")
        self.stamp = stamp
        self.proposed = proposed


def _stale_result(current_stamp: dict, proposed) -> dict:
    return {
        "success": False,
        "stale": True,
        "stamp": current_stamp,
        "proposed": proposed,
        "error": ("the file changed on disk since this edit was opened; your "
                  "change was kept — review it against the new file and save again"),
    }


def _stale_or_none(result):
    """Return a stale result unchanged, else None (the write either ran or is a
    successful no-op)."""
    if isinstance(result, dict) and result.get("stale"):
        return result
    return None


def _atomic_write_bindings_file(resolved_path: str, content: str, target_dir: str,
                                exists: bool, writer_lock=None,
                                expected_stamp=None, proposed=None):
    """Commit ``content`` with a same-directory temp file + ``os.replace``.

    A concurrent reader sees either the old snapshot or the complete new one,
    never a truncated/partial file. The owner bits are preserved and group/world
    write (and read: a command can carry a secret) are stripped. The temp path
    is verified against the inode we wrote to (a check-then-act is not enough),
    and the writer lock is re-verified immediately before the replace.
    """
    fd, temp_file = tempfile.mkstemp(dir=target_dir, prefix=".bindings_", suffix=".tmp")
    try:
        temp_stat = os.fstat(fd)
        if exists:
            try:
                mode = stat.S_IMODE(os.stat(resolved_path).st_mode)
            except OSError:
                mode = 0o600
            mode &= ~(stat.S_IWGRP | stat.S_IWOTH | stat.S_IRGRP | stat.S_IROTH
                      | stat.S_ISUID | stat.S_ISGID)
            try:
                os.fchmod(fd, mode | stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        try:
            link_stat = os.lstat(temp_file)
        except OSError:
            raise ValueError("temp write path disappeared; refusing to commit")
        if (stat.S_ISLNK(link_stat.st_mode)
                or (link_stat.st_dev, link_stat.st_ino)
                != (temp_stat.st_dev, temp_stat.st_ino)):
            raise ValueError("temp write path was replaced; refusing to commit")
        if writer_lock is not None:
            writer_lock.verify()
        # Last-moment CAS: the temp file is complete, so this is the narrowest
        # window we can offer a non-cooperating writer. (The lock cannot stop
        # one; it only serialises our own writers.)
        if expected_stamp is not None:
            current_stamp = compute_file_stamp(resolved_path)
            if not _stamp_matches(expected_stamp, current_stamp):
                raise _StaleCommit(current_stamp, proposed)
        os.replace(temp_file, resolved_path)
    except BaseException:
        if os.path.exists(temp_file):
            try:
                os.unlink(temp_file)
            except BaseException:
                pass
        raise


def _read_bounded_regular_file(path: str, max_bytes: int = MAX_FILE_BYTES):
    """Read at most ``max_bytes`` from ``path``, never blocking on a FIFO.

    Unlike the write path this follows symlinks on purpose (dotfile-managed
    configs and packaged ``.desktop`` links must stay readable), but O_NONBLOCK
    plus the S_ISREG fstat close the FIFO-blocking and device-target holes. The
    cap is byte-exact: an oversized file reads ``max_bytes + 1`` bytes and is
    refused, so a caller can never act on a silently truncated read.
    Returns None for missing, non-regular or oversized paths.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    f = None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        f = os.fdopen(fd, "rb")
        raw = f.read(max_bytes + 1)
    finally:
        if f is not None:
            f.close()
        else:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw) > max_bytes:
        return None
    return raw.decode("utf-8")


def get_installed_apps(dirs=None):
    """Scan standard XDG application directories for launchable applications.
    Returns a sorted list of unique applications: [{'name': ..., 'exec': ..., 'icon': ..., 'comment': ..., 'terminal': bool}]

    Every entry is read through the bounded reader (size cap, no FIFO block) and
    the scan itself is capped, so a planted or corrupt ``.desktop`` cannot turn
    the panel's model build into an unbounded read.
    """
    global _INSTALLED_APPS_CACHE
    if dirs is None and _INSTALLED_APPS_CACHE is not None:
        return _INSTALLED_APPS_CACHE

    apps = []
    seen = set()
    dirs_is_default = dirs is None
    if dirs is None:
        dirs = [
            os.path.expanduser("~/.local/share/applications"),
            "/usr/share/applications",
            "/usr/local/share/applications",
        ]

    file_count = 0
    total_read = 0
    for app_dir in dirs:
        if not os.path.isdir(app_dir):
            continue
        # scandir stops at MAX_APP_FILES: glob would materialise (and sort) the
        # whole directory before either cap was consulted.
        try:
            with os.scandir(app_dir) as entries:
                names = []
                for entry in entries:
                    if entry.name.endswith(".desktop"):
                        names.append(entry.path)
                        if len(names) >= MAX_APP_FILES:
                            break
        except OSError:
            continue
        for desktop_file in sorted(names):
            if total_read > MAX_APP_TOTAL_READ:
                break
            file_count += 1
            try:
                contents = _read_bounded_regular_file(desktop_file)
            except (OSError, UnicodeDecodeError):
                continue
            if contents is None:
                continue
            total_read += len(contents.encode("utf-8"))
            cp = configparser.RawConfigParser()
            try:
                cp.read_string(contents)
                if not cp.has_section("Desktop Entry"):
                    continue
                entry = cp["Desktop Entry"]
                if entry.get("Type", "Application") != "Application":
                    continue
                if entry.get("NoDisplay", "false").lower() == "true":
                    continue
                if entry.get("Hidden", "false").lower() == "true":
                    continue

                # Cap every field that reaches the panel: StdioCollector has no
                # byte ceiling, so a hostile .desktop could otherwise push a
                # multi-megabyte payload that the GUI thread must parse.
                name = entry.get("Name", "").strip()[:MAX_TEXT_LEN]
                exec_cmd = entry.get("Exec", "").strip()[:MAX_CMD_LEN]
                if not name or not exec_cmd:
                    continue

                # Strip field codes like %u, %f, %F, %U, --uri=%u, and trailing --
                clean_exec = re.sub(r'--\w+=%[a-zA-Z%]', '', exec_cmd)
                clean_exec = re.sub(r'["\']?%[a-zA-Z%]["\']?', '', clean_exec)
                clean_exec = re.sub(r'\s+--\s*$', '', clean_exec.strip())
                clean_exec = " ".join(clean_exec.split())
                if not clean_exec:
                    clean_exec = exec_cmd

                key = name.lower()
                if key in seen:
                    continue
                seen.add(key)

                apps.append({
                    "name": name,
                    "exec": clean_exec,
                    "icon": entry.get("Icon", "").strip()[:MAX_TEXT_LEN],
                    "comment": entry.get("Comment", "").strip()[:MAX_TEXT_LEN],
                    "terminal": entry.get("Terminal", "false").lower() == "true",
                })
            except Exception:
                continue

    apps.sort(key=lambda x: x["name"].lower())
    if dirs_is_default:
        _INSTALLED_APPS_CACHE = apps
    return apps



def normalize_key_chord(key_chord: str) -> str:
    """Normalize a key combination string to standard 'MOD1 + MOD2 + KEY' format."""
    if not key_chord:
        return ""

    chord = key_chord.strip()
    trailing_key = None
    if chord.endswith("++"):
        chord = chord[:-1]
        trailing_key = "+"
    elif chord.endswith("+") and chord != "+":
        trailing_key = "+"
        chord = chord[:-1]

    raw_parts = [p.strip() for p in chord.split("+") if p.strip()]
    if trailing_key:
        raw_parts.append(trailing_key)
    if not raw_parts:
        return ""

    mods = []
    main_key = ""

    for idx, part in enumerate(raw_parts):
        upper = part.upper()
        # "ALT + Alt_R" means Right-Alt on its own (Omarchy ships it for
        # push-to-talk). Folding Alt_R into the ALT modifier turned the chord into
        # the keysym-less "ALT": an edit rewrote the shortcut and 'disable'
        # reported a still-bound key as off.
        if idx == len(raw_parts) - 1 and upper in (
                "SUPER_L", "SUPER_R", "ALT_L", "ALT_R", "SHIFT_L", "SHIFT_R",
                "CONTROL_L", "CONTROL_R"):
            main_key = upper
            continue
        if upper in ("SUPER", "WIN", "LOGO", "SUPER_L", "SUPER_R", "META", "MOD4"):
            if "SUPER" not in mods:
                mods.append("SUPER")
        elif upper in ("SHIFT", "SHIFT_L", "SHIFT_R"):
            if "SHIFT" not in mods:
                mods.append("SHIFT")
        elif upper in ("CTRL", "CONTROL", "CONTROL_L", "CONTROL_R"):
            if "CTRL" not in mods:
                mods.append("CTRL")
        elif upper in ("ALT", "ALT_L", "ALT_R", "MOD1"):
            if "ALT" not in mods:
                mods.append("ALT")
        else:
            main_key = part

    mods.sort(key=lambda m: MODIFIER_ORDER.get(m, 99))

    SYMBOL_MAP = {
        ",": "comma",
        ".": "period",
        "/": "slash",
        "-": "minus",
        "=": "equal",
        "[": "bracketleft",
        "]": "bracketright",
        ";": "semicolon",
        "'": "apostrophe",
        "\\": "backslash",
        "`": "grave",
        "+": "plus",
    }

    if main_key:
        upper_k = main_key.upper()
        lower_k = main_key.lower()
        if upper_k in ("RETURN", "ENTER", "SPACE", "ESCAPE", "TAB", "BACKSPACE", "DELETE", "PRINT"):
            main_key = upper_k
        elif upper_k in ("LEFT", "RIGHT", "UP", "DOWN"):
            main_key = upper_k
        elif upper_k.startswith("F") and upper_k[1:].isdigit():
            main_key = upper_k
        elif main_key in SYMBOL_MAP:
            main_key = SYMBOL_MAP[main_key]
        elif lower_k in SYMBOL_MAP.values():
            main_key = lower_k
        elif len(main_key) == 1:
            main_key = main_key.upper()

    if mods and main_key:
        out = f"{' + '.join(mods)} + {main_key}"
    elif mods and not main_key:
        out = " + ".join(mods)
    else:
        out = main_key
    if len(out) > MAX_KEY_LEN or UNSAFE_KEY_RE.search(out or ""):
        return ""
    return out



def get_mouse_scroll_settings():
    """Read the compositor's scroll factor and natural-scroll flag.

    One resolver, one short timeout, and an explicit `available` flag: the old
    version spawned hyprctl twice with a 10 s timeout each (a wedged compositor
    added 20 s to every `list`), and an empty trusted path made argv[0] = "" whose
    failure was swallowed, so the panel showed 1.0/False as if read.
    """
    settings = {"natural_scroll": False, "scroll_factor": 1.0, "available": False}
    hyprctl = _hyprctl()
    if not hyprctl:
        return settings
    for name, key in (("input:scroll_factor", "float"), ("input:natural_scroll", "bool")):
        try:
            # Same group kill as reload: a wedged hyprctl used to leave its own
            # children behind on every `list`.
            _rc, _out, _err = _run_in_own_group([hyprctl, "getoption", name, "-j"], 2)
        except Exception:
            continue
        if _rc != 0:
            continue
        try:
            data = json.loads(_out or "")
        except ValueError:
            continue
        if key in data:
            settings["scroll_factor" if key == "float" else "natural_scroll"] = (
                float(data["float"]) if key == "float" else bool(data["bool"]))
            settings["available"] = True
    return settings


def _read_first_line(path: str, max_bytes: int = 256):
    """First newline-delimited line of ``path``, never reading past the line.

    Only the first line decides the region, so trailing content in the file
    must not change the answer. Non-regular paths and FIFOs are refused like
    every other read. A first line longer than ``max_bytes`` comes back
    truncated, which can never match a valid region name.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunk = b""
        while b"\n" not in chunk and len(chunk) <= max_bytes:
            more = os.read(fd, max_bytes + 1 - len(chunk))
            if not more:
                break
            chunk += more
    except OSError:
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    return chunk.split(b"\n", 1)[0].decode("utf-8", errors="replace")


def _active_region():
    """Region name Hyprland would load, read the way o.region() reads it.

    $OMARCHY_REGION_FILE wins over /etc/omarchy/region, and o.region() returns
    the raw first line (``file:read("*l")``) unstripped: only a missing file or
    an empty first line maps to "global". A name with stray whitespace, a CR or
    any other character outside REGION_NAME_RE yields "" (no region bindings) —
    the regex is deliberate hardening beyond Lua's unchecked require path,
    which would build a module name from whatever the line says.
    """
    path = os.environ.get("OMARCHY_REGION_FILE") or REGION_FILE_PATH
    line = _read_first_line(path)
    if line:
        return line if REGION_NAME_RE.match(line) else ""
    return "global"


def _default_bindings_from_content(content, fname):
    """Rows for every o.bind() statement in one shipped defaults file.

    ``fname`` is the path relative to DEFAULT_BINDINGS_DIR ("regions/global.lua"
    for a region file) and selects the row's ``file`` and category.
    """
    rows = []
    is_region = fname.startswith("regions/")

    cat = "General"
    base = os.path.basename(fname).replace(".lua", "")
    if is_region or base == "applications":
        # Region files hold the preinstalled apps and web apps, pulled in by
        # applications.lua.
        cat = "Applications"
    elif base == "tiling":
        cat = "Window Management"
    elif base == "media":
        cat = "Media & Audio"
    elif base == "utilities":
        cat = "Menus & System"
    elif base == "clipboard":
        cat = "Clipboard"
    elif base in ("voxtype", "dictation"):
        cat = "AI & Voice"

    for _unit_lines, unit_text, unit_is_comment in _lua_units(content.splitlines()):
        if unit_is_comment or not unit_text:
            continue
        stripped = unit_text.strip()

        parsed = _parse_bind_line(stripped)
        if not parsed:
            continue

        raw_key, desc, action_raw, opts_raw = parsed
        fn_name = _bind_fn(stripped)

        norm_key = normalize_key_chord(raw_key)
        # o.bind_toggle prefixes "omarchy-toggle-" itself, so the stored third
        # argument is the toggle NAME. Rewriting it here made a re-emitted row
        # run "omarchy-toggle-omarchy-toggle-bar".
        if not desc:
            desc = action_raw.strip('"\'')

        is_release = opts_raw and ("on_release = true" in opts_raw or "on_release=true" in opts_raw)

        decoded_cmd, _end, _ok = _read_lua_string((action_raw or "").strip(), 0)
        rows.append({
            "source": "default",
            "file": fname,
            "command": decoded_cmd if (_ok and decoded_cmd is not None
                                       and not _is_raw_dispatcher(action_raw)) else "",
            "key": norm_key,
            "raw_key": raw_key,
            "description": desc,
            "action": action_raw,
            "opts": opts_raw or "",
            "fn": fn_name,
            "category": cat,
            "is_mouse": "mouse" in raw_key.lower() or "mouse" in (opts_raw or ""),
            "is_release": is_release,
        })
    return rows


def parse_default_bindings():
    """Parse the default keybindings shipped with Omarchy, plus the active region's."""
    bindings = []
    if not os.path.isdir(DEFAULT_BINDINGS_DIR):
        return bindings

    file_count = 0
    total_read = 0
    try:
        names = sorted(os.listdir(DEFAULT_BINDINGS_DIR))
    except OSError:
        # An unreadable directory must not turn the whole model build into a
        # traceback (the panel would show an empty list and no error at all).
        return bindings
    for fname in names:
        if file_count >= MAX_DIR_FILES or total_read > MAX_TOTAL_READ:
            break
        file_count += 1
        if not fname.endswith(".lua"):
            continue
        filepath = os.path.join(DEFAULT_BINDINGS_DIR, fname)
        # Same bounded reader as every other path: a FIFO planted in this
        # directory used to block `list` forever, and an oversized file was
        # silently truncated mid-statement.
        try:
            content = _read_bounded_regular_file(filepath)
        except (OSError, UnicodeDecodeError):
            continue
        if content is None:
            continue
        total_read += len(content.encode("utf-8"))
        bindings.extend(_default_bindings_from_content(content, fname))

    # Region bindings (ChatGPT, YouTube, X, ...) live in regions/<region>.lua and
    # are pulled in by applications.lua through require_optional.module(...)
    # inside `if o.preinstalled_bindings_enabled() then`. regions/ is a
    # subdirectory, so the top-level walk above never saw them and a user bind on
    # one of their chords armed both apps with no conflict shown. Parse only the
    # file Hyprland itself would load: a cn machine gets cn.lua, not global.lua;
    # an unknown region (module not found) loads nothing; and the removed-
    # preinstalls marker skips the require altogether.
    if (file_count < MAX_DIR_FILES and total_read <= MAX_TOTAL_READ
            and not os.path.exists(PREINSTALLS_REMOVED_MARKER)):
        region = _active_region()
        if region:
            rel_path = "regions/" + region + ".lua"
            filepath = os.path.join(DEFAULT_BINDINGS_DIR, "regions", region + ".lua")
            try:
                content = _read_bounded_regular_file(filepath)
            except (OSError, UnicodeDecodeError):
                content = None
            if content is not None:
                size = len(content.encode("utf-8"))
                if total_read + size <= MAX_TOTAL_READ:
                    bindings.extend(_default_bindings_from_content(content, rel_path))

    return bindings


def parse_user_bindings():
    """
    Parse user overrides from ~/.config/hypr/bindings.lua.

    Reads through the bounded, non-blocking reader (byte-exact 64 KiB cap, no
    FIFO block, symlinks followed for dotfile-managed configs). Parsing works on
    logical Lua units, so commented-out text inside ``--[[ ]]`` blocks is never
    mistaken for a live unbind/bind.
    """
    result = {
        "raw_content": "",
        "unbinds": set(),
        "binds": [],
        "mouse_binds": [],
    }

    try:
        content = _read_bounded_regular_file(USER_BINDINGS_PATH)
    except (OSError, UnicodeDecodeError):
        return result
    if content is None:
        return result
    result["raw_content"] = content

    for _lines, text, is_comment in _lua_units(_split_lines(content)[0]):
        if is_comment or not text:
            continue

        # `hl["unbind"]("K")` is legal Lua and Hyprland honours it; the anchored
        # spelling alone showed such a chord as still bound.
        m_unbind = _search_in_code(
            r'hl\s*(?:\.\s*unbind|\[\s*["\']unbind["\']\s*\])\s*\(', text)
        if m_unbind:
            _unbind_key, _unbind_end, _unbind_ok = _read_lua_string(text, m_unbind.end())
            if _unbind_ok and _unbind_key:
                result["unbinds"].add(normalize_key_chord(_unbind_key))
                continue

        parsed = _parse_bind_line(text)
        if parsed:
            raw_key, desc, action_raw, opts_raw = parsed
            norm_key = normalize_key_chord(raw_key)

            literal_cmd = ""
            if not _is_raw_dispatcher(action_raw):
                value, _end, ok = _read_lua_string((action_raw or "").strip(), 0)
                if ok and value is not None:
                    literal_cmd = value

            entry = {
                "source": "user",
                "key": norm_key,
                "raw_key": raw_key,
                "description": desc or action_raw.strip('"\''),
                # raw description as written (nil/empty stays empty) and the
                # decoded literal command: the editor needs both so an untouched
                # save is byte-stable and an in-place edit can identify the line.
                "description_raw": desc or "",
                "command": literal_cmd,
                "action": action_raw,
                "opts": opts_raw or "",
                "fn": _bind_fn(text),
                "is_mouse": "mouse" in raw_key.lower() or "mouse" in (opts_raw or ""),
                "is_release": opts_raw and ("on_release = true" in opts_raw or "on_release=true" in opts_raw),
            }

            if entry["is_mouse"]:
                result["mouse_binds"].append(entry)
            # A mouse binding is still a user binding: it must be matched to the
            # default row it overrides. Kept only in mouse_binds, saving one made
            # its default row read "disabled" and the panel's Enable then deleted it.
            result["binds"].append(entry)

    return result


def _chords_disabled_by_unbind():
    """Chords that Hyprland ends up with NO binding for.

    ``hl.unbind(k)`` removes the binds on ``k`` registered BEFORE it, so an unbind
    at the top shadows only the default while a user bind after it stays live. Only
    a chord whose unbind comes after its last bind (or that has no bind at all) is
    actually disabled.
    """
    try:
        content = _read_bounded_regular_file(USER_BINDINGS_PATH)
    except (OSError, UnicodeDecodeError):
        content = None
    if not content:
        return set()
    last_bind = {}
    last_unbind = {}
    for index, (_lines, text, is_comment) in enumerate(_lua_units(content.splitlines())):
        if is_comment or not text:
            continue
        m_unbind = _search_in_code(
            r'\bhl\s*(?:\.\s*unbind|\[\s*["\']unbind["\']\s*\])\s*\(', text)
        if m_unbind:
            value, _end, ok = _read_lua_string(text, m_unbind.end())
            if ok and value:
                last_unbind[normalize_key_chord(value)] = index
            continue
        parsed = _parse_bind_line(text)
        if parsed:
            last_bind[normalize_key_chord(parsed[0])] = index
    return {k for k in last_unbind
            if k not in last_bind or last_unbind[k] > last_bind[k]}


def build_complete_model():
    """
    Construct the unified model of active bindings, catalog, conflicts, and mouse scroll settings.
    """
    default_binds = parse_default_bindings()
    user_state = parse_user_bindings()
    disabled_chords = _chords_disabled_by_unbind()

    rebound_defaults_map = {}
    _emitted_rebound = set()
    matched_user_rows = set()  # id() of the rows paired as a moved override
    matched_user_bind_keys = set()  # the chords they left, for conflict bookkeeping

    for _pass in (False, True):
        for ub in user_state["binds"]:
            if id(ub) in matched_user_rows:
                continue
            # Different-chord rows (a default that moved away) claim their default
            # first; a same-chord row pairs only with a default that was not moved,
            # so a renamed in-place override keeps its 'modified' status and Reset.
            matched = next(
                (d for d in default_binds
                 if d["action"] == ub["action"] and d["key"] in user_state["unbinds"]
                 and ((ub["key"] != d["key"]) if not _pass else (ub["key"] == d["key"]))),
                None
            )
            if matched and matched["key"] not in rebound_defaults_map:
                # One default row can stand for one moved binding: a second user row
                # with the same action must stay visible as its own custom row instead
                # of silently disappearing from the model.
                rebound_defaults_map[matched["key"]] = (ub, matched)
                matched_user_rows.add(id(ub))
                matched_user_bind_keys.add(ub["key"])

    all_active = []

    # 1. Iterate defaults
    for d in default_binds:
        k = d["key"]

        if k in rebound_defaults_map:
            ub, matched_default = rebound_defaults_map[k]
            if k not in _emitted_rebound:
                _emitted_rebound.add(k)
                item = dict(ub)
                item["status"] = "modified"
                item["category"] = matched_default.get("category", "Custom")
                item["default_key"] = k
                # The default this row actually replaces, not whichever default
                # happens to come first on the chord (ALT+TAB carries two).
                item["default_action"] = matched_default.get("action", "")
                all_active.append(item)
            if d.get("action") != matched_default.get("action"):
                # The OTHER default on this chord: a moved default's unbind kills it
                # unless the file re-emits it after the unbind to keep it live (what
                # moving one row of a multi-default chord writes).
                _kept_row = next(
                    (ub for ub in user_state["binds"]
                     if ub["key"] == k and id(ub) not in matched_user_rows
                     and _identity_value(ub.get("action")) == _identity_value(d.get("action"))
                     and (ub.get("description") or "").strip().lower()
                     == (d.get("description") or "").strip().lower()),
                    None)
                if _kept_row is not None and k not in disabled_chords:
                    matched_user_rows.add(id(_kept_row))
                    kept = dict(d)
                    kept["status"] = "default"
                    kept["default_key"] = k
                    all_active.append(kept)
                    continue
                # Otherwise it is dead now: keep it listed disabled so it can be
                # seen and reset instead of vanishing from the panel.
                sibling = dict(d)
                sibling["status"] = "disabled"
                sibling["disabled_row"] = True
                sibling["default_key"] = k
                all_active.append(sibling)
            continue

        _candidates = [ub for ub in user_state["binds"]
                       if ub["key"] == k and id(ub) not in matched_user_rows
                       and not ub.get("_consumed_by_default")]
        # Only an hl.unbind actually removes the shipped default: an o.bind on
        # the same chord without one ADDS a binding, so the default stays live
        # and both fire. Pairing the user row to the default (and hiding the
        # default) is only true once the chord was unbound.
        if k not in user_state["unbinds"]:
            _candidates = []
        # Prefer the row that names THIS default: ALT+TAB carries two defaults, and
        # taking whichever came first labelled the user's row CUSTOM and re-listed the
        # real default as a phantom duplicate. An unmatched row waits for the default
        # it belongs to; only the chord's LAST default falls back to it.
        same_key_user_bind = next(
            (ub for ub in _candidates
             if ub.get("description", "").strip().lower() == d["description"].strip().lower()
             or _identity_value(ub.get("action")) == _identity_value(d["action"])),
            None)
        if same_key_user_bind is None and _candidates and _is_last_default_on_chord(d, default_binds):
            same_key_user_bind = _candidates[0]
            # This default is now shadowed by a binding that names something else:
            # keep it listed as a disabled row instead of dropping it from the panel.
            _shadowed_default = dict(d)
            _shadowed_default["status"] = "disabled"
            _shadowed_default["disabled_row"] = True
            _shadowed_default["default_key"] = k
            all_active.append(_shadowed_default)
        if same_key_user_bind:
            item = dict(same_key_user_bind)
            item["status"] = "modified" if same_key_user_bind["description"].lower() == d["description"].lower() else "custom"
            item["category"] = d.get("category", "Custom")
            item["default_key"] = k
            item["default_action"] = d["action"]
            all_active.append(item)
            # Only THIS row is consumed: another user binding on the same chord is a
            # real binding (and a real conflict) and must stay in the list.
            same_key_user_bind["_consumed_by_default"] = True
            continue

        if k in user_state["unbinds"]:
            item = dict(d)
            item["status"] = "disabled"
            item["default_key"] = k
            all_active.append(item)
            continue

        item = dict(d)
        item["status"] = "default"
        item["default_key"] = k
        all_active.append(item)

    # 2. Append custom user bindings
    for ub in user_state["binds"]:
        if ub.get("_consumed_by_default") or id(ub) in matched_user_rows:
            continue
        item = dict(ub)
        item["status"] = "custom"
        item["category"] = "Custom"
        item["default_key"] = ""
        all_active.append(item)

    # 2b. A chord carrying an hl.unbind is DISABLED in Hyprland, whatever its own
    #     statement says: Disable keeps the user's line (so Enable can bring it
    #     back), and that used to leave the row looking live with no Enable button.
    for item in all_active:
        if (item.get("status") in ("modified", "custom")
                and item.get("key") in disabled_chords):
            item["disabled_from"] = item["status"]
            item["status"] = "disabled"
            item["disabled_row"] = True
        elif item.get("status") == "disabled":
            # A shipped default switched off from the panel is the user's doing too:
            # the Modified & Custom tab lists it (it used to vanish from the tab AND
            # from the badge, while the README said it stays there).
            item["disabled_row"] = True

    # What the row can do, decided HERE: the panel used to gate Reset on
    # status=='modified' and Delete on status=='custom', so a disabled override
    # was listed with neither button and could only be removed via Enable.
    # Per-chord facts from the FILE, not from row status: a chord with one of the
    # user's binds on it is occupied whatever a row says, and Enable only works on a
    # chord whose last statement is an unbind with no bind after it.
    _occupancy = _chord_occupancy()
    live_chords = {k for k, v in _occupancy.items() if v["binds"]}
    _unreadable = _file_has_unreadable_binds()
    _blocked_reason = ("Botty cannot read every binding in your file (a computed or "
                       "escaped key, two statements on one line, a CR line ending, a "
                       "bind registered through an alias or another hl.* call), so "
                       "the controls that rewrite the file are hidden") if _unreadable else ""
    for item in all_active:
        status = item.get("status")
        on_default_chord = bool(item.get("default_key"))
        # Reset restores the shipped action, so it is the right control for ANY row
        # tied to a default chord - including one disabled by a hand-written unbind.
        # "Shadowed" is another of YOUR binds on this chord, not this row's own line.
        _desc = (item.get("description", "") or "").strip().lower()
        _act = _identity_value(item.get("action"))
        _others = [r for r in _occupancy.get(item["key"], {}).get("rows", [])
                   if not ((_desc and r[0] == _desc) or (_act and r[1] == _act))]
        _shadowed = (status == "disabled" and bool(_others))
        item["can_reset"] = (on_default_chord and status in ("modified", "disabled")
                             and not _shadowed and not _unreadable)
        if _shadowed:
            item["blocked_reason"] = ("another binding of yours uses this shortcut; "
                                      "remove it first to restore the default")
        item["can_delete"] = ((status == "custom"
                               or (bool(item.get("disabled_row")) and not on_default_chord))
                              and not _unreadable)
        # Enable can only remove an unbind that no live bind follows on that chord.
        # A default shadowed by a sibling's bind (ALT+TAB) would always be refused,
        # so offer Reset there instead of a button that can only fail.
        # Two shipped defaults on one chord: when the other one was moved away, the
        # chord's unbind belongs to THAT move. Re-enabling this one would re-arm both.
        _sibling_moved = any(
            other is not item
            and other.get("default_key") == item["key"]
            and (other.get("description") or "").strip().lower()
            != (item.get("description") or "").strip().lower()
            and other.get("status") in ("modified", "custom")
            for other in all_active)
        # Enable removes the unbind that hides the chord, so it works only when the
        # chord ends in an unbind and carries no bind of yours: otherwise the click
        # re-arms the wrong action (or nothing at all) and still toasts "re-enabled".
        _st = _occupancy.get(item["key"], {"binds": 0, "unbind_only": False})
        item["can_enable"] = (status == "disabled" and _st["unbind_only"]
                              and not _others and not _unreadable
                              and not _sibling_moved)
        if (_sibling_moved and status == "disabled"
                and not item.get("blocked_reason")):
            item["blocked_reason"] = ("another default on this shortcut was moved "
                                      "away; restoring this one would re-arm both")
        if _unreadable and status == "disabled":
            item["can_reset"] = False
        item["can_disable"] = status in ("default", "modified", "custom") and not _unreadable

    # 3. Sort Alphabetically by Description (case-insensitive)
    all_active.sort(key=lambda x: (x.get("description", "").lower(), x.get("key", "")))

    # 4. Detect Real Key Conflicts
    conflicts_dict = {}
    key_groups = {}
    for b in all_active:
        if b.get("status") == "disabled" or b.get("is_mouse") or b.get("is_release"):
            continue
        k = b["key"]
        if k not in key_groups:
            key_groups[k] = []
        key_groups[k].append(b)

    for k, group in key_groups.items():
        sources = {x.get("source") for x in group}
        files = {x.get("file") for x in group}
        is_intentional_composite = (sources == {"default"} and len(files) == 1 and files != {None})

        if len(group) > 1 and not is_intentional_composite:
            for b in group:
                b["is_conflict"] = True
                b["conflict_with"] = [other["description"] for other in group if other != b]
            conflicts_dict[k] = {
                "key": k,
                "bindings": [
                    {"key": x["key"], "description": x["description"], "action": x["action"],
                     "command": x.get("command", ""),
                     "description_raw": x.get("description_raw", ""),
                     # raw_key keeps the file's own spelling when the user edits a row
                     # from this card ("ALT + Alt_R" must not become "ALT + ALT_R").
                     "raw_key": x.get("raw_key", ""),
                     "category": x.get("category", ""),
                     "default_key": x.get("default_key", ""),
                     "status": x.get("status", "unknown")}
                    for x in group
                ],
            }
        else:
            for b in group:
                b["is_conflict"] = False

    conflicts = list(conflicts_dict.values())

    # 5. Available Catalog (sorted alphabetically by name)
    bound_descriptions = {b["description"].lower() for b in all_active if b.get("status") != "disabled"}
    catalog = []

    for preset in PRESET_CATALOG:
        is_bound = preset["name"].lower() in bound_descriptions or preset["description"].lower() in bound_descriptions
        curr_key = ""
        for b in all_active:
            if b.get("status") != "disabled" and (b["description"].lower() == preset["name"].lower() or b["description"].lower() == preset["description"].lower()):
                curr_key = b["key"]
                break

        cat_item = dict(preset)
        cat_item["is_bound"] = is_bound
        cat_item["current_key"] = curr_key
        catalog.append(cat_item)

    catalog.sort(key=lambda x: x.get("name", "").lower())

    # Count what the Modified & Custom tab RENDERS: a disabled override is listed
    # there (with Reset/Delete), so leaving it out of the badge made the two
    # disagree (0 in the badge, 1 row in the list).
    total_modified = len([b for b in all_active
                          if b.get("status") in ("modified", "custom")
                          or b.get("disabled_row")])

    for _item in all_active:
        if _blocked_reason and not _item.get("blocked_reason"):
            _item["blocked_reason"] = _blocked_reason
    unscanned_sources = _unscanned_binding_sources()
    return {
        "active": all_active,
        # The panel gates Edit and draws the file-level banner from these: without
        # them the gate was inert (`undefined !== false` is true).
        "file_readable": not _unreadable,
        "file_blocked_reason": _blocked_reason,
        "catalog": catalog,
        "conflicts": conflicts,
        "apps": get_installed_apps(),
        # The tab renders all_active (disabled rows included), so the badge must
        # count the same list or it reads 205 above 206 rows.
        "total_active": len(all_active),
        "total_modified": total_modified,
        "total_conflicts": len(conflicts),
        "mouse_settings": get_mouse_scroll_settings(),
        "user_bindings_file": USER_BINDINGS_PATH,
        # Snapshot the editor started from. Save verbs send it back and are
        # refused as stale when another application wrote the file meanwhile.
        "bindings_stamp": compute_file_stamp(USER_BINDINGS_PATH),
        # Conflict detection covers bindings.lua plus Omarchy's defaults. A
        # sourced/required file that also binds keys makes it incomplete, so the
        # panel can warn and the writer requires explicit override consent.
        "unscanned_binding_sources": unscanned_sources,
        "detection_limited": bool(unscanned_sources),
    }


def _pure_literal(text: str):
    """Decoded value when ``text`` is ONE complete Lua string literal, else None.

    The writer re-emits a stored literal verbatim so an untouched save cannot
    change the bytes. That must never interpolate caller text into code: the
    documented CLI takes old_action as an argument, and `"x") os.execute(...) --`
    was written as Lua before this check existed.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    value, end, ok = _read_lua_string(raw, 0)
    if not ok or value is None:
        return None
    if raw[end:].strip():
        return None
    return value


def _identity_value(raw) -> str:
    """A comparison value for a description or action, independent of form.

    The stored text is a Lua literal; the model hands the editor the decoded
    value. Comparing the two must not depend on which legal literal form the file
    used - a wholly quoted command, a ``[[...]]`` action or a ``\\n`` escape all
    decoded to different strings under the old quote-stripping comparison, so the
    row was not recognised and a second bind was appended on top of it.
    """
    text = (raw or "").strip()
    if not text:
        return ""
    value, _end, ok = _read_lua_string(text, 0)
    if not (ok and value is not None):
        value = text
    return _plain_value(value)


def _plain_value(raw) -> str:
    """Normalise plain text the way the writer does, WITHOUT decoding a literal.

    A command typed in the dialog is data, not Lua: a value that starts with a
    quote means the user wants that quote, so it must not be re-parsed.
    """
    text = (raw or "").strip()
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    return text.replace("\r", " ").replace("\n", " ")


def _decode_lua_string(text: str) -> str:
    """Decode the escapes ``sanitize_lua_str`` adds (``\\\\`` and ``\\"``).

    Only those two are decoded: they are the ones the writer produces, and a
    round-trip must be byte-stable. Other Lua escapes (``\\n``) are left as
    written so nothing invents a newline the file did not have.
    """
    out = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text) and text[i + 1] in '\\"':
            out.append(text[i + 1])
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _split_lines(content: str):
    """Split bindings.lua on LF only, preserving other separators verbatim.

    ``str.splitlines()`` also splits on CR, form feed, U+0085/U+2028/U+2029;
    rejoining with LF silently rewrote those bytes and could break a literal
    that contained one. Returns ``(lines, newline)`` with CRLF detected so a
    rewrite keeps the file's convention.
    """
    if not content:
        return [], "\n"
    newline = "\r\n" if "\r\n" in content else "\n"
    lines = [line[:-1] if line.endswith("\r") else line for line in content.split("\n")]
    if lines and lines[-1] == "":
        lines.pop()
    return lines, newline


def _written_bind_identity(entry):
    """Return the (description, action) pair a single o.bind line for ``entry``
    will store on disk. Scoping key removal to this exact pair lets a rebind
    drop only its own previous line, never a *different* binding that shares
    the old key (e.g. the pair it is being swapped with)."""
    # Decoded (flattened, length-capped) description: this is what a parsed
    # line yields, so identity comparisons stay on the same side of the
    # escaping the writer applies.
    desc = _plain_value(entry.get("description") or "")
    cmd = entry.get("command", "")
    action = entry.get("action", "")
    if entry.get("action_literal"):
        # The file already holds this exact literal and the command was not
        # edited: re-encoding it is what changed the bytes.
        return desc, _identity_value(entry["action_literal"])
    if _is_raw_dispatcher(action):
        return desc, action.strip()[:MAX_CMD_LEN]
    if cmd:
        return desc, _plain_value(cmd)
    return desc, _identity_value(action)


LUAC_NAMES = ("luac", "luac5.4", "luac5.3", "luac4")


class _CompileUnavailable(RuntimeError):
    """The Lua compile check could not be performed.

    A check that does not run is not a pass: callers must refuse instead of
    treating the file as validated. Kept distinct from a real compiler verdict
    so "luac rejected this text" and "there was no luac to ask" cannot be
    confused.
    """


def _lua_compile_error(text: str, luac: str = "") -> str:
    """First line of the Lua compiler's complaint about ``text``, or "".

    ``luac -p`` only parses (no execution), so the ``hl``/``o`` helpers being
    runtime globals is fine. When no trusted compiler exists, or the compiler
    cannot be started/reaped, this raises ``_CompileUnavailable``: an unperformed
    check must never look like a clean one.
    """
    luac = luac or next((p for p in (_trusted_binary(n) for n in LUAC_NAMES) if p), "")
    if not luac:
        raise _CompileUnavailable(
            "no trusted Lua compiler (luac) was found to validate the text")
    # A UTF-8 BOM is preserved at byte 0 by the writer but is not Lua syntax;
    # compiling it would reject an otherwise valid file.
    if text.startswith("\ufeff"):
        text = text[1:]
    if not text.strip():
        # An empty file has nothing to parse, and luac accepts it. Do not spawn a
        # compiler just to confirm that a blank file is blank.
        return ""
    # Beside the file it checks, like the other temp writers: a SIGKILL mid-compile
    # used to leave a copy of bindings.lua (with its commands) in the shared temp.
    _check_dir = os.path.dirname(os.path.realpath(USER_BINDINGS_PATH))
    fd, tmp = tempfile.mkstemp(
        suffix=".lua", prefix=".bindings_check_",
        dir=_check_dir if os.path.isdir(_check_dir) else None)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        try:
            res_rc, res_out, res_err = _run_in_own_group([luac, "-p", tmp], 10)
        except OutputTooLarge as exc:
            raise _CompileUnavailable(
                "the Lua compiler produced more output than can be checked") from exc
        except Exception as exc:
            raise _CompileUnavailable(
                "the Lua compiler could not be run: " + str(exc)) from exc
        if res_rc is None:
            raise _CompileUnavailable(
                "the Lua compiler could not be reaped after it was run")
        if res_rc != 0:
            first = (res_err or res_out or "").strip().splitlines()
            # The first line starts with our temp file's path, which means nothing
            # to the user and leaks a scratch location into a toast.
            message = first[0].replace(tmp + ":", "line ").strip() if first else ""
            return message or "luac rejected it"
        return ""
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _code_only(text: str) -> str:
    """``text`` with strings, long brackets and COMMENTS blanked out.

    One scanner, because the pieces have to agree: _code_mask knows strings but no
    comments (one apostrophe in "-- don't" blanked the rest of the file), and
    stripping comments first without knowing strings would cut at a "--" inside a
    command literal.
    """
    src = text or ""
    out = []
    i, n = 0, len(src)
    while i < n:
        ch = src[i]
        if ch in "\"'":
            quote = ch
            out.append(" ")
            i += 1
            while i < n:
                if src[i] == "\\":
                    # Two source characters, two spaces: every later index taken
                    # from the raw text has to stay valid against the mask.
                    out.append("  ")
                    i += 2
                    continue
                out.append(" " if src[i] != "\n" else "\n")
                if src[i] == quote:
                    i += 1
                    break
                i += 1
            continue
        long_open = re.match(r"\[(=*)\[", src[i:])
        if long_open:
            closer = "]" + long_open.group(1) + "]"
            end = src.find(closer, i + long_open.end())
            end = n if end < 0 else end + len(closer)
            out.append(" " * (end - i))
            i = end
            continue
        if ch == "-" and src.startswith("--", i):
            long_comment = re.match(r"--\[(=*)\[", src[i:])
            if long_comment:
                closer = "]" + long_comment.group(1) + "]"
                end = src.find(closer, i + long_comment.end())
                end = n if end < 0 else end + len(closer)
            else:
                nl = src.find("\n", i)
                cr = src.find("\r", i)
                ends = [e for e in (nl, cr) if e >= 0]
                end = min(ends) if ends else n
            out.append("".join("\n" if c == "\n" else " " for c in src[i:end]))
            i = end
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _function_token_count(text: str) -> int:
    return len(re.findall(r"(?<![\w.:])function\b", _code_only(text or "")))


def _has_function_action(text: str) -> bool:
    """True when ``text`` holds a Lua ``function`` literal in code position.

    Masked, so a description or a command string that merely contains the word
    does not count, and nested literals (``f(function() ... end)``,
    ``{ run = (function() ... end) }``) are found - the old comma-adjacency regex
    saw only the direct ``o.bind(K, D, function()`` spelling.
    """
    flags = _code_mask(text)
    if isinstance(flags, list):
        masked = "".join(ch if code else " " for ch, code in zip(text, flags))
    else:
        masked = flags
    return bool(re.search(r"(?<![\w.:])function\b", masked))


def _assert_lua_compiles(text: str, original: str = "") -> None:
    """Refuse a write/reload that would leave Hyprland with unparsed Lua.

    The compile check is mandatory and its result must be a successful parse.
    If no trusted ``luac`` can be resolved, or the compiler cannot be run/reaped,
    the result is unverifiable and MUST be refused: an unperformed check is not
    a pass. (The shape checks are a token stack, not a parser, so they cannot
    substitute for it.) The file that is already on disk gets no exemption: the
    user's edit has to leave valid Lua, exactly like a fresh save, so a new bad
    statement can never ride along with an unrelated change.

    ``original`` is accepted for call-site compatibility and future diagnostics;
    it is deliberately not used to whitelist a broken result.
    """
    luac = next((p for p in (_trusted_binary(n) for n in LUAC_NAMES) if p), "")
    if not luac:
        raise ValueError(
            "refusing to write: no trusted Lua compiler (luac) was found to "
            "validate the result; install lua (which provides luac) and try again")
    try:
        error = _lua_compile_error(text, luac=luac)
    except _CompileUnavailable as exc:
        raise ValueError(
            "refusing to write: the Lua compile check could not run ("
            + str(exc) + "); install lua so the result can be validated")
    if not error:
        return
    raise ValueError(
        "refusing to write: the resulting bindings.lua would not compile ("
        + error + ")")


def _resolve_bindings_write_path(path: str):
    """Resolve a (possibly symlinked) bindings path to the real target.

    Returns (resolved_path, exists). Follows symlinks so dotfile-managed
    configs keep their link intact, but every read/write happens on the
    resolved regular file. Dangling links and loops become ValueError.
    """
    resolved = os.path.realpath(path)
    # Dotfile links are followed on purpose, but the TARGET was unbounded: a stale
    # or planted link turned any save into a rewrite of an arbitrary user-writable
    # file (probe: bindings.lua -> /var/tmp/victim.lua, rewritten, .bak dropped
    # beside it). Keep it inside the home directory.
    # Dotfile managers legitimately keep bindings.lua elsewhere in the home, so the
    # bound stays $HOME - but a link into a credential or autostart location is not
    # a dotfiles link, and neither is a target that is not a .lua file.
    home = os.path.realpath(os.path.expanduser("~"))
    if home in ("", "/") or not os.path.isabs(home):
        # Skipping the bound when the home is unusable disabled it entirely.
        raise ValueError("cannot determine your home folder; refusing to edit the "
                         "bindings file")
    # The link must point at a file with the SAME NAME as the bindings file: a stale
    # dotfiles link to hyprland.lua (or any other .lua) turned a save into rewriting
    # the compositor's own config.
    if os.path.basename(resolved) != os.path.basename(path):
        raise ValueError(
            f"the bindings file resolves to {resolved}, which is a different file; "
            "refusing to write there")
    _denied = (os.path.join(".ssh"), os.path.join(".gnupg"), os.path.join(".password-store"),
               os.path.join(".aws"), os.path.join(".kube"), os.path.join(".docker"),
               os.path.join(".config", "gh"), os.path.join(".config", "opencode"),
               os.path.join(".config", "autostart"), os.path.join(".local", "bin"),
               os.path.join(".config", "systemd"))
    _rel = os.path.relpath(resolved, home) if home not in ("", "/") else resolved
    if any(_rel == d or _rel.startswith(d + os.sep) for d in _denied):
        raise ValueError(
            f"the bindings file resolves to {resolved}, which is not a keybindings "
            "file; refusing to write there")
    if not resolved.lower().endswith(".lua"):
        raise ValueError(
            f"the bindings file resolves to {resolved}, which is not a .lua file; "
            "refusing to write there")
    if home not in ("", "/") and not (resolved == home
                                      or resolved.startswith(home + os.sep)):
        raise ValueError(
            "the bindings file resolves outside your home folder "
            f"({resolved}); refusing to write there")
    try:
        fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if os.path.lexists(path):
            raise ValueError(f"dangling symlink, refusing to edit: {path}")
        return resolved, False
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError(f"cannot resolve symlink path, refusing to edit: {path}")
        raise ValueError(f"refusing to operate on non-regular path: {path}")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"refusing non-regular file: {path}")
        if st.st_uid != os.geteuid():
            raise ValueError(f"refusing a file owned by another user: {path}")
        if st.st_nlink != 1:
            # A hard link lets a save copy a private file's bytes into bindings.lua
            # (and its .bak), which Hyprland then loads.
            raise ValueError(f"refusing a file with {st.st_nlink} hard links: {path}")
    finally:
        os.close(fd)
    return resolved, True


def write_user_bindings(lines_to_add=None, unbinds_to_add=None, keys_to_remove=None,
                        preserve_entry=None, previous_entry=None, override_keys=None,
                        require_absent=None, require_removal=False,
                        no_duplicate_keys=None, unbind_at_end=False,
                        remove_unbinds_only=None, unbinds_at_end=None,
                        keep_unbinds=None, expected_stamp=None, proposed=None):
    """Serialise and compare-and-swap a write to bindings.lua.

    The public entry point takes the exclusive writer lock, then delegates to
    ``_write_user_bindings_locked`` so the whole read-modify-write is atomic
    with respect to this plugin's other writers. ``expected_stamp`` is the
    snapshot the editor loaded: when the file no longer matches, the write is
    refused with a structured ``stale`` result carrying the proposed edit.
    """
    cfg_dir = os.path.dirname(USER_BINDINGS_PATH)
    # Validate before creating anything, exactly like the old body did.
    _resolve_bindings_write_path(USER_BINDINGS_PATH)
    os.makedirs(cfg_dir, exist_ok=True)
    resolved_path, _exists = _resolve_bindings_write_path(USER_BINDINGS_PATH)
    target_dir = os.path.dirname(resolved_path) or cfg_dir
    os.makedirs(target_dir, exist_ok=True)
    with _exclusive_file_lock(resolved_path) as writer_lock:
        return _write_user_bindings_locked(
            lines_to_add=lines_to_add,
            unbinds_to_add=unbinds_to_add,
            keys_to_remove=keys_to_remove,
            preserve_entry=preserve_entry,
            previous_entry=previous_entry,
            override_keys=override_keys,
            require_absent=require_absent,
            require_removal=require_removal,
            no_duplicate_keys=no_duplicate_keys,
            unbind_at_end=unbind_at_end,
            remove_unbinds_only=remove_unbinds_only,
            unbinds_at_end=unbinds_at_end,
            keep_unbinds=keep_unbinds,
            expected_stamp=expected_stamp,
            proposed=proposed,
            _writer_lock=writer_lock,
        )


def _write_user_bindings_locked(lines_to_add=None, unbinds_to_add=None, keys_to_remove=None,
                                preserve_entry=None, previous_entry=None, override_keys=None,
                                require_absent=None, require_removal=False,
                                no_duplicate_keys=None, unbind_at_end=False,
                                remove_unbinds_only=None, unbinds_at_end=None,
                                keep_unbinds=None, expected_stamp=None, proposed=None,
                                _writer_lock=None):
    """
    Safely modify ~/.config/hypr/bindings.lua.
    Preserves comments and mouse bindings, ensures clean formatted sections.

    Callers go through ``write_user_bindings``, which holds the writer lock for
    the whole body.

    ``preserve_entry`` / ``previous_entry``: an existing o.bind/o.bind_toggle
    whose key is in ``keys_to_remove`` is removed only if it is *the same
    binding* — its description OR action matches the entry being written
    (``preserve_entry``) or the binding it replaces (``previous_entry``). Any
    other binding sharing the key is left intact: that is what keeps a swap
    partner and a second binding on the same chord alive.

    ``override_keys``: keys whose existing bind lines are removed regardless of
    identity. ``set_keybinding`` uses it for a key that is not being edited in
    place, where binding a new action over an occupied chord is an override.

    ``require_absent``: keys that must have no bind line left in the output.
    The removal verbs pass their target, so "wrote nothing, said saved" cannot
    happen (they used to succeed while the statement stayed in place).

    ``require_removal``: the write must remove at least one statement (a verb that
    only deletes). Counting units catches every detection blind spot, including
    forms the anchored patterns do not even recognise.

    ``unbind_at_end``: place the emitted hl.unbind AFTER every user statement
    instead of above them. Hyprland's unbind() removes the binds registered before
    it, so this disables a chord while KEEPING the user's own lines recoverable -
    Disable followed by Enable used to destroy a hand-written command.

    ``remove_unbinds_only``: chords whose hl.unbind statements are removed while
    their o.bind statements stay (what Enable needs after the above).

    ``unbinds_at_end``: chords to re-emit as trailing unbinds IN THIS SAME write.
    Editing a disabled row used to write the bind in one call and restore its
    unbind in a second; when the first write pushed the file past
    MAX_FILE_BYTES the second call's bounded read refused its own input, leaving
    a live bind with no unbind while the panel reported "Not saved". One write
    closes that window: either the whole edit lands or nothing does.

    ``keep_unbinds``: chords whose existing hl.unbind statements must survive this
    write even though the chord is in ``keys_to_remove`` (a moved row leaving the
    old chord's unbind state exactly as it was).
    """
    cfg_dir = os.path.dirname(USER_BINDINGS_PATH)
    preserve_identity = _written_bind_identity(preserve_entry) if preserve_entry else None
    previous_identity = _written_bind_identity(previous_entry) if previous_entry else None
    identities = [i for i in (previous_identity, preserve_identity) if i is not None]
    overrides = set(normalize_key_chord(k) for k in (override_keys or []))
    # Validate the target BEFORE creating anything: a refused save must not leave a
    # directory behind (the refusal claims nothing was written).
    _resolve_bindings_write_path(USER_BINDINGS_PATH)
    os.makedirs(cfg_dir, exist_ok=True)

    resolved_path, exists = _resolve_bindings_write_path(USER_BINDINGS_PATH)
    target_dir = os.path.dirname(resolved_path) or cfg_dir
    os.makedirs(target_dir, exist_ok=True)

    existing_content = ""
    current_stamp = _absent_stamp()
    # Open the resolved target directly (no isfile() pre-check -> no TOCTOU
    # window in which a FIFO could be swapped in to block the open).
    if exists:
        try:
            src_fd = os.open(resolved_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            src_fd = None
        except OSError as e:
            if e.errno == errno.ELOOP:
                raise ValueError(f"cannot resolve symlink path, refusing to edit: {USER_BINDINGS_PATH}")
            raise ValueError(f"refusing to operate on non-regular path: {USER_BINDINGS_PATH}")
        if src_fd is not None:
            try:
                raw, src_stat, unstable = _read_fd_stamped(src_fd)
                if unstable:
                    raise ValueError(
                        "the bindings file changed while it was being read; "
                        "nothing was written — try again")
                if len(raw) > MAX_FILE_BYTES:
                    # Byte-exact cap like the menu path (round-2 filesystem
                    # review): a text-mode read(n) counts CHARACTERS, so a
                    # >64 KiB file used to be silently truncated here — the tail
                    # lost in BOTH the rewrite and the .bak. Refuse instead of
                    # destroying data.
                    raise ValueError(
                        f"file exceeds the {MAX_FILE_BYTES}-byte cap, refusing to edit: {USER_BINDINGS_PATH}")
                existing_content = raw.decode("utf-8")
                current_stamp = _stamp_from_raw(raw, src_stat)
            finally:
                try:
                    os.close(src_fd)
                except OSError:
                    pass
            # The .bak is written only after the statement proofs pass (see
            # below): a refused edit must not destroy the previous known-good
            # backup while telling the user that nothing was written.

    # Compare-and-swap BEFORE any modification: an editor that started from an
    # older snapshot must not replace bytes another application wrote (the whole
    # point of the finding). The lock is already held, so our own writers cannot
    # interleave either.
    if expected_stamp is not None and not _stamp_matches(expected_stamp, current_stamp):
        if proposed is None:
            proposed = {
                "lines_to_add": lines_to_add,
                "unbinds_to_add": unbinds_to_add,
                "keys_to_remove": keys_to_remove,
                "preserve_entry": preserve_entry,
                "previous_entry": previous_entry,
                "override_keys": override_keys,
                "remove_unbinds_only": remove_unbinds_only,
                "unbinds_at_end": unbinds_at_end,
            }
        return _stale_result(current_stamp, proposed)

    bom = "\ufeff" if existing_content.startswith("\ufeff") else ""
    if bom:
        # A BOM is only legal at byte 0. Strip it from the line list and put it
        # back on write, so an inserted unbind cannot push it into the middle of
        # the file (which made the whole file unparseable).
        existing_content = existing_content[1:]
    current_lines, newline = _split_lines(existing_content)

    if not current_lines:
        current_lines = [
            "-- Personal keybinding overrides for Omarchy Hyprland",
            "-- Managed graphically by Omarchy Keybindings Plugin",
            "",
        ]

    clean_keys = set(normalize_key_chord(k) for k in (keys_to_remove or []))
    unbind_only_keys = set(normalize_key_chord(k) for k in (remove_unbinds_only or []))
    keep_unbind_keys = set(normalize_key_chord(k) for k in (keep_unbinds or []))

    # Which unbind units may be removed: an unbind on chord K that has NO bind on K
    # after it (the one Disable appends, and the hand-written one at the top of a
    # file with nothing bound to that chord afterwards). The rule is per CHORD:
    # comparing against the last bind in the whole file made Enable refuse as soon as
    # any other binding was saved later, and made a hand-written disable dead.
    _units = list(_lua_units(current_lines))
    _bind_index_by_chord = {}
    _unreadable_binds = _has_bare_cr(existing_content or "")
    _unreadable_reason = "a CR line ending" if _unreadable_binds else ""
    for _i, (_ul, _ut, _uc) in enumerate(_units):
        if _uc or not _ut:
            continue
        _heads = _bind_heads_in(_ut)
        _problem = _unit_certification_problem(_ut)
        if _problem:
            # One predicate, so the panel never offers a control this refuses.
            _unreadable_binds = True
            _unreadable_reason = _unreadable_reason or _problem
        for _pos in _heads:
            _k = _chord_of_head(_ut, _pos)
            if _k:
                _bind_index_by_chord[_k] = _i
            else:
                # A bind we cannot read could be on the chord being edited: guessing
                # "no bind follows" deleted the shadow unbind and left two actions live.
                _unreadable_binds = True
    if (unbind_only_keys or clean_keys or remove_unbinds_only) and _unreadable_binds:
        raise ValueError(
            "this file holds a binding Botty cannot read ("
            + (_unreadable_reason or "a key or statement Botty does not model")
            + "); nothing was written: refusing to remove an unbind that might "
              "belong to it")

    trailing_unbind_units = set()
    for _i, (_ul, _ut, _uc) in enumerate(_units):
        if _uc or not _ut:
            continue
        _m = _search_in_code(
            r'\bhl\s*(?:\.\s*unbind|\[\s*["\']unbind["\']\s*\])\s*\(', _ut)
        if not _m:
            continue
        _value, _err, _ok = _read_lua_string(_ut, _m.end())
        if not (_ok and _value):
            continue
        _chord = normalize_key_chord(_value)
        if _chord in unbind_only_keys and _i > _bind_index_by_chord.get(_chord, -1):
            trailing_unbind_units.add(_i)

    new_lines = []
    removed_positions = []

    # Work on logical statements, not physical lines: a hand-formatted
    # multi-line o.bind must be replaced or removed as a whole, and text inside
    # a --[[ ]] block is a comment even though its lines do not start with --.
    for _unit_index, (unit_lines, text, is_comment) in enumerate(_units):
        if is_comment or not text:
            new_lines.extend(unit_lines)
            continue

        is_targeted = False
        if clean_keys or unbind_only_keys:
            m_unbind = _search_in_code(
                r'\bhl\s*(?:\.\s*unbind|\[\s*["\']unbind["\']\s*\])\s*\(', text)
            unbind_key = ""
            if m_unbind:
                value, _end, ok = _read_lua_string(text, m_unbind.end())
                if ok and value is not None:
                    unbind_key = normalize_key_chord(value)
            if (unbind_key and unbind_key in unbind_only_keys
                    and _unit_index in trailing_unbind_units):
                # Enable: drop the unbind, keep the user's own binding.
                if not _unit_is_single_statement(text):
                    raise ValueError(
                        "the line holding this chord also holds another "
                        "statement; refusing to edit it (split it into its "
                        "own line first)")
                is_targeted = True
            elif unbind_key and unbind_key in clean_keys and unbind_key not in keep_unbind_keys:
                if not _unit_is_single_statement(text):
                    raise ValueError(
                        "the line holding this chord also holds another "
                        "statement; refusing to edit it (split it into its "
                        "own line first)")
                is_targeted = True

            # Not anchored: a bind can follow `if ... then ` or be written as
            # `o .bind(...)`, and an anchored match made both the removal and its
            # proof blind to it (the write reported success and the chord stayed
            # bound).
            bind_key = ""
            m_bind = _bind_head(text)
            if m_bind:
                # Read the arguments with the real parser: a key written as a
                # long-bracket string (o.bind([[SUPER + W]], ...)) is legal and
                # was invisible to the quote-shaped regex, so "Disable" wrote
                # hl.unbind above a bind that stayed live.
                _parsed_bind = _parse_bind_line(text[m_bind.start():])
                if _parsed_bind:
                    bind_key = normalize_key_chord(_parsed_bind[0])
                else:
                    flat = re.sub(r"\s+", " ", text)
                    if any(k and k in flat for k in clean_keys):
                        raise ValueError(
                            "the file holds a binding for this chord this plugin "
                            "cannot parse (a computed key or description); "
                            "refusing to edit it")
            if bind_key and bind_key in unbind_only_keys:
                # Never removed in unbind-only mode.
                new_lines.extend(unit_lines)
                continue
            if bind_key and bind_key in clean_keys:
                if bind_key in overrides:
                    if not _unit_is_single_statement(text):
                        raise ValueError(
                            "the line holding this chord also holds another "
                            "statement; refusing to edit it (split it into its "
                            "own line first)")
                    is_targeted = True
                elif identities:
                    if not _unit_is_single_statement(text):
                        raise ValueError(
                            "the line holding this chord also holds another "
                            "statement; refusing to edit it (split it into its "
                            "own line first)")
                    _parsed = _parse_bind_line(text)
                    if _parsed:
                        parsed_desc = _plain_value(_parsed[1])
                        parsed_action = _identity_value(_parsed[2])
                        for ident in identities:
                            # Both halves, not either: a rename that lands on the
                            # sibling's description (or command) used to match
                            # that sibling by the OR and delete it. Compared by
                            # VALUE: stripping quotes made every non-canonical
                            # literal (a wholly quoted command, [[...]], an escape)
                            # unrecognisable, and the row was duplicated instead of
                            # replaced.
                            if parsed_desc == ident[0] and parsed_action == ident[1]:
                                is_targeted = True
                                break
                    # Else: a different binding sharing this key (swap partner,
                    # or a second binding on the same chord) -> keep it.
                else:
                    if not _unit_is_single_statement(text):
                        raise ValueError(
                            "the line holding this chord also holds another "
                            "statement; refusing to edit it (split it into its "
                            "own line first)")
                    is_targeted = True

        if is_targeted:
            # Remember where the row was: appending the replacement at the end of
            # the block moved it away from its own comment on every save.
            removed_positions.append(len(new_lines))
            continue
        new_lines.extend(unit_lines)

    inserted_unbind_count = 0
    unbind_insert_at = 0
    if unbinds_to_add:
        # Place unbinds at the top of the body, not at the end: Hyprland's
        # unbind() removes every bind on the chord registered before it, and the
        # user file is loaded after Omarchy's defaults. At the top it shadows the
        # default while every user binding (a sibling on the same chord included)
        # is registered afterwards and survives.
        unbind_lines = []
        for k in unbinds_to_add:
            norm_k = normalize_key_chord(k)
            line_str = f'hl.unbind("{norm_k}")'
            # Compare against CODE, not raw lines: a copy of this exact line inside
            # a --[[ ]] block (the plugin writes it, a user comments it out to
            # re-enable by hand) used to suppress the emission, so Disable wrote
            # nothing and still reported success.
            # Hyprland's unbind removes the binds registered BEFORE it, so an
            # unbind that sits above a user bind does not disable it: with
            # unbind_at_end that one must not count as "already emitted" or Disable
            # wrote nothing and reported success on every plugin-written override.
            units = list(_lua_units(new_lines))
            if unbind_at_end:
                last_bind_index = -1
                for idx, (_u, text, is_comment) in enumerate(units):
                    if is_comment or not text:
                        continue
                    if _bind_head(text):
                        last_bind_index = idx
                already_emitted = any(
                    idx > last_bind_index and not is_comment and text
                    and _search_in_code(re.escape(line_str), text)
                    for idx, (_u, text, is_comment) in enumerate(units)
                )
            else:
                already_emitted = any(
                    not is_comment and text and _search_in_code(re.escape(line_str), text)
                    for _u, text, is_comment in units
                )
            if not already_emitted and line_str not in unbind_lines:
                unbind_lines.append(line_str)
        # Ask the Lua scanner where the leading comments end. Walking physical
        # lines that start with "--" stops on the SECOND line of a --[[ ]] block
        # and put the unbind inside the comment, where it never ran: the default
        # stayed bound and the write still reported success.
        insert_at = 0
        consumed = 0
        for unit_lines, unit_text, unit_is_comment in _lua_units(new_lines):
            if unit_is_comment or not unit_text:
                consumed += len(unit_lines)
                insert_at = consumed
                continue
            break
        # When the edited row was the file's last statement, the comments that
        # used to follow it are "leading" once it is removed, so insert_at landed
        # BELOW the row's old slot and the unbind was emitted after the new o.bind -
        # killing the shortcut the save had just written. Never insert past the
        # row being restored.
        if removed_positions:
            insert_at = min(insert_at, removed_positions[0])
        if unbind_at_end:
            insert_at = len(new_lines)
        unbind_insert_at = insert_at
        for offset, line_str in enumerate(unbind_lines):
            new_lines.insert(insert_at + offset, line_str)
        inserted_unbind_count = len(unbind_lines)

    if lines_to_add:
        for entry in lines_to_add:
            key = normalize_key_chord(entry.get("key", ""))
            if not key or not _key_is_plausible(key):
                # Fail closed at the sink: a future caller with an unsafe key used
                # to make the writer emit o.bind("", ...) and report success.
                raise ValueError("invalid key combination")
            stored_raw = (entry.get("raw_key") or "").strip()
            if (stored_raw and normalize_key_chord(stored_raw) == key
                    and _key_is_plausible(stored_raw)
                    and not re.search(r"[\\\"']", stored_raw)):
                # Nothing about the chord changed: re-emit the exact spelling from
                # the file so a description-only save cannot respell it.
                key = stored_raw
            raw_desc = _plain_value(entry.get("description", ""))
            if len(raw_desc) > MAX_TEXT_LEN:
                raise ValueError(
                    f"that description is longer than {MAX_TEXT_LEN} characters")
            desc = sanitize_lua_str(raw_desc, max_len=MAX_TEXT_LEN)
            cmd = entry.get("command", "")
            action = entry.get("action", "")

            # Raw Lua comes ONLY from the explicit dispatcher field, never from
            # `command`: the command can be an untrusted .desktop Exec, and
            # deciding "this is code" from a prefix in that data let `Exec=hl.…`
            # inject statements into the file Hyprland executes.
            fn_name = entry.get("fn_name") if entry.get("fn_name") in (
                "o.bind", "o.bind_toggle", "o.bind_hold") else "o.bind"
            if fn_name == "o.bind_toggle" and not entry.get("action_literal"):
                # o.bind_toggle prepends "omarchy-toggle-" to its third argument:
                # a NEW command is not a toggle name, so it goes through o.bind.
                fn_name = "o.bind"
            if fn_name == "o.bind_hold" and not entry.get("action_literal"):
                raise ValueError(
                    "this is a hold binding (press and release actions): its command "
                    "cannot be changed here; edit ~/.config/hypr/bindings.lua")
            opts_part = ""
            opts_literal = (entry.get("opts_literal") or "").strip()
            if opts_literal:
                # o.bind's fourth argument (locked/repeating/non_consuming) decides
                # how the key behaves; dropping it reported "saved" while the key
                # stopped repeating. A bind_hold row's tail is longer (stop
                # description, stop command, opts) and is kept verbatim.
                if fn_name == "o.bind_hold":
                    if not _lua_ast_balanced(opts_literal):
                        raise ValueError(
                            "refusing to rewrite this hold binding: its arguments do "
                            "not balance")
                    if not _hold_tail_is_shaped(opts_literal):
                        raise ValueError(
                            "refusing to rewrite this hold binding: its stop action "
                            "and options must be a string and a table")
                else:
                    problem = _lua_single_expression_problem(opts_literal)
                    if not problem and not _table_carries_no_code(opts_literal):
                        problem = "its options table may not run code"
                    if problem or not opts_literal.startswith("{"):
                        raise ValueError(
                            "refusing to rewrite this binding: its options table cannot "
                            "be validated (" + (problem or "not a table") + ")")
                opts_part = ", " + opts_literal

            if _is_raw_dispatcher(action):
                if _registers_a_binding(action):
                    raise ValueError("a raw dispatcher may not register another binding")
                problem = _lua_single_expression_problem(action.strip())
                if problem:
                    raise ValueError(f"refusing to write the raw dispatcher: {problem}")
                new_lines.append(f'{fn_name}("{key}", "{desc}", {action.strip()}{opts_part})')
            elif entry.get("action_literal"):
                # Unchanged command: re-emit the literal the file already holds, so
                # an untouched save cannot rewrite (or duplicate) it. It is
                # validated as ONE complete literal first: the documented CLI takes
                # this value as an argument, and `"x") os.execute(...) --` used to be
                # written as Lua.
                literal = entry["action_literal"].strip()
                value = _pure_literal(literal)
                if value is None:
                    raise ValueError(
                        "refusing to write this binding: its stored command is not "
                        "one complete string literal")
                if value == "":
                    raise ValueError(
                        "this binding has no command to keep: type the command you want")
                new_lines.append(f'{fn_name}("{key}", "{desc}", {literal}{opts_part})')
            else:
                # `command` is plain text typed by the user (never decoded); a stored
                # `action` literal from the file IS a literal, so it is decoded -
                # otherwise a default row's "omacalc" became the dead command
                # "\"omacalc\"".
                if cmd:
                    value = _plain_value(cmd)
                elif action:
                    stripped_action = action.strip()
                    if (stripped_action[:1] in "\"'" or stripped_action.startswith("[")) \
                            and _pure_literal(stripped_action) is None:
                        raise ValueError(
                            "that value starts like a Lua string but continues past "
                            "it; pass the command as a plain string")
                    value = _identity_value(action)
                else:
                    value = ""
                escaped_cmd = sanitize_lua_str(value, max_len=MAX_CMD_LEN)
                if len(_plain_value(value)) > MAX_CMD_LEN:
                    raise ValueError(f"that command is longer than {MAX_CMD_LEN} characters")
                new_lines.append(f'{fn_name}("{key}", "{desc}", "{escaped_cmd}"{opts_part})')

    # A one-for-one replacement goes back where it was (comment above it intact).
    if len(removed_positions) == 1 and lines_to_add and len(lines_to_add) == 1:
        pos = unbind_insert_at + inserted_unbind_count
        if 0 <= pos < len(new_lines):
            new_lines.insert(pos, new_lines.pop())

    if unbinds_at_end:
        # Restore the disable unbind in the SAME write as the bind it disables.
        # A second write re-read the file first: once the bind pushed it past
        # MAX_FILE_BYTES that read refused the input, so the file kept the new
        # binding without its unbind while the UI said "Not saved" - after the
        # next compositor reload the shortcut ran the formerly disabled action.
        # Only an unbind BELOW the last bind actually disables the chord, so use
        # the same "already emitted" rule as the unbind_at_end path above.
        for k in unbinds_at_end:
            norm_k = normalize_key_chord(k)
            if not norm_k:
                continue
            line_str = f'hl.unbind("{norm_k}")'
            units = list(_lua_units(new_lines))
            last_bind_index = -1
            for idx, (_u, text, is_comment) in enumerate(units):
                if is_comment or not text:
                    continue
                if _bind_head(text):
                    last_bind_index = idx
            already_emitted = any(
                idx > last_bind_index and not is_comment and text
                and _search_in_code(re.escape(line_str), text)
                for idx, (_u, text, is_comment) in enumerate(units)
            )
            if not already_emitted:
                new_lines.append(line_str)

    # Fail closed: prove the intended change is really in the output. A file
    # whose statements cannot be isolated (an unbalanced bracket above the
    # binds, a hand-formatted multi-statement line) used to be written back
    # unchanged while the caller reported success.
    def _parsed_binds(lines):
        parsed_binds = []
        for _unit, text, is_comment in _lua_units(lines):
            if is_comment or not text:
                continue
            parsed = _parse_bind_line(text)
            if parsed:
                parsed_binds.append((normalize_key_chord(parsed[0]), parsed))
        return parsed_binds

    written_binds = _parsed_binds(new_lines)
    if no_duplicate_keys:
        def _keys_bound(lines):
            found = []
            for _unit, text, is_comment in _lua_units(lines):
                if is_comment or not text:
                    continue
                start = 0
                while start < len(text):
                    head = _bind_head(text[start:])
                    if not head:
                        break
                    parsed = _parse_bind_line(text[start + head.start():])
                    if parsed:
                        found.append(normalize_key_chord(parsed[0]))
                    start += head.end()
            return found

        for key in no_duplicate_keys:
            norm = normalize_key_chord(key)
            if not norm:
                continue
            before = _keys_bound(current_lines).count(norm)
            after = _keys_bound(new_lines).count(norm)
            # Only a replacement can duplicate: binding a chord that had no user row
            # yet (every override of an Omarchy default, the plugin's main
            # operation) legitimately goes 0 -> 1.
            if before and after > before:
                raise ValueError(
                    "refusing to write: the edit would leave " + str(after) +
                    " bindings on " + norm + " instead of " + str(before) +
                    "; nothing was written")

    if require_removal:
        before_units = sum(1 for _u, t, c in _lua_units(current_lines) if t and not c)
        after_units = sum(1 for _u, t, c in _lua_units(new_lines) if t and not c)
        if after_units >= before_units:
            raise ValueError(
                "nothing was removed: the statement to delete could not be "
                "located; nothing was written")

    if require_absent:
        # Independent check: look for the chord anywhere in a unit's flattened
        # text, with a tolerant pattern. Reusing the anchored helpers that did the
        # removal let a blind spot certify itself.
        still_there = []
        absent_targets = {normalize_key_chord(k) for k in require_absent}
        absent_targets.discard("")
        for _unit, text, is_comment in _lua_units(new_lines):
            if is_comment or not text:
                continue
            # Independent of the bind-name list: any o.<method>("<chord>", ...
            # registration counts, including forms this writer does not emit
            # (o.bind_hold is shipped by Omarchy itself).
            for m_any in re.finditer(r'\bo\s*[.:]\s*\w+\s*\(', text):
                if not _search_in_code(re.escape(m_any.group(0)), text):
                    continue
                _k, _e, _ok = _read_lua_string(text, m_any.end())
                if _ok and _k and normalize_key_chord(_k) in absent_targets:
                    still_there.append(normalize_key_chord(_k))
        if still_there:
            raise ValueError(
                "could not remove the binding for " + ", ".join(sorted(set(still_there))) +
                "; nothing was written")
    for entry in (lines_to_add or []):
        want = normalize_key_chord(entry.get("key", ""))
        if want and not any(k == want for k, _ in written_binds):
            raise ValueError(
                "could not isolate the statement to edit in the bindings file "
                "(unbalanced brackets or a hand-formatted bind); nothing was written")
    if previous_identity is not None and previous_identity != preserve_identity:
        for written_key, parsed in written_binds:
            if written_key not in clean_keys:
                continue
            written_desc = _plain_value(parsed[1])
            written_action = _identity_value(parsed[2])
            # Compared by value, not case-folded: a description that differs only
            # in case is a legal edit, and refusing it claimed "nothing was
            # written" after the file had been rewritten.
            if (written_desc == previous_identity[0]
                    and written_action == previous_identity[1]):
                raise ValueError(
                    "could not replace the existing binding "
                    "(its statement cannot be isolated); nothing was written")

    final_output = []
    prev_blank = False
    for line in new_lines:
        if not line.strip():
            if not prev_blank:
                final_output.append("")
                prev_blank = True
        else:
            final_output.append(line)
            prev_blank = False

    final_content = bom + newline.join(final_output) + newline
    # Refuse an output the next write could not read back. The keep-disabled edit
    # used to learn this only on its SECOND write, after the first had already
    # committed a live bind without its unbind; refusing here makes the edit
    # atomic - the caller reports "Not saved" and the file is byte-identical.
    if len(final_content.encode("utf-8")) > MAX_FILE_BYTES:
        raise ValueError(
            f"the edited bindings file would exceed the {MAX_FILE_BYTES}-byte "
            "cap, refusing to write")

    # Compare-and-swap immediately before the backup/commit. The entry read can
    # be seconds old; without this re-read an editor saving in that window would
    # still be overwritten. The atomic writer repeats this check after the
    # (possibly slow) Lua compile gate, so the commit is still guarded by the
    # narrowest possible window. The lock token is re-verified too, so a
    # replaced/unlinked lock cannot leave two writers committing against
    # different inodes.
    if _writer_lock is not None:
        _writer_lock.verify()
    final_raw = b""
    final_exists = False
    final_stamp = _absent_stamp()
    try:
        final_fd = os.open(resolved_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        final_fd = None
    except OSError as exc:
        raise ValueError(f"cannot re-read the bindings file before commit: {exc}")
    if final_fd is not None:
        try:
            final_raw, final_stat, final_unstable = _read_fd_stamped(final_fd)
        finally:
            try:
                os.close(final_fd)
            except OSError:
                pass
        if final_unstable:
            raise ValueError(
                "the bindings file changed while it was being re-read; "
                "nothing was written — try again")
        final_exists = True
        final_stamp = _stamp_from_raw(final_raw, final_stat)
    if expected_stamp is not None and not _stamp_matches(expected_stamp, final_stamp):
        return _stale_result(final_stamp, proposed)
    # The .bak must preserve the bytes this commit actually replaces, not the
    # snapshot read before compilation.
    backup_content = final_raw.decode("utf-8") if final_exists else ""

    # A command that changes nothing must not rewrite bytes: `enable` on a chord
    # with no unbind collapsed the file's blank lines and replaced the inode. No
    # bytes are committed, so there is nothing for the compile gate to validate.
    if final_exists and final_content == backup_content:
        return {"success": True, "key": None, "message": "no change"}

    # Last gate before the file is committed: the result MUST compile. A file that
    # does not parse makes Hyprland drop every user override in it, and no shape
    # check of ours can promise a parser's verdict. An unperformed check refuses
    # rather than passing (see _assert_lua_compiles).
    _assert_lua_compiles(newline.join(final_output), existing_content)

    backup_path = resolved_path + ".bak"
    bak_tmp = ""
    if final_exists:
        # Unique temp file + atomic replace instead of O_TRUNC on the predictable
        # .bak path: a planted hard link or symlink there cannot destroy another
        # file's contents. The .bak lands beside the resolved target so
        # dotfile-managed links keep working.
        #
        # It is staged here but COMMITTED only after the bindings file itself has
        # committed (below). The final compare-and-swap inside the atomic writer
        # can still refuse the save; replacing .bak first would have displaced the
        # user's previous known-good backup even though nothing was saved.
        bak_fd, bak_tmp = tempfile.mkstemp(dir=target_dir, prefix=".bindings_", suffix=".bak.tmp")
        try:
            bak_stat = os.fstat(bak_fd)
            with os.fdopen(bak_fd, "w", encoding="utf-8") as bak_f:
                bak_f.write(backup_content)
                bak_f.flush()
                os.fsync(bak_f.fileno())
            try:
                bak_link = os.lstat(bak_tmp)
            except OSError:
                raise ValueError("backup temp path disappeared; refusing to commit")
            if (stat.S_ISLNK(bak_link.st_mode)
                    or (bak_link.st_dev, bak_link.st_ino)
                    != (bak_stat.st_dev, bak_stat.st_ino)):
                raise ValueError("backup temp path was replaced; refusing to commit")
            if _writer_lock is not None:
                _writer_lock.verify()
        except BaseException:
            if os.path.exists(bak_tmp):
                try:
                    os.unlink(bak_tmp)
                except OSError:
                    pass
            raise

    try:
        _atomic_write_bindings_file(resolved_path, final_content, target_dir,
                                    final_exists, writer_lock=_writer_lock,
                                    expected_stamp=expected_stamp,
                                    proposed=proposed)
    except _StaleCommit as exc:
        # The save was refused: the previous .bak is still exactly where it was.
        if bak_tmp and os.path.exists(bak_tmp):
            try:
                os.unlink(bak_tmp)
            except OSError:
                pass
        return _stale_result(exc.stamp, proposed)
    except BaseException:
        if bak_tmp and os.path.exists(bak_tmp):
            try:
                os.unlink(bak_tmp)
            except OSError:
                pass
        raise

    if bak_tmp:
        try:
            os.replace(bak_tmp, backup_path)
        except BaseException:
            if os.path.exists(bak_tmp):
                try:
                    os.unlink(bak_tmp)
                except OSError:
                    pass
            raise


class OutputTooLarge(RuntimeError):
    """A child produced more output than the shared capture budget allows."""


def _kill_process_group(proc):
    """SIGKILL the child's whole group, falling back to the direct child."""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _reap(proc, timeout: float = 2) -> bool:
    """Wait for the child, bounded; True when it is gone."""
    try:
        proc.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired:
        return False


def _run_in_own_group(argv, timeout: int, max_output: int = MAX_SUBPROCESS_OUTPUT):
    """Run argv in its own process group with a hard, shared output cap.

    ``communicate()`` buffers every byte before a caller's ``[:65536]`` slice runs,
    so a child that floods stdout could exhaust memory before the cap applied.
    Both pipes are drained through one selector under a single byte budget; on
    overflow or timeout the whole GROUP is SIGKILLed and reaped, so a grandchild
    that inherited the pipe cannot keep the caller waiting (the earlier
    ``sleep 300`` probe outlived a direct-child kill).

    Returns ``(returncode, stdout, stderr)`` as text. The reaping wait is bounded
    too: one call never exceeds ``timeout`` by more than one or two 2 s reap
    windows, even for a child that cannot be killed immediately.
    """
    selector = selectors.DefaultSelector()
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
    except BaseException:
        selector.close()
        raise
    out_chunks = []
    err_chunks = []
    total = 0
    overflow = False
    timed_out = False
    try:
        deadline = time.monotonic() + timeout
        try:
            selector.register(proc.stdout, selectors.EVENT_READ)
            selector.register(proc.stderr, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    _kill_process_group(proc)
                    break
                for key, _events in selector.select(remaining):
                    try:
                        chunk = os.read(key.fd, 4096)
                    except OSError as exc:
                        # A pending-pipe read can be interrupted, but anything
                        # else is a real failure: falling back to EOF would hide
                        # lost output (configerrors would read as "no errors").
                        if exc.errno in (errno.EAGAIN, errno.EINTR):
                            continue
                        raise
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    total += len(chunk)
                    if total > max_output:
                        overflow = True
                        _kill_process_group(proc)
                        break
                    if key.fileobj is proc.stdout:
                        out_chunks.append(chunk)
                    else:
                        err_chunks.append(chunk)
                if overflow:
                    break
        except BaseException:
            # Any unexpected selector/read failure must not leave a live child
            # (and its zombie) behind the caller.
            _kill_process_group(proc)
            _reap(proc)
            raise
        if not _reap(proc):
            # Pipes closed but the child is still alive, or we just killed it.
            _kill_process_group(proc)
            _reap(proc)
    finally:
        selector.close()
        for stream in (proc.stdout, proc.stderr):
            try:
                stream.close()
            except OSError:
                pass
    if timed_out:
        raise subprocess.TimeoutExpired(argv, timeout)
    if overflow:
        raise OutputTooLarge(
            f"output exceeded the {max_output}-byte cap: {argv[0]}")
    return (proc.returncode,
            b"".join(out_chunks).decode("utf-8", "replace"),
            b"".join(err_chunks).decode("utf-8", "replace"))


def recover_from_backup(expected_stamp=None):
    """Explicitly restore ``bindings.lua`` from its ``.bak``.

    This is recovery, never the silent path: it is only ever reached by the
    dedicated ``recover`` action after the user asked for it. The backup must
    itself pass the mandatory Lua compile check before it is applied, and the
    restore is a compare-and-swap like every other write. If the write fails,
    the file that was there before the attempt is put back; a stale refusal
    leaves the external writer's bytes untouched. In both cases the
    pre-existing ``.bak`` is left byte-identical.

    The backup is never rewritten here: it is the recovery source.
    """
    cfg_dir = os.path.dirname(USER_BINDINGS_PATH)
    # Validate the target before creating anything, exactly like a normal write.
    _resolve_bindings_write_path(USER_BINDINGS_PATH)
    os.makedirs(cfg_dir, exist_ok=True)
    resolved_path, exists = _resolve_bindings_write_path(USER_BINDINGS_PATH)
    target_dir = os.path.dirname(resolved_path) or cfg_dir
    os.makedirs(target_dir, exist_ok=True)
    backup_path = resolved_path + ".bak"
    proposed = {"recover": True}

    with _exclusive_file_lock(resolved_path) as writer_lock:
        current_content = ""
        current_stamp = _absent_stamp()
        if exists:
            try:
                src_fd = os.open(resolved_path,
                                 os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                src_fd = None
            except OSError as exc:
                raise ValueError(
                    f"cannot read the bindings file for recovery: {exc}")
            if src_fd is not None:
                try:
                    raw, src_stat, unstable = _read_fd_stamped(src_fd)
                finally:
                    try:
                        os.close(src_fd)
                    except OSError:
                        pass
                if unstable:
                    raise ValueError(
                        "the bindings file changed while it was being read; "
                        "nothing was recovered — try again")
                if len(raw) > MAX_FILE_BYTES:
                    raise ValueError(
                        f"file exceeds the {MAX_FILE_BYTES}-byte cap, refusing "
                        "to recover over it")
                try:
                    current_content = raw.decode("utf-8")
                except UnicodeDecodeError:
                    raise ValueError(
                        "the bindings file is not valid UTF-8; refusing to "
                        "recover over it")
                current_stamp = _stamp_from_raw(raw, src_stat)

        if expected_stamp is not None and not _stamp_matches(expected_stamp,
                                                             current_stamp):
            return _stale_result(current_stamp, proposed)

        try:
            backup_content = _read_bounded_regular_file(backup_path)
        except (OSError, UnicodeDecodeError):
            backup_content = None
        if backup_content is None:
            return {"success": False,
                    "error": "no readable UTF-8 recovery backup "
                             "(bindings.lua.bak) was found beside the bindings "
                             "file; nothing was changed"}
        try:
            _assert_lua_compiles(backup_content)
        except ValueError as exc:
            return {"success": False,
                    "error": "refusing to recover: " +
                             str(exc).replace("refusing to write: ", "", 1)}

        def _put_back_previous():
            """Restore the bytes present before this attempt, under the CAS.

            The rollback must not opt out of the compare-and-swap: if an
            external writer changed the file after we read ``current_stamp``,
            reporting stale is the correct outcome, not overwriting their newer
            bytes with our pre-attempt snapshot.
            """
            if exists:
                _atomic_write_bindings_file(
                    resolved_path, current_content, target_dir, True,
                    writer_lock=writer_lock, expected_stamp=current_stamp,
                    proposed=proposed)
            else:
                actual_stamp = compute_file_stamp(resolved_path)
                if not _stamp_matches(current_stamp, actual_stamp):
                    raise _StaleCommit(actual_stamp, proposed)
                try:
                    os.unlink(resolved_path)
                except FileNotFoundError:
                    pass

        try:
            # The read stamp, not the caller's (possibly absent) copy, is the
            # authoritative CAS token for both the attempt and any rollback.
            _atomic_write_bindings_file(
                resolved_path, backup_content, target_dir, exists,
                writer_lock=writer_lock, expected_stamp=current_stamp,
                proposed=proposed)
        except _StaleCommit as exc:
            # The CAS refused before the replace, so the file (and the external
            # writer's newer bytes) are untouched; do not clobber them.
            return _stale_result(exc.stamp, proposed)
        except BaseException as exc:
            try:
                _put_back_previous()
            except _StaleCommit as rollback_stale:
                # Someone wrote after our read: restoring the old snapshot would
                # lose their update, so report stale and leave their bytes.
                return _stale_result(rollback_stale.stamp, proposed)
            except BaseException as rollback_exc:
                raise ValueError(
                    "recovery failed and the previous file could not be "
                    f"restored: {rollback_exc}") from exc
            return {"success": False,
                    "error": "recovery failed; the previous file was restored ("
                             + str(exc) + ")"}

        reload_status = reload_hyprland()
        return {
            "success": True,
            "recovered": True,
            "reload": reload_status,
            "reload_success": bool(reload_status.get("success", False)),
            "reload_errors": reload_status.get("config_errors", ""),
        }


def _bindings_compile_refusal_for_reload() -> str:
    """Why the current bindings file must not be reloaded, or "".

    A reload applies whatever is on disk. It is therefore gated exactly like a
    write: a file that cannot be read or does not compile is never handed to
    Hyprland, because one bad file makes the compositor drop every user
    override. An absent file is fine (there is nothing to parse).
    """
    path = USER_BINDINGS_PATH
    try:
        text = _read_bounded_regular_file(path)
    except (OSError, UnicodeDecodeError):
        return ("refusing to reload: the bindings file is not readable UTF-8, "
                "so it cannot be validated")
    if text is None:
        if os.path.lexists(path):
            return ("refusing to reload: the bindings file could not be read or "
                    "is larger than the supported size, so it cannot be validated")
        return ""
    try:
        _assert_lua_compiles(text)
    except ValueError as exc:
        return str(exc).replace("refusing to write:", "refusing to reload:", 1)
    return ""


def reload_hyprland():
    """Reload Hyprland configuration and check for errors."""
    refusal = _bindings_compile_refusal_for_reload()
    if refusal:
        return {"success": False, "reload_output": "",
                "config_errors": refusal}
    hyprctl = _hyprctl()
    if not hyprctl:
        # No trustworthy binary: say so instead of reporting an applied reload.
        return {"success": False, "reload_output": "",
                "config_errors": "hyprctl was not found in a trusted location; "
                                 "reload the config by hand"}
    try:
        rc, out, _err = _run_in_own_group([hyprctl, "reload"], 10)
        _rc2, err_out, _err2 = _run_in_own_group([hyprctl, "configerrors"], 10)
        errors = (err_out or "")[:65536].strip() if _rc2 == 0 else ""
        # `hyprctl reload` exits 0 even when Hyprland rejects the file - and then
        # it drops every user override in it. A save that leaves errors behind is
        # not "applied".
        return {
            "success": rc == 0 and not errors,
            "reload_output": (out or "")[:65536].strip(),
            "config_errors": errors,
        }
    except OutputTooLarge:
        return {"success": False, "reload_output": "",
                "config_errors": "Hyprland reported more configuration "
                                 "errors than can be listed"}
    except Exception as e:
        return {"success": False, "error": str(e)}


def set_keybinding(key: str, description: str, command: str, action: str = "", old_key: str = "",
                   old_description: str = "", old_command: str = "", old_action: str = "",
                   keep_disabled: bool = False, confirm_override: bool = False,
                   expected_stamp=None):
    """Set, modify, or replace a keybinding.

    ``old_description`` / ``old_command`` / ``old_action`` describe the binding
    being edited in place. They are what identifies the exact line to replace
    when several bindings share the chord (a rename changes both the
    description and the command, so key alone cannot find it).

    Removing an occupied chord is never implicit: the save re-checks the current
    file and returns ``{"occupied": True, "existing": [...]}`` unless the caller
    passed the user's separate ``confirm_override`` consent (the dedicated CLI
    ``override`` verb supplies it; the generic ``set`` verb never does).
    ``expected_stamp`` is the snapshot the editor loaded; a mismatch returns a
    ``{"stale": True, "proposed": ...}`` result without touching the file.

    The stamp is what makes the consent decision sound: with it, the locked CAS
    catches every racing write. Without one, a binding that appears between the
    occupancy check and the write is not re-checked, so consent there is
    advisory rather than a guarantee.

    The backend trusts its stdin peer. ``confirm_override`` comes from the
    dedicated CLI ``override`` verb, which the dialog invokes only after showing
    the conflict; the split is structural, not a defence against another
    same-user process that can already write the panel's stdin.
    """
    norm_key = normalize_key_chord(key)
    norm_old_key = normalize_key_chord(old_key) if old_key else ""
    proposed = {
        "key": key,
        "description": description,
        "command": command,
        "action": action,
        "old_key": old_key,
        "old_description": old_description,
        "old_command": old_command,
        "old_action": old_action,
        "keep_disabled": keep_disabled,
    }

    # A keep-disabled save appends an unbind for the WHOLE chord: if another of your
    # bindings lives there it would be switched off. Refuse BEFORE anything is
    # written (checking after the first write reported "not saved" about a file that
    # had already changed).
    if keep_disabled and _chord_has_other_live_bind(
            norm_key, description, "", skip_description=old_description,
            skip_command=old_command):
        return {"success": False,
                "error": ("another binding of yours uses this shortcut, so the edit "
                          "would switch it off; remove it first or edit that row")}

    if not norm_key or not _key_is_plausible(norm_key):
        return {"success": False, "error": "Invalid key combination"}

    if not command.strip() and action.strip() == "exec":
        return {"success": False,
                "error": "no command: pick an application or type the command to run"}
    # A dispatcher-looking command is almost always a lost argument; writing it
    # as a quoted shell command would silently break the binding. Raw Lua is
    # accepted only from the explicit dispatcher slot.
    if not action.strip() and _is_raw_dispatcher(command.strip()):
        return {
            "success": False,
            "error": "dispatcher-looking command: pass it in the action field "
                     "of the JSON payload",
        }
    if _is_raw_dispatcher(action):
        if _registers_a_binding(action):
            return {"success": False,
                    "error": "invalid raw Lua dispatcher: it may not register another binding"}
        problem = _lua_single_expression_problem(action.strip())
        if problem:
            return {"success": False, "error": f"invalid raw Lua dispatcher: {problem}"}

    default_binds = parse_default_bindings()
    keys_to_clean = [norm_key]
    unbinds_to_add = []

    if norm_old_key and norm_old_key != norm_key:
        keys_to_clean.append(norm_old_key)

    bind_entry = {
        "key": norm_key,
        # The chord as the user (or Omarchy) wrote it: normalization cannot
        # round-trip "ALT + Alt_R" (it becomes "ALT + ALT_R"), and an edit that
        # only changed the description used to respell the shortcut.
        "raw_key": key.strip() if normalize_key_chord(key) == norm_key else "",
        "description": description or command,
        "command": command,
        "action": action,
    }
    # The dialog re-sends the command it was given. When that value is still the
    # one stored, write the stored LITERAL back verbatim: re-encoding it changed
    # the bytes (and, when the identity then failed to match, appended a second
    # bind on the same chord).
    old_literal = (old_action or "").strip()
    if old_literal and not action.strip() and not _is_raw_dispatcher(old_literal):
        if _identity_value(old_literal) == _plain_value(command):
            bind_entry["action_literal"] = old_literal

    # The row's own spelling travels in old_key (the panel passes raw_key): prefer
    # it when the chord did not change, so a description-only save keeps
    # "ALT + Alt_R" exactly as the file had it.
    old_raw_key = (old_key or "").strip()
    if (old_raw_key and norm_old_key == norm_key
            and normalize_key_chord(old_raw_key) == norm_key
            and _key_is_plausible(old_raw_key)
            and not re.search(r"[\\\"']", old_raw_key)):
        bind_entry["raw_key"] = old_raw_key

    binds = [bind_entry]

    # Editing a binding in place replaces *that* binding only: a second user
    # binding on the same chord must survive. Any other key is an override.
    in_place = bool(norm_old_key) and norm_old_key == norm_key
    previous_entry = None
    if old_description or old_command or old_action:
        # The caller told us which row it is editing: use it for a chord change
        # too, so moving a binding frees the old chord instead of leaving a
        # duplicate statement behind.
        previous_entry = {
            "description": old_description,
            "command": old_command,
            "action": old_action,
        }
    elif in_place:
        same_key = [b for b in parse_user_bindings()["binds"] if b["key"] == norm_key]
        if len(same_key) == 1:
            previous_entry = same_key[0]
        elif len(same_key) > 1:
            return {
                "success": False,
                "error": "several bindings share this chord: pass the previous "
                         "description to say which one is being replaced",
            }
    elif norm_old_key:
        # A chord change must say WHICH row it is moving: guessing from the old
        # chord picks whatever else lives there (a swap partner, or a default's
        # neighbour) and would delete the wrong line.
        return {
            "success": False,
            "error": "moving a binding to another chord needs the previous "
                     "row: send old_description and old_command (and "
                     "old_action when it has one) in the set payload",
        }

    # Keep the row's call form and options table: rewriting an o.bind_toggle as
    # o.bind changed what the key does, and dropping { locked = true, repeating =
    # true } made media keys stop repeating while the panel said "applied".
    if norm_old_key or in_place:
        # Also for a move: the row lives at the OLD chord and must be found there.
        source_key = norm_old_key or norm_key
        user_rows = parse_user_bindings()["binds"]
        candidates = [b for b in user_rows if b["key"] == source_key]
        if not candidates:
            candidates = [d for d in parse_default_bindings() if d["key"] == source_key]
        target_ident = _written_bind_identity(previous_entry) if previous_entry else None
        for row in candidates:
            same = (target_ident is not None
                    and _plain_value(row.get("description")) == target_ident[0]
                    and _identity_value(row.get("action")) == target_ident[1])
            if same or len(candidates) == 1:
                bind_entry.setdefault("opts_literal", row.get("opts") or "")
                bind_entry.setdefault("fn_name", row.get("fn") or "o.bind")
                if (not bind_entry.get("action_literal")
                        and _pure_literal(row.get("action")) is not None
                        and _identity_value(row.get("action")) == _plain_value(command)):
                    bind_entry["action_literal"] = row.get("action")
                if row.get("fn") == "o.bind_hold" and bind_entry.get("fn_name") == "o.bind_hold":
                    # The stop-action tail belongs to the row: keep it byte-identical.
                    bind_entry["opts_literal"] = row.get("opts") or ""
                break
    binds = [bind_entry]

    # Moving a row off the old chord removes its statements but leaves the old
    # chord's existing unbind state untouched: an unrelated stock or regional
    # default that merely shared the chord stays active, and an existing
    # hl.unbind there (override or disable) stays where the user put it. The
    # only new old-chord unbind is for a shipped default that is itself moved:
    # editing that row to another chord explicitly disables its old chord.
    keep_unbinds = []
    if norm_old_key and norm_old_key != norm_key:
        keep_unbinds.append(norm_old_key)
        old_defaults = [d for d in default_binds if d["key"] == norm_old_key]
        if old_defaults:
            moved_default = bool(previous_entry) and any(
                _row_identity_matches(d, previous_entry) for d in old_defaults)
            if moved_default:
                user_state = parse_user_bindings()
                if norm_old_key not in user_state["unbinds"]:
                    unbinds_to_add.append(norm_old_key)
                    # A chord-global unbind also stops the other shipped defaults
                    # on that chord, so re-emit the unedited siblings after it.
                    live_user_rows = [b for b in user_state["binds"]
                                      if b["key"] == norm_old_key]
                    live_actions = {_identity_value(b.get("action"))
                                    for b in live_user_rows}
                    for sibling in old_defaults:
                        if _row_identity_matches(sibling, previous_entry):
                            continue
                        sibling_action = _identity_value(sibling.get("action"))
                        if sibling_action and sibling_action in live_actions:
                            # An existing user row on this chord already carries
                            # this action (even under a renamed description).
                            continue
                        sibling_action_raw = (sibling.get("action") or "").strip()
                        sibling_fn = sibling.get("fn") or "o.bind"
                        sibling_entry = {
                            "key": sibling["key"],
                            "raw_key": sibling.get("raw_key", ""),
                            "description": sibling.get("description", ""),
                            "command": sibling.get("command", ""),
                            "action": sibling.get("action", ""),
                            "opts_literal": sibling.get("opts", "") or "",
                            "fn_name": sibling_fn,
                        }
                        if _pure_literal(sibling_action_raw) is not None:
                            # Preserve the stored literal, so a toggle keeps its
                            # o.bind_toggle call instead of becoming a plain command.
                            sibling_entry["action_literal"] = sibling_action_raw
                        elif sibling_fn in ("o.bind_toggle", "o.bind_hold"):
                            return {
                                "success": False,
                                "error": ("refusing to move this default: its "
                                          + sibling_fn + " sibling '"
                                          + str(sibling.get("description", ""))
                                          + "' cannot be re-emitted safely"),
                            }
                        binds.append(sibling_entry)
                        if sibling_action:
                            live_actions.add(sibling_action)

    # Report a stale snapshot before the consent decision: the model an editor
    # used to decide "occupied" may itself be out of date. This pre-lock read is
    # only a precision aid (it refuses earlier and keeps the proposed edit in the
    # response); the check inside write_user_bindings runs under the writer lock
    # and stays authoritative.
    if expected_stamp is not None:
        current_stamp = compute_file_stamp(USER_BINDINGS_PATH)
        if not _stamp_matches(expected_stamp, current_stamp):
            return _stale_result(current_stamp, proposed)

    consent = _override_consent(confirm_override=confirm_override)
    overridden = []
    override_keys = []
    # Re-check the chord against the CURRENT file at save time, not against
    # the panel's possibly stale model. Without explicit consent an occupied
    # shortcut is left exactly as it is and reported back with its details.
    # This runs for in-place edits too: the row being edited is excluded by
    # identity, but a shipped default now sitting on its chord is not, so the
    # save cannot quietly switch that default off. An in-place edit only
    # replaces its own row, so a limited-detection warning alone does not block
    # it.
    occupied = _occupied_bindings(norm_key, previous_entry)
    if in_place:
        # An in-place edit only replaces its own row: the chord's other user
        # bindings stay (the writer preserves them by identity). What it can
        # still remove is a shipped default, through the hl.unbind the save
        # would emit.
        occupied = [o for o in occupied if o.get("source") == "default"]
    limited_sources = _unscanned_binding_sources()
    if not consent and (occupied or (limited_sources and not in_place)):
        warning = ""
        if limited_sources:
            shown = ", ".join(os.path.basename(p) for p in limited_sources[:5])
            warning = ("conflict detection is limited: these files can bind keys "
                       "but are not parsed by this plugin (" + shown + "). "
                       "Confirm the override before adding or moving a binding.")
        if occupied:
            warning = ("this shortcut is already bound; " + warning).strip()
        return {
            "success": False,
            "occupied": True,
            "requires_override": True,
            "key": norm_key,
            "existing": occupied,
            "occupied_by": occupied,
            "detection_limited": bool(limited_sources),
            "unscanned_binding_sources": limited_sources,
            "warning": warning,
            "proposed": proposed,
            "error": (warning or "this shortcut is already bound; confirm the "
                      "override before replacing the existing binding"),
        }
    if consent:
        # An in-place edit replaces only its own row: never hand the writer
        # licence to delete the chord's other user bindings by key.
        if not in_place:
            override_keys = [norm_key]
        overridden = occupied

    # hl.unbind(<chord>) removes every binding on that chord at the Hyprland
    # level, so it is emitted only to shadow an Omarchy default. Emitting it on
    # every save silently killed the sibling binding this code takes care to
    # preserve in the file, which made the panel show bindings that no longer
    # existed. For a shipped default it needs the user's override consent —
    # unless the default is the row being edited itself (editing a default row
    # in place) or its chord was already unbound by the user.
    defaults_on_chord = [d for d in default_binds if d["key"] == norm_key]
    if defaults_on_chord:
        editing_default_row = bool(previous_entry) and any(
            _row_identity_matches(d, previous_entry) for d in defaults_on_chord)
        try:
            chord_was_unbound = norm_key in parse_user_bindings()["unbinds"]
        except Exception:  # noqa: BLE001 — an unreadable file is refused elsewhere
            chord_was_unbound = False
        if consent or editing_default_row or chord_was_unbound:
            unbinds_to_add.append(norm_key)
    try:
        write_result = write_user_bindings(
                            lines_to_add=binds, unbinds_to_add=unbinds_to_add, keys_to_remove=keys_to_clean,
                            preserve_entry=binds[0], previous_entry=previous_entry,
                            override_keys=override_keys,
                            # An in-place edit replaces one row; if the output ends
                            # up with more binds on that chord than the input had,
                            # something was duplicated. This proof does not depend
                            # on the identity helper recognising every literal form.
                            # Only when a row is really being replaced: a first
                            # bind on a free chord legitimately goes 0 -> 1.
                            # The proof exists to catch a duplicate of the row being
                            # replaced. On a two-default chord the sibling has no
                            # statement yet, so its edit legitimately grows the chord
                            # from one bind to two - demanding the count not change
                            # made Edit on that row impossible.
                            no_duplicate_keys=([norm_key]
                                               if (in_place and previous_entry
                                                   and _row_in_file(previous_entry)) else []),
                            # Editing a row that was switched off must not switch it
                            # on: re-emit its unbind AFTER the bind (the shadow unbind
                            # that hides a default stays at the top). This is part of
                            # the SAME write: a separate second write used to fail on
                            # an oversized file after the first had already committed
                            # a live bind with no unbind, while reporting "Not saved".
                            unbinds_at_end=[norm_key] if keep_disabled else None,
                            keep_unbinds=keep_unbinds,
                            expected_stamp=expected_stamp, proposed=proposed)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    stale = _stale_or_none(write_result)
    if stale is not None:
        return stale
    reload_status = reload_hyprland()

    return {
        "success": True,
        "key": norm_key,
        "old_key": norm_old_key,
        "description": description,
        "overridden": overridden,
        "reload": reload_status,
        "reload_success": bool(reload_status.get("success", False)),
        "reload_errors": reload_status.get("config_errors", ""),
    }


def reset_keybinding(key: str, default_key: str = "", description: str = "",
                     action: str = "", expected_stamp=None):
    """Reset a keybinding back to default Omarchy configuration.

    ``description`` + ``action`` name ONE row: two binds can share a chord
    (Omarchy ships ALT+TAB with two actions), and deleting by chord alone removed a
    sibling the user never clicked. ``expected_stamp`` makes the delete a
    compare-and-swap: a file changed since the panel loaded is left untouched.
    """
    norm_key = normalize_key_chord(key)
    norm_def = normalize_key_chord(default_key) if default_key else ""
    identity = {"key": norm_key, "description": description, "action": action} \
        if (description or action) else None
    proposed = {"key": key, "default_key": default_key,
                "description": description, "action": action}

    if not norm_key or not _key_is_plausible(norm_key):
        return {"success": False, "error": "Invalid key combination"}

    keys_to_remove = [norm_key]
    if norm_def and norm_def != norm_key:
        keys_to_remove.append(norm_def)

    default_binds = parse_default_bindings()
    user_state = parse_user_bindings()

    # Another live binding on this chord needs the shadow unbind: freeing the chord
    # would re-arm the shipped default beside it (two actions on one keypress).
    _target_desc = (description or "").strip().lower()
    _target_act = _identity_value(action)
    if _file_has_unreadable_binds():
        return {"success": False,
                "error": ("this file holds a binding Botty cannot read (a computed "
                          "key, two statements on one line, a CR line ending or "
                          "another hl.* call); nothing was written: refusing to "
                          "remove an unbind that might belong to it")}
    _others_live = []
    for ub in user_state["binds"]:
        if ub["key"] != norm_key:
            continue
        same_row = (identity is not None
                    and (ub.get("description", "") or "").strip().lower() == _target_desc
                    and _identity_value(ub.get("action")) == _target_act)
        if not same_row:
            _others_live.append(ub)
    if norm_key in user_state["unbinds"] and _others_live:
        return {"success": False,
                "error": ("another binding of yours uses this shortcut; remove it "
                          "first, otherwise the default would come back beside it")}

    # A moved override frees the chord it moved OFF. The match must be that
    # binding's own default (same action) AND that chord must carry an hl.unbind,
    # otherwise deleting an unrelated custom row re-enabled a shortcut the user had
    # deliberately disabled.
    for ub in user_state["binds"]:
        if ub["key"] != norm_key:
            continue
        matched_default = next(
            (d for d in default_binds
             if d["key"] not in (norm_key, norm_def) and d["action"] == ub["action"]),
            None
        )
        if (matched_default and matched_default["key"] in user_state["unbinds"]
                and matched_default["key"] not in keys_to_remove):
            keys_to_remove.append(matched_default["key"])

    try:
        # require_absent: the target must really be gone from the output, so a
        # statement this code cannot isolate can no longer be reported as
        # removed while it stays in the file.
        # Only demand a removal when there is something to remove: resetting a
        # chord that has no user override is already the default.
        state = parse_user_bindings()
        has_statement = (any(b["key"] in keys_to_remove for b in state["binds"])
                         or bool(state["unbinds"] & set(keys_to_remove)))
        if identity:
            # Identity-scoped: the chord may still carry a SIBLING binding the user
            # never clicked (Omarchy ships ALT+TAB twice), so requiring the whole
            # chord to be absent refused a legitimate delete. The default chord is
            # still part of the reset: a MOVED override leaves its hl.unbind behind,
            # and dropping it here left the shipped shortcut dead while the panel
            # toasted success.
            write_result = write_user_bindings(
                keys_to_remove=keys_to_remove, previous_entry=identity,
                require_removal=True, expected_stamp=expected_stamp,
                proposed=proposed)
        else:
            write_result = write_user_bindings(
                keys_to_remove=keys_to_remove,
                require_absent=keys_to_remove, require_removal=has_statement,
                expected_stamp=expected_stamp, proposed=proposed)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    stale = _stale_or_none(write_result)
    if stale is not None:
        return stale
    reload_status = reload_hyprland()
    # The write is what success means; a failed reload is reported separately so
    # the panel cannot say "not saved" about a change that landed.
    return {"success": True, "key": norm_key, "reload": reload_status,
            "reload_success": bool(reload_status.get("success", False))}


def disable_keybinding(key: str, description: str = "", action: str = "",
                       expected_stamp=None):
    """Disable a keybinding.

    With a row identity (description + action) only that statement is touched and
    every other binding on the chord is kept; without one, every statement on the
    chord goes (the historical behaviour of the panel's Disable button).

    The unbind is emitted at the END so the user's own lines survive: Disable then
    Enable used to delete a hand-written command for good, since Enable only
    removed the unbind and the next save overwrote the .bak.
    """
    norm_key = normalize_key_chord(key)
    if not norm_key or not _key_is_plausible(norm_key):
        return {"success": False, "error": "Invalid key combination"}
    entry = {"key": norm_key, "description": description, "action": action} \
        if (description or action) else None
    proposed = {"key": key, "description": description, "action": action}
    try:
        write_result = write_user_bindings(
            unbinds_to_add=[norm_key],
            keys_to_remove=[] if entry else [norm_key],
            previous_entry=entry,
            unbind_at_end=True, expected_stamp=expected_stamp,
            proposed=proposed)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    stale = _stale_or_none(write_result)
    if stale is not None:
        return stale
    reload_status = reload_hyprland()
    return {"success": True, "key": norm_key, "reload": reload_status,
            "reload_success": bool(reload_status.get("success", False))}


def enable_keybinding(key: str, expected_stamp=None):
    """Re-enable a previously disabled default keybinding by removing its unbind."""
    norm_key = normalize_key_chord(key)
    if not norm_key or not _key_is_plausible(norm_key):
        return {"success": False, "error": "Invalid key combination"}
    proposed = {"key": key}
    try:
        # Enabling a chord with no unbind at all is an honest no-op success; any
        # unbind form that cannot be removed must be refused.
        content = _read_bounded_regular_file(USER_BINDINGS_PATH) or ""
        has_unbind = (norm_key in parse_user_bindings()["unbinds"]
                      or _file_mentions_unbind(content, norm_key))
        # Remove ONLY the hl.unbind: the chord's own o.bind lines (the user's
        # command, or one the plugin wrote) must come back to life.
        write_result = write_user_bindings(
            remove_unbinds_only=[norm_key], require_removal=has_unbind,
            expected_stamp=expected_stamp, proposed=proposed)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    stale = _stale_or_none(write_result)
    if stale is not None:
        return stale
    reload_status = reload_hyprland()
    return {"success": True, "key": norm_key, "reload": reload_status,
            "reload_success": bool(reload_status.get("success", False))}


def _strip_jsonc_comments(text: str) -> str:
    """Remove JSONC comments, never touching the inside of a quoted string.

    Single-pass state machine: `//` and `/*…*/` are only comments in NORMAL
    state, so URLs (https://…), Windows paths (C:\\…) and comment-looking
    text inside string values survive intact. A LINE_COMMENT ends at newline
    OR EOF (a file ending in `// note` is valid JSONC); an unterminated string
    or block comment raises ValueError — malformed input is a parse failure the
    caller must refuse, never "accidentally parseable" output.
    """
    out = []
    i = 0
    n = len(text)
    state = "normal"  # normal | string | line_comment | block_comment
    while i < n:
        c = text[i]
        if state == "normal":
            if c == '"':
                state = "string"
                out.append(c)
            elif c == "/" and i + 1 < n and text[i + 1] == "/":
                state = "line_comment"
                i += 1
            elif c == "/" and i + 1 < n and text[i + 1] == "*":
                state = "block_comment"
                i += 1
            else:
                out.append(c)
        elif state == "string":
            if c == "\\" and i + 1 < n:
                out.append(c)
                out.append(text[i + 1])
                i += 1
            elif c == '"':
                state = "normal"
                out.append(c)
            else:
                out.append(c)
        elif state == "line_comment":
            if c == "\n":
                state = "normal"
                out.append(c)
        else:  # block_comment
            if c == "*" and i + 1 < n and text[i + 1] == "/":
                state = "normal"
                i += 1
        i += 1
    if state == "string":
        raise ValueError("unterminated string in JSONC input")
    if state == "block_comment":
        raise ValueError("unterminated block comment in JSONC input")
    return "".join(out)


def _parse_menu_config(contents: str) -> dict:
    """Strip JSONC comments string-aware and parse as a JSON object.

    Raises ValueError on anything that cannot be parsed with confidence — the
    menu entry writers must refuse instead of treating a parse error as an
    empty object (marketplace finding #13661: that fallback rewrote the file
    with only this plugin's entry, destroying every other launcher entry).
    """
    try:
        stripped = _strip_jsonc_comments(contents)
        data = json.loads(stripped)
    except (json.JSONDecodeError, ValueError) as e:
        raise ValueError(f"cannot parse {MENU_CONFIG_PATH}: {e}")
    if not isinstance(data, dict):
        raise ValueError(
            f"cannot parse {MENU_CONFIG_PATH}: top level is not a JSON object")
    return data


def _menu_refusal(exc: BaseException) -> dict:
    """Failure result that always carries both keys the QML toasts read."""
    text = f"Refusing to touch {MENU_CONFIG_PATH}: {exc}. No changes were made."
    return {"success": False, "message": text, "error": text}


def _safe_read_regular_file(path: str):
    """Open path with O_NOFOLLOW | O_NONBLOCK, verify S_ISREG, return contents or None.

    Fails closed on symlinks and non-regular files. Callers that need to follow
    dotfile symlinks (bindings.lua) must resolve and write to the target path
    explicitly so the link is preserved.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise ValueError(f"refusing to operate on non-regular/symlink path: {path}")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"refusing non-regular file: {path}")
        with os.fdopen(fd, "rb") as f:
            raw = f.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            # Byte-exact: read in BINARY so the cap counts UTF-8 bytes, not
            # decoded characters (a text-mode read(n) returns n CHARACTERS and
            # would accept up to ~260 KiB of 4-byte glyphs — three reviewers
            # flagged this). The +1 byte distinguishes an exact-fit file
            # (accepted) from an oversized one; no read that passes can be
            # truncated, so nothing is ever parsed-and-rewritten half a file.
            raise ValueError(
                f"file exceeds the {MAX_FILE_BYTES}-byte cap, refusing to edit: {path}")
        # UnicodeDecodeError (a ValueError) on non-UTF-8 content propagates to
        # the menu-* wrappers, which refuse without writing.
        return raw.decode("utf-8")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _safe_atomic_write_file(path: str, content: str, writer_lock=None,
                            expected_stamp=None, proposed=None):
    """Write content to path atomically via a temp file in the same directory."""
    dir_name = os.path.dirname(path) or "."
    os.makedirs(dir_name, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dir_name, prefix=".menu_", suffix=".jsonc.tmp")
    try:
        temp_stat = os.fstat(fd)
        try:
            if os.path.exists(path):
                mode = stat.S_IMODE(os.stat(path).st_mode)
                mode &= ~(stat.S_IWGRP | stat.S_IWOTH | stat.S_IRGRP | stat.S_IROTH
                          | stat.S_ISUID | stat.S_ISGID)
                os.fchmod(fd, mode | stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        try:
            link_stat = os.lstat(tmp)
        except OSError:
            raise ValueError("temp write path disappeared; refusing to commit")
        if (stat.S_ISLNK(link_stat.st_mode)
                or (link_stat.st_dev, link_stat.st_ino)
                != (temp_stat.st_dev, temp_stat.st_ino)):
            raise ValueError("temp write path was replaced; refusing to commit")
        if writer_lock is not None:
            writer_lock.verify()
        if expected_stamp is not None:
            current_stamp = compute_file_stamp(path)
            if not _stamp_matches(expected_stamp, current_stamp):
                raise _StaleCommit(current_stamp, proposed)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise


def check_menu_entry():
    """Return whether the launcher menu entry already exists, plus its stamp.

    Always returns JSON: any read/parse problem answers
    `{exists: False, success: False, message/error}` instead of raising
    (an exception here used to leave stdout empty and the QML silently
    skipped the first-run dialog). The stamp is what the panel sends back on
    install/remove so a menu edited by another application is not replaced.
    """
    stamp = compute_file_stamp(MENU_CONFIG_PATH)
    try:
        contents = _safe_read_regular_file(MENU_CONFIG_PATH)
        if contents is None:
            return {"exists": False, "success": True, "stamp": stamp}
        data = _parse_menu_config(contents)
        return {"exists": MENU_ENTRY_KEY in data, "success": True, "stamp": stamp}
    except Exception as e:  # noqa: BLE001 — every menu path must answer JSON
        res = _menu_refusal(e)
        res["exists"] = False
        res["stamp"] = stamp
        return res


def _menu_write_refusal(stamp, proposed):
    text = ("the launcher menu changed on disk since this panel loaded it; "
            "nothing was written — review the new file and try again")
    return {"success": False, "stale": True, "stamp": stamp,
            "proposed": proposed, "message": text, "error": text}


def install_menu_entry(expected_stamp=None):
    """Safely add the launcher menu entry without destroying existing entries.

    Fail closed: if the existing file cannot be parsed with confidence, or the
    write fails, nothing is written and a refusal is returned — the previous
    parse-error fallback (`data = {}`) rewrote the file with only this entry.
    ``expected_stamp`` makes it a compare-and-swap under the writer lock.
    """
    proposed = {"action": "install", "entry": dict(MENU_ENTRY_VALUE)}
    try:
        directory = os.path.dirname(MENU_CONFIG_PATH) or "."
        os.makedirs(directory, exist_ok=True)
        with _exclusive_file_lock(MENU_CONFIG_PATH) as writer_lock:
            stamp = compute_file_stamp(MENU_CONFIG_PATH)
            if expected_stamp is not None and not _stamp_matches(expected_stamp, stamp):
                return _menu_write_refusal(stamp, proposed)
            contents = _safe_read_regular_file(MENU_CONFIG_PATH)
            data = {} if contents is None else _parse_menu_config(contents)
            if MENU_ENTRY_KEY in data:
                return {"success": True, "message": "Menu entry already exists."}
            data[MENU_ENTRY_KEY] = dict(MENU_ENTRY_VALUE)
            out = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
            # Final CAS immediately before the commit: the parse above is quick,
            # but another application may still have written in between.
            final_stamp = compute_file_stamp(MENU_CONFIG_PATH)
            if final_stamp.get("unstable"):
                raise ValueError("the launcher menu changed while it was being "
                                 "re-read; nothing was written")
            if expected_stamp is not None and not _stamp_matches(expected_stamp, final_stamp):
                return _menu_write_refusal(final_stamp, proposed)
            try:
                _safe_atomic_write_file(MENU_CONFIG_PATH, out,
                                        writer_lock=writer_lock,
                                        expected_stamp=expected_stamp,
                                        proposed=proposed)
            except _StaleCommit as exc:
                return _menu_write_refusal(exc.stamp, proposed)
            return {"success": True, "message": "Added Keybindings Manager to launcher.",
                    "stamp": compute_file_stamp(MENU_CONFIG_PATH)}
    except Exception as e:  # noqa: BLE001 — every menu path must answer JSON
        return _menu_refusal(e)


def remove_menu_entry(expected_stamp=None):
    """Safely remove the launcher menu entry if present.

    Fail closed like install: an unparseable file is refused, never rewritten.
    ``expected_stamp`` makes the removal a compare-and-swap under the lock.
    """
    proposed = {"action": "remove", "entry_key": MENU_ENTRY_KEY}
    try:
        directory = os.path.dirname(MENU_CONFIG_PATH) or "."
        os.makedirs(directory, exist_ok=True)
        with _exclusive_file_lock(MENU_CONFIG_PATH) as writer_lock:
            stamp = compute_file_stamp(MENU_CONFIG_PATH)
            if expected_stamp is not None and not _stamp_matches(expected_stamp, stamp):
                return _menu_write_refusal(stamp, proposed)
            contents = _safe_read_regular_file(MENU_CONFIG_PATH)
            if contents is None:
                return {"success": True,
                        "message": "Config file not found — nothing to remove."}
            data = _parse_menu_config(contents)
            if MENU_ENTRY_KEY not in data:
                return {"success": True,
                        "message": "Menu entry not present — nothing to remove."}
            del data[MENU_ENTRY_KEY]
            out = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
            final_stamp = compute_file_stamp(MENU_CONFIG_PATH)
            if final_stamp.get("unstable"):
                raise ValueError("the launcher menu changed while it was being "
                                 "re-read; nothing was written")
            if expected_stamp is not None and not _stamp_matches(expected_stamp, final_stamp):
                return _menu_write_refusal(final_stamp, proposed)
            try:
                _safe_atomic_write_file(MENU_CONFIG_PATH, out,
                                        writer_lock=writer_lock,
                                        expected_stamp=expected_stamp,
                                        proposed=proposed)
            except _StaleCommit as exc:
                return _menu_write_refusal(exc.stamp, proposed)
            return {"success": True, "message": "Removed Keybindings Manager from launcher.",
                    "stamp": compute_file_stamp(MENU_CONFIG_PATH)}
    except Exception as e:  # noqa: BLE001 — every menu path must answer JSON
        return _menu_refusal(e)


_SET_PAYLOAD_KEYS = {"key", "description", "command", "action", "old_key",
                     "old_description", "old_command", "old_action",
                     "keep_disabled", "expected_stamp"}
PAYLOAD_KEYS = {
    # A normal save never carries consent. ``override`` is the dedicated verb
    # the dialog invokes only after showing the conflict; it has the same fields
    # but is structurally separate from ``set``.
    "set": set(_SET_PAYLOAD_KEYS),
    "override": set(_SET_PAYLOAD_KEYS),
    "reset": {"key", "default_key", "description", "action", "expected_stamp"},
    "disable": {"key", "description", "action", "expected_stamp"},
    "enable": {"key", "expected_stamp"},
    "recover": {"expected_stamp"},
    "menu-install": {"expected_stamp"},
    "menu-remove": {"expected_stamp"},
}


def _read_payload():
    """Read ONE bounded JSON object from stdin; never read binding content
    from argv.

    The argument list of a process is visible to every local account in
    ``/proc/<pid>/cmdline``, while a pipe from the panel is private to our own
    user. The cap is applied to the BYTES read (``readline`` on the binary
    buffer) so a multi-byte character cannot quadruple it, and the QML side
    writes the object as a single line so this returns without waiting for EOF.
    A terminal stdin is refused instead of blocking with no prompt.
    """
    if sys.stdin is None:
        return None, "no payload on stdin: pass a JSON object as one line"
    if hasattr(sys.stdin, "isatty") and sys.stdin.isatty():
        return None, "no payload on stdin: pass a JSON object as one line"
    buffered = getattr(sys.stdin, "buffer", None)
    try:
        if buffered is not None:
            raw = buffered.readline(MAX_PAYLOAD_BYTES + 1)
        else:  # tests and in-process callers hand us a text stream
            raw = sys.stdin.readline(MAX_PAYLOAD_BYTES + 1).encode(
                "utf-8", "replace")
    except (OSError, UnicodeError):
        return None, "could not read the payload from stdin"
    if len(raw) > MAX_PAYLOAD_BYTES:
        return None, f"payload exceeds the {MAX_PAYLOAD_BYTES}-byte cap"
    try:
        line = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, "payload is not valid UTF-8"
    if not line.strip():
        return None, "no payload on stdin: pass a JSON object as one line"
    try:
        payload = json.loads(line)
    except (ValueError, RecursionError) as exc:
        return None, f"payload is not valid JSON: {exc}"
    if not isinstance(payload, dict):
        return None, "payload must be a JSON object"
    return payload, ""


def _check_payload_keys(payload, verb: str):
    """Refuse unknown fields: a typo must not silently reproduce a fixed bug
    (``keepDisabled`` read as absent re-enabled a disabled row)."""
    unknown = sorted(set(payload) - PAYLOAD_KEYS[verb])
    if unknown:
        raise ValueError("unknown payload field(s) for %s: %s"
                         % (verb, ", ".join(unknown)))


def _payload_text(payload, name: str, limit: int, required: bool = False) -> str:
    """Return a bounded string field, refusing any other JSON type.

    ``required`` distinguishes an ABSENT field from an explicit empty string:
    the caller can pass ``"command": ""`` for an action-only binding, while a
    payload that forgot ``command`` is refused instead of blanking an existing
    row and reporting success.
    """
    if name not in payload or payload[name] is None:
        if required:
            raise ValueError(f"{name} is required")
        return ""
    value = payload[name]
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if len(value) > limit:
        raise ValueError(f"{name} exceeds the {limit}-character cap")
    return value


def _payload_flag(payload, name: str) -> bool:
    """Return a boolean field; refuse a value that is not clearly a boolean."""
    value = payload.get(name, False)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
    raise ValueError(f"{name} must be a boolean")


def _payload_stamp(payload):
    """Return the snapshot stamp carried by a write payload, or None.

    In-process callers may omit it (the API stays usable in tests), but every
    CLI config-write verb goes through ``_payload_stamp_required``.
    """
    value = payload.get("expected_stamp")
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("expected_stamp must be an object")
    return value


def _payload_stamp_required(payload, verb: str):
    """Every CLI config write must be a compare-and-swap.

    The panel always sends the stamp it loaded. Manual CLI use reads the current
    stamp from ``list``/``menu-check`` and pipes it back; there is no unstamped
    config-write command because that would bypass the stale-write guard.
    """
    stamp = _payload_stamp(payload)
    if stamp is None:
        raise ValueError(
            "expected_stamp is required for %s: read the current snapshot with "
            "list/menu-check and send it back; unstamped config writes are refused"
            % verb)
    return stamp


def _menu_payload(verb: str) -> dict:
    """The menu verbs read one stamped JSON payload from stdin."""
    if sys.stdin is None:
        raise ValueError("no payload on stdin: pass a JSON object as one line")
    if hasattr(sys.stdin, "isatty") and sys.stdin.isatty():
        raise ValueError("no payload on stdin: pass a JSON object as one line")
    payload, error = _read_payload()
    if payload is None:
        raise ValueError(error or "no payload on stdin")
    _check_payload_keys(payload, verb)
    return payload


def main():
    if len(sys.argv) < 2:
        print(json.dumps(build_complete_model(), indent=2))
        return

    cmd = sys.argv[1]

    if cmd == "list":
        print(json.dumps(build_complete_model()))

    elif cmd in ("set", "override", "reset", "disable", "enable"):
        # Binding text can carry credentials, and argv is world-readable in
        # /proc. The panel and the CLI hand the write verbs ONE JSON object on
        # stdin; argv is refused outright so no caller can regress into it.
        if len(sys.argv) > 2:
            print(json.dumps({
                "success": False,
                "error": "binding content is not accepted in argv; pass a JSON "
                         "object as one line on stdin",
            }))
            sys.exit(2)
        payload, payload_error = _read_payload()
        if payload is None:
            print(json.dumps({"success": False, "error": payload_error}))
            sys.exit(1)
        try:
            _check_payload_keys(payload, cmd)
            key = _payload_text(payload, "key", MAX_KEY_LEN, required=True)
            if not key.strip():
                raise ValueError("key is required")
            if cmd in ("set", "override"):
                # Validate the user-visible fields first (missing command keeps
                # its specific refusal), then require the snapshot stamp.
                description = _payload_text(payload, "description", MAX_TEXT_LEN)
                command = _payload_text(payload, "command", MAX_CMD_LEN,
                                        required=True)
                action = _payload_text(payload, "action", MAX_CMD_LEN)
                old_key = _payload_text(payload, "old_key", MAX_CMD_LEN)
                old_description = _payload_text(payload, "old_description",
                                                MAX_CMD_LEN)
                old_command = _payload_text(payload, "old_command", MAX_CMD_LEN)
                old_action = _payload_text(payload, "old_action", MAX_CMD_LEN)
                keep_disabled = _payload_flag(payload, "keep_disabled")
                expected_stamp = _payload_stamp_required(payload, cmd)
                res = set_keybinding(
                    key, description, command, action, old_key,
                    old_description=old_description,
                    old_command=old_command,
                    old_action=old_action,
                    keep_disabled=keep_disabled,
                    # Consent comes from the dedicated verb, never from a field
                    # in the generic set payload.
                    confirm_override=(cmd == "override"),
                    expected_stamp=expected_stamp)
            elif cmd == "reset":
                default_key = _payload_text(payload, "default_key", MAX_CMD_LEN)
                description = _payload_text(payload, "description", MAX_CMD_LEN)
                action = _payload_text(payload, "action", MAX_CMD_LEN)
                expected_stamp = _payload_stamp_required(payload, cmd)
                res = reset_keybinding(
                    key, default_key, description=description, action=action,
                    expected_stamp=expected_stamp)
            elif cmd == "disable":
                description = _payload_text(payload, "description", MAX_CMD_LEN)
                action = _payload_text(payload, "action", MAX_CMD_LEN)
                expected_stamp = _payload_stamp_required(payload, cmd)
                res = disable_keybinding(
                    key, description=description, action=action,
                    expected_stamp=expected_stamp)
            else:
                expected_stamp = _payload_stamp_required(payload, cmd)
                res = enable_keybinding(key, expected_stamp=expected_stamp)
        except Exception as e:  # noqa: BLE001 — always emit JSON for the UI
            res = {"success": False, "error": str(e)}
        print(json.dumps(res))
        if isinstance(res, dict) and res.get("success") is False:
            # The panel reads the JSON, but a shell caller checks $?: a refused
            # write must not exit 0.
            sys.exit(1)

    elif cmd == "recover":
        if len(sys.argv) > 2:
            print(json.dumps({
                "success": False,
                "error": "recovery takes no arguments; pass one JSON object "
                         "with expected_stamp on stdin",
            }))
            sys.exit(2)
        payload, payload_error = _read_payload()
        if payload is None:
            print(json.dumps({"success": False, "error": payload_error}))
            sys.exit(1)
        try:
            _check_payload_keys(payload, cmd)
            expected_stamp = _payload_stamp_required(payload, cmd)
            res = recover_from_backup(expected_stamp=expected_stamp)
        except Exception as e:  # noqa: BLE001 — always emit JSON for the UI
            res = {"success": False, "error": str(e)}
        print(json.dumps(res))
        if isinstance(res, dict) and res.get("success") is False:
            sys.exit(1)

    elif cmd == "reload":
        res = reload_hyprland()
        print(json.dumps(res))

    elif cmd == "menu-check":
        res = check_menu_entry()
        print(json.dumps(res))

    elif cmd == "menu-install":
        try:
            payload = _menu_payload("menu-install")
            res = install_menu_entry(
                expected_stamp=_payload_stamp_required(payload, cmd))
        except Exception as e:  # noqa: BLE001 — always emit JSON for the UI
            res = _menu_refusal(e)
        print(json.dumps(res))

    elif cmd == "menu-remove":
        try:
            payload = _menu_payload("menu-remove")
            res = remove_menu_entry(
                expected_stamp=_payload_stamp_required(payload, cmd))
        except Exception as e:  # noqa: BLE001 — always emit JSON for the UI
            res = _menu_refusal(e)
        print(json.dumps(res))

    elif cmd == "apps":
        print(json.dumps(get_installed_apps()))

    else:
        print(json.dumps({"success": False, "error": f"Unknown command {cmd}"}))
        sys.exit(1)


if __name__ == "__main__":
    main()
