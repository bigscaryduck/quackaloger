"""Stopping background work, and removing a download folder in any state."""

from __future__ import annotations

import threading
import time

import pytest
from sqlmodel import select

from quackaloger.core import jobs, pipeline
from quackaloger.db import session_scope
from quackaloger.models import Collection, Event, Item, ItemFile, Job, Source
from tests.test_web import _wait_jobs, client  # noqa: F401  (fixture)


def _add_source(path, vertical="audiobooks", n=3) -> int:
    with session_scope() as s:
        src = Source(name="Downloads", path=str(path), vertical=vertical)
        s.add(src)
        s.commit()
        for i in range(n):
            item = Item(source_id=src.id, vertical=vertical, key=f"k{i}", source_rel=f"r{i}", title=f"T{i}")
            s.add(item)
            s.flush()
            s.add(ItemFile(item_id=item.id, rel_path=f"r{i}/a.mp3"))
        s.commit()
        return src.id


@pytest.mark.parametrize("vertical", ["audiobooks", "comics"])
def test_delete_folder(client, env, vertical):  # noqa: F811
    sid = _add_source(env["downloads"], vertical)
    if vertical == "comics":
        with session_scope() as s:
            s.add(Collection(source_id=sid, vertical="comics", key="guess:x", title="X"))
            s.commit()
    r = client.post(f"/sources/{sid}/delete", follow_redirects=False)
    assert r.status_code == 303
    with session_scope() as s:
        for model in (Source, Item, ItemFile, Collection):
            assert s.exec(select(model)).first() is None, model


@pytest.fixture()
def slow_scan(monkeypatch):
    """A scan that goes on until it is stopped, reporting progress like the real ones."""
    from quackaloger.core.verticals import get_vertical

    started = threading.Event()

    def scan(root, progress=None, layout=None):
        for i in range(1, 2000):
            progress(i, 2000, f"file {i}")
            started.set()
            time.sleep(0.01)
        return []

    monkeypatch.setattr(get_vertical("audiobooks"), "scan", scan)
    return started


def _job(job_id) -> Job:
    with session_scope() as s:
        return s.get(Job, job_id)


def test_stop_running_scan(client, env, slow_scan):  # noqa: F811
    sid = _add_source(env["downloads"])
    first = jobs.submit_source_scan(sid)
    assert slow_scan.wait(5)
    queued = jobs.submit_source_scan(sid)
    assert queued != first
    assert "Stop scan" in client.get("/sources").text
    assert f"/activity/jobs/{first}/stop" in client.get("/activity/live").text

    assert client.post(f"/sources/{sid}/stop", follow_redirects=False).status_code == 303
    _wait_jobs()
    assert (_job(first).status, _job(queued).status) == ("cancelled", "cancelled")
    assert "Scan now" in client.get("/sources").text
    assert "Stopped" in client.get("/activity").text

    # A stopped scan must not block the next one.
    slow_scan.clear()
    again = jobs.submit_source_scan(sid)
    assert again not in (first, queued) and slow_scan.wait(5)
    r = client.post(f"/activity/jobs/{again}/stop", headers={"HX-Request": "true"})
    assert "jobs-started" in r.headers["HX-Trigger"]
    _wait_jobs()
    assert _job(again).status == "cancelled"


def test_delete_folder_while_scanning(client, env, slow_scan):  # noqa: F811
    sid = _add_source(env["downloads"])
    jobs.submit_source_scan(sid)
    assert slow_scan.wait(5)
    jobs.submit_source_scan(sid)
    r = client.post(f"/sources/{sid}/delete", follow_redirects=False)
    assert r.status_code == 303
    with session_scope() as s:
        assert s.get(Source, sid) is None
        assert s.exec(select(Item)).first() is None
    _wait_jobs()


def test_stopped_scan_waits_for_its_schedule(client, env, slow_scan, monkeypatch):  # noqa: F811
    from quackaloger.core.background import background

    submitted = []
    sid = _add_source(env["downloads"])
    jobs.submit_source_scan(sid)
    assert slow_scan.wait(5)
    jobs.runner.cancel_source(sid)
    _wait_jobs()
    monkeypatch.setattr(jobs, "submit_source_scan", lambda *a: submitted.append(a))
    background._tick()
    assert submitted == []


def test_stop_while_saving_scan_results(env, no_network):
    """The checkpoint inside the write transaction rolls the half-saved scan back."""
    from tests.fixtures import build_downloads

    build_downloads(env["downloads"])
    sid = _add_source(env["downloads"], n=0)
    calls = []

    def check():
        calls.append(1)
        if len(calls) == 2:
            raise jobs.JobCancelled

    job = jobs.runner.run_inline(
        "scan", "t", lambda s, ctx: pipeline.process_source(s, s.get(Source, sid), ctx.progress, ctx.say, check))
    assert _job(job).status == "cancelled"
    with session_scope() as s:
        assert s.exec(select(Item)).first() is None


def test_stopped_sync_keeps_records_of_created_files(env, no_network, monkeypatch):
    from quackaloger.core import projector
    from quackaloger.models import EntryState, Library, LibraryEntry, LinkRecord
    from tests.fixtures import build_downloads

    build_downloads(env["downloads"])
    sid = _add_source(env["downloads"], n=0)
    out = env["media"] / "abs"
    with session_scope() as s:
        lib = Library(name="L", source_id=sid, output_path=str(out), approval_mode="manual")
        s.add(lib)
        s.commit()
        pipeline.process_source(s, s.get(Source, sid))
        for e in s.exec(select(LibraryEntry)).all():
            e.state = EntryState.APPROVED
            s.add(e)
        s.commit()
        clock = iter(range(1, 1000))
        monkeypatch.setattr(projector.time, "monotonic", lambda: next(clock))

        def progress(i, total, message):
            if i == 3:
                raise jobs.JobCancelled

        with pytest.raises(jobs.JobCancelled):
            projector.sync_library(s, lib, progress=progress)
    on_disk = {p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()}
    with session_scope() as s:
        assert on_disk and on_disk == {r.dest_rel for r in s.exec(select(LinkRecord)).all()}


def test_removed_folder_leaves_no_dangling_history(client, env):  # noqa: F811
    sid = _add_source(env["downloads"])
    with session_scope() as s:
        item = s.exec(select(Item)).first()
        s.add(Event(message="Found it", item_id=item.id, source_id=sid))
        s.commit()
    client.post(f"/sources/{sid}/delete")
    with session_scope() as s:
        ev = s.exec(select(Event)).one()
        assert (ev.item_id, ev.source_id) == (None, None)
