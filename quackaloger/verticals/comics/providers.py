"""ComicVine, the catalog behind Mylar, Komga's Komf and Kavita's ComicVine mode.

ComicVine allows about one request per second and 200 requests per hour for each
resource (search, volume, issues, issue). Everything here is cached in the database
and paced by a shared :class:`~quackaloger.core.ratelimit.Budget`, so matching a
whole series costs a handful of requests: one search, one issue list, then one
detail request per issue that gets matched.

Responses are reduced to small dicts before caching:

* volume: id, name, start_year, publisher, count, image, deck, description, url, booktype
* issue:  id, number, name, cover_date, store_date, image, url, volume_id
  (+ summary and credits when fetched one by one)
"""

from __future__ import annotations

import html
import logging
import re
from datetime import timedelta
from typing import Any

import httpx

from quackaloger.core import cache
from quackaloger.core.ratelimit import Budget, BudgetExhausted
from quackaloger.core.verticals import RetryLater
from quackaloger.verticals.comics.parsing import normalize_issue, normalize_series

log = logging.getLogger(__name__)

BASE = "https://comicvine.gamespot.com/api"
USER_AGENT = "Quackaloger/2 (+https://github.com/bigscaryduck/quackaloger)"
BUDGET = Budget("ComicVine", per_hour=190, min_interval=1.1)

VOLUME_FIELDS = "id,name,start_year,publisher,count_of_issues,image,deck,description,site_detail_url"
ISSUE_LIST_FIELDS = "id,issue_number,name,cover_date,store_date,image,site_detail_url,volume"
ISSUE_FIELDS = ("id,issue_number,name,cover_date,store_date,image,site_detail_url,volume,description,deck,"
                "person_credits,character_credits,team_credits,location_credits,story_arc_credits")

TTL_SEARCH = timedelta(days=7)
TTL_VOLUME = timedelta(days=7)
TTL_ISSUES = timedelta(hours=24)
TTL_ISSUE = timedelta(days=60)


class ProviderError(Exception):
    pass


def strip_html(text: str | None, limit: int = 4000) -> str:
    if not text:
        return ""
    text = re.sub(r"<(br|/p|/h\d|/li)\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\n{3,}", "\n\n", html.unescape(text)).strip()
    return text[:limit]


def guess_booktype(name: str, deck: str, description: str, count: int | None) -> str:
    """ComicVine has no format field; read it from the text like Mylar does.

    Returns '', 'Annual', 'TPB', 'HC', 'GN' or 'One-Shot'. '' means ordinary issues.
    """
    if re.search(r"\bannual\b", name or "", re.IGNORECASE):
        return "Annual"
    text = f"{deck or ''} {(description or '')[:600]}".lower()
    if re.search(r"\b(trade paperback|tpb|softcover collect|collects|collecting)\b", text):
        return "TPB"
    if re.search(r"\b(hardcover|hc)\b", text):
        return "HC"
    if re.search(r"\b(graphic novel|ogn)\b", text):
        return "GN"
    if re.search(r"\bone[\s-]?shot\b", text) or count == 1:
        return "One-Shot"
    return ""


def _year(value: Any) -> int | None:
    try:
        y = int(str(value)[:4])
        return y if 1900 < y < 2100 else None
    except (TypeError, ValueError):
        return None


def _image(img: dict | None) -> str:
    img = img or {}
    for k in ("super_url", "medium_url", "original_url", "small_url"):
        if img.get(k) and "blank" not in img[k]:
            return img[k]
    return ""


def slim_volume(v: dict) -> dict[str, Any]:
    deck = strip_html(v.get("deck"), 600)
    desc = strip_html(v.get("description"), 2000)
    count = v.get("count_of_issues")
    return {
        "id": str(v.get("id")), "name": v.get("name") or "", "start_year": _year(v.get("start_year")),
        "publisher": ((v.get("publisher") or {}).get("name") or ""), "count": count,
        "image": _image(v.get("image")), "deck": deck, "description": desc,
        "url": v.get("site_detail_url") or "",
        "booktype": guess_booktype(v.get("name") or "", deck, desc, count),
    }


def _credits(person_credits: list[dict] | None) -> dict[str, list[str]]:
    roles = {"writers": ("writer", "plotter", "script"), "pencillers": ("penciler", "penciller", "artist"),
             "inkers": ("inker", "artist"), "colorists": ("colorist", "colourist"), "letterers": ("letterer",),
             "cover_artists": ("cover",), "editors": ("editor",)}
    out: dict[str, list[str]] = {k: [] for k in roles}
    for p in person_credits or []:
        r = (p.get("role") or "").lower()
        for key, words in roles.items():
            if any(w in r for w in words) and p.get("name") and p["name"] not in out[key]:
                out[key].append(p["name"])
    return {k: v for k, v in out.items() if v}


def slim_issue(i: dict, detailed: bool = False) -> dict[str, Any]:
    out = {
        "id": str(i.get("id")), "number": normalize_issue(i.get("issue_number")), "name": i.get("name") or "",
        "cover_date": i.get("cover_date") or "", "store_date": i.get("store_date") or "",
        "image": _image(i.get("image")), "url": i.get("site_detail_url") or "",
        "volume_id": str((i.get("volume") or {}).get("id") or ""),
    }
    if detailed:
        out["summary"] = strip_html(i.get("description")) or strip_html(i.get("deck"))
        out.update(_credits(i.get("person_credits")))
        for src, key in (("character_credits", "characters"), ("team_credits", "teams"),
                         ("location_credits", "locations"), ("story_arc_credits", "story_arcs")):
            out[key] = [c.get("name") for c in (i.get(src) or [])[:40] if c.get("name")]
        out["detailed"] = True
    return out


class ComicVine:
    id = "comicvine"
    label = "ComicVine"

    def __init__(self, api_key: str) -> None:
        self.api_key = (api_key or "").strip()

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    # -- transport ---------------------------------------------------------

    def _get(self, path: str, resource: str, params: dict[str, Any]) -> dict:
        if not self.api_key:
            raise ProviderError("No ComicVine API key. Add one in Settings.")
        try:
            BUDGET.acquire(resource)
        except BudgetExhausted as exc:
            raise RetryLater(str(exc)) from exc
        q = {"api_key": self.api_key, "format": "json", **params}
        try:
            with httpx.Client(timeout=20.0, headers={"User-Agent": USER_AGENT}, follow_redirects=True) as c:
                r = c.get(f"{BASE}/{path}", params=q)
        except httpx.HTTPError as exc:
            raise RetryLater(f"ComicVine didn't answer ({exc.__class__.__name__}); will retry") from exc
        if r.status_code in (420, 429, 503, 502, 504):
            raise RetryLater(f"ComicVine is busy (HTTP {r.status_code}); will retry")
        if r.status_code == 401:
            raise ProviderError("ComicVine refused the API key. Check it in Settings.")
        if r.status_code == 404:
            return {}
        try:
            data = r.json()
        except ValueError as exc:
            raise RetryLater("ComicVine sent an unreadable answer; will retry") from exc
        status = data.get("status_code")
        if status == 100:
            raise ProviderError("ComicVine says the API key is invalid. Check it in Settings.")
        if status == 107:
            raise RetryLater("ComicVine rate limit reached; will retry")
        if status == 101:
            return {}
        if status not in (1, None):
            raise ProviderError(f"ComicVine error: {data.get('error')}")
        return data

    # -- queries --------------------------------------------------------------

    def search_volumes(self, name: str, limit: int = 30) -> list[dict[str, Any]]:
        key = normalize_series(name)
        if not key:
            return []

        def fetch():
            data = self._get("search/", "search", {"query": name, "resources": "volume", "limit": limit,
                                                    "field_list": VOLUME_FIELDS})
            return [slim_volume(v) for v in data.get("results") or []]

        return cache.cached("comicvine", f"search:{key}", TTL_SEARCH, fetch) or []

    def volume(self, volume_id: str) -> dict[str, Any] | None:
        vid = re.sub(r"^4050-", "", str(volume_id))

        def fetch():
            data = self._get(f"volume/4050-{vid}/", "volume", {"field_list": VOLUME_FIELDS})
            res = data.get("results")
            return slim_volume(res) if isinstance(res, dict) and res else None

        return cache.cached("comicvine", f"volume:{vid}", TTL_VOLUME, fetch)

    def issues(self, volume_id: str) -> list[dict[str, Any]]:
        vid = re.sub(r"^4050-", "", str(volume_id))

        def fetch():
            out: list[dict] = []
            offset = 0
            while True:
                data = self._get("issues/", "issues", {"filter": f"volume:{vid}", "sort": "cover_date:asc",
                                                       "limit": 100, "offset": offset,
                                                       "field_list": ISSUE_LIST_FIELDS})
                rows = data.get("results") or []
                out += [slim_issue(i) for i in rows]
                total = int(data.get("number_of_total_results") or 0)
                offset += len(rows)
                if not rows or offset >= total or offset >= 1500:
                    break
            return out

        return cache.cached("comicvine", f"issues:{vid}", TTL_ISSUES, fetch) or []

    def issue(self, issue_id: str) -> dict[str, Any] | None:
        iid = re.sub(r"^4000-", "", str(issue_id))

        def fetch():
            data = self._get(f"issue/4000-{iid}/", "issue", {"field_list": ISSUE_FIELDS})
            res = data.get("results")
            return slim_issue(res, detailed=True) if isinstance(res, dict) and res else None

        return cache.cached("comicvine", f"issue:{iid}", TTL_ISSUE, fetch)


def build_provider(prefs: dict[str, Any]) -> ComicVine:
    import os

    return ComicVine(prefs.get("comicvine_api_key") or os.environ.get("QUACK_COMICVINE_API_KEY", ""))
