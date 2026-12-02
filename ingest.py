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
Background ingestion. Each item (a local file, a remote URL dragged in
from a browser, or raw image bytes dragged/pasted in directly) gets one
worker on the shared QThreadPool. All three workers funnel through the
same `ingest_bytes()` core: hash -> copy into storage/ (if new) ->
generate a 300px WebP thumbnail into cache/ (if new) -> return a plain
metadata dict.

Workers never touch the sqlite connection directly (see database.py
docstring) -- MainWindow listens for `file_processed` and calls
controller.insert_media() itself, on the GUI thread.
"""
from __future__ import annotations

import hashlib
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, UnidentifiedImageError
from PySide6.QtCore import QObject, QRunnable, Signal

from similar import dhash_from_file, to_signed
from extensions_config import (
    STATIC_IMAGE_EXTENSIONS, ANIMATED_IMAGE_EXTENSIONS, VIDEO_EXTENSIONS,
    PREVIEWABLE_EXTENSIONS,
)

THUMBNAIL_SIZE = (300, 300)

# --- Hover-scrub filmstrip (GIFs/videos only) --------------------------
# At import time we additionally sample SCRUB_FRAME_COUNT evenly-spaced
# frames (0%, 10%, 20%, ... 90% through the animation/clip -- not a
# smooth scrub, just enough steps that dragging the mouse across the
# tile in the grid feels like scrubbing a timeline) and pack them
# side-by-side into one horizontal sprite sheet, saved once per unique
# file hash next to the regular single-image cache/ thumbnail (see
# RefpackPaths.scrub_path in database.py). grid.py's ThumbnailDelegate
# slices the sheet by mouse-x-within-tile on hover; nothing about this
# touches the full-quality animation/video playback used by the
# QuickPreview popup (preview.py), which still decodes fresh on demand.
SCRUB_FRAME_COUNT = 10
SCRUB_FRAME_SIZE = (200, 200)
SCRUB_FRACTIONS = [i / SCRUB_FRAME_COUNT for i in range(SCRUB_FRAME_COUNT)]

# STATIC_IMAGE_EXTENSIONS / ANIMATED_IMAGE_EXTENSIONS / VIDEO_EXTENSIONS
# all come from extensions_config.py, which reads them
# out of media_extensions.json -- edit that file to add/remove supported
# extensions, no code change needed. See that module's docstring.
#
# Still images: Pillow opens these directly.
# Animated images: Pillow can open these too (multi-frame), but the
# ingest thumbnail only ever grabs the first frame; full playback of
# every frame happens in the QuickPreview popup only, see preview.py.
# Video: not readable by Pillow at all. Handled by _make_video_thumbnail()
# below, and played back via QMediaPlayer in preview.py's QuickPreview.

SUPPORTED_EXTENSIONS = PREVIEWABLE_EXTENSIONS  # kept for existing call sites

# Fallback for remote images/videos whose URL has no (or a misleading)
# file extension -- keyed by the response's Content-Type header.
_CONTENT_TYPE_EXTENSIONS = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/bmp": "bmp",
    "image/gif": "gif",
    "image/tiff": "tiff",
    "video/mp4": "mp4",
    "video/quicktime": "mov",
    "video/webm": "webm",
    "video/x-matroska": "mkv",
    "video/x-msvideo": "avi",
}


def guess_ext_from_content_type(content_type: str) -> str | None:
    return _CONTENT_TYPE_EXTENSIONS.get(content_type.split(";")[0].strip().lower())


def media_kind(ext: str) -> str:
    """Classifies a (lowercased, no-dot) file extension as "image",
    "gif", or "video". Used throughout the UI to decide how a given
    item should be previewed -- see preview.py."""
    ext = ext.lower().lstrip(".")
    if ext in VIDEO_EXTENSIONS:
        return "video"
    if ext in ANIMATED_IMAGE_EXTENSIONS:
        return "gif"
    return "image"


def _draw_placeholder_thumbnail(cache_path: Path):
    """Generic film-strip/play-triangle icon used as a video's cache/
    thumbnail when no real frame could be extracted (ffmpeg missing or
    the extraction failed) -- never leaves the grid showing nothing."""
    img = Image.new("RGB", THUMBNAIL_SIZE, (35, 35, 38))
    draw = ImageDraw.Draw(img)
    w, h = THUMBNAIL_SIZE
    draw.polygon(
        [(w * 0.40, h * 0.30), (w * 0.40, h * 0.70), (w * 0.66, h * 0.50)],
        fill=(210, 210, 210),
    )
    img.save(cache_path, "WEBP", quality=80)


def _probe_video_dimensions(storage_path: Path) -> tuple[int, int] | None:
    """Fast (no full decode) width/height lookup via ffprobe, used when
    the file's content is already deduplicated (cache/ thumbnail exists
    from a previous import of the same bytes) so a full frame-grab
    isn't needed just to fill in the record's width/height fields."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        result = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height",
             "-of", "csv=s=x:p=0", str(storage_path)],
            capture_output=True, text=True, timeout=15, check=True,
        )
        w_str, h_str = result.stdout.strip().split("x")
        return int(w_str), int(h_str)
    except Exception:
        return None


def _make_video_thumbnail(storage_path: Path, cache_path: Path) -> tuple[int, int]:
    """Best-effort real-frame thumbnail for a video file, via a locally
    installed `ffmpeg`/`ffprobe` (not bundled -- this is a plain
    subprocess call, so it silently no-ops if they're not on PATH).
    Falls back to a generic placeholder icon and unknown (0, 0)
    dimensions when unavailable or the extraction fails; this never
    raises, since a missing video thumbnail shouldn't block import.
    Only ever grabs a single still frame -- the full video is never
    read/decoded here, only later on actual user-initiated playback in
    the QuickPreview popup (see preview.py)."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg and not cache_path.exists():
        with tempfile.TemporaryDirectory() as tmp:
            frame_path = Path(tmp) / "frame.png"
            try:
                subprocess.run(
                    [ffmpeg, "-y", "-ss", "00:00:01", "-i", str(storage_path),
                     "-frames:v", "1", str(frame_path)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=20, check=True,
                )
                with Image.open(frame_path) as frame:
                    width, height = frame.size
                    thumb = frame.convert("RGB")
                    thumb.thumbnail(THUMBNAIL_SIZE)
                    thumb.save(cache_path, "WEBP", quality=80)
                    return width, height
            except Exception:
                pass  # fall through to placeholder below
    elif ffmpeg:
        # cache/ already has a thumbnail (this exact content was
        # imported before) -- a lightweight ffprobe call is enough to
        # still report real dimensions for this record.
        dims = _probe_video_dimensions(storage_path)
        if dims is not None:
            return dims

    if not cache_path.exists():
        _draw_placeholder_thumbnail(cache_path)
    return 0, 0


def _pad_scrub_frame(frame: Image.Image) -> Image.Image:
    """Fits one sampled frame into SCRUB_FRAME_SIZE preserving aspect
    ratio, centered on a transparent canvas. Every frame in a sprite
    sheet ends up the same fixed width this way, so grid.py's delegate
    can slice a given frame back out with plain index * frame-width
    arithmetic instead of needing to store per-frame layout metadata."""
    frame = frame.convert("RGBA")
    frame.thumbnail(SCRUB_FRAME_SIZE)
    canvas = Image.new("RGBA", SCRUB_FRAME_SIZE, (0, 0, 0, 0))
    x = (SCRUB_FRAME_SIZE[0] - frame.width) // 2
    y = (SCRUB_FRAME_SIZE[1] - frame.height) // 2
    canvas.paste(frame, (x, y), frame)
    return canvas


def _save_scrub_sprite(frames: list, sprite_path: Path) -> int:
    """Packs already-sampled frames into one horizontal sprite sheet.
    Returns the frame count actually written (0 if there weren't
    enough frames to make hover-scrubbing meaningful)."""
    if len(frames) < 2:
        return 0
    frame_w, frame_h = SCRUB_FRAME_SIZE
    sprite = Image.new("RGBA", (frame_w * len(frames), frame_h), (0, 0, 0, 0))
    for i, frame in enumerate(frames):
        sprite.paste(_pad_scrub_frame(frame), (i * frame_w, 0))
    sprite_path.parent.mkdir(parents=True, exist_ok=True)
    sprite.save(sprite_path, "WEBP", quality=75, method=4)
    return len(frames)


def _existing_scrub_frame_count(sprite_path: Path) -> int:
    """If this exact content (by hash) was already imported before, the
    scrub sprite may already exist on disk -- re-derive its frame count
    from its width instead of regenerating it."""
    try:
        with Image.open(sprite_path) as sprite:
            return sprite.width // SCRUB_FRAME_SIZE[0]
    except Exception:
        return 0


def _make_gif_scrub_sprite(storage_path: Path, sprite_path: Path) -> int:
    """Samples up to SCRUB_FRAME_COUNT frames evenly across the GIF's
    frame count (by index, at the same 0%/10%/20%... fractions as the
    video case below) into one sprite sheet. Only touches these few
    sampled frames -- like the ingest thumbnail above, this never
    decodes the GIF's *entire* animation; full playback only happens if
    the user opens the QuickPreview popup (preview.py)."""
    if sprite_path.exists():
        return _existing_scrub_frame_count(sprite_path)
    try:
        with Image.open(storage_path) as img:
            n_frames = getattr(img, "n_frames", 1)
            if n_frames <= 1:
                return 0
            frames = []
            for frac in SCRUB_FRACTIONS:
                idx = min(n_frames - 1, int(frac * n_frames))
                img.seek(idx)
                frames.append(img.copy())
            return _save_scrub_sprite(frames, sprite_path)
    except Exception:
        return 0  # a missing/failed scrub sprite is never fatal to import


def _probe_video_duration(storage_path: Path) -> float | None:
    """Fast ffprobe-only duration lookup (seconds), used to pick
    timestamps for the scrub sprite's sampled frames below."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        result = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=s=x:p=0", str(storage_path)],
            capture_output=True, text=True, timeout=15, check=True,
        )
        duration = float(result.stdout.strip())
        return duration if duration > 0 else None
    except Exception:
        return None


def _make_video_scrub_sprite(storage_path: Path, sprite_path: Path) -> int:
    """Grabs up to SCRUB_FRAME_COUNT still frames spread across the
    video's duration -- 0%, 10%, 20%... by timestamp -- via ffmpeg, and
    packs them into one sprite sheet for the grid's hover-scrub
    preview. No-ops (returns 0, same as any still image) if
    ffmpeg/ffprobe aren't on PATH or the duration can't be determined --
    the item still imports fine with a plain static thumbnail, just
    without hover-scrub. Like _make_video_thumbnail above, this only
    ever reads a handful of still frames; the full video is never
    decoded here."""
    if sprite_path.exists():
        return _existing_scrub_frame_count(sprite_path)

    ffmpeg = shutil.which("ffmpeg")
    duration = _probe_video_duration(storage_path)
    if not ffmpeg or not duration:
        return 0

    frames = []
    with tempfile.TemporaryDirectory() as tmp:
        for i, frac in enumerate(SCRUB_FRACTIONS):
            # Nudge back slightly so the last sample doesn't land on/past
            # EOF, which some containers have no decodable frame at.
            timestamp = max(0.0, min(duration * frac, duration - 0.05))
            frame_path = Path(tmp) / f"frame_{i:02d}.png"
            try:
                subprocess.run(
                    [ffmpeg, "-y", "-ss", f"{timestamp:.3f}", "-i", str(storage_path),
                     "-frames:v", "1", str(frame_path)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=20, check=True,
                )
                with Image.open(frame_path) as frame:
                    frames.append(frame.convert("RGBA").copy())
            except Exception:
                continue  # a missing sample just means a slightly sparser sprite

    return _save_scrub_sprite(frames, sprite_path)


def regenerate_thumbnail(storage_path: Path, cache_path: Path, ext: str) -> bool:
    """Regenerates cache_path's thumbnail from storage_path, for the
    background self-check's thumbnail repair (self_heal.py). The caller is
    expected to have already removed the stale/broken cache file --
    every ingest-time helper this calls only ever *skips* work when
    cache_path already exists (see ingest_bytes above), which is
    exactly right at import time but would silently no-op a repair.

    Returns False if storage_path itself can't be read at all (nothing
    to regenerate a thumbnail from -- the source file is missing or
    corrupt); True otherwise, even if that just means falling back to
    a generic placeholder icon for an unreadable video."""
    ext = ext.lower().lstrip(".")
    if not storage_path.exists():
        return False
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    if ext in VIDEO_EXTENSIONS:
        _make_video_thumbnail(storage_path, cache_path)
        return True

    try:
        with Image.open(storage_path) as img:
            thumb = img.convert("RGBA") if img.mode not in ("RGB", "RGBA") else img.copy()
            thumb.thumbnail(THUMBNAIL_SIZE)
            thumb.save(cache_path, "WEBP", quality=80)
        return True
    except (UnidentifiedImageError, OSError):
        return False


class IngestWorkerSignals(QObject):
    file_processed = Signal(dict)   # metadata dict on success
    file_failed = Signal(str, str)  # (source description, error message)
    finished = Signal()


def ingest_bytes(
    data: bytes, original_filename: str, ext: str, refpack_paths,
) -> dict:
    """Core of ingestion, shared by every worker below: hash the bytes,
    copy into storage/ (dedup by hash) and generate a cache/ thumbnail,
    then return the metadata dict MainWindow inserts into the DB."""
    ext = ext.lower().lstrip(".")
    if ext not in PREVIEWABLE_EXTENSIONS:
        raise ValueError(f"Unsupported file type: .{ext}")

    file_hash = hashlib.sha256(data).hexdigest()

    storage_path = refpack_paths.storage_path(file_hash, ext)
    cache_path = refpack_paths.cache_path(file_hash)
    storage_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    if not storage_path.exists():
        storage_path.write_bytes(data)

    scrub_frame_count = 0
    phash = None  # perceptual hash for near-duplicate detection (stills/GIFs only)

    if ext in VIDEO_EXTENSIONS:
        # Pillow can't open video containers at all -- thumbnail/
        # dimensions come from ffmpeg/ffprobe if available, or a
        # generic placeholder otherwise. Either way this only ever
        # touches a single still frame at import time; the actual
        # movie file itself isn't read again until the user explicitly
        # asks to play it (see preview.py).
        width, height = _make_video_thumbnail(storage_path, cache_path)
        scrub_frame_count = _make_video_scrub_sprite(
            storage_path, refpack_paths.scrub_path(file_hash)
        )
    else:
        # Static images and GIFs both go through Pillow. For GIFs,
        # Image.open() only decodes the first frame unless you .seek()
        # further in, so this thumbnail step never touches the rest of
        # the animation -- full-frame playback happens later, only if
        # the user opens the QuickPreview popup (preview.py).
        try:
            with Image.open(storage_path) as img:
                width, height = img.size
                if not cache_path.exists():
                    thumb = img.convert("RGBA") if img.mode not in ("RGB", "RGBA") else img.copy()
                    thumb.thumbnail(THUMBNAIL_SIZE)
                    thumb.save(cache_path, "WEBP", quality=80)
                if ext in ANIMATED_IMAGE_EXTENSIONS:
                    scrub_frame_count = _make_gif_scrub_sprite(
                        storage_path, refpack_paths.scrub_path(file_hash)
                    )
        except UnidentifiedImageError as exc:
            # Roll back the copy so we don't leave orphaned bad files
            storage_path.unlink(missing_ok=True)
            raise ValueError(f"Not a readable image: {exc}") from exc
        # Hashed from the saved thumbnail (not the original) so imports
        # and the later backfill of older items agree bit-for-bit. A
        # failure just means "no hash" -- never a failed import.
        phash = dhash_from_file(cache_path)
        if phash is not None:
            # Signed 64-bit: the record travels through a Qt Signal(dict),
            # which can't carry integers above 2**63 (they overflow).
            phash = to_signed(phash)

    return {
        "id": file_hash,
        "original_filename": original_filename,
        "file_ext": ext,
        "file_size": len(data),
        "width": width,
        "height": height,
        "aspect_ratio": (width / height) if height > 0 else 1.0,
        "scrub_frame_count": scrub_frame_count,
        "phash": phash,
    }


class IngestWorker(QRunnable):
    """Ingests a file already on local disk (File > Import…, or a
    drag-drop of local files/folders)."""

    def __init__(
        self, file_path: Path, refpack_paths, folder_tag: str | None = None,
    ):
        super().__init__()
        self.file_path = Path(file_path)
        self.refpack_paths = refpack_paths
        # Name of the folder this file was imported from (see main.py's
        # _folder_name_tags()), carried through to the emitted record so
        # MainWindow can auto-tag the item once inserted. Set here at
        # construction time -- like file_path/refpack_paths above --
        # rather than attached after the fact, since it needs to survive
        # onto a background QThreadPool thread.
        self.folder_tag = folder_tag
        self.signals = IngestWorkerSignals()
        self.setAutoDelete(True)

    def run(self):
        try:
            self._run()
        except Exception as exc:  # noqa: BLE001 - surface any failure to UI
            self.signals.file_failed.emit(str(self.file_path), str(exc))
        finally:
            self.signals.finished.emit()

    def _run(self):
        ext = self.file_path.suffix.lower().lstrip(".")
        data = self.file_path.read_bytes()
        record = ingest_bytes(data, self.file_path.name, ext, self.refpack_paths)
        record["folder_tag"] = self.folder_tag
        self.signals.file_processed.emit(record)


class UrlIngestWorker(QRunnable):
    """Downloads a remote image -- e.g. one dragged straight out of a
    Chrome tab, where the drop only carries the image's URL rather than
    any local file -- and ingests it the same way a local file would
    be. Also transparently handles `data:` URIs (some pages lazy-load
    or inline small images that way)."""

    def __init__(self, url: str, refpack_paths):
        super().__init__()
        self.url = url
        self.refpack_paths = refpack_paths
        self.signals = IngestWorkerSignals()
        self.setAutoDelete(True)

    def run(self):
        try:
            self._run()
        except Exception as exc:  # noqa: BLE001 - surface any failure to UI
            self.signals.file_failed.emit(self.url, str(exc))
        finally:
            self.signals.finished.emit()

    def _run(self):
        import urllib.request
        from urllib.parse import unquote, urlparse

        request = urllib.request.Request(
            self.url,
            headers={
                # Some sites reject requests with no/odd User-Agent.
                "User-Agent": "Mozilla/5.0 (compatible; RefVault/1.0)",
                "Accept": "image/*,*/*;q=0.8",
            },
        )
        with urllib.request.urlopen(request, timeout=20) as resp:
            content_type = resp.headers.get("Content-Type", "")
            data = resp.read()

        parsed = urlparse(self.url)
        name = unquote(Path(parsed.path).name) or "image"
        ext = Path(name).suffix.lower().lstrip(".")
        if ext not in SUPPORTED_EXTENSIONS:
            guessed = guess_ext_from_content_type(content_type)
            if guessed is None:
                raise ValueError(
                    f"Unrecognized image type ({content_type or 'unknown content type'})"
                )
            ext = guessed
            name = f"{Path(name).stem or 'image'}.{ext}"

        record = ingest_bytes(data, name, ext, self.refpack_paths)
        self.signals.file_processed.emit(record)


class ImageDataIngestWorker(QRunnable):
    """Ingests raw already-decoded image bytes -- used when a drop
    carries actual pixel data (QMimeData.hasImage()) rather than a file
    path or URL, e.g. some apps' "copy image" drags."""

    def __init__(self, data: bytes, ext: str, refpack_paths, filename_hint: str = "pasted-image"):
        super().__init__()
        self.data = data
        self.ext = ext
        self.refpack_paths = refpack_paths
        self.filename_hint = filename_hint
        self.signals = IngestWorkerSignals()
        self.setAutoDelete(True)

    def run(self):
        try:
            self._run()
        except Exception as exc:  # noqa: BLE001 - surface any failure to UI
            self.signals.file_failed.emit(self.filename_hint, str(exc))
        finally:
            self.signals.finished.emit()

    def _run(self):
        record = ingest_bytes(
            self.data, f"{self.filename_hint}.{self.ext}", self.ext, self.refpack_paths
        )
        self.signals.file_processed.emit(record)


def iter_supported_files(root: Path):
    """Recursively yields supported image/gif/video files under root."""
    root = Path(root)
    if root.is_file():
        if root.suffix.lower().lstrip(".") in PREVIEWABLE_EXTENSIONS:
            yield root
        return
    for p in root.rglob("*"):
        if p.is_file() and p.suffix.lower().lstrip(".") in PREVIEWABLE_EXTENSIONS:
            yield p
