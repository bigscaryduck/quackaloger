"""Read series, issue number, volume and year from comic file and folder names.

Real downloads look like any of these::

    Batman (2016) #005.cbz
    Batman 005 (2017) (Digital) (Zone-Empire).cbr
    Batman v3 #5 - I Am Gotham (2016).cbz
    Batman Annual 02 (2018).cbz
    Saga Vol. 01 (2012) (TPB).cbz
    The Walking Dead 193 (2019) (c2c).cbz
    Spawn_123.cbz

Rules, roughly in order:

* Bracketed groups are pulled out first. A lone year is a year; a year in front of the
  issue number is the series start year ("Batman (2016) #5"), a year after it is the
  cover year ("Batman 005 (2017)"). Everything else in brackets is a release tag.
* ``#N`` wins as the issue number. Without ``#``, a number at the end of the name (or
  before " - Title") is the issue.
* ``v3``, ``Vol. 2`` and ``Volume 2`` are volume numbers; ``v2016`` is a start year.
* Annual, TPB, GN, HC, Omnibus and One-Shot set the format. "Annual" stays in the series
  name because ComicVine lists annuals as their own series.
* The parent folder fills gaps: ``Batman (2016)/005.cbz`` still gives series and year.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

YEAR = r"(?:19[3-9]\d|20[0-4]\d)"
_GROUP = re.compile(r"\(([^()]*)\)|\[([^\[\]]*)\]|\{([^{}]*)\}")
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_ISSUE_TOKEN = r"-?\d+(?:\.\d+)?(?:[a-z]{1,3}\b|\.[a-z]{1,4}\b)?|½|∞"
_HASH_ISSUE = re.compile(r"#\s*(" + _ISSUE_TOKEN + r")", re.IGNORECASE)
_VOLUME = re.compile(r"(?<![\w'])(?:v|vol\.?|volume)\s*\.?\s*(\d{1,4})\b", re.IGNORECASE)
_TRAILING_ISSUE = re.compile(r"(?:^|\s)(" + _ISSUE_TOKEN + r")\s*(?:(?:-|–|:)\s*(.+))?$", re.IGNORECASE)
_OF_COUNT = re.compile(r"^\s*(?:\d+\s+)?of\s+(\d+)\s*$", re.IGNORECASE)
FORMAT_WORDS = [
    (re.compile(r"\b(?:one[\s-]?shot)\b", re.IGNORECASE), "One-Shot"),
    (re.compile(r"\b(?:omnibus)\b", re.IGNORECASE), "Omnibus"),
    (re.compile(r"\b(?:tpb|trade paperback)\b", re.IGNORECASE), "TPB"),
    (re.compile(r"\b(?:o?gn|graphic novel)\b", re.IGNORECASE), "GN"),
    (re.compile(r"\b(?:hc|hardcover)\b", re.IGNORECASE), "HC"),
]
_ANNUAL = re.compile(r"\bannual\b", re.IGNORECASE)
COMIC_EXTENSIONS = {".cbz", ".cbr", ".cb7", ".zip", ".rar", ".7z", ".pdf"}


def _clean_spaces(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text.strip(" -–_,.:;")


def _prepare(name: str) -> str:
    name = unicodedata.normalize("NFC", name)
    name = name.replace("_", " ")
    if " " not in name.strip() and name.count(".") >= 1:
        # "Batman.005.2016" style: dots are separators, except inside decimals like 1.5.
        name = re.sub(r"\.(?!\d{1,2}(?:\D|$))", " ", name)
    return name


def _month_year(text: str) -> tuple[int | None, int | None]:
    t = text.strip().lower()
    m = re.fullmatch(r"([a-z]+)\.?,?\s*(" + YEAR + r")", t)
    if m and m.group(1)[:3] in _MONTHS:
        return _MONTHS[m.group(1)[:3]], int(m.group(2))
    m = re.fullmatch(r"(\d{1,2})[-/.](" + YEAR + r")", t) or None
    if m and 1 <= int(m.group(1)) <= 12:
        return int(m.group(1)), int(m.group(2))
    m = re.fullmatch(r"(" + YEAR + r")[-/.](\d{1,2})(?:[-/.]\d{1,2})?", t)
    if m and 1 <= int(m.group(2)) <= 12:
        return int(m.group(2)), int(m.group(1))
    return None, None


def normalize_issue(raw: str | None) -> str:
    """'005' -> '5', '000' -> '0', '1.50' -> '1.5', '1.MU' kept, '½' kept."""
    if raw is None:
        return ""
    s = str(raw).strip().lstrip("#").strip()
    if not s:
        return ""
    m = re.fullmatch(r"(-?)(\d+)(\.\d+)?(.*)", s)
    if not m:
        return s
    sign, whole, frac, rest = m.groups()
    whole = str(int(whole))
    if frac:
        frac = frac.rstrip("0")
        frac = "" if frac == "." else frac
    return f"{sign}{whole}{frac or ''}{rest.upper() if rest.startswith('.') else rest}"


def issue_sort_key(issue: str | None) -> str:
    """Sortable string: 0, 0.5, 1, 1.MU, 2, 10, 100, then non-numeric issues."""
    s = normalize_issue(issue)
    if s in ("½",):
        s = "0.5"
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)(.*)", s)
    if not m:
        return f"9{s.lower():>12}"
    num = float(m.group(1))
    return f"5{num + 100000:014.4f}{m.group(2).lower()}"


def _split_folder(folder: str) -> tuple[str, int | None]:
    folder = _prepare(folder or "")
    year = None
    m = re.search(r"\((" + YEAR + r")\)", folder)
    if m:
        year = int(m.group(1))
    name = _GROUP.sub(" ", folder)
    name = _VOLUME.sub(lambda mm: " " if int(mm.group(1)) >= 1900 else mm.group(0), name)
    return _clean_spaces(name), year


def parse(filename: str, parent: str = "") -> dict[str, Any]:
    """Parse one comic file name (with or without extension) and its parent folder name."""
    stem = filename
    for ext in COMIC_EXTENSIONS:
        if stem.lower().endswith(ext):
            stem = stem[: -len(ext)]
            break
    text = _prepare(stem)
    out: dict[str, Any] = {"series": "", "issue": "", "issue_title": "", "volume_number": None,
                           "volume_year": None, "cover_year": None, "cover_month": None, "format": "",
                           "count": None, "tags": []}

    # 1) Bracketed groups: years, dates, "(of 6)", release tags.
    years: list[tuple[int, int]] = []  # (position, year)
    for m in _GROUP.finditer(text):
        inner = next(g for g in m.groups() if g is not None).strip()
        if re.fullmatch(YEAR, inner):
            years.append((m.start(), int(inner)))
            continue
        mm = re.fullmatch(r"(" + YEAR + r")\s*[-–]\s*(?:" + YEAR + r"|present|\d{2})?", inner, re.IGNORECASE)
        if mm:
            years.append((m.start(), int(mm.group(1))))
            continue
        month, year = _month_year(inner)
        if year:
            out["cover_month"], out["cover_year"] = month, year
            continue
        oc = _OF_COUNT.match(inner)
        if oc:
            out["count"] = int(oc.group(1))
            continue
        fmt_hit = False
        for rx, fmt in FORMAT_WORDS:
            if rx.fullmatch(inner):
                out["format"] = out["format"] or fmt
                fmt_hit = True
        if not fmt_hit and inner:
            out["tags"].append(inner)
    main = _GROUP.sub(lambda m: " " * (m.end() - m.start()), text)  # keep positions for year logic

    # 2) Issue number.
    issue_pos = -1
    title = ""
    hm = next(reversed(list(_HASH_ISSUE.finditer(main))), None)
    if hm:
        out["issue"] = hm.group(1)
        issue_pos = hm.start()
        series_part = main[:hm.start()]
        after = main[hm.end():]
        tm = re.match(r"\s*(?:-|–|:)\s*(.+)$", after)
        if tm:
            title = tm.group(1)
    else:
        series_part = main
    # Volume marker (v3, Vol. 2, v2016) comes out of the series text either way.
    vm = next(reversed(list(_VOLUME.finditer(series_part))), None)
    if vm:
        n = int(vm.group(1))
        if n >= 1900:
            out["volume_year"] = n
        else:
            out["volume_number"] = n
        rest_after_vol = series_part[vm.end():]
        series_part = series_part[:vm.start()] + " " * (vm.end() - vm.start()) + rest_after_vol
    if not out["issue"]:
        cleaned = series_part.rstrip()
        bare = re.search(r"\s(\d{1,4})\s+(" + YEAR + r")$", cleaned)
        if bare:
            # "Batman 005 2016": the bare year at the end is the cover year.
            out["cover_year"] = out["cover_year"] or int(bare.group(2))
            cleaned = cleaned[:bare.start(2)].rstrip()
            series_part = cleaned
        tm = _TRAILING_ISSUE.search(cleaned)
        if tm:
            candidate = tm.group(1)
            prefix = cleaned[:tm.start(1)]
            # "Spider-Man 2099" or "1602": a number alone with no series in front is a title.
            has_series = bool(_clean_spaces(prefix)) or bool(_split_folder(parent)[0])
            if has_series and not (re.fullmatch(YEAR, candidate) and not tm.group(2) and _clean_spaces(prefix)):
                out["issue"] = candidate
                issue_pos = tm.start(1)
                title = tm.group(2) or ""
                series_part = prefix
        if vm and not out["issue"] and out["volume_number"] is not None and not hm:
            # "Saga Vol. 01" is the first collected volume.
            series_part = series_part[:vm.start()]
    elif vm and vm.start() < len(series_part):
        series_part = series_part[:vm.start()] + series_part[vm.end():]

    # 3) Years: before the issue number = series start year, after = cover year.
    for pos, year in years:
        if issue_pos >= 0 and pos > issue_pos:
            if out["cover_year"] is None:
                out["cover_year"] = year
        elif out["volume_year"] is None and issue_pos >= 0:
            out["volume_year"] = year
        elif out["cover_year"] is None and issue_pos < 0:
            out["cover_year"] = year
    if issue_pos < 0 and out["volume_year"] is None and out["cover_year"] is not None and out["volume_number"] is None:
        # A collected edition or one-shot with only "(2012)": that's both.
        out["volume_year"] = out["cover_year"]

    # 4) Format words and the series name.
    series = series_part
    for rx, fmt in FORMAT_WORDS:
        if rx.search(series):
            out["format"] = out["format"] or fmt
            series = rx.sub(" ", series)
    if _ANNUAL.search(series):
        out["format"] = out["format"] or "Annual"
    series = _clean_spaces(series)
    title = _clean_spaces(_GROUP.sub(" ", title))
    for rx, fmt in FORMAT_WORDS:
        if rx.fullmatch(title):
            out["format"] = out["format"] or fmt
            title = ""
    out["issue_title"] = title
    out["issue"] = normalize_issue(out["issue"])

    # 5) The parent folder fills gaps.
    f_series, f_year = _split_folder(parent)
    if not series and f_series:
        series = f_series
    if f_series and out["volume_year"] is None and f_year and _same_series(series, f_series):
        out["volume_year"] = f_year
    out["series"] = series
    if out["volume_number"] is not None and not out["issue"] and out["format"] in ("", "TPB", "HC", "GN", "Omnibus"):
        out["format"] = out["format"] or "TPB"
        out["issue"] = str(out["volume_number"])
    return out


def normalize_series(name: str) -> str:
    """Comparable form: lower case, no punctuation, 'and' for '&', no leading 'The'."""
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ")
    s = re.sub(r"[’'`]", "", s)
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    s = re.sub(r"^the ", "", s)
    return s


def _same_series(a: str, b: str) -> bool:
    na, nb = normalize_series(a), normalize_series(b)
    return bool(na and nb) and (na == nb or na.startswith(nb) or nb.startswith(na))
