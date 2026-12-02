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
MainWindow's UI construction: the top bar (vault switcher + import
buttons + Edit Tags), the sidebar/grid splitter, the status
bar's thumbnail-size slider, and keyboard shortcuts.

Split out of main.py alongside the other MainWindow mixins
(mainwindow_ingest.py, mainwindow_tags.py, mainwindow_collections.py,
mainwindow_trash.py, mainwindow_vaults.py, mainwindow_search.py) purely
to keep MainWindow itself from being one enormous do-everything class
-- see main.py's docstring. Assumes it's mixed into MainWindow and
reaches into `self.*` attributes/methods that MainWindow.__init__ and
its other mixins set up (e.g. self.controller, self.model, and action
handlers like self.open_batch_tag_dialog from _TagOpsMixin).

VaultMenu also lives here (rather than main.py) since _build_top_bar is
its only real caller -- WelcomeWindow and _switch_vault (mainwindow_vaults.py)
never construct one directly.
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QMenu, QSlider, QSplitter,
    QStatusBar, QToolButton, QVBoxLayout, QWidget, QStackedWidget, QButtonGroup,
)

from grid import make_grid_view, CELL_SIZE, MIN_CELL_SIZE, MAX_CELL_SIZE
from sidebar import TagSidebar
from board_view import BoardView
from preview import MultiPreview, QuickPreview

from mw_shared import THUMB_SIZE_STEP, reveal_in_file_manager


class VaultMenu(QMenu):
    """QMenu subclass for the vault-switcher dropdown. Each vault is a
    single, plain QAction -- its name, then a tab character, then "…"
    -- using the same tab-alignment Qt already applies to shortcut
    hints like "Open\\tCtrl+O", so the "…" lands right-aligned in the
    row for free and the row itself is 100% native (identical height,
    spacing, and hover styling to "Switch Vault…"/"Create New Vault…";
    no custom widget in the loop to drift out of sync with them).

    Clicking that trailing "…" doesn't switch to the vault -- QMenu
    only gives a row one triggered() signal, so the two behaviors are
    told apart by comparing the release position's x-coordinate against
    the row's right edge, in mouseReleaseEvent below, rather than by
    wiring up a second action. It instead pops a small menu of its own
    (see _show_row_menu) with "Show in File Manager" and, for any
    vault that isn't the currently-open one, "Remove from Recent
    Vaults" -- emitted as remove_requested for MainWindow to actually
    act on (see mainwindow_vaults._on_remove_recent_vault)."""

    REVEAL_COLUMN_WIDTH = 28  # px of the row's right edge that means "show the row menu"

    remove_requested = Signal(Path)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._reveal_paths: dict[QAction, Path] = {}
        # Actions offering "Remove from Recent Vaults" in their row
        # menu -- everything except the currently-open vault (see
        # add_vault_action's removable param and
        # mainwindow_vaults._populate_vault_menu, which only passes
        # removable=False for that one entry).
        self._removable: set[QAction] = set()

    def add_vault_action(self, label: str, path: Path, *, enabled: bool = True, removable: bool | None = None) -> QAction:
        action = self.addAction(f"{label}\t…")
        action.setEnabled(enabled)
        removable = enabled if removable is None else removable
        hint = " · remove it from this list" if removable else ""
        action.setToolTip(f"{path}\n\nClick the … to show this vault in your file manager{hint}")
        self._reveal_paths[action] = path
        if removable:
            self._removable.add(action)
        return action

    def mouseReleaseEvent(self, event):
        action = self.actionAt(event.pos())
        path = self._reveal_paths.get(action)
        if path is not None:
            row = self.actionGeometry(action)
            if event.pos().x() >= row.right() - self.REVEAL_COLUMN_WIDTH:
                self._show_row_menu(action, path, event.globalPos())
                return
        super().mouseReleaseEvent(event)

    def _show_row_menu(self, action: QAction, path: Path, global_pos):
        # The vault list stays open underneath while the row menu is
        # shown on top of it; it's only closed once an action is picked.
        menu = QMenu(self)
        reveal_action = menu.addAction("Show in File Manager")
        remove_action = menu.addAction("Remove from Recent Vaults") if action in self._removable else None
        chosen = menu.exec(global_pos)
        if chosen is None:
            return
        self.close()
        if chosen is reveal_action:
            reveal_in_file_manager(path)
        elif remove_action is not None and chosen is remove_action:
            self.remove_requested.emit(path)

    def clear(self):
        super().clear()
        self._reveal_paths.clear()
        self._removable.clear()


class _UIBuildMixin:

    def showEvent(self, event):
        super().showEvent(event)
        # setFocus() in __init__ can be overridden by whatever the
        # window manager decides to focus once the window actually
        # becomes visible/active, on some platforms -- reasserting it
        # here on every show (harmless if already focused) is what
        # makes arrow keys reliably land on the grid right from launch.
        self.grid_view.setFocus()

    def _build_ui(self):
        central = QWidget()
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        root_layout.addWidget(self._build_top_bar())

        # Not shown in the UI — kept only as internal state so sidebar
        # tag clicks (query_activated -> _apply_query_text) and
        # run_search() still have a query string to work with.
        self.search_edit = QLineEdit()
        self.search_edit.returnPressed.connect(self.run_search)
        self.search_edit.setVisible(False)

        splitter = QSplitter(Qt.Horizontal)

        self.sidebar = TagSidebar()
        self.sidebar.query_activated.connect(self._apply_query_text)
        self.sidebar.delete_tag_requested.connect(self._on_delete_tag_requested)
        self.sidebar.rename_tag_requested.connect(self._on_rename_tag_requested)
        self.sidebar.create_tag_requested.connect(self._on_create_tag_requested)
        self.sidebar.set_tag_color_requested.connect(self._on_set_tag_color_requested)
        self.sidebar.bulk_tag_drop_requested.connect(self._on_bulk_tag_drop)
        self.sidebar.recent_activated.connect(self._on_recent_activated)
        self.sidebar.trash_activated.connect(self._on_trash_activated)
        self.sidebar.collection_activated.connect(self._on_collection_activated)
        self.sidebar.create_collection_requested.connect(self._on_create_collection_requested)
        self.sidebar.rename_collection_requested.connect(self._on_rename_collection_requested)
        self.sidebar.delete_collection_requested.connect(self._on_delete_collection_requested)
        self.sidebar.bulk_collection_drop_requested.connect(self._on_bulk_collection_drop)
        self.sidebar.bulk_trash_drop_requested.connect(self._on_bulk_trash_drop)
        self.sidebar.empty_trash_requested.connect(self._on_empty_trash_requested)
        self.sidebar.collections_header_activated.connect(self._on_collections_header_activated)
        self.sidebar.setMaximumWidth(320)
        splitter.addWidget(self.sidebar)

        self.grid_view = make_grid_view(self.model)
        self.grid_view.doubleClicked.connect(lambda _i: self.toggle_quick_preview())
        self.grid_view.selectionModel().selectionChanged.connect(self._on_selection_changed)
        self.grid_view.viewport().installEventFilter(self)
        self.grid_view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.grid_view.customContextMenuRequested.connect(self._open_grid_context_menu)
        # Infinite scroll: check for more rows to load whenever the
        # scrollbar moves (scrolling near the bottom) or the viewport
        # changes size (window/splitter resize, or a thumbnail-size
        # change reflowing more columns onto screen) -- either can
        # newly reveal empty space below the last loaded row. See
        # _maybe_load_more_rows().
        self.grid_view.verticalScrollBar().valueChanged.connect(self._maybe_load_more_rows)
        self.grid_view.resized.connect(self._maybe_load_more_rows)

        # A collection can be shown either as the normal grid or as a
        # free-form mood board; the stack swaps between the two (see
        # mainwindow_board.py).
        self.board_view = BoardView()
        self.board_view.set_paths(self.controller.paths)
        self.board_view.layout_edited.connect(self._on_board_layout_edited)
        self.board_view.layout_auto.connect(self._on_board_layout_auto)
        self.board_view.groups_edited.connect(self._on_board_groups_edited)
        self.board_view.selection_changed.connect(self._on_selection_changed)
        self.board_view.item_activated.connect(self._on_board_item_activated)
        self.board_view.context_requested.connect(self._open_board_context_menu)
        self.board_view.text_edit_requested.connect(self._board_edit_text)
        self.view_stack = QStackedWidget()
        self.view_stack.addWidget(self.grid_view)
        self.view_stack.addWidget(self.board_view)
        splitter.addWidget(self.view_stack)

        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([260, 1000])

        root_layout.addWidget(splitter, stretch=1)

        self.setCentralWidget(central)

        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("Ready")
        # The default QStatusBar size grip reserves its own bit of
        # space to the right of the last permanent widget, which is
        # what left the thumbnail-size slider looking short of the
        # actual right edge of the window. Nothing here is user-
        # resizable via that corner anyway, so just turn it off.
        self.status_bar.setSizeGripEnabled(False)

        # "Tile size" slider, docked at the right end of the status bar
        # (as a permanent widget) so thumbnails can be zoomed in/out
        # without going through a menu, while the item-count/progress
        # message stays at the left end of the same row.
        # QStatusBar hands its permanent-widget area whatever width is
        # left over in the bar, not just this group's sizeHint, so
        # without a stretch here the slider ends up left-aligned with
        # a same-colored blank strip trailing off to the actual right
        # edge of the window. Putting the stretch at the *front* of
        # this layout instead makes that leftover space collect on
        # the left of the group -- pinning the label/slider flush
        # against the real right edge.
        # Vault stats (item/tag/collection counts + size on disk), kept
        # up to date by vault_stats.py; sits just left of the slider.
        self.vault_stats_label = QLabel("")
        self.vault_stats_label.setStyleSheet("color: #6d6d76; padding-right: 16px;")
        self.status_bar.addPermanentWidget(self.vault_stats_label)

        thumb_controls = QWidget()
        thumb_controls_layout = QHBoxLayout(thumb_controls)
        thumb_controls_layout.setContentsMargins(0, 0, 12, 0)
        thumb_controls_layout.setSpacing(8)
        thumb_controls_layout.addStretch(1)
        thumb_label = QLabel("Thumbnail size")
        thumb_label.setStyleSheet("color: #6d6d76;")
        thumb_controls_layout.addWidget(thumb_label)
        self.thumb_size_slider = QSlider(Qt.Horizontal)
        self.thumb_size_slider.setRange(MIN_CELL_SIZE, MAX_CELL_SIZE)
        self.thumb_size_slider.setValue(CELL_SIZE)
        self.thumb_size_slider.setToolTip(f"Thumbnail size ({CELL_SIZE}px)")
        self.thumb_size_slider.setMaximumWidth(160)
        self.thumb_size_slider.valueChanged.connect(self._on_thumb_size_changed)
        thumb_controls_layout.addWidget(self.thumb_size_slider)
        self.status_bar.addPermanentWidget(thumb_controls)

        self.detached_previews: list[QWidget] = []
        self.preview = self._create_quick_preview()
        self.multi_preview = self._create_multi_preview()

    def _create_quick_preview(self) -> QuickPreview:
        """Builds a fresh QuickPreview and wires it up the same way
        every time -- used both for the very first one (__init__) and
        for the replacement built the moment the current one gets
        pinned (see _on_preview_pinned), so pinning a preview never
        eats the next Enter-key preview: this new instance takes over
        as self.preview, while the pinned one lives on independently."""
        preview = QuickPreview(self)
        preview.navigation_key.connect(self._on_preview_navigation_key)
        preview.pin_toggled.connect(
            lambda pinned, w=preview: self._on_preview_pinned(w, "single", pinned)
        )
        return preview

    def _create_multi_preview(self) -> MultiPreview:
        multi_preview = MultiPreview(self)
        multi_preview.navigation_key.connect(self._on_preview_navigation_key)
        multi_preview.pin_toggled.connect(
            lambda pinned, w=multi_preview: self._on_preview_pinned(w, "multi", pinned)
        )
        return multi_preview

    def _build_top_bar(self) -> QWidget:
        """Rounded white card pinned along the top of the window (in
        place of a native QToolBar, so it can be styled as a single
        card rather than the platform's own toolbar chrome -- see
        theme.py). Holds the vault switcher and the two import
        actions; switching vaults never requires a separate dialog:
        click the vault button and pick a recent vault, or reach the
        Browse/Create actions, all from one dropdown menu that's
        rebuilt fresh (via aboutToShow) every time it's opened so the
        recent-vaults list is always current."""
        bar = QWidget()
        bar.setObjectName("topBar")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(8, 5, 8, 5)
        layout.setSpacing(4)

        self.vault_switch_button = QToolButton()
        self.vault_switch_button.setText(f"📁 {self.controller.paths.root.stem}")
        self.vault_switch_button.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.vault_switch_button.setPopupMode(QToolButton.InstantPopup)
        self.vault_switch_button.setToolTip(
            "Switch to a recent vault, browse for one, or create a new one"
        )
        layout.addWidget(self.vault_switch_button)

        self.vault_menu = VaultMenu(self.vault_switch_button)
        self.vault_menu.aboutToShow.connect(self._populate_vault_menu)
        self.vault_menu.remove_requested.connect(self._on_remove_recent_vault)
        self.vault_switch_button.setMenu(self.vault_menu)

        sep = QFrame()
        sep.setObjectName("vSep")
        sep.setFrameShape(QFrame.VLine)
        layout.addWidget(sep)

        import_files_button = QToolButton()
        import_files_button.setText("Import Files…")
        import_files_button.setToolTip("Import individual reference images")
        import_files_button.clicked.connect(self.import_files_dialog)
        layout.addWidget(import_files_button)

        import_folder_button = QToolButton()
        import_folder_button.setText("Import Folder…")
        import_folder_button.setToolTip("Import every supported image in a folder")
        import_folder_button.clicked.connect(self.import_folder_dialog)
        layout.addWidget(import_folder_button)

        find_dupes_button = QToolButton()
        find_dupes_button.setText("Find Duplicates…")
        find_dupes_button.setToolTip(
            "Find visually similar images (resized or re-saved copies) and clean them up")
        find_dupes_button.clicked.connect(self.find_similar_images)
        layout.addWidget(find_dupes_button)

        # Grid | Board toggle -- only shown while exactly one collection
        # is open (see _sync_board_after_search).
        self.view_toggle_box = QWidget()
        toggle_layout = QHBoxLayout(self.view_toggle_box)
        toggle_layout.setContentsMargins(0, 0, 0, 0)
        toggle_layout.setSpacing(2)
        vsep = QFrame()
        vsep.setObjectName("vSep")
        vsep.setFrameShape(QFrame.VLine)
        toggle_layout.addWidget(vsep)
        self.view_grid_button = QToolButton()
        self.view_grid_button.setText("Grid")
        self.view_grid_button.setCheckable(True)
        self.view_grid_button.setToolTip("Show this collection as a grid")
        self.view_board_button = QToolButton()
        self.view_board_button.setText("Board")
        self.view_board_button.setCheckable(True)
        self.view_board_button.setToolTip("Show this collection as a free-form mood board")
        group = QButtonGroup(self.view_toggle_box)
        group.setExclusive(True)
        group.addButton(self.view_grid_button)
        group.addButton(self.view_board_button)
        self.view_grid_button.clicked.connect(lambda: self._set_board_pref(False))
        self.view_board_button.clicked.connect(lambda: self._set_board_pref(True))
        toggle_layout.addWidget(self.view_grid_button)
        toggle_layout.addWidget(self.view_board_button)
        self.board_tools_box = QWidget()
        tools_layout = QHBoxLayout(self.board_tools_box)
        tools_layout.setContentsMargins(0, 0, 0, 0)
        tools_layout.setSpacing(2)
        text_button = QToolButton()
        text_button.setText("Add Text")
        text_button.setToolTip("Add a text label to the board (double-click a label to edit it)")
        text_button.clicked.connect(lambda: self._board_add_text())
        tools_layout.addWidget(text_button)
        toggle_layout.addWidget(self.board_tools_box)
        layout.addWidget(self.view_toggle_box)
        self.view_toggle_box.setVisible(False)

        layout.addStretch(1)

        sep2 = QFrame()
        sep2.setObjectName("vSep")
        sep2.setFrameShape(QFrame.VLine)
        layout.addWidget(sep2)

        # The primary (bold/dark) action in the bar, pinned to the
        # right -- once something's selected, tagging it is the single
        # most common next thing someone does.
        self.edit_tags_button = QToolButton()
        self.edit_tags_button.setObjectName("primaryButton")
        self.edit_tags_button.setText("Edit Tags")
        self.edit_tags_button.setToolTip("Add or remove tags on the selected item(s) (T)")
        self.edit_tags_button.clicked.connect(self.open_batch_tag_dialog)
        self.edit_tags_button.setEnabled(False)
        layout.addWidget(self.edit_tags_button)

        return bar

    def _build_shortcuts(self):
        hotkeys = [
            (QKeySequence.Open, self.vault_switch_button.showMenu),
            (QKeySequence("T"), self.open_batch_tag_dialog),
            (QKeySequence(Qt.Key_Return), self.toggle_quick_preview),
            (QKeySequence(Qt.Key_Enter), self.toggle_quick_preview),
            (QKeySequence("S"), self.cycle_star),
            (QKeySequence.Undo, self.undo_last),
            (QKeySequence("Ctrl+Shift+Z"), self.redo_last),
            (QKeySequence("Ctrl+Y"), self.redo_last),
            (QKeySequence(Qt.Key_Delete), self.delete_selected_assets),
            (QKeySequence(Qt.Key_Backspace), self.delete_selected_assets),
            (QKeySequence(Qt.Key_Escape), self.clear_selection_or_modals),
            (QKeySequence.Copy, self.copy_selected_to_clipboard),
            (QKeySequence.Paste, self.paste_from_clipboard),
            (QKeySequence("Alt+Down"), self.sidebar.select_next),
            (QKeySequence("Alt+Up"), self.sidebar.select_previous),
            # Both "=" (the unshifted key most keyboards actually send
            # for Plus) and "+" (shifted/numpad plus) are bound so the
            # shortcut fires regardless of keyboard layout. No Ctrl
            # modifier: whenever a preview popup has keyboard focus it
            # grabs +/- itself to zoom the media instead (see
            # QuickPreview/MultiPreview.keyPressEvent in preview.py),
            # so these plain-key shortcuts only ever reach the grid
            # when no popup is open to intercept them first.
            (QKeySequence("="), lambda: self._adjust_thumb_size(THUMB_SIZE_STEP)),
            (QKeySequence("+"), lambda: self._adjust_thumb_size(THUMB_SIZE_STEP)),
            (QKeySequence("-"), lambda: self._adjust_thumb_size(-THUMB_SIZE_STEP)),
            (QKeySequence("Ctrl+0"), self._reset_thumb_size),
        ]
        self._shortcuts = []
        for seq, slot in hotkeys:
            sc = QShortcut(seq, self)
            sc.activated.connect(slot)
            self._shortcuts.append(sc)
