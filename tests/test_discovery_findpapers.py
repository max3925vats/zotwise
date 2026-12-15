"""The findpapers wrapper.

Two kinds of test: a fake engine pins the exact calls; the real package (no network: a socket guard fails any
connection) checks the mapping of its own objects and that its signatures take every keyword the wrapper passes.
"""

import datetime as dt
import inspect
import os
import socket
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from findpapers import Engine, Paper
from findpapers.core.author import Author
from findpapers.core.paper import PaperType
from findpapers.core.source import Source

from zotwise.discovery import findpapers_feed as fpf
from zotwise.discovery.feeds.common import FeedResult, Window
from zotwise.discovery.lists import Query
from zotwise.discovery.recent_seeds import Seed, last_ok
from zotwise.discovery.store import open_store, store_path
from zotwise.discovery.worktypes import findpapers_type, kept_type

NOW = datetime(2026, 11, 29, 6, tzinfo=timezone.utc)
SEEDS = [Seed(f"10.5/s{i}", f"Seed {i}", dt.date(2026, 11, 20 - i)) for i in range(1, 5)]


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a findpapers test opened a connection")
    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture
def conn(tmp_path):
    c = open_store(store_path(tmp_path))
    yield c
    c.close()


def paper(title="A found paper", doi="10.7/found", **extra):
    return Paper(title=title, abstract=extra.pop("abstract", "An abstract."), authors=extra.pop("authors", []),
                 source=extra.pop("source", None), publication_date=extra.pop("publication_date", dt.date(2026, 3, 4)),
                 doi=doi, **extra)


class FakeEngine:
    """Records every call; `fail_on` (1-based) raises on that call; otherwise answers `papers`."""

    def __init__(self, papers=None, fail_on=None):
        self.calls = []
        self.papers = papers if papers is not None else [paper()]
        self.fail_on = fail_on

    def _answer(self, method, first, kwargs):
        self.calls.append((method, first, kwargs))
        if self.fail_on == len(self.calls):
            raise RuntimeError("Semantic Scholar answered 500\nsecond line")
        return SimpleNamespace(papers=list(self.papers))

    def similar(self, seed, **kwargs):
        return self._answer("similar", seed, kwargs)

    def search(self, query, **kwargs):
        return self._answer("search", query, kwargs)


OPTIONS = {"enrichment_databases": [], "max_cited_by": 1, "num_workers": 1, "show_progress": False,
           "verbose": False}


# The calls (fake engine)

def test_similar_once_per_seed_with_the_exact_arguments(conn):
    eng, result, stats = FakeEngine(), FeedResult("s2_similar"), fpf.FindpapersStats("s2_similar")
    fpf.similar_feed(eng, conn, SEEDS, ["10.5/s2"], NOW, result, stats, since=dt.date(2026, 11, 15))
    assert [c[1].doi for c in eng.calls] == ["10.5/s1", "10.5/s3", "10.5/s4"]
    method, seed, kwargs = eng.calls[0]
    assert method == "similar" and (seed.title, seed.abstract, seed.authors, seed.source) == ("Seed 1", "", [], None)
    assert seed.publication_date is None
    assert kwargs == {"databases": ["semantic_scholar", "pubmed"], "since": dt.date(2026, 11, 15),
                      "until": dt.date(2026, 11, 29), **OPTIONS}
    assert (stats.run, stats.skipped, result.requests) == (3, 1, 3)
    # One record (DOI dedup within the feed), its detail the first seed that found it.
    assert [d for _, d in result.records] == ["10.5/s1"]
    assert set(last_ok(conn, "s2_similar")) == {"10.5/s1", "10.5/s3", "10.5/s4"}


def test_keyword_searches_only_queries_with_a_string(conn):
    eng, result, stats = FakeEngine(), FeedResult("keyword"), fpf.FindpapersStats("keyword")
    queries = [Query("mmc", "close", "x", "[multimodal chromatography]"), Query("hic", "close", "y")]
    fpf.keyword_feed(eng, queries, Window(dt.date(2026, 11, 15), dt.date(2026, 11, 29)), result, stats)
    assert eng.calls == [("search", "[multimodal chromatography]",
                          {"databases": ["arxiv", "semantic_scholar"], "since": dt.date(2026, 11, 15),
                           "until": dt.date(2026, 11, 29), **OPTIONS})]
    assert (stats.run, stats.skipped) == (1, 1) and [d for _, d in result.records] == ["mmc"]


def test_an_exception_on_seed_3_keeps_seeds_1_and_2(conn):
    eng = FakeEngine(fail_on=3)
    eng.papers = []
    result, stats = FeedResult("s2_similar"), fpf.FindpapersStats("s2_similar")
    found = iter([[paper(doi="10.7/a")], [paper(doi="10.7/b")]])
    eng._answer = lambda m, f, k, inner=eng._answer: (inner(m, f, k), SimpleNamespace(papers=next(found)))[1]
    fpf.similar_feed(eng, conn, SEEDS, [], NOW, result, stats, secret="sekrit")
    assert [c.doi for c, _ in result.records] == ["10.7/a", "10.7/b"]
    assert result.error == "RuntimeError: Semantic Scholar answered 500"
    assert len(eng.calls) == 3 and set(last_ok(conn, "s2_similar")) == {"10.5/s1", "10.5/s2"}


def test_the_error_line_never_carries_the_key():
    assert fpf.error_line(ValueError("bad key sekrit in header"), "sekrit") == "ValueError: bad key <key> in header"
    assert fpf.error_line(ValueError(""), "sekrit") == "ValueError"


def test_retracted_and_counted(conn):
    eng = FakeEngine(papers=[paper(is_retracted=True), paper(doi="10.7/kept")])
    result, stats = FeedResult("s2_similar"), fpf.FindpapersStats("s2_similar")
    fpf.similar_feed(eng, conn, SEEDS[:1], [], NOW, result, stats)
    assert [c.doi for c, _ in result.records] == ["10.7/kept"] and stats.retracted == 1 and stats.returned == 2


# The Engine and its environment

def test_engine_clears_findpapers_variables_and_restores_them(monkeypatch):
    monkeypatch.setenv("FINDPAPERS_EMAIL", "someone@example.com")
    monkeypatch.setenv("FINDPAPERS_PROXY", "http://proxy.example:8080")
    monkeypatch.setenv("FINDPAPERS_SSL_VERIFY", "false")
    monkeypatch.setenv("FINDPAPERS_OPENALEX_API_TOKEN", "oa")
    eng = fpf.engine("s2key")
    assert isinstance(eng, Engine)
    # Private attributes, read in this test only, to prove nothing came in from the environment.
    assert (eng._email, eng._proxy, eng._ssl_verify, eng._openalex_api_key) == (None, None, True, None)
    assert eng._semantic_scholar_api_key == "s2key"
    assert os.environ["FINDPAPERS_EMAIL"] == "someone@example.com"
    assert os.environ["FINDPAPERS_SSL_VERIFY"] == "false"
    assert fpf.engine("")._semantic_scholar_api_key is None


def test_the_environment_is_restored_on_an_exception(monkeypatch):
    import findpapers
    monkeypatch.setenv("FINDPAPERS_EMAIL", "someone@example.com")

    def boom(**kwargs):
        assert "FINDPAPERS_EMAIL" not in os.environ
        raise RuntimeError("no")
    monkeypatch.setattr(findpapers, "Engine", boom)
    with pytest.raises(RuntimeError):
        fpf.engine(None)
    assert os.environ["FINDPAPERS_EMAIL"] == "someone@example.com"


def test_no_findpapers_means_no_engine(monkeypatch):
    monkeypatch.setitem(sys.modules, "findpapers", None)    # makes `from findpapers import Engine` fail
    assert fpf.engine("k") is None


def test_every_keyword_the_wrapper_passes_is_in_the_signatures():
    for fn, extra in ((Engine.__init__, {"semantic_scholar_api_key"}),
                      (Engine.search, {"databases", "since", "until"}),
                      (Engine.similar, {"databases", "since", "until"})):
        params = inspect.signature(fn).parameters
        wanted = extra | (set(OPTIONS) if fn is not Engine.__init__ else set())
        assert wanted <= set(params), (fn.__name__, wanted - set(params))
    assert set(fpf.CALL_OPTIONS) == set(OPTIONS)
    paper_params = inspect.signature(Paper.__init__).parameters
    assert {"title", "abstract", "authors", "source", "publication_date", "doi"} <= set(paper_params)


def test_max_cited_by_1_passes_the_library_validation():
    # search() and similar() do not check max_cited_by; the >= 1 check lives in the (private) snowball validator.
    from findpapers.runners.search_runner import SearchRunner
    from findpapers.runners.similar_runner import SimilarRunner
    from findpapers.runners.snowball_runner import _validate_snowball_scalar_params
    _validate_snowball_scalar_params(1, None, None, 1, "forward")
    SearchRunner(query="[x]", databases=["arxiv", "semantic_scholar"], **{k: OPTIONS[k] for k in
                 ("enrichment_databases", "max_cited_by", "num_workers")})
    SimilarRunner(paper(), databases=["semantic_scholar", "pubmed"], **{k: OPTIONS[k] for k in
                  ("enrichment_databases", "max_cited_by", "num_workers")})


# The mapping (real objects)

def test_every_field_maps():
    p = paper(title="  A   title ", doi="https://doi.org/10.7/ABC", abstract=" An  abstract. ",
              authors=[Author("Mary Jane Smith"), Author("Varetto")],
              source=Source("J. Chrom. A", issn="0021-9673"), publication_date=dt.date(2025, 3, 4),
              paper_type=PaperType.ARTICLE, language="EN", found_in={"semantic_scholar"})
    c = fpf.to_candidate(p)
    assert (c.title, c.doi, c.abstract, c.abstract_source) == ("A title", "10.7/abc", "An abstract.", "findpapers")
    assert (c.venue, c.issns, c.year, c.pub_date, c.language) == ("J. Chrom. A", ("0021-9673",), 2025,
                                                                  "2025-03-04", "en")
    assert (c.work_type, c.is_preprint) == ("article", False)
    assert c.authors == ({"family": "Smith", "given": "Mary Jane"}, {"family": "Varetto", "given": None})


def test_empty_abstract_and_no_source_or_date():
    c = fpf.to_candidate(paper(abstract="", source=None, publication_date=None, doi=None))
    assert (c.abstract, c.abstract_source, c.venue, c.issns, c.year, c.pub_date, c.doi) == (
        None, None, None, (), None, None, None)


def test_retracted_is_none():
    assert fpf.to_candidate(paper(is_retracted=True)) is None
    assert fpf.to_candidate(paper(is_retracted=False)) is not None


@pytest.mark.parametrize("value, stored, kept", [
    (PaperType.ARTICLE, "article", True), (PaperType.INBOOK, "book-chapter", True),
    (PaperType.INCOLLECTION, "book-chapter", True), (PaperType.UNPUBLISHED, "preprint", True),
    (PaperType.INPROCEEDINGS, "inproceedings", False), (PaperType.BOOK, "book", False),
    (PaperType.PHDTHESIS, "phdthesis", False), (PaperType.MASTERSTHESIS, "mastersthesis", False),
    (PaperType.TECHREPORT, "techreport", False), (PaperType.MISC, "misc", False), (None, None, True)])
def test_every_paper_type_maps(value, stored, kept):
    c = fpf.to_candidate(paper(paper_type=value, found_in={"semantic_scholar"}))
    assert c.work_type == stored and kept_type(c.work_type) is kept
    assert c.is_preprint is (value == PaperType.UNPUBLISHED)


def test_every_paper_type_is_covered():
    covered = {"article", "inbook", "incollection", "unpublished", "inproceedings", "book", "phdthesis",
               "mastersthesis", "techreport", "misc"}
    assert {t.value for t in PaperType} == covered


@pytest.mark.parametrize("found_in, doi, preprint", [
    ({"arxiv"}, None, True), ({"arxiv", "semantic_scholar"}, None, False), ({"semantic_scholar"}, None, False),
    ({"arxiv"}, "10.1016/j.x", False), (set(), "10.64898/2026.01.01.1", True),
        (set(), "10.1101/gr.278000.123", False), (set(), "10.26434/chemrxiv-1", True),
    (set(), "10.48550/arxiv.2601.1", True)])
def test_preprint_rules(found_in, doi, preprint):
    c = fpf.to_candidate(paper(doi=doi, paper_type=PaperType.ARTICLE, found_in=found_in))
    assert c.is_preprint is preprint and (c.work_type == "preprint") is preprint
    assert findpapers_type("article", found_in, c.doi) == (("preprint", True) if preprint else ("article", False))


def test_stats_lines():
    s = fpf.FindpapersStats("keyword", run=2, skipped=10, returned=40, retracted=1, seconds=[1.0, 3.0])
    assert s.lines() == ["keyword: queries run 2, 10 without a findpapers string; 40 papers returned, "
                         "1 retracted dropped; 2.0 s per call (max 3.0)"]
    assert fpf.FindpapersStats("s2_similar", run=1, skipped=2, returned=0).lines() == [
        "s2_similar: seeds run 1, 2 already asked or without a title; 0 papers returned"]
    assert fpf.FindpapersStats("s2_similar", missing=True).lines() == []


# Failures findpapers swallows itself: a source in `failed_databases` fails the feed

def test_a_failed_source_fails_similar_and_leaves_the_seed_to_ask_again(conn):
    eng = FakeEngine(papers=[paper(doi="10.7/partial")])
    inner = eng._answer
    eng._answer = lambda m, f, k: SimpleNamespace(papers=inner(m, f, k).papers, failed_databases=["semantic_scholar"])
    result, stats = FeedResult("s2_similar"), fpf.FindpapersStats("s2_similar")
    fpf.similar_feed(eng, conn, SEEDS, [], NOW, result, stats)
    assert result.error == "findpapers source failed: semantic_scholar"
    assert len(eng.calls) == 1 and [c.doi for c, _ in result.records] == ["10.7/partial"]
    assert last_ok(conn, "s2_similar") == {}


def test_a_failed_source_fails_keyword(conn):
    eng = FakeEngine(papers=[])
    inner = eng._answer
    eng._answer = lambda m, f, k: SimpleNamespace(papers=inner(m, f, k).papers, failed_databases=["arxiv"])
    result, stats = FeedResult("keyword"), fpf.FindpapersStats("keyword")
    queries = [Query("a", "close", "x", "[a]"), Query("b", "close", "y", "[b]")]
    fpf.keyword_feed(eng, queries, Window(dt.date(2026, 11, 15), dt.date(2026, 11, 29)), result, stats)
    assert result.error == "findpapers source failed: arxiv" and len(eng.calls) == 1


def test_an_odd_paper_from_findpapers_fails_the_feed_not_the_run(conn):
    bad = SimpleNamespace(title="T", is_retracted=False, doi=None, abstract=None, source=None,
                          publication_date="not a date", paper_type=None, found_in=set(), authors=[], language=None)
    eng = FakeEngine(papers=[bad])
    result, stats = FeedResult("keyword"), fpf.FindpapersStats("keyword")
    fpf.keyword_feed(eng, [Query("a", "close", "x", "[a]")], Window(dt.date(2026, 11, 15), dt.date(2026, 11, 29)),
                     result, stats)
    assert result.error is not None and result.error.startswith("AttributeError")


def test_arxiv_requests_carry_zotwise_user_agent():
    from findpapers.connectors.arxiv import ArxivConnector

    from zotwise.discovery.findpapers_feed import arxiv_user_agent
    original = ArxivConnector._prepare_headers
    try:
        assert arxiv_user_agent("zotwise/1.0 (mailto:me@example.org)")
        headers = ArxivConnector()._prepare_headers({"Accept": "x"})
        assert headers == {"Accept": "x", "User-Agent": "zotwise/1.0 (mailto:me@example.org)"}
    finally:
        ArxivConnector._prepare_headers = original  # type: ignore[method-assign]
