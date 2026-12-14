"""End-to-end: messy downloads -> identified items -> two hard-linked libraries."""

from __future__ import annotations

import os

import pytest
from sqlmodel import select

from quackaloger.core import pipeline
from quackaloger.core.verticals import MatchCandidate
from quackaloger.db import session_scope
from quackaloger.models import (
    ApprovalMode,
    EntryState,
    Item,
    ItemStatus,
    Library,
    LibraryEntry,
    LinkRecord,
    Source,
    SyncState,
)
from quackaloger.verticals.audiobooks import providers
from tests.fixtures import build_downloads

FINAL_EMPIRE = MatchCandidate(
    provider="audible", external_id="B002UZMLXM", cover_url="",
    data={"asin": "B002UZMLXM", "title": "The Final Empire", "subtitle": "Mistborn, Book 1",
          "authors": ["Brandon Sanderson"], "narrators": ["Michael Kramer"], "series": "Mistborn",
          "sequence": "1", "year": "2009", "runtime_min": 0},
)


@pytest.fixture()
def fake_audible(monkeypatch):
    def search(self, title="", author="", keywords="", limit=10):
        if "final empire" in (title or keywords).lower():
            return [MatchCandidate(**{**FINAL_EMPIRE.__dict__, "data": dict(FINAL_EMPIRE.data)})]
        return []

    monkeypatch.setattr(providers.AudibleProvider, "search", search)
    monkeypatch.setattr(providers.AudibleProvider, "get", lambda self, asin: None)
    monkeypatch.setattr(providers.AudnexusProvider, "get", lambda self, asin: None)


def _setup(env, approval=ApprovalMode.AUTO):
    build_downloads(env["downloads"])
    with session_scope() as s:
        src = Source(name="Downloads", path=str(env["downloads"]))
        s.add(src)
        s.commit()
        abs_lib = Library(name="ABS", source_id=src.id, preset="audiobookshelf",
                          output_path=str(env["media"] / "audiobooks_abs"), approval_mode=approval,
                          auto_threshold=0.8, options={"pattern": "{author}/[{series}/][Book {sequence} - ]{title}[ {{{narrator}}}]",
                                                       "write_opf": True, "link_cover": True})
        orbit = Library(name="Orbit", source_id=src.id, preset="bookorbit",
                        output_path=str(env["media"] / "audiobooks_orbit"), approval_mode=ApprovalMode.MANUAL,
                        options={"pattern": "{author}/[{series} {sequence:02} - ]{title}", "write_opf": True})
        s.add(abs_lib)
        s.add(orbit)
        s.commit()
        return src.id, abs_lib.id, orbit.id


def test_full_flow_hardlinks_and_approval(env, fake_audible):
    src_id, abs_id, orbit_id = _setup(env)
    with session_scope() as s:
        res = pipeline.process_source(s, s.get(Source, src_id))
    assert res["total"] == 7
    assert res["waiting"] == 1  # "Still Downloading" has a .part file

    with session_scope() as s:
        fe = s.exec(select(Item).where(Item.title == "The Final Empire")).one()
        assert fe.status == ItemStatus.MATCHED and fe.match_id == "B002UZMLXM"
        abs_entry = s.exec(select(LibraryEntry).where(LibraryEntry.item_id == fe.id,
                                                      LibraryEntry.library_id == abs_id)).one()
        orbit_entry = s.exec(select(LibraryEntry).where(LibraryEntry.item_id == fe.id,
                                                        LibraryEntry.library_id == orbit_id)).one()
        assert abs_entry.state == EntryState.APPROVED and abs_entry.decided_by == "auto"
        assert orbit_entry.state == EntryState.PENDING  # manual library waits for the user

    abs_book = env["media"] / "audiobooks_abs" / "Brandon Sanderson" / "Mistborn" / "Book 1 - The Final Empire {Michael Kramer}"
    assert (abs_book / "01 - Chapter 1.mp3").exists()
    assert (abs_book / "cover.jpg").exists()
    assert b"calibre:series" in (abs_book / "metadata.opf").read_bytes()
    src_file = next(env["downloads"].glob("Brandon*/01 - Chapter 1.mp3"))
    assert os.stat(src_file).st_ino == os.stat(abs_book / "01 - Chapter 1.mp3").st_ino  # hard link, no copy
    assert not (env["media"] / "audiobooks_orbit").exists() or not any((env["media"] / "audiobooks_orbit").rglob("*.mp3"))

    # Unmatched books are not auto-approved anywhere.
    with session_scope() as s:
        loose = s.exec(select(Item).where(Item.title == "Some Loose Book")).one()
        assert loose.status == ItemStatus.UNMATCHED
        assert all(e.state == EntryState.PENDING for e in
                   s.exec(select(LibraryEntry).where(LibraryEntry.item_id == loose.id)).all())

        # Approve in the Book Orbit library -> linked there with the Orbit layout.
        pipeline.decide(s, fe, EntryState.APPROVED, [orbit_id])
    orbit_book = env["media"] / "audiobooks_orbit" / "Brandon Sanderson" / "Mistborn 01 - The Final Empire"
    assert (orbit_book / "03 - Chapter 3.mp3").exists()
    assert (orbit_book / "metadata.opf").exists()


def test_fix_match_renames_and_ignore_removes(env, fake_audible):
    src_id, abs_id, _ = _setup(env)
    with session_scope() as s:
        pipeline.process_source(s, s.get(Source, src_id))
        fe = s.exec(select(Item).where(Item.title == "The Final Empire")).one()
        pipeline.save_overrides(s, fe, {"title": "The Final Empire", "sequence": "1", "narrators": ["Michael Kramer"],
                                        "series": "Mistborn Era 1"})
        s.commit()
        pipeline.resync_item(s, fe)
    root = env["media"] / "audiobooks_abs" / "Brandon Sanderson"
    assert (root / "Mistborn Era 1" / "Book 1 - The Final Empire {Michael Kramer}" / "01 - Chapter 1.mp3").exists()
    assert not (root / "Mistborn").exists()  # old folder cleaned up, empty dirs pruned

    with session_scope() as s:
        fe = s.exec(select(Item).where(Item.title == "The Final Empire")).one()
        pipeline.decide(s, fe, EntryState.IGNORED, [abs_id])
        assert not s.exec(select(LinkRecord).where(LinkRecord.item_id == fe.id)).all()
    assert not root.exists()
    # Source untouched throughout.
    assert len(list(env["downloads"].rglob("*.mp3"))) == 11


def test_source_removed_keeps_hardlinked_book(env, fake_audible):
    src_id, abs_id, _ = _setup(env)
    with session_scope() as s:
        pipeline.process_source(s, s.get(Source, src_id))
    import shutil

    shutil.rmtree(next(env["downloads"].glob("Brandon*")))
    with session_scope() as s:
        pipeline.process_source(s, s.get(Source, src_id))
        fe = s.exec(select(Item).where(Item.title == "The Final Empire")).one()
        assert fe.status == ItemStatus.MISSING
    book = env["media"] / "audiobooks_abs" / "Brandon Sanderson" / "Mistborn" / "Book 1 - The Final Empire {Michael Kramer}"
    assert (book / "01 - Chapter 1.mp3").read_bytes()  # still playable from the library


def test_refuses_to_overwrite_foreign_files(env, fake_audible):
    src_id, abs_id, _ = _setup(env)
    book = env["media"] / "audiobooks_abs" / "Brandon Sanderson" / "Mistborn" / "Book 1 - The Final Empire {Michael Kramer}"
    book.mkdir(parents=True)
    (book / "01 - Chapter 1.mp3").write_bytes(b"user's own file")
    with session_scope() as s:
        pipeline.process_source(s, s.get(Source, src_id))
        fe = s.exec(select(Item).where(Item.title == "The Final Empire")).one()
        e = s.exec(select(LibraryEntry).where(LibraryEntry.item_id == fe.id, LibraryEntry.library_id == abs_id)).one()
        assert e.sync_state == SyncState.ERROR and "not made by Quackaloger" in e.sync_error
    assert (book / "01 - Chapter 1.mp3").read_bytes() == b"user's own file"
