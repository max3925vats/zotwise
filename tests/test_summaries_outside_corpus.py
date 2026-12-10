"""Only a qualifying concept's summary citing a paper outside the corpus is
due and counted in the build line; one of a concept below summary_min_papers, absorbed or gone is hidden, not
due, and logged. Synthetic keys."""


from zotwise.config import Config
from zotwise.render.concepts import ConceptIndex
from zotwise.summaries.command import _hidden_lines
from zotwise.summaries.due import STALE, due_concepts
from zotwise.summaries.keys import outside_corpus
from zotwise.summaries.library import Concept, Library, Paper
from zotwise.summaries.store import SUMMARY, Current, Stored

CFG = Config(vault_root=None, data_dir=None)  # type: ignore[arg-type]
WRITTEN = "2026-10-20T00:00:00+00:00"
AT = "2026-10-01T00:00:00Z"
CITED = ("A1", "B2", "C3")


def _lib(stamps):
    index = ConceptIndex([{"canonical": "resin", "aliases": []}])
    key = index.concept_key("resin")
    papers = {k: Paper(k, f"{k} 2001", k, 2001, "t", f"{k} - 2001", "experimental", "f", "p", at)
              for k, at in stamps.items()}
    concept = Concept(key, "resin", "resin", (), ("methods",), (), (), (), tuple(sorted(papers)))
    return Library({key: concept}, papers, index), key


def _current(key):
    c = Current()
    c.rows[key] = {SUMMARY: Stored(key, SUMMARY, CITED, WRITTEN, cited=CITED,
                                   cited_at=tuple((k, AT) for k in CITED), in_library="x")}
    return c


def test_a_concept_falling_below_the_minimum_is_neither_due_nor_counted():
    lib, key = _lib({"A1": AT, "B2": AT})              # C3 left the corpus: 2 papers, below 3
    current = _current(key)
    assert due_concepts(lib, current, CFG) == []
    due, hidden = outside_corpus(current, {c.key for c in lib.concepts.values() if c.count >= 3}, lib.papers)
    assert due == {} and hidden == {key: ["C3"]}
    assert _hidden_lines(current, set(), lib)[0].startswith("Hidden, not due: 1 stored summaries")


def test_a_qualifying_concepts_summary_citing_a_gone_paper_is_due_as_stale_and_counted():
    lib, key = _lib({"A1": AT, "B2": AT, "D4": AT})    # C3 gone, D4 joined: still 3 papers
    current = _current(key)
    assert [d.summary for d in due_concepts(lib, current, CFG)] == [STALE]
    due, hidden = outside_corpus(current, {key}, lib.papers)
    assert due == {key: ["C3"]} and hidden == {}
    assert _hidden_lines(current, {key}, lib) == []


def test_a_gone_concept_is_hidden():
    lib, key = _lib({"A1": AT})
    current = _current("gone-concept")
    due, hidden = outside_corpus(current, {key}, lib.papers)
    assert due == {} and hidden == {"gone-concept": ["B2", "C3"]}


def test_when_the_paper_returns_extracted_again_the_concept_is_due_as_stale():
    lib, key = _lib({"A1": AT, "B2": AT, "C3": "2026-11-29T00:00:00Z"})     # back, with a new extracted_at
    current = _current(key)
    assert [d.summary for d in due_concepts(lib, current, CFG)] == [STALE]
    assert outside_corpus(current, {key}, lib.papers) == ({}, {})


def test_status_lists_the_hidden_ones_with_verbose(monkeypatch):
    import zotwise.summaries.command as cmd
    lib, key = _lib({"A1": AT, "B2": AT})
    current = _current(key)
    monkeypatch.setattr(cmd, "is_verbose", lambda: False)
    assert _hidden_lines(current, set(), lib)[-1].endswith("(--verbose lists them)")
    monkeypatch.setattr(cmd, "is_verbose", lambda: True)
    lines = _hidden_lines(current, set(), lib)
    assert lines[1] == f"  {key} (2 papers): C3"
