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
RefVault entry point. Run with:  python main.py [path/to/library.refpack]

If no path is given on the command line, the app reopens whichever
vault was most recently used (tracked in QSettings), provided it's
still there. If there's no recent vault to fall back on -- first run,
or the last-used one has since been moved/deleted -- RefVault does
NOT silently create a vault nobody asked for. It shows an empty
WelcomeWindow instead, with "Browse for Existing…" / "Create New
Vault…" actions to pick one explicitly. See resolve_refpack_path().

The vault-switcher toolbar button's "Browse for Existing…" and "Create
New Vault…" menu entries (and WelcomeWindow's own buttons of the same
name) both open a chosen/typed .refpack by constructing a brand-new
MainWindow for it and closing the window that triggered the switch --
RefVaultController's __init__ already creates the folder structure
and an empty library.db for any path that doesn't exist yet, so the
same path handles both "open an existing vault" and "create a new
one"; they only differ in how the path was picked (an existing folder
vs. a new name typed by the user).
"""
from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import (
    Qt, QEvent, QItemSelectionModel, QSize, QThreadPool, QTimer,
)
from PySide6.QtGui import QImageReader
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QHBoxLayout,
    QLabel, QListWidget, QListWidgetItem, QMainWindow, QMenu,
    QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

from database import RefVaultController
from ingest import media_kind
from grid import MediaGridModel, IdRole, CELL_SIZE, MIN_CELL_SIZE, MAX_CELL_SIZE
from theme import apply_theme

# MainWindow's behavior is split across these mixins (UI construction,
# search/pagination, ingest/drag-drop, tag ops, Collection ops, Trash
# ops, vault switching) purely to keep MainWindow itself from being one
# enormous do-everything class -- see each module's docstring for what
# it covers. All of them assume they're mixed into MainWindow and
# reach into `self.*` attributes MainWindow.__init__/_build_ui set up.
from mainwindow_ui import _UIBuildMixin
from mainwindow_search import _SearchMixin
from mainwindow_ingest import _IngestMixin
from mainwindow_tags import _TagOpsMixin
from mainwindow_collections import _CollectionOpsMixin
from mainwindow_trash import _TrashMixin
from mainwindow_vaults import _VaultSwitchMixin
from mainwindow_undo import _UndoMixin
from mainwindow_similar import _SimilarMixin
from mainwindow_board import _BoardMixin

# Maps the navigation keys QuickPreview forwards (see preview.py) to the
# QAbstractItemView cursor action that finds "the next item in that
# direction" according to the grid's own actual row/column layout --
# letting the view answer that question is far more robust than trying
# to recompute grid geometry by hand here.
PREVIEW_NAV_CURSOR_ACTIONS = {
    Qt.Key_Left: QAbstractItemView.MoveLeft,
    Qt.Key_Right: QAbstractItemView.MoveRight,
    Qt.Key_Up: QAbstractItemView.MoveUp,
    Qt.Key_Down: QAbstractItemView.MoveDown,
    Qt.Key_PageUp: QAbstractItemView.MovePageUp,
    Qt.Key_PageDown: QAbstractItemView.MovePageDown,
    Qt.Key_Home: QAbstractItemView.MoveHome,
    Qt.Key_End: QAbstractItemView.MoveEnd,
}

APP_NAME = "RefVault"


# Now-shared helpers (used by MainWindow's mixins too -- see
# mw_shared.py's module docstring for why they live there instead of
# here) and the module-level state that must be the exact same list
# object everywhere it's imported.
from self_heal import IdleGate, SelfHealer
from vault_stats import VaultStats
from prefetch import MediaPrefetcher
from mw_shared import (
    open_vault_with_lock_handling, THUMB_SIZE_STEP,
    open_windows, load_recent_vaults, remember_recent_vault, forget_recent_vault,
    reveal_in_file_manager, prompt_for_existing_vault, prompt_for_new_vault,
)



class MainWindow(
    _UIBuildMixin, _SearchMixin,
    _IngestMixin, _TagOpsMixin, _CollectionOpsMixin, _TrashMixin, _VaultSwitchMixin,
    _UndoMixin, _SimilarMixin, _BoardMixin,
    QMainWindow,
):
    def __init__(self, refpack_path: Path, force_unlock: bool = False):
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} — {refpack_path.name}")
        self.resize(1680, 960)

        self.controller = RefVaultController(refpack_path, force_unlock=force_unlock)
        remember_recent_vault(refpack_path)
        # Periodic proof-of-life for the cross-process open-vault lock
        # (see db_lock.py's VaultLock.touch()/HEARTBEAT_STALE_THRESHOLD_SECONDS):
        # a future opener uses staleness here to tell a genuinely-open
        # window apart from one whose process is still technically
        # alive but has actually hung or crashed. Touch once
        # immediately so a freshly-opened vault is never briefly
        # "stale" before the first timer tick.
        self.controller.touch_lock()
        self._lock_heartbeat_timer = QTimer(self)
        self._lock_heartbeat_timer.timeout.connect(self.controller.touch_lock)
        self._lock_heartbeat_timer.start(60_000)
        self.thread_pool = QThreadPool.globalInstance()
        self._pending_ingest_count = 0
        self._ingest_errors: list[str] = []
        self._ingest_duplicates: list[str] = []
        self._ingest_new_ids: list[str] = []

        # Which of "normal" / "recent" / "trash" the grid is currently
        # showing -- set by the sidebar's exclusive-view signals (see
        # sidebar.py) and consulted by run_search(). active_collection_ids
        # narrows the "normal" view to the union of one or more
        # collections; it's separate from the tag search grammar since
        # collections aren't typed.
        self.view_mode = "normal"
        self.active_collection_ids: list[int] = []

        # Infinite-scroll state for the "normal" view -- see
        # run_search()/_maybe_load_more_rows()/_load_next_page().
        # _grid_filters holds the get_media_grid()/count_media_grid()
        # kwargs for whatever's currently searched (None whenever the
        # view is "recent"/"trash"/"collections_header", none of which
        # paginate), so a scroll-triggered page fetch can reuse the
        # exact same filters the initial page used without re-parsing
        # the search box. _grid_total is the true match count from
        # count_media_grid(), independent of how many rows have
        # actually been loaded into the model so far (model.rowCount()).
        self._grid_filters: dict | None = None
        self._grid_total = 0
        self._loading_more_rows = False

        self._init_undo()
        self._init_board_state()
        self.model = MediaGridModel(self)
        self.model.set_refpack_paths(self.controller.paths)

        self._build_ui()
        self._build_shortcuts()

        self.refresh_sidebar()
        self.run_search()
        self.grid_view.setFocus()

        # Quiet background upkeep (thumbnail check, leftover-file
        # cleanup) -- only works while the app is idle, see self_heal.py.
        self.idle_gate = IdleGate(is_busy=lambda: self._pending_ingest_count > 0, parent=self)
        self.idle_gate.start()
        self.self_healer = SelfHealer(
            self.controller,
            self.idle_gate,
            notify=lambda msg: self.status_bar.showMessage(msg, 8000),
            parent=self,
        )
        self.self_healer.thumbnails_repaired.connect(self._on_thumbnails_healed)
        self.self_healer.start()

        # Status-bar counts + disk size (size is measured lazily, only
        # while idle and after the self-heal pass) -- see vault_stats.py.
        self.vault_stats = VaultStats(
            self.controller, self.idle_gate, self.vault_stats_label,
            after=self.self_healer.finished, parent=self,
        )

        # Reads each original file once, only while idle, so a cloud
        # drive has it cached locally before it's first opened for
        # preview -- see prefetch.py.
        self.prefetcher = MediaPrefetcher(
            self.controller, self.idle_gate,
            priority_ids=lambda: [
                self.model.index(i, 0).data(IdRole) for i in range(self.model.rowCount())
            ],
            after=self.self_healer.finished, parent=self,
        )

    def _on_thumbnails_healed(self, _count: int):
        delegate = self.grid_view.itemDelegate()
        if hasattr(delegate, "reset_thumbnail_cache"):
            delegate.reset_thumbnail_cache()
        self.board_view.refresh_placeholders()

    # --------------------------------------------------------- actions

    def _open_grid_context_menu(self, pos):
        clicked_index = self.grid_view.indexAt(pos)
        if not clicked_index.isValid():
            return
        selection_model = self.grid_view.selectionModel()
        # Right-clicking outside the current selection replaces it with
        # just the clicked item (standard file-manager behavior);
        # right-clicking inside an existing multi-selection leaves it
        # alone so the menu's actions apply to the whole selection.
        if not selection_model.isSelected(clicked_index):
            selection_model.select(clicked_index, QItemSelectionModel.ClearAndSelect)
            selection_model.setCurrentIndex(clicked_index, QItemSelectionModel.Current)

        ids = self._selected_ids()
        if not ids:
            return

        if self.view_mode == "trash":
            self._open_trash_context_menu(pos, ids)
            return

        menu = QMenu(self)

        add_action = menu.addAction(f"Add Tags to {len(ids)} Item(s)…")
        add_action.triggered.connect(lambda: self._context_add_tags_dialog(ids))

        existing_tags = sorted({t for mid in ids for t in self.controller.get_media_tags(mid)})
        remove_menu = menu.addMenu("Remove Tag")
        remove_menu.setEnabled(bool(existing_tags))
        if existing_tags:
            for tag_name in existing_tags:
                action = remove_menu.addAction(tag_name)
                action.triggered.connect(
                    lambda _checked=False, t=tag_name: self._context_remove_tag(ids, t)
                )
            remove_menu.addSeparator()
            clear_action = remove_menu.addAction("Clear All Tags…")
            clear_action.triggered.connect(lambda: self._on_clear_all_tags(existing_tags))
        else:
            remove_menu.setTitle("Remove Tag (none on selection)")

        menu.addSeparator()
        collections = self.controller.get_all_collections()
        add_to_collection_menu = menu.addMenu(f"Add {len(ids)} Item(s) to Collection")
        for col in collections:
            action = add_to_collection_menu.addAction(col["name"])
            action.triggered.connect(
                lambda _checked=False, cid=col["id"]: self._context_add_to_collection(ids, cid)
            )
        if collections:
            add_to_collection_menu.addSeparator()
        new_collection_action = add_to_collection_menu.addAction("New Collection…")
        new_collection_action.triggered.connect(lambda: self._context_add_to_new_collection(ids))

        if len(self.active_collection_ids) == 1:
            # Ambiguous with more than one Collection active (which one
            # would "This Collection" mean?), so only offer it when
            # exactly one is selected.
            active_collection_id = self.active_collection_ids[0]
            remove_from_collection_action = menu.addAction("Remove from This Collection")
            remove_from_collection_action.triggered.connect(
                lambda: self._context_remove_from_collection(ids, active_collection_id)
            )

        menu.addSeparator()
        trash_action = menu.addAction(f"Move {len(ids)} Item(s) to Trash")
        trash_action.triggered.connect(lambda: self._trash_ids(ids))

        menu.exec(self.grid_view.viewport().mapToGlobal(pos))

    def _on_thumb_size_changed(self, value: int):
        self.grid_view.itemDelegate().set_cell_size(value)
        self.grid_view.setIconSize(QSize(value, value))
        self.grid_view.doItemsLayout()
        self.thumb_size_slider.setToolTip(f"Thumbnail size ({value}px)")
        # Smaller thumbnails fit more columns/rows on screen, which can
        # newly reveal empty space at the bottom -- same reasoning as
        # the window-resize case (see _maybe_load_more_rows). Deferred
        # a tick so doItemsLayout()'s new geometry is reflected in the
        # scrollbar's range first.
        QTimer.singleShot(0, self._maybe_load_more_rows)

    def _adjust_thumb_size(self, delta: int):
        """Nudges the thumbnail size by `delta` pixels, clamped to the
        slider's own range. Routes through the slider itself (rather
        than the grid directly) so Ctrl+wheel/+/- and dragging the
        slider by hand always agree on the current size."""
        new_value = self.thumb_size_slider.value() + delta
        new_value = max(MIN_CELL_SIZE, min(MAX_CELL_SIZE, new_value))
        self.thumb_size_slider.setValue(new_value)

    def _reset_thumb_size(self):
        self.thumb_size_slider.setValue(CELL_SIZE)

    def eventFilter(self, obj, event):
        # Ctrl+wheel over the grid resizes thumbnails instead of
        # scrolling -- checked against the viewport (not the view
        # itself), since that's what QAbstractItemView actually
        # delivers wheel events to.
        if obj is self.grid_view.viewport() and event.type() == QEvent.Wheel:
            if event.modifiers() & Qt.ControlModifier:
                self._adjust_thumb_size(
                    THUMB_SIZE_STEP if event.angleDelta().y() > 0 else -THUMB_SIZE_STEP
                )
                return True
        return super().eventFilter(obj, event)

    def toggle_quick_preview(self):
        if self.preview.isVisible() or self.multi_preview.isVisible():
            self._close_previews()
            return
        self._show_quick_preview_for_current_selection()

    def _on_preview_pinned(self, widget, kind: str, pinned: bool):
        """Connected to every QuickPreview/MultiPreview's pin_toggled
        signal (see _create_quick_preview/_create_multi_preview).
        Only the pin-ON transition matters here -- unpinning doesn't
        hand the widget's "reusable popup" role back, since a
        replacement already took over the moment it was pinned; it
        just keeps behaving as its own independent window from then
        on (see _PinnableMixin.set_pinned)."""
        if not pinned:
            return
        # Keep a reference so Python doesn't garbage-collect this
        # widget out from under itself now that it's no longer
        # reachable via self.preview/self.multi_preview -- dropped
        # again once the window actually closes. WA_DeleteOnClose is
        # what makes "actually closes" mean something here: the
        # reusable self.preview/self.multi_preview this one used to be
        # deliberately survive close() (that's what lets them be shown
        # again later), but once detached there's no reuse to protect,
        # so closing it should really free it rather than leave an
        # inert hidden widget sitting in this list forever.
        widget.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.detached_previews.append(widget)
        widget.destroyed.connect(lambda: self._forget_detached_preview(widget))
        # Whichever popup just got pinned stops being "the" reusable
        # one -- build a fresh replacement so the next Enter-key (or
        # arrow-key/selection-driven) preview opens in a brand new
        # window instead of reusing/redirecting the one the user just
        # pinned to keep on screen.
        if kind == "single" and widget is self.preview:
            self.preview = self._create_quick_preview()
        elif kind == "multi" and widget is self.multi_preview:
            self.multi_preview = self._create_multi_preview()

    def _forget_detached_preview(self, widget):
        if widget in self.detached_previews:
            self.detached_previews.remove(widget)

    def _close_previews(self):
        """Closes whichever preview popup happens to be open -- the
        single-item QuickPreview or the multi-item MultiPreview --
        without the caller needing to know or care which one that is.
        Safe to call unconditionally; closing an already-hidden popup
        is a no-op."""
        self.preview.close()
        self.multi_preview.close()

    def _show_quick_preview_for_current_selection(self):
        """One selected item shows the single-item QuickPreview, same
        as before; two or more shows MultiPreview's side-by-side grid
        instead. Whichever popup isn't needed is explicitly closed so
        switching between the two (e.g. multi-select down to one item
        via arrow-key navigation, see _on_preview_navigation_key) never
        leaves the other one lingering open behind/alongside it."""
        ids = self._selected_ids()
        if not ids:
            return
        screen = self.screen().availableGeometry()
        if len(ids) == 1:
            self.multi_preview.close()
            row = self._row_for_id(ids[0])
            if row is None:
                return
            file_path = self.controller.paths.storage_path(row["id"], row["file_ext"])
            self.preview.show_media(str(file_path), media_kind(row["file_ext"]), screen.size())
            self.controller.record_view(row["id"])
            return

        self.preview.close()
        items = []
        for media_id in ids:
            row = self._row_for_id(media_id)
            if row is None:
                continue
            file_path = self.controller.paths.storage_path(row["id"], row["file_ext"])
            items.append((str(file_path), media_kind(row["file_ext"])))
            self.controller.record_view(row["id"])
        if not items:
            return
        self.multi_preview.show_items(items, screen.size())

    def _on_preview_navigation_key(self, key: int):
        """QuickPreview and MultiPreview both forward arrow/page/home/
        end keys here instead of handling them themselves, since
        neither has any idea about the grid's model or layout.
        moveCursor() asks the grid where that key would land according
        to its own actual row/column geometry; applying that as the
        new selection is what a normal in-grid arrow-key press does
        too, so this just re-creates that while whichever preview
        popup happens to have keyboard focus instead of the grid. The
        explicit ClearAndSelect below always collapses the selection
        to a single item, so if MultiPreview was the one open, the
        resulting selectionChanged re-shows the popup for the new
        selection via _on_selection_changed -> _show_quick_preview_for_
        current_selection(), which closes MultiPreview and opens the
        single-item QuickPreview instead -- i.e. arrow-key navigation
        always "pops out" of a multi-item comparison into browsing one
        item at a time, which is the intended behavior. Nothing else
        is needed here."""
        action = PREVIEW_NAV_CURSOR_ACTIONS.get(key)
        if action is None or self._board_visible():
            return   # arrow-key browsing follows the grid; a board has no row/column order
        new_index = self.grid_view.moveCursor(action, Qt.NoModifier)
        if not new_index.isValid():
            return
        self.grid_view.setCurrentIndex(new_index)
        self.grid_view.selectionModel().select(new_index, QItemSelectionModel.ClearAndSelect)
        self.grid_view.scrollTo(new_index)

    def cycle_star(self):
        ids = self._selected_ids()
        if not ids:
            return
        new_stars = self._undoable(
            f"Change rating of {len(ids)} item(s)", ids,
            lambda: self.controller.cycle_star(ids), star=True,
        )
        for mid, star in new_stars.items():
            self.model.update_row(mid, star=star)
        self._on_selection_changed()

    def clear_selection_or_modals(self):
        if self.preview.isVisible() or self.multi_preview.isVisible():
            self._close_previews()
            return
        self.grid_view.clearSelection()
        self.board_view.clear_selection()

    def closeEvent(self, event):
        # Pinned previews are deliberately detached (setParent(None)
        # in _PinnableMixin.set_pinned) so they keep floating on
        # screen independent of this window -- but they're still
        # showing files out of this vault, so once the vault itself
        # is closing there's nothing left for them to stay open
        # against. Copy the list before iterating: each close()
        # eventually fires the widget's destroyed signal, which calls
        # back into _forget_detached_preview() and mutates
        # self.detached_previews mid-loop otherwise.
        for widget in list(self.detached_previews):
            widget.close()
        # Stop the background workers before the controller closes.
        self.board_view.shutdown()
        self.prefetcher.stop()
        self.vault_stats.stop()
        self.self_healer.stop()
        self.idle_gate.stop()
        self.controller.close()
        if self in open_windows:
            open_windows.remove(self)
        super().closeEvent(event)


class WelcomeWindow(QMainWindow):
    """Shown at startup instead of a MainWindow when there's no vault to
    reopen -- either this is the first run, or the last-used vault has
    since been moved/deleted. Deliberately does nothing on its own: no
    vault, folder, or database gets created until the user explicitly
    browses to an existing .refpack or names a new one, at which point
    _launch_vault() opens a real MainWindow for it and this window
    closes."""

    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.resize(560, 440)

        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(48, 48, 48, 48)
        layout.setSpacing(14)
        layout.addStretch(1)

        title = QLabel(APP_NAME)
        title.setAlignment(Qt.AlignCenter)
        title.setStyleSheet("font-size: 26px; font-weight: 700; color: #1f1f23;")
        layout.addWidget(title)

        subtitle = QLabel(
            "No vault is open yet. Browse to an existing one, or create a new one."
        )
        subtitle.setAlignment(Qt.AlignCenter)
        subtitle.setWordWrap(True)
        subtitle.setStyleSheet("color: #6d6d76;")
        layout.addWidget(subtitle)

        recent = load_recent_vaults()
        if recent:
            layout.addSpacing(10)
            recent_label = QLabel("Recent vaults:")
            recent_label.setAlignment(Qt.AlignCenter)
            layout.addWidget(recent_label)

            self.recent_list = QListWidget()
            self.recent_list.setMaximumHeight(140)
            for path in recent:
                item = QListWidgetItem(f"📁 {path.stem}")
                item.setToolTip(f"{path}\n\nRight-click to show in file manager")
                item.setData(Qt.UserRole, str(path))
                self.recent_list.addItem(item)
            self.recent_list.itemActivated.connect(self._open_recent_item)
            self.recent_list.setContextMenuPolicy(Qt.CustomContextMenu)
            self.recent_list.customContextMenuRequested.connect(self._recent_list_context_menu)
            layout.addWidget(self.recent_list)

        layout.addSpacing(10)
        button_row = QHBoxLayout()
        browse_button = QPushButton("Browse for Existing Vault…")
        browse_button.clicked.connect(self.open_vault_dialog)
        new_button = QPushButton("Create New Vault…")
        new_button.clicked.connect(self.new_vault_dialog)
        new_button.setDefault(True)
        button_row.addWidget(browse_button)
        button_row.addWidget(new_button)
        layout.addLayout(button_row)

        layout.addStretch(1)
        self.setCentralWidget(central)

    def _recent_list_context_menu(self, pos):
        """Right-click on a recent vault: same reveal-in-file-manager
        action as the main window's vault switcher, offered here as a
        standard list-widget context menu instead of an inline button
        since QListWidget rows don't have the vault switcher's
        per-row real estate (and a context menu is the idiomatic Qt
        pattern for a secondary action on a list item)."""
        item = self.recent_list.itemAt(pos)
        if item is None:
            return
        path = Path(item.data(Qt.UserRole))
        menu = QMenu(self)
        reveal_action = menu.addAction("Show in File Manager")
        reveal_action.triggered.connect(lambda: reveal_in_file_manager(path))
        menu.exec(self.recent_list.mapToGlobal(pos))

    def _open_recent_item(self, item: QListWidgetItem):
        path = Path(item.data(Qt.UserRole))
        if not path.exists() or not (path / "library.db").exists():
            forget_recent_vault(path)
            QMessageBox.warning(
                self, "Vault Not Found",
                f"'{path.name}' no longer exists at:\n{path}\n\n"
                f"It's been removed from your recent vaults list.",
            )
            self.recent_list.takeItem(self.recent_list.row(item))
            return
        self._launch_vault(path)

    def open_vault_dialog(self):
        path = prompt_for_existing_vault(self)
        if path is not None:
            self._launch_vault(path)

    def new_vault_dialog(self):
        path = prompt_for_new_vault(self)
        if path is not None:
            self._launch_vault(path)

    def _launch_vault(self, refpack_path: Path):
        window = open_vault_with_lock_handling(MainWindow, self, refpack_path)
        if window is None:
            return
        window.setAcceptDrops(True)
        open_windows.append(window)
        window.show()
        self.close()


def resolve_refpack_path() -> Path | None:
    """Picks which vault (if any) to open at startup:

    - An explicit path on the command line always wins, same as before
      -- and is created fresh if it doesn't exist yet, exactly like
      typing a new name into the "Create New Vault" dialog would.
    - Otherwise, reopen whichever vault was most recently used
      (tracked in QSettings across runs), provided its folder and
      library.db are both still there.
    - Otherwise, return None. Callers must NOT fall back to silently
      creating/opening some default vault in this case -- show an
      empty WelcomeWindow instead and let the user pick or create one
      explicitly.
    """
    if len(sys.argv) > 1:
        return Path(sys.argv[1]).expanduser().resolve()
    recent = load_recent_vaults()
    if recent:
        candidate = recent[0]
        if candidate.exists() and (candidate / "library.db").exists():
            return candidate
    return None


def main():
    QApplication.setOrganizationName(APP_NAME)
    QApplication.setApplicationName(APP_NAME)

    # Recent Qt versions cap how much memory a single image decode may
    # allocate (default 256 MB) as a guard against corrupt/hostile files
    # blowing up memory. That default is well below what a single large
    # reference scan/photo needs once decoded (width * height * 4 bytes
    # -- e.g. a 12000x12000 image is already ~550 MB), so QPixmap(path)
    # in preview.py was silently failing (isNull(), no exception) and
    # printing the "Rejecting image..." warning instead of showing
    # anything. Raised well above what any realistic reference image
    # should need; a corrupt file can still only exhaust this much RAM,
    # not an unbounded amount.
    QImageReader.setAllocationLimit(4096)

    app = QApplication(sys.argv)
    apply_theme(app)

    refpack_path = resolve_refpack_path()
    if refpack_path is not None:
        window = open_vault_with_lock_handling(MainWindow, None, refpack_path)
        if window is not None:
            window.setAcceptDrops(True)
        else:
            # Locked, declined, or failed to open -- fall back to
            # WelcomeWindow rather than letting the app exit with no
            # window shown at all (the reason was already reported to
            # the user via QMessageBox inside the helper above).
            window = WelcomeWindow()
    else:
        window = WelcomeWindow()
    open_windows.append(window)
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
