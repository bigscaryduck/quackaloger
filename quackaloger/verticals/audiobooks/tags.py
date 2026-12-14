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


_BINARY_KEYS = {"covr", "APIC", "PIC", "metadata_block_picture", "COVERART", "GEOB", "PRIV", "MCDI"}


def raw(path: str) -> dict[str, Any]:
    """Every tag in the file as readable strings, plus stream info. For display only."""
    if mutagen is None:
        return {"info": {}, "tags": []}
    try:
        f = mutagen.File(path)
    except Exception as exc:
        return {"info": {}, "tags": [], "error": f"Couldn't read tags: {exc}"}
    if f is None:
        return {"info": {}, "tags": [], "error": "Not a recognised audio file."}
    info: dict[str, str] = {"Format": type(f).__name__}
    i = getattr(f, "info", None)
    if i is not None:
        if getattr(i, "length", None):
            info["Length"] = f"{int(i.length // 3600)}h {int(i.length % 3600 // 60):02d}m {int(i.length % 60):02d}s"
        if getattr(i, "bitrate", None):
            info["Bitrate"] = f"{int(i.bitrate / 1000)} kbps"
        if getattr(i, "sample_rate", None):
            info["Sample rate"] = f"{i.sample_rate} Hz"
        if getattr(i, "channels", None):
            info["Channels"] = str(i.channels)
        if getattr(i, "codec", None):
            info["Codec"] = str(i.codec)
    rows: list[tuple[str, str]] = []
    chapters = 0
    for key, value in (f.tags.items() if f.tags else []):
        k = str(key)
        base = k.split(":")[0]
        if base == "CHAP":
            chapters += 1
            continue
        if base in _BINARY_KEYS or k in _BINARY_KEYS:
            rows.append((k, "(embedded image)" if base in {"covr", "APIC", "PIC", "COVERART",
                                                           "metadata_block_picture"} else "(binary data)"))
            continue
        rows.append((_nice_key(k), _nice_value(value)))
    if chapters:
        info["Chapters"] = str(chapters)
    rows.sort(key=lambda r: r[0].lower())
    return {"info": info, "tags": rows}


def _nice_key(key: str) -> str:
    if key.startswith("----:com.apple.iTunes:"):
        return key.split(":", 2)[2]
    if key.startswith("TXXX:"):
        return key[5:]
    return key


def _nice_value(value: Any) -> str:
    text_attr = getattr(value, "text", None)
    if text_attr is not None:
        value = text_attr
    if isinstance(value, list | tuple):
        parts = []
        for v in value:
            if isinstance(v, bytes | bytearray):
                v = bytes(v).decode("utf-8", "replace")
            elif isinstance(v, tuple):
                v = "/".join(str(x) for x in v)
            parts.append(str(v))
        value = "; ".join(parts)
    elif isinstance(value, bytes | bytearray):
        value = bytes(value).decode("utf-8", "replace")
    text = str(value).strip()
    return text if len(text) <= 2000 else text[:2000] + "…"
