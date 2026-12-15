"""A render either finishes or fails naming the paper, and its fingerprint covers what it reads.
The fingerprint's inputs, a year that is not an integer, and an unexpected error in one note."""

import json
from pathlib import Path

import pytest

from zotwise.ingest import render_step
from zotwise.ingest.render_step import fingerprint_for
from zotwise.render import passes
from zotwise.render.errors import RenderError
from zotwise.render.hubs import pass_c
from zotwise.render.merges import load_merges
from zotwise.render.passes import INDEX_NAME, _load_yaml, load_notenames, pass_a, render_notes
from zotwise.render.paths import PAPER_DIR
from zotwise.render.zotero_meta import mismatch

from conftest import zotero_item
from ingest_fakes import config


def _rec(key: str, year, title: str = "A title") -> dict:
    return {"source": {"path": "x.pdf", "skill_version": "0.5.2", "pages": 3},
            "bib": {"title": title, "authors": [f"Ann {key.title()}"], "year": year, "venue": "V", "doi": None},
            "study_type": "experimental", "core_finding": "Found.", "concepts": {"topics": ["water"]}}


def _corpus(tmp_path: Path, records: dict) -> Path:
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    for key, record in records.items():
        (corpus / f"{key}.json").write_text(json.dumps(record))
    return corpus


# The fingerprint covers concepts_merges.yaml and the render format version.

def test_fingerprint_changes_with_the_merges_file_and_the_format_version(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    cfg.data_dir.mkdir()
    inventory = {"items": []}
    base = fingerprint_for(cfg, inventory, None)
    cfg.merges_path.write_text("- absorb_into: water\n  absorb: [H2O]\n")
    with_merges = fingerprint_for(cfg, inventory, None)
    assert with_merges != base
    monkeypatch.setattr(render_step, "RENDER_FORMAT_VERSION", render_step.RENDER_FORMAT_VERSION + 1)
    assert fingerprint_for(cfg, inventory, None) != with_merges


# A JSON year that is not an integer neither crashes nor matches.

def test_non_integer_json_year_is_a_year_mismatch_not_a_crash():
    item = zotero_item("K1", "A title", [("Ann", "Smith")], 1999)
    assert mismatch(_rec("smith", "1999a"), item) == ("year",)
    assert mismatch(_rec("smith", "1999"), item) == ()


def test_non_integer_year_renders_every_pass(tmp_path):
    corpus = _corpus(tmp_path, {"KAAA": _rec("aaa", "1999a"), "KBBB": _rec("bbb", 2001)})
    index, vault = tmp_path / "index", tmp_path / "vault"
    pass_a(corpus, index, None, {})
    assert not render_notes(corpus, vault, index, {}).failed
    report = pass_c(corpus, vault, _load_yaml(index / INDEX_NAME), load_notenames(index))
    assert report.failed == [] and (vault / PAPER_DIR / "Aaa - 1999a.md").exists()


# Any per-note exception fails that note only, as a RenderError would.

def test_unexpected_exception_in_one_note_fails_that_note_only(tmp_path, monkeypatch):
    corpus = _corpus(tmp_path, {"KAAA": _rec("aaa", 2000), "KBBB": _rec("bbb", 2001)})
    index, vault = tmp_path / "index", tmp_path / "vault"
    pass_a(corpus, index, None, {})
    real = passes.render_head

    def head(record, key, *args, **kwargs):
        if key == "KAAA":
            raise KeyError("boom")
        return real(record, key, *args, **kwargs)

    monkeypatch.setattr(passes, "render_head", head)
    report = render_notes(corpus, vault, index, {})
    assert report.failed == ["KAAA.json"] and (vault / PAPER_DIR / "Bbb - 2001.md").exists()


def test_unreadable_merges_file_is_a_render_error(tmp_path):
    path = tmp_path / "concepts_merges.yaml"
    path.write_text("- absorb_into: [unclosed\n")
    with pytest.raises(RenderError, match="concepts_merges.yaml"):
        load_merges(path)


def test_unreadable_corpus_json_is_skipped_and_named_by_pass_a(tmp_path):
    corpus = _corpus(tmp_path, {"KAAA": _rec("aaa", 2000)})
    (corpus / "KBAD.json").write_text("{cut")
    assert "KBAD.json" in pass_a(corpus, tmp_path / "index", None, {})
