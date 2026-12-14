"""Folder-name templates shared by every vertical.

Syntax (kept small on purpose so it fits in a text box):

* ``{token}`` inserts a metadata value. ``{sequence:02}`` zero-pads numbers.
* ``[ ... ]`` is an optional group: it disappears if any token inside it is empty.
* ``{{`` and ``}}`` are literal braces, ``[[`` and ``]]`` literal brackets.
* ``/`` separates folders.

Examples::

    {author}/[{series}/][Book {sequence} - ]{title}[ {{{narrator}}}]
    -> "Brandon Sanderson/Mistborn/Book 1 - The Final Empire {Michael Kramer}"
    -> "Andy Weir/Project Hail Mary {Ray Porter}"      (no series)
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from typing import Any

_TOKEN = re.compile(r"\{([a-z_]+)(?::(\d+))?\}")
_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
MAX_SEGMENT_BYTES = 180


class TemplateError(ValueError):
    pass


def _format_value(value: Any, width: str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = ", ".join(str(v) for v in value if v)
    text = str(value).strip()
    if width and text:
        # Pad the leading whole number: 5 -> 005, 1.5 -> 001.5, 1.MU -> 001.MU, 12a -> 012a.
        m = re.fullmatch(r"(\d+)((?:\.\d+)?(?:[.]?[A-Za-z]{1,4})?)", text)
        if m:
            text = m.group(1).zfill(int(width)) + (m.group(2) or "")
    return text


def _split_groups(pattern: str) -> list[tuple[bool, str]]:
    """Split into (optional?, text) chunks, honoring ``[[``/``]]`` escapes."""
    chunks: list[tuple[bool, str]] = []
    buf = ""
    depth = 0
    i = 0
    while i < len(pattern):
        two = pattern[i:i + 2]
        if two in ("[[", "]]"):
            buf += "\x01" if two == "[[" else "\x02"
            i += 2
            continue
        ch = pattern[i]
        if ch == "[":
            if depth:
                raise TemplateError("Optional groups [ ] can't be nested")
            if buf:
                chunks.append((False, buf))
            buf, depth = "", 1
        elif ch == "]":
            if not depth:
                raise TemplateError("Unmatched ]")
            chunks.append((True, buf))
            buf, depth = "", 0
        else:
            buf += ch
        i += 1
    if depth:
        raise TemplateError("Unclosed [")
    if buf:
        chunks.append((False, buf))
    return chunks


def _render_chunk(text: str, values: Mapping[str, Any], known: set[str] | None) -> tuple[str, bool]:
    """Render tokens in *text*. Returns (rendered, all_tokens_non_empty)."""
    complete = True
    out: list[str] = []
    i = 0
    while i < len(text):
        if text.startswith("{{", i) and not _TOKEN.match(text, i + 1):
            out.append("\x03")
            i += 2
            continue
        if text[i] == "{":
            m = _TOKEN.match(text, i)
            if not m:
                raise TemplateError("Stray { (write {{ for a literal brace)")
            name, width = m.group(1), m.group(2)
            if known is not None and name not in known:
                raise TemplateError(f"Unknown token {{{name}}}")
            value = _format_value(values.get(name), width)
            if not value:
                complete = False
            # Slashes inside values must not create folders.
            out.append(value.replace("/", "\x05").replace("\\", "\x05"))
            i = m.end()
            continue
        if text.startswith("}}", i):
            out.append("\x04")
            i += 2
            continue
        if text[i] == "}":
            raise TemplateError("Stray } (write }} for a literal brace)")
        out.append(text[i])
        i += 1
    return "".join(out), complete


def render(pattern: str, values: Mapping[str, Any], known_tokens: list[str] | None = None) -> str:
    """Render *pattern* into a relative folder path (``/``-separated, sanitized)."""
    known = set(known_tokens) if known_tokens else None
    out = ""
    for optional, chunk in _split_groups(pattern):
        rendered, complete = _render_chunk(chunk, values, known)
        if optional and not complete:
            continue
        out += rendered
    out = out.replace("\x01", "[").replace("\x02", "]").replace("\x03", "{").replace("\x04", "}")
    segments = [sanitize_segment(s.replace("\x05", "-")) for s in out.split("/")]
    segments = [s for s in segments if s]
    if not segments:
        raise TemplateError("Pattern produced an empty path")
    return "/".join(segments)


def validate(pattern: str, known_tokens: list[str]) -> str | None:
    """Return an error message, or None if *pattern* is valid."""
    sample = {t: "x" for t in known_tokens}
    try:
        render(pattern, sample, known_tokens)
    except TemplateError as exc:
        return str(exc)
    return None


def sanitize_segment(name: str) -> str:
    """Make one folder/file name safe on Linux, SMB shares and Windows clients."""
    name = unicodedata.normalize("NFC", name)
    name = re.sub(r"\s*:\s+", " - ", name)
    name = _INVALID.sub("", name)
    name = re.sub(r"\s+", " ", name).strip()
    name = name.strip(". ")
    # Collapse leftovers like "Book  - Title" or "- Title" from empty values.
    name = re.sub(r"^\s*[-,;]\s*", "", name)
    name = re.sub(r"\s*[-,;]\s*$", "", name)
    name = re.sub(r"\(\s*\)|\{\s*\}|\[\s*\]", "", name).strip()
    encoded = name.encode("utf-8")
    if len(encoded) > MAX_SEGMENT_BYTES:
        name = encoded[:MAX_SEGMENT_BYTES].decode("utf-8", "ignore").rstrip(" .-")
    return name
