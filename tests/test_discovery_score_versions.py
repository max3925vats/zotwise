"""Readers of `scores` follow one version when cold and learned rows are mixed, and the first switch to a learned
score cannot send an unbounded triage."""

import json
from datetime import datetime, timedelta, timezone

from zotwise.discovery import cutreport, note
from zotwise.discovery.backlog import notes as backlog_notes
from zotwise.discovery.bars import Bar, _insert, insert_learned
from zotwise.discovery.fit import weekly
from zotwise.discovery.fit.data import FEATURES
from zotwise.discovery.store import Candidate, open_store, store_path, upsert
from zotwise.discovery.triage.store import ensure_tables

from related_fakes import FakeFactory
from test_discovery_prefilter import LIBRARY, _cfg

NOW = datetime(2026, 12, 27, 6, tzinfo=timezone.utc)
COLD = "cold-2026-11-22-0123456789ab"
LEARNED = "learned-2026-12-27-abcdef12"


def _store(tmp_path):
    conn = open_store(store_path(tmp_path))
    ensure_tables(conn)
    _insert(conn, Bar(COLD, 0.4, 0.3, 6, 6, NOW.isoformat()))
    insert_learned(conn, LEARNED, 0.5, Bar(COLD, 0.4, 0.3, 6, 6, NOW.isoformat()), NOW)
    return conn


def _score(conn, cid, version, score, at):
    conn.execute("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                 "VALUES (?,?,?,?,1,?)", (cid, version, "{}", score, at))


def _two(conn, run_id="week-1"):
    """A and B: the cold score ranks A first, the learned one B first; the learned rows are the newest."""
    ids = []
    for title in ("Paper A", "Paper B"):
        ids.append(upsert(conn, Candidate(title, doi=f"10.6/{title[-1]}"), "journal", "d", run_id, NOW))
    a, b = ids
    _score(conn, a, COLD, 0.9, "2026-12-27T06:00:00")
    _score(conn, b, COLD, 0.5, "2026-12-27T06:00:00")
    _score(conn, a, LEARNED, 0.2, "2026-12-27T06:01:00")
    _score(conn, b, LEARNED, 0.8, "2026-12-27T06:01:00")
    for cid in ids:
        conn.execute("INSERT INTO triage (cand_id, prompt_hash, verdict, reason, hubs, time, run_id) "
                     "VALUES (?, 'h', 'close', 'r', '[]', 't', ?)", (cid, run_id))
    conn.commit()
    return a, b


def test_the_weekly_note_orders_by_the_version_the_run_recorded(tmp_path):
    conn = _store(tmp_path)
    a, b = _two(conn)
    assert [i.cand_id for i in note.gather(conn, LEARNED)["read"]] == [b, a]
    assert [i.score for i in note.gather(conn, LEARNED)["read"]] == [0.8, 0.2]
    assert [i.cand_id for i in note.gather(conn, COLD)["read"]] == [a, b]
    # A run with no recorded version: the newest cold score, never a learned probability.
    assert [i.score for i in note.gather(conn)["read"]] == [0.9, 0.5]


def test_write_note_reads_the_version_from_the_run_counts(tmp_path, monkeypatch):
    conn = _store(tmp_path)
    a, b = _two(conn)
    seen = {}
    real = note.gather
    monkeypatch.setattr(note, "gather", lambda c, version=None, top_not=0, refresh=None: seen.setdefault("v", version) and real(c, version))
    cfg = _cfg(tmp_path / "cfg")
    note.write_note(cfg, conn, "week-1", NOW.date(), {"model_version": LEARNED}, 2)
    assert seen["v"] == LEARNED


def test_backlog_notes_use_the_batch_version(tmp_path):
    conn = _store(tmp_path)
    a, b = _two(conn, "backfill-2024-03-journal-x")
    conn.execute("INSERT INTO backlog_windows (window_id, date_from, date_to, status, created_at, source) "
                 "VALUES (1, '2024-03-01', '2024-03-31', 'open', 't', 'backfill')")
    conn.execute("INSERT INTO backlog_batches (batch_no, window_id, kind, model_version, size) "
                 "VALUES (1, 1, 'ranked', ?, 2)", (COLD,))
    conn.executemany("INSERT INTO backlog_members (batch_no, cand_id, rank) VALUES (1, ?, ?)", [(a, 1), (b, 2)])
    conn.commit()
    rows = conn.execute(backlog_notes._DUE, ("backfill",)).fetchall()
    assert {int(r["cand_id"]): r["score"] for r in rows} == {a: 0.9, b: 0.5}


def test_the_cuts_report_ranks_by_cold_scores_only(tmp_path):
    conn = _store(tmp_path)
    a, b = _two(conn)
    assert cutreport._latest_scores(conn) == {a: 0.9, b: 0.5}


def _model(conn, cold):
    """A learned fit in use that scores every candidate 0.99, so any candidate it may lift is above its bar."""
    coef = [0.0] * len(FEATURES)
    params = {"features": list(FEATURES), "mean": [0.0] * len(FEATURES), "scale": [1.0] * len(FEATURES),
              "coef": coef, "intercept": 5.0, "c": 1.0}
    bar = insert_learned(conn, "learned-2026-12-27-11111111", 0.5, cold, NOW)
    conn.execute("INSERT INTO fits (fit_id, kind, base_version, fitted_at, model, model_kind, bar, active_from) "
                 "VALUES (?, 'run', ?, ?, ?, 'logistic', 0.5, ?)",
                 (bar.model_version, cold.model_version, NOW.isoformat(), json.dumps(params), NOW.isoformat()))
    conn.commit()
    return bar


def test_the_first_switch_lifts_only_candidates_since_the_last_run(tmp_path):
    from zotwise.discovery import prefilter as pf
    from test_discovery_prefilter import _store as prefilter_store
    cfg = _cfg(tmp_path)
    conn = prefilter_store(cfg)
    last = NOW - timedelta(days=7)
    conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES '
                 "('week-0', 'run', ?, ?, 'ok', '{}')", (last.isoformat(), last.isoformat()))
    old = upsert(conn, Candidate("Old paper on cell culture media", doi="10.6/old", abstract="Media.",
                                 abstract_source="crossref"), "journal", "d", "week-0", last - timedelta(days=30))
    new = upsert(conn, Candidate("New paper on cell culture media", doi="10.6/new", abstract="Media.",
                                 abstract_source="crossref"), "journal", "d", "week-1", NOW)
    stats = pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory())
    conn.execute("UPDATE scores SET above_bar = 0 WHERE model_version = ?", (stats.bar.model_version,))
    conn.commit()
    bar = _model(conn, stats.bar)
    n = weekly.score_learned(cfg, conn, LIBRARY, bar, None, stats.excluded, NOW, FakeFactory(),
                             stats.bar.model_version)
    assert n == 2
    got = {int(r[0]): (r[1], r[2]) for r in conn.execute("SELECT cand_id, score, above_bar FROM scores "
                                                          "WHERE model_version = ?", (bar.model_version,))}
    assert got[new][1] == 1 and got[new][0] > 0.99
    # Seen before the last run and below the cold bar then: scored, but not lifted into triage by the switch.
    assert got[old][1] == 0 and got[old][0] > 0.99
