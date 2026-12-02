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
Trash repository: soft-delete for media. Reversible, with no automatic
expiry -- only an explicit "Delete Permanently" / "Empty Trash" ever
removes something for good, and that permanent removal itself is
delegated to MediaRepository.delete_selected_assets (db_media.py).
"""
from __future__ import annotations

from db_base import _Repo


class TrashRepository(_Repo):

    def trash_media(self, media_ids: list[str]):
        """Soft-deletes items: they disappear from every normal view
        (get_media_grid always filters trashed_at IS NULL) but stay on
        disk, in the Trash, indefinitely -- there is no automatic
        expiry. They're only ever removed for good by an explicit
        "Delete Permanently" or "Empty Trash" (see empty_trash()).
        Tags/collection membership are left intact so restoring an
        item brings them back too."""
        if not media_ids:
            return
        self.conn.executemany(
            "UPDATE media SET trashed_at = CURRENT_TIMESTAMP WHERE id = ?",
            [(mid,) for mid in media_ids],
        )
        self.conn.commit()

    def restore_from_trash(self, media_ids: list[str]):
        """Un-trashes items, returning them to every view they'd
        normally appear in (tags/collections were never touched)."""
        if not media_ids:
            return
        self.conn.executemany(
            "UPDATE media SET trashed_at = NULL WHERE id = ?",
            [(mid,) for mid in media_ids],
        )
        self.conn.commit()

    def get_trash_items(self) -> list[dict]:
        """All trashed media, most-recently-trashed first."""
        rows = self.conn.execute(
            "SELECT * FROM media WHERE trashed_at IS NOT NULL ORDER BY trashed_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_trash_count(self) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM media WHERE trashed_at IS NOT NULL"
        ).fetchone()
        return row["c"] if row else 0

    def empty_trash(self) -> list[str]:
        """Permanently deletes everything currently in the Trash.
        Returns any on-disk paths that couldn't be removed -- see
        MediaRepository.delete_selected_assets (db_media.py)."""
        ids = [r["id"] for r in self.conn.execute(
            "SELECT id FROM media WHERE trashed_at IS NOT NULL"
        )]
        return self._db.media.delete_selected_assets(ids)
