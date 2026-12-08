import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

Item {
  id: root

  property var shell: null
  property var manifest: null
  property bool closingFromHost: false
  readonly property bool opened: window.visible

  // Theme
  readonly property color foreground: Commons.Color.foreground
  readonly property color background: Commons.Color.background
  readonly property color accent: Commons.Color.accent
  readonly property color urgent: Commons.Color.urgent
  readonly property color warning: Commons.Color.warning
  readonly property color muted: Commons.Color.muted

  // State
  property var modelData: ({
    active: [],
    catalog: [],
    conflicts: [],
    total_active: 0,
    total_modified: 0,
    total_conflicts: 0
  })

  property bool loading: false
  property string searchQuery: ""
  property bool recordingSearch: false
  property string currentTab: "active" // "active" | "modified" | "catalog" | "conflicts"
  property string currentCategory: "All"
  property string toastMessage: ""
  property bool toastVisible: false
  property bool toastIsError: false

  // Snapshot stamps: the backend refuses a write whose file changed since the
  // panel loaded it. `pendingWritePayload` is kept so an "occupied" answer can
  // be re-sent with the user's explicit override consent, and a stale answer can
  // immediately rebase onto the stamp the backend just read.
  property string pendingWritePayload: ""
  // The stamp the pending payload was built against. A confirmation given for
  // this snapshot can never authorise a write against a newer one.
  property var pendingWriteStamp: null
  property bool staleRebaseTried: false
  property var pendingOccupied: null
  property var menuStamp: null
  property string menuCheckThenWrite: ""

  // Menu entry setup (first-run)
  property bool menuEntryChecked: false
  // False when the backend cannot certify bindings.lua: every save is refused, so
  // the Edit form must not be offered either.
  readonly property bool fileReadable: root.modelData.file_readable !== false
  readonly property string fileBlockedReason: String(root.modelData.file_blocked_reason || "")
  property bool launcherEntryInstalled: false

  readonly property var categories: [
    "All",
    "Window Management",
    "Workspaces",
    "Menus & System",
    "Applications",
    "Media & Audio",
    "Clipboard",
    "AI & Voice",
    "General",
    "Custom"
  ]

  function open(payloadJson) {
    // A capture left running must not survive a close: the focused search field
    // would then swallow the keys the recorder is waiting for.
    if (recordingSearch) {
      recordingSearch = false
      // Clear through the model, not the field: assigning text here replaced the
      // declarative binding and the saved search stopped coming back.
      root.searchQuery = ""
    }
    closingFromHost = false
    window.visible = true
    loadData()
    // First-run menu entry setup
    if (!menuEntryChecked) {
      menuSetupCheckProc.running = true
      root.armWatchdog(menuSetupCheckProc, 15000)
    }
    Qt.callLater(function() {
      if (searchInput) searchInput.forceActiveFocus()
    })
  }

  function close() {
    closingFromHost = true
    window.visible = false
  }

  function requestClose() {
    if (root.shell && typeof root.shell.hide === "function") {
      root.shell.hide((root.manifest && root.manifest.id) || "meviusisback.keybinds")
    } else {
      window.visible = false
    }
  }

  function showToast(msg, isError) {
    root.toastMessage = msg
    root.toastIsError = isError === true
    root.toastVisible = true
    toastTimer.restart()
  }

  Timer {
    id: toastTimer
    interval: 3500
    onTriggered: root.toastVisible = false
  }

  // Every worker starts through startWorker: it arms ONE independent watchdog
  // before the Process runs, so a worker that never starts, never exits, or
  // exits without delivering a collector answer cannot leave the panel spinning
  // forever. Write verbs take their payload on stdin — argv is readable by every
  // local account in /proc, and a binding command may carry credentials.
  function startWorker(proc, timeoutMs, payload) {
    if (payload !== undefined) proc.pendingPayload = payload + "\n"
    proc.watchdogStopped = false
    proc.deadline = Date.now() + timeoutMs
    root.loading = true
    proc.running = false
    proc.running = true
    root.scheduleWatchdog()
  }

  // A worker started directly (the launcher-menu verbs) only needs a deadline;
  // they do not carry a payload or the loading latch.
  function armWatchdog(proc, timeoutMs) {
    proc.watchdogStopped = false
    proc.deadline = Date.now() + timeoutMs
    root.scheduleWatchdog()
  }

  // Arm the ONE timer for the earliest deadline among running workers. Each
  // worker keeps its own deadline: a 15 s refresh must not shorten a 70 s save
  // that was already in flight.
  function scheduleWatchdog() {
    var workers = [listProc, setProc, overrideProc, resetProc, enableProc, disableProc,
                   menuSetupCheckProc, menuSetupWriteProc, menuRemoveProc,
                   refreshMenuProc]
    var soonest = 0
    for (var i = 0; i < workers.length; i++) {
      if (workers[i].running && workers[i].deadline > 0) {
        if (soonest === 0 || workers[i].deadline < soonest) soonest = workers[i].deadline
      }
    }
    if (soonest === 0) {
      workerWatchdog.stop()
      return
    }
    workerWatchdog.interval = Math.max(50, soonest - Date.now())
    workerWatchdog.restart()
  }

  function loadData() {
    root.startWorker(listProc, 15000)
  }

  function stampKey(stamp) {
    if (!stamp) return ""
    try { return JSON.stringify(stamp) } catch (e) { return "" }
  }

  // Rebuild the pending payload against the snapshot the backend just read.
  // The re-send below always uses the PLAIN set verb: the user's earlier
  // override answer belonged to the old file and must not be replayed.
  function rebasePendingWrite(stamp) {
    if (!root.pendingWritePayload) return false
    var payload = null
    try { payload = JSON.parse(root.pendingWritePayload) } catch (e) { return false }
    if (!payload) return false
    payload.expected_stamp = stamp
    root.pendingWritePayload = JSON.stringify(payload)
    root.pendingWriteStamp = stamp
    return true
  }

  // Drop the open conflict question without acting on its answer.
  function invalidateConflictConfirmation() {
    overrideConflictDialog.opened = false
    root.pendingOccupied = null
  }

  function saveKeybinding(key, desc, cmd, action, oldKey, overrideConflict, oldDesc, oldCmd, oldAction) {
    var payload = {
      key: key,
      description: desc,
      command: cmd,
      action: action || "",
      old_key: oldKey || "",
      old_description: oldDesc || "",
      old_command: oldCmd || "",
      old_action: oldAction || "",
      // The snapshot the dialog opened against. The backend compares it under
      // its writer lock and returns "stale" instead of replacing newer bytes.
      expected_stamp: root.modelData.bindings_stamp || null,
      // Consent is not a field in a normal save: it is the dedicated
      // `override` verb, chosen below only when the dialog already showed the
      // conflict.
      // A row that was switched off stays off after an edit: this used to be the
      // only control on a disabled row, and saving re-enabled the shortcut.
      keep_disabled: !!(editDialog.itemData && editDialog.itemData.status === "disabled")
    }
    root.pendingWritePayload = JSON.stringify(payload)
    root.pendingWriteStamp = payload.expected_stamp
    root.staleRebaseTried = false
    // The dedicated verb is the consent decision; the generic `set` verb never
    // carries an override flag.
    root.startWorker(overrideConflict === true ? overrideProc : setProc,
                     70000, root.pendingWritePayload)
  }

  // The backend re-checked the chord at save time and found a binding the
  // dialog's model did not know about: show it and ask again. The resend uses
  // the dedicated `override` verb, the same structural consent path.
  function resendWithConsent() {
    if (!root.pendingWritePayload) return
    var currentStamp = root.modelData ? (root.modelData.bindings_stamp || null) : null
    if (root.stampKey(root.pendingWriteStamp) !== root.stampKey(currentStamp)) {
      // The stamp moved while the conflict dialog was open. The list the user
      // confirmed is gone, so the confirmation is invalidated and the plain
      // save is re-run to read the conflict model again. A second confirm is
      // required before anything is overridden.
      root.invalidateConflictConfirmation()
      root.rebasePendingWrite(currentStamp)
      root.staleRebaseTried = true
      root.loadData()
      root.showToast("The bindings file changed while you were reviewing the "
                     + "conflict. The list was refreshed — confirm again.", true)
      if (root.pendingWritePayload) {
        root.startWorker(setProc, 70000, root.pendingWritePayload)
      }
      return
    }
    root.startWorker(overrideProc, 70000, root.pendingWritePayload)
  }

  function occupiedMessage(parsed) {
    if (parsed && parsed.warning) return parsed.warning + "\n\nOverride anyway?"
    var names = []
    var list = (parsed && parsed.existing) || []
    for (var i = 0; i < list.length; i++) {
      names.push('"' + root.plainText(list[i].description || "") + '"')
    }
    var key = (parsed && parsed.key) || (editDialog.actionKey || "")
    return "The shortcut " + key + " is already bound to " + names.join(", ")
      + ".\n\nOverride it and remove the existing binding?"
  }

  function savedMessage(okMessage, parsed) {
    var overridden = (parsed && parsed.overridden) || []
    if (overridden.length === 0) return okMessage
    var names = []
    for (var i = 0; i < overridden.length; i++) {
      names.push('"' + root.plainText(overridden[i].description || "") + '"')
    }
    return okMessage + " Replaced: " + names.join(", ")
  }

  // The backend answers {"success": bool, "error"?: string} for every write and
  // refuses instead of lying (unsafe key, oversized file, dangling symlink,
  // a statement it cannot isolate). Report what it says, never a fixed success.
  function handleWriteResult(payload, okMessage) {
    var parsed = null
    try {
      if (payload && payload.trim().length > 0) parsed = JSON.parse(payload)
    } catch (e) {
      console.warn("KeybindsPanel: backend answer was not json:", e)
    }
    // No answer is a failure, not an implicit success: an empty payload used to
    // fall through to the success toast.
    if (!parsed) {
      root.showToast("Not saved: the backend produced no answer", true)
      root.loadData()
      return
    }
    if (parsed.stale === true) {
      // Another application wrote the file while this dialog was open. Moving
      // the stamp without re-reading the conflict model left the user
      // confirming an override against a list that no longer matched the file.
      if (parsed.stamp && root.modelData) root.modelData.bindings_stamp = parsed.stamp
      // The answer belonged to the previous snapshot; it is void now.
      root.invalidateConflictConfirmation()
      // Refresh the model AND its conflict list as one operation with the stamp.
      root.loadData()
      let rebased = false
      if (!root.staleRebaseTried && root.rebasePendingWrite(parsed.stamp || null)) {
        root.staleRebaseTried = true
        rebased = true
        // Plain set, never `override`: the backend re-checks the chord against
        // the new file and shows the current conflict list for a fresh confirm.
        root.startWorker(setProc, 70000, root.pendingWritePayload)
      }
      root.showToast(rebased
        ? "The file changed on disk. The conflict list was refreshed — review it and confirm again."
        : "Not saved: the file changed on disk since this dialog opened. "
          + "Your edit is still here — review it and save again.", true)
      return
    }
    // Every non-stale outcome shows the model the write produced (including the
    // refreshed conflict list). The stale branch above refreshes with its own
    // new stamp before re-arming.
    root.loadData()
    if (parsed.occupied === true) {
      // The save-time re-check found an occupied shortcut. Show exactly what is
      // there and send consent only if the user confirms the override.
      root.pendingOccupied = parsed
      root.staleRebaseTried = false
      overrideConflictDialog.message = root.occupiedMessage(parsed)
      overrideConflictDialog.opened = true
      return
    }
    if (parsed.success === false) {
      // The dialog stays open (the fields keep what the user typed) until a save
      // actually lands.
      root.showToast("Not saved: " + (parsed.error || "the backend refused the change"), true)
      return
    }
    var saved = root.savedMessage(okMessage, parsed)
    if (parsed.reload_success === false) {
      var why = (parsed.reload_errors || "").split("\n")[0]
      root.showToast(saved + (why ? " — but Hyprland rejected the file: " + why
                                  : " (hyprctl reload reported an error)"), true)
    } else {
      root.showToast(saved)
    }
    root.pendingWritePayload = ""
    root.pendingWriteStamp = null
    root.pendingOccupied = null
    if (editDialog.opened) editDialog.opened = false
  }

  // description + action name the ONE row that was clicked: two bindings can share
  // a chord (Omarchy ships ALT+TAB with two actions), and deleting by chord alone
  // removed a sibling the user never touched.
  function resetKeybinding(key, defaultKey, description, action) {
    root.pendingWritePayload = ""
    root.pendingWriteStamp = null
    root.staleRebaseTried = false
    root.startWorker(resetProc, 70000, JSON.stringify({
      key: key,
      default_key: defaultKey || "",
      description: (description === undefined || description === null) ? "" : description,
      action: (action === undefined || action === null) ? "" : action,
      expected_stamp: root.modelData.bindings_stamp || null
    }))
  }

  function enableKeybinding(key) {
    root.pendingWritePayload = ""
    root.pendingWriteStamp = null
    root.staleRebaseTried = false
    root.startWorker(enableProc, 70000, JSON.stringify({
      key: key,
      expected_stamp: root.modelData.bindings_stamp || null
    }))
  }

  function disableKeybinding(key, description, action) {
    root.pendingWritePayload = ""
    root.pendingWriteStamp = null
    root.staleRebaseTried = false
    root.startWorker(disableProc, 70000, JSON.stringify({
      key: key,
      description: (description === undefined || description === null) ? "" : description,
      action: (action === undefined || action === null) ? "" : action,
      expected_stamp: root.modelData.bindings_stamp || null
    }))
  }

  // Physically-held modifiers for the record-to-find capture (same
  // modifier-stripping issue as KeyRecorder: Hyprland consumes bound chords).
  property bool findHoldSuper: false
  property bool findHoldCtrl: false
  property bool findHoldAlt: false
  property bool findHoldShift: false

  // Qt ToolTip renders text as styled markup, so config-derived strings that
  // reach tooltipText must be stripped of markup/control characters first.
  function plainText(s) {
    return String(s === undefined || s === null ? "" : s)
      .replace(/[\x00-\x1F\x7F]/g, " ")
      .replace(/[<>&"']/g, "")
      .slice(0, 120)
  }

  // A blocked reason is a sentence, not a label: sanitise it without cutting it.
  function reasonText(s) {
    return String(s === undefined || s === null ? "" : s)
      .replace(/[\x00-\x1F\x7F]/g, " ")
      .replace(/[<>&"']/g, "")
  }

  function clearFindHolds() {
    root.findHoldSuper = false
    root.findHoldCtrl = false
    root.findHoldAlt = false
    root.findHoldShift = false
  }

  function translateQtKey(event) {
    var key = event.key
    var text = event.text

    if (key === Qt.Key_Return || key === Qt.Key_Enter) return "RETURN"
    if (key === Qt.Key_Space) return "SPACE"
    if (key === Qt.Key_Escape) return "ESCAPE"
    if (key === Qt.Key_Tab || key === Qt.Key_Backtab) return "TAB"
    if (key === Qt.Key_Backspace) return "BACKSPACE"
    if (key === Qt.Key_Delete) return "DELETE"
    if (key === Qt.Key_Print) return "PRINT"
    if (key === Qt.Key_Left) return "LEFT"
    if (key === Qt.Key_Right) return "RIGHT"
    if (key === Qt.Key_Up) return "UP"
    if (key === Qt.Key_Down) return "DOWN"
    if (key === Qt.Key_Comma) return "comma"
    if (key === Qt.Key_Period) return "period"
    if (key === Qt.Key_Slash) return "slash"
    if (key === Qt.Key_Minus) return "minus"
    if (key === Qt.Key_Equal) return "equal"
    if (key === Qt.Key_BracketLeft) return "bracketleft"
    if (key === Qt.Key_BracketRight) return "bracketright"
    if (key === Qt.Key_PageUp) return "Page_Up"
    if (key === Qt.Key_PageDown) return "Page_Down"
    if (key === Qt.Key_Home) return "Home"
    if (key === Qt.Key_End) return "End"

    if (key >= Qt.Key_F1 && key <= Qt.Key_F12) {
      return "F" + (key - Qt.Key_F1 + 1)
    }

    if (key >= Qt.Key_0 && key <= Qt.Key_9) {
      return String.fromCharCode(key)
    }

    if (key >= Qt.Key_A && key <= Qt.Key_Z) {
      return String.fromCharCode(key)
    }

    if (text && text.length === 1 && text.charCodeAt(0) >= 33 && text.charCodeAt(0) <= 126) {
      return text.toUpperCase()
    }

    return ""
  }

  // Filtered active bindings (sorted alphabetically)
  readonly property var filteredActive: {
    var list = root.modelData.active || []
    var q = root.searchQuery.trim().toLowerCase()
    var cat = root.currentCategory

    var res = []
    for (var i = 0; i < list.length; i++) {
      var item = list[i]

      // Category filter
      if (cat !== "All" && item.category !== cat) continue

      // Search filter
      if (q.length > 0) {
        var matchKey = item.key && item.key.toLowerCase().indexOf(q) !== -1
        var matchDesc = item.description && item.description.toLowerCase().indexOf(q) !== -1
        var matchCmd = (item.command && item.command.toLowerCase().indexOf(q) !== -1) ||
                       (item.action && item.action.toLowerCase().indexOf(q) !== -1)
        var matchCat = item.category && item.category.toLowerCase().indexOf(q) !== -1

        if (!matchKey && !matchDesc && !matchCmd && !matchCat) continue
      }

      res.push(item)
    }
    return res
  }

  // Filtered modified & custom bindings
  readonly property var filteredModified: {
    var list = root.modelData.active || []
    var q = root.searchQuery.trim().toLowerCase()
    var cat = root.currentCategory

    var res = []
    for (var i = 0; i < list.length; i++) {
      var item = list[i]
      // A disabled override belongs here too: Enable alone left it with no way to
      // be reset or deleted from the section that lists personal shortcuts.
      if (item.status !== "modified" && item.status !== "custom" && !item.disabled_row) continue
      if (cat !== "All" && item.category !== cat) continue

      if (q.length > 0) {
        var matchKey = item.key && item.key.toLowerCase().indexOf(q) !== -1
        var matchDesc = item.description && item.description.toLowerCase().indexOf(q) !== -1
        var matchCmd = (item.command && item.command.toLowerCase().indexOf(q) !== -1) ||
                       (item.action && item.action.toLowerCase().indexOf(q) !== -1)
        var matchCat = item.category && item.category.toLowerCase().indexOf(q) !== -1

        if (!matchKey && !matchDesc && !matchCmd && !matchCat) continue
      }

      res.push(item)
    }
    return res
  }

  // Filtered catalog presets
  readonly property var filteredCatalog: {
    var list = root.modelData.catalog || []
    var q = root.searchQuery.trim().toLowerCase()
    var cat = root.currentCategory

    var res = []
    for (var i = 0; i < list.length; i++) {
      var item = list[i]

      if (cat !== "All" && item.category !== cat) continue

      if (q.length > 0) {
        var matchName = item.name && item.name.toLowerCase().indexOf(q) !== -1
        var matchDesc = item.description && item.description.toLowerCase().indexOf(q) !== -1
        var matchKey = item.default_key && item.default_key.toLowerCase().indexOf(q) !== -1
        if (!matchName && !matchDesc && !matchKey) continue
      }

      res.push(item)
    }
    return res
  }

  // Filtered conflicts
  readonly property var filteredConflicts: {
    return root.modelData.conflicts || []
  }

  // --- Backend Subprocesses ---

  Process {
    id: listProc
    command: [Quickshell.env("HOME") + "/.config/omarchy/plugins/meviusisback.keybinds/backend/keybinds_manager.py", "list"]
    property bool watchdogStopped: false
    property double deadline: 0
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        root.loading = false
        if (text && text.trim().length > 0) {
          try {
            var parsed = JSON.parse(text)
            if (parsed) root.modelData = parsed
          } catch (e) {
            console.warn("KeybindsPanel: Failed to parse backend json:", e)
          }
        }
      }
    }
  }

  Process {
    id: setProc
    command: [Quickshell.env("HOME") + "/.config/omarchy/plugins/meviusisback.keybinds/backend/keybinds_manager.py", "set"]
    stdinEnabled: true
    property string pendingPayload: ""
    property bool watchdogStopped: false
    property double deadline: 0
    onStarted: {
      // A start without a payload would block the backend on readline until the
      // watchdog fires; end it now and let the empty answer report the failure.
      if (pendingPayload.length === 0) {
        signal(15)
        return
      }
      write(pendingPayload)
      pendingPayload = ""
    }
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var wasStopped = setProc.watchdogStopped
        setProc.watchdogStopped = false
        if (wasStopped) return  // the watchdog already reported and reloaded
        root.handleWriteResult(text, "Keybinding saved & applied to Hyprland!")
      }
    }
  }

  // Dedicated consent verb: the dialog calls this only from its override
  // confirmation (or the panel's save-time conflict dialog). A normal save must
  // never use it.
  Process {
    id: overrideProc
    command: [Quickshell.env("HOME") + "/.config/omarchy/plugins/meviusisback.keybinds/backend/keybinds_manager.py", "override"]
    stdinEnabled: true
    property string pendingPayload: ""
    property bool watchdogStopped: false
    property double deadline: 0
    onStarted: {
      if (pendingPayload.length === 0) {
        signal(15)
        return
      }
      write(pendingPayload)
      pendingPayload = ""
    }
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var wasStopped = overrideProc.watchdogStopped
        overrideProc.watchdogStopped = false
        if (wasStopped) return
        root.handleWriteResult(text, "Keybinding saved & applied to Hyprland!")
      }
    }
  }

  Process {
    id: resetProc
    command: [Quickshell.env("HOME") + "/.config/omarchy/plugins/meviusisback.keybinds/backend/keybinds_manager.py", "reset"]
    stdinEnabled: true
    property string pendingPayload: ""
    property bool watchdogStopped: false
    property double deadline: 0
    onStarted: {
      if (pendingPayload.length === 0) {
        signal(15)
        return
      }
      write(pendingPayload)
      pendingPayload = ""
    }
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var wasStopped = resetProc.watchdogStopped
        resetProc.watchdogStopped = false
        if (wasStopped) return
        root.handleWriteResult(text, "Keybinding reset to default!")
      }
    }
  }

  Process {
    id: enableProc
    command: [Quickshell.env("HOME") + "/.config/omarchy/plugins/meviusisback.keybinds/backend/keybinds_manager.py", "enable"]
    stdinEnabled: true
    property string pendingPayload: ""
    property bool watchdogStopped: false
    property double deadline: 0
    onStarted: {
      if (pendingPayload.length === 0) {
        signal(15)
        return
      }
      write(pendingPayload)
      pendingPayload = ""
    }
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var wasStopped = enableProc.watchdogStopped
        enableProc.watchdogStopped = false
        if (wasStopped) return
        root.handleWriteResult(text, "Keybinding re-enabled!")
      }
    }
  }

  Process {
    id: disableProc
    command: [Quickshell.env("HOME") + "/.config/omarchy/plugins/meviusisback.keybinds/backend/keybinds_manager.py", "disable"]
    stdinEnabled: true
    property string pendingPayload: ""
    property bool watchdogStopped: false
    property double deadline: 0
    onStarted: {
      if (pendingPayload.length === 0) {
        signal(15)
        return
      }
      write(pendingPayload)
      pendingPayload = ""
    }
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var wasStopped = disableProc.watchdogStopped
        disableProc.watchdogStopped = false
        if (wasStopped) return
        root.handleWriteResult(text, "Keybinding disabled!")
      }
    }
  }

  // --- First-run: menu entry setup ---
  Process {
    id: menuSetupCheckProc
    command: [Quickshell.env("HOME") + "/.config/omarchy/plugins/meviusisback.keybinds/backend/keybinds_manager.py", "menu-check"]
    property bool watchdogStopped: false
    property double deadline: 0
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var wasStopped = menuSetupCheckProc.watchdogStopped
        menuSetupCheckProc.watchdogStopped = false
        if (wasStopped) {
          root.menuCheckThenWrite = ""
          menuEntryChecked = true
          return
        }
        try {
          var parsed = JSON.parse(text)
          // success:false with exists:false means the file could not be read, not
          // that the entry is missing: do not offer to write into it.
          if (parsed.success === false) {
            // Not offering to write into a file it cannot read is right; staying
            // silent about why the plugin never appears in the launcher is not.
            root.menuCheckThenWrite = ""
            root.showToast("Could not read the Omarchy menu file, so the launcher entry was skipped: "
                           + (parsed.error || parsed.message || "unknown error"), true)
            menuEntryChecked = true
            return
          }
          root.menuStamp = parsed.stamp || null
          root.launcherEntryInstalled = parsed.exists
          // A queued install/remove re-checks right before writing, so it always
          // sends the stamp the file has NOW rather than the one from open().
          if (root.menuCheckThenWrite !== "") {
            var verb = root.menuCheckThenWrite
            root.menuCheckThenWrite = ""
            menuEntryChecked = true
            if (verb === "remove") {
              menuRemoveProc.running = false
              menuRemoveProc.running = true
              root.armWatchdog(menuRemoveProc, 15000)
            } else {
              menuSetupWriteProc.running = false
              menuSetupWriteProc.running = true
              root.armWatchdog(menuSetupWriteProc, 15000)
            }
            return
          }
          if (!parsed.exists) {
            menuSetupDialog.opened = true
          }
        } catch (e) {
          root.menuCheckThenWrite = ""
          console.warn("KeybindsPanel: Failed to parse menu-check json:", e)
        }
        menuEntryChecked = true
      }
    }
  }

  Process {
    id: menuSetupWriteProc
    command: [Quickshell.env("HOME") + "/.config/omarchy/plugins/meviusisback.keybinds/backend/keybinds_manager.py", "menu-install"]
    stdinEnabled: true
    property string pendingPayload: ""
    property bool watchdogStopped: false
    property double deadline: 0
    onStarted: {
      write(JSON.stringify({ expected_stamp: root.menuStamp }) + "\n")
      pendingPayload = ""
    }
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var wasStopped = menuSetupWriteProc.watchdogStopped
        menuSetupWriteProc.watchdogStopped = false
        if (wasStopped) {
          menuEntryChecked = true
          menuSetupDialog.opened = false
          return
        }
        try {
          var parsed = JSON.parse(text)
          if (parsed.stale === true) {
            root.menuStamp = parsed.stamp || null
            root.showToast(parsed.message || "The launcher menu changed on disk; try again.", true)
          } else if (parsed.success) {
            root.launcherEntryInstalled = true
            root.showToast(parsed.message || "Added Keybindings Manager to launcher!")
            refreshMenuProc.running = true
            root.armWatchdog(refreshMenuProc, 15000)
          } else {
            root.showToast(parsed.message || "Failed to add menu entry.", true)
          }
        } catch (e) {
          console.warn("KeybindsPanel: Failed to parse menu-install json:", e)
          root.showToast("Failed to add menu entry.", true)
        }
        menuEntryChecked = true
        menuSetupDialog.opened = false
      }
    }
  }

  Process {
    id: refreshMenuProc
    command: ["omarchy-menu", "refresh"]
    property bool watchdogStopped: false
    property double deadline: 0
  }

  Process {
    id: menuRemoveProc
    command: [Quickshell.env("HOME") + "/.config/omarchy/plugins/meviusisback.keybinds/backend/keybinds_manager.py", "menu-remove"]
    stdinEnabled: true
    property string pendingPayload: ""
    property bool watchdogStopped: false
    property double deadline: 0
    onStarted: {
      write(JSON.stringify({ expected_stamp: root.menuStamp }) + "\n")
      pendingPayload = ""
    }
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var wasStopped = menuRemoveProc.watchdogStopped
        menuRemoveProc.watchdogStopped = false
        if (wasStopped) return
        try {
          var parsed = JSON.parse(text)
          if (parsed.stale === true) {
            root.menuStamp = parsed.stamp || null
            root.showToast(parsed.message || "The launcher menu changed on disk; try again.", true)
          } else if (parsed.success) {
            root.launcherEntryInstalled = false
            root.showToast(parsed.message || "Removed from launcher.")
            refreshMenuProc.running = true
            root.armWatchdog(refreshMenuProc, 15000)
          } else {
            root.showToast(parsed.message || "Failed to remove menu entry.", true)
          }
        } catch (e) {
          console.warn("KeybindsPanel: Failed to parse menu-remove json:", e)
          root.showToast("Failed to remove menu entry.", true)
        }
      }
    }
  }

  // ONE independent watchdog for every QML worker. It never relies on a
  // Process signal: a collector that never finishes, a spawn that fails, and a
  // child that hangs all leave `running` or `loading` behind, and this timer
  // stops the worker, clears the latch and re-reads the file so the panel shows
  // what is actually on disk rather than an optimistic write.
  Timer {
    id: workerWatchdog
    interval: 15000
    repeat: false
    onTriggered: {
      var now = Date.now()
      var workers = [listProc, setProc, overrideProc, resetProc, enableProc, disableProc,
                     menuSetupCheckProc, menuSetupWriteProc, menuRemoveProc,
                     refreshMenuProc]
      var writers = [setProc, overrideProc, resetProc, enableProc, disableProc]
      var stoppedList = false
      var stoppedWriter = false
      var stoppedOther = false
      var stoppedRefresh = false
      var i
      for (i = 0; i < workers.length; i++) {
        var w = workers[i]
        // Only the worker whose OWN deadline passed is stopped: a shorter
        // budget belonging to another worker must not abort this one.
        if (w.running && w.deadline > 0 && now >= w.deadline) {
          // Latch EVERY stopped worker: each collector clears its own latch, so
          // the killed run's late answer cannot overwrite the timeout toast.
          w.watchdogStopped = true
          if (w === listProc) stoppedList = true
          else if (writers.indexOf(w) !== -1) stoppedWriter = true
          else if (w === refreshMenuProc) stoppedRefresh = true
          else stoppedOther = true
          w.deadline = 0
          w.running = false
        }
      }
      var anyRunning = false
      for (i = 0; i < workers.length; i++) {
        if (workers[i].running) anyRunning = true
      }
      if (stoppedList || stoppedWriter || stoppedOther || stoppedRefresh) {
        root.showToast(stoppedList ? "Loading bindings timed out"
                       : stoppedRefresh ? "The launcher menu refresh timed out"
                       : "The backend did not finish in time and was stopped", true)
        // A write may have landed before it was stopped, so re-read the file once.
        // A hung READ is not retried: a permanently broken backend would then
        // toast on every timeout.
        if (stoppedWriter) {
          root.loadData()
        } else if (!anyRunning) {
          root.loading = false
        }
      } else if (!anyRunning && root.loading) {
        // The worker never started (spawn failure) but left the latch armed.
        root.showToast("The backend did not answer in time", true)
        root.loading = false
      }
      root.scheduleWatchdog()
    }
  }

  // Main Window
  // Start hidden: keepLoaded mounts this panel at every shell startup, and
  // Quickshell windows default to visible. Only open() may reveal it
  // (same contract as first-party overlays' `visible: root.opened`).
  FloatingWindow {
    id: window
    visible: false
    title: "Keybindings"
    color: root.background
    implicitWidth: Style.space(1000)
    implicitHeight: Style.space(760)
    minimumSize: Qt.size(Style.space(700), Style.space(520))

    onVisibleChanged: {
      if (!visible) {
        // The dialog lives inside this window: close it with the panel so its
        // fields cannot stay focused and writable behind a hidden surface.
        if (editDialog.opened) editDialog.close()
        if (searchInput && searchInput.activeFocus) searchInput.focus = false
        if (!root.closingFromHost && root.shell && typeof root.shell.hide === "function") {
          root.shell.hide((root.manifest && root.manifest.id) || "meviusisback.keybinds")
        }
      }
    }

    FocusScope {
      id: mainContainer
      anchors.fill: parent
      focus: true

      Keys.onPressed: function(event) {
        if (!root.recordingSearch) return

        var isSuper = (event.modifiers & Qt.MetaModifier) !== 0 || event.key === Qt.Key_Meta || event.key === Qt.Key_Super_L || event.key === Qt.Key_Super_R
        var isCtrl = (event.modifiers & Qt.ControlModifier) !== 0 || event.key === Qt.Key_Control
        var isAlt = (event.modifiers & Qt.AltModifier) !== 0 || event.key === Qt.Key_Alt || event.key === Qt.Key_AltGr
        var isShift = (event.modifiers & Qt.ShiftModifier) !== 0 || event.key === Qt.Key_Shift

        // Escape cancels search recording (SUPER + ESCAPE is itself a bound
        // chord, so held modifiers count here too)
        if (event.key === Qt.Key_Escape && !isSuper && !isCtrl && !isAlt && !isShift
            && !root.findHoldSuper && !root.findHoldCtrl && !root.findHoldAlt && !root.findHoldShift) {
          root.recordingSearch = false
          root.clearFindHolds()
          event.accepted = true
          return
        }

        // Ignore modifier-only keypresses alone (but track them as held).
        // Held flags come from physical key identity only — event.modifiers bits
        // (e.g. AltGr's phantom ControlModifier) have no matching release to clear.
        if (event.key === Qt.Key_Control || event.key === Qt.Key_Shift || event.key === Qt.Key_Alt || event.key === Qt.Key_AltGr || event.key === Qt.Key_Meta || event.key === Qt.Key_Super_L || event.key === Qt.Key_Super_R) {
          root.findHoldCtrl = event.key === Qt.Key_Control
          root.findHoldShift = event.key === Qt.Key_Shift
          root.findHoldAlt = event.key === Qt.Key_Alt || event.key === Qt.Key_AltGr
          root.findHoldSuper = event.key === Qt.Key_Meta || event.key === Qt.Key_Super_L || event.key === Qt.Key_Super_R
          event.accepted = true
          return
        }

        var keyName = root.translateQtKey(event)
        if (keyName.length > 0) {
          // Union of event modifiers and physically-held ones: Hyprland strips
          // the modifier bits when it consumes an already-bound chord.
          var mods = []
          if (isSuper || root.findHoldSuper) mods.push("SUPER")
          if (isShift || root.findHoldShift) mods.push("SHIFT")
          if (isCtrl || root.findHoldCtrl) mods.push("CTRL")
          if (isAlt || root.findHoldAlt) mods.push("ALT")

          var chord = mods.length > 0 ? (mods.join(" + ") + " + " + keyName) : keyName
          root.searchQuery = chord
          searchInput.text = chord
          root.recordingSearch = false
          root.clearFindHolds()
          event.accepted = true
        }
      }

      Keys.onReleased: function(event) {
        if (!root.recordingSearch) return
        if (event.key === Qt.Key_Control) root.findHoldCtrl = false
        else if (event.key === Qt.Key_Shift) root.findHoldShift = false
        else if (event.key === Qt.Key_Alt || event.key === Qt.Key_AltGr) root.findHoldAlt = false
        else if (event.key === Qt.Key_Meta || event.key === Qt.Key_Super_L || event.key === Qt.Key_Super_R) root.findHoldSuper = false
      }

      // Focus lost mid-chord (e.g. Alt+Tab): releases go elsewhere, so drop
      // held state to keep a stale modifier out of the next captured chord.
      onActiveFocusChanged: {
        if (!activeFocus) root.clearFindHolds()
      }

      Keys.onEscapePressed: function(event) {
        if (menuSetupDialog.opened) {
          // ConfirmDialog has no key handling of its own; without this, Escape
          // hid the whole panel and left the prompt (and its scrim) armed.
          menuSetupDialog.handleKey(event)
        } else if (root.recordingSearch) {
          root.recordingSearch = false
          root.clearFindHolds()
        } else if (editDialog.opened) {
          // Not while a save is running: a late refusal would then have nowhere
          // to put the user's fields.
          if (!setProc.running) editDialog.close()
        } else {
          root.requestClose()
        }
        event.accepted = true
      }

      ColumnLayout {
        anchors.fill: parent
        anchors.margins: Style.space(22)
        spacing: Style.space(16)

        // 1. Top Header Bar with Clean Layout
        RowLayout {
          Layout.fillWidth: true
          spacing: Style.space(16)

          // App Icon & Title
          RowLayout {
            spacing: Style.space(12)

            // Clean white logo glyph without box
            Text {
              textFormat: Text.PlainText
              text: ""
              color: root.foreground
              font.family: Style.font.family
              font.pixelSize: Style.font.title + 8
            }

            ColumnLayout {
              spacing: 0

              Text {
                textFormat: Text.PlainText
                text: "Keybindings"
                color: root.foreground
                font.family: Style.font.family
                font.pixelSize: Style.font.title
                font.bold: true
              }

              Text {
                textFormat: Text.PlainText
                text: "Hyprland Shortcut Manager"
                color: Util.alpha(root.foreground, 0.55)
                font.family: Style.font.family
                font.pixelSize: Style.font.caption
              }
            }
          }

          // Search Bar (Expands flexibly to fill available width)
          Item {
            Layout.fillWidth: true
            Layout.preferredHeight: Style.space(38)

            SafeTextField {
              id: searchInput
              anchors.fill: parent
              placeholderText: root.recordingSearch
                ? "Listening... Press any shortcut combination (e.g. CTRL + O)"
                : "Search shortcuts, actions, commands..."
              text: root.searchQuery
              // TextEdit-based: Qt only checks the offer's advertised formats,
              // never its contents, so no clipboard change can pull the payload.
              // Stay read-only unless focused while the panel is actually open
              // and the field is visible, as defence in depth for normal input.
              readOnly: !activeFocus || !root.opened || !visible
              onTextChanged: root.searchQuery = text

              // Clear button
              Button {
                visible: root.searchQuery.length > 0
                anchors.right: parent.right
                anchors.rightMargin: Style.space(6)
                anchors.verticalCenter: parent.verticalCenter
                iconText: "✕"
                horizontalPadding: Style.space(6)
                verticalPadding: Style.space(2)
                onClicked: {
                  root.searchQuery = ""
                  searchInput.text = ""
                  root.recordingSearch = false
                  root.clearFindHolds()
                }
              }
            }
          }

          // Action Buttons on Right
          RowLayout {
            spacing: Style.space(8)

            Button {
              text: "Add Keybinding"
              iconText: "➕"
              accent: root.accent
              selected: true
              horizontalPadding: Style.space(14)
              onClicked: editDialog.openCreate(null)
            }

            Button {
              iconText: ""
              tooltipText: "Refresh Keybindings"
              horizontalPadding: Style.space(10)
              onClicked: root.loadData()
            }

            Button {
              iconText: ""
              tooltipText: "Edit bindings.lua in Editor"
              horizontalPadding: Style.space(10)
              onClicked: Quickshell.execDetached(["omarchy-launch-config-editor",
            (Quickshell.env("HOME") || "") + "/.config/hypr/bindings.lua"])
            }

            Button {
              text: root.launcherEntryInstalled ? "In Launcher" : "Add to Launcher"
              iconText: "🚀"
              tooltipText: root.launcherEntryInstalled
                ? "Remove Keybindings Manager from Omarchy launcher"
                : "Add Keybindings Manager to Omarchy launcher"
              horizontalPadding: Style.space(10)
              onClicked: {
                // Re-check first: the write then compares-and-swaps against the
                // file as it is now.
                root.menuCheckThenWrite = root.launcherEntryInstalled ? "remove" : "install"
                menuSetupCheckProc.running = false
                menuSetupCheckProc.running = true
                root.armWatchdog(menuSetupCheckProc, 15000)
              }
            }
          }
        }

        // 2. Navigation Tabs (All Active vs Modified vs Catalog vs Conflicts)
        RowLayout {
          Layout.fillWidth: true
          spacing: Style.space(12)

          ButtonGroup {
            id: tabGroup

            Button {
              text: "All Active (" + (root.modelData.total_active || 0) + ")"
              selected: root.currentTab === "active"
              horizontalPadding: Style.space(16)
              onClicked: root.currentTab = "active"
            }

            Button {
              text: "⭐ Modified & Custom (" + (root.modelData.total_modified || 0) + ")"
              selected: root.currentTab === "modified"
              accent: (root.modelData.total_modified > 0) ? root.warning : root.foreground
              horizontalPadding: Style.space(16)
              onClicked: root.currentTab = "modified"
            }

            Button {
              text: "Available Actions Catalog (" + ((root.modelData.catalog && root.modelData.catalog.length) || 0) + ")"
              selected: root.currentTab === "catalog"
              horizontalPadding: Style.space(16)
              onClicked: root.currentTab = "catalog"
            }

            Button {
              text: "⚠️ Conflicts (" + (root.modelData.total_conflicts || 0) + ")"
              selected: root.currentTab === "conflicts"
              accent: (root.modelData.total_conflicts > 0) ? root.urgent : root.foreground
              horizontalPadding: Style.space(16)
              onClicked: root.currentTab = "conflicts"
            }
          }

          Item { Layout.fillWidth: true }
        }

        // 3. Category Filter Chips & Record to Find on the Right
        RowLayout {
          visible: root.currentTab !== "conflicts"
          Layout.fillWidth: true
          spacing: Style.space(12)

          Flow {
            Layout.fillWidth: true
            spacing: Style.space(6)

            Repeater {
              model: root.categories

              BorderSurface {
                id: chip
                required property string modelData
                height: Style.space(26)
                width: chipLabel.implicitWidth + Style.space(20)
                radius: Style.cornerRadius
                readonly property bool isSelected: root.currentCategory === modelData

                color: isSelected
                  ? Util.alpha(root.accent, 0.22)
                  : (chipMouseArea.containsMouse ? Util.alpha(root.foreground, 0.08) : Util.alpha(root.foreground, 0.04))
                borderSpec: Border.flat(
                  isSelected ? root.accent : Util.alpha(root.foreground, 0.15),
                  1
                )

                MouseArea {
                  id: chipMouseArea
                  anchors.fill: parent
                  hoverEnabled: true
                  cursorShape: Qt.PointingHandCursor
                  onClicked: root.currentCategory = chip.modelData
                }

                Text {
                  textFormat: Text.PlainText
                  id: chipLabel
                  anchors.centerIn: parent
                  text: chip.modelData
                  color: chip.isSelected ? root.accent : root.foreground
                  font.family: Style.font.family
                  font.pixelSize: Style.font.caption
                  font.bold: chip.isSelected
                }
              }
            }
          }

          // Record to Find Shortcut Button pinned to the right hand side
          Button {
            id: recordSearchBtn
            text: root.recordingSearch ? "Listening..." : "Record to Find"
            iconText: root.recordingSearch ? "⏺" : ""
            accent: root.recordingSearch ? root.accent : root.foreground
            selected: root.recordingSearch
            horizontalPadding: Style.space(14)
            verticalPadding: Style.space(4)
            Layout.alignment: Qt.AlignVCenter | Qt.AlignRight
            tooltipText: "Press a key combination on your keyboard to instantly find its assigned action"
            onClicked: {
              if (root.recordingSearch) {
                root.recordingSearch = false
                root.clearFindHolds()
              } else {
                root.recordingSearch = true
                root.clearFindHolds()
                mainContainer.forceActiveFocus()
              }
            }
          }
        }

        PanelSeparator { Layout.fillWidth: true }

        // 4. Main Scrollable Content Area
        ScrollView {
          id: scrollArea
          Layout.fillWidth: true
          Layout.fillHeight: true
          clip: true
          ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

          WheelHandler {
            target: scrollArea.contentItem
            acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
            onWheel: function(event) {
              // `available` is false when hyprctl did not answer: applying 1.0 then
              // would present a default as if it had been read.
              var ms = root.modelData.mouse_settings || {}
              var factor = (ms.available !== false && ms.scroll_factor) ? ms.scroll_factor : 1.0

              var dy = event.angleDelta.y
              if (dy === 0) dy = event.pixelDelta.y

              // natural_scroll is applied by libinput before the event reaches the
              // client, so re-inverting here would double-flip the axis.
              var step = (dy / 120.0) * 100.0 * factor

              var flick = scrollArea.contentItem
              if (flick && flick.contentY !== undefined) {
                var newY = flick.contentY - step
                var maxY = Math.max(0, flick.contentHeight - flick.height)
                flick.contentY = Math.max(0, Math.min(maxY, newY))
                event.accepted = true
              }
            }
          }

          ColumnLayout {
            width: scrollArea.availableWidth
            spacing: Style.space(8)

            // =========================================================
            // --- TAB 1: ALL ACTIVE KEYBINDINGS (ALPHABETICAL) ---
            // =========================================================
            ColumnLayout {
              visible: root.currentTab === "active"
              Layout.fillWidth: true
              spacing: Style.space(8)

              Repeater {
                model: root.filteredActive

                BorderSurface {
                  id: activeRow
                  required property var modelData
                  // Non-colour cue: a theme can resolve accent and warning to the
                  // same colour (saule does), so custom and modified must still
                  // differ. "+" = user-added, "*" = changed, as in a diff/editor.
                  // Declared on the row, not on the pill: the pill's Text is a
                  // nested component, and QML only resolves an unqualified name
                  // against the reading object, the component root and ids, so a
                  // property of an enclosing item there is out of scope.
                  readonly property string cue: (modelData && modelData.is_conflict) ? ""
                    : (modelData && modelData.status === "custom" ? "+ "
                      : (modelData && modelData.status === "modified" ? "* " : ""))
                  Layout.fillWidth: true
                  Layout.preferredHeight: Style.space(64)
                  radius: Style.cornerRadius
                  color: activeRowMouse.containsMouse
                    ? Util.alpha(root.foreground, 0.06)
                    : Util.alpha(root.foreground, 0.02)
                  borderSpec: Border.flat(
                    (modelData && modelData.is_conflict)
                      ? root.urgent
                      : (activeRowMouse.containsMouse ? Util.alpha(root.foreground, 0.25) : Util.alpha(root.foreground, 0.1)),
                    (modelData && modelData.is_conflict) ? 1.5 : 1
                  )

                  MouseArea {
                    id: activeRowMouse
                    anchors.fill: parent
                    hoverEnabled: true
                  }

                  RowLayout {
                    anchors.fill: parent
                    anchors.leftMargin: Style.space(16)
                    anchors.rightMargin: Style.space(16)
                    spacing: Style.space(14)

                    // Status Badge Pill
                    BorderSurface {
                      Layout.preferredHeight: Style.space(22)
                      Layout.preferredWidth: statusText.implicitWidth + Style.space(14)
                      Layout.alignment: Qt.AlignVCenter
                      radius: Style.cornerRadius

                      readonly property string st: (activeRow.modelData && activeRow.modelData.status) || "default"
                      readonly property bool isConf: Boolean(activeRow.modelData && activeRow.modelData.is_conflict)

                      color: isConf
                        ? Util.alpha(root.urgent, 0.2)
                        : (st === "custom" ? Util.alpha(root.accent, 0.2)
                          : (st === "modified" ? Util.alpha(root.warning, 0.2)
                            : (st === "disabled" ? Util.alpha(root.foreground, 0.1) : Util.alpha(root.foreground, 0.05))))

                      borderSpec: Border.flat(
                        isConf
                          ? root.urgent
                          : (st === "custom" ? root.accent
                            : (st === "modified" ? root.warning
                              : (st === "disabled" ? Util.alpha(root.foreground, 0.3) : Util.alpha(root.foreground, 0.15)))),
                        1
                      )

                      Text {
                        textFormat: Text.PlainText
                        id: statusText
                        anchors.centerIn: parent
                        // The cue is a prefix, never a precondition: an empty cue
                        // must still leave the state word on the pill.
                        text: (activeRow.modelData && activeRow.modelData.is_conflict)
                          ? "⚠️ CONFLICT"
                          : ((activeRow.cue || "") + (activeRow.modelData && activeRow.modelData.status ? activeRow.modelData.status.toUpperCase() : "DEFAULT"))
                        color: (activeRow.modelData && activeRow.modelData.is_conflict)
                          ? root.urgent
                          : (activeRow.modelData && activeRow.modelData.status === "custom" ? root.accent
                            : (activeRow.modelData && activeRow.modelData.status === "modified" ? root.warning
                              : (activeRow.modelData && activeRow.modelData.status === "disabled" ? Util.alpha(root.foreground, 0.4) : root.foreground)))
                        font.family: Style.font.family
                        font.pixelSize: Style.font.caption - 2
                        font.bold: true
                      }
                    }

                    // Action Info (Description, Command, Category)
                    ColumnLayout {
                      Layout.fillWidth: true
                      Layout.alignment: Qt.AlignVCenter
                      spacing: Style.space(2)

                      RowLayout {
                        spacing: Style.space(8)

                        Text {
                          text: (activeRow.modelData && activeRow.modelData.description) || "Action"
                          textFormat: Text.PlainText
                          color: (activeRow.modelData && activeRow.modelData.status === "disabled")
                            ? Util.alpha(root.foreground, 0.4)
                            : root.foreground
                          font.family: Style.font.family
                          font.pixelSize: Style.font.body
                          font.bold: true
                          font.strikeout: (activeRow.modelData && activeRow.modelData.status === "disabled")
                        }

                        // Category chip
                        BorderSurface {
                          Layout.preferredHeight: Style.space(16)
                          Layout.preferredWidth: catLabel.implicitWidth + Style.space(8)
                          radius: 3
                          color: Util.alpha(root.foreground, 0.05)
                          borderSpec: Border.flat(Util.alpha(root.foreground, 0.1), 1)

                          Text {
                            id: catLabel
                            anchors.centerIn: parent
                            text: (activeRow.modelData && activeRow.modelData.category) || "General"
                            textFormat: Text.PlainText
                            color: Util.alpha(root.foreground, 0.5)
                            font.family: Style.font.family
                            font.pixelSize: Style.font.caption - 3
                          }
                        }
                      }

                      Text {
                        Layout.fillWidth: true
                        text: (activeRow.modelData && (activeRow.modelData.command || activeRow.modelData.action)) || ""
                        textFormat: Text.PlainText
                        color: Util.alpha(root.foreground, 0.5)
                        font.family: Style.font.family
                        font.pixelSize: Style.font.caption
                        elide: Text.ElideRight
                      }
                    }

                    // Why the controls are hidden/missing, on the row itself: the
                    // tooltip used to hang off the Enable button, which is hidden in
                    // every state that sets a reason.
                    Text {
                      visible: Boolean(activeRow.modelData && activeRow.modelData.blocked_reason)
                      text: "ⓘ"
                      textFormat: Text.PlainText
                      color: root.urgent
                      font.family: Style.font.family
                      font.pixelSize: Style.font.caption
                      Layout.alignment: Qt.AlignVCenter
                      MouseArea {
                        anchors.fill: parent
                        hoverEnabled: true
                        acceptedButtons: Qt.NoButton
                        onEntered: root.showToast(activeRow.modelData.blocked_reason, true)
                      }
                    }

                    // Key Badge
                    KeyBadge {
                      Layout.alignment: Qt.AlignVCenter
                      keyText: (activeRow.modelData && activeRow.modelData.key) || ""
                      highlighted: Boolean(activeRow.modelData && activeRow.modelData.is_conflict)
                      accent: (activeRow.modelData && activeRow.modelData.is_conflict) ? root.urgent : root.accent
                    }

                    // Action Buttons
                    RowLayout {
                      Layout.alignment: Qt.AlignVCenter
                      spacing: Style.space(6)

                      // Edit
                      Button {
                        iconText: "✏️"
                        visible: root.fileReadable
                        tooltipText: "Modify Keybinding"
                        horizontalPadding: Style.space(8)
                        verticalPadding: Style.space(4)
                        onClicked: editDialog.openEdit(activeRow.modelData)
                      }

                      // Enable (if disabled)
                      Button {
                        visible: Boolean(activeRow.modelData && activeRow.modelData.can_enable)
                        text: "Enable"
                        iconText: "✓"
                        accent: root.accent
                        tooltipText: Boolean(activeRow.modelData && activeRow.modelData.blocked_reason)
                                     ? root.reasonText(activeRow.modelData.blocked_reason) : "Re-enable Keybinding"
                        horizontalPadding: Style.space(8)
                        verticalPadding: Style.space(4)
                        onClicked: root.enableKeybinding(activeRow.modelData.key)
                      }

                      // Reset (if modified)
                      Button {
                        visible: Boolean(activeRow.modelData && activeRow.modelData.can_reset)
                        iconText: "↺"
                        tooltipText: Boolean(activeRow.modelData && activeRow.modelData.blocked_reason)
                                     ? root.reasonText(activeRow.modelData.blocked_reason)
                                     : "Reset to Default (" + root.plainText(activeRow.modelData && activeRow.modelData.default_key) + ")"
                        horizontalPadding: Style.space(8)
                        verticalPadding: Style.space(4)
                        onClicked: root.resetKeybinding(activeRow.modelData.key, activeRow.modelData.default_key,
                                            (activeRow.modelData.description_raw !== undefined)
                                        ? activeRow.modelData.description_raw
                                        : activeRow.modelData.description, activeRow.modelData.action)
                      }

                      // Disable / Delete
                      Button {
                        visible: Boolean(activeRow.modelData
                                          && (activeRow.modelData.can_delete
                                              || activeRow.modelData.can_disable))
                        iconText: Boolean(activeRow.modelData && activeRow.modelData.can_delete) ? "🗑️" : "⊘"
                        tooltipText: Boolean(activeRow.modelData && activeRow.modelData.blocked_reason)
                                     ? root.reasonText(activeRow.modelData.blocked_reason)
                                     : (Boolean(activeRow.modelData && activeRow.modelData.can_delete)
                                        ? "Delete custom binding" : "Disable binding")
                        horizontalPadding: Style.space(8)
                        verticalPadding: Style.space(4)
                        onClicked: {
                          if (activeRow.modelData.can_delete) {
                            root.resetKeybinding(activeRow.modelData.key, "",
                              (activeRow.modelData.description_raw !== undefined)
                                        ? activeRow.modelData.description_raw
                                        : activeRow.modelData.description, activeRow.modelData.action)
                          } else {
                            root.disableKeybinding(activeRow.modelData.key,
                                 (activeRow.modelData.description_raw !== undefined)
                                        ? activeRow.modelData.description_raw
                                        : activeRow.modelData.description, activeRow.modelData.action)
                          }
                        }
                      }
                    }
                  }
                }
              }

              // Empty state for active list
              BorderSurface {
                visible: root.filteredActive.length === 0
                Layout.fillWidth: true
                Layout.preferredHeight: Style.space(170)
                radius: Style.cornerRadius
                color: Util.alpha(root.foreground, 0.02)
                borderSpec: Border.flat(Util.alpha(root.foreground, 0.1), 1)

                ColumnLayout {
                  anchors.centerIn: parent
                  spacing: Style.space(10)

                  Text {
                    text: root.searchQuery.length > 0
                      ? ("No keybinding found for \"" + root.searchQuery + "\"")
                      : "No keybindings match your filter."
                    // Omarchy creates its workspace, group and bar-panel shortcuts
                    // inside Lua loops, which a static reader cannot see: saying so
                    // here stops "my workspace keys are missing" being read as a bug.
                    wrapMode: Text.WordWrap
                    textFormat: Text.PlainText
                    color: root.foreground
                    font.family: Style.font.family
                    font.pixelSize: Style.font.body
                    font.bold: true
                    Layout.alignment: Qt.AlignHCenter
                  }

                  Text {
                    textFormat: Text.PlainText
                    visible: root.searchQuery.length > 0
                    text: "Shortcuts Omarchy builds in a loop (workspaces, groups, "
                          + "bar panels) are not listed; they live in its own files."
                    color: Util.alpha(root.foreground, 0.6)
                    font.family: Style.font.family
                    font.pixelSize: Style.font.caption
                    Layout.alignment: Qt.AlignHCenter
                  }

                  Button {
                    visible: root.searchQuery.length > 0
                    text: "Create Keybinding with " + root.searchQuery
                    iconText: "➕"
                    accent: root.accent
                    selected: true
                    Layout.alignment: Qt.AlignHCenter
                    horizontalPadding: Style.space(18)
                    verticalPadding: Style.space(6)
                    onClicked: {
                      editDialog.openCreate({ default_key: root.searchQuery })
                    }
                  }
                }
              }
            }

            // =========================================================
            // --- TAB 2: MODIFIED & CUSTOM KEYBINDINGS ---
            // =========================================================
            ColumnLayout {
              visible: root.currentTab === "modified"
              Layout.fillWidth: true
              spacing: Style.space(8)

              Repeater {
                model: root.filteredModified

                BorderSurface {
                  id: modRow
                  required property var modelData
                  // Same non-colour cue as the Active tab: "+" custom, "*" modified.
                  // Declared on the row so the pill's Text, a nested component, can
                  // read it as modRow.cue (see the note on activeRow.cue).
                  readonly property string cue: (modelData && modelData.status === "custom") ? "+ "
                    : (modelData && modelData.status === "modified" ? "* " : "")
                  Layout.fillWidth: true
                  Layout.preferredHeight: Style.space(64)
                  radius: Style.cornerRadius
                  color: modRowMouse.containsMouse
                    ? Util.alpha(root.foreground, 0.06)
                    : Util.alpha(root.foreground, 0.02)
                  borderSpec: Border.flat(
                    modRowMouse.containsMouse ? Util.alpha(root.foreground, 0.25) : Util.alpha(root.foreground, 0.1),
                    1
                  )

                  MouseArea {
                    id: modRowMouse
                    anchors.fill: parent
                    hoverEnabled: true
                  }

                  RowLayout {
                    anchors.fill: parent
                    anchors.leftMargin: Style.space(16)
                    anchors.rightMargin: Style.space(16)
                    spacing: Style.space(14)

                    // Status Badge Pill
                    BorderSurface {
                      Layout.preferredHeight: Style.space(22)
                      Layout.preferredWidth: modStatusText.implicitWidth + Style.space(14)
                      Layout.alignment: Qt.AlignVCenter
                      radius: Style.cornerRadius

                      readonly property string st: (modRow.modelData && modRow.modelData.status) || "modified"
                      color: (st === "custom") ? Util.alpha(root.accent, 0.2)
                             : (st === "disabled") ? Util.alpha(root.muted, 0.2)
                             : Util.alpha(root.warning, 0.2)
                      borderSpec: Border.flat((st === "custom") ? root.accent
                                             : (st === "disabled") ? root.muted : root.warning, 1)

                      Text {
                        textFormat: Text.PlainText
                        id: modStatusText
                        anchors.centerIn: parent
                        // Prefix, not precondition: without a cue the state word
                        // still has to render (a blank pill hides the state).
                        text: (modRow.cue || "") + (modRow.modelData && modRow.modelData.status ? modRow.modelData.status.toUpperCase() : "MODIFIED")
                        color: (modRow.modelData && modRow.modelData.status === "custom" ? root.accent
                               : (modRow.modelData && modRow.modelData.status === "disabled") ? root.muted
                               : root.warning)
                        font.family: Style.font.family
                        font.pixelSize: Style.font.caption - 2
                        font.bold: true
                      }
                    }

                    // Action Info
                    ColumnLayout {
                      Layout.fillWidth: true
                      Layout.alignment: Qt.AlignVCenter
                      spacing: Style.space(2)

                      RowLayout {
                        spacing: Style.space(8)

                        Text {
                          text: (modRow.modelData && modRow.modelData.description) || "Action"
                          textFormat: Text.PlainText
                          color: root.foreground
                          font.family: Style.font.family
                          font.pixelSize: Style.font.body
                          font.bold: true
                        }

                        // Same reason marker as the list above: this tab also lists
                        // rows whose controls are all hidden.
                        Text {
                          visible: Boolean(modRow.modelData && modRow.modelData.blocked_reason)
                          text: "ⓘ"
                          textFormat: Text.PlainText
                          color: root.urgent
                          font.family: Style.font.family
                          font.pixelSize: Style.font.caption
                          Layout.alignment: Qt.AlignVCenter
                          MouseArea {
                            anchors.fill: parent
                            hoverEnabled: true
                            acceptedButtons: Qt.NoButton
                            onEntered: root.showToast(modRow.modelData.blocked_reason, true)
                          }
                        }

                        BorderSurface {
                          Layout.preferredHeight: Style.space(16)
                          Layout.preferredWidth: modCatLabel.implicitWidth + Style.space(8)
                          radius: 3
                          color: Util.alpha(root.foreground, 0.05)
                          borderSpec: Border.flat(Util.alpha(root.foreground, 0.1), 1)

                          Text {
                            id: modCatLabel
                            anchors.centerIn: parent
                            text: (modRow.modelData && modRow.modelData.category) || "Custom"
                            textFormat: Text.PlainText
                            color: Util.alpha(root.foreground, 0.5)
                            font.family: Style.font.family
                            font.pixelSize: Style.font.caption - 3
                          }
                        }
                      }

                      Text {
                        Layout.fillWidth: true
                        text: (modRow.modelData && (modRow.modelData.command || modRow.modelData.action)) || ""
                        textFormat: Text.PlainText
                        color: Util.alpha(root.foreground, 0.5)
                        font.family: Style.font.family
                        font.pixelSize: Style.font.caption
                        elide: Text.ElideRight
                      }
                    }

                    // Key Badge
                    KeyBadge {
                      Layout.alignment: Qt.AlignVCenter
                      keyText: (modRow.modelData && modRow.modelData.key) || ""
                    }

                    // Action Buttons
                    RowLayout {
                      Layout.alignment: Qt.AlignVCenter
                      spacing: Style.space(6)

                      Button {
                        iconText: "✏️"
                        visible: root.fileReadable
                        tooltipText: "Modify Keybinding"
                        horizontalPadding: Style.space(8)
                        verticalPadding: Style.space(4)
                        onClicked: editDialog.openEdit(modRow.modelData)
                      }

                      Button {
                        visible: Boolean(modRow.modelData && modRow.modelData.can_enable)
                        text: "Enable"
                        iconText: "✓"
                        accent: root.accent
                        tooltipText: Boolean(modRow.modelData && modRow.modelData.blocked_reason)
                                     ? root.reasonText(modRow.modelData.blocked_reason) : "Re-enable Keybinding"
                        horizontalPadding: Style.space(8)
                        verticalPadding: Style.space(4)
                        onClicked: root.enableKeybinding(modRow.modelData.key)
                      }

                      Button {
                        visible: Boolean(modRow.modelData && modRow.modelData.can_reset)
                        iconText: "↺"
                        tooltipText: Boolean(modRow.modelData && modRow.modelData.blocked_reason)
                                     ? root.reasonText(modRow.modelData.blocked_reason)
                                     : "Reset to Default (" + root.plainText(modRow.modelData && modRow.modelData.default_key) + ")"
                        horizontalPadding: Style.space(8)
                        verticalPadding: Style.space(4)
                        onClicked: root.resetKeybinding(modRow.modelData.key, modRow.modelData.default_key,
                                            (modRow.modelData.description_raw !== undefined)
                                        ? modRow.modelData.description_raw
                                        : modRow.modelData.description, modRow.modelData.action)
                      }

                      Button {
                        visible: Boolean(modRow.modelData && modRow.modelData.can_delete)
                        iconText: "🗑️"
                        tooltipText: Boolean(modRow.modelData && modRow.modelData.blocked_reason)
                                     ? root.reasonText(modRow.modelData.blocked_reason)
                                     : "Delete custom binding"
                        horizontalPadding: Style.space(8)
                        verticalPadding: Style.space(4)
                        onClicked: root.resetKeybinding(modRow.modelData.key, "",
                              (modRow.modelData.description_raw !== undefined)
                                        ? modRow.modelData.description_raw
                                        : modRow.modelData.description, modRow.modelData.action)
                      }
                    }
                  }
                }
              }

              // Empty state for modified tab
              Text {
                textFormat: Text.PlainText
                visible: root.filteredModified.length === 0
                text: "No modified or custom keybindings match this filter."
                color: Util.alpha(root.foreground, 0.5)
                font.family: Style.font.family
                font.pixelSize: Style.font.body
                Layout.alignment: Qt.AlignHCenter
                Layout.topMargin: Style.space(40)
              }
            }

            // =========================================================
            // --- TAB 3: AVAILABLE CATALOG ---
            // =========================================================
            ColumnLayout {
              visible: root.currentTab === "catalog"
              Layout.fillWidth: true
              spacing: Style.space(8)

              Repeater {
                model: root.filteredCatalog

                BorderSurface {
                  id: catalogRow
                  required property var modelData
                  Layout.fillWidth: true
                  Layout.preferredHeight: Style.space(60)
                  radius: Style.cornerRadius
                  color: catalogRowMouse.containsMouse
                    ? Util.alpha(root.foreground, 0.06)
                    : Util.alpha(root.foreground, 0.02)
                  borderSpec: Border.flat(
                    catalogRowMouse.containsMouse ? Util.alpha(root.foreground, 0.25) : Util.alpha(root.foreground, 0.1),
                    1
                  )

                  MouseArea {
                    id: catalogRowMouse
                    anchors.fill: parent
                    hoverEnabled: true
                  }

                  RowLayout {
                    anchors.fill: parent
                    anchors.leftMargin: Style.space(16)
                    anchors.rightMargin: Style.space(16)
                    spacing: Style.space(14)

                    // Category tag
                    BorderSurface {
                      Layout.preferredHeight: Style.space(22)
                      Layout.preferredWidth: catPill.implicitWidth + Style.space(14)
                      Layout.alignment: Qt.AlignVCenter
                      radius: Style.cornerRadius
                      color: Util.alpha(root.accent, 0.1)
                      borderSpec: Border.flat(Util.alpha(root.accent, 0.3), 1)

                      Text {
                        id: catPill
                        anchors.centerIn: parent
                        text: catalogRow.modelData.category
                        textFormat: Text.PlainText
                        color: root.accent
                        font.family: Style.font.family
                        font.pixelSize: Style.font.caption - 2
                        font.bold: true
                      }
                    }

                    // Action Info
                    ColumnLayout {
                      Layout.fillWidth: true
                      Layout.alignment: Qt.AlignVCenter
                      spacing: Style.space(2)

                      Text {
                        text: catalogRow.modelData.name
                        textFormat: Text.PlainText
                        color: root.foreground
                        font.family: Style.font.family
                        font.pixelSize: Style.font.body
                        font.bold: true
                      }

                      Text {
                        Layout.fillWidth: true
                        text: catalogRow.modelData.description
                        textFormat: Text.PlainText
                        color: Util.alpha(root.foreground, 0.5)
                        font.family: Style.font.family
                        font.pixelSize: Style.font.caption
                        elide: Text.ElideRight
                      }
                    }

                    // Current Key or Suggested Key
                    RowLayout {
                      Layout.alignment: Qt.AlignVCenter
                      spacing: Style.space(8)

                      Text {
                        textFormat: Text.PlainText
                        visible: !catalogRow.modelData.is_bound && catalogRow.modelData.default_key
                        text: "Suggested:"
                        color: Util.alpha(root.foreground, 0.4)
                        font.family: Style.font.family
                        font.pixelSize: Style.font.caption
                      }

                      KeyBadge {
                        keyText: catalogRow.modelData.current_key || catalogRow.modelData.default_key || ""
                        highlighted: catalogRow.modelData.is_bound
                      }
                    }

                    // "+ Bind" Button
                    Button {
                      Layout.alignment: Qt.AlignVCenter
                      text: catalogRow.modelData.is_bound ? "Rebind" : "+ Bind"
                      accent: root.accent
                      selected: !catalogRow.modelData.is_bound
                      horizontalPadding: Style.space(12)
                      verticalPadding: Style.space(4)
                      onClicked: editDialog.openCreate(catalogRow.modelData)
                    }
                  }
                }
              }

              // Empty state for catalog
              Text {
                textFormat: Text.PlainText
                visible: root.filteredCatalog.length === 0
                text: "No catalog actions match your search."
                color: Util.alpha(root.foreground, 0.4)
                font.family: Style.font.family
                font.pixelSize: Style.font.body
                Layout.alignment: Qt.AlignHCenter
                Layout.topMargin: Style.space(40)
              }
            }

            // =========================================================
            // --- TAB 4: CONFLICTS VIEW (POLISHED CARDS) ---
            // =========================================================
            ColumnLayout {
              visible: root.currentTab === "conflicts"
              Layout.fillWidth: true
              spacing: Style.space(12)

              Repeater {
                model: root.filteredConflicts

                BorderSurface {
                  id: conflictCard
                  required property var modelData
                  Layout.fillWidth: true
                  radius: Style.cornerRadius
                  color: Util.alpha(root.urgent, 0.06)
                  borderSpec: Border.flat(root.urgent, 1.5)
                  padding: Style.space(18)

                  ColumnLayout {
                    width: parent.width
                    spacing: Style.space(14)

                    // Header of Conflict Card
                    RowLayout {
                      Layout.fillWidth: true
                      spacing: Style.space(12)

                      KeyBadge {
                        keyText: conflictCard.modelData.key
                        highlighted: true
                        accent: root.urgent
                        fontSize: Style.font.body
                      }

                      BorderSurface {
                        Layout.preferredHeight: Style.space(22)
                        Layout.preferredWidth: confBadgeTxt.implicitWidth + Style.space(14)
                        radius: Style.cornerRadius
                        color: Util.alpha(root.urgent, 0.25)
                        borderSpec: Border.flat(root.urgent, 1)

                        Text {
                          textFormat: Text.PlainText
                          id: confBadgeTxt
                          anchors.centerIn: parent
                          text: (conflictCard.modelData.bindings ? conflictCard.modelData.bindings.length : 2) + " ACTIONS COLLIDING"
                          color: root.urgent
                          font.family: Style.font.family
                          font.pixelSize: Style.font.caption - 2
                          font.bold: true
                        }
                      }

                      Item { Layout.fillWidth: true }
                    }

                    Text {
                      textFormat: Text.PlainText
                      text: "The following actions are bound to this same shortcut. Click Rebind on one of them to resolve:"
                      color: Util.alpha(root.foreground, 0.8)
                      font.family: Style.font.family
                      font.pixelSize: Style.font.caption
                    }

                    PanelSeparator { Layout.fillWidth: true }

                    // Conflicting items list inside card
                    ColumnLayout {
                      Layout.fillWidth: true
                      spacing: Style.space(8)

                      Repeater {
                        model: conflictCard.modelData.bindings

                        BorderSurface {
                          id: confSubRow
                          required property var modelData
                          Layout.fillWidth: true
                          Layout.preferredHeight: Style.space(48)
                          radius: Style.cornerRadius
                          color: Util.alpha(root.foreground, 0.04)
                          borderSpec: Border.flat(Util.alpha(root.foreground, 0.12), 1)

                          RowLayout {
                            anchors.fill: parent
                            anchors.leftMargin: Style.space(14)
                            anchors.rightMargin: Style.space(14)
                            spacing: Style.space(12)

                            Text {
                              text: confSubRow.modelData.description || "Action"
                              textFormat: Text.PlainText
                              color: root.foreground
                              font.family: Style.font.family
                              font.pixelSize: Style.font.body
                              font.bold: true
                              Layout.preferredWidth: Style.space(260)
                            }

                            Text {
                              text: confSubRow.modelData.action || ""
                              textFormat: Text.PlainText
                              color: Util.alpha(root.foreground, 0.5)
                              font.family: Style.font.family
                              font.pixelSize: Style.font.caption
                              elide: Text.ElideRight
                              Layout.fillWidth: true
                            }

                            Button {
                              text: "Rebind"
                              iconText: "✏️"
                              accent: root.accent
                              selected: true
                              horizontalPadding: Style.space(12)
                              verticalPadding: Style.space(4)
                              onClicked: {
                                // Hand over the WHOLE model row: without `command`
                                // and `description_raw` the dialog opened with an
                                // empty command field, and a nil-description row was
                                // appended a second time instead of replaced.
                                editDialog.openEdit(confSubRow.modelData)
                              }
                            }
                          }
                        }
                      }
                    }
                  }
                }
              }

              // Clean empty state when no conflicts
              BorderSurface {
                visible: root.filteredConflicts.length === 0
                Layout.fillWidth: true
                Layout.preferredHeight: Style.space(100)
                radius: Style.cornerRadius
                color: Util.alpha(root.accent, 0.08)
                borderSpec: Border.flat(root.accent, 1)

                RowLayout {
                  anchors.centerIn: parent
                  spacing: Style.space(14)

                  Text {
                    textFormat: Text.PlainText
                    text: "🎉"
                    font.pixelSize: Style.font.title + 8
                  }

                  ColumnLayout {
                    spacing: Style.space(2)

                    Text {
                      textFormat: Text.PlainText
                      text: "No Keybinding Conflicts Detected"
                      color: root.accent
                      font.family: Style.font.family
                      font.pixelSize: Style.font.title
                      font.bold: true
                    }

                    Text {
                      textFormat: Text.PlainText
                      text: "All active Hyprland shortcuts are cleanly mapped with zero collisions."
                      color: Util.alpha(root.foreground, 0.7)
                      font.family: Style.font.family
                      font.pixelSize: Style.font.caption
                    }
                  }
                }
              }
            }
          }
        }
      }

      // First-run: Add to Omarchy launcher
      ConfirmDialog {
        id: menuSetupDialog
        anchors.fill: parent
        message: "Add \"Keybindings Manager\" to your Omarchy launcher?\n\nYou'll find it under Setup \u203A Keybindings."
        confirmText: "Add"
        cancelText: "Not now"
        onConfirmed: {
          // Re-check just before writing so the install carries the file's
          // current stamp, not the one from when the panel opened.
          root.menuCheckThenWrite = "install"
          menuSetupDialog.opened = false
          menuSetupCheckProc.running = false
          menuSetupCheckProc.running = true
          root.armWatchdog(menuSetupCheckProc, 15000)
        }
        onCanceled: {
          menuEntryChecked = true
          // ConfirmDialog only emits canceled(); it never clears `opened`, so
          // leaving it set kept a full-panel scrim up for the whole session.
          menuSetupDialog.opened = false
        }
      }

      // Add / Edit Modal Dialog
      EditKeybindDialog {
        id: editDialog
        anchors.fill: parent
        allBindings: root.modelData.active
        catalog: root.modelData.catalog
        apps: (root.modelData && root.modelData.apps) || []
        onSaved: function(key, desc, cmd, act, oldK, overrideConf, oldT, oldC, oldDsp) {
          root.saveKeybinding(key, desc, cmd, act, oldK, overrideConf, oldT, oldC, oldDsp)
        }
      }

      // Save-time collision: the backend re-checked the chord and found a
      // binding the dialog did not know about. Consent is sent from this
      // confirm button only; cancelling leaves the binding untouched.
      ConfirmDialog {
        id: overrideConflictDialog
        anchors.fill: parent
        z: 110
        message: ""
        confirmText: "Override"
        cancelText: "Keep editing"
        onConfirmed: {
          overrideConflictDialog.opened = false
          root.resendWithConsent()
        }
        onCanceled: {
          overrideConflictDialog.opened = false
          root.pendingOccupied = null
          // The question was declined: its payload must not be replayed by a
          // later, unrelated stale answer.
          root.pendingWritePayload = ""
          root.pendingWriteStamp = null
          root.staleRebaseTried = false
        }
      }

      // Toast Feedback Banner — an overlay, drawn above the dialogs: inside the
      // layout it sat under the edit dialog's scrim and a refusal never reached
      // the user.
      BorderSurface {
        id: toastCard
        visible: root.toastVisible
        anchors.horizontalCenter: parent.horizontalCenter
        anchors.top: parent.top
        anchors.topMargin: Style.space(14)
        width: Math.min(parent.width - Style.space(44), toastRow.implicitWidth + Style.space(32))
        // Refusals carry their remedy ("split it into its own line first"): a fixed
        // 38px single line elided exactly that part away.
        height: Math.max(Style.space(38), toastRow.implicitHeight + Style.space(16))
        z: 100
        radius: Style.cornerRadius
        color: Util.alpha(root.toastIsError ? root.urgent : root.accent, 0.2)
        borderSpec: Border.flat(root.toastIsError ? root.urgent : root.accent, 1)

        RowLayout {
          id: toastRow
          anchors.centerIn: parent
          // Bound to the card so a long refusal really wraps instead of spilling
          // past the clamped width and being cut at the window edge.
          width: toastCard.width - Style.space(32)
          spacing: Style.space(10)

          Text {
            textFormat: Text.PlainText
            text: root.toastIsError ? "✕" : "✓"
            color: root.toastIsError ? root.urgent : root.accent
            font.family: Style.font.family
            font.pixelSize: Style.font.body
            font.bold: true
          }

          Text {
            textFormat: Text.PlainText
            text: root.toastMessage
            color: root.foreground
            font.family: Style.font.family
            font.pixelSize: Style.font.body
            font.bold: true
            wrapMode: Text.Wrap
            Layout.fillWidth: true
          }
        }
      }
    }
  }
}
