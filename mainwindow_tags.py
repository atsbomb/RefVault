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
MainWindow mixin: tag operations -- batch tag dialog, per-selection
add/remove/clear-all-tags, and the create/rename/delete/recolor tag
flows triggered from the sidebar's context menu. Split out of main.py
to keep MainWindow itself from growing into a single do-everything
class.
"""
from __future__ import annotations

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QInputDialog, QLineEdit, QMessageBox

from tag_input import TagPromptDialog
from mw_shared import DIALOG_OPEN_DELAY_MS, parse_add_remove_tokens


class _TagOpsMixin:
    """Tag CRUD and batch-apply flows. Mixed into MainWindow; every
    `self.*` reference below resolves against attributes MainWindow
    sets up (self.controller, self.tag_sidebar, self.status_bar, etc)."""

    def open_batch_tag_dialog(self):
        ids = self._selected_ids()
        if not ids:
            self.status_bar.showMessage("Select one or more items first.")
            return
        # Deferred so the "T" key event that triggered this shortcut has
        # fully finished processing before the modal dialog (and its
        # QLineEdit's focus) is created -- see DIALOG_OPEN_DELAY_MS above.
        QTimer.singleShot(DIALOG_OPEN_DELAY_MS, lambda: self._show_batch_tag_dialog(ids))

    def _show_batch_tag_dialog(self, ids: list[str]):
        all_tags = [t["name"] for t in self.controller.get_all_tags()]
        text, ok = TagPromptDialog.get_text(
            self, "Batch Tag",
            f"Add tags to {len(ids)} item(s) (space separated). "
            f"Prefix with - to remove, e.g. anatomy:hands -style:3d",
            all_tags,
        )
        if not ok or not text.strip():
            return
        add_tags, remove_tags = parse_add_remove_tokens(text)
        self._undoable(
            f"Edit tags on {len(ids)} item(s)", ids,
            lambda: self.controller.batch_tag_media(ids, add_tags, remove_tags),
            tags=add_tags + remove_tags,
        )
        self.refresh_sidebar()
        self.run_search()


    def _context_add_tags_dialog(self, ids: list[str]):
        all_tags = [t["name"] for t in self.controller.get_all_tags()]
        text, ok = TagPromptDialog.get_text(
            self, "Add Tags",
            f"Add tags to {len(ids)} item(s) (space separated), "
            f"e.g. anatomy:hands style:3d",
            all_tags,
        )
        if not ok or not text.strip():
            return
        add_tags = text.split()
        self._undoable(
            f"Add tags to {len(ids)} item(s)", ids,
            lambda: self.controller.batch_tag_media(ids, add_tags, []),
            tags=add_tags,
        )
        self.refresh_sidebar()
        self.run_search()
        self._on_selection_changed()
        self.status_bar.showMessage(f"Added {len(add_tags)} tag(s) to {len(ids)} item(s).")

    def _context_remove_tag(self, ids: list[str], tag_name: str):
        self._undoable(
            f"Remove '{tag_name}' from {len(ids)} item(s)", ids,
            lambda: self.controller.batch_tag_media(ids, [], [tag_name]),
            tags=[tag_name],
        )
        self.refresh_sidebar()
        self.run_search()
        self._on_selection_changed()
        self.status_bar.showMessage(f"Removed '{tag_name}' from {len(ids)} item(s).")

    def _on_delete_tag_requested(self, tag_path: str):
        affected = self.controller.count_media_for_tag_prefix(tag_path)
        reply = QMessageBox.question(
            self, "Delete Tag",
            f"Delete tag '{tag_path}' (and any sub-tags nested under it)?\n"
            f"This removes it from {affected} item(s). (Ctrl+Z undoes this.)",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        ctl = self.controller
        snap = ctl.state.snapshot_tag_branch(tag_path)
        ctl.delete_tag_branch(tag_path)
        self._push_undo(
            f"Delete tag '{tag_path}'",
            lambda: ctl.state.restore_tag_branch(snap),
            lambda: ctl.delete_tag_branch(tag_path),
        )
        self.refresh_sidebar()
        self.run_search()
        self._on_selection_changed()

    def _on_rename_tag_requested(self, tag_path: str):
        # Deferred for the same reason as open_batch_tag_dialog above --
        # lets the triggering event finish before the modal dialog (and
        # its QLineEdit's focus) is created.
        QTimer.singleShot(DIALOG_OPEN_DELAY_MS, lambda: self._show_rename_tag_dialog(tag_path))

    def _on_create_tag_requested(self, prefill: str = ""):
        # Deferred for the same reason as open_batch_tag_dialog above --
        # lets the triggering event (closing the sidebar's context menu)
        # finish before the modal dialog (and its QLineEdit's focus) is
        # created.
        QTimer.singleShot(DIALOG_OPEN_DELAY_MS, lambda: self._show_create_tag_dialog(prefill))

    def _show_create_tag_dialog(self, prefill: str = ""):
        # Built via the full QInputDialog (rather than the
        # QInputDialog.getText() convenience call used elsewhere) so the
        # pre-filled text -- the right-clicked tag path plus a trailing
        # ":" when nesting under an existing tag -- can be explicitly
        # deselected with the cursor parked at the end. That's what lets
        # someone continue typing straight after the prefix instead of
        # having to first dismiss an auto-selected block of text.
        dialog = QInputDialog(self)
        dialog.setWindowTitle("New Tag")
        dialog.setLabelText("Tag name (use ':' to nest, e.g. anatomy:hands):")
        initial = f"{prefill}:" if prefill else ""
        dialog.setTextValue(initial)
        line_edit = dialog.findChild(QLineEdit)
        if line_edit is not None:
            line_edit.deselect()
            line_edit.setCursorPosition(len(initial))
        if dialog.exec() != QInputDialog.Accepted:
            return
        name = dialog.textValue().strip()
        if not name:
            return
        self.controller.create_tag(name)
        self.refresh_sidebar()
        self.status_bar.showMessage(f"Created tag '{name}'.")

    def _on_set_tag_color_requested(self, tag_path: str, color: str | None):
        self.controller.set_tag_color(tag_path, color)
        self.refresh_sidebar()
        self._on_selection_changed()

    def _show_rename_tag_dialog(self, tag_path: str):
        new_name, ok = QInputDialog.getText(
            self, "Rename Tag", f"Rename '{tag_path}' to:",
            QLineEdit.Normal, tag_path,
        )
        if not ok:
            return
        new_name = new_name.strip()
        if not new_name or new_name == tag_path:
            return
        ctl = self.controller
        merges = ctl.state.rename_would_merge(tag_path, new_name)
        ctl.rename_tag_branch(tag_path, new_name)
        if merges:
            # A merge folds two tags together and can't be separated
            # again, and older history may refer to the pre-merge names.
            self.undo_stack.clear()
            self.status_bar.showMessage("Tags merged. Undo history cleared.")
        else:
            self._push_undo(
                f"Rename tag '{tag_path}'",
                lambda: ctl.rename_tag_branch(new_name, tag_path),
                lambda: ctl.rename_tag_branch(tag_path, new_name),
            )
        self.refresh_sidebar()
        self.run_search()
        self._on_selection_changed()

    def _on_bulk_tag_drop(self, media_ids: list[str], tag_path: str):
        if not media_ids:
            return
        self._undoable(
            f"Tag {len(media_ids)} item(s) with '{tag_path}'", media_ids,
            lambda: self.controller.batch_tag_media(media_ids, [tag_path], []),
            tags=[tag_path],
        )
        self.refresh_sidebar()
        self.run_search()
        self._on_selection_changed()
        self.status_bar.showMessage(
            f"Tagged {len(media_ids)} item(s) with '{tag_path}'."
        )


    def _on_clear_all_tags(self, tags: list[str]):
        # Works for both a single item and a multi-selection: batch_tag_media
        # already removes each of `tags` from every id in `ids` in one
        # transaction, so there's no single/multi branching needed here.
        ids = self._selected_ids()
        if not ids or not tags:
            return
        reply = QMessageBox.question(
            self, "Clear All Tags",
            f"Remove all {len(tags)} tag(s) from {len(ids)} item(s)? (Ctrl+Z undoes this.)",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        self._undoable(
            f"Clear tags on {len(ids)} item(s)", ids,
            lambda: self.controller.batch_tag_media(ids, [], tags),
            tags=tags,
        )
        self.refresh_sidebar()
        self.run_search()
        self._on_selection_changed()
        self.status_bar.showMessage(
            f"Cleared {len(tags)} tag(s) from {len(ids)} item(s)."
        )

