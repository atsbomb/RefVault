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
MainWindow mixin: Trash operations -- move-to-trash, restore, permanent
delete, the Trash view's own right-click menu, and drag-to-trash.
Split out of main.py to keep MainWindow itself from growing into a
single do-everything class.
"""
from __future__ import annotations

from PySide6.QtWidgets import QMenu, QMessageBox


class _TrashMixin:
    """Trash CRUD. Mixed into MainWindow; every `self.*` reference
    below resolves against attributes MainWindow sets up
    (self.controller, self.model, self.view_mode, etc)."""

    def _open_trash_context_menu(self, pos, ids: list[str]):
        menu = QMenu(self)
        restore_action = menu.addAction(f"Restore {len(ids)} Item(s)")
        delete_action = menu.addAction(f"Delete {len(ids)} Item(s) Permanently…")
        chosen = menu.exec(self.grid_view.viewport().mapToGlobal(pos))
        if chosen == restore_action:
            self._restore_ids(ids)
        elif chosen == delete_action:
            self._delete_permanently(ids)


    def delete_selected_assets(self):
        """Bound to Delete/Backspace. In the normal library (or a
        Collection/tag view) this moves items straight to Trash with no
        confirmation dialog -- it's a reversible action, so nothing to
        confirm. Already inside the Trash, there's nowhere further to
        send an item, so this instead permanently deletes it (which
        does still confirm, since that step is irreversible)."""
        if self._board_visible():
            self._board_remove_selected()
            return
        ids = self._selected_ids()
        if not ids:
            return
        if self.view_mode == "trash":
            self._delete_permanently(ids)
            return
        self._trash_ids(ids)

    def _trash_ids(self, ids: list[str]):
        if not ids:
            return
        self._undoable(
            f"Move {len(ids)} item(s) to Trash", ids,
            lambda: self.controller.trash_media(ids), trash=True,
        )
        self.refresh_sidebar()
        self.run_search()
        self._close_previews()
        self.status_bar.showMessage(f"Moved {len(ids)} item(s) to Trash.")

    def _restore_ids(self, ids: list[str]):
        if not ids:
            return
        self._undoable(
            f"Restore {len(ids)} item(s) from Trash", ids,
            lambda: self.controller.restore_from_trash(ids), trash=True,
        )
        self.refresh_sidebar()
        self.run_search()
        self.status_bar.showMessage(f"Restored {len(ids)} item(s) from Trash.")

    def _delete_permanently(self, ids: list[str]):
        if not ids:
            return
        reply = QMessageBox.question(
            self, "Delete Permanently",
            f"Permanently delete {len(ids)} item(s) from disk and library?\n"
            f"This cannot be undone.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        failed_paths = self.controller.delete_selected_assets(ids)
        self.refresh_sidebar()
        self.run_search()
        self._close_previews()
        self._warn_about_undeletable_files(failed_paths)

    # ---------------------------------------------------------- collections


    def _on_bulk_trash_drop(self, media_ids: list[str]):
        self._trash_ids(media_ids)

    def _on_empty_trash_requested(self):
        count = self.controller.get_trash_count()
        if count == 0:
            return
        reply = QMessageBox.question(
            self, "Empty Trash",
            f"Permanently delete all {count} item(s) in Trash?\nThis cannot be undone.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        failed_paths = self.controller.empty_trash()
        self.refresh_sidebar()
        self.run_search()
        self._warn_about_undeletable_files(failed_paths)

    def _warn_about_undeletable_files(self, failed_paths: list[str]):
        """The library entries are gone from Trash either way (see
        MediaRepository.delete_selected_assets in db_media.py) -- this
        is just letting the user know some files on disk are still
        locked by something else (antivirus, cloud sync, or a stale
        preview file handle, most commonly) and weren't removed.
        The app's background self-check removes them automatically on a
        later vault open, once whatever's holding them lets go."""
        if not failed_paths:
            return
        preview = "\n".join(f"• {p}" for p in failed_paths[:10])
        if len(failed_paths) > 10:
            preview += f"\n… and {len(failed_paths) - 10} more"
        QMessageBox.warning(
            self, "Some Files Could Not Be Removed",
            f"The item(s) were removed from the library, but "
            f"{len(failed_paths)} file(s) on disk are still in use by "
            f"another process and couldn't be deleted:\n\n{preview}\n\n"
            f"RefVault will clean them up automatically the next time you "
            f"open this vault, once whatever's holding them (antivirus, "
            f"cloud sync, etc.) releases them.",
        )

