# Plan: Auto-inject Keybindings Manager Launcher Entry (with user consent)

## Goal

When the user first opens the keybindings plugin, check if the launcher entry exists. If not, show a confirmation dialog. On accept, write the menu entry to the user's extension file. Fully automatic, user-consented, zero manual steps.

## Current Context

- The Omarchy launcher menu reads from two JSONC files: defaults (`/usr/share/omarchy/default/omarchy/omarchy-menu.jsonc`) and user overrides (`~/.config/omarchy/extensions/omarchy-menu.jsonc`).
- There is no per-plugin menu contribution mechanism — entries must go in those files.
- The plugin is a `panel` kind with entry point `KeybindsPanel.qml`. It opens via `open()` and has access to:
  - `ConfirmDialog` from `qs.Ui` — a ready-made modal with cancel/confirm buttons, `signal confirmed()` / `signal canceled()`.
  - `Process` from `Quickshell.Io` — already used for all backend subprocess calls.
- The user extension file (`~/.config/omarchy/extensions/omarchy-menu.jsonc`) currently contains only comments + empty `{}`.

## Architecture / Approach

Add a lightweight "first-run menu setup" flow to `KeybindsPanel.qml`:
1. On each `open()`, check if the menu entry already exists via `grep -q setup.keybindings.gui`.
2. If it doesn't exist and the user hasn't been asked yet this session, show a `ConfirmDialog`.
3. On confirm, write the entry to the extension file via `bash -c 'cat > ...'`.
4. Track with an in-memory bool (`menuEntryChecked`) so the dialog only appears once per shell session. On next session, `grep` finds the entry (or doesn't) and the flow is silent.

## Step-by-Step Tasks

### Task 1: Add state properties and confirmation dialog

**File**: `KeybindsPanel.qml`

After the existing state properties (around line 39, after `property bool toastVisible: false`), add:

```qml
  // Menu entry setup (first-run)
  property bool menuEntryChecked: false
```

At the bottom of the file, before the closing `}` of the root Item (around line 1419, before the `EditKeybindDialog`), add the `ConfirmDialog`:

```qml
      // --- First-run: Add to Omarchy launcher ---
      ConfirmDialog {
        id: menuSetupDialog
        message: "Add \"Keybindings Manager\" to your Omarchy launcher?\n\nYou'll find it under Setup \u203A Keybindings."
        confirmText: "Add"
        cancelText: "Not now"
        onConfirmed: {
          menuSetupWriteProc.command = [
            "bash", "-c",
            'grep -q setup.keybindings.gui "$HOME/.config/omarchy/extensions/omarchy-menu.jsonc" 2>/dev/null || cat > "$HOME/.config/omarchy/extensions/omarchy-menu.jsonc" << \'MENU\'\n' +
            '{\n' +
            '  // Keybindings Manager \u2014 added by meviusisback.keybinds\n' +
            '  "setup.keybindings.gui": { "icon": "\uf464", "label": "Keybindings Manager", "action": "omarchy-shell shell summon meviusisback.keybinds" },\n' +
            '}\n' +
            'MENU'
          ]
          menuSetupWriteProc.running = true
        }
        onCanceled: {
          menuEntryChecked = true
        }
      }
```

### Task 2: Add the Process objects for check and write

**File**: `KeybindsPanel.qml`

After the existing `Process` blocks (after `disableProc` around line 337), add:

```qml
  Process {
    id: menuSetupCheckProc
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        // exitCode 0 = entry exists, 1 = not found
        if (text.trim() !== "exists") {
          menuSetupDialog.opened = true
        }
        menuEntryChecked = true
      }
    }
  }

  Process {
    id: menuSetupWriteProc
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        menuEntryChecked = true
        menuSetupDialog.opened = false
        root.showToast("Added Keybindings Manager to launcher!")
        // Refresh the menu so the entry appears immediately
        refreshMenuProc.running = true
      }
    }
  }

  Process {
    id: refreshMenuProc
    command: ["omarchy-menu", "refresh"]
  }
```

### Task 3: Trigger the check on first open

**File**: `KeybindsPanel.qml`

Modify the `open()` function (line 50) to trigger the check:

```qml
  function open(payloadJson) {
    closingFromHost = false
    window.visible = true
    loadData()
    // First-run menu entry setup
    if (!menuEntryChecked) {
      menuSetupCheckProc.command = [
        "bash", "-c",
        'grep -q setup.keybindings.gui "$HOME/.config/omarchy/extensions/omarchy-menu.jsonc" 2>/dev/null && echo exists || true'
      ]
      menuSetupCheckProc.running = true
    }
    Qt.callLater(function() {
      if (searchInput) searchInput.forceActiveFocus()
    })
  }
```

### Task 4: Update README

**File**: `README.md`

In the Installation section (after line 37), add a note:

```markdown
On first launch, the plugin will offer to add a **Keybindings Manager** entry to your Omarchy launcher (Setup → Keybindings → Keybindings Manager). You can accept or dismiss this — it only asks once per session.
```

### Task 5: Verify

1. Open the plugin panel → confirm the dialog appears (if entry doesn't exist yet)
2. Click "Add" → confirm the entry is written to `~/.config/omarchy/extensions/omarchy-menu.jsonc`
3. Confirm `omarchy menu summon setup.keybindings.gui` opens the panel
4. Reopen the plugin → confirm the dialog does NOT appear again (entry exists)
5. Run existing tests: `python3 -m unittest discover -s tests -p "test_*.py"`

## Validation

- First open: dialog appears with clear message
- Confirm: entry written to extension file, toast shown, menu refreshed
- Cancel: no entry written, no toast, no re-prompt this session
- Subsequent opens: no dialog (entry exists, `grep` finds it)
- Existing tests still pass

## Risks / Tradeoffs

- **Modifies user config file**: The plugin writes to `~/.config/omarchy/extensions/omarchy-menu.jsonc`. This is mitigated by: (a) requiring explicit user consent via dialog, (b) checking for existing entry first, (c) the entry is a single well-formed JSONC line.
- **Session-only memory**: `menuEntryChecked` resets when the shell restarts. On next session, `grep` silently finds the entry and skips the dialog. No persistence needed.
- **Icon glyph**: Using `\uf464` (Nerd Font ``). Trivial to change.
- **JSONC heredoc escaping**: The `cat > ... << 'MENU'` uses single-quoted delimiter to prevent shell expansion. The embedded `&&` in the `action` field is inside single quotes and passes through literally.
