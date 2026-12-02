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
Left sidebar: a QTreeWidget with fixed "All" / "Untagged" / "Favorites" /
"Recently Viewed" / "Trash" entries, a "Collections" section (a flat
list of arbitrary user-named groups, sibling to tags -- collections do
not nest; see database.py's flat `collections` table), and a nested tag
tree (tags are split on ":" at every level, so "A:B" nests under "A"
instead of appearing as an unrelated entry).

A collection node's "(count)" is simply how many items are in it.

Recently Viewed, Trash, and Collections are each an exclusive view:
selecting one of them clears/ignores any tag selection and emits its
own dedicated signal (recent_activated, trash_activated,
collection_activated) instead of query_activated. Selecting
"All"/"Untagged"/"Favorites" or any tag node goes back to emitting
query_activated as before, per _apply_current_selection()'s
combination logic below.

Collections support the same multi-select-to-combine behavior as
tags: Ctrl/Shift-click multiple Collection nodes and
collection_activated is emitted with the full list of selected
collection ids, shown as the union of everything in any of them.
Collections don't combine with tags, though -- selecting a Collection
alongside tag nodes ignores the tags entirely, same as it always has.

Clicking a tag/namespace node emits a signal with the search-bar text
to apply (so it reuses the same query parser as manual typing). The
tree supports multi-selecting tags the usual way -- Ctrl+click to
toggle individual nodes in/out of the selection, Shift+click to select
a contiguous range -- and the emitted query becomes an OR of every
selected tag's query, so the grid shows the union of everything tagged
with any of them. A parent (namespace) node always queries its own
exact tag only, ignoring anything nested underneath it -- select a
nested sub-tag too (Ctrl/Shift-click) if you want both included. The
displayed "(count)" next to each tag is likewise always that tag's own
exact-match count.

Right-clicking anywhere in the tree offers "New Tag…" (creates a
standalone tag with no media attached yet -- it still shows up with a
(0) count, per get_tag_tree()'s handling of unused tags). If a tag is
under the cursor (or otherwise currently selected), the action instead
reads "New Tag Under '<path>'…" and pre-fills the New Tag dialog with
that path plus a trailing ":", cursor at the end -- so adding a nested
child like "Locomotion:Run:Fast" only means typing the new last
segment instead of the whole path from scratch. Right-
clicking an actual tag node additionally offers "Rename Tag…" (renames
it and, if it has sub-tags, rewrites every descendant path too),
"Delete Tag" (removes it and, if it has sub-tags, all of its
descendants too), and a "Set Color" submenu of preset swatches (see
tag_colors.py) so a tag can be given a color for at-a-glance
recognition; the assigned color shows as a small dot next to the tag
in this tree. A namespace and its nested sub-tags each carry their
own color independently -- color is never inherited from a parent
tag.

The tree also accepts drops from the thumbnail grid: dragging the
current grid selection onto a tag node bulk-assigns that tag to every
dropped item (see MEDIA_ID_MIME in grid.py for the drag payload format).
"""
from __future__ import annotations

from PySide6.QtCore import Signal, Qt, QElapsedTimer, QEvent, QSize
from PySide6.QtGui import QColor, QIcon, QPainter, QPen
from PySide6.QtWidgets import (
    QTreeWidget, QTreeWidgetItem, QTreeWidgetItemIterator, QMenu,
    QAbstractItemView, QWidget, QVBoxLayout, QStyledItemDelegate,
)

from grid import MEDIA_ID_MIME
from middle_mouse_pan import MiddleMousePanMixin
from tag_colors import TAG_COLOR_PRESETS, swatch_icon, collection_icon

QueryRole = 1000
TagPathRole = 1001  # full tag path, only set on real deletable tag nodes
SegmentRole = 1002  # this node's own display segment (e.g. "hands"), no counts
CountRole = 1003    # exact-tag-only count, ignoring nested sub-tags
ColorRole = 1004  # effective color hex for this tag (own if root, else inherited from its root), or None
SpecialRole = 1005     # "recent" / "trash" on the two fixed special nodes, else None
CollectionIdRole = 1006  # int collection id on a collection child node, else None
CollectionsHeaderRole = 1007  # True on the "Collections" group header node
TagsDividerRole = 1008  # True on the non-interactive "Tags" divider row
DRAG_HOVER_COLOR = QColor("#2d5a8c")


class _DragHoverDelegate(QStyledItemDelegate):
    """Paints an explicit highlight rectangle over whichever item is
    the current drag-and-drop target, on top of the tree's normal
    per-item painting.

    This exists because item.setBackground() has no visible effect
    here: theme.py defines QSS rules for QTreeWidget::item (padding,
    hover, selected), and once a stylesheet touches a subcontrol like
    that, Qt paints every item entirely through the stylesheet and
    ignores whatever QBrush an individual QTreeWidgetItem was given --
    so the old "highlight the hovered drop target" approach was
    silently a no-op the whole time. Painting the highlight ourselves,
    after the item's normal paint(), sidesteps that entirely."""

    def __init__(self, tree: "_TagTreeWidget"):
        super().__init__(tree)
        self._tree = tree

    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        if index.data(TagsDividerRole):
            # Clear full-width rule marking where Collections ends and
            # Tags begins (painted here since QSS owns item painting).
            painter.save()
            painter.setPen(QPen(QColor("#8a8a8a"), 2))
            y = option.rect.top() + 3
            painter.drawLine(0, y, self._tree.viewport().width(), y)
            painter.restore()
        if self._tree._drag_hover_item is None:
            return
        if self._tree.itemFromIndex(index) is not self._tree._drag_hover_item:
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        rect = option.rect.adjusted(1, 1, -1, -1)
        fill = QColor(DRAG_HOVER_COLOR)
        fill.setAlpha(70)
        painter.setBrush(fill)
        painter.setPen(QPen(DRAG_HOVER_COLOR, 2))
        painter.drawRoundedRect(rect, 3, 3)
        painter.restore()


class _TagTreeWidget(MiddleMousePanMixin, QTreeWidget):
    """The actual tree widget. Kept private -- TagSidebar (below) is the
    public widget wrapping it."""

    query_activated = Signal(str)  # text to place into the search bar
    delete_tag_requested = Signal(str)  # full tag path to delete
    rename_tag_requested = Signal(str)  # full tag path to rename
    create_tag_requested = Signal(str)  # tag path to prefill as "path:" prefix, "" if none
    set_tag_color_requested = Signal(str, object)  # full tag path, hex str or None to clear
    bulk_tag_drop_requested = Signal(list, str)  # media_ids, tag_path to apply

    recent_activated = Signal()  # "Recently Viewed" node selected
    trash_activated = Signal()  # "Trash" node selected
    collection_activated = Signal(list)  # list of selected collection ids
    create_collection_requested = Signal()
    rename_collection_requested = Signal(int, str)  # collection id, current name
    delete_collection_requested = Signal(int, str)  # collection id, name
    bulk_collection_drop_requested = Signal(list, int)  # media_ids, collection id
    bulk_trash_drop_requested = Signal(list)  # media_ids dropped onto Trash
    empty_trash_requested = Signal()
    collections_header_activated = Signal()  # "Collections" group header selected

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setHeaderHidden(True)
        self.setColumnCount(1)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.itemActivated.connect(self._on_activation_event)
        self.itemClicked.connect(self._on_activation_event)
        self.itemSelectionChanged.connect(self._apply_current_selection)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._on_context_menu)

        # Accept drops of grid selections for bulk tagging; the sidebar
        # itself doesn't originate drags, only receives them. This is
        # independent of the ExtendedSelection mode above, which only
        # governs Ctrl/Shift multi-select of tree nodes.
        self.setDragDropMode(QAbstractItemView.DropOnly)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setItemDelegate(_DragHoverDelegate(self))
        self._drag_hover_item: QTreeWidgetItem | None = None

        # Own accumulation buffer for keyboardSearch() below, instead
        # of trusting Qt's built-in one -- see that method's docstring
        # for why: setCurrentItem() there resets Qt's internal buffer
        # as a side effect, so Qt hands us only the single newest
        # character on every keystroke rather than a growing string.
        self._quickjump_buffer = ""
        self._quickjump_timer = QElapsedTimer()
        self._init_middle_mouse_pan()

    def refresh(
        self,
        tag_tree: list[dict],
        collections: list[dict] | None = None,
        trash_count: int = 0,
    ):
        """tag_tree: nested list of {segment, full_path, count, color,
        children} as returned by RefVaultController.get_tag_tree().
        collections: flat list of {id, name, count} as returned by
        RefVaultController.get_all_collections()."""
        # Selection changes fire while rebuilding (clear()/addTopLevelItem
        # both touch selection state), which would otherwise re-emit
        # query_activated / re-apply whatever view was active mid-rebuild.
        # Block that until the tree is fully back in place.
        self.blockSignals(True)
        try:
            self.clear()

            all_item = QTreeWidgetItem(["All"])
            all_item.setData(0, QueryRole, "")
            self.addTopLevelItem(all_item)

            untagged_item = QTreeWidgetItem(["Untagged"])
            untagged_item.setData(0, QueryRole, "untagged:")
            self.addTopLevelItem(untagged_item)

            favorites_item = QTreeWidgetItem(["★ Favorites"])
            favorites_item.setData(0, QueryRole, "fav:")
            self.addTopLevelItem(favorites_item)

            recent_item = QTreeWidgetItem(["🕐 Recently Viewed"])
            recent_item.setData(0, SpecialRole, "recent")
            self.addTopLevelItem(recent_item)

            trash_item = QTreeWidgetItem([f"🗑 Trash ({trash_count})"])
            trash_item.setData(0, SpecialRole, "trash")
            self.addTopLevelItem(trash_item)

            collections_header = QTreeWidgetItem(["Collections"])
            collections_header.setIcon(0, collection_icon())
            collections_header.setData(0, CollectionsHeaderRole, True)
            collections_header.setFlags(collections_header.flags() & ~Qt.ItemIsSelectable)
            for col in (collections or []):
                collections_header.addChild(self._build_collection_item(col))
            self.addTopLevelItem(collections_header)

            divider = QTreeWidgetItem(["Tags"])
            divider.setData(0, TagsDividerRole, True)
            divider.setFlags(Qt.NoItemFlags)
            font = divider.font(0)
            font.setBold(True)
            divider.setFont(0, font)
            divider.setForeground(0, QColor("#aaaaaa"))
            divider.setSizeHint(0, QSize(0, 34))
            self.addTopLevelItem(divider)

            for node in tag_tree:
                self.addTopLevelItem(self._build_item(node))

            self.expandAll()
        finally:
            self.blockSignals(False)

    def _build_item(self, node: dict) -> QTreeWidgetItem:
        item = QTreeWidgetItem([""])
        item.setData(0, TagPathRole, node["full_path"])
        item.setData(0, SegmentRole, node["segment"])
        item.setData(0, CountRole, node["count"])
        item.setData(0, ColorRole, node.get("color"))
        for child in node["children"]:
            item.addChild(self._build_item(child))
        self._refresh_item_display(item)
        return item

    def _build_collection_item(self, node: dict) -> QTreeWidgetItem:
        """Builds a single collection node. Collections are a flat
        list (see RefVaultController.get_all_collections()) -- no
        recursion needed."""
        item = QTreeWidgetItem([f"{node['name']}  ({node['count']})"])
        item.setIcon(0, collection_icon())
        item.setData(0, CollectionIdRole, node["id"])
        item.setData(0, SegmentRole, node["name"])
        return item

    def _refresh_item_display(self, item: QTreeWidgetItem):
        """(Re)computes this item's label, icon, and QueryRole from its
        stored segment/count/color. Called when building the tree."""
        segment = item.data(0, SegmentRole)
        count = item.data(0, CountRole)
        item.setText(0, f"{segment}  ({count})")

        color = item.data(0, ColorRole)
        item.setIcon(0, swatch_icon(color) if color else QIcon())

        item.setData(0, QueryRole, item.data(0, TagPathRole))

    def _on_activation_event(self, item: QTreeWidgetItem, _column: int = 0):
        """Handles itemClicked/itemActivated. These fire on every click
        even when the click doesn't actually change the selection (e.g.
        re-clicking the sole already-selected item), so this is kept as
        a thin wrapper around _apply_current_selection() to stay
        responsive in that case too; itemSelectionChanged (connected
        separately) covers the rest -- Ctrl/Shift multi-select changes,
        and keyboard/arrow-key navigation.

        The "Collections" header is deliberately not selectable (it's
        just a group label), but Qt still fires itemClicked for a click
        on it since it's otherwise enabled. Without this guard, that
        click would fall through to _apply_current_selection() reading
        whatever *was* selected before (often nothing), which looked
        like clicking "Collections" randomly resetting the view to
        "All". Handle it directly here instead."""
        if item is not None and item.data(0, CollectionsHeaderRole):
            self.collections_header_activated.emit()
            return
        self._apply_current_selection()

    def _apply_current_selection(self):
        """Builds the query to apply from *every* currently selected
        node (plain single-select still "just works" since that's the
        len(queries) == 1 case), and emits it as one query_activated
        signal. Multiple selected tags are OR'd together so the grid
        shows the union of everything tagged with any of them -- reuses
        the search bar's existing "A OR B" grammar rather than adding a
        second filtering path. Empty/"All"-style queries ("") are
        dropped from the combination since OR-ing in "show everything"
        alongside specific tags wouldn't add up to anything meaningful;
        if that leaves nothing, the effective query is "" (show all),
        matching what selecting only "All" (or nothing) already means.

        Landing on the "Collections" header itself (mouse click, native
        arrow-key navigation, or the Alt+Up/Down shortcut) is a special
        case worth guarding first: the header isn't selectable, so
        Qt's "clear old selection, select the new current item" dance
        clears whatever tag/All/etc. *was* selected without managing
        to select the header in its place. That leaves selectedItems()
        empty, which the logic below would otherwise read as "nothing
        selected" == the "All" query -- briefly flashing every image
        before _on_activation_event's itemClicked handler catches up
        and corrects it to the empty Collections-header view a moment
        later. Checking currentItem() up front (rather than only
        reacting in the itemClicked handler) means this same case gets
        handled immediately regardless of *how* the header was landed
        on, so there's no in-between frame where the grid shows
        everything."""
        current = self.currentItem()
        if current is not None and current.data(0, CollectionsHeaderRole):
            self.collections_header_activated.emit()
            return

        selected = self.selectedItems()

        # Recently Viewed / Trash / Collections are each an exclusive
        # view rather than something that combines with tag OR-groups --
        # multi-selecting a special node alongside tags wouldn't mean
        # anything coherent, so the first Recently-Viewed/Trash node
        # found wins and nothing else in the selection is consulted.
        # Collections are the exception: multiple selected Collections
        # combine with each other (union, same spirit as multiple
        # selected tags), just not with tags.
        collection_ids = []
        for item in selected:
            special = item.data(0, SpecialRole)
            if special == "recent":
                self.recent_activated.emit()
                return
            if special == "trash":
                self.trash_activated.emit()
                return
            collection_id = item.data(0, CollectionIdRole)
            if collection_id is not None:
                collection_ids.append(collection_id)
        if collection_ids:
            self.collection_activated.emit(collection_ids)
            return

        queries = []
        seen = set()
        for item in selected:
            query = item.data(0, QueryRole)
            if not query:  # None (shouldn't happen) or "" (the "All" node)
                continue
            if query not in seen:
                seen.add(query)
                queries.append(query)
        combined = queries[0] if len(queries) == 1 else " OR ".join(queries)
        self.query_activated.emit(combined)

    def select_adjacent(self, delta: int):
        """Moves the current selection to the next (`delta=1`) or
        previous (`delta=-1`) visible row in display order -- itemBelow
        / itemAbove already walk the tree the same way arrow keys would
        (respecting expand/collapse state), so this mirrors normal
        keyboard navigation but is invokable from a window-wide
        shortcut (Alt+Up/Alt+Down) regardless of which widget
        currently has focus. Falls back to the first row if nothing is
        selected yet. Activates the landed-on row the same way a click
        would, so the grid's filter updates immediately rather than
        only on the next explicit click/Enter."""
        current = self.currentItem()
        if current is None:
            target = self.topLevelItem(0)
        else:
            target = self.itemBelow(current) if delta > 0 else self.itemAbove(current)
        while target is not None and target.data(0, TagsDividerRole):
            target = self.itemBelow(target) if delta > 0 else self.itemAbove(target)
        if target is None:
            return
        self.setCurrentItem(target)
        self.scrollToItem(target)

    QUICKJUMP_TIMEOUT_MS = 1800  # consecutive keystrokes within this land in the same search

    def event(self, e):
        """Claims plain letter/digit/punctuation keystrokes for
        ourselves while we have focus, the same way QLineEdit already
        does automatically for any text field. Without this, a bare
        unmodified key like "S" or "T" -- both bound as app-wide
        QShortcuts (star, tag dialog; see main.py's _build_shortcuts)
        -- never reaches keyboardSearch() below at all: Qt offers
        every keypress to the focused widget as a ShortcutOverride
        event first, and only falls back to the global shortcut if
        that widget doesn't claim it. QTreeWidget doesn't normally
        need to claim plain letters (it's not usually a typing
        widget), so those letters were being eaten by the app-wide
        shortcuts before quick-jump search ever saw them -- typing
        "sta" for "Daily:Stand" was actually only ever searching for
        "a", since "s" and "t" were intercepted first.

        Only unmodified printable characters are claimed; Ctrl/Alt
        combos (copy/paste, Alt+Up/Down, etc.) and non-printable keys
        (arrows, Delete, Escape, Enter -- none of which produce
        printable .text()) are left alone and continue past this to
        their normal shortcuts or QTreeWidget's own handling.
        """
        if e.type() == QEvent.ShortcutOverride:
            if (
                e.modifiers() in (Qt.NoModifier, Qt.ShiftModifier)
                and e.text()
                and e.text().isprintable()
            ):
                e.accept()
                return True
        return super().event(e)

    def keyboardSearch(self, search: str):
        """Overrides QAbstractItemView's built-in type-ahead so typing
        jumps by *full tag path* ("anatomy:hands") instead of Qt's
        default, which only prefix-matches each row's displayed
        column-0 text -- for a namespaced tag that's just its leaf
        segment plus the "  (count)" suffix, so typing "anat" would
        never land on anything nested under "anatomy:".

        Maintains its own accumulation buffer (`_quickjump_buffer`)
        rather than trusting `search` to already be the accumulated
        string. It normally would be -- Qt's own QAbstractItemView
        builds it up internally across consecutive keystrokes -- but
        that internal buffer gets reset as a side effect whenever the
        current item changes, which setCurrentItem() below does on
        every match. The net effect without our own buffer: typing
        "fire" calls this once per letter with just that one letter
        each time ('f', then 'i', then 'r', then 'e'), so the tree
        jumps around to wherever each individual letter matches and
        only the very last keystroke actually determines where you
        land -- not the word as a whole. Timing out and resetting the
        buffer after QUICKJUMP_TIMEOUT_MS of no typing (rather than
        accumulating forever) is what makes starting a fresh search
        for a different tag a moment later work as expected too.

        Tries three match tiers, most specific first, and jumps to the
        first hit in tree order within whichever tier actually
        produces one:
          1. full path starts with the typed text -- covers explicitly
             typing a namespace prefix, e.g. "anatomy:h"
          2. this tag's own leaf segment starts with the typed text --
             the ordinary case, so typing "d" reliably lands on "Dance"
          3. full path contains the typed text anywhere -- a
             last-resort fallback for finding a tag by a fragment
             buried mid-name, e.g. "hand" still finds "anatomy:hands"

        A single "contains anywhere" pass used to be tier 1 on its
        own, which was a separate bug: typing "d" could land on
        "seductive" (a "d" appears mid-word) or "i" could land on a
        tag nested under an unrelated "expression:" namespace (the "i"
        is from "expression", not the tag itself) -- whichever such
        tag happened to come first in tree order, ahead of the "Dance"
        or "Instrument" actually being typed for. Trying the
        startswith tiers first means an exact-prefix match always wins
        over an unrelated substring hit, and the substring fallback
        only kicks in when nothing actually starts with what was
        typed.

        Falls back to Qt's default search for the handful of non-tag
        rows (All/Untagged/Favorites/Recently Viewed/Trash/
        Collections/collection children), none of which carry a
        TagPathRole.
        """
        if (
            not self._quickjump_timer.isValid()
            or self._quickjump_timer.elapsed() > self.QUICKJUMP_TIMEOUT_MS
        ):
            self._quickjump_buffer = ""
        self._quickjump_buffer += search
        self._quickjump_timer.restart()

        needle = self._quickjump_buffer.strip().lower()
        if not needle:
            return

        for matches in (
            lambda path, seg: path.startswith(needle),
            lambda path, seg: seg.startswith(needle),
            lambda path, seg: needle in path,
        ):
            it = QTreeWidgetItemIterator(self, QTreeWidgetItemIterator.All)
            while it.value():
                candidate = it.value()
                path = candidate.data(0, TagPathRole)
                if path:
                    segment = (candidate.data(0, SegmentRole) or "").lower()
                    if matches(path.lower(), segment):
                        self.setCurrentItem(candidate)
                        self.scrollToItem(candidate)
                        return
                it += 1

        super().keyboardSearch(search)

    def _on_context_menu(self, pos):
        item = self.itemAt(pos)

        # Trash: only offer "Empty Trash…".
        if item is not None and item.data(0, SpecialRole) == "trash":
            menu = QMenu(self)
            empty_action = menu.addAction("Empty Trash…")
            if menu.exec(self.viewport().mapToGlobal(pos)) == empty_action:
                self.empty_trash_requested.emit()
            return

        # Collections header or one of its children.
        collection_id = item.data(0, CollectionIdRole) if item is not None else None
        is_collections_header = item is not None and item.data(0, CollectionsHeaderRole)
        if item is not None and (collection_id is not None or is_collections_header):
            menu = QMenu(self)
            name = item.data(0, SegmentRole) if collection_id is not None else None
            new_collection_action = menu.addAction("New Collection…")
            rename_collection_action = None
            delete_collection_action = None
            if collection_id is not None:
                menu.addSeparator()
                rename_collection_action = menu.addAction(f"Rename '{name}'…")
                menu.addSeparator()
                delete_collection_action = menu.addAction(f"Delete Collection '{name}'…")
            chosen = menu.exec(self.viewport().mapToGlobal(pos))
            if chosen == new_collection_action:
                self.create_collection_requested.emit()
            elif chosen == rename_collection_action:
                self.rename_collection_requested.emit(collection_id, name)
            elif chosen == delete_collection_action:
                self.delete_collection_requested.emit(collection_id, name)
            return

        tag_path = item.data(0, TagPathRole) if item is not None else None
        if tag_path is None:
            # Right-clicked empty space in the tree -- fall back to
            # whatever tag is currently selected, if any, so "New Tag…"
            # can still offer to nest under it.
            current = self.currentItem()
            if current is not None:
                tag_path = current.data(0, TagPathRole)

        menu = QMenu(self)
        new_tag_label = f"New Tag Under '{tag_path}'…" if tag_path else "New Tag…"
        new_tag_action = menu.addAction(new_tag_label)
        if item is None:
            # Blank space below everything -- also offer to create a
            # collection here, since there's no more specific node to
            # right-click for it.
            new_collection_action = menu.addAction("New Collection…")
        else:
            new_collection_action = None

        rename_action = None
        delete_action = None
        color_menu = None
        clear_color_action = None
        color_actions: dict = {}  # QAction -> hex
        item_tag_path = item.data(0, TagPathRole) if item is not None else None
        if item_tag_path:  # All / Untagged / Favorites aren't deletable/renameable
            menu.addSeparator()
            has_children = item.childCount() > 0
            rename_action = menu.addAction(f"Rename '{item_tag_path}'…")
            label = (
                f"Delete '{item_tag_path}' and its sub-tags…"
                if has_children
                else f"Delete tag '{item_tag_path}'…"
            )
            delete_action = menu.addAction(label)

            # Color is only ever assignable at the namespace root --
            # sub-tags always inherit their root's color (see
            # RefVaultController.get_tag_tree()), so offering "Set
            # Color" on a nested tag would just be a no-op UI dead end.
            if ":" not in item_tag_path:
                menu.addSeparator()
                current_color = item.data(0, ColorRole)
                color_menu = menu.addMenu("Set Color")
                for name, hex_color in TAG_COLOR_PRESETS:
                    action = color_menu.addAction(swatch_icon(hex_color), name)
                    action.setCheckable(True)
                    action.setChecked(hex_color == current_color)
                    color_actions[action] = hex_color
                color_menu.addSeparator()
                clear_color_action = color_menu.addAction("No Color")
                clear_color_action.setCheckable(True)
                clear_color_action.setChecked(current_color is None)

        chosen = menu.exec(self.viewport().mapToGlobal(pos))
        if chosen == new_tag_action:
            self.create_tag_requested.emit(tag_path or "")
        elif chosen == new_collection_action:
            self.create_collection_requested.emit()
        elif chosen == delete_action:
            self.delete_tag_requested.emit(item_tag_path)
        elif chosen == rename_action:
            self.rename_tag_requested.emit(item_tag_path)
        elif chosen == clear_color_action:
            self.set_tag_color_requested.emit(item_tag_path, None)
        elif chosen in color_actions:
            self.set_tag_color_requested.emit(item_tag_path, color_actions[chosen])

    # ------------------------------------------------------- drag & drop

    def dragEnterEvent(self, event):
        if event.mimeData().hasFormat(MEDIA_ID_MIME):
            event.acceptProposedAction()
        else:
            event.ignore()

    @staticmethod
    def _is_drop_target(item: QTreeWidgetItem | None) -> bool:
        if item is None:
            return False
        return bool(
            item.data(0, TagPathRole)
            or item.data(0, CollectionIdRole) is not None
            or item.data(0, SpecialRole) == "trash"
        )

    def dragMoveEvent(self, event):
        if not event.mimeData().hasFormat(MEDIA_ID_MIME):
            event.ignore()
            return
        item = self.itemAt(event.position().toPoint())
        if self._drag_hover_item is not item:
            old_item = self._drag_hover_item
            self._drag_hover_item = item if self._is_drop_target(item) else None
            # Only the two rows whose look actually changed need
            # repainting -- old highlighted row losing it, new one
            # gaining it -- rather than the whole viewport. Note this
            # invalidates against the viewport, not self: visualItemRect()
            # is in viewport coordinates, and painting actually happens
            # on the viewport child widget, not the QTreeWidget itself --
            # updating the wrong one invalidates the wrong coordinate
            # space and leaves the old highlight's pixels on screen
            # uncleared as the drag moves on.
            if old_item is not None:
                self.viewport().update(self._hover_paint_rect(old_item))
            if self._drag_hover_item is not None:
                self.viewport().update(self._hover_paint_rect(self._drag_hover_item))
        if self._drag_hover_item is not None:
            event.acceptProposedAction()
        else:
            event.ignore()

    def _hover_paint_rect(self, item: QTreeWidgetItem):
        """visualItemRect() padded out a couple px so the delegate's
        antialiased rounded-rect stroke -- drawn right at the row's
        edge -- can't bleed just outside the invalidated region and
        leave a sliver behind."""
        return self.visualItemRect(item).adjusted(-2, -2, 2, 2)

    def dragLeaveEvent(self, event):
        if self._drag_hover_item is not None:
            self.viewport().update(self._hover_paint_rect(self._drag_hover_item))
            self._drag_hover_item = None
        event.accept()

    def dropEvent(self, event):
        item = self._drag_hover_item
        if self._drag_hover_item is not None:
            self.viewport().update(self._hover_paint_rect(self._drag_hover_item))
            self._drag_hover_item = None

        if not event.mimeData().hasFormat(MEDIA_ID_MIME):
            event.ignore()
            return
        if not self._is_drop_target(item):
            event.ignore()
            return
        raw = bytes(event.mimeData().data(MEDIA_ID_MIME)).decode("utf-8")
        media_ids = [mid for mid in raw.split("\n") if mid]
        if not media_ids:
            event.ignore()
            return

        if item.data(0, SpecialRole) == "trash":
            self.bulk_trash_drop_requested.emit(media_ids)
        elif item.data(0, CollectionIdRole) is not None:
            self.bulk_collection_drop_requested.emit(media_ids, item.data(0, CollectionIdRole))
        else:
            self.bulk_tag_drop_requested.emit(media_ids, item.data(0, TagPathRole))
        event.acceptProposedAction()


class TagSidebar(QWidget):
    """Public sidebar widget: thin wrapper around the tag tree. Forwards
    the tree's signals through unchanged so MainWindow doesn't need to
    know about the internal split."""

    query_activated = Signal(str)
    delete_tag_requested = Signal(str)
    rename_tag_requested = Signal(str)
    create_tag_requested = Signal(str)
    set_tag_color_requested = Signal(str, object)
    bulk_tag_drop_requested = Signal(list, str)

    recent_activated = Signal()
    trash_activated = Signal()
    collection_activated = Signal(list)
    create_collection_requested = Signal()
    rename_collection_requested = Signal(int, str)
    delete_collection_requested = Signal(int, str)
    bulk_collection_drop_requested = Signal(list, int)
    bulk_trash_drop_requested = Signal(list)
    empty_trash_requested = Signal()
    collections_header_activated = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(2)

        self.tree = _TagTreeWidget(self)
        self.tree.query_activated.connect(self.query_activated)
        self.tree.delete_tag_requested.connect(self.delete_tag_requested)
        self.tree.rename_tag_requested.connect(self.rename_tag_requested)
        self.tree.create_tag_requested.connect(self.create_tag_requested)
        self.tree.set_tag_color_requested.connect(self.set_tag_color_requested)
        self.tree.bulk_tag_drop_requested.connect(self.bulk_tag_drop_requested)
        self.tree.recent_activated.connect(self.recent_activated)
        self.tree.trash_activated.connect(self.trash_activated)
        self.tree.collection_activated.connect(self.collection_activated)
        self.tree.create_collection_requested.connect(self.create_collection_requested)
        self.tree.rename_collection_requested.connect(self.rename_collection_requested)
        self.tree.delete_collection_requested.connect(self.delete_collection_requested)
        self.tree.bulk_collection_drop_requested.connect(self.bulk_collection_drop_requested)
        self.tree.bulk_trash_drop_requested.connect(self.bulk_trash_drop_requested)
        self.tree.empty_trash_requested.connect(self.empty_trash_requested)
        self.tree.collections_header_activated.connect(self.collections_header_activated)
        layout.addWidget(self.tree, stretch=1)

    def refresh(self, tag_tree: list[dict], collections: list[dict] | None = None, trash_count: int = 0):
        self.tree.refresh(tag_tree, collections, trash_count)

    def select_next(self):
        self.tree.select_adjacent(1)

    def select_previous(self):
        self.tree.select_adjacent(-1)
