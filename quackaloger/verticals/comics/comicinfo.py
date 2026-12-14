"""ComicInfo.xml (the Anansi Project schema, v2.0/2.1) read and write.

This is the metadata Komga, Kavita and Book Orbit read from inside a comic archive.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Any
from xml.sax.saxutils import escape

from quackaloger.verticals.comics.parsing import normalize_issue

_CV_ISSUE = re.compile(r"(?:comicvine\.gamespot\.com/[^\s/]+/4000-(\d+)|\bCVDB\s*(\d+)|\[Issue ID (\d+)\])",
                       re.IGNORECASE)
_LIST_FIELDS = {"Writer": "writers", "Penciller": "pencillers", "Inker": "inkers", "Colorist": "colorists",
                "Letterer": "letterers", "CoverArtist": "cover_artists", "Editor": "editors",
                "Characters": "characters", "Teams": "teams", "Locations": "locations", "StoryArc": "story_arcs",
                "Genre": "genres"}


def _split(value: str) -> list[str]:
    return [v.strip() for v in re.split(r"[,;]", value or "") if v.strip()]


def parse(xml: bytes | str | None) -> dict[str, Any]:
    """ComicInfo.xml -> our field names. Unknown or broken XML gives {}."""
    if not xml:
        return {}
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return {}
    raw = {child.tag: (child.text or "").strip() for child in root}
    out: dict[str, Any] = {}

    def num(tag: str) -> int | None:
        try:
            return int(float(raw.get(tag, "") or "x"))
        except ValueError:
            return None

    if raw.get("Series"):
        out["series"] = raw["Series"]
    if raw.get("Number"):
        out["issue"] = normalize_issue(raw["Number"])
    if raw.get("Title"):
        out["issue_title"] = raw["Title"]
    vol = num("Volume")
    if vol:
        if vol >= 1900:
            out["start_year"] = vol
        else:
            out["volume_number"] = vol
    if num("Year"):
        out["cover_year"] = num("Year")
    if num("Month"):
        out["cover_month"] = num("Month")
    if raw.get("Summary"):
        out["summary"] = raw["Summary"]
    for tag in ("Publisher", "Imprint", "Format", "LanguageISO", "AgeRating"):
        if raw.get(tag):
            out[{"Publisher": "publisher", "Imprint": "imprint", "Format": "format",
                 "LanguageISO": "language", "AgeRating": "age_rating"}[tag]] = raw[tag]
    for tag, key in _LIST_FIELDS.items():
        if raw.get(tag):
            out[key] = _split(raw[tag])
    if num("Count"):
        out["count"] = num("Count")
    if num("PageCount"):
        out["page_count"] = num("PageCount")
    if raw.get("Manga"):
        out["manga"] = raw["Manga"]
    for text in (raw.get("Web", ""), raw.get("Notes", "")):
        m = _CV_ISSUE.search(text)
        if m:
            out["cv_issue_id"] = next(g for g in m.groups() if g)
            break
    return out


def agrees(embedded: dict[str, Any], meta: dict[str, Any]) -> bool:
    """Does the file's own ComicInfo already say what we would write?

    Readers group by Series (+ Volume) and order by Number, so those must match.
    """
    from quackaloger.verticals.comics.parsing import normalize_series

    if not embedded.get("series") or not embedded.get("issue"):
        return False
    if normalize_series(embedded["series"]) != normalize_series(meta.get("series") or ""):
        return False
    if normalize_issue(embedded["issue"]) != normalize_issue(meta.get("issue") or ""):
        return False
    want_year = meta.get("start_year")
    have_year = embedded.get("start_year")
    if want_year and have_year and int(have_year) != int(want_year):
        return False
    return True


def _el(tag: str, value: Any) -> str:
    if value in (None, "", [], 0):
        return ""
    if isinstance(value, list):
        value = ", ".join(str(v) for v in value if v)
    return f"  <{tag}>{escape(str(value))}</{tag}>\n"


def build(meta: dict[str, Any], page_count: int = 0) -> bytes:
    """Our metadata -> ComicInfo.xml bytes."""
    cover = str(meta.get("cover_date") or "")
    year = meta.get("cover_year") or (cover[:4] if len(cover) >= 4 else "")
    month = meta.get("cover_month") or (cover[5:7].lstrip("0") if len(cover) >= 7 else "")
    day = cover[8:10].lstrip("0") if len(cover) >= 10 else ""
    notes = "Tagged by Quackaloger"
    web = meta.get("cv_issue_url") or ""
    if meta.get("cv_issue_id"):
        notes += f" from ComicVine [CVDB{meta['cv_issue_id']}]"
        web = web or f"https://comicvine.gamespot.com/issue/4000-{meta['cv_issue_id']}/"
    fmt = meta.get("format") or ""
    body = "".join([
        _el("Title", meta.get("issue_title")),
        _el("Series", meta.get("series")),
        _el("Number", meta.get("issue")),
        _el("Count", meta.get("count_of_issues")),
        _el("Volume", meta.get("start_year") or meta.get("volume_number")),
        _el("Summary", meta.get("summary")),
        _el("Notes", notes),
        _el("Year", year),
        _el("Month", month),
        _el("Day", day),
        _el("Writer", meta.get("writers")),
        _el("Penciller", meta.get("pencillers")),
        _el("Inker", meta.get("inkers")),
        _el("Colorist", meta.get("colorists")),
        _el("Letterer", meta.get("letterers")),
        _el("CoverArtist", meta.get("cover_artists")),
        _el("Editor", meta.get("editors")),
        _el("Publisher", meta.get("publisher")),
        _el("Imprint", meta.get("imprint")),
        _el("Genre", meta.get("genres")),
        _el("Web", web),
        _el("PageCount", page_count or meta.get("page_count")),
        _el("LanguageISO", meta.get("language")),
        _el("Format", fmt if fmt and fmt != "Issue" else ""),
        _el("Characters", meta.get("characters")),
        _el("Teams", meta.get("teams")),
        _el("Locations", meta.get("locations")),
        _el("StoryArc", meta.get("story_arcs")),
        _el("AgeRating", meta.get("age_rating")),
    ])
    return ('<?xml version="1.0" encoding="utf-8"?>\n'
            '<ComicInfo xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
            'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n'
            f"{body}</ComicInfo>\n").encode()
