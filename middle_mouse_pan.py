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
Shared middle-mouse-drag-to-pan behavior for scrollable item views --
mixed into both MediaGridView (grid.py) and _TagTreeWidget
(sidebar.py) so long lists in either can be scrolled by holding the
middle mouse button and dragging, instead of having to land the
cursor exactly on the scrollbar thumb every time.

Left-click is left alone entirely (still drives normal item
selection/drag-out), so this only ever intercepts the middle button.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QAbstractItemView


class MiddleMousePanMixin:
    """Mix into any QAbstractItemView subclass (QListView, QTreeWidget,
    ...). Call `self._init_middle_mouse_pan()` once from __init__.

    Panning is done in real pixels via the view's own scrollbars
    rather than by re-scrolling item-by-item, which is why this also
    switches both scroll modes to ScrollPerPixel -- QAbstractItemView
    defaults to ScrollPerItem, where each scrollbar step is "one row",
    so a small dead-straight drag would otherwise jump by whatever
    that row's height happens to be instead of tracking the cursor.
    """

    def _init_middle_mouse_pan(self):
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self._pan_active = False
        self._pan_start_pos = None
        self._pan_start_v = 0
        self._pan_start_h = 0

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.MiddleButton:
            self._pan_active = True
            self._pan_start_pos = event.position()
            self._pan_start_v = self.verticalScrollBar().value()
            self._pan_start_h = self.horizontalScrollBar().value()
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent):
        if self._middle_pan_move(event):
            return
        super().mouseMoveEvent(event)

    def _middle_pan_move(self, event: QMouseEvent) -> bool:
        """The actual panning logic, split out from mouseMoveEvent so
        a subclass that already overrides mouseMoveEvent for its own
        reasons (MediaGridView's hover-scrub) can call this directly
        at the top of its own override instead of losing it to normal
        method-resolution-order shadowing. Returns True if this event
        was a middle-drag and has been fully handled -- callers should
        return immediately without doing their own per-move work."""
        if self._pan_active and event.buttons() & Qt.MiddleButton:
            delta = event.position() - self._pan_start_pos
            # Dragging down/right should reveal content above/to the
            # left, i.e. scroll the opposite direction from the drag
            # -- the usual "grab the canvas and drag it" feel, same
            # convention as this app's QuickPreview/MultiPreview popup
            # drag and as e.g. Photoshop/Figma's middle-mouse pan.
            self.verticalScrollBar().setValue(round(self._pan_start_v - delta.y()))
            self.horizontalScrollBar().setValue(round(self._pan_start_h - delta.x()))
            event.accept()
            return True
        return False

    def mouseReleaseEvent(self, event: QMouseEvent):
        if self._pan_active and event.button() == Qt.MiddleButton:
            self._pan_active = False
            self._pan_start_pos = None
            self.unsetCursor()
            event.accept()
        else:
            super().mouseReleaseEvent(event)
