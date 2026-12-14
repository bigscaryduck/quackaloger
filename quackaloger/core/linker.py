"""Create library files without duplicating data.

Hard links are the default: they cost no space, keep working after the download
client deletes its copy, and look like ordinary files to Audiobookshelf / Book
Orbit. They only work inside one filesystem *and* one container mount, which on
Unraid means: downloads and libraries in the same user share, mounted into the
container as a single volume (``/mnt/user/data`` -> ``/data``).

Nothing here ever modifies or removes a file in a source folder.
"""

from __future__ import annotations

import errno
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from quackaloger.models import LinkMode


class LinkError(OSError):
    pass


@dataclass
class PreflightResult:
    ok: bool
    mode: str
    message: str
    hint: str = ""
    tested_with: str = ""


EXDEV_HINT = (
    "The source and the output are on different filesystems or different container mounts. "
    "On Unraid, keep both folders inside one share and map that share as a single volume, "
    "for example /mnt/user/data to /data, then use /data/downloads/... and /data/media/...."
)


def _first_file(root: Path, limit: int = 5000) -> Path | None:
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in filenames:
            seen += 1
            p = Path(dirpath) / name
            if p.is_file() and not p.is_symlink():
                return p
            if seen > limit:
                return None
    return None


def preflight(source_root: str, output_root: str, mode: str) -> PreflightResult:
    """Prove that *mode* works from *source_root* into *output_root*.

    Never writes into the source: it links an existing source file into a temp
    folder inside the output, compares inodes, and cleans up.
    """
    src = Path(source_root)
    out = Path(output_root)
    if not src.is_dir():
        return PreflightResult(False, mode, f"Source folder {src} does not exist.")
    try:
        out.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return PreflightResult(False, mode, f"Can't create output folder {out}: {exc.strerror}.",
                               "Check the container's PUID/PGID can write there.")
    if not os.access(out, os.W_OK):
        return PreflightResult(False, mode, f"Output folder {out} is not writable.",
                               "Check the container's PUID/PGID can write there.")
    if _is_inside(out, src) or _is_inside(src, out):
        return PreflightResult(False, mode, "The output folder can't be inside the source folder (or the other way around).",
                               "Pick sibling folders, for example /data/downloads/audiobooks and /data/media/audiobooks.")

    if mode == LinkMode.COPY:
        return PreflightResult(True, mode, "Copy mode works but every book takes its full size again.")

    sample = _first_file(src)
    if sample is None:
        same_dev = src.stat().st_dev == out.stat().st_dev
        if mode == LinkMode.HARDLINK and not same_dev:
            return PreflightResult(False, mode, "Source and output are on different filesystems.", EXDEV_HINT)
        return PreflightResult(True, mode, "Looks good. The source is empty, so the real test runs on the first file.")

    tmpdir = Path(tempfile.mkdtemp(prefix=".quackaloger-preflight-", dir=out))
    probe = tmpdir / "probe"
    try:
        if mode == LinkMode.HARDLINK:
            os.link(sample, probe)
            if probe.stat().st_ino != sample.stat().st_ino:
                return PreflightResult(False, mode, "Linked file has a different inode.", EXDEV_HINT)
            return PreflightResult(True, mode, "Hard links work. Library files use no extra space.",
                                   tested_with=str(sample))
        os.symlink(os.path.abspath(sample), probe)
        if not probe.exists():
            return PreflightResult(False, mode, "Symlink points at a path that doesn't resolve.")
        return PreflightResult(
            True, mode,
            "Symlinks work here. Make sure Audiobookshelf / Book Orbit mount the source at the same path, "
            "or the links will look broken to them.",
            tested_with=str(sample),
        )
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            return PreflightResult(False, mode, "Hard links can't cross between these folders (EXDEV).", EXDEV_HINT)
        if exc.errno in (errno.EPERM, errno.EACCES):
            return PreflightResult(False, mode, f"Permission denied creating a link: {exc.strerror}.",
                                   "On Unraid, enable Settings > Global Share Settings > Tunable (support Hard Links).")
        return PreflightResult(False, mode, f"Link test failed: {exc.strerror or exc}.")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _is_inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def same_file(a: Path, b: Path) -> bool:
    try:
        sa, sb = a.stat(), b.stat()
    except OSError:
        return False
    return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


def place(src: Path, dest: Path, mode: str) -> str:
    """Create *dest* from *src* using *mode*. Idempotent.

    Returns ``created``, ``unchanged`` or ``replaced``. Raises :class:`LinkError`
    if *dest* exists and is something we did not create.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    existed = dest.exists() or dest.is_symlink()
    if existed:
        if mode == LinkMode.HARDLINK and same_file(src, dest):
            return "unchanged"
        if mode == LinkMode.SYMLINK and dest.is_symlink() and os.readlink(dest) == os.path.abspath(src):
            return "unchanged"
        if mode == LinkMode.COPY and dest.is_file() and dest.stat().st_size == src.stat().st_size:
            return "unchanged"
        raise LinkError(errno.EEXIST, f"{dest} already exists and is not ours")

    if mode == LinkMode.HARDLINK:
        try:
            os.link(src, dest)
        except OSError as exc:
            if exc.errno == errno.EXDEV:
                raise LinkError(errno.EXDEV, "Hard link crosses filesystems. " + EXDEV_HINT) from exc
            raise
    elif mode == LinkMode.SYMLINK:
        os.symlink(os.path.abspath(src), dest)
    elif mode == LinkMode.COPY:
        tmp = dest.with_name(dest.name + ".quack-tmp")
        shutil.copy2(src, tmp)
        os.replace(tmp, dest)
    else:  # pragma: no cover
        raise ValueError(f"Unknown link mode {mode}")
    return "created"


def write_generated(dest: Path, content: bytes) -> None:
    """Write a generated sidecar atomically (a real, small file)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_symlink():
        dest.unlink()
    tmp = dest.with_name(dest.name + ".quack-tmp")
    tmp.write_bytes(content)
    os.replace(tmp, dest)


def remove_ours(dest: Path, output_root: Path) -> bool:
    """Remove a file we created and prune empty folders up to *output_root*."""
    try:
        dest.resolve(strict=False).relative_to(output_root.resolve())
    except ValueError:
        # Never touch anything outside the library.
        return False
    removed = False
    if dest.is_symlink() or dest.is_file():
        dest.unlink()
        removed = True
    prune_empty_dirs(dest.parent, output_root)
    return removed


def prune_empty_dirs(start: Path, stop: Path) -> None:
    stop = stop.resolve()
    cur = start
    while True:
        try:
            resolved = cur.resolve()
        except OSError:
            return
        if resolved == stop or stop not in resolved.parents:
            return
        try:
            cur.rmdir()
        except OSError:
            return
        cur = cur.parent
