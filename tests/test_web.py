"""Smoke-test every page and the main flows through the HTTP layer."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from quackaloger.db import session_scope
from quackaloger.models import EntryState, Item, Library, LibraryEntry
from tests.fixtures import build_downloads
from tests.test_pipeline import fake_audible  # noqa: F401  (fixture)


@pytest.fixture()
def client(env):
    from quackaloger.web.app import create_app

    with TestClient(create_app()) as c:
        yield c


def _wait_jobs():
    import time

    from quackaloger.models import Job

    for _ in range(200):
        with session_scope() as s:
            if not s.exec(select(Job).where(Job.status.in_(["queued", "running"]))).first():
                return
        time.sleep(0.05)
    raise AssertionError("jobs did not finish")


def test_empty_dashboard_shows_onboarding(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "Audiobookshelf library" in r.text and "Komga comics library" in r.text


def test_create_library_scan_review_and_fix(client, env, fake_audible):  # noqa: F811
    build_downloads(env["downloads"])
    r = client.post("/libraries", data={
        "vertical": "audiobooks", "name": "Audiobookshelf", "new_source_path": str(env["downloads"]),
        "preset": "audiobookshelf", "output_path": str(env["media"] / "audiobooks_abs"), "link_mode": "hardlink",
        "approval_mode": "auto", "auto_threshold": "85", "pattern": "", "write_opf": "on", "link_cover": "on",
        "on_source_removed": "keep",
    }, follow_redirects=False)
    assert r.status_code == 303, r.text
    _wait_jobs()
    with session_scope() as s:
        lib = s.exec(select(Library)).one()
        assert lib.preflight_ok is True
    page = client.get(f"/libraries/{lib.id}")
    assert page.status_code == 200
    assert "To review" in page.text and "Leviathan Wakes" in page.text

    for tab in ("review", "library", "problems", "downloading", "ignored"):
        assert client.get(f"/libraries/{lib.id}?tab={tab}").status_code == 200
    assert "Book Orbit setup" not in page.text  # only for Book Orbit libraries
    assert client.get(f"/libraries/{lib.id}?tab=review&q=caliban", headers={"HX-Request": "true",
                                                                        "HX-Target": "item-list"}).status_code == 200

    with session_scope() as s:
        lev = s.exec(select(Item).where(Item.title == "Leviathan Wakes")).one()
    item_page = client.get(f"/items/{lev.id}")
    assert item_page.status_code == 200 and "Is this the right book?" in item_page.text
    assert client.get(f"/items/{lev.id}/cover").status_code == 200

    # Fix details and add.
    r = client.post(f"/items/{lev.id}/metadata", data={
        "title": "Leviathan Wakes", "authors": "James S. A. Corey", "narrators": "Jefferson Mays",
        "series": "The Expanse", "sequence": "1", "approve": "1"}, follow_redirects=False)
    assert r.status_code == 303
    book = env["media"] / "audiobooks_abs" / "James S. A. Corey" / "The Expanse" / "Book 1 - Leviathan Wakes {Jefferson Mays}"
    assert book.is_dir() and any(book.glob("*.mp3"))

    # One-click row action via HTMX.
    with session_scope() as s:
        caliban = s.exec(select(Item).where(Item.title == "Caliban's War")).one()
    r = client.post(f"/libraries/{lib.id}/items/{caliban.id}/ignore", headers={"HX-Request": "true"})
    assert r.status_code == 200 and "toast" in r.headers.get("HX-Trigger", "")
    with session_scope() as s:
        e = s.exec(select(LibraryEntry).where(LibraryEntry.item_id == caliban.id)).one()
        assert e.state == EntryState.IGNORED

    # Bulk approve everything left in review.
    r = client.post(f"/libraries/{lib.id}/bulk", data={"action": "approve", "all_in_tab": "1", "tab": "review"},
                    follow_redirects=False)
    assert r.status_code == 303

    # Bulk "look up again" queues an identify job for the whole tab.
    r = client.post(f"/libraries/{lib.id}/bulk", data={"action": "reidentify", "all_in_tab": "1", "tab": "library"},
                    follow_redirects=False)
    assert r.status_code == 303
    with session_scope() as s:
        from quackaloger.models import Job
        assert s.exec(select(Job).where(Job.kind == "identify")).first() is not None

    for url in ("/", "/sources", "/activity", "/settings", f"/libraries/{lib.id}/settings", "/libraries/new",
                "/activity/live", "/healthz"):
        assert client.get(url).status_code == 200, url


def test_form_validation_and_ui_helpers(client, env):
    r = client.post("/libraries", data={"vertical": "audiobooks", "name": "", "preset": "bookorbit",
                                        "output_path": "relative/path", "pattern": "{author}/{nope}"})
    assert r.status_code == 422
    assert "Give the library a name" in r.text and "Unknown token" in r.text

    r = client.get(f"/ui/browse?path={env['data']}&target=x")
    assert r.status_code == 200 and "downloads" in r.text
    r = client.get("/ui/browse?path=/etc&target=x")  # outside browse roots -> roots list
    assert "passwd" not in r.text
    r = client.post("/ui/preflight", data={"new_source_path": str(env["downloads"]),
                                           "output_path": str(env["media"] / "x"), "link_mode": "hardlink"})
    assert r.status_code == 200 and "Looks good" in r.text
    r = client.post("/ui/pattern-preview", data={"preset": "bookorbit", "pattern": "{author}/[{series} {sequence:02} - ]{title}"})
    assert "Brandon Sanderson/Mistborn 01 - The Final Empire" in r.text


def test_job_bar_reports_finished_jobs_for_live_refresh(client, env):
    from quackaloger.db import session_scope
    from quackaloger.models import Job

    page = client.get("/")
    assert 'data-last-job-done="0"' in page.text
    assert "data-live" in page.text
    with session_scope() as s:
        s.add(Job(kind="scan", title="Scan", status="done"))
        s.commit()
    live = client.get("/activity/live")
    assert 'data-last-job-done="1"' in live.text


def test_review_shows_original_files_and_tag_modal(client, env, fake_audible):  # noqa: F811
    build_downloads(env["downloads"])
    r = client.post("/libraries", data={
        "vertical": "audiobooks", "name": "Orbit", "new_source_path": str(env["downloads"]),
        "preset": "bookorbit", "output_path": str(env["media"] / "orbit"), "link_mode": "hardlink",
        "approval_mode": "manual", "auto_threshold": "90", "pattern": "", "write_opf": "on",
        "on_source_removed": "keep",
    }, follow_redirects=False)
    assert r.status_code == 303, r.text
    _wait_jobs()
    with session_scope() as s:
        lib = s.exec(select(Library)).one()
        item = s.exec(select(Item).where(Item.title == "The Final Empire")).one()

    page = client.get(f"/libraries/{lib.id}?tab=review")
    assert ">Original<" in page.text and "Goes to" not in page.text
    assert "Book Orbit setup" in page.text and "Swap the order" in page.text
    assert client.post(f"/libraries/{lib.id}/hide-tip", follow_redirects=False).status_code == 303
    assert "Book Orbit setup" not in client.get(f"/libraries/{lib.id}?tab=review").text
    with session_scope() as s:
        assert s.get(Library, lib.id).options["ui_tip_hidden"] is True
    assert item.source_rel in page.text
    assert f'hx-get="/items/{item.id}/original"' in page.text

    modal = client.get(f"/items/{item.id}/original")
    assert modal.status_code == 200
    assert "What Quackaloger read" in modal.text
    assert "TALB" in modal.text  # raw tag keys are shown
    assert "Length" in modal.text

    assert "Library folder" in client.get(f"/libraries/{lib.id}?tab=library").text


def test_look_up_again_from_review(client, env, fake_audible):  # noqa: F811
    from quackaloger.models import Job

    build_downloads(env["downloads"])
    r = client.post("/libraries", data={
        "vertical": "audiobooks", "name": "Orbit", "new_source_path": str(env["downloads"]),
        "preset": "bookorbit", "output_path": str(env["media"] / "orbit"), "link_mode": "hardlink",
        "approval_mode": "manual", "auto_threshold": "90", "pattern": "", "on_source_removed": "keep",
    }, follow_redirects=False)
    assert r.status_code == 303
    _wait_jobs()
    with session_scope() as s:
        lib = s.exec(select(Library)).one()
        item = s.exec(select(Item).where(Item.title == "The Final Empire")).one()

    page = client.get(f"/libraries/{lib.id}?tab=review")
    assert "Look up all again" in page.text
    assert f"/items/{item.id}/reidentify" in page.text

    r = client.post(f"/libraries/{lib.id}/items/{item.id}/reidentify", headers={"HX-Request": "true"})
    assert r.status_code == 200 and "jobs-started" in r.headers["HX-Trigger"]
    _wait_jobs()

    r = client.post(f"/libraries/{lib.id}/bulk", data={"action": "reidentify", "all_in_tab": "1", "tab": "review"},
                    follow_redirects=False)
    assert r.status_code == 303
    _wait_jobs()
    with session_scope() as s:
        assert len(s.exec(select(Job).where(Job.kind == "identify")).all()) == 2


def test_item_page_offers_split_and_merge(client, env, fake_audible):  # noqa: F811
    from tests.audio import make_mp3

    folder = env["downloads"] / "Two Short Books"
    make_mp3(folder / "First Story.mp3", seconds=1, album="Collection")
    make_mp3(folder / "Second Story.mp3", seconds=1, album="Collection")
    r = client.post("/libraries", data={
        "vertical": "audiobooks", "name": "ABS", "new_source_path": str(env["downloads"]),
        "preset": "audiobookshelf", "output_path": str(env["media"] / "abs"), "link_mode": "hardlink",
        "approval_mode": "manual", "auto_threshold": "90", "pattern": "", "on_source_removed": "keep",
    }, follow_redirects=False)
    assert r.status_code == 303
    _wait_jobs()
    with session_scope() as s:
        item = s.exec(select(Item)).one()
    page = client.get(f"/items/{item.id}")
    assert "Split into separate books" in page.text and "Merge into one book" not in page.text

    r = client.post(f"/items/{item.id}/layout", data={"mode": "split", "back": "/"}, follow_redirects=False)
    assert r.status_code == 303
    _wait_jobs()
    with session_scope() as s:
        items = s.exec(select(Item)).all()
    assert len(items) == 2
    page = client.get(f"/items/{items[0].id}")
    assert "Merge into one book" in page.text and "Use automatic detection" in page.text


def test_settings_save_ai_key_masked_and_ask_ai(client, env, fake_audible, monkeypatch):  # noqa: F811
    from quackaloger import ai
    from tests.test_ai import FakeProvider

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    page = client.get("/settings")
    assert "AI helper" in page.text and "Paste your key" in page.text
    r = client.post("/settings", data={"audible_region": "us", "settle_seconds": "0", "ai_provider": "claude",
                                       "ai_api_key": "sk-ant-secret-WXYZ", "ai_model": "claude-haiku-5-5",
                                       "ai_threshold": "70", "ai_daily_limit": "50"}, follow_redirects=False)
    assert r.status_code == 303
    page = client.get("/settings")
    assert "sk-ant-secret" not in page.text and "…WXYZ" in page.text
    assert 'value="claude-haiku-5-5" selected' in page.text
    # Saving again with a blank key keeps the saved one.
    client.post("/settings", data={"audible_region": "us", "settle_seconds": "0", "ai_provider": "claude",
                                   "ai_api_key": ""})
    with session_scope() as s:
        from quackaloger.core import prefs as prefs_mod

        assert prefs_mod.get_all(s)["ai_api_key"] == "sk-ant-secret-WXYZ"

    fake = FakeProvider()
    monkeypatch.setattr(ai, "_override", fake)
    build_downloads(env["downloads"])
    client.post("/libraries", data={
        "vertical": "audiobooks", "name": "ABS", "new_source_path": str(env["downloads"]),
        "preset": "audiobookshelf", "output_path": str(env["media"] / "abs"), "link_mode": "hardlink",
        "approval_mode": "manual", "auto_threshold": "85", "pattern": "", "on_source_removed": "keep",
    })
    _wait_jobs()
    with session_scope() as s:
        item = s.exec(select(Item)).first()
        lib = s.exec(select(Library)).one()
    assert "Ask AI" in client.get(f"/items/{item.id}").text
    lib_page = client.get(f"/libraries/{lib.id}?tab=review").text
    assert "Look up again" in lib_page, lib_page[-3000:]
    assert 'value="ask_ai"' in lib_page
    r = client.post(f"/items/{item.id}/ask-ai", follow_redirects=False)
    assert r.status_code == 303
    _wait_jobs()
    assert len(fake.calls) == 1
    page = client.get(f"/items/{item.id}")
    assert "AI suggestion" in page.text and "Folder code matches" in page.text


def test_version_endpoint_and_build_label(client, monkeypatch):
    import quackaloger

    r = client.get("/version").json()
    assert r["version"] == quackaloger.__version__
    assert client.get("/healthz").json()["ok"] is True

    monkeypatch.setattr(quackaloger, "COMMIT", "abc1234")
    monkeypatch.setattr(quackaloger, "BUILD_DATE", "2026-12-14T17:52:03.000Z")
    info = quackaloger.build_info()
    assert info["label"] == f"v{quackaloger.__version__} · abc1234 · Dec 14 2026 17:52 UTC"
    assert "Version" in client.get("/settings").text
