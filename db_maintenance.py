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
Vault upkeep repository: item counts, the list for prefetch, and the automatic local
backup system (verified snapshots; used for automatic recovery when the
catalog database is corrupt, see database.py).
"""
from __future__ import annotations

import datetime
import shutil
import sqlite3
from pathlib import Path

from db_base import _Repo
from db_schema import (
    SCHEMA_SQL, REFPACK_SCHEMA_VERSION, RefpackPaths, repair_collection_media_fk,
    ensure_trashed_at_column, ensure_board_flip_column,
)

# Floor on how often RefVaultController.close() will make an automatic
# safety-net backup (see database.py's _maybe_auto_backup), keyed off
# the newest existing backup's mtime rather than a separately-tracked
# timestamp. Opening and closing the app repeatedly in a short session
# (e.g. quickly switching vaults back and forth) shouldn't spam
# refpack/backups/ with near-identical snapshots.
AUTO_BACKUP_MIN_INTERVAL_SECONDS = 60 * 60

# How many pre-restore safety snapshots (see _restore_db_file) are
# kept before older ones are pruned. This is a rare, crash-adjacent
# event, not routine churn like the backup retention tiers below -- a
# handful is plenty to allow looking at "what was live right before
# the last automatic/manual restore" without the folder growing
# unbounded.
MAX_PRERESTORE_SNAPSHOTS = 5

# Retention tiers for automatic backup thinning (see
# _select_backups_to_prune), deliberately similar in spirit to macOS
# Time Machine: every backup less than a day old is left untouched, so
# a burst of normal use never loses granularity for what just
# happened. Beyond a day, only the single newest backup per calendar
# day survives, for up to this many days; beyond that, only the single
# newest per ISO week survives, indefinitely. This is what actually
# answers "the vault sits untouched for months, then gets reopened and
# used heavily for a week" -- a recent burst of daily backups thins
# itself down to one-per-day without displacing the older, sparser
# history from before it, because thinning happens *within* each time
# bucket independently rather than by a flat "keep the newest N"
# recency rank (which is what this replaces).
BACKUP_DAILY_TIER_MAX_AGE_DAYS = 30

# Hard ceiling on total backups regardless of the tiering above -- a
# backstop against unbounded growth over years of continuous use (at
# one survivor per week beyond the daily tier, ordinary use shouldn't
# come anywhere near this; it exists purely so nothing is truly
# unbounded), not something the tiering above is expected to reach
# under normal circumstances.
MAX_TOTAL_BACKUPS = 500


def _list_backup_files(backup_dir: Path) -> list[Path]:
    """Backup snapshots under `backup_dir`, newest first by mtime.
    Pure filesystem helper with no DB/repo dependency, unlike
    MaintenanceRepository.list_backups() -- needed by
    RefVaultController itself (database.py's _attempt_auto_recovery
    and _maybe_auto_backup), which has to consult the backup list
    before a repository (or in one case, even a working connection)
    exists yet."""
    if not backup_dir.exists():
        return []
    return sorted(backup_dir.glob("library_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)


def backup_is_sound(path: Path, full: bool = True) -> bool:
    """True if the SQLite file at `path` passes an integrity check.

    `full=True` runs PRAGMA integrity_check (thorough, used before
    trusting a backup as the live database); `full=False` runs the
    cheaper quick_check (used right after writing a backup, where the
    wait happens at app close). Opened read-only and immutable so
    checking a backup can never alter it or leave -wal/-shm files
    behind -- backups never change after they're written."""
    try:
        conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error:
        return False
    try:
        pragma = "PRAGMA integrity_check" if full else "PRAGMA quick_check"
        return [row[0] for row in conn.execute(pragma).fetchall()] == ["ok"]
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def _restore_db_file(paths: RefpackPaths, source_path: Path) -> sqlite3.Connection:
    """Copies `source_path` over paths.db_path and reopens it, brought
    up to the current schema version -- the actual file-level work
    behind RefVaultController._attempt_auto_recovery() (automatic,
    when the live file won't open at all).

    Before overwriting, whatever's currently at paths.db_path (if
    anything) is moved aside into backups/ as a "prerestore" snapshot
    rather than being silently discarded -- if a restore was triggered
    by a false alarm, or the chosen backup turns out to be the wrong
    one, the file that was actually live a moment ago is still
    recoverable rather than gone.
    """
    for suffix in ("-wal", "-shm"):
        Path(str(paths.db_path) + suffix).unlink(missing_ok=True)
    if paths.db_path.exists():
        preserved = paths.backup_dir / f"prerestore_{datetime.datetime.now():%Y%m%d_%H%M%S_%f}.db"
        try:
            paths.backup_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(paths.db_path), str(preserved))
        except OSError:
            pass  # best-effort -- a failed safety copy shouldn't block the restore itself
        else:
            _prune_old_prerestore_snapshots(paths.backup_dir)
    shutil.copy2(source_path, paths.db_path)
    conn = sqlite3.connect(str(paths.db_path))
    conn.row_factory = sqlite3.Row
    ensure_trashed_at_column(conn)
    conn.executescript(SCHEMA_SQL)
    ensure_board_flip_column(conn)
    conn.execute(f"PRAGMA user_version = {REFPACK_SCHEMA_VERSION}")
    conn.commit()
    repair_collection_media_fk(conn)
    return conn


def _select_backups_to_prune(entries: list[dict], now: datetime.datetime | None = None) -> list[Path]:
    """Given list_backups()'s newest-first entries ({"path",
    "created_at", "size_bytes"}), decides which backup files to delete
    under the tiered retention policy described at
    BACKUP_DAILY_TIER_MAX_AGE_DAYS/MAX_TOTAL_BACKUPS above. Pure
    function -- no filesystem/DB access -- so the policy itself can be
    exercised directly without needing real backup files on disk; see
    _prune_old_backups for the actual disk I/O that uses this.

    Entries less than a day old are always kept outright. Older
    entries are grouped into either a daily bucket (calendar date, for
    up to BACKUP_DAILY_TIER_MAX_AGE_DAYS) or a weekly bucket (ISO
    year+week, beyond that); within each bucket only the single newest
    entry survives, since `entries` arrives newest-first and buckets
    are filled in that same order, so the first entry seen for a given
    bucket is always its newest. A final MAX_TOTAL_BACKUPS cap is then
    applied to whatever tiering chose to keep, oldest-first, as a
    backstop against unbounded growth."""
    now = now or datetime.datetime.now()
    kept: list[dict] = []
    to_prune: list[Path] = []
    seen_buckets: set = set()
    for entry in entries:
        age_days = (now - entry["created_at"]).total_seconds() / 86400
        if age_days < 1:
            kept.append(entry)
            continue
        if age_days < BACKUP_DAILY_TIER_MAX_AGE_DAYS:
            bucket = ("day", entry["created_at"].date())
        else:
            iso = entry["created_at"].isocalendar()
            bucket = ("week", iso[0], iso[1])
        if bucket in seen_buckets:
            to_prune.append(entry["path"])
            continue
        seen_buckets.add(bucket)
        kept.append(entry)
    if len(kept) > MAX_TOTAL_BACKUPS:
        # `kept` is still newest-first (built by walking `entries` in
        # that order and only ever appending), so this slice is
        # exactly the oldest survivors of tiering, over the cap.
        to_prune.extend(entry["path"] for entry in kept[MAX_TOTAL_BACKUPS:])
    return to_prune


def _prune_old_prerestore_snapshots(backup_dir: Path, keep: int = MAX_PRERESTORE_SNAPSHOTS):
    snapshots = sorted(backup_dir.glob("prerestore_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in snapshots[keep:]:
        p.unlink(missing_ok=True)


class MaintenanceRepository(_Repo):

    def list_all_media_files(self) -> list[dict]:
        """{id, file_ext, original_filename} for every media row,
        trashed or not -- used by self_heal.py's thumbnail check and
        orphan-file cleanup, which need to know about every file
        that's *supposed* to exist on disk regardless of which view
        would currently show it."""
        rows = self.conn.execute(
            "SELECT id, file_ext, original_filename FROM media"
        ).fetchall()
        return [dict(r) for r in rows]

    def list_media_for_prefetch(self) -> list[dict]:
        """{id, file_ext, file_size} for every item not in the Trash,
        newest first -- the queue prefetch.py reads through in the
        background so the original files are already local (e.g. cached
        by a cloud drive) by the time one is opened."""
        rows = self.conn.execute(
            "SELECT id, file_ext, file_size FROM media "
            "WHERE trashed_at IS NULL ORDER BY date_added DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_vault_counts(self) -> dict:
        """Item/tag/collection counts only -- a handful of fast
        SELECT COUNT(*)s, safe to call on the GUI thread even for a
        huge vault. (The on-disk size is measured separately, lazily and
        only while idle -- see vault_stats.py.)"""
        media_count = self.conn.execute("SELECT COUNT(*) AS c FROM media").fetchone()["c"]
        trash_count = self._db.trash.get_trash_count()
        collection_count = self.conn.execute("SELECT COUNT(*) AS c FROM collections").fetchone()["c"]
        tag_count = self.conn.execute("SELECT COUNT(*) AS c FROM tags").fetchone()["c"]
        return {
            "media_count": media_count,
            "trash_count": trash_count,
            "collection_count": collection_count,
            "tag_count": tag_count,
        }

    def backup_database(self, dest_path: Path):
        """Safely copies the live library.db to `dest_path` using
        sqlite3's own backup API, which correctly folds in whatever's
        still sitting in the WAL file rather than a plain file copy
        that could miss recently-committed pages. Only the catalog
        (media rows, tags, collections, etc) is backed up this way --
        the actual image/video files in storage/ are untouched and
        aren't part of this backup."""
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_conn = sqlite3.connect(str(dest_path))
        try:
            self.conn.backup(dest_conn)
        finally:
            dest_conn.close()

    def create_backup(self) -> Path:
        """Snapshots the live database into refpack/backups/ under a
        timestamped name, *verifies the snapshot*, and only then thins
        old backups under the tiered retention policy (see
        _select_backups_to_prune / BACKUP_DAILY_TIER_MAX_AGE_DAYS /
        MAX_TOTAL_BACKUPS above). A snapshot that fails verification
        (e.g. the live database was already damaged) is deleted and
        raises, so a bad backup can neither stand in for a good one nor
        cause good older ones to be pruned. Lives inside the refpack
        itself -- the same folder that's presumably already synced as a
        whole (e.g. via Google Drive)."""
        dest = self.paths.backup_dir / f"library_{datetime.datetime.now():%Y%m%d_%H%M%S_%f}.db"
        self.backup_database(dest)
        if not backup_is_sound(dest, full=False):
            dest.unlink(missing_ok=True)
            raise RuntimeError("backup failed verification and was discarded")
        self._prune_old_backups()
        return dest

    def list_backups(self) -> list[dict]:
        """Backups under refpack/backups/, newest first. Pure filesystem
        work (stat() on however many backup files exist, which is a
        small, bounded number thanks to _prune_old_backups), so it's
        fine to call on the GUI thread."""
        entries = []
        for p in self.paths.backup_dir.glob("library_*.db"):
            try:
                stat = p.stat()
            except OSError:
                continue
            entries.append({
                "path": p,
                "created_at": datetime.datetime.fromtimestamp(stat.st_mtime),
                "size_bytes": stat.st_size,
            })
        entries.sort(key=lambda e: e["created_at"], reverse=True)
        return entries

    def _prune_old_backups(self):
        for path in _select_backups_to_prune(self.list_backups()):
            path.unlink(missing_ok=True)
