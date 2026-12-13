"""The citation feed, against a fake OpenAlex client."""

from datetime import date, datetime, timedelta, timezone

import pytest

from zotwise.discovery.feeds.citation import CitationStats, citation_feed
from zotwise.discovery.feeds.common import Clients, FeedResult
from zotwise.discovery.records import OPENALEX_SELECT
from zotwise.discovery.recent_seeds import last_ok
from zotwise.discovery.store import mark_in_library, open_store, store_path, upsert
from zotwise.net.http import BudgetExhausted

NOW = datetime(2026, 11, 29, 6, tzinfo=timezone.utc)


def item(i, days_ago=5, doi=None):
    return {"key": f"K{i}", "title": f"Library paper {i}", "doi": doi or f"10.5/lib{i}",
            "date_added": (NOW - timedelta(days=days_ago)).isoformat(), "creators": [],
            "item_type": "journalArticle"}


def work(wid, cites, doi=None, wtype="article", title=None):
    return {"id": f"https://openalex.org/{wid}", "doi": f"https://doi.org/{doi or '10.9/' + wid.lower()}",
            "title": title or f"Citing work {wid}", "type": wtype, "publication_year": 2026,
            "publication_date": "2026-11-01", "authorships": [], "primary_location": {},
            "referenced_works": [f"https://openalex.org/{c}" for c in cites]}


class FakeOA:
    """`ids`: library DOI -> OpenAlex ID for the lookup; `citing`: works the cites: filter may return (each
    returned when it cites one of the filter's IDs). `budget_on` raises BudgetExhausted on cites: requests.
    `stray`: works returned on every cites: request whatever their referenced_works say (OpenAlex merged or
    renumbered a seed, or cut a reference list short)."""

    def __init__(self, ids, citing=(), budget_on=False, page=100, stray=()):
        self.ids, self.citing, self.budget_on, self.page = ids, list(citing), budget_on, page
        self.stray = list(stray)
        self.calls = []

    def get(self, url, params):
        self.calls.append((url, dict(params)))
        filt = params.get("filter", "")
        if filt.startswith("doi:"):
            dois = filt[4:].split("|")
            return {"results": [{"id": f"https://openalex.org/{self.ids[d]}", "doi": f"https://doi.org/{d}"}
                                for d in dois if d in self.ids]}
        if filt.startswith("cites:"):
            if self.budget_on:
                raise BudgetExhausted("OpenAlex budget below the floor", None)
            asked = set(filt.split(",")[0][len("cites:"):].split("|"))
            hits = [w for w in self.citing if asked & {r.rsplit("/", 1)[-1] for r in w["referenced_works"]}]
            hits += self.stray
            start = 0 if params["cursor"] == "*" else int(params["cursor"])
            chunk = hits[start:start + self.page]
            more = start + self.page < len(hits)
            return {"results": chunk, "meta": {"next_cursor": str(start + self.page) if more else None}}
        raise AssertionError(f"unexpected {url} {params}")

    def cites_calls(self):
        return [p for _, p in self.calls if p.get("filter", "").startswith("cites:")]


@pytest.fixture
def conn(tmp_path):
    c = open_store(store_path(tmp_path))
    yield c
    c.close()


def run(conn, fake, items, now=NOW, types_cut=False, start=None):
    """`start`: the run's window start; 14 days before `now` when not given."""
    result, stats = FeedResult("citation", drop_types=types_cut), CitationStats()
    start = start or (now - timedelta(days=14)).date()
    citation_feed(Clients(None, fake, None), conn, items, now, 7, result, stats, types_cut, start)
    return result, stats


def test_request_params_exactly(conn):
    fake = FakeOA({"10.5/lib1": "W1", "10.5/lib2": "W2"}, [work("W90", ["W1"])])
    result, stats = run(conn, fake, [item(1), item(2, days_ago=3)])
    [params] = fake.cites_calls()
    assert params == {"filter": "cites:W2|W1,from_publication_date:2026-11-15", "select": OPENALEX_SELECT,
                      "per-page": "100", "cursor": "*"}
    assert "referenced_works" in OPENALEX_SELECT
    assert [(c.doi, d) for c, d in result.records] == [("10.9/w90", "10.5/lib1")]
    # One library lookup (the seeds' IDs were due), then one cites request.
    assert result.requests == 2 and stats.looked_up == 2


def test_types_cut_adds_the_type_filter_and_drops_once(conn):
    fake = FakeOA({"10.5/lib1": "W1", "10.5/lib2": "W2"}, [work("W90", ["W1", "W2"], wtype="dataset")])
    result, _ = run(conn, fake, [item(1), item(2)], types_cut=True)
    assert fake.cites_calls()[0]["filter"].endswith(",type:article|book-chapter|letter|preprint|review")
    assert result.records == [] and result.dropped_type == 1


def test_chunks_of_50_ids(conn):
    items = [item(i, doi=f"10.5/lib{i}") for i in range(120)]
    fake = FakeOA({f"10.5/lib{i}": f"W{i}" for i in range(120)})
    run(conn, fake, items)
    sizes = [len(p["filter"].split(",")[0][len("cites:"):].split("|")) for p in fake.cites_calls()]
    assert sizes == [50, 50, 20]


def test_paging_follows_the_cursor(conn):
    citing = [work(f"W{900 + i}", ["W1"]) for i in range(5)]
    fake = FakeOA({"10.5/lib1": "W1"}, citing, page=2)
    result, stats = run(conn, fake, [item(1)])
    assert [p["cursor"] for p in fake.cites_calls()] == ["*", "2", "4"]
    assert len(result.records) == 5 and stats.returned == 5


def test_first_run_then_since_last_ok_less_the_overlap(conn):
    fake = FakeOA({"10.5/lib1": "W1", "10.5/lib2": "W2"})
    run(conn, fake, [item(1)])
    assert set(last_ok(conn, "citation")) == {"10.5/lib1"}
    later = NOW + timedelta(days=7)
    fake2 = FakeOA({"10.5/lib1": "W1", "10.5/lib2": "W2"})
    _, stats = run(conn, fake2, [item(1), item(2)], now=later, start=date(2026, 11, 25))
    filters = sorted(p["filter"] for p in fake2.cites_calls())
    # lib1: last ok 2026-11-29 less 7 days; lib2: its first run, from the window start (no look-back).
    assert filters == ["cites:W1,from_publication_date:2026-11-22", "cites:W2,from_publication_date:2026-11-25"]
    assert stats.first_run == 1


def test_per_seed_sightings_from_referenced_works(conn):
    fake = FakeOA({"10.5/lib1": "W1", "10.5/lib2": "W2"},
                  [work("W90", ["W1", "W2", "W77"]), work("W91", ["W2"])])
    result, stats = run(conn, fake, [item(1), item(2)])
    assert sorted((c.doi, d) for c, d in result.records) == [
        ("10.9/w90", "10.5/lib1"), ("10.9/w90", "10.5/lib2"), ("10.9/w91", "10.5/lib2")]
    assert stats.sightings == {"10.5/lib1": 1, "10.5/lib2": 2}
    found = dict(conn.execute("SELECT doi, found FROM findpapers_seeds WHERE feed = 'citation'").fetchall())
    assert found == {"10.5/lib1": 1, "10.5/lib2": 2}
    # Both sightings land in the store as two rows of one candidate.
    for cand, detail in result.records:
        upsert(conn, cand, "citation", detail, "r1", NOW, weekly=True)
    rows = conn.execute("SELECT c.doi, g.detail FROM sightings g JOIN candidates c USING (cand_id) "
                        "WHERE g.feed = 'citation' ORDER BY 1, 2").fetchall()
    assert [tuple(r) for r in rows] == [("10.9/w90", "10.5/lib1"), ("10.9/w90", "10.5/lib2"),
                                        ("10.9/w91", "10.5/lib2")]


def test_a_seed_without_an_openalex_id_is_skipped_and_counted(conn):
    fake = FakeOA({"10.5/lib1": "W1"})
    _, stats = run(conn, fake, [item(1), item(2)])
    assert stats.no_id == 1 and fake.cites_calls()[0]["filter"].startswith("cites:W1,")
    assert set(last_ok(conn, "citation")) == {"10.5/lib1"}
    # Its none is stored, so it is not asked again within RETRY_NONE_SEED_DAYS.
    fake2 = FakeOA({"10.5/lib1": "W1"})
    run(conn, fake2, [item(1), item(2)], now=NOW + timedelta(days=6))
    assert not [p for _, p in fake2.calls if p.get("filter", "").startswith("doi:")]


def test_old_additions_and_items_without_a_doi_are_not_seeds(conn):
    fake = FakeOA({"10.5/lib1": "W1", "10.5/lib2": "W2"})
    no_doi = {**item(3), "doi": None}
    _, stats = run(conn, fake, [item(1), item(2, days_ago=91), no_doi])
    assert stats.seeds == 1 and fake.cites_calls()[0]["filter"].startswith("cites:W1,")


def test_no_seed_at_all_sends_nothing(conn):
    fake = FakeOA({})
    result, stats = run(conn, fake, [item(1, days_ago=200)])
    assert fake.calls == [] and result.records == []
    assert stats.lines() == ["citation: skipped, no journal article with a DOI added in the last 90 days"]


def test_budget_stops_the_feed_and_keeps_no_seed_row(conn):
    fake = FakeOA({"10.5/lib1": "W1"}, budget_on=True)
    with pytest.raises(BudgetExhausted):
        run(conn, fake, [item(1)])
    assert last_ok(conn, "citation") == {}


def test_papers_already_in_the_library_are_marked_not_new(conn):
    library = [item(1), {**item(2, days_ago=400), "doi": "10.9/w90", "title": "Citing work W90"}]
    fake = FakeOA({"10.5/lib1": "W1"}, [work("W90", ["W1"]), work("W91", ["W1"])])
    result, _ = run(conn, fake, library)
    for cand, detail in result.records:
        upsert(conn, cand, "citation", detail, "r1", NOW, weekly=True)
    mark_in_library(conn, library)
    flags = dict(conn.execute("SELECT doi, in_library FROM candidates").fetchall())
    assert flags == {"10.9/w90": 1, "10.9/w91": 0}


def _doi_lookups(fake):
    return [p["filter"][4:].split("|") for _, p in fake.calls if p.get("filter", "").startswith("doi:")]


@pytest.mark.parametrize("age, asked", [(6, False), (8, True)])
def test_a_seed_none_is_asked_again_after_seven_days(conn, age, asked):
    run(conn, FakeOA({}), [item(1)])                       # stores lib1's none at NOW
    later = NOW + timedelta(days=age)
    fake = FakeOA({"10.5/lib1": "W1"})
    _, stats = run(conn, fake, [item(1, days_ago=5 + age)], now=later)
    assert _doi_lookups(fake) == ([["10.5/lib1"]] if asked else [])
    assert stats.no_id == (0 if asked else 1)


def test_a_non_seed_library_paper_keeps_the_long_retry(conn):
    from zotwise.discovery.library_oa import ids_due, lookup
    from zotwise.discovery.store import RETRY_NONE_DAYS, RETRY_NONE_SEED_DAYS
    assert (RETRY_NONE_SEED_DAYS, RETRY_NONE_DAYS) == (7, 180)
    lookup(FakeOA({}), conn, ["10.5/lib1"], NOW, "library")  # a none for lib1 at NOW
    old = item(1, days_ago=400)                              # in the library, not a seed
    later = NOW + timedelta(days=8)
    assert ids_due(conn, [old], later) == []
    fake = FakeOA({"10.5/lib1": "W1"})
    _, stats = run(conn, fake, [old], now=later)
    assert stats.seeds == 0 and fake.calls == []


def test_seed_lookups_stay_one_batch_per_50(conn):
    items = [item(i, doi=f"10.5/lib{i}") for i in range(120)]
    run(conn, FakeOA({}), items)                             # every seed gets a none
    fake = FakeOA({f"10.5/lib{i}": f"W{i}" for i in range(120)})
    run(conn, fake, items, now=NOW + timedelta(days=8))
    assert [len(b) for b in _doi_lookups(fake)] == [50, 50, 20]


def test_a_work_citing_no_seed_is_unattributed_and_counted(conn):
    stray = work("W95", ["W77"])
    fake = FakeOA({"10.5/lib1": "W1", "10.5/lib2": "W2"}, [work("W90", ["W1", "W2"])], stray=[stray])
    result, stats = run(conn, fake, [item(1), item(2)])
    assert sorted((c.doi, d) for c, d in result.records) == [
        ("10.9/w90", "10.5/lib1"), ("10.9/w90", "10.5/lib2"), ("10.9/w95", "unattributed")]
    assert stats.unattributed == 1 and stats.sightings == {"10.5/lib1": 1, "10.5/lib2": 1}
    found = dict(conn.execute("SELECT doi, found FROM findpapers_seeds WHERE feed = 'citation'").fetchall())
    assert found == {"10.5/lib1": 1, "10.5/lib2": 1}
    assert stats.lines()[0].endswith("2 citing works, 1 unattributed")
    for cand, detail in result.records:
        upsert(conn, cand, "citation", detail, "r1", NOW, weekly=True)
    rows = conn.execute("SELECT g.detail FROM sightings g JOIN candidates c USING (cand_id) "
                        "WHERE c.doi = '10.9/w95'").fetchall()
    assert [r[0] for r in rows] == ["unattributed"]


def test_an_unattributed_work_in_two_requests_is_stored_once(conn):
    # lib1 is past its first run, lib2 is not: two since groups, so two cites: requests, both returning W95.
    fake = FakeOA({"10.5/lib1": "W1", "10.5/lib2": "W2"})
    run(conn, fake, [item(1)])
    fake2 = FakeOA({"10.5/lib1": "W1", "10.5/lib2": "W2"}, stray=[work("W95", [])])
    result, stats = run(conn, fake2, [item(1), item(2)], now=NOW + timedelta(days=7), start=date(2026, 11, 25))
    assert len(fake2.cites_calls()) == 2
    assert [(c.doi, d) for c, d in result.records] == [("10.9/w95", "unattributed")]
    assert stats.returned == 2 and stats.unattributed == 1


def test_a_new_seed_starts_at_the_window_start_and_a_known_one_keeps_the_overlap(conn):
    fake = FakeOA({"10.5/lib1": "W1"})
    run(conn, fake, [item(1)], start=date(2026, 11, 20))
    assert fake.cites_calls()[0]["filter"] == "cites:W1,from_publication_date:2026-11-20"
    later = NOW + timedelta(days=7)
    fake2 = FakeOA({"10.5/lib1": "W1"})
    run(conn, fake2, [item(1)], now=later, start=date(2026, 12, 1))
    # The last ok run (2026-11-29) less the 7-day overlap, even though the window starts later.
    assert fake2.cites_calls()[0]["filter"] == "cites:W1,from_publication_date:2026-11-22"
