"""Pull author / series / title / narrator hints out of folder and file names.

Ported from Quackaloger v1 and extended with the junk that real download folders
contain ("[MP3 64kbps]", "(Unabridged)", "Book 01 - ...", "{Narrator}", years).
"""

from __future__ import annotations

import re

AUDIO_EXTENSIONS = {".mp3", ".m4b", ".m4a", ".flac", ".ogg", ".oga", ".opus", ".aac", ".wma", ".mp4"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
EXTRA_EXTENSIONS = {".pdf", ".epub"}
SIDECAR_EXTENSIONS = {".cue", ".nfo", ".opf", ".txt", ".json", ".abs"}
PARTIAL_EXTENSIONS = {".part", ".!qb", ".!ut", ".crdownload", ".tmp", ".aria2", ".partial", ".downloading"}
IGNORED_DIRS = {"@eaDir", "#recycle", "#snapshot", "$RECYCLE.BIN", "lost+found", "System Volume Information",
                ".quackaloger", "sample", "samples"}
COVER_NAMES = ("cover", "folder", "front", "artwork", "thumbnail", "poster")

#: Sub-folders that are discs/parts of one book (kept together, preserved in output).
DISC_DIR = re.compile(r"^(?:cd|disc|disk|part|side)[\s._-]*(\d{1,3}|[a-d]|[ivx]{1,4})$", re.IGNORECASE)
DISC_IN_TEXT = re.compile(r"[\s._-]*[\(\[]?(?:cd|disc|disk)[\s._-]*\d{1,3}[\)\]]?", re.IGNORECASE)

BOOK_NUM_PATTERNS = [
    re.compile(r"\bbook\s*#?\s*(\d+(?:\.\d+)?)\b", re.IGNORECASE),
    re.compile(r"\bvol(?:ume)?\.?\s*(\d+(?:\.\d+)?)\b", re.IGNORECASE),
    re.compile(r"#\s*(\d+(?:\.\d+)?)\b"),
]
SERIES_BOOK_FILENAME = re.compile(r"^(.+?)\s*[-–,]\s*(?:book|vol(?:ume)?\.?)\s*#?\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
LEADING_SEQUENCE = [
    re.compile(r"^(?:vol\.?|volume|book)\s*(\d+(?:\.\d+)?)\s*[-–.:]\s*(.+)$", re.IGNORECASE),
    re.compile(r"^(\d{1,3}(?:\.\d+)?)\s*[-–.]\s+(.+)$"),
]
TRAILING_SEQUENCE = re.compile(r"^(.+?)\s*[-–,]\s*(?:vol\.?|volume|book)\s*(\d+(?:\.\d+)?)\s*$", re.IGNORECASE)
NARRATOR_BRACES = re.compile(r"\{([^{}]+)\}")
NARRATED_BY = re.compile(r"\b(?:narrated|read)\s+by\s+([^\[\](){}]+)", re.IGNORECASE)
YEAR = re.compile(r"[\(\[]((?:19|20)\d{2})[\)\]]")
ASIN_IN_TEXT = re.compile(r"\b(B0[0-9A-Z]{8})\b")
JUNK = [
    re.compile(r"[\(\[][^\)\]]*(?:kbps|kbit|mp3|m4b|m4a|aac|flac|opus|vbr|cbr|64k|128k|audiobook|unabridged|abridged|retail|webrip|libation)[^\)\]]*[\)\]]", re.IGNORECASE),
    re.compile(r"\b(?:unabridged|abridged|audiobook|audio book)\b", re.IGNORECASE),
    re.compile(r"\b(?:mp3|m4b|m4a|flac|\d{2,3}\s?kbps)\b", re.IGNORECASE),
    re.compile(r"\s+-\s+(?:a\s+novel|novel)$", re.IGNORECASE),
]


def clean_text(text: str | None) -> str:
    """Strip junk tags, braces, years and separators from a title-ish string."""
    if not text:
        return ""
    text = text.replace("_", " ")
    if " " not in text.strip() and text.count(".") >= 2:
        # Scene style "Children.of.Time.2015.MP3" -> words.
        text = text.replace(".", " ")
        # A bare year after the title is a release tag in scene names.
        text = re.sub(r"(?<=\S)\s+(?:19|20)\d{2}\b", " ", text)
    text = NARRATOR_BRACES.sub(" ", text)
    text = NARRATED_BY.sub(" ", text)
    text = YEAR.sub(" ", text)
    for pat in JUNK:
        text = pat.sub(" ", text)
    text = DISC_IN_TEXT.sub(" ", text)
    text = re.sub(r"[\(\[]\s*[\)\]]", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip(" -–.,;:")


def split_sequence(text: str) -> tuple[str | None, str]:
    """``"Book 2 - The Well of Ascension"`` -> ``("2", "The Well of Ascension")``."""
    for pat in LEADING_SEQUENCE:
        m = pat.match(text.strip())
        if m:
            return normalize_sequence(m.group(1)), m.group(2).strip()
    m = TRAILING_SEQUENCE.match(text.strip())
    if m:
        return normalize_sequence(m.group(2)), m.group(1).strip()
    return None, text


def normalize_sequence(seq: str | None) -> str | None:
    if seq is None:
        return None
    m = re.search(r"\d+(?:\.\d+)?", str(seq))
    if not m:
        return None
    val = m.group(0)
    if "." in val:
        whole, frac = val.split(".", 1)
        frac = frac.rstrip("0")
        return f"{int(whole)}.{frac}" if frac else str(int(whole))
    return str(int(val))


def book_number_from_filename(filename: str) -> str | None:
    stem = filename.rsplit(".", 1)[0]
    m = SERIES_BOOK_FILENAME.match(stem)
    if m:
        return normalize_sequence(m.group(2))
    for pat in BOOK_NUM_PATTERNS[:2]:
        m = pat.search(stem)
        if m:
            return normalize_sequence(m.group(1))
    return None


def split_people(value: str | None) -> list[str]:
    """``"Jane Doe, John Roe & Ann Poe"`` -> three names. Keeps "Last, First" pairs together."""
    if not value:
        return []
    value = re.sub(r"\s+", " ", value).strip()
    parts = re.split(r"\s*(?:;|&|\band\b|/|\s-\s)\s*", value)
    out: list[str] = []
    for part in parts:
        # "Sanderson, Brandon" stays one name; "A, B, C" splits.
        commas = [p.strip() for p in part.split(",") if p.strip()]
        if len(commas) == 2 and " " not in commas[0] and " " not in commas[1]:
            out.append(f"{commas[1]} {commas[0]}")
        else:
            out.extend(commas)
    seen: set[str] = set()
    result = []
    for name in out:
        name = name.strip(" .")
        key = name.lower()
        if name and key not in seen and key not in ("various", "unknown", "full cast"):
            seen.add(key)
            result.append(name)
    return result


def folder_hints(parts: list[str]) -> dict:
    """Hints from the book folder's path relative to the source root.

    ``["Brandon Sanderson", "Mistborn", "Book 1 - The Final Empire {Michael Kramer}"]``
    -> author, series, sequence, title, narrator.
    """
    hints: dict = {}
    if not parts:
        return hints
    leaf = parts[-1]
    narr = NARRATOR_BRACES.search(leaf)
    if narr:
        hints["narrators"] = split_people(narr.group(1))
    else:
        nb = NARRATED_BY.search(leaf)
        if nb:
            hints["narrators"] = split_people(nb.group(1))
    year = YEAR.search(leaf)
    if year:
        hints["year"] = year.group(1)
    asin = ASIN_IN_TEXT.search(leaf)
    if asin:
        hints["asin"] = asin.group(1)
        leaf = leaf.replace(asin.group(1), " ")

    leaf_clean = clean_text(leaf)
    seq, title = split_sequence(leaf_clean)

    if len(parts) == 1:
        # "Author - Title", "Author - Series 03 - Title", or just "Title".
        pieces = [p.strip() for p in re.split(r"\s+[-–]\s+", title) if p.strip()]
        book_idx = next((i for i, p in enumerate(pieces) if _BOOK_PIECE.match(p)), None)
        if book_idx is not None and 0 < book_idx < len(pieces) - 1:
            # "Series - Book 2 - Title" or "Author - Series - Book 2 - Title"
            seq = seq or normalize_sequence(_BOOK_PIECE.match(pieces[book_idx]).group(1))
            hints["series"] = pieces[book_idx - 1]
            if book_idx >= 2:
                hints["authors"] = split_people(pieces[0])
            hints["title"] = " - ".join(pieces[book_idx + 1:])
        elif len(pieces) >= 3:
            hints["authors"] = split_people(pieces[0])
            s_seq, s_name = _series_with_number(pieces[1])
            if s_name:
                hints["series"] = s_name
                seq = seq or s_seq
            hints["title"] = " - ".join(pieces[2:])
        elif len(pieces) == 2:
            first_seq, rest = split_sequence(pieces[1])
            hints["authors"] = split_people(pieces[0])
            hints["title"] = rest
            seq = seq or first_seq
        else:
            hints["title"] = title
    else:
        hints["authors"] = split_people(clean_text(parts[0]))
        if len(parts) >= 3:
            hints["series"] = clean_text(parts[-2])
        hints["title"] = title
    if seq:
        hints["sequence"] = seq
    return {k: v for k, v in hints.items() if v}


_BOOK_PIECE = re.compile(r"^(?:book|vol\.?|volume|#)\s*#?\s*(\d+(?:\.\d+)?)$", re.IGNORECASE)


def _series_with_number(text: str) -> tuple[str | None, str]:
    m = re.match(r"^(.*?)[\s,#]*(?:book|vol\.?|volume)?\s*#?(\d+(?:\.\d+)?)$", text.strip(), re.IGNORECASE)
    if m and m.group(1).strip():
        return normalize_sequence(m.group(2)), m.group(1).strip(" ,-")
    return None, text.strip()


def is_cover_name(filename: str) -> bool:
    stem = filename.rsplit(".", 1)[0].lower()
    return stem in COVER_NAMES
