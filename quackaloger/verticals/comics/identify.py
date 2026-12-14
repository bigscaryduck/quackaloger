"""Match a comic file to a ComicVine volume and issue, series first.

1. Search volumes by the series name (cached per name, so every issue of a series
   shares one search).
2. Rank volumes on name, year, publisher and format, keep the best few.
3. Fetch each of those volumes' issue lists (cached per volume) and find the issue
   number locally.
4. Score the (volume, issue) pairs and explain the score in plain words.
"""

from __future__ import annotations

import difflib
from typing import Any

from quackaloger.core.ratelimit import BudgetExhausted
from quackaloger.core.verticals import MatchCandidate, RetryLater
from quackaloger.verticals.comics.parsing import normalize_issue, normalize_series

MAX_VOLUMES = 4


def name_similarity(a: str, b: str) -> float:
    na, nb = normalize_series(a), normalize_series(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


def _year_of(date: str) -> int | None:
    try:
        return int(str(date)[:4])
    except (TypeError, ValueError):
        return None


def _volume_prescore(local: dict[str, Any], vol: dict[str, Any]) -> float:
    s = name_similarity(local.get("series", ""), vol.get("name", "")) * 2
    sy, vy = local.get("start_year"), vol.get("start_year")
    cy = local.get("cover_year")
    if sy and vy:
        s += 1.0 if int(sy) == vy else (0.3 if abs(int(sy) - vy) == 1 else -0.5)
    elif cy and vy:
        if vy > int(cy):
            s -= 1.0  # series started after the issue's cover date: impossible
        else:
            # Runs rarely last longer than count/12 years; prefer runs that cover the year.
            span = max(1, int((vol.get("count") or 12) / 10) + 1)
            s += 0.6 if int(cy) <= vy + span else 0.1
    lf, vf = (local.get("format") or ""), (vol.get("booktype") or "")
    if lf in ("TPB", "HC", "GN", "Omnibus") and vf in ("TPB", "HC", "GN"):
        s += 0.3
    if lf in ("", "Issue") and vf in ("TPB", "HC", "GN"):
        s -= 0.3
    if local.get("publisher") and vol.get("publisher"):
        s += 0.2 if normalize_series(local["publisher"]) == normalize_series(vol["publisher"]) else -0.1
    return s


def candidate_data(vol: dict[str, Any], issue: dict[str, Any] | None) -> dict[str, Any]:
    fmt = vol.get("booktype") or "Issue"
    data: dict[str, Any] = {
        "series": vol.get("name", ""), "start_year": vol.get("start_year"), "publisher": vol.get("publisher", ""),
        "count_of_issues": vol.get("count"), "cv_volume_id": vol.get("id", ""), "series_url": vol.get("url", ""),
        "series_description": vol.get("deck") or (vol.get("description") or "")[:600],
        "series_image": vol.get("image", ""), "format": fmt,
    }
    if issue:
        cover = issue.get("cover_date") or ""
        data.update({
            "issue": issue.get("number", ""), "issue_title": issue.get("name", ""), "cover_date": cover,
            "cover_year": _year_of(cover), "cover_month": int(cover[5:7]) if len(cover) >= 7 and cover[5:7].isdigit() else None,
            "cv_issue_id": issue.get("id", ""), "cv_issue_url": issue.get("url", ""),
        })
        for k in ("summary", "writers", "pencillers", "inkers", "colorists", "letterers", "cover_artists",
                  "editors", "characters", "teams", "locations", "story_arcs"):
            if issue.get(k):
                data[k] = issue[k]
    return {k: v for k, v in data.items() if v not in (None, "", [])}


def score(local: dict[str, Any], vol: dict[str, Any], issue: dict[str, Any] | None) -> tuple[float, list[str]]:
    why: list[str] = []
    s = 0.0
    sim = name_similarity(local.get("series", ""), vol.get("name", ""))
    s += 0.40 * sim
    if sim == 1.0:
        why.append("series name matches")
    elif sim >= 0.8:
        why.append("series name is close")
    else:
        why.append("series name differs")

    want = normalize_issue(local.get("issue"))
    if issue is not None:
        if want and normalize_issue(issue.get("number")) == want:
            s += 0.25
            why.append(f"issue #{want} exists")
        elif not want:
            s += 0.15
            why.append("single issue series" if (vol.get("count") or 0) == 1 else "no issue number in file")
    else:
        why.append(f"no issue #{want} in this series" if want else "no issue picked")

    sy, vy = local.get("start_year"), vol.get("start_year")
    cy = local.get("cover_year")
    iy = _year_of(issue.get("cover_date")) if issue else None
    if sy and vy:
        d = abs(int(sy) - vy)
        s += 0.25 if d == 0 else (0.12 if d == 1 else 0)
        why.append(f"started {vy}" + (" as in the file" if d == 0 else f", file says {sy}"))
    elif cy and iy:
        d = abs(int(cy) - iy)
        s += {0: 0.25, 1: 0.18, 2: 0.05}.get(d, 0)
        why.append(f"cover year {iy}" + (" matches" if d == 0 else f", file says {cy}"))
    elif cy and vy:
        s += 0.12 if vy <= int(cy) else 0
        why.append(f"series started {vy}")
    else:
        s += 0.08
        why.append("no year to compare")

    lf, vf = local.get("format") or "", vol.get("booktype") or ""
    collected = ("TPB", "HC", "GN", "Omnibus")
    if (lf in collected) == (vf in collected):
        s += 0.05
    else:
        why.append(f"format differs ({vf or 'issues'} vs {lf or 'issue'})")
    pages = local.get("page_count") or 0
    if pages and vf in ("", "Annual") and pages > 120:
        s -= 0.05
        why.append(f"{pages} pages is long for one issue")
    if local.get("publisher") and vol.get("publisher"):
        same = normalize_series(local["publisher"]) == normalize_series(vol["publisher"])
        s += 0.05 if same else 0
        if same:
            why.append(vol["publisher"])
    else:
        s += 0.025
    return max(0.0, min(1.0, s)), why


def identify(local: dict[str, Any], provider, limit: int = 10) -> list[MatchCandidate]:
    """Candidates for one file, best first. ``provider`` is a ComicVine-like object."""
    found: dict[str, MatchCandidate] = {}

    if local.get("cv_issue_id"):
        issue = provider.issue(local["cv_issue_id"])
        vol = provider.volume(issue["volume_id"]) if issue and issue.get("volume_id") else None
        if issue and vol:
            sc, why = score(local, vol, issue)
            c = MatchCandidate("comicvine", f"4000-{issue['id']}", candidate_data(vol, issue),
                               score=max(0.97, sc), cover_url=issue.get("image") or vol.get("image", ""))
            c.data["why"] = ["ComicVine id in the file's tags", *why]
            found[c.external_id] = c

    if not found and local.get("series"):
        vols = provider.search_volumes(local["series"])
        ranked = sorted(vols, key=lambda v: _volume_prescore(local, v), reverse=True)[:MAX_VOLUMES]
        want = normalize_issue(local.get("issue"))
        for vol in ranked:
            issues = provider.issues(vol["id"])
            hit = None
            if want:
                hit = next((i for i in issues if normalize_issue(i.get("number")) == want), None)
            elif len(issues) == 1:
                hit = issues[0]
            sc, why = score(local, vol, hit)
            ext = f"4000-{hit['id']}" if hit else f"4050-{vol['id']}"
            c = MatchCandidate("comicvine", ext, candidate_data(vol, hit), score=sc,
                               cover_url=(hit or {}).get("image") or vol.get("image", ""))
            c.data["why"] = why
            found[ext] = c

    cands = sorted(found.values(), key=lambda c: c.score, reverse=True)[:limit]
    return cands


def enrich(cand: MatchCandidate, provider) -> MatchCandidate:
    """Add summary and credits to an issue candidate (one request, cached for weeks)."""
    iid = cand.data.get("cv_issue_id")
    if not iid or cand.data.get("summary") or cand.data.get("writers"):
        return cand
    try:
        detail = provider.issue(iid)
    except (RetryLater, BudgetExhausted):
        return cand  # details are a bonus; try again on the next lookup
    if detail:
        for k in ("summary", "writers", "pencillers", "inkers", "colorists", "letterers", "cover_artists",
                  "editors", "characters", "teams", "locations", "story_arcs"):
            if detail.get(k):
                cand.data[k] = detail[k]
    return cand


def issue_in_volume(local: dict[str, Any], provider, volume_id: str) -> MatchCandidate | None:
    """The file's issue inside a given volume (user pasted a series id or URL)."""
    vol = provider.volume(volume_id)
    if not vol:
        return None
    want = normalize_issue(local.get("issue"))
    issues = provider.issues(vol["id"])
    hit = next((i for i in issues if want and normalize_issue(i.get("number")) == want), None)
    if hit is None and len(issues) == 1:
        hit = issues[0]
    sc, why = score(local, vol, hit)
    ext = f"4000-{hit['id']}" if hit else f"4050-{vol['id']}"
    c = MatchCandidate("comicvine", ext, candidate_data(vol, hit), score=sc,
                       cover_url=(hit or {}).get("image") or vol.get("image", ""))
    c.data["why"] = why
    return c


def by_issue_id(local: dict[str, Any], provider, issue_id: str) -> MatchCandidate | None:
    issue = provider.issue(issue_id)
    if not issue:
        return None
    vol = provider.volume(issue["volume_id"]) if issue.get("volume_id") else None
    if not vol:
        return None
    sc, why = score(local, vol, issue)
    c = MatchCandidate("comicvine", f"4000-{issue['id']}", candidate_data(vol, issue), score=sc,
                       cover_url=issue.get("image") or vol.get("image", ""))
    c.data["why"] = why
    return c
