import QtQuick
import QtQuick.Controls

// Single-line text entry that never asks the clipboard for its CONTENTS just
// to decide whether Paste is available.
//
// Qt's TextField is a QQuickTextInput. On affected Qt builds (QTBUG-149610,
// fixed upstream by bcbfae67) QQuickTextInput::canPaste() and its clipboard
// dataChanged handler end in mimeData->text(): a synchronous request for the
// whole offer. On Wayland a compositor can deliver a slow or oversized offer
// at any moment, so merely making a focused, visible field writable is enough
// to stall the shell - before the user pasted anything. Keeping readOnly true
// cannot fix that: the flip to writable is the trigger itself.
//
// TextArea is a QQuickTextEdit/QQuickTextControl control whose canPaste() only
// checks MIME formats (hasText()/hasFormat()) and never retrieves the payload.
// The offer body is read only by an explicit paste, which is a real user
// action. No Qt version and no clipboard owner can turn this control into a
// synchronous clipboard read. The focus/visibility gating stays as defence in
// depth for ordinary input, not as the clipboard defence.
TextArea {
  id: field

  wrapMode: TextArea.NoWrap
  verticalAlignment: TextArea.AlignVCenter
  selectByMouse: true

  // TextField is single-line; a bare TextArea would accept Return as a newline.
  Keys.onReturnPressed: function(event) { event.accepted = true }
  Keys.onEnterPressed: function(event) { event.accepted = true }

  // Keep the visible field box the styled TextField had. In the Basic style
  // (the shell default) TextArea's own background is high-contrast only, so
  // supply the same filled/bordered rectangle TextField used.
  background: Rectangle {
    implicitWidth: 200
    implicitHeight: 40
    border.width: field.activeFocus ? 2 : 1
    color: field.palette.base
    // Match the TextField this replaces, including its high-contrast border:
    // Basic style uses the text color there so the field stays distinguishable
    // when Qt.styleHints asks for high contrast.
    border.color: field.activeFocus ? field.palette.highlight
      : (Qt.styleHints.accessibility.contrastPreference === Qt.HighContrast
         ? (field.enabled ? field.palette.text : field.palette.mid)
         : field.palette.mid)
  }
}
