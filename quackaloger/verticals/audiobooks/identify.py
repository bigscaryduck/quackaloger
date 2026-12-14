"""Turn local hints into provider queries and score the candidates.

Scoring is explainable on purpose: every candidate carries ``why`` (a short list
of reasons) so the UI can say *why* something is 62% and not 95%.
"""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from typing import Any

from quackaloger.core.verticals import MatchCandidate
from quackaloger.verticals.audiobooks.parsing import clean_text

_STOP = {"the", "a", "an", "of", "and", "book", "novel", "unabridged", "edition", "vol", "volume"}


def norm(text: str | None) -> str:
    if not text:
        return ""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = text.lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _tokens(text: str) -> set[str]:
    return {t for t in norm(text).split() if t not in _STOP}


def similarity(a: str | None, b: str | None) -> float:
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    ratio = SequenceMatcher(None, na, nb).ratio()
    ta, tb = _tokens(na), _tokens(nb)
    if ta and tb:
        overlap = len(ta & tb) / max(1, min(len(ta), len(tb)))
        # "Project Hail Mary" vs "Project Hail Mary: A Novel" should be ~1.
        ratio = max(ratio, overlap * 0.95 if min(len(ta), len(tb)) >= 2 else overlap * 0.85)
    return ratio


def people_similarity(local: list[str], remote: list[str]) -> float:
    if not local or not remote:
        return 0.0
    best = 0.0
    for a in local:
        for b in remote:
            s = similarity(a, b)
            # Surname match is strong evidence ("Sanderson" vs "Brandon Sanderson").
            la, lb = norm(a).split(), norm(b).split()
            if la and lb and la[-1] == lb[-1]:
                s = max(s, 0.85)
            best = max(best, s)
    return best


#: Highest score a candidate with the wrong book number can get. Below the
#: default ``min_match_score`` (0.5), so it never becomes the match on its own.
SEQUENCE_MISMATCH_CAP = 0.45


def score(local: dict[str, Any], cand: MatchCandidate) -> tuple[float, list[str]]:
    d = cand.data
    why: list[str] = []
    if local.get("asin") and local["asin"].upper() == cand.external_id.upper():
        return 1.0, ["ASIN in the file tags matches"]

    title_local = local.get("title", "")
    t = max(similarity(title_local, d.get("title")),
            similarity(title_local, f"{d.get('title', '')} {d.get('subtitle', '')}"))
    a = people_similarity(local.get("authors", []), d.get("authors", []))
    n = people_similarity(local.get("narrators", []), d.get("narrators", []))

    if local.get("authors"):
        base = t * 0.6 + a * 0.3
        why.append(f"title {int(t * 100)}%, author {int(a * 100)}%")
    elif _author_in_raw(local, d.get("authors", [])):
        base = t * 0.6 + 0.25
        why.append(f"title {int(t * 100)}%, author name appears in the folder name")
    else:
        base = t * 0.8
        why.append(f"title {int(t * 100)}% (no local author)")

    bonus = 0.0
    if local.get("narrators") and d.get("narrators"):
        bonus += 0.05 * n
        if n > 0.8:
            why.append("narrator matches")
    if local.get("series") and d.get("series") and similarity(local["series"], d["series"]) > 0.8:
        bonus += 0.05
        why.append("series matches")
    ls, rs = local.get("sequence"), d.get("sequence")
    seq_mismatch = False
    if ls and rs:
        if same_sequence(ls, rs):
            bonus += 0.1
            why.append(f"book #{rs} matches")
        else:
            seq_mismatch = True
            why.append(f"book number differs (#{ls} vs #{rs})")

    dur = float(local.get("duration_s") or 0) / 60.0
    runtime = float(d.get("runtime_min") or 0)
    if dur > 5 and runtime > 5:
        diff = abs(dur - runtime) / runtime
        if diff <= 0.03:
            bonus += 0.1
            why.append("length matches")
        elif diff <= 0.08:
            bonus += 0.04
            why.append("length close")
        elif diff >= 0.25:
            bonus -= 0.2
            why.append(f"length differs ({int(dur)} vs {int(runtime)} min)")

    total = max(0.0, min(1.0, base + bonus))
    if seq_mismatch:
        # The wrong volume of the right series is still the wrong book. Keep it
        # visible as a candidate but never let it be picked automatically.
        total = min(total, SEQUENCE_MISMATCH_CAP)
    return total, why


def same_sequence(a: Any, b: Any) -> bool:
    try:
        return float(str(a).strip()) == float(str(b).strip())
    except ValueError:
        return norm(str(a)) == norm(str(b))


def _author_in_raw(local: dict[str, Any], authors: list[str]) -> bool:
    """True when a candidate author's surname shows up in the raw folder/file name."""
    raw = set(norm((local.get("source_hints") or {}).get("raw", "")).split())
    for name in authors or []:
        parts = [p for p in norm(name).split() if len(p) > 2]
        if parts and parts[-1] in raw:
            return True
    return False


def queries(local: dict[str, Any]) -> list[dict[str, str]]:
    """Search queries to try, most specific first."""
    title = clean_text(local.get("title", ""))
    author = (local.get("authors") or [""])[0]
    hints = local.get("source_hints") or {}
    folder_title = clean_text(hints.get("title", ""))
    folder_author = (hints.get("authors") or [""])[0]
    out: list[dict[str, str]] = []

    def add(**q: str) -> None:
        q = {k: v for k, v in q.items() if v}
        if q and q not in out:
            out.append(q)

    seq = str(local.get("sequence") or "").strip()
    if seq:
        # Numbered volumes: a plain title search returns the series' best sellers,
        # which may not include this volume, so ask for the number directly.
        name = clean_text(local.get("series") or "") or title or folder_title
        if name:
            add(keywords=f"{name} {seq}", author=author or folder_author)
            add(keywords=f"{name} Book {seq}", author=author or folder_author)
    if title:
        add(title=title, author=author)
    if folder_title and norm(folder_title) != norm(title):
        add(title=folder_title, author=folder_author or author)
    if title and author:
        add(title=title)
    if not out and (title or folder_title):
        add(keywords=title or folder_title)
    return out[:5]
