"""Audiobooks vertical: Audiobookshelf and Book Orbit libraries from raw downloads."""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from pathlib import PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, Field

from quackaloger.core import naming
from quackaloger.core.verticals import (
    FieldSpec,
    MatchCandidate,
    Placement,
    PlannedFile,
    PresetSpec,
    ProgressFn,
    ScannedItem,
    register,
)
from quackaloger.verticals.audiobooks import identify as ident
from quackaloger.verticals.audiobooks import providers, scanner, sidecars, tags

TOKENS = ["author", "authors", "title", "subtitle", "series", "sequence", "narrator", "year", "asin", "publisher"]

ABS_PATTERN = "{author}/[{series}/][Book {sequence} - ]{title}[ {{{narrator}}}]"
ORBIT_PATTERN = "{author}/[{series} {sequence:02} - ]{title}"

COMMON_DEFAULTS = {
    "write_opf": True,
    "link_cover": True,
    "include_extras": True,
    "on_source_removed": "keep",
}

LIST_FIELDS = {"authors", "narrators", "genres"}
META_FIELDS = ["title", "subtitle", "authors", "narrators", "series", "sequence", "year", "publisher",
               "description", "genres", "asin", "isbn", "language", "release_date", "runtime_min"]


#: Fields the AI helper may fill in. They sit between file tags and the user's own edits.
AI_FIELDS = ("title", "authors", "narrators", "series", "sequence", "year")
#: Tags worth sending. Long free text (descriptions, lyrics) is left out.
AI_TAGS = ("title", "album", "artist", "albumartist", "narrator", "composer", "series", "series-part",
           "date", "publisher", "asin", "isbn", "subtitle", "track", "disc", "genre")
AI_MAX_FILES = 40

AI_SYSTEM = """You identify audiobooks for a home media library from file names, folder names, \
embedded tags and track lengths. Nothing else about the files is available.

Work out the single book these files belong to: its title (without series name or book \
number), author(s), narrator(s), series name and book number in that series. Use what you \
know about published audiobooks to fix messy names, but only state what the evidence \
supports. Leave a field empty (or an empty list) rather than guess. Book numbers are plain \
numbers such as "3" or "2.5", never "Book 3". A full audiobook usually runs 4 to 30 hours, \
so several files that each run that long are usually different books: set several_books \
to true in that case. Keep reasoning to one or two sentences."""


class AudiobookGuess(BaseModel):
    title: str = Field(description="Book title without series or number")
    authors: list[str]
    narrators: list[str]
    series: str
    sequence: str = Field(description="Book number in the series, e.g. 3 or 2.5, empty if none")
    year: str
    several_books: bool = Field(description="True if these files are more than one book")
    confidence: Literal["high", "medium", "low"]
    reasoning: str


def _hms(seconds: float) -> str:
    seconds = int(seconds or 0)
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


class AudiobooksVertical:
    id = "audiobooks"
    label = "Audiobooks"
    item_noun = "audiobook"
    item_noun_plural = "audiobooks"
    icon = "headphones"
    groups_items = False
    options_template = "partials/options_audiobooks.html"
    ui = {
        "match_heading": "Is this the right book?",
        "match_help": "Pick the correct match, search again, or paste an ASIN from audible.com.",
        "id_placeholder": "Or paste an ASIN, like B002UZMLXM",
        "id_button": "Use ASIN",
        "id_pattern": "[A-Za-z0-9]{10}",
        "id_missing": "Type an ASIN first.",
        "id_not_found": "Couldn't find {id}. Check the ASIN and region in Settings.",
        "people_prefix": "read by",
        "files_label": "audio",
        "unit": "book",
        "search_fields": "title:Title,author:Author",
        "source_placeholder": "/data/downloads/audiobooks",
        "output_placeholder": "/data/media/audiobooks_abs",
        "name_placeholder": "Audiobookshelf",
        "pattern_help": "",
        "threshold_help": "90% means title, author and usually the book number or length all agree.",
        "keep_help": "Keep the book in the library (hard links keep the data)",
    }

    def parse_options(self, form) -> dict[str, Any]:
        return {flag: form.get(flag) == "on" for flag in ("write_opf", "link_cover", "include_extras")}

    def validate_options(self, options: dict[str, Any], preset: PresetSpec) -> dict[str, str]:
        return {}

    def item_issues(self, item: Any, meta: dict[str, Any]) -> list[str]:
        return [] if meta.get("authors") else ["No author"]

    def extract_cover(self, source_root: str, item: Any, files: Iterable[Any]) -> bytes | None:
        from pathlib import Path

        first = next((f for f in files if f.role == "media"), None)
        if not first:
            return None
        try:
            import mutagen

            f = mutagen.File(str(Path(source_root) / first.rel_path))
            tags = getattr(f, "tags", None) or {}
            if hasattr(tags, "getall"):
                pics = tags.getall("APIC")
                return pics[0].data if pics else None
            if "covr" in tags:
                return bytes(tags["covr"][0])
        except Exception:
            return None
        return None

    def sample_metas(self) -> list[dict[str, Any]]:
        return [self.sample_meta(),
                {"authors": ["Andy Weir"], "title": "Project Hail Mary", "narrators": ["Ray Porter"], "year": "2021"}]

    # -- configuration ----------------------------------------------------

    def presets(self) -> list[PresetSpec]:
        return [
            PresetSpec(
                id="audiobookshelf", label="Audiobookshelf",
                tagline="Author / Series / Book N - Title {Narrator}",
                description=(
                    "The layout Audiobookshelf documents. Series and book number are in the folder name, "
                    "the narrator goes in curly braces, discs stay in Disc N sub-folders, and a metadata.opf "
                    "is written next to the audio."
                ),
                defaults={"pattern": ABS_PATTERN, **COMMON_DEFAULTS},
                tokens=TOKENS,
            ),
            PresetSpec(
                id="bookorbit", label="Book Orbit",
                tagline="Author / Series 01 - Title, plus metadata.opf",
                description=(
                    "One folder per book under its author, which is what Book Orbit's Folder as Book mode wants. "
                    "Series and number come from metadata.opf. Book Orbit reads tags in the audio file first "
                    "by default and then ignores metadata.opf, so in the Book Orbit library's settings set "
                    "\"Book details come from\" to \"metadata.opf file\" first. Book numbers are zero padded "
                    "so they sort."
                ),
                defaults={"pattern": ORBIT_PATTERN, **COMMON_DEFAULTS},
                tokens=TOKENS,
            ),
            PresetSpec(
                id="custom", label="Custom",
                tagline="Your own folder pattern",
                description="Start from the Audiobookshelf layout and change the pattern however you like.",
                defaults={"pattern": ABS_PATTERN, **COMMON_DEFAULTS},
                tokens=TOKENS,
            ),
        ]

    def preset(self, preset_id: str) -> PresetSpec:
        for p in self.presets():
            if p.id == preset_id:
                return p
        return self.presets()[0]

    def fields(self) -> list[FieldSpec]:
        return [
            FieldSpec("title", "Title", wide=True),
            FieldSpec("subtitle", "Subtitle", wide=True),
            FieldSpec("authors", "Authors", "list", help="Separate several with commas"),
            FieldSpec("narrators", "Narrators", "list", help="Separate several with commas"),
            FieldSpec("series", "Series"),
            FieldSpec("sequence", "Book #", "text", help="1, 2, 2.5 ..."),
            FieldSpec("year", "Year"),
            FieldSpec("publisher", "Publisher"),
            FieldSpec("asin", "ASIN"),
            FieldSpec("genres", "Genres", "list"),
            FieldSpec("description", "Description", "textarea", wide=True),
        ]

    # -- scanning ------------------------------------------------------------

    def scan(self, source_root: str, progress: ProgressFn | None = None,
             layout: dict[str, str] | None = None) -> list[ScannedItem]:
        return scanner.scan(source_root, progress, layout)

    # -- metadata ------------------------------------------------------------

    def effective(self, item: Any) -> dict[str, Any]:
        detected = self._with_ai(dict(item.detected or {}))
        meta: dict[str, Any] = {k: detected.get(k) for k in META_FIELDS if detected.get(k) not in (None, "", [])}
        for k, v in (item.matched or {}).items():
            if v not in (None, "", []):
                meta[k] = v
        for k, v in (item.overrides or {}).items():
            meta[k] = v
        meta.setdefault("title", detected.get("source_hints", {}).get("title") or PurePosixPath(item.source_rel).name)
        meta["duration_s"] = detected.get("duration_s", 0)
        return meta

    def display(self, meta: dict[str, Any]) -> dict[str, str]:
        authors = meta.get("authors") or []
        series = meta.get("series") or ""
        seq = meta.get("sequence") or ""
        return {
            "title": meta.get("title") or "Untitled",
            "creator": ", ".join(authors) if authors else "Unknown author",
            "series_line": f"{series} #{seq}" if series and seq else series,
            "people_line": ", ".join(meta.get("narrators") or []),
            "sort": f"{(authors[0] if authors else '').lower()}|{series.lower()}|{str(seq).zfill(6)}|{(meta.get('title') or '').lower()}",
        }

    def template_values(self, meta: dict[str, Any]) -> dict[str, Any]:
        authors = meta.get("authors") or ["Unknown Author"]
        narrators = meta.get("narrators") or []
        return {
            "author": authors[0],
            "authors": ", ".join(authors[:3]),
            "title": meta.get("title") or "Unknown Title",
            "subtitle": meta.get("subtitle") or "",
            "series": meta.get("series") or "",
            "sequence": meta.get("sequence") or "",
            "narrator": ", ".join(narrators[:3]),
            "year": meta.get("year") or "",
            "asin": meta.get("asin") or "",
            "publisher": meta.get("publisher") or "",
        }

    def sample_meta(self) -> dict[str, Any]:
        return {"authors": ["Brandon Sanderson"], "title": "The Final Empire", "series": "Mistborn",
                "sequence": "1", "narrators": ["Michael Kramer"], "year": "2006", "asin": "B002UZMLXM"}

    def parse_field(self, name: str, raw: str) -> Any:
        raw = (raw or "").strip()
        if name in LIST_FIELDS:
            from quackaloger.verticals.audiobooks.parsing import split_people

            if name == "genres":
                return [g.strip() for g in raw.split(",") if g.strip()]
            return split_people(raw.replace(";", ","))
        if name == "sequence":
            from quackaloger.verticals.audiobooks.parsing import normalize_sequence

            return normalize_sequence(raw) or ""
        if name == "asin":
            return raw.upper()
        return raw

    def format_field(self, name: str, value: Any) -> str:
        if isinstance(value, list):
            return ", ".join(str(v) for v in value)
        return "" if value is None else str(value)

    # -- identification -------------------------------------------------------

    def identify(self, item: Any, prefs: dict[str, Any]) -> list[MatchCandidate]:
        local = self.effective_for_matching(item)
        audible, audnexus = providers.build_providers(prefs)
        found: dict[str, MatchCandidate] = {}

        asin = local.get("asin")
        if asin:
            c = audible.get(asin) or (audnexus.get(asin) if audnexus else None)
            if c:
                found[c.external_id] = c
        if not found or not asin:
            seq = local.get("sequence")
            for q in ident.queries(local):
                for c in audible.search(**q, limit=10):
                    found.setdefault(c.external_id, c)
                # Enough to rank, unless we know the book number and haven't seen it yet.
                have_volume = not seq or any(ident.same_sequence(seq, c.data.get("sequence"))
                                             for c in found.values() if c.data.get("sequence"))
                if len(found) >= 12 and have_volume:
                    break
        return self._rank(local, list(found.values()))

    def search(self, query: dict[str, str], item: Any, prefs: dict[str, Any]) -> list[MatchCandidate]:
        local = self.effective_for_matching(item)
        audible, _ = providers.build_providers(prefs)
        q = {k: v for k, v in query.items() if v and k in ("title", "author", "keywords")}
        if not q:
            return []
        return self._rank(local, audible.search(**q, limit=15))

    def lookup(self, external_id: str, item: Any, prefs: dict[str, Any]) -> MatchCandidate | None:
        audible, audnexus = providers.build_providers(prefs)
        asin = external_id.strip().upper()
        c = audible.get(asin) or (audnexus.get(asin) if audnexus else None)
        if c:
            c.score, why = ident.score(self.effective_for_matching(item), c)
            c.data["why"] = why
        return c

    def file_details(self, path: str) -> dict[str, Any]:
        return tags.raw(path)

    # -- AI helper (optional vertical hook) ----------------------------------

    def ai_guess(self, item: Any, files: list[Any], source_root: str, provider: Any) -> dict[str, Any]:
        """Ask the AI provider who this book is. Sends names, tags and lengths only."""
        media = [f for f in files if getattr(f, "role", "media") == "media"]
        listing = []
        for f in sorted(media, key=lambda f: (f.position, f.rel_path))[:AI_MAX_FILES]:
            entry: dict[str, Any] = {"file": f.rel_path, "length": _hms(f.duration_s)}
            t = tags.read(os.path.join(source_root, f.rel_path)) if source_root else {}
            picked = {k: str(t[k])[:200] for k in AI_TAGS if t.get(k)}
            if picked:
                entry["tags"] = picked
            listing.append(entry)
        payload = {
            "folder": item.source_rel,
            "media_files": len(media),
            "total_length": _hms(sum(f.duration_s for f in media)),
            "files": listing,
        }
        if len(media) > AI_MAX_FILES:
            payload["note"] = f"Only the first {AI_MAX_FILES} of {len(media)} files are listed."
        prompt = "Identify this audiobook.\n\n" + json.dumps(payload, indent=1, ensure_ascii=False)
        guess = provider.extract(AI_SYSTEM, prompt, AudiobookGuess)
        out: dict[str, Any] = {
            "title": guess.title.strip(),
            "authors": [a.strip() for a in guess.authors if a.strip()],
            "narrators": [n.strip() for n in guess.narrators if n.strip()],
            "series": guess.series.strip(),
            "sequence": self.parse_field("sequence", guess.sequence),
            "year": guess.year.strip()[:4],
            "several_books": bool(guess.several_books) and len(media) > 1,
            "confidence": guess.confidence,
            "reasoning": guess.reasoning.strip()[:400],
        }
        return {k: v for k, v in out.items() if v not in ("", None, [])}

    @staticmethod
    def _with_ai(det: dict[str, Any]) -> dict[str, Any]:
        """Detected metadata with any AI suggestion laid over it."""
        ai = det.get("ai") or {}
        if not ai:
            return det
        det = dict(det)
        for k in AI_FIELDS:
            if ai.get(k):
                det[k] = ai[k]
        return det

    def effective_for_matching(self, item: Any) -> dict[str, Any]:
        """What we know locally, ignoring any previous provider match."""
        det = self._with_ai(dict(item.detected or {}))
        local = {k: det.get(k) for k in META_FIELDS if det.get(k)}
        local["source_hints"] = det.get("source_hints", {})
        local["duration_s"] = det.get("duration_s", 0)
        for k, v in (item.overrides or {}).items():
            if v:
                local[k] = v
        if not local.get("title"):
            local["title"] = local["source_hints"].get("title", "")
        if not local.get("authors"):
            local["authors"] = local["source_hints"].get("authors", [])
        return local

    def _rank(self, local: dict[str, Any], cands: list[MatchCandidate]) -> list[MatchCandidate]:
        for c in cands:
            c.score, why = ident.score(local, c)
            c.data["why"] = why
        cands.sort(key=lambda c: c.score, reverse=True)
        return cands

    def candidate_summary(self, c: dict[str, Any]) -> dict[str, str]:
        return {
            "title": c.get("title", ""),
            "subtitle": c.get("subtitle", ""),
            "creator": ", ".join(c.get("authors") or []),
            "people": ", ".join(c.get("narrators") or []),
            "series": f"{c.get('series')} #{c.get('sequence')}" if c.get("series") and c.get("sequence") else c.get("series", ""),
            "year": c.get("year", ""),
            "length": f"{int(c['runtime_min']) // 60}h {int(c['runtime_min']) % 60:02d}m" if c.get("runtime_min") else "",
        }

    # -- output ------------------------------------------------------------------

    def plan_placement(self, item: Any, files: Iterable[Any], meta: dict[str, Any],
                       options: dict[str, Any], preset: str) -> Placement:
        pattern = options.get("pattern") or self.preset(preset).defaults["pattern"]
        folder = naming.render(pattern, self.template_values(meta), TOKENS)
        planned: list[PlannedFile] = []
        used: set[str] = set()
        cover_name = ""
        for f in sorted(files, key=lambda f: f.position):
            name = PurePosixPath(f.rel_path).name
            if f.role == "media":
                sub = f"{folder}/{f.group}" if f.group else folder
                dest = f"{sub}/{naming.sanitize_segment(name) or name}"
            elif f.role == "cover":
                if not options.get("link_cover", True):
                    continue
                dest = f"{folder}/cover{PurePosixPath(name).suffix.lower()}"
                cover_name = cover_name or PurePosixPath(dest).name
            elif f.role == "extra":
                if not options.get("include_extras", True):
                    continue
                dest = f"{folder}/{naming.sanitize_segment(name) or name}"
            else:
                continue
            if dest in used:
                continue
            used.add(dest)
            planned.append(PlannedFile(dest_rel=dest, src_rel=f.rel_path))
        if options.get("write_opf", True):
            planned.append(PlannedFile(dest_rel=f"{folder}/metadata.opf", content=sidecars.build_opf(meta, cover_name)))
        return Placement(folder_rel=folder, files=planned)


VERTICAL = register(AudiobooksVertical())
