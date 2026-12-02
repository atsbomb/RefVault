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
RefVault's .refpack schema and on-disk layout.

Pure/static: the SQL schema text, the schema version this codebase
targets, and RefpackPaths (the one place that knows the folder layout
inside a .refpack -- library.db, cache/, storage/, backups/, .lock).
Nothing here touches a live sqlite3 connection.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS media (
    id TEXT PRIMARY KEY,
    original_filename TEXT NOT NULL,
    file_ext TEXT NOT NULL,
    file_size INTEGER NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    aspect_ratio REAL NOT NULL,
    star INTEGER NOT NULL DEFAULT 0,
    scrub_frame_count INTEGER NOT NULL DEFAULT 0,
    date_added DATETIME DEFAULT CURRENT_TIMESTAMP,
    trashed_at DATETIME
);

CREATE TABLE IF NOT EXISTS tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    namespace TEXT,
    color TEXT
);

CREATE TABLE IF NOT EXISTS media_tags (
    media_id TEXT NOT NULL REFERENCES media(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (media_id, tag_id)
);

CREATE TABLE IF NOT EXISTS collections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    date_created DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS collection_media (
    collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    media_id TEXT NOT NULL REFERENCES media(id) ON DELETE CASCADE,
    added_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (collection_id, media_id)
);

CREATE TABLE IF NOT EXISTS recent_views (
    media_id TEXT PRIMARY KEY REFERENCES media(id) ON DELETE CASCADE,
    viewed_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- Perceptual hashes for near-duplicate detection (see similar.py).
-- Derived data, additive table: no schema-version bump required.
CREATE TABLE IF NOT EXISTS media_phash (
    media_id TEXT PRIMARY KEY REFERENCES media(id) ON DELETE CASCADE,
    phash INTEGER NOT NULL,
    algo INTEGER NOT NULL DEFAULT 1
);

-- Mood-board layout of each collection (see db_board.py). Additive.
CREATE TABLE IF NOT EXISTS board_items (
    collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    media_id TEXT NOT NULL REFERENCES media(id) ON DELETE CASCADE,
    x REAL NOT NULL,
    y REAL NOT NULL,
    scale REAL NOT NULL DEFAULT 1.0,
    rotation REAL NOT NULL DEFAULT 0.0,
    z REAL NOT NULL DEFAULT 0.0,
    flip INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (collection_id, media_id)
);

-- Mood-board groups (Ctrl+G). A group is pure membership -- it has no
-- transform of its own; members keep their own x/y/scale/rotation. Groups
-- nest through parent_id. Additive.
CREATE TABLE IF NOT EXISTS board_groups (
    id INTEGER PRIMARY KEY,
    collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    parent_id INTEGER
);

-- A member is an image (media id) or a text label ("text:<id>"); a plain
-- string key, deliberately not a foreign key, so removing and re-adding an
-- item (or undoing a delete) keeps its group.
CREATE TABLE IF NOT EXISTS board_group_members (
    group_id INTEGER NOT NULL REFERENCES board_groups(id) ON DELETE CASCADE,
    item_key TEXT NOT NULL,
    PRIMARY KEY (group_id, item_key)
);

-- Free text labels on a collection's mood board. Additive.
CREATE TABLE IF NOT EXISTS board_texts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    x REAL NOT NULL,
    y REAL NOT NULL,
    scale REAL NOT NULL DEFAULT 1.0,
    rotation REAL NOT NULL DEFAULT 0.0,
    z REAL NOT NULL DEFAULT 0.0
);

CREATE INDEX IF NOT EXISTS idx_media_tags_media ON media_tags(media_id);
CREATE INDEX IF NOT EXISTS idx_media_tags_tag ON media_tags(tag_id);
CREATE INDEX IF NOT EXISTS idx_tags_name ON tags(name);
CREATE INDEX IF NOT EXISTS idx_tags_namespace ON tags(namespace);
CREATE INDEX IF NOT EXISTS idx_collection_media_media ON collection_media(media_id);
CREATE INDEX IF NOT EXISTS idx_recent_views_viewed_at ON recent_views(viewed_at);
CREATE INDEX IF NOT EXISTS idx_media_trashed_at ON media(trashed_at);
"""

# The .refpack schema/file format as defined by SCHEMA_SQL above. This
# is the first version we're committing to as a stable baseline --
# earlier pre-v1 libraries needed ALTER-based migrations to reach this
# shape (added columns, a collections-nesting flatten, etc.), but that
# migration path has been retired now that the format's settled. If
# the schema needs to change again in the future, bump this to 2 and
# add a migration path at that point rather than before it's needed.
#
REFPACK_SCHEMA_VERSION = 1

# media.trashed_at (added for the Trash feature) needs a transitional
# guard: CREATE TABLE IF NOT EXISTS above never touches a table that
# already exists, so any .refpack created before this column existed
# still lacks it, and every trash-related query (db_trash.py,
# get_media_grid's default trashed_at IS NULL filter) fails with "no
# such column: trashed_at" the moment it's opened. There are still
# pre-trash vaults out there, so this guard stays in place until it's
# safe to assume every vault has already been opened once with it
# applied.
ensure_trashed_at_column_SQL = "ALTER TABLE media ADD COLUMN trashed_at DATETIME"


def ensure_trashed_at_column(conn):
    """Adds media.trashed_at to older .refpacks that predate the Trash
    feature. Safe to call unconditionally on every open (see
    RefVaultController.__init__): checks the actual column list rather
    than assuming, so it's a no-op on any vault that already has the
    column, whether that's because it was created fresh from
    SCHEMA_SQL or because this guard already ran on it before."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(media)")}
    if columns and "trashed_at" not in columns:
        conn.execute(ensure_trashed_at_column_SQL)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_media_trashed_at ON media(trashed_at)"
        )
        conn.commit()


def ensure_board_flip_column(conn):
    """Adds board_items.flip (horizontal mirror, 0/1) to vaults whose board
    table predates it. Call AFTER SCHEMA_SQL has run (so the table exists);
    a no-op once the column is there."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(board_items)")}
    if columns and "flip" not in columns:
        conn.execute("ALTER TABLE board_items ADD COLUMN flip INTEGER NOT NULL DEFAULT 0")
        conn.commit()


class VaultVersionError(Exception):
    """Raised when a .refpack's stored PRAGMA user_version is *newer*
    than REFPACK_SCHEMA_VERSION -- i.e. it was last written by a newer
    build of this app than the one currently running. There's no
    "downgrade" migration path (only ever forward ones, and only when
    REFPACK_SCHEMA_VERSION actually needs bumping -- see the version
    constant's own docstring above), so opening it here would mean
    running this build's SCHEMA_SQL/queries against a shape they don't
    actually know about: at best a confusing failure deeper in, at
    worst silent data loss if a query overwrites something in a
    column/table this build doesn't understand. Caught the same way as
    VaultLockedError/VaultLockAmbiguousError -- see
    mw_shared.open_vault_with_lock_handling."""


class CorruptVaultError(Exception):
    """Raised when library.db fails a quick_check/integrity_check, or
    throws some other exception while SCHEMA_SQL/the version PRAGMA
    are being applied to it. Never meant to reach the user directly --
    RefVaultController.__init__ catches this (and any other exception
    at that stage, since a truly mangled file can fail in ways that
    never reach an explicit check at all) and attempts one automatic
    recovery from the newest backup in refpack/backups/ before
    re-raising the *original* error, which is the one that actually
    explains what went wrong. See database.py's
    _run_integrity_checks/_attempt_auto_recovery."""


@dataclass
class RefpackPaths:
    root: Path
    db_path: Path
    cache_dir: Path
    storage_dir: Path
    backup_dir: Path
    lock_path: Path

    @classmethod
    def from_root(cls, root: Path) -> "RefpackPaths":
        root = Path(root)
        return cls(
            root=root,
            db_path=root / "library.db",
            cache_dir=root / "cache",
            storage_dir=root / "storage",
            backup_dir=root / "backups",
            lock_path=root / ".lock",
        )

    def ensure_dirs(self):
        self.root.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.backup_dir.mkdir(parents=True, exist_ok=True)

    def sub_dir(self, file_hash: str) -> str:
        return file_hash[:2]

    def storage_path(self, file_hash: str, ext: str) -> Path:
        return self.storage_dir / self.sub_dir(file_hash) / f"{file_hash}.{ext}"

    def cache_path(self, file_hash: str) -> Path:
        return self.cache_dir / self.sub_dir(file_hash) / f"{file_hash}.webp"

    def scrub_path(self, file_hash: str) -> Path:
        """Horizontal filmstrip sprite sheet (see ingest.py's
        SCRUB_FRAME_COUNT) used for the grid's hover-scrub preview on
        GIFs/videos. Lives next to the regular cache_path() thumbnail;
        only ever present for animated items, and only if it could
        actually be generated at import time (see ingest.py)."""
        return self.cache_dir / self.sub_dir(file_hash) / f"{file_hash}_scrub.webp"


def repair_collection_media_fk(conn):
    """Repairs a specific case of collateral damage from a long-retired
    schema migration: without legacy_alter_table, renaming collections
    -> collections_old silently rewrote collection_media's "REFERENCES
    collections(id)" to "REFERENCES collections_old(id)", which then
    permanently dangled once collections_old was dropped -- breaking
    every add-to-collection with "no such table: collections_old". This
    isn't itself schema migration (it doesn't change any table's shape)
    -- it's a standing repair for that one leftover FK pointing at a
    table that no longer exists, so it stays even though the migration
    path that could originally cause it is gone. Runs unconditionally
    on every open (see RefVaultController.__init__ and
    db_maintenance._restore_db_file, the two places a connection gets
    (re)established)."""
    collection_media_fk_tables = {
        row["table"] for row in conn.execute("PRAGMA foreign_key_list(collection_media)")
    }
    if collection_media_fk_tables and "collections" not in collection_media_fk_tables:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("PRAGMA legacy_alter_table = ON")
        try:
            conn.execute("ALTER TABLE collection_media RENAME TO collection_media_old")
            conn.execute(
                """CREATE TABLE collection_media (
                    collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
                    media_id TEXT NOT NULL REFERENCES media(id) ON DELETE CASCADE,
                    added_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (collection_id, media_id)
                )"""
            )
            conn.execute(
                """INSERT INTO collection_media (collection_id, media_id, added_at)
                   SELECT collection_id, media_id, added_at FROM collection_media_old"""
            )
            conn.execute("DROP TABLE collection_media_old")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_collection_media_media ON collection_media(media_id)"
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.execute("PRAGMA legacy_alter_table = OFF")
            conn.execute("PRAGMA foreign_keys = ON")
