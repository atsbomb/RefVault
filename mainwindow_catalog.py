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
MainWindow mixin: keeps <vault>/catalog.json fresh, and offers to
rebuild a vault whose library.db has gone missing or been reset.

See catalog_io.py for what the catalog is and why it exists.
"""
from __future__ import annotations


from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

import catalog_io

CATALOG_REFRESH_MS = 120_000
REBUILD_PROMPT_DELAY_MS = 600


class _CatalogMixin:

    def _init_catalog(self):
        self._catalog_timer = QTimer(self)
        self._catalog_timer.timeout.connect(self._refresh_catalog_if_idle)
        self._catalog_timer.start(CATALOG_REFRESH_MS)
        QTimer.singleShot(REBUILD_PROMPT_DELAY_MS, self._offer_rebuild_if_needed)

    def _refresh_catalog_if_idle(self):
        """Cheap when nothing changed (one integer compare); when something
        did, waits for a quiet moment so it never lands mid-interaction."""
        if self._pending_ingest_count:
            return
        gate = getattr(self, "idle_gate", None)
        if gate is not None and not gate.idle.is_set():
            return
        self.controller.write_catalog_if_changed()

    # ------------------------------------------------------- rebuild

    def _best_catalog_source(self):
        best = None
        for path in catalog_io.find_catalog_sources(self.controller.paths):
            try:
                cat = catalog_io.read_catalog(path)
            except catalog_io.CatalogError:
                continue
            count = len(cat["media"])
            if count and (best is None or count > best[2]):
                best = (path, cat, count)
        return best

    def _offer_rebuild_if_needed(self):
        ctl = self.controller
        try:
            if not catalog_io.vault_needs_rebuild(ctl.conn, ctl.paths):
                return
        except Exception:  # noqa: BLE001 - an offer, never a failure
            return
        n_files = sum(1 for _ in catalog_io.iter_storage_files(ctl.paths))
        best = self._best_catalog_source()

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("Vault Needs Rebuilding")
        if best:
            path, cat, count = best
            saved = str(cat.get("exported_at", "unknown time")).replace("T", " ")
            box.setText(
                f"This vault's library is empty, but its folder still holds "
                f"{n_files} original file(s).\n\n"
                f"A saved catalog ({path.name}, {count} item(s), saved {saved}) "
                f"can restore your tags, filenames, ratings and collections.\n\n"
                f"Nothing will be deleted either way."
            )
            restore = box.addButton("Restore from Catalog", QMessageBox.AcceptRole)
            files_only = box.addButton("Recover Files Only", QMessageBox.ActionRole)
        else:
            box.setText(
                f"This vault's library is empty, but its folder still holds "
                f"{n_files} original file(s) and no saved catalog was found.\n\n"
                f"The files can be recovered (without tags or original filenames).\n\n"
                f"Nothing will be deleted either way."
            )
            restore = None
            files_only = box.addButton("Recover Files", QMessageBox.AcceptRole)
        box.addButton("Not Now", QMessageBox.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked is restore and best:
            self._run_rebuild(best[1], best[0].name)
        elif clicked is files_only:
            self._run_rebuild(None, None)

    def _run_rebuild(self, catalog, source_name):
        ctl = self.controller
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            report = catalog_io.rebuild_from(ctl.conn, ctl.paths, catalog, source_name)
        except Exception as exc:  # noqa: BLE001
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(
                self, "Rebuild Failed",
                f"The vault could not be rebuilt ({exc}).\n"
                f"No changes were made; your files are untouched.",
            )
            return
        QApplication.restoreOverrideCursor()
        ctl.write_catalog_if_changed(force=True)
        self.refresh_sidebar()
        self.run_search()

        lines = []
        if source_name:
            lines.append(f"Restored {report.restored} item(s) with tags, ratings and collections.")
        if report.recovered_files:
            lines.append(
                f"Recovered {report.recovered_files} file(s) without metadata "
                f"(see the Untagged view; names start with 'recovered_')."
            )
        if report.missing_files:
            lines.append(
                f"{report.missing_files} catalog entry(ies) were skipped because "
                f"their original file is no longer in the vault."
            )
        if report.skipped_invalid:
            lines.append(f"{report.skipped_invalid} malformed catalog entry(ies) were ignored.")
        QMessageBox.information(self, "Vault Rebuilt", "\n".join(lines) or "Done.")
