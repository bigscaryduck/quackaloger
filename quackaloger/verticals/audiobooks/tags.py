"""Read audio tags with mutagen. Read-only: Quackaloger never writes into source files."""

from __future__ import annotations

import os
import threading
from collections import OrderedDict
from typing import Any

try:
    import mutagen
    from mutagen.id3 import ID3
    from mutagen.mp4 import MP4
except ImportError:  # pragma: no cover
    mutagen = None  # type: ignore

_CACHE: OrderedDict[tuple[str, int, int], dict] = OrderedDict()
_CACHE_MAX = 20000
_LOCK = threading.Lock()

_MP4_FREEFORM = {
    "series": "series", "series-part": "series-part", "asin": "asin", "audible_asin": "asin",
    "narrator": "narrator", "narratedby": "narrator", "subtitle": "subtitle", "isbn": "isbn",
    "publisher": "publisher", "description": "description",
}
_ID3_TXXX = {
    "series": "series", "series-part": "series-part", "asin": "asin", "audible_asin": "asin",
    "narrator": "narrator", "narratedby": "narrator", "subtitle": "subtitle", "isbn": "isbn",
    "publisher": "publisher",
}


def read(path: str) -> dict[str, Any]:
    """Return a flat dict of useful tags plus ``duration_s``. Cached by (path, size, mtime)."""
    try:
        st = os.stat(path)
    except OSError:
        return {}
    key = (path, st.st_size, int(st.st_mtime))
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is not None:
            _CACHE.move_to_end(key)
            return hit
    tags = _read_uncached(path)
    with _LOCK:
        _CACHE[key] = tags
        if len(_CACHE) > _CACHE_MAX:
            _CACHE.popitem(last=False)
    return tags


def _first(val: Any) -> str:
    if isinstance(val, list):
        val = val[0] if val else ""
    if isinstance(val, bytes):
        val = val.decode("utf-8", "replace")
    return str(val).strip() if val is not None else ""


def _read_uncached(path: str) -> dict[str, Any]:
    if mutagen is None:
        return {}
    out: dict[str, Any] = {}
    try:
        easy = mutagen.File(path, easy=True)
    except Exception:
        easy = None
    if easy is not None:
        info = getattr(easy, "info", None)
        out["duration_s"] = float(getattr(info, "length", 0.0) or 0.0)
        for k in ("album", "artist", "albumartist", "composer", "title", "date", "genre",
                  "tracknumber", "discnumber", "comment", "description", "organization", "copyright"):
            try:
                v = easy.get(k)
            except Exception:
                v = None
            if v:
                out[k] = _first(v) if len(v) == 1 else "; ".join(str(x) for x in v)
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext in (".m4b", ".m4a", ".mp4", ".aac"):
            mp4 = MP4(path)
            t = mp4.tags or {}
            for atom, val in t.items():
                if atom.startswith("----:"):
                    name = atom.rsplit(":", 1)[-1].lower()
                    if name in _MP4_FREEFORM:
                        out.setdefault(_MP4_FREEFORM[name], _first(val))
            if "\xa9mvn" in t:
                out.setdefault("series", _first(t["\xa9mvn"]))
            if "\xa9mvi" in t:
                out.setdefault("series-part", _first(t["\xa9mvi"]))
            if "\xa9nrt" in t:
                out.setdefault("narrator", _first(t["\xa9nrt"]))
            if "desc" in t:
                out.setdefault("description", _first(t["desc"]))
            if "covr" in t:
                out["has_embedded_cover"] = True
        elif ext == ".mp3":
            id3 = ID3(path)
            for frame in id3.getall("TXXX"):
                name = (frame.desc or "").lower()
                if name in _ID3_TXXX and frame.text:
                    out.setdefault(_ID3_TXXX[name], _first(frame.text))
            for fid, key in (("MVNM", "series"), ("MVIN", "series-part"), ("TSST", "subtitle"), ("TIT3", "subtitle")):
                frames = id3.getall(fid)
                if frames and frames[0].text:
                    out.setdefault(key, _first(frames[0].text))
            if id3.getall("APIC"):
                out["has_embedded_cover"] = True
    except Exception:
        pass
    return {k: v for k, v in out.items() if v not in ("", None)}
