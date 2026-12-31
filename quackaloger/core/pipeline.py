"""Business logic: scan -> identify -> decide (approval) -> project.

Everything that changes state goes through here so the web routes, the folder
watcher and the scheduler all behave the same way.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from sqlalchemy import delete, update
from sqlmodel import Session, select

from quackaloger.core import events, linker, projector
from quackaloger.core import prefs as prefs_mod
from quackaloger.core.verticals import MatchCandidate, RetryLater, ScannedItem, get_vertical
from quackaloger.models import (
    ApprovalMode,
    Candidate,
    Collection,
    EntryState,
    Event,
    Item,
    ItemFile,
    ItemStatus,
    Job,
    Library,
    LibraryEntry,
    LinkRecord,
    Source,
    utcnow,
)

log = logging.getLogger(__name__)

Progress = Callable[[int, int, str], None]
Logger = Callable[[str], None]
#: Raises when the user stopped the job. Safe to call inside a write transaction.
Check = Callable[[], None]


def _noop_progress(i: int, total: int, msg: str) -> None:  # pragma: no cover
    pass


# ---------------------------------------------------------------------------
# Item bookkeeping
# ---------------------------------------------------------------------------

def refresh_display(item: Item) -> None:
    vertical = get_vertical(item.vertical)
    disp = vertical.display(vertical.effective(item))
    item.title = disp["title"][:300]
    item.creator = disp["creator"][:300]
    item.sort_key = (disp.get("sort") or "")[:300]
    item.updated_at = utcnow()


def assign_collection(session: Session, item: Item) -> None:
    """Put the item in its group (comic series) if the vertical groups items."""
    vertical = get_vertical(item.vertical)
    hook = getattr(vertical, "collection_for", None)
    if hook is None:
        return None
    spec = hook(item, vertical.effective(item))
    old_id = item.collection_id
    if spec is None:
        item.collection_id = None
    else:
        coll = session.exec(select(Collection).where(Collection.source_id == item.source_id,
                                                     Collection.key == spec.key)).first()
        if coll is None:
            coll = Collection(source_id=item.source_id, vertical=item.vertical, key=spec.key)
        coll.title = spec.title[:300]
        coll.data = spec.data
        coll.updated_at = utcnow()
        session.add(coll)
        session.flush()
        item.collection_id = coll.id
    session.add(item)
    if old_id and old_id != item.collection_id:
        session.flush()
        still_used = session.exec(select(Item.id).where(Item.collection_id == old_id)).first()
        if still_used is None:
            old = session.get(Collection, old_id)
            if old:
                session.delete(old)


def update_item(session: Session, item: Item) -> None:
    refresh_display(item)
    assign_collection(session, item)


def _replace_files(session: Session, item: Item, scanned: ScannedItem) -> None:
    for f in session.exec(select(ItemFile).where(ItemFile.item_id == item.id)).all():
        session.delete(f)
    for f in scanned.files:
        session.add(ItemFile(item_id=item.id, **asdict(f)))


def libraries_for_source(session: Session, source_id: int) -> list[Library]:
    return list(session.exec(select(Library).where(Library.source_id == source_id)).all())


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------

def scan_source(session: Session, source: Source, progress: Progress | None = None,
                say: Logger | None = None, check: Check | None = None) -> dict[str, Any]:
    """Walk the source, upsert items. Returns ids of items that need identification."""
    progress = progress or _noop_progress
    say = say or (lambda m: None)
    check = check or (lambda: None)
    vertical = get_vertical(source.vertical)
    prefs = prefs_mod.get_all(session)
    settle = float(prefs.get("settle_seconds", 120))

    say(f"Scanning {source.path}")
    scanned = vertical.scan(source.path, progress, dict(source.layout or {}))
    say(f"Found {len(scanned)} {vertical.item_noun_plural}")

    existing = {i.key: i for i in session.exec(select(Item).where(Item.source_id == source.id)).all()}
    seen: set[str] = set()
    to_identify: list[int] = []
    changed: list[int] = []
    now = time.time()

    for s in scanned:
        check()
        seen.add(s.key)
        item = existing.get(s.key)
        settling = bool(s.detected.get("incomplete")) or (now - s.newest_mtime) < settle
        if item is None:
            item = Item(source_id=source.id, vertical=source.vertical, key=s.key, source_rel=s.source_rel,
                        detected=s.detected, fingerprint=s.fingerprint,
                        status=ItemStatus.WAITING if settling else ItemStatus.NEW)
            refresh_display(item)
            session.add(item)
            session.flush()
            assign_collection(session, item)
            _replace_files(session, item, s)
            events.record(session, f"Found “{item.title}” in {source.name}", item_id=item.id,
                          source_id=source.id)
            if not settling:
                to_identify.append(item.id)
            continue

        item.last_seen_at = utcnow()
        if item.fingerprint != s.fingerprint or item.status in (ItemStatus.MISSING, ItemStatus.WAITING):
            was_missing = item.status == ItemStatus.MISSING
            item.detected = s.detected
            item.fingerprint = s.fingerprint
            item.source_rel = s.source_rel
            _replace_files(session, item, s)
            if settling:
                item.status = ItemStatus.WAITING
            elif item.status in (ItemStatus.WAITING, ItemStatus.MISSING, ItemStatus.NEW, ItemStatus.ERROR) or not item.match_id:
                item.status = ItemStatus.NEW
                to_identify.append(item.id)
            elif was_missing:
                item.status = ItemStatus.CONFIRMED if item.overrides else ItemStatus.MATCHED
            update_item(session, item)
            changed.append(item.id)
        elif item.status == ItemStatus.NEW:
            to_identify.append(item.id)
        session.add(item)

    missing = 0
    for key, item in existing.items():
        if key not in seen and item.status != ItemStatus.MISSING:
            item.status = ItemStatus.MISSING
            session.add(item)
            changed.append(item.id)
            missing += 1
            events.record(session, f"“{item.title}” is no longer in {source.name}", level="warn",
                          item_id=item.id, source_id=source.id)
    source.last_scan_at = utcnow()
    session.add(source)
    session.commit()
    if missing:
        say(f"{missing} no longer in the source folder")
    waiting = sum(1 for s in scanned if s.detected.get("incomplete") or (now - s.newest_mtime) < settle)
    if waiting:
        say(f"{waiting} still downloading or settling; will check again shortly")
    return {"to_identify": to_identify, "changed": changed, "waiting": waiting, "total": len(scanned)}


# ---------------------------------------------------------------------------
# Identification
# ---------------------------------------------------------------------------

def _store_candidates(session: Session, item: Item, cands: Iterable[MatchCandidate]) -> None:
    for c in session.exec(select(Candidate).where(Candidate.item_id == item.id)).all():
        session.delete(c)
    for c in list(cands)[:15]:
        data = dict(c.data)
        if c.cover_url:
            data["cover_url"] = c.cover_url
        session.add(Candidate(item_id=item.id, provider=c.provider, external_id=c.external_id,
                              score=round(c.score, 4), data=data))


def apply_match(session: Session, item: Item, provider: str, external_id: str, data: dict[str, Any],
                score: float, *, by_user: bool) -> None:
    clean = {k: v for k, v in data.items() if k not in ("why", "cover_url")}
    item.matched = clean
    item.match_provider = provider
    item.match_id = external_id
    item.cover_url = data.get("cover_url", "") or item.cover_url
    item.confidence = 1.0 if by_user else round(score, 4)
    item.status = ItemStatus.CONFIRMED if by_user else ItemStatus.MATCHED
    item.identified_at = utcnow()
    item.error = ""
    update_item(session, item)
    session.add(item)


def identify_item(session: Session, item: Item, prefs: dict[str, Any] | None = None,
                  *, use_ai: bool = True) -> None:
    prefs = prefs or prefs_mod.get_all(session)
    best = _identify_once(session, item, prefs)
    if (use_ai and prefs.get("ai_enabled") and item.status not in (ItemStatus.CONFIRMED, ItemStatus.ERROR, ItemStatus.NEW)
            and not (item.detected or {}).get("ai")
            and (best is None or best.score < float(prefs.get("ai_threshold", 0.75)))):
        if ask_ai(session, item, prefs):
            session.commit()  # don't hold the write lock during the next lookup
            _identify_once(session, item, prefs)


def ask_ai(session: Session, item: Item, prefs: dict[str, Any] | None = None) -> bool:
    """Ask the AI helper about one item and store its hints in ``detected["ai"]``.

    Returns True when new hints were stored. Failures are recorded as events, never raised,
    so a bad key or an outage only means falling back to the normal matcher.
    """
    from quackaloger import ai

    prefs = prefs or prefs_mod.get_all(session)
    vertical = get_vertical(item.vertical)
    guess_fn = getattr(vertical, "ai_guess", None)
    provider = ai.get_provider(prefs)
    if guess_fn is None or provider is None:
        return False
    if not ai.take_quota(session, prefs):
        events.record(session, "Daily AI limit reached; skipped the AI helper", level="warn", item_id=item.id)
        return False
    source = session.get(Source, item.source_id)
    files = session.exec(select(ItemFile).where(ItemFile.item_id == item.id)).all()
    try:
        hints = guess_fn(item, list(files), source.path if source else "", provider)
    except ai.AIError as exc:
        events.record(session, f"AI helper failed for “{item.title}”: {exc}", level="warn", item_id=item.id)
        return False
    except Exception as exc:  # noqa: BLE001
        log.exception("AI helper crashed for %s", item.source_rel)
        events.record(session, f"AI helper failed for “{item.title}”: {exc}", level="warn", item_id=item.id)
        return False
    hints["model"] = getattr(provider, "model", "")
    hints["at"] = utcnow().isoformat(timespec="seconds")
    item.detected = {**(item.detected or {}), "ai": hints}
    refresh_display(item)
    session.add(item)
    what = " · ".join(x for x in (hints.get("series", ""), hints.get("sequence", "") and f"Book {hints['sequence']}",
                                  hints.get("title", "")) if x)
    events.record(session, f"AI suggests “{what or item.title}” ({hints.get('confidence', '?')} confidence)",
                  item_id=item.id)
    if hints.get("several_books"):
        events.record(session, f"AI thinks “{item.source_rel}” holds several books. Use Split on the item page.",
                      level="warn", item_id=item.id)
    return True


def _identify_once(session: Session, item: Item, prefs: dict[str, Any]) -> MatchCandidate | None:
    vertical = get_vertical(item.vertical)
    try:
        cands = vertical.identify(item, prefs)
    except RetryLater as exc:
        # Rate limited or the provider is down: stay queued, the next scan tries again.
        item.status = ItemStatus.NEW
        item.error = str(exc)
        session.add(item)
        return None
    except Exception as exc:  # network errors etc.; keep the item usable
        log.exception("Identification failed for %s", item.source_rel)
        item.status = ItemStatus.ERROR
        item.error = f"Lookup failed: {exc}"
        session.add(item)
        return None
    _store_candidates(session, item, cands)
    best = cands[0] if cands else None
    if item.status == ItemStatus.CONFIRMED:
        session.add(item)
        return best
    if best and best.score >= float(prefs.get("min_match_score", 0.5)):
        data = dict(best.data)
        if best.cover_url:
            data["cover_url"] = best.cover_url
        apply_match(session, item, best.provider, best.external_id, data, best.score, by_user=False)
        events.record(session, f"Matched “{item.title}” ({int(best.score * 100)}%)", item_id=item.id)
    else:
        item.matched = {}
        item.match_provider = ""
        item.match_id = ""
        item.confidence = round(best.score, 4) if best else 0.0
        item.status = ItemStatus.UNMATCHED
        item.identified_at = utcnow()
        item.error = ""
        update_item(session, item)
        session.add(item)
        events.record(session, f"No confident match for “{item.title}”", level="warn", item_id=item.id)
    return best


# ---------------------------------------------------------------------------
# Approval
# ---------------------------------------------------------------------------

def is_auto_approvable(item: Item, library: Library) -> bool:
    if library.approval_mode != ApprovalMode.AUTO:
        return False
    if item.status == ItemStatus.CONFIRMED:
        return True
    return item.status == ItemStatus.MATCHED and item.confidence >= library.auto_threshold


def ensure_entries(session: Session, item: Item, libraries: list[Library] | None = None) -> list[LibraryEntry]:
    """Create/refresh the item's entry in every library built from its source."""
    libraries = libraries if libraries is not None else libraries_for_source(session, item.source_id)
    entries = []
    for lib in libraries:
        entry = session.exec(select(LibraryEntry).where(LibraryEntry.library_id == lib.id,
                                                         LibraryEntry.item_id == item.id)).first()
        if entry is None:
            entry = LibraryEntry(library_id=lib.id, item_id=item.id)
        if item.status in (ItemStatus.WAITING, ItemStatus.NEW):
            pass
        elif entry.state == EntryState.PENDING and entry.decided_by != "user" and is_auto_approvable(item, lib):
            entry.state = EntryState.APPROVED
            entry.decided_by = "auto"
            entry.decided_at = utcnow()
        session.add(entry)
        entries.append(entry)
    return entries


def decide(session: Session, item: Item, state: EntryState, library_ids: Iterable[int] | None = None) -> int:
    """Approve / ignore / reset an item in some or all of its libraries, then sync."""
    libs = libraries_for_source(session, item.source_id)
    if library_ids is not None:
        wanted = set(library_ids)
        libs = [lib for lib in libs if lib.id in wanted]
    n = 0
    for entry in ensure_entries(session, item, libs):
        entry.state = state
        entry.decided_by = "user"
        entry.decided_at = utcnow()
        session.add(entry)
        n += 1
    session.flush()
    for lib in libs:
        entry = session.exec(select(LibraryEntry).where(LibraryEntry.library_id == lib.id,
                                                         LibraryEntry.item_id == item.id)).one()
        projector.sync_entry(session, lib, entry, item)
    session.commit()
    return n


def resync_item(session: Session, item: Item) -> None:
    for lib in libraries_for_source(session, item.source_id):
        entry = session.exec(select(LibraryEntry).where(LibraryEntry.library_id == lib.id,
                                                         LibraryEntry.item_id == item.id)).first()
        if entry:
            projector.sync_entry(session, lib, entry, item)
    session.commit()


def save_overrides(session: Session, item: Item, values: dict[str, Any]) -> None:
    """Store user edits as overrides (only fields that differ from the automatic value)."""
    vertical = get_vertical(item.vertical)
    base_item = Item(**{**item.model_dump(), "overrides": {}})
    base = vertical.effective(base_item)
    overrides = {}
    for k, v in values.items():
        if v != base.get(k) and not (v in ("", []) and base.get(k) in (None, "", [])):
            overrides[k] = v
    item.overrides = overrides
    item.status = ItemStatus.CONFIRMED
    item.confidence = 1.0
    update_item(session, item)
    session.add(item)


# ---------------------------------------------------------------------------
# Full passes used by jobs
# ---------------------------------------------------------------------------

def process_source(session: Session, source: Source, progress: Progress | None = None,
                   say: Logger | None = None, check: Check | None = None) -> dict[str, Any]:
    """Scan, identify what's new, decide, and sync every library of the source."""
    say = say or (lambda m: None)
    check = check or (lambda: None)
    result = scan_source(session, source, progress, say, check)
    prefs = prefs_mod.get_all(session)
    ids = result["to_identify"]
    if ids:
        say(f"Identifying {len(ids)} new or changed {get_vertical(source.vertical).item_noun_plural}")
    for i, item_id in enumerate(ids, start=1):
        item = session.get(Item, item_id)
        if progress:
            progress(i, len(ids), item.title)
        identify_item(session, item, prefs)
        session.commit()

    libs = libraries_for_source(session, source.id)
    for item in session.exec(select(Item).where(Item.source_id == source.id)).all():
        check()
        ensure_entries(session, item, libs)
    session.commit()

    for lib in libs:
        r = projector.sync_library(session, lib, progress=progress)
        if r.created or r.removed or r.errors:
            say(f"{lib.name}: {r.created} files linked, {r.removed} removed, {len(r.errors)} problems")
    return result


def delete_source(session: Session, source: Source) -> None:
    """Forget a source and everything found in it. Nothing on disk is touched.

    The caller makes sure no library uses it and no job is working on it.
    """
    items = select(Item.id).where(Item.source_id == source.id).scalar_subquery()
    # Children first: the tables have foreign keys but no ORM relationships.
    for model in (ItemFile, Candidate, LinkRecord, LibraryEntry):
        session.exec(delete(model).where(model.item_id.in_(items)))
    # History stays, but SQLite reuses ids, so it must not point at whatever comes next.
    session.exec(update(Event).where(Event.item_id.in_(items)).values(item_id=None))
    session.exec(update(Event).where(Event.source_id == source.id).values(source_id=None))
    session.exec(update(Job).where(Job.source_id == source.id).values(source_id=None))
    for model in (Item, Collection):
        session.exec(delete(model).where(model.source_id == source.id))
    session.exec(delete(Source).where(Source.id == source.id))
    session.commit()


# ---------------------------------------------------------------------------
# Manual layout fixes
# ---------------------------------------------------------------------------

def forget_item(session: Session, item: Item) -> None:
    """Remove an item, its library files and everything recorded about it.

    Used before a split or merge: the rescan creates the new items from scratch.
    Only files Quackaloger created are removed; the source is untouched.
    """
    for entry in session.exec(select(LibraryEntry).where(LibraryEntry.item_id == item.id)).all():
        library = session.get(Library, entry.library_id)
        if library:
            out_root = Path(library.output_path)
            for rec in session.exec(select(LinkRecord).where(LinkRecord.library_id == library.id,
                                                             LinkRecord.item_id == item.id)).all():
                linker.remove_ours(out_root / rec.dest_rel, out_root)
                session.delete(rec)
        session.delete(entry)
    for model in (Candidate, ItemFile):
        for row in session.exec(select(model).where(model.item_id == item.id)).all():
            session.delete(row)
    session.flush()  # children first: the tables have foreign keys but no ORM relationships
    session.delete(item)
    session.flush()


def set_layout(session: Session, item: Item, mode: str) -> str:
    """Split the item's folder into one item per file, merge it into one, or go back
    to automatic detection (``mode=""``). Returns the folder that was changed."""
    source = session.get(Source, item.source_id)
    folder = item.source_rel
    siblings = session.exec(select(Item).where(Item.source_id == source.id, Item.source_rel == folder)).all()
    layout = dict(source.layout or {})
    if mode:
        layout[folder] = mode
    else:
        layout.pop(folder, None)
    source.layout = layout
    session.add(source)
    for sib in siblings:
        forget_item(session, sib)
    events.record(session, {"split": f"Split “{folder}” into one book per file",
                            "merge": f"Merged “{folder}” into one book",
                            "": f"Back to automatic detection for “{folder}”"}[mode], source_id=source.id)
    session.commit()
    return folder
