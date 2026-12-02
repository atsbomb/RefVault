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
Media prefetch: quietly reads each media file in the vault once, in the
background, so that opening a preview isn't the first time the file is
touched.

Why: when a vault lives on a cloud drive (e.g. Google Drive mounted as
G:), a file that hasn't been opened on this machine yet is only a
placeholder -- the first read makes the drive download it, so the first
double-click on an item stalls until that finishes. Thumbnails don't
have this problem because they're small and already loaded up front.
Reading the original once (and throwing the bytes away) is enough to
make the drive fetch and cache it locally, so by the time you open it
the data is already on disk. Nothing is kept in memory.

It follows the same rules as the other background upkeep (see
self_heal.py):

  * Idle only. Reads happen on a worker thread that waits for the
    shared IdleGate before every chunk, so it stops within one chunk
    of you touching the app, and never runs during an import.
  * Late. It starts after the self-heal pass has finished, so the two
    never compete for the disk/network.
  * Sensible order. Whatever is currently shown in the grid first (the
    items you're most likely to open), then everything else, newest
    first.
  * Once per file. Which files have been read is remembered per vault
    in a small file under this computer's local app-data folder (never
    inside the vault itself, since the cache it describes is specific
    to this machine and the vault may be synced). Entries expire after
    RECHECK_AFTER_DAYS, in case the drive has since evicted its copy.
  * Gentle on huge files. A file bigger than WHOLE_FILE_LIMIT only has
    its first HEAD_BYTES and last TAIL_BYTES read -- enough for a video
    to start playing -- rather than pulling many gigabytes through the
    drive's cache.

The worker is a plain daemon thread rather than a QThreadPool job: a
read of a not-yet-downloaded file can block until the download is done,
and a pool task would make the app wait for that when closing. It only
does filesystem work and never touches the sqlite3 connection (the
queue is built on the GUI thread first), and it never raises into the UI.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path

from PySide6.QtCore import QObject, QStandardPaths, QTimer

from self_heal import IdleGate, wait_until_idle

CHUNK_BYTES = 1024 * 1024
WHOLE_FILE_LIMIT = 200 * 1024 * 1024
HEAD_BYTES = 16 * 1024 * 1024
TAIL_BYTES = 4 * 1024 * 1024
RECHECK_AFTER_DAYS = 30
SAVE_EVERY = 100          # files between progress saves
FALLBACK_START_MS = 90_000  # if the self-heal pass never reports back


def default_state_dir() -> Path:
    base = QStandardPaths.writableLocation(QStandardPaths.AppLocalDataLocation)
    return Path(base) / "prefetch"


def _state_path(state_dir: Path, vault_root: Path) -> Path:
    key = hashlib.sha1(str(vault_root).lower().encode("utf-8")).hexdigest()[:16]
    return state_dir / f"{key}.json"


def _load_state(path: Path) -> dict[str, float]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        warmed = data.get("warmed", {})
        return {str(k): float(v) for k, v in warmed.items()}
    except (OSError, ValueError, AttributeError):
        return {}


def _save_state(path: Path, warmed: dict[str, float]):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": 1, "warmed": warmed}), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass  # losing progress only means re-reading some files next time


def _read_through(path: Path, size: int, idle: threading.Event,
                  cancel: threading.Event) -> bool | None:
    """Reads (and discards) the file, pausing for idleness between
    chunks. True = done, False = unreadable, None = cancelled."""
    buf = bytearray(CHUNK_BYTES)
    try:
        with open(path, "rb", buffering=0) as f:
            def pump(limit: int) -> bool:
                remaining = limit
                while remaining > 0:
                    if not wait_until_idle(idle, cancel):
                        return False
                    n = f.readinto(memoryview(buf)[: min(CHUNK_BYTES, remaining)])
                    if not n:
                        break
                    remaining -= n
                return True

            if size <= WHOLE_FILE_LIMIT:
                return True if pump(size or WHOLE_FILE_LIMIT) else None
            if not pump(HEAD_BYTES):
                return None
            f.seek(max(size - TAIL_BYTES, HEAD_BYTES))
            return True if pump(TAIL_BYTES) else None
    except OSError:
        return False


class _PrefetchRun:
    """One background pass, on its own daemon thread."""

    def __init__(self, paths, queue: list[tuple[str, str, int]], warmed: dict[str, float],
                 state_file: Path, idle: threading.Event, cancel: threading.Event):
        self.paths = paths
        self.queue = queue
        self.warmed = warmed
        self.state_file = state_file
        self.idle = idle
        self.cancel = cancel
        self.thread = threading.Thread(target=self._run, name="refvault-prefetch", daemon=True)

    def start(self):
        self.thread.start()

    def _run(self):
        done_since_save = 0
        try:
            for media_id, ext, size in self.queue:
                if not wait_until_idle(self.idle, self.cancel):
                    break
                path = self.paths.storage_path(media_id, ext)
                result = _read_through(path, size, self.idle, self.cancel)
                if result is None:
                    break  # cancelled mid-file: don't record it
                if result:
                    self.warmed[media_id] = time.time()
                    done_since_save += 1
                    if done_since_save >= SAVE_EVERY:
                        _save_state(self.state_file, self.warmed)
                        done_since_save = 0
        except Exception:  # noqa: BLE001 - housekeeping must never surface errors
            pass
        finally:
            if done_since_save:
                _save_state(self.state_file, self.warmed)


class MediaPrefetcher(QObject):
    """One per open vault window.

    `gate` -- the shared IdleGate deciding when background work may run.
    `priority_ids` -- callable returning the ids currently shown in the
    grid (called on the GUI thread), which are read first.
    `after` -- a signal (e.g. SelfHealer.finished) marking when to begin.
    `state_dir` -- where the "already read" record lives; defaults to
    this computer's local app-data folder.
    """

    def __init__(self, controller, gate: IdleGate, priority_ids, after,
                 state_dir: Path | None = None, parent=None):
        super().__init__(parent)
        self.controller = controller
        self._gate = gate
        self._priority_ids = priority_ids
        self._state_dir = state_dir
        self._cancel = threading.Event()
        self._run: _PrefetchRun | None = None
        self._started = False
        self._stopped = False
        after.connect(self._begin)
        QTimer.singleShot(FALLBACK_START_MS, self._begin)

    def stop(self):
        if self._stopped:
            return
        self._stopped = True
        self._cancel.set()
        if self._run is not None:
            self._run.thread.join(timeout=1.0)  # daemon: never blocks quit

    def _begin(self):
        if self._started or self._stopped:
            return
        self._started = True
        try:
            rows = self.controller.list_media_for_prefetch()
            priority = list(self._priority_ids())
        except Exception:  # noqa: BLE001
            return
        by_id = {r["id"]: r for r in rows}
        state_file = _state_path(self._state_dir or default_state_dir(), self.controller.paths.root)
        cutoff = time.time() - RECHECK_AFTER_DAYS * 86400
        # Keep only still-valid entries (also prunes deleted items).
        warmed = {k: v for k, v in _load_state(state_file).items() if k in by_id}

        order: list[str] = []
        seen: set[str] = set()
        for media_id in priority + [r["id"] for r in rows]:  # rows: newest first
            if media_id in by_id and media_id not in seen:
                seen.add(media_id)
                order.append(media_id)
        queue = [
            (i, by_id[i]["file_ext"], by_id[i]["file_size"])
            for i in order
            if warmed.get(i, 0) < cutoff
        ]
        if not queue:
            _save_state(state_file, warmed)
            return
        self._run = _PrefetchRun(
            self.controller.paths, queue, warmed, state_file, self._gate.idle, self._cancel,
        )
        self._run.start()
