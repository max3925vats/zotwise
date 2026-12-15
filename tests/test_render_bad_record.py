"""One malformed record fails alone: odd labels, an odd source, an unreadable JSON in the note pass."""

import json
from pathlib import Path

import pytest

from zotwise.db.rows import paper_rows
from zotwise.render.concepts import ConceptIndex
from zotwise.render.errors import RenderError
from zotwise.render.fields import check_item_shapes
from zotwise.render.labels import assign_labels, parse_label
from zotwise.render.passes import check_record, pass_a, render_notes
from zotwise.render.paths import PAPER_DIR

FIXTURES = Path(__file__).parent / "fixtures"
NEW = json.loads((FIXTURES / "hand_made_0.6.0" / "TEST0103.json").read_text())


def _rec(key: str, year: int) -> dict:
    return {"source": {"path": "x.pdf", "skill_version": "0.5.2", "pages": 3},
            "bib": {"title": "A title", "authors": [f"Ann {key.title()}"], "year": year, "venue": "V", "doi": None},
            "study_type": "experimental", "core_finding": "Found.", "concepts": {"topics": ["water"]}}


def test_a_number_label_parses_as_its_text():
    assert parse_label(3) == "3"   # type: ignore[arg-type]
    assert parse_label(2.4) == "2.4"   # type: ignore[arg-type]


def test_assign_labels_takes_number_labels_even_when_they_collide():
    labels = assign_labels([{"label": 2}, {"label": "(2)"}, {"label": None}], "K")
    assert [lab.block_id for lab in labels] == ["eq-2", "eq-2-b", "eq-u1"]
    assert labels[0].id == "2" and labels[0].raw


def test_a_number_label_is_an_item_shape_violation_from_fixed_shapes():
    record = json.loads(json.dumps(NEW))
    record["key_equations"][0]["label"] = 3
    with pytest.raises(RenderError, match="key_equations"):
        check_item_shapes(record, "TEST0103")


def test_a_number_label_on_an_older_record_is_logged_not_failed(caplog):
    record = json.loads(json.dumps(NEW))
    record["source"]["skill_version"] = "0.4.4"
    record["key_equations"][0]["label"] = 3
    check_item_shapes(record, "TEST0103")
    assert any("key_equations" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("source", ["a string", ["a", "list"], 7])
def test_check_record_refuses_a_source_that_is_not_an_object(source):
    record = json.loads(json.dumps(NEW))
    record["source"] = source
    with pytest.raises(RenderError, match="source"):
        check_record(record, "TEST0103")


def test_corpus_rows_take_an_odd_source_and_quality():
    record = json.loads(json.dumps(NEW))
    record["source"] = "a string"
    record["quality"] = ["a", "list"]
    rows = paper_rows("TEST0103", "0.6.0", record, {}, {}, ConceptIndex([]), None)
    paper = rows["papers"][0]
    assert paper[2] == "0.6.0" and paper[3] is None and paper[4] is None   # folder version, no model, no stamp
    assert rows["issues"] == []


def test_an_unreadable_json_fails_its_note_alone_in_the_note_pass(tmp_path, caplog):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    for key, year in (("KAAA", 2000), ("KBBB", 2001)):
        (corpus / f"{key}.json").write_text(json.dumps(_rec(key[1:].lower(), year)))
    index, vault = tmp_path / "index", tmp_path / "vault"
    pass_a(corpus, index, None, {})
    # Not in notenames.yaml, so the pass reads it to name the note.
    (corpus / "KBAD.json").write_text("{cut")
    report = render_notes(corpus, vault, index, {})
    assert report.failed == ["KBAD.json"]
    assert (vault / PAPER_DIR / "Aaa - 2000.md").exists() and (vault / PAPER_DIR / "Bbb - 2001.md").exists()
    assert any("KBAD.json" in r.getMessage() for r in caplog.records if r.levelname == "ERROR")


@pytest.mark.parametrize("source", ["a string", ["a", "list"], 7])
def test_record_version_names_an_odd_source_as_a_render_error(source):
    from zotwise.render.fields import record_version
    with pytest.raises(RenderError, match="source"):
        record_version({"source": source})


def test_a_corrupt_json_in_the_hub_pass_names_its_file(tmp_path):
    from zotwise.render.hubs import collect_rows
    bad = tmp_path / "BADD0001.json"
    bad.write_text('{"source": ')
    with pytest.raises(RenderError, match=r"BADD0001\.json"):
        collect_rows([bad], ConceptIndex({}), {"BADD0001": "Bad - 2001.md"}, {})   # type: ignore[arg-type]


@pytest.mark.parametrize("entry", [3, ["x"], True, {"a": 1}])
def test_a_non_string_derived_from_entry_is_an_item_shape_violation(entry):
    record = json.loads(json.dumps(NEW))
    record["key_equations"][0]["derived_from"] = [entry]
    with pytest.raises(RenderError, match="derived_from"):
        check_item_shapes(record, "TEST0103")


@pytest.mark.parametrize("entry", [["x"], True])
def test_resolve_derived_from_does_not_crash_on_an_odd_entry(entry):
    from zotwise.render.labels import resolve_derived_from
    assert "(not in record)" in resolve_derived_from(entry, [], "K")   # type: ignore[arg-type]
