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
Vault stats in the main window's status bar: item/tag/collection counts
and the vault's size on disk, shown in one quiet label beside the
thumbnail slider. Hovering the label shows the vault location and where the
space goes.

Two very different costs, handled differently:

  * Counts are a few SELECT COUNT(*)s -- cheap, done on the GUI thread,
    and debounced (COUNTS_DEBOUNCE_MS) so a burst of changes (an import,
    a run of searches) costs one refresh, not many.
  * Disk size means walking every file under storage/ and cache/, which
    can be slow on a big vault. That runs on a worker thread, strictly
    while the app is idle (the shared IdleGate in self_heal.py), one
    directory at a time, and only after the self-heal pass has finished
    so the two never compete for the disk. Until the first result
    arrives the label simply shows the counts without a size -- no
    "calculating" text to draw the eye. After that it re-measures only
    when the number of items has changed (an import or a permanent
    delete), and only once things have been quiet for RESCAN_DELAY_MS.

Same threading rules as the rest of the app: the worker does filesystem
work only; the sqlite3 connection is only ever touched on the GUI thread.
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, QThreadPool, QTimer, Signal
from PySide6.QtWidgets import QLabel

from self_heal import IdleGate, wait_until_idle

COUNTS_DEBOUNCE_MS = 800
RESCAN_DELAY_MS = 30_000
FALLBACK_START_MS = 60_000  # if the self-heal pass never reports back


def format_bytes(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _walk_size(root: Path, idle: threading.Event, cancel: threading.Event) -> int | None:
    """Total size of every file under `root`, pausing for idleness
    between directories and every few hundred entries. None if
    cancelled partway."""
    total = 0
    seen = 0
    stack = [str(root)]
    while stack:
        if not wait_until_idle(idle, cancel):
            return None
        directory = stack.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    seen += 1
                    if seen % 500 == 0 and not wait_until_idle(idle, cancel):
                        return None
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


class _Signals(QObject):
    finished = Signal(object)  # dict of byte sizes, or None if cancelled


class _DiskWorker(QRunnable):
    def __init__(self, paths, idle, cancel, signals: _Signals):
        super().__init__()
        self.paths = paths
        self.idle = idle
        self.cancel = cancel
        self.signals = signals
        self.setAutoDelete(True)

    def run(self):
        result = None
        try:
            storage = _walk_size(self.paths.storage_dir, self.idle, self.cancel)
            cache = None if storage is None else _walk_size(self.paths.cache_dir, self.idle, self.cancel)
            if storage is not None and cache is not None:
                db = 0
                for suffix in ("", "-wal", "-shm"):
                    p = Path(str(self.paths.db_path) + suffix)
                    if p.exists():
                        db += p.stat().st_size
                result = {"storage_bytes": storage, "cache_bytes": cache, "db_bytes": db}
        except Exception:  # noqa: BLE001 - never surface errors from housekeeping
            result = None
        finally:
            self.signals.finished.emit(result)


class VaultStats(QObject):
    """Owns the status-bar label's content.

    `label` -- the QLabel to keep up to date (the caller places it).
    `after` -- a signal (e.g. SelfHealer.finished) marking when the
    disk-size scan may begin.
    Call refresh_counts_soon() whenever the library may have changed,
    and stop() when the window closes.
    """

    def __init__(self, controller, gate: IdleGate, label: QLabel, after, parent=None):
        super().__init__(parent)
        self.controller = controller
        self._gate = gate
        self._label = label
        self._counts: dict | None = None
        self._sizes: dict | None = None
        self._scanned_item_total: int | None = None
        self._scan_enabled = False
        self._scan_running = False
        self._stopped = False
        self._cancel = threading.Event()
        self._signals = _Signals()
        self._signals.finished.connect(self._on_scan_finished)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)

        self._counts_timer = QTimer(self)
        self._counts_timer.setSingleShot(True)
        self._counts_timer.timeout.connect(self._refresh_counts)
        self._rescan_timer = QTimer(self)
        self._rescan_timer.setSingleShot(True)
        self._rescan_timer.timeout.connect(self._start_scan)

        after.connect(self._enable_scan)
        QTimer.singleShot(FALLBACK_START_MS, self._enable_scan)
        self._refresh_counts()

    # ------------------------------------------------------ lifecycle

    def stop(self):
        if self._stopped:
            return
        self._stopped = True
        self._cancel.set()
        self._counts_timer.stop()
        self._rescan_timer.stop()
        self._pool.waitForDone(3000)

    # --------------------------------------------------------- counts

    def refresh_counts_soon(self):
        if not self._stopped:
            self._counts_timer.start(COUNTS_DEBOUNCE_MS)

    def _refresh_counts(self):
        if self._stopped:
            return
        try:
            self._counts = self.controller.get_vault_counts()
        except Exception:  # noqa: BLE001
            return
        # The item total (trashed or not) is what changes the space used:
        # trashing keeps the files, emptying the Trash or importing doesn't.
        total = self._counts["media_count"]
        if self._scanned_item_total is not None and total != self._scanned_item_total:
            self._rescan_timer.start(RESCAN_DELAY_MS)  # restarts: waits for quiet
        self._render()

    # ------------------------------------------------------ disk size

    def _enable_scan(self):
        if self._scan_enabled or self._stopped:
            return
        self._scan_enabled = True
        self._start_scan()

    def _start_scan(self):
        if self._stopped or not self._scan_enabled:
            return
        if self._scan_running:
            self._rescan_timer.start(RESCAN_DELAY_MS)
            return
        self._scan_running = True
        # Remember what the vault looked like when this scan began, so a
        # change made mid-scan still triggers another one afterwards.
        if self._counts is not None:
            self._scanned_item_total = self._counts["media_count"]
        self._pool.start(_DiskWorker(
            self.controller.paths, self._gate.idle, self._cancel, self._signals,
        ))

    def _on_scan_finished(self, sizes):
        self._scan_running = False
        if self._stopped or sizes is None:
            return
        self._sizes = sizes
        self._render()
        self._refresh_counts()  # picks up any change that happened mid-scan

    # --------------------------------------------------------- render

    def _render(self):
        counts = self._counts
        if counts is None:
            return
        library = max(counts["media_count"] - counts["trash_count"], 0)
        parts = [f"{library:,} item{'s' if library != 1 else ''}"]
        if counts["trash_count"]:
            parts.append(f"{counts['trash_count']:,} in Trash")
        parts.append(f"{counts['tag_count']:,} tag{'s' if counts['tag_count'] != 1 else ''}")
        parts.append(
            f"{counts['collection_count']:,} collection{'s' if counts['collection_count'] != 1 else ''}"
        )
        tooltip = [f"Vault: {self.controller.paths.root}"]
        if self._sizes is not None:
            total = sum(self._sizes.values())
            parts.append(format_bytes(total))
            tooltip += [
                "",
                f"Reference files: {format_bytes(self._sizes['storage_bytes'])}",
                f"Thumbnails: {format_bytes(self._sizes['cache_bytes'])}",
                f"Catalog database: {format_bytes(self._sizes['db_bytes'])}",
                f"Total on disk: {format_bytes(total)}",
            ]
        self._label.setText("  ·  ".join(parts))
        self._label.setToolTip("\n".join(tooltip))
