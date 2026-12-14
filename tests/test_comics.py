"""Comics vertical: parsing, archives, ComicInfo, matching and hard-linked libraries."""

from __future__ import annotations

import io
import os
import zipfile
from pathlib import Path

import pytest
from sqlmodel import select

from quackaloger.core import cache, pipeline, projector
from quackaloger.core.verticals import RetryLater
from quackaloger.db import session_scope
from quackaloger.models import (
    ApprovalMode,
    Collection,
    EntryState,
    Item,
    ItemStatus,
    Library,
    LibraryEntry,
    LinkRecord,
    Source,
    SyncState,
)
from quackaloger.verticals.comics import archive, comicinfo, identify, parsing, providers
from quackaloger.verticals.comics.providers import BUDGET

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32


def make_cbz(path: Path, pages: int = 3, info: str | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for n in range(1, pages + 1):
            z.writestr(f"page{n:03d}.png", PNG + bytes([n]))
        if info is not None:
            z.writestr("ComicInfo.xml", info)
    return path


def ci_xml(series: str, number: str, volume: int | None = None, cv: str = "") -> str:
    parts = [f"<Series>{series}</Series>", f"<Number>{number}</Number>"]
    if volume:
        parts.append(f"<Volume>{volume}</Volume>")
    if cv:
        parts.append(f"<Notes>Tagged with ComicTagger [CVDB{cv}]</Notes>")
    return "<?xml version='1.0'?><ComicInfo>" + "".join(parts) + "</ComicInfo>"


# -- parsing -------------------------------------------------------------------------------------

@pytest.mark.parametrize(("name", "parent", "series", "issue", "year", "fmt"), [
    ("Batman (2016) #005.cbz", "", "Batman", "5", 2016, ""),
    ("Batman 005 (2016).cbz", "", "Batman", "5", None, ""),
    ("005.cbz", "Batman (2016)", "Batman", "5", 2016, ""),
    ("Saga Vol. 01.cbz", "", "Saga", "1", None, "TPB"),
    ("Amazing Spider-Man Annual 001 (2018).cbr", "", "Amazing Spider-Man Annual", "1", None, "Annual"),
    ("Batman.005.2016.cbz", "", "Batman", "5", None, ""),
])
def test_parse_filenames(name, parent, series, issue, year, fmt):
    p = parsing.parse(name, parent)
    assert p["series"] == series
    assert parsing.normalize_issue(p["issue"]) == issue
    assert p["volume_year"] == year
    assert (p["format"] or "") == fmt


def test_issue_sort_key_orders_naturally():
    issues = ["10", "2", "1.MU", "1", "0", "12a"]
    assert sorted(issues, key=parsing.issue_sort_key) == ["0", "1", "1.MU", "2", "10", "12a"]


# -- archives and ComicInfo ----------------------------------------------------------------------

def test_inspect_and_build_cbz(tmp_path):
    src = make_cbz(tmp_path / "a.cbz", pages=4, info=ci_xml("Old", "9"))
    info = archive.inspect(src)
    assert info.kind == "zip" and info.page_count == 4
    assert comicinfo.parse(info.comicinfo)["series"] == "Old"

    xml = comicinfo.build({"series": "Batman", "issue": "5", "start_year": 2016, "cv_issue_id": "123"}, 4)
    out = tmp_path / "out.cbz"
    archive.build_cbz(src, out, xml)
    with zipfile.ZipFile(out) as z:
        names = z.namelist()
        assert names.count("ComicInfo.xml") == 1
        assert sum(n.endswith(".png") for n in names) == 4
        parsed = comicinfo.parse(z.read("ComicInfo.xml"))
    assert parsed["series"] == "Batman" and parsed["issue"] == "5" and parsed["start_year"] == 2016
    assert parsed["cv_issue_id"] == "123"
    assert archive.sniff(out) == "zip"


def test_7z_archive_is_read(tmp_path):
    py7zr = pytest.importorskip("py7zr")
    path = tmp_path / "x.cb7"
    with py7zr.SevenZipFile(path, "w") as z:
        z.writef(io.BytesIO(PNG), "p1.png")
        z.writef(io.BytesIO(PNG), "p2.png")
    info = archive.inspect(path)
    assert info.kind == "7z" and info.page_count == 2


def test_comicinfo_agrees():
    emb = comicinfo.parse(ci_xml("Batman", "005", 2016))
    assert comicinfo.agrees(emb, {"series": "Batman", "issue": "5", "start_year": 2016})
    assert not comicinfo.agrees(emb, {"series": "Batman", "issue": "6", "start_year": 2016})
    assert not comicinfo.agrees(emb, {"series": "Batman", "issue": "5", "start_year": 2011})
    assert not comicinfo.agrees({}, {"series": "Batman", "issue": "5"})


# -- fake ComicVine ------------------------------------------------------------------------------

VOLUMES = {
    "796": {"id": "796", "name": "Batman", "start_year": 2016, "publisher": "DC Comics", "count": 150,
            "image": "", "deck": "", "description": "", "url": "https://comicvine.gamespot.com/batman/4050-796/",
            "booktype": "Issue"},
    "42": {"id": "42", "name": "Batman", "start_year": 2011, "publisher": "DC Comics", "count": 52,
           "image": "", "deck": "", "description": "", "url": "", "booktype": "Issue"},
}
ISSUES = {
    "796": [{"id": f"10{n:02d}", "number": str(n), "name": f"I Am Gotham {n}", "cover_date": f"2016-{n:02d}-01",
             "store_date": "", "image": "", "url": "", "volume_id": "796"} for n in range(1, 4)],
    "42": [{"id": f"20{n:02d}", "number": str(n), "name": "", "cover_date": "2011-11-01", "store_date": "",
            "image": "", "url": "", "volume_id": "42"} for n in range(1, 4)],
}


@pytest.fixture()
def fake_cv(monkeypatch):
    calls = {"search": 0, "issues": 0, "issue": 0}

    def search_volumes(self, name, limit=30):
        def fetch():
            calls["search"] += 1
            return list(VOLUMES.values()) if "batman" in name.lower() else []
        return cache.cached("comicvine", f"search:{parsing.normalize_series(name)}",
                            providers.TTL_SEARCH, fetch) or []

    def volume(self, vid):
        return VOLUMES.get(str(vid).replace("4050-", ""))

    def issues(self, vid):
        def fetch():
            calls["issues"] += 1
            return ISSUES.get(str(vid), [])
        return cache.cached("comicvine", f"issues:{vid}", providers.TTL_ISSUES, fetch) or []

    def issue(self, iid):
        calls["issue"] += 1
        iid = str(iid).replace("4000-", "")
        for rows in ISSUES.values():
            for r in rows:
                if r["id"] == iid:
                    return {**r, "summary": "Gotham needs saving.", "writers": ["Tom King"], "detailed": True}
        return None

    monkeypatch.setattr(providers.ComicVine, "search_volumes", search_volumes)
    monkeypatch.setattr(providers.ComicVine, "volume", volume)
    monkeypatch.setattr(providers.ComicVine, "issues", issues)
    monkeypatch.setattr(providers.ComicVine, "issue", issue)
    return calls


def _setup(env, approval=ApprovalMode.AUTO, **opts):
    from quackaloger.core import prefs

    dl = env["data"] / "downloads" / "comics"
    # Untagged: needs a tagged copy.
    make_cbz(dl / "Batman (2016)" / "Batman (2016) #001.cbz")
    # Already tagged correctly: hard link only.
    make_cbz(dl / "Batman (2016) #002.cbz", info=ci_xml("Batman", "2", 2016, cv="1002"))
    # Untagged, loose.
    make_cbz(dl / "Batman 003 (2016).cbz")
    with session_scope() as s:
        prefs.set_many(s, {"comicvine_api_key": "test-key"})
        src = Source(name="Comics", path=str(dl), vertical="comics")
        s.add(src)
        s.commit()
        komga = Library(name="Komga", source_id=src.id, vertical="comics", preset="komga",
                        output_path=str(env["media"] / "comics_komga"), approval_mode=approval, auto_threshold=0.8,
                        options={"pattern": "[{publisher}/]{series} ({start_year})",
                                 "file_pattern": "{series} ({start_year}) #{issue:03}",
                                 "metadata_mode": "when_needed", "write_series_json": True, **opts})
        s.add(komga)
        s.commit()
        return src.id, komga.id, dl


def test_identify_series_first_uses_cache(env, fake_cv):
    local = {"series": "Batman", "issue": "1", "start_year": 2016}
    cv = providers.ComicVine("k")
    c1 = identify.identify(local, cv)
    assert c1[0].external_id == "4000-1001" and c1[0].score >= 0.9
    identify.identify({**local, "issue": "2"}, cv)
    assert fake_cv["search"] == 1  # one search per series, then the cache
    assert fake_cv["issues"] == 2  # both Batman volumes fetched once


def test_comics_pipeline_links_tags_and_series_json(env, fake_cv):
    src_id, lib_id, dl = _setup(env)
    with session_scope() as s:
        res = pipeline.process_source(s, s.get(Source, src_id))
    assert res["total"] == 3

    folder = env["media"] / "comics_komga" / "DC Comics" / "Batman (2016)"
    one, two, three = (folder / f"Batman (2016) #00{n}.cbz" for n in (1, 2, 3))
    assert one.exists() and two.exists() and three.exists()

    # #2 was already tagged right: a hard link, no extra space.
    src2 = dl / "Batman (2016) #002.cbz"
    assert os.stat(src2).st_ino == os.stat(two).st_ino
    # #1 had no tags: its own tagged copy with ComicInfo.xml, and the source is unchanged.
    src1 = dl / "Batman (2016)" / "Batman (2016) #001.cbz"
    assert os.stat(src1).st_ino != os.stat(one).st_ino
    with zipfile.ZipFile(one) as z:
        info = comicinfo.parse(z.read("ComicInfo.xml"))
    assert info["series"] == "Batman" and info["issue"] == "1" and info["cv_issue_id"] == "1001"
    with zipfile.ZipFile(src1) as z:
        assert "ComicInfo.xml" not in z.namelist()

    assert (folder / "series.json").exists()
    with session_scope() as s:
        cols = s.exec(select(Collection)).all()
        assert len(cols) == 1 and cols[0].key == "comicvine:796"
        items = s.exec(select(Item)).all()
        assert {i.collection_id for i in items} == {cols[0].id}
        assert all(i.status == ItemStatus.MATCHED for i in items)
        recs = s.exec(select(LinkRecord).where(LinkRecord.dest_rel.like("%series.json"))).all()
        assert len(recs) == 1 and recs[0].shared
        built = s.exec(select(LinkRecord).where(LinkRecord.kind == "built")).all()
        assert len(built) == 2

        # Ignoring the item that owns series.json hands it to another issue instead of deleting it.
        owner = s.get(Item, recs[0].item_id)
        pipeline.decide(s, owner, EntryState.IGNORED, [lib_id])
    assert (folder / "series.json").exists()
    with session_scope() as s:
        rec = s.exec(select(LinkRecord).where(LinkRecord.dest_rel.like("%series.json"))).one()
        assert rec.item_id != owner.id


def test_link_only_mode_never_copies(env, fake_cv):
    src_id, lib_id, dl = _setup(env, metadata_mode="link")
    with session_scope() as s:
        pipeline.process_source(s, s.get(Source, src_id))
        assert not s.exec(select(LinkRecord).where(LinkRecord.kind == "built")).all()
    one = env["media"] / "comics_komga" / "DC Comics" / "Batman (2016)" / "Batman (2016) #001.cbz"
    assert os.stat(one).st_ino == os.stat(dl / "Batman (2016)" / "Batman (2016) #001.cbz").st_ino


def test_detached_link_is_reported_and_relinked(env, fake_cv):
    src_id, lib_id, dl = _setup(env)
    two = env["media"] / "comics_komga" / "DC Comics" / "Batman (2016)" / "Batman (2016) #002.cbz"
    with session_scope() as s:
        pipeline.process_source(s, s.get(Source, src_id))
    # Another app rewrites the file via temp file + rename: same name, new inode.
    tmp = two.with_suffix(".tmp")
    tmp.write_bytes(two.read_bytes())
    os.replace(tmp, two)
    with session_scope() as s:
        item = s.exec(select(Item).where(Item.source_rel == "Batman (2016) #002.cbz")).one()
        lib = s.get(Library, lib_id)
        entry = s.exec(select(LibraryEntry).where(LibraryEntry.item_id == item.id)).one()
        projector.sync_entry(s, lib, entry, item)
        assert entry.sync_state == SyncState.ERROR and entry.sync_error.startswith(projector.DETACHED_PREFIX)
        projector.relink_entry(s, lib, entry, item)
        assert entry.sync_state == SyncState.SYNCED
    assert os.stat(two).st_ino == os.stat(dl / "Batman (2016) #002.cbz").st_ino


def test_two_files_for_same_issue_is_a_duplicate(env, fake_cv):
    src_id, lib_id, dl = _setup(env)
    make_cbz(dl / "dupes" / "Batman #001 (2016) (Digital).cbz", pages=5)
    with session_scope() as s:
        pipeline.process_source(s, s.get(Source, src_id))
        errors = [e.sync_error for e in s.exec(select(LibraryEntry)).all() if e.sync_state == SyncState.ERROR]
    assert len(errors) == 1 and errors[0].startswith("Duplicate")


def test_rate_limit_keeps_item_new(env, monkeypatch):
    src_id, lib_id, dl = _setup(env)

    def busy(self, name, limit=30):
        raise RetryLater("ComicVine is busy (HTTP 420); will retry")

    monkeypatch.setattr(providers.ComicVine, "search_volumes", busy)
    monkeypatch.setattr(providers.ComicVine, "issue", busy)
    with session_scope() as s:
        pipeline.process_source(s, s.get(Source, src_id))
        items = s.exec(select(Item)).all()
        assert items and all(i.status == ItemStatus.NEW for i in items)
        assert "busy" in items[0].error


def test_no_api_key_leaves_items_unmatched(env, fake_cv):
    from quackaloger.core import prefs

    src_id, lib_id, dl = _setup(env)
    with session_scope() as s:
        prefs.set_many(s, {"comicvine_api_key": ""})
    monkeypatch_env = os.environ.pop("QUACK_COMICVINE_API_KEY", None)
    try:
        with session_scope() as s:
            pipeline.process_source(s, s.get(Source, src_id))
            items = s.exec(select(Item)).all()
            # #2 has embedded tags; nothing is auto-linked without a match.
            assert all(i.status == ItemStatus.UNMATCHED for i in items)
    finally:
        if monkeypatch_env is not None:
            os.environ["QUACK_COMICVINE_API_KEY"] = monkeypatch_env
    assert fake_cv["search"] == 0


def test_budget_raises_when_exhausted():
    from quackaloger.core.ratelimit import Budget, BudgetExhausted

    b = Budget("Test", per_hour=2, min_interval=0)
    b.acquire("x")
    b.acquire("x")
    with pytest.raises(BudgetExhausted):
        b.acquire("x")
    b.acquire("y")  # per resource
    assert BUDGET.provider == "ComicVine"


# -- web -----------------------------------------------------------------------------------------

@pytest.fixture()
def client(env):
    from fastapi.testclient import TestClient

    from quackaloger.web.app import create_app

    with TestClient(create_app()) as c:
        yield c


def test_web_comics_library_and_review(env, fake_cv, client):
    src_id, lib_id, dl = _setup(env, approval=ApprovalMode.MANUAL)
    with session_scope() as s:
        pipeline.process_source(s, s.get(Source, src_id))

    r = client.get("/libraries/new?vertical=comics")
    assert r.status_code == 200 and "Komga" in r.text and "series.json" in r.text

    r = client.get(f"/libraries/{lib_id}")
    assert r.status_code == 200
    assert "Batman (2016)" in r.text and "Add series" in r.text

    with session_scope() as s:
        col = s.exec(select(Collection)).one()
        item = s.exec(select(Item)).first()
    r = client.get(f"/items/{item.id}")
    assert r.status_code == 200 and "Batman" in r.text
    assert "Split into separate books" not in r.text
    r = client.get(f"/items/{item.id}/original")
    assert r.status_code == 200 and "Pages" in r.text

    r = client.post(f"/libraries/{lib_id}/bulk", data={"series_approve": str(col.id)},
                    follow_redirects=False)
    assert r.status_code in (200, 303)
    with session_scope() as s:
        states = {e.state for e in s.exec(select(LibraryEntry)).all()}
    assert states == {EntryState.APPROVED}

    r = client.get("/settings")
    assert r.status_code == 200 and "ComicVine" in r.text
