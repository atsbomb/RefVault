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
catalog.json: a human-readable copy of everything library.db knows that
can't be re-derived from the original files -- filenames, tags (and tag
colors), stars, collections, trash state, dates.

Why it exists: originals are stored under hash names, so if library.db
and all its backups were ever lost, the images would survive but every
tag and filename would not. With catalog.json next to them, a vault can
be rebuilt from its own folder.

Pure Python + sqlite3 (no Qt). Three jobs:
  * build/write the catalog (atomically, never clobbering a good one
    with a much smaller one),
  * find usable catalog files for a vault,
  * rebuild an empty library.db from a catalog and/or the files in
    storage/.
Anything read back from a catalog is validated before use -- ids become
file paths, so they must be exactly 64 hex characters.
"""
from __future__ import annotations

import datetime
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from extensions_config import PREVIEWABLE_EXTENSIONS, VIDEO_EXTENSIONS

CATALOG_FORMAT = "refvault-catalog"
CATALOG_VERSION = 1
CATALOG_NAME = "catalog.json"

# If a new catalog has less than this fraction of the previous one's
# items, the previous file is archived before being replaced -- so a
# reset/empty database can never silently erase the only good copy.
SHRINK_ARCHIVE_RATIO = 0.5
MAX_SHRINK_ARCHIVES = 5

_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_EXT_RE = re.compile(r"^[a-z0-9]{1,8}$")


class CatalogError(Exception):
    pass


def catalog_path(paths) -> Path:
    return paths.root / CATALOG_NAME


# ------------------------------------------------------------------ build

def build_catalog(conn) -> dict:
    tags_by_media: dict[str, list[str]] = {}
    for r in conn.execute(
        """SELECT mt.media_id, t.name FROM media_tags mt
           JOIN tags t ON t.id = mt.tag_id ORDER BY t.name"""
    ):
        tags_by_media.setdefault(r[0], []).append(r[1])
    cols = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM collections")}
    cols_by_media: dict[str, list[str]] = {}
    for r in conn.execute("SELECT media_id, collection_id FROM collection_media"):
        if r[1] in cols:
            cols_by_media.setdefault(r[0], []).append(cols[r[1]])

    media = []
    for r in conn.execute(
        """SELECT id, original_filename, file_ext, file_size, width, height,
                  star, scrub_frame_count, date_added, trashed_at
           FROM media ORDER BY date_added, id"""
    ):
        media.append({
            "id": r[0], "filename": r[1], "ext": r[2], "size": r[3],
            "width": r[4], "height": r[5], "star": r[6],
            "scrub_frames": r[7], "added": r[8], "trashed": r[9],
            "tags": tags_by_media.get(r[0], []),
            "collections": sorted(cols_by_media.get(r[0], [])),
        })
    return {
        "format": CATALOG_FORMAT,
        "version": CATALOG_VERSION,
        "exported_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "tags": [{"name": r[0], "color": r[1]} for r in
                 conn.execute("SELECT name, color FROM tags ORDER BY name")],
        "collections": [{"name": r[1], "created": r[2]} for r in
                        conn.execute("SELECT id, name, date_created FROM collections ORDER BY name")],
        "media": media,
    }


def _atomic_write_json(path: Path, data: dict):
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _count_media_in_file(path: Path) -> int:
    try:
        return len(read_catalog(path)["media"])
    except Exception:
        return 0


def write_catalog(paths, catalog: dict | None = None, *, conn=None) -> Path:
    """Writes <vault>/catalog.json atomically. Pass either a prebuilt
    catalog or a connection to build one from."""
    if catalog is None:
        catalog = build_catalog(conn)
    dest = catalog_path(paths)
    if dest.exists():
        old_count = _count_media_in_file(dest)
        if old_count and len(catalog["media"]) < old_count * SHRINK_ARCHIVE_RATIO:
            paths.backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            os.replace(dest, paths.backup_dir / f"catalog_shrunk_{stamp}.json")
            archives = sorted(paths.backup_dir.glob("catalog_shrunk_*.json"))
            for old in archives[:-MAX_SHRINK_ARCHIVES]:
                old.unlink(missing_ok=True)
    _atomic_write_json(dest, catalog)
    return dest


def write_catalog_copy(dest: Path, conn) -> Path:
    """Same content, to an arbitrary path (used to pair a catalog with
    each library.db backup snapshot)."""
    _atomic_write_json(dest, build_catalog(conn))
    return dest


# ------------------------------------------------------------------- read

def read_catalog(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CatalogError(f"Can't read {Path(path).name}: {exc}") from exc
    if not isinstance(data, dict) or data.get("format") != CATALOG_FORMAT:
        raise CatalogError(f"{Path(path).name} is not a RefVault catalog.")
    if not isinstance(data.get("version"), int) or data["version"] > CATALOG_VERSION:
        raise CatalogError(
            f"{Path(path).name} was written by a newer RefVault (format "
            f"{data.get('version')!r}); update the app to read it.")
    if not isinstance(data.get("media"), list):
        raise CatalogError(f"{Path(path).name} has no item list.")
    return data


def find_catalog_sources(paths) -> list[Path]:
    """Candidate catalog files, best first: the live catalog.json, then
    backup-paired copies newest first."""
    out = []
    live = catalog_path(paths)
    if live.exists():
        out.append(live)
    if paths.backup_dir.exists():
        extra = sorted(paths.backup_dir.glob("catalog_*.json"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
        out.extend(extra)
    return out


# ---------------------------------------------------------------- rebuild

def iter_storage_files(paths):
    """(media_id, ext, path) for every well-formed original in storage/."""
    if not paths.storage_dir.exists():
        return
    for dirpath, _dirs, files in os.walk(paths.storage_dir):
        for name in files:
            stem, dot, ext = name.rpartition(".")
            ext = ext.lower()
            if dot and _HASH_RE.match(stem) and ext in PREVIEWABLE_EXTENSIONS:
                yield stem, ext, Path(dirpath) / name


def vault_needs_rebuild(conn, paths) -> bool:
    """True when the database holds no items at all but storage/ still
    has originals -- the signature of a lost/reset library.db."""
    if conn.execute("SELECT 1 FROM media LIMIT 1").fetchone():
        return False
    return next(iter_storage_files(paths), None) is not None


@dataclass
class RebuildReport:
    restored: int = 0           # items restored with their catalog metadata
    recovered_files: int = 0    # files found in storage/ but not in the catalog
    missing_files: int = 0      # catalog entries whose original is gone
    skipped_invalid: int = 0    # malformed catalog entries
    tags: int = 0
    collections: int = 0
    used_catalog: str | None = None
    notes: list[str] = field(default_factory=list)


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _probe_size(path: Path, ext: str) -> tuple[int, int]:
    if ext in VIDEO_EXTENSIONS:
        try:
            from ingest import _probe_video_dimensions
            return _probe_video_dimensions(path) or (0, 0)
        except Exception:
            return (0, 0)
    try:
        from PIL import Image
        with Image.open(path) as img:
            return img.size
    except Exception:
        return (0, 0)


def rebuild_from(conn, paths, catalog: dict | None, source_name: str | None = None) -> RebuildReport:
    """Fills an EMPTY database from `catalog` (may be None) plus whatever
    is in storage/. One transaction: all or nothing."""
    report = RebuildReport(used_catalog=source_name)
    if conn.execute("SELECT 1 FROM media LIMIT 1").fetchone():
        raise CatalogError("Refusing to rebuild into a database that already has items.")

    on_disk = {mid: (ext, p) for mid, ext, p in iter_storage_files(paths)}
    try:
        tag_ids: dict[str, int] = {}

        def tag_id(name: str) -> int:
            if name not in tag_ids:
                ns = name.rsplit(":", 1)[0] if ":" in name else None
                row = conn.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()
                tag_ids[name] = row[0] if row else conn.execute(
                    "INSERT INTO tags (name, namespace) VALUES (?, ?)", (name, ns)).lastrowid
            return tag_ids[name]

        col_ids: dict[str, int] = {}

        def col_id(name: str) -> int:
            if name not in col_ids:
                row = conn.execute("SELECT id FROM collections WHERE name = ?", (name,)).fetchone()
                col_ids[name] = row[0] if row else conn.execute(
                    "INSERT INTO collections (name) VALUES (?)", (name,)).lastrowid
            return col_ids[name]

        seen: set[str] = set()
        if catalog:
            for entry in catalog["media"]:
                if not isinstance(entry, dict):
                    report.skipped_invalid += 1
                    continue
                mid, ext = entry.get("id"), str(entry.get("ext", "")).lower()
                if not (isinstance(mid, str) and _HASH_RE.match(mid)
                        and _EXT_RE.match(ext) and ext in PREVIEWABLE_EXTENSIONS):
                    report.skipped_invalid += 1
                    continue
                if mid in seen:
                    continue
                if mid not in on_disk:
                    report.missing_files += 1
                    continue
                seen.add(mid)
                actual_ext, fpath = on_disk[mid]
                w, h = _int(entry.get("width")), _int(entry.get("height"))
                if w <= 0 or h <= 0:
                    w, h = _probe_size(fpath, actual_ext)
                scrub = _int(entry.get("scrub_frames"))
                if scrub and not paths.scrub_path(mid).exists():
                    scrub = 0
                added = entry.get("added")
                conn.execute(
                    """INSERT INTO media (id, original_filename, file_ext, file_size, width,
                           height, aspect_ratio, star, scrub_frame_count, date_added, trashed_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP), ?)""",
                    (mid, str(entry.get("filename") or f"{mid[:8]}.{actual_ext}"), actual_ext,
                     fpath.stat().st_size, w, h, (w / h) if h > 0 else 1.0,
                     max(0, min(3, _int(entry.get("star")))), scrub,
                     added if isinstance(added, str) else None,
                     entry.get("trashed") if isinstance(entry.get("trashed"), str) else None))
                for name in entry.get("tags") or []:
                    if isinstance(name, str) and name.strip():
                        conn.execute("INSERT OR IGNORE INTO media_tags VALUES (?, ?)",
                                     (mid, tag_id(name.strip())))
                for name in entry.get("collections") or []:
                    if isinstance(name, str) and name.strip():
                        conn.execute(
                            "INSERT OR IGNORE INTO collection_media (collection_id, media_id) VALUES (?, ?)",
                            (col_id(name.strip()), mid))
                report.restored += 1

            # Tags/collections that exist with no items (created by hand).
            for t in catalog.get("tags") or []:
                if isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"].strip():
                    tid = tag_id(t["name"].strip())
                    color = t.get("color")
                    if isinstance(color, str) and ":" not in t["name"]:
                        conn.execute("UPDATE tags SET color = ? WHERE id = ?", (color, tid))
            for c in catalog.get("collections") or []:
                if isinstance(c, dict) and isinstance(c.get("name"), str) and c["name"].strip():
                    col_id(c["name"].strip())

        # Originals the catalog never heard of (imported after its last
        # write, or no catalog at all): keep them, with what we can infer.
        for mid, (ext, fpath) in on_disk.items():
            if mid in seen:
                continue
            w, h = _probe_size(fpath, ext)
            scrub = 0
            conn.execute(
                """INSERT INTO media (id, original_filename, file_ext, file_size, width, height,
                       aspect_ratio, scrub_frame_count) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (mid, f"recovered_{mid[:8]}.{ext}", ext, fpath.stat().st_size, w, h,
                 (w / h) if h > 0 else 1.0, scrub))
            report.recovered_files += 1

        report.tags = conn.execute("SELECT COUNT(*) FROM tags").fetchone()[0]
        report.collections = conn.execute("SELECT COUNT(*) FROM collections").fetchone()[0]
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return report
