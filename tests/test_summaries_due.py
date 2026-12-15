"""Which concepts are due and why, the run order, and the batches."""

from typing import Dict, Sequence

import pytest

from zotwise.config import Config
from zotwise.render.concepts import ConceptIndex
from zotwise.summaries.due import EXPLICIT, NEW, REFRESH, Due, DueError, due_concepts
from zotwise.summaries.inputs import BATCH_TOKENS, Built, batches, packet, slugs
from zotwise.summaries.keys import key_moves
from zotwise.summaries.library import Concept, Library, Paper
from zotwise.summaries.store import EXPLAINER, LONG, NOT_GENERAL, SHORT, SUMMARY, Current, Stored

CFG = Config(vault_root=None, data_dir=None)  # type: ignore[arg-type]


def _paper(key: str) -> Paper:
    return Paper(key, f"{key} 2001", key, 2001, f"Title {key}", f"{key} - 2001", "experimental", "finding", "prior")


def lib(concepts: Dict[str, Sequence[str]], aliases: Dict[str, Sequence[str]] = None) -> Library:
    aliases = aliases or {}
    entries = [{"canonical": name, "aliases": list(aliases.get(name, []))} for name in concepts]
    index = ConceptIndex(entries)
    found = {}
    for e in entries:
        key = index.concept_key(e["canonical"])
        found[key] = Concept(key, e["canonical"], key.replace(" ", "-"), tuple(e["aliases"]), ("methods",), (), (), (),
                             tuple(concepts[e["canonical"]]))
    papers = {k: _paper(k) for ps in concepts.values() for k in ps}
    return Library(found, papers, index)


def stored(key: str, part: str, papers: Sequence[str], kind: str = "") -> Stored:
    return Stored(key, part, tuple(sorted(papers)), "2026-10-20T00:00:00+00:00", explainer="x" if part == EXPLAINER else "",
                  explainer_kind=kind)


def current(*rows: Stored) -> Current:
    c = Current()
    for r in rows:
        c.rows.setdefault(r.concept_key, {})[r.part] = r
    return c


def by_name(due):
    return {d.concept.canonical: d for d in due}


P3, P4, P5 = ["A", "B", "C"], ["A", "B", "C", "D"], ["A", "B", "C", "D", "E"]


def test_new_concepts_get_both_parts_at_their_tier_and_small_ones_nothing():
    due = by_name(due_concepts(lib({"three": P3, "five": P5, "two": ["A", "B"]}), Current(), CFG))
    assert set(due) == {"three", "five"}
    assert (due["three"].summary, due["three"].explainer, due["three"].tier) == (NEW, NEW, SHORT)
    assert (due["five"].summary, due["five"].explainer, due["five"].tier) == (NEW, NEW, LONG)
    assert due["five"].parts == "both"


def test_refresh_needs_two_added_papers():
    stored_rows = [stored("c", SUMMARY, P3), stored("c", EXPLAINER, P3, SHORT)]
    assert due_concepts(lib({"c": P4}), current(*stored_rows), CFG) == []
    (d,) = due_concepts(lib({"c": ["A", "B", "C", "D", "F"]}), current(*stored_rows), CFG)
    assert (d.summary, d.added) == (REFRESH, 2)


def test_removals_never_trigger_a_refresh():
    rows = [stored("c", SUMMARY, ["A", "B", "C", "D", "E", "F"]), stored("c", EXPLAINER, P3, LONG)]
    # Three papers left (a merge moved them away): nothing due.
    assert due_concepts(lib({"c": P3}), current(*rows), CFG) == []
    # Three left and one joined: still only one added.
    assert due_concepts(lib({"c": ["A", "B", "C", "G"]}), current(*rows), CFG) == []


def test_reaching_five_papers_makes_a_long_explainer_due():
    rows = [stored("c", SUMMARY, P4), stored("c", EXPLAINER, P4, SHORT)]
    (d,) = due_concepts(lib({"c": P5}), current(*rows), CFG)
    assert (d.summary, d.explainer, d.tier, d.parts) == (None, NEW, LONG, EXPLAINER)
    # A long or not_general explainer is never refreshed by new papers.
    for kind in (LONG, NOT_GENERAL):
        rows = [stored("c", SUMMARY, P5), stored("c", EXPLAINER, P3, kind)]
        assert due_concepts(lib({"c": P5 + ["F"]}), current(*rows), CFG) == []


def test_rename_only_nothing_due():
    rows = [stored("old name", SUMMARY, P3), stored("old name", EXPLAINER, P3, SHORT)]
    # The canonical spelling changes, the old one becomes an alias: the key moves with it.
    library = lib({"new name": P3}, {"new name": ["old name"]})
    concepts = [(c.key, [c.canonical, *c.aliases], c.papers) for c in library.concepts.values()]
    moves = key_moves({"old name": P3}, concepts)
    assert moves == {"old name": "new name"}
    c = current(*rows)
    c.rows["new name"] = c.rows.pop("old name")
    assert due_concepts(library, c, CFG) == []


def test_a_retired_key_with_two_owners_or_a_taken_target_does_not_move():
    concepts = [("a", ["a", "x"], P3), ("b", ["b", "x"], P3)]
    assert key_moves({"x": P3}, concepts) == {}
    assert key_moves({"x": P3, "a": P3}, [("a", ["a", "x"], P3)]) == {}


def test_a_merge_that_brings_papers_in_is_not_a_rename():
    # Review finding: A (3 papers, a summary) absorbed into B (1 paper, no text). B now carries A's name and
    # 4 papers. Not a rename, so A's text stays under its key; it carries over to
    # B, and one joined paper is below the refresh threshold. No explainer was stored: due as new.
    library = lib({"b": ["A", "B", "C", "D"]}, {"b": ["a"]})
    concepts = [(c.key, [c.canonical, *c.aliases], c.papers) for c in library.concepts.values()]
    assert key_moves({"a": P3}, concepts) == {}
    (d,) = due_concepts(library, current(stored("a", SUMMARY, P3)), CFG)
    assert (d.concept.key, d.summary, d.explainer) == ("b", None, NEW)


def test_explicit_names_explainers_and_all():
    rows = [stored("c", SUMMARY, P3), stored("c", EXPLAINER, P3, SHORT), stored("d", SUMMARY, P3),
            stored("d", EXPLAINER, P3, SHORT)]
    library = lib({"c": P3, "d": P3, "e": P3})
    (d,) = due_concepts(library, current(*rows), CFG, names=["c"])
    assert (d.summary, d.explainer) == (EXPLICIT, None)
    (d,) = due_concepts(library, current(*rows), CFG, names=["C"], explainers=True)
    assert (d.summary, d.explainer) == (EXPLICIT, EXPLICIT)
    every = by_name(due_concepts(library, current(*rows), CFG, every=True))
    assert (every["c"].summary, every["c"].explainer) == (EXPLICIT, None)
    # A concept with nothing stored keeps its rule reason: new, not explicit.
    assert (every["e"].summary, every["e"].explainer) == (NEW, NEW)


def test_explicit_names_must_be_qualifying_concepts():
    library = lib({"c": P3, "small": ["A"]})
    with pytest.raises(DueError) as err:
        due_concepts(library, Current(), CFG, names=["nothing like it", "small"])
    assert "'nothing like it' is not a concept" in str(err.value) and "'small' has 1 paper(s)" in str(err.value)


def test_order_new_before_refresh_then_most_papers():
    rows = [stored("big refresh", SUMMARY, P3), stored("big refresh", EXPLAINER, P3, LONG)]
    library = lib({"big refresh": P5 + ["F", "G"], "small new": P3, "large new": P5})
    names = [d.concept.canonical for d in due_concepts(library, current(*rows), CFG)]
    assert names == ["large new", "small new", "big refresh"]


def _built(name: str, tier: str = SHORT, explainer: bool = True, size: int = 100) -> Built:
    c = Concept(name, name, name, (), (), (), (), (), tuple(P3))
    return Built(Due(c, NEW, NEW if explainer else None, tier), name, "x" * (size * 4))


def test_batches_of_fifteen_or_six_with_a_long_explainer():
    sizes = [len(b) for b in batches([_built(f"c{i}") for i in range(32)])]
    assert sizes == [15, 15, 2]
    mixed = [_built("long", LONG)] + [_built(f"c{i}") for i in range(10)]
    assert [len(b) for b in batches(mixed)] == [6, 5]
    # A long tier with only the summary due is not a long explainer.
    assert [len(b) for b in batches([_built(f"c{i}", LONG, explainer=False) for i in range(15)])] == [15]


def test_batches_cap_tokens_and_an_oversize_packet_goes_alone():
    sizes = [len(b) for b in batches([_built(f"c{i}", size=25_000) for i in range(5)])]
    assert sizes == [2, 2, 1]
    groups = batches([_built("a", size=100), _built("huge", size=BATCH_TOKENS + 1), _built("b", size=100)])
    assert [[b.slug for b in g] for g in groups] == [["a"], ["huge"], ["b"]]


def test_an_explainer_only_packet_has_names_lists_and_used_as_lines_only():
    library = lib({"c": P3})
    c = library.concepts["c"]
    c.used_as.update({"A": ("resin in column runs",), "B": ("free ligand",)})
    text = packet(Due(c, None, NEW, SHORT), library)
    assert "- used as resin in column runs" in text and "- used as not recorded" in text
    assert not any(k in text for k in ("[A]", "A 2001", "Title A", "Core finding"))
    full = packet(Due(c, NEW, NEW, SHORT), library)
    assert "## A\nLabel: A 2001\nYear: 2001\nTitle: Title A" in full and "Comparison to prior: prior" in full


def test_every_concept_gets_its_own_packet_file_stem():
    def due(key: str, slug: str) -> Due:
        return Due(Concept(key, key, slug, (), (), (), (), (), ()), NEW, None, SHORT)

    # A concept whose own slug is `foo-2` and two concepts slugged `foo`, in either order.
    for order in (["foo", "foo", "foo-2"], ["foo-2", "foo", "foo"]):
        got = slugs([due(f"k{i}", s) for i, s in enumerate(order)])
        assert len(set(got.values())) == 3, got
