"""The `broader` verb, its validation, the `broader`, `narrower`
and `related` lists pass A writes into concepts.yaml, absorbed names resolving to their targets, cycles as a
hard error, and `confidence` as an allowed key."""

import json
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from zotwise.render.concepts import build_entries
from zotwise.render.errors import RenderError
from zotwise.render.merges import apply_absorbs, apply_links, load_merges
from zotwise.render.passes import INDEX_NAME, pass_a


def _rec(**concepts) -> dict:
    return {"bib": {"authors": ["A Vexler"], "year": 2015}, "concepts": concepts}


RECORDS = [
    ("K1", _rec(topics=["multimodal chromatography", "mixed-mode chromatography"])),
    ("K2", _rec(methods=["multimodal cation-exchange chromatography", "cation-exchange chromatography"])),
    ("K3", _rec(methods=["multimodal anion-exchange chromatography"], targets=["Fab fragment", "Fc fragment"])),
]


def _merges(tmp_path: Path, text: str) -> list:
    path = tmp_path / "concepts_merges.yaml"
    path.write_text(text)
    return load_merges(path)


def _links(tmp_path: Path, text: str):
    merges = _merges(tmp_path, text)
    entries = build_entries(RECORDS)
    extra = apply_absorbs(entries, merges)
    return entries, apply_links(entries, extra, merges)


def _index(tmp_path: Path, text: str) -> dict:
    out = tmp_path / "out"
    out.mkdir()
    for key, record in RECORDS:
        (out / f"{key}.json").write_text(json.dumps(record))
    (tmp_path / "concepts_merges.yaml").write_text(text)
    pass_a(out, tmp_path / "index", tmp_path / "concepts_merges.yaml")
    rows = YAML(typ="safe", pure=True).load((tmp_path / "index" / INDEX_NAME).read_text())
    return {r["canonical"]: r for r in rows}


BROADER = ("- broader: multimodal chromatography\n"
           "  narrower: [multimodal cation-exchange chromatography, multimodal anion-exchange chromatography]\n"
           "  reason: each is a kind of it\n  evidence: [Vexler et al. 2015]\n"
           "  decided_by: pass2-20261016T010203Z\n  confidence: high\n")


def test_broader_writes_both_lists_in_concepts_yaml(tmp_path):
    rows = _index(tmp_path, BROADER)
    assert rows["multimodal chromatography"]["narrower"] == [
        "multimodal anion-exchange chromatography", "multimodal cation-exchange chromatography"]
    assert rows["multimodal cation-exchange chromatography"]["broader"] == ["multimodal chromatography"]
    assert rows["multimodal anion-exchange chromatography"]["broader"] == ["multimodal chromatography"]
    assert "broader" not in rows["Fab fragment"] and "narrower" not in rows["Fab fragment"]


def test_a_name_may_have_two_broader_names(tmp_path):
    rows = _index(tmp_path, BROADER + "- broader: cation-exchange chromatography\n"
                                      "  narrower: [multimodal cation-exchange chromatography]\n")
    assert rows["multimodal cation-exchange chromatography"]["broader"] == [
        "cation-exchange chromatography", "multimodal chromatography"]


def test_relate_writes_related_lists_both_ways(tmp_path):
    rows = _index(tmp_path, "- relate: [Fab fragment, Fc fragment]\n  confidence: medium\n")
    assert rows["Fab fragment"]["related"] == ["Fc fragment"] and rows["Fc fragment"]["related"] == ["Fab fragment"]


def test_no_merges_leaves_rows_without_link_lists(tmp_path):
    rows = _index(tmp_path, "")
    assert all(not ({"broader", "narrower", "related"} & set(r)) for r in rows.values())


def test_broader_through_an_absorbed_name_lands_on_the_target(tmp_path):
    text = ("- absorb_into: multimodal chromatography\n  absorb: [mixed-mode chromatography]\n"
            "- broader: mixed-mode chromatography\n  narrower: [multimodal cation-exchange chromatography]\n")
    entries, links = _links(tmp_path, text)
    assert links["multimodal chromatography"]["narrower"] == ["multimodal cation-exchange chromatography"]
    assert links["multimodal cation exchange chromatography"]["broader"] == ["multimodal chromatography"]


def test_broader_through_a_name_absorbed_without_a_match_resolves_too(tmp_path):
    # An absorbed name no paper spells is kept as an alias of the target, so a link through it still lands.
    text = ("- absorb_into: multimodal chromatography\n  absorb: [MMC]\n"
            "- broader: MMC\n  narrower: [multimodal anion-exchange chromatography]\n")
    entries, links = _links(tmp_path, text)
    assert links["multimodal chromatography"]["narrower"] == ["multimodal anion-exchange chromatography"]


def test_a_name_matching_nothing_is_skipped_not_fatal(tmp_path):
    entries, links = _links(tmp_path, "- broader: chromatography\n  narrower: [multimodal chromatography]\n"
                                      "- relate: [Fab fragment, nothing at all]\n")
    assert links == {}


def test_a_cycle_is_a_hard_error(tmp_path):
    text = ("- broader: multimodal chromatography\n  narrower: [multimodal cation-exchange chromatography]\n"
            "- broader: multimodal cation-exchange chromatography\n  narrower: [cation-exchange chromatography]\n"
            "- broader: cation-exchange chromatography\n  narrower: [multimodal chromatography]\n")
    with pytest.raises(RenderError, match="cycle"):
        _links(tmp_path, text)


def test_a_cycle_made_by_an_absorb_is_a_hard_error(tmp_path):
    # Both ends become one entry after the absorb: that entry would be broader than itself.
    text = ("- absorb_into: multimodal chromatography\n  absorb: [mixed-mode chromatography]\n"
            "- broader: mixed-mode chromatography\n  narrower: [multimodal chromatography]\n")
    with pytest.raises(RenderError, match="cycle"):
        _links(tmp_path, text)


@pytest.mark.parametrize("text, why", [
    ("- broader: a\n", "narrower"),
    ("- broader: a\n  narrower: []\n", "at least one"),
    ("- broader: a\n  narrower: b\n", "list of strings"),
    ("- broader: [a]\n  narrower: [b]\n", "one name"),
    ("- broader: a\n  narrower: [b]\n  relate: [a, b]\n", "exactly one"),
    ("- broader: a\n  narrower: [b]\n  absorb: [c]\n", "unknown key"),
    ("- broader: a\n  narrower: [b]\n  typo: 1\n", "unknown key"),
])
def test_malformed_broader_fails(tmp_path, text, why):
    with pytest.raises(RenderError, match=why):
        _merges(tmp_path, text)


@pytest.mark.parametrize("text", [
    "- absorb_into: a\n  absorb: [b]\n  confidence: high\n",
    "- relate: [a, b]\n  confidence: low\n",
    BROADER,
])
def test_confidence_is_an_allowed_key_in_every_verb(tmp_path, text):
    assert len(_merges(tmp_path, text)) >= 1
