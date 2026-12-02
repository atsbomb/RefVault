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
"Find Duplicates" results dialog.

Shows groups of visually similar images a page at a time. Each group has
one "Keep" choice (pre-selected: the highest-resolution copy); the rest
are moved to Trash -- reversibly, and as a single Ctrl+Z step. Nothing
happens until the Trash button is pressed, and a group can be skipped.

Grouping runs on a worker thread so changing the sensitivity never
freezes the window; all DB access stays with the caller.
"""
from __future__ import annotations

import threading

from PySide6.QtCore import QObject, QRunnable, QThreadPool, QUrl, Qt, Signal
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QDialog, QFrame, QHBoxLayout, QLabel,
    QPushButton, QRadioButton, QScrollArea, QVBoxLayout, QWidget,
)

import similar

GROUPS_PER_PAGE = 20
THUMB = 190

_SENS_LABELS = [
    ("Strict – near-identical only", "strict"),
    ("Normal – resized / re-saved copies", "normal"),
    ("Loose – also edited / re-toned copies", "loose"),
]


class _GroupSignals(QObject):
    done = Signal(int, object)   # (generation, groups)


class GroupJob(QRunnable):
    def __init__(self, generation: int, items, max_distance: int,
                 cancel: threading.Event, signals: _GroupSignals):
        super().__init__()
        self.generation, self.items = generation, items
        self.max_distance, self.cancel, self.signals = max_distance, cancel, signals
        self.setAutoDelete(True)

    def run(self):
        try:
            groups = similar.find_groups(
                self.items, self.max_distance, should_cancel=self.cancel.is_set)
        except Exception:  # noqa: BLE001
            groups = []
        self.signals.done.emit(self.generation, groups)


def _human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


class SimilarImagesDialog(QDialog):
    """`items`: [{id, aspect_ratio, phash}] (live, hashed). `controller`:
    for media rows + thumbnail paths. `apply_plan(plan, merge) -> int`
    is supplied by the main window (it owns undo + refresh): plan is
    [(keeper_id, [duplicate_ids])]; returns how many were trashed."""

    def __init__(self, parent, controller, items, apply_plan, initial="normal"):
        super().__init__(parent)
        self.setWindowTitle("Find Duplicates")
        self.resize(1100, 720)
        self._ctl, self._items, self._apply_plan = controller, items, apply_plan
        self._groups: list[list[str]] = []
        self._page = 0
        self._gen = 0
        self._cancel = threading.Event()
        self._signals = _GroupSignals()
        self._signals.done.connect(self._on_groups)
        self._radio_groups: list[tuple[QButtonGroup, list[str], QCheckBox]] = []
        self.trashed_total = 0

        root = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(QLabel("Match:"))
        self.sens = QComboBox()
        for label, key in _SENS_LABELS:
            self.sens.addItem(label, key)
        self.sens.setCurrentIndex([k for _l, k in _SENS_LABELS].index(initial))
        self.sens.currentIndexChanged.connect(self._start_search)
        top.addWidget(self.sens)
        top.addStretch(1)
        self.summary = QLabel("")
        top.addWidget(self.summary)
        root.addLayout(top)

        self.merge_box = QCheckBox(
            "Copy tags, ratings and collections from the removed copies onto the kept image")
        self.merge_box.setChecked(True)
        root.addWidget(self.merge_box)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        root.addWidget(self.scroll, 1)

        bottom = QHBoxLayout()
        self.prev_btn = QPushButton("◀ Previous")
        self.prev_btn.clicked.connect(lambda: self._go(self._page - 1))
        self.next_btn = QPushButton("Skip Page ▶")
        self.next_btn.clicked.connect(lambda: self._go(self._page + 1))
        self.apply_btn = QPushButton("Move Duplicates on This Page to Trash")
        self.apply_btn.setDefault(True)
        self.apply_btn.clicked.connect(self._apply_page)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        for w in (self.prev_btn, self.next_btn):
            bottom.addWidget(w)
        bottom.addStretch(1)
        bottom.addWidget(self.apply_btn)
        bottom.addWidget(close_btn)
        root.addLayout(bottom)
        self._start_search()

    # ------------------------------------------------------- searching

    def _start_search(self, *_):
        self._cancel.set()                 # stop any search still running
        self._cancel = threading.Event()
        self._gen += 1
        self.summary.setText("Searching…")
        self.apply_btn.setEnabled(False)
        key = self.sens.currentData()
        job = GroupJob(self._gen,
                       [(i["id"], i["phash"], i["aspect_ratio"]) for i in self._items],
                       similar.SENSITIVITY[key], self._cancel, self._signals)
        QThreadPool.globalInstance().start(job)

    def _on_groups(self, generation: int, groups):
        if generation != self._gen:
            return                          # a newer search superseded this one
        self._groups = sorted(groups, key=len, reverse=True)
        self._page = 0
        self._render_page()

    def done(self, result):
        self._cancel.set()
        super().done(result)

    # ------------------------------------------------------- rendering

    def _go(self, page: int):
        pages = max(1, -(-len(self._groups) // GROUPS_PER_PAGE))
        self._page = max(0, min(page, pages - 1))
        self._render_page()

    def _render_page(self):
        total = len(self._groups)
        pages = max(1, -(-total // GROUPS_PER_PAGE))
        self._page = min(self._page, pages - 1)
        start = self._page * GROUPS_PER_PAGE
        page_groups = self._groups[start:start + GROUPS_PER_PAGE]
        self.summary.setText(
            f"{total} group(s) of similar images — page {self._page + 1} of {pages}"
            if total else "No similar images found.")
        self.prev_btn.setEnabled(self._page > 0)
        self.next_btn.setEnabled(self._page < pages - 1)
        self.apply_btn.setEnabled(bool(page_groups))

        body = QWidget()
        lay = QVBoxLayout(body)
        lay.setAlignment(Qt.AlignTop)
        self._radio_groups = []
        if not page_groups:
            lay.addWidget(QLabel(
                "Nothing to review at this sensitivity.\n"
                "Try “Loose” to catch more edited or re-toned copies."))
        for n, ids in enumerate(page_groups, start=start + 1):
            lay.addWidget(self._build_group(n, ids))
        self.scroll.setWidget(body)

    def _build_group(self, number: int, ids: list[str]) -> QWidget:
        rows = {r["id"]: r for r in self._ctl.get_media_rows(ids)}
        ids = [i for i in ids if i in rows]
        keeper = similar.pick_keeper([rows[i] for i in ids]) if ids else None

        frame = QFrame()
        frame.setFrameShape(QFrame.StyledPanel)
        outer = QVBoxLayout(frame)
        head = QHBoxLayout()
        head.addWidget(QLabel(f"<b>Group {number}</b> — {len(ids)} images"))
        head.addStretch(1)
        skip = QCheckBox("Skip this group")
        head.addWidget(skip)
        outer.addLayout(head)

        row = QHBoxLayout()
        row.setAlignment(Qt.AlignLeft)
        bg = QButtonGroup(frame)
        bg.setExclusive(True)
        for mid in ids:
            r = rows[mid]
            card = QVBoxLayout()
            pic = QLabel()
            pic.setFixedSize(THUMB, THUMB)
            pic.setAlignment(Qt.AlignCenter)
            pix = QPixmap(str(self._ctl.paths.cache_path(mid)))
            if not pix.isNull():
                pic.setPixmap(pix.scaled(THUMB, THUMB, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            else:
                pic.setText("(no thumbnail)")
            path = self._ctl.paths.storage_path(mid, r["file_ext"])
            pic.setToolTip(f"{r['original_filename']}\nDouble-click to open the original")
            pic.mouseDoubleClickEvent = (
                lambda _e, p=path: QDesktopServices.openUrl(QUrl.fromLocalFile(str(p))))
            card.addWidget(pic)
            name = QLabel(r["original_filename"])
            name.setMaximumWidth(THUMB)
            name.setWordWrap(True)
            card.addWidget(name)
            stars = "★" * r.get("star", 0)
            card.addWidget(QLabel(
                f"{r['width']}×{r['height']} · {_human_size(r['file_size'])} {stars}"))
            radio = QRadioButton("Keep this one")
            radio.setProperty("media_id", mid)
            radio.setChecked(mid == keeper)
            bg.addButton(radio)
            card.addWidget(radio)
            row.addLayout(card)
        outer.addLayout(row)
        self._radio_groups.append((bg, ids, skip))
        return frame

    # ----------------------------------------------------------- apply

    def _apply_page(self):
        plan = []
        decided: set[frozenset] = set()   # groups resolved or deliberately skipped
        for bg, ids, skip in self._radio_groups:
            decided.add(frozenset(ids))
            if skip.isChecked():
                continue
            checked = bg.checkedButton()
            if checked is None:
                continue
            keeper = checked.property("media_id")
            dupes = [i for i in ids if i != keeper]
            if dupes:
                plan.append((keeper, dupes))
        if plan:
            self.trashed_total += self._apply_plan(plan, self.merge_box.isChecked())
            removed = {d for _k, ds in plan for d in ds}
            self._items = [i for i in self._items if i["id"] not in removed]
        # Decided groups leave the list, so the next page starts fresh.
        self._groups = [g for g in self._groups if frozenset(g) not in decided]
        self._render_page()
