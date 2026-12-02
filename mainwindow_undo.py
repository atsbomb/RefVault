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
MainWindow mixin: undo/redo (Ctrl+Z / Ctrl+Shift+Z / Ctrl+Y).

Covers the edits that are easy to do by accident on a big selection:
tagging/untagging, star ratings, moving to/restoring from Trash, merging
duplicates, deleting or renaming a tag. Each one is recorded as a pair
of exact before/after snapshots (db_state.py) rather than an "inverse
operation", so mixed selections undo precisely.

Deliberately NOT undoable (they already confirm first, or are
irreversible by nature): permanently deleting, emptying the Trash,
importing. The history lives only as long as the vault window does.
"""
from __future__ import annotations

from PySide6.QtCore import QItemSelectionModel
from PySide6.QtWidgets import QMessageBox

from grid import IdRole
from undo import UndoEntry, UndoStack


class _UndoMixin:

    def _init_undo(self):
        self.undo_stack = UndoStack()

    def _undoable(self, label: str, ids: list[str], action, **scope):
        """Runs `action()` and, if it actually changed anything within
        `scope` (tags=[names] / star / collections / trash), records an
        undo entry. No-op edits (e.g. re-adding a tag that's already
        there) leave the history alone."""
        ids = list(dict.fromkeys(ids))
        ctl = self.controller
        before = ctl.snapshot_state(ids, **scope)
        result = action()
        after = ctl.snapshot_state(ids, **scope)
        if before != after:
            self.undo_stack.push(UndoEntry(
                label, lambda: ctl.apply_state(before), lambda: ctl.apply_state(after),
                ids=tuple(ids),
            ))
        return result

    def _push_undo(self, label: str, undo, redo, ids=()):
        self.undo_stack.push(UndoEntry(label, undo, redo, ids=tuple(ids)))

    # ---------------------------------------------------------- actions

    def undo_last(self):
        self._history_step(self.undo_stack.undo, "Undid", "Nothing to undo.")

    def redo_last(self):
        self._history_step(self.undo_stack.redo, "Redid", "Nothing to redo.")

    def _history_step(self, step, verb: str, empty_msg: str):
        try:
            entry = step()
        except Exception as exc:  # noqa: BLE001 - snapshot restores are atomic
            QMessageBox.warning(
                self, "Couldn't Undo",
                f"That change couldn't be reverted ({exc}).\n"
                f"Nothing was modified by this attempt.",
            )
            self._refresh_after_history()
            return
        if entry is None:
            self.status_bar.showMessage(empty_msg)
            return
        self._close_previews()
        self._refresh_after_history()
        self._select_ids(entry.ids)
        self.status_bar.showMessage(f"{verb}: {entry.label}")

    def _refresh_after_history(self):
        self.refresh_sidebar()
        self.run_search()
        self._on_selection_changed()

    def _select_ids(self, ids):
        """Highlights the affected items (those currently loaded in the
        grid) so it's visible what an undo/redo just touched."""
        wanted = set(ids)
        if not wanted:
            return
        if self._board_visible():
            self.board_view.select_ids(wanted)
            return
        sel = self.grid_view.selectionModel()
        sel.clearSelection()
        first = None
        for row in range(self.model.rowCount()):
            idx = self.model.index(row, 0)
            if idx.data(IdRole) in wanted:
                sel.select(idx, QItemSelectionModel.Select)
                if first is None:
                    first = idx
        if first is not None:
            self.grid_view.scrollTo(first)
