"""The rematch: a pass into the cache only, resumable; `--apply` from the cache; the report and the review sheet.
Recorded responses, no network."""

import zipfile
from datetime import datetime, timezone

import pytest

from zotwise.discovery.alerts.match import TitleRule, candidate_json
from zotwise.discovery.alerts.rematch import DONE, LIMIT, apply, counts, progress_line, run_pass
from zotwise.discovery.alerts.review import SHEET_FILE, report_text, sheet_rows, write_sheet
from zotwise.discovery.store import Candidate, open_store, store_path, upsert

from alert_fakes import FakeCrossref, FakeOpenAlex, oa_work

NOW = datetime(2026, 12, 2, tzinfo=timezone.utc)
TITLE = "Hydrophobic interaction chromatography of bispecific antibodies"
REVIEW = "10.1039/d1cb00085c/v2/response1"
PAPER = "10.1039/d1cb00085c"


def _old(conn, msg, idx, title, url, doi, record_title, run_id="backlog-1"):
    """A listing as the old matcher left it, linked to its candidate and sighted under `run_id`."""
    cand = Candidate(title=record_title, doi=doi, authors=({"family": "Holloway"},), year=2026)
    conn.execute("INSERT OR IGNORE INTO alert_messages (msg_uid, account, alert_date, status) VALUES (?, 'a', ?, 'parsed')",
                 (msg, "2026-11-20"))
    conn.execute("INSERT INTO alert_listings (msg_uid, idx, alert_date, alert_query, raw_title, raw_authors_venue, "
                 "raw_snippet, resolved_url, match, match_score, doi, record) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                 (msg, idx, "2026-11-20", "protein A", title, "B Holloway - Chem Sci, 2026", "snippet", url,
                  "crossref", 1.0, doi, candidate_json(cand)))
    cid = upsert(conn, cand, "scholar_alert", msg, run_id, NOW)
    conn.execute("UPDATE alert_listings SET cand_id = ? WHERE msg_uid = ? AND idx = ?", (cid, msg, idx))
    conn.commit()
    return cid


def _store(tmp_path):
    conn = open_store(store_path(tmp_path))
    conn.execute("INSERT INTO runs (run_id, kind) VALUES ('backlog-1', 'backlog')")
    review_id = _old(conn, "m1", 0, TITLE, f"https://pubs.rsc.org/en/content/articlelanding/2021/cb/{PAPER}", REVIEW,
                     f"Author response for {TITLE}")
    same_id = _old(conn, "m1", 1, "Membrane adsorbers for virus clearance", "https://doi.org/10.1021/same",
                   "10.1021/same", "Membrane adsorbers for virus clearance")
    return conn, review_id, same_id


def _clients():
    oa = FakeOpenAlex({PAPER: oa_work(PAPER, title=TITLE),
                       "10.1021/same": oa_work("10.1021/same", title="Membrane adsorbers for virus clearance")})
    return FakeCrossref(), oa


def test_the_pass_writes_only_the_cache_and_carries_on_where_it_stopped(tmp_path):
    conn, _, _ = _store(tmp_path)
    before = [tuple(r) for r in conn.execute("SELECT * FROM alert_listings ORDER BY idx")]
    cands = conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]
    cr, oa = _clients()
    first = run_pass(conn, cr, oa, TitleRule(), None, tmp_path, limit=1)
    assert first.outcome == LIMIT and counts(conn) == (1, 2)
    second = run_pass(conn, cr, oa, TitleRule(), None, tmp_path)
    assert second.outcome == DONE and second.report.listings == 1 and counts(conn) == (2, 2)
    assert [tuple(r) for r in conn.execute("SELECT * FROM alert_listings ORDER BY idx")] == before
    assert conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0] == cands
    row = conn.execute("SELECT match, doi, match_note FROM alert_resolve WHERE idx = 0").fetchone()
    assert tuple(row) == ("doi_in_url", PAPER, "doi in url")
    assert conn.execute("SELECT COUNT(*) FROM alert_resolve_runs").fetchone()[0] == 2


def test_apply_refuses_while_listings_are_unresolved_unless_partial(tmp_path):
    conn, _, _ = _store(tmp_path)
    run_pass(conn, *_clients(), TitleRule(), None, tmp_path, limit=1)
    assert apply(conn, [], NOW).refused
    assert apply(conn, [], NOW, partial=True).refused is None


def test_apply_moves_the_sighting_deletes_an_unjudged_orphan_and_twice_changes_nothing(tmp_path):
    conn, review_id, same_id = _store(tmp_path)
    run_pass(conn, *_clients(), TitleRule(), None, tmp_path)
    report = apply(conn, [], NOW)
    assert report.updated == 2 and report.moved == 1 and report.deleted == [review_id] and not report.kept
    row = conn.execute("SELECT l.cand_id, c.doi FROM alert_listings l JOIN candidates c USING (cand_id) "
                       "WHERE l.idx = 0").fetchone()
    assert row["doi"] == PAPER and row["cand_id"] != review_id
    run = conn.execute("SELECT run_id FROM sightings WHERE cand_id = ?", (row["cand_id"],)).fetchone()[0]
    assert run == "backlog-1"                               # the sighting keeps its run's kind
    assert conn.execute("SELECT cand_id FROM alert_listings WHERE idx = 1").fetchone()[0] == same_id
    snapshot = [tuple(r) for r in conn.execute("SELECT * FROM alert_listings ORDER BY idx")]
    again = apply(conn, [], NOW)
    assert again.updated == 0 and again.moved == 0 and not again.deleted
    assert [tuple(r) for r in conn.execute("SELECT * FROM alert_listings ORDER BY idx")] == snapshot


def test_apply_keeps_a_judged_candidate_left_with_no_sighting(tmp_path):
    conn, review_id, _ = _store(tmp_path)
    conn.execute("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (?, 'pos', 1, 'tick', 't')",
                 (review_id,))
    conn.commit()
    run_pass(conn, *_clients(), TitleRule(), None, tmp_path)
    report = apply(conn, [], NOW)
    assert report.kept == [review_id] and not report.deleted
    assert conn.execute("SELECT COUNT(*) FROM candidates WHERE cand_id = ?", (review_id,)).fetchone()[0] == 1


def test_the_report_and_the_sheet_put_doi_changes_first(tmp_path):
    conn, _, _ = _store(tmp_path)
    run_pass(conn, *_clients(), TitleRule(), None, tmp_path)
    text = report_text(conn)
    assert "Listings resolved: 2 of 2" in text and "| doi_in_url | 2 |" in text
    assert "Listings whose DOI changes: 1" in text and "Candidates that would lose all their sightings: 1" in text
    rows = sheet_rows(conn)
    assert rows[0][2] == TITLE and rows[0][6] == (REVIEW, f"https://doi.org/{REVIEW}")
    assert rows[0][7] == (PAPER, f"https://doi.org/{PAPER}") and rows[0][13] == "doi_in_url"
    path, n = write_sheet(conn, tmp_path)
    assert path.name == SHEET_FILE and n == 2
    with zipfile.ZipFile(path) as z:
        sheet = z.read("xl/worksheets/sheet1.xml").decode()
        rels = z.read("xl/worksheets/_rels/sheet1.xml.rels").decode()
    assert "<hyperlinks>" in sheet and f"https://doi.org/{PAPER}" in rels and TITLE in sheet


def test_progress_line():
    assert progress_line(500, 1000, 250, 1800.0) == "rematch: 500 of 1,000 listings (50.0%), about 1.0 h left at this rate"
    assert progress_line(0, 10, 0, 0.0) == "rematch: 0 of 10 listings (0.0%)"


def test_a_listing_whose_service_is_down_is_left_and_the_pass_is_incomplete(tmp_path):
    from zotwise.discovery.alerts.rematch import INCOMPLETE
    conn, _, _ = _store(tmp_path)
    cr, oa = _clients()

    class _CrossrefDownOnce(FakeCrossref):
        def get(self, url, params):
            if "/works/10.1021/same" in url and not getattr(self, "failed_once", False):
                self.failed_once = True
                raise __import__("zotwise.net.http", fromlist=["NetworkError"]).NetworkError("timeout")
            return super().get(url, params)

    oa2 = FakeOpenAlex({PAPER: oa_work(PAPER, title=TITLE)})     # OpenAlex lacks the second DOI: Crossref asked
    result = run_pass(conn, _CrossrefDownOnce(), oa2, TitleRule(), None, tmp_path)
    assert result.outcome == INCOMPLETE and counts(conn) == (1, 2)


def test_an_unexpected_error_leaves_the_listing_unmatched_with_its_reason(tmp_path, monkeypatch):
    from zotwise.discovery.alerts import resolve
    conn, _, _ = _store(tmp_path)

    def boom(self, url):
        raise KeyError("odd record")

    monkeypatch.setattr(resolve.Resolver, "by_link", boom)
    result = run_pass(conn, *_clients(), TitleRule(), None, tmp_path)
    assert result.outcome == DONE
    notes = {r[0] for r in conn.execute("SELECT match_note FROM alert_resolve")}
    assert notes == {"error: KeyError"}


def test_a_candidate_in_a_batch_still_out_is_kept_by_apply(tmp_path):
    conn, review_id, _ = _store(tmp_path)
    from zotwise.discovery.triage.store import ensure_tables
    ensure_tables(conn)
    conn.execute("INSERT INTO triage_batches (batch_id, purpose, cand_ids, status) VALUES ('b1', 'triage', ?, "
                 "'submitted')", (f"[{review_id}]",))
    conn.commit()
    run_pass(conn, *_clients(), TitleRule(), None, tmp_path)
    report = apply(conn, [], NOW)
    assert report.kept == [review_id] and not report.deleted


def test_refusals_in_a_row_stop_the_pass_instead_of_filling_the_cache(tmp_path):
    from zotwise.net.http import NetworkError
    from zotwise.discovery.alerts.rematch import STOPPED
    conn = open_store(store_path(tmp_path))
    for i in range(8):
        conn.execute("INSERT INTO alert_listings (msg_uid, idx, alert_date, raw_title, raw_authors_venue) "
                     "VALUES ('m', ?, '2026-11-20', ?, 'B Holloway - 2026')", (i, f"Paper number {i}"))
    conn.commit()

    class _Refusing(FakeCrossref):
        def get(self, url, params):
            raise NetworkError("HTTP 400 from crossref", outage=False, status=400)

    result = run_pass(conn, _Refusing(), FakeOpenAlex(), TitleRule(), None, tmp_path)
    assert result.outcome == STOPPED and "refused 5 requests in a row" in result.report.stopped
    assert counts(conn)[0] == 4                   # the four before the stop; the fifth and later are left


def test_redo_arxiv_forgets_only_the_listings_arxiv_took_part_in(tmp_path):
    from zotwise.discovery.alerts.rematch import forget
    conn, _, _ = _store(tmp_path)
    cr, oa = _clients()
    run_pass(conn, cr, oa, TitleRule(), None, tmp_path)
    assert counts(conn) == (2, 2)
    # Mark one cached row as an arXiv listing whose preprint was swapped for a journal DOI.
    conn.execute("UPDATE alert_resolve SET match_note = 'arxiv id; published version from title search', "
                 "preprint_doi = '10.48550/arxiv.2105.12873' WHERE idx = 1")
    conn.commit()
    assert forget(conn, "arxiv") == 1
    assert counts(conn) == (1, 2)
    assert [r[0] for r in conn.execute("SELECT idx FROM alert_resolve")] == [0]
    assert forget(conn, "arxiv") == 0


def test_redo_errors_forgets_only_the_listings_an_unexpected_error_left_unmatched(tmp_path):
    from zotwise.discovery.alerts.rematch import forget
    conn, _, _ = _store(tmp_path)
    cr, oa = _clients()
    run_pass(conn, cr, oa, TitleRule(), None, tmp_path)
    conn.execute("UPDATE alert_resolve SET match = 'unmatched', match_note = 'error: UnicodeEncodeError' WHERE idx = 0")
    conn.commit()
    assert forget(conn, "errors") == 1
    assert [r[0] for r in conn.execute("SELECT idx FROM alert_resolve")] == [1]
    assert forget(conn, "errors") == 0


def test_the_discovery_parser_takes_redo_errors():
    from zotwise.discovery.args import parse
    args = parse(["alerts", "rematch", "--redo", "errors"])
    assert args.what == "rematch" and args.redo == "errors"


def test_the_discovery_parser_takes_redo_arxiv():
    from zotwise.discovery.args import parse
    args = parse(["alerts", "rematch", "--redo", "arxiv"])
    assert args.what == "rematch" and args.redo == "arxiv"


def test_override_sets_unmatched_a_doi_or_keep_and_reports_rows_it_cannot_place(tmp_path):
    from zotwise.discovery.alerts.matching import build_resolver
    from zotwise.discovery.alerts.rematch import override
    conn, _, _ = _store(tmp_path)
    cr, oa = _clients()
    run_pass(conn, cr, oa, TitleRule(), None, tmp_path)
    rows = [{"link": "https://doi.org/10.1021/same", "raw alert title": "Membrane adsorbers for virus clearance",
             "action": "doi:10.1039/d1cb00085c", "reason": "wrong paper"},
            {"link": f"https://pubs.rsc.org/en/content/articlelanding/2021/cb/{PAPER}", "raw alert title": TITLE,
             "action": "unmatched", "reason": "not a paper"},
            {"link": "https://example.org/none", "raw alert title": "Nothing", "action": "keep", "reason": ""},
            {"link": "https://doi.org/10.1021/same", "raw alert title": "Membrane adsorbers for virus clearance",
             "action": "doi:10.9999/unknown", "reason": "x"}]
    report = override(conn, rows, build_resolver(cr, oa, TitleRule(), None), lambda: NOW)
    assert dict(report.set) == {"doi": 1, "unmatched": 1}
    assert len(report.problems) == 2 and "row 4" in report.problems[0] and "row 5" in report.problems[1]
    got = {r["idx"]: (r["match"], r["doi"], r["match_note"])
           for r in conn.execute("SELECT idx, match, doi, match_note FROM alert_resolve")}
    assert got[0] == ("unmatched", None, "manual: not a paper")
    assert got[1][1] == PAPER and got[1][2].startswith("manual: wrong paper; ")


def test_the_discovery_parser_takes_override():
    from zotwise.discovery.args import parse
    args = parse(["alerts", "rematch", "--override", "fixes.csv"])
    assert args.what == "rematch" and args.override == "fixes.csv"


def test_a_pass_that_gives_way_to_a_scheduled_run_exits_0_and_says_so(tmp_path, monkeypatch):
    # Giving way is not a failure: 0, as in every command; the script tells it from a complete pass by its line.
    import argparse
    import io
    from types import SimpleNamespace
    from zotwise.discovery.alerts import rematch_command as rc
    from zotwise.discovery.alerts.matching import MatchReport
    from zotwise.discovery.alerts.rematch import GAVE_WAY, PassResult
    _store(tmp_path)[0].close()
    monkeypatch.setattr(rc, "run_pass", lambda *a, **k: PassResult(GAVE_WAY, MatchReport(), 1, 5))
    cfg = SimpleNamespace(data_dir=tmp_path, crossref_mailto="", openalex_api_key="", alert_page_hosts=(),
                          arxiv_mailto="", title_match_min=0.9)
    monkeypatch.setattr(rc.TitleRule, "from_config", staticmethod(lambda c: None))
    out = io.StringIO()
    assert rc.rematch(cfg, argparse.Namespace(limit=None), out) == 0
    assert "Gave way to a scheduled run" in out.getvalue()


def test_apply_is_one_transaction_so_a_stop_halfway_keeps_nothing(tmp_path, monkeypatch):
    import sqlite3

    import pytest
    from zotwise.discovery.alerts import rematch
    conn, _, _ = _store(tmp_path)
    run_pass(conn, *_clients(), TitleRule(), None, tmp_path)
    before = [tuple(r) for r in conn.execute("SELECT * FROM alert_listings ORDER BY idx")]
    cands = [tuple(r) for r in conn.execute("SELECT cand_id, doi FROM candidates ORDER BY cand_id")]

    def stop(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(rematch, "mark_in_library", stop)
    with pytest.raises(sqlite3.OperationalError):
        apply(conn, [], NOW)
    conn.rollback()
    assert [tuple(r) for r in conn.execute("SELECT * FROM alert_listings ORDER BY idx")] == before
    assert [tuple(r) for r in conn.execute("SELECT cand_id, doi FROM candidates ORDER BY cand_id")] == cands


@pytest.mark.parametrize("stored", [None, ""])
def test_override_finds_a_listing_with_no_link(tmp_path, stored):
    # No link may be stored as NULL or as an empty string; the sheet shows both as an empty cell.
    from zotwise.discovery.alerts.matching import build_resolver
    from zotwise.discovery.alerts.rematch import override
    conn, _, _ = _store(tmp_path)
    cr, oa = _clients()
    run_pass(conn, cr, oa, TitleRule(), None, tmp_path)
    conn.execute("UPDATE alert_listings SET resolved_url = ? WHERE idx = 1", (stored,))
    conn.commit()
    rows = [{"link": "", "raw alert title": "Membrane adsorbers for virus clearance", "action": "unmatched",
             "reason": "not a paper"}]
    report = override(conn, rows, build_resolver(cr, oa, TitleRule(), None), lambda: NOW)
    assert dict(report.set) == {"unmatched": 1} and report.problems == []
    assert conn.execute("SELECT match FROM alert_resolve WHERE idx = 1").fetchone()[0] == "unmatched"


def test_the_report_counts_a_loser_in_a_batch_still_out_as_kept(tmp_path):
    from zotwise.discovery.triage.store import ensure_tables
    conn, review_id, _ = _store(tmp_path)
    ensure_tables(conn)
    conn.execute("INSERT INTO triage_batches (batch_id, purpose, cand_ids, status) VALUES ('b1', 'triage', ?, "
                 "'submitted')", (f"[{review_id}]",))
    conn.commit()
    run_pass(conn, *_clients(), TitleRule(), None, tmp_path)
    text = report_text(conn)
    assert "Candidates that would lose all their sightings: 1; of those triaged 0, shown 0, labelled 0, in a " \
           "Batch API request still out 1 (these are kept)." in text


def test_a_control_character_in_a_link_leaves_the_sheet_readable(tmp_path):
    import xml.dom.minidom
    from zotwise.discovery.alerts.xlsx import write_xlsx
    path = tmp_path / "sheet.xlsx"
    write_xlsx(path, ["link"], [[("a link", "https://example.org/a\x0bb")]])
    with zipfile.ZipFile(path) as z:
        rels = z.read("xl/worksheets/_rels/sheet1.xml.rels").decode("utf-8")
    xml.dom.minidom.parseString(rels)            # raises on a character XML 1.0 refuses
    assert 'Target="https://example.org/ab"' in rels


def test_apply_on_a_store_without_the_triage_shown_or_labels_table(tmp_path):
    # A store from before triage ran has none of these tables; nothing in them means nothing was judged.
    conn, review_id, _ = _store(tmp_path)
    run_pass(conn, *_clients(), TitleRule(), None, tmp_path)
    for table in ("triage", "shown", "labels"):
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    conn.commit()
    report = apply(conn, [], NOW)
    assert report.deleted == [review_id] and not report.kept
