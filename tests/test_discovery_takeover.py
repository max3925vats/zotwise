"""A weekly sighting takes over a backlog or backfill sighting of the same (candidate, feed, detail), never the
reverse."""

from zotwise.discovery.backlog.windows import Window, members
from zotwise.discovery.store import Candidate, backfill_only, not_weekly, upsert
from zotwise.discovery.triage.inputs import due_rows
from zotwise.discovery.triage.store import ensure_tables

from test_discovery_prefilter import NOW, _cfg, _store

FILL_RUN = "backfill-2024-03-journal-x"
REDO_RUN = "backfill-2024-03-journal-y"


def _runs(conn, *rows):
    conn.executemany('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                     [(r, k, NOW.isoformat(), NOW.isoformat(), "ok", "{}") for r, k in rows])


def _paper():
    return Candidate("Depth filtration of harvest", doi="10.6/f", abstract="Throughput.", abstract_source="crossref")


def _window():
    return Window(window_id=1, date_from="2024-03-01", date_to="2024-03-31", status="open", source="backfill")


def test_weekly_takes_over_a_backfill_sighting(tmp_path):
    conn = _store(_cfg(tmp_path))
    _runs(conn, (FILL_RUN, "backfill"), ("weekly-1", "run"))
    cid = upsert(conn, _paper(), "journal", "0021-9673", FILL_RUN, NOW)
    assert cid in backfill_only(conn) and cid in members(conn, _window())
    upsert(conn, _paper(), "journal", "0021-9673", "weekly-1", NOW, weekly=True)
    row = conn.execute("SELECT run_id, first_seen FROM sightings WHERE cand_id = ?", (cid,)).fetchone()
    assert row["run_id"] == "weekly-1" and row["first_seen"] == NOW.isoformat()
    assert cid not in backfill_only(conn) and cid not in not_weekly(conn)    # in the weekly scoring set
    assert cid not in members(conn, _window())     # no other backfill sighting: out of the window


def test_a_weekly_run_row_not_written_yet_still_takes_over(tmp_path):
    conn = _store(_cfg(tmp_path))
    _runs(conn, (FILL_RUN, "backfill"))
    cid = upsert(conn, _paper(), "journal", "0021-9673", FILL_RUN, NOW)
    upsert(conn, _paper(), "journal", "0021-9673", "weekly-2", NOW, weekly=True)
    assert cid not in not_weekly(conn)


def test_backfill_redo_does_not_take_it_back(tmp_path):
    conn = _store(_cfg(tmp_path))
    _runs(conn, (FILL_RUN, "backfill"), ("weekly-1", "run"), (REDO_RUN, "backfill"))
    cid = upsert(conn, _paper(), "journal", "0021-9673", FILL_RUN, NOW)
    upsert(conn, _paper(), "journal", "0021-9673", "weekly-1", NOW, weekly=True)
    upsert(conn, _paper(), "journal", "0021-9673", REDO_RUN, NOW)          # a --redo-month harvest
    assert conn.execute("SELECT run_id FROM sightings WHERE cand_id = ?", (cid,)).fetchone()[0] == "weekly-1"
    assert cid not in backfill_only(conn)


def test_a_weekly_sighting_is_never_replaced_by_a_backlog_one(tmp_path):
    conn = _store(_cfg(tmp_path))
    _runs(conn, ("weekly-1", "run"), ("backlog-1", "backlog"))
    cid = upsert(conn, _paper(), "journal", "0021-9673", "weekly-1", NOW, weekly=True)
    upsert(conn, _paper(), "journal", "0021-9673", "backlog-1", NOW)
    upsert(conn, _paper(), "journal", "0021-9673", "backlog-1", NOW, weekly=True)   # run is weekly, not backlog
    assert conn.execute("SELECT run_id FROM sightings WHERE cand_id = ?", (cid,)).fetchone()[0] == "weekly-1"


def test_other_details_are_not_taken_over(tmp_path):
    conn = _store(_cfg(tmp_path))
    _runs(conn, (FILL_RUN, "backfill"), ("weekly-1", "run"))
    cid = upsert(conn, _paper(), "journal", "0021-9673", FILL_RUN, NOW)
    upsert(conn, _paper(), "topic", "T1", "weekly-1", NOW, weekly=True)
    runs = {r[0] for r in conn.execute("SELECT run_id FROM sightings WHERE cand_id = ?", (cid,))}
    assert runs == {FILL_RUN, "weekly-1"}
    assert cid not in backfill_only(conn)


def test_already_triaged_in_a_backfill_window_is_not_due_weekly(tmp_path):
    conn = _store(_cfg(tmp_path))
    ensure_tables(conn)
    _runs(conn, (FILL_RUN, "backfill"), ("weekly-1", "run"))
    cid = upsert(conn, _paper(), "journal", "0021-9673", FILL_RUN, NOW)
    conn.execute("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                 "VALUES (?, 'cold-x', '{}', 0.9, 1, 't')", (cid,))
    conn.execute("INSERT INTO triage (cand_id, prompt_hash, verdict, time) VALUES (?, 'ph', 'close', 't')", (cid,))
    upsert(conn, _paper(), "journal", "0021-9673", "weekly-1", NOW, weekly=True)
    assert due_rows(conn, "cold-x", "ph", frozenset()) == []
    # A verdict stands under every prompt hash: a new skill version does not make it due again.
    assert due_rows(conn, "cold-x", "other", frozenset()) == []
