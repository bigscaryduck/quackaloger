"""Comics vertical: Komga, Book Orbit and Kavita libraries from raw comic downloads.

One item is one archive file (an issue, annual, TPB ...). Items are grouped into
series (a ComicVine "volume" such as Batman (2016)). Files are hard linked when their
own ComicInfo.xml already agrees with the match; otherwise, depending on the
library's metadata mode, a tagged CBZ copy is built in the library. Downloads are
never changed.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import Any

from quackaloger.core import naming
from quackaloger.core.verticals import (
    CollectionSpec,
    FieldSpec,
    MatchCandidate,
    Placement,
    PlannedFile,
    PresetSpec,
    ProgressFn,
    ScannedItem,
    register,
)
from quackaloger.verticals.comics import archive, comicinfo, providers, scanner, sidecars
from quackaloger.verticals.comics import identify as ident
from quackaloger.verticals.comics.parsing import issue_sort_key, normalize_issue, normalize_series

TOKENS = ["series", "start_year", "publisher", "imprint", "volume", "issue", "issue_title", "cover_year",
          "cover_month", "format", "annual", "cv_id"]

FOLDER_PATTERN = "{series} ({start_year})"
KOMGA_FOLDER = "[{publisher}/]{series} ({start_year})"
FILE_PATTERN = "{series} ({start_year}) #{issue:03}"

COMMON_DEFAULTS = {
    "file_pattern": FILE_PATTERN,
    "metadata_mode": "when_needed",
    "on_source_removed": "keep",
}
METADATA_MODES = {
    "link": "Link only",
    "when_needed": "Tag when needed",
    "always": "Always tag",
}

LIST_FIELDS = {"writers", "pencillers", "inkers", "colorists", "letterers", "cover_artists", "editors",
               "characters", "teams", "locations", "story_arcs", "genres"}
META_FIELDS = ["series", "issue", "issue_title", "start_year", "volume_number", "publisher", "imprint",
               "cover_date", "cover_year", "cover_month", "format", "summary", *sorted(LIST_FIELDS), "language",
               "age_rating", "count_of_issues", "cv_volume_id", "cv_issue_id", "cv_issue_url", "series_url",
               "series_description", "series_image"]
COLLECTED = ("TPB", "HC", "GN", "Omnibus")
LINK_EXT = {".zip": ".cbz", ".rar": ".cbr", ".7z": ".cb7"}
_ID = re.compile(r"(40[05]0)-(\d+)")


class ComicsVertical:
    id = "comics"
    label = "Comics"
    item_noun = "comic"
    item_noun_plural = "comics"
    icon = "book"
    groups_items = True
    supports_layout = False  # one file is one item; no manual split / merge
    options_template = "partials/options_comics.html"
    ui = {
        "match_heading": "Is this the right issue?",
        "match_help": "Pick the correct match, search again, or paste a ComicVine link or id.",
        "id_placeholder": "Or paste a ComicVine link, or an id like 4000-123456 (issue) or 4050-91273 (series)",
        "id_button": "Use ComicVine id",
        "id_pattern": "",
        "id_missing": "Paste a ComicVine link or id first.",
        "id_not_found": "Couldn't find {id} on ComicVine. Check the id and your API key in Settings.",
        "people_prefix": "by",
        "files_label": "comic file",
        "unit": "issue",
        "search_fields": "title:Series,issue:Issue #,year:Year",
        "source_placeholder": "/data/downloads/comics",
        "output_placeholder": "/data/media/comics_komga",
        "name_placeholder": "Komga",
        "pattern_help": "Folder for each series. Wrap optional parts in [ ] so they disappear when empty.",
        "threshold_help": "90% means series name, issue number and year all agree.",
        "keep_help": "Keep the comic in the library (hard links keep the data)",
    }

    # -- configuration ----------------------------------------------------

    def presets(self) -> list[PresetSpec]:
        return [
            PresetSpec(
                id="komga", label="Komga",
                tagline="Publisher / Series (Year) / Series (Year) #001",
                description=(
                    "One folder per series, which is how Komga builds series. A series.json (Mylar format) "
                    "gives Komga the publisher, summary, status and issue count. Files whose own tags are "
                    "missing or wrong get a tagged copy, the rest are hard links."
                ),
                defaults={"pattern": KOMGA_FOLDER, "write_series_json": True, **COMMON_DEFAULTS},
                tokens=TOKENS,
            ),
            PresetSpec(
                id="bookorbit", label="Book Orbit",
                tagline="Series (Year) / Series (Year) #001",
                description=(
                    "Kavita and Komga style series folders, which Book Orbit recognizes. Set the comics library "
                    "to read-only in Book Orbit: when it writes edits into a CBZ it replaces the file, which "
                    "breaks the hard link and doubles the space."
                ),
                defaults={"pattern": FOLDER_PATTERN, "write_series_json": False, **COMMON_DEFAULTS},
                tokens=TOKENS,
            ),
            PresetSpec(
                id="kavita", label="Kavita",
                tagline="Series (Year) / Series (Year) #001",
                description=(
                    "The layout Kavita's ComicVine library type expects. Kavita reads Series and Volume from "
                    "ComicInfo.xml, so keep tagging on."
                ),
                defaults={"pattern": FOLDER_PATTERN, "write_series_json": False, **COMMON_DEFAULTS},
                tokens=TOKENS,
            ),
            PresetSpec(
                id="custom", label="Custom",
                tagline="Your own folder and file patterns",
                description="Start from the Komga layout and change it however you like.",
                defaults={"pattern": KOMGA_FOLDER, "write_series_json": True, **COMMON_DEFAULTS},
                tokens=TOKENS,
            ),
        ]

    def preset(self, preset_id: str) -> PresetSpec:
        for p in self.presets():
            if p.id == preset_id:
                return p
        return self.presets()[0]

    def parse_options(self, form) -> dict[str, Any]:
        mode = form.get("metadata_mode") or "when_needed"
        return {
            "file_pattern": (form.get("file_pattern") or "").strip(),
            "metadata_mode": mode if mode in METADATA_MODES else "when_needed",
            "write_series_json": form.get("write_series_json") == "on",
        }

    def validate_options(self, options: dict[str, Any], preset: PresetSpec) -> dict[str, str]:
        if not options.get("file_pattern"):
            options["file_pattern"] = preset.defaults["file_pattern"]
        err = naming.validate(options["file_pattern"], TOKENS)
        return {"file_pattern": err} if err else {}

    def fields(self) -> list[FieldSpec]:
        return [
            FieldSpec("series", "Series", wide=True),
            FieldSpec("issue", "Issue #", help="1, 1.5, 0, 1.MU ..."),
            FieldSpec("start_year", "Series start year", help="The (Year) readers use to tell runs apart"),
            FieldSpec("issue_title", "Issue title", wide=True),
            FieldSpec("publisher", "Publisher"),
            FieldSpec("format", "Format", help="Issue, Annual, TPB, HC, GN, One-Shot, Omnibus"),
            FieldSpec("cover_date", "Cover date", help="YYYY-MM-DD"),
            FieldSpec("writers", "Writers", "list", help="Separate several with commas"),
            FieldSpec("pencillers", "Artists", "list"),
            FieldSpec("cover_artists", "Cover artists", "list"),
            FieldSpec("characters", "Characters", "list", wide=True),
            FieldSpec("story_arcs", "Story arcs", "list"),
            FieldSpec("summary", "Summary", "textarea", wide=True),
        ]

    # -- scanning ------------------------------------------------------------

    def scan(self, source_root: str, progress: ProgressFn | None = None,
             layout: dict[str, str] | None = None) -> list[ScannedItem]:
        # Every comic file is its own item, so manual split / merge fixes don't apply.
        return scanner.scan(source_root, progress)

    def extract_cover(self, source_root: str, item: Any, files: Iterable[Any]) -> bytes | None:
        first = next(iter(files), None)
        return archive.first_page(Path(source_root) / first.rel_path) if first else None

    # -- metadata ------------------------------------------------------------

    def file_details(self, path: str) -> dict[str, Any]:
        """What's inside one comic file, for the "Tags" view."""
        p = Path(path)
        try:
            info = archive.inspect(p)
        except archive.ArchiveError as exc:
            return {"info": {}, "tags": [], "error": str(exc)}
        out: dict[str, Any] = {"info": {"Format": info.kind.upper(), "Pages": str(info.page_count)}, "tags": []}
        if info.nested_archives:
            out["info"]["Archives inside"] = str(len(info.nested_archives))
        if info.comicinfo:
            import xml.etree.ElementTree as ET

            try:
                root = ET.fromstring(info.comicinfo)
                out["tags"] = [(c.tag, (c.text or "").strip()) for c in root if (c.text or "").strip()]
            except ET.ParseError:
                out["error"] = "ComicInfo.xml is there but can't be read."
        else:
            out["info"]["ComicInfo.xml"] = "none"
        return out

    def effective(self, item: Any) -> dict[str, Any]:
        detected = dict(item.detected or {})
        meta: dict[str, Any] = {k: detected.get(k) for k in META_FIELDS if detected.get(k) not in (None, "", [])}
        for k, v in (item.matched or {}).items():
            if v not in (None, "", []):
                meta[k] = v
        for k, v in (item.overrides or {}).items():
            meta[k] = v
        if not meta.get("series"):
            meta["series"] = PurePosixPath(item.source_rel).stem
        if meta.get("cover_date") and not meta.get("cover_year"):
            meta["cover_year"] = str(meta["cover_date"])[:4]
        meta["page_count"] = detected.get("page_count", 0)
        return meta

    def display(self, meta: dict[str, Any]) -> dict[str, str]:
        series = meta.get("series") or "Unknown series"
        issue = meta.get("issue") or ""
        fmt = meta.get("format") or ""
        if issue and fmt in COLLECTED:
            title = f"{series} Vol. {issue}"
        elif issue:
            title = f"{series} #{issue}"
        else:
            title = series
        writers = meta.get("writers") or []
        year = meta.get("start_year") or ""
        return {
            "title": title,
            "subtitle_line": meta.get("issue_title") or "",
            "creator": meta.get("publisher") or (writers[0] if writers else "Unknown publisher"),
            "series_line": f"{series} ({year})" if year else series,
            "people_line": ", ".join(writers[:3]),
            "sort": f"{normalize_series(series)}|{year}|{issue_sort_key(issue)}",
        }

    def collection_for(self, item: Any, meta: dict[str, Any]) -> CollectionSpec | None:
        series = meta.get("series") or ""
        if not series:
            return None
        year = meta.get("start_year") or ""
        title = f"{series} ({year})" if year else series
        data = {k: meta.get(k) for k in ("series", "start_year", "publisher", "count_of_issues", "cv_volume_id",
                                         "series_url", "series_image", "format") if meta.get(k)}
        if meta.get("cv_volume_id"):
            return CollectionSpec(f"comicvine:{meta['cv_volume_id']}", title, data)
        return CollectionSpec(f"guess:{normalize_series(series)}|{year}", title, data)

    def item_issues(self, item: Any, meta: dict[str, Any]) -> list[str]:
        out = []
        det = item.detected or {}
        if det.get("unreadable"):
            out.append("Archive can't be read")
        if not meta.get("issue") and (meta.get("format") or "") not in ("One-Shot", "GN"):
            out.append("No issue number")
        return out

    def template_values(self, meta: dict[str, Any]) -> dict[str, Any]:
        fmt = meta.get("format") or ""
        return {
            "series": meta.get("series") or "Unknown Series",
            "start_year": meta.get("start_year") or "",
            "publisher": meta.get("publisher") or "",
            "imprint": meta.get("imprint") or "",
            "volume": meta.get("volume_number") or "",
            "issue": meta.get("issue") or "",
            "issue_title": meta.get("issue_title") or "",
            "cover_year": meta.get("cover_year") or "",
            "cover_month": f"{int(meta['cover_month']):02d}" if str(meta.get("cover_month") or "").isdigit() else "",
            "format": fmt if fmt != "Issue" else "",
            "annual": "Annual" if fmt == "Annual" else "",
            "cv_id": meta.get("cv_volume_id") or "",
        }

    def sample_meta(self) -> dict[str, Any]:
        return {"series": "Batman", "start_year": 2016, "issue": "5", "publisher": "DC Comics",
                "issue_title": "I Am Gotham, Part Five", "cover_year": 2016}

    def sample_metas(self) -> list[dict[str, Any]]:
        return [self.sample_meta(),
                {"series": "Saga", "start_year": 2012, "issue": "1", "publisher": "Image", "format": "TPB"}]

    def parse_field(self, name: str, raw: str) -> Any:
        raw = (raw or "").strip()
        if name in LIST_FIELDS:
            return [v.strip() for v in re.split(r"[,;]", raw) if v.strip()]
        if name == "issue":
            return normalize_issue(raw)
        if name == "start_year":
            return int(raw) if raw.isdigit() else ""
        return raw

    def format_field(self, name: str, value: Any) -> str:
        if isinstance(value, list):
            return ", ".join(str(v) for v in value)
        return "" if value is None else str(value)

    # -- identification -------------------------------------------------------

    def effective_for_matching(self, item: Any) -> dict[str, Any]:
        det = dict(item.detected or {})
        local = {k: det.get(k) for k in META_FIELDS if det.get(k) not in (None, "", [])}
        local["page_count"] = det.get("page_count", 0)
        for k, v in (item.overrides or {}).items():
            if v not in (None, "", []):
                local[k] = v
        if not local.get("series"):
            local["series"] = (det.get("from_name") or {}).get("series") or PurePosixPath(item.source_rel).stem
        return local

    def _provider(self, prefs: dict[str, Any]):
        return providers.build_provider(prefs)

    def identify(self, item: Any, prefs: dict[str, Any]) -> list[MatchCandidate]:
        cv = self._provider(prefs)
        if not cv.configured:
            return []
        cands = ident.identify(self.effective_for_matching(item), cv)
        if cands and cands[0].score >= float(prefs.get("min_match_score", 0.5)):
            ident.enrich(cands[0], cv)
        return cands

    def search(self, query: dict[str, str], item: Any, prefs: dict[str, Any]) -> list[MatchCandidate]:
        cv = self._provider(prefs)
        if not cv.configured:
            return []
        local = self.effective_for_matching(item)
        local.pop("cv_issue_id", None)
        if query.get("title"):
            local["series"] = query["title"]
            local.pop("start_year", None)
        if query.get("issue"):
            local["issue"] = normalize_issue(query["issue"])
        if (query.get("year") or "").isdigit():
            local["start_year"] = int(query["year"])
        return ident.identify(local, cv, limit=15)

    def lookup(self, external_id: str, item: Any, prefs: dict[str, Any]) -> MatchCandidate | None:
        cv = self._provider(prefs)
        if not cv.configured:
            return None
        text = external_id.strip()
        local = self.effective_for_matching(item)
        m = _ID.search(text)
        if m:
            kind, num = m.groups()
        elif text.isdigit():
            kind, num = "4000", text
        else:
            return None
        c = ident.by_issue_id(local, cv, num) if kind == "4000" else ident.issue_in_volume(local, cv, num)
        if c:
            ident.enrich(c, cv)
        return c

    def candidate_summary(self, c: dict[str, Any]) -> dict[str, str]:
        series = c.get("series", "")
        year = c.get("start_year") or ""
        issue = c.get("issue") or ""
        return {
            "title": f"{series} #{issue}" if issue else f"{series} (series only, issue not found)",
            "subtitle": c.get("issue_title", ""),
            "creator": c.get("publisher", ""),
            "people": ", ".join((c.get("writers") or [])[:2]),
            "series": f"{series} ({year})" if year else series,
            "year": str(c.get("cover_date") or "")[:7],
            "length": c.get("format") if c.get("format") not in (None, "", "Issue") else "",
        }

    # -- output ------------------------------------------------------------------

    def _needs_tags(self, item: Any, meta: dict[str, Any], options: dict[str, Any]) -> bool:
        det = item.detected or {}
        if det.get("archive") not in ("zip", "rar", "7z") or det.get("unreadable"):
            return False  # PDFs and broken files can only be linked
        mode = options.get("metadata_mode", "when_needed")
        if mode == "always":
            return True
        if mode == "link":
            return False
        return not comicinfo.agrees(det.get("comicinfo") or {}, meta)

    def plan_placement(self, item: Any, files: Iterable[Any], meta: dict[str, Any],
                       options: dict[str, Any], preset: str) -> Placement:
        defaults = self.preset(preset).defaults
        values = self.template_values(meta)
        folder = naming.render(options.get("pattern") or defaults["pattern"], values, TOKENS)
        stem = naming.render(options.get("file_pattern") or defaults["file_pattern"], values, TOKENS)
        planned: list[PlannedFile] = []
        media = [f for f in files if f.role == "media"]
        for f in media[:1]:
            src_ext = PurePosixPath(f.rel_path).suffix.lower()
            if self._needs_tags(item, meta, options):
                xml = comicinfo.build(meta, (item.detected or {}).get("page_count", 0))
                key = hashlib.sha1(xml + f"|{f.size}|{int(f.mtime)}|v1".encode()).hexdigest()
                planned.append(PlannedFile(dest_rel=f"{folder}/{stem}.cbz", src_rel=f.rel_path,
                                           builder=_cbz_builder(xml), build_key=key))
            else:
                ext = LINK_EXT.get(src_ext, src_ext)
                planned.append(PlannedFile(dest_rel=f"{folder}/{stem}{ext}", src_rel=f.rel_path))
        if options.get("write_series_json", defaults.get("write_series_json")) and meta.get("cv_volume_id"):
            planned.append(PlannedFile(dest_rel=f"{folder}/series.json", content=sidecars.series_json(meta),
                                       shared=True))
        return Placement(folder_rel=folder, files=planned, exclusive_folder=False)


def _cbz_builder(xml: bytes):
    def build(src: Path, dest: Path) -> None:
        archive.build_cbz(src, dest, xml)

    return build


VERTICAL = register(ComicsVertical())
