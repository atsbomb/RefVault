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
MainWindow mixin: Collections as mood boards.

When exactly one Collection is open, a Grid | Board toggle appears in the
top bar. Board shows that collection's images on a free-form canvas
(board_view.py); where each image sits (position, scale, rotation,
stacking) is saved per collection in the vault (db_board.py), so the
layout comes back every time. Layout edits are undoable (Ctrl+Z) like
tag/star/trash edits.

The board is just another presentation of the collection: membership is
still managed with the normal Add to / Remove from Collection actions, and
Delete on the board means "remove from this collection" (not Trash).

A board can also carry free text labels (add via the Add Text button or the
canvas right-click menu; double-click a label to edit it). Labels belong to
the board only -- the rest of the app never sees them -- and creating,
editing, deleting and moving them are all undoable.
"""
from __future__ import annotations

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QInputDialog, QMenu

BOARD_PREF_KEY = "collection_board_mode"


class _BoardMixin:

    def _init_board_state(self):
        self._board_cid: int | None = None
        self._board_pref = QSettings().value(BOARD_PREF_KEY, True, type=bool)

    # ------------------------------------------------------------ state

    def _board_visible(self) -> bool:
        stack = getattr(self, "view_stack", None)
        return stack is not None and stack.currentWidget() is self.board_view

    def _single_collection_id(self) -> int | None:
        if self.view_mode == "normal" and len(self.active_collection_ids) == 1:
            return self.active_collection_ids[0]
        return None

    def _row_for_id(self, media_id: str) -> dict | None:
        """Row for an item, from the grid model if loaded there, else the
        database (a board shows the whole collection, the grid only a page)."""
        row = self.model.row_for_id(media_id)
        if row is not None:
            return row
        rows = self.controller.get_media_rows([media_id])
        return rows[0] if rows else None

    def _sync_board_after_search(self):
        """Called at the end of every run_search(): shows the grid or the
        board for whatever view is now active, keeping the board current."""
        cid = self._single_collection_id()
        self.view_toggle_box.setVisible(cid is not None)
        if cid is not None:
            self.view_board_button.setChecked(self._board_pref)
            self.view_grid_button.setChecked(not self._board_pref)
        self.board_tools_box.setVisible(cid is not None and self._board_pref)

        if cid is not None and self._board_pref:
            rows = self.controller.board.get_collection_media(cid)
            layout = self.controller.board.get_layout(cid)
            texts = self.controller.board.get_texts(cid)
            if self._board_cid != cid:
                self._board_cid = cid          # set first: load() reports auto-placements
                self.board_view.load(rows, layout, texts)
                self.board_view.set_groups(self.controller.board.get_groups(cid))
            else:
                self.board_view.sync(rows, layout, texts)
            self.view_stack.setCurrentWidget(self.board_view)
            n_text = f", {len(texts)} label(s)" if texts else ""
            self.status_bar.showMessage(f"{len(rows)} item(s){n_text} on this board")
        else:
            if self._board_cid is not None:
                self._board_cid = None
                self.board_view.load([], {})   # free the images
            self.view_stack.setCurrentWidget(self.grid_view)

    def _set_board_pref(self, on: bool):
        if on == self._board_pref:
            return
        self._board_pref = on
        QSettings().setValue(BOARD_PREF_KEY, on)
        self.run_search()
        self._on_selection_changed()

    # ------------------------------------------------------ board signals

    def _on_board_layout_auto(self, layout: dict):
        """Items that had no saved position were just placed: remember it
        (not an undo step)."""
        if self._board_cid is not None:
            self.controller.board.save_items(self._board_cid, layout)

    def _on_board_layout_edited(self, label: str, before: dict, after: dict):
        cid = self._board_cid
        if cid is None:
            return
        self.controller.board.save_items(cid, after)
        self._push_undo(
            label,
            lambda: self._restore_board_layout(cid, before),
            lambda: self._restore_board_layout(cid, after),
            ids=list(after),
        )

    def _restore_board_layout(self, cid: int, layout: dict):
        self.controller.board.save_items(cid, layout)
        if self._board_cid == cid and self._board_visible():
            self.board_view.apply_layout(layout)

    def _on_board_groups_edited(self, label: str, before: dict, after: dict):
        cid = self._board_cid
        if cid is None:
            return
        self.controller.board.save_groups(cid, after)
        bv = self.board_view
        self._push_undo(
            label,
            lambda: self._restore_board_groups(cid, before),
            lambda: self._restore_board_groups(cid, after),
            ids=bv.selected_ids() + bv.selected_text_keys(),
        )

    def _restore_board_groups(self, cid: int, state: dict):
        self.controller.board.save_groups(cid, state)
        if self._board_cid == cid and self._board_visible():
            self.board_view.set_groups(state)

    def _on_board_item_activated(self, media_id: str):
        self.board_view.select_ids([media_id])
        self._show_quick_preview_for_current_selection()

    def _board_remove_selected(self):
        """Delete key on a board: take the selection off this board (out
        of the collection). The images stay in the library, and re-adding
        one later puts it back where it was."""
        ids = self.board_view.selected_ids()
        texts = self.board_view.selected_text_keys()
        cid = self._board_cid
        if cid is None or not (ids or texts):
            return
        stack_before = len(self.undo_stack._undo)
        if texts:
            self._board_delete_texts(texts)
        if ids:
            self._context_remove_from_collection(ids, cid)
        added = len(self.undo_stack._undo) - stack_before
        if added > 1:      # one Delete press = one undo step
            self.undo_stack.merge_last(added, "Remove from board")

    # ------------------------------------------------------ text labels

    @staticmethod
    def _text_id(key: str) -> int:
        return int(key.split(":", 1)[1])

    def _ask_text(self, title: str, initial: str = "") -> str | None:
        text, ok = QInputDialog.getMultiLineText(self, title, "Label text:", initial)
        text = text.strip()
        return text if ok and text else None

    def _board_add_text(self, scene_pos=None):
        cid = self._board_cid
        if cid is None:
            return
        text = self._ask_text("Add Text Label")
        if text is None:
            return
        ctl, bv = self.controller, self.board_view
        pos = scene_pos if scene_pos is not None else bv.view_center_scene()
        tid = ctl.board.add_text(cid, text, pos.x(), pos.y(),
                                 scale=bv.suggest_text_scale(), z=bv.top_z() + 1)
        row = ctl.board.get_texts_by_ids([tid])[0]
        self._push_undo(
            "Add text label",
            lambda: ctl.board.delete_texts([tid]),
            lambda: ctl.board.add_text(
                cid, row["text"], row["x"], row["y"], row["scale"], row["rotation"],
                row["z"], text_id=tid),
            ids=[f"text:{tid}"],
        )
        self.run_search()
        bv.select_ids([f"text:{tid}"])

    def _board_edit_text(self, key: str):
        ctl = self.controller
        tid = self._text_id(key)
        rows = ctl.board.get_texts_by_ids([tid])
        if not rows:
            return
        old = rows[0]["text"]
        new = self._ask_text("Edit Text Label", old)
        if new is None or new == old:
            return
        ctl.board.update_text(tid, new)
        self._push_undo(
            "Edit text label",
            lambda: ctl.board.update_text(tid, old),
            lambda: ctl.board.update_text(tid, new),
            ids=[key],
        )
        self.run_search()
        self.board_view.select_ids([key])

    def _board_delete_texts(self, keys: list[str]):
        ctl = self.controller
        tids = [self._text_id(k) for k in keys]
        rows = ctl.board.get_texts_by_ids(tids)
        if not rows:
            return
        ctl.board.delete_texts(tids)

        def restore():
            for r in rows:
                ctl.board.add_text(r["collection_id"], r["text"], r["x"], r["y"],
                                   r["scale"], r["rotation"], r["z"], text_id=r["id"])

        self._push_undo(
            f"Delete {len(rows)} text label(s)", restore,
            lambda: ctl.board.delete_texts(tids), ids=[f"text:{r['id']}" for r in rows],
        )
        self.run_search()

    def _open_board_context_menu(self, ids: list[str], text_keys: list[str],
                                 global_pos, scene_pos):
        cid = self._board_cid
        if cid is None:
            return
        bv = self.board_view
        keys = ids + text_keys
        menu = QMenu(self)
        if keys:
            if len(text_keys) == 1:
                menu.addAction("Edit Text…", lambda: self._board_edit_text(text_keys[0]))
            if ids:
                menu.addAction("Preview", lambda: self._show_quick_preview_for_current_selection())
            menu.addSeparator()
            if bv.can_group():
                menu.addAction("Group\tCtrl+G", bv.group_selected)
            if bv.can_ungroup():
                menu.addAction("Ungroup\tCtrl+Shift+G", bv.ungroup_selected)
            menu.addAction("Bring to Front", lambda: bv.bring_to_front(keys))
            menu.addAction("Send to Back", lambda: bv.send_to_back(keys))
            if ids:
                menu.addAction("Flip Horizontally\tShift+X", lambda: bv.flip_items(ids))
            menu.addAction("Reset Rotation", lambda: bv.reset_rotation(keys))
            menu.addAction("Reset Size", lambda: bv.reset_scale(keys))
            if ids:
                menu.addSeparator()
                menu.addAction(f"Add Tags to {len(ids)} Item(s)…",
                               lambda: self._context_add_tags_dialog(ids))
                menu.addSeparator()
                menu.addAction("Remove from This Collection",
                               lambda: self._context_remove_from_collection(ids, cid))
                menu.addAction(f"Move {len(ids)} Item(s) to Trash", lambda: self._trash_ids(ids))
            if text_keys:
                menu.addSeparator()
                menu.addAction(f"Delete {len(text_keys)} Text Label(s)",
                               lambda: self._board_delete_texts(text_keys))
        else:
            menu.addAction("Add Text Label Here…", lambda: self._board_add_text(scene_pos))
            menu.addSeparator()
            menu.addAction("Fit All in View", bv.fit_all)
            menu.addAction("Auto-Arrange All Items", bv.auto_arrange)
        menu.exec(global_pos)
