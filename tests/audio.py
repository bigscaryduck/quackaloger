"""Build tiny but valid MP3 files (no ffmpeg needed) with ID3 tags for tests."""

from __future__ import annotations

from pathlib import Path

# MPEG-1 Layer III, 128 kbps, 44.1 kHz, no padding -> 417-byte frames of 1152 samples.
_HEADER = bytes([0xFF, 0xFB, 0x90, 0x64])
_FRAME = _HEADER + bytes(417 - 4)
_FRAME_SECONDS = 1152 / 44100


def make_mp3(path: Path, seconds: float = 2.0, **tags: str) -> Path:
    from mutagen.id3 import ID3, TALB, TCOM, TIT2, TPE1, TPE2, TRCK, TXXX

    path.parent.mkdir(parents=True, exist_ok=True)
    frames = max(1, int(seconds / _FRAME_SECONDS))
    path.write_bytes(_FRAME * frames)
    if tags:
        id3 = ID3()
        mapping = {"title": TIT2, "album": TALB, "artist": TPE1, "albumartist": TPE2, "composer": TCOM,
                   "tracknumber": TRCK}
        for k, v in tags.items():
            if k in mapping:
                id3.add(mapping[k](encoding=3, text=[v]))
            else:
                id3.add(TXXX(encoding=3, desc=k.upper(), text=[v]))
        id3.save(path)
    return path
