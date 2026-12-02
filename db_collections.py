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
Collections repository: flat (non-nested, see the module history for
why nesting was removed) named groupings of media.
"""
from __future__ import annotations

from db_base import _Repo


class CollectionRepository(_Repo):

    def create_collection(self, name: str) -> int:
        """Creates an empty collection, or returns the id of an
        existing one with this name -- collection names are unique
        vault-wide (there's no nesting, so there's no notion of two
        same-named collections living under different parents)."""
        name = name.strip()
        cur = self.conn.execute("SELECT id FROM collections WHERE name = ?", (name,))
        row = cur.fetchone()
        if row:
            return row["id"]
        cur = self.conn.execute("INSERT INTO collections (name) VALUES (?)", (name,))
        self.conn.commit()
        return cur.lastrowid

    def rename_collection(self, collection_id: int, new_name: str) -> bool:
        """Renames a collection. Refuses (returns False, no-op) if
        another collection already has this name, rather than letting
        that trip the UNIQUE(name) constraint as an uncaught
        OperationalError -- the caller is expected to surface this to
        the user (e.g. "a collection named 'X' already exists")."""
        new_name = new_name.strip()
        if not new_name:
            return False
        clash = self.conn.execute(
            "SELECT id FROM collections WHERE name = ? AND id != ?",
            (new_name, collection_id),
        ).fetchone()
        if clash:
            return False
        self.conn.execute(
            "UPDATE collections SET name = ? WHERE id = ?", (new_name, collection_id)
        )
        self.conn.commit()
        return True

    def delete_collection(self, collection_id: int):
        """Deletes the collection itself and (via ON DELETE CASCADE on
        collection_media.collection_id) its collection_media rows. The
        media items themselves are never touched -- only the
        grouping."""
        self.conn.execute("DELETE FROM collections WHERE id = ?", (collection_id,))
        self.conn.commit()

    def get_all_collections(self) -> list[dict]:
        """{id, name, count} for every collection, sorted by name.
        Collections are a flat list -- no nesting -- so this single
        method serves both the sidebar's Collections section and flat
        pickers like the grid's "Add to Collection" submenu. `count`
        excludes trashed items."""
        rows = self.conn.execute(
            """SELECT c.id, c.name,
                      COUNT(CASE WHEN m.trashed_at IS NULL THEN cm.media_id END) AS count
               FROM collections c
               LEFT JOIN collection_media cm ON cm.collection_id = c.id
               LEFT JOIN media m ON m.id = cm.media_id
               GROUP BY c.id
               ORDER BY c.name COLLATE NOCASE"""
        ).fetchall()
        return [dict(r) for r in rows]

    def add_media_to_collection(self, media_ids: list[str], collection_id: int):
        if not media_ids:
            return
        self.conn.executemany(
            "INSERT OR IGNORE INTO collection_media (collection_id, media_id) VALUES (?, ?)",
            [(collection_id, mid) for mid in media_ids],
        )
        self.conn.commit()

    def remove_media_from_collection(self, media_ids: list[str], collection_id: int):
        if not media_ids:
            return
        self.conn.executemany(
            "DELETE FROM collection_media WHERE collection_id = ? AND media_id = ?",
            [(collection_id, mid) for mid in media_ids],
        )
        self.conn.commit()

    def get_media_collections(self, media_id: str) -> list[str]:
        """Names of every collection `media_id` belongs to, for e.g.
        the grid context menu's "Remove from Collection" submenu."""
        rows = self.conn.execute(
            """SELECT c.name FROM collections c
               JOIN collection_media cm ON cm.collection_id = c.id
               WHERE cm.media_id = ?
               ORDER BY c.name COLLATE NOCASE""",
            (media_id,),
        ).fetchall()
        return [r["name"] for r in rows]
