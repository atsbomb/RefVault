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
Loads the image/GIF/video extension lists from media_extensions.json
(same directory as this file) so they're hand-editable without touching
code -- add a new image format or a new video container by editing that
file, no code change or migration needed.

Falls back to these hardcoded defaults if the JSON is missing, unreadable,
or malformed, so a bad hand-edit degrades gracefully instead of crashing
the app on startup.
"""
from __future__ import annotations

import json
from pathlib import Path

_CONFIG_PATH = Path(__file__).resolve().parent / "media_extensions.json"

_DEFAULT_STATIC_IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "webp", "bmp", "tif", "tiff"}
_DEFAULT_ANIMATED_IMAGE_EXTENSIONS = {"gif"}
_DEFAULT_VIDEO_EXTENSIONS = {"mp4", "mov", "webm", "mkv", "avi", "m4v"}


def _clean(values) -> set[str]:
    return {str(v).strip().lower().lstrip(".") for v in values if str(v).strip()}


def _load():
    try:
        raw = json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
        previewable = raw["previewable"]
        static_image = _clean(previewable["image"])
        animated_image = _clean(previewable["gif"])
        video = _clean(previewable["video"])
        # A malformed file that parses but comes back empty is still a
        # mistake worth falling back on -- an empty previewable set
        # would make every single import fail.
        if not (static_image and video):
            raise ValueError("media_extensions.json has an empty required list")
        return static_image, animated_image, video
    except Exception:
        return (
            set(_DEFAULT_STATIC_IMAGE_EXTENSIONS),
            set(_DEFAULT_ANIMATED_IMAGE_EXTENSIONS),
            set(_DEFAULT_VIDEO_EXTENSIONS),
        )


STATIC_IMAGE_EXTENSIONS, ANIMATED_IMAGE_EXTENSIONS, VIDEO_EXTENSIONS = _load()

# Every extension RefVault can preview directly.
PREVIEWABLE_EXTENSIONS = STATIC_IMAGE_EXTENSIONS | ANIMATED_IMAGE_EXTENSIONS | VIDEO_EXTENSIONS
