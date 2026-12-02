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
Shared light theme applied app-wide via QApplication.setStyleSheet().

Compact, flat, low-chrome look: bars sit flush against the window (a
hairline border only where they meet the rest of the UI) instead of
being wrapped in a rounded floating "card", buttons/inputs use small
corner radii rather than full pill shapes, and padding/margins across
the app are kept tight. This module is the one place those
colors/shapes live so every widget stays visually consistent -- see
ACCENT / CANVAS_BG below if another module (e.g. grid.py's thumbnail
delegate, which paints directly rather than through Qt Style Sheets)
needs to match a color.

Two custom objectNames opt specific widgets into non-default look:
  - objectName("topBar") -- the flat bar in main.py (vault switcher +
    import actions). The thumbnail size slider now lives inside the
    QStatusBar itself (as a permanent widget) rather than its own bar,
    so it's styled by the QStatusBar rule below instead.
  - objectName("primaryButton") -- the single bold/dark button for the
    primary action in a bar (currently "Import Files…").
  - objectName("vSep") -- a thin vertical divider line inside a bar.
"""
from __future__ import annotations

from PySide6.QtWidgets import QApplication

# Exposed for non-QSS consumers (QPainter-based painting can't read a
# stylesheet) that need to match this palette -- currently grid.py's
# ThumbnailDelegate (tile background + selection ring color).
CANVAS_BG = "#f4f4f6"
TILE_BG = "#e9e9ec"
ACCENT = "#2f6feb"
FAVORITE = "#f0a020"
MUTED_TEXT = "#6d6d76"

_QSS = """
QWidget {
    background: #f4f4f6;
    color: #1f1f23;
    font-size: 10.5pt;
}

QLabel {
    background: transparent;
}

/* ---------- Flat bar (top toolbar) ---------- */
/* No card/pill wrapper -- just a hairline where the bar meets the
   rest of the UI, so it reads as part of the window chrome rather
   than a floating panel. */
QWidget#topBar {
    background: #f4f4f6;
    border: none;
    border-bottom: 1px solid #e3e3e8;
}

/* ---------- Toolbar-style buttons ---------- */
QToolButton {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 4px;
    padding: 3px 8px;
}
QToolButton:hover {
    background: #e9eaee;
    border: 1px solid #dcdde2;
}
QToolButton:pressed {
    background: #dfe1e6;
}
QToolButton:checked {
    background: #dfe1e6;
    border: 1px solid #c9cbd2;
    font-weight: 600;
}
QToolButton::menu-indicator {
    image: none;
    width: 0px;
}

QToolButton#primaryButton {
    background: #17181c;
    color: #ffffff;
    border: 1px solid #17181c;
    border-radius: 4px;
    padding: 4px 10px;
    font-weight: 600;
}
QToolButton#primaryButton:hover {
    background: #000000;
    border: 1px solid #000000;
}
QToolButton#primaryButton:pressed {
    background: #000000;
}
QToolButton#primaryButton:disabled {
    background: #d3d4d9;
    color: #9a9aa2;
    border: 1px solid #d3d4d9;
}

QFrame#vSep {
    background: #e3e3e8;
    max-width: 1px;
    min-width: 1px;
    border: none;
}

/* ---------- Sliders ---------- */
QSlider::groove:horizontal {
    height: 3px;
    background: #e1e2e6;
    border-radius: 1px;
}
QSlider::sub-page:horizontal {
    background: #b9bcc4;
    border-radius: 1px;
}
QSlider::handle:horizontal {
    background: #ffffff;
    border: 1px solid #cfd0d5;
    width: 13px;
    height: 13px;
    margin: -5px 0;
    border-radius: 7px;
}
QSlider::handle:horizontal:hover {
    border: 1px solid #2f6feb;
}

/* ---------- Sidebar tag tree ---------- */
QTreeWidget {
    background: #ffffff;
    border: 1px solid #e3e3e8;
    border-radius: 4px;
    outline: 0;
    padding: 2px;
    show-decoration-selected: 0;
}
QTreeWidget::item {
    padding: 2px 4px;
    border-radius: 3px;
}
QTreeWidget::item:hover {
    background: #f0f1f4;
}
QTreeWidget::item:selected {
    background: #e7effe;
    color: #1f1f23;
}

QCheckBox {
    padding: 2px;
    color: #45454c;
}

/* ---------- Inputs ---------- */
QLineEdit {
    background: #ffffff;
    border: 1px solid #dcdde2;
    border-radius: 4px;
    padding: 4px 7px;
}
QLineEdit:focus {
    border: 1px solid #2f6feb;
}

/* ---------- Menus ---------- */
QMenu {
    background: #ffffff;
    border: 1px solid #e3e3e8;
    border-radius: 4px;
    padding: 2px;
}
QMenu::item {
    padding: 4px 16px;
    border-radius: 3px;
}
QMenu::item:selected {
    background: #e7effe;
}
QMenu::separator {
    height: 1px;
    background: #e3e3e8;
    margin: 3px 4px;
}

/* ---------- Thumbnail grid viewport ---------- */
QListView {
    background: #f4f4f6;
    border: none;
}

QStatusBar {
    background: #f4f4f6;
    border-top: 1px solid #e3e3e8;
    color: #6d6d76;
}

QSplitter::handle {
    background: #f4f4f6;
    width: 5px;
}

/* ---------- Plain buttons (dialogs, WelcomeWindow) ---------- */
QPushButton {
    background: #ffffff;
    border: 1px solid #dcdde2;
    border-radius: 4px;
    padding: 4px 10px;
}
QPushButton:hover {
    background: #f0f1f4;
}
QPushButton:pressed {
    background: #e6e8ec;
}
QPushButton:default {
    background: #17181c;
    color: #ffffff;
    border: 1px solid #17181c;
}
QPushButton:default:hover {
    background: #000000;
}

QListWidget {
    background: #ffffff;
    border: 1px solid #e3e3e8;
    border-radius: 4px;
}
QListWidget::item {
    padding: 4px 6px;
    border-radius: 3px;
}
QListWidget::item:selected {
    background: #e7effe;
    color: #1f1f23;
}

/* ---------- Scroll bars ---------- */
/* Flat/thin, matches the rest of the theme instead of falling back to
   the OS default -- applies to every QAbstractScrollArea (grid view,
   tag tree, preview, etc). */
QScrollBar:vertical {
    background: transparent;
    width: 12px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background: #c7c8ce;
    border-radius: 5px;
    min-height: 24px;
    margin: 2px 3px;
}
QScrollBar::handle:vertical:hover {
    background: #aeb0b8;
}
QScrollBar::handle:vertical:pressed {
    background: #9a9ca4;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
    background: none;
    border: none;
}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    background: none;
}

QScrollBar:horizontal {
    background: transparent;
    height: 12px;
    margin: 0;
}
QScrollBar::handle:horizontal {
    background: #c7c8ce;
    border-radius: 5px;
    min-width: 24px;
    margin: 3px 2px;
}
QScrollBar::handle:horizontal:hover {
    background: #aeb0b8;
}
QScrollBar::handle:horizontal:pressed {
    background: #9a9ca4;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0px;
    background: none;
    border: none;
}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {
    background: none;
}
"""


def apply_theme(app: QApplication):
    """Call once, right after constructing the QApplication."""
    app.setStyle("Fusion")
    app.setStyleSheet(_QSS)
