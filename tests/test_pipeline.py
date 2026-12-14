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
    opf = (orbit_book / "metadata.opf").read_text()
    # Book Orbit reads series from calibre:series and the cover only via the manifest/guide.
    assert '<meta name="calibre:series" content="Mistborn"/>' in opf
    assert '<meta name="calibre:series_index" content="1"/>' in opf
    assert '<item id="cover" href="cover.jpg" media-type="image/jpeg"/>' in opf
    assert '<reference type="cover" title="Cover" href="cover.jpg"/>' in opf
    assert (orbit_book / "cover.jpg").exists()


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


def _volume(n: int, minutes: int) -> MatchCandidate:
    return MatchCandidate(provider="audible", external_id=f"B0RANDID{n:02d}", cover_url="", data={
        "asin": f"B0RANDID{n:02d}", "title": f"The Legend of Randidly Ghosthound {n}",
        "subtitle": f"The Legend of Randidly Ghosthound, Book {n}", "authors": ["Noret Flood", "puddles4263"],
        "narrators": ["MacLeod Andrews"], "series": "The Legend of Randidly Ghosthound", "sequence": str(n),
        "runtime_min": minutes})


def test_numbered_files_in_one_folder_match_their_own_volume(env, monkeypatch):
    """Regression: 13 books named "... - Book 001.m4b" .. "Book 013.m4b" all matched Book 10.

    A plain title search returns the popular volumes (1, 10, 11, 15) and not the
    one we have, so every file picked the same wrong book.
    """
    from tests.audio import make_mp3

    folder = env["downloads"] / "The Legend of the Randidly Ghosthound - Noret Flood, puddles4263 - MacLeod Andrews"
    for n in (1, 6, 10):
        make_mp3(folder / f"The Legend of Randidly Ghosthound - Book {n:03d}.mp3",
                 album="The Legend of Randidly Ghosthound", artist="Noret Flood")
    popular = [_volume(10, 0), _volume(15, 0), _volume(1, 0), _volume(11, 0)]
    queries: list[dict] = []

    def search(self, title="", author="", keywords="", limit=10):
        queries.append({"title": title, "keywords": keywords})
        text = (keywords or title).lower()
        for n in (6, 10, 1):
            if text.endswith(f" {n}"):
                return [_volume(n, 0)]
        return [MatchCandidate(**{**c.__dict__, "data": dict(c.data)}) for c in popular]

    monkeypatch.setattr(providers.AudibleProvider, "search", search)
    monkeypatch.setattr(providers.AudibleProvider, "get", lambda self, asin: None)
    monkeypatch.setattr(providers.AudnexusProvider, "get", lambda self, asin: None)

    with session_scope() as s:
        src = Source(name="Downloads", path=str(env["downloads"]))
        s.add(src)
        s.commit()
        pipeline.process_source(s, s.get(Source, src.id))
        items = s.exec(select(Item).where(Item.source_id == src.id)).all()
        by_seq = {i.detected.get("sequence"): i for i in items}

    assert set(by_seq) == {"1", "6", "10"}
    for seq, item in by_seq.items():
        assert item.match_id == f"B0RANDID{int(seq):02d}", (seq, item.match_id)
    assert any(q["keywords"].endswith(" 6") for q in queries)


def test_wrong_book_number_is_never_auto_matched():
    from quackaloger.verticals.audiobooks.identify import SEQUENCE_MISMATCH_CAP, score

    local = {"title": "The Legend of Randidly Ghosthound", "authors": ["Noret Flood"],
             "narrators": ["MacLeod Andrews"], "sequence": "6", "duration_s": 26 * 3600}
    wrong = _volume(10, 26 * 60 + 36)  # same author, narrator, series and a similar length
    s, why = score(local, wrong)
    assert s <= SEQUENCE_MISMATCH_CAP < 0.5
    assert "book number differs (#6 vs #10)" in why
    right, _ = score(local, _volume(6, 26 * 60 + 5))
    assert right > 0.9


def _scan_keys(root, layout=None):
    from quackaloger.verticals.audiobooks import scanner

    return {i.key: i for i in scanner.scan(str(root), layout=layout)}


def test_folder_of_whole_books_is_split(env, monkeypatch):
    """Regression: "Super Powereds - Book 001 - Year 1.m4b" .. "Book 004" plus
    "Side story 001 - Corpies.m4b" were treated as one 179 hour book."""
    from quackaloger.verticals.audiobooks import scanner
    from tests.audio import make_mp3

    monkeypatch.setattr(scanner, "WHOLE_BOOK_SECONDS", 2)  # tiny test files stand in for 20h books
    root = env["downloads"]
    sp = root / "Super Powereds - Drew Hayes - Kyle McCarley"
    for n in range(1, 5):
        make_mp3(sp / f"Super Powereds - Book {n:03d} - Year {n}.mp3", seconds=3, album="Super Powereds")
    make_mp3(sp / "Super Powereds - Side story 001 - Corpies.mp3", seconds=3, album="Super Powereds")
    # Long files named as parts stay one book; short chapter files stay one book.
    parts = root / "Long Book In Two Parts"
    make_mp3(parts / "Long Book - Part 1.mp3", seconds=3, album="Long Book")
    make_mp3(parts / "Long Book - Part 2.mp3", seconds=3, album="Long Book")
    chapters = root / "Chaptered Book"
    for n in range(1, 4):
        make_mp3(chapters / f"{n:02d}.mp3", seconds=1, album="Chaptered Book")

    items = list(_scan_keys(root).values())
    by_folder: dict[str, list] = {}
    for i in items:
        by_folder.setdefault(i.source_rel, []).append(i)
    assert len(by_folder[sp.name]) == 5
    assert {i.detected.get("title") for i in by_folder[sp.name]} >= {"Year 1", "Year 4"}
    assert any("Corpies" in (i.detected.get("title") or "") for i in by_folder[sp.name])
    assert len(by_folder[parts.name]) == 1
    assert len(by_folder[chapters.name]) == 1


def test_manual_split_and_merge(env, fake_audible):
    from tests.audio import make_mp3

    folder = env["downloads"] / "Two Short Books"
    make_mp3(folder / "First Story.mp3", seconds=1, album="Collection")
    make_mp3(folder / "Second Story.mp3", seconds=1, album="Collection")
    with session_scope() as s:
        src = Source(name="Downloads", path=str(env["downloads"]))
        s.add(src)
        lib = Library(name="ABS", source_id=src.id or 0, preset="audiobookshelf",
                      output_path=str(env["media"] / "abs"), approval_mode=ApprovalMode.AUTO, auto_threshold=0.0,
                      options={"pattern": "{author}/{title}"})
        s.commit()
        lib.source_id = src.id
        s.add(lib)
        s.commit()
        pipeline.process_source(s, src)
        items = s.exec(select(Item).where(Item.source_id == src.id)).all()
        assert len(items) == 1
        # Approved and linked before the split: the split must remove those links.
        pipeline.decide(s, items[0], EntryState.APPROVED)
        assert s.exec(select(LinkRecord)).first() is not None

        pipeline.set_layout(s, items[0], "split")
        assert s.exec(select(LinkRecord)).first() is None
        pipeline.process_source(s, s.get(Source, src.id))
        items = s.exec(select(Item).where(Item.source_id == src.id)).all()
        assert sorted(i.title for i in items) == ["First Story", "Second Story"]

        pipeline.set_layout(s, items[0], "merge")
        pipeline.process_source(s, s.get(Source, src.id))
        assert len(s.exec(select(Item).where(Item.source_id == src.id)).all()) == 1

        item = s.exec(select(Item).where(Item.source_id == src.id)).one()
        pipeline.set_layout(s, item, "")
        assert s.get(Source, src.id).layout == {}
    assert (folder / "First Story.mp3").exists()  # sources are never touched
