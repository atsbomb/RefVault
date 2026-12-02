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
MainWindow's search/grid state: switching between the "normal" (tag/
collection/favorites/untagged), Recently Viewed, and Trash views;
running a search; and the "normal" view's infinite-scroll pagination.

Split out of main.py alongside the other MainWindow mixins -- see
main.py's docstring and mainwindow_ui.py's for why. Assumes it's mixed
into MainWindow and reaches into `self.*` attributes/methods that
MainWindow.__init__ and its other mixins (notably _UIBuildMixin, for
self.grid_view/self.status_bar/self.sidebar) set up.
"""
from __future__ import annotations

from PySide6.QtCore import QTimer

from grid import IdRole
from search import parse_search_query

from mw_shared import GRID_PAGE_SIZE


class _SearchMixin:

    # --------------------------------------------------------- search

    def _apply_query_text(self, text: str):
        # A tag/"All"/"Untagged"/"Favorites" click always means "go back
        # to the normal library view", clearing whichever exclusive view
        # (Recently Viewed / Trash / a Collection) was active before.
        self.view_mode = "normal"
        self.active_collection_ids = []
        self.search_edit.setText(text)
        self.run_search()

    def _on_recent_activated(self):
        self.view_mode = "recent"
        self.active_collection_ids = []
        self.run_search()

    def _on_trash_activated(self):
        self.view_mode = "trash"
        self.active_collection_ids = []
        self.run_search()

    def _on_collection_activated(self, collection_ids: list[int]):
        self.view_mode = "normal"
        self.active_collection_ids = collection_ids
        # A Collection view means "show everything in the selected
        # collection(s), full stop" -- clear any leftover
        # tag/untagged/favorites text sitting in the (now-hidden)
        # search bar from whatever was selected before, or it'd
        # silently keep ANDing that old filter in underneath the
        # collection filter, making the view look like it "randomly"
        # leaves items out depending on what was selected previously.
        self.search_edit.setText("")
        self.run_search()

    def _on_collections_header_activated(self):
        # The "Collections" group header is just a label, not a view of
        # its own -- show nothing rather than falling back to whatever
        # was selected before, which looked like a stray click on it.
        self.view_mode = "collections_header"
        self.active_collection_ids = []
        self.run_search()

    def run_search(self):
        self._run_search_grid()
        # Show the grid or the collection's mood board for the now-active
        # view (see mainwindow_board.py).
        self._sync_board_after_search()

    def _run_search_grid(self):
        # Any fresh search/view-switch invalidates whatever page-load
        # was in flight for the previous one -- _load_next_page's
        # result would otherwise land after set_rows() below and get
        # appended onto the wrong result set.
        self._loading_more_rows = False

        if self.view_mode == "recent":
            self._grid_filters = None
            rows = self.controller.get_recently_viewed()
            self._grid_total = len(rows)
            self.model.set_rows(rows)
            self.status_bar.showMessage(f"{len(rows)} recently viewed item(s)")
            return
        if self.view_mode == "trash":
            self._grid_filters = None
            rows = self.controller.get_trash_items()
            self._grid_total = len(rows)
            self.model.set_rows(rows)
            self.status_bar.showMessage(f"{len(rows)} item(s) in Trash")
            return
        if self.view_mode == "collections_header":
            self._grid_filters = None
            self._grid_total = 0
            self.model.set_rows([])
            self.status_bar.showMessage("Select a collection below, or right-click to create one.")
            return

        parsed = parse_search_query(self.search_edit.text())
        self._grid_filters = dict(
            tags=parsed.tags,
            exclude_tags=parsed.exclude_tags,
            or_tags=parsed.or_tags,
            favorites_only=parsed.favorites_only,
            untagged_only=parsed.untagged_only,
            collection_ids=self.active_collection_ids,
        )
        self._grid_total = self.controller.count_media_grid(**self._grid_filters)
        rows = self.controller.get_media_grid(**self._grid_filters, limit=GRID_PAGE_SIZE, offset=0)
        self.model.set_rows(rows)
        self._update_grid_status_message()
        # The first page might not be enough to fill a tall/wide
        # window (e.g. a big monitor, or thumbnails set small) -- in
        # that case there's no scrollbar to trigger further loads, so
        # explicitly check once more after layout settles. Deferred
        # via singleShot(0) because the scrollbar's range isn't
        # up-to-date until the view has actually laid out these rows.
        QTimer.singleShot(0, self._maybe_load_more_rows)
        self._notify_vault_stats()

    def _notify_vault_stats(self):
        """Tells the status-bar vault stats (vault_stats.py) the library
        may have changed. A no-op until MainWindow has created them."""
        stats = getattr(self, "vault_stats", None)
        if stats is not None:
            stats.refresh_counts_soon()

    def _update_grid_status_message(self):
        loaded = self.model.rowCount()
        if loaded < self._grid_total:
            self.status_bar.showMessage(f"{loaded} of {self._grid_total} item(s) — scroll for more")
        else:
            self.status_bar.showMessage(f"{self._grid_total} item(s)")

    def _maybe_load_more_rows(self, *_args):
        """Loads the next page of the current search into the grid, if
        the view is scrolled near the bottom (or doesn't have enough
        rows to scroll at all yet) and more matches exist beyond what's
        currently loaded. Connected to the grid's scrollbar
        valueChanged and to MediaGridView.resized (see mainwindow_ui.py's
        _build_ui); also called once after every run_search() in case
        the first page alone doesn't fill the viewport. No-ops outside
        the "normal" search view (recent/trash/collections_header load
        everything up front, same as before) and while a page fetch is
        already in flight, so scroll events firing rapidly during a
        drag can't queue up duplicate fetches."""
        if self._grid_filters is None or self._loading_more_rows:
            return
        if self.model.rowCount() >= self._grid_total:
            return
        scrollbar = self.grid_view.verticalScrollBar()
        near_bottom = scrollbar.value() >= scrollbar.maximum() - scrollbar.pageStep()
        if near_bottom:
            self._load_next_page()

    def _load_next_page(self):
        self._loading_more_rows = True
        try:
            offset = self.model.rowCount()
            rows = self.controller.get_media_grid(
                **self._grid_filters, limit=GRID_PAGE_SIZE, offset=offset
            )
        finally:
            self._loading_more_rows = False

        if not rows:
            # Nothing left to load -- count_media_grid() and this
            # query can only disagree if the library changed between
            # them (e.g. an item got trashed elsewhere); treat what we
            # actually have now as the true total rather than leaving
            # the status bar permanently claiming there's more.
            self._grid_total = offset
            self._update_grid_status_message()
            return

        self.model.append_rows(rows)
        self._update_grid_status_message()
        # This page might *still* not fill the viewport (e.g. a very
        # tall window with a small thumbnail size loads many rows per
        # page but even more fit on screen at once) -- keep pulling
        # pages until either the view has a scrollbar to stop at, or
        # every match is loaded.
        QTimer.singleShot(0, self._maybe_load_more_rows)

    def refresh_sidebar(self):
        self.sidebar.refresh(
            self.controller.get_tag_tree(),
            self.controller.get_all_collections(),
            self.controller.get_trash_count(),
        )
        self._notify_vault_stats()

    def _selected_ids(self) -> list[str]:
        if self._board_visible():
            return self.board_view.selected_ids()
        return [idx.data(IdRole) for idx in self.grid_view.selectionModel().selectedIndexes()]

    def _on_selection_changed(self, *_args):
        ids = self._selected_ids()
        self.edit_tags_button.setEnabled(bool(ids))
        if ids and (self.preview.isVisible() or self.multi_preview.isVisible()):
            self._show_quick_preview_for_current_selection()
