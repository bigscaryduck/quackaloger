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


def _attr(value: Any) -> str:
    return escape(str(value), {chr(34): "&quot;"})


def build_opf(meta: dict[str, Any], cover: str = "") -> bytes:
    """Calibre-style OPF 2.0.

    ``cover`` is the cover file name next to the OPF, if one is linked. Book Orbit reads the
    cover only from the OPF's manifest/guide when metadata.opf is its first metadata source.
    """
    title = meta.get("title") or "Unknown title"
    parts = [_el("dc:title", title)]
    if meta.get("subtitle"):
        # calibre:subtitle for Audiobookshelf and Calibre, bookorbit:subtitle for Book Orbit.
        parts.append(f'    <meta name="calibre:subtitle" content="{_attr(meta["subtitle"])}"/>\n')
        parts.append(f'    <meta name="bookorbit:subtitle" content="{_attr(meta["subtitle"])}"/>\n')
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
    manifest = guide = ""
    if cover:
        media_type = "image/png" if cover.lower().endswith(".png") else "image/jpeg"
        parts.append('    <meta name="cover" content="cover"/>\n')
        manifest = f'  <manifest>\n    <item id="cover" href="{_attr(cover)}" media-type="{media_type}"/>\n  </manifest>\n'
        guide = f'  <guide>\n    <reference type="cover" title="Cover" href="{_attr(cover)}"/>\n  </guide>\n'
    body = "".join(p for p in parts if p)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="BookId">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">\n'
        f"{body}"
        "  </metadata>\n"
        f"{manifest}{guide}"
        "</package>\n"
    )
    return xml.encode("utf-8")
