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
Shared base class for RefVault's per-domain repositories (db_media,
db_tags, db_collections, db_trash, db_recent, db_maintenance).

Each repository is handed the owning RefVaultController -- not a raw
sqlite3.Connection -- and reads self.conn / self.paths through it via
properties, looked up fresh on every access rather than captured once
at construction, so that if the controller ever replaces its connection
every repository sees the new one immediately instead of continuing to
use a stale, already-closed one.
"""
from __future__ import annotations


class _Repo:
    def __init__(self, controller):
        self._db = controller

    @property
    def conn(self):
        return self._db.conn

    @property
    def paths(self):
        return self._db.paths
