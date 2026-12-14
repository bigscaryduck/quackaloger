"""Generated sidecar files (small real files written into the library, never into sources).

``metadata.opf`` (Calibre-style OPF 2.0) is read by both Book Orbit ("metadata.opf
file" source) and Audiobookshelf, so series, sequence, narrators and ASIN reach
both apps exactly instead of being guessed from folder names.
"""

from __future__ import annotations

from typing import Any
from xml.sax.saxutils import escape


def _el(tag: str, text: Any, **attrs: str) -> str:
    if text in (None, "", []):
        return ""
    a = "".join(f' {k}="{escape(str(v), {chr(34): "&quot;"})}"' for k, v in attrs.items())
    return f"    <{tag}{a}>{escape(str(text))}</{tag}>\n"


def _file_as(name: str) -> str:
    parts = name.split()
    if len(parts) < 2 or "," in name:
        return name
    return f"{parts[-1]}, {' '.join(parts[:-1])}"


def build_opf(meta: dict[str, Any]) -> bytes:
    title = meta.get("title") or "Unknown title"
    parts = [_el("dc:title", title)]
    if meta.get("subtitle"):
        parts.append(f'    <meta name="calibre:subtitle" content="{escape(meta["subtitle"], {chr(34): "&quot;"})}"/>\n')
    for name in meta.get("authors") or []:
        parts.append(_el("dc:creator", name, **{"opf:role": "aut", "opf:file-as": _file_as(name)}))
    for name in meta.get("narrators") or []:
        parts.append(_el("dc:creator", name, **{"opf:role": "nrt"}))
    parts.append(_el("dc:publisher", meta.get("publisher")))
    date = meta.get("release_date") or meta.get("year")
    parts.append(_el("dc:date", date))
    parts.append(_el("dc:language", meta.get("language")))
    parts.append(_el("dc:description", meta.get("description")))
    for g in meta.get("genres") or []:
        parts.append(_el("dc:subject", g))
    if meta.get("asin"):
        parts.append(_el("dc:identifier", meta["asin"], **{"opf:scheme": "ASIN"}))
    if meta.get("isbn"):
        parts.append(_el("dc:identifier", meta["isbn"], **{"opf:scheme": "ISBN"}))
    if meta.get("series"):
        parts.append(f'    <meta name="calibre:series" content="{escape(meta["series"], {chr(34): "&quot;"})}"/>\n')
        if meta.get("sequence"):
            parts.append(f'    <meta name="calibre:series_index" content="{escape(str(meta["sequence"]))}"/>\n')
    body = "".join(p for p in parts if p)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="BookId">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">\n'
        f"{body}"
        "  </metadata>\n"
        "</package>\n"
    )
    return xml.encode("utf-8")
