"""Backlog and backfill stay apart: the backlog's commands count alert
sightings from backlog runs only, so a backfill-only candidate is not ranked, calibrated, enriched or windowed
by the backlog; the weekly exclusion (`not_weekly_sighted`) still covers both."""

from zotwise.discovery.alerts.matching import MatchReport
from zotwise.discovery.backlog import calibrate, match
from zotwise.discovery.backlog.rank import rank
from zotwise.discovery.backlog.windows import members, open_window
from zotwise.discovery.store import (Candidate, alert_backlog_only, backfill_only, not_weekly_sighted, not_weekly,
                                      upsert)

from related_fakes import FakeFactory
from test_discovery_prefilter import LIBRARY, NOW, _cfg, _store


def _runs(conn):
    for run_id, kind in (("backlog-1", "backlog"), ("backfill-2024-03-journal-x", "backfill"), ("weekly-1", "run")):
        conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                     (run_id, kind, NOW.isoformat(), NOW.isoformat(), "ok", "{}"))


def _seed(conn):
    _runs(conn)
    conn.execute("INSERT INTO alert_messages (msg_uid, account, alert_date, status) VALUES "
                 "('m1', 'a', '2024-03-10T08:00:00+00:00', 'parsed')")
    alert = upsert(conn, Candidate("Protein A capture of antibodies", doi="10.6/a", abstract="Capacity.",
                                   abstract_source="crossref"), "scholar_alert", "m1", "backlog-1", NOW)
    fill = upsert(conn, Candidate("Depth filtration of harvest", doi="10.6/f", abstract="Throughput.",
                                  abstract_source="crossref"), "journal", "0021-9673", "backfill-2024-03-journal-x",
                  NOW)
    both = upsert(conn, Candidate("Nanofiltration of parvovirus", doi="10.6/b", abstract="Retention.",
                                  abstract_source="crossref"), "scholar_alert", "m1", "backlog-1", NOW)
    upsert(conn, Candidate("Nanofiltration of parvovirus", doi="10.6/b"), "topic", "T1",
           "backfill-2024-03-journal-x", NOW)
    weekly = upsert(conn, Candidate("Ion exchange polishing", doi="10.6/w"), "journal", "0021-9673", "weekly-1", NOW)
    upsert(conn, Candidate("Ion exchange polishing", doi="10.6/w"), "journal", "0021-9673",
           "backfill-2024-03-journal-x", NOW)
    conn.commit()
    return alert, fill, both, weekly


def test_the_sets(tmp_path):
    conn = _store(_cfg(tmp_path))
    alert, fill, both, weekly = _seed(conn)
    assert not_weekly_sighted(conn) == {alert, fill, both}           # the weekly exclusion, unchanged
    assert alert_backlog_only(conn) == {alert, both}
    assert backfill_only(conn) == {fill, both}
    assert weekly not in not_weekly(conn)                     # a weekly sighting keeps it weekly


def test_backlog_rank_and_calibrate_leave_backfill_alone(tmp_path):
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    alert, fill, both, _ = _seed(conn)
    report = rank(conn, cfg, LIBRARY, None, NOW, FakeFactory())
    assert report.candidates == 2
    scored = {int(r[0]) for r in conn.execute("SELECT cand_id FROM scores")}
    assert scored == {alert, both} and fill not in scored
    version = str(conn.execute("SELECT model_version FROM bars").fetchone()[0])
    assert set(calibrate.draw(conn, version, 1)) == {alert, both}


def test_backlog_match_enrichment_skips_backfill(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    alert, fill, both, _ = _seed(conn)
    rank(conn, cfg, LIBRARY, None, NOW, FakeFactory())     # a bar, so enrichment runs
    seen = {}

    def fake_enrich(client, c, version, library_ids, now, skip):
        seen["skip"] = set(skip)
        return None

    monkeypatch.setattr(match, "match_listings", lambda *a, **k: MatchReport())
    monkeypatch.setattr(match, "enrich", fake_enrich)
    match.match_step(conn, cfg, LIBRARY, None, None, None, NOW)
    assert fill in seen["skip"] and alert not in seen["skip"] and both not in seen["skip"]


def test_alert_windows_take_alert_sightings_only(tmp_path):
    conn = _store(_cfg(tmp_path))
    alert, fill, both, _ = _seed(conn)
    w = open_window(conn, "2024-03-01", "2024-03-31", NOW)
    assert members(conn, w) == {alert, both}
