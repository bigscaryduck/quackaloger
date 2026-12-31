"""Walk a comics download folder. Every comic archive is one item (an issue, an
annual, a TPB ...). Nothing is opened for writing."""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path, PurePosixPath
from typing import Any

from quackaloger.core.verticals import ProgressFn, ScannedFile, ScannedItem
from quackaloger.verticals.comics import archive, comicinfo, parsing

log = logging.getLogger(__name__)

PARTIAL_SUFFIXES = (".part", ".!qb", ".crdownload", ".tmp", ".partial", ".download", ".aria2")
CBX = {".cbz", ".cbr", ".cb7", ".pdf"}
PLAIN = {".zip", ".rar", ".7z"}

# (path, size, mtime) -> detected. Archives are only opened again when they change.
_cache: dict[tuple[str, int, int], dict[str, Any]] = {}
_cache_lock = threading.Lock()


def _walk(root: Path, progress: ProgressFn | None = None):
    for dirpath, dirnames, filenames in os.walk(root):
        if progress:
            progress(0, 0, f"Looking in {os.path.basename(dirpath)}")
        dirnames[:] = sorted(d for d in dirnames if not d.startswith((".", "@eaDir", "#recycle")))
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            yield Path(dirpath) / name


def detect(path: Path, rel: str) -> dict[str, Any] | None:
    """Everything we can learn from one file. None if it isn't a comic."""
    st = path.stat()
    key = (str(path), st.st_size, int(st.st_mtime))
    with _cache_lock:
        if key in _cache:
            return dict(_cache[key])
    parent = PurePosixPath(rel).parent.name
    from_name = parsing.parse(path.name, parent)
    det: dict[str, Any] = {"from_name": from_name, "ext": path.suffix.lower()}
    try:
        info = archive.inspect(path)
    except archive.ArchiveError as exc:
        if path.suffix.lower() in PLAIN:
            return None
        det["unreadable"] = str(exc)
        info = None
    if info is not None:
        if path.suffix.lower() in PLAIN and (not info.pages or info.nested_archives):
            return None  # an ordinary archive, or a pack of comics (not handled yet)
        det["archive"] = info.kind
        det["page_count"] = info.page_count
        det["has_embedded_cover"] = bool(info.pages)
        ci = comicinfo.parse(info.comicinfo) if info.comicinfo else {}
        if ci:
            det["comicinfo"] = ci
    # Merged view: file name first, embedded tags win where present.
    merged = {
        "series": from_name["series"], "issue": from_name["issue"], "issue_title": from_name["issue_title"],
        "start_year": from_name["volume_year"], "volume_number": from_name["volume_number"],
        "cover_year": from_name["cover_year"], "cover_month": from_name["cover_month"],
        "format": from_name["format"],
    }
    for k, v in (det.get("comicinfo") or {}).items():
        if k in ("series", "issue", "issue_title", "start_year", "volume_number", "cover_year", "cover_month",
                 "publisher", "imprint", "summary", "writers", "pencillers", "inkers", "colorists", "letterers",
                 "cover_artists", "editors", "characters", "teams", "locations", "story_arcs", "genres",
                 "language", "age_rating", "cv_issue_id") and v not in (None, "", []):
            merged[k] = v
        if k == "format" and v and not merged.get("format"):
            merged["format"] = v
    det.update({k: v for k, v in merged.items() if v not in (None, "", [])})
    with _cache_lock:
        if len(_cache) > 50000:
            _cache.clear()
        _cache[key] = dict(det)
    return det


def scan(source_root: str, progress: ProgressFn | None = None) -> list[ScannedItem]:
    root = Path(source_root)
    if not root.is_dir():
        return []
    paths = [p for p in _walk(root, progress) if p.suffix.lower() in CBX | PLAIN]
    items: list[ScannedItem] = []
    for i, path in enumerate(paths, start=1):
        rel = path.relative_to(root).as_posix()
        if progress:
            progress(i, len(paths), rel)
        try:
            det = detect(path, rel)
            st = path.stat()
        except OSError as exc:
            log.info("Skipping %s: %s", path, exc)
            continue
        if det is None:
            continue
        det = dict(det)
        for suffix in PARTIAL_SUFFIXES:
            if path.with_name(path.name + suffix).exists():
                det["incomplete"] = True
        sf = ScannedFile(rel_path=rel, role="media", size=st.st_size, mtime=st.st_mtime, position=0)
        items.append(ScannedItem(key=rel, source_rel=rel, files=[sf], detected=det))
    return items
