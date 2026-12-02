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
Near-duplicate detection: perceptual "difference hash" (dHash) + grouping.

A dHash is a 64-bit fingerprint of an image's coarse light/dark gradient
(shrink to 9x8 grayscale, record whether each pixel is brighter than its
right-hand neighbour). Resized, re-compressed, re-saved or lightly
colour-adjusted copies of the same picture land within a few bits of each
other; unrelated pictures differ by ~32 bits on average.

Hashes are computed from the 300px thumbnail already in cache/ -- the
original (possibly huge) file is never read for this.

Not detected (by design, to keep false positives low): crops, rotations,
mirrored copies, and videos (a single video frame is a poor fingerprint).

Pure Python + Pillow, no Qt, so it's testable on its own.
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Iterable

from PIL import Image

HASH_ALGO = 1          # bump if the hash recipe ever changes (forces recompute)
HASH_BITS = 64
FLAT_RANGE_THRESHOLD = 8   # grayscale max-min below this => blank/flat, not hashable

# Hamming-distance presets offered in the UI.
SENSITIVITY = {"strict": 3, "normal": 6, "loose": 8}
# Items whose aspect ratios differ by more than this fraction can't be
# the same picture (resizing preserves aspect), which removes most
# coincidental matches.
ASPECT_TOLERANCE = 0.10


def dhash_from_image(img: Image.Image) -> int | None:
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
        bg.alpha_composite(img)
        img = bg
    gray = img.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    px = list(gray.getdata())
    if max(px) - min(px) < FLAT_RANGE_THRESHOLD:
        return None
    bits = 0
    for row in range(8):
        base = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if px[base + col] > px[base + col + 1] else 0)
    return bits


def dhash_from_file(path: Path) -> int | None:
    try:
        with Image.open(path) as img:
            img.load()
            return dhash_from_image(img)
    except Exception:
        return None


# SQLite INTEGER is signed 64-bit; keep the hash round-trippable.
def to_signed(h: int) -> int:
    return h - (1 << 64) if h >= (1 << 63) else h


def to_unsigned(h: int) -> int:
    return h + (1 << 64) if h < 0 else h


def hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def find_groups(
    items: Iterable[tuple[str, int, float]], max_distance: int,
    should_cancel: Callable[[], bool] | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> list[list[str]]:
    """items: (media_id, unsigned 64-bit hash, aspect_ratio).
    Returns groups (size >= 2) of ids that are transitively within
    `max_distance` bits of each other and of compatible aspect ratio.

    Candidate pairs come from the pigeonhole principle: split the hash
    into max_distance+1 chunks; two hashes within max_distance bits must
    agree exactly on at least one chunk, so only items sharing a chunk
    value are ever compared -- far fewer than all pairs. Returns [] if
    cancelled."""
    items = list(items)
    n = len(items)
    if n < 2:
        return []
    chunks = max(1, max_distance + 1)
    # Chunk boundaries covering all 64 bits as evenly as possible.
    bounds = [(i * HASH_BITS) // chunks for i in range(chunks + 1)]
    buckets: list[dict[int, list[int]]] = [dict() for _ in range(chunks)]
    for idx, (_mid, h, _ar) in enumerate(items):
        for c in range(chunks):
            lo, hi = bounds[c], bounds[c + 1]
            key = (h >> lo) & ((1 << (hi - lo)) - 1)
            buckets[c].setdefault(key, []).append(idx)

    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, (_mid, h, ar) in enumerate(items):
        if should_cancel and i % 256 == 0 and should_cancel():
            return []
        if progress and i % 256 == 0:
            progress(i, n)
        seen: set[int] = set()
        for c in range(chunks):
            lo, hi = bounds[c], bounds[c + 1]
            key = (h >> lo) & ((1 << (hi - lo)) - 1)
            for j in buckets[c][key]:
                if j <= i or j in seen:
                    continue
                seen.add(j)
                h2, ar2 = items[j][1], items[j][2]
                if (h ^ h2).bit_count() > max_distance:
                    continue
                if ar > 0 and ar2 > 0 and abs(ar - ar2) / max(ar, ar2) > ASPECT_TOLERANCE:
                    continue
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri

    groups: dict[int, list[str]] = {}
    for idx, (mid, _h, _ar) in enumerate(items):
        groups.setdefault(find(idx), []).append(mid)
    if progress:
        progress(n, n)
    return [g for g in groups.values() if len(g) > 1]


def pick_keeper(rows: list[dict]) -> str:
    """Best copy to keep: most pixels, then biggest file, then most
    starred, then oldest import. Deterministic."""
    def score(r):
        return (r["width"] * r["height"], r["file_size"], r.get("star", 0),
                -_date_key(r.get("date_added")), r["id"])
    return max(rows, key=score)["id"]


def _date_key(s) -> float:
    import datetime
    try:
        return datetime.datetime.fromisoformat(str(s)).timestamp()
    except Exception:
        return 0.0
