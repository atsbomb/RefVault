# Disclaimer

This app is built for myself and myself only. It's free for anyone to use or
modify for their own need under the GNU General Public License v3
(see [LICENSE](LICENSE)). But I don't
intend to accept any pull request or bug report.

# RefVault

Local-first visual reference manager for artists, built with PySide6.
Windows 11 target, but pure Python/Qt so it also runs on Linux/macOS.

## Setup (Windows 11)

```
py -3.11 -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

This opens (creating if needed) `MyReferences.refpack\` next to `main.py`.
Pass a path to open/create a library elsewhere:

```
python main.py "D:\Art\MyRefs.refpack"
```

## Using it

- A toolbar along the top has an **Import Files…** / **Import Folder…**
  button (or just drag & drop images/GIFs/videos, or a folder, onto
  the window), plus a vault-switcher button showing the current
  vault's name — click it for a dropdown of recently-opened vaults to
  jump straight into, or **Browse for Existing…** / **Create New
  Vault…**.
- Type in the search bar: `anatomy:hands lighting:rim` (AND),
  `material:gold OR material:steel` (OR), `-style:3d` (exclude),
  `anatomy:` (the tag itself plus everything nested under it, e.g.
  `anatomy:hands` and `anatomy:hands:palm`), `fav:` (favorites only),
  `untagged:` (items with no tags at all).
- Tags nest at every `:`, not just the first — `anatomy:hands:palm` is
  a child of `anatomy:hands`, which is a child of `anatomy`.
- The left sidebar shows **All**, **Untagged**, **★ Favorites**, then
  the nested tag tree. Click a parent tag to see itself + everything
  nested below it; click a child to narrow down. Right-click a tag for
  **Rename** (rewrites it and every nested sub-tag path, merging into
  an existing tag if the new name collides) or **Delete** (also
  removes any nested sub-tags). An **"Include sub-tags"** checkbox
  above the tree toggles that parent-includes-children behavior on or
  off: turn it off to have a parent tag show only items tagged with
  that exact tag, ignoring anything nested underneath it. The
  `(count)` shown next to each tag updates to match whichever mode is
  active.
- **Drag selected thumbnails onto a tag in the sidebar** to bulk-assign
  that tag to all of them — an alternative to the batch-tag text field
  for quick one-tag assignment.
- Select thumbnails in the grid, then right-click for **Add Tags…**,
  **Remove Tag** (per-tag, or **Clear All Tags…**), or press **T** for
  the batch-tag dialog (space-separated tags, prefix with `-` to
  remove, e.g. `anatomy:hands -style:3d`) and **F** to toggle favorite
  on the selection. Both the batch-tag dialog and **Add Tags…** show a
  live suggestion list as you type, matching any existing tag that
  contains what you've typed so far (not just a prefix — typing
  `sword` matches `Human:Weapon:Sword`); arrow keys move through the
  list and Enter/Tab accepts the highlighted suggestion.
- Press **Space**, **Enter**, or double-click a thumbnail to open a
  floating high-res preview scaled to most of the screen — arrow keys
  move to the next/previous item without closing it, and **Shift+X**
  toggles a display-only mirror (in a multi-item preview: the cell under
  the mouse). **Esc**, **Enter** or **Alt+F4**
  closes the popup.
- A horizontal **thumbnail size slider** runs along the bottom of the
  window — drag it to zoom tiles in or out.

### Animated GIFs and video files

GIFs (`.gif`) and movie files (`.mp4 .mov .webm .mkv .avi .m4v`) can be
imported right alongside still images — same Import Files…/Import
Folder…/drag-and-drop paths, same tagging/search/favorites.

Because a GIF or movie's actual file can be much bigger than a still
image, RefVault is deliberately careful about when it actually gets
read:

- Just **selecting** an item (single click, arrow keys) never decodes
  the GIF/video itself — the grid only ever shows the small thumbnail
  generated once at import time.
- The GIF or video is only actually opened once you explicitly ask for
  it — **Space, Enter, or double-click** — which pops open the
  floating Quick Preview used for images, now playing the GIF's
  animation or the video (with sound) full-size.
- Video thumbnails use a real first frame if `ffmpeg`/`ffprobe` are
  installed and on your PATH; otherwise a generic placeholder icon is
  used — playback and everything else still works either way.
- Hovering the mouse over a GIF/video tile scrubs through it right in
  the grid — moving the mouse left-to-right across the tile flips
  through frames sampled at 0%, 10%, 20%… 90% of the animation/clip,
  as if you were dragging a scrubber along its timeline, without
  opening anything. These sampled frames are generated once at import
  time (alongside the regular thumbnail) and packed into one small
  sprite sheet, so hovering never re-opens or re-decodes the actual
  GIF/video file. Still images are unaffected. Video items only get
  this if `ffmpeg`/`ffprobe` were available at import time — same
  caveat as the thumbnail above.
- **Hover-scrub previews**: at import time, GIFs and videos also get a
  10-frame filmstrip sampled evenly across the animation/clip (0%,
  10%, 20%, ... 90% of the way through). Hovering the mouse over a
  tile in the grid scrubs across those frames based on the mouse's
  left-right position, like scrubbing a timeline, without opening the
  item. Move the mouse away (or off the tile) and it goes back to the
  regular static thumbnail. This only needs `ffmpeg`/`ffprobe` for
  videos — GIFs get it either way — and if it can't be generated
  (short/single-frame GIF, or no ffmpeg), the tile just behaves like a
  plain image on hover.

### Undo / redo

**Ctrl+Z** undoes, **Ctrl+Shift+Z** (or Ctrl+Y) redoes, up to the last 100
changes made in the current session: adding/removing tags (batch dialog,
context menu, drag-to-tag, Clear All Tags), star ratings, moving to / restoring
from Trash, duplicate clean-up, and deleting or renaming a tag. The items an
undo touched are highlighted. Each step restores an exact before/after snapshot,
so mixed selections undo precisely, and an undo that can't complete changes
nothing. Not undoable (they confirm first): permanent delete, Empty Trash,
importing. Merging two tags via Rename clears the history.

### Collections as mood boards

Open a single collection and a **Grid | Board** toggle appears in the top bar
(your choice is remembered). **Board** lays the collection's images out on a
free-form canvas, and the arrangement is saved with the collection.

| Action | How |
|---|---|
| Select | click, Ctrl+click, or drag a rectangle; Ctrl+A for all |
| Move | select first, then drag a *selected* item (all selected items move together); dragging an unselected item only selects it and never moves it; arrow keys nudge, Shift = x10 |
| Scale | drag a corner handle (anchored at the opposite corner); `+` / `-` |
| Rotate | drag the round handle above the frame (Shift = 15° steps); `[` / `]` |
| Group | **Ctrl+G** groups the selection (a group selects, moves, rotates and scales as one; groups can nest); **Ctrl+Shift+G** or right-click → Ungroup dissolves the outer group. Saved with the board, undoable |
| Mirror | **Shift+X** flips the selected images left-right (saved with the board, one undo step); also right-click → Flip Horizontally |
| Zoom / pan | mouse wheel, or **hold Z and drag with the left button right / left** to zoom in / out around the press point (moving the mouse without dragging does nothing); middle-drag pans; **F** fits the selection (or everything if nothing is selected), Home fits everything |
| Stacking order | right-click → Bring to Front / Send to Back |
| Reset | right-click → Reset Rotation / Reset Size |
| Tidy | right-click empty canvas → Auto-Arrange All Items (neat rows at natural size, one undo step) |
| Preview | double-click or Enter |
| Text label | **Add Text** button (placed at the view centre) or right-click empty canvas → Add Text Label Here…; double-click a label (or right-click → Edit Text…) to edit; move / scale / rotate it like an image |
| Remove from board | Delete (images: taken out of the collection, they stay in the library; text labels: deleted) |

Several selected items (images and labels) can be moved, scaled and rotated together. Text labels belong to the board only; creating, editing, deleting and moving them are all undoable, and Auto-Arrange leaves them where they are. Every layout
change is saved immediately and is undoable with Ctrl+Z. Re-adding an image you
removed puts it back where it was; new images are placed below the existing
ones. Each image shows its thumbnail instantly and sharpens in the background
as you zoom in (memory use stays bounded however big the board is). GIFs and
videos appear as still thumbnails for now. Layout lives in an additive table
(`board_items`, `board_texts`), so the vault format version is unchanged and older builds
simply ignore it.

### Find Duplicates

Exact copies are always caught at import (matched by file content). **Find
Duplicates…** in the toolbar also finds *visually similar* images: resized,
re-saved or recompressed copies of the same picture. Each group shows its
copies side by side with the highest-resolution one pre-selected as **Keep**;
**Move Duplicates on This Page to Trash** trashes the rest (one Ctrl+Z step).
By default the removed copies' tags, ratings and collections are merged onto the
kept image first. Pick a sensitivity (Strict / Normal / Loose); skip any group
you want to leave alone. Double-click a thumbnail to open the original.

After every import the app also checks the new images against the vault and
mentions in the status bar if any look like images you already have.

Limits, on purpose: crops, rotations and mirrored copies aren't matched, and
videos aren't compared. Fingerprints are computed from the cached thumbnails
(originals are never re-read); older items are fingerprinted once, the first
time you press the button.

### Keyboard shortcuts

| Key            | Action                                   |
|----------------|-------------------------------------------|
| Ctrl+O         | Open the vault-switcher dropdown          |
| Ctrl+Space     | Focus the search bar                      |
| T              | Batch-tag dialog for the active selection |
| Space          | Toggle floating high-res preview          |
| S              | Cycle star rating (0-3) on selection       |
| Delete/Backspace | Move selection to Trash (reversible)    |
| Escape         | Clear selection / close preview           |
| Ctrl+Z         | Undo last tag / rating / trash change     |
| Ctrl+Shift+Z or Ctrl+Y | Redo                              |

## Storage layout

Everything lives in one self-contained folder — copy/back up the whole
`.refpack` directory and you have the complete library:

```
MyReferences.refpack/
├── library.db      SQLite (WAL mode)
├── cache/{hash[:2]}/{hash}.webp         300px thumbnails
├── cache/{hash[:2]}/{hash}_scrub.webp   hover-scrub sprite (GIFs/videos only)
└── storage/{hash[:2]}/{hash}.ext  original files, deduplicated by SHA-256
```

## Packaging as a Windows .exe (optional)

```
pip install pyinstaller
pyinstaller --noconsole --onedir --name RefVault main.py
```

## Architecture notes

- `database.py` — schema + `RefVaultController` (all SQL lives here;
  only ever touched from the main/GUI thread).
- `ingest.py` — `IngestWorker` (QRunnable) hashes, copies, and
  thumbnails on a background thread pool; hands a plain dict back to
  the main thread via a Qt signal, which does the actual DB insert.
  This keeps the sqlite3 connection single-threaded. Classifies each
  file as image/gif/video (`media_kind()`); videos get a thumbnail via
  `ffmpeg`/`ffprobe` if installed, otherwise a placeholder icon. GIFs
  and videos also get a small hover-scrub sprite sheet (`SCRUB_FRAME_COUNT`
  frames sampled at 0%/10%/…/90% through the animation/clip, packed
  side by side into one WebP) generated once here at import time --
  `grid.py`'s delegate slices frames back out of it on hover, so
  scrubbing a tile never touches the real GIF/video file.
- `grid.py` — `MediaGridModel` (QAbstractListModel) + `ThumbnailDelegate`
  (QStyledItemDelegate) with a `QPixmapCache`-backed lazy thumbnail
  loader for smooth virtualized scrolling. The delegate's tile size is
  adjustable at runtime via the horizontal slider along the bottom of
  the main window, and the model supports dragging the current
  selection out under the `MEDIA_ID_MIME` mime type for drop-to-tag
  onto the sidebar. `MediaGridView` (the `QListView` subclass returned
  by `make_grid_view()`) tracks mouse position and tells the delegate
  which sampled scrub-sprite frame to paint for the GIF/video tile
  under the cursor.
- `search.py` — parses the search-bar text into AND/OR/EXCLUDE/namespace
  filter args, independent of the DB layer so it's unit-testable.
- `sidebar.py` / `preview.py` — secondary UI: `sidebar.py`'s tag tree
  (rename/delete + drop target for bulk tagging), and `preview.py`'s
  floating high-res `QuickPreview`, toggled with Space/Enter/double-
  click -- plays GIFs via `QMovie` and videos via
  `QMediaPlayer`/`QVideoSink`.
- `theme.py` — the app-wide light theme (Qt Style Sheet) applied once
  via `apply_theme(app)`: rounded "card" bars, pill-shaped buttons, a
  bold primary action, flat sliders. Also exposes the handful of
  colors (`TILE_BG`, `ACCENT`, `FAVORITE`) that `grid.py`'s
  QPainter-based thumbnail delegate can't get from a stylesheet and
  needs to match by hand.
- `undo.py` / `db_state.py` / `mainwindow_undo.py` — undo stack (pure Python),
  before/after state snapshots for tags/stars/collections/trash, and the mixin
  that records them and binds Ctrl+Z.
- `similar.py` / `db_similar.py` / `similar_dialog.py` / `mainwindow_similar.py`
  — 64-bit difference hash, pigeonhole-indexed grouping, the `media_phash`
  table (additive, no schema bump), the review dialog and worker threads.
- `board_view.py` / `board_layout.py` / `db_board.py` / `mainwindow_board.py` —
  the mood-board canvas (QGraphicsView; reports edits through signals, never
  touches the database), pure layout maths, the `board_items` table, and the
  mixin that swaps Grid/Board, persists edits and records undo steps.
- `main.py` — `MainWindow` wires everything together and owns the
  keyboard shortcut map.

## Known simplifications vs. the original spec

- Grid re-queries the DB rather than incrementally patching the model
  on import; fine at reference-library scale, but for very large
  libraries pagination (`limit`/`offset`, already in
  `get_media_grid`) can be wired to infinite scroll.
- Video thumbnails/dimensions rely on `ffmpeg`/`ffprobe` being
  installed and on PATH; without them, videos still import and play
  fine, just with a generic placeholder thumbnail and unknown
  dimensions.

# License

Copyright (C) 2026 Atsushi Kojima <atsbomb@gmail.com>

RefVault is free software: you can redistribute it and/or modify it under the
terms of the GNU General Public License as published by the Free Software
Foundation, either version 3 of the License, or (at your option) any later
version. It is distributed in the hope that it will be useful, but WITHOUT ANY
WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
PARTICULAR PURPOSE. See the [LICENSE](LICENSE) file for details.
