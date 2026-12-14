"""Make a library folder match the database.

For each (library, item) the projector computes the files that *should* exist
(via the vertical's ``plan_placement``), compares them with the LinkRecords of
what it created before, and then:

* creates missing links / sidecars,
* removes files it created that are no longer wanted (renamed book, ignored item),
* never touches files it did not create, and never touches the source.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from pathlib import Path

from sqlmodel import Session, select

from quackaloger.core import events, linker
from quackaloger.core.naming import TemplateError
from quackaloger.core.verticals import Placement, get_vertical
from quackaloger.models import (
    EntryState,
    Item,
    ItemFile,
    ItemStatus,
    Library,
    LibraryEntry,
    LinkMode,
    LinkRecord,
    Source,
    SyncState,
    utcnow,
)

log = logging.getLogger(__name__)


@dataclass
class SyncResult:
    created: int = 0
    removed: int = 0
    unchanged: int = 0
    errors: list[str] = field(default_factory=list)


def preview_placement(session: Session, library: Library, item: Item) -> Placement:
    vertical = get_vertical(library.vertical)
    files = session.exec(select(ItemFile).where(ItemFile.item_id == item.id)).all()
    meta = vertical.effective(item)
    return vertical.plan_placement(item, files, meta, library.options or {}, library.preset)


def _dedupe_folder(session: Session, library: Library, item: Item, placement: Placement) -> Placement:
    """If another item already owns this folder in the library, add a suffix."""
    taken = {
        e.target_rel
        for e in session.exec(
            select(LibraryEntry).where(LibraryEntry.library_id == library.id, LibraryEntry.item_id != item.id,
                                       LibraryEntry.target_rel != "")
        ).all()
    }
    folder = placement.folder_rel
    if folder not in taken:
        return placement
    n = 2
    while f"{folder} ({n})" in taken:
        n += 1
    new_folder = f"{folder} ({n})"
    for f in placement.files:
        if f.dest_rel == folder or f.dest_rel.startswith(folder + "/"):
            f.dest_rel = new_folder + f.dest_rel[len(folder):]
    placement.folder_rel = new_folder
    return placement


def _hash(content: bytes) -> str:
    return hashlib.sha1(content).hexdigest()


def sync_entry(session: Session, library: Library, entry: LibraryEntry, item: Item,
               source: Source | None = None) -> SyncResult:
    """Bring one item's files in one library in line with its state."""
    res = SyncResult()
    source = source or session.get(Source, library.source_id)
    out_root = Path(library.output_path)
    src_root = Path(source.path)
    records = {r.dest_rel: r for r in session.exec(
        select(LinkRecord).where(LinkRecord.library_id == library.id, LinkRecord.item_id == item.id)).all()}

    want_present = entry.state == EntryState.APPROVED and library.enabled
    if item.status == ItemStatus.MISSING:
        keep = (library.options or {}).get("on_source_removed", "keep") == "keep" and library.link_mode != LinkMode.SYMLINK
        if keep and records:
            # Hard links / copies survive the download being deleted: leave them alone.
            entry.sync_state = SyncState.SYNCED
            session.add(entry)
            return res
        want_present = False

    if not want_present:
        for rel, rec in records.items():
            if linker.remove_ours(out_root / rel, out_root):
                res.removed += 1
            session.delete(rec)
        if res.removed:
            events.record(session, f"Removed “{item.title}” from {library.name}",
                          item_id=item.id, library_id=library.id)
        entry.target_rel = ""
        entry.sync_state = SyncState.NOT_SYNCED
        entry.sync_error = ""
        session.add(entry)
        return res

    try:
        placement = _dedupe_folder(session, library, item, preview_placement(session, library, item))
    except TemplateError as exc:
        entry.sync_state = SyncState.ERROR
        entry.sync_error = f"Folder pattern error: {exc}"
        session.add(entry)
        res.errors.append(entry.sync_error)
        return res

    wanted = {f.dest_rel: f for f in placement.files}

    # 1) Remove what we made before but no longer want (rename, file dropped ...).
    for rel, rec in list(records.items()):
        if rel not in wanted:
            if linker.remove_ours(out_root / rel, out_root):
                res.removed += 1
            session.delete(rec)
            records.pop(rel)

    # 2) Create / refresh what we want.
    for rel, pf in wanted.items():
        dest = out_root / rel
        try:
            if pf.content is not None:
                h = _hash(pf.content)
                rec = records.get(rel)
                if rec and rec.content_hash == h and dest.exists():
                    res.unchanged += 1
                    continue
                if not rec and (dest.exists() or dest.is_symlink()):
                    raise linker.LinkError(17, f"{dest} already exists and is not ours")
                linker.write_generated(dest, pf.content)
                if rec:
                    rec.content_hash = h
                    session.add(rec)
                else:
                    session.add(LinkRecord(library_id=library.id, item_id=item.id, dest_rel=rel,
                                           kind="generated", content_hash=h))
                res.created += 1
            else:
                src = src_root / pf.src_rel
                rec = records.get(rel)
                if rec and rec.src_rel != pf.src_rel:
                    linker.remove_ours(dest, out_root)
                    session.delete(rec)
                    rec = None
                if not src.exists():
                    if rec and dest.exists():
                        res.unchanged += 1
                        continue
                    raise FileNotFoundError(f"Source file is gone: {pf.src_rel}")
                if rec is None and (dest.exists() or dest.is_symlink()) and not linker.same_file(src, dest):
                    raise linker.LinkError(17, f"{rel} already exists in the library and was not made by Quackaloger")
                outcome = linker.place(src, dest, library.link_mode)
                if rec is None:
                    session.add(LinkRecord(library_id=library.id, item_id=item.id, dest_rel=rel,
                                           src_rel=pf.src_rel, kind=library.link_mode))
                if outcome == "created":
                    res.created += 1
                else:
                    res.unchanged += 1
        except OSError as exc:
            msg = getattr(exc, "strerror", None) or str(exc)
            res.errors.append(f"{rel}: {msg}")

    entry.target_rel = placement.folder_rel
    entry.synced_at = utcnow()
    if res.errors:
        entry.sync_state = SyncState.ERROR
        entry.sync_error = res.errors[0] + (f" (+{len(res.errors) - 1} more)" if len(res.errors) > 1 else "")
        events.record(session, f"Problem adding “{item.title}” to {library.name}: {entry.sync_error}",
                      level="error", item_id=item.id, library_id=library.id)
    else:
        entry.sync_state = SyncState.SYNCED
        entry.sync_error = ""
        if res.created and not any(r for r in records.values() if r.kind != "generated"):
            events.record(session, f"Added “{item.title}” to {library.name}",
                          item_id=item.id, library_id=library.id)
        elif res.created or res.removed:
            events.record(session, f"Updated “{item.title}” in {library.name}",
                          item_id=item.id, library_id=library.id)
    session.add(entry)
    return res


def sync_library(session: Session, library: Library, item_ids: set[int] | None = None,
                 progress=None) -> SyncResult:
    total = SyncResult()
    source = session.get(Source, library.source_id)
    q = select(LibraryEntry, Item).join(Item, Item.id == LibraryEntry.item_id).where(LibraryEntry.library_id == library.id)
    rows = session.exec(q).all()
    if item_ids is not None:
        rows = [r for r in rows if r[1].id in item_ids]
    for i, (entry, item) in enumerate(rows, start=1):
        if progress:
            progress(i, len(rows), item.title)
        r = sync_entry(session, library, entry, item, source)
        total.created += r.created
        total.removed += r.removed
        total.unchanged += r.unchanged
        total.errors += r.errors
        if i % 50 == 0:
            session.commit()
    library.last_sync_at = utcnow()
    session.add(library)
    session.commit()
    return total


def remove_library_files(session: Session, library: Library) -> int:
    """Delete everything Quackaloger created in a library (used when a library is deleted)."""
    out_root = Path(library.output_path)
    n = 0
    for rec in session.exec(select(LinkRecord).where(LinkRecord.library_id == library.id)).all():
        if linker.remove_ours(out_root / rec.dest_rel, out_root):
            n += 1
        session.delete(rec)
    session.commit()
    return n
