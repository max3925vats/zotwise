"""The five feeds against a fake web, through the real clients."""

import urllib.request
from datetime import date

import pytest

from zotwise.discovery.feeds import (Clients, FeedResult, Window, author_feed, europepmc_feed, journal_feed,
                                      preprint_feed, topic_feed)
from zotwise.discovery.lists import Author, Journal, Query
from zotwise.discovery.records import from_crossref, from_openalex, markup_to_text
from zotwise.net import crossref_client, europepmc_client, openalex_client, reset_hosts

from discovery_fakes import (KEY, MAILTO, FakeWeb, crossref_item, crossref_page, europepmc_page, europepmc_result,
                             openalex_page, openalex_work)

WINDOW = Window(date(2026, 11, 7), date(2026, 11, 21))
JCA = Journal("Journal of Chromatography A", ("0021-9673", "1873-3778"), "close")


@pytest.fixture(autouse=True)
def _no_waiting():
    reset_hosts(clock=lambda: 0.0, sleep=lambda s: None)
    yield
    reset_hosts()


def _clients(monkeypatch, web: FakeWeb) -> Clients:
    monkeypatch.setattr(urllib.request, "urlopen", web)
    return Clients(crossref_client(MAILTO), openalex_client(KEY), europepmc_client())


# Journal

def test_journal_pages_by_cursor_one_request_with_every_issn(monkeypatch):
    full = [crossref_item(f"10.1016/j.chroma.{i}") for i in range(1000)]

    def crossref(path, params):
        return crossref_page(full, "C2") if params["cursor"] == "*" else crossref_page(
            [crossref_item("10.1016/J.CHROMA.LAST", abstract="<jats:p>Last.</jats:p>"),
             crossref_item("10.1016/j.chroma.5")], None)   # a repeat across pages is one record

    web = FakeWeb({"api.crossref.org": crossref})
    result = FeedResult("journal")
    journal_feed(WINDOW, _clients(monkeypatch, web), [JCA], result)
    assert result.requests == 2 and result.error is None
    assert len(result.records) == 1001
    assert result.records[1000][0].doi == "10.1016/j.chroma.last"
    assert result.records[1000][0].abstract == "Last." and result.records[1000][0].abstract_source == "crossref"
    assert {d for _, d in result.records} == {"0021-9673"}   # the journal's first ISSN
    params = web.params_of("api.crossref.org")
    assert [p["cursor"] for p in params] == ["*", "C2"]
    assert params[0]["filter"] == "issn:0021-9673,issn:1873-3778,from-created-date:2026-11-07"
    assert "from-index-date" not in params[0]["filter"]
    assert params[0]["rows"] == "1000" and params[0]["mailto"] == MAILTO
    assert params[0]["select"] == "DOI,title,abstract,container-title,ISSN,issued,posted,author,type,updated-by"


def test_journal_with_three_issns_makes_one_request(monkeypatch):
    web = FakeWeb({"api.crossref.org": lambda path, params: crossref_page([crossref_item("10.1/a")], None)})
    result = FeedResult("journal")
    three = Journal("Three", ("1111-1111", "2222-2222", "3333-3333"), "close")
    journal_feed(WINDOW, _clients(monkeypatch, web), [three], result)
    assert result.requests == 1 and len(web.requests) == 1
    assert web.params_of("api.crossref.org")[0]["filter"] == (
        "issn:1111-1111,issn:2222-2222,issn:3333-3333,from-created-date:2026-11-07")
    assert result.records[0][1] == "1111-1111"


def test_journal_waits_out_a_429_and_halves_the_rate(monkeypatch):
    answers = [(429, {"Retry-After": "0"}), crossref_page([crossref_item("10.1/a")])]
    web = FakeWeb({"api.crossref.org": lambda path, params: answers.pop(0)})
    clients = _clients(monkeypatch, web)
    result = FeedResult("journal")
    journal_feed(WINDOW, clients, [Journal("J", ("0021-9673",), "close")], result)
    assert [c.doi for c, _ in result.records] == ["10.1/a"]
    assert len(web.requests) == 2 and result.requests == 1     # the retry is the same request
    assert clients.crossref.host.limiters["list"].rate == 0.25  # 0.5 req/s halved


def test_journal_with_an_empty_window(monkeypatch):
    web = FakeWeb({"api.crossref.org": lambda path, params: crossref_page([], None)})
    result = FeedResult("journal")
    journal_feed(WINDOW, _clients(monkeypatch, web), [JCA], result)
    assert result.records == [] and result.requests == 1


# Topic and author

def test_topic_batches_ten_ids_per_request(monkeypatch):
    topics = [f"T{i}" for i in range(1, 24)]

    def openalex(path, params):
        ids = params["filter"].split(",")[0].removeprefix("topics.id:").split("|")
        return openalex_page([openalex_work(f"W{ids[-1]}", f"10.2/{ids[-1]}", topics=("T999", ids[-1]))])

    web = FakeWeb({"api.openalex.org": openalex})
    result = FeedResult("topic")
    topic_feed(WINDOW, _clients(monkeypatch, web), topics, result)
    sent = [p["filter"].split(",")[0].removeprefix("topics.id:").split("|") for p in web.params_of("api.openalex.org")]
    assert [len(s) for s in sent] == [10, 10, 3]
    assert web.params_of("api.openalex.org")[0]["filter"].endswith(",from_publication_date:2026-11-07")
    assert [d for _, d in result.records] == ["T10", "T20", "T23"]     # the batch's topic, not T999


def test_openalex_pages_by_cursor_and_keeps_the_key_out_of_the_url(monkeypatch):
    def openalex(path, params):
        if params["cursor"] == "*":
            return openalex_page([openalex_work("W1", "10.2/a", author_id="A7", author="Gianna Varetto",
                                                inverted={"Mixed": [0], "mode": [1]})], "NEXT")
        return openalex_page([], None)

    web = FakeWeb({"api.openalex.org": openalex})
    result = FeedResult("author")
    author_feed(WINDOW, _clients(monkeypatch, web), [Author("Gianna Varetto", ("A7",), "Sam")], result)
    assert result.requests == 2
    cand, detail = result.records[0]
    assert detail == "Gianna Varetto" and cand.abstract == "Mixed mode" and cand.abstract_source == "openalex"
    assert cand.authors[0] == {"family": "Varetto", "given": "Gianna"} and cand.openalex_id == "W1"
    for url, headers in web.requests:
        assert KEY not in url and MAILTO not in url
        assert headers["Authorization"] == f"Bearer {KEY}"


def test_author_batches_fifty_ids_and_queries_every_profile(monkeypatch):
    authors = [Author(f"Author {i}", (f"A{i}", f"A{i + 1000}"), "Sam") for i in range(30)]
    web = FakeWeb({"api.openalex.org": lambda path, params: openalex_page([])})
    result = FeedResult("author")
    author_feed(WINDOW, _clients(monkeypatch, web), authors, result)
    sent = [p["filter"].split(",")[0].removeprefix("authorships.author.id:").split("|")
            for p in web.params_of("api.openalex.org")]
    assert [len(s) for s in sent] == [50, 10]
    assert sorted(i for s in sent for i in s) == sorted(i for a in authors for i in a.openalex_ids)


def test_a_topic_sighting_never_names_a_topic_the_work_lacks(monkeypatch):
    # OpenAlex lists only a work's top topics, so a work can come back on a batch topic it does not list.
    web = FakeWeb({"api.openalex.org": lambda path, params: openalex_page(
        [openalex_work("W1", "10.2/a", topics=("T999",))])})
    result = FeedResult("topic")
    topic_feed(WINDOW, _clients(monkeypatch, web), ["T1", "T2"], result)
    assert [d for _, d in result.records] == [""]


def test_an_author_sighting_names_a_followed_author_not_a_raw_id(monkeypatch):
    # The work's authorships can miss the followed profile (a merged or changed ID); the detail stays a name.
    web = FakeWeb({"api.openalex.org": lambda path, params: openalex_page(
        [openalex_work("W1", "10.2/a", author_id="A999", author="Somebody Else")])})
    result = FeedResult("author")
    author_feed(WINDOW, _clients(monkeypatch, web), [Author("Gianna Varetto", ("A7",), "Sam")], result)
    assert [d for _, d in result.records] == ["Gianna Varetto"]


# Europe PMC and preprints

def test_europepmc_pages_by_cursor_mark_and_limits_the_window(monkeypatch):
    def epmc(path, params):
        if params["cursorMark"] == "*":
            return europepmc_page([europepmc_result("10.3/A", abstract="<h4>Background</h4>Bind &amp; elute.")],
                                  "*", "AoE1")
        return europepmc_page([europepmc_result(None, title="A preprint.", source="PPR")], "AoE1", "AoE1")

    web = FakeWeb({"www.ebi.ac.uk": epmc})
    result = FeedResult("europepmc")
    europepmc_feed(WINDOW, _clients(monkeypatch, web), [Query("mmc", "close", '"mixed-mode"')], result)
    params = web.params_of("www.ebi.ac.uk")
    assert params[0]["query"] == '("mixed-mode") AND FIRST_PDATE:[2026-11-07 TO 2026-11-21]'
    assert (params[0]["format"], params[0]["resultType"], params[0]["pageSize"]) == ("json", "core", "1000")
    assert [p["cursorMark"] for p in params] == ["*", "AoE1"]
    first, second = (c for c, _ in result.records)
    assert first.doi == "10.3/a" and first.abstract == "Background Bind & elute."
    assert first.abstract_source == "europepmc" and first.issns == ("0021-9673", "1873-3778")
    assert second.title == "A preprint" and second.is_preprint and second.abstract is None
    assert "mailto" not in params[0]


def test_preprint_queries_every_prefix(monkeypatch):
    def crossref(path, params):
        prefix = params["filter"].split(",")[0]
        return crossref_page([crossref_item(f"{prefix.removeprefix('prefix:')}/x1", type="posted-content",
                                            posted={"date-parts": [[2026, 11, 15]]})])

    web = FakeWeb({"api.crossref.org": crossref})
    result = FeedResult("preprint")
    preprint_feed(WINDOW, _clients(monkeypatch, web), result)
    filters = [p["filter"] for p in web.params_of("api.crossref.org")]
    assert filters == ["prefix:10.26434,type:posted-content,from-posted-date:2026-11-07",
                       "prefix:10.1101,type:posted-content,from-posted-date:2026-11-07",
                       "prefix:10.64898,type:posted-content,from-posted-date:2026-11-07"]
    # bioRxiv and medRxiv moved to the 10.64898 prefix for DOIs from 2025-11-30, so both bioRxiv prefixes are asked
    assert [(c.doi, c.is_preprint, c.pub_date, d) for c, d in result.records] == [
        ("10.26434/x1", True, "2026-11-15", "10.26434"), ("10.1101/x1", True, "2026-11-15", "10.1101"),
        ("10.64898/x1", True, "2026-11-15", "10.64898")]


# Abstract text

def test_jats_is_stripped_to_text():
    jats = ('<jats:title>Abstract</jats:title><jats:p>Proteins bind <jats:italic>strongly</jats:italic>'
            '</jats:p><jats:sec><jats:title>Results</jats:title><jats:p>K&lt;sub&gt;D&lt;/sub&gt; fell.</jats:p></jats:sec>')
    assert markup_to_text(jats) == "Proteins bind strongly Results K<sub>D</sub> fell."
    assert markup_to_text("  ") is None and markup_to_text(None) is None
    cand = from_crossref(crossref_item("10.1/x", abstract=jats))
    assert cand.abstract.startswith("Proteins bind strongly") and cand.abstract_source == "crossref"
    assert from_crossref(crossref_item("10.1/y")).abstract_source is None
    assert from_crossref({"DOI": "10.1/z", "title": []}) is None


def test_inverted_index_rebuilds_into_the_candidate():
    work = openalex_work("W9", "10.9/x", inverted={"elute": [2], "Bind": [0], "and": [1]})
    assert from_openalex(work).abstract == "Bind and elute"
    assert from_openalex(openalex_work("W8", None)).abstract is None
