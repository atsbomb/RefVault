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
Self-heal: quiet background housekeeping that runs while a vault is open,
so the user never has to babysit the vault.

Currently covers two checks:

  * Thumbnails -- any item whose cache/ thumbnail is missing, empty or
    unreadable is regenerated from its original in storage/.
  * Orphan files -- files in storage/ or cache/ that no library item
    (trashed ones included) refers to are deleted, e.g. leftovers of a
    crash mid-import or of a file that was locked when its item was
    permanently deleted.

It only works while the app is idle, so it never competes with real use
(see IdleGate below, which vault_stats.py shares):

  * The worker thread does one small unit of work (one thumbnail, one
    directory, ...) and then waits for the idle flag before the next
    one, so when the user comes back it stops within a single unit.
  * It starts START_DELAY_MS after the vault opens, so opening and
    first paint are never affected, and runs once per vault open.

Threading rules (same as the rest of the app): the worker only does
filesystem/PIL work and never touches the sqlite3 connection, which
belongs to the GUI thread. The media list is read on the GUI thread
before the worker starts, and the final orphan deletion is also done
on the GUI thread, re-checking the database right before each file is
removed -- see _delete_orphans_tick.

Nothing here ever raises into the UI. If something fails, it quietly
tries again at the next vault open. The only visible sign is a short
status-bar message when something was actually fixed.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from PIL import Image, UnidentifiedImageError
from PySide6.QtCore import QEvent, QObject, QRunnable, QThreadPool, QTimer, Signal
from PySide6.QtWidgets import QApplication

from ingest import regenerate_thumbnail

START_DELAY_MS = 8000
IDLE_SECONDS = 3.0
IDLE_POLL_MS = 1000

# A file must be at least this old before it can be treated as an
# orphan. Import writes the file to storage/ *before* its database row
# exists, so a brand-new file with no row is usually an import in
# flight, not a leftover.
ORPHAN_MIN_AGE_SECONDS = 24 * 60 * 60

DELETE_CHUNK = 25
DELETE_TICK_MS = 100

_INPUT_EVENTS = frozenset({
    QEvent.MouseMove, QEvent.MouseButtonPress, QEvent.MouseButtonRelease,
    QEvent.KeyPress, QEvent.Wheel,
    QEvent.TouchBegin, QEvent.TouchUpdate,
})


def _is_thumbnail_broken(cache_path: Path) -> bool:
    if not cache_path.exists():
        return True
    try:
        with Image.open(cache_path) as img:
            img.verify()
        return False
    except (UnidentifiedImageError, OSError):
        return True


def _orphan_candidate_id(path: Path) -> str:
    """The media id a storage/ or cache/ file belongs to: its name
    without extension, minus the "_scrub" suffix on filmstrip sprites."""
    stem = path.stem
    if stem.endswith("_scrub"):
        stem = stem[: -len("_scrub")]
    return stem


def wait_until_idle(idle: threading.Event, cancel: threading.Event) -> bool:
    """For worker threads: blocks until the app is idle. False means the
    job was cancelled and should stop."""
    while not idle.is_set():
        if cancel.is_set():
            return False
        idle.wait(0.5)
    return not cancel.is_set()


class IdleGate(QObject):
    """Tells background jobs when it's OK to work.

    An application-wide event filter notes the last mouse/keyboard/
    wheel/touch input. A 1s timer turns that into the `idle` flag (a
    threading.Event, so worker threads can wait on it): set when
    there's been no input for IDLE_SECONDS and `is_busy()` (e.g. an
    import in progress) is False, cleared the moment either stops
    being true. One gate is shared by every background job so they all
    agree on what "idle" means.
    """

    def __init__(self, is_busy, parent=None):
        super().__init__(parent)
        self._is_busy = is_busy
        self.idle = threading.Event()
        self._last_input = time.monotonic()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._update)
        self._running = False

    def start(self):
        if self._running:
            return
        self._running = True
        self._last_input = time.monotonic()
        QApplication.instance().installEventFilter(self)
        self._timer.start(IDLE_POLL_MS)

    def stop(self):
        if not self._running:
            return
        self._running = False
        self._timer.stop()
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)

    def eventFilter(self, obj, event):  # noqa: N802 - Qt override
        if event.type() in _INPUT_EVENTS:
            self._last_input = time.monotonic()
            if self.idle.is_set():
                self.idle.clear()
        return False

    def _update(self):
        if time.monotonic() - self._last_input >= IDLE_SECONDS and not self._is_busy():
            self.idle.set()
        else:
            self.idle.clear()


class _Signals(QObject):
    thumbnails_repaired = Signal(int)
    orphans_found = Signal(object)   # list[Path]
    finished = Signal()


class _HealWorker(QRunnable):
    def __init__(self, paths, rows: list[dict], known_ids: set[str],
                 idle: threading.Event, cancel: threading.Event, signals: _Signals):
        super().__init__()
        self.paths = paths
        self.rows = rows
        self.known_ids = known_ids
        self.idle = idle
        self.cancel = cancel
        self.signals = signals
        self.setAutoDelete(True)

    def _wait_idle(self) -> bool:
        return wait_until_idle(self.idle, self.cancel)

    def run(self):
        try:
            repaired = self._heal_thumbnails()
            if repaired:
                self.signals.thumbnails_repaired.emit(repaired)
            if not self.cancel.is_set():
                orphans = self._find_orphans()
                if orphans:
                    self.signals.orphans_found.emit(orphans)
        except Exception:  # noqa: BLE001 - self-heal must never surface errors
            pass
        finally:
            self.signals.finished.emit()

    def _heal_thumbnails(self) -> int:
        repaired = 0
        for row in self.rows:
            if not self._wait_idle():
                break
            cache_path = self.paths.cache_path(row["id"])
            if not _is_thumbnail_broken(cache_path):
                continue
            storage_path = self.paths.storage_path(row["id"], row["file_ext"])
            if not storage_path.exists():
                continue  # nothing to rebuild from; leave the item alone
            # Build next to the real file and swap it in, so the grid
            # never reads a half-written thumbnail.
            tmp_path = cache_path.with_name(f"{cache_path.stem}.heal{cache_path.suffix}")
            try:
                tmp_path.unlink(missing_ok=True)
                cache_path.unlink(missing_ok=True)
                if regenerate_thumbnail(storage_path, tmp_path, row["file_ext"]) and tmp_path.exists():
                    os.replace(tmp_path, cache_path)
                    repaired += 1
            except OSError:
                pass
            finally:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
        return repaired

    def _find_orphans(self) -> list[Path]:
        orphans: list[Path] = []
        now = time.time()
        seen = 0
        for base_dir in (self.paths.storage_dir, self.paths.cache_dir):
            if not base_dir.exists():
                continue
            for dirpath, _dirnames, filenames in os.walk(base_dir):
                if not self._wait_idle():
                    return []
                for name in filenames:
                    seen += 1
                    if seen % 500 == 0 and not self._wait_idle():
                        return []
                    path = Path(dirpath) / name
                    if _orphan_candidate_id(path) in self.known_ids:
                        continue
                    try:
                        age = now - path.stat().st_mtime
                    except OSError:
                        continue
                    if age >= ORPHAN_MIN_AGE_SECONDS:
                        orphans.append(path)
        return orphans


class SelfHealer(QObject):
    """One per open vault window. Call start() once the window is up
    (it applies its own start delay) and stop() when the window closes.

    `gate` -- the shared IdleGate deciding when background work may run.
    `notify` -- callable taking a short message, for the status bar.
    `thumbnails_repaired` -- emitted on the GUI thread so the grid can
    drop any stale/"still loading" thumbnail state and repaint.
    `finished` -- emitted once the worker is done (or never got going),
    so other idle jobs can queue up behind it instead of competing for
    the disk at the same time.
    """

    thumbnails_repaired = Signal(int)
    finished = Signal()

    def __init__(self, controller, gate: IdleGate, notify, parent=None):
        super().__init__(parent)
        self.controller = controller
        self._gate = gate
        self._notify = notify
        self._cancel = threading.Event()
        self._signals = _Signals()
        self._signals.thumbnails_repaired.connect(self._on_thumbnails_repaired)
        self._signals.orphans_found.connect(self._on_orphans_found)
        self._signals.finished.connect(self.finished)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._started = False
        self._stopped = False
        self._repaired = 0
        self._removed = 0
        self._pending_orphans: list[Path] = []

    # ------------------------------------------------------ lifecycle

    def start(self):
        QTimer.singleShot(START_DELAY_MS, self._begin)

    def stop(self):
        if self._stopped:
            return
        self._stopped = True
        self._cancel.set()  # the worker notices within its 0.5s wait
        self._pool.waitForDone(3000)

    def _begin(self):
        if self._started or self._stopped:
            return
        self._started = True
        try:
            rows = self.controller.list_all_media_files()
        except Exception:  # noqa: BLE001
            self.finished.emit()
            return
        if not rows:
            # No items at all: either a brand-new vault, or a library.db
            # that was lost/reset while the originals are still in
            # storage/. In the second case every file would look like an
            # "orphan", so there is nothing safe to clean up here.
            self.finished.emit()
            return
        known_ids = {r["id"] for r in rows}
        self._pool.start(_HealWorker(
            self.controller.paths, rows, known_ids,
            self._gate.idle, self._cancel, self._signals,
        ))

    # ---------------------------------------------------- GUI-side steps

    def _on_thumbnails_repaired(self, count: int):
        self._repaired += count
        self.thumbnails_repaired.emit(count)
        self._maybe_announce()

    def _on_orphans_found(self, paths: list[Path]):
        # Sanity limit: a handful of leftovers is normal; far more
        # unrecognised files than the library has items means the
        # database, not the files, is what's wrong (restored from an old
        # copy, partly reset, sync conflict...). Never delete in that case.
        try:
            known_count = len(self.controller.list_all_media_files())
        except Exception:  # noqa: BLE001
            return
        if len(paths) > max(50, known_count):
            self._pending_orphans = []
            self._notify(
                f"Vault self-check found {len(paths)} files the library doesn't "
                f"know about and left them untouched."
            )
            return
        self._pending_orphans = list(paths)
        QTimer.singleShot(DELETE_TICK_MS, self._delete_orphans_tick)

    def _delete_orphans_tick(self):
        """Deletes orphans a small chunk at a time on the GUI thread,
        only while idle. The database is re-read for every chunk and the
        file's age re-checked right before removal, so a file that has
        meanwhile been (re)imported is never deleted."""
        if self._stopped:
            return
        if not self._pending_orphans:
            self._maybe_announce()
            return
        if not self._gate.idle.is_set():
            QTimer.singleShot(IDLE_POLL_MS, self._delete_orphans_tick)
            return
        try:
            known_ids = {r["id"] for r in self.controller.list_all_media_files()}
        except Exception:  # noqa: BLE001
            return
        chunk = self._pending_orphans[:DELETE_CHUNK]
        del self._pending_orphans[:DELETE_CHUNK]
        now = time.time()
        for path in chunk:
            try:
                if _orphan_candidate_id(path) in known_ids:
                    continue
                if now - path.stat().st_mtime < ORPHAN_MIN_AGE_SECONDS:
                    continue
                path.unlink()
                self._removed += 1
            except OSError:
                pass  # locked or already gone -- the next vault open retries
        QTimer.singleShot(DELETE_TICK_MS, self._delete_orphans_tick)

    def _maybe_announce(self):
        if self._pending_orphans:
            return
        parts = []
        if self._repaired:
            parts.append(f"repaired {self._repaired} thumbnail(s)")
        if self._removed:
            parts.append(f"removed {self._removed} leftover file(s)")
        if parts:
            self._notify("Vault self-check: " + " and ".join(parts) + ".")
            self._repaired = 0
            self._removed = 0
