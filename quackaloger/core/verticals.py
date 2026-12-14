"""The contract every media vertical implements.

A *vertical* is one kind of media (audiobooks today; movies, TV, ebooks later).
The core owns sources, libraries, approval, linking, jobs and the UI shell. A
vertical owns everything that depends on what the files *are*:

* how to walk a source folder and group files into items (``scan``),
* what hints can be read from the files (``detected`` metadata),
* how to look items up with metadata providers (``identify`` / ``search``),
* which metadata fields exist and how users edit them (``fields``),
* which output presets exist (Audiobookshelf, Book Orbit, Plex, ...),
* how an item maps to a folder and files in a library (``plan_placement``),
* which sidecar files to generate (``sidecars``).

Adding Movies later means adding ``quackaloger/verticals/movies`` that implements
this protocol and registering it; no core changes.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

# ---------------------------------------------------------------------------
# Data passed between the core and a vertical
# ---------------------------------------------------------------------------


@dataclass
class ScannedFile:
    rel_path: str            # relative to the source root
    role: str = "media"      # media | cover | sidecar | extra
    group: str = ""          # disc/part sub-folder to preserve in the output
    size: int = 0
    mtime: float = 0.0
    duration_s: float = 0.0
    position: int = 0


@dataclass
class ScannedItem:
    key: str                         # stable identity inside the source
    source_rel: str                  # folder/file the item lives in
    files: list[ScannedFile]
    detected: dict[str, Any] = field(default_factory=dict)

    @property
    def newest_mtime(self) -> float:
        return max((f.mtime for f in self.files), default=0.0)

    @property
    def fingerprint(self) -> str:
        parts = sorted(f"{f.rel_path}|{f.size}|{int(f.mtime)}" for f in self.files)
        import hashlib

        return hashlib.sha1("\n".join(parts).encode()).hexdigest()


@dataclass
class MatchCandidate:
    provider: str
    external_id: str
    data: dict[str, Any]             # vertical-defined metadata fields
    score: float = 0.0
    cover_url: str = ""


@dataclass
class FieldSpec:
    """One editable metadata field, shown on the item page."""

    name: str
    label: str
    kind: str = "text"               # text | textarea | number | list
    help: str = ""
    wide: bool = False


@dataclass
class PresetSpec:
    id: str
    label: str
    tagline: str
    description: str
    defaults: dict[str, Any]          # default Library.options for this preset
    #: Token names users can use in folder patterns for this vertical.
    tokens: list[str] = field(default_factory=list)


#: Writes a new file at ``dest`` (a temp path) from the source file ``src``.
Builder = Callable[[Path, Path], None]


@dataclass
class PlannedFile:
    """One file the projector should create inside a library.

    Exactly one of three kinds:

    * a link (or copy) of ``src_rel``, following the library's link mode,
    * a small generated file (``content``), such as metadata.opf,
    * a *built* file: a new file made from ``src_rel`` by ``builder``, for example a
      comic archive with ComicInfo.xml added. It costs disk space, so verticals only
      ask for one when a link can't do the job. ``build_key`` changes whenever the
      result would change (source file or metadata), so unchanged files are kept.
    """

    dest_rel: str                    # relative to the library output root
    src_rel: str = ""                # relative to the source root (links, builds)
    content: bytes | None = None     # generated files (sidecars)
    builder: Builder | None = None   # built files
    build_key: str = ""
    #: Shared by several items in the same folder (a comic series' series.json). Kept while
    #: any other item still has files in that folder.
    shared: bool = False

    @property
    def kind(self) -> str:
        if self.content is not None:
            return "generated"
        if self.builder is not None:
            return "built"
        return "link"


@dataclass
class Placement:
    folder_rel: str                  # the item's folder inside the library
    files: list[PlannedFile]
    #: True when the folder belongs to this item alone (one book per folder). False when
    #: many items share it (issues in a series folder): then clashes are per file, not per
    #: folder, and no " (2)" suffix is added.
    exclusive_folder: bool = True


@dataclass
class CollectionSpec:
    """The group an item belongs to (see :class:`quackaloger.models.Collection`)."""

    key: str
    title: str
    data: dict[str, Any] = field(default_factory=dict)


class RetryLater(Exception):
    """Raised by ``identify`` when a provider can't answer now (rate limit, outage).

    The item stays queued and is tried again on the next scan instead of being
    marked as failed.
    """


ProgressFn = Callable[[int, int, str], None]


class Vertical(Protocol):
    id: str
    label: str
    item_noun: str                   # "audiobook"
    item_noun_plural: str            # "audiobooks"

    def presets(self) -> list[PresetSpec]: ...

    def fields(self) -> list[FieldSpec]: ...

    def scan(self, source_root: str, progress: ProgressFn | None = None,
             layout: dict[str, str] | None = None) -> list[ScannedItem]:
        """Find items. *layout* maps a folder (relative to the source) to a manual
        ``"split"`` (one item per file) or ``"merge"`` (one item for the folder)."""
        ...

    def effective(self, item: Any) -> dict[str, Any]:
        """Merge detected < matched < overrides into the metadata used for output."""
        ...

    def display(self, meta: dict[str, Any]) -> dict[str, str]:
        """Short strings for lists: title, subtitle_line, creator, sort."""
        ...

    def identify(self, item: Any, prefs: dict[str, Any]) -> list[MatchCandidate]:
        """Automatic identification. Returns candidates, best first."""
        ...

    def search(self, query: dict[str, str], item: Any, prefs: dict[str, Any]) -> list[MatchCandidate]:
        """Manual search from the item page."""
        ...

    def lookup(self, external_id: str, item: Any, prefs: dict[str, Any]) -> MatchCandidate | None:
        """Fetch one candidate by provider id (e.g. an ASIN typed by the user)."""
        ...

    def plan_placement(self, item: Any, files: Iterable[Any], meta: dict[str, Any],
                       options: dict[str, Any], preset: str) -> Placement: ...

    def file_details(self, path: str) -> dict[str, Any]:
        """Raw metadata of one source file for the "Original" view:
        ``{"info": {label: value}, "tags": [(key, value)], "error": str?}``."""
        ...

    # Optional hooks (looked up with getattr, so older verticals don't need them):
    #
    # collection_for(item, meta) -> CollectionSpec | None
    #     Group items (comic series). Used for grouped review lists and bulk actions.
    # extract_cover(source_root, item, files) -> bytes | None
    #     Cover image from inside the media (embedded art, first comic page).
    # options_template: str
    #     Template with the vertical's library options (sidecars ...).
    # parse_options(form) -> dict
    #     Read those options from the library form.
    # validate_options(options, preset) -> dict[str, str]
    #     Field errors for the library form.
    # ui: dict[str, str]
    #     Wording for generic pages (what to call the match box, the id field ...).

    # Optional: ``ai_guess(item, files, source_root, provider) -> dict``. Build a text-only
    # description of the item, call ``provider.extract(system, prompt, schema)`` and return
    # metadata hints. The pipeline stores them as ``item.detected["ai"]``; the vertical lays
    # them over detected metadata in ``effective``/matching. A hint dict may also carry
    # ``several_books`` (suggest a split), ``confidence`` and ``reasoning`` for the UI.


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

_REGISTRY: dict[str, Vertical] = {}


def register(vertical: Vertical) -> Vertical:
    _REGISTRY[vertical.id] = vertical
    return vertical


def get_vertical(vertical_id: str) -> Vertical:
    _ensure_loaded()
    try:
        return _REGISTRY[vertical_id]
    except KeyError as exc:  # pragma: no cover - programming error
        raise KeyError(f"Unknown vertical {vertical_id!r}") from exc


def all_verticals() -> list[Vertical]:
    _ensure_loaded()
    return list(_REGISTRY.values())


def _ensure_loaded() -> None:
    if not _REGISTRY:
        import quackaloger.verticals  # noqa: F401  (registers built-in verticals)
