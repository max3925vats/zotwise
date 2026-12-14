"""Bounded feed windows: the backfill asks for both ends of a month by publication
date; the weekly path (bounded off) sends exactly what it always has."""

from datetime import date

from zotwise.discovery.feeds import (FeedResult, Window, author_feed, europepmc_feed, journal_feed, preprint_feed,
                                      topic_feed)
from zotwise.discovery.lists import Author, Query

from discovery_fakes import FakeWeb, crossref_page, europepmc_page, openalex_page
from test_discovery_feeds import JCA, WINDOW, _clients, _no_waiting  # noqa: F401  (autouse fixture)

MONTH = Window(date(2024, 3, 1), date(2024, 3, 31))
TYPES = "type:article|book-chapter|letter|preprint|review"


def _web() -> FakeWeb:
    return FakeWeb({"api.crossref.org": lambda p, q: crossref_page([], None),
                    "api.openalex.org": lambda p, q: openalex_page([]),
                    "www.ebi.ac.uk": lambda p, q: europepmc_page([], "*", "*")})


def _all_feeds(monkeypatch, window: Window, **kw) -> FakeWeb:
    web = _web()
    clients = _clients(monkeypatch, web)
    bounded = kw.get("bounded", False)
    types_cut = kw.get("types_cut", False)
    journal_feed(window, clients, [JCA], FeedResult("journal"), types_cut, bounded)
    topic_feed(window, clients, ["T1"], FeedResult("topic"), types_cut, kw.get("primary", False), bounded)
    author_feed(window, clients, [Author("A", ("A7",), "Sam")], FeedResult("author"), types_cut, bounded)
    preprint_feed(window, clients, FeedResult("preprint"), bounded)
    europepmc_feed(window, clients, [Query("q", "close", "chromatography")], FeedResult("europepmc"))
    return web


def test_weekly_params_pinned_for_every_feed(monkeypatch):
    web = _all_feeds(monkeypatch, WINDOW)
    cr = [p["filter"] for p in web.params_of("api.crossref.org")]
    assert cr == ["issn:0021-9673,issn:1873-3778,from-created-date:2026-11-07",
                  "prefix:10.26434,type:posted-content,from-posted-date:2026-11-07",
                  "prefix:10.1101,type:posted-content,from-posted-date:2026-11-07",
                  "prefix:10.64898,type:posted-content,from-posted-date:2026-11-07"]
    oa = [p["filter"] for p in web.params_of("api.openalex.org")]
    assert oa == ["topics.id:T1,from_publication_date:2026-11-07",
                  "authorships.author.id:A7,from_publication_date:2026-11-07"]
    assert web.params_of("www.ebi.ac.uk")[0]["query"] == \
        "(chromatography) AND FIRST_PDATE:[2026-11-07 TO 2026-11-21]"


def test_bounded_params_for_every_feed(monkeypatch):
    web = _all_feeds(monkeypatch, MONTH, bounded=True)
    cr = [p["filter"] for p in web.params_of("api.crossref.org")]
    assert cr == ["issn:0021-9673,issn:1873-3778,from-pub-date:2024-03-01,until-pub-date:2024-03-31",
                  "prefix:10.26434,type:posted-content,from-posted-date:2024-03-01,until-posted-date:2024-03-31",
                  "prefix:10.1101,type:posted-content,from-posted-date:2024-03-01,until-posted-date:2024-03-31",
                  "prefix:10.64898,type:posted-content,from-posted-date:2024-03-01,until-posted-date:2024-03-31"]
    assert all("created" not in f for f in cr)
    oa = [p["filter"] for p in web.params_of("api.openalex.org")]
    assert oa == ["topics.id:T1,from_publication_date:2024-03-01,to_publication_date:2024-03-31",
                  "authorships.author.id:A7,from_publication_date:2024-03-01,to_publication_date:2024-03-31"]
    assert web.params_of("www.ebi.ac.uk")[0]["query"] == \
        "(chromatography) AND FIRST_PDATE:[2024-03-01 TO 2024-03-31]"


def test_cuts_compose_in_both_modes(monkeypatch):
    weekly = _all_feeds(monkeypatch, WINDOW, types_cut=True, primary=True)
    assert weekly.params_of("api.crossref.org")[0]["filter"] == \
        "issn:0021-9673,issn:1873-3778,from-created-date:2026-11-07,type:journal-article"
    assert weekly.params_of("api.openalex.org")[0]["filter"] == \
        f"primary_topic.id:T1,from_publication_date:2026-11-07,{TYPES}"
    bounded = _all_feeds(monkeypatch, MONTH, types_cut=True, primary=True, bounded=True)
    assert bounded.params_of("api.crossref.org")[0]["filter"] == \
        "issn:0021-9673,issn:1873-3778,from-pub-date:2024-03-01,until-pub-date:2024-03-31,type:journal-article"
    oa = [p["filter"] for p in bounded.params_of("api.openalex.org")]
    assert oa[0] == f"primary_topic.id:T1,from_publication_date:2024-03-01,to_publication_date:2024-03-31,{TYPES}"
    assert oa[1] == f"authorships.author.id:A7,from_publication_date:2024-03-01,to_publication_date:2024-03-31,{TYPES}"
