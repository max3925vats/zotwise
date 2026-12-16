"""Renderer contract tests: idempotency, persist-zone preservation, fail-loud cases."""

import json
import shutil
from pathlib import Path

import pytest

from zotwise.render.passes import INDEX_NAME, _load_yaml, pass_a, render_one
from zotwise.render.concepts import ConceptIndex
from zotwise.render.errors import RenderError
from zotwise.render.fields import check_coverage
from zotwise.render.labels import assign_labels, parse_label

from conftest import zotero_item

CORPUS = Path(__file__).resolve().parent / "fixtures"
STEM = "Quillfeather_et_al-2003"
KEY = "TEST0101"          # the fixture's stand-in item key; JSONs are named by item key
NOTE = "Quillfeather et al. - 2003.md"
SNAPSHOT = {KEY: zotero_item(KEY, "Salt expulsion at small and large ligand clusters",
                             [("Odile", "Quillfeather"), ("Bertram", "Haskovane"), ("Inge M.", "Morrowcliff")], 2003)}


@pytest.fixture()
def setup(tmp_path: Path):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    shutil.copy(CORPUS / f"{STEM}.json", corpus / f"{KEY}.json")
    vault = tmp_path / "vault"
    # Pass A over the fixture alone, so the tests never depend on the untracked data/index.
    index_dir = tmp_path / "index"
    pass_a(corpus, index_dir, None, SNAPSHOT)
    return corpus, vault, ConceptIndex(_load_yaml(index_dir / INDEX_NAME)), SNAPSHOT


def _render(setup) -> Path:
    corpus, vault, index, snapshot = setup
    render_one(corpus / f"{KEY}.json", vault / NOTE, index, snapshot)
    return vault / NOTE


def test_rerender_is_byte_identical(setup):
    note = _render(setup)
    first = note.read_bytes()
    corpus, vault, index, snapshot = setup
    assert render_one(corpus / f"{KEY}.json", vault / NOTE, index, snapshot) is False
    assert note.read_bytes() == first


def test_human_text_survives_everywhere_outside_machine_blocks(setup):
    note = _render(setup)
    text = note.read_text()
    text = text.replace("## Notes\n", "## Notes\nMy verification of Lc.\n")
    text = text.replace("---\n\n<!-- MACHINE:BEGIN id=head", "---\nstray human line\n\n<!-- MACHINE:BEGIN id=head")
    # tags is shared: a user tag goes into the existing list, next to the machine tags.
    text = text.replace("\n  - paper/computational\n", "\n  - paper/computational\n  - salt-expulsion\n", 1)
    text += "\ntrailing human paragraph\n"
    note.write_text(text)
    _render(setup)
    # The record is unchanged, so every byte is kept: the human text, where the human put it.
    assert note.read_text() == text


def test_persist_content_survives_when_machine_content_changes(setup):
    # An unchanged re-render never writes, so a marker would survive without the
    # splice running. Change the record so the splice must rewrite the head block.
    corpus, vault, index, snapshot = setup
    note = _render(setup)
    note.write_text(note.read_text().replace("## Notes\n", "## Notes\nMARKER persist 7f3a\n"))
    record = json.loads((corpus / f"{KEY}.json").read_bytes())
    record["core_finding"] = "A changed core finding."
    record["source"]["skill_version"] = "0.4.3"
    (corpus / f"{KEY}.json").write_text(json.dumps(record))
    assert render_one(corpus / f"{KEY}.json", vault / NOTE, index, snapshot) is True
    after = note.read_text()
    assert "MARKER persist 7f3a" in after and "A changed core finding." in after
    assert "skill_version: 0.4.3" in after


def test_machine_block_edits_are_overwritten(setup):
    note = _render(setup)
    clean = note.read_bytes()
    note.write_text(note.read_text().replace("## Summary", "## Summary\nhand edit"))
    _render(setup)
    assert note.read_bytes() == clean


@pytest.mark.parametrize("mutate", [
    lambda t: t.replace("<!-- MACHINE:END id=tail -->", ""),
    lambda t: t.replace("<!-- MACHINE:BEGIN id=tail -->", "<!-- MACHINE:BEGIN -->"),
    lambda t: t + "\n<!-- MACHINE:BEGIN id=head -->\n<!-- MACHINE:END id=head -->\n",
])
def test_bad_markers_fail_and_write_nothing(setup, mutate):
    note = _render(setup)
    broken = mutate(note.read_text())
    note.write_text(broken)
    with pytest.raises(RenderError):
        _render(setup)
    assert note.read_text() == broken


def test_unassigned_field_fails(setup):
    record = json.loads((CORPUS / f"{STEM}.json").read_bytes())
    record["quality"]["new_field"] = 1
    record["quantitative_results"][0]["uncertainty"] = "0.1"
    with pytest.raises(RenderError, match="quality.new_field.*quantitative_results.uncertainty"):
        check_coverage(record)


def test_array_level_item_keys_do_not_fail():
    record = json.loads((CORPUS / f"{STEM}.json").read_bytes())
    record["exhibits"] = [{"kind": "figure", "label": "Figure 1", "shows": "a", "finding": None,
                           "evidence_location": "p 1"}]
    record["source"]["supporting_information"] = "included"
    check_coverage(record)


def _as_051(record: dict) -> dict:
    record["source"]["skill_version"] = "0.5.1"
    record["key_parameters"] = [{"name": "β", "value": "0.386", "units": None, "note": "all systems"}]
    return record


def test_051_object_key_parameters_render():
    from zotwise.render.fields import check_item_shapes
    from zotwise.render.head import _param_item
    record = _as_051(json.loads((CORPUS / f"{STEM}.json").read_bytes()))
    check_item_shapes(record, "X")
    check_coverage(record)
    assert _param_item(record["key_parameters"][0]) == "**β:** 0.386 (all systems)"


@pytest.mark.parametrize("breakage,check", [
    (lambda r: r.__setitem__("key_parameters", ["β = 0.386"]), "shapes"),
    (lambda r: r["key_parameters"][0].__setitem__("box", "x"), "coverage"),   # an unknown leaf, not a shape
    (lambda r: r.__setitem__("assumptions", [{"text": "a"}]), "shapes"),
    (lambda r: r.__setitem__("limitations", [3]), "shapes"),
])
def test_051_shape_violations_fail(breakage, check):
    from zotwise.render.fields import check_item_shapes
    record = _as_051(json.loads((CORPUS / f"{STEM}.json").read_bytes()))
    breakage(record)
    # Each violation is caught by the check named for it.
    with pytest.raises(RenderError):
        check_item_shapes(record, "X") if check == "shapes" else check_coverage(record)


def test_legacy_object_keys_render_not_drop():
    from zotwise.render.head import _param_item
    item = {"name": "water model", "value": "SPC/E", "box": "cubic", "control": "yes"}
    assert _param_item(item) == "**water model:** SPC/E (box: cubic; control: yes)"


def test_absent_vs_empty_counts(setup):
    text = _render(setup).read_text()
    assert "\nn_exhibits:\n" in text                        # absent array: null, not 0
    assert "supporting_information: unknown" in text


@pytest.mark.parametrize("raw,expected", [
    ("Eq. (1)", "1"), ("(1)", "1"), ("eq 1", "1"), ("Eq. (3a)", "3a"), ("Eq. (S1)", "S1"),
    ("Equation (4)", "4"), ("[2]", "2"), ("1e", "1e"), (None, None),
    ("(2.4)", "2.4"), ("Eq. (2.2)", "2.2"), ("eq. 3.1.2", "3.1.2"), ("(A.1)", "A.1"), ("(A 1)", "A1"), ("Eq. (A 4)", "A4"), ("Eq. (B.2.3)", "B.2.3"), ("Eq. (S2.1)", "S2.1"),
    ("(2.4).", "2.4"), ("(4.1a)", "4.1a"), ("(III.1)", "III.1"), ("Eq. (II.1)", "II.1"), ("(IV.2a)", "IV.2a"),
])
def test_label_parse(raw, expected):
    assert parse_label(raw) == expected


def test_label_collision_keeps_raw_labels_and_warns(caplog):
    # A label collision does not fail the note.
    with caplog.at_level("WARNING"):
        labels = assign_labels([{"label": "Eq. (1)"}, {"label": "(1)"}, {"label": "(2)"}], "X")
    assert [(lab.id, lab.display, lab.block_id) for lab in labels] == [
        ("Eq. (1)", "Eq. 1", "eq-eq-1"), ("(1)", "Eq. 1", "eq-1"), ("2", "Eq. 2", "eq-2")]
    assert "collision in X: 'Eq. (1)' and '(1)' both normalize to 1" in caplog.text


def test_dotted_labels_keep_their_number_and_block_id():
    # TEST0049's "(2.2)" and "(2.4)" both cut to 2 before.
    from zotwise.render.labels import resolve_derived_from
    labels = assign_labels([{"label": "(2.2)"}, {"label": "(2.4)"}, {"label": "Eq. (3)"}], "X")
    assert [(lab.id, lab.display, lab.block_id) for lab in labels] == [
        ("2.2", "Eq. 2.2", "eq-2-2"), ("2.4", "Eq. 2.4", "eq-2-4"), ("3", "Eq. 3", "eq-3")]
    assert resolve_derived_from("Eq. (2.4)", labels, "X") == "[[#^eq-2-4|Eq. 2.4]]"
    assert resolve_derived_from("(2.4)", labels, "X", in_table=True) == "[[#^eq-2-4\\|Eq. 2.4]]"
    assert resolve_derived_from("(2.5)", labels, "X") == "Eq. 2.5 (not in record)"
    assert [lab.raw for lab in assign_labels([{"label": "(2.4)"}, {"label": "Eq. 2.4"}], "X")] == [True, True]


def test_dotted_label_renders_its_anchor_and_derived_from_link(setup):
    corpus, vault, index, snapshot = setup
    path = corpus / f"{KEY}.json"
    record = json.loads(path.read_text())
    eqs = record["key_equations"]
    eqs[0]["label"], eqs[0]["derived_from"] = "(2.2)", []
    eqs.append({**eqs[0], "label": "(2.4)", "derived_from": ["Eq. (2.2)"]})
    path.write_text(json.dumps(record))
    text = _render(setup).read_text()
    assert "^eq-2-2" in text and "^eq-2-4" in text
    assert "[[#^eq-2-2|Eq. 2.2]]" in text


def test_appendix_label_keeps_its_letter_beside_a_plain_one():
    # "(A.1)" alongside "(1)" no longer collides.
    from zotwise.render.labels import resolve_derived_from
    labels = assign_labels([{"label": "(1)"}, {"label": "(A.1)"}, {"label": "Eq. (A.2)"}], "X")
    assert [(lab.id, lab.display, lab.block_id) for lab in labels] == [
        ("1", "Eq. 1", "eq-1"), ("A.1", "Eq. A.1", "eq-a-1"), ("A.2", "Eq. A.2", "eq-a-2")]
    assert resolve_derived_from("(A.1)", labels, "X") == "[[#^eq-a-1|Eq. A.1]]"
    assert resolve_derived_from("Eq. (1)", labels, "X") == "[[#^eq-1|Eq. 1]]"
    assert resolve_derived_from("(A.1)", labels, "X", in_table=True) == "[[#^eq-a-1\\|Eq. A.1]]"
    assert [lab.raw for lab in assign_labels([{"label": "(A.1)"}, {"label": "Eq. A.1"}], "X")] == [True, True]


def test_appendix_label_renders_its_anchor_and_derived_from_link(setup):
    corpus, vault, index, snapshot = setup
    path = corpus / f"{KEY}.json"
    record = json.loads(path.read_text())
    eqs = record["key_equations"]
    eqs[0]["label"], eqs[0]["derived_from"] = "(1)", []
    eqs.append({**eqs[0], "label": "(A.1)", "derived_from": ["Eq. (1)"]})
    eqs.append({**eqs[0], "label": "(A.2)", "derived_from": ["(A.1)"]})
    path.write_text(json.dumps(record))
    text = _render(setup).read_text()
    assert "^eq-1" in text and "^eq-a-1" in text and "^eq-a-2" in text
    assert "[[#^eq-1|Eq. 1]]" in text and "[[#^eq-a-1|Eq. A.1]]" in text


def test_spaced_appendix_label_is_a1_beside_a_plain_one():
    # TEST0049 prints "(A 1)" and "(A 4)"; they parsed as 1 and 4 before.
    from zotwise.render.labels import resolve_derived_from
    labels = assign_labels([{"label": "(1)"}, {"label": "(A 1)"}, {"label": "(A 4)"}], "X")
    assert [(lab.id, lab.block_id) for lab in labels] == [("1", "eq-1"), ("A1", "eq-a1"), ("A4", "eq-a4")]
    assert resolve_derived_from("(A 1)", labels, "X") == "[[#^eq-a1|Eq. A1]]"
    assert parse_label("foo, 3") == "3"          # a space with no letter before it never enters the id


# Equation label normalization: every row of the table, and the Roman-numeral collision from TEST0004.
LABEL_TABLE = [("Eq. (1)", "1"), ("(1)", "1"), ("eq 1", "1"), ("Eq. (3a)", "3a"), ("Eq. (S1)", "S1"),
                   ("(2.4)", "2.4"), ("(A.1)", "A.1"), ("(A 1)", "A1"), ("(III.1)", "III.1"), ("eq 2-1", "2-1")]


@pytest.mark.parametrize("raw,expected", LABEL_TABLE)
def test_label_table_row(raw, expected):
    assert parse_label(raw) == expected


def test_roman_numeral_labels_do_not_collide():
    from zotwise.render.labels import resolve_derived_from
    labels = assign_labels([{"label": "(II.1)"}, {"label": "(III.1)"}, {"label": "(1)"}], "X")
    assert [(lab.id, lab.block_id) for lab in labels] == [("II.1", "eq-ii-1"), ("III.1", "eq-iii-1"), ("1", "eq-1")]
    assert resolve_derived_from("Eq. (III.1)", labels, "X") == "[[#^eq-iii-1|Eq. III.1]]"


# Equation labels: hyphenated labels, and collisions that do not fail the note.
def test_hyphenated_labels_from_test0026():
    from zotwise.render.labels import resolve_derived_from
    labels = assign_labels([{"label": "eq 2-1"}, {"label": "eq 2-2"}, {"label": "eq 2-10"}], "TEST0026")
    assert [(lab.id, lab.display, lab.block_id) for lab in labels] == [
        ("2-1", "Eq. 2-1", "eq-2-1"), ("2-2", "Eq. 2-2", "eq-2-2"), ("2-10", "Eq. 2-10", "eq-2-10")]
    assert resolve_derived_from("eq 2-1", labels, "TEST0026") == "[[#^eq-2-1|Eq. 2-1]]"


def test_forced_collision_and_derived_from_to_it(caplog):
    from zotwise.render.labels import resolve_derived_from
    eqs = [{"label": "(2.2)"}, {"label": "eq 2-2"}, {"label": "(3)"}]
    with caplog.at_level("WARNING"):
        labels = assign_labels(eqs, "K")
    assert [(lab.id, lab.display, lab.block_id) for lab in labels] == [
        ("(2.2)", "Eq. 2.2", "eq-2-2"), ("eq 2-2", "Eq. 2-2", "eq-eq-2-2"), ("3", "Eq. 3", "eq-3")]
    assert "collision in K: '(2.2)' and 'eq 2-2'" in caplog.text
    # Either colliding equation could be meant: plain text, never a link.
    assert resolve_derived_from("Eq. (2.2)", labels, "K") == "Eq. 2.2 (ambiguous)"
    assert resolve_derived_from("eq 2-2", labels, "K", in_table=True) == "Eq. 2-2 (ambiguous)"
    assert resolve_derived_from("(3)", labels, "K") == "[[#^eq-3|Eq. 3]]"
    # The database derives the same labels without warning again.
    caplog.clear()
    with caplog.at_level("WARNING"):
        assign_labels(eqs, "K", warn=False)
    assert "collision" not in caplog.text


def test_raw_labels_that_clash_after_slugging_get_suffixes():
    # "Eq (1)" and "eq. 1" collide on 1, and their raw labels both slug to eq-eq-1.
    labels = assign_labels([{"label": "Eq (1)"}, {"label": "eq. 1"}, {"label": "EQ 1"}, {"label": "(4)"}], "X")
    assert [lab.block_id for lab in labels] == ["eq-eq-1", "eq-eq-1-b", "eq-eq-1-c", "eq-4"]
    # A raw id never takes the block id of an equation outside the collision.
    labels = assign_labels([{"label": "(1)"}, {"label": "Eq. 1"}, {"label": "1"}, {"label": "(4)"}], "X")
    assert [lab.block_id for lab in labels] == ["eq-1", "eq-eq-1", "eq-1-b", "eq-4"]


def test_collision_renders_the_note(setup):
    corpus, vault, index, snapshot = setup
    path = corpus / f"{KEY}.json"
    record = json.loads(path.read_text())
    eqs = record["key_equations"]
    eqs[0]["label"], eqs[0]["derived_from"] = "(2.2)", []
    eqs.append({**eqs[0], "label": "eq 2-2", "derived_from": []})
    eqs.append({**eqs[0], "label": "(5)", "derived_from": ["(2.2)"]})
    path.write_text(json.dumps(record))
    text = _render(setup).read_text()
    assert "^eq-2-2" in text and "^eq-eq-2-2" in text and "### Eq. 2-2" in text and "Eq. eq 2-2" not in text
    assert "Derived from Eq. 2.2 (ambiguous)." in text


def test_a_number_equation_label_in_an_older_record_reads_as_its_text(setup):
    # The fixture is an older record, which logs a bare-number label instead of refusing it (from 0.5.1 on, the
    # shape check refuses it): the label reads as its text, so one odd record cannot stop a render.
    corpus, vault, index, snapshot = setup
    path = corpus / f"{KEY}.json"
    record = json.loads(path.read_text())
    labels = [e.get("label") for e in record["key_equations"]]
    assert "eq 99" not in labels
    record["key_equations"][0]["label"] = 99
    path.write_text(json.dumps(record))
    render_one(path, vault / NOTE, index, snapshot)
    assert "Eq. 99" in (vault / NOTE).read_text()


def test_a_number_equation_label_is_refused_from_the_version_that_fixed_the_shapes():
    from zotwise.render.fields import check_item_shapes
    base = {"source": {"skill_version": "0.6.0"}, "key_equations": [{"label": 3, "derived_from": []}]}
    with pytest.raises(RenderError, match="label.* not a string"):
        check_item_shapes(base, "cite")
    # An older record is only logged, and a printed label (a string or null) is fine from 0.6.0 on.
    check_item_shapes({"source": {"skill_version": "0.4.4"}, "key_equations": [{"label": 3}]}, "cite")
    base["key_equations"][0]["label"] = "3"
    check_item_shapes(base, "cite")
