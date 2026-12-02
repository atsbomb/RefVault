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
Mood-board layout storage: where each image of a Collection sits on that
collection's board (position, scale, rotation, stacking order).

Own table, created with CREATE TABLE IF NOT EXISTS -- purely additive, no
schema-version bump; older RefVault builds just ignore it. Rows cascade
away with their collection or image. A row is deliberately kept when an
image is merely removed from the collection, so re-adding it puts it back
where it was.
"""
from __future__ import annotations

from db_base import _Repo


class BoardRepository(_Repo):

    def get_layout(self, collection_id: int) -> dict[str, dict]:
        rows = self.conn.execute(
            "SELECT media_id, x, y, scale, rotation, z, flip FROM board_items WHERE collection_id = ?",
            (collection_id,),
        ).fetchall()
        return {r["media_id"]: {"x": r["x"], "y": r["y"], "scale": r["scale"],
                                "rotation": r["rotation"], "z": r["z"],
                                "flip": int(r["flip"] or 0)} for r in rows}

    def save_items(self, collection_id: int, layout: dict[str, dict]) -> None:
        """Upserts {key: {x,y,scale,rotation,z[,flip]}} in one transaction. A key
        is a media id (image) or "text:<id>" (text label). Keys that no
        longer exist are ignored (FK-safe)."""
        if not layout:
            return
        images = {k: v for k, v in layout.items() if not k.startswith("text:")}
        texts = {k: v for k, v in layout.items() if k.startswith("text:")}
        try:
            self.conn.executemany(
                """UPDATE board_texts SET x = ?, y = ?, scale = ?, rotation = ?, z = ?
                   WHERE id = ? AND collection_id = ?""",
                [(float(v["x"]), float(v["y"]), float(v["scale"]), float(v["rotation"]),
                  float(v["z"]), int(k.split(":", 1)[1]), collection_id)
                 for k, v in texts.items()],
            )
            self.conn.executemany(
                """INSERT INTO board_items (collection_id, media_id, x, y, scale, rotation, z, flip)
                   SELECT ?, ?, ?, ?, ?, ?, ?, ?
                   WHERE EXISTS (SELECT 1 FROM media WHERE id = ?)
                     AND EXISTS (SELECT 1 FROM collections WHERE id = ?)
                   ON CONFLICT(collection_id, media_id) DO UPDATE SET
                       x = excluded.x, y = excluded.y, scale = excluded.scale,
                       rotation = excluded.rotation, z = excluded.z,
                       flip = excluded.flip""",
                [(collection_id, mid, float(v["x"]), float(v["y"]), float(v["scale"]),
                  float(v["rotation"]), float(v["z"]), 1 if v.get("flip") else 0,
                  mid, collection_id)
                 for mid, v in images.items()],
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    # ------------------------------------------------------------ groups

    def get_groups(self, collection_id: int) -> dict:
        """{"parents": {group_id: parent_id|None}, "members": {item_key: group_id}}"""
        parents = {r["id"]: r["parent_id"] for r in self.conn.execute(
            "SELECT id, parent_id FROM board_groups WHERE collection_id = ?",
            (collection_id,))}
        members = {r["item_key"]: r["group_id"] for r in self.conn.execute(
            """SELECT m.item_key, m.group_id FROM board_group_members m
               JOIN board_groups g ON g.id = m.group_id WHERE g.collection_id = ?""",
            (collection_id,))}
        return {"parents": parents, "members": members}

    def save_groups(self, collection_id: int, state: dict) -> None:
        """Replaces the collection's whole group structure in one transaction."""
        try:
            # Explicit (not relying on ON DELETE CASCADE) so stale members can
            # never attach themselves to a re-used group id.
            self.conn.execute(
                """DELETE FROM board_group_members WHERE group_id IN
                   (SELECT id FROM board_groups WHERE collection_id = ?)""",
                (collection_id,))
            self.conn.execute("DELETE FROM board_groups WHERE collection_id = ?",
                              (collection_id,))
            self.conn.executemany(
                "INSERT INTO board_groups (id, collection_id, parent_id) VALUES (?, ?, ?)",
                [(int(g), collection_id, None if p is None else int(p))
                 for g, p in state["parents"].items()])
            self.conn.executemany(
                "INSERT INTO board_group_members (group_id, item_key) VALUES (?, ?)",
                [(int(g), k) for k, g in state["members"].items()
                 if g in state["parents"]])
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def get_collection_media(self, collection_id: int) -> list[dict]:
        """Every live (non-trashed) image in the collection -- no paging;
        a board always shows the whole collection."""
        rows = self.conn.execute(
            """SELECT m.* FROM media m
               JOIN collection_media cm ON cm.media_id = m.id
               WHERE cm.collection_id = ? AND m.trashed_at IS NULL
               ORDER BY m.date_added, m.id""",
            (collection_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    # -------------------------------------------------------- text labels

    def get_texts(self, collection_id: int) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            """SELECT id, text, x, y, scale, rotation, z FROM board_texts
               WHERE collection_id = ? ORDER BY id""", (collection_id,))]

    def get_texts_by_ids(self, text_ids: list[int]) -> list[dict]:
        if not text_ids:
            return []
        ph = ",".join("?" * len(text_ids))
        return [dict(r) for r in self.conn.execute(
            f"""SELECT id, collection_id, text, x, y, scale, rotation, z
                FROM board_texts WHERE id IN ({ph})""", list(text_ids))]

    def add_text(self, collection_id: int, text: str, x: float, y: float,
                 scale: float = 1.0, rotation: float = 0.0, z: float = 0.0,
                 text_id: int | None = None) -> int:
        """Creates a label and returns its id. Pass `text_id` to bring a
        deleted label back under its original id (undo/redo): ids are
        AUTOINCREMENT so they are never reused for something else."""
        try:
            cur = self.conn.execute(
                """INSERT OR REPLACE INTO board_texts
                       (id, collection_id, text, x, y, scale, rotation, z)
                   SELECT ?, ?, ?, ?, ?, ?, ?, ?
                   WHERE EXISTS (SELECT 1 FROM collections WHERE id = ?)""",
                (text_id, collection_id, text, x, y, scale, rotation, z, collection_id))
            self.conn.commit()
            return text_id if text_id is not None else cur.lastrowid
        except Exception:
            self.conn.rollback()
            raise

    def update_text(self, text_id: int, text: str) -> None:
        self.conn.execute("UPDATE board_texts SET text = ? WHERE id = ?", (text, text_id))
        self.conn.commit()

    def delete_texts(self, text_ids: list[int]) -> None:
        if not text_ids:
            return
        ph = ",".join("?" * len(text_ids))
        self.conn.execute(f"DELETE FROM board_texts WHERE id IN ({ph})", list(text_ids))
        self.conn.commit()
