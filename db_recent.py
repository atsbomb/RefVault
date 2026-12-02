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

"""Recently Viewed sidebar entry: media the user has actually opened."""
from __future__ import annotations

from db_base import _Repo


class RecentViewsRepository(_Repo):

    def record_view(self, media_id: str):
        """Marks `media_id` as just-viewed (e.g. opened in the Quick
        Preview) for the Recently Viewed sidebar entry. Upserts so each
        item only ever has one row, bumped to "now" on every repeat
        view instead of piling up history."""
        self.conn.execute(
            """INSERT INTO recent_views (media_id, viewed_at) VALUES (?, CURRENT_TIMESTAMP)
               ON CONFLICT(media_id) DO UPDATE SET viewed_at = CURRENT_TIMESTAMP""",
            (media_id,),
        )
        self.conn.commit()

    def get_recently_viewed(self, limit: int = 300) -> list[dict]:
        """Media the user has actually opened/viewed, most recent
        first. Trashed items are left out, same as get_media_grid."""
        rows = self.conn.execute(
            """SELECT m.* FROM recent_views rv
               JOIN media m ON m.id = rv.media_id
               WHERE m.trashed_at IS NULL
               ORDER BY rv.viewed_at DESC
               LIMIT ?""",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
