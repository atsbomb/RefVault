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
QuickPreview: a floating popup toggled with Enter/double-click,
scaled to most of the screen. This is the "user-initiated actual
preview" -- opening it is what's allowed to actually decode a big
file: a static image, an animated GIF (played frame-by-frame via
QMovie, looping by default), or a movie file (played via
QMediaPlayer/QVideoSink, with sound, also looping by default). Video/
GIF playback can be scrubbed via the time slider at the bottom of the
popup.
"""
from __future__ import annotations

import bisect
import math

from PySide6.QtCore import QElapsedTimer, QEvent, QObject, QPoint, QRect, QSize, QTimer, QUrl, Qt, Signal
from PySide6.QtGui import (
    QColor, QCursor, QIcon, QMovie, QPainter, QPen, QPixmap, QPolygon, QKeyEvent, QMouseEvent, QTransform, QWheelEvent,
)
from PySide6.QtWidgets import (
    QGridLayout, QHBoxLayout, QLabel, QStyle, QToolButton, QWidget, QVBoxLayout,
)

try:
    from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoSink
    _VIDEO_SUPPORT = True
except ImportError:
    _VIDEO_SUPPORT = False

# Fraction of the screen QuickPreview scales images/gifs/video up to.
_MAX_SCREEN_FRACTION = 0.85
# Fallback popup size (px) for video before its real resolution is
# known (before the first decoded frame arrives) -- avoids a zero-
# size/flash window while playback is starting up.
_VIDEO_FALLBACK_SIZE = QSize(960, 540)
# Height (px) reserved for the scrub bar at the bottom of the popup,
# shown only for video/gif -- see QuickPreview._present(). Split into
# the triangular grab-handle's own row above the filmstrip
# (_FILMSTRIP_HANDLE_HEIGHT) and the filmstrip thumbnail strip itself
# (_FILMSTRIP_BAR_HEIGHT) -- see _ScrubFilmstrip, which replaced the
# old flat groove-and-handle slider bar.
_FILMSTRIP_HANDLE_HEIGHT = 14
_FILMSTRIP_BAR_HEIGHT = 46
_CONTROLS_BAR_HEIGHT = _FILMSTRIP_HANDLE_HEIGHT + _FILMSTRIP_BAR_HEIGHT
# Mouse-wheel zoom: multiplicative step per wheel notch, and the
# range `_zoom` (relative to each item's normal fit-to-screen size)
# is clamped to. 0.2x keeps a very large image from shrinking to
# nothing; 4x is generous zoom-in headroom without ever exceeding
# native resolution by an amount that turns to visible mush.
_ZOOM_STEP = 1.1
_MIN_ZOOM = 0.2
_MAX_ZOOM = 4.0
# How far one Left/Right keypress seeks a movie during preview, as a
# fraction of that clip's own duration -- see QuickPreview._seek_by.
# 1/10th means ~10 presses always covers the whole clip regardless of
# whether it's 10 seconds or 10 minutes long.
_SEEK_STEP_FRACTION = 0.1
# How much one Up/Down keypress changes movie playback speed during
# preview, and the range it's clamped to -- see
# QuickPreview._adjust_playback_rate. 0.1x steps land on tidy values
# (0.5x, 0.8x, 1.2x, ...); 0.1x floor keeps things audible/scrubbable
# rather than crawling to a standstill, 3.0x is plenty fast before
# audio pitch-shifting makes it useless anyway.
_PLAYBACK_RATE_STEP = 0.1
_MIN_PLAYBACK_RATE = 0.1
_MAX_PLAYBACK_RATE = 3.0
# How long the playback-speed HUD stays on screen after the most
# recent Up/Down keypress, in ms.
_SPEED_HUD_DURATION_MS = 900
# How often MultiPreview's virtual group playhead advances (see
# MultiPreview._advance_playhead) -- short enough that a clip's
# start/end boundary is caught within a fraction of a frame at normal
# speed, without spamming setPosition calls on a timer any tighter
# than that would actually resolve visually.
_PLAYHEAD_TICK_MS = 20
# How far a still-in-window video cell's own reported position is
# allowed to wander from where the shared playhead says it should be
# before MultiPreview nudges it back in line -- see
# MultiPreview._sync_cells_to_playhead. Large enough that normal
# decode/backend jitter between cells playing at the same rate never
# triggers a correction (which would be a visible micro-stutter),
# small enough that genuine drift over a long playthrough gets caught.
_DRIFT_TOLERANCE_MS = 200
# How many evenly-spaced snapshots _PreviewCell/_ThumbnailGrabber
# capture across each clip's own duration. This is the *capture*
# resolution, not how many tiles actually get drawn -- the alignment
# strip's block can be much wider than this many samples, in which
# case adjacent render tiles simply reuse the nearest captured frame
# (see _AlignmentStrip._paint_filmstrip) rather than leaving a gap.
# Higher means a more varied-looking filmstrip on a wide bar, at the
# cost of that many more seeks for _ThumbnailGrabber to do per clip up
# front.
_FILMSTRIP_FRAME_COUNT = 18


def _fit_size(native: QSize, screen_size) -> QSize:
    max_w = int(screen_size.width() * _MAX_SCREEN_FRACTION)
    max_h = int(screen_size.height() * _MAX_SCREEN_FRACTION)
    if native.width() <= 0 or native.height() <= 0:
        return QSize(max_w, max_h)
    return native.scaled(max_w, max_h, Qt.KeepAspectRatio)


def _format_ms(ms: int) -> str:
    """mm:ss for a millisecond position/duration. Video only -- GIF
    frame delays aren't summed into a running clock (see _show_gif),
    so GIF scrubbing shows a frame count instead of a timestamp."""
    total_seconds = max(0, ms) // 1000
    return f"{total_seconds // 60}:{total_seconds % 60:02d}"


def _is_alt_f4(e) -> bool:
    return e.key() == Qt.Key_F4 and bool(e.modifiers() & Qt.AltModifier)


class _ScrubFilmstrip(QWidget):
    """The time slider at the bottom of the preview popup -- replaces
    the old flat groove-and-handle _ScrubSlider. Instead of a plain
    bar below the media, the scrubbable surface *is* a filmstrip of
    thumbnails spread across the clip's timeline (fed via
    set_filmstrip_frames(), same bucket-tiling idea as
    _AlignmentStrip._paint_filmstrip): the current position is drawn
    as a vertical line running the full height of that filmstrip, with
    a small triangular grab handle sitting above it in a thin reserved
    strip of its own, and the loop in/out region (if set) is a
    highlighted band drawn directly over the section of the filmstrip
    it covers instead of a thin marker on a separate groove.

    Clicking or dragging anywhere jumps straight to that position --
    same "no page-stepping" behavior the old _ScrubSlider had, and for
    the same reason: paging one step at a time through a multi-minute
    video would defeat the point of a scrub bar.

    Also owns the time and mute readouts (see set_time_text/
    set_muted), drawn as small floating labels pinned to the strip's
    own top-right corner -- there's no separate label row next to the
    bar any more, so this is the only place left for them to live.

    Exposes the same minimum/maximum/value/setRange/setValue/
    set_loop_markers surface _ScrubSlider did (plus sliderPressed/
    sliderMoved/sliderReleased), so QuickPreview/MultiPreview's own
    scrubbing and loop logic didn't need to change, just what it talks
    to.

    Never takes keyboard focus (see __init__) -- same reasoning as the
    old _ScrubSlider: QuickPreview/MultiPreview rely on arrow/Escape/
    Enter/Space reaching their own keyPressEvent, and a focusable
    child would silently steal those the moment it's clicked.
    """

    sliderPressed = Signal()
    sliderMoved = Signal(int)
    sliderReleased = Signal()

    # Height (px) of the reserved strip above the filmstrip that the
    # triangular grab handle is drawn in -- kept clear of thumbnails so
    # the handle always reads clearly against the popup's own
    # background rather than whatever's under it.
    _HANDLE_AREA_HEIGHT = _FILMSTRIP_HANDLE_HEIGHT
    _FILM_HEIGHT = _FILMSTRIP_BAR_HEIGHT
    _HANDLE_WIDTH = 12
    _HANDLE_HEIGHT = 9
    # Roughly how wide (px) each rendered filmstrip tile aims to be --
    # derives how many tiles actually get drawn from the widget's
    # current width, same idea (and reasoning) as
    # _AlignmentStrip._RENDER_TILE_PX.
    _RENDER_TILE_PX = round(_FILM_HEIGHT * 16 / 9)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.NoFocus)
        self.setFixedHeight(self._HANDLE_AREA_HEIGHT + self._FILM_HEIGHT)
        self._minimum = 0
        self._maximum = 0
        self._value = 0
        # Loop in/out points, in this bar's own units (ms for video,
        # frame index for gif) -- None means "not set". Purely a
        # display concern here; QuickPreview/MultiPreview own the
        # actual values and playback-side looping logic and just push
        # updates down via set_loop_markers() whenever they change.
        self._loop_in: int | None = None
        self._loop_out: int | None = None
        # One slot per filmstrip bucket, evenly tiled across the full
        # width regardless of how many are actually filled in yet --
        # see set_filmstrip_frames. Empty means "no thumbnails to
        # show" (a plain image/gif with nothing captured, or a video
        # whose duration/frames haven't loaded yet), drawn as a flat
        # placeholder rather than empty tiles.
        self._frames: list = []
        self._thumb_cache: dict = {}

        self._time_label = QLabel(self)
        self._time_label.setStyleSheet(
            "color: #eee; background-color: rgba(0, 0, 0, 150);"
            "font-family: monospace; padding: 1px 6px; border-radius: 3px;"
        )
        self._mute_label = QLabel("\U0001F507 Muted (M)", self)
        self._mute_label.setStyleSheet(
            "color: #e08080; background-color: rgba(0, 0, 0, 150);"
            "font-family: monospace; padding: 1px 6px; border-radius: 3px;"
        )
        self._mute_label.hide()
        self._position_overlays()

    # ------------------------------------------------- slider-like API

    def minimum(self) -> int:
        return self._minimum

    def maximum(self) -> int:
        return self._maximum

    def value(self) -> int:
        return self._value

    def setRange(self, minimum: int, maximum: int):
        self._minimum = minimum
        self._maximum = maximum
        self._value = max(minimum, min(self._value, maximum))
        self.update()

    def setValue(self, value: int):
        value = max(self._minimum, min(self._maximum, value))
        if value == self._value:
            return
        self._value = value
        self.update()

    def set_loop_markers(self, loop_in: int | None, loop_out: int | None):
        if (loop_in, loop_out) == (self._loop_in, self._loop_out):
            return
        self._loop_in = loop_in
        self._loop_out = loop_out
        self.update()

    def set_filmstrip_frames(self, frames: list):
        """`frames` is a list of QPixmap|None, one per evenly-spaced
        bucket across the clip's duration (same shape as
        _PreviewCell.filmstrip_frames) -- a None entry falls back to
        the nearest bucket that does have a frame, same as
        _AlignmentStrip._paint_filmstrip. Pass an empty list to clear
        (plain image, single-frame gif, or a video whose thumbnails
        haven't arrived yet)."""
        self._frames = frames
        self._thumb_cache = {}
        self.update()

    def set_time_text(self, text: str):
        self._time_label.setText(text)
        self._time_label.adjustSize()
        self._position_overlays()

    def set_muted(self, muted: bool):
        self._mute_label.setVisible(muted)
        self._position_overlays()

    # ------------------------------------------------------- geometry

    def _film_rect(self) -> QRect:
        return QRect(0, self._HANDLE_AREA_HEIGHT, self.width(), self._FILM_HEIGHT)

    def _value_to_x(self, value: int) -> int:
        return QStyle.sliderPositionFromValue(self._minimum, self._maximum, value, self.width())

    def _x_to_value(self, x: int) -> int:
        return QStyle.sliderValueFromPosition(self._minimum, self._maximum, x, self.width())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._thumb_cache = {}
        self._position_overlays()

    def _position_overlays(self):
        # Time/mute readouts float side by side in the strip's own
        # top-right corner, over the filmstrip -- see class docstring
        # for why there's no separate row for them any more.
        margin = 6
        spacing = 6
        top = self._film_rect().top() + margin
        self._mute_label.resize(self._mute_label.sizeHint())
        time_x = max(margin, self.width() - self._time_label.width() - margin)
        self._time_label.move(time_x, top)
        mute_x = max(margin, time_x - self._mute_label.width() - spacing)
        self._mute_label.move(mute_x, top)

    # --------------------------------------------------------- paint

    @staticmethod
    def _nearest_bucket(frames: list, bucket: int):
        if frames[bucket] is not None:
            return bucket
        for distance in range(1, len(frames)):
            for candidate in (bucket - distance, bucket + distance):
                if 0 <= candidate < len(frames) and frames[candidate] is not None:
                    return candidate
        return None

    def _scaled_tile(self, bucket: int, frame: QPixmap, size: QSize) -> QPixmap:
        key = (bucket, size.width(), size.height())
        cached = self._thumb_cache.get(key)
        if cached is not None:
            return cached
        fitted = frame.scaled(size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        canvas = QPixmap(size)
        canvas.fill(QColor(20, 20, 20))
        painter = QPainter(canvas)
        x = (size.width() - fitted.width()) // 2
        y = (size.height() - fitted.height()) // 2
        painter.drawPixmap(x, y, fitted)
        painter.end()
        self._thumb_cache[key] = canvas
        return canvas

    def _paint_filmstrip(self, painter: QPainter, film: QRect):
        frame_count = len(self._frames)
        if not frame_count or film.width() <= 0:
            return
        render_count = max(1, min(200, film.width() // self._RENDER_TILE_PX + 1))
        edges = [
            film.left() + round(film.width() * i / render_count)
            for i in range(render_count + 1)
        ]
        for i in range(render_count):
            tile_rect = QRect(edges[i], film.top(), max(1, edges[i + 1] - edges[i]), film.height())
            capture_index = min(frame_count - 1, int(i / render_count * frame_count))
            bucket = self._nearest_bucket(self._frames, capture_index)
            if bucket is None:
                continue
            tile = self._scaled_tile(bucket, self._frames[bucket], tile_rect.size())
            painter.drawPixmap(tile_rect.topLeft(), tile)

    def paintEvent(self, event):
        painter = QPainter(self)
        film = self._film_rect()
        painter.fillRect(film, QColor(26, 26, 26))
        self._paint_filmstrip(painter, film)
        painter.setPen(QColor(10, 10, 10))
        painter.drawRect(film.adjusted(0, 0, -1, -1))

        if self._maximum > self._minimum:
            if self._loop_in is not None or self._loop_out is not None:
                color_fill = QColor(240, 200, 40, 80)
                # In and Out get distinct hues (green/red, a common
                # convention for in/out trim points) rather than
                # sharing one color -- with both markers looking
                # identical there was no way to tell at a glance which
                # end of the loop you'd just moved.
                color_in = QColor(80, 220, 100, 235)
                color_out = QColor(235, 70, 70, 235)
                if self._loop_in is not None and self._loop_out is not None:
                    x_in = self._value_to_x(min(self._loop_in, self._loop_out))
                    x_out = self._value_to_x(max(self._loop_in, self._loop_out))
                    painter.fillRect(QRect(x_in, film.top(), max(1, x_out - x_in), film.height()), color_fill)
                if self._loop_in is not None:
                    x = self._value_to_x(self._loop_in)
                    painter.fillRect(QRect(x - 1, film.top(), 2, film.height()), color_in)
                if self._loop_out is not None:
                    x = self._value_to_x(self._loop_out)
                    painter.fillRect(QRect(x - 1, film.top(), 2, film.height()), color_out)

            # Current-position line, running the full height of the
            # widget (handle row + filmstrip), with the grab handle
            # itself drawn as a small downward-pointing triangle in
            # the reserved row above the filmstrip -- this line+handle
            # combo *is* the scrubber now, replacing the old flat
            # groove-and-handle slider bar.
            x = self._value_to_x(self._value)
            painter.fillRect(QRect(x - 1, 0, 2, self.height()), QColor(255, 255, 255, 230))
            handle = QPolygon([
                QPoint(x - self._HANDLE_WIDTH // 2, 0),
                QPoint(x + self._HANDLE_WIDTH // 2, 0),
                QPoint(x, self._HANDLE_HEIGHT),
            ])
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(255, 255, 255))
            painter.drawPolygon(handle)
        painter.end()

    # ------------------------------------------------------- mouse

    def _jump_to_event_pos(self, x: int):
        value = self._x_to_value(x)
        self.setValue(value)
        self.sliderMoved.emit(value)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self._maximum > self._minimum:
            self.sliderPressed.emit()
            self._jump_to_event_pos(int(event.position().x()))
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.LeftButton and self._maximum > self._minimum:
            self._jump_to_event_pos(int(event.position().x()))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.sliderReleased.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class _DraggablePopupMixin:
    """Lets a frameless Qt.Popup be repositioned by dragging anywhere
    on it with the left mouse button -- there's no title bar to grab,
    so the whole popup body doubles as one. Mixed into QuickPreview
    and MultiPreview rather than duplicated in each. Child widgets
    (the image label, the scrub bar, MultiPreview's cells) don't
    override mouse events themselves, so unhandled presses/moves
    bubble up to whichever of these owns them and get handled here.

    A Qt.Popup implicitly grabs the mouse for as long as it's open,
    so it (and this mixin) receive every mouse event on screen, not
    just ones over its own geometry -- that's how Qt.Popup notices a
    click outside itself and closes. Because of that, every handler
    below explicitly checks the event's position against self.rect()
    before treating it as a drag: only a press that actually starts
    inside the popup begins a drag, and anything outside is handed to
    super() untouched so QWidget's own outside-click-closes-the-popup
    handling still runs.
    """

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            # Position stored relative to the popup's own top-left
            # (globalPosition minus current frameGeometry origin)
            # rather than as an absolute offset, so the popup tracks
            # the cursor exactly with no jump/drift as it moves.
            self._drag_offset = (
                event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            )
            # This branch accepts the click without calling
            # super().mousePressEvent(), which is what would normally
            # give a StrongFocus widget click-to-focus -- so claim
            # focus explicitly. Matters most once pinned (a plain
            # Qt.Tool window, not a Qt.Popup): clicking the body to
            # drag it is a natural thing to do right before reaching
            # for arrow/space shortcuts, and without this a click that
            # happened to land on some other widget first could leave
            # keyboard focus stranded there. See set_pinned's
            # setFocus() call for the same underlying issue.
            self.setFocus(Qt.OtherFocusReason)
            event.accept()
        else:
            self._drag_offset = None
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent):
        drag_offset = getattr(self, "_drag_offset", None)
        if drag_offset is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - drag_offset)
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent):
        if getattr(self, "_drag_offset", None) is not None and event.button() == Qt.LeftButton:
            self._drag_offset = None
            event.accept()
        else:
            super().mouseReleaseEvent(event)


def _pin_icon() -> QIcon:
    """Drawn pushpin (head, collar, shaft, needle). Normal state: white
    pin with dark outline; Checked state: dark pin on the yellow button.
    Both read on any background since the button has its own dark
    translucent disc plus a light ring."""
    def render(fill: QColor, edge: QColor) -> QPixmap:
        pm = QPixmap(64, 64)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.translate(32, 32)
        p.rotate(40)
        p.translate(-32, -32)
        p.setPen(QPen(edge, 3, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(fill)
        p.drawRoundedRect(22, 6, 20, 10, 3, 3)     # head
        p.drawRect(26, 16, 12, 18)                 # body
        p.drawRoundedRect(17, 34, 30, 7, 3, 3)     # collar
        p.drawLine(32, 41, 32, 60)                 # needle
        p.end()
        return pm
    icon = QIcon()
    icon.addPixmap(render(QColor("#ffffff"), QColor("#202020")), QIcon.Normal, QIcon.Off)
    icon.addPixmap(render(QColor("#202020"), QColor("#202020")), QIcon.Normal, QIcon.On)
    return icon


class _PinnableMixin:
    """Adds a "pin" toggle to a frameless popup, so the user can keep
    a preview open on screen -- as reference while working in another
    application -- instead of it auto-closing the moment they click
    elsewhere or switch away. Mixed into QuickPreview and MultiPreview
    alongside _DraggablePopupMixin; the concrete class must declare
    its own `pin_toggled = Signal(bool)` (a Signal defined only on a
    mixin, with nothing else making it a QObject, doesn't reliably
    register with PySide6's meta-object system -- simplest to just
    declare it twice rather than fight that).

    Unpinned (the default) a popup is a Qt.Popup: parented to
    MainWindow, closes the instant a click lands outside it or the
    app loses focus, exactly as before this existed. Pinned, it's
    reparented to nothing and turned into a floating always-on-top
    Qt.Tool window instead -- so it survives outside clicks, alt-
    tabbing away, all of it. Toggling back to unpinned reverts the
    flags/parenting but the window itself is never recreated, so
    MainWindow's side of this (see _on_preview_pinned) only has to
    react to the pin-ON transition, once, per popup.
    """

    def _init_pin_button(self):
        self._pinned = False
        # Unpinned, this widget is a Qt.Popup, and Qt routes key events
        # straight to the "active popup widget" regardless of normal
        # keyboard-focus assignment -- that's the only reason
        # arrow/space/etc. reach keyPressEvent at all without this
        # widget ever explicitly taking focus. Pinning swaps it to an
        # ordinary Qt.Tool window (see set_pinned below), where that
        # popup special-case no longer applies and normal focus rules
        # take over -- so it needs an actual focus policy (and to
        # actually claim focus, see set_pinned) or every key press
        # gets silently dropped before keyPressEvent ever runs.
        self.setFocusPolicy(Qt.StrongFocus)
        self._pin_button = QToolButton(self)
        self._pin_button.setCheckable(True)
        self._pin_button.setIcon(_pin_icon())
        self._pin_button.setIconSize(QSize(28, 28))
        self._pin_button.setToolTip("Pin this preview so it stays open (P)")
        self._pin_button.setCursor(Qt.PointingHandCursor)
        self._pin_button.setFixedSize(38, 38)
        self._pin_button.setStyleSheet(
            "QToolButton {"
            "  background-color: rgba(0, 0, 0, 140); color: #ccc;"
            "  border: 1px solid rgba(255, 255, 255, 170); border-radius: 19px;"
            "}"
            "QToolButton:hover { background-color: rgba(0, 0, 0, 190); }"
            "QToolButton:checked {"
            "  background-color: rgba(240, 200, 40, 235);"
            "}"
        )
        self._pin_button.clicked.connect(self.toggle_pin)
        self._pin_button.raise_()
        self._position_pin_button()

    def _position_pin_button(self):
        margin = 6
        self._pin_button.move(self.width() - self._pin_button.width() - margin, margin)
        self._pin_button.raise_()

    def is_pinned(self) -> bool:
        return self._pinned

    def toggle_pin(self):
        self.set_pinned(not self._pinned)

    def set_pinned(self, pinned: bool):
        if pinned == self._pinned:
            return
        self._pinned = pinned
        self._pin_button.setChecked(pinned)
        was_visible = self.isVisible()
        # setWindowFlags() implicitly hides the widget for the
        # duration of the change on every platform Qt supports this
        # on, which would otherwise trip QuickPreview/MultiPreview's
        # own hideEvent (there to stop playback / tear down cells once
        # a popup is actually dismissed) -- this flag tells those
        # handlers a hide happening right now is just this flag change
        # in progress, not a real dismissal, so playback/content
        # should be left alone.
        self._changing_pin_flags = True
        try:
            if pinned:
                # setParent(None) is what makes this "a totally separate
                # window" rather than one MainWindow could still tie its
                # own visibility/stacking to -- combined with
                # WindowStaysOnTopHint, that's what lets it keep floating
                # on screen after the user clicks back into the main
                # catalogue window or switches to a different application
                # entirely.
                self.setParent(None)
                self.setWindowFlags(Qt.FramelessWindowHint | Qt.Tool | Qt.WindowStaysOnTopHint)
            else:
                # Unpinning doesn't hand this instance back to MainWindow
                # as "the" reusable popup (that role already moved to a
                # fresh replacement the moment this one got pinned -- see
                # _on_preview_pinned) -- it just goes back to behaving
                # like an ordinary auto-closing popup in its own right.
                self.setWindowFlags(Qt.FramelessWindowHint | Qt.Popup)
            if was_visible:
                # Changing window flags implicitly hides the widget on
                # every platform Qt supports this on -- show() is required
                # afterward or it silently stays hidden.
                self.show()
                self.raise_()
                self.activateWindow()
                # activateWindow() only raises/activates the OS-level
                # window -- it does NOT hand Qt keyboard focus to this
                # widget. Once pinned, this is a plain Qt.Tool window
                # rather than a Qt.Popup (see the flags above and
                # _init_pin_button's comment), so without an explicit
                # setFocus() here nothing actually has keyboard focus
                # and every arrow/space/etc. keypress is dropped before
                # keyPressEvent ever sees it -- exactly the "shortcuts
                # stop working once pinned" symptom. Harmless when
                # unpinning too: the popup grab means this is a no-op
                # in practice, but it keeps both branches consistent.
                self.setFocus(Qt.OtherFocusReason)
        finally:
            self._changing_pin_flags = False
        self.pin_toggled.emit(pinned)


class QuickPreview(_PinnableMixin, _DraggablePopupMixin, QWidget):
    # Emitted for arrow/page/home/end keys instead of handling them here
    # directly -- QuickPreview has no idea about the grid's model/layout,
    # so MainWindow (which owns both) is what actually moves the grid's
    # selection and decides what to show next. Carries the raw Qt.Key.
    navigation_key = Signal(int)
    # Emitted every time this popup's pinned state flips (both pin and
    # unpin) -- see _PinnableMixin's docstring and MainWindow's
    # _on_preview_pinned, which only acts on the pin-ON transition.
    pin_toggled = Signal(bool)

    _NAV_KEYS = (
        Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down,
        Qt.Key_PageUp, Qt.Key_PageDown, Qt.Key_Home, Qt.Key_End,
    )

    def __init__(self, parent=None):
        super().__init__(parent, Qt.Popup)
        self.setWindowFlag(Qt.FramelessWindowHint)
        # Same near-black shade throughout: if the window and the
        # scaled content ever differ by a pixel or two, any sliver that
        # peeks out reads as the content's own letterboxing rather than
        # a visibly different-colored border around it.
        self.setStyleSheet("background-color: #101010;")

        self.label = QLabel()
        self.label.setAlignment(Qt.AlignCenter)
        self.label.setStyleSheet("background-color: #101010; color: #999;")

        # Momentary on-screen HUD for the Up/Down playback-speed keys
        # (see _adjust_playback_rate) -- a child of `label` so it
        # floats over the video frame itself rather than taking up
        # layout space in the controls bar. Hidden until the first
        # speed change; _speed_hud_timer hides it again a moment after
        # the most recent keypress so it doesn't linger indefinitely.
        self._speed_hud = QLabel(self.label)
        self._speed_hud.setStyleSheet(
            "background-color: rgba(0, 0, 0, 160); color: #eee;"
            "font-size: 20px; font-weight: bold; border-radius: 6px;"
            "padding: 6px 14px;"
        )
        self._speed_hud.setAlignment(Qt.AlignCenter)
        self._speed_hud.hide()
        self._speed_hud_timer = QTimer(self)
        self._speed_hud_timer.setSingleShot(True)
        self._speed_hud_timer.timeout.connect(self._speed_hud.hide)
        self._playback_rate = 1.0

        # Scrub bar for video/gif -- hidden for plain images (see
        # show_media). Now a filmstrip of thumbnails spread across the
        # clip's timeline (see _ScrubFilmstrip) rather than a flat
        # groove-and-handle slider, with the time/mute readouts
        # floating over its own top-right corner instead of a
        # separate label row -- see _ScrubFilmstrip's class docstring.
        self._scrub_slider = _ScrubFilmstrip()

        self._controls_bar = QWidget()
        self._controls_bar.setFixedHeight(_CONTROLS_BAR_HEIGHT)
        self._controls_bar.setStyleSheet("background-color: #101010;")
        controls_layout = QHBoxLayout(self._controls_bar)
        controls_layout.setContentsMargins(0, 0, 0, 0)
        controls_layout.addWidget(self._scrub_slider)
        self._controls_bar.setVisible(False)

        # Filmstrip thumbnails for the scrub bar above -- a video's
        # frames are captured opportunistically during playback plus a
        # background prefetch pass once its duration is known (see
        # _start_filmstrip_prefetch/_maybe_capture_filmstrip_frame,
        # mirroring _PreviewCell's own filmstrip capture); a gif's
        # frames are cheap enough to sample synchronously up front
        # (see _build_gif_filmstrip). Reset per item in show_media.
        self._filmstrip: list[QPixmap | None] = []
        self._thumbnail_grabber: "_ThumbnailGrabber | None" = None
        self._file_path: str | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.label)
        layout.addWidget(self._controls_bar)

        self._init_pin_button()

        # Which kind of media is currently loaded ("image"/"gif"/
        # "video"), and scrub state -- see _on_scrub_pressed/_moved/
        # _released. _was_playing_before_scrub remembers whether to
        # resume playback after a scrub, so pausing to search for a
        # spot doesn't also silently leave you paused afterward if you
        # were mid-playback when you grabbed the slider.
        self._kind: str | None = None
        self._scrubbing = False
        self._was_playing_before_scrub = False
        self._gif_frame_count = 0

        # Loop in/out points (I/O keys), in the same units as the
        # scrub slider for whatever's currently loaded: ms for video,
        # frame index for gif. _loop_active is only True once both are
        # set and distinct -- see _set_loop_point/_update_loop_active.
        self._loop_in: int | None = None
        self._loop_out: int | None = None
        self._loop_active = False

        self._movie: QMovie | None = None
        self._screen_size = None
        self._video_native_size: QSize | None = None
        # Mouse-wheel zoom state: _zoom is relative to the item's
        # normal fit-to-screen size (1.0 == that size); _native_size
        # is that item's own unscaled dimensions, used as the
        # reference _rescale_to_zoom() scales from. _orig_pixmap keeps
        # the full-resolution image around so zooming in on a still
        # image re-scales from full quality rather than upscaling an
        # already-downscaled copy. Both reset per item in show_media.
        self._zoom = 1.0
        self._native_size: QSize | None = None
        self._orig_pixmap: QPixmap | None = None
        # F toggles a display-only horizontal flip -- never touches the
        # file on disk. Reset to off each time a new item is shown (see
        # show_media) so it never silently carries over to the next
        # item; self._last_content_pixmap is the last unmirrored/
        # unscaled-again pixmap actually shown, kept so toggling mirror
        # can redraw instantly without waiting for the next frame
        # (relevant for gif/video, which otherwise only redraw when a
        # new frame arrives).
        self._mirrored = False
        self._last_content_pixmap: QPixmap | None = None
        # Audio mute (M key) -- deliberately *not* reset per item in
        # show_media the way zoom/playback rate/mirror are: it's a
        # "how do I want to browse" preference (most useful for
        # avoiding repeated/overlapping audio while flipping through
        # several clips in a row), not a per-item display state, so it
        # should carry over from one item to the next until the user
        # explicitly turns it back on.
        self._muted = False

        if _VIDEO_SUPPORT:
            # Deliberately QVideoSink (delivers plain QVideoFrame objects
            # we convert to a QPixmap and hand to the same QLabel used
            # for images/GIFs) rather than QVideoWidget. QVideoWidget
            # creates a native platform child window for hardware-
            # accelerated rendering, and tearing that down at exactly
            # the moment this Qt.Popup closes (which also releases an
            # OS-level mouse/keyboard grab) could deadlock the whole
            # app. A label with no native child window sidesteps that
            # entirely.
            self.media_player = QMediaPlayer(self)
            self.media_player.setLoops(QMediaPlayer.Loops.Infinite)
            self.audio_output = QAudioOutput(self)
            self.audio_output.setMuted(self._muted)
            self.media_player.setAudioOutput(self.audio_output)
            self.video_sink = QVideoSink(self)
            self.media_player.setVideoSink(self.video_sink)
            self.video_sink.videoFrameChanged.connect(self._on_video_frame)
            self.media_player.durationChanged.connect(self._on_video_duration_changed)
            self.media_player.positionChanged.connect(self._on_video_position_changed)
        else:
            self.media_player = None
            self.video_sink = None

        self._scrub_slider.sliderPressed.connect(self._on_scrub_pressed)
        self._scrub_slider.sliderMoved.connect(self._on_scrub_moved)
        self._scrub_slider.sliderReleased.connect(self._on_scrub_released)

    # ---------------------------------------------------------- show

    def show_media(self, file_path: str, kind: str, screen_size):
        """Entry point used by MainWindow: shows `file_path` (already
        resolved to the item's real storage/ file, not a thumbnail),
        interpreting it as a plain image, an animated GIF, or a video
        depending on `kind` (see ingest.media_kind)."""
        self._stop_playback()
        self._screen_size = screen_size
        self._mirrored = False
        self._last_content_pixmap = None
        self._kind = kind
        self._file_path = file_path
        self._filmstrip = []
        self._scrub_slider.set_filmstrip_frames([])
        self._scrubbing = False
        self._was_playing_before_scrub = False
        # A new item has no bearing on whatever loop region was set on
        # the previous one -- clear it (and its markers) every time.
        self._loop_in = None
        self._loop_out = None
        self._loop_active = False
        self._scrub_slider.set_loop_markers(None, None)
        # Every new item starts back at its own normal fit-to-screen
        # size -- zoom from a previous item has no bearing on this one.
        self._zoom = 1.0
        self._native_size = None
        self._orig_pixmap = None
        self._gif_target = None
        # Playback speed is per-item, same as zoom -- a fast-forwarded
        # clip has no bearing on the next item shown, video or not.
        self._playback_rate = 1.0
        if self.media_player is not None:
            self.media_player.setPlaybackRate(1.0)
        self._speed_hud.hide()
        self._speed_hud_timer.stop()
        self._controls_bar.setVisible(kind in ("video", "gif"))
        if kind == "video":
            self._show_video(file_path, screen_size)
        elif kind == "gif":
            self._show_gif(file_path, screen_size)
        else:
            self._show_image(file_path, screen_size)

    def _show_image(self, file_path: str, screen_size):
        pm = QPixmap(file_path)
        if pm.isNull():
            return
        self._orig_pixmap = pm
        self._native_size = pm.size()
        self._rescale_to_zoom(center_on_screen=True)

    def _show_gif(self, file_path: str, screen_size):
        movie = QMovie(file_path)
        if not movie.isValid():
            self.label.setPixmap(QPixmap())
            self.label.setText("Couldn't load this GIF.")
            self._controls_bar.setVisible(False)
            self._present(_VIDEO_FALLBACK_SIZE, screen_size)
            return
        # CacheAll so repeated jumpToFrame() calls while scrubbing back
        # and forth don't re-decode frames already visited -- without
        # it every jump would re-run the GIF decoder from the nearest
        # earlier frame it still had cached.
        movie.setCacheMode(QMovie.CacheAll)
        movie.jumpToFrame(0)
        self._native_size = movie.currentImage().size()
        self._movie = movie
        # Pushed frame-by-frame onto the same label used for images
        # (rather than QLabel.setMovie, which would render frames
        # itself with no hook to mirror them) via frameChanged --
        # see _on_gif_frame.
        movie.frameChanged.connect(self._on_gif_frame)
        self._gif_frame_count = movie.frameCount()
        if self._gif_frame_count > 1:
            self._scrub_slider.blockSignals(True)
            self._scrub_slider.setRange(0, self._gif_frame_count - 1)
            self._scrub_slider.setValue(0)
            self._scrub_slider.blockSignals(False)
            self._scrub_slider.set_time_text(f"1/{self._gif_frame_count}")
            self._controls_bar.setVisible(True)
            self._build_gif_filmstrip(movie)
        else:
            # A single-frame "animated" GIF is rare but valid -- there's
            # nothing to scrub through, so don't show a bar with an
            # inert slider in it.
            self._controls_bar.setVisible(False)
        # _rescale_to_zoom sets the movie's scaled size and resizes/
        # centers the popup using this now-final controls-bar
        # visibility, then we push the first frame and start playback.
        self._rescale_to_zoom(center_on_screen=True)
        self._display_pixmap(self._gif_frame_pixmap())
        movie.start()

    def _show_video(self, file_path: str, screen_size):
        if not _VIDEO_SUPPORT:
            self.label.setPixmap(QPixmap())
            self.label.setText(
                "Video preview isn't available -- this build of PySide6\n"
                "is missing the QtMultimedia module."
            )
            self._controls_bar.setVisible(False)
            self._present(_VIDEO_FALLBACK_SIZE, screen_size)
            return
        self.label.setPixmap(QPixmap())
        self.label.setText("Loading video…")
        self._video_native_size = None
        # Duration isn't known until durationChanged fires (see
        # _on_video_duration_changed), so start the slider blank rather
        # than showing a stale range/position left over from whatever
        # was previewed before.
        self._scrub_slider.blockSignals(True)
        self._scrub_slider.setRange(0, 0)
        self._scrub_slider.setValue(0)
        self._scrub_slider.blockSignals(False)
        self._scrub_slider.set_time_text("0:00 / 0:00")
        self._present(_fit_size(_VIDEO_FALLBACK_SIZE, screen_size), screen_size)
        self.media_player.setSource(QUrl.fromLocalFile(file_path))
        self.media_player.play()

    def _gif_frame_pixmap(self) -> QPixmap:
        pm = self._movie.currentPixmap()
        target = getattr(self, "_gif_target", None)
        if target is None or pm.isNull() or pm.size() == target:
            return pm
        return pm.scaled(target, Qt.KeepAspectRatio, Qt.SmoothTransformation)

    def _on_gif_frame(self, frame_number):
        if self._movie is None:
            return
        if (
            self._loop_active
            and not self._scrubbing
            and frame_number >= self._loop_out
        ):
            # jumpToFrame() re-fires frameChanged synchronously, which
            # re-enters this handler for the in-point frame -- that's
            # fine, it's below _loop_out so it falls through to the
            # normal display path below on that re-entrant call.
            self._movie.jumpToFrame(self._loop_in)
            return
        self._display_pixmap(self._gif_frame_pixmap())
        if self._gif_frame_count > 1:
            # Label always reflects the frame actually on screen, even
            # mid-drag; only the slider handle itself is left alone
            # while the user has hold of it, so it doesn't fight their
            # mouse (see _on_scrub_moved/_jump_to_event_pos).
            self._scrub_slider.set_time_text(f"{frame_number + 1}/{self._gif_frame_count}")
            if not self._scrubbing:
                self._scrub_slider.blockSignals(True)
                self._scrub_slider.setValue(frame_number)
                self._scrub_slider.blockSignals(False)

    def _on_video_duration_changed(self, duration_ms: int):
        if self._kind != "video":
            return
        self._scrub_slider.blockSignals(True)
        self._scrub_slider.setRange(0, max(0, duration_ms))
        self._scrub_slider.blockSignals(False)
        self._scrub_slider.set_time_text(f"{_format_ms(self.media_player.position())} / {_format_ms(duration_ms)}")
        self._start_filmstrip_prefetch(duration_ms)

    def _on_video_position_changed(self, position_ms: int):
        if self._kind != "video" or self._scrubbing:
            return
        if self._loop_active and position_ms >= self._loop_out:
            # setPosition() re-fires positionChanged (typically once
            # the seek actually lands), re-entering this handler for
            # the in-point -- that call falls through to the normal
            # slider/label update below since it's under _loop_out.
            self.media_player.setPosition(self._loop_in)
            return
        self._scrub_slider.blockSignals(True)
        self._scrub_slider.setValue(position_ms)
        self._scrub_slider.blockSignals(False)
        self._scrub_slider.set_time_text(f"{_format_ms(position_ms)} / {_format_ms(self.media_player.duration())}")

    # ------------------------------------------------- filmstrip capture

    def _build_gif_filmstrip(self, movie: QMovie):
        """Samples up to _FILMSTRIP_FRAME_COUNT frames evenly across
        the gif, for the scrub bar's filmstrip -- done synchronously
        (rather than via _ThumbnailGrabber, which exists for video's
        much pricier seeks) since jumping a QMovie to an arbitrary
        frame is cheap and instant. Leaves the movie parked back on
        frame 0 afterward, since this runs before the first frame is
        actually displayed (see _show_gif)."""
        frame_count = movie.frameCount()
        bucket_count = min(_FILMSTRIP_FRAME_COUNT, frame_count)
        self._filmstrip = [None] * bucket_count
        for bucket in range(bucket_count):
            frame_index = min(frame_count - 1, int((bucket + 0.5) / bucket_count * frame_count))
            movie.jumpToFrame(frame_index)
            self._filmstrip[bucket] = movie.currentPixmap()
        movie.jumpToFrame(0)
        self._scrub_slider.set_filmstrip_frames(self._filmstrip)

    def _start_filmstrip_prefetch(self, duration_ms: int):
        """Kicks off a background _ThumbnailGrabber to sample frames
        across the video's duration up front, for the scrub bar's
        filmstrip -- same idea as _PreviewCell._start_filmstrip_prefetch,
        just feeding this popup's own scrub bar instead of an
        alignment-strip lane. Any bucket it can't get still fills in
        opportunistically as real playback passes through it (see
        _maybe_capture_filmstrip_frame)."""
        if (
            self._kind != "video"
            or self._file_path is None
            or duration_ms <= 0
            or self._thumbnail_grabber is not None
        ):
            return
        self._filmstrip = [None] * _FILMSTRIP_FRAME_COUNT
        buckets = list(range(_FILMSTRIP_FRAME_COUNT))
        self._thumbnail_grabber = _ThumbnailGrabber(self._file_path, duration_ms, buckets, self)
        self._thumbnail_grabber.frame_ready.connect(self._on_prefetched_frame)
        self._thumbnail_grabber.finished.connect(self._on_prefetch_finished)
        self._thumbnail_grabber.start()

    def _on_prefetched_frame(self, bucket: int, pixmap: QPixmap):
        if bucket < len(self._filmstrip):
            self._filmstrip[bucket] = pixmap
            self._scrub_slider.set_filmstrip_frames(self._filmstrip)

    def _on_prefetch_finished(self):
        self._stop_filmstrip_grabber()

    def _stop_filmstrip_grabber(self):
        if self._thumbnail_grabber is not None:
            self._thumbnail_grabber.stop()
            self._thumbnail_grabber.deleteLater()
            self._thumbnail_grabber = None

    def _maybe_capture_filmstrip_frame(self, image):
        """Fills in whichever filmstrip bucket the player's current
        position falls into, if that bucket hasn't been captured yet
        this session -- see _PreviewCell._maybe_capture_filmstrip_frame,
        same reasoning here for QuickPreview's own scrub bar."""
        if self._kind != "video" or not self._filmstrip:
            return
        duration = self.media_player.duration()
        if duration <= 0:
            return
        position = self.media_player.position()
        bucket = min(
            len(self._filmstrip) - 1,
            int(position / duration * len(self._filmstrip)),
        )
        if self._filmstrip[bucket] is not None:
            return
        self._filmstrip[bucket] = QPixmap.fromImage(image)
        self._scrub_slider.set_filmstrip_frames(self._filmstrip)

    # ------------------------------------------------------- scrubbing

    def _on_scrub_pressed(self):
        self._scrubbing = True
        if self._kind == "video" and self.media_player is not None:
            self._was_playing_before_scrub = (
                self.media_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
            )
            self.media_player.pause()
        elif self._kind == "gif" and self._movie is not None:
            self._was_playing_before_scrub = self._movie.state() == QMovie.MovieState.Running
            self._movie.setPaused(True)

    def _on_scrub_moved(self, value: int):
        # Fires continuously while dragging (see _ScrubSlider), not
        # just on release -- lets you see where you land as you drag,
        # rather than only after letting go.
        if self._kind == "video" and self.media_player is not None:
            self.media_player.setPosition(value)
            # setPosition()'s actual seek can complete a moment after
            # this call returns (positionChanged lags), so the time
            # label is updated here directly from the requested value
            # rather than waiting for that signal -- otherwise the
            # displayed timestamp would visibly lag behind the handle
            # while dragging.
            self._scrub_slider.set_time_text(f"{_format_ms(value)} / {_format_ms(self.media_player.duration())}")
        elif self._kind == "gif" and self._movie is not None:
            self._movie.jumpToFrame(value)

    def _on_scrub_released(self):
        self._scrubbing = False
        if self._was_playing_before_scrub:
            if self._kind == "video" and self.media_player is not None:
                self.media_player.play()
            elif self._kind == "gif" and self._movie is not None:
                self._movie.setPaused(False)
        self._was_playing_before_scrub = False

    # ---------------------------------------------------- loop in/out

    def _current_scrub_value(self) -> int | None:
        """Current playback position in whatever unit the scrub
        slider uses for the loaded item -- ms for video, frame index
        for a multi-frame gif. None if there's nothing scrubbable
        loaded (image, single-frame gif, or video support missing)."""
        if self._kind == "video" and self.media_player is not None:
            return self.media_player.position()
        if self._kind == "gif" and self._movie is not None and self._gif_frame_count > 1:
            return self._movie.currentFrameNumber()
        return None

    def _update_loop_active(self):
        # Only "active" (i.e. actually enforced during playback) once
        # both ends are set and form a non-empty region -- a single
        # point, or two equal points, is just a marker with nothing to
        # loop between yet.
        self._loop_active = (
            self._loop_in is not None
            and self._loop_out is not None
            and self._loop_out > self._loop_in
        )

    def _set_loop_point(self, *, is_in: bool):
        value = self._current_scrub_value()
        if value is None:
            return
        if is_in:
            self._loop_in = value
        else:
            self._loop_out = value
        # I/O can be pressed in either order -- if the point just set
        # lands on the wrong side of the other one, swap rather than
        # silently ignoring it or leaving in > out.
        if self._loop_in is not None and self._loop_out is not None and self._loop_in > self._loop_out:
            self._loop_in, self._loop_out = self._loop_out, self._loop_in
        self._update_loop_active()
        self._scrub_slider.set_loop_markers(self._loop_in, self._loop_out)

    def _toggle_play_pause(self):
        """Space -- toggles playback for video/gif. Independent of the
        scrub bar's own pause-while-dragging (_on_scrub_pressed/
        _released): that remembers/restores whatever state playback
        was already in, whereas this is the user's actual play/pause
        intent, so it doesn't touch _was_playing_before_scrub."""
        if self._kind == "video" and self.media_player is not None:
            if self.media_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                self.media_player.pause()
            else:
                self.media_player.play()
        elif self._kind == "gif" and self._movie is not None:
            self._movie.setPaused(self._movie.state() == QMovie.MovieState.Running)

    def _clear_loop(self):
        if self._loop_in is None and self._loop_out is None:
            return
        self._loop_in = None
        self._loop_out = None
        self._loop_active = False
        self._scrub_slider.set_loop_markers(None, None)

    def _on_video_frame(self, frame):
        """Each decoded frame arrives here as a plain QVideoFrame (no
        native window involved) and gets converted straight to a
        QPixmap on the same label used for images/GIFs -- see the
        QVideoSink comment in __init__ for why."""
        if not frame.isValid():
            return
        image = frame.toImage()
        if image.isNull():
            return
        self._maybe_capture_filmstrip_frame(image)
        if self._screen_size is not None and image.size() != self._video_native_size:
            self._video_native_size = image.size()
            self._native_size = image.size()
            self._rescale_to_zoom(center_on_screen=True)
        pm = QPixmap.fromImage(image).scaled(
            self.label.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation
        )
        self._display_pixmap(pm)

    def _display_pixmap(self, pm: QPixmap):
        """Central point every displayed frame (image/gif/video) passes
        through, so the Shift+X mirror toggle applies uniformly to all
        three without each show_*/frame handler needing its own
        mirror-aware branch."""
        self._last_content_pixmap = pm
        self.label.setPixmap(self._mirrored_pixmap(pm))
        self.label.setText("")

    def _mirrored_pixmap(self, pm: QPixmap) -> QPixmap:
        if not self._mirrored or pm.isNull():
            return pm
        flipped = pm.transformed(QTransform().scale(-1, 1))
        # Small corner badge so it's obvious this is a temporary, view-
        # only flip and not the actual file -- easy to forget mid-
        # session otherwise.
        canvas = QPixmap(flipped)
        painter = QPainter(canvas)
        painter.fillRect(0, 0, 128, 22, QColor(0, 0, 0, 175))
        painter.setPen(QColor("#eeeeee"))
        painter.drawText(8, 15, "⇄ Mirrored (Shift+X)")
        painter.end()
        return canvas

    def _toggle_mirror(self):
        self._mirrored = not self._mirrored
        if self._last_content_pixmap is not None:
            self.label.setPixmap(self._mirrored_pixmap(self._last_content_pixmap))

    def _toggle_mute(self):
        self._muted = not self._muted
        self.audio_output.setMuted(self._muted)
        self._scrub_slider.set_muted(self._muted)

    def _present(self, size: QSize, screen_size):
        # setFixedSize (not just resize()) so the window can never be
        # left at a stale size from whatever was shown before -- Qt
        # clamps geometry to a fixed size immediately and
        # unconditionally, whereas a plain resize() on a popup that's
        # already visible (e.g. browsing between items with arrow keys,
        # where this fires repeatedly on the same window without ever
        # closing/reopening it) can lag a frame behind on some
        # platforms/compositors.
        #
        # `size` is the media content's own size; the scrub bar (when
        # visible) is added on top here rather than by every caller,
        # so _show_image/_show_gif/_show_video/_on_video_frame don't
        # each need to know or care whether a bar is showing beneath
        # their content.
        self._apply_size(size, screen_size, center_on_screen=True)
        self.show()
        self.raise_()
        self.activateWindow()

    def _apply_size(self, content_size: QSize, screen_size, *, center_on_screen: bool):
        total_height = content_size.height()
        if self._controls_bar.isVisible():
            total_height += _CONTROLS_BAR_HEIGHT
        if center_on_screen:
            # First look at a given item (or a first-detected video
            # frame size replacing the placeholder) -- always centers
            # on screen, same as before dragging/zoom existed.
            self.setFixedSize(content_size.width(), total_height)
            self.move(
                (screen_size.width() - content_size.width()) // 2,
                (screen_size.height() - total_height) // 2,
            )
        else:
            # A wheel-zoom resize on an item the user may already have
            # dragged elsewhere -- keep it anchored at its current
            # center instead of snapping back to the middle of the
            # screen.
            old_center = self.frameGeometry().center()
            self.setFixedSize(content_size.width(), total_height)
            new_geo = self.frameGeometry()
            new_geo.moveCenter(old_center)
            self.move(new_geo.topLeft())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._position_pin_button()
        if self._speed_hud.isVisible():
            self._show_speed_hud(self._playback_rate)

    def _rescale_to_zoom(self, *, center_on_screen: bool = False):
        """Recomputes the displayed content at the current `_zoom`
        (relative to `_native_size`'s normal fit-to-screen size) and
        resizes the popup to match. Used both for the initial show of
        each item (`center_on_screen=True`, `_zoom` freshly reset to
        1.0 in show_media) and for every wheel-zoom step afterward."""
        if self._native_size is None or self._screen_size is None:
            return
        base = _fit_size(self._native_size, self._screen_size)
        target = QSize(
            max(1, round(base.width() * self._zoom)),
            max(1, round(base.height() * self._zoom)),
        )
        if self._kind == "image" and self._orig_pixmap is not None:
            scaled = self._orig_pixmap.scaled(
                target, Qt.KeepAspectRatio, Qt.SmoothTransformation
            )
            self._display_pixmap(scaled)
        elif self._kind == "gif" and self._movie is not None:
            # QMovie.setScaledSize() doesn't rescale frames it has
            # already cached (CacheAll), so frames came out at native
            # size inside a screen-fit window. Scale per frame
            # ourselves instead, same as the static-image path.
            self._gif_target = target
            self._display_pixmap(self._gif_frame_pixmap())
        # Video needs nothing extra here -- _on_video_frame already
        # rescales each incoming frame to self.label.size(), which
        # _apply_size below is about to change.
        self._apply_size(target, self._screen_size, center_on_screen=center_on_screen)
        self.show()
        self.raise_()
        self.activateWindow()

    def wheelEvent(self, event: QWheelEvent):
        delta = event.angleDelta().y()
        if delta == 0 or self._native_size is None:
            super().wheelEvent(event)
            return
        self._zoom_by_factor(_ZOOM_STEP if delta > 0 else 1 / _ZOOM_STEP)
        event.accept()

    def _zoom_by_factor(self, factor: float):
        """Shared by wheelEvent (mouse-wheel zoom) and keyPressEvent
        (+/- keyboard zoom, see mainwindow_ui.py's plain +/- shortcuts
        which this popup takes priority over while it has focus) --
        both just pick a multiplicative step and land here."""
        if self._native_size is None:
            return
        self._zoom = max(_MIN_ZOOM, min(_MAX_ZOOM, self._zoom * factor))
        self._rescale_to_zoom(center_on_screen=False)

    # ------------------------------------------------------- lifecycle

    def _stop_playback(self):
        self._stop_filmstrip_grabber()
        if self._movie is not None:
            self._movie.stop()
            self._movie = None
        if self.media_player is not None:
            self.media_player.stop()
            # stop() alone halts playback but does not release the file
            # handle -- on Windows, QMediaPlayer's backend (Media
            # Foundation) keeps the previously-loaded source's file
            # open/locked until a *new* source is set or the player
            # itself is destroyed. Explicitly clearing the source here
            # releases that OS-level lock immediately, so a video
            # previewed once doesn't stay locked (and un-deletable, see
            # db_media.py's delete_selected_assets) for the rest of the
            # app session.
            self.media_player.setSource(QUrl())

    def closeEvent(self, event):
        super().closeEvent(event)
        if self.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose):
            # A pinned/detached popup (see _PinnableMixin +
            # MainWindow._on_preview_pinned) is a plain closable Tool
            # window with no OS-level popup grab to race against, and
            # WA_DeleteOnClose means the underlying C++ object gets
            # torn down very shortly after this returns -- deferring
            # via QTimer.singleShot below would risk that timer firing
            # after the object's already gone. Stop immediately here
            # instead; nothing else needs the deferral in this case.
            self._stop_playback()
            return
        # Deferred rather than stopped inline here: this runs inside the
        # same call stack as the Esc/Enter key event that closes the
        # popup, and a Qt.Popup releases an OS-level mouse/keyboard
        # grab as it closes. Touching the media player synchronously in
        # that same stack risks a race with that grab release; letting
        # the close finish first and stopping on the next event-loop
        # tick avoids it.
        QTimer.singleShot(0, self._stop_playback)

    def hideEvent(self, event):
        # Qt.Popup windows can be dismissed by a click outside them
        # without necessarily routing through close()/closeEvent --
        # this is the reliable place to make sure audio/video playback
        # (or GIF animation) never keeps running once the popup is
        # gone from view. Same deferral reasoning as closeEvent above.
        super().hideEvent(event)
        if getattr(self, "_changing_pin_flags", False):
            # This hide is just the implicit one setWindowFlags()
            # triggers while pinning/unpinning -- see set_pinned --
            # not an actual dismissal, so leave playback running.
            return
        if self.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose):
            # See closeEvent -- a detached/pinned popup being closed
            # hides before it's deleted, so this would otherwise race
            # deleteLater() the same way a deferred stop would.
            self._stop_playback()
            return
        QTimer.singleShot(0, self._stop_playback)

    def event(self, e):
        # Alt+F4 would otherwise be left to the OS (nothing to close for a
        # frameless popup) or hit the main window; claim it for this popup.
        if e.type() == QEvent.ShortcutOverride and _is_alt_f4(e):
            e.accept()
            return True
        return super().event(e)

    def keyPressEvent(self, event: QKeyEvent):
        if _is_alt_f4(event):
            event.accept()
            self.close()
        elif event.key() in (Qt.Key_Escape, Qt.Key_Return, Qt.Key_Enter):
            # Enter/Return closes the popup the same way it opens it
            # (see mainwindow_ui.py's _build_shortcuts). Space used to
            # do this too, but that's freed up now -- see the
            # Qt.Key_Space branch below.
            self.close()
        elif event.key() == Qt.Key_Space and self._kind in ("video", "gif"):
            self._toggle_play_pause()
        elif event.key() == Qt.Key_X and event.modifiers() == Qt.ShiftModifier:
            self._toggle_mirror()
        elif event.key() == Qt.Key_M and self.media_player is not None:
            self._toggle_mute()
        elif event.key() == Qt.Key_P:
            self.toggle_pin()
        elif event.key() == Qt.Key_I and self._kind in ("video", "gif"):
            self._set_loop_point(is_in=True)
        elif event.key() == Qt.Key_O and self._kind in ("video", "gif"):
            self._set_loop_point(is_in=False)
        elif event.key() in (Qt.Key_L, Qt.Key_C) and self._kind in ("video", "gif"):
            # Clears the loop region -- not asked for explicitly, but
            # I/O with no way back to normal looping playback would be
            # a dead end once both points are set. C is the same
            # action under a more mnemonic ("Clear") key; kept both
            # since L already shipped.
            self._clear_loop()
        elif event.key() in (Qt.Key_Plus, Qt.Key_Equal) and not (event.modifiers() & Qt.ControlModifier):
            # Plain +/- (see mainwindow_ui.py's grid-level +/-
            # shortcuts) zoom the popup's own content instead of the
            # grid's thumbnail size while this popup has focus --
            # matches mouse-wheel zoom (wheelEvent above).
            self._zoom_by_factor(_ZOOM_STEP)
        elif event.key() == Qt.Key_Minus and not (event.modifiers() & Qt.ControlModifier):
            self._zoom_by_factor(1 / _ZOOM_STEP)
        elif self._kind == "video" and event.key() in (Qt.Key_Left, Qt.Key_Right):
            # While a movie is open, Left/Right scrub the timeline
            # instead of moving to the previous/next grid item (that's
            # still what they do for images/GIFs, and for video too
            # once Up/Down or Page keys are used -- see _NAV_KEYS
            # below) -- a quick way to jump around a long clip without
            # having to grab the scrub bar with the mouse.
            self._seek_by(1 if event.key() == Qt.Key_Right else -1)
        elif self._kind == "video" and event.key() in (Qt.Key_Up, Qt.Key_Down):
            # While a movie is open, Up/Down adjust playback speed
            # instead of moving to the previous/next grid item (same
            # carve-out Left/Right get above) -- momentary HUD via
            # _adjust_playback_rate shows the resulting speed.
            self._adjust_playback_rate(_PLAYBACK_RATE_STEP if event.key() == Qt.Key_Up else -_PLAYBACK_RATE_STEP)
        elif self._kind == "video" and event.key() in (Qt.Key_Home, Qt.Key_End):
            # While a movie is open, Home/End jump to the first/last
            # frame of the clip instead of moving to the first/last
            # grid item (same carve-out Left/Right/Up/Down get above).
            self._jump_to_edge(is_start=event.key() == Qt.Key_Home)
        elif event.key() in self._NAV_KEYS:
            self.navigation_key.emit(event.key())
        else:
            super().keyPressEvent(event)

    def _seek_by(self, direction: int):
        """Nudges video playback by `_SEEK_STEP_FRACTION` of the
        clip's own duration, in `direction` (+1 or -1), clamped to
        [0, duration]. Used by the Left/Right fast-forward/rewind keys
        above. Scaling the step to the clip's length (rather than a
        fixed number of ms) means a 10-second clip and a 10-minute one
        both reach their tail end in the same ~10 keypresses, instead
        of a fixed step being unusably coarse on short clips or
        unusably slow on long ones. positionChanged (already connected
        in __init__) takes care of reflecting the new spot on the
        scrub bar and time label, same as any other seek."""
        if self.media_player is None:
            return
        duration = self.media_player.duration()
        if duration <= 0:
            return
        step = max(1, round(duration * _SEEK_STEP_FRACTION))
        new_position = max(0, min(duration, self.media_player.position() + direction * step))
        self.media_player.setPosition(new_position)

    def _jump_to_edge(self, *, is_start: bool):
        """Seeks straight to the first or last frame of the clip.
        Used by the Home/End keys above. The last frame is approached
        as duration minus a hair (rather than duration itself) because
        seeking to the exact duration can land one frame past the end
        on some backends, which shows as a black/blank frame instead
        of the final one.

        Landing at/near the end also needs looping turned off for a
        moment: QMediaPlayer's infinite-loop restart (see __init__'s
        setLoops) fires off the player's EndOfMedia media-status, not
        off whether it's currently playing -- so seeking this close to
        the true end reaches EndOfMedia and auto-restarts from frame 0
        even while paused, which is exactly the "snaps back to the
        first frame" symptom. Dropping to a single loop for this seek
        avoids that; _restore_loops_after_edge_jump puts infinite
        looping back afterwards so normal playback still wraps."""
        if self.media_player is None:
            return
        duration = self.media_player.duration()
        if duration <= 0:
            return
        self.media_player.pause()
        if not is_start:
            self.media_player.setLoops(1)
        self.media_player.setPosition(0 if is_start else max(0, duration - 1))
        if not is_start:
            QTimer.singleShot(200, self._restore_loops_after_edge_jump)

    def _restore_loops_after_edge_jump(self):
        if self.media_player is not None:
            self.media_player.setLoops(QMediaPlayer.Loops.Infinite)

    def _adjust_playback_rate(self, delta: float):
        """Nudges movie playback speed by `delta` (+/- _PLAYBACK_RATE_STEP),
        clamped to [_MIN_PLAYBACK_RATE, _MAX_PLAYBACK_RATE], and flashes
        the resulting speed in a momentary HUD. Used by the Up/Down
        keys above."""
        if self.media_player is None:
            return
        # round() to kill float drift (e.g. 0.7999999999999999) so the
        # HUD and repeated presses always land on clean 0.1 steps.
        new_rate = round(
            max(_MIN_PLAYBACK_RATE, min(_MAX_PLAYBACK_RATE, self._playback_rate + delta)),
            1,
        )
        self._playback_rate = new_rate
        self.media_player.setPlaybackRate(new_rate)
        self._show_speed_hud(new_rate)

    def _show_speed_hud(self, rate: float):
        self._speed_hud.setText(f"{rate:.1f}x")
        self._speed_hud.adjustSize()
        label_size = self.label.size()
        hud_size = self._speed_hud.size()
        self._speed_hud.move(
            (label_size.width() - hud_size.width()) // 2,
            label_size.height() - hud_size.height() - 24,
        )
        self._speed_hud.show()
        self._speed_hud.raise_()
        self._speed_hud_timer.start(_SPEED_HUD_DURATION_MS)


class _ThumbnailGrabber(QObject):
    """Grabs a handful of representative frames spread across a video
    file's duration for _PreviewCell's filmstrip (see
    _PreviewCell._start_filmstrip_prefetch), using its own hidden,
    audio-less QMediaPlayer loaded against the same file rather than
    the actual playback cell's player -- seeking that around to grab
    thumbnails would visibly disrupt what's showing in the grid and
    fight MultiPreview's alignment/sync logic. This is disposable:
    created once duration is known, torn down once every requested
    bucket has either produced a frame or been given up on.

    Not every backend actually delivers a frame for every paused
    setPosition() seek (variable frame rate sources and unusual
    keyframe layouts are the least reliable) -- buckets this doesn't
    manage to fill in are simply left for _PreviewCell's normal
    opportunistic capture during real playback to catch later, so
    nothing here needs to be perfectly reliable to be useful."""

    # Emitted (bucket, pixmap) each time a requested bucket's frame
    # actually arrives.
    frame_ready = Signal(int, QPixmap)
    # Emitted once every bucket has either produced a frame or timed
    # out -- the owner tears this object down in response.
    finished = Signal()

    # How long to wait for a frame after a seek before giving up on
    # that bucket and moving to the next -- generous enough for a slow
    # disk/decoder, short enough that one uncooperative file doesn't
    # stall the whole prefetch for seconds.
    _SEEK_TIMEOUT_MS = 800

    def __init__(self, file_path: str, duration_ms: int, buckets: list[int], parent=None):
        super().__init__(parent)
        self._duration_ms = duration_ms
        self._buckets = buckets
        self._index = 0
        self._current_bucket: int | None = None
        self._started = False
        self._player = QMediaPlayer(self)
        # No QAudioOutput at all -- this player only ever needs to
        # decode, never be heard.
        self._sink = QVideoSink(self)
        self._player.setVideoSink(self._sink)
        self._sink.videoFrameChanged.connect(self._on_frame)
        self._player.mediaStatusChanged.connect(self._on_status)
        self._timeout_timer = QTimer(self)
        self._timeout_timer.setSingleShot(True)
        self._timeout_timer.timeout.connect(self._on_seek_timeout)
        self._player.setSource(QUrl.fromLocalFile(file_path))

    def start(self):
        # Priming step: some backends only actually decode frames
        # while (or just after) playing, and ignore setPosition() on a
        # player that's never been started -- play immediately paused
        # again gets the pipeline into a state where explicit seeks
        # reliably deliver a frame.
        self._player.play()
        self._player.pause()

    def _on_status(self, status):
        if not self._started and status in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
        ):
            self._started = True
            self._seek_next()

    def _seek_next(self):
        if self._index >= len(self._buckets):
            self.finished.emit()
            return
        bucket = self._buckets[self._index]
        target = max(0, min(self._duration_ms - 1, int((bucket + 0.5) / _FILMSTRIP_FRAME_COUNT * self._duration_ms)))
        self._current_bucket = bucket
        self._player.setPosition(target)
        self._timeout_timer.start(self._SEEK_TIMEOUT_MS)

    def _on_frame(self, frame):
        if self._current_bucket is None or not frame.isValid():
            return
        image = frame.toImage()
        if image.isNull():
            return
        self._timeout_timer.stop()
        bucket = self._current_bucket
        self._current_bucket = None
        self.frame_ready.emit(bucket, QPixmap.fromImage(image))
        self._index += 1
        self._seek_next()

    def _on_seek_timeout(self):
        # This bucket's seek never produced a frame -- give up on it
        # and move on rather than stalling the rest of the prefetch;
        # _PreviewCell's opportunistic capture may still fill it in
        # later during real playback.
        self._current_bucket = None
        self._index += 1
        self._seek_next()

    def stop(self):
        self._timeout_timer.stop()
        self._current_bucket = None
        self._player.mediaStatusChanged.disconnect(self._on_status)
        self._sink.videoFrameChanged.disconnect(self._on_frame)
        self._player.stop()
        self._player.setSource(QUrl())


class _PreviewCell(QWidget):
    """One item's playback surface inside MultiPreview -- a stripped-
    down cousin of QuickPreview with no popup chrome, no scrub bar of
    its own, and no keyboard handling of its own. MultiPreview owns a
    single shared scrub bar and drives every cell's seek_fraction()/
    pause()/resume() together instead (see MultiPreview's docstring
    for why fraction-based). Autoplays on show_media() the same as
    QuickPreview, audio included -- multi-item comparison
    intentionally doesn't mute anything (every video plays with sound
    at once)."""

    # Emitted (self) whenever this cell's video duration becomes known
    # -- durationChanged's own int arg is dropped in favor of just
    # querying duration_ms(), so MultiPreview always reads the current
    # value rather than whatever value happened to be current when the
    # signal fired.
    duration_changed = Signal(object)
    # Emitted (self) the first time a decoded video frame arrives --
    # i.e. exactly when thumbnail() below stops returning None. Lets
    # MultiPreview repaint the alignment strip as soon as each clip's
    # thumbnail is actually ready, rather than only on the next
    # unrelated duration-changed/drag repaint.
    thumbnail_ready = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.label = QLabel()
        self.label.setAlignment(Qt.AlignCenter)
        self.label.setStyleSheet("background-color: #101010; color: #999;")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.label)

        self._kind: str | None = None
        self._movie: QMovie | None = None
        self._cell_size: QSize | None = None
        # Full-resolution source, kept only for images, so
        # MultiPreview's wheel-zoom rescale() can scale from full
        # quality instead of upscaling an already-shrunk copy.
        self._orig_pixmap: QPixmap | None = None
        # F-key mirror toggle (MultiPreview._toggle_mirror applies it
        # to every cell at once) -- same display-only horizontal flip
        # as QuickPreview._mirrored, just without that popup's corner
        # badge (there's no room for one at cell size). _last_pixmap is
        # the last unmirrored, already-scaled frame actually shown, so
        # toggling mirror mid-playback redraws instantly instead of
        # waiting for the next frame/frameChanged tick.
        self._mirrored = False
        self._last_pixmap: QPixmap | None = None
        # Snapshots spread across this clip's own duration -- index i
        # is roughly the frame at i/_FILMSTRIP_FRAME_COUNT of the way
        # through, kept forever once captured (unlike _last_pixmap,
        # which keeps updating). Filled in two ways: immediately after
        # the duration is known, a background _ThumbnailGrabber loads
        # its own hidden copy of the source and seeks through every
        # bucket up front (see _start_filmstrip_prefetch) so the
        # filmstrip shows something without waiting on playback; any
        # buckets it can't get (backend doesn't support paused seeks,
        # grabber torn down early, etc.) still fill in opportunistically
        # as real playback passes through them (see _on_video_frame).
        # Used as MultiPreview's _AlignmentStrip's filmstrip thumbnail
        # for this clip's block.
        self._filmstrip: list[QPixmap | None] = [None] * _FILMSTRIP_FRAME_COUNT
        self._file_path: str | None = None
        self._thumbnail_grabber: "_ThumbnailGrabber | None" = None
        # Gif-only timing: QMovie exposes no total duration, only a
        # per-frame delay once positioned there, so this cell's own
        # ms-based duration and a per-frame start-time table are built
        # by walking every frame once up front (see _build_gif_timing)
        # -- letting a gif join the group's shared ms timeline
        # (offset_ms/sync_to_group) on equal footing with video instead
        # of being limited to a fraction-of-its-own-length fallback.
        self._gif_duration_ms = 0
        self._gif_frame_starts: list[int] = []
        # Manual alignment offset (ms, video only), set by dragging
        # this cell's lane in MultiPreview's _AlignmentStrip -- 0
        # means "starts at the group's frame 0" (the old, only,
        # behavior). Applied in sync_to_group() below: while the
        # group's shared position is inside [offset, offset+duration)
        # this clip plays normally; outside that window it's frozen
        # on the near edge frame instead of showing content that
        # doesn't belong there -- see sync_to_group's docstring.
        self._offset_ms = 0

        if _VIDEO_SUPPORT:
            self.media_player = QMediaPlayer(self)
            self.media_player.setLoops(QMediaPlayer.Loops.Infinite)
            self.audio_output = QAudioOutput(self)
            self.media_player.setAudioOutput(self.audio_output)
            self.video_sink = QVideoSink(self)
            self.media_player.setVideoSink(self.video_sink)
            self.video_sink.videoFrameChanged.connect(self._on_video_frame)
            self.media_player.durationChanged.connect(self._on_duration_known)
        else:
            self.media_player = None
            self.video_sink = None

    def show_media(self, file_path: str, kind: str, cell_size: QSize):
        self.stop()
        self._kind = kind
        self._cell_size = cell_size
        self._file_path = file_path
        self._orig_pixmap = None
        self.setFixedSize(cell_size)
        if kind == "video":
            self._show_video(file_path)
        elif kind == "gif":
            self._show_gif(file_path)
        else:
            self._show_image(file_path)

    def _show_image(self, file_path: str):
        pm = QPixmap(file_path)
        if pm.isNull():
            self.label.setPixmap(QPixmap())
            self.label.setText("Couldn't load this image.")
            return
        self._orig_pixmap = pm
        self._display_pixmap(
            pm.scaled(self._cell_size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        )

    def _show_gif(self, file_path: str):
        movie = QMovie(file_path)
        if not movie.isValid():
            self.label.setPixmap(QPixmap())
            self.label.setText("Couldn't load this GIF.")
            return
        movie.setCacheMode(QMovie.CacheAll)
        movie.jumpToFrame(0)
        movie.setScaledSize(_fit_size(movie.currentImage().size(), self._cell_size))
        self._movie = movie
        self._build_gif_timing(movie)
        movie.frameChanged.connect(self._on_gif_frame)
        movie.start()
        # Immediately paused: unlike QuickPreview's own gif handling,
        # this cell's frames are driven entirely by the group's shared
        # clock (see MultiPreview._sync_cells_to_playhead/
        # follow_playhead) via explicit jumpToFrame calls (which still
        # update the display through frameChanged, connected above),
        # rather than by QMovie's own free-running per-frame timer --
        # letting that timer run at the same time would be a second,
        # independent clock disagreeing with the group's about which
        # frame is "now", which is exactly what caused scrubbing to
        # feel unresponsive and playback to appear to stall.
        movie.setPaused(True)
        self.duration_changed.emit(self)

    def _show_video(self, file_path: str):
        if self.media_player is None:
            self.label.setText("Video preview isn't available.")
            return
        self.label.setPixmap(QPixmap())
        self.label.setText("Loading…")
        self.media_player.setSource(QUrl.fromLocalFile(file_path))
        self.media_player.play()

    def _on_gif_frame(self, _frame_number):
        if self._movie is not None:
            self._display_pixmap(self._movie.currentPixmap())

    def _build_gif_timing(self, movie: QMovie):
        """Walks every frame once to build this gif's total duration
        (ms) and a per-frame start-time table (see __init__), plus a
        filmstrip sampled the same way QuickPreview._build_gif_filmstrip
        does for the single-item popup -- cheap for the small,
        already-decoded gifs this preview deals with, and done up
        front rather than needing a background grabber the way
        video's does. Leaves the movie parked back on frame 0
        afterward, before frameChanged is connected/it actually
        starts playing."""
        frame_count = movie.frameCount()
        starts = [0] * frame_count
        total = 0
        for i in range(frame_count):
            movie.jumpToFrame(i)
            starts[i] = total
            total += max(1, movie.nextFrameDelay())
        self._gif_frame_starts = starts
        self._gif_duration_ms = total

        bucket_count = min(_FILMSTRIP_FRAME_COUNT, frame_count) if frame_count else 0
        self._filmstrip = [None] * bucket_count
        for bucket in range(bucket_count):
            frame_index = min(frame_count - 1, int((bucket + 0.5) / bucket_count * frame_count))
            movie.jumpToFrame(frame_index)
            self._filmstrip[bucket] = movie.currentPixmap()
        movie.jumpToFrame(0)
        self.thumbnail_ready.emit(self)

    def _frame_for_ms(self, ms: int) -> int:
        """The gif frame whose own start is the closest one at-or-
        before `ms`, via the table _build_gif_timing built -- used by
        seek_absolute_ms/sync_to_group to map a group-timeline ms
        position onto this clip's own frames."""
        starts = self._gif_frame_starts
        if not starts:
            return 0
        frame = bisect.bisect_right(starts, ms) - 1
        return max(0, min(len(starts) - 1, frame))

    def _on_video_frame(self, frame):
        if not frame.isValid():
            return
        image = frame.toImage()
        if image.isNull():
            return
        self._maybe_capture_filmstrip_frame(image)
        pm = QPixmap.fromImage(image).scaled(
            self._cell_size, Qt.KeepAspectRatio, Qt.SmoothTransformation
        )
        self._display_pixmap(pm)

    def _maybe_capture_filmstrip_frame(self, image):
        """Fills in whichever _filmstrip bucket the player's current
        position falls into, if that bucket hasn't been captured yet
        this session -- see _filmstrip's docstring in __init__. Bucket
        0 (first frame) is usually known almost immediately; the rest
        fill in gradually as real playback (including the continuous
        per-tick following in MultiPreview._sync_cells_to_playhead)
        happens to pass through them."""
        duration = self.duration_ms()
        if duration <= 0:
            return
        position = self.media_player.position()
        bucket = min(
            _FILMSTRIP_FRAME_COUNT - 1,
            int(position / duration * _FILMSTRIP_FRAME_COUNT),
        )
        if self._filmstrip[bucket] is not None:
            return
        # Kept at full resolution (not the cell-size-scaled copy
        # _display_pixmap stores) since the alignment strip's lane
        # blocks are a different, unrelated size -- see
        # filmstrip_frames()/_AlignmentStrip.paintEvent.
        self._filmstrip[bucket] = QPixmap.fromImage(image)
        self.thumbnail_ready.emit(self)

    def filmstrip_frames(self) -> list:
        """This clip's captured snapshots, one slot per bucket of its
        own duration (see _filmstrip's docstring in __init__) -- for
        MultiPreview's _AlignmentStrip to tile across this clip's
        block as a rough filmstrip of what the section contains. A
        slot is None until either the upfront prefetch or actual
        playback has produced a frame for that part of the clip."""
        return self._filmstrip

    def _on_duration_known(self, _duration_ms):
        self.duration_changed.emit(self)
        self._start_filmstrip_prefetch()

    def _start_filmstrip_prefetch(self):
        """Kicks off a background _ThumbnailGrabber to fill in
        whichever _filmstrip buckets aren't captured yet, as soon as
        this clip's duration is known -- so the alignment strip shows
        a representative filmstrip right away instead of only the
        first frame, without waiting on (or disturbing) this cell's
        own actual playback. A no-op if one's already running or every
        bucket is already filled."""
        if self._kind != "video" or self._file_path is None or self._thumbnail_grabber is not None:
            return
        duration = self.duration_ms()
        if duration <= 0:
            return
        missing = [i for i in range(_FILMSTRIP_FRAME_COUNT) if self._filmstrip[i] is None]
        if not missing:
            return
        self._thumbnail_grabber = _ThumbnailGrabber(self._file_path, duration, missing, self)
        self._thumbnail_grabber.frame_ready.connect(self._on_prefetched_frame)
        self._thumbnail_grabber.finished.connect(self._on_prefetch_finished)
        self._thumbnail_grabber.start()

    def _on_prefetched_frame(self, bucket: int, pixmap: QPixmap):
        if self._filmstrip[bucket] is None:
            self._filmstrip[bucket] = pixmap
            self.thumbnail_ready.emit(self)

    def _on_prefetch_finished(self):
        if self._thumbnail_grabber is not None:
            self._thumbnail_grabber.deleteLater()
            self._thumbnail_grabber = None

    def _display_pixmap(self, pm: QPixmap):
        """Central point every displayed frame (image/gif/video) passes
        through, so the mirror toggle applies uniformly to all three --
        see QuickPreview._display_pixmap, same idea here."""
        self._last_pixmap = pm
        self.label.setPixmap(self._mirrored_pixmap(pm))
        self.label.setText("")

    def _mirrored_pixmap(self, pm: QPixmap) -> QPixmap:
        if not self._mirrored or pm.isNull():
            return pm
        flipped = pm.transformed(QTransform().scale(-1, 1))
        # Small corner badge, same reasoning as QuickPreview's own
        # mirror badge -- easy to forget a per-cell flip is display-
        # only otherwise, especially once several cells in the same
        # grid disagree with each other. Sized down from QuickPreview's
        # version since cells are usually much smaller than a
        # single-item popup.
        canvas = QPixmap(flipped)
        painter = QPainter(canvas)
        painter.fillRect(0, 0, 96, 16, QColor(0, 0, 0, 175))
        painter.setPen(QColor("#eeeeee"))
        font = painter.font()
        font.setPointSize(8)
        painter.setFont(font)
        painter.drawText(6, 12, "⇄ Mirrored")
        painter.end()
        return canvas

    def set_mirrored(self, mirrored: bool):
        if mirrored == self._mirrored:
            return
        self._mirrored = mirrored
        if self._last_pixmap is not None:
            self.label.setPixmap(self._mirrored_pixmap(self._last_pixmap))

    def toggle_mirrored(self):
        """Per-cell equivalent of MultiPreview._toggle_mirror -- flips
        just this cell instead of every cell in the grid, so an
        individual movie in a multi-item comparison can be mirrored
        on its own. Called by MultiPreview.keyPressEvent's F handler
        on whichever cell the mouse is currently over -- see
        MultiPreview._cell_under_cursor."""
        self.set_mirrored(not self._mirrored)

    def is_mirrored(self) -> bool:
        return self._mirrored

    def rescale(self, cell_size: QSize):
        """MultiPreview's wheel-zoom hook -- resizes this cell in
        place without reloading/restarting its source, unlike calling
        show_media() again would (which would restart video playback
        and re-decode the GIF from frame 0 on every wheel notch)."""
        self._cell_size = cell_size
        self.setFixedSize(cell_size)
        if self._kind == "image" and self._orig_pixmap is not None:
            self._display_pixmap(
                self._orig_pixmap.scaled(cell_size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            )
        elif self._kind == "gif" and self._movie is not None:
            self._movie.setScaledSize(
                _fit_size(self._movie.currentImage().size(), cell_size)
            )
        # Video needs nothing extra -- _on_video_frame already scales
        # each incoming frame to self._cell_size, just updated above.

    # ------------------------------------------ shared scrub control

    def duration_ms(self) -> int:
        """This cell's duration in ms -- video's own via QMediaPlayer,
        or a gif's own computed total (see _build_gif_timing); 0 for
        images, unsupported video, or a video whose duration isn't
        known yet. Queried directly from QMediaPlayer for video rather
        than cached from duration_changed's payload, so it's always
        current -- see duration_changed's docstring."""
        if self._kind == "video" and self.media_player is not None:
            return self.media_player.duration()
        if self._kind == "gif":
            return self._gif_duration_ms
        return 0

    def seek_absolute_ms(self, ms: int):
        """Seeks this cell directly to `ms` on its own timeline --
        video's own QMediaPlayer.setPosition, or the nearest gif frame
        (see _frame_for_ms). The generic counterpart sync_to_group
        uses once it's already mapped a group-timeline position into
        this clip's own [0, duration) range."""
        ms = max(0, int(ms))
        if self._kind == "video" and self.media_player is not None:
            self.media_player.setPosition(ms)
        elif self._kind == "gif" and self._movie is not None:
            self._movie.jumpToFrame(self._frame_for_ms(ms))

    def follow_playhead(self, effective_ms: int):
        """Per-tick nudge while this cell is already inside its own
        aligned window and playing -- called from
        MultiPreview._sync_cells_to_playhead every tick, `effective_ms`
        being `group_ms - offset_ms` (this clip's own position, same
        as sync_to_group computes).

        Video is left to free-run on its own decoder and only
        corrected here if it's actually drifted more than
        _DRIFT_TOLERANCE_MS -- reseeking every single tick regardless
        would fight the decoder and stutter it for no benefit, since
        its own clock is already accurate.

        Gif has no free-running clock of its own worth trusting the
        same way (see _show_gif's docstring -- its own timer is kept
        permanently paused specifically so it doesn't have one), so
        it's driven frame-by-frame directly from the group's clock on
        every tick instead, unconditionally."""
        if self._kind == "gif":
            self.seek_absolute_ms(effective_ms)
            return
        if self._kind == "video" and self.media_player is not None:
            actual = self.media_player.position()
            if abs(actual - effective_ms) > _DRIFT_TOLERANCE_MS:
                self.media_player.setPosition(int(effective_ms))

    def offset_ms(self) -> int:
        """This cell's manual alignment offset, in ms on the group's
        shared timeline -- see the offset docstring in __init__."""
        return self._offset_ms

    def set_offset_ms(self, offset_ms: int):
        """Sets the alignment offset used by sync_to_group below.
        below. Clamped to non-negative -- offsets only ever delay a
        clip relative to the group's frame 0, never advance it ahead
        of it, so dragging right is the one direction that matters
        (_AlignmentStrip enforces the same clamp on its own upper
        bound; this is just the floor)."""
        self._offset_ms = max(0, int(offset_ms))

    def sync_to_group(self, group_ms: int, *, resume_if_in_range: bool = True) -> bool:
        """Positions this cell to reflect `group_ms` on the group's
        shared timeline. If `group_ms` falls inside this clip's own
        [offset, offset + duration) window, seeks to the matching
        point in the clip and (if `resume_if_in_range`) makes sure
        it's playing. If `group_ms` falls *outside* that window --
        before this clip has started, or after it's already finished,
        relative to a longer clip still going -- freezes it on the
        nearest edge frame instead of wrapping/looping, since there's
        nothing this clip actually has to show there. This is the one
        place every seek in MultiPreview (manual scrub, arrow-key
        nudge, Home/End, loop wrap, dragging an alignment lane, and
        the continuous per-tick follow in _sync_cells_to_playhead)
        ultimately goes through, so "shorter clips don't play outside
        their own aligned span" holds everywhere consistently.

        Returns True if the position landed inside this clip's own
        window (so it's showing real, playable content), False if
        it's sitting frozen at an edge -- callers use this to decide
        whether the cell should be treated as "playing" going forward
        (see MultiPreview._cell_in_range).
        """
        duration = self.duration_ms()
        if duration <= 0:
            return False
        effective = group_ms - self._offset_ms
        if effective < 0:
            self.pause()
            self.seek_absolute_ms(0)
            return False
        if effective >= duration:
            self.pause()
            if self._kind == "video":
                # Same infinite-loop race as QuickPreview._jump_to_edge:
                # landing exactly on the last frame while looping
                # forever can otherwise get immediately reset back to
                # 0 by the backend before it's actually visible. Gif
                # has no such race -- setPaused(True) above already
                # stops it dead on whatever frame jumpToFrame lands on.
                self.media_player.setLoops(1)
                QTimer.singleShot(200, self._restore_infinite_loop)
            self.seek_absolute_ms(max(0, duration - 1))
            return False
        self.seek_absolute_ms(effective)
        if resume_if_in_range:
            self.resume()
        return True

    def seek_fraction(self, fraction: float):
        """Jumps to `fraction` (0.0-1.0) of this item's own length --
        a no-op for images/unsupported video and for GIFs with only
        one frame. See MultiPreview for why fraction rather than an
        absolute time/frame."""
        fraction = max(0.0, min(1.0, fraction))
        if self._kind == "video" and self.media_player is not None:
            duration = self.media_player.duration()
            if duration > 0:
                self.media_player.setPosition(int(fraction * duration))
        elif self._kind == "gif" and self._movie is not None:
            frame_count = self._movie.frameCount()
            if frame_count > 1:
                self._movie.jumpToFrame(int(fraction * (frame_count - 1)))

    def pause(self):
        if self._kind == "video" and self.media_player is not None:
            self.media_player.pause()
        elif self._kind == "gif" and self._movie is not None:
            self._movie.setPaused(True)

    def resume(self):
        if self._kind == "video" and self.media_player is not None:
            self.media_player.play()
        # Deliberately no gif branch: a gif's frames are driven
        # entirely by explicit jumpToFrame calls from the group's
        # shared clock (see _show_gif's docstring) -- there's no
        # internal timer of its own to resume, and calling
        # setPaused(False) here would restart exactly the free-running
        # timer that was turned off to prevent it fighting the group's
        # own per-tick driving.

    def set_muted(self, muted: bool):
        if self.audio_output is not None:
            self.audio_output.setMuted(muted)

    def set_playback_rate(self, rate: float):
        if self.media_player is not None:
            self.media_player.setPlaybackRate(rate)
        if self._movie is not None:
            # QMovie's speed is a percentage of normal (100 = 1x),
            # rather than QMediaPlayer's direct multiplier -- same
            # +/- key range and step as video, just rescaled.
            self._movie.setSpeed(max(1, round(rate * 100)))

    def _restore_infinite_loop(self):
        if self.media_player is not None:
            self.media_player.setLoops(QMediaPlayer.Loops.Infinite)

    def stop(self):
        if self._thumbnail_grabber is not None:
            self._thumbnail_grabber.stop()
            self._thumbnail_grabber.deleteLater()
            self._thumbnail_grabber = None
        if self._movie is not None:
            self._movie.stop()
            self._movie = None
        if self.media_player is not None:
            self.media_player.stop()
            # Same reasoning as QuickPreview._stop_playback: releases
            # the OS-level file lock QMediaPlayer's backend otherwise
            # keeps held on Windows until a new source is set.
            self.media_player.setSource(QUrl())


class _AlignmentStrip(QWidget):
    """Sits between the preview grid and the shared scrub bar in
    MultiPreview -- one thin horizontal lane per video cell, each
    drawn as a block spanning that clip's own [offset, offset +
    duration] range against the group's shared timeline. Dragging a
    lane left/right changes that cell's offset_ms, so clips that
    don't naturally line up at frame 0 (a gesture that happens a beat
    later in one take than another, say) can be manually re-synced by
    eye. Each block is tiled with a filmstrip of snapshots spread
    across that clip's own duration (see _PreviewCell.filmstrip_frames
    and _paint_filmstrip), each tinted with the lane's own color so
    it's still identifiable at a glance -- same idea as the clip
    thumbnails on any video editor's timeline. Nothing else changes:
    looping, I/O markers, arrow-key seeking, Home/End, and playback
    speed all keep working exactly as before, just measured against
    each clip's shifted window -- and a
    clip that's shorter than the group's overall span, or delayed
    past frame 0, now stays frozen on its own edge frame outside that
    window instead of wrapping/looping into view where it doesn't
    belong (see _PreviewCell.sync_to_group).

    Purely a positioning control, not a scrubber -- it never seeks by
    itself, it only edits offsets and lets MultiPreview reseek the
    affected cell to match afterward (see MultiPreview.
    _on_alignment_changed). Only shown when 2+ cells in the current
    selection are video (see MultiPreview.show_items) -- one clip, or
    a mix of one video and stills, has nothing to align it against.

    Every x pixel here is mapped from ms using this widget's own full
    width as the timeline's groove -- this strip *is* the shared scrub
    bar now (see class docstring above and MultiPreview.show_items):
    the current-position line, its triangular grab handle (in the
    reserved row above the lanes -- see _HANDLE_AREA_HEIGHT), and the
    loop in/out region are all drawn directly over the lanes rather
    than on a separate bar underneath. Grabbing a lane's own block
    still drags that clip's offset (unchanged); grabbing the handle
    row instead scrubs the shared playhead -- see mousePressEvent.
    """

    # Emitted (cell) continuously while a lane is being dragged, and
    # once more on release -- see MultiPreview._on_alignment_changed.
    offset_changed = Signal(object)
    # Playhead-scrub signals -- emitted while the handle row (not a
    # lane) is being dragged, same contract as _ScrubFilmstrip's
    # (and the old _ScrubSlider's) sliderPressed/sliderMoved/
    # sliderReleased, so MultiPreview's own _on_scrub_pressed/_moved/
    # _released work unchanged regardless of which of the two is
    # currently the active scrub control.
    sliderPressed = Signal()
    sliderMoved = Signal(int)
    sliderReleased = Signal()

    # Tall enough for the thumbnail in each lane's block (see
    # paintEvent) to actually read as a picture rather than a sliver.
    _LANE_HEIGHT = 36
    _LANE_SPACING = 3
    # Height (px) of the row reserved above the lanes for the
    # triangular scrub handle -- kept clear of thumbnails, same idea
    # as _ScrubFilmstrip._HANDLE_AREA_HEIGHT.
    _HANDLE_AREA_HEIGHT = _FILMSTRIP_HANDLE_HEIGHT
    _HANDLE_WIDTH = 12
    _HANDLE_HEIGHT = 9
    # How far a clip can be dragged past its natural (zero-offset)
    # position, as a multiple of the longest known clip's duration --
    # generous enough for real re-syncing without letting a lane end
    # up so far out it's no longer useful.
    _MAX_OFFSET_FACTOR = 3
    # Roughly 16:9 -- how wide each drawn filmstrip tile aims to be,
    # relative to the lane's own height, so a tile actually reads as a
    # small picture instead of a narrow vertical sliver. How many
    # tiles actually get rendered for a clip's block is derived from
    # this and the block's current width (see _paint_filmstrip), not
    # from _FILMSTRIP_FRAME_COUNT (the *capture* resolution): a block
    # can be far wider than the number of frames actually captured, in
    # which case neighboring tiles just reuse the nearest captured
    # frame rather than leaving a gap between real ones.
    _TILE_ASPECT_RATIO = 16 / 9
    _RENDER_TILE_PX = round((_LANE_HEIGHT - 2) * _TILE_ASPECT_RATIO)

    _LANE_COLORS = [
        QColor(90, 170, 230), QColor(230, 150, 60), QColor(120, 200, 120),
        QColor(210, 100, 190), QColor(220, 210, 80), QColor(140, 140, 220),
    ]

    def __init__(self, parent=None):
        super().__init__(parent)
        # Same reasoning as _ScrubFilmstrip: never steal keyboard focus
        # from MultiPreview's own arrow/I/O/space handling.
        self.setFocusPolicy(Qt.NoFocus)
        self.setStyleSheet("background-color: #161616;")
        self._cells: list = []
        self._drag_cell = None
        self._drag_start_x = 0
        self._drag_start_offset = 0
        # Frozen for the duration of a drag so the timeline's scale
        # doesn't shift under the cursor as the very offset being
        # dragged changes the total span it's derived from -- see
        # mousePressEvent/mouseMoveEvent.
        self._frozen_px_per_ms: float | None = None
        # cell -> (QSize used, already-scaled QPixmap) -- re-scaling a
        # full-resolution poster frame to a tiny lane block on every
        # single repaint (including every tick of a drag) is wasted
        # work once the block's pixel size stops changing. Keyed by
        # the size actually used so a resize/zoom naturally
        # invalidates stale entries instead of needing to be cleared
        # by hand.
        self._thumb_cache: dict = {}

        # Shared playhead state -- see the slider-like API below and
        # class docstring. Set by MultiPreview the same way it used to
        # drive the standalone scrub bar.
        self._minimum = 0
        self._maximum = 0
        self._value = 0
        self._loop_in: int | None = None
        self._loop_out: int | None = None
        # True while the handle row itself is being dragged, as
        # opposed to a lane (see _drag_cell) -- the two are mutually
        # exclusive per mousePressEvent.
        self._scrubbing = False

        self._time_label = QLabel(self)
        self._time_label.setStyleSheet(
            "color: #eee; background-color: rgba(0, 0, 0, 150);"
            "font-family: monospace; padding: 1px 6px; border-radius: 3px;"
        )
        self._mute_label = QLabel("\U0001F507 Muted (M)", self)
        self._mute_label.setStyleSheet(
            "color: #e08080; background-color: rgba(0, 0, 0, 150);"
            "font-family: monospace; padding: 1px 6px; border-radius: 3px;"
        )
        self._mute_label.hide()
        self._position_overlays()

    def set_cells(self, cells: list):
        """`cells` is every *video* cell in the current selection, in
        grid order -- non-video cells have nothing to align and are
        left out entirely (see MultiPreview.show_items)."""
        self._cells = list(cells)
        self._drag_cell = None
        self._frozen_px_per_ms = None
        self._thumb_cache = {}
        self.update()

    # ------------------------------------------------- slider-like API
    # Same surface as _ScrubFilmstrip -- see MultiPreview.show_items,
    # which points self._scrub_control at whichever of the two is
    # active for the current selection.

    def minimum(self) -> int:
        return self._minimum

    def maximum(self) -> int:
        return self._maximum

    def value(self) -> int:
        return self._value

    def setRange(self, minimum: int, maximum: int):
        self._minimum = minimum
        self._maximum = maximum
        self._value = max(minimum, min(self._value, maximum))
        self.update()

    def setValue(self, value: int):
        value = max(self._minimum, min(self._maximum, value))
        if value == self._value:
            return
        self._value = value
        self.update()

    def set_loop_markers(self, loop_in: int | None, loop_out: int | None):
        if (loop_in, loop_out) == (self._loop_in, self._loop_out):
            return
        self._loop_in = loop_in
        self._loop_out = loop_out
        self.update()

    def set_time_text(self, text: str):
        self._time_label.setText(text)
        self._time_label.adjustSize()
        self._position_overlays()

    def set_muted(self, muted: bool):
        self._mute_label.setVisible(muted)
        self._position_overlays()

    def _position_overlays(self):
        # Side by side, same reasoning as _ScrubFilmstrip's own
        # _position_overlays.
        margin = 4
        spacing = 6
        top = margin
        self._mute_label.resize(self._mute_label.sizeHint())
        time_x = max(margin, self.width() - self._time_label.width() - margin)
        self._time_label.move(time_x, top)
        mute_x = max(margin, time_x - self._mute_label.width() - spacing)
        self._mute_label.move(mute_x, top)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._position_overlays()

    @classmethod
    def height_for(cls, video_cell_count: int) -> int:
        """Total height this strip needs for `video_cell_count`
        lanes plus its own handle row, or 0 (meaning "don't show it")
        for fewer than 2 -- used by MultiPreview.show_items to size
        the popup before any cell even exists yet."""
        if video_cell_count < 2:
            return 0
        return (
            cls._HANDLE_AREA_HEIGHT
            + video_cell_count * cls._LANE_HEIGHT
            + max(0, video_cell_count - 1) * cls._LANE_SPACING
        )

    def _max_duration_ms(self) -> int:
        return max((c.duration_ms() for c in self._cells), default=0)

    def _max_offset_ms(self) -> int:
        return max(1000, self._max_duration_ms() * self._MAX_OFFSET_FACTOR)

    def _total_span_ms(self) -> int:
        return max((c.offset_ms() + c.duration_ms() for c in self._cells), default=0)

    def _live_px_per_ms(self) -> float:
        span = max(1, self._total_span_ms())
        return max(1, self.width()) / span

    def _px_per_ms(self) -> float:
        return self._frozen_px_per_ms if self._frozen_px_per_ms is not None else self._live_px_per_ms()

    def _value_to_x(self, ms: int) -> int:
        """Maps `ms` (0..total span) to an x pixel over this widget's
        own full width -- both the lane blocks and the shared playhead
        line/handle/loop markers use this same mapping, so a clip's
        drawn boundary and the current-position line always agree on
        where a given ms lands (see class docstring)."""
        total = max(1, self._total_span_ms())
        return QStyle.sliderPositionFromValue(0, total, max(0, int(ms)), self.width())

    def _x_to_value(self, x: int) -> int:
        return QStyle.sliderValueFromPosition(self._minimum, self._maximum, x, self.width())

    def _lane_rect(self, index: int) -> QRect:
        y = self._HANDLE_AREA_HEIGHT + index * (self._LANE_HEIGHT + self._LANE_SPACING)
        return QRect(0, y, self.width(), self._LANE_HEIGHT)

    def _lane_index_at(self, y: int):
        for i in range(len(self._cells)):
            if self._lane_rect(i).contains(0, y):
                return i
        return None

    def _scaled_tile(self, cell, bucket: int, frame: QPixmap, size: QSize) -> QPixmap:
        """Returns `frame` (the snapshot for `cell`'s filmstrip
        `bucket`) letterboxed to fit *within* `size` (like a CSS
        `background-size: contain`) rather than cropped to fill it --
        the lane is short and wide while source video is usually
        closer to square/portrait-ish, so a cover-fit crop would slice
        the top and bottom off every frame; this keeps the whole frame
        visible, padded with the lane's own background color on
        whichever axis has room left over. Cached per (cell, bucket,
        size) -- see _thumb_cache. A single bucket can now be drawn at
        several distinct tile widths at once (rounding differences
        between neighboring tiles that share a bucket -- see
        _paint_filmstrip), so the cache key includes the size rather
        than keeping just one entry per bucket, which would otherwise
        thrash on every repaint."""
        cell_cache = self._thumb_cache.setdefault(cell, {})
        key = (bucket, size.width(), size.height())
        cached = cell_cache.get(key)
        if cached is not None:
            return cached
        fitted = frame.scaled(size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        canvas = QPixmap(size)
        canvas.fill(QColor(20, 20, 20))
        painter = QPainter(canvas)
        x = (size.width() - fitted.width()) // 2
        y = (size.height() - fitted.height()) // 2
        painter.drawPixmap(x, y, fitted)
        painter.end()
        cell_cache[key] = canvas
        return canvas

    @staticmethod
    def _nearest_captured_bucket(frames: list, bucket: int):
        """Finds the closest bucket to `bucket` (searching outward in
        both directions) that actually has a captured frame -- so a
        tile whose own part of the clip hasn't played yet still shows
        *something* (the nearest frame that has) instead of an empty
        gap in the middle of an otherwise-filled filmstrip."""
        if frames[bucket] is not None:
            return bucket
        for distance in range(1, len(frames)):
            for candidate in (bucket - distance, bucket + distance):
                if 0 <= candidate < len(frames) and frames[candidate] is not None:
                    return candidate
        return None

    def paintEvent(self, event):
        painter = QPainter(self)
        for i, cell in enumerate(self._cells):
            lane = self._lane_rect(i)
            painter.fillRect(lane, QColor(30, 30, 30))
            duration = cell.duration_ms()
            if duration <= 0:
                # Duration not known yet (source still loading) --
                # just an empty lane until _on_cell_duration_changed
                # triggers a repaint.
                continue
            x0 = self._value_to_x(cell.offset_ms())
            x1 = self._value_to_x(cell.offset_ms() + duration)
            w = max(2, x1 - x0)
            block_rect = QRect(x0, lane.top() + 1, w, lane.height() - 2)
            lane_color = self._LANE_COLORS[i % len(self._LANE_COLORS)]
            self._paint_filmstrip(painter, cell, block_rect, lane_color)
            painter.setPen(QColor(15, 15, 15))
            painter.drawRect(block_rect)

        # Shared playhead overlay -- loop region, current-position
        # line, and its grab handle, all drawn on top of every lane at
        # once (see class docstring: this strip is the scrub bar now,
        # not just an alignment aid).
        if self._maximum > self._minimum:
            if self._loop_in is not None or self._loop_out is not None:
                color_fill = QColor(240, 200, 40, 70)
                # In and Out get distinct hues (green/red, a common
                # convention for in/out trim points) rather than
                # sharing one color -- with both markers looking
                # identical there was no way to tell at a glance which
                # end of the loop you'd just moved.
                color_in = QColor(80, 220, 100, 235)
                color_out = QColor(235, 70, 70, 235)
                if self._loop_in is not None and self._loop_out is not None:
                    x_in = self._value_to_x(min(self._loop_in, self._loop_out))
                    x_out = self._value_to_x(max(self._loop_in, self._loop_out))
                    painter.fillRect(
                        QRect(x_in, self._HANDLE_AREA_HEIGHT, max(1, x_out - x_in), self.height() - self._HANDLE_AREA_HEIGHT),
                        color_fill,
                    )
                if self._loop_in is not None:
                    x = self._value_to_x(self._loop_in)
                    painter.fillRect(QRect(x - 1, self._HANDLE_AREA_HEIGHT, 2, self.height() - self._HANDLE_AREA_HEIGHT), color_in)
                if self._loop_out is not None:
                    x = self._value_to_x(self._loop_out)
                    painter.fillRect(QRect(x - 1, self._HANDLE_AREA_HEIGHT, 2, self.height() - self._HANDLE_AREA_HEIGHT), color_out)

            x = self._value_to_x(self._value)
            painter.fillRect(QRect(x - 1, 0, 2, self.height()), QColor(255, 255, 255, 230))
            handle = QPolygon([
                QPoint(x - self._HANDLE_WIDTH // 2, 0),
                QPoint(x + self._HANDLE_WIDTH // 2, 0),
                QPoint(x, self._HANDLE_HEIGHT),
            ])
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(255, 255, 255))
            painter.drawPolygon(handle)

        painter.end()

    def _paint_filmstrip(self, painter: QPainter, cell, block_rect: QRect, lane_color: QColor):
        """Tiles `cell`'s captured filmstrip snapshots evenly across
        `block_rect`, left to right in time order -- like any video
        editor's timeline thumbnails, so the block roughly represents
        what actually happens over the course of the clip rather than
        one frame stretched across its whole width. How many tiles
        actually get drawn is derived from `block_rect`'s current
        width (via _RENDER_TILE_PX), independent of how many frames
        were actually captured (_FILMSTRIP_FRAME_COUNT) -- a wide
        block (or one that's grown wider since capture, e.g. from
        zooming or another clip's offset changing the group's total
        span) still gets tiled edge to edge with no gap, just with
        neighboring tiles reusing the nearest real frame rather than
        every tile being a distinct capture. Each tile gets a light
        tint of the lane's own color on top so the lane stays
        identifiable at a glance and a dark/bright frame doesn't wash
        out against its neighbors."""
        frames = cell.filmstrip_frames()
        capture_count = len(frames)
        render_count = max(1, min(200, block_rect.width() // self._RENDER_TILE_PX))
        # Evenly split block_rect's width into `render_count` tiles
        # without rounding gaps between them: each tile spans from the
        # rounded left edge of its own fraction to the rounded left
        # edge of the next one.
        edges = [
            block_rect.left() + round(block_rect.width() * i / render_count)
            for i in range(render_count + 1)
        ]
        any_frame_drawn = False
        for i in range(render_count):
            tile_rect = QRect(edges[i], block_rect.top(), max(1, edges[i + 1] - edges[i]), block_rect.height())
            # Which of the (usually far fewer) *captured* buckets this
            # render tile's point in time falls closest to.
            capture_index = min(capture_count - 1, int(i / render_count * capture_count))
            bucket = self._nearest_captured_bucket(frames, capture_index)
            if bucket is None:
                continue
            any_frame_drawn = True
            tile = self._scaled_tile(cell, bucket, frames[bucket], tile_rect.size())
            painter.drawPixmap(tile_rect.topLeft(), tile)
        tint = QColor(lane_color)
        if any_frame_drawn:
            tint.setAlpha(115 if cell is self._drag_cell else 70)
        else:
            # Nothing decoded yet at all -- falls back to a plain,
            # fully-opaque color block until thumbnail_ready triggers
            # a repaint.
            tint.setAlpha(210 if cell is self._drag_cell else 150)
        painter.fillRect(block_rect, tint)


    def _jump_to_event_pos(self, x: int):
        value = self._x_to_value(x)
        self.setValue(value)
        self.sliderMoved.emit(value)

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() != Qt.LeftButton:
            super().mousePressEvent(event)
            return
        y = int(event.position().y())
        if y < self._HANDLE_AREA_HEIGHT:
            # The handle row scrubs the shared playhead, distinct from
            # dragging a lane's own offset below it -- see class
            # docstring.
            if self._maximum <= self._minimum:
                return
            self._scrubbing = True
            self.sliderPressed.emit()
            self._jump_to_event_pos(int(event.position().x()))
            event.accept()
            return
        index = self._lane_index_at(y)
        if index is None or self._cells[index].duration_ms() <= 0:
            return
        self._drag_cell = self._cells[index]
        self._drag_start_x = int(event.position().x())
        self._drag_start_offset = self._drag_cell.offset_ms()
        self._frozen_px_per_ms = self._live_px_per_ms()
        self.update()
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent):
        if self._scrubbing and (event.buttons() & Qt.LeftButton):
            self._jump_to_event_pos(int(event.position().x()))
            event.accept()
            return
        if self._drag_cell is None or not (event.buttons() & Qt.LeftButton):
            super().mouseMoveEvent(event)
            return
        px_per_ms = self._px_per_ms()
        if px_per_ms <= 0:
            return
        delta_ms = (int(event.position().x()) - self._drag_start_x) / px_per_ms
        new_offset = max(
            0, min(self._max_offset_ms(), round(self._drag_start_offset + delta_ms))
        )
        self._drag_cell.set_offset_ms(new_offset)
        self.update()
        self.offset_changed.emit(self._drag_cell)
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent):
        if event.button() == Qt.LeftButton and self._scrubbing:
            self._scrubbing = False
            self.sliderReleased.emit()
            event.accept()
            return
        if event.button() == Qt.LeftButton and self._drag_cell is not None:
            cell = self._drag_cell
            self._drag_cell = None
            self._frozen_px_per_ms = None
            self.update()
            self.offset_changed.emit(cell)
            event.accept()
            return
        super().mouseReleaseEvent(event)


class MultiPreview(_PinnableMixin, _DraggablePopupMixin, QWidget):
    """QuickPreview's multi-item sibling -- shown instead of it when
    2+ items are selected and Enter/double-click opens the
    preview (see MainWindow._show_quick_preview_for_current_selection).
    Lays the whole selection out as a roughly-square grid of
    _PreviewCell widgets inside the same kind of frameless Qt.Popup,
    with one shared scrub bar (visible whenever at least one item is a
    video/GIF).

    Every clip starts at its own frame 0 together by default (see
    show_items), so the selection is head-aligned unless the user
    drags one of the lanes in the _AlignmentStrip shown above the
    scrub bar to manually delay it -- see _PreviewCell.offset_ms and
    _on_alignment_changed. The shared scrub bar's timeline is driven
    by an independent virtual playhead (_playhead_ms, advanced by
    _advance_playhead on a short repeating timer) rather than by any
    one clip's own reported position -- deliberately: once a delayed
    clip can push the group's total span past the longest clip's own
    duration, no single clip's native playback actually covers the
    whole timeline any more, so anchoring the shared clock to one of
    them would leave stretches of the bar dead (see _total_span_ms).
    Every tick, every video cell is checked against the playhead via
    _PreviewCell.sync_to_group: a cell whose own [offset,
    offset+duration) window covers that position plays the matching
    point inside it (nudging it back in line if its own decoder has
    drifted -- see _sync_cells_to_playhead); a cell outside that
    window (too short to reach that far, or not started yet) freezes
    on its own near edge frame instead of wrapping into view or
    playing content that doesn't belong there. Non-video cells
    (images, GIFs) don't have a duration comparable to a video's ms
    timeline, so they still fall back to the previous behavior of
    seeking to the same *fraction* of their own length. Before any
    video duration is known yet (right after show_items, while
    sources are still loading), the slider is a plain 0-1000 permille
    range and every cell seeks by fraction, same fallback.

    I/O mark a loop region on that same playhead timeline (L/C clears
    it); once set, reaching the out point snaps every video cell back
    to the in point together, same realignment idea as a manual seek.
    Shift+X mirrors whichever cell the mouse is currently hovering (see
    _cell_under_cursor), the same key doing the same display-only
    flip as QuickPreview's own Shift+X -- just scoped to one movie instead
    of the whole popup, since here there's more than one to choose
    from. Each flipped cell gets its own small "Mirrored" badge
    (_PreviewCell._mirrored_pixmap) the same way QuickPreview's corner
    badge marks its own flip. If the mouse isn't over any cell (e.g.
    it's over the controls bar) Shift+X falls back to flipping every cell
    at once, same as it always has.

    No cap on selection size -- however many items are selected get
    tiled into the grid. Every cell plays with sound; nothing here
    mutes audio (see _PreviewCell)."""

    navigation_key = Signal(int)
    # See QuickPreview's pin_toggled for why this is redeclared per
    # concrete class rather than inherited from _PinnableMixin.
    pin_toggled = Signal(bool)
    _NAV_KEYS = QuickPreview._NAV_KEYS

    # Gap (px) kept between cells so adjacent items aren't touching.
    _CELL_SPACING = 4

    def __init__(self, parent=None):
        super().__init__(parent, Qt.Popup)
        self.setWindowFlag(Qt.FramelessWindowHint)
        self.setStyleSheet("background-color: #101010;")

        self._grid_widget = QWidget()
        self._grid_layout = QGridLayout(self._grid_widget)
        self._grid_layout.setContentsMargins(0, 0, 0, 0)
        self._grid_layout.setSpacing(self._CELL_SPACING)

        # Manual per-clip alignment lanes -- see _AlignmentStrip's
        # class docstring. Hidden (0 height) until show_items() finds
        # 2+ video cells to align; when it does, this strip itself
        # *is* the shared scrub bar (thumbnails, current-position
        # line/handle, and loop region all in one place -- see
        # _scrub_control below), not just an alignment aid above one.
        self._align_strip = _AlignmentStrip()
        self._align_strip.offset_changed.connect(self._on_alignment_changed)
        self._align_strip.setVisible(False)

        # Standalone filmstrip scrub bar -- used as the shared scrub
        # bar instead of _align_strip when there are fewer than 2
        # video cells (a single video, or only images/gifs), since
        # then there's nothing for _align_strip to lay out lanes for.
        # See _scrub_control and show_items, which decides which of
        # the two is active for the current selection.
        self._scrub_slider = _ScrubFilmstrip()
        # Starts as a permille (0-1000) placeholder range -- becomes
        # the group's total span in ms as soon as any video's own
        # duration is known. See class docstring and _refresh_range.
        self._scrub_slider.setRange(0, 1000)
        # Whichever of _scrub_slider/_align_strip is currently acting
        # as the shared scrub bar -- every other method below reads/
        # writes the timeline through this rather than either widget
        # by name, so they don't need to care which is active. Kept
        # in sync by show_items (the only place that changes it).
        # Both widgets' own slider-like signals are connected to the
        # same handlers below regardless of which is active -- the
        # inactive one is never visible, so it never actually
        # receives the mouse input that would emit them.
        self._scrub_control = self._scrub_slider
        # The single video cell (if the current selection has exactly
        # one) whose filmstrip feeds _scrub_slider when it's the
        # active control -- None otherwise, see show_items.
        self._primary_video_cell: "_PreviewCell | None" = None

        self._controls_bar = QWidget()
        self._controls_bar.setFixedHeight(_CONTROLS_BAR_HEIGHT)
        self._controls_bar.setStyleSheet("background-color: #101010;")
        controls_layout = QHBoxLayout(self._controls_bar)
        controls_layout.setContentsMargins(0, 0, 0, 0)
        controls_layout.addWidget(self._scrub_slider)
        self._controls_bar.setVisible(False)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._grid_widget)
        layout.addWidget(self._align_strip)
        layout.addWidget(self._controls_bar)

        self._init_pin_button()

        # Momentary on-screen speed HUD for the Up/Down keys, same
        # purpose as QuickPreview._speed_hud -- a child of the whole
        # popup (rather than of any one cell) since it applies to
        # every video cell at once. Positioned over the grid area by
        # _position_speed_hud, called after every show/resize.
        self._speed_hud = QLabel(self)
        self._speed_hud.setStyleSheet(
            "background-color: rgba(0, 0, 0, 160); color: #eee;"
            "font-size: 20px; font-weight: bold; border-radius: 6px;"
            "padding: 6px 14px;"
        )
        self._speed_hud.setAlignment(Qt.AlignCenter)
        self._speed_hud.hide()
        self._speed_hud_timer = QTimer(self)
        self._speed_hud_timer.setSingleShot(True)
        self._speed_hud_timer.timeout.connect(self._speed_hud.hide)

        self._cells: list[_PreviewCell] = []
        # Space (see keyPressEvent) pauses/resumes every playable cell
        # at once -- tracked as one group flag rather than per-cell
        # state since there's a single shared control for it, same
        # spirit as the shared scrub bar.
        self._group_paused = False
        # Wheel-zoom state, set up fresh by each show_items() call:
        # _zoom is relative to the grid's normal fit-to-screen size,
        # and the rest are the show_items() layout inputs needed to
        # recompute total size at a new zoom level in _apply_zoom().
        self._zoom = 1.0
        self._base_cell_size: QSize | None = None
        self._cols = 0
        self._rows = 0
        self._controls_height = 0
        self._screen_size = None

        # The group's independent virtual clock -- see class docstring
        # and _advance_playhead. Not tied to any one cell's own
        # reported position, since once offsets let the group's total
        # span exceed any single clip's own duration, no single clip's
        # playback covers the whole timeline any more.
        self._playhead_ms = 0
        self._elapsed_timer = QElapsedTimer()
        self._elapsed_timer.start()
        self._playhead_timer = QTimer(self)
        self._playhead_timer.setInterval(_PLAYHEAD_TICK_MS)
        self._playhead_timer.timeout.connect(self._advance_playhead)
        # Whether each video cell last landed inside its own [offset,
        # offset+duration) window (True) or frozen at an edge outside
        # it (False) -- see _PreviewCell.sync_to_group. Used to
        # decide, cheaply, which cells to actually re-sync as the
        # playhead ticks by (only on a range transition, not every
        # tick -- see _sync_cells_to_playhead) and which cells
        # Space/scrub-release are allowed to resume rather than
        # leaving frozen. Cells not present as a key (not yet synced,
        # or non-video) are treated as "in range" by default.
        self._cell_in_range: dict = {}
        # Set for the duration of a user drag on the scrub bar, same
        # purpose as QuickPreview._scrubbing: stops the playhead timer
        # from fighting the slider handle while it's being dragged.
        self._scrubbing = False
        # Shared audio mute (M key) -- persists across selections the
        # same way QuickPreview._muted does, and shared playback rate
        # (Up/Down keys) -- reset per selection the same way
        # QuickPreview._playback_rate is per-item, since "how fast"
        # only makes sense relative to whatever's currently loaded.
        # Both are applied to every video cell as soon as it's
        # created -- see show_items.
        self._muted = False
        self._playback_rate = 1.0
        # F-key mirror toggle, applied to every cell at once -- reset
        # per selection in show_items, same as zoom/speed (a display
        # comparison aid for *this* selection, not a standing browsing
        # preference like mute).
        self._mirrored = False
        # I/O loop in/out points (ms, on the group's playhead timeline
        # -- see class docstring) and L/C to clear them -- the group
        # equivalent of QuickPreview's _loop_in/_loop_out/_loop_active.
        # Enforced in _advance_playhead once the playhead reaches
        # _loop_out.
        self._loop_in: int | None = None
        self._loop_out: int | None = None
        self._loop_active = False

        self._scrub_slider.sliderPressed.connect(self._on_scrub_pressed)
        self._scrub_slider.sliderMoved.connect(self._on_scrub_moved)
        self._scrub_slider.sliderReleased.connect(self._on_scrub_released)
        # _align_strip becomes the active scrub control instead of
        # _scrub_slider whenever 2+ video cells are selected (see
        # show_items/_scrub_control) -- connected to the very same
        # handlers so nothing else needs to know which one is live.
        self._align_strip.sliderPressed.connect(self._on_scrub_pressed)
        self._align_strip.sliderMoved.connect(self._on_scrub_moved)
        self._align_strip.sliderReleased.connect(self._on_scrub_released)

    # ---------------------------------------------------------- show

    def show_items(self, items: list[tuple[str, str]], screen_size):
        """`items` is a list of (file_path, kind) tuples, one per
        selected item, in grid order. Entry point used by MainWindow
        -- mirrors QuickPreview.show_media()'s role for the single-
        item popup."""
        self._clear_cells()
        count = len(items)
        if count == 0:
            return

        # Fresh grid starts back at its own normal fit-to-screen size
        # -- zoom from a previous selection has no bearing on this one.
        self._zoom = 1.0
        self._screen_size = screen_size
        self._group_paused = False
        # Fresh selection means a fresh timeline -- whatever was
        # driving the slider before has no bearing on this one. See
        # _refresh_range, which repopulates the real range once the
        # new cells' durations start arriving below.
        self._playhead_ms = 0
        self._cell_in_range = {}
        # Reset both possible controls' text/loop display -- whichever
        # ends up active below starts clean either way.
        self._scrub_slider.set_time_text("")
        self._align_strip.set_time_text("")
        # Speed is per-selection (see __init__); mute is deliberately
        # left as-is here.
        self._playback_rate = 1.0
        self._mirrored = False
        self._loop_in = None
        self._loop_out = None
        self._loop_active = False
        self._scrub_slider.set_loop_markers(None, None)
        self._align_strip.set_loop_markers(None, None)

        cols = math.ceil(math.sqrt(count))
        rows = math.ceil(count / cols)
        any_scrubbable = any(kind in ("video", "gif") for _path, kind in items)
        # Video and gif cells both get an ms-based duration (see
        # _PreviewCell.duration_ms) and so both take part in
        # _AlignmentStrip's lanes/shared timeline on equal footing --
        # "alignable" here just means "not a plain image".
        alignable_count = sum(1 for _path, kind in items if kind in ("video", "gif"))
        # 2+ alignable cells: _align_strip itself becomes the shared
        # scrub bar (its lanes are the thumbnail bar, see class
        # docstring) and the standalone _scrub_slider bar underneath is
        # redundant, so it's dropped entirely rather than stacked below
        # it. Fewer than 2: there's nothing for _align_strip to lay out
        # lanes for, so _scrub_slider is the scrub bar instead, same as
        # before.
        use_align_strip = alignable_count >= 2
        align_height = _AlignmentStrip.height_for(alignable_count) if use_align_strip else 0
        controls_height = align_height if use_align_strip else (_CONTROLS_BAR_HEIGHT if any_scrubbable else 0)

        max_w = int(screen_size.width() * _MAX_SCREEN_FRACTION)
        max_h = int(screen_size.height() * _MAX_SCREEN_FRACTION)
        cell_w = max(1, (max_w - self._CELL_SPACING * (cols - 1)) // cols)
        cell_h = max(1, (max_h - controls_height - self._CELL_SPACING * (rows - 1)) // rows)
        cell_size = QSize(cell_w, cell_h)
        self._base_cell_size = cell_size
        self._cols = cols
        self._rows = rows
        self._controls_height = controls_height

        alignable_cells: list[_PreviewCell] = []
        for i, (file_path, kind) in enumerate(items):
            cell = _PreviewCell(self._grid_widget)
            if kind in ("video", "gif"):
                # Connected before show_media() starts loading the
                # source so no early durationChanged/thumbnail_ready
                # is missed.
                cell.duration_changed.connect(self._on_cell_duration_changed)
                cell.thumbnail_ready.connect(self._on_cell_thumbnail_ready)
                cell.set_muted(self._muted)
                cell.set_playback_rate(self._playback_rate)
                alignable_cells.append(cell)
            cell.set_mirrored(self._mirrored)
            # Added to self._cells *before* show_media() rather than
            # after: a gif's duration is computed synchronously (see
            # _PreviewCell._build_gif_timing) and duration_changed
            # fires before show_media() even returns, so
            # _on_cell_duration_changed's _total_span_ms() needs this
            # cell (and every earlier one in this loop) already
            # present to add up to anything -- video doesn't have this
            # problem since its own durationChanged only arrives later
            # once decoding starts, well after this whole loop and the
            # range setup below have both finished.
            self._cells.append(cell)
            cell.show_media(file_path, kind, cell_size)
            self._grid_layout.addWidget(cell, i // cols, i % cols)

        # Fresh offsets (every _PreviewCell starts at offset_ms=0) --
        # a new selection is always head-aligned until the user drags
        # a lane themselves.
        self._align_strip.set_cells(alignable_cells)
        self._align_strip.setFixedHeight(align_height)
        self._align_strip.setVisible(use_align_strip)
        self._controls_bar.setVisible(any_scrubbable and not use_align_strip)
        self._scrub_control = self._align_strip if use_align_strip else self._scrub_slider
        # With exactly one alignable cell (and _scrub_slider therefore
        # active), its filmstrip feeds the bar directly -- see
        # _on_cell_thumbnail_ready.
        self._primary_video_cell = alignable_cells[0] if len(alignable_cells) == 1 else None
        self._scrub_slider.set_filmstrip_frames(
            self._primary_video_cell.filmstrip_frames() if self._primary_video_cell is not None else []
        )
        # Any gif's total span is already known synchronously at this
        # point (see the loop above) -- use it directly rather than
        # unconditionally starting from the placeholder range, which
        # would otherwise permanently stick around for an all-gif
        # selection: every duration_changed a gif will ever fire
        # already happened *during* the loop above, so nothing would
        # be left to correct a wrong range afterward the way a video's
        # own (later-arriving) durationChanged corrects it for a
        # video-only selection. Falls back to the permille placeholder
        # only when nothing is known yet (an all-video, or mixed,
        # selection still waiting on durationChanged).
        initial_total = self._total_span_ms()
        self._scrub_control.blockSignals(True)
        self._scrub_control.setRange(0, initial_total if initial_total > 0 else 1000)
        self._scrub_control.setValue(0)
        self._scrub_control.blockSignals(False)

        self._elapsed_timer.restart()
        if not self._playhead_timer.isActive():
            self._playhead_timer.start()

        self._apply_zoom(center_on_screen=True)
        self.show()
        self.raise_()
        self.activateWindow()

    def _apply_zoom(self, *, center_on_screen: bool = False):
        """Recomputes every cell's size at the current `_zoom`
        (relative to `_base_cell_size`) and resizes the popup to
        match. Used both for the initial show_items() layout
        (`center_on_screen=True`, `_zoom` freshly reset to 1.0) and
        for every wheel-zoom step afterward."""
        if self._base_cell_size is None:
            return
        cell_w = max(1, round(self._base_cell_size.width() * self._zoom))
        cell_h = max(1, round(self._base_cell_size.height() * self._zoom))
        cell_size = QSize(cell_w, cell_h)
        for cell in self._cells:
            cell.rescale(cell_size)

        total_w = cell_w * self._cols + self._CELL_SPACING * (self._cols - 1)
        total_h = (
            cell_h * self._rows
            + self._CELL_SPACING * (self._rows - 1)
            + self._controls_height
        )
        if center_on_screen and self._screen_size is not None:
            self.setFixedSize(total_w, total_h)
            self.move(
                (self._screen_size.width() - total_w) // 2,
                (self._screen_size.height() - total_h) // 2,
            )
        else:
            # A wheel-zoom resize on a grid the user may already have
            # dragged elsewhere -- keep it anchored at its current
            # center instead of snapping back to the middle of the
            # screen.
            old_center = self.frameGeometry().center()
            self.setFixedSize(total_w, total_h)
            new_geo = self.frameGeometry()
            new_geo.moveCenter(old_center)
            self.move(new_geo.topLeft())

    def wheelEvent(self, event: QWheelEvent):
        delta = event.angleDelta().y()
        if delta == 0 or self._base_cell_size is None:
            super().wheelEvent(event)
            return
        self._zoom_by_factor(_ZOOM_STEP if delta > 0 else 1 / _ZOOM_STEP)
        event.accept()

    def _zoom_by_factor(self, factor: float):
        """Shared by wheelEvent (mouse-wheel zoom) and keyPressEvent
        (+/- keyboard zoom) -- see QuickPreview._zoom_by_factor, same
        reasoning here for the multi-item grid."""
        if self._base_cell_size is None:
            return
        self._zoom = max(_MIN_ZOOM, min(_MAX_ZOOM, self._zoom * factor))
        self._apply_zoom(center_on_screen=False)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._position_pin_button()
        if self._speed_hud.isVisible():
            self._position_speed_hud()

    def _clear_cells(self):
        self._playhead_timer.stop()
        for cell in self._cells:
            cell.stop()
            self._grid_layout.removeWidget(cell)
            cell.deleteLater()
        self._cells = []
        self._align_strip.set_cells([])
        self._cell_in_range = {}
        self._primary_video_cell = None
        self._scrub_slider.set_filmstrip_frames([])

    # ------------------------------------------------------- scrubbing

    def _total_span_ms(self) -> int:
        """The group's current total timeline length: the largest
        [offset + duration] among video cells with a known duration,
        or 0 if none is known yet. The single source of truth for the
        slider's range and the playhead's wrap point -- see class
        docstring for why this can exceed any individual clip's own
        duration once offsets are involved."""
        video_cells = [c for c in self._cells if c.duration_ms() > 0]
        if not video_cells:
            return 0
        return max(c.offset_ms() + c.duration_ms() for c in video_cells)

    def _refresh_range(self):
        """Syncs the active scrub control's range to the group's
        current total span -- called whenever a video cell's duration
        becomes known (see _on_cell_duration_changed) or an offset
        changes (see _on_alignment_changed), either of which can
        change it."""
        total = self._total_span_ms()
        if total <= 0 or total == self._scrub_control.maximum():
            return
        self._scrub_control.blockSignals(True)
        self._scrub_control.setRange(0, total)
        self._scrub_control.setValue(min(self._playhead_ms, total))
        self._scrub_control.blockSignals(False)

    def _on_cell_duration_changed(self, _cell):
        self._refresh_range()
        self._align_strip.update()

    def _on_cell_thumbnail_ready(self, cell):
        self._align_strip.update()
        if cell is self._primary_video_cell:
            self._scrub_slider.set_filmstrip_frames(cell.filmstrip_frames())

    def _on_alignment_changed(self, cell):
        """A lane in _AlignmentStrip was dragged (continuously during
        the drag, and once more on release) -- refreshes the slider's
        range in case the new offset changed the group's total span,
        then reseeks the dragged cell to the current playhead position
        so it visibly snaps into its new alignment (or freezes at its
        edge, if it's now outside its own window right here)
        immediately instead of waiting for the next tick."""
        self._refresh_range()
        self._cell_in_range[cell] = cell.sync_to_group(
            self._playhead_ms, resume_if_in_range=not self._group_paused
        )

    def _sync_cells_to_playhead(self, position_ms: int):
        """Called every playhead tick (see _advance_playhead) to keep
        every video/gif cell confined to its own [offset,
        offset+duration) window: entering the window seeks+resumes it,
        leaving the window freezes it on the near edge (see
        _PreviewCell.sync_to_group) -- and neither happens on every
        single tick, only the tick where the in/out-of-range state
        actually flips, since reseeking a video cell that's already
        correctly mid-playback would fight its native decoder and
        stutter it. A cell that's still inside its window instead gets
        whatever per-tick touch _PreviewCell.follow_playhead decides
        it needs -- see that method for why video and gif differ
        here."""
        for cell in self._cells:
            duration = cell.duration_ms()
            if duration <= 0:
                continue
            effective = position_ms - cell.offset_ms()
            in_range = 0 <= effective < duration
            was_in_range = self._cell_in_range.get(cell, None)
            if in_range != was_in_range:
                self._cell_in_range[cell] = cell.sync_to_group(
                    position_ms, resume_if_in_range=not self._group_paused
                )
            elif in_range and not self._group_paused:
                cell.follow_playhead(effective)

    def _advance_playhead(self):
        """Fires every _PLAYHEAD_TICK_MS (see __init__) to advance the
        group's independent virtual clock and keep every cell (and the
        slider/time label) in step with it -- see class docstring for
        why the clock is independent rather than borrowed from one
        clip's own playback."""
        if self._group_paused or self._scrubbing:
            # Reset the baseline rather than just returning -- so that
            # whenever playback resumes, the very next tick measures
            # only the time since *then*, not the whole paused/
            # scrubbing interval that would otherwise land as one
            # enormous jump.
            self._elapsed_timer.restart()
            return
        total = self._total_span_ms()
        if total <= 0:
            self._elapsed_timer.restart()
            return
        elapsed = self._elapsed_timer.restart()
        new_position = self._playhead_ms + elapsed * self._playback_rate
        if self._loop_active:
            span = max(1, self._loop_out - self._loop_in)
            if new_position >= self._loop_out:
                # Every video cell is realigned to the same loop-in
                # point at the same time, so the whole group snaps
                # back together instead of drifting apart across
                # however many laps they've each done independently
                # since the last time they were aligned.
                new_position = self._loop_in + (new_position - self._loop_out) % span
                self._playhead_ms = int(new_position)
                for cell in self._cells:
                    if cell.duration_ms() > 0:
                        self._cell_in_range[cell] = cell.sync_to_group(self._playhead_ms)
                self._update_slider_and_label(self._playhead_ms, total)
                return
        else:
            new_position %= total
        self._playhead_ms = int(new_position)
        self._sync_cells_to_playhead(self._playhead_ms)
        self._update_slider_and_label(self._playhead_ms, total)

    def _update_slider_and_label(self, position_ms: int, total_ms: int):
        self._scrub_control.blockSignals(True)
        self._scrub_control.setValue(position_ms)
        self._scrub_control.blockSignals(False)
        self._scrub_control.set_time_text(f"{_format_ms(position_ms)} / {_format_ms(total_ms)}")

    def _apply_seek(self, value: int):
        """Seeks every cell (and the playhead itself) to `value` on
        the shared slider's current scale and updates the slider/time
        label to match -- the common landing point for a manual drag
        (_on_scrub_moved) and the Left/Right keyboard nudge
        (_seek_by). Video cells with a known duration seek/freeze via
        _PreviewCell.sync_to_group (confined to their own aligned
        window, same as the continuous per-tick follow); everything
        else (images, GIFs, or a video whose duration hasn't arrived
        yet) falls back to the same fraction of its own length, using
        the slider's current range as the whole -- see class
        docstring."""
        maximum = max(1, self._scrub_control.maximum())
        fraction = value / maximum
        self._playhead_ms = value
        for cell in self._cells:
            if cell.duration_ms() > 0:
                self._cell_in_range[cell] = cell.sync_to_group(
                    value, resume_if_in_range=not self._group_paused
                )
            else:
                cell.seek_fraction(fraction)
        self._update_slider_and_label(value, self._total_span_ms())
        # Manual seeks happen instantaneously from the playhead timer's
        # point of view -- reset its baseline so the next tick measures
        # real time from *now*, not from whenever it last ticked.
        self._elapsed_timer.restart()

    def _on_scrub_pressed(self):
        self._scrubbing = True
        for cell in self._cells:
            cell.pause()

    def _on_scrub_moved(self, value: int):
        # Fires continuously while dragging (see _ScrubSlider).
        self._apply_seek(value)

    def _on_scrub_released(self):
        # Cells frozen outside their own aligned window (see
        # _PreviewCell.sync_to_group) must stay paused here -- resuming
        # them unconditionally would start them playing from whatever
        # edge frame they're sitting on, which is exactly the "jumps to
        # some other section the moment you hit play" bug. _apply_seek
        # (called by every drag tick right up to this release) already
        # kept _cell_in_range current, so this just honors it.
        self._scrubbing = False
        if self._group_paused:
            return
        for cell in self._cells:
            if self._cell_in_range.get(cell, True):
                cell.resume()

    def _seek_by(self, direction: int):
        """Nudges every video cell by `_SEEK_STEP_FRACTION` of the
        group's total span, in `direction` (+1 or -1) -- the group
        equivalent of QuickPreview._seek_by. Used by the Left/Right
        keys below. A no-op until any video's duration is known, same
        as the scrub bar itself before that."""
        total = self._total_span_ms()
        if total <= 0:
            return
        step = max(1, round(total * _SEEK_STEP_FRACTION))
        new_value = max(0, min(total, self._scrub_control.value() + direction * step))
        self._apply_seek(new_value)

    def _jump_to_edge(self, *, is_start: bool):
        """Seeks every cell to the start/end of the group's timeline
        -- the group equivalent of QuickPreview._jump_to_edge. Used by
        the Home/End keys below. Leaves every cell paused afterward
        (via sync_to_group, which always pauses on a direct seek here
        since resume_if_in_range=False), same as QuickPreview's
        version, since landing on an exact frame is usually the point
        of using Home/End in the first place."""
        total = self._total_span_ms()
        if total <= 0:
            return
        target = 0 if is_start else max(0, total - 1)
        self._group_paused = True
        self._playhead_ms = target
        for cell in self._cells:
            if cell.duration_ms() > 0:
                self._cell_in_range[cell] = cell.sync_to_group(target, resume_if_in_range=False)
            else:
                cell.pause()
        self._update_slider_and_label(target, total)

    def _adjust_playback_rate(self, delta: float):
        """Nudges every video cell's playback speed by `delta`
        together, and flashes the resulting speed in a momentary HUD
        -- the group equivalent of QuickPreview._adjust_playback_rate.
        Used by the Up/Down keys below."""
        new_rate = round(
            max(_MIN_PLAYBACK_RATE, min(_MAX_PLAYBACK_RATE, self._playback_rate + delta)),
            1,
        )
        self._playback_rate = new_rate
        for cell in self._cells:
            cell.set_playback_rate(new_rate)
        self._show_speed_hud(new_rate)

    def _show_speed_hud(self, rate: float):
        self._speed_hud.setText(f"{rate:.1f}x")
        self._speed_hud.adjustSize()
        self._position_speed_hud()
        self._speed_hud.show()
        self._speed_hud.raise_()
        self._speed_hud_timer.start(_SPEED_HUD_DURATION_MS)

    def _position_speed_hud(self):
        hud_size = self._speed_hud.size()
        self._speed_hud.move(
            (self.width() - hud_size.width()) // 2,
            max(0, self._grid_widget.height() - hud_size.height() - 24),
        )

    def _toggle_mute(self):
        self._muted = not self._muted
        for cell in self._cells:
            cell.set_muted(self._muted)
        self._scrub_control.set_muted(self._muted)

    def _toggle_mirror(self):
        self._mirrored = not self._mirrored
        for cell in self._cells:
            cell.set_mirrored(self._mirrored)

    def _cell_under_cursor(self) -> "_PreviewCell | None":
        """Which cell (if any) the mouse is currently over, for F's
        hover-scoped flip -- see keyPressEvent. Uses the global cursor
        position rather than the key event (key events carry no
        position) mapped into _grid_widget's coordinate space, since
        that's what each cell's own geometry() is relative to."""
        pos = self._grid_widget.mapFromGlobal(QCursor.pos())
        for cell in self._cells:
            if cell.geometry().contains(pos):
                return cell
        return None

    # ---------------------------------------------------- loop in/out

    def _update_loop_active(self):
        # See QuickPreview._update_loop_active -- same reasoning here.
        self._loop_active = (
            self._loop_in is not None
            and self._loop_out is not None
            and self._loop_out > self._loop_in
        )

    def _set_loop_point(self, *, is_in: bool):
        """I/O -- marks the current position on the shared timeline as
        the loop in/out point, using the playhead's current position
        (mirrored on the slider) the same way QuickPreview uses its
        own scrub value. A no-op until any video's duration is known,
        same guard as the other timeline-dependent keys."""
        if self._total_span_ms() <= 0:
            return
        value = self._scrub_control.value()
        if is_in:
            self._loop_in = value
        else:
            self._loop_out = value
        # I/O can be pressed in either order -- see
        # QuickPreview._set_loop_point, same swap-if-reversed handling.
        if self._loop_in is not None and self._loop_out is not None and self._loop_in > self._loop_out:
            self._loop_in, self._loop_out = self._loop_out, self._loop_in
        self._update_loop_active()
        self._scrub_control.set_loop_markers(self._loop_in, self._loop_out)

    def _clear_loop(self):
        self._loop_in = None
        self._loop_out = None
        self._loop_active = False
        self._scrub_control.set_loop_markers(None, None)

    # ------------------------------------------------------- lifecycle

    def closeEvent(self, event):
        super().closeEvent(event)
        if self.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose):
            # See QuickPreview.closeEvent -- same reasoning: no popup
            # grab to race against here, and WA_DeleteOnClose means
            # deferring risks this firing after the object's gone.
            self._clear_cells()
            return
        # Same deferral reasoning as QuickPreview.closeEvent.
        QTimer.singleShot(0, self._clear_cells)

    def hideEvent(self, event):
        super().hideEvent(event)
        if getattr(self, "_changing_pin_flags", False):
            # See QuickPreview.hideEvent -- same pin/unpin guard.
            return
        if self.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose):
            # See QuickPreview.hideEvent -- avoids racing deleteLater().
            self._clear_cells()
            return
        QTimer.singleShot(0, self._clear_cells)

    def event(self, e):
        if e.type() == QEvent.ShortcutOverride and _is_alt_f4(e):
            e.accept()
            return True
        return super().event(e)

    def keyPressEvent(self, event: QKeyEvent):
        if _is_alt_f4(event):
            event.accept()
            self.close()
        elif event.key() in (Qt.Key_Escape, Qt.Key_Return, Qt.Key_Enter):
            self.close()
        elif event.key() == Qt.Key_Space:
            self._group_paused = not self._group_paused
            for cell in self._cells:
                if self._group_paused:
                    cell.pause()
                elif self._cell_in_range.get(cell, True):
                    # Cells currently frozen outside their own aligned
                    # window (see _PreviewCell.sync_to_group) stay
                    # paused here -- resuming them would start them
                    # playing from whatever edge frame they're sitting
                    # on, i.e. exactly the "jumps to some other
                    # section" bug this guards against.
                    cell.resume()
        elif event.key() == Qt.Key_P:
            self.toggle_pin()
        elif event.key() in (Qt.Key_Plus, Qt.Key_Equal) and not (event.modifiers() & Qt.ControlModifier):
            self._zoom_by_factor(_ZOOM_STEP)
        elif event.key() == Qt.Key_Minus and not (event.modifiers() & Qt.ControlModifier):
            self._zoom_by_factor(1 / _ZOOM_STEP)
        elif event.key() == Qt.Key_M:
            self._toggle_mute()
        elif event.key() == Qt.Key_X and event.modifiers() == Qt.ShiftModifier:
            cell = self._cell_under_cursor()
            if cell is not None:
                cell.toggle_mirrored()
            else:
                self._toggle_mirror()
        elif self._total_span_ms() > 0 and event.key() == Qt.Key_I:
            self._set_loop_point(is_in=True)
        elif self._total_span_ms() > 0 and event.key() == Qt.Key_O:
            self._set_loop_point(is_in=False)
        elif self._total_span_ms() > 0 and event.key() in (Qt.Key_L, Qt.Key_C):
            self._clear_loop()
        elif self._total_span_ms() > 0 and event.key() in (Qt.Key_Left, Qt.Key_Right):
            # Same carve-out as QuickPreview: while a video's known
            # duration is driving the timeline, Left/Right scrub it
            # instead of moving to the previous/next grid item.
            self._seek_by(1 if event.key() == Qt.Key_Right else -1)
        elif self._total_span_ms() > 0 and event.key() in (Qt.Key_Up, Qt.Key_Down):
            self._adjust_playback_rate(_PLAYBACK_RATE_STEP if event.key() == Qt.Key_Up else -_PLAYBACK_RATE_STEP)
        elif self._total_span_ms() > 0 and event.key() in (Qt.Key_Home, Qt.Key_End):
            self._jump_to_edge(is_start=event.key() == Qt.Key_Home)
        elif event.key() in self._NAV_KEYS:
            # MainWindow's handler collapses the selection down to a
            # single item and re-shows the preview for it, which pops
            # this multi-view closed in favor of the single-item
            # QuickPreview -- see _on_preview_navigation_key in
            # main.py. Deliberate: browsing with arrows while multiple
            # items are open is more useful as "step through them one
            # at a time" than trying to slide the whole grid.
            self.navigation_key.emit(event.key())
        else:
            super().keyPressEvent(event)
