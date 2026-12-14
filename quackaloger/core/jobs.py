"""A tiny single-worker job queue persisted in the ``job`` table.

One worker keeps file operations and metadata rate limits simple and predictable
(an Unraid box doesn't need ten threads hammering the array). The UI polls job
rows for progress.
"""

from __future__ import annotations

import logging
import queue
import threading
import traceback
from collections.abc import Callable
from dataclasses import dataclass

from sqlmodel import Session, select

from quackaloger.db import session_scope
from quackaloger.models import Job, JobStatus, utcnow

log = logging.getLogger(__name__)

JobFn = Callable[[Session, "JobContext"], str | None]


@dataclass
class JobContext:
    job_id: int

    def progress(self, i: int, total: int, message: str = "") -> None:
        with session_scope() as s:
            job = s.get(Job, self.job_id)
            if job:
                job.progress, job.total = i, total
                if message:
                    job.message = message[:300]
                s.add(job)
                s.commit()

    def say(self, line: str) -> None:
        log.info("[job %s] %s", self.job_id, line)
        with session_scope() as s:
            job = s.get(Job, self.job_id)
            if job:
                job.log = (job.log + f"{utcnow():%H:%M:%S}  {line}\n")[-20000:]
                job.message = line[:300]
                s.add(job)
                s.commit()


class JobRunner:
    def __init__(self) -> None:
        self._q: queue.Queue[tuple[int, JobFn] | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._pending_keys: dict[str, int] = {}

    def start(self) -> None:
        with session_scope() as s:
            # Jobs interrupted by a restart are marked failed, not left "running" forever.
            for job in s.exec(select(Job).where(Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]))).all():
                job.status = JobStatus.FAILED
                job.message = "Interrupted by a restart"
                job.finished_at = utcnow()
                s.add(job)
            s.commit()
        # Anything still queued in memory belongs to a previous app instance and was
        # just marked failed above, so drop it rather than run it against a new database.
        self._drain()
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._loop, name="quack-jobs", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._q.put(None)

    def _drain(self) -> None:
        with self._lock:
            self._pending_keys.clear()
            while True:
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    return

    def submit(self, kind: str, title: str, fn: JobFn, *, dedupe_key: str | None = None,
               source_id: int | None = None, library_id: int | None = None) -> int:
        with self._lock:
            if dedupe_key and dedupe_key in self._pending_keys:
                return self._pending_keys[dedupe_key]
            with session_scope() as s:
                job = Job(kind=kind, title=title, source_id=source_id, library_id=library_id)
                s.add(job)
                s.commit()
                job_id = job.id
            if dedupe_key:
                self._pending_keys[dedupe_key] = job_id
        self._q.put((job_id, fn, dedupe_key))  # type: ignore[arg-type]
        return job_id

    def run_inline(self, kind: str, title: str, fn: JobFn) -> int:
        """Run synchronously (tests, CLI)."""
        with session_scope() as s:
            job = Job(kind=kind, title=title)
            s.add(job)
            s.commit()
            job_id = job.id
        self._execute(job_id, fn)
        return job_id

    def _loop(self) -> None:
        while True:
            entry = self._q.get()
            if entry is None:
                return
            job_id, fn, key = entry  # type: ignore[misc]
            with self._lock:
                if key:
                    self._pending_keys.pop(key, None)
            try:
                self._execute(job_id, fn)
            except Exception:  # noqa: BLE001
                # Never let one bad job (or a database that went away) kill the worker.
                log.error("Job %s could not run: %s", job_id, traceback.format_exc())

    def _execute(self, job_id: int, fn: JobFn) -> None:
        with session_scope() as s:
            job = s.get(Job, job_id)
            if job is None:
                return
            job.status = JobStatus.RUNNING
            job.started_at = utcnow()
            s.add(job)
            s.commit()
        ctx = JobContext(job_id)
        try:
            with session_scope() as s:
                summary = fn(s, ctx)
            status, message = JobStatus.DONE, summary or "Done"
        except Exception as exc:  # noqa: BLE001
            log.error("Job %s failed: %s", job_id, traceback.format_exc())
            status, message = JobStatus.FAILED, f"Failed: {exc}"
        with session_scope() as s:
            job = s.get(Job, job_id)
            job.status = status
            job.message = message[:300]
            job.finished_at = utcnow()
            if status == JobStatus.FAILED:
                job.log += traceback.format_exc()[-4000:]
            s.add(job)
            s.commit()


runner = JobRunner()


# ---------------------------------------------------------------------------
# Job factories used by routes, watcher and scheduler
# ---------------------------------------------------------------------------

def submit_source_scan(source_id: int, reason: str = "Manual scan") -> int:
    from quackaloger.core import pipeline
    from quackaloger.models import Source

    with session_scope() as s:
        src = s.get(Source, source_id)
        name = src.name if src else f"source {source_id}"

    def fn(session: Session, ctx: JobContext) -> str:
        source = session.get(Source, source_id)
        if source is None:
            return "Source was deleted"
        res = pipeline.process_source(session, source, ctx.progress, ctx.say)
        return (f"{res['total']} found, {len(res['to_identify'])} identified"
                + (f", {res['waiting']} still downloading" if res["waiting"] else ""))

    return runner.submit("scan", f"{reason}: {name}", fn, dedupe_key=f"scan:{source_id}", source_id=source_id)


def submit_library_sync(library_id: int, reason: str = "Sync") -> int:
    from quackaloger.core import pipeline, projector
    from quackaloger.models import Item, Library

    with session_scope() as s:
        lib = s.get(Library, library_id)
        name = lib.name if lib else f"library {library_id}"

    def fn(session: Session, ctx: JobContext) -> str:
        lib = session.get(Library, library_id)
        if lib is None:
            return "Library was deleted"
        for item in session.exec(select(Item).where(Item.source_id == lib.source_id)).all():
            pipeline.ensure_entries(session, item, [lib])
        session.commit()
        r = projector.sync_library(session, lib, progress=ctx.progress)
        return f"{r.created} linked, {r.removed} removed, {r.unchanged} unchanged, {len(r.errors)} problems"

    return runner.submit("sync", f"{reason}: {name}", fn, dedupe_key=f"sync:{library_id}", library_id=library_id)


def submit_identify(item_ids: list[int], title: str) -> int:
    from quackaloger.core import pipeline
    from quackaloger.models import Item

    def fn(session: Session, ctx: JobContext) -> str:
        for i, iid in enumerate(item_ids, start=1):
            item = session.get(Item, iid)
            if not item:
                continue
            ctx.progress(i, len(item_ids), item.title)
            pipeline.identify_item(session, item)
            pipeline.ensure_entries(session, item)
            session.commit()
            pipeline.resync_item(session, item)
        return f"Re-identified {len(item_ids)}"

    return runner.submit("identify", title, fn)


def submit_ask_ai(item_ids: list[int], title: str) -> int:
    """Ask the AI helper about each item, then match again with its hints."""
    from quackaloger.core import pipeline
    from quackaloger.core import prefs as prefs_mod
    from quackaloger.models import Item

    def fn(session: Session, ctx: JobContext) -> str:
        prefs = prefs_mod.get_all(session)
        asked = 0
        for i, iid in enumerate(item_ids, start=1):
            item = session.get(Item, iid)
            if not item:
                continue
            ctx.progress(i, len(item_ids), item.title)
            if pipeline.ask_ai(session, item, prefs):
                asked += 1
            pipeline.identify_item(session, item, prefs, use_ai=False)
            pipeline.ensure_entries(session, item)
            session.commit()
            pipeline.resync_item(session, item)
        failed = len(item_ids) - asked
        return f"Asked AI about {asked}" + (f", {failed} failed (see Activity)" if failed else "")

    return runner.submit("identify", title, fn)
