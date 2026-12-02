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
MainWindow mixin: file/URL/clipboard/drag-drop ingest orchestration --
the "get media into the vault" half of MainWindow. Split out of
main.py to keep MainWindow itself from growing into a single
do-everything class; see _IngestMixin's use in main.py for how the
pieces fit back together.
"""
from __future__ import annotations

import re
from pathlib import Path

from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from ingest import (
    IngestWorker, ImageDataIngestWorker, UrlIngestWorker,
    iter_supported_files,
    media_kind, STATIC_IMAGE_EXTENSIONS, ANIMATED_IMAGE_EXTENSIONS, VIDEO_EXTENSIONS,
)


class _IngestMixin:
    """File-dialog, URL, clipboard, and drag-and-drop import paths, all
    funneling into _queue_ingest_jobs()/the shared ingest worker queue.
    Mixed into MainWindow; every `self.*` reference below resolves
    against attributes MainWindow.__init__/_build_ui set up (self.controller,
    self.status_bar, self.threadpool, self.ingest_queue, etc)."""

    def import_files_dialog(self):
        image_globs = " ".join(f"*.{e}" for e in sorted(STATIC_IMAGE_EXTENSIONS))
        gif_globs = " ".join(f"*.{e}" for e in sorted(ANIMATED_IMAGE_EXTENSIONS))
        video_globs = " ".join(f"*.{e}" for e in sorted(VIDEO_EXTENSIONS))
        all_globs = " ".join([image_globs, gif_globs, video_globs])
        filters = ";;".join([
            f"All Supported ({all_globs})",
            f"Images ({image_globs})",
            f"GIFs ({gif_globs})",
            f"Videos ({video_globs})",
        ])
        files, _ = QFileDialog.getOpenFileNames(
            self, "Import Reference Files", str(Path.home()), filters,
        )
        if files:
            self._start_ingest([Path(f) for f in files])

    def import_folder_dialog(self):
        folder = QFileDialog.getExistingDirectory(self, "Import Folder", str(Path.home()))
        if folder:
            files = list(iter_supported_files(Path(folder)))
            self._start_ingest(files, folder_tags=self._folder_name_tags(files))

    @staticmethod
    def _folder_name_tags(files: list[Path]) -> dict[Path, str]:
        """Maps each file to a tag named after its immediate containing
        folder, so importing a folder tree with e.g. "Characters/" and
        "Environments/" subfolders auto-tags each image with the name of
        whichever subfolder it actually came from -- handy for bulk
        imports across many folders where tagging by hand afterward
        would otherwise be tedious."""
        return {f: f.parent.name for f in files if f.parent.name}

    def _begin_ingest_batch_if_needed(self):
        """Resets per-batch tracking (errors/duplicates) exactly once at
        the start of a fresh batch --
        guarded on _pending_ingest_count so that a single user action
        chaining multiple start_*() calls (e.g. _ingest_mime_data calling
        both _start_ingest for local files and _start_url_ingest for
        remote URLs off one drop) accumulates into the same batch
        instead of each call wiping what the previous one just added.
        Called at the top of every start_*() method below."""
        if self._pending_ingest_count == 0:
            self._ingest_errors.clear()
            self._ingest_duplicates.clear()
            self._ingest_new_ids = []
            self._ingest_done = 0

    def _start_ingest(self, files: list[Path], folder_tags: dict[Path, str] | None = None):
        if not files:
            self.status_bar.showMessage("No supported image/GIF/video files found.")
            return
        self._begin_ingest_batch_if_needed()
        folder_tags = folder_tags or {}

        # De-dup (e.g. a file dropped directly and also found inside a
        # dropped folder), keeping order.
        unique: dict[Path, Path] = {}
        for f in files:
            unique.setdefault(Path(f).resolve(), Path(f))
        worker_factories = [
            lambda f=f: IngestWorker(f, self.controller.paths, folder_tags.get(f))
            for f in unique.values()
        ]

        if not worker_factories:
            self.status_bar.showMessage("No supported image/GIF/video files found.")
            return

        self._queue_ingest_jobs(worker_factories, verb="Importing")

    def _start_url_ingest(self, urls: list[str]):
        """Downloads image(s) referenced by URL -- the typical case
        when an image is dragged straight out of a browser tab, since
        the browser only hands over where the image lives, not a local
        file."""
        urls = list(dict.fromkeys(urls))  # de-dup, keep order
        if not urls:
            return
        self._begin_ingest_batch_if_needed()
        self._queue_ingest_jobs(
            [lambda u=u: UrlIngestWorker(u, self.controller.paths) for u in urls],
            verb="Downloading",
        )

    def _start_image_data_ingest(self, image):
        """Ingests raw pixel data carried directly in the drop (rather
        than a file path or URL) -- e.g. some apps' image drags."""
        if image is None or image.isNull():
            self.status_bar.showMessage("Dropped data did not contain a usable image.")
            return
        self._begin_ingest_batch_if_needed()
        buffer = QBuffer()
        buffer.open(QIODevice.WriteOnly)
        image.save(buffer, "PNG")
        data = bytes(buffer.data())
        buffer.close()
        self._queue_ingest_jobs(
            [lambda: ImageDataIngestWorker(data, "png", self.controller.paths)],
            verb="Importing",
        )

    def _queue_ingest_jobs(self, worker_factories: list, verb: str):
        self._pending_ingest_count += len(worker_factories)
        self.status_bar.showMessage(
            f"{verb} {self._ingest_done} / {self._pending_ingest_count}…"
        )
        for factory in worker_factories:
            worker = factory()
            # Deliberately a plain bound-method connection (not a
            # per-worker lambda/closure) -- connecting a lambda here is
            # unreliable with a QThreadPool of more than a handful of
            # queued jobs: without a QObject bound method for Qt to tie
            # the connection's lifetime to, a still-queued (not yet
            # running) worker can be garbage-collected before its turn
            # comes up, silently dropping that file from the import.
            # Any per-file data (e.g. the folder auto-tag) rides along
            # inside the emitted record itself instead -- see
            # IngestWorker.folder_tag / _run() in ingest.py.
            worker.signals.file_processed.connect(self._on_file_processed)
            worker.signals.file_failed.connect(self._on_file_failed)
            worker.signals.finished.connect(self._on_ingest_progress)
            self.thread_pool.start(worker)

    def _on_file_processed(self, record: dict):
        # record["id"] is a content hash (see ingest.py), so an existing
        # row with the same id means this exact image is already in the
        # vault -- possibly under a different filename. insert_media()'s
        # INSERT OR IGNORE would already no-op for it silently; checked
        # explicitly here instead so the duplicate can be surfaced to the
        # user rather than just quietly vanishing.
        folder_tag = record.pop("folder_tag", None)
        if self.controller.media_exists(record["id"]):
            self._ingest_duplicates.append(record["original_filename"])
            return
        self.controller.insert_media(record)
        self._ingest_new_ids.append(record["id"])
        if folder_tag:
            # Auto-tag from the folder import feature -- see
            # _folder_name_tags().
            self.controller.batch_tag_media([record["id"]], [folder_tag], [])
        # Only append to the live grid if it matches the current filter;
        # simplest correct approach is to re-run search once the whole
        # batch finishes (see _on_ingest_progress), so nothing to do here.

    def _on_file_failed(self, file_path: str, error: str):
        self._ingest_errors.append(f"{Path(file_path).name}: {error}")

    def _on_ingest_progress(self):
        self._ingest_done += 1
        self.status_bar.showMessage(
            f"Importing {self._ingest_done} / {self._pending_ingest_count}…"
        )
        if self._ingest_done >= self._pending_ingest_count:
            self._pending_ingest_count = 0
            self.run_search()
            self.refresh_sidebar()
            if self._ingest_errors:
                self.status_bar.showMessage(
                    f"Import finished with {len(self._ingest_errors)} error(s). "
                    f"First: {self._ingest_errors[0]}"
                )
            else:
                self.status_bar.showMessage("Import complete.")
            # Shown after the whole batch settles (rather than per-file)
            # so importing a folder full of dupes doesn't pop a dialog
            # for every single one -- same reasoning as the errors above.
            self._maybe_show_ingest_issue_summary()
            # Near-duplicates of what's already in the vault (the exact
            # kind is caught above). Runs off-thread, only speaks up if
            # it finds something, and never delays the import itself.
            self._check_imports_for_similar(self._ingest_new_ids)

    def _maybe_show_ingest_issue_summary(self):
        """One combined dialog covering everything from this batch that
        wasn't a plain successful import (currently: duplicates,
        matched by content)."""
        sections = []
        if self._ingest_duplicates:
            sections.append(self._format_ingest_issue_section(
                f"{len(self._ingest_duplicates)} file(s) already exist in this vault "
                f"(matched by content, not filename) and were not imported again:",
                self._ingest_duplicates,
            ))
        if not sections:
            return
        QMessageBox.warning(self, "Import Summary", "\n\n".join(sections))

    @staticmethod
    def _format_ingest_issue_section(heading: str, names: list[str]) -> str:
        preview = "\n".join(f"• {Path(n).name}" for n in names[:15])
        if len(names) > 15:
            preview += f"\n… and {len(names) - 15} more"
        return f"{heading}\n{preview}"


    # ---------------------------------------------------- drag & drop

    def dragEnterEvent(self, event):
        md = event.mimeData()
        if md.hasUrls() or md.hasImage() or self._html_image_urls(md):
            event.acceptProposedAction()

    def dragMoveEvent(self, event):
        event.acceptProposedAction()

    def dropEvent(self, event):
        self._ingest_mime_data(event.mimeData(), source_label="dropped data")

    def _ingest_mime_data(self, md, source_label: str = "dropped data"):
        """Shared by dropEvent and paste_from_clipboard -- both hand us
        a QMimeData and want the same "figure out what's actually in
        here and ingest it" treatment: local file/folder paths, remote
        image URLs (including the Chrome-html-snippet fallback), or
        raw already-decoded pixel data. source_label only affects the
        wording of the final "nothing found" status message so it
        reads correctly for either a drop or a paste."""
        local_paths: list[Path] = []
        remote_urls: list[str] = []

        for u in md.urls():
            if u.isLocalFile():
                local_paths.append(Path(u.toLocalFile()))
            elif u.scheme() in ("http", "https", "data"):
                remote_urls.append(u.toString())

        if not local_paths and not remote_urls:
            # Chrome (notably on Linux) sometimes drags/copies an image
            # without putting a proper QUrl on the clipboard at all --
            # only a text/html snippet containing the <img> tag. Scrape
            # the src out of that as a fallback.
            remote_urls.extend(self._html_image_urls(md))

        files: list[Path] = []
        folder_tags: dict[Path, str] = {}
        for p in local_paths:
            if p.is_dir():
                # Dropping a folder gets the same per-subfolder auto-tag
                # treatment as File > Import Folder… -- a loose file
                # dropped directly (not via a folder) gets no tag.
                sub_files = list(iter_supported_files(p))
                folder_tags.update(self._folder_name_tags(sub_files))
                files.extend(sub_files)
            else:
                files.extend(iter_supported_files(p))

        if files:
            self._start_ingest(files, folder_tags=folder_tags)
        if remote_urls:
            self._start_url_ingest(remote_urls)

        if not files and not remote_urls:
            if md.hasImage():
                self._start_image_data_ingest(md.imageData())
            else:
                self.status_bar.showMessage(f"Nothing draggable/importable found in {source_label}.")

    # ----------------------------------------------------- copy/paste

    def paste_from_clipboard(self):
        """Ctrl+V: pastes whatever image the system clipboard is
        currently holding as a new catalogued entry. Covers the usual
        sources -- an actual "Copy Image" from a browser or another
        app (raw pixel data), a copied image file from a file manager
        (a file:// URL), or a copied web image that only left behind
        an http(s) URL or an <img> tag -- by reusing the exact same
        mime-data handling dropEvent already does, just fed from the
        clipboard instead of a drop."""
        md = QApplication.clipboard().mimeData()
        if md is None or not (md.hasImage() or md.hasUrls() or self._html_image_urls(md)):
            self.status_bar.showMessage("Clipboard doesn't contain an image to paste.")
            return
        self._ingest_mime_data(md, source_label="the clipboard")

    def copy_selected_to_clipboard(self):
        """Ctrl+C: copies the (first) selected item's actual pixel data
        onto the system clipboard, so it can be pasted straight into
        another app like Oekaki or Photoshop -- not just a file path,
        which most image editors' paste doesn't accept."""
        ids = self._selected_ids()
        if not ids:
            self.status_bar.showMessage("Select an item to copy first.")
            return
        row = self._row_for_id(ids[0])
        if row is None:
            return
        if media_kind(row["file_ext"]) == "video":
            self.status_bar.showMessage("Can't copy a video to the clipboard as an image.")
            return
        file_path = self.controller.paths.storage_path(row["id"], row["file_ext"])
        image = QImage(str(file_path))
        if image.isNull():
            self.status_bar.showMessage("Couldn't read that item's image data to copy it.")
            return
        QApplication.clipboard().setImage(image)
        extra = f" (first of {len(ids)} selected)" if len(ids) > 1 else ""
        self.status_bar.showMessage(f"Copied image to clipboard.{extra}")

    @staticmethod
    def _html_image_urls(mime_data) -> list[str]:
        if not mime_data.hasHtml():
            return []
        match = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', mime_data.html(), re.IGNORECASE)
        return [match.group(1)] if match else []

    # ------------------------------------------------------ selection

