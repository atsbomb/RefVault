# RefVault - local-first visual reference manager
# Copyright (C) 2026 Atsushi Kojima <atsbomb@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""
Tag entry with live autocomplete, used by the batch-tag dialogs (the T-key
shortcut and the grid's right-click "Add Tags…" menu entry).

Typing a tag by hand -- especially a deep namespaced one like
"Human:Weapon:Sword" -- is slow and typo-prone, and a typo silently creates
a brand-new near-duplicate tag rather than reusing the existing one. This
module shows a small suggestion list, filtered as the user types, so they
can just pick the tag they meant instead. Matching is substring-based
(anywhere in the tag name, not just a prefix) so typing "sword" still finds
"Human:Weapon:Sword" -- see _match_tags() below for the exact ranking.

The line edit accepts several space-separated tokens at once (e.g.
"anatomy:hands style:3d -old:tag"), so suggestions apply to whichever
token the cursor is currently inside, not the whole field.
"""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QLabel, QLineEdit, QListWidget, QVBoxLayout,
    QWidget,
)

# How many suggestions to show at once. The list is meant to be a quick
# glance-and-pick, not a full index -- capped so it never grows into an
# unwieldy dropdown even in a vault with thousands of tags.
MAX_SUGGESTIONS = 12


def _match_tags(query: str, all_tags: list[str]) -> list[str]:
    """Ranks every tag that matches `query` anywhere (case-insensitive),
    best match first:

      0. exact match (e.g. query "sword" == tag "sword")
      1. tag starts with the query (e.g. "sword" -> "sword:rusty")
      2. some ":"-separated segment of the tag starts with the query
         (e.g. "sword" -> "Human:Weapon:Sword")
      3. query appears anywhere else in the tag (e.g. "wor" -> "Sword")

    Ties within a rank are broken alphabetically. Non-matches are dropped
    entirely rather than ranked last, so the list only ever shows tags
    actually relevant to what's been typed so far.
    """
    query_low = query.lower()
    scored: list[tuple[int, str]] = []
    for tag in all_tags:
        tag_low = tag.lower()
        if tag_low == query_low:
            rank = 0
        elif tag_low.startswith(query_low):
            rank = 1
        elif any(seg.startswith(query_low) for seg in tag_low.split(":")):
            rank = 2
        elif query_low in tag_low:
            rank = 3
        else:
            continue
        scored.append((rank, tag))
    scored.sort(key=lambda pair: (pair[0], pair[1]))
    return [tag for _rank, tag in scored[:MAX_SUGGESTIONS]]


class _TagTokenLineEdit(QLineEdit):
    """A QLineEdit whose Up/Down/Enter/Tab/Escape keys drive an external
    suggestion QListWidget (wired up via .suggest_list/.on_apply after
    construction) instead of their normal behavior -- but ONLY while that
    list is actually visible with matches. When it isn't, every key falls
    through to plain QLineEdit/QDialog behavior, so e.g. Enter still
    accepts the dialog as usual once there's nothing left to suggest."""

    suggest_list: QListWidget | None = None
    on_apply = None  # callable(str) -- called with the chosen tag name
    on_hide = None  # callable() -- called whenever this widget hides the list itself

    def keyPressEvent(self, event):
        lst = self.suggest_list
        if lst is not None and lst.isVisible():
            key = event.key()
            if key in (Qt.Key_Down, Qt.Key_Up):
                count = lst.count()
                if count:
                    delta = 1 if key == Qt.Key_Down else -1
                    lst.setCurrentRow((lst.currentRow() + delta) % count)
                event.accept()
                return
            if key in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Tab):
                item = lst.currentItem()
                if item is not None:
                    if self.on_apply:
                        self.on_apply(item.text())
                    event.accept()
                    return
            elif key == Qt.Key_Escape:
                lst.setVisible(False)
                if self.on_hide:
                    self.on_hide()
                event.accept()
                return
        super().keyPressEvent(event)

    def focusOutEvent(self, event):
        # Clicking a suggestion also causes a focus-out on the line edit
        # (the click lands on the list widget); that's handled via
        # itemClicked before Qt gets here, so unconditionally hiding here
        # is safe and also covers "user clicked elsewhere entirely".
        if self.suggest_list is not None and self.suggest_list.isVisible():
            self.suggest_list.setVisible(False)
            if self.on_hide:
                self.on_hide()
        super().focusOutEvent(event)


class TagAutocompleteEdit(QWidget):
    """A tag-token line edit with a live filtered suggestion list docked
    directly beneath it. Drop-in text()/setText() interface, so callers
    can treat it like a QLineEdit."""

    def __init__(self, all_tags: list[str], parent=None):
        super().__init__(parent)
        self._all_tags = all_tags

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        self.line_edit = _TagTokenLineEdit()
        self.line_edit.on_apply = self._apply_suggestion
        self.line_edit.on_hide = self._resize_to_fit
        layout.addWidget(self.line_edit)

        self.suggest_list = QListWidget()
        self.suggest_list.setFocusPolicy(Qt.NoFocus)
        self.suggest_list.setMaximumHeight(160)
        self.suggest_list.setVisible(False)
        self.suggest_list.itemClicked.connect(self._apply_suggestion)
        layout.addWidget(self.suggest_list)

        self.line_edit.suggest_list = self.suggest_list
        self.line_edit.textChanged.connect(self._update_suggestions)
        self.line_edit.cursorPositionChanged.connect(self._update_suggestions)

    # ------------------------------------------------------- QLineEdit-ish

    def text(self) -> str:
        return self.line_edit.text()

    def setText(self, text: str):
        self.line_edit.setText(text)

    def setFocus(self):
        self.line_edit.setFocus()

    # ------------------------------------------------------------- token

    def _current_token_bounds(self) -> tuple[int, int]:
        """Returns the (start, end) index of the whitespace-delimited
        token the cursor currently sits inside, so a suggestion only
        replaces that one tag and leaves the rest of the field alone."""
        text = self.line_edit.text()
        pos = self.line_edit.cursorPosition()
        start = pos
        while start > 0 and not text[start - 1].isspace():
            start -= 1
        end = pos
        while end < len(text) and not text[end].isspace():
            end += 1
        return start, end

    def _update_suggestions(self, *_args):
        start, end = self._current_token_bounds()
        token = self.line_edit.text()[start:end]
        query = token[1:] if token.startswith("-") else token
        if not query:
            self._hide_suggestions()
            return
        matches = _match_tags(query, self._all_tags)
        self.suggest_list.clear()
        if not matches:
            self._hide_suggestions()
            return
        self.suggest_list.addItems(matches)
        self.suggest_list.setCurrentRow(0)
        self.suggest_list.setVisible(True)

    def _apply_suggestion(self, item):
        tag_name = item.text() if hasattr(item, "text") else item
        start, end = self._current_token_bounds()
        text = self.line_edit.text()
        prefix = "-" if text[start:end].startswith("-") else ""
        before, after = text[:start], text[end:].lstrip()
        new_text = f"{before}{prefix}{tag_name} {after}"
        self.line_edit.setText(new_text)
        self.line_edit.setCursorPosition(len(before) + len(prefix) + len(tag_name) + 1)
        self._hide_suggestions()
        self.line_edit.setFocus()

    def _hide_suggestions(self):
        """Hides the suggestion list (no-op if already hidden) and shrinks
        the enclosing window back to its natural size. Qt's layout system
        auto-grows a top-level window when a widget becoming visible needs
        more room than is currently available, but it never auto-shrinks
        the window back down once that extra room is no longer needed --
        so without this, the dialog would stay stretched (leaving a gap
        around the tag field) even after the suggestion list closes."""
        if self.suggest_list.isVisible():
            self.suggest_list.setVisible(False)
            self._resize_to_fit()

    def _resize_to_fit(self):
        window = self.window()
        if window is None:
            return
        # Deferred rather than called synchronously here: Qt doesn't
        # recompute a layout's cached size hint the instant a child
        # widget is hidden -- that recalculation happens on the next
        # event-loop pass (via a queued LayoutRequest event). Calling
        # adjustSize() immediately would still see the old, larger
        # "list visible" size hint and could even grow the window
        # further instead of shrinking it. Queuing this with a 0ms
        # timer runs it right after that pending layout update lands.
        QTimer.singleShot(0, window.adjustSize)


class TagPromptDialog(QDialog):
    """Replaces QInputDialog.getText() for tag entry -- same
    text()/exec() shape, but with TagAutocompleteEdit's suggestions."""

    def __init__(self, parent, title: str, message: str, all_tags: list[str]):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(420)

        layout = QVBoxLayout(self)
        label = QLabel(message)
        label.setWordWrap(True)
        layout.addWidget(label)

        self.tag_edit = TagAutocompleteEdit(all_tags)
        layout.addWidget(self.tag_edit)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.tag_edit.setFocus()

    def text(self) -> str:
        return self.tag_edit.text()

    @staticmethod
    def get_text(parent, title: str, message: str, all_tags: list[str]) -> tuple[str, bool]:
        """Mirrors QInputDialog.getText's (text, ok) return shape so call
        sites barely change."""
        dialog = TagPromptDialog(parent, title, message, all_tags)
        ok = dialog.exec() == QDialog.Accepted
        return dialog.text(), ok
