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
    cache.py           ProviderCache: cached API answers with a max age
    ratelimit.py       per provider request budgets (hourly cap + min interval)
    prefs.py, events.py
  verticals/
    audiobooks/        scanner, tags, providers, scoring, OPF, presets
    comics/            filename parser, archive reader (CBZ/CBR/CB7/PDF), ComicInfo,
                       ComicVine provider, series-first matching, series.json, presets
  web/
    app.py, ui.py, views.py, routes/, templates/, static/
```

## Data model

```
Source 1---* Collection 1---* Item 1---* ItemFile
                                 |  1---* Candidate
                                 |
Library *---1 Source
Library 1---* LibraryEntry *---1 Item
Library 1---* LinkRecord   *---1 Item
Job, Event, Preference, ProviderCache
```

- **Source**: a downloads folder. Watched and scanned once, no matter how many libraries
  use it.
- **Item**: one thing found in a source (a book). Identification is shared by every library:
  `detected` (from files), `matched` (from the catalog) and `overrides` (user edits) are
  JSON so each vertical owns its own fields. Effective metadata is
  `detected < matched < overrides`.
- **Collection**: a group of items that belong together, such as a comic series (later a
  TV show). Verticals that group items return a `CollectionSpec` from `collection_for`;
  the pipeline upserts it and removes empty ones. Items also carry a `sort_key` so grouped
  lists come out in reading order.
- **Library**: an output folder plus rules: preset, folder pattern, link mode, approval mode
  and threshold, and vertical specific `options` (JSON).
- **LibraryEntry**: the per library decision for an item: `pending`, `approved` or
  `ignored`, and its sync state. This is what lets one library auto add while another waits
  for approval.
- **LinkRecord**: every file Quackaloger created in a library. Sync is a diff against these
  records, so it never deletes or overwrites a file it did not create. Kinds are `link`
  (hard link, symlink or copy of a source file), `generated` (small files written from
  bytes, such as `metadata.opf`) and `built` (a new file made from a source by a builder,
  such as a CBZ with a fresh ComicInfo.xml; rebuilt when its `build_key` changes). A
  `shared` record is one file used by several items in the same folder (comics'
  `series.json`); when its owner leaves, the record passes to another item instead of
  the file being deleted.
- **ProviderCache**: cached catalog answers keyed by provider and query, so a series of 50
  issues costs one search, not 50.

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

## Stopping jobs

`jobs.runner.cancel(job_id)` drops a queued job and flags a running one, which ends at its next
checkpoint (`ctx.progress` or `ctx.check`) with status `cancelled`. Long loops, including a
vertical's `scan`, must reach a checkpoint often. `ctx.progress` writes through its own database
connection, so never call it with uncommitted changes; use `ctx.check` there. Removing a source
runs inside `runner.hold_source`, so no scan can write to it at the same time.

## Adding a vertical

1. Create `quackaloger/verticals/<name>/__init__.py` with a class implementing
   `core.verticals.Vertical`:
   - `presets()`: app presets (folder pattern and default options), for example Plex,
     Jellyfin.
   - `fields()`: editable fields shown on the item page.
   - `scan(root)`: walk a folder and return `ScannedItem`s with `detected` metadata.
   - `identify / search / lookup`: return `MatchCandidate`s with a score and reasons.
   - `effective`, `display`: merge metadata and give list strings.
   - `plan_placement(...)`: return the relative paths for media, extras, generated and
     built files. Set `exclusive_folder=False` when several items share one folder.
   - Optional hooks: `collection_for` (grouping), `groups_items`, `sort_key` via
     `display`, `item_issues`, `extract_cover`, `sample_metas` (pattern preview),
     `options_template` + `parse_options` + `validate_options` (library form section)
     and a `ui` dict of wording and search fields. Raise `RetryLater` from `identify`
     when a provider is busy; the item stays new and is retried on the next tick.
2. `register()` it and import it in `quackaloger/verticals/__init__.py`.
3. No new tables are needed. Library forms, review queues, linking, jobs and history work
   unchanged. Add templates only for vertical specific bits, if any.

## Safety rules

- Sources are read only. Nothing in a downloads folder is renamed, moved, tagged or deleted.
- The preflight test links an existing file into a temporary folder inside the output and
  removes it, and reports EXDEV (separate filesystems) with the Unraid fix.
- Removal only touches paths recorded in LinkRecord and inside the library's output root.
- A file already in the output that Quackaloger did not create blocks that item and is
  shown as a problem instead of being overwritten.
- Built files are written to a `.quack-build-*` temp file and renamed into place. The
  source is only read.
- If another app replaces a recorded hard link with its own copy (Book Orbit and some
  taggers rewrite CBZ files via temp file + rename), sync reports it as "Changed by
  another app" instead of touching it. The item page offers Relink, which removes that
  copy and links the download again.
