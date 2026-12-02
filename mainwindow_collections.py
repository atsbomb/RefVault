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
MainWindow mixin: Collection operations -- add/remove selection
to/from a Collection, and the create/rename/delete flows triggered
from the sidebar's Collections list context menu. Split out of main.py
to keep MainWindow itself from growing into a single do-everything
class.
"""
from __future__ import annotations

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QInputDialog, QLineEdit, QMessageBox

from mw_shared import DIALOG_OPEN_DELAY_MS


class _CollectionOpsMixin:
    """Collection CRUD and drag-to-collection handling. Mixed into
    MainWindow; every `self.*` reference below resolves against
    attributes MainWindow sets up (self.controller, self.tag_sidebar,
    self.status_bar, etc)."""

    def _context_add_to_collection(self, ids: list[str], collection_id: int):
        self._undoable(
            f"Add {len(ids)} item(s) to collection", ids,
            lambda: self.controller.add_media_to_collection(ids, collection_id),
            collections=True,
        )
        self.refresh_sidebar()
        if self.view_mode == "normal" and self.active_collection_ids:
            self.run_search()
        self.status_bar.showMessage(f"Added {len(ids)} item(s) to collection.")

    def _context_add_to_new_collection(self, ids: list[str]):
        QTimer.singleShot(DIALOG_OPEN_DELAY_MS, lambda: self._show_new_collection_for_ids(ids))

    def _show_new_collection_for_ids(self, ids: list[str]):
        name, ok = QInputDialog.getText(self, "New Collection", "Collection name:")
        name = name.strip()
        if not ok or not name:
            return
        collection_id = self.controller.create_collection(name)
        self.controller.add_media_to_collection(ids, collection_id)
        self.refresh_sidebar()
        self.status_bar.showMessage(f"Added {len(ids)} item(s) to new collection '{name}'.")

    def _context_remove_from_collection(self, ids: list[str], collection_id: int):
        self._undoable(
            f"Remove {len(ids)} item(s) from collection", ids,
            lambda: self.controller.remove_media_from_collection(ids, collection_id),
            collections=True,
        )
        self.refresh_sidebar()
        self.run_search()
        self.status_bar.showMessage(f"Removed {len(ids)} item(s) from collection.")


    def _on_create_collection_requested(self):
        QTimer.singleShot(DIALOG_OPEN_DELAY_MS, self._show_create_collection_dialog)

    def _show_create_collection_dialog(self):
        name, ok = QInputDialog.getText(self, "New Collection", "Collection name:")
        name = name.strip()
        if not ok or not name:
            return
        self.controller.create_collection(name)
        self.refresh_sidebar()
        self.status_bar.showMessage(f"Created collection '{name}'.")

    def _on_rename_collection_requested(self, collection_id: int, current_name: str):
        QTimer.singleShot(
            DIALOG_OPEN_DELAY_MS,
            lambda: self._show_rename_collection_dialog(collection_id, current_name),
        )

    def _show_rename_collection_dialog(self, collection_id: int, current_name: str):
        new_name, ok = QInputDialog.getText(
            self, "Rename Collection", f"Rename '{current_name}' to:",
            QLineEdit.Normal, current_name,
        )
        if not ok:
            return
        new_name = new_name.strip()
        if not new_name or new_name == current_name:
            return
        renamed = self.controller.rename_collection(collection_id, new_name)
        if not renamed:
            QMessageBox.warning(
                self, "Rename Collection",
                f"A collection named '{new_name}' already exists.",
            )
            return
        self.refresh_sidebar()

    def _on_delete_collection_requested(self, collection_id: int, name: str):
        reply = QMessageBox.question(
            self, "Delete Collection",
            f"Delete collection '{name}'?\n"
            f"The item(s) inside are not deleted -- only this grouping is.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        if collection_id in self.active_collection_ids:
            self.active_collection_ids = [
                cid for cid in self.active_collection_ids if cid != collection_id
            ]
            self.view_mode = "normal"
        self.controller.delete_collection(collection_id)
        self.refresh_sidebar()
        self.run_search()

    def _on_bulk_collection_drop(self, media_ids: list[str], collection_id: int):
        if not media_ids:
            return
        self.controller.add_media_to_collection(media_ids, collection_id)
        self.refresh_sidebar()
        self.status_bar.showMessage(f"Added {len(media_ids)} item(s) to collection.")

