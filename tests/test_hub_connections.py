"""The hub Connections section. Broader, Narrower, Related and
Often with, each line only when non-empty, the section left out when empty, path links, Often with from shared
papers after merges (at least 2, at most 5, by count then name)."""

import json
from pathlib import Path

from zotwise.render.connections import connections_section, cooccurrence, often_with
from zotwise.render.format_version import RENDER_FORMAT_VERSION
from zotwise.render.hubs import pass_c
from zotwise.render.passes import INDEX_NAME, _load_yaml, load_notenames, pass_a
from zotwise.render.paths import HUB_DIR

from conftest import FLAT


def _rec(year, **concepts) -> dict:
    return {"bib": {"authors": ["A Woo"], "year": year}, "study_type": "experimental",
            "study_type_secondary": None, "core_finding": "x", "concepts": concepts}


# ubiquitin and Nuvia cPrime share 3 papers; mixed-mode chromatography folds into multimodal chromatography.
RECORDS = {
    "K1": _rec(2010, targets=["ubiquitin"], materials=["Nuvia cPrime"], topics=["multimodal chromatography"]),
    "K2": _rec(2011, targets=["ubiquitin"], materials=["Nuvia cPrime"], topics=["mixed-mode chromatography"]),
    "K3": _rec(2012, targets=["ubiquitin", "lysozyme"], materials=["Nuvia cPrime"]),
    "K4": _rec(2013, targets=["lysozyme"], topics=["multimodal cation-exchange chromatography"]),
    "K5": _rec(2014, targets=["Fab fragment", "Fc fragment"]),
}
MERGES = ("- absorb_into: multimodal chromatography\n  absorb: [mixed-mode chromatography]\n"
          "- broader: multimodal chromatography\n  narrower: [multimodal cation-exchange chromatography]\n"
          "- relate: [Fab fragment, Fc fragment]\n")


def _render(tmp_path: Path, merges: str = MERGES) -> Path:
    corpus, index_dir, vault = tmp_path / "corpus", tmp_path / "index", tmp_path / "vault"
    corpus.mkdir()
    vault.mkdir()
    for stem, record in RECORDS.items():
        (corpus / f"{stem}.json").write_text(json.dumps(record))
    (tmp_path / "merges.yaml").write_text(merges)
    pass_a(corpus, index_dir, tmp_path / "merges.yaml")
    report = pass_c(corpus, vault, _load_yaml(index_dir / INDEX_NAME), load_notenames(index_dir), layout=FLAT)
    assert not report.failed
    return vault


def _hub(vault: Path, name: str) -> str:
    return (vault / HUB_DIR / f"{name}.md").read_text()


def _link(name: str) -> str:
    return f"[[{HUB_DIR}/{name}|{name}]]"


def test_often_with_counts_shared_papers_after_merges(tmp_path):
    vault = _render(tmp_path)
    hub = _hub(vault, "ubiquitin")
    # Nuvia cPrime shares 3 papers; multimodal chromatography 2 once mixed-mode folds in; lysozyme only 1.
    assert f"**Often with:** {_link('Nuvia cPrime')} (3), {_link('multimodal chromatography')} (2)\n" in hub
    assert "lysozyme" not in hub.split("## Papers")[0]


def test_section_sits_after_the_body_lines_and_before_the_papers(tmp_path):
    vault = _render(tmp_path)
    hub = _hub(vault, "multimodal chromatography")
    assert hub.index("**Also written as:**") < hub.index("## Connections\n\n") < hub.index("## Papers")
    assert f"**Narrower:** {_link('multimodal cation-exchange chromatography')}\n" in hub
    narrow = _hub(vault, "multimodal cation-exchange chromatography")
    assert f"**Broader:** {_link('multimodal chromatography')}\n" in narrow


def test_related_line_and_empty_lines_left_out(tmp_path):
    hub = _hub(_render(tmp_path), "Fab fragment")
    section = hub.split("## Connections\n\n")[1].split("\n\n")[0]
    assert section == f"**Related:** {_link('Fc fragment')}"


def test_no_connections_no_section(tmp_path):
    vault = _render(tmp_path, merges="")
    assert "## Connections" not in _hub(vault, "Fab fragment")       # one paper, no links
    assert "## Connections" in _hub(vault, "ubiquitin")              # Often with alone still shows


def test_often_with_keeps_five_ordered_by_count_then_name():
    papers = {"hub": ["p1", "p2", "p3"], "b": ["p1", "p2"], "A": ["p1", "p2"], "c": ["p1", "p2", "p3"],
              "d": ["p2", "p3"], "e": ["p1", "p3"], "f": ["p1", "p2"], "g": ["p1"]}
    got = often_with(cooccurrence(papers))["hub"]
    assert got == [("c", 3), ("A", 2), ("b", 2), ("d", 2), ("e", 2)]


def test_cooccurrence_counts_each_pair_once_with_names_in_order():
    pairs = cooccurrence({"b": ["p1", "p2"], "a": ["p2", "p1", "p1"], "c": ["p3"]})
    assert pairs == {("a", "b"): 2}


def test_connections_section_sorts_names_and_omits_empty_lines():
    entry = {"broader": ["zeta", "Alpha"], "narrower": [], "related": None}
    out = connections_section(entry, [], lambda n: f"<{n}>")
    assert out == "## Connections\n\n**Broader:** <Alpha>, <zeta>"
    assert connections_section({}, [], str) == ""


def test_format_version_raised():
    assert RENDER_FORMAT_VERSION >= 3     # raised by the Connections section; later changes raise it again
