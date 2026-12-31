"""Read-side queries that shape data for templates."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, or_
from sqlmodel import Session, select

from quackaloger.core import projector
from quackaloger.core.naming import TemplateError
from quackaloger.core.verticals import get_vertical
from quackaloger.models import (
    Collection,
    EntryState,
    Event,
    Item,
    ItemFile,
    ItemStatus,
    Job,
    Library,
    LibraryEntry,
    Source,
    SyncState,
)

HIDDEN_FROM_REVIEW = [ItemStatus.WAITING, ItemStatus.MISSING, ItemStatus.NEW]

TABS = [
    ("review", "To review"),
    ("library", "In library"),
    ("problems", "Problems"),
    ("downloading", "Downloading"),
    ("ignored", "Ignored"),
]


def _tab_filter(tab: str):
    if tab == "review":
        return [LibraryEntry.state == EntryState.PENDING, Item.status.not_in(HIDDEN_FROM_REVIEW)]
    if tab == "library":
        return [LibraryEntry.state == EntryState.APPROVED]
    if tab == "problems":
        return [or_(LibraryEntry.sync_state == SyncState.ERROR, Item.status == ItemStatus.ERROR,
                    (Item.status == ItemStatus.MISSING) & (LibraryEntry.state != EntryState.IGNORED))]
    if tab == "downloading":
        return [Item.status.in_([ItemStatus.WAITING, ItemStatus.NEW])]
    if tab == "ignored":
        return [LibraryEntry.state == EntryState.IGNORED]
    return []


def tab_counts(session: Session, lib: Library) -> dict[str, int]:
    out = {}
    for key, _ in TABS:
        q = (select(func.count()).select_from(LibraryEntry).join(Item, Item.id == LibraryEntry.item_id)
             .where(LibraryEntry.library_id == lib.id, *_tab_filter(key)))
        out[key] = session.exec(q).one()
    return out


@dataclass
class Row:
    item: Item
    entry: LibraryEntry
    display: dict[str, str]
    meta: dict[str, Any]
    target: str = ""
    target_error: str = ""
    issues: list[str] = field(default_factory=list)
    group: Collection | None = None
    #: How many rows of this group are in the current tab (set on the first row of a group).
    group_size: int = 0
    media: list[ItemFile] = field(default_factory=list)


#: Tabs that show where an item came from ("Original") rather than where it goes.
ORIGINAL_TABS = ("review", "downloading", "ignored")


def library_rows(session: Session, lib: Library, tab: str, q: str = "", limit: int = 60,
                 offset: int = 0) -> tuple[list[Row], int]:
    vertical = get_vertical(lib.vertical)
    query = (select(LibraryEntry, Item).join(Item, Item.id == LibraryEntry.item_id)
             .where(LibraryEntry.library_id == lib.id, *_tab_filter(tab)))
    if q:
        like = f"%{q.lower()}%"
        query = query.where(or_(func.lower(Item.title).like(like), func.lower(Item.creator).like(like),
                                func.lower(Item.source_rel).like(like)))
    total = session.exec(select(func.count()).select_from(query.subquery())).one()
    grouped = getattr(vertical, "groups_items", False)
    if grouped:
        # Series together, issues in order.
        query = query.order_by(Item.sort_key, Item.id)
    elif tab == "review":
        # Confident matches first (quick bulk approve), then the ones that need work.
        query = query.order_by(Item.confidence.desc(), Item.creator, Item.title)
    elif tab == "library":
        query = query.order_by(Item.creator, Item.title)
    else:
        query = query.order_by(Item.updated_at.desc())
    rows = []
    page = session.exec(query.offset(offset).limit(limit)).all()
    groups: dict[int, Collection] = {}
    group_counts: dict[int, int] = {}
    if grouped:
        ids = {item.collection_id for _, item in page if item.collection_id}
        if ids:
            groups = {c.id: c for c in session.exec(select(Collection).where(Collection.id.in_(ids))).all()}
            group_counts = dict(session.exec(
                select(Item.collection_id, func.count()).select_from(LibraryEntry)
                .join(Item, Item.id == LibraryEntry.item_id)
                .where(LibraryEntry.library_id == lib.id, Item.collection_id.in_(ids), *_tab_filter(tab))
                .group_by(Item.collection_id)).all())
    media: dict[int, list[ItemFile]] = {}
    if tab in ORIGINAL_TABS and page:
        for f in session.exec(select(ItemFile).where(ItemFile.item_id.in_([i.id for _, i in page]),
                                                     ItemFile.role == "media").order_by(ItemFile.position)):
            media.setdefault(f.item_id, []).append(f)
    last_group = object()
    for entry, item in page:
        meta = vertical.effective(item)
        row = Row(item=item, entry=entry, display=vertical.display(meta), meta=meta,
                  media=media.get(item.id, []))
        if grouped:
            row.group = groups.get(item.collection_id)
            if item.collection_id != last_group:
                row.group_size = group_counts.get(item.collection_id, 1) if item.collection_id else 1
                last_group = item.collection_id
        if tab in ORIGINAL_TABS:
            pass  # the target folder isn't shown here; skip planning it
        elif grouped and item.status not in (ItemStatus.WAITING, ItemStatus.MISSING):
            # Shared series folders: show the file the item becomes.
            try:
                files = [f for f in projector.preview_placement(session, lib, item).files if f.src_rel]
                row.target = files[0].dest_rel if files else entry.target_rel
            except TemplateError as exc:
                row.target_error = str(exc)
        elif entry.target_rel:
            row.target = entry.target_rel
        elif item.status not in (ItemStatus.WAITING, ItemStatus.MISSING):
            try:
                row.target = projector.preview_placement(session, lib, item).folder_rel
            except TemplateError as exc:
                row.target_error = str(exc)
        row.issues = item_issues(item, meta)
        rows.append(row)
    return rows, total


def item_issues(item: Item, meta: dict[str, Any]) -> list[str]:
    issues = []
    if item.status == ItemStatus.UNMATCHED:
        issues.append("No match found")
    if item.status in (ItemStatus.ERROR, ItemStatus.NEW) and item.error:
        issues.append(item.error)
    hook = getattr(get_vertical(item.vertical), "item_issues", None)
    if hook:
        issues += hook(item, meta)
    if (item.detected or {}).get("incomplete"):
        issues.append("Download not finished")
    if item.status == ItemStatus.MISSING:
        issues.append("Source files are gone")
    return issues


def library_card(session: Session, lib: Library) -> dict[str, Any]:
    counts = tab_counts(session, lib)
    source = session.get(Source, lib.source_id)
    vertical = get_vertical(lib.vertical)
    return {"lib": lib, "counts": counts, "source": source, "preset": vertical.preset(lib.preset),
            "vertical": vertical}


def recent_events(session: Session, limit: int = 12, library_id: int | None = None,
                  item_id: int | None = None) -> list[Event]:
    q = select(Event).order_by(Event.ts.desc()).limit(limit)
    if library_id:
        q = q.where(or_(Event.library_id == library_id, Event.library_id.is_(None)))
    if item_id:
        q = q.where(Event.item_id == item_id)
    return list(session.exec(q).all())


def active_jobs(session: Session) -> list[Job]:
    return list(session.exec(select(Job).where(Job.status.in_(["queued", "running"])).order_by(Job.id)).all())


def last_finished_job(session: Session) -> int:
    """Id of the newest finished job. The page compares it between polls to know
    when work it may be showing has completed."""
    return session.exec(select(func.max(Job.id)).where(Job.status.in_(["done", "failed", "cancelled"]))).one() or 0


def item_files(session: Session, item: Item) -> list[ItemFile]:
    return list(session.exec(select(ItemFile).where(ItemFile.item_id == item.id).order_by(ItemFile.position)).all())
