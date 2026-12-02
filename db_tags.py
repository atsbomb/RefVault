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
Tags repository: colon-namespaced tags (e.g. "anatomy:hands"), their
sidebar tree, preset colors, and batch tag/untag operations.
"""
from __future__ import annotations

from db_base import _Repo


class TagRepository(_Repo):

    def _get_or_create_tag(self, name: str) -> int:
        name = name.strip()
        namespace = name.rsplit(":", 1)[0] if ":" in name else None
        cur = self.conn.execute("SELECT id FROM tags WHERE name = ?", (name,))
        row = cur.fetchone()
        if row:
            return row["id"]
        cur = self.conn.execute(
            "INSERT INTO tags (name, namespace) VALUES (?, ?)", (name, namespace)
        )
        return cur.lastrowid

    def create_tag(self, name: str) -> int:
        """Creates a standalone tag with no media attached yet (used by
        the sidebar's 'New Tag…' context menu entry), or returns the id
        of the matching tag if one already exists. get_tag_tree() still
        surfaces zero-usage tags, so it shows up right away with a (0)
        count. Unlike _get_or_create_tag's other caller (batch_tag_media,
        which commits once after all its changes), this commits on its
        own since there's no batched tagging step to piggyback on."""
        tag_id = self._get_or_create_tag(name)
        self.conn.commit()
        return tag_id

    def set_tag_color(self, tag_name: str, color: str | None):
        """Sets (or, with color=None, clears) the preset color hex for
        a root-level tag (one with no ":" in its name), used by the
        sidebar's 'Set Color' submenu. Color is only ever assigned at
        the namespace root; every tag nested under it inherits that
        same color at read time (see get_tag_tree()) rather than
        storing its own, so a sub-tag moved under a different parent
        automatically picks up its new parent's color. A no-op if
        tag_name isn't a root tag -- the submenu is only ever shown on
        a root node, so this is just a defensive guard against stale
        callers.

        A root segment can exist in the sidebar tree purely as an
        implied prefix -- e.g. only "anatomy:hands" was ever created,
        so "anatomy" itself has no row in `tags` yet (get_tag_tree()
        synthesizes it on the fly for display). Without a real row
        there, an UPDATE here would silently match nothing, which is
        what made coloring a 0-item root look broken. _get_or_create_tag
        materializes that row first (harmless no-op if it already
        exists) so the color has something to attach to."""
        if ":" in tag_name:
            return
        self._get_or_create_tag(tag_name)
        self.conn.execute(
            "UPDATE tags SET color = ? WHERE name = ?", (color, tag_name)
        )
        self.conn.commit()

    def batch_tag_media(self, media_ids: list[str], add_tags: list[str], remove_tags: list[str]):
        """Executes tag modifications across multiple selected media items
        in a single DB transaction."""
        try:
            for tag_name in add_tags:
                tag_id = self._get_or_create_tag(tag_name)
                self.conn.executemany(
                    "INSERT OR IGNORE INTO media_tags (media_id, tag_id) VALUES (?, ?)",
                    [(mid, tag_id) for mid in media_ids],
                )
            for tag_name in remove_tags:
                cur = self.conn.execute(
                    "SELECT id FROM tags WHERE name = ?", (tag_name.strip(),)
                )
                row = cur.fetchone()
                if row:
                    self.conn.executemany(
                        "DELETE FROM media_tags WHERE media_id = ? AND tag_id = ?",
                        [(mid, row["id"]) for mid in media_ids],
                    )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def get_all_tags(self) -> list[dict]:
        """Fetches all tags, usage counts, and their preset color (if
        any) grouped by namespace for the sidebar tree."""
        rows = self.conn.execute(
            """SELECT t.id, t.name, t.namespace, t.color, COUNT(mt.media_id) AS usage_count
               FROM tags t
               LEFT JOIN media_tags mt ON mt.tag_id = t.id
               GROUP BY t.id
               ORDER BY t.namespace IS NULL, t.namespace, t.name"""
        ).fetchall()
        return [dict(r) for r in rows]

    def get_tag_tree(self) -> list[dict]:
        """Builds a nested tag tree for the sidebar, splitting each tag's
        name on ":" at every level (not just the first). A tag like "A:B"
        is nested as a child of "A" rather than listed as an unrelated
        entry.

        Each node dict: {segment, full_path, count, color, children},
        where count is the number of distinct media items tagged with
        this exact path (not including nested sub-tags -- a parent tag
        only ever matches its own exact tag; selecting a sub-tag too is
        a separate, explicit click/selection), and color is always the
        color of this path's root segment (the part before the first
        ":"), never its own row. Color is only ever stored on root-level
        tags (see set_tag_color()); every descendant looks it up from
        its current root at build time, so re-parenting a sub-tag (via
        rename_tag_branch) automatically picks up whatever color the
        new parent has, with nothing to migrate.
        """
        tag_rows = self.conn.execute("SELECT name, color FROM tags").fetchall()
        tag_names = [r["name"] for r in tag_rows]
        # Only root-level rows (no ":") ever carry a color; this maps
        # root segment -> color for the lookup below.
        color_by_root = {
            r["name"]: r["color"] for r in tag_rows if ":" not in r["name"]
        }

        # distinct media per exact tag path (trashed items don't count)
        media_by_path: dict[str, set[str]] = {}
        for row in self.conn.execute(
            """SELECT t.name, mt.media_id FROM tags t
               JOIN media_tags mt ON mt.tag_id = t.id
               JOIN media m ON m.id = mt.media_id
               WHERE m.trashed_at IS NULL"""
        ):
            media_by_path.setdefault(row["name"], set()).add(row["media_id"])

        def finalize(level: dict) -> list[dict]:
            nodes = []
            for path, entry in sorted(
                level.items(), key=lambda kv: kv[1]["segment"].lower()
            ):
                root_segment = entry["full_path"].split(":", 1)[0]
                nodes.append({
                    "segment": entry["segment"],
                    "full_path": entry["full_path"],
                    "count": len(media_by_path.get(entry["full_path"], ())),
                    "color": color_by_root.get(root_segment),
                    "children": finalize(entry["children"]),
                })
            return nodes

        # build the tag tree from tag names alone, so unused tags (0 media)
        # still show up
        nested: dict = {}
        for name in tag_names:
            level = nested
            acc = []
            for part in name.split(":"):
                acc.append(part)
                path = ":".join(acc)
                if path not in level:
                    level[path] = {"segment": part, "full_path": path, "children": {}}
                level = level[path]["children"]

        return finalize(nested)

    def count_media_for_tag_prefix(self, path: str) -> int:
        """Distinct media count for a tag path and everything nested under
        it (used for delete-confirmation messages)."""
        rows = self.conn.execute(
            """SELECT COUNT(DISTINCT mt.media_id) AS c
               FROM media_tags mt
               JOIN tags t ON t.id = mt.tag_id
               JOIN media m ON m.id = mt.media_id
               WHERE (t.name = ? OR t.name LIKE ?) AND m.trashed_at IS NULL""",
            (path, f"{path}:%"),
        ).fetchone()
        return rows["c"] if rows else 0

    def delete_tag_branch(self, path: str):
        """Deletes the tag at `path` (if it exists as an actual tag) and
        every tag nested underneath it, e.g. deleting "A" also removes
        "A:B" and "A:B:C". Cascades to media_tags via the FK."""
        self.conn.execute(
            "DELETE FROM tags WHERE name = ? OR name LIKE ?",
            (path, f"{path}:%"),
        )
        self.conn.commit()

    def rename_tag_branch(self, old_path: str, new_path: str):
        """Renames the tag at `old_path` to `new_path`, and rewrites every
        tag nested underneath it accordingly, e.g. renaming "A" to "Z"
        also turns "A:B" into "Z:B" and "A:B:C" into "Z:B:C".

        If the new name (or a rewritten descendant name) already
        collides with an existing tag, the two tags are merged: every
        media item tagged with the old tag ends up tagged with the
        existing one instead, and the old tag row is dropped. This
        avoids violating the UNIQUE constraint on tags.name.
        """
        old_path = old_path.strip()
        new_path = new_path.strip()
        if not old_path or not new_path or old_path == new_path:
            return
        rows = self.conn.execute(
            "SELECT id, name FROM tags WHERE name = ? OR name LIKE ?",
            (old_path, f"{old_path}:%"),
        ).fetchall()
        try:
            for row in rows:
                old_name = row["name"]
                suffix = old_name[len(old_path):]  # "" for the tag itself, ":rest" for descendants
                new_name = f"{new_path}{suffix}"
                namespace = new_name.rsplit(":", 1)[0] if ":" in new_name else None

                existing = self.conn.execute(
                    "SELECT id FROM tags WHERE name = ?", (new_name,)
                ).fetchone()
                if existing and existing["id"] != row["id"]:
                    # Name collision: merge this tag's media into the
                    # already-existing target tag, then drop the old one.
                    self.conn.execute(
                        """INSERT OR IGNORE INTO media_tags (media_id, tag_id)
                           SELECT media_id, ? FROM media_tags WHERE tag_id = ?""",
                        (existing["id"], row["id"]),
                    )
                    self.conn.execute("DELETE FROM tags WHERE id = ?", (row["id"],))
                else:
                    self.conn.execute(
                        "UPDATE tags SET name = ?, namespace = ? WHERE id = ?",
                        (new_name, namespace, row["id"]),
                    )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def get_media_tags(self, media_id: str) -> list[str]:
        rows = self.conn.execute(
            """SELECT t.name FROM tags t
               JOIN media_tags mt ON mt.tag_id = t.id
               WHERE mt.media_id = ?
               ORDER BY t.name""",
            (media_id,),
        ).fetchall()
        return [r["name"] for r in rows]
