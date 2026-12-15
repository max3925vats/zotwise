"""`discovery backlog match` and `link`."""

import json
import urllib.request
from datetime import datetime, timezone

import pytest

from zotwise.config import Config
from zotwise.discovery.backlog.match import link_lines, link_step, match_step
from zotwise.discovery.store import not_weekly_sighted, open_store, store_path
from zotwise.net import crossref_client, openalex_client, reset_hosts

from discovery_fakes import KEY, MAILTO, FakeWeb, crossref_page, openalex_page

NOW = datetime(2026, 11, 25, 6, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _no_waiting():
    reset_hosts(clock=lambda: 0.0, sleep=lambda s: None)
    yield
    reset_hosts()


def _cfg(tmp_path):
    return Config(vault_root=tmp_path / "v", data_dir=tmp_path / "d", crossref_mailto=MAILTO, openalex_api_key=KEY)


def _record(doi, title):
    return json.dumps({"title": title, "doi": doi, "authors": [{"family": "Lee", "given": "A"}], "year": 2021})


def _store(cfg):
    """Two accounts; the same paper (by DOI) in both; one listing not matched yet; one unmatched title."""
    conn = open_store(store_path(cfg.data_dir))
    msgs = [("a-7-1", "a", "2021-08-10"), ("b-7-1", "b", "2021-07-02"), ("a-7-2", "a", "2021-06-01"),
            ("a-7-3", "a", "2021-05-01")]
    for uid, acct, when in msgs:
        conn.execute("INSERT INTO alert_messages (msg_uid, account, status, alert_date) VALUES (?, ?, 'parsed', ?)",
                     (uid, acct, when))
    listings = [("a-7-1", 0, "Shared paper", "crossref", "10.1/shared"),
                ("b-7-1", 0, "Shared paper", "crossref", "10.1/shared"),
                ("a-7-1", 1, "An unmatched title", "unmatched", None),
                ("a-7-2", 0, "Not matched yet", None, None),
                ("a-7-3", 0, "Seen weekly", "crossref", "10.1/weekly")]
    for msg, idx, title, match, doi in listings:
        conn.execute("INSERT INTO alert_listings (msg_uid, idx, alert_date, raw_title, raw_authors_venue, raw_snippet, "
                     "match, doi, record) VALUES (?,?,?,?,?,?,?,?,?)",
                     (msg, idx, "2021", title, "A Lee - J Chrom, 2021", "A snippet …", match, doi,
                      _record(doi, title) if doi else None))
    # The message of "Seen weekly" was sighted by a weekly run.
    conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES '
                 "('w1', 'run', 't', 't', 'ok', '{}')")
    conn.execute("INSERT INTO candidates (cand_id, doi, title, in_library) VALUES (900, '10.1/weekly', 'Seen weekly', 0)")
    conn.execute("INSERT INTO sightings (cand_id, feed, detail, run_id) VALUES (900, 'scholar_alert', 'a-7-3', 'w1')")
    conn.execute("UPDATE alert_listings SET cand_id = 900 WHERE msg_uid = 'a-7-3'")
    conn.commit()
    return conn


def test_link_sights_once_merges_across_accounts_and_is_idempotent(tmp_path):
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    first = link_step(conn, cfg, [], NOW)
    assert first.run_id == "backlog-20261125T060000Z"
    assert (first.listings, first.waiting, first.weekly, first.new) == (3, 1, 1, 2)
    assert first.by_match == {"crossref": 2, "unmatched": 1}
    shared = conn.execute("SELECT cand_id FROM candidates WHERE doi = '10.1/shared'").fetchall()
    assert len(shared) == 1
    details = sorted(r[0] for r in conn.execute("SELECT detail FROM sightings WHERE cand_id = ?", (shared[0][0],)))
    assert details == ["a-7-1", "b-7-1"]
    lone = conn.execute("SELECT * FROM candidates WHERE title = 'An unmatched title'").fetchone()
    assert lone["title_only"] == 1 and lone["abstract_source"] == "alert_snippet"
    assert not_weekly_sighted(conn) == {int(shared[0][0]), int(lone["cand_id"])}
    # The weekly candidate's message is not re-sighted under the backlog run.
    assert conn.execute("SELECT COUNT(*) FROM sightings WHERE cand_id = 900").fetchone()[0] == 1
    run = conn.execute("SELECT kind, outcome FROM runs WHERE run_id = ?", (first.run_id,)).fetchone()
    assert tuple(run) == ("backlog", "ok")
    sightings = conn.execute("SELECT COUNT(*) FROM sightings").fetchone()[0]
    again = link_step(conn, cfg, [], datetime(2026, 11, 26, tzinfo=timezone.utc))
    assert (again.listings, again.new) == (0, 0)
    assert conn.execute("SELECT COUNT(*) FROM sightings").fetchone()[0] == sightings
    assert any("still to match 1" in line for line in link_lines(again))


def test_a_listing_matched_later_is_linked_by_the_next_link(tmp_path):
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    link_step(conn, cfg, [], NOW)
    conn.execute("UPDATE alert_listings SET match = 'crossref', doi = '10.1/late', record = ? WHERE msg_uid = 'a-7-2'",
                 (_record("10.1/late", "Not matched yet"),))
    conn.commit()
    later = link_step(conn, cfg, [], datetime(2026, 11, 26, tzinfo=timezone.utc))
    assert (later.listings, later.new, later.waiting) == (1, 1, 0)


def test_match_is_resumable_under_a_limit_and_skips_enrichment_without_a_bar(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    for i in range(3):
        conn.execute("INSERT INTO alert_messages (msg_uid, account, status, alert_date) VALUES (?, 'a', 'parsed', ?)",
                     (f"a-7-{i}", f"2021-0{i + 1}-01"))
        conn.execute("INSERT INTO alert_listings (msg_uid, idx, alert_date, raw_title, raw_authors_venue, resolved_url) "
                     "VALUES (?, 0, '2021', ?, 'A Lee - J, 2021', 'https://example.org/x')", (f"a-7-{i}", f"Title {i}"))
    conn.commit()
    web = FakeWeb({"api.crossref.org": lambda path, params: crossref_page([], None),
                   "api.openalex.org": lambda path, params: openalex_page([])})
    monkeypatch.setattr(urllib.request, "urlopen", web)
    step = match_step(conn, cfg, [], crossref_client(MAILTO), openalex_client(KEY), 1, NOW)
    assert step.match.unmatched == 1 and step.match.left == 2
    assert "no bar computed yet" in step.enrich_note
    step = match_step(conn, cfg, [], crossref_client(MAILTO), openalex_client(KEY), None, NOW)
    assert step.match.unmatched == 2 and step.match.left == 0
    assert conn.execute("SELECT COUNT(*) FROM alert_listings WHERE match IS NULL").fetchone()[0] == 0
