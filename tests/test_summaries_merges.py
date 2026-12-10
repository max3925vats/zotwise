"""Summaries across merges: explainers carry over to
the survivor, a summary keeps rendering until its refresh, the refresh reads every merged name's summary, and
below 3 papers the explainer always renders and the summary while its cited papers remain."""

from typing import Dict, Sequence

from zotwise.config import Config
from zotwise.render.concepts import ConceptIndex
from zotwise.render.summary_block import SummaryContext, hub_summary, link_for
from zotwise.summaries.due import NEW, REFRESH, due_concepts
from zotwise.summaries.inputs import build
from zotwise.summaries.library import Concept, Library, Paper
from zotwise.summaries.store import EXPLAINER, LONG, SHORT, SUMMARY, Current, Stored

CFG = Config(vault_root=None, data_dir=None)  # type: ignore[arg-type]
LINK = link_for({}, "Literature/Extractions")


def lib(concepts: Dict[str, Sequence[str]], aliases: Dict[str, Sequence[str]]) -> Library:
    entries = [{"canonical": name, "aliases": list(aliases.get(name, []))} for name in concepts]
    index = ConceptIndex(entries)
    found = {}
    for e in entries:
        key = index.concept_key(e["canonical"])
        found[key] = Concept(key, e["canonical"], key.replace(" ", "-"), tuple(e["aliases"]), ("methods",), (), (), (),
                             tuple(concepts[e["canonical"]]))
    papers = {k: Paper(k, f"{k} 2001", k, 2001, f"Title {k}", f"{k} - 2001", "experimental", "finding", "prior")
              for ps in concepts.values() for k in ps}
    return Library(found, papers, index)


def summary(key: str, papers: Sequence[str], cited: Sequence[str] = (), text: str = "") -> Stored:
    return Stored(key, SUMMARY, tuple(sorted(papers)), "2026-10-20T00:00:00+00:00", canonical=key,
                  in_library=text or f"About {key}.", roles=("A role.",), development="Grew.",
                  agreements="No conflict.", cited=tuple(cited))


def explainer(key: str, papers: Sequence[str], kind: str = SHORT) -> Stored:
    return Stored(key, EXPLAINER, tuple(sorted(papers)), "2026-10-20T00:00:00+00:00", canonical=key,
                  explainer=f"What {key} is.", explainer_kind=kind)


def current(*rows: Stored) -> Current:
    c = Current()
    for r in rows:
        c.rows.setdefault(r.concept_key, {})[r.part] = r
    return c


def ctx(rows: Current, key: str, names: Sequence[str], papers: Sequence[str]) -> SummaryContext:
    return SummaryContext(rows, 3).resolved([(key, names, papers)])


# Two names absorbed into "b": "a" (3 papers) and "c" (4 papers).
NAMES = ["b", "a", "c"]
ALL = ["A", "B", "C", "D", "E", "F", "G"]


def test_explainer_survivors_own_first():
    rows = current(explainer("b", ["G"]), explainer("a", ["A", "B", "C"]), explainer("c", ["D", "E", "F", "G"]))
    assert ctx(rows, "b", NAMES, ALL).explainer("b").concept_key == "b"


def test_explainer_else_the_absorbed_name_with_the_most_papers():
    rows = current(explainer("a", ["A", "B", "C"]), explainer("c", ["D", "E", "F", "G"]))
    c = ctx(rows, "b", NAMES, ALL)
    assert c.explainer("b").concept_key == "c"
    assert hub_summary(c, "b", ALL, LINK).endswith("What c is.")


def test_summary_survivors_own_keeps_rendering_with_its_provenance_line():
    rows = current(summary("b", ["A", "B", "C"], text="Own."), summary("c", ["D", "E", "F", "G"], text="Theirs."))
    text = hub_summary(ctx(rows, "b", NAMES, ALL), "b", ALL, LINK)
    assert "Own." in text and "Theirs." not in text and "*From 3 papers, 2026-10-20.*" in text


def test_summary_else_the_absorbed_name_with_the_most_papers_when_its_citations_belong_to_the_survivor():
    rows = current(summary("a", ["A", "B", "C"], ["A"], "From a."), summary("c", ["D", "E", "F", "G"], ["D", "E"], "From c."))
    text = hub_summary(ctx(rows, "b", NAMES, ALL), "b", ALL, LINK)
    assert "From c." in text and "From a." not in text
    # c cites E, which is not the survivor's: c's summary does not render.
    without_e = [p for p in ALL if p != "E"]
    assert "## Summary" not in hub_summary(ctx(rows, "b", NAMES, without_e), "b", without_e, LINK)


def test_the_refresh_rule_counts_from_the_carried_summary():
    library = lib({"b": ["A", "B", "C", "D"]}, {"b": ["a"]})
    rows = current(summary("a", ["A", "B", "C"]), explainer("a", ["A", "B", "C"]))
    assert due_concepts(library, rows, CFG) == []    # one paper joined; the carried summary and explainer stand
    library = lib({"b": ["A", "B", "C", "D", "E"]}, {"b": ["a"]})
    (d,) = due_concepts(library, rows, CFG)
    assert (d.summary, d.added) == (REFRESH, 2)


def test_a_short_explainer_becomes_due_as_long_after_a_merge():
    library = lib({"b": ["A", "B", "C", "D", "E"]}, {"b": ["a"]})
    rows = current(summary("b", ["A", "B", "C", "D", "E"]), explainer("a", ["A", "B", "C"], SHORT))
    (d,) = due_concepts(library, rows, CFG)
    assert (d.summary, d.explainer, d.tier) == (None, NEW, LONG)
    # A long one carried over is never rewritten.
    rows = current(summary("b", ["A", "B", "C", "D", "E"]), explainer("a", ["A", "B", "C"], LONG))
    assert due_concepts(library, rows, CFG) == []


def test_the_refresh_gets_every_merged_names_summary_under_its_name():
    library = lib({"b": ALL}, {"b": ["a", "c"]})
    rows = current(summary("b", ["G"], text="Own."), summary("a", ["A", "B", "C"], text="From a."),
                   summary("c", ["D", "E", "F", "G"], text="From c."))
    (d,) = due_concepts(library, rows, CFG)
    assert d.summary == REFRESH
    (built,) = build([d], library, rows)
    prev = built.previous
    assert prev.index("# Previous summary of b (1 papers") < prev.index("# Previous summary of c (4 papers") \
        < prev.index("# Previous summary of a (3 papers")
    assert "Own." in prev and "From a." in prev and "From c." in prev


def test_after_the_refresh_absorbed_summaries_are_not_read_again():
    library = lib({"b": [*ALL, "H", "I"]}, {"b": ["a", "c"]})
    rows = current(summary("b", ALL, text="Refreshed."), summary("a", ["A", "B", "C"], text="From a."),
                   summary("c", ["D", "E", "F"], text="From c."))
    (d,) = due_concepts(library, rows, CFG)
    (built,) = build([d], library, rows)
    assert built.previous.startswith("# Previous summary (7 papers") and "From a." not in built.previous


def test_a_single_previous_summary_keeps_its_plain_heading():
    library = lib({"b": ["A", "B", "C", "D", "E"]}, {"b": []})
    rows = current(summary("b", ["A", "B", "C"]))
    (d,) = due_concepts(library, rows, CFG)
    (built,) = build([d], library, rows)
    assert built.previous.startswith("# Previous summary (3 papers, 2026-10-20)")


def test_below_three_papers_explainer_always_and_summary_while_its_cited_papers_remain():
    rows = current(summary("b", ["A", "B", "C"], ["A", "B"], "Still true."), explainer("b", ["A", "B", "C"]))
    two = hub_summary(SummaryContext(rows, 3), "b", ["A", "B"], LINK)
    assert "Still true." in two and "What b is." in two
    one = hub_summary(SummaryContext(rows, 3), "b", ["A"], LINK)
    assert "## Summary" not in one and "What b is." in one
    # Nothing new is written below 3 papers.
    assert due_concepts(lib({"b": ["A", "B"]}, {"b": []}), Current(), CFG) == []
