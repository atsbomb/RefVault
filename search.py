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
Parses the top search-bar text into filter arguments for
RefVaultController.get_media_grid().

Grammar (space separated tokens, simple left-to-right):
    anatomy:hands            -> AND tag
    anatomy:                 -> AND namespace (all tags under "anatomy")
    -style:3d                -> EXCLUDE tag
    material:gold OR material:steel
                              -> OR group (consecutive "A OR B OR C")
    fav: / favorite:          -> favorites_only = True
    untagged:                -> untagged_only = True (media with no tags)

Anything not matching a recognized pattern is currently ignored (future:
free-text filename search).
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ParsedQuery:
    tags: list[str] = field(default_factory=list)
    exclude_tags: list[str] = field(default_factory=list)
    or_tags: list[str] = field(default_factory=list)
    favorites_only: bool = False
    untagged_only: bool = False


def parse_search_query(text: str) -> ParsedQuery:
    result = ParsedQuery()
    if not text or not text.strip():
        return result

    raw_tokens = text.strip().split()

    # First pass: merge "A OR B" runs into an or-group, everything else
    # is treated as a plain AND/EXCLUDE token.
    tokens: list[str] = []
    i = 0
    n = len(raw_tokens)
    while i < n:
        tok = raw_tokens[i]
        if tok.upper() == "OR":
            # bare OR with nothing before it is meaningless; skip
            i += 1
            continue
        # look ahead for "OR" chains: tok OR tok2 OR tok3 ...
        or_group = [tok]
        j = i + 1
        while j + 1 < n and raw_tokens[j].upper() == "OR":
            or_group.append(raw_tokens[j + 1])
            j += 2
        if len(or_group) > 1:
            result.or_tags.extend(or_group)
            i = j
        else:
            tokens.append(tok)
            i += 1

    for tok in tokens:
        lower = tok.lower()
        if lower in ("fav:", "favorite:", "favorites:"):
            result.favorites_only = True
            continue
        if lower == "untagged:":
            result.untagged_only = True
            continue
        if tok.startswith("-") and len(tok) > 1:
            result.exclude_tags.append(tok[1:])
            continue
        result.tags.append(tok)

    return result
