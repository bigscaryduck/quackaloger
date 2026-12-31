"""Folder watchers and the periodic scheduler.

* Each enabled source with ``watch`` on gets a watchfiles watcher (polling by default,
  because Unraid user shares drop inotify events). Changes are debounced and turn
  into one scan job.
* APScheduler runs a full rescan per source every ``scan_interval_minutes`` and a
  short follow-up scan while downloads are still settling.
"""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import func
from sqlmodel import select

from quackaloger.config import get_settings
from quackaloger.core import jobs
from quackaloger.core import prefs as prefs_mod
from quackaloger.db import session_scope
from quackaloger.models import Item, ItemStatus, Job, JobStatus, Source

log = logging.getLogger(__name__)


class _SourceWatcher:
    def __init__(self, source_id: int, path: str, debounce: float) -> None:
        self.source_id = source_id
        self.path = path
        self.debounce = debounce
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name=f"quack-watch-{source_id}", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _run(self) -> None:
        from watchfiles import watch

        settings = get_settings()
        try:
            for changes in watch(self.path, stop_event=self.stop_event, debounce=int(self.debounce * 1000),
                                 force_polling=settings.watch_polling, poll_delay_ms=5000,
                                 recursive=True, raise_interrupt=False):
                relevant = [p for _, p in changes if "/." not in p and ".quackaloger" not in p]
                if relevant:
                    log.info("Change detected in %s (%d paths)", self.path, len(relevant))
                    jobs.submit_source_scan(self.source_id, "New files")
        except Exception:  # pragma: no cover - keep the app alive if a share disappears
            log.exception("Watcher for %s stopped", self.path)


class Background:
    def __init__(self) -> None:
        self.scheduler = BackgroundScheduler(timezone="UTC")
        self.watchers: dict[int, _SourceWatcher] = {}
        self._lock = threading.Lock()

    def start(self) -> None:
        self.scheduler.start()
        self.scheduler.add_job(self._tick, "interval", minutes=1, id="tick", next_run_time=datetime.now(UTC)
                               + timedelta(seconds=15), max_instances=1, coalesce=True)
        self.reload()

    def shutdown(self) -> None:
        for w in self.watchers.values():
            w.stop_event.set()
        self.scheduler.shutdown(wait=False)

    def reload(self) -> None:
        """(Re)start watchers to match the sources table."""
        with self._lock, session_scope() as s:
            prefs = prefs_mod.get_all(s)
            sources = s.exec(select(Source)).all()
            wanted = {src.id: src for src in sources if src.enabled and src.watch}
            for sid in list(self.watchers):
                w = self.watchers[sid]
                if sid not in wanted or wanted[sid].path != w.path:
                    w.stop_event.set()
                    del self.watchers[sid]
            for sid, src in wanted.items():
                if sid not in self.watchers:
                    w = _SourceWatcher(sid, src.path, float(prefs.get("watch_debounce_seconds", 20)))
                    self.watchers[sid] = w
                    w.start()

    def _tick(self) -> None:
        """Every minute: run due scheduled scans and re-check settling downloads."""
        now = datetime.now(UTC)
        with session_scope() as s:
            prefs = prefs_mod.get_all(s)
            settle = int(prefs.get("settle_seconds", 120))
            for src in s.exec(select(Source).where(Source.enabled == True)).all():  # noqa: E712
                # A scan the user stopped counts, or it would be back within a minute.
                stopped = s.exec(select(func.max(Job.finished_at)).where(
                    Job.source_id == src.id, Job.kind == "scan", Job.status == JobStatus.CANCELLED)).one()
                times = [t if t.tzinfo else t.replace(tzinfo=UTC) for t in (src.last_scan_at, stopped) if t]
                last = max(times, default=None)
                due = src.scan_interval_minutes > 0 and (last is None or now - last >= timedelta(minutes=src.scan_interval_minutes))
                waiting = s.exec(select(Item.id).where(Item.source_id == src.id, Item.status == ItemStatus.WAITING)).first()
                recheck = waiting is not None and last is not None and now - last >= timedelta(seconds=settle)
                if due:
                    jobs.submit_source_scan(src.id, "Scheduled scan")
                elif recheck:
                    jobs.submit_source_scan(src.id, "Download finished check")


background = Background()
