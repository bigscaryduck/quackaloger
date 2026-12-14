from __future__ import annotations

import errno
import os

import pytest

from quackaloger.core import linker, naming
from quackaloger.core.verticals import MatchCandidate
from quackaloger.verticals.audiobooks import identify, parsing
from quackaloger.verticals.audiobooks.providers import AudibleProvider

# ---- naming -------------------------------------------------------------------

@pytest.mark.parametrize("values,expected", [
    ({"author": "Brandon Sanderson", "series": "Mistborn", "sequence": "1", "title": "The Final Empire",
      "narrator": "Michael Kramer"}, "Brandon Sanderson/Mistborn/Book 1 - The Final Empire {Michael Kramer}"),
    ({"author": "Andy Weir", "title": "Project Hail Mary", "narrator": "Ray Porter"},
     "Andy Weir/Project Hail Mary {Ray Porter}"),
    ({"author": "A", "series": "S", "title": "T"}, "A/S/T"),
    ({"author": "AC/DC", "title": "Why: A Story?"}, "AC-DC/Why - A Story"),
])
def test_abs_pattern(values, expected):
    assert naming.render("{author}/[{series}/][Book {sequence} - ]{title}[ {{{narrator}}}]", values) == expected


def test_zero_pad_and_errors():
    assert naming.render("{author}/[{series} {sequence:02} - ]{title}",
                         {"author": "A", "series": "S", "sequence": "3", "title": "T"}) == "A/S 03 - T"
    assert naming.validate("{author}/[{title}", ["author", "title"]) == "Unclosed ["
    assert "Unknown token" in naming.validate("{bogus}", ["author"])


def test_segment_length_limited():
    seg = naming.sanitize_segment("x" * 400)
    assert len(seg.encode()) <= naming.MAX_SEGMENT_BYTES


# ---- parsing ------------------------------------------------------------------

def test_people_and_sequences():
    assert parsing.split_people("Sanderson, Brandon") == ["Brandon Sanderson"]
    assert parsing.split_people("Ann Leckie; Jane Doe & Bob Roe") == ["Ann Leckie", "Jane Doe", "Bob Roe"]
    assert parsing.normalize_sequence("Book 02") == "2"
    assert parsing.normalize_sequence("2.50") == "2.5"
    assert parsing.split_sequence("Vol. 3 - Title") == ("3", "Title")


def test_clean_text_strips_junk():
    assert parsing.clean_text("Dune (Unabridged) [MP3 64kbps] {Scott Brick} (1965)") == "Dune"


# ---- scoring ------------------------------------------------------------------

def _cand(**data):
    base = {"title": "", "authors": [], "narrators": [], "series": "", "sequence": "", "runtime_min": 0}
    base.update(data)
    return MatchCandidate(provider="audible", external_id="B000000000", data=base)


def test_score_prefers_right_book_number_and_length():
    local = {"title": "The Final Empire", "authors": ["Brandon Sanderson"], "sequence": "1", "duration_s": 24 * 3600}
    right = _cand(title="The Final Empire", authors=["Brandon Sanderson"], sequence="1", runtime_min=24 * 60 + 30)
    wrong = _cand(title="The Well of Ascension", authors=["Brandon Sanderson"], sequence="2", runtime_min=28 * 60)
    assert identify.score(local, right)[0] > 0.9
    assert identify.score(local, wrong)[0] < 0.6


def test_asin_tag_is_certain():
    c = _cand(title="Anything")
    c.external_id = "B002UZMLXM"
    assert identify.score({"asin": "B002UZMLXM"}, c)[0] == 1.0


def test_audible_product_parsing():
    c = AudibleProvider().parse({
        "asin": "B002UZMLXM", "title": "The Final Empire", "authors": [{"name": "Brandon Sanderson"}],
        "narrators": [{"name": "Michael Kramer"}], "series": [{"title": "Mistborn", "sequence": "1"}],
        "release_date": "2009-09-08", "runtime_length_min": 1484, "publisher_summary": "<p>Long ago&hellip;</p>",
        "product_images": {"500": "https://example.invalid/c.jpg"},
    })
    assert c.data["series"] == "Mistborn" and c.data["sequence"] == "1" and c.data["year"] == "2009"
    assert c.data["description"] == "Long ago…" and c.cover_url.endswith("c.jpg")


# ---- linker -------------------------------------------------------------------

def test_preflight_hardlink_ok(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.mp3").write_bytes(b"x")
    res = linker.preflight(str(tmp_path / "src"), str(tmp_path / "out"), "hardlink")
    assert res.ok and "no extra space" in res.message
    assert not list((tmp_path / "out").iterdir())  # probe cleaned up


def test_preflight_reports_exdev(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.mp3").write_bytes(b"x")

    def boom(*a, **k):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "link", boom)
    res = linker.preflight(str(tmp_path / "src"), str(tmp_path / "out"), "hardlink")
    assert not res.ok and "single volume" in res.hint


def test_preflight_rejects_nested(tmp_path):
    (tmp_path / "src").mkdir()
    res = linker.preflight(str(tmp_path / "src"), str(tmp_path / "src" / "lib"), "hardlink")
    assert not res.ok


def test_remove_ours_never_leaves_library(tmp_path):
    outside = tmp_path / "keep.txt"
    outside.write_text("keep")
    lib = tmp_path / "lib"
    lib.mkdir()
    assert linker.remove_ours(lib / ".." / "keep.txt", lib) is False
    assert outside.exists()


def test_dotted_scene_names_and_author_in_folder():
    from quackaloger.core.verticals import MatchCandidate
    from quackaloger.verticals.audiobooks.identify import score
    from quackaloger.verticals.audiobooks.parsing import clean_text

    assert clean_text("Children.of.Time.2015.MP3") == "Children of Time"
    local = {"title": "Children of Time", "authors": [],
             "source_hints": {"raw": "Adrian.Tchaikovsky.Children.of.Time"}}
    cand = MatchCandidate(external_id="B01", provider="audible",
                          data={"title": "Children of Time", "authors": ["Adrian Tchaikovsky"]})
    s, why = score(local, cand)
    assert s >= 0.85
    assert any("folder name" in w for w in why)


def test_access_log_hides_polling_requests():
    import logging

    from quackaloger.web.app import _QuietAccessFilter

    f = _QuietAccessFilter()

    def rec(path):
        return logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                                 ("1.2.3.4", "GET", path, "1.1", 200), None)

    assert not f.filter(rec("/activity/live"))
    assert not f.filter(rec("/healthz"))
    assert f.filter(rec("/libraries/1"))


def test_opf_subtitle_for_both_apps_and_no_cover_without_file():
    from quackaloger.verticals.audiobooks.sidecars import build_opf

    opf = build_opf({"title": "A & B", "subtitle": 'The "Sub"', "series": "S", "sequence": "2"}).decode()
    assert '<meta name="calibre:subtitle" content="The &quot;Sub&quot;"/>' in opf
    assert '<meta name="bookorbit:subtitle" content="The &quot;Sub&quot;"/>' in opf
    assert "<dc:title>A &amp; B</dc:title>" in opf
    assert "<manifest>" not in opf and 'name="cover"' not in opf
    import xml.dom.minidom

    xml.dom.minidom.parseString(build_opf({"title": "T"}, "cover.png"))
