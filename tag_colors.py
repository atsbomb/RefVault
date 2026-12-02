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
Shared preset color palette for tags. The sidebar's tag tree ("Set
Color" submenu + colored bookmark icons) imports this so a tag's
assigned color renders identically everywhere it shows up. Also home
to collection_icon(), the stacked-cards icon used for the Collections
section of the sidebar.

A closed preset list (rather than a full color picker) is deliberate:
with a free-form picker, tags tend to drift into near-duplicate custom
shades over time, which defeats the point of being able to
distinguish tags at a glance. A handful of fixed, well-separated hues
stays legible no matter how many tags get colored.
"""
from __future__ import annotations

from PySide6.QtCore import Qt, QRectF
from PySide6.QtGui import QColor, QIcon, QPixmap, QPainter, QPainterPath, QPen

# (display name, hex) pairs, in menu/display order.
TAG_COLOR_PRESETS: list[tuple[str, str]] = [
    ("Red", "#e74c3c"),
    ("Orange", "#e67e22"),
    ("Yellow", "#f1c40f"),
    ("Green", "#2ecc71"),
    ("Teal", "#1abc9c"),
    ("Blue", "#3498db"),
    ("Purple", "#9b59b6"),
    ("Pink", "#e84393"),
    ("Gray", "#7f8c8d"),
]

TAG_COLOR_NAME_BY_HEX: dict[str, str] = {hex_: name for name, hex_ in TAG_COLOR_PRESETS}


def readable_text_color(hex_color: str) -> str:
    """Returns '#000000' or '#ffffff', whichever contrasts better
    against hex_color, so a chip/swatch label stays legible against
    every preset without hand-tuning each one individually."""
    hex_color = hex_color.lstrip("#")
    r, g, b = (int(hex_color[i:i + 2], 16) for i in (0, 2, 4))
    luminance = (0.299 * r + 0.587 * g + 0.114 * b) / 255
    return "#000000" if luminance > 0.6 else "#ffffff"


def swatch_icon(hex_color: str, size: int = 13) -> QIcon:
    """A small, narrow bookmark-ribbon shaped icon, solid-filled with
    hex_color. Used for a colored tag's icon in the sidebar tree and
    each preset's icon in the 'Set Color' submenu -- one implementation
    so it looks identical everywhere.

    This is a custom-drawn shape rather than the Unicode bookmark
    emoji (🔖) on purpose: color-emoji glyphs render as fixed,
    pre-colored bitmaps in every font that ships one, so a QPainter
    pen/brush color has no effect on them. Drawing the outline
    ourselves is what actually makes it recolorable per tag."""
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)

    # Narrower than the full icon canvas (a real bookmark ribbon reads
    # as a slim strip, not a square), and centered horizontally so the
    # transparent margin is even on both sides.
    ribbon_w = size * 0.62
    x0 = (size - ribbon_w) / 2
    notch = size * 0.32  # how far up the bottom point cuts into the ribbon

    path = QPainterPath()
    path.moveTo(x0, 0)
    path.lineTo(x0 + ribbon_w, 0)
    path.lineTo(x0 + ribbon_w, size)
    path.lineTo(x0 + ribbon_w / 2, size - notch)
    path.lineTo(x0, size)
    path.closeSubpath()

    painter.setBrush(QColor(hex_color))
    painter.setPen(Qt.NoPen)
    painter.drawPath(path)
    painter.end()
    return QIcon(pixmap)


def collection_icon(size: int = 17) -> QIcon:
    """A small fanned stack-of-cards icon: three solid, individually
    outlined rounded rectangles offset diagonally, like a spread of
    playing cards -- deliberately distinct from both the folder icon
    (used for the vault) and the bookmark ribbon (used for tags), for
    the Collections section of the sidebar.

    Kept monochrome (grayscale), matching the fixed All/Untagged/
    Favorites/Recently Viewed/Trash entries above it in the sidebar --
    unlike tags, a collection isn't individually colored, so giving it
    an accent color here would suggest it was.

    Solid fills with their own stroke (rather than one color repeated
    at different opacities, which just blurred into a grey smudge at
    this size) are what actually reads as separate stacked cards
    instead of a single shaded blob."""
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)

    card_w, card_h = size * 0.6, size * 0.44
    step = size * 0.16  # diagonal offset between successive cards
    x0, y0 = size * 0.08, size * 0.1

    # (fill, stroke) from back card to front card; front is drawn last
    # (least offset -> topmost, top-left-most) so it sits fully on top
    # and unobscured, with the back two peeking out below-right of it.
    layers = [
        (QColor("#c7ccd4"), QColor("#9aa0ab")),  # back
        (QColor("#e6e8ec"), QColor("#aab0ba")),  # middle
        (QColor("#ffffff"), QColor("#6d6d76")),  # front (face card)
    ]
    for back_to_front_index, (fill, stroke) in enumerate(layers):
        offset = step * (len(layers) - 1 - back_to_front_index)
        rect = QRectF(x0 + offset, y0 + offset, card_w, card_h)
        painter.setBrush(fill)
        pen = QPen(stroke)
        pen.setWidthF(1.1)
        painter.setPen(pen)
        painter.drawRoundedRect(rect, 2, 2)

    painter.end()
    return QIcon(pixmap)
