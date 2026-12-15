"""A JSON that will not parse is skipped and named by the index pass and the hub pass, so `zotwise index` and
`zotwise all` go on with the rest of the corpus instead of stopping. Fakes only."""

import json
import logging
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from zotwise import cli
from zotwise.config import Config
from zotwise.render.hubs import pass_c
from zotwise.render.passes import INDEX_NAME, NOTENAMES_NAME, _load_yaml, load_notenames, pass_a
from zotwise.render.paths import PAPER_DIR

from ingest_fakes import config


def _rec(name: str, year: int) -> dict:
    return {"source": {"path": "x.pdf", "skill_version": "0.5.2", "pages": 3},
            "bib": {"title": "A title", "authors": [f"Ann {name}"], "year": year, "venue": "V", "doi": None},
            "study_type": "experimental", "core_finding": "Found.", "concepts": {"topics": ["water"]}}


def _corpus(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for key, name, year in (("KAAA", "Aaa", 2000), ("KBBB", "Bbb", 2001)):
        (folder / f"{key}.json").write_text(json.dumps(_rec(name, year)))
    (folder / "KBAD.json").write_text("{cut")
    (folder / "KLST.json").write_text("[1, 2]")
    return folder


def test_pass_a_skips_and_names_a_json_that_will_not_parse(tmp_path, caplog):
    corpus = _corpus(tmp_path / "corpus")
    index = tmp_path / "index"
    with caplog.at_level(logging.ERROR):
        line = pass_a(corpus, index, None, {})
    assert set(load_notenames(index)) == {"KAAA", "KBBB"}
    water = [e for e in YAML(typ="safe").load((index / INDEX_NAME).read_text()) if e["canonical"] == "water"]
    assert water[0]["papers"] == 2
    assert "KBAD.json" in line and "KLST.json" in line and "2 unreadable" in line
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert any("KBAD.json" in m and "cannot be read as JSON" in m for m in errors)
    assert any("KLST.json" in m and "not a JSON object" in m for m in errors)


def test_pass_a_line_is_unchanged_when_every_json_parses(tmp_path):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "KAAA.json").write_text(json.dumps(_rec("Aaa", 2000)))
    assert "unreadable" not in pass_a(corpus, tmp_path / "index", None, {})


def test_pass_c_skips_and_names_a_json_that_will_not_parse(tmp_path, caplog):
    corpus = _corpus(tmp_path / "corpus")
    index, vault = tmp_path / "index", tmp_path / "vault"
    pass_a(corpus, index, None, {})
    with caplog.at_level(logging.ERROR):
        report = pass_c(corpus, vault, _load_yaml(index / INDEX_NAME), load_notenames(index), {})
    assert report.failed == [] and report.written
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert any("KBAD.json" in m for m in errors) and any("KLST.json" in m for m in errors)


@pytest.fixture()
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    c = config(tmp_path)
    (tmp_path / "vault").mkdir()
    _corpus(c.data_dir / "out" / "0.6.0")
    # An empty library snapshot: the papers render from their JSONs alone.
    c.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (c.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": [], "collections": []}))
    monkeypatch.setattr(cli, "load_config", lambda: c)
    return c


def test_zotwise_index_goes_on_past_an_unreadable_json(cfg, tmp_path, caplog):
    other = tmp_path / "ci"
    with caplog.at_level(logging.ERROR):
        assert cli.main(["index", "0.6.0", "--index-dir", str(other)]) == 0
    assert set(load_notenames(other)) == {"KAAA", "KBBB"} and (other / NOTENAMES_NAME).exists()
    assert "KBAD.json" in caplog.text


def test_zotwise_all_goes_on_past_an_unreadable_json(cfg, tmp_path, caplog):
    vault, other = tmp_path / "compare", tmp_path / "compare" / ".index"
    with caplog.at_level(logging.ERROR):
        code = cli.main(["all", "0.6.0", "--vault", str(vault), "--index-dir", str(other)])
    # The two readable papers get notes and hubs; the two unreadable ones fail their notes, named, so the
    # command still says something needs attention.
    assert code == 1
    assert (vault / PAPER_DIR / "Aaa - 2000.md").exists() and (vault / PAPER_DIR / "Bbb - 2001.md").exists()
    assert any(vault.rglob("water.md"))
    assert "KBAD.json" in caplog.text and "KLST.json" in caplog.text
