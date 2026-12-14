"""Audiobook metadata providers.

* **Audible catalog** (public, no auth): search + full details in one call.
* **Audnexus** (community API): lookup by ASIN, used as a fallback / enricher.

Both return :class:`MatchCandidate` with ``data`` in the audiobook field shape:
title, subtitle, authors, narrators, series, sequence, year, publisher,
description, genres, asin, isbn, language, runtime_min.

New providers (AudiobookDB, Libex/AudiMeta, Hardcover, Google Books ...) only need
``search`` / ``get`` with the same output.
"""

from __future__ import annotations

import html
import logging
import re
import threading
import time
from typing import Any

import httpx

from quackaloger.core.verticals import MatchCandidate
from quackaloger.verticals.audiobooks.parsing import normalize_sequence

log = logging.getLogger(__name__)

AUDIBLE_TLDS = {
    "us": "com", "uk": "co.uk", "ca": "ca", "au": "com.au", "de": "de", "fr": "fr",
    "it": "it", "es": "es", "in": "in", "jp": "co.jp",
}
RESPONSE_GROUPS = "contributors,series,product_desc,product_attrs,product_extended_attrs,media,category_ladders"
USER_AGENT = "Quackaloger/2 (+https://github.com/bigscaryduck/quackaloger)"


class _RateLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self, delay: float) -> None:
        with self._lock:
            now = time.monotonic()
            sleep = self._last + delay - now
            if sleep > 0:
                time.sleep(sleep)
            self._last = time.monotonic()


_audible_rl = _RateLimiter()
_audnexus_rl = _RateLimiter()


def _client() -> httpx.Client:
    return httpx.Client(timeout=15.0, headers={"User-Agent": USER_AGENT}, follow_redirects=True)


def _get_json(url: str, params: dict, limiter: _RateLimiter, delay: float) -> dict | None:
    for attempt in range(3):
        limiter.wait(delay)
        try:
            with _client() as c:
                r = c.get(url, params=params)
            if r.status_code == 404:
                return None
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(1.5 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        except (httpx.HTTPError, ValueError) as exc:
            log.info("Metadata request failed (%s): %s", url, exc)
            time.sleep(0.5 * (attempt + 1))
    return None


def _strip_html(text: str | None) -> str:
    if not text:
        return ""
    text = re.sub(r"<br\s*/?>|</p>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\n{3,}", "\n\n", html.unescape(text)).strip()


# ---------------------------------------------------------------------------
# Audible catalog
# ---------------------------------------------------------------------------

class AudibleProvider:
    id = "audible"
    label = "Audible"

    def __init__(self, region: str = "us", delay: float = 0.4) -> None:
        self.region = region if region in AUDIBLE_TLDS else "us"
        self.delay = delay

    @property
    def base(self) -> str:
        return f"https://api.audible.{AUDIBLE_TLDS[self.region]}/1.0/catalog/products"

    def search(self, title: str = "", author: str = "", keywords: str = "", limit: int = 10) -> list[MatchCandidate]:
        params: dict[str, Any] = {
            "num_results": str(limit), "products_sort_by": "Relevance", "response_groups": RESPONSE_GROUPS,
            "image_sizes": "500",
        }
        if keywords:
            params["keywords"] = keywords
        if title:
            params["title"] = title
        if author:
            params["author"] = author
        data = _get_json(self.base, params, _audible_rl, self.delay)
        products = (data or {}).get("products") or []
        return [c for c in (self.parse(p) for p in products) if c]

    def get(self, asin: str) -> MatchCandidate | None:
        data = _get_json(f"{self.base}/{asin}", {"response_groups": RESPONSE_GROUPS, "image_sizes": "500"},
                         _audible_rl, self.delay)
        product = (data or {}).get("product")
        return self.parse(product) if product else None

    def parse(self, p: dict) -> MatchCandidate | None:
        asin = p.get("asin")
        if not asin or not p.get("title"):
            return None
        series = p.get("series") or []
        primary = series[0] if series else {}
        images = p.get("product_images") or {}
        genres: list[str] = []
        for ladder in p.get("category_ladders") or []:
            for rung in ladder.get("ladder") or []:
                name = rung.get("name")
                if name and name not in genres:
                    genres.append(name)
        release = p.get("release_date") or p.get("issue_date") or ""
        data = {
            "asin": asin,
            "title": p.get("title", ""),
            "subtitle": p.get("subtitle") or "",
            "authors": [a.get("name", "") for a in p.get("authors") or [] if a.get("name")],
            "narrators": [n.get("name", "") for n in p.get("narrators") or [] if n.get("name")],
            "series": primary.get("title") or "",
            "sequence": normalize_sequence(primary.get("sequence")) or "",
            "year": release[:4] if release else "",
            "release_date": release,
            "publisher": p.get("publisher_name") or "",
            "description": _strip_html(p.get("publisher_summary") or p.get("merchandising_summary")),
            "genres": genres[:6],
            "language": (p.get("language") or "").capitalize(),
            "runtime_min": int(p.get("runtime_length_min") or 0),
            "isbn": p.get("isbn") or "",
        }
        return MatchCandidate(provider=self.id, external_id=asin, data=data,
                              cover_url=next(iter(images.values()), "") if images else "")


# ---------------------------------------------------------------------------
# Audnexus
# ---------------------------------------------------------------------------

class AudnexusProvider:
    id = "audnexus"
    label = "Audnexus"
    base = "https://api.audnex.us/books"

    def __init__(self, region: str = "us", delay: float = 0.3) -> None:
        self.region = region
        self.delay = delay

    def search(self, **_: Any) -> list[MatchCandidate]:
        return []  # Audnexus has no title search.

    def get(self, asin: str) -> MatchCandidate | None:
        data = _get_json(f"{self.base}/{asin}", {"region": self.region}, _audnexus_rl, self.delay)
        return self.parse(data) if data else None

    def parse(self, d: dict) -> MatchCandidate | None:
        if not d or not d.get("asin"):
            return None
        sp = d.get("seriesPrimary") or d.get("seriesSecondary") or {}
        release = d.get("releaseDate") or ""
        data = {
            "asin": d["asin"],
            "title": d.get("title", ""),
            "subtitle": d.get("subtitle") or "",
            "authors": [a.get("name", "") for a in d.get("authors") or [] if a.get("name")],
            "narrators": [n.get("name", "") for n in d.get("narrators") or [] if n.get("name")],
            "series": sp.get("name") or "",
            "sequence": normalize_sequence(sp.get("position")) or "",
            "year": release[:4],
            "release_date": release[:10],
            "publisher": d.get("publisherName") or "",
            "description": _strip_html(d.get("summary") or d.get("description")),
            "genres": [g.get("name") for g in d.get("genres") or [] if g.get("type") == "genre"][:6],
            "language": (d.get("language") or "").capitalize(),
            "runtime_min": int(d.get("runtimeLengthMin") or 0),
            "isbn": d.get("isbn") or "",
        }
        return MatchCandidate(provider=self.id, external_id=d["asin"], data=data, cover_url=d.get("image") or "")


def build_providers(prefs: dict) -> tuple[AudibleProvider, AudnexusProvider | None]:
    region = prefs.get("audible_region", "us")
    delay = float(prefs.get("request_delay", 0.4))
    audnexus = AudnexusProvider(region, delay) if prefs.get("use_audnexus", True) else None
    return AudibleProvider(region, delay), audnexus
