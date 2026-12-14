"""Activity feed helpers."""

from __future__ import annotations

import logging

from sqlmodel import Session

from quackaloger.models import Event

log = logging.getLogger("quackaloger")


def record(session: Session, message: str, *, level: str = "info", item_id: int | None = None,
           library_id: int | None = None, source_id: int | None = None, commit: bool = False) -> None:
    getattr(log, "warning" if level == "warn" else level if level in ("info", "error") else "info")(message)
    session.add(Event(message=message, level=level, item_id=item_id, library_id=library_id, source_id=source_id))
    if commit:
        session.commit()
