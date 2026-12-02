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
Thumbnail grid: a QAbstractListModel backing a QListView in IconMode,
plus a QStyledItemDelegate that lazily loads WebP thumbnails into a
QPixmapCache as items scroll into view, and paints selection /
favorite overlays.

For GIF/video items, hovering the mouse over a tile scrubs through a
handful of frames sampled across the animation/clip at import time
(see ingest.py's SCRUB_FRAME_COUNT sprite sheet) based on the mouse's
horizontal position within the tile -- MediaGridView tracks the hover
position and tells ThumbnailDelegate which sampled frame to paint;
neither ever opens/decodes the actual GIF or video file itself, only
the small pre-built sprite sheet.

The model also supports dragging the current selection out to other
widgets: internally to the tag sidebar (for drag-and-drop bulk
tagging), and externally to other applications (a file manager, chat
app, image editor, browser upload dropzone, etc). Selected media ids
are encoded as newline-separated text under the MEDIA_ID_MIME mime
type for the internal case -- consumers should not assume ordering
beyond "first-selected-first" and should de-duplicate if needed. For
the external case, the same QMimeData also carries standard
`text/uri-list` file:// URLs (and, for a single-item selection, raw
image pixel data) so drop targets that only understand ordinary file
or image drags -- i.e. anything outside RefVault -- still work.

Every dragged-out file is staged under its original filename rather
than the hash-named file it's actually stored as -- see
MediaGridModel._drag_export_path.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from PySide6.QtCore import (
    QAbstractListModel, QMimeData, QModelIndex, QObject, QPoint, QRect,
    QRunnable, QSize, Qt, QTemporaryDir, QThreadPool, QUrl, Signal,
)
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen, QPixmap, QPixmapCache, QPolygon
from PySide6.QtWidgets import QAbstractItemView, QListView, QStyle, QStyledItemDelegate
from middle_mouse_pan import MiddleMousePanMixin

from theme import TILE_BG, ACCENT, FAVORITE
from ingest import media_kind

CELL_SIZE = 160
MIN_CELL_SIZE = 80
MAX_CELL_SIZE = 320
THUMB_MARGIN = 6
PLACEHOLDER_ICON_COLOR = "#c3c4ca"  # greyed-out glyph for not-yet-loaded thumbnails
IdRole = Qt.UserRole + 1
StarRole = Qt.UserRole + 2
CachePathRole = Qt.UserRole + 3
FilenameRole = Qt.UserRole + 4
FileExtRole = Qt.UserRole + 5
ScrubPathRole = Qt.UserRole + 6
ScrubFrameCountRole = Qt.UserRole + 7

MEDIA_ID_MIME = "application/x-refvault-media-ids"


class MediaGridModel(QAbstractListModel):
    """Thin wrapper around a list[dict] of media rows (as returned by
    RefVaultController.get_media_grid)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows: list[dict] = []
        # id -> index into self._rows, kept in sync by set_rows/append_rows
        # (the only two places _rows is mutated) so update_row/row_for_id
        # don't have to linear-scan on every star toggle, drag, etc.
        self._id_index: dict[str, int] = {}
        self._refpack_paths = None  # set via set_refpack_paths
        # Backing store for _drag_export_path()'s staged, correctly-
        # named copies/hardlinks -- see that method's docstring. A
        # QTemporaryDir (rather than plain tempfile) removes its whole
        # directory tree automatically when this model is destroyed,
        # i.e. on app exit, so nothing needs explicit cleanup.
        self._drag_staging_dir = QTemporaryDir()

    def set_refpack_paths(self, paths):
        self._refpack_paths = paths

    def set_rows(self, rows: list[dict]):
        self.beginResetModel()
        self._rows = rows
        self._id_index = {row["id"]: i for i, row in enumerate(rows)}
        self.endResetModel()

    def append_rows(self, rows: list[dict]):
        if not rows:
            return
        start = len(self._rows)
        self.beginInsertRows(QModelIndex(), start, start + len(rows) - 1)
        for offset, row in enumerate(rows):
            self._id_index[row["id"]] = start + offset
        self._rows.extend(rows)
        self.endInsertRows()

    def update_row(self, media_id: str, **fields):
        i = self._id_index.get(media_id)
        if i is None:
            return
        self._rows[i].update(fields)
        idx = self.index(i)
        self.dataChanged.emit(idx, idx)

    def row_for_id(self, media_id: str) -> dict | None:
        i = self._id_index.get(media_id)
        return None if i is None else self._rows[i]

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._rows)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self._rows)):
            return None
        row = self._rows[index.row()]
        if role == IdRole:
            return row["id"]
        if role == StarRole:
            return int(row.get("star", 0) or 0)
        if role == FilenameRole:
            return row.get("original_filename", "")
        if role == FileExtRole:
            return row.get("file_ext", "")
        if role == CachePathRole:
            if self._refpack_paths is None:
                return None
            return str(self._refpack_paths.cache_path(row["id"]))
        if role == ScrubFrameCountRole:
            return int(row.get("scrub_frame_count") or 0)
        if role == ScrubPathRole:
            if self._refpack_paths is None or not row.get("scrub_frame_count"):
                return None
            return str(self._refpack_paths.scrub_path(row["id"]))
        if role == Qt.DisplayRole:
            return row.get("original_filename", "")
        return None

    def flags(self, index):
        if not index.isValid():
            return Qt.NoItemFlags
        return Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsDragEnabled

    def mimeTypes(self):
        return [MEDIA_ID_MIME, "text/uri-list"]

    def mimeData(self, indexes):
        seen: set[str] = set()
        ids: list[str] = []
        urls: list[QUrl] = []
        for idx in indexes:
            media_id = idx.data(IdRole)
            if media_id and media_id not in seen:
                seen.add(media_id)
                ids.append(media_id)
                file_path = self._drag_export_path(media_id)
                if file_path is not None:
                    urls.append(QUrl.fromLocalFile(str(file_path)))

        mime = QMimeData()
        # Internal format: which items were dragged (used by the tag
        # sidebar's drop-to-bulk-tag handler).
        mime.setData(MEDIA_ID_MIME, "\n".join(ids).encode("utf-8"))
        # External format: real file:// URLs, so dropping onto a file
        # manager, chat app, image editor, or browser upload dropzone
        # works like dragging any other file(s).
        if urls:
            mime.setUrls(urls)
        # Also attach raw pixel data for a single-item drag, for drop
        # targets that only look for image data (e.g. pasting straight
        # into a document) rather than a file reference. Silently a
        # no-op for videos since QImage can't decode them -- isNull()
        # catches it.
        if len(urls) == 1:
            image = QImage(urls[0].toLocalFile())
            if not image.isNull():
                mime.setImageData(image)
        return mime

    def _drag_export_path(self, media_id: str) -> Path | None:
        """The file dragged/exported to other apps for this item,
        staged under its *original* filename rather than the hash-
        named file it's actually stored as under storage/ (every file
        in storage/ is named by content hash for dedup -- see
        RefpackPaths.storage_path in db_schema.py -- so without this
        staging step, an app you drop into would see e.g.
        "25d1ed20ae….png" instead of "reference.png"). Delegates the
        actual staging to _staged_drag_path() below."""
        if self._refpack_paths is None:
            return None
        row = self.row_for_id(media_id)
        if row is None:
            return None

        original_filename = row.get("original_filename") or media_id
        real_path = self._refpack_paths.storage_path(media_id, row.get("file_ext", ""))
        if not real_path.exists():
            return None
        return self._staged_drag_path(media_id, real_path, original_filename)

    def _staged_drag_path(self, media_id: str, real_path: Path, display_name: str) -> Path:
        """Hardlinks (falling back to a real copy if hardlinking isn't
        possible -- different drive, permissions, filesystem that
        doesn't support it) real_path into a per-item subfolder of a
        session-scoped temp dir under display_name. Hardlinking is
        near-instant and doesn't duplicate bytes on disk (same inode),
        so this stays cheap even for a large video; it only
        needs an actual copy on the rarer cross-volume/permission-
        denied case. Re-used across repeated drags of the same item
        within one session -- only (re)created if missing.

        Falls back to returning real_path itself (the hash-named file)
        if staging isn't possible at all, so a drag still works even
        in that edge case -- just without the friendlier filename."""
        if not self._drag_staging_dir.isValid():
            return real_path
        item_dir = Path(self._drag_staging_dir.path()) / media_id
        item_dir.mkdir(parents=True, exist_ok=True)
        staged = item_dir / display_name
        if not staged.exists():
            try:
                os.link(real_path, staged)
            except OSError:
                try:
                    shutil.copy2(real_path, staged)
                except OSError:
                    return real_path
        return staged


class _ImageLoadSignals(QObject):
    """Cross-thread handoff for _ImageLoadTask. A QRunnable can't emit
    Qt signals itself, so each task carries one of these; `loaded`
    fires on the GUI thread (default queued connection) once the
    decode finishes."""
    loaded = Signal(str, QImage)


class _ImageLoadTask(QRunnable):
    """Decodes one thumbnail/scrub-sprite WebP off the GUI thread.

    Exists because cache_path/scrub_path live under the .refpack
    directory, which for Atsushi is a Google Drive-synced folder: the
    first read of a file Drive hasn't fetched locally yet blocks until
    it lands. That read used to happen straight inside
    ThumbnailDelegate.paint() via QPixmap(cache_path), which stalled
    the whole UI thread -- including cursor/selection movement -- for
    as long as Drive took. Now the blocking read happens here, on the
    shared QThreadPool (same pattern as ingest.py's workers), and
    paint() just shows a "loading…" placeholder until `loaded` fires
    and the result lands in QPixmapCache."""

    def __init__(self, path: str, signals: _ImageLoadSignals):
        super().__init__()
        self.path = path
        self.signals = signals
        self.setAutoDelete(True)

    def run(self):
        if not Path(self.path).exists():
            return
        image = QImage(self.path)
        if image.isNull():
            return
        self.signals.loaded.emit(self.path, image)


class ThumbnailDelegate(QStyledItemDelegate):
    """Paints a thumbnail cell: image, favorite star, selection ring.
    Uses QPixmapCache so scrolling doesn't re-decode WebP files that are
    already in view memory. Files not yet in the cache are decoded on a
    background QThreadPool task (see _ImageLoadTask) rather than inline
    in paint(), so a slow/cold read (e.g. Google Drive still fetching
    the file) never blocks the UI thread."""

    thumbnail_ready = Signal()

    def __init__(self, parent=None, cell_size: int = CELL_SIZE):
        super().__init__(parent)
        QPixmapCache.setCacheLimit(64 * 1024)  # KB
        self.cell_size = cell_size
        # Hover-scrub state, driven by MediaGridView's mouseMoveEvent
        # below. Keyed on media id (not row/QModelIndex) so it stays
        # valid across model resets/re-sorts that happen to leave the
        # same item under the mouse. frame_index is -1 whenever there's
        # nothing to scrub (still image, or no sprite for this item).
        self._hover_media_id: str | None = None
        self._hover_frame_index: int = -1
        # Paths currently being decoded on a background thread, so a
        # burst of repaints for the same still-loading item (e.g. while
        # scrolling) doesn't queue up duplicate _ImageLoadTasks.
        self._loading: set[str] = set()
        self._load_signals = _ImageLoadSignals()
        self._load_signals.loaded.connect(self._on_image_loaded)

    def _request_background_load(self, path: str):
        if path in self._loading:
            return
        self._loading.add(path)
        QThreadPool.globalInstance().start(_ImageLoadTask(path, self._load_signals))

    def _on_image_loaded(self, path: str, image: QImage):
        self._loading.discard(path)
        pixmap = QPixmap.fromImage(image)
        if not pixmap.isNull():
            QPixmapCache.insert(path, pixmap)
        # Let the view know something it previously painted as
        # "loading…" is ready now. The delegate doesn't track which
        # visualRect(s) that corresponds to, so this just asks for a
        # full viewport repaint -- cheap, since it only happens once
        # per completed background decode, not per frame.
        self.thumbnail_ready.emit()

    def reset_thumbnail_cache(self):
        """Forgets every cached/in-flight thumbnail decode so thumbnails
        rebuilt on disk (see self_heal.py) get picked up. Needed because
        a load that found a missing/unreadable file leaves its path in
        _loading, which would otherwise block any retry."""
        QPixmapCache.clear()
        self._loading.clear()
        self.thumbnail_ready.emit()

    def set_cell_size(self, size: int):
        self.cell_size = max(MIN_CELL_SIZE, min(MAX_CELL_SIZE, size))

    def set_hover(self, index: QModelIndex, fraction: float) -> bool:
        """Called by MediaGridView as the mouse moves over the grid.
        `fraction` is the mouse's horizontal position within the tile,
        0.0 (left edge) to 1.0 (right edge). Returns True iff the frame
        that will actually be painted changed, so the caller only needs
        to repaint when the visible result changes -- not on every
        pixel of mouse movement."""
        media_id = index.data(IdRole)
        frame_count = index.data(ScrubFrameCountRole) or 0
        if frame_count > 1:
            frame_index = min(frame_count - 1, int(fraction * frame_count))
        else:
            frame_index = -1
        changed = media_id != self._hover_media_id or frame_index != self._hover_frame_index
        self._hover_media_id = media_id
        self._hover_frame_index = frame_index
        return changed

    def clear_hover(self) -> bool:
        """Called when the mouse leaves the grid entirely. Returns True
        iff something was actually being scrubbed (so the caller knows
        whether a repaint is needed)."""
        had_hover = self._hover_frame_index >= 0
        self._hover_media_id = None
        self._hover_frame_index = -1
        return had_hover

    def sizeHint(self, option, index):
        return QSize(self.cell_size, self.cell_size)

    def _load_pixmap(self, cache_path: str) -> QPixmap | None:
        if not cache_path:
            return None
        key = cache_path
        pm = QPixmapCache.find(key)
        if pm is not None and not pm.isNull():
            return pm
        # Not decoded yet -- hand it to a background task instead of
        # reading it here (see _ImageLoadTask). paint() falls back to
        # its "loading…" placeholder for this call and any repaints
        # that land before `loaded` fires and repopulates the cache.
        self._request_background_load(cache_path)
        return None

    def _load_scaled_pixmap(self, cache_path: str, size: QSize) -> QPixmap | None:
        """Like _load_pixmap, but caches the already-scaled-to-cell-size
        result too. Without this, every repaint (including plain
        scrolling, which repaints every visible row) re-ran a
        SmoothTransformation scale on the full-resolution decoded image
        -- cheap for one tile, not cheap across a whole viewport of
        them every frame. Keyed on path + target size, so changing the
        thumbnail-size slider just populates a new set of entries
        rather than reusing stale ones."""
        key = f"{cache_path}@{size.width()}x{size.height()}"
        scaled = QPixmapCache.find(key)
        if scaled is not None and not scaled.isNull():
            return scaled
        pm = self._load_pixmap(cache_path)
        if pm is None:
            return None
        scaled = pm.scaled(size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        QPixmapCache.insert(key, scaled)
        return scaled

    def _load_scrub_frame(
        self, sprite_path: str, frame_count: int, frame_index: int, size: QSize
    ) -> QPixmap | None:
        """Slices one frame out of a scrub sprite sheet and scales it to
        `size`, caching both the full sprite and the scaled-frame result
        in QPixmapCache (same rationale as _load_scaled_pixmap above --
        this runs on every hovered repaint, not just once)."""
        if not sprite_path or frame_count <= 0:
            return None

        sprite_key = sprite_path
        sprite = QPixmapCache.find(sprite_key)
        if sprite is None or sprite.isNull():
            # Same cold-Drive-read hazard as _load_pixmap above -- kick
            # off a background decode rather than blocking here.
            self._request_background_load(sprite_path)
            return None

        frame_w = sprite.width() // frame_count
        if frame_w <= 0:
            return None
        frame_index = max(0, min(frame_count - 1, frame_index))

        scaled_key = f"{sprite_path}#{frame_index}@{size.width()}x{size.height()}"
        scaled = QPixmapCache.find(scaled_key)
        if scaled is not None and not scaled.isNull():
            return scaled

        frame = sprite.copy(QRect(frame_index * frame_w, 0, frame_w, sprite.height()))
        scaled = frame.scaled(size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        QPixmapCache.insert(scaled_key, scaled)
        return scaled

    def paint(self, painter: QPainter, option, index):
        painter.save()

        rect: QRect = option.rect
        inner = rect.adjusted(THUMB_MARGIN, THUMB_MARGIN, -THUMB_MARGIN, -THUMB_MARGIN)

        selected = bool(option.state & QStyle.State_Selected)

        # background
        painter.fillRect(rect, QColor(TILE_BG))

        scaled = None
        media_id = index.data(IdRole)
        if media_id is not None and media_id == self._hover_media_id and self._hover_frame_index >= 0:
            scaled = self._load_scrub_frame(
                index.data(ScrubPathRole),
                index.data(ScrubFrameCountRole) or 0,
                self._hover_frame_index,
                inner.size(),
            )

        cache_path = index.data(CachePathRole)
        if scaled is None:
            scaled = self._load_scaled_pixmap(cache_path, inner.size())
        if scaled is not None:
            x = inner.x() + (inner.width() - scaled.width()) // 2
            y = inner.y() + (inner.height() - scaled.height()) // 2
            painter.drawPixmap(x, y, scaled)
        else:
            self._paint_placeholder_icon(painter, inner)

        # selection ring — accent color, per Atsushi's Oekaki convention.
        # Bolder than a hairline on purpose (was 3px/#4da3ff): thin rings
        # were hard to spot against busy thumbnail content, especially
        # at smaller thumbnail sizes. Antialiasing is scoped to just
        # this stroke (rather than the whole paint()) since it's the
        # only thing here that benefits from it -- the pixmap blit
        # above doesn't need it, and turning it on unconditionally for
        # every tile on every repaint is wasted cost while scrolling.
        if selected:
            painter.setRenderHint(QPainter.Antialiasing)
            pen = QPen(QColor(ACCENT))
            pen.setWidth(4)
            painter.setPen(pen)
            painter.drawRoundedRect(rect.adjusted(3, 3, -3, -3), 8, 8)

        # star rating, top-right -- one glyph per star level (1-3), so
        # the count reads at a glance without needing a separate numeral.
        star_level = index.data(StarRole) or 0
        if star_level > 0:
            painter.setPen(QColor(FAVORITE))
            font = QFont()
            font.setPointSize(12)
            painter.setFont(font)
            painter.drawText(
                rect.adjusted(0, 4, -6, 0),
                Qt.AlignRight | Qt.AlignTop,
                "★" * star_level,
            )

        # Corner badge, bottom-right: a play triangle + extension label
        # for items that play back as video/GIF.
        badges = []
        kind = media_kind(index.data(FileExtRole) or "")
        if kind in ("gif", "video"):
            badges.append(("play", index.data(FileExtRole) or ""))
        if badges:
            self._paint_corner_badges(painter, rect, badges)

        painter.restore()

    def _paint_placeholder_icon(self, painter: QPainter, inner: QRect):
        """Muted generic "picture" glyph shown in place of a thumbnail
        that hasn't finished decoding yet (see _ImageLoadTask) --
        a framed mountain-and-sun icon, greyed out, the same idea as a
        browser's broken-image placeholder but read as "still loading"
        rather than "error". Swapped in here instead of the old
        "loading…" text label."""
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)

        side = min(inner.width(), inner.height()) * 0.42
        icon_rect = QRect(0, 0, int(side), int(side * 0.75))
        icon_rect.moveCenter(inner.center())

        color = QColor(PLACEHOLDER_ICON_COLOR)

        frame_pen = QPen(color)
        frame_pen.setWidth(2)
        painter.setPen(frame_pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(icon_rect, 4, 4)

        painter.setClipRect(icon_rect.adjusted(2, 2, -2, -2))
        painter.setPen(Qt.NoPen)
        painter.setBrush(color)

        # sun
        sun_d = max(4, int(icon_rect.height() * 0.28))
        sun_x = icon_rect.left() + int(icon_rect.width() * 0.16)
        sun_y = icon_rect.top() + int(icon_rect.height() * 0.14)
        painter.drawEllipse(QRect(sun_x, sun_y, sun_d, sun_d))

        # two overlapping mountain peaks
        base_y = icon_rect.bottom() - int(icon_rect.height() * 0.1)
        back_peak = QPolygon([
            QPoint(icon_rect.left() + int(icon_rect.width() * 0.32), base_y),
            QPoint(icon_rect.left() + int(icon_rect.width() * 0.64), icon_rect.top() + int(icon_rect.height() * 0.32)),
            QPoint(icon_rect.right() - int(icon_rect.width() * 0.02), base_y),
        ])
        front_peak = QPolygon([
            QPoint(icon_rect.left() + int(icon_rect.width() * 0.02), base_y),
            QPoint(icon_rect.left() + int(icon_rect.width() * 0.38), icon_rect.top() + int(icon_rect.height() * 0.48)),
            QPoint(icon_rect.left() + int(icon_rect.width() * 0.74), base_y),
        ])
        painter.drawPolygon(back_peak)
        painter.drawPolygon(front_peak)

        painter.setClipping(False)
        painter.restore()

    def _paint_corner_badges(self, painter: QPainter, rect: QRect, badges: list[tuple[str, str]]):
        """One consistent pill format for every corner badge -- an icon
        (play triangle) followed by "EXT" -- stacked bottom-up anchored
        to the tile's bottom-right corner. `badges` is a list of
        (icon_kind, extension) pairs, icon_kind being "play"
        (video/GIF playback -- see media_kind() in ingest.py), ordered
        closest-to-corner first."""
        painter.setRenderHint(QPainter.Antialiasing)

        font = QFont()
        font.setPointSize(8)
        font.setBold(True)
        painter.setFont(font)
        metrics = painter.fontMetrics()

        margin = 6
        gap = 4
        badge_h = 18
        icon_w = 14
        padding = 6
        y = rect.bottom() - margin - badge_h

        for icon_kind, ext in badges:
            label = ext.upper()
            text_width = metrics.horizontalAdvance(label)
            badge_w = icon_w + text_width + padding * 2
            badge_rect = QRect(rect.right() - margin - badge_w, y, badge_w, badge_h)

            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(0, 0, 0, 175))
            painter.drawRoundedRect(badge_rect, 4, 4)

            icon_rect = QRect(badge_rect.x() + padding, badge_rect.y(), icon_w, badge_h)
            if icon_kind == "play":
                cx, cy = icon_rect.center().x(), icon_rect.center().y()
                half = 5
                triangle = QPolygon([
                    QPoint(cx - half + 1, cy - half),
                    QPoint(cx - half + 1, cy + half),
                    QPoint(cx + half, cy),
                ])
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor("#ffffff"))
                painter.drawPolygon(triangle)

            painter.setPen(QColor("#ffffff"))
            text_rect = badge_rect.adjusted(icon_w + 2, 0, -padding, 0)
            painter.drawText(text_rect, Qt.AlignVCenter | Qt.AlignRight, label)

            y -= badge_h + gap


class MediaGridView(MiddleMousePanMixin, QListView):
    """QListView subclass adding mouse-driven hover-scrub for GIF/video
    tiles: as the mouse moves left-to-right across a tile, the
    delegate is told which sampled frame (see ingest.py's scrub sprite)
    corresponds to that horizontal position, as if scrubbing the
    item's timeline -- without ever opening the actual GIF/video file.
    Plain still images are unaffected: the delegate just keeps painting
    the regular static thumbnail for those.

    Also emits `resized` on every resizeEvent, so MainWindow's
    infinite-scroll pagination (see run_search/_maybe_load_more_rows)
    can check whether a newly-grown viewport (window resize, splitter
    drag, thumbnail-size change reflowing more columns) now has empty
    space at the bottom that a further page of rows should fill, not
    just the scrollbar-near-bottom case a plain valueChanged signal
    would catch."""

    resized = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self._hover_row = -1
        self._hover_rect = QRect()
        self._init_middle_mouse_pan()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.resized.emit()

    def _hover_fraction(self, index: QModelIndex, pos: QPoint) -> float:
        rect = self.visualRect(index)
        inner = rect.adjusted(THUMB_MARGIN, THUMB_MARGIN, -THUMB_MARGIN, -THUMB_MARGIN)
        if inner.width() <= 0:
            return 0.0
        fraction = (pos.x() - inner.x()) / inner.width()
        return max(0.0, min(1.0, fraction))

    def mouseMoveEvent(self, event):
        if self._middle_pan_move(event):
            return
        super().mouseMoveEvent(event)
        delegate = self.itemDelegate()
        if not isinstance(delegate, ThumbnailDelegate):
            return

        pos = event.position().toPoint()
        index = self.indexAt(pos)
        if not index.isValid():
            self._end_hover(delegate)
            return

        rect = self.visualRect(index)
        fraction = self._hover_fraction(index, pos)
        frame_changed = delegate.set_hover(index, fraction)

        if index.row() != self._hover_row:
            if self._hover_rect.isValid():
                self.viewport().update(self._hover_rect)
            self._hover_row = index.row()
            self._hover_rect = rect
            self.viewport().update(rect)
        elif frame_changed:
            self.viewport().update(rect)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        delegate = self.itemDelegate()
        if isinstance(delegate, ThumbnailDelegate):
            self._end_hover(delegate)

    def _end_hover(self, delegate: "ThumbnailDelegate"):
        cleared = delegate.clear_hover()
        if cleared and self._hover_rect.isValid():
            self.viewport().update(self._hover_rect)
        self._hover_row = -1
        self._hover_rect = QRect()


def make_grid_view(model: MediaGridModel) -> QListView:
    view = MediaGridView()
    view.setModel(model)
    view.setViewMode(QListView.IconMode)
    view.setResizeMode(QListView.Adjust)
    view.setMovement(QListView.Static)
    view.setUniformItemSizes(True)
    view.setSpacing(4)
    view.setSelectionMode(QListView.ExtendedSelection)
    delegate = ThumbnailDelegate(view)
    delegate.thumbnail_ready.connect(view.viewport().update)
    view.setItemDelegate(delegate)
    view.setIconSize(QSize(CELL_SIZE, CELL_SIZE))
    view.setFocusPolicy(Qt.StrongFocus)

    # Allow dragging the current selection out (e.g. onto the tag
    # sidebar for bulk tagging). The grid only originates drags here;
    # it doesn't accept drops onto itself.
    view.setDragEnabled(True)
    view.setDragDropMode(QAbstractItemView.DragOnly)
    return view
