"""A small persistent cache for metadata provider responses.

Providers call :func:`cached` around network requests. Hits cost no API budget,
which matters for rate-limited catalogs such as ComicVine (200 requests per hour).
Uses its own short session so it can be called from anywhere, including inside a
vertical's ``identify``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlmodel import select

log = logging.getLogger(__name__)

_MISSING = object()


def get(provider: str, key: str, max_age: timedelta) -> Any:
    from quackaloger.db import session_scope
    from quackaloger.models import ProviderCache

    try:
        with session_scope() as s:
            row = s.exec(select(ProviderCache).where(ProviderCache.provider == provider,
                                                     ProviderCache.key == key)).first()
            if row is None:
                return _MISSING
            fetched = row.fetched_at if row.fetched_at.tzinfo else row.fetched_at.replace(tzinfo=UTC)
            if datetime.now(UTC) - fetched > max_age:
                return _MISSING
            return row.value
    except Exception:  # pragma: no cover - cache must never break a lookup
        log.exception("Cache read failed")
        return _MISSING


def put(provider: str, key: str, value: Any) -> None:
    from quackaloger.db import session_scope
    from quackaloger.models import ProviderCache, utcnow

    try:
        with session_scope() as s:
            row = s.exec(select(ProviderCache).where(ProviderCache.provider == provider,
                                                     ProviderCache.key == key)).first()
            if row is None:
                row = ProviderCache(provider=provider, key=key[:500])
            row.value = value
            row.fetched_at = utcnow()
            s.add(row)
            s.commit()
    except Exception:  # pragma: no cover
        log.exception("Cache write failed")


def cached(provider: str, key: str, max_age: timedelta, fetch: Callable[[], Any]) -> Any:
    """Return the cached value for (provider, key), or call *fetch* and store its result.

    ``None`` results are not cached, so a failed request is retried next time.
    """
    hit = get(provider, key, max_age)
    if hit is not _MISSING:
        return hit
    value = fetch()
    if value is not None:
        put(provider, key, value)
    return value


def clear(provider: str | None = None) -> int:
    from quackaloger.db import session_scope
    from quackaloger.models import ProviderCache

    with session_scope() as s:
        q = select(ProviderCache)
        if provider:
            q = q.where(ProviderCache.provider == provider)
        rows = s.exec(q).all()
        for r in rows:
            s.delete(r)
        s.commit()
        return len(rows)
