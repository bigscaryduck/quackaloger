"""A tiny single-worker job queue persisted in the ``job`` table.

One worker keeps file operations and metadata rate limits simple and predictable
(an Unraid box doesn't need ten threads hammering the array). The UI polls job
rows for progress.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from sqlalchemy import update
from sqlmodel import Session, select

from quackaloger.db import session_scope
from quackaloger.models import Job, JobStatus, utcnow

log = logging.getLogger(__name__)

JobFn = Callable[[Session, "JobContext"], str | None]


#: Progress is written at most this often, so big folders don't cost one commit per file.
PROGRESS_EVERY_S = 0.4


class JobCancelled(Exception):
    """Raised inside a job, at its next checkpoint, after the user stopped it."""


@dataclass
class JobContext:
    job_id: int
    cancel: threading.Event = field(default_factory=threading.Event)
    _last_write: float = 0.0

    def check(self) -> None:
        """Checkpoint: raises if the user stopped this job. Never touches the database."""
        if self.cancel.is_set():
            raise JobCancelled

    def progress(self, i: int, total: int, message: str = "") -> None:
        self.check()
        now = time.monotonic()
        if now - self._last_write < PROGRESS_EVERY_S and not (total and i in (1, total)):
            return
        self._last_write = now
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
        #: Jobs not finished yet: job id -> (source id, stop flag).
        self._live: dict[int, tuple[int | None, threading.Event]] = {}
        self._running: int | None = None
        #: Sources being removed: their jobs are stopped instead of started.
        self._held: set[int] = set()
        self._idle = threading.Condition(self._lock)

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
            self._live.clear()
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
            self._live[job_id] = (source_id, threading.Event())
            if dedupe_key:
                self._pending_keys[dedupe_key] = job_id
        self._q.put((job_id, fn, dedupe_key))  # type: ignore[arg-type]
        return job_id

    def cancel(self, job_id: int) -> bool:
        """Stop a job. Queued jobs never start; a running one ends at its next checkpoint."""
        with self._lock:
            live = self._live.get(job_id)
            if live is None:
                return False
            live[1].set()
            # A new request for the same work must not be folded into the stopped job.
            self._pending_keys = {k: v for k, v in self._pending_keys.items() if v != job_id}
        with session_scope() as s:
            s.exec(update(Job).where(Job.id == job_id, Job.status == JobStatus.QUEUED)
                   .values(status=JobStatus.CANCELLED, message="Stopped", finished_at=utcnow()))
            s.exec(update(Job).where(Job.id == job_id, Job.status == JobStatus.RUNNING)
                   .values(message="Stopping"))
            s.commit()
        return True

    def cancel_source(self, source_id: int) -> int:
        """Stop everything queued or running for one source. Returns how many jobs."""
        with self._lock:
            ids = [jid for jid, (sid, _) in self._live.items() if sid == source_id]
            for jid in ids:
                self._live[jid][1].set()
        return sum(self.cancel(jid) for jid in ids)

    @contextmanager
    def hold_source(self, source_id: int, timeout: float = 30.0) -> Iterator[bool]:
        """Stop a source's jobs and keep new ones from starting inside the block.

        Yields False if the running job did not reach a checkpoint within *timeout*.
        """
        with self._lock:
            self._held.add(source_id)
        try:
            self.cancel_source(source_id)
            with self._idle:
                idle = self._idle.wait_for(lambda: self._running_source() != source_id, timeout)
            yield idle
        finally:
            with self._lock:
                self._held.discard(source_id)

    def _running_source(self) -> int | None:
        live = self._live.get(self._running) if self._running is not None else None
        return live[0] if live else None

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
        with self._lock:
            source_id, cancel = self._live.setdefault(job_id, (None, threading.Event()))
            if source_id in self._held:
                cancel.set()
            self._running = job_id
        try:
            self._run(job_id, fn, cancel)
        finally:
            with self._idle:
                self._running = None
                self._live.pop(job_id, None)
                self._idle.notify_all()

    def _run(self, job_id: int, fn: JobFn, cancel: threading.Event) -> None:
        with session_scope() as s:
            job = s.get(Job, job_id)
            if job is None or job.status == JobStatus.CANCELLED:
                return
            job.status = JobStatus.RUNNING
            job.started_at = utcnow()
            s.add(job)
            s.commit()
        ctx = JobContext(job_id, cancel)
        error = ""
        try:
            ctx.check()
            with session_scope() as s:
                summary = fn(s, ctx)
            status, message = JobStatus.DONE, summary or "Done"
        except JobCancelled:
            log.info("[job %s] stopped", job_id)
            status, message = JobStatus.CANCELLED, "Stopped"
        except Exception as exc:  # noqa: BLE001
            error = traceback.format_exc()
            log.error("Job %s failed: %s", job_id, error)
            status, message = JobStatus.FAILED, f"Failed: {exc}"
        with session_scope() as s:
            job = s.get(Job, job_id)
            job.status = status
            job.message = message[:300]
            job.finished_at = utcnow()
            job.log += error[-4000:]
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
        res = pipeline.process_source(session, source, ctx.progress, ctx.say, ctx.check)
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


def _source_of(item_ids: list[int]) -> int | None:
    """Items submitted together always come from one source."""
    from quackaloger.models import Item

    with session_scope() as s:
        item = s.get(Item, item_ids[0]) if item_ids else None
        return item.source_id if item else None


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

    return runner.submit("identify", title, fn, source_id=_source_of(item_ids))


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

    return runner.submit("identify", title, fn, source_id=_source_of(item_ids))
