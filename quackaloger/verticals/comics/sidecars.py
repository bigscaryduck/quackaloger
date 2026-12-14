"""series.json in the format Mylar writes (schema 1.0.2), which Komga reads for
series title, publisher, summary, status and total issue count."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

BOOKTYPES = {"TPB": "TPB", "HC": "TPB", "GN": "GN", "One-Shot": "OneShot"}


def series_json(meta: dict[str, Any]) -> bytes:
    start = meta.get("start_year")
    count = meta.get("count_of_issues")
    booktype = BOOKTYPES.get(meta.get("format") or "", "Print")
    ended = booktype == "OneShot" or (bool(start) and int(start) < date.today().year - 4)
    desc = meta.get("series_description") or ""
    data = {
        "version": "1.0.2",
        "metadata": {
            "type": "comicSeries",
            "publisher": meta.get("publisher") or "",
            "imprint": meta.get("imprint") or None,
            "name": meta.get("series") or "",
            "comicid": int(meta["cv_volume_id"]) if str(meta.get("cv_volume_id") or "").isdigit() else None,
            "year": int(start) if start else None,
            "description_text": " ".join(desc.split()) or None,
            "description_formatted": desc or None,
            "volume": None,
            "booktype": booktype,
            "age_rating": meta.get("age_rating") or None,
            "collects": None,
            "comic_image": meta.get("series_image") or "",
            "total_issues": int(count) if count else None,
            "publication_run": f"{start} - {'Present' if not ended else ''}".strip(" -") if start else "",
            "status": "Ended" if ended else "Continuing",
        },
    }
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
