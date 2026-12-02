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
BoardView: the free-form mood-board canvas for one Collection.

A QGraphicsView showing each image of the collection as a movable,
scalable, rotatable item. The view never touches the database: it reports
what the user did through signals (layout_edited carries exact before and
after layouts, which the main window persists and turns into one undo
step), and is given its data by load()/sync().

Interaction
  click / ctrl+click / drag-rectangle ... select (selecting never moves anything)
  drag an ALREADY-selected item .......... move (all selected move together);
                                           dragging an unselected item does nothing
  corner handles ......................... scale (anchored at opposite corner)
  round handle above the frame ........... rotate (hold Shift: 15 degree steps)
  mouse wheel ............................ zoom;   middle-drag: pan
  arrows (Shift = x10) ................... nudge;   [ and ]: rotate;   + and -: scale
  hold Z, then drag with the left button  zoom in (right) / out (left) around the press point
  Ctrl+G / Ctrl+Shift+G .................. group / ungroup (groups nest; a group selects,
                                           moves, rotates and scales as one)
  Shift+X ................................ mirror (flip left-right) the selected images
  F ...................................... fit the selection in view (nothing selected: everything)
  Home ................................... fit everything in view
  double-click ........................... open preview (text label: edit its text)
  right-click ............................ context menu (built by the main window)

Besides images, a board can hold free text labels (BoardTextItem). They
move, scale and rotate exactly like images and share the same editing
machinery; every item is addressed by a string key -- the media id for
images, "text:<row id>" for labels.

Image quality: each item shows the cached 300px thumbnail instantly and
is upgraded in the background to a larger decode (<= HIRES_MAX px) once it
is big enough on screen to need it. Upgrades live in a small LRU cache so
memory stays bounded however large the board is.
"""
from __future__ import annotations

import math
from collections import OrderedDict

from PySide6.QtCore import (
    QEvent, QObject, QPointF, QRectF, QRunnable, QThreadPool, QTimer, Qt, Signal,
)
from PySide6.QtGui import (
    QBrush, QColor, QFont, QFontMetricsF, QImage, QImageReader, QPainter, QPen, QPixmap,
    QPolygonF, QTransform,
)
from PySide6.QtWidgets import QApplication, QGraphicsItem, QGraphicsPixmapItem, QGraphicsScene, QGraphicsView

import board_layout as bl
from extensions_config import STATIC_IMAGE_EXTENSIONS

CANVAS_BG = QColor("#3a3a3f")
ACCENT = QColor("#2f6feb")
HANDLE_PX = 9            # half-size of a corner handle's hit area, in screen px
ROT_DISTANCE_PX = 30     # rotate handle distance above the frame
HIRES_MAX = 1600
HIRES_CACHE_ITEMS = 40
HIRES_TRIGGER_PX = 300   # upgrade when an item's long side exceeds this on screen
MIN_ZOOM, MAX_ZOOM = 0.02, 10.0
MOVE_THRESHOLD_PX = 4      # press-drag distance before a selected item starts to move
ZOOM_DRAG_PER_PX = 1.008   # Z + mouse move: zoom factor per horizontal pixel
TEXT_PX = 36               # font size (scene units) of a label at scale 1.0
TEXT_PAD = 10
TEXT_COLOR = QColor("#f4f4f6")


class _Signals(QObject):
    loaded = Signal(str, QImage)


class _HiResJob(QRunnable):
    def __init__(self, media_id: str, path: str, target: int, signals: _Signals):
        super().__init__()
        self.key, self.path, self.target, self.signals = media_id, path, target, signals
        self.setAutoDelete(True)

    def run(self):
        try:
            reader = QImageReader(self.path)
            reader.setAutoTransform(True)       # same EXIF orientation as the thumbnail
            size = reader.size()
            if size.isValid() and max(size.width(), size.height()) > self.target:
                reader.setScaledSize(size.scaled(self.target, self.target, Qt.KeepAspectRatio))
            img = reader.read()
            if not img.isNull():
                self.signals.loaded.emit(self.key, img)
        except RuntimeError:
            pass   # the view was destroyed while we were decoding


class _LayoutMixin:
    def layout(self) -> dict:
        return {"x": self.pos().x(), "y": self.pos().y(), "scale": self.scale(),
                "rotation": self.rotation(), "z": self.zValue(),
                "flip": 1 if self.flipped else 0}

    flipped = False      # horizontal mirror (images only; labels never flip)

    def set_flipped(self, on: bool):
        self.flipped = bool(on)
        # Mirrors about the item origin (= its centre); rotation/scale apply after.
        self.setTransform(QTransform.fromScale(-1.0 if on else 1.0, 1.0))

    def set_layout(self, v: dict):
        self.setPos(v["x"], v["y"])
        self.setScale(v["scale"])
        self.setRotation(v["rotation"])
        self.setZValue(v["z"])
        if isinstance(self, BoardItem):
            self.set_flipped(v.get("flip", 0))


class BoardItem(_LayoutMixin, QGraphicsPixmapItem):
    """One image. Its origin (0,0) is the image CENTRE, so pos() is the
    centre and scale()/rotation() act about it."""

    def __init__(self, media_id: str, ext: str, aspect: float):
        super().__init__()
        self.key = media_id
        self.ext = ext
        self.aspect = aspect
        self.static = ext.lower() in STATIC_IMAGE_EXTENSIONS
        self.hires = False
        self.placeholder = False
        # Not ItemIsMovable: BoardView moves items itself, and only ones that
        # were already selected before the press (selecting is a separate phase).
        self.setFlags(QGraphicsPixmapItem.ItemIsSelectable)
        self.setTransformationMode(Qt.SmoothTransformation)
        self.setShapeMode(QGraphicsPixmapItem.BoundingRectShape)

    def set_art(self, pix: QPixmap, hires: bool):
        pix = QPixmap(pix)
        long_side = max(pix.width(), pix.height(), 1)
        pix.setDevicePixelRatio(long_side / bl.BASE)   # logical long side == BASE
        self.setPixmap(pix)
        w, h = pix.width() / pix.devicePixelRatio(), pix.height() / pix.devicePixelRatio()
        self.setOffset(-w / 2, -h / 2)
        self.hires = hires


class BoardTextItem(_LayoutMixin, QGraphicsItem):
    """A free text label. Like images, its origin is its centre."""

    def __init__(self, db_id: int, text: str):
        super().__init__()
        self.db_id = db_id
        self.key = f"text:{db_id}"
        self.text = text
        self.static = False
        self.hires = False
        self.placeholder = False
        self._rect = QRectF()
        self.setFlags(QGraphicsItem.ItemIsSelectable)   # moved by BoardView, see BoardItem
        self._relayout()

    @staticmethod
    def _font() -> QFont:
        f = QFont()
        f.setPixelSize(TEXT_PX)
        f.setWeight(QFont.DemiBold)
        return f

    def _relayout(self):
        self.prepareGeometryChange()
        r = QFontMetricsF(self._font()).boundingRect(
            QRectF(0, 0, 1e6, 1e6), int(Qt.AlignLeft), self.text)
        w, h = r.width() + 2 * TEXT_PAD, r.height() + 2 * TEXT_PAD
        self._rect = QRectF(-w / 2, -h / 2, w, h)

    def set_text(self, text: str):
        self.text = text
        self._relayout()
        self.update()

    @property
    def aspect(self) -> float:
        return self._rect.width() / max(1.0, self._rect.height())

    def boundingRect(self) -> QRectF:
        return self._rect

    def paint(self, painter, option, widget=None):
        painter.setRenderHint(QPainter.TextAntialiasing, True)
        painter.setFont(self._font())
        painter.setPen(TEXT_COLOR)
        painter.drawText(self._rect, int(Qt.AlignCenter), self.text)


_ENTRIES = (BoardItem, BoardTextItem)


def _placeholder(aspect: float) -> QPixmap:
    w, h = bl.display_size(aspect)
    pix = QPixmap(int(w), int(h))
    pix.fill(QColor("#55555c"))
    return pix


def _norm_angle(deg: float) -> float:
    deg = math.fmod(deg, 360.0)
    if deg > 180:
        deg -= 360
    elif deg <= -180:
        deg += 360
    return deg


class BoardView(QGraphicsView):
    layout_edited = Signal(str, dict, dict)     # label, before, after (changed items only)
    layout_auto = Signal(dict)                  # layout of newly placed items (not undoable)
    selection_changed = Signal()
    groups_edited = Signal(str, object, object)  # label, before, after (see group_state)
    item_activated = Signal(str)
    text_edit_requested = Signal(str)           # key of a text label to edit
    # selected image ids, selected text keys, global QPoint, scene QPointF
    context_requested = Signal(list, list, object, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._paths = None
        self._items: dict[str, BoardItem] = {}
        self._thumbs: dict[str, QPixmap] = {}
        self._hires: "OrderedDict[str, QPixmap]" = OrderedDict()
        self._pending: set[str] = set()
        self._loading = False
        self._press_snapshot: dict | None = None
        self._move: dict | None = None          # drag-move of an already-selected item
        self._xform: dict | None = None
        self._panning = False
        self._pan_last = None
        self._pan_origin = None
        self._zoom_armed = False                # Z key is held
        self._zoom_drag: dict | None = None     # left button dragging while armed
        self._swallow_release = False
        self._last_mouse = None
        # Groups: pure membership, members keep their own transforms. See
        # group_selected(). _gparent: group id -> parent group id | None;
        # _gmember: item key -> its (innermost) group id.
        self._gparent: dict[int, int | None] = {}
        self._gmember: dict[str, int] = {}
        self._prev_sel: set[str] = set()
        self._expanding = False

        scene = QGraphicsScene(self)
        scene.setItemIndexMethod(QGraphicsScene.NoIndex)   # items move constantly
        scene.setSceneRect(-1e6, -1e6, 2e6, 2e6)
        scene.selectionChanged.connect(self._on_scene_selection)
        self.setScene(scene)

        self.setBackgroundBrush(QBrush(CANVAS_BG))
        self.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        self.setDragMode(QGraphicsView.RubberBandDrag)
        self.setRubberBandSelectionMode(Qt.IntersectsItemShape)
        self.setTransformationAnchor(QGraphicsView.NoAnchor)   # zooming anchors manually (_zoom_at)
        self.viewport().setMouseTracking(True)
        self.setResizeAnchor(QGraphicsView.AnchorViewCenter)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setViewportUpdateMode(QGraphicsView.FullViewportUpdate)
        self.setFrameShape(QGraphicsView.NoFrame)
        self.setFocusPolicy(Qt.StrongFocus)
        # Dropped files should reach the main window (import), not be
        # swallowed by the canvas.
        self.setAcceptDrops(False)

        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(2)
        self._signals = _Signals()
        self._signals.loaded.connect(self._on_hires_loaded)
        self._hires_timer = QTimer(self)
        self._hires_timer.setSingleShot(True)
        self._hires_timer.setInterval(180)
        self._hires_timer.timeout.connect(self._update_hires)

    # ------------------------------------------------------------ data

    def set_paths(self, paths):
        self._paths = paths

    def shutdown(self):
        self._hires_timer.stop()
        self._pool.clear()
        self._pool.waitForDone(2000)

    def load(self, rows: list[dict], layout: dict[str, dict], texts=()):
        """Replaces the board's contents (a different collection)."""
        self._loading = True
        self.scene().clear()
        self._loading = False
        self._gparent, self._gmember, self._prev_sel = {}, {}, set()
        self._items.clear()
        self._thumbs.clear()
        self._hires.clear()
        self._pending.clear()
        self.sync(rows, layout, texts)
        self.fit_all()

    def sync(self, rows: list[dict], layout: dict[str, dict], texts=()):
        """Brings the scene in line with `rows` without disturbing items
        that are already there (their on-screen state is the truth):
        removes items no longer in the collection, adds new ones at their
        saved layout, or auto-places those that have none."""
        wanted = {r["id"]: r for r in rows}
        wanted_texts = {f"text:{t['id']}": t for t in texts}
        self._loading = True
        for key in [k for k, i in self._items.items()
                    if isinstance(i, BoardTextItem) and k not in wanted_texts]:
            self.scene().removeItem(self._items.pop(key))
        for mid in [m for m, i in self._items.items()
                    if isinstance(i, BoardItem) and m not in wanted]:
            self.scene().removeItem(self._items.pop(mid))
            self._thumbs.pop(mid, None)
            self._hires.pop(mid, None)
        self._loading = False
        for key, t in wanted_texts.items():
            item = self._items.get(key)
            if item is None:
                item = BoardTextItem(t["id"], t["text"])
                item.set_layout(t)
                self.scene().addItem(item)
                self._items[key] = item
            elif item.text != t["text"]:
                item.set_text(t["text"])

        new_rows = [r for r in rows if r["id"] not in self._items]
        unplaced: list[tuple[str, float]] = []
        top_z = max((i.zValue() for i in self._items.values()), default=0.0)
        for r in new_rows:
            mid = r["id"]
            item = BoardItem(mid, r["file_ext"], r.get("aspect_ratio") or 1.0)
            thumb = QPixmap(str(self._paths.cache_path(mid))) if self._paths else QPixmap()
            if thumb.isNull():
                thumb = _placeholder(item.aspect)
                item.placeholder = True
            else:
                item.aspect = thumb.width() / max(1, thumb.height())
            self._thumbs[mid] = thumb
            item.set_art(thumb, hires=False)
            self.scene().addItem(item)
            self._items[mid] = item
            saved = layout.get(mid)
            if saved:
                item.set_layout(saved)
                top_z = max(top_z, saved["z"])
            else:
                unplaced.append((mid, item.aspect))

        if unplaced:
            existing = [i for i in self._items.values() if i.key not in {m for m, _a in unplaced}]
            if existing:
                rect = QRectF()
                for i in existing:
                    rect = rect.united(i.sceneBoundingRect())
                ox, oy = rect.left(), rect.bottom() + bl.GAP * 2
                width = max(rect.width(), bl.default_width(len(unplaced)) / 2)
            else:
                width = bl.default_width(len(unplaced))
                ox = oy = 0.0
            spots = bl.shelf_pack(unplaced, ox, oy, width)
            auto = {}
            for mid, _a in unplaced:
                top_z += 1
                cx, cy = spots[mid]
                self._items[mid].set_layout(
                    {"x": cx, "y": cy, "scale": 1.0, "rotation": 0.0, "z": top_z})
                auto[mid] = self._items[mid].layout()
            self.layout_auto.emit(auto)
        self.viewport().update()
        self._schedule_hires()

    def refresh_placeholders(self):
        """Re-reads thumbnails that were missing when the board loaded
        (self-heal may have regenerated them since)."""
        for mid, item in self._items.items():
            if not item.placeholder or not self._paths:
                continue
            thumb = QPixmap(str(self._paths.cache_path(mid)))
            if not thumb.isNull():
                item.placeholder = False
                self._thumbs[mid] = thumb
                item.set_art(thumb, hires=False)
        self.viewport().update()
        self._schedule_hires()

    def apply_layout(self, layout: dict[str, dict]):
        """Used by undo/redo: puts the given items back to a layout."""
        for mid, v in layout.items():
            item = self._items.get(mid)
            if item:
                item.set_layout(v)
        self.viewport().update()
        self._schedule_hires()

    def ids(self) -> list[str]:
        return list(self._items)

    def selected_ids(self) -> list[str]:
        """Selected IMAGES only (media ids) -- safe to hand to the rest
        of the app, which knows nothing about text labels."""
        return [i.key for i in self.scene().selectedItems() if isinstance(i, BoardItem)]

    def selected_text_keys(self) -> list[str]:
        return [i.key for i in self.scene().selectedItems() if isinstance(i, BoardTextItem)]

    def top_z(self) -> float:
        return max((i.zValue() for i in self._items.values()), default=0.0)

    def suggest_text_scale(self) -> float:
        """Label scale that looks about 30px tall at the current zoom."""
        return bl.clamp_scale(0.85 / max(self.transform().m11(), 1e-6))

    def view_center_scene(self) -> QPointF:
        return self.mapToScene(self.viewport().rect().center())

    def select_ids(self, ids):
        wanted = set(ids)
        self._prev_sel = set()      # everything selected below counts as newly added
        self._loading = True
        self.scene().clearSelection()
        for mid, item in self._items.items():
            if mid in wanted:
                item.setSelected(True)
        self._loading = False
        self._on_scene_selection()

    def clear_selection(self):
        self.scene().clearSelection()

    def _snapshot(self, ids=None) -> dict[str, dict]:
        pool = self._items if ids is None else {m: self._items[m] for m in ids if m in self._items}
        return {m: i.layout() for m, i in pool.items()}

    def _selected_items(self) -> list[BoardItem]:
        return [i for i in self.scene().selectedItems() if isinstance(i, _ENTRIES)]

    # --------------------------------------------------------- editing

    def _emit_if_changed(self, label: str, before: dict):
        after_all = self._snapshot(before.keys())
        changed = [m for m in before if before[m] != after_all.get(m)]
        if not changed:
            return
        for m in changed:
            self._items[m].setRotation(_norm_angle(self._items[m].rotation()))
        self.layout_edited.emit(
            label, {m: before[m] for m in changed}, self._snapshot(changed))

    def edit_items(self, ids, label: str, mutate):
        """Runs mutate(list_of_items) and reports it as one undoable edit."""
        items = [self._items[m] for m in ids if m in self._items]
        if not items:
            return
        before = self._snapshot([i.key for i in items])
        mutate(items)
        self.viewport().update()
        self._emit_if_changed(label, before)
        self._schedule_hires()

    def bring_to_front(self, ids):
        def mutate(items):
            z = max((i.zValue() for i in self._items.values()), default=0.0)
            for n, item in enumerate(sorted(items, key=lambda i: i.zValue()), start=1):
                item.setZValue(z + n)
        self.edit_items(ids, "Bring to front", mutate)

    def send_to_back(self, ids):
        def mutate(items):
            z = min((i.zValue() for i in self._items.values()), default=0.0)
            for n, item in enumerate(sorted(items, key=lambda i: -i.zValue()), start=1):
                item.setZValue(z - n)
        self.edit_items(ids, "Send to back", mutate)

    def flip_items(self, ids):
        """Mirrors the given images left-right (each one toggles on its own).
        Text labels are skipped. One undo step."""
        imgs = [m for m in ids if isinstance(self._items.get(m), BoardItem)]
        self.edit_items(imgs, "Flip horizontally",
                        lambda items: [i.set_flipped(not i.flipped) for i in items])

    def reset_rotation(self, ids):
        self.edit_items(ids, "Reset rotation", lambda items: [i.setRotation(0.0) for i in items])

    def reset_scale(self, ids):
        self.edit_items(ids, "Reset size", lambda items: [i.setScale(1.0) for i in items])

    def auto_arrange(self):
        """Tidies EVERY item into neat rows at natural size, keeping the
        current stacking order. Undoable as one step."""
        def mutate(items):
            order = sorted((i for i in items if isinstance(i, BoardItem)),
                           key=lambda i: (i.zValue(), i.key))
            spots = bl.shelf_pack(
                [(i.key, i.aspect) for i in order], 0.0, 0.0,
                bl.default_width(len(order)))
            for n, item in enumerate(order, start=1):
                cx, cy = spots[item.key]
                item.set_layout({"x": cx, "y": cy, "scale": 1.0, "rotation": 0.0, "z": float(n)})
        self.edit_items([k for k, i in self._items.items() if isinstance(i, BoardItem)],
                        "Auto-arrange board", mutate)
        self.fit_all()

    def _group_center(self, items) -> QPointF:
        rect = QRectF()
        for i in items:
            rect = rect.united(i.sceneBoundingRect())
        return rect.center()

    def _rotate_group(self, items, center: QPointF, degrees: float, start: dict | None = None):
        rad = math.radians(degrees)
        c, s = math.cos(rad), math.sin(rad)
        for item in items:
            base = start[item.key] if start else item.layout()
            dx, dy = base["x"] - center.x(), base["y"] - center.y()
            item.setPos(center.x() + dx * c - dy * s, center.y() + dx * s + dy * c)
            item.setRotation(base["rotation"] + degrees)

    def _scale_group(self, items, anchor: QPointF, factor: float, start: dict | None = None):
        # Keep every item inside the allowed scale range.
        def base_scale(i):
            return start[i.key]["scale"] if start else i.scale()
        lo = max(bl.MIN_SCALE / base_scale(i) for i in items)
        hi = min(bl.MAX_SCALE / base_scale(i) for i in items)
        factor = max(lo, min(hi, factor)) if lo <= hi else 1.0
        for item in items:
            base = start[item.key] if start else item.layout()
            item.setPos(anchor.x() + (base["x"] - anchor.x()) * factor,
                        anchor.y() + (base["y"] - anchor.y()) * factor)
            item.setScale(base["scale"] * factor)

    # ----------------------------------------------------- handle geometry

    def _frame_scene(self):
        """The selection's frame as 4 SCENE points (TL, TR, BR, BL), or
        None. One item: its own rotated frame. Several: their combined
        axis-aligned bounds."""
        items = self._selected_items()
        if not items:
            return None
        if len(items) == 1:
            it = items[0]
            r = it.boundingRect()
            return [it.mapToScene(p) for p in
                    (r.topLeft(), r.topRight(), r.bottomRight(), r.bottomLeft())]
        rect = QRectF()
        for i in items:
            rect = rect.united(i.sceneBoundingRect())
        return [rect.topLeft(), rect.topRight(), rect.bottomRight(), rect.bottomLeft()]

    def _frame_vp(self):
        """(corners[4], rotate_handle, center) in VIEWPORT pixels for the
        current selection, or None."""
        scene_pts = self._frame_scene()
        if scene_pts is None:
            return None
        corners = [QPointF(self.mapFromScene(p)) for p in scene_pts]
        center = QPointF((corners[0].x() + corners[2].x()) / 2, (corners[0].y() + corners[2].y()) / 2)
        top_mid = QPointF((corners[0].x() + corners[1].x()) / 2, (corners[0].y() + corners[1].y()) / 2)
        dx, dy = top_mid.x() - center.x(), top_mid.y() - center.y()
        length = math.hypot(dx, dy) or 1.0
        rot = QPointF(top_mid.x() + dx / length * ROT_DISTANCE_PX,
                      top_mid.y() + dy / length * ROT_DISTANCE_PX)
        return corners, rot, center

    def _hit_handle(self, pos):
        frame = self._frame_vp()
        if frame is None:
            return None
        corners, rot, _c = frame
        p = QPointF(pos)
        if math.hypot(p.x() - rot.x(), p.y() - rot.y()) <= HANDLE_PX + 3:
            return ("rotate", -1)
        for idx, c in enumerate(corners):
            if abs(p.x() - c.x()) <= HANDLE_PX and abs(p.y() - c.y()) <= HANDLE_PX:
                return ("scale", idx)
        return None

    # ------------------------------------------------------------ events

    def event(self, e):
        if e.type() == QEvent.ShortcutOverride:
            key, mods = e.key(), e.modifiers()
            plain = not (mods & (Qt.ControlModifier | Qt.AltModifier))
            if (plain and key in (
                Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down, Qt.Key_BracketLeft,
                Qt.Key_BracketRight, Qt.Key_Plus, Qt.Key_Minus, Qt.Key_Equal, Qt.Key_Home,
                Qt.Key_F,
            )) or (key == Qt.Key_A and mods & Qt.ControlModifier) \
                    or (key == Qt.Key_X and mods == Qt.ShiftModifier) \
                    or (key == Qt.Key_G and mods in (
                        Qt.ControlModifier, Qt.ControlModifier | Qt.ShiftModifier)):
                e.accept()
                return True
        return super().event(e)

    def mousePressEvent(self, e):
        if self._zoom_armed and e.button() == Qt.LeftButton:
            # Z held: a left-button drag zooms; it must never select or move.
            self._begin_zoom_drag(e.position().toPoint())
            self._swallow_release = True
            return
        if e.button() == Qt.MiddleButton:
            # Pan is computed from the PRESS point (absolute), never from the
            # previous event: with display scaling, mouse positions are
            # fractional and a 1000 Hz mouse sends sub-pixel steps, which an
            # incremental int(delta) rounds to 0 and silently throws away.
            self._panning, self._pan_last = True, e.position()
            self._pan_origin = (e.position(), self.horizontalScrollBar().value(),
                                self.verticalScrollBar().value())
            self.setCursor(Qt.ClosedHandCursor)
            return
        if e.button() == Qt.LeftButton:
            hit = self._hit_handle(e.position().toPoint())
            if hit:
                self._begin_transform(hit, e.position().toPoint(), e.modifiers())
                return
            self._press_snapshot = self._snapshot()
            # Only an item that was ALREADY selected before this press can be
            # dragged. Pressing an unselected item merely selects it.
            item = self.itemAt(e.position().toPoint())
            if isinstance(item, _ENTRIES) and item.isSelected() \
                    and not (e.modifiers() & Qt.ControlModifier):
                items = self._selected_items()
                self._move = {
                    "items": items,
                    "start": {i.key: i.layout() for i in items},
                    "press_vp": e.position().toPoint(),
                    "mouse0": self.mapToScene(e.position().toPoint()),
                    "active": False,
                }
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        self._last_mouse = e.position().toPoint()
        if self._zoom_drag is not None:
            x = self._last_mouse.x()
            dx = x - self._zoom_drag["last_x"]
            self._zoom_drag["last_x"] = x
            if dx:
                self._zoom_at(self._zoom_drag["anchor"], ZOOM_DRAG_PER_PX ** dx,
                              self._zoom_drag["scene"])
            return
        if self._panning:
            p0, h0, v0 = self._pan_origin
            d = e.position() - p0
            self.horizontalScrollBar().setValue(h0 - round(d.x()))
            self.verticalScrollBar().setValue(v0 - round(d.y()))
            return
        if self._xform:
            self._update_transform(e.position().toPoint(), e.modifiers())
            return
        if self._move is not None and (e.buttons() & Qt.LeftButton):
            mv = self._move
            if not mv["active"]:
                d = e.position().toPoint() - mv["press_vp"]
                if abs(d.x()) + abs(d.y()) < MOVE_THRESHOLD_PX:
                    return          # still a click, not a drag
                mv["active"] = True
            delta = self.mapToScene(e.position().toPoint()) - mv["mouse0"]
            for item in mv["items"]:
                base = mv["start"][item.key]
                item.setPos(base["x"] + delta.x(), base["y"] + delta.y())
            self.viewport().update()
            return
        hit = self._hit_handle(e.position().toPoint()) \
            if not e.buttons() and not self._zoom_armed else None
        if hit:
            self.setCursor(Qt.CrossCursor if hit[0] == "rotate" else Qt.SizeFDiagCursor)
        elif not e.buttons() and not self._zoom_armed:
            self.unsetCursor()
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self._swallow_release:
            self._swallow_release = False
            self._zoom_drag = None          # drag over; Z may still be held for another
            return
        if e.button() == Qt.MiddleButton and self._panning:
            self._panning = False
            self.unsetCursor()
            self._schedule_hires()
            return
        if self._xform and e.button() == Qt.LeftButton:
            self._end_transform()
            return
        if e.button() == Qt.LeftButton:
            self._move = None
        super().mouseReleaseEvent(e)
        if e.button() == Qt.LeftButton and self._press_snapshot is not None:
            before, self._press_snapshot = self._press_snapshot, None
            moved = {m: v for m, v in before.items()
                     if self._items.get(m) and self._items[m].layout() != v}
            if moved:
                self._emit_if_changed(f"Move {len(moved)} item(s)", moved)
                self._schedule_hires()

    def mouseDoubleClickEvent(self, e):
        item = self.itemAt(e.position().toPoint())
        if e.button() == Qt.LeftButton and isinstance(item, BoardItem):
            self.item_activated.emit(item.key)
            return
        if e.button() == Qt.LeftButton and isinstance(item, BoardTextItem):
            self.text_edit_requested.emit(item.key)
            return
        super().mouseDoubleClickEvent(e)

    def contextMenuEvent(self, e):
        item = self.itemAt(e.pos())
        if isinstance(item, _ENTRIES) and not item.isSelected():
            self.scene().clearSelection()
            item.setSelected(True)
        elif not isinstance(item, _ENTRIES):
            self.scene().clearSelection()
        self.context_requested.emit(
            self.selected_ids(), self.selected_text_keys(), e.globalPos(),
            self.mapToScene(e.pos()))

    def _zoom_at(self, vp_point, factor: float, scene_point=None):
        """Zooms by `factor` keeping a scene point at the viewport
        position `vp_point`. By default that is whatever is under it now;
        a continuous drag passes the original `scene_point` so scrollbar
        rounding can't accumulate into drift."""
        new_zoom = self.transform().m11() * factor
        if new_zoom < MIN_ZOOM or new_zoom > MAX_ZOOM:
            return
        before = scene_point if scene_point is not None else self.mapToScene(vp_point)
        self.scale(factor, factor)
        after = self.mapFromScene(before)
        self.horizontalScrollBar().setValue(
            self.horizontalScrollBar().value() + after.x() - vp_point.x())
        self.verticalScrollBar().setValue(
            self.verticalScrollBar().value() + after.y() - vp_point.y())
        self.viewport().update()
        self._schedule_hires()

    def wheelEvent(self, e):
        dy = e.angleDelta().y()
        if dy:
            self._zoom_at(e.position().toPoint(), 1.15 ** (dy / 120.0))

    def _begin_zoom_drag(self, pos):
        self._zoom_drag = {"anchor": pos, "last_x": pos.x(), "scene": self.mapToScene(pos)}

    def _end_zoom_drag(self):
        """Leaves zoom mode entirely (Z released / focus lost)."""
        was = self._zoom_armed or self._zoom_drag is not None
        self._zoom_armed = False
        self._zoom_drag = None
        if was:
            self.unsetCursor()

    def keyReleaseEvent(self, e):
        if e.key() == Qt.Key_Z and not e.isAutoRepeat():
            self._end_zoom_drag()    # a drag in progress just stops; its release is swallowed
            return
        super().keyReleaseEvent(e)

    def focusOutEvent(self, e):
        self._end_zoom_drag()    # never leave "zoom mode" stuck on if focus moves away
        super().focusOutEvent(e)

    def keyPressEvent(self, e):
        items = self._selected_items()
        key, mods = e.key(), e.modifiers()
        ids = [i.key for i in items]
        if key == Qt.Key_A and mods & Qt.ControlModifier:
            for i in self._items.values():
                i.setSelected(True)
            return
        if key == Qt.Key_F and mods == Qt.NoModifier:
            if items:
                self.fit_selection()
            else:
                self.fit_all()
            return
        if key == Qt.Key_Home and mods == Qt.NoModifier:
            self.fit_all()
            return
        if key == Qt.Key_Z and mods == Qt.NoModifier:
            if not e.isAutoRepeat() and not self._xform and not self._panning \
                    and not (QApplication.mouseButtons() & Qt.LeftButton):
                self._zoom_armed = True
                self.setCursor(Qt.SizeHorCursor)     # shows zoom mode is ready
            return
        if key == Qt.Key_G and mods == Qt.ControlModifier:
            self.group_selected()
            return
        if key == Qt.Key_G and mods == (Qt.ControlModifier | Qt.ShiftModifier):
            self.ungroup_selected()
            return
        if not items:
            return super().keyPressEvent(e)
        if key == Qt.Key_X and mods == Qt.ShiftModifier:
            self.flip_items(ids)
            return
        step = (10.0 if mods & Qt.ShiftModifier else 1.0) / max(self.transform().m11(), 1e-6)
        arrows = {Qt.Key_Left: (-step, 0), Qt.Key_Right: (step, 0),
                  Qt.Key_Up: (0, -step), Qt.Key_Down: (0, step)}
        if key in arrows:
            dx, dy = arrows[key]
            self.edit_items(ids, "Nudge", lambda its: [i.moveBy(dx, dy) for i in its])
        elif key in (Qt.Key_BracketLeft, Qt.Key_BracketRight):
            deg = (1.0 if mods & Qt.ShiftModifier else 15.0) * (-1 if key == Qt.Key_BracketLeft else 1)
            self.edit_items(ids, "Rotate", lambda its: self._rotate_group(
                its, self._group_center(its), deg))
        elif key in (Qt.Key_Plus, Qt.Key_Equal, Qt.Key_Minus):
            f = 1.1 if key in (Qt.Key_Plus, Qt.Key_Equal) else 1 / 1.1
            self.edit_items(ids, "Resize", lambda its: self._scale_group(
                its, self._group_center(its), f))
        else:
            super().keyPressEvent(e)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._schedule_hires()

    # --------------------------------------------------- handle dragging

    def _begin_transform(self, hit, vp_pos, mods):
        items = self._selected_items()
        pts = self._frame_scene()
        if not items or pts is None:
            return
        kind, idx = hit
        start = {i.key: i.layout() for i in items}
        mouse = self.mapToScene(vp_pos)
        info = {"kind": kind, "items": items, "start": start, "mouse0": mouse}
        if kind == "scale":
            anchor = pts[(idx + 2) % 4]
            info["anchor"] = anchor
            info["d0"] = max(1e-6, math.hypot(mouse.x() - anchor.x(), mouse.y() - anchor.y()))
        else:
            c = QPointF((pts[0].x() + pts[2].x()) / 2, (pts[0].y() + pts[2].y()) / 2)
            info["center"] = c
            info["a0"] = math.atan2(mouse.y() - c.y(), mouse.x() - c.x())
        self._xform = info

    def _update_transform(self, vp_pos, mods):
        info = self._xform
        mouse = self.mapToScene(vp_pos)
        items, start = info["items"], info["start"]
        if info["kind"] == "scale":
            a = info["anchor"]
            factor = math.hypot(mouse.x() - a.x(), mouse.y() - a.y()) / info["d0"]
            self._scale_group(items, a, factor, start)
        else:
            c = info["center"]
            deg = math.degrees(math.atan2(mouse.y() - c.y(), mouse.x() - c.x()) - info["a0"])
            if mods & Qt.ShiftModifier:
                if len(items) == 1:
                    base = start[items[0].key]["rotation"]
                    deg = round((base + deg) / 15.0) * 15.0 - base
                else:
                    deg = round(deg / 15.0) * 15.0
            self._rotate_group(items, c, deg, start)
        self.viewport().update()

    def _end_transform(self):
        info, self._xform = self._xform, None
        label = "Resize" if info["kind"] == "scale" else "Rotate"
        self._emit_if_changed(label, info["start"])
        self.viewport().update()
        self._schedule_hires()

    # ---------------------------------------------------------- viewing

    def _fit_rect(self, rect: QRectF, pad: float, max_zoom: float):
        self.fitInView(rect.adjusted(-pad, -pad, pad, pad), Qt.KeepAspectRatio)
        if self.transform().m11() > max_zoom:
            self.resetTransform()
            self.scale(max_zoom, max_zoom)
            self.centerOn(rect.center())
        self.viewport().update()
        self._schedule_hires()

    def fit_all(self):
        rect = self.scene().itemsBoundingRect()
        if rect.isEmpty() or not self._items:
            self.resetTransform()
            self.centerOn(0, 0)
            self.viewport().update()
            self._schedule_hires()
        else:
            self._fit_rect(rect, 60, 1.5)

    def fit_selection(self):
        """Zooms to the selected items; with no selection, to everything."""
        items = self._selected_items()
        if not items:
            self.fit_all()
            return
        rect = QRectF()
        for i in items:
            rect = rect.united(i.sceneBoundingRect())
        # Same margin as fit_all, but a lone small item may fill the view.
        self._fit_rect(rect, 60, MAX_ZOOM)

    def _on_scene_selection(self):
        if self._expanding:
            return
        if self._loading:
            return
        self._expand_group_selection()
        self.viewport().update()
        self.selection_changed.emit()

    # ---------------------------------------------------------- groups

    def _top_group(self, key: str):
        g = self._gmember.get(key)
        seen = set()
        while g is not None and self._gparent.get(g) is not None and g not in seen:
            seen.add(g)
            g = self._gparent[g]
        return g

    def _leaves(self, group: int) -> set[str]:
        """Every existing item at any depth below `group`."""
        sub, todo = {group}, [group]
        while todo:
            cur = todo.pop()
            for g, p in self._gparent.items():
                if p == cur and g not in sub:
                    sub.add(g)
                    todo.append(g)
        return {k for k, g in self._gmember.items() if g in sub and k in self._items}

    def _expand_group_selection(self):
        """Selecting any member selects its whole outermost group; with Ctrl,
        toggling a member off deselects the whole group."""
        cur = {i.key for i in self._selected_items()}
        if not self._gmember:
            self._prev_sel = cur
            return
        added, removed = cur - self._prev_sel, self._prev_sel - cur
        rubber = not self.rubberBandRect().isNull()
        ctrl = bool(QApplication.keyboardModifiers() & Qt.ControlModifier) and not rubber
        target, grown = set(cur), set()
        for k in added:
            g = self._top_group(k)
            if g is not None:
                grown.add(g)
                target |= self._leaves(g)
        for k in removed:
            g = self._top_group(k)
            if g is None or g in grown:
                continue
            leaves = self._leaves(g)
            if ctrl:
                target -= leaves
            elif target & leaves:      # e.g. click-narrowing, rubber band re-evaluation
                target |= leaves
        if target != cur:
            self._expanding = True
            try:
                for k, item in self._items.items():
                    if item.isSelected() != (k in target):
                        item.setSelected(k in target)
            finally:
                self._expanding = False
        self._prev_sel = target

    def group_state(self) -> dict:
        return {"parents": dict(self._gparent), "members": dict(self._gmember)}

    def set_groups(self, state: dict):
        """Loads / restores a group structure (no signal, no undo entry)."""
        self._gparent = dict(state.get("parents", {}))
        self._gmember = dict(state.get("members", {}))
        self._prev_sel = {i.key for i in self._selected_items()}
        self.viewport().update()

    def _selection_units(self):
        """The selection as units: an outermost group id or a lone item key."""
        return {("g", self._top_group(i.key)) if self._top_group(i.key) is not None
                else ("i", i.key) for i in self._selected_items()}

    def can_group(self) -> bool:
        return len(self._selection_units()) >= 2

    def can_ungroup(self) -> bool:
        return any(kind == "g" for kind, _ in self._selection_units())

    def group_selected(self):
        units = self._selection_units()
        if len(units) < 2:
            return
        before = self.group_state()
        new_id = max(self._gparent, default=0) + 1
        self._gparent[new_id] = None
        for kind, ref in units:
            if kind == "g":
                self._gparent[ref] = new_id          # nest the existing group
            else:
                self._gmember[ref] = new_id
        self.groups_edited.emit("Group", before, self.group_state())
        self.viewport().update()

    def ungroup_selected(self):
        tops = {ref for kind, ref in self._selection_units() if kind == "g"}
        if not tops:
            return
        before = self.group_state()
        for g in tops:
            for child, p in list(self._gparent.items()):
                if p == g:
                    self._gparent[child] = None      # sub-groups survive, one level up
            for k in [k for k, m in self._gmember.items() if m == g]:
                del self._gmember[k]
            del self._gparent[g]
        self.groups_edited.emit("Ungroup", before, self.group_state())
        self.viewport().update()

    def drawForeground(self, painter, rect):
        painter.save()
        painter.resetTransform()
        painter.setRenderHint(QPainter.Antialiasing, True)
        if not self._items:
            painter.setPen(QColor("#b9b9c2"))
            painter.drawText(
                self.viewport().rect(), Qt.AlignCenter | Qt.TextWordWrap,
                "This collection is empty.\n\nRight-click images in the library and choose\n"
                "“Add to Collection” to put them on this board.")
            painter.restore()
            return
        items = self._selected_items()
        pen = QPen(ACCENT, 1.5)
        painter.setBrush(Qt.NoBrush)
        for it in items:
            poly = QPolygonF([QPointF(self.mapFromScene(it.mapToScene(p))) for p in
                              (it.boundingRect().topLeft(), it.boundingRect().topRight(),
                               it.boundingRect().bottomRight(), it.boundingRect().bottomLeft())])
            painter.setPen(pen)
            painter.drawPolygon(poly)
        frame = self._frame_vp()
        if frame:
            corners, rot, _c = frame
            if len(items) > 1:
                painter.setPen(QPen(ACCENT, 1.0, Qt.DashLine))
                painter.drawPolygon(QPolygonF(corners))
            top_mid = QPointF((corners[0].x() + corners[1].x()) / 2, (corners[0].y() + corners[1].y()) / 2)
            painter.setPen(QPen(ACCENT, 1.0))
            painter.drawLine(top_mid, rot)
            painter.setBrush(QBrush(Qt.white))
            painter.setPen(QPen(ACCENT, 1.5))
            painter.drawEllipse(rot, 6, 6)
            for c in corners:
                painter.drawRect(QRectF(c.x() - 5, c.y() - 5, 10, 10))
        painter.restore()

    # ------------------------------------------------ high-res upgrading

    def _schedule_hires(self):
        self._hires_timer.start()

    def _update_hires(self):
        if not self._paths or not self._items:
            return
        zoom = self.transform().m11()
        visible = self.mapToScene(self.viewport().rect()).boundingRect()
        for item in self.scene().items(visible):
            if not isinstance(item, BoardItem) or not item.static:
                continue
            mid = item.key
            if mid in self._pending:
                continue
            on_screen = bl.BASE * item.scale() * zoom * self.devicePixelRatioF()
            if item.hires:
                if mid in self._hires:
                    self._hires.move_to_end(mid)
                continue
            if on_screen < HIRES_TRIGGER_PX:
                continue
            target = int(min(HIRES_MAX, max(512, on_screen * 1.25)))
            self._pending.add(mid)
            self._pool.start(_HiResJob(
                mid, str(self._paths.storage_path(mid, item.ext)), target, self._signals))

    def _on_hires_loaded(self, media_id: str, image: QImage):
        self._pending.discard(media_id)
        item = self._items.get(media_id)
        if item is None:
            return
        pix = QPixmap.fromImage(image)
        if pix.isNull():
            return
        item.set_art(pix, hires=True)
        self._hires[media_id] = pix
        self._hires.move_to_end(media_id)
        while len(self._hires) > HIRES_CACHE_ITEMS:
            old_id, _old = self._hires.popitem(last=False)
            old = self._items.get(old_id)
            if old is not None and old_id in self._thumbs:
                old.set_art(self._thumbs[old_id], hires=False)
        self.viewport().update()
