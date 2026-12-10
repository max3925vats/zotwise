"""Check flags in the note and the corpus, from checks.sqlite.
Unchecked papers render byte for byte as before; a check of an earlier extraction is not shown."""

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from zotwise.checks import store
from zotwise.config import Config
from zotwise.db.build import build_database
from zotwise.render.concepts import ConceptIndex
from zotwise.render.passes import INDEX_NAME, _load_yaml, pass_a, render_one

from conftest import zotero_item

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "Quillfeather_et_al-2003.json"
KEY = "TEST0101"
AT = "2026-09-14"
SNAPSHOT = {KEY: zotero_item(KEY, "Salt expulsion at small and large ligand clusters",
                             [("Odile", "Quillfeather"), ("Bertram", "Haskovane"), ("Inge M.", "Morrowcliff")], 2003)}


@pytest.fixture()
def setup(tmp_path: Path):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    record = json.loads(FIXTURE.read_text())
    # The fixture's parameters are 0.4.4 strings, which carry no position; two 0.5.1 objects instead.
    record["key_parameters"] = [{"name": "e", "value": "1.9", "units": "kBT", "note": "fitted"},
                                {"name": "L", "value": "0.42", "units": "nm", "note": "fitted"}]
    (corpus / f"{KEY}.json").write_text(json.dumps(record))
    index_dir = tmp_path / "index"
    pass_a(corpus, index_dir, None, SNAPSHOT)
    return tmp_path, corpus, index_dir, ConceptIndex(_load_yaml(index_dir / INDEX_NAME))


def _store(tmp_path: Path, rows, extracted_at=AT) -> Path:
    path = tmp_path / "checks.sqlite"
    conn = store.connect(path)
    store.write_paper(conn, KEY, rows, "title_found", 99.0, "t", "sha", extracted_at)
    conn.commit()
    conn.close()
    return path


def _render(setup, name: str, checks=None) -> str:
    tmp_path, corpus, index_dir, index = setup
    note = tmp_path / "vault" / name
    render_one(corpus / f"{KEY}.json", note, index, SNAPSHOT, checks=checks)
    return note.read_text()


ROWS = [("results", 1, "not_found", 40.0, "4571"), ("results", 2, "number_mismatch", 95.0, ""),
        ("results", 3, "found", 100.0, ""), ("results", 4, "not_verifiable", None, ""),
        ("parameters", 1, "not_found", None, ""), ("parameters", 2, "found", None, "")]


def test_an_unchecked_paper_renders_byte_for_byte_as_before(setup):
    tmp_path = setup[0]
    before = _render(setup, "a.md")
    assert _render(setup, "b.md", checks={}) == before
    # Checked on an earlier extraction: not shown, so the note is as before too.
    stale = store.current_outcomes(_store(tmp_path, ROWS, extracted_at="2026-01-01"))
    assert _render(setup, "c.md", checks=stale) == before
    assert "⚑" not in before and "Checks:" not in before


def test_flagged_rows_carry_no_mark_and_the_head_counts_them(setup):
    """No flag on a row; the note differs from an unchecked one only by `Checks:`."""
    tmp_path = setup[0]
    before = _render(setup, "a.md")
    text = _render(setup, "n.md", checks=store.current_outcomes(_store(tmp_path, ROWS)))
    assert "\u2691" not in text
    line = "Checks: 6 rows checked, 3 flagged, 1 not verifiable by code."
    assert line in text
    assert text.replace("\n\n" + line, "") == before
    assert "\u2014" not in text


def test_the_corpus_carries_the_check_column_and_reports_dangling_citations(setup):
    tmp_path, corpus, index_dir, index = setup
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data")
    cfg.data_dir.mkdir()
    shutil.copy(_store(tmp_path, ROWS), cfg.checks_path)
    (cfg.vault_root / cfg.answers_dir).mkdir(parents=True)
    result = build_database(cfg, SNAPSHOT, [corpus / f"{KEY}.json"], index_dir, None, "fp")
    assert result.ok, result.reason
    conn = sqlite3.connect(cfg.corpus_db_path)
    checks = dict(((p, c) for p, c in conn.execute('SELECT position, "check" FROM results')))
    assert checks[1] == "not_found" and checks[2] == "number_mismatch" and checks[5] is None
    assert dict(conn.execute('SELECT position, "check" FROM parameters').fetchall())[1] == "not_found"
    assert result.dangling == []


def test_dangling_summary_citations_and_answers_citing_them(setup, monkeypatch):
    """Read from the store: the build hides a summary citing a paper outside the corpus, so the table never has it.
    The concept has 1 paper, so it qualifies (and is counted) only with summary_min_papers 1."""
    tmp_path, corpus, index_dir, index = setup
    import zotwise.db.build as build_mod
    from zotwise.summaries import store as sst
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data", summary_min_papers=1)
    cfg.data_dir.mkdir()
    answers = cfg.vault_root / cfg.answers_dir
    answers.mkdir(parents=True)
    (answers / "2026-11-01 About salt.md").write_text(
        "See [Gone 2001](obsidian://open?vault=v&file=Literature%2FExtractions%2FGone%20-%202001).")
    (answers / "2026-11-02 Other.md").write_text("Nothing cited.")
    conn = sst.connect(cfg.summaries_path)
    sst.write_part(conn, "salt mediated adsorption", sst.SUMMARY, "salt mediated adsorption", [KEY, "GONE0001"],
                   {"in_library": "x [@GONE0001].", "roles": ["r [@GONE0001]"], "development": "d [@GONE0001].",
                    "agreements": "a.", "cited": ["GONE0001", KEY]}, sst.Provenance("r", "m", "e", "h"))
    conn.commit()
    conn.close()
    monkeypatch.setattr(build_mod, "load_notenames", lambda d: {"GONE0001": "Literature/Extractions/Gone - 2001"})
    result = build_database(cfg, SNAPSHOT, [corpus / f"{KEY}.json"], index_dir, None, "fp")
    assert result.ok, result.reason
    assert result.dangling == ["GONE0001"] and result.answers_citing == ["2026-11-01 About salt.md"]
    assert "summaries cite 1 papers not in the corpus (GONE0001), cited by 1 saved answers" in result.line()
    rows = sqlite3.connect(cfg.corpus_db_path).execute("SELECT cited FROM concept_summaries").fetchall()
    assert all("GONE0001" not in (r[0] or "") for r in rows)    # hidden while it cites a paper gone from the corpus


def test_a_summary_of_a_concept_below_the_minimum_is_logged_not_counted(setup, monkeypatch, caplog):
    """The concept has 1 paper, below the default summary_min_papers (3), so its summary citing a
    gone paper is hidden and not due: not in the build line, one INFO line, and the saved-answer check still
    covers its keys."""
    import logging
    tmp_path, corpus, index_dir, index = setup
    import zotwise.db.build as build_mod
    from zotwise.summaries import store as sst
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data")
    cfg.data_dir.mkdir()
    answers = cfg.vault_root / cfg.answers_dir
    answers.mkdir(parents=True)
    (answers / "2026-11-01 About salt.md").write_text(
        "See [Gone 2001](obsidian://open?vault=v&file=Literature%2FExtractions%2FGone%20-%202001).")
    conn = sst.connect(cfg.summaries_path)
    sst.write_part(conn, "salt mediated adsorption", sst.SUMMARY, "salt mediated adsorption", [KEY, "GONE0001"],
                   {"in_library": "x [@GONE0001].", "roles": ["r [@GONE0001]"], "development": "d [@GONE0001].",
                    "agreements": "a.", "cited": ["GONE0001", KEY]}, sst.Provenance("r", "m", "e", "h"))
    conn.commit()
    conn.close()
    monkeypatch.setattr(build_mod, "load_notenames", lambda d: {"GONE0001": "Literature/Extractions/Gone - 2001"})
    with caplog.at_level(logging.INFO, logger="zotwise.db.build"):
        result = build_database(cfg, SNAPSHOT, [corpus / f"{KEY}.json"], index_dir, None, "fp")
    assert result.ok, result.reason
    assert result.dangling == [] and result.hidden_citing == 1
    assert "not in the corpus (" not in result.line()
    assert result.answers_citing == ["2026-11-01 About salt.md"]
    assert "1 saved answers cite papers not in the corpus" in result.line()
    assert ("1 stored summaries of concepts below summary_min_papers or no longer in the index cite papers "
            "outside the corpus; hidden, not due") in caplog.text


def test_a_checked_paper_with_no_checkable_rows_still_gets_its_line():
    from zotwise.render.head import checks_line
    assert checks_line({}) == "Checks: 0 rows checked, 0 flagged, 0 not verifiable by code."
    assert checks_line(None) is None
