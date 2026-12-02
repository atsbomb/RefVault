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
Small helpers and constants shared between main.py (VaultMenu,
WelcomeWindow, and MainWindow's own __init__/closeEvent) and the
MainWindow mixin modules (mainwindow_ingest.py, mainwindow_tags.py,
mainwindow_collections.py, mainwindow_trash.py, mainwindow_vaults.py).

Everything here is deliberately free of any dependency on main.py or
the mixins, so it can be imported from any of them without creating an
import cycle -- main.py and each mixin module import *from* here, but
nothing here imports *them*.
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSettings, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog, QInputDialog, QMessageBox, QMainWindow, QWidget

from database import VaultLockedError, VaultLockAmbiguousError

# Delay (ms) before opening a modal dialog from a QShortcut handler. Opening
# QInputDialog synchronously inside the shortcut's activated() slot races
# the key event that triggered the shortcut still being processed by Qt --
# the dialog's QLineEdit can grab focus before that processing settles,
# which silently drops the very first character the user types afterward
# (e.g. typing "Character" produces "haracter"). Deferring with
# QTimer.singleShot(...) lets the shortcut's key event finish completely
# before the dialog is created, which avoids the race -- but a 0ms delay
# only pushes the dialog's creation to the very next event-loop pass, which
# isn't reliably late enough for the new QLineEdit's focus/IME state to
# fully settle before a fast typist's next keystroke lands; that keystroke
# was still getting eaten. A small real delay (imperceptible to a human,
# but well after the shortcut's own key event and the dialog's focus-in
# handling have both fully finished) fixes it reliably.
DIALOG_OPEN_DELAY_MS = 60

# How many pixels one Ctrl+wheel notch, or one +/- keypress, changes
# the thumbnail size by. Matches the granularity someone would reach
# by dragging the thumb-size slider a small amount. Shared between
# mainwindow_ui.py (binds the shortcuts) and main.py (the
# eventFilter/_adjust_thumb_size handlers they call).
THUMB_SIZE_STEP = 20

# Page size for the "normal" (tag/collection/favorites/untagged) grid
# view's infinite scroll -- see mainwindow_search.py's run_search()/
# _maybe_load_more_rows(). Deliberately smaller than the old flat
# 2000-row cap: that cap wasn't a page size, it was a silent
# truncation point (a vault with more than 2000 matches would just
# never show the rest, with nothing in the UI saying so). Pages now
# load on demand as the user scrolls, so there's no upper bound on how
# many items a search can surface.
GRID_PAGE_SIZE = 300

# Every top-level window that's currently open (a MainWindow, or the
# WelcomeWindow shown when there's no vault to reopen yet), keyed by
# nothing in particular -- just a plain list so Python doesn't
# garbage-collect a top-level window's wrapper object once the local
# variable that created it (main()'s `window`, or _switch_vault's /
# WelcomeWindow's `new_window`) goes out of scope. Qt itself doesn't
# pin an un-parented QWidget alive on the Python side, so without this a
# freshly-opened window could vanish (or crash) right after showing.
# Lives here (rather than in main.py or mainwindow_vaults.py) so both
# can append/remove from the exact same list object.
open_windows: list[QMainWindow] = []

# QSettings key + cap for the "recently opened vaults" list surfaced in the
# Switch Vault dialog below. Stored as plain strings (not Path) since
# QSettings serializes through QVariant, and a bare list of one item comes
# back as a plain str rather than a list on some platforms -- handled in
# load_recent_vaults().
RECENT_VAULTS_KEY = "recentVaults"
MAX_RECENT_VAULTS = 8


def parse_add_remove_tokens(text: str) -> tuple[list[str], list[str]]:
    """Splits "anatomy:hands -style:3d" into (["anatomy:hands"],
    ["style:3d"]) -- a leading "-" marks a tag for removal instead of
    addition, and gets stripped off; everything else is added as-is
    (not sliced -- a tag with no "-" prefix keeps its full name)."""
    add_tags, remove_tags = [], []
    for token in text.split():
        if token.startswith("-") and len(token) > 1:
            remove_tags.append(token[1:])
        else:
            add_tags.append(token)
    return add_tags, remove_tags


def load_recent_vaults() -> list[Path]:
    """Recently-opened vault paths, most-recent first, silently dropping
    any that no longer exist on disk (moved/deleted/renamed since last
    run) so the Switch Vault dialog never offers a dead entry."""
    settings = QSettings()
    raw = settings.value(RECENT_VAULTS_KEY, [])
    if isinstance(raw, str):
        raw = [raw]
    return [p for p in (Path(r) for r in raw) if p.exists()]


def remember_recent_vault(refpack_path: Path):
    """Moves `refpack_path` to the front of the persisted recent-vaults
    list (deduping and trimming to MAX_RECENT_VAULTS), so it shows up in
    the Switch Vault dialog on this run and future ones. Called once a
    vault has actually been opened successfully."""
    refpack_path = Path(refpack_path).resolve()
    remaining = [p for p in load_recent_vaults() if p.resolve() != refpack_path]
    updated = [refpack_path] + remaining
    QSettings().setValue(RECENT_VAULTS_KEY, [str(p) for p in updated[:MAX_RECENT_VAULTS]])


def forget_recent_vault(refpack_path: Path):
    """Permanently drops `refpack_path` from the persisted recent-vaults
    list. Used when a previously-remembered vault turns out to be dead
    (its folder/db was deleted or moved since it was last opened) so the
    stale entry doesn't keep coming back in the Switch Vault menu."""
    refpack_path = Path(refpack_path).resolve()
    remaining = [p for p in load_recent_vaults() if p.resolve() != refpack_path]
    QSettings().setValue(RECENT_VAULTS_KEY, [str(p) for p in remaining])


def reveal_in_file_manager(path: Path):
    """Opens `path` (a vault's root folder) in the OS's default file
    manager -- Explorer, Finder, or whatever the Linux desktop provides
    -- via QDesktopServices rather than shelling out to a platform-
    specific command. Shared by the vault-switcher menu and
    WelcomeWindow's recent-vaults list, which both need a way to get to
    a vault's location on disk without that becoming its own toolbar
    button or dialog."""
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


def open_vault_with_lock_handling(constructor, parent: QWidget | None, refpack_path: Path):
    """Shared entry point for every place a vault gets opened (startup,
    Switch Vault, Create New Vault, a recent-vaults click, WelcomeWindow)
    -- `constructor` is MainWindow itself, passed in rather than imported
    here to dodge the same circular-import issue documented in
    mainwindow_vaults.py's module docstring.

    Handles the two lock outcomes RefVaultController can raise:
    - VaultLockedError (another live process on *this* machine): a hard
      stop -- reported and refused, never offered a way past it.
    - VaultLockAmbiguousError (lock file names another machine, or is
      unreadable): liveness can't be verified from here, so the user is
      asked to decide, and a confirmed "open anyway" retries with
      force_unlock=True, which takes over the lock unconditionally.

    Returns the new window, or None if the vault wasn't opened (locked,
    declined, or some other construction error -- already reported to
    the user via QMessageBox in every case).
    """
    try:
        window = constructor(refpack_path)
    except VaultLockedError as e:
        QMessageBox.warning(parent, "Vault In Use", str(e))
        return None
    except VaultLockAmbiguousError as e:
        proceed = QMessageBox.question(
            parent, "Vault Lock Unverified",
            f"{e}\n\nOpen it anyway? Only do this if you're sure no other "
            f"machine has it open right now -- proceeding while another "
            f"writer is active can corrupt the vault.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if proceed != QMessageBox.Yes:
            return None
        try:
            window = constructor(refpack_path, force_unlock=True)
        except Exception as e2:
            QMessageBox.critical(parent, "Error", f"Could not open vault:\n{e2}")
            return None
    except Exception as e:
        QMessageBox.critical(parent, "Error", f"Could not open vault:\n{e}")
        return None
    _report_auto_recovery_if_any(window, parent)
    return window


def _report_auto_recovery_if_any(window: QMainWindow, parent: QWidget | None):
    """Called right after a vault opens successfully -- if
    RefVaultController.__init__ had to silently restore from a backup
    because the live database wouldn't open (see database.py's
    _attempt_auto_recovery), this is where that finally gets
    mentioned to the user. Deliberately placed *after* the open
    succeeds rather than as part of the error handling above: from the
    user's point of view nothing failed, the vault is open and usable,
    but they still need to know its content just changed out from
    under them and why."""
    info = getattr(window.controller, "auto_recovery_info", None)
    if not info:
        return
    skipped = info.get("skipped_backups", 0)
    which = (
        "the most recent backup"
        if not skipped else
        f"the most recent healthy backup ({skipped} newer "
        f"backup{'s were' if skipped != 1 else ' was'} damaged and skipped)"
    )
    QMessageBox.warning(
        parent, "Vault Automatically Repaired",
        f"This vault's database couldn't be opened normally:\n\n"
        f"{info['original_error']}\n\n"
        f"It has been automatically restored from {which}, made "
        f"{info['restored_at']:%Y-%m-%d %H:%M}. Anything "
        f"changed after that backup was made may be missing.\n\n"
        f"The database file from just before this repair was kept "
        f"(as a \"prerestore\" snapshot in the vault's backups folder) "
        f"rather than discarded, in case it's needed.",
    )


def prompt_for_existing_vault(parent: QWidget) -> Path | None:
    """Shared by MainWindow's vault switcher and WelcomeWindow: asks the
    user to browse to an existing .refpack folder. Returns None if they
    cancel."""
    folder = QFileDialog.getExistingDirectory(parent, "Open Vault", str(Path.home()))
    return Path(folder) if folder else None


def prompt_for_new_vault(parent: QWidget) -> Path | None:
    """Shared by MainWindow's vault switcher and WelcomeWindow: asks the
    user for a location and name for a brand-new .refpack. Returns None
    if they cancel, or if the resulting path already exists (reported
    to the user rather than silently overwritten)."""
    folder = QFileDialog.getExistingDirectory(
        parent, "Choose Location for New Vault", str(Path.home())
    )
    if not folder:
        return None
    name, ok = QInputDialog.getText(parent, "New Vault", "Vault name:")
    if not ok:
        return None
    name = name.strip()
    if not name:
        return None
    if not name.endswith(".refpack"):
        name = f"{name}.refpack"
    new_path = Path(folder) / name
    if new_path.exists():
        QMessageBox.warning(parent, "New Vault", f"'{new_path}' already exists.")
        return None
    return new_path
