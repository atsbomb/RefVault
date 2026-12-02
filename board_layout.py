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
Pure layout helpers for the collection mood board (no Qt, no database).

Scene units: every image is drawn with its LONG side equal to BASE units
at scale 1.0, so an item's on-board size is fully described by
(aspect ratio, scale). Positions are the item's CENTRE; y grows downward.
"""
from __future__ import annotations

import math

BASE = 300.0     # long side, in scene units, of an item at scale 1.0
GAP = 28.0       # spacing between auto-placed items
MIN_SCALE = 0.03
MAX_SCALE = 40.0


def display_size(aspect: float, scale: float = 1.0) -> tuple[float, float]:
    aspect = aspect if aspect and aspect > 0 else 1.0
    if aspect >= 1.0:
        w, h = BASE, BASE / aspect
    else:
        w, h = BASE * aspect, BASE
    return w * scale, h * scale


def clamp_scale(s: float) -> float:
    return max(MIN_SCALE, min(MAX_SCALE, s))


def shelf_pack(
    items: list[tuple[str, float]], origin_x: float, origin_y: float,
    target_width: float,
) -> dict[str, tuple[float, float]]:
    """Packs (id, aspect) items left-to-right in rows ("shelves") starting
    at the given top-left origin, wrapping when a row would exceed
    target_width. Returns {id: (centre_x, centre_y)}. Items keep their
    natural size, so nothing overlaps; rows are vertically centred."""
    placed: dict[str, tuple[float, float]] = {}
    row: list[tuple[str, float, float]] = []   # id, w, h
    x = 0.0
    y = origin_y

    def flush():
        nonlocal y, row, x
        if not row:
            return
        row_h = max(h for _i, _w, h in row)
        cx = origin_x
        for mid, w, h in row:
            placed[mid] = (cx + w / 2, y + row_h / 2)
            cx += w + GAP
        y += row_h + GAP
        row, x = [], 0.0

    for mid, aspect in items:
        w, h = display_size(aspect)
        if row and x + w > target_width:
            flush()
        row.append((mid, w, h))
        x += w + GAP
    flush()
    return placed


def default_width(count: int) -> float:
    """A roughly landscape overall shape for `count` items."""
    return max(BASE * 2, math.sqrt(max(1, count)) * (BASE + GAP) * 1.6)
