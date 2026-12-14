"""Read comic archives (CBZ, CBR, CB7, PDF) and build tagged CBZ copies.

Reading never changes the file. Building writes a *new* CBZ elsewhere (the library),
page for page, with our ComicInfo.xml added; images are stored, not recompressed.

CBR support uses ``rarfile`` with the ``bsdtar`` (libarchive) or ``unrar`` tool. Many
files named .cbr are really ZIPs and many .cbz are RARs, so the format is decided by
the file's first bytes, never by its extension.
"""

from __future__ import annotations

import logging
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif", ".jxl"}
ARCHIVE_EXTS = {".cbz", ".cbr", ".cb7", ".zip", ".rar", ".7z", ".cbt"}
COMICINFO = "comicinfo.xml"


class ArchiveError(Exception):
    pass


def sniff(path: Path) -> str:
    """'zip', 'rar', '7z', 'pdf' or '' from the first bytes."""
    try:
        with path.open("rb") as fh:
            head = fh.read(8)
    except OSError:
        return ""
    if head.startswith(b"PK\x03\x04") or head.startswith(b"PK\x05\x06"):
        return "zip"
    if head.startswith(b"Rar!\x1a\x07"):
        return "rar"
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z"
    if head.startswith(b"%PDF"):
        return "pdf"
    return ""


def natural_key(name: str) -> list:
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def _is_image(name: str) -> bool:
    n = name.lower()
    base = n.rsplit("/", 1)[-1]
    if base.startswith(".") or "__macosx/" in n:
        return False
    return any(n.endswith(e) for e in IMAGE_EXTS)


@dataclass
class ArchiveInfo:
    kind: str
    pages: list[str] = field(default_factory=list)       # image entry names, reading order
    comicinfo: bytes | None = None
    nested_archives: int = 0

    @property
    def page_count(self) -> int:
        return len(self.pages)


def _rarfile():
    import shutil

    import rarfile

    if shutil.which("unrar"):
        rarfile.UNRAR_TOOL = "unrar"
    elif shutil.which("bsdtar"):
        rarfile.tool_setup(unrar=False, unar=False, bsdtar=True, sevenzip=False, sevenzip2=False, force=True)
    return rarfile


class _Reader:
    """Uniform access to zip / rar / 7z members."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.kind = sniff(path)
        self._z = None
        if self.kind == "zip":
            try:
                self._z = zipfile.ZipFile(path)
            except (zipfile.BadZipFile, OSError) as exc:
                raise ArchiveError(f"Not a readable ZIP: {exc}") from exc
        elif self.kind == "rar":
            rf = _rarfile()
            try:
                self._z = rf.RarFile(str(path))
            except Exception as exc:
                raise ArchiveError(f"Not a readable RAR: {exc}") from exc
        elif self.kind == "7z":
            try:
                import py7zr

                self._z = py7zr.SevenZipFile(path, mode="r")
            except Exception as exc:
                raise ArchiveError(f"Not a readable 7z: {exc}") from exc
        elif self.kind == "pdf":
            pass
        else:
            raise ArchiveError("Unknown archive type")

    def names(self) -> list[str]:
        if self.kind in ("zip", "rar"):
            return [i.filename for i in self._z.infolist() if not i.is_dir()]
        if self.kind == "7z":
            return [i.filename for i in self._z.list() if not i.is_directory]
        return []

    def read(self, name: str) -> bytes:
        if self.kind in ("zip", "rar"):
            return self._z.read(name)
        if self.kind == "7z":
            self._z.reset()
            data = self._z.read([name])
            return data[name].read() if name in data else b""
        return b""

    def iter_members(self) -> Iterator[tuple[str, bytes]]:
        if self.kind in ("zip", "rar"):
            for info in self._z.infolist():
                if not info.is_dir():
                    yield info.filename, self._z.read(info.filename)
        elif self.kind == "7z":
            self._z.reset()
            for name, bio in self._z.readall().items():
                yield name, bio.read()

    def close(self) -> None:
        if self._z is not None:
            self._z.close()

    def __enter__(self) -> _Reader:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def inspect(path: Path) -> ArchiveInfo:
    """Pages, embedded ComicInfo.xml and nested archives. Raises ArchiveError."""
    with _Reader(path) as r:
        info = ArchiveInfo(kind=r.kind)
        if r.kind == "pdf":
            return info
        names = r.names()
        info.pages = sorted((n for n in names if _is_image(n)), key=natural_key)
        info.nested_archives = sum(1 for n in names if Path(n).suffix.lower() in ARCHIVE_EXTS)
        ci = [n for n in names if n.rsplit("/", 1)[-1].lower() == COMICINFO]
        if ci:
            # Prefer the one at the root, which is what readers use.
            ci.sort(key=lambda n: n.count("/"))
            try:
                info.comicinfo = r.read(ci[0])
            except Exception as exc:  # pragma: no cover - damaged member
                log.info("Can't read ComicInfo.xml in %s: %s", path, exc)
        return info


def first_page(path: Path) -> bytes | None:
    try:
        with _Reader(path) as r:
            if r.kind == "pdf":
                return None
            pages = sorted((n for n in r.names() if _is_image(n)), key=natural_key)
            return r.read(pages[0]) if pages else None
    except Exception as exc:
        log.info("No cover from %s: %s", path, exc)
        return None


def build_cbz(src: Path, dest: Path, comicinfo: bytes) -> None:
    """Write a new CBZ at *dest*: every member of *src* except its ComicInfo.xml, plus ours.

    Members keep their names and order. Images are stored without recompression, so
    the copy is about the size of the original.
    """
    with _Reader(src) as r:
        if r.kind == "pdf":
            raise ArchiveError("PDFs can't hold ComicInfo.xml")
        with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as out:
            if r.kind == "zip":
                for info in r._z.infolist():
                    if info.is_dir() or info.filename.rsplit("/", 1)[-1].lower() == COMICINFO:
                        continue
                    zi = zipfile.ZipInfo(info.filename, date_time=info.date_time)
                    zi.compress_type = zipfile.ZIP_STORED if _is_image(info.filename) else zipfile.ZIP_DEFLATED
                    with r._z.open(info) as fin, out.open(zi, "w", force_zip64=info.file_size > 2**31) as fout:
                        while chunk := fin.read(1 << 20):
                            fout.write(chunk)
            else:
                for name, data in r.iter_members():
                    if name.rsplit("/", 1)[-1].lower() == COMICINFO:
                        continue
                    ctype = zipfile.ZIP_STORED if _is_image(name) else zipfile.ZIP_DEFLATED
                    out.writestr(name, data, compress_type=ctype)
            out.writestr("ComicInfo.xml", comicinfo, compress_type=zipfile.ZIP_DEFLATED)
