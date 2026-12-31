"""Database tables.

The schema is deliberately media-agnostic. Anything specific to one kind of media
(audiobooks today; movies, TV, ebooks later) lives in JSON columns whose shape is
owned by that *vertical* (see :mod:`quackaloger.core.verticals`).

    Source ──< Item ──< ItemFile         (Item >── Collection, optional)
      │          ├──< Candidate
      │          └──< LibraryEntry >── Library ──< LinkRecord
      └──────────────────────────────────┘

* **Source**: a folder we read from (e.g. ``/data/downloads/audiobooks``). Never written to.
* **Item**: one logical title found in a source (one audiobook). Identification and the
  user's fixes live here, so they are shared by every library built from that source.
* **Library**: one output tree (e.g. ``/data/media/audiobooks_abs``) with its own preset,
  naming pattern, link mode and approval rules.
* **LibraryEntry**: the per-library state of an item (pending approval, approved, ignored)
  and where it was placed.
* **LinkRecord**: every file Quackaloger created inside a library, so it can update or
  remove exactly what it made and nothing else.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, Column, Text, UniqueConstraint
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# Enums (stored as plain strings)
# ---------------------------------------------------------------------------

class ItemStatus(StrEnum):
    WAITING = "waiting"          # files still changing (download in progress)
    NEW = "new"                  # scanned, not identified yet
    MATCHED = "matched"          # provider match found automatically
    UNMATCHED = "unmatched"      # no provider match; local tags only
    CONFIRMED = "confirmed"      # the user confirmed or edited the match
    MISSING = "missing"          # source files are gone
    ERROR = "error"


class EntryState(StrEnum):
    PENDING = "pending"          # waiting for the user's approval
    APPROVED = "approved"        # should be in the library
    IGNORED = "ignored"          # user said: never put this in this library


class SyncState(StrEnum):
    NOT_SYNCED = "not_synced"
    SYNCED = "synced"
    ERROR = "error"


class LinkMode(StrEnum):
    HARDLINK = "hardlink"
    SYMLINK = "symlink"
    COPY = "copy"


class ApprovalMode(StrEnum):
    MANUAL = "manual"            # every item waits in the pending queue
    AUTO = "auto"                # auto-approve at or above the library's threshold


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"      # stopped by the user


# ---------------------------------------------------------------------------
# Tables
# ---------------------------------------------------------------------------

class Source(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    name: str
    path: str = Field(index=True)
    vertical: str = Field(default="audiobooks", index=True)
    enabled: bool = True
    watch: bool = True
    #: Minutes between full rescans (0 disables the schedule; the watcher still runs).
    scan_interval_minutes: int = 60
    last_scan_at: datetime | None = None
    created_at: datetime = Field(default_factory=utcnow)
    #: Manual layout fixes, by folder relative to the source:
    #: ``"split"`` (every file is its own item) or ``"merge"`` (the folder is one item).
    layout: dict[str, str] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False, server_default="{}"))


class Library(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    name: str
    source_id: int = Field(foreign_key="source.id", index=True)
    vertical: str = Field(default="audiobooks")
    #: Preset id owned by the vertical, e.g. ``audiobookshelf`` or ``bookorbit``.
    preset: str = "audiobookshelf"
    output_path: str
    link_mode: str = LinkMode.HARDLINK
    approval_mode: str = ApprovalMode.AUTO
    #: 0..1. Used when approval_mode is AUTO.
    auto_threshold: float = 0.85
    #: Preset options: folder pattern, sidecars, cover, on-source-removed, ...
    options: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    enabled: bool = True
    preflight_ok: bool | None = None
    preflight_message: str = ""
    last_sync_at: datetime | None = None
    created_at: datetime = Field(default_factory=utcnow)


class Collection(SQLModel, table=True):
    """A group of items that belong together: a comic series, later a TV show or a book series.

    Optional: verticals that don't group items (audiobooks today) never create one.
    ``key`` is stable for the group, for example ``comicvine:4050-91273`` once matched or
    ``guess:batman|2016`` before that.
    """

    __table_args__ = (UniqueConstraint("source_id", "key", name="uq_collection_source_key"),)

    id: int | None = Field(default=None, primary_key=True)
    source_id: int = Field(foreign_key="source.id", index=True)
    vertical: str = Field(default="", index=True)
    key: str = Field(index=True)
    title: str = Field(default="", index=True)
    #: Group level metadata (series name, start year, publisher ...). Vertical-defined shape.
    data: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class Item(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("source_id", "key", name="uq_item_source_key"),)

    id: int | None = Field(default=None, primary_key=True)
    source_id: int = Field(foreign_key="source.id", index=True)
    vertical: str = Field(default="audiobooks", index=True)
    #: Stable identity inside the source (survives rescans).
    key: str = Field(index=True)
    #: Folder (or file) relative to the source root that this item came from.
    source_rel: str
    status: str = Field(default=ItemStatus.NEW, index=True)
    #: 0..1, confidence of the current match. 1.0 once the user confirms.
    confidence: float = 0.0
    #: Cheap change detector: sorted (path, size, mtime) of the item's files.
    fingerprint: str = ""
    #: Hints read from the files (tags, folder names). Vertical-defined shape.
    detected: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    #: Metadata from the chosen provider match. Vertical-defined shape.
    matched: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    #: Fields the user edited by hand. Always win over ``matched`` and ``detected``.
    overrides: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    match_provider: str = ""
    match_id: str = ""
    #: Optional group (series) this item belongs to.
    collection_id: int | None = Field(default=None, index=True)
    #: Denormalized for listing/search: effective title / creator / sort key.
    title: str = Field(default="", index=True)
    creator: str = Field(default="", index=True)
    #: Natural sort key from the vertical (series, then issue number ...).
    sort_key: str = Field(default="", index=True)
    cover_url: str = ""
    error: str = ""
    first_seen_at: datetime = Field(default_factory=utcnow)
    last_seen_at: datetime = Field(default_factory=utcnow)
    identified_at: datetime | None = None
    updated_at: datetime = Field(default_factory=utcnow)


class ItemFile(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    item_id: int = Field(foreign_key="item.id", index=True)
    #: Path relative to the source root.
    rel_path: str
    #: ``media``, ``cover``, ``sidecar`` or ``extra``.
    role: str = "media"
    #: Disc / part sub-folder name to keep in the output (``CD 1``), if any.
    group: str = ""
    size: int = 0
    mtime: float = 0.0
    duration_s: float = 0.0
    position: int = 0


class Candidate(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    item_id: int = Field(foreign_key="item.id", index=True)
    provider: str
    external_id: str
    score: float = 0.0
    data: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    created_at: datetime = Field(default_factory=utcnow)


class LibraryEntry(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("library_id", "item_id", name="uq_entry_library_item"),)

    id: int | None = Field(default=None, primary_key=True)
    library_id: int = Field(foreign_key="library.id", index=True)
    item_id: int = Field(foreign_key="item.id", index=True)
    state: str = Field(default=EntryState.PENDING, index=True)
    #: ``auto`` or ``user``.
    decided_by: str = ""
    decided_at: datetime | None = None
    sync_state: str = Field(default=SyncState.NOT_SYNCED, index=True)
    #: Folder inside the library this item was placed in (relative to output_path).
    target_rel: str = ""
    sync_error: str = ""
    synced_at: datetime | None = None


class LinkRecord(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    library_id: int = Field(foreign_key="library.id", index=True)
    item_id: int = Field(foreign_key="item.id", index=True)
    #: Path relative to the library output root.
    dest_rel: str
    #: Path relative to the source root (empty for generated files like metadata.opf).
    src_rel: str = ""
    #: ``hardlink`` / ``symlink`` / ``copy`` / ``generated`` / ``built`` (a new file made from
    #: the source, for example a comic with metadata embedded).
    kind: str = LinkMode.HARDLINK
    #: Hash of generated or built content, so unchanged files are not rewritten.
    content_hash: str = ""
    #: Shared by every item in the folder (series.json). ``item_id`` is the current owner;
    #: ownership moves to another item instead of deleting the file while the folder is used.
    shared: bool = False
    created_at: datetime = Field(default_factory=utcnow)


class Job(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    kind: str
    title: str
    status: str = Field(default=JobStatus.QUEUED, index=True)
    progress: int = 0
    total: int = 0
    message: str = ""
    log: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    source_id: int | None = None
    library_id: int | None = None
    created_at: datetime = Field(default_factory=utcnow)
    started_at: datetime | None = None
    finished_at: datetime | None = None


class Event(SQLModel, table=True):
    """Human-readable activity feed ("Linked 'Dune' into Audiobookshelf")."""

    id: int | None = Field(default=None, primary_key=True)
    ts: datetime = Field(default_factory=utcnow, index=True)
    level: str = "info"
    message: str
    item_id: int | None = None
    library_id: int | None = None
    source_id: int | None = None


class Preference(SQLModel, table=True):
    key: str = Field(primary_key=True)
    value: Any = Field(default=None, sa_column=Column(JSON))


class ProviderCache(SQLModel, table=True):
    """Cached metadata provider responses, so repeat lookups cost no API requests."""

    __table_args__ = (UniqueConstraint("provider", "key", name="uq_cache_provider_key"),)

    id: int | None = Field(default=None, primary_key=True)
    provider: str = Field(index=True)
    key: str
    value: Any = Field(default=None, sa_column=Column(JSON))
    fetched_at: datetime = Field(default_factory=utcnow, index=True)
