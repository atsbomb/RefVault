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
State snapshots for undo/redo.

snapshot() records the *current* value of just the aspects an operation
is about to touch (tags / star / collection membership / trash state)
for just the media ids it affects; apply() puts such a snapshot back.
Undo applies the "before" snapshot, redo the "after" one.

Snapshots are plain dicts of plain values (no connection references),
and apply() runs in one transaction that rolls back on any error, so a
failed undo can never leave a half-restored selection.

Scoping by tag name matters: a batch-tag operation only snapshots the
tags it adds/removes, so undoing it can't clobber unrelated tags
edited some other way in between.
"""
from __future__ import annotations

from db_base import _Repo


def _chunks(seq, n=500):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


class StateRepository(_Repo):

    # ---------------------------------------------------------- capture

    def snapshot(
        self, media_ids: list[str], *, tags: list[str] | None = None,
        star: bool = False, collections: bool = False, trash: bool = False,
    ) -> dict:
        ids = list(dict.fromkeys(media_ids))
        snap: dict = {"ids": ids}
        if tags is not None:
            scope = sorted({t.strip() for t in tags if t and t.strip()})
            present = {mid: set() for mid in ids}
            for chunk in _chunks(ids):
                ph = ",".join("?" * len(chunk))
                for row in self.conn.execute(
                    f"""SELECT mt.media_id, t.name FROM media_tags mt
                        JOIN tags t ON t.id = mt.tag_id
                        WHERE mt.media_id IN ({ph})""", chunk,
                ):
                    if row["name"] in scope:
                        present[row["media_id"]].add(row["name"])
            existing = set()
            for chunk in _chunks(scope):
                ph = ",".join("?" * len(chunk))
                existing.update(
                    r["name"] for r in self.conn.execute(
                        f"SELECT name FROM tags WHERE name IN ({ph})", chunk)
                )
            snap["tags"] = {
                "scope": scope,
                "existing": sorted(existing),
                "present": {m: sorted(v) for m, v in present.items()},
            }
        if star:
            stars = {}
            for chunk in _chunks(ids):
                ph = ",".join("?" * len(chunk))
                for r in self.conn.execute(
                    f"SELECT id, star FROM media WHERE id IN ({ph})", chunk
                ):
                    stars[r["id"]] = r["star"]
            snap["star"] = stars
        if collections:
            member = {mid: [] for mid in ids}
            for chunk in _chunks(ids):
                ph = ",".join("?" * len(chunk))
                for r in self.conn.execute(
                    f"""SELECT media_id, collection_id FROM collection_media
                        WHERE media_id IN ({ph})""", chunk
                ):
                    member[r["media_id"]].append(r["collection_id"])
            snap["collections"] = {m: sorted(v) for m, v in member.items()}
        if trash:
            trashed = {}
            for chunk in _chunks(ids):
                ph = ",".join("?" * len(chunk))
                for r in self.conn.execute(
                    f"SELECT id, trashed_at FROM media WHERE id IN ({ph})", chunk
                ):
                    trashed[r["id"]] = r["trashed_at"]
            snap["trash"] = trashed
        return snap

    # ------------------------------------------------------------ apply

    def apply(self, snap: dict) -> None:
        conn = self.conn
        try:
            # Items permanently deleted since the snapshot are skipped:
            # writing media_tags/collection_media rows for a missing media
            # row would violate the foreign key.
            live = set()
            for chunk in _chunks(snap["ids"]):
                ph = ",".join("?" * len(chunk))
                live.update(r["id"] for r in conn.execute(
                    f"SELECT id FROM media WHERE id IN ({ph})", chunk))

            if "tags" in snap:
                self._apply_tags(snap["tags"], live)
            if "star" in snap:
                conn.executemany(
                    "UPDATE media SET star = ? WHERE id = ?",
                    [(v, m) for m, v in snap["star"].items() if m in live],
                )
            if "collections" in snap:
                valid = {r["id"] for r in conn.execute("SELECT id FROM collections")}
                for mid, wanted in snap["collections"].items():
                    if mid not in live:
                        continue
                    wanted = {c for c in wanted if c in valid}
                    current = {r["collection_id"] for r in conn.execute(
                        "SELECT collection_id FROM collection_media WHERE media_id = ?", (mid,))}
                    conn.executemany(
                        "INSERT OR IGNORE INTO collection_media (collection_id, media_id) VALUES (?, ?)",
                        [(c, mid) for c in wanted - current])
                    conn.executemany(
                        "DELETE FROM collection_media WHERE collection_id = ? AND media_id = ?",
                        [(c, mid) for c in current - wanted])
            if "trash" in snap:
                conn.executemany(
                    "UPDATE media SET trashed_at = ? WHERE id = ?",
                    [(v, m) for m, v in snap["trash"].items() if m in live],
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def _apply_tags(self, tag_snap: dict, live: set[str]):
        conn = self.conn
        scope = tag_snap["scope"]
        tags = self._db.tags
        for name in scope:
            wanted_media = {m for m, names in tag_snap["present"].items()
                            if name in names and m in live}
            unwanted_media = [m for m in tag_snap["present"]
                              if m in live and m not in wanted_media]
            row = conn.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()
            if wanted_media:
                tag_id = row["id"] if row else tags._get_or_create_tag(name)
                conn.executemany(
                    "INSERT OR IGNORE INTO media_tags (media_id, tag_id) VALUES (?, ?)",
                    [(m, tag_id) for m in wanted_media])
            elif row is None and name in tag_snap["existing"]:
                # Tag row existed at snapshot time (possibly unused) but
                # has since been deleted -- bring it back.
                tags._get_or_create_tag(name)
                row = conn.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()
            if row and unwanted_media:
                conn.executemany(
                    "DELETE FROM media_tags WHERE media_id = ? AND tag_id = ?",
                    [(m, row["id"]) for m in unwanted_media])
            # A tag that didn't exist when this snapshot was taken (it was
            # created by the operation being undone) and is now unused
            # shouldn't linger as an empty sidebar entry.
            if name not in tag_snap["existing"]:
                row = conn.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()
                if row and not conn.execute(
                    "SELECT 1 FROM media_tags WHERE tag_id = ? LIMIT 1", (row["id"],)
                ).fetchone():
                    conn.execute("DELETE FROM tags WHERE id = ?", (row["id"],))

    # ----------------------------------------------- duplicate merging

    def merge_metadata(self, keeper_id: str, duplicate_ids: list[str]) -> None:
        """Copies tags and collection membership from `duplicate_ids`
        onto `keeper_id`, and raises the keeper's star rating to the
        highest of the group, so trashing the duplicates loses nothing."""
        dupes = [d for d in duplicate_ids if d != keeper_id]
        if not dupes:
            return
        ph = ",".join("?" * len(dupes))
        conn = self.conn
        try:
            conn.execute(
                f"""INSERT OR IGNORE INTO media_tags (media_id, tag_id)
                    SELECT ?, tag_id FROM media_tags WHERE media_id IN ({ph})""",
                [keeper_id, *dupes])
            conn.execute(
                f"""INSERT OR IGNORE INTO collection_media (collection_id, media_id)
                    SELECT collection_id, ? FROM collection_media WHERE media_id IN ({ph})""",
                [keeper_id, *dupes])
            conn.execute(
                f"""UPDATE media SET star = MAX(star,
                       (SELECT COALESCE(MAX(star), 0) FROM media WHERE id IN ({ph})))
                    WHERE id = ?""",
                [*dupes, keeper_id])
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    # ------------------------------------------------- tag-branch delete

    def snapshot_tag_branch(self, path: str) -> dict:
        """Everything delete_tag_branch(path) would destroy: the tag rows
        (with their colors) and which media carried them."""
        like = f"{path}:%"
        tags = [dict(r) for r in self.conn.execute(
            "SELECT name, namespace, color FROM tags WHERE name = ? OR name LIKE ? ORDER BY name",
            (path, like))]
        pairs = [(r["media_id"], r["name"]) for r in self.conn.execute(
            """SELECT mt.media_id, t.name FROM media_tags mt
               JOIN tags t ON t.id = mt.tag_id
               WHERE t.name = ? OR t.name LIKE ?""", (path, like))]
        return {"path": path, "tags": tags, "pairs": pairs}

    def restore_tag_branch(self, snap: dict) -> None:
        conn = self.conn
        try:
            for t in snap["tags"]:
                if not conn.execute("SELECT 1 FROM tags WHERE name = ?", (t["name"],)).fetchone():
                    conn.execute(
                        "INSERT INTO tags (name, namespace, color) VALUES (?, ?, ?)",
                        (t["name"], t["namespace"], t["color"]))
                elif t["color"]:
                    conn.execute("UPDATE tags SET color = ? WHERE name = ? AND color IS NULL",
                                 (t["color"], t["name"]))
            ids = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM tags")}
            live = {r["id"] for r in conn.execute("SELECT id FROM media")}
            conn.executemany(
                "INSERT OR IGNORE INTO media_tags (media_id, tag_id) VALUES (?, ?)",
                [(m, ids[n]) for m, n in snap["pairs"] if m in live and n in ids])
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def rename_would_merge(self, old_path: str, new_path: str) -> bool:
        """True if renaming old_path -> new_path would collide with an
        existing tag (a merge, which can't be cleanly reversed)."""
        rows = self.conn.execute(
            "SELECT name FROM tags WHERE name = ? OR name LIKE ?",
            (old_path, f"{old_path}:%")).fetchall()
        for r in rows:
            target = new_path + r["name"][len(old_path):]
            if target != r["name"] and self.conn.execute(
                "SELECT 1 FROM tags WHERE name = ?", (target,)
            ).fetchone():
                return True
        return False
