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
RefVault database layer.

Owns the .refpack directory layout and the SQLite schema. All DB access
goes through RefVaultController, which is safe to call from the main
(GUI) thread. Ingestion workers do NOT touch sqlite directly -- they
hash/copy/thumbnail on a worker thread and hand a plain dict back to the
controller on the main thread via a Qt signal, which then does the
actual INSERT. This keeps sqlite3 usage confined to a single thread's
connection, avoiding "SQLite objects created in a thread can only be
used in that same thread" errors.

RefVaultController itself is a thin facade: schema/paths live in
db_schema.py, the open-vault lock in db_lock.py, and each table's
actual query logic in its own db_*.py repository (db_media, db_tags,
db_collections, db_trash, db_recent, db_maintenance), composed here as
self.media / self.tags / self.collections / self.trash / self.recent /
self.maintenance. Every method that previously lived directly on
RefVaultController is kept as a thin delegating wrapper below, so
existing call sites elsewhere in the app (self.controller.get_media_grid(...)
etc.) don't need to change at all.
"""
from __future__ import annotations

import datetime
import sqlite3
import time
from pathlib import Path

from db_schema import (
    SCHEMA_SQL, REFPACK_SCHEMA_VERSION, RefpackPaths, VaultVersionError,
    CorruptVaultError, repair_collection_media_fk, ensure_trashed_at_column,
    ensure_board_flip_column,
)
from db_lock import VaultLockedError, VaultLockAmbiguousError, VaultLock
from db_media import MediaRepository
from db_recent import RecentViewsRepository
from db_collections import CollectionRepository
from db_tags import TagRepository
from db_trash import TrashRepository
from db_state import StateRepository
from db_similar import SimilarRepository
from db_board import BoardRepository
from db_maintenance import (
    MaintenanceRepository,
    _list_backup_files, _restore_db_file, backup_is_sound, AUTO_BACKUP_MIN_INTERVAL_SECONDS,
)

# Re-exported for existing `from database import ...` call sites
# (mw_shared.py) -- see each module's docstring for
# where these actually live now.
__all__ = [
    "RefVaultController", "RefpackPaths",
    "VaultLockedError", "VaultLockAmbiguousError", "VaultVersionError",
    "CorruptVaultError",
]


class RefVaultController:
    """
    Main-thread owner of the sqlite3 connection for one open .refpack.
    All query building for search / batch tagging / grid pagination lives
    in the composed repositories (self.media, self.tags, self.collections,
    self.trash, self.recent, self.maintenance) so the UI layer never
    writes raw SQL.
    """

    def __init__(self, refpack_path: Path, force_unlock: bool = False):
        self.paths = RefpackPaths.from_root(refpack_path)
        self.paths.ensure_dirs()
        self._lock = VaultLock(self.paths.lock_path)
        self._lock.acquire(force=force_unlock)
        # Non-None only when _attempt_auto_recovery() below actually
        # had to kick in -- the UI layer (mw_shared's
        # open_vault_with_lock_handling) checks this right after a
        # successful open and tells the user what happened, since a
        # silent auto-restore that never surfaces would be its own
        # kind of confusing (files vanish with no explanation).
        self.auto_recovery_info: dict | None = None
        self.conn = sqlite3.connect(str(self.paths.db_path))
        self.conn.row_factory = sqlite3.Row
        try:
            # Checked before SCHEMA_SQL runs at all: a brand-new/empty
            # database file reads back user_version 0 here (SQLite's
            # default for a file with no PRAGMA ever set), which is
            # always <= REFPACK_SCHEMA_VERSION, so this only ever
            # trips for a *newer* library -- see VaultVersionError's
            # docstring for why that's unsafe to proceed past.
            on_disk_version = self.conn.execute("PRAGMA user_version").fetchone()[0]
            if on_disk_version > REFPACK_SCHEMA_VERSION:
                raise VaultVersionError(
                    f"This vault (library format {on_disk_version}) was last "
                    f"opened by a newer version of RefVault than this one, "
                    f"which only understands up to format "
                    f"{REFPACK_SCHEMA_VERSION}. Update the app before "
                    f"opening it again."
                )
            self._run_integrity_checks()
            ensure_trashed_at_column(self.conn)
            self.conn.executescript(SCHEMA_SQL)
            ensure_board_flip_column(self.conn)
            self.conn.execute(f"PRAGMA user_version = {REFPACK_SCHEMA_VERSION}")
            self.conn.commit()
            repair_collection_media_fk(self.conn)
        except VaultVersionError:
            # Not corruption -- a deliberately newer file that this
            # build genuinely can't understand. Auto-restoring past
            # that would be actively wrong (it would silently roll
            # back a library someone else has kept working in with a
            # newer build), so this one always propagates as-is with
            # no recovery attempt.
            self.conn.close()
            self._lock.release()
            raise
        except Exception as e:
            # Anything else here -- a failed quick_check/
            # integrity_check (CorruptVaultError, raised by
            # _run_integrity_checks above), "file is not a database",
            # "database disk image is malformed", or any other
            # exception while bringing the schema up to date -- is
            # treated as corruption and gets one automatic recovery
            # attempt from the newest sound backup before giving up.
            self.conn.close()
            recovered_conn = self._attempt_auto_recovery(e)
            if recovered_conn is None:
                self._lock.release()
                raise
            self.conn = recovered_conn

        self.media = MediaRepository(self)
        self.recent = RecentViewsRepository(self)
        self.collections = CollectionRepository(self)
        self.tags = TagRepository(self)
        self.trash = TrashRepository(self)
        self.maintenance = MaintenanceRepository(self)
        self.state = StateRepository(self)
        self.similar = SimilarRepository(self)
        self.board = BoardRepository(self)

    def _run_integrity_checks(self):
        """Raises CorruptVaultError if the database fails a check.
        `PRAGMA quick_check` runs on every open -- it's cheap, and
        catches most real corruption without the cost of a full scan.
        The slower `PRAGMA integrity_check` only runs when VaultLock
        just reclaimed a lock left behind by a crash or an unverified
        force-open (see db_lock.py's reclaimed_stale_lock): that's the
        one concrete signal something might actually be wrong, so
        it's the one case worth paying the extra time up front rather
        than letting a bad page show up later as a confusing query
        failure deep in the app instead of a clear one here."""
        result = self.conn.execute("PRAGMA quick_check(1)").fetchone()[0]
        if result != "ok":
            raise CorruptVaultError(f"quick_check reported: {result}")
        if self._lock.reclaimed_stale_lock:
            messages = [row[0] for row in self.conn.execute("PRAGMA integrity_check").fetchall()]
            if messages != ["ok"]:
                raise CorruptVaultError("integrity_check reported: " + "; ".join(messages))

    def _attempt_auto_recovery(self, original_error: Exception) -> sqlite3.Connection | None:
        """Best-effort recovery when the live database won't open
        cleanly: walks the snapshots in refpack/backups/ from newest to
        oldest and restores the first one that is itself sound, then
        reopens from that. A snapshot only counts as sound if it passes
        a full integrity_check (checked *before* it replaces anything),
        so a backup that was made from an already-damaged database, or
        one that was damaged by a sync glitch, is skipped in favour of
        the next older one instead of being trusted blindly.

        Returns the new connection on success, or None if no backup
        is usable -- the caller then re-raises the *original* error
        rather than one about the recovery attempt itself, since that's
        the one that actually explains what the user is seeing.

        Deliberately doesn't touch self._lock: the caller already owns
        deciding whether to release it (on failure) or keep it (on
        success, since this process is still the one with the vault
        open either way)."""
        skipped = 0
        for backup in _list_backup_files(self.paths.backup_dir):
            if not backup_is_sound(backup, full=True):
                skipped += 1
                continue
            try:
                conn = _restore_db_file(self.paths, backup)
                if conn.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                    conn.close()
                    skipped += 1
                    continue
            except Exception:
                skipped += 1
                continue
            self.auto_recovery_info = {
                "restored_from": backup,
                "restored_at": datetime.datetime.fromtimestamp(backup.stat().st_mtime),
                "original_error": str(original_error),
                "skipped_backups": skipped,
            }
            return conn
        return None

    def _maybe_auto_backup(self):
        """Best-effort, verified safety-net backup on every clean close (window
        close, vault switch, app quit) -- see close() below. Throttled
        by AUTO_BACKUP_MIN_INTERVAL_SECONDS, keyed off the newest
        existing backup's own mtime rather than a separately-tracked
        timestamp, so repeatedly opening/closing the app in a short
        session doesn't spam refpack/backups/ with near-identical
        snapshots. Swallows its own failures: a full disk or a
        read-only backups folder is a real problem worth knowing about
        eventually, but it must never be the reason closing the app
        fails or hangs."""
        try:
            backups = _list_backup_files(self.paths.backup_dir)
            if backups:
                age_seconds = time.time() - backups[0].stat().st_mtime
                if age_seconds < AUTO_BACKUP_MIN_INTERVAL_SECONDS:
                    return
            self.maintenance.create_backup()
        except Exception:
            pass

    def close(self):
        self._maybe_auto_backup()
        self.conn.close()
        self._lock.release()

    def touch_lock(self):
        """Delegates to VaultLock.touch() -- see its docstring. Called
        periodically by a QTimer in main.py while this vault is open."""
        self._lock.touch()

    # ------------------------------------------------- media (db_media)

    def media_exists(self, media_id: str) -> bool:
        return self.media.media_exists(media_id)

    def insert_media(self, record: dict):
        return self.media.insert_media(record)

    def delete_selected_assets(self, media_ids: list[str]):
        return self.media.delete_selected_assets(media_ids)

    def cycle_star(self, media_ids: list[str]) -> dict[str, int]:
        return self.media.cycle_star(media_ids)

    def set_star(self, media_ids: list[str], value: int):
        return self.media.set_star(media_ids, value)

    def get_media_grid(self, **kwargs) -> list[dict]:
        return self.media.get_media_grid(**kwargs)

    def count_media_grid(self, **kwargs) -> int:
        return self.media.count_media_grid(**kwargs)

    # ---------------------------------------------- recent (db_recent)

    def record_view(self, media_id: str):
        return self.recent.record_view(media_id)

    def get_recently_viewed(self, limit: int = 300) -> list[dict]:
        return self.recent.get_recently_viewed(limit)

    # ------------------------------------------- collections (db_collections)

    def create_collection(self, name: str) -> int:
        return self.collections.create_collection(name)

    def rename_collection(self, collection_id: int, new_name: str) -> bool:
        return self.collections.rename_collection(collection_id, new_name)

    def delete_collection(self, collection_id: int):
        return self.collections.delete_collection(collection_id)

    def get_all_collections(self) -> list[dict]:
        return self.collections.get_all_collections()

    def add_media_to_collection(self, media_ids: list[str], collection_id: int):
        return self.collections.add_media_to_collection(media_ids, collection_id)

    def remove_media_from_collection(self, media_ids: list[str], collection_id: int):
        return self.collections.remove_media_from_collection(media_ids, collection_id)

    def get_media_collections(self, media_id: str) -> list[str]:
        return self.collections.get_media_collections(media_id)

    # --------------------------------------------------- tags (db_tags)

    def create_tag(self, name: str) -> int:
        return self.tags.create_tag(name)

    def set_tag_color(self, tag_name: str, color: str | None):
        return self.tags.set_tag_color(tag_name, color)

    def batch_tag_media(self, media_ids: list[str], add_tags: list[str], remove_tags: list[str]):
        return self.tags.batch_tag_media(media_ids, add_tags, remove_tags)

    def get_all_tags(self) -> list[dict]:
        return self.tags.get_all_tags()

    def get_tag_tree(self) -> list[dict]:
        return self.tags.get_tag_tree()

    def count_media_for_tag_prefix(self, path: str) -> int:
        return self.tags.count_media_for_tag_prefix(path)

    def delete_tag_branch(self, path: str):
        return self.tags.delete_tag_branch(path)

    def rename_tag_branch(self, old_path: str, new_path: str):
        return self.tags.rename_tag_branch(old_path, new_path)

    def get_media_tags(self, media_id: str) -> list[str]:
        return self.tags.get_media_tags(media_id)

    # ----------------------------------------------- trash (db_trash)

    def trash_media(self, media_ids: list[str]):
        return self.trash.trash_media(media_ids)

    def restore_from_trash(self, media_ids: list[str]):
        return self.trash.restore_from_trash(media_ids)

    def get_trash_items(self) -> list[dict]:
        return self.trash.get_trash_items()

    def get_trash_count(self) -> int:
        return self.trash.get_trash_count()

    def empty_trash(self):
        return self.trash.empty_trash()

    # ------------------------------------------- maintenance (db_maintenance)

    def list_all_media_files(self) -> list[dict]:
        return self.maintenance.list_all_media_files()

    def list_media_for_prefetch(self) -> list[dict]:
        return self.maintenance.list_media_for_prefetch()

    def get_vault_counts(self) -> dict:
        return self.maintenance.get_vault_counts()

    # --------------------------------------- undo state (db_state)

    def snapshot_state(self, media_ids: list[str], **scope) -> dict:
        return self.state.snapshot(media_ids, **scope)

    def apply_state(self, snap: dict):
        return self.state.apply(snap)

    # ------------------------------------ similar images (db_similar)

    def get_media_rows(self, media_ids: list[str]) -> list[dict]:
        return self.similar.get_media_rows(media_ids)
