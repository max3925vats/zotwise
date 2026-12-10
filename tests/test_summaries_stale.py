"""A summary citing a paper that left the corpus or was extracted
again is due and hidden until rewritten; and the one uncited coverage sentence."""

import pytest

from zotwise.config import Config
from zotwise.render.concepts import ConceptIndex
from zotwise.render.summary_block import SummaryContext
from zotwise.summaries import store as st
from zotwise.summaries.checks import check_summary, coverage_sentence
from zotwise.summaries.due import STALE, due_concepts
from zotwise.summaries.keys import stale
from zotwise.summaries.library import Concept, Library, Paper
from zotwise.summaries.store import SUMMARY, Current, Provenance, Stored

from summaries_fakes import good_summary

CFG = Config(vault_root=None, data_dir=None)  # type: ignore[arg-type]
WRITTEN = "2026-10-20T00:00:00+00:00"
KEYS = ("A1", "B2", "C3")


def _lib(stamps):
    index = ConceptIndex([{"canonical": "resin", "aliases": []}])
    key = index.concept_key("resin")
    papers = {k: Paper(k, f"{k} 2001", k, 2001, "t", f"{k} - 2001", "experimental", "f", "p", at)
              for k, at in stamps.items()}
    concept = Concept(key, "resin", "resin", (), ("methods",), (), (), (), tuple(sorted(papers)))
    return Library({key: concept}, papers, index), key


def _current(key, cited_at=()):
    s = Stored(key, SUMMARY, KEYS, WRITTEN, cited=KEYS, cited_at=cited_at, in_library="x")
    c = Current()
    c.rows[key] = {SUMMARY: s}
    return c, s


def test_a_cited_paper_extracted_again_makes_the_summary_due_and_hidden():
    lib, key = _lib({"A1": "2026-10-01T00:00:00Z", "B2": "2026-10-01T00:00:00Z", "C3": "2026-10-01T00:00:00Z"})
    current, s = _current(key, (("A1", "2026-10-01T00:00:00Z"), ("B2", "2026-10-01T00:00:00Z"),
                                ("C3", "2026-10-01T00:00:00Z")))
    assert [d.summary for d in due_concepts(lib, current, CFG)] == [None]       # its explainer is new, not this
    changed = dict(lib.stamps, B2="2026-11-25T00:00:00Z")
    lib2, _ = _lib(changed)
    due = due_concepts(lib2, current, CFG)
    assert [d.summary for d in due] == [STALE] and "extracted again" in due[0].reason()
    ctx = SummaryContext(current, 3, corpus=changed)
    assert ctx.summary(key, KEYS) is None
    assert SummaryContext(current, 3, corpus=lib.stamps).summary(key, KEYS) is s


def test_a_cited_paper_that_left_the_corpus_makes_it_due_and_hidden():
    stamps = {"A1": "2026-10-01", "B2": "2026-10-01", "C3": "2026-10-01", "D4": "2026-10-01"}
    lib, key = _lib(stamps)
    current, s = _current(key)
    assert not stale(s, stamps)
    gone = {k: v for k, v in stamps.items() if k != "C3"}
    assert stale(s, gone)
    lib2, _ = _lib(gone)
    assert [d.summary for d in due_concepts(lib2, current, CFG)] == [STALE]
    assert [d.summary for d in due_concepts(lib, current, CFG)] == [None]
    # Hidden whatever the paper count, unlike the paper-count rule alone.
    assert SummaryContext(current, 1, corpus=gone).summary(key, ("A1", "B2", "D4")) is None


def test_a_summary_from_before_cited_at_is_compared_with_its_written_time():
    lib, key = _lib({"A1": "2026-10-01T00:00:00Z", "B2": "2026-10-19T23:00:00Z", "C3": "2026-09-01"})
    current, s = _current(key)
    assert not stale(s, lib.stamps)
    assert stale(s, dict(lib.stamps, C3="2026-10-21T08:00:00Z"))
    assert not stale(s, None)


def test_the_store_keeps_cited_at_and_an_old_store_gains_the_column(tmp_path):
    import sqlite3
    path = tmp_path / "summaries.sqlite"
    old = sqlite3.connect(path)
    old_ddl = st.DDL.replace("    cited_at TEXT,                   -- JSON {item key: its extracted_at when "
                             "written}\n", "")
    assert old_ddl != st.DDL  # the line really went, or the "old" store already has the column
    old.executescript(old_ddl)
    old.close()
    conn = st.connect(path)
    values = {**good_summary(list(KEYS)), "cited_at": {"A1": "2026-10-01", "B2": "2026-10-02"}}
    st.write_part(conn, "resin", SUMMARY, "resin", KEYS, values, Provenance("r", "m", "e", "h"))
    conn.commit()
    conn.close()
    row = st.read_current(path).get("resin", SUMMARY)
    assert row.cited_at == (("A1", "2026-10-01"), ("B2", "2026-10-02"))


PAPERS = set(KEYS)


@pytest.mark.parametrize("sentence, ok", [
    ("Coverage is thin: two reviews and two modeling papers.", True),
    ("The library holds 12 papers on this.", True),
    ("Two papers report binding at 40 mg/mL.", False),
    ("Three papers report yields above 95%.", False),
    ("No count appears in this sentence.", False),
    ("A1 and two other papers say so.", False),
])
def test_coverage_sentence(sentence, ok):
    assert coverage_sentence(sentence, PAPERS) is ok


@pytest.mark.parametrize("field", ["in_library", "development"])
def test_one_uncited_coverage_sentence_passes_and_two_fail(field):
    base = good_summary(list(KEYS))
    one = {**base, field: base[field] + " Coverage is thin: two reviews and two modeling papers."}
    values, why = check_summary(one, PAPERS)
    assert why is None, why
    two = {**base, field: base[field] + " Coverage is thin: two reviews. Only three papers are modeling papers."}
    values, why = check_summary(two, PAPERS)
    assert values is None and f"{field} has a sentence without a citation" in why
    bad = {**base, field: base[field] + " Two papers report binding at 40 mg/mL."}
    assert check_summary(bad, PAPERS)[0] is None
