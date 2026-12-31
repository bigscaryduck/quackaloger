"""Walk a downloads folder and group audio files into books.

Rules (ported from v1 and fixed):

* Every folder that directly holds audio is a candidate book folder.
* Disc/part sub-folders (``CD 1``, ``Disc 02``, ``Part A``) roll up into their parent
  book and are preserved as ``Disc N`` sub-folders in the output.
* A folder holding several books (``Book 1.m4b``, ``Book 2.m4b`` ...) is split by
  book number or by album tag.
* Loose files in the source root are one book each, unless their album tags match.
* Folders that still contain partial-download files are flagged ``incomplete``.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from quackaloger.core.verticals import ProgressFn, ScannedFile, ScannedItem
from quackaloger.verticals.audiobooks import parsing, tags


@dataclass
class _Folder:
    rel: str                                    # relative to source root ("" = root)
    audio: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    extras: list[str] = field(default_factory=list)
    sidecars: list[str] = field(default_factory=list)
    partial: bool = False


def _natural_key(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def _walk(root: Path, progress: ProgressFn | None = None) -> dict[str, _Folder]:
    folders: dict[str, _Folder] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        if progress:
            progress(0, 0, f"Looking in {os.path.basename(dirpath)}")
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d not in parsing.IGNORED_DIRS
                             and d.lower() not in parsing.IGNORED_DIRS)
        rel = os.path.relpath(dirpath, root)
        rel = "" if rel == "." else rel.replace(os.sep, "/")
        f = _Folder(rel=rel)
        for name in sorted(filenames, key=_natural_key):
            if name.startswith("."):
                continue
            ext = os.path.splitext(name)[1].lower()
            path_rel = f"{rel}/{name}" if rel else name
            if ext in parsing.PARTIAL_EXTENSIONS:
                f.partial = True
            elif ext in parsing.AUDIO_EXTENSIONS:
                f.audio.append(path_rel)
            elif ext in parsing.IMAGE_EXTENSIONS:
                f.images.append(path_rel)
            elif ext in parsing.EXTRA_EXTENSIONS:
                f.extras.append(path_rel)
            elif ext in parsing.SIDECAR_EXTENSIONS:
                f.sidecars.append(path_rel)
        if f.audio or f.images or f.extras or f.partial:
            folders[rel] = f
    return folders


def _disc_label(name: str) -> str | None:
    m = parsing.DISC_DIR.match(name.strip())
    if not m:
        return None
    token = m.group(1)
    if token.isdigit():
        return f"Disc {int(token)}"
    return f"Disc {token.upper()}"


def _book_key(meta_by_file: dict[str, dict], rel: str) -> str:
    """Grouping key used to split multi-book folders."""
    fn_num = parsing.book_number_from_filename(PurePosixPath(rel).name)
    t = meta_by_file.get(rel, {})
    if fn_num:
        return f"num:{fn_num}"
    sp = parsing.normalize_sequence(t.get("series-part"))
    if sp:
        return f"num:{sp}"
    album = parsing.DISC_IN_TEXT.sub("", (t.get("album") or "")).strip().lower()
    return f"album:{album}" if album else ""


#: A single file at least this long is a whole book, not a chapter or part.
WHOLE_BOOK_SECONDS = 3 * 3600
#: File names that say "I'm one piece of a bigger book".
PART_OF_BOOK = re.compile(r"\b(?:part|pt|disc|disk|cd|chapter|chap|ch|track|trk|section)\b\.?\s*\d", re.IGNORECASE)


def _looks_whole(meta: dict[str, dict], rel: str) -> bool:
    if PART_OF_BOOK.search(PurePosixPath(rel).stem):
        return False
    return float(meta.get(rel, {}).get("duration_s") or 0) >= WHOLE_BOOK_SECONDS


def _split_groups(files: list[str], meta: dict[str, dict]) -> list[tuple[str, list[str]]]:
    """Split one folder's audio files into books, conservatively. Returns ``(group key, files)``."""
    if len(files) < 2:
        return [("", files)]
    keys = {f: _book_key(meta, f) for f in files}
    nums = {k for k in keys.values() if k.startswith("num:")}
    if len(nums) >= 2:
        # "Series - Book 001 - X", "Series - Book 002 - Y", ... Files without a number
        # ("Side story 001 - Corpies") join only if each is a whole book by itself.
        others = [f for f in files if not keys[f].startswith("num:")]
        if all(_looks_whole(meta, f) for f in others):
            groups: dict[str, list[str]] = defaultdict(list)
            for f in files:
                groups[keys[f] if keys[f].startswith("num:") else f"file:{f}"].append(f)
            return list(groups.items())
    albums = {k for k in keys.values() if k.startswith("album:")}
    if len(albums) >= 2 and all(k.startswith("album:") for k in keys.values()):
        groups = defaultdict(list)
        for f in files:
            groups[keys[f]].append(f)
        return list(groups.items())
    if all(_looks_whole(meta, f) for f in files):
        # Several long files, none named like a part: one book each.
        return [(f"file:{f}", [f]) for f in files]
    return [("", files)]


def _album_of(meta: dict[str, dict], group: list[str]) -> str:
    return (meta.get(group[0], {}).get("album") or "").strip().lower() if group else ""


def _layout_groups(mode: str, by_disc: dict[str, list[str]]) -> list[tuple[str, list[str]]] | None:
    """Apply a manual "split" / "merge" fix for a folder, if any."""
    all_audio = [a for files in by_disc.values() for a in files]
    if mode == "merge":
        return [("", all_audio)]
    if mode == "split":
        return [(f"file:{f}", [f]) for f in all_audio]
    return None


def _pick_cover(images: list[str], root: Path) -> str | None:
    if not images:
        return None
    named = [i for i in images if parsing.is_cover_name(PurePosixPath(i).name)]
    if named:
        return named[0]
    try:
        return max(images, key=lambda i: (root / i).stat().st_size)
    except OSError:
        return images[0]


def _stable_key(book_rel: str, group_key: str) -> str:
    return hashlib.sha1(f"{book_rel}|{group_key}".encode()).hexdigest()[:20]


def scan(source_root: str, progress: ProgressFn | None = None,
         layout: dict[str, str] | None = None) -> list[ScannedItem]:
    """Find books under *source_root*. *layout* holds manual split/merge fixes by folder."""
    layout = layout or {}
    root = Path(source_root)
    folders = _walk(root, progress)

    # 1) Decide the book folder for every folder with audio (disc roll-up).
    book_folders: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    partial_books: set[str] = set()
    for rel, f in folders.items():
        if not f.audio:
            continue
        name = PurePosixPath(rel).name if rel else ""
        disc = _disc_label(name) if rel else None
        parent = str(PurePosixPath(rel).parent) if rel else ""
        parent = "" if parent == "." else parent
        if disc and parent:
            book_folders[parent][disc].extend(f.audio)
            if f.partial:
                partial_books.add(parent)
        else:
            book_folders[rel][""].extend(f.audio)
            if f.partial:
                partial_books.add(rel)

    items: list[ScannedItem] = []
    total = len(book_folders)
    for idx, (book_rel, by_disc) in enumerate(sorted(book_folders.items()), start=1):
        all_audio = [a for files in by_disc.values() for a in files]
        meta = {}
        for a in all_audio:
            if progress:
                progress(idx, total, book_rel or "(source root)")
            meta[a] = tags.read(str(root / a))

        # 2) Split multi-book folders (never when disc folders are involved),
        #    unless the user fixed this folder by hand.
        manual = _layout_groups(layout.get(book_rel, ""), by_disc) if book_rel else None
        if manual is not None:
            groups = manual
        elif book_rel == "" and len(by_disc) == 1:
            groups = _split_root_files(by_disc[""], meta)
        elif len(by_disc) == 1 and "" in by_disc:
            groups = _split_groups(by_disc[""], meta)
        else:
            groups = [("", all_audio)]

        folder = folders.get(book_rel, _Folder(book_rel))
        disc_folders = [f"{book_rel}/{d}" if book_rel else d for d in by_disc if d]
        images = list(folder.images)
        extras = list(folder.extras)
        for d_rel in folders:
            if any(d_rel == df or d_rel.startswith(df + "/") for df in _raw_disc_dirs(book_rel, folders)):
                images += folders[d_rel].images
        cover = _pick_cover(images, root)

        disc_of = {}
        for disc, files in by_disc.items():
            for fpath in files:
                disc_of[fpath] = disc

        group_albums = [_album_of(meta, g) for _, g in groups]
        shared_albums = {a for a in group_albums if a and group_albums.count(a) > 1}
        for group_key, group in groups:
            group = sorted(group, key=_natural_key)
            if len(groups) == 1:
                gkey = ""
            elif book_rel == "":
                gkey = _book_key(meta, group[0]) or group[0]  # loose files: keep v2.0 item keys
            else:
                gkey = group_key or group[0]
            files: list[ScannedFile] = []
            for pos, a in enumerate(sorted(group, key=lambda p: (_natural_key(disc_of.get(p, "")), _natural_key(p)))):
                st = _stat(root / a)
                files.append(ScannedFile(rel_path=a, role="media", group=disc_of.get(a, ""),
                                         size=st[0], mtime=st[1], duration_s=float(meta[a].get("duration_s", 0.0)),
                                         position=pos))
            single = len(groups) == 1
            if cover and (single or book_rel == ""):
                st = _stat(root / cover)
                files.append(ScannedFile(rel_path=cover, role="cover", size=st[0], mtime=st[1]))
            if single:
                for x in extras:
                    st = _stat(root / x)
                    files.append(ScannedFile(rel_path=x, role="extra", size=st[0], mtime=st[1]))

            item_rel = book_rel if single and book_rel else group[0] if not book_rel else book_rel
            detected = _detect(book_rel, group, meta, root, single=single,
                               album_shared=not single and _album_of(meta, group) in shared_albums)
            if book_rel in partial_books:
                detected["incomplete"] = True
            if disc_folders:
                detected["discs"] = len(disc_folders)
            items.append(ScannedItem(key=_stable_key(item_rel, gkey), source_rel=item_rel,
                                     files=files, detected=detected))
    return items


def _raw_disc_dirs(book_rel: str, folders: dict[str, _Folder]) -> list[str]:
    out = []
    for rel in folders:
        parent = str(PurePosixPath(rel).parent)
        parent = "" if parent == "." else parent
        if parent == book_rel and rel and _disc_label(PurePosixPath(rel).name):
            out.append(rel)
    return out


def _split_root_files(files: list[str], meta: dict[str, dict]) -> list[list[str]]:
    """Loose files in the source root: group by album tag, otherwise one book per file."""
    groups: dict[str, list[str]] = defaultdict(list)
    for f in files:
        album = (meta.get(f, {}).get("album") or "").strip().lower()
        groups[f"album:{album}" if album else f"file:{f}"].append(f)
    return list(groups.items())


def _stat(p: Path) -> tuple[int, float]:
    try:
        st = p.stat()
        return st.st_size, st.st_mtime
    except OSError:
        return 0, 0.0


def _detect(book_rel: str, group: list[str], meta: dict[str, dict], root: Path, single: bool,
            album_shared: bool = False) -> dict:
    """Combine folder-name hints and tags into the item's ``detected`` metadata."""
    first = meta.get(group[0], {})
    parts = [p for p in book_rel.split("/") if p] if book_rel else []
    if not single or not parts:
        # Multi-book folder or loose file: the file name is the best "folder".
        stem = PurePosixPath(group[0]).stem
        parts = parts[:-1] + [stem] if parts else [stem]
        if not single:
            parts = [stem]
    hints = parsing.folder_hints(parts)

    hints["raw"] = " / ".join(parts)
    det: dict = {"source_hints": hints}
    album = parsing.clean_text(first.get("album"))
    tag_title = parsing.clean_text(first.get("title"))
    # Album is the book title for multi-track rips; title tag is often "Chapter 1".
    # When several books in one folder share an album tag, it names the series instead.
    if album_shared:
        title = (tag_title if len(group) == 1 and not re.fullmatch(r"(?:track|chapter|part)?\s*\d+", tag_title, re.I) else "") \
            or hints.get("title", "") or tag_title
    else:
        title = album or (tag_title if len(group) == 1 else "") or hints.get("title", "")
    seq, title_wo_seq = parsing.split_sequence(title)
    det["title"] = title_wo_seq or hints.get("title", "")
    det["subtitle"] = first.get("subtitle", "")
    authors = parsing.split_people(first.get("albumartist") or first.get("artist") or "")
    det["authors"] = authors or hints.get("authors", [])
    narrators = parsing.split_people(first.get("narrator") or first.get("composer") or "")
    det["narrators"] = narrators or hints.get("narrators", [])
    det["series"] = parsing.clean_text(first.get("series")) or hints.get("series", "") or (album if album_shared else "")
    det["sequence"] = (parsing.normalize_sequence(first.get("series-part")) or seq or hints.get("sequence")
                       or ("" if single else parsing.book_number_from_filename(PurePosixPath(group[0]).name)) or "")
    year = re.search(r"(19|20)\d{2}", first.get("date", "") or "")
    det["year"] = year.group(0) if year else hints.get("year", "")
    det["genres"] = [g.strip() for g in re.split(r"[;/,]", first.get("genre", "") or "") if g.strip()][:5]
    det["description"] = first.get("description") or first.get("comment") or ""
    det["publisher"] = first.get("publisher") or first.get("organization") or ""
    asin = (first.get("asin") or hints.get("asin") or "").strip().upper()
    det["asin"] = asin if re.fullmatch(r"[A-Z0-9]{10}", asin) else ""
    det["isbn"] = first.get("isbn", "")
    det["duration_s"] = round(sum(float(meta.get(f, {}).get("duration_s", 0.0)) for f in group), 1)
    det["track_count"] = len(group)
    det["has_embedded_cover"] = bool(first.get("has_embedded_cover"))
    return {k: v for k, v in det.items() if v not in ("", None, [])}
