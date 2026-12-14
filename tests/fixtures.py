"""A messy downloads folder like the ones real people have."""

from __future__ import annotations

from pathlib import Path

from tests.audio import make_mp3


def build_downloads(root: Path) -> Path:
    fe = root / "Brandon Sanderson - Mistborn 01 - The Final Empire [MP3 64kbps]"
    for n in range(1, 4):
        make_mp3(fe / f"{n:02d} - Chapter {n}.mp3", 3, album="The Final Empire", artist="Brandon Sanderson",
                 composer="Michael Kramer", title=f"Chapter {n}")
    (fe / "cover.jpg").write_bytes(b"\xff\xd8fakejpeg")

    phm = root / "Andy Weir - Project Hail Mary (2021) {Ray Porter}"
    make_mp3(phm / "Project Hail Mary.mp3", 4)

    exp = root / "The Expanse Books 1-2"
    make_mp3(exp / "The Expanse - Book 1 - Leviathan Wakes.mp3", 3, artist="James S. A. Corey")
    make_mp3(exp / "The Expanse - Book 2 - Caliban's War.mp3", 3, artist="James S. A. Corey")

    dune = root / "Frank Herbert - Dune"
    make_mp3(dune / "CD1" / "01.mp3", 2, album="Dune (Disc 1)", artist="Frank Herbert")
    make_mp3(dune / "CD1" / "02.mp3", 2, album="Dune (Disc 1)", artist="Frank Herbert")
    make_mp3(dune / "CD2" / "01.mp3", 2, album="Dune (Disc 2)", artist="Frank Herbert")
    (dune / "folder.jpg").write_bytes(b"\xff\xd8fakejpeg")

    make_mp3(root / "Some Loose Book.mp3", 2, album="Some Loose Book", artist="Loose Author")

    dl = root / "Still Downloading"
    make_mp3(dl / "01.mp3", 2)
    (dl / "02.mp3.part").write_bytes(b"partial")
    return root
