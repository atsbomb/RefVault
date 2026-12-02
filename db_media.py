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
Core media repository: ingestion, permanent deletion, star ratings,
and the filtered/paginated grid query.

Trash (soft-delete) and Recent Views live in db_trash.py / db_recent.py
since they're their own concerns layered on top of the `media` table,
not core media CRUD.
"""
from __future__ import annotations

from db_base import _Repo


class MediaRepository(_Repo):

    def media_exists(self, media_id: str) -> bool:
        cur = self.conn.execute("SELECT 1 FROM media WHERE id = ?", (media_id,))
        return cur.fetchone() is not None

    def insert_media(self, record: dict):
        """record keys: id, original_filename, file_ext, file_size, width,
        height, aspect_ratio, scrub_frame_count (0 for plain still images,
        or any GIF/video whose sprite sheet couldn't be generated -- see
        ingest.py). Ignored if id already present (dedup)."""
        self.conn.execute(
            """INSERT OR IGNORE INTO media
               (id, original_filename, file_ext, file_size, width, height, aspect_ratio, scrub_frame_count)
               VALUES (:id, :original_filename, :file_ext, :file_size, :width, :height, :aspect_ratio, :scrub_frame_count)""",
            {
                **record,
                "scrub_frame_count": record.get("scrub_frame_count", 0),
            },
        )
        phash = record.get("phash")
        if phash is not None:
            self._db.similar.save_hash(record["id"], phash, commit=False)
        self.conn.commit()

    def delete_selected_assets(self, media_ids: list[str]) -> list[str]:
        """Removes DB rows AND the backing files on disk. This is the
        permanent, unrecoverable deletion -- used for items already in
        the Trash (explicit "Delete Permanently", or "Empty Trash").
        Everyday deletion from the main library should go through
        trash_media() (db_trash.py) instead, which is reversible.

        Returns the list of on-disk paths that could NOT be removed
        (e.g. locked by another process -- antivirus scanning, cloud
        sync, or a stale QMediaPlayer file handle on Windows, see
        preview.py's _stop_playback). The DB rows are deleted
        regardless of any such failures: a stuck file lock shouldn't
        leave the item stranded in Trash forever, and a leftover locked
        file will simply be cleaned up by the background self-check
        (self_heal.py) on a later vault open, once whatever was
        holding it has let go."""
        failed_paths: list[str] = []

        def _try_unlink(path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                failed_paths.append(str(path))

        for media_id in media_ids:
            row = self.conn.execute(
                "SELECT id, file_ext FROM media WHERE id = ?", (media_id,)
            ).fetchone()
            if row is None:
                continue
            _try_unlink(self.paths.storage_path(row["id"], row["file_ext"]))
            _try_unlink(self.paths.cache_path(row["id"]))
            _try_unlink(self.paths.scrub_path(row["id"]))
        self.conn.executemany(
            "DELETE FROM media WHERE id = ?", [(m,) for m in media_ids]
        )
        self.conn.commit()
        return failed_paths

    # ------------------------------------------------------------- grid

    def cycle_star(self, media_ids: list[str]) -> dict[str, int]:
        """Advances each row's star rating to the next state in the
        cycle 0 -> 1 -> 2 -> 3 -> 0. Cycled per-item individually, so a
        mixed-state selection (some 0-star, some 2-star, etc.) advances
        each item from wherever it currently sits rather than forcing
        them all to a single shared value.

        Returns {media_id: new_star} for every id that still exists, so
        callers can update their own in-memory view without a separate
        re-query -- keeps the SELECT here, inside the DB layer, instead
        of the caller reaching into self.conn directly (see main.py's
        cycle_star())."""
        if not media_ids:
            return {}
        self.conn.executemany(
            "UPDATE media SET star = (star + 1) % 4 WHERE id = ?",
            [(mid,) for mid in media_ids],
        )
        self.conn.commit()
        placeholders = ",".join("?" * len(media_ids))
        rows = self.conn.execute(
            f"SELECT id, star FROM media WHERE id IN ({placeholders})", media_ids
        ).fetchall()
        return {r["id"]: r["star"] for r in rows}

    def set_star(self, media_ids: list[str], value: int):
        """Sets an explicit star rating (0-3) for the given media ids."""
        value = max(0, min(3, value))
        self.conn.executemany(
            "UPDATE media SET star = ? WHERE id = ?",
            [(value, mid) for mid in media_ids],
        )
        self.conn.commit()

    @staticmethod
    def _tag_condition(tag_name: str) -> tuple[str, list]:
        """Nested-tag search: a tag ending in ":" matches the tag itself
        AND everything nested underneath it at any depth, e.g. "A:"
        matches "A", "A:B", and "A:B:C". Shared by _media_grid_where
        (below) and anywhere else that needs the same "exact tag OR
        nested-under-it" matching."""
        if tag_name.endswith(":"):
            prefix = tag_name[:-1]
            return "(t.name = ? OR t.name LIKE ?)", [prefix, f"{prefix}:%"]
        return "t.name = ?", [tag_name]

    def _media_grid_where(
        self,
        tags: list[str] | None,
        exclude_tags: list[str] | None,
        or_tags: list[str] | None,
        favorites_only: bool,
        untagged_only: bool,
        collection_ids: list[int] | None,
    ) -> tuple[str, list]:
        """Builds the WHERE clause (and its params) shared by
        get_media_grid (paginated rows) and count_media_grid (total
        count) so the two can never drift out of sync with each
        other."""
        tags = tags or []
        exclude_tags = exclude_tags or []
        or_tags = or_tags or []
        collection_ids = collection_ids or []

        params: list = []
        clauses = ["m.trashed_at IS NULL"]

        if favorites_only:
            clauses.append("m.star > 0")

        if untagged_only:
            clauses.append(
                "m.id NOT IN (SELECT DISTINCT media_id FROM media_tags)"
            )

        if collection_ids:
            # Multiple selected collections are unioned -- show
            # everything belonging to ANY of them, same spirit as the
            # or_tags union below -- rather than requiring membership
            # in every one of them.
            placeholders = ",".join("?" for _ in collection_ids)
            clauses.append(
                f"m.id IN (SELECT media_id FROM collection_media "
                f"WHERE collection_id IN ({placeholders}))"
            )
            params.extend(collection_ids)

        for tag in tags:
            clause_sql, clause_params = self._tag_condition(tag)
            clauses.append(
                f"""m.id IN (
                    SELECT mt.media_id FROM media_tags mt
                    JOIN tags t ON t.id = mt.tag_id
                    WHERE {clause_sql}
                )"""
            )
            params.extend(clause_params)

        if or_tags:
            or_parts = []
            for tag in or_tags:
                clause_sql, clause_params = self._tag_condition(tag)
                or_parts.append(clause_sql)
                params.extend(clause_params)
            clauses.append(
                f"""m.id IN (
                    SELECT mt.media_id FROM media_tags mt
                    JOIN tags t ON t.id = mt.tag_id
                    WHERE {' OR '.join(or_parts)}
                )"""
            )

        for tag in exclude_tags:
            clause_sql, clause_params = self._tag_condition(tag)
            clauses.append(
                f"""m.id NOT IN (
                    SELECT mt.media_id FROM media_tags mt
                    JOIN tags t ON t.id = mt.tag_id
                    WHERE {clause_sql}
                )"""
            )
            params.extend(clause_params)

        return " AND ".join(clauses), params

    def get_media_grid(
        self,
        tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        or_tags: list[str] | None = None,
        favorites_only: bool = False,
        untagged_only: bool = False,
        collection_ids: list[int] | None = None,
        sort_by: str = "date_added",
        sort_desc: bool = True,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict]:
        """Returns paginated media records matching filter criteria for
        grid rendering. `tags` are AND-ed (intersection), `or_tags` are
        OR-ed (union), `collection_ids` are OR-ed (union), `exclude_tags`
        subtract matches. Trashed items (see trash_media()) are always
        excluded here -- use get_trash_items() to see what's in the
        Trash instead."""
        allowed_sort = {"date_added", "original_filename", "file_size"}
        if sort_by not in allowed_sort:
            sort_by = "date_added"
        direction = "DESC" if sort_desc else "ASC"

        where_sql, params = self._media_grid_where(
            tags, exclude_tags, or_tags, favorites_only, untagged_only, collection_ids
        )
        query = f"""
            SELECT m.* FROM media m
            WHERE {where_sql}
            ORDER BY {sort_by} {direction}
            LIMIT ? OFFSET ?
        """
        rows = self.conn.execute(query, [*params, limit, offset]).fetchall()
        return [dict(r) for r in rows]

    def count_media_grid(
        self,
        tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        or_tags: list[str] | None = None,
        favorites_only: bool = False,
        untagged_only: bool = False,
        collection_ids: list[int] | None = None,
        **_ignored,
    ) -> int:
        """Total count of media matching the same filters get_media_grid
        accepts, for callers (e.g. pagination UI) that just need "how
        many total" without paying to fetch every matching row. Accepts
        and ignores sort_by/sort_desc/limit/offset via **_ignored so it
        can be called with the exact same kwargs as get_media_grid."""
        where_sql, params = self._media_grid_where(
            tags, exclude_tags, or_tags, favorites_only, untagged_only, collection_ids
        )
        row = self.conn.execute(
            f"SELECT COUNT(*) AS c FROM media m WHERE {where_sql}", params
        ).fetchone()
        return row["c"] if row else 0
