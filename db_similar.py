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
Perceptual-hash storage for near-duplicate detection (see similar.py).

Lives in its own table, media_phash, created with CREATE TABLE IF NOT
EXISTS -- purely additive, so no schema-version bump is needed and an
older RefVault opening the same vault simply ignores it. Hashes are
derived data: losing them just means they get recomputed.
"""
from __future__ import annotations

from db_base import _Repo
from extensions_config import VIDEO_EXTENSIONS
from similar import HASH_ALGO, to_signed, to_unsigned


class SimilarRepository(_Repo):

    def save_hash(self, media_id: str, phash: int, commit: bool = True):
        self.conn.execute(
            "INSERT OR REPLACE INTO media_phash (media_id, phash, algo) "
            "SELECT ?, ?, ? WHERE EXISTS (SELECT 1 FROM media WHERE id = ?)",
            # Accepts signed or unsigned 64-bit input; always stores signed.
            (media_id, to_signed(to_unsigned(phash)), HASH_ALGO, media_id),
        )
        if commit:
            self.conn.commit()

    def save_hashes(self, pairs: list[tuple[str, int]]):
        for mid, h in pairs:
            self.save_hash(mid, h, commit=False)
        self.conn.commit()

    def mark_unhashable(self, media_ids: list[str]):
        """Flat/blank/unreadable images: recorded (algo only, hash NULL
        is not allowed, so they're remembered by a sentinel row) so the
        backfill doesn't retry them forever."""
        self.conn.executemany(
            "INSERT OR REPLACE INTO media_phash (media_id, phash, algo) "
            "SELECT ?, 0, 0 WHERE EXISTS (SELECT 1 FROM media WHERE id = ?)",
            [(m, m) for m in media_ids],
        )
        self.conn.commit()

    def ids_needing_hash(self) -> list[dict]:
        """Stills/GIFs without a current-algorithm hash row. Videos are
        never hashed."""
        rows = self.conn.execute(
            """SELECT m.id, m.file_ext FROM media m
               LEFT JOIN media_phash p ON p.media_id = m.id
               WHERE p.media_id IS NULL OR (p.algo != ? AND p.algo != 0)""",
            (HASH_ALGO,),
        ).fetchall()
        return [dict(r) for r in rows if r["file_ext"].lower() not in VIDEO_EXTENSIONS]

    def hashed_items(self) -> list[dict]:
        """Live (non-trashed) items with a usable hash."""
        rows = self.conn.execute(
            """SELECT m.id, m.aspect_ratio, p.phash FROM media m
               JOIN media_phash p ON p.media_id = m.id
               WHERE m.trashed_at IS NULL AND p.algo = ?""",
            (HASH_ALGO,),
        ).fetchall()
        return [{"id": r["id"], "aspect_ratio": r["aspect_ratio"],
                 "phash": to_unsigned(r["phash"])} for r in rows]

    def get_media_rows(self, media_ids: list[str]) -> list[dict]:
        out = []
        for i in range(0, len(media_ids), 500):
            chunk = media_ids[i:i + 500]
            ph = ",".join("?" * len(chunk))
            out.extend(dict(r) for r in self.conn.execute(
                f"SELECT * FROM media WHERE id IN ({ph})", chunk))
        return out
