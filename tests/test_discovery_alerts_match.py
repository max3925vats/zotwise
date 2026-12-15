"""Matching alert listings: the title rule's basics, and the resolver run over the store (match_listings) on
recorded responses."""

import pytest

from zotwise.discovery.alerts.match import candidate_from_json, crossref_accepts, token_set_ratio
from zotwise.discovery.alerts.matching import match_listings
from zotwise.discovery.store import Candidate, open_store, store_path
from zotwise.net import reset_hosts

from alert_fakes import FakeCrossref, FakeOpenAlex, cr_item, oa_work


@pytest.fixture(autouse=True)
def _no_waiting():
    reset_hosts(clock=lambda: 0.0, sleep=lambda s: None)
    yield
    reset_hosts()


def test_token_set_ratio():
    assert token_set_ratio("Protein A capture of antibodies", "Antibodies: protein A capture of") == 1.0
    assert token_set_ratio("A", "") == 0.0
    r = token_set_ratio("Mixed-mode chromatography of antibodies", "Mixed mode chromatography of antibody")
    assert 0.8 < r < 1.0
    assert token_set_ratio("Learning contact maps", "Cooking with butter") < 0.5


def _cand(title, family="Holloway", year=2021, doi="10.1/x"):
    return Candidate(title=title, doi=doi, authors=({"family": family, "given": "B"},), year=year)


def test_crossref_accept_and_reject_rules():
    title = "A made-up isotherm for mixed-mode resins"
    assert crossref_accepts(title, "Holloway", None, _cand(title, year=None))[0]           # on surname
    assert crossref_accepts(title, "Nobody", 2021, _cand(title, year=2022))[0]             # on year within 1
    assert not crossref_accepts(title, "Nobody", 2019, _cand(title, year=2021))[0]         # both checks fail
    assert not crossref_accepts(title, "Holloway", 2021, _cand("Something else on resins"))[0]


def test_a_ratio_just_below_the_bar_is_rejected(monkeypatch):
    import zotwise.discovery.alerts.match as m
    monkeypatch.setattr(m, "token_set_ratio", lambda a, b: 0.91)
    assert not m.crossref_accepts("t", "Holloway", 2021, _cand("t"))[0]
    monkeypatch.setattr(m, "token_set_ratio", lambda a, b: 0.92)
    assert m.crossref_accepts("t", "Holloway", 2021, _cand("t"))[0]


def _store(tmp_path, listings, date="2026-11-20", uid="t-1"):
    conn = open_store(store_path(tmp_path))
    for i, (title, line, url) in enumerate(listings):
        conn.execute("INSERT INTO alert_listings (msg_uid, idx, alert_date, raw_title, raw_authors_venue, resolved_url) "
                     "VALUES (?, ?, ?, ?, ?, ?)", (f"{uid}-{i // 10}", i % 10, date, title, line, url))
    conn.commit()
    return conn


def _rows(conn):
    return {r["raw_title"]: r for r in conn.execute("SELECT * FROM alert_listings")}


def test_link_first_then_title_then_unmatched_with_notes(tmp_path):
    conn = _store(tmp_path, [
        ("Learning contact maps", "M Nass, K Okafor - Nature, 2026", "https://www.nature.com/articles/s41586-021-1"),
        ("A made-up isotherm", "B Holloway - Ind Eng Chem Res, 2026", "https://pubs.acs.org/doi/10.1021/unknown"),
        ("An unknown paper", "Z Nobody - 2020", "https://example.org/x"),
        ("A patent", "Z Nobody - 2020", "https://patents.google.com/patent/US1/en"),
    ])
    oa = FakeOpenAlex({"10.1038/s41586-021-1": oa_work("10.1038/s41586-021-1", title="Learning contact maps")})

    def search(q, p):
        if q.startswith("A made-up isotherm"):
            return [cr_item("10.9/wrong", title="Unrelated work"), cr_item("10.1021/real", title="A made-up isotherm")]
        return [cr_item("10.9/no", title="Something else entirely")]

    report = match_listings(conn, FakeCrossref(search=search), oa)
    assert (report.doi_in_url, report.crossref, report.unmatched, report.ignored, report.left) == (1, 1, 1, 1, 0)
    rows = _rows(conn)
    maps = rows["Learning contact maps"]
    assert maps["match"] == "doi_in_url" and maps["doi"] == "10.1038/s41586-021-1" and maps["match_note"] == "nature id"
    assert candidate_from_json(maps["record"]).title == "Learning contact maps"
    iso = rows["A made-up isotherm"]
    assert iso["match"] == "crossref" and iso["doi"] == "10.1021/real" and iso["match_note"] == "title rank 2"
    assert rows["An unknown paper"]["match"] == "unmatched" and rows["An unknown paper"]["doi"] is None
    assert rows["A patent"]["match"] == "ignored" and rows["A patent"]["match_note"] == "patent"
    assert report.ranks == {"1-3": 1}


def test_one_search_per_distinct_title_earlier_copied_and_an_own_link_never_takes_a_copy(tmp_path):
    same = ("A made-up isotherm", "B Holloway - Ind Eng Chem Res, 2026", "https://example.org/a")
    conn = _store(tmp_path, [same, same, same])
    cr = FakeCrossref({"10.1021/own": cr_item("10.1021/own", title="A made-up isotherm")},
                      search=lambda q, p: [cr_item("10.1021/real", title="A made-up isotherm")])
    report = match_listings(conn, cr, FakeOpenAlex())
    searches = [c for c in cr.calls if "query.bibliographic" in c[1]]
    assert report.crossref == 3 and report.copied == 2 and len(searches) == 1
    # A later alert with the same title: copied, no request. One with its own resolvable link: its own DOI.
    conn.execute("INSERT INTO alert_listings (msg_uid, idx, alert_date, raw_title, raw_authors_venue, resolved_url) "
                 "VALUES ('t-2-0', 0, '2026-11-27', ?, ?, ?)", same)
    conn.execute("INSERT INTO alert_listings (msg_uid, idx, alert_date, raw_title, raw_authors_venue, resolved_url) "
                 "VALUES ('t-2-0', 1, '2026-11-27', ?, ?, 'https://pubs.acs.org/doi/10.1021/own')", same[:2])
    conn.commit()
    report = match_listings(conn, cr, FakeOpenAlex())
    assert report.copied == 1 and len([c for c in cr.calls if "query.bibliographic" in c[1]]) == 1
    own = conn.execute("SELECT match, doi FROM alert_listings WHERE msg_uid = 't-2-0' AND idx = 1").fetchone()
    assert tuple(own) == ("doi_in_url", "10.1021/own")


def test_a_budget_stop_leaves_the_rest_null(tmp_path):
    conn = _store(tmp_path, [("Learning contact maps", "M Nass - Nature, 2021", "https://www.nature.com/articles/x1"),
                             ("An unknown paper", "Z Nobody - 2020", "https://example.org/x")])
    report = match_listings(conn, FakeCrossref(), FakeOpenAlex(budget=True))
    assert report.stopped and report.left == 2


def test_a_crossref_block_stops_cleanly(tmp_path):
    conn = _store(tmp_path, [("Paper one", "A One - 2020", None), ("Paper two", "B Two - 2020", None)])
    cr = FakeCrossref(blocked=True)
    report = match_listings(conn, cr, FakeOpenAlex())
    assert report.stopped and "blocked" in report.stopped and report.left == 2
    assert len(cr.calls) == 1


def test_limit(tmp_path):
    conn = _store(tmp_path, [(f"Paper {i}", "A One - 2020", None) for i in range(5)])
    report = match_listings(conn, FakeCrossref(), FakeOpenAlex(), limit=2)
    assert report.unmatched == 2 and report.left == 3


def test_a_dataset_from_the_link_falls_to_the_title_search(tmp_path):
    title = "Structure of a protein A ligand bound to an Fc fragment"
    conn = _store(tmp_path, [(title, "B Holloway - Science, 2026", "https://doi.org/10.2210/pdb6c0b/pdb")])
    cr = FakeCrossref({"10.2210/pdb6c0b/pdb": cr_item("10.2210/pdb6c0b/pdb", title=title, work_type="dataset")},
                      search=lambda q, p: [cr_item("10.2210/pdb6c0b/pdb", title=title, work_type="dataset"),
                                           cr_item("10.1126/science.aax3102", title=title)])
    match_listings(conn, cr, FakeOpenAlex())
    row = _rows(conn)[title]
    assert row["match"] == "crossref" and row["doi"] == "10.1126/science.aax3102"


def test_ignored_listings_never_become_candidates(tmp_path):
    from zotwise.discovery.feeds.scholar_alert import link_listings
    from zotwise.discovery.store import upsert
    from datetime import datetime, timezone
    conn = _store(tmp_path, [("A patent on protein A resins", "Z Nobody - 2020", "https://patents.google.com/patent/US1/en")])
    match_listings(conn, FakeCrossref(), FakeOpenAlex())
    # A candidate with the same title exists from another feed; the ignored listing still links to nothing.
    upsert(conn, Candidate(title="A patent on protein A resins", authors=({"family": "Nobody"},)), "journal", "x",
           "run-1", datetime(2026, 11, 20, tzinfo=timezone.utc))
    assert link_listings(conn) == 0
    assert conn.execute("SELECT cand_id FROM alert_listings").fetchone()[0] is None


def test_only_title_search_outcomes_are_copied_to_a_later_listing(tmp_path):
    from zotwise.discovery.alerts.matching import earlier_titles, row_title_id
    conn = _store(tmp_path, [("Refused once", "B Holloway - J, 2026", "https://example.org/a"),
                             ("Searched once", "B Holloway - J, 2026", "https://example.org/b"),
                             ("Doubted once", "B Holloway - J, 2026", "https://example.org/c"),
                             ("Errored once", "B Holloway - J, 2026", "https://example.org/d")])
    for title, note in (("Refused once", "lookup refused: HTTP 403"), ("Searched once", "no title match"),
                        ("Doubted once", "doubtful match: 10.9/x"), ("Errored once", "error: KeyError")):
        conn.execute("UPDATE alert_listings SET match = 'unmatched', match_note = ? WHERE raw_title = ?", (note, title))
    conn.commit()
    got = earlier_titles(conn)
    rows = _rows(conn)
    assert set(got) == {row_title_id(rows["Searched once"]), row_title_id(rows["Doubted once"])}


def test_the_left_count_is_over_the_listings_this_pass_takes(tmp_path):
    # A weekly pass for one account and a first date says how many of its own listings are left, not the backlog's.
    conn = _store(tmp_path, [(f"Paper {i}", "A One - 2020", None) for i in range(3)], uid="w")
    for i, (date, account) in enumerate((("2026-11-20", "w"), ("2026-11-20", "b"), ("2021-06-01", "w"))):
        conn.execute("UPDATE alert_listings SET alert_date = ?, msg_uid = ? WHERE raw_title = ?",
                     (date, f"{account}-{i}", f"Paper {i}"))
        conn.execute("INSERT INTO alert_messages (msg_uid, account) VALUES (?, ?)", (f"{account}-{i}", account))
    conn.commit()
    from datetime import date as day
    report = match_listings(conn, FakeCrossref(), FakeOpenAlex(), account="w", since=day(2026, 11, 1))
    assert report.listings == 1 and report.left == 0      # the other account's and the older one are not this pass's
