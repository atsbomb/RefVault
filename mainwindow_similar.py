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
MainWindow mixin: near-duplicate detection (see similar.py).

  * "Find Duplicates…" toolbar button: makes sure every still/GIF has a
    perceptual hash (older items are hashed once, from their cached
    thumbnails, on a worker thread with a Cancel button), then opens the
    review dialog.
  * After each import, quietly checks the newly added images against the
    rest of the vault and mentions in the status bar if any look like
    images that were already there.

Workers only read files and compute; every database read/write happens
on the GUI thread (same rule as the rest of the app).
"""
from __future__ import annotations

import threading

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Qt, Signal
from PySide6.QtWidgets import QMessageBox, QProgressDialog

import similar
from similar_dialog import SimilarImagesDialog

HASH_BATCH = 100


class _HashSignals(QObject):
    batch = Signal(list, list, int)   # [(id, hash)], [unhashable ids], done_count
    finished = Signal(bool)           # True if completed (not cancelled)


class _HashJob(QRunnable):
    def __init__(self, todo: list[dict], paths, cancel: threading.Event, signals: _HashSignals):
        super().__init__()
        self.todo, self.paths, self.cancel, self.signals = todo, paths, cancel, signals
        self.setAutoDelete(True)

    def run(self):
        hashed, bad, done = [], [], 0
        try:
            for row in self.todo:
                if self.cancel.is_set():
                    break
                h = similar.dhash_from_file(self.paths.cache_path(row["id"]))
                (hashed.append((row["id"], h)) if h is not None else bad.append(row["id"]))
                done += 1
                if len(hashed) + len(bad) >= HASH_BATCH:
                    self.signals.batch.emit(hashed, bad, done)
                    hashed, bad = [], []
            if hashed or bad:
                self.signals.batch.emit(hashed, bad, done)
        except Exception:  # noqa: BLE001
            pass
        self.signals.finished.emit(not self.cancel.is_set())


class _NewItemSignals(QObject):
    result = Signal(int)


class _NewItemCheckJob(QRunnable):
    """How many of the just-imported images have a near-twin in the vault?"""

    def __init__(self, items, new_ids: set[str], signals: _NewItemSignals):
        super().__init__()
        self.items, self.new_ids, self.signals = items, new_ids, signals
        self.setAutoDelete(True)

    def run(self):
        count = 0
        try:
            groups = similar.find_groups(self.items, similar.SENSITIVITY["normal"])
            count = sum(1 for g in groups if self.new_ids.intersection(g))
        except Exception:  # noqa: BLE001
            pass
        self.signals.result.emit(count)


class _SimilarMixin:

    # ----------------------------------------------------- review flow

    def find_similar_images(self):
        ctl = self.controller
        todo = ctl.similar.ids_needing_hash()
        if not todo:
            self._open_similar_dialog()
            return

        progress = QProgressDialog(
            f"Preparing {len(todo)} image(s) for comparison (one-time)…",
            "Cancel", 0, len(todo), self)
        progress.setWindowTitle("Find Duplicates")
        progress.setWindowModality(Qt.WindowModal)
        progress.setMinimumDuration(0)
        progress.setValue(0)

        cancel = threading.Event()
        signals = _HashSignals()
        self._hash_signals = signals          # keep alive until finished

        def on_batch(hashed, bad, done):
            # GUI thread: the only place the database is touched.
            try:
                ctl.similar.save_hashes(hashed)
                ctl.similar.mark_unhashable(bad)
            except Exception:  # noqa: BLE001
                cancel.set()
            progress.setValue(done)

        def on_finished(completed):
            progress.close()
            self._hash_signals = None
            if completed:
                self._open_similar_dialog()
            else:
                self.status_bar.showMessage(
                    "Preparation cancelled. Progress is saved; it will continue next time.")

        signals.batch.connect(on_batch)
        signals.finished.connect(on_finished)
        progress.canceled.connect(cancel.set)
        QThreadPool.globalInstance().start(_HashJob(todo, ctl.paths, cancel, signals))

    def _open_similar_dialog(self):
        items = self.controller.similar.hashed_items()
        if len(items) < 2:
            QMessageBox.information(
                self, "Find Duplicates",
                "There aren't enough comparable images yet (videos are not compared).")
            return
        dlg = SimilarImagesDialog(self, self.controller, items, self._apply_duplicate_plan)
        dlg.exec()
        if dlg.trashed_total:
            self.status_bar.showMessage(
                f"Moved {dlg.trashed_total} duplicate(s) to Trash. Ctrl+Z undoes the last batch.")

    def _apply_duplicate_plan(self, plan, merge: bool) -> int:
        """Trashes the duplicates (optionally folding their tags, ratings
        and collections into the kept image first) as ONE undo step."""
        ctl = self.controller
        all_ids = [i for keeper, dupes in plan for i in (keeper, *dupes)]
        n_dupes = sum(len(d) for _k, d in plan)
        tag_names = sorted({t for mid in all_ids for t in ctl.get_media_tags(mid)})

        def action():
            for keeper, dupes in plan:
                if merge:
                    ctl.state.merge_metadata(keeper, dupes)
                ctl.trash_media(dupes)

        self._undoable(
            f"Remove {n_dupes} duplicate(s)", all_ids, action,
            tags=tag_names, star=True, collections=True, trash=True,
        )
        self.refresh_sidebar()
        self.run_search()
        return n_dupes

    # --------------------------------------------- post-import heads-up

    def _check_imports_for_similar(self, new_ids: list[str]):
        """Called when an import batch finishes. Silent unless something
        looks like an image already in the vault."""
        if not new_ids:
            return
        try:
            items = [(i["id"], i["phash"], i["aspect_ratio"])
                     for i in self.controller.similar.hashed_items()]
        except Exception:  # noqa: BLE001
            return
        if len(items) < 2:
            return
        signals = _NewItemSignals()
        self._new_item_signals = signals
        signals.result.connect(self._on_new_items_checked)
        QThreadPool.globalInstance().start(_NewItemCheckJob(items, set(new_ids), signals))

    def _on_new_items_checked(self, count: int):
        self._new_item_signals = None
        if count:
            self.status_bar.showMessage(
                f"{count} imported image(s) look similar to other images in your vault — "
                f"click “Find Duplicates…” to review.", 20000)
