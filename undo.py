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
Undo/redo stack for RefVault's item-level edits (tags, stars, trash,
duplicate clean-up, tag delete/rename).

Pure Python, no Qt, no SQL -- an Entry just holds a label plus two
callables, so the stack itself is trivial to reason about and to test.
The callables (built in mainwindow_undo.py) restore exact before/after
snapshots taken by db_state.StateRepository, rather than "inverting"
an operation, which is what keeps undo reliable for mixed selections.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

MAX_UNDO_ENTRIES = 100


@dataclass
class UndoEntry:
    label: str
    undo: Callable[[], None]
    redo: Callable[[], None]
    ids: tuple = ()   # media ids affected, so the UI can re-select them


class UndoStack:
    def __init__(self, limit: int = MAX_UNDO_ENTRIES):
        self._limit = limit
        self._undo: list[UndoEntry] = []
        self._redo: list[UndoEntry] = []

    def push(self, entry: UndoEntry):
        """A new edit invalidates anything that was undone before it."""
        self._undo.append(entry)
        if len(self._undo) > self._limit:
            del self._undo[: len(self._undo) - self._limit]
        self._redo.clear()

    def merge_last(self, count: int, label: str):
        """Folds the newest `count` entries into one step (an operation
        that was recorded as several pieces but is one action to the user)."""
        if count < 2 or len(self._undo) < count:
            return
        parts = self._undo[-count:]
        del self._undo[-count:]
        ids = tuple(i for p in parts for i in p.ids)

        def undo_all():
            for p in reversed(parts):
                p.undo()

        def redo_all():
            for p in parts:
                p.redo()

        self._undo.append(UndoEntry(label, undo_all, redo_all, ids=ids))

    def clear(self):
        self._undo.clear()
        self._redo.clear()

    @property
    def undo_label(self) -> str | None:
        return self._undo[-1].label if self._undo else None

    @property
    def redo_label(self) -> str | None:
        return self._redo[-1].label if self._redo else None

    def undo(self) -> UndoEntry | None:
        """Runs the newest undo. Returns the entry, or None if there was
        nothing to undo. If the callable raises, the entry is dropped
        (it can no longer be trusted) and the error propagates."""
        if not self._undo:
            return None
        entry = self._undo.pop()
        entry.undo()
        self._redo.append(entry)
        return entry

    def redo(self) -> UndoEntry | None:
        if not self._redo:
            return None
        entry = self._redo.pop()
        entry.redo()
        self._undo.append(entry)
        return entry
