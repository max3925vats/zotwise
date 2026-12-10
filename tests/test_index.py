"""Pass A tests: merges as input, relate suppression, review examples, exhibits column."""

from pathlib import Path

import pytest

from zotwise.render.concepts import build_entries
from zotwise.render.errors import RenderError
from zotwise.render.merges import apply_absorbs, load_merges, related_pairs
from zotwise.render.review_queue import build_review_rows
from zotwise.render.tail import render_tail


def _rec(author: str, year: int, **concepts) -> dict:
    return {"bib": {"authors": [author], "year": year}, "concepts": concepts}


RECORDS = [
    ("Sandovar_et_al-2014", _rec("K Sandovar", 2014, topics=["multimodal chromatography"])),
    ("Vexler_a", _rec("J Vexler", 2015, methods=["mixed-mode chromatography", "multimodal cation-exchange chromatography"])),
    ("Vexler_b", _rec("J Vexler", 2015, topics=["multimodal anion exchange chromatography"])),
]


def _merges(tmp_path: Path, text: str) -> list:
    path = tmp_path / "concepts_merges.yaml"
    path.write_text(text)
    return load_merges(path)


def test_absorb_merges_papers_kinds_and_aliases(tmp_path):
    merges = _merges(tmp_path, "- absorb_into: multimodal chromatography\n  absorb: [mixed-mode chromatography]\n")
    entries = build_entries(RECORDS)
    apply_absorbs(entries, merges)
    target = entries["multimodal chromatography"]
    assert target.stems == ["Sandovar_et_al-2014", "Vexler_a"]
    assert target.kinds == ["methods", "topics"]
    assert "mixed-mode chromatography" in target.raws
    assert "mixed mode chromatography" not in entries


def test_merges_are_reapplied_so_rebuild_is_deterministic(tmp_path):
    merges = _merges(tmp_path, "- absorb_into: multimodal chromatography\n  absorb: [mixed-mode chromatography]\n")
    runs = []
    for _ in range(2):
        entries = build_entries(RECORDS)
        apply_absorbs(entries, merges)
        runs.append({k: (e.canonical, e.raws, e.kinds, e.stems) for k, e in entries.items()})
    assert runs[0] == runs[1]


def test_relate_suppresses_review_pair(tmp_path):
    entries = build_entries(RECORDS)
    before = build_review_rows(entries)
    assert any(r[2] == "edit_distance" for r in before)
    merges = _merges(tmp_path, "- relate:\n    - multimodal anion exchange chromatography\n"
                               "    - multimodal cation-exchange chromatography\n  reason: x\n")
    assert build_review_rows(entries, related_pairs(merges)) == []


@pytest.mark.parametrize("text", [
    "- absorb_into: a\n  relate: [a, b]\n",
    "- absorb_into: a\n  absorb: b\n",
    "- relate: [a]\n",
    "- absorb_into: a\n  absorb: [b]\n  typo: 1\n",
])
def test_malformed_merges_fail(tmp_path, text):
    with pytest.raises(RenderError):
        _merges(tmp_path, text)


def test_one_name_into_two_targets_fails(tmp_path):
    merges = _merges(tmp_path, "- absorb_into: a\n  absorb: [x]\n- absorb_into: b\n  absorb: [x]\n")
    with pytest.raises(RenderError, match="two targets"):
        apply_absorbs(build_entries(RECORDS), merges)


def test_review_examples_are_item_keys():
    # The example columns carry the first paper's item key, which is its JSON stem.
    rows = build_review_rows(build_entries(RECORDS))
    assert rows and all(r[8] in {k for k, _ in RECORDS} and r[9] in {k for k, _ in RECORDS} for r in rows)


def test_exhibits_table_has_where_column():
    record = {"exhibits": [
        {"kind": "table", "label": "Table 2", "shows": "a | b", "finding": None, "evidence_location": "p 4"},
        {"kind": "table", "label": "Table 10", "shows": "c", "finding": "d", "evidence_location": "p 9"},
    ]}
    out = render_tail(record, "X")
    assert "| # | Shows | Stated finding | Where |" in out
    assert out.index("| 2 | a \\| b |  | p 4 |") < out.index("| 10 | c | d | p 9 |")
