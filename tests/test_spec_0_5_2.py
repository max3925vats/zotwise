"""Renderer rules: hard errors, frontmatter keys, absent fields, novelty, equations, exhibits, references, matching."""

import json
import logging
from pathlib import Path

import pytest

from zotwise.render.concepts import normalize
from zotwise.render.errors import RenderError
from zotwise.render.fields import check_coverage, check_item_shapes
from zotwise.render.frontmatter import machine_keys
from zotwise.render.zotero_meta import paper_view
from zotwise.render.head import _equations, render_head, source_line
from zotwise.render.concepts import ConceptIndex
from zotwise.render.review_queue import near_miss_reason
from zotwise.render.tail import render_tail

CORPUS = Path(__file__).resolve().parent / "fixtures"

# A paper absent from the snapshot: JSON alone, in_zotero false.
_VIEW = paper_view("KEY00001", {}, {})


def _fixture() -> dict:
    return json.loads((CORPUS / "Quillfeather_et_al-2003.json").read_bytes())


# Enumerated item keys hard-error; exhibits logs.

@pytest.mark.parametrize("mutate", [
    lambda r: r["key_equations"][0]["symbols"][0].__setitem__("units", "nm"),
    lambda r: r["quality"]["unextractable"][0].__setitem__("page", 3),
    lambda r: r["quality"]["source_issues"][0].__setitem__("verified", True),
])
def test_enumerated_item_keys_fail(mutate):
    record = _fixture()
    mutate(record)
    with pytest.raises(RenderError, match="unassigned"):
        check_coverage(record)


def test_unknown_exhibit_key_fails():
    # Exception B is closed: exhibits[] hard-errors like every other array.
    record = _fixture()
    record["exhibits"] = [{"kind": "figure", "label": "Figure 1", "shows": "a", "finding": None,
                           "evidence_location": "p 1", "panel": "b"}]
    with pytest.raises(RenderError, match="exhibits.panel"):
        check_coverage(record)


# Wrong-typed absence.

def test_null_list_coerced_logged_and_counted_as_present(caplog):
    from zotwise.render.fields import coerce_null_lists
    record = _fixture()
    record["source"]["skill_version"] = "0.5.2"
    record["key_parameters"] = None
    record["quality"]["source_issues"] = None
    record["key_equations"][0]["derived_from"] = None
    with caplog.at_level(logging.WARNING):
        fixed = coerce_null_lists(record, "TEST0101")
    assert record["key_parameters"] is None                      # input not mutated
    assert fixed["key_parameters"] == [] and fixed["quality"]["source_issues"] == []
    assert fixed["key_equations"][0]["derived_from"] == []
    assert caplog.text.count("null_for_list") == 3
    check_item_shapes(fixed, "TEST0101")
    check_coverage(fixed)
    keys = machine_keys(fixed, _VIEW, b"{}")
    assert keys["n_source_issues"] == 0                         # present key: 0, not null


def test_null_list_renders_same_as_empty_list():
    from zotwise.render.fields import coerce_null_lists
    empty, null = _fixture(), _fixture()
    empty["key_parameters"], null["key_parameters"] = [], None
    index = ConceptIndex([])
    assert render_head(coerce_null_lists(null, "X"), "X", index) == render_head(empty, "X", index)


def test_missing_list_key_stays_absent():
    from zotwise.render.fields import coerce_null_lists
    record = _fixture()
    del record["key_citations"]
    fixed = coerce_null_lists(record, "X")
    assert "key_citations" not in fixed
    assert machine_keys(fixed, _VIEW, b"{}")["n_citations"] is None


# Frontmatter key set.

def test_frontmatter_key_set():
    keys = machine_keys(_fixture(), _VIEW, b"{}")
    for gone in ("stem", "null_count", "item_type", "source_issues_count",
                 "n_quantitative_results", "n_key_citations", "n_unextractable"):
        assert gone not in keys
    assert [k for k in keys if k.startswith("n_")] == [
        "n_source_issues", "n_results", "n_exhibits", "n_citations", "n_unextracted"]
    assert keys["n_exhibits"] is None


def test_retired_keys_removed_human_keys_kept_order_restored(tmp_path):
    from zotwise.render.frontmatter import merge
    old = ("citekey: Quillfeather2003\nstem: Quillfeather_et_al-2003\ntitle: T\nitem_type: journalArticle\n"
           "source_issues_count: 2\nnull_count: 3\nn_quantitative_results: 12\ntags:\n  - mine\n")
    keys = machine_keys(_fixture(), _VIEW, b"{}")
    out = merge(old, keys, tmp_path / "Quillfeather_et_al-2003.md")
    for gone in ("citekey:", "stem:", "item_type:", "source_issues_count:", "null_count:", "n_quantitative_results:"):
        assert gone not in out
    # tags is machine-owned in part: machine tags first, the user tag kept after them.
    assert "tags:\n  - paper/theoretical\n  - paper/computational\n  - mine\n" in out
    lines = [line.split(":")[0] for line in out.splitlines() if line and not line.startswith(" ")]
    assert lines == list(keys) and lines[0] == "type" and lines[-1] == "tags"
    # Second pass over the migrated text is a no-op.
    assert merge(out, keys, tmp_path / "Quillfeather_et_al-2003.md") == out


# supporting_information absent and null share one wording.

@pytest.mark.parametrize("si", ["absent", None])
def test_supporting_information_not_recorded(si):
    record = _fixture()
    if si is None:
        record["source"]["supporting_information"] = None
    assert "Supporting information: not recorded." in source_line(record)


# novelty is JSON-only.

def test_novelty_not_rendered():
    record = _fixture()
    record["novelty"] = "NOVELTY SENTINEL"
    record["novelty_conf"] = "inferred"
    head = render_head(record, "TEST0101", ConceptIndex([]))
    assert "NOVELTY SENTINEL" not in head
    assert "## Relation to prior work\n" in head


# The anchored equation block self-identifies.

def _eq(**kw) -> dict:
    base = {"label": "Eq. (9)", "expression": "x", "defines": "the thing", "symbols": [],
            "derived_from": [], "derivation_note": None, "evidence_location": "p 3"}
    return {**base, **kw}


def test_normal_equation_has_no_label_prefix():
    out = _equations({"key_equations": [_eq()]}, "X")
    assert "$$x$$\n^eq-9" in out and "**Defines:** the thing" in out and "**Eq. 9.**" not in out


def test_null_expression_prefixes_anchored_paragraph():
    out = _equations({"key_equations": [_eq(expression=None)]}, "X")
    assert "**Eq. 9.** Expression not extracted. Defines: the thing\n^eq-9" in out


def test_both_null_renders_label_stub_and_location():
    out = _equations({"key_equations": [_eq(expression=None, defines=None)]}, "X")
    assert "**Eq. 9.** Expression and description not extracted.\n^eq-9" in out
    assert "*p 3*" in out


def test_derived_from_still_resolves_to_stub():
    eqs = [_eq(expression=None, defines=None), _eq(label="(10)", derived_from=["eq 9"])]
    assert "Derived from [[#^eq-9|Eq. 9]]." in _equations({"key_equations": eqs}, "X")


# Exhibits, Not extracted and References: absent and empty each say so.

def test_tail_absent_lines():
    out = render_tail({}, "X")
    assert "## Exhibits\n\nExhibits were not recorded at this skill version." in out
    assert "## Not extracted\n\nNot recorded at this skill version." in out
    assert "## Key References\n\nNot recorded at this skill version." in out


def test_tail_empty_lines():
    out = render_tail({"exhibits": [], "quality": {"unextractable": []}, "key_citations": []}, "X")
    assert "No figures, tables or schemes recorded." in out
    assert "Nothing was recorded as unextractable." in out
    assert "No key citations recorded." in out


def test_references_render_citing_sentence_not_context():
    cite = {"ref_marker": "12", "relation": "direct_comparison", "reference_string": "A. B. J 1 (2010).",
            "citing_sentence": "The paper's own sentence.", "context": "EXTRACTION GLOSS"}
    out = render_tail({"key_citations": [cite]}, "X")
    assert '> **[12]** A. B. J 1 (2010).\n> *direct\\_comparison:* "The paper\'s own sentence."' in out
    assert "EXTRACTION GLOSS" not in out


# Concept matching: closed reason set and the worked acronym examples.

@pytest.mark.parametrize("a,b,expected", [
    ("CM Sepharose Fast Flow", "CM Sepharose FF", "acronym_expansion"),
    ("SP Sepharose Fast Flow", "SP Sepharose FF", "acronym_expansion"),
    ("ff", "fast flow", "acronym_expansion"),
    ("CM Sepharose FF", "SP Sepharose FF", "edit_distance"),
    ("Capto MMC", "Capto MMC ligand", None),
    ("SP Sepharose", "SP Sepharose Fast Flow", None),
    ("glass", "glasses", "plural"),
])
def test_near_miss_examples(a, b, expected):
    hit = near_miss_reason(normalize(a), normalize(b))
    assert (hit[0] if hit else None) == expected


# Escape by field destination; the Results code-span locator; the References relation line.

def test_escape_closed_set_backslash_first():
    from zotwise.render.md import esc
    assert esc(r"a\b|c*d_e`f[g]h~i") == r"a\\b\|c\*d\_e\`f\[g\]h\~i"


def test_shows_cell_keeps_asterisks():
    record = {"exhibits": [{"kind": "figure", "label": "Figure 3", "shows": "w(z*) vs z*",
                            "finding": None, "evidence_location": "p 4"}]}
    assert r"| 3 | w(z\*) vs z\* |  | p 4 |" in render_tail(record, "X")


def test_unextractable_cells_escaped():
    record = {"quality": {"unextractable": [{"what": "k_on | k_off", "where": "Table [2]", "reason": "figure_only"}]}}
    assert r"| k\_on \| k\_off | Table \[2\] | figure\_only |" in render_tail(record, "X")


def test_math_destinations_never_escaped_prose_is():
    eq = _eq(expression=r"k_{on}^{*}", defines="the rate k_on",
             symbols=[{"symbol": r"k_{on}", "meaning": "on_rate"}])
    out = _equations({"key_equations": [eq]}, "X")
    assert r"$$k_{on}^{*}$$" in out and r"- $k_{on}$: on\_rate" in out
    assert r"**Defines:** the rate k\_on" in out


def test_wikilinks_built_unescaped():
    from zotwise.render.concepts import render_concepts
    index = ConceptIndex([{"canonical": "k_on*", "aliases": []}])
    lines = render_concepts({"concepts": {"methods": ["k_on*"]}}, index, "X")
    # Unsafe filename character: the link targets the slug, the alias stays unescaped.
    assert lines == ["**Methods:** [[Literature/Connections/Concepts/k-on|k_on*]]"]


def test_results_locator_is_code_span_and_prose_escaped():
    from zotwise.render.head import _result_bullet
    q = {"claim": "k_on", "value": "3.2", "units": "s", "conditions": "25 *C", "evidence_location": "Table 2, p_4"}
    assert _result_bullet(q) == r"- **k\_on:** 3.2 s (25 \*C) `Table 2, p_4`"


def test_code_span_survives_backticks():
    from zotwise.render.md import code_span
    assert code_span("a`b") == "``a`b``"
    assert code_span("`x") == "`` `x ``"


def test_relation_alone_when_no_citing_sentence():
    cite = {"ref_marker": "3", "relation": "claim_support", "reference_string": "Ref.", "citing_sentence": None}
    out = render_tail({"key_citations": [cite]}, "X")
    # Colon dropped with the missing quote.
    assert "> **[3]** Ref.\n> *claim\\_support*\n\n## Cited by" in out


def test_doi_link_text_escaped_url_not():
    record = _fixture()
    record["bib"]["doi"] = "10.1000/a_b"
    assert "[10.1000/a\\_b](<https://doi.org/10.1000/a_b>)" in source_line(record)


def test_doi_target_with_parentheses_stays_one_link():
    record = _fixture()
    record["bib"]["doi"] = "10.5555/S0000-0000(01)00101-5"
    assert "(<https://doi.org/10.5555/S0000-0000(01)00101-5>)" in source_line(record)


# Key equations index table.

def test_index_table_absent_with_one_equation():
    out = _equations({"key_equations": [_eq()]}, "X")
    assert "| Eq. | Defines | Derived from |" not in out


def test_index_table_rows_in_record_order_with_escaped_alias_pipe():
    eqs = [_eq(label="(2)", defines="the second_one"),
           _eq(label="(1)", defines="line one\nline two", derived_from=["eq 2", "eq 7"])]
    out = _equations({"key_equations": eqs}, "X")
    table = out.split("\n\n")[1].splitlines()
    assert table[0] == "| Eq. | Defines | Derived from |"
    assert table[2] == r"| [[#^eq-2\|Eq. 2]] | the second\_one |  |"
    assert table[3] == r"| [[#^eq-1\|Eq. 1]] | line one line two | [[#^eq-2\|Eq. 2]], Eq. 7 (not in record) |"
    # Every row has exactly four unescaped pipes: the alias pipe does not split the row.
    import re
    assert all(len(re.findall(r"(?<!\\)\|", row)) == 4 for row in table)
    # Table sits before the first block; blocks keep their unaliased refs.
    assert out.index("| Eq. |") < out.index("### Eq. 2") and "Derived from [[#^eq-2|Eq. 2]], Eq. 7 (not in record)." in out


def test_index_table_null_defines_empty_cell():
    eqs = [_eq(label="(1)", defines=None), _eq(label="(2)")]
    assert "| [[#^eq-1\\|Eq. 1]] |  |  |" in _equations({"key_equations": eqs}, "X")


def test_one_link_form_block_and_table_differ_only_in_pipe_escape():
    # Equation labels: aliased everywhere; a table cell writes the alias pipe as \|.
    eqs = [_eq(label="(1)"), _eq(label="(2)", derived_from=["eq 1"])]
    out = _equations({"key_equations": eqs}, "X")
    assert "Derived from [[#^eq-1|Eq. 1]]." in out
    assert r"| [[#^eq-2\|Eq. 2]] | the thing | [[#^eq-1\|Eq. 1]] |" in out
    assert "[[#^eq-1]]" not in out
