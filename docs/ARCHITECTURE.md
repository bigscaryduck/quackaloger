# Architecture

Quackaloger 2 is a FastAPI app with server rendered pages (Jinja + HTMX, no JS build),
SQLite through SQLModel and Alembic, and a single background worker. It is split into a
media agnostic **core** and **verticals** that know about one kind of media.

```
quackaloger/
  config.py            QUACK_* settings
  models.py            all tables (media agnostic)
  db.py                engine, sessions, migrations (run on startup)
  migrations/          Alembic
  core/
    verticals.py       Vertical protocol + registry + shared dataclasses
    naming.py          folder pattern language and filename sanitizing
    linker.py          hard link / symlink / copy, preflight, safe removal
    projector.py       makes a library folder match the database
    pipeline.py        scan -> identify -> decide -> sync
    jobs.py            single worker job queue persisted in the Job table
    background.py      folder watchers + 1 minute scheduler tick
    prefs.py, events.py
  verticals/
    audiobooks/        scanner, tags, providers, scoring, OPF, presets
  web/
    app.py, ui.py, views.py, routes/, templates/, static/
```

## Data model

```
Source 1---* Item 1---* ItemFile
               |  1---* Candidate
               |
Library *---1 Source
Library 1---* LibraryEntry *---1 Item
Library 1---* LinkRecord   *---1 Item
Job, Event, Preference
```

- **Source**: a downloads folder. Watched and scanned once, no matter how many libraries
  use it.
- **Item**: one thing found in a source (a book). Identification is shared by every library:
  `detected` (from files), `matched` (from the catalog) and `overrides` (user edits) are
  JSON so each vertical owns its own fields. Effective metadata is
  `detected < matched < overrides`.
- **Library**: an output folder plus rules: preset, folder pattern, link mode, approval mode
  and threshold, and vertical specific `options` (JSON).
- **LibraryEntry**: the per library decision for an item: `pending`, `approved` or
  `ignored`, and its sync state. This is what lets one library auto add while another waits
  for approval.
- **LinkRecord**: every file Quackaloger created in a library. Sync is a diff against these
  records, so it never deletes or overwrites a file it did not create.

## Pipeline

1. `scan_source` asks the vertical to scan the folder, upserts Items by a stable key, marks
   unsettled or partial items `waiting` and vanished ones `missing`.
2. `identify_item` asks the vertical for candidates, stores them with scores and reasons,
   and applies the best one if it clears `min_match_score`.
3. `ensure_entries` creates entries per library. Auto libraries approve items above their
   threshold. Manual libraries leave them pending.
4. `sync_library` / `sync_entry` plans placement (vertical) and applies it (linker),
   writing generated files such as `metadata.opf`.

User actions (approve, ignore, pick a match, edit fields) call the same functions and
resync only the affected entries.

## Adding a vertical

1. Create `quackaloger/verticals/<name>/__init__.py` with a class implementing
   `core.verticals.Vertical`:
   - `presets()`: app presets (folder pattern and default options), for example Plex,
     Jellyfin.
   - `fields()`: editable fields shown on the item page.
   - `scan(root)`: walk a folder and return `ScannedItem`s with `detected` metadata.
   - `identify / search / lookup`: return `MatchCandidate`s with a score and reasons.
   - `effective`, `display`: merge metadata and give list strings.
   - `plan_placement(...)`: return the relative paths for media, extras and generated files.
2. `register()` it and import it in `quackaloger/verticals/__init__.py`.
3. No new tables are needed. Library forms, review queues, linking, jobs and history work
   unchanged. Add templates only for vertical specific bits, if any.

## Safety rules

- Sources are read only. Nothing in a downloads folder is renamed, moved, tagged or deleted.
- The preflight test links an existing file into a temporary folder inside the output and
  removes it, and reports EXDEV (separate filesystems) with the Unraid fix.
- Removal only touches paths recorded in LinkRecord and inside the library's output root.
- A file already in the output that Quackaloger did not create blocks that book and is
  shown as a problem instead of being overwritten.
