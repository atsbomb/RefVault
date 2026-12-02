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
MainWindow mixin: vault switching -- the Switch Vault dropdown menu,
and opening/creating/switching to a
different .refpack (each as a brand-new MainWindow). Split out of
main.py to keep MainWindow itself from growing into a single
do-everything class.

_switch_vault() constructs a new instance of MainWindow itself, which
is why it imports MainWindow locally (inside the method) rather than
at module level -- main.py imports this module to build MainWindow, so
a module-level "from main import MainWindow" here would be a circular
import. By the time _switch_vault() actually runs (a user action, long
after everything has finished importing), main.py is fully loaded and
the local import resolves fine.
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QMessageBox

from mw_shared import (
    open_windows, load_recent_vaults, forget_recent_vault,
    prompt_for_existing_vault, prompt_for_new_vault,
    open_vault_with_lock_handling,
)


class _VaultSwitchMixin:
    """Vault-menu population and vault switching/creation. Mixed into
    MainWindow; every `self.*` reference below resolves against
    attributes MainWindow sets up (self.controller, self.vault_menu,
    etc)."""

    def _populate_vault_menu(self):
        """Rebuilds the dropdown from scratch (see _build_top_bar's
        docstring). Each vault is a single row via
        VaultMenu.add_vault_action -- see that class's docstring for
        how the trailing "…" both stays right-aligned and native-
        looking, and pops a small menu (show in file manager / remove
        from list) rather than switching vaults."""
        self.vault_menu.clear()
        current = self.controller.paths.root.resolve()

        self.vault_menu.add_vault_action(f"✓ {current.stem}", current, enabled=False)

        recent = [p for p in load_recent_vaults() if p.resolve() != current]
        if recent:
            for path in recent:
                action = self.vault_menu.add_vault_action(path.stem, path)
                action.triggered.connect(lambda checked=False, p=path: self._open_recent_vault(p))

        self.vault_menu.addSeparator()
        browse_action = self.vault_menu.addAction("Switch Vault…")
        browse_action.triggered.connect(self.open_vault_dialog)
        new_action = self.vault_menu.addAction("Create New Vault…")
        new_action.triggered.connect(self.new_vault_dialog)

    # ------------------------------------------------------- shortcuts


    # -------------------------------------------------------- ingest


    def open_vault_dialog(self):
        path = prompt_for_existing_vault(self)
        if path is not None:
            self._switch_vault(path)

    def new_vault_dialog(self):
        path = prompt_for_new_vault(self)
        if path is not None:
            self._switch_vault(path)

    def _on_remove_recent_vault(self, refpack_path: Path):
        """Drops `refpack_path` from the recent-vaults list without
        opening it -- see VaultMenu.remove_requested, wired up in
        _build_top_bar. The menu rebuilds fresh from
        load_recent_vaults() every time it's opened (see
        _populate_vault_menu's docstring), so there's nothing else to
        refresh here."""
        forget_recent_vault(Path(refpack_path))

    def _open_recent_vault(self, refpack_path: Path):
        """Entry point for clicking a "recent vault" item in the Switch
        Vault menu. load_recent_vaults() already drops entries whose
        folder is gone *at the time the menu is built*, but that's not
        watertight -- the vault can still vanish (deleted, moved, drive
        unmounted) in the moment between the menu opening and the click
        landing. RefVaultController would silently recreate an empty
        vault at a missing path rather than error (see _switch_vault's
        docstring), so a dead link would otherwise open as a blank
        "new" vault instead of telling the user what happened. Checked
        explicitly here so a dead link can be reported and scrubbed
        from the recent-vaults list the moment it's discovered, instead
        of lingering to fool the next click too."""
        refpack_path = Path(refpack_path)
        if not refpack_path.exists() or not (refpack_path / "library.db").exists():
            forget_recent_vault(refpack_path)
            QMessageBox.warning(
                self, "Vault Not Found",
                f"'{refpack_path.name}' no longer exists at:\n{refpack_path}\n\n"
                f"It's been removed from your recent vaults list.",
            )
            return
        self._switch_vault(refpack_path)

    def _switch_vault(self, refpack_path: Path):
        """Opens `refpack_path` as the active vault, in a brand-new
        MainWindow. RefVaultController's __init__ already creates the
        .refpack folder structure and an empty library.db (schema +
        migrations) for any path that doesn't exist yet, so the exact
        same path handles both "switch to an existing vault" and
        "create a brand-new one" -- open_vault_dialog and
        new_vault_dialog just differ in how they pick/validate the
        path before landing here.

        A fresh MainWindow (rather than resetting this one's many
        stateful widgets -- grid model, sidebar, search, thread pool --
        in place) keeps this robust: every dock, model,
        and signal connection is known-correct from a clean
        construction, so there's no risk of stale state leaking in
        from the old vault.
        """
        from main import MainWindow  # local import: see module docstring

        new_window = open_vault_with_lock_handling(MainWindow, self, refpack_path)
        if new_window is None:
            return
        new_window.setGeometry(self.geometry())
        new_window.setAcceptDrops(True)
        open_windows.append(new_window)
        new_window.show()
        self.close()


