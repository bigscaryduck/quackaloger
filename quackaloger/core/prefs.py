"""User preferences stored in the database (editable on the Settings page)."""

from __future__ import annotations

from typing import Any

from sqlmodel import Session, select

from quackaloger.models import Preference

DEFAULTS: dict[str, Any] = {
    "audible_region": "us",
    "use_audnexus": True,
    "request_delay": 0.4,
    #: Seconds a book's files must be unchanged before it is identified (download settling).
    "settle_seconds": 120,
    #: Minimum score for an automatic match to be kept at all.
    "min_match_score": 0.5,
    "watch_debounce_seconds": 20,
    #: ComicVine API key (comics). QUACK_COMICVINE_API_KEY works too.
    "comicvine_api_key": "",
}


def get_all(session: Session) -> dict[str, Any]:
    out = dict(DEFAULTS)
    for row in session.exec(select(Preference)).all():
        out[row.key] = row.value
    return out


def set_many(session: Session, values: dict[str, Any]) -> None:
    for key, value in values.items():
        row = session.get(Preference, key)
        if row is None:
            session.add(Preference(key=key, value=value))
        else:
            row.value = value
            session.add(row)
    session.commit()
