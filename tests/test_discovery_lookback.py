"""Papers held for explore and the dry-run cutover, on a store under tmp_path. No network."""

import json
from datetime import date, datetime, timezone

from zotwise.discovery.lookback import held_above_bar, held_count, held_ids, lookback_papers, release_held
from zotwise.discovery.store import Candidate, open_store, store_path, upsert
from zotwise.discovery.triage.inputs import due_rows
from zotwise.discovery.triage.store import ensure_tables

NOW = datetime(2026, 12, 13, 6, 0, tzinfo=timezone.utc)
VERSION = "cold-x"


def _run(conn, run_id, kind, window_start, start="2026-12-11T06:00:00+00:00"):
    conn.execute("INSERT INTO runs (run_id, kind, start, counts) VALUES (?, ?, ?, ?)",
                 (run_id, kind, start, json.dumps({"window": [window_start, "2026-12-11"]})))


def _paper(conn, title, feed, run_id, pub_date=None, year=None, detail="10.5/seed", above=True):
    cid = upsert(conn, Candidate(title, doi=f"10.9/{title.lower().replace(' ', '-')}", pub_date=pub_date, year=year,
                                 authors=({"family": "Roe"},)), feed, detail, run_id, NOW, weekly=True)
    conn.execute("INSERT OR IGNORE INTO scores (cand_id, model_version, score, above_bar, scored_at) "
                 "VALUES (?, ?, 0.9, ?, 't')", (cid, VERSION, int(above)))
    conn.commit()
    return cid


def _store(tmp_path):
    conn = open_store(store_path(tmp_path))
    ensure_tables(conn)
    return conn


def test_lookback_papers_by_their_weekly_sightings(tmp_path):
    conn = _store(tmp_path)
    _run(conn, "r1", "run", "2026-11-27")
    _run(conn, "d1", "dry_run", "2026-11-13", start="2026-11-27T06:00:00+00:00")
    old = _paper(conn, "Old citer", "citation", "r1", pub_date="2025-03-02")
    year_only = _paper(conn, "Year only", "s2_similar", "d1", year=2025)
    undated = _paper(conn, "Undated", "citation", "r1")
    fresh = _paper(conn, "Fresh citer", "citation", "r1", pub_date="2026-12-01")
    journal = _paper(conn, "Journal paper", "journal", "r1", pub_date="2025-01-01", detail="0021-9673")
    mixed = _paper(conn, "Mixed", "citation", "r1", pub_date="2025-06-01")
    upsert(conn, Candidate("Mixed", doi="10.9/mixed", authors=({"family": "Roe"},)), "topic", "T1", "r1", NOW,
           weekly=True)
    assert lookback_papers(conn) == {old, year_only, undated}
    assert fresh not in lookback_papers(conn) and journal not in lookback_papers(conn)
    assert mixed not in lookback_papers(conn)       # one look-back and one in-window sighting: not held


def _version_12(tmp_path):
    """A store as it was before holds: user_version 12, no cutover and no holds."""
    conn = _store(tmp_path)
    conn.execute("DELETE FROM store_state")
    conn.execute("PRAGMA user_version = 12")
    conn.commit()
    return conn


def test_the_migration_holds_untriaged_lookback_papers_and_sets_the_cutover(tmp_path, capsys):
    conn = _version_12(tmp_path)
    _run(conn, "r1", "run", "2026-11-27")
    _run(conn, "d1", "dry_run", "2026-11-13", start="2026-11-27T06:00:00+00:00")
    held = _paper(conn, "Old citer", "citation", "r1", pub_date="2025-03-02")
    triaged = _paper(conn, "Old triaged", "citation", "r1", pub_date="2025-03-02")
    conn.execute("INSERT INTO triage (cand_id, prompt_hash, verdict, time) VALUES (?, 'h', 'not', 't')", (triaged,))
    owned = _paper(conn, "Old owned", "citation", "r1", pub_date="2025-03-02")
    conn.execute("UPDATE candidates SET in_library = 1 WHERE cand_id = ?", (owned,))
    dry_only = _paper(conn, "Dry run journal", "journal", "d1", pub_date="2026-11-20", detail="0021-9673")
    conn.commit()
    conn.close()
    conn = _store(tmp_path)
    assert held_ids(conn) == {held}
    assert "held out of weekly triage: 1 papers" in capsys.readouterr().err
    cutover = conn.execute("SELECT value FROM store_state WHERE key = 'dry_run_cutover'").fetchone()[0]
    assert cutover > "2026-11-27"
    # The held paper is not due; the paper an older dry run saw stays due, as decided.
    due = {int(r["cand_id"]) for r in due_rows(conn, VERSION, "p", set())}
    assert due == {dry_only}
    # The migration ran once: a new look-back paper is not held by a later open.
    later = _paper(conn, "Later old citer", "citation", "r1", pub_date="2024-01-01")
    conn.close()
    conn = _store(tmp_path)
    assert held_ids(conn) == {held} and later not in held_ids(conn)


def _bar(conn, version, kind, computed_at):
    conn.execute("INSERT INTO bars (model_version, kind, computed_at) VALUES (?, ?, ?)", (version, kind, computed_at))


def _score(conn, cid, version, above, scored_at):
    conn.execute("INSERT OR REPLACE INTO scores (cand_id, model_version, score, above_bar, scored_at) "
                 "VALUES (?, ?, 0.5, ?, ?)", (cid, version, int(above), scored_at))


def test_the_migration_line_counts_held_papers_under_the_bar_in_use(tmp_path, capsys):
    # The newest scoring is a centered bar's, but the last run had no centered cut, so the raw bar is the one in
    # use: three held papers are above it, only one above the centered bar.
    conn = _version_12(tmp_path)
    _run(conn, "r1", "run", "2026-11-27")
    conn.execute("UPDATE runs SET counts = json_set(counts, '$.cuts', json('[]')) WHERE run_id = 'r1'")
    cids = [_paper(conn, f"Old citer {i}", "citation", "r1", pub_date="2025-03-02") for i in range(3)]
    _bar(conn, VERSION, "cold", "2026-12-01T00:00:00+00:00")
    _bar(conn, "cold-x-c0123abcd", "cold", "2026-12-02T00:00:00+00:00")
    for i, cid in enumerate(cids):
        _score(conn, cid, VERSION, True, "2026-12-01T00:00:00+00:00")
        _score(conn, cid, "cold-x-c0123abcd", i == 0, "2026-12-12T00:00:00+00:00")
    conn.commit()
    conn.close()
    _store(tmp_path)
    err = capsys.readouterr().err
    assert "held out of weekly triage: 3 papers" in err and f"(3 above the bar {VERSION}, as the store records it" in err
    assert "held for explore" not in err


def test_the_migration_line_takes_the_centered_bar_when_the_last_run_had_the_centered_cut(tmp_path, capsys):
    # The same store with the centered cut on in the last run: the centered bar is in use, and one held paper is
    # above it. The newest raw bar must not be taken.
    conn = _version_12(tmp_path)
    _run(conn, "r1", "run", "2026-11-27")
    conn.execute("UPDATE runs SET counts = json_set(counts, '$.cuts', json('[\"centered\"]')) WHERE run_id = 'r1'")
    cids = [_paper(conn, f"Old citer {i}", "citation", "r1", pub_date="2025-03-02") for i in range(3)]
    _bar(conn, "cold-x-c0123abcd", "cold", "2026-12-01T00:00:00+00:00")
    _bar(conn, VERSION, "cold", "2026-12-02T00:00:00+00:00")
    for i, cid in enumerate(cids):
        _score(conn, cid, VERSION, True, "2026-12-01T00:00:00+00:00")
        _score(conn, cid, "cold-x-c0123abcd", i == 0, "2026-12-12T00:00:00+00:00")
    conn.commit()
    conn.close()
    _store(tmp_path)
    err = capsys.readouterr().err
    assert "held out of weekly triage: 3 papers" in err and "(1 above the bar cold-x-c0123abcd" in err, err


def test_the_migration_line_takes_the_learned_bar_in_use(tmp_path, capsys):
    conn = _version_12(tmp_path)
    _run(conn, "r1", "run", "2026-11-27")
    cids = [_paper(conn, f"Old citer {i}", "citation", "r1", pub_date="2025-03-02") for i in range(3)]
    _bar(conn, VERSION, "cold", "2026-12-01T00:00:00+00:00")
    _bar(conn, "learned-1", "learned", "2026-12-03T00:00:00+00:00")
    conn.execute("INSERT INTO fits (fit_id, fitted_at, model_kind, active_from) "
                 "VALUES ('learned-1', '2026-12-03', 'logistic', '2026-12-03')")
    _score(conn, cids[0], "learned-1", True, "2026-12-01T00:00:00+00:00")
    _score(conn, cids[1], "learned-1", False, "2026-12-01T00:00:00+00:00")
    conn.commit()
    conn.close()
    _store(tmp_path)
    # The store alone cannot see the configured learned model, so the line names the bar it counted under.
    assert "(1 above the bar learned-1, as the store records it" in capsys.readouterr().err


def test_a_held_paper_is_released_by_a_later_in_window_sighting(tmp_path):
    conn = _version_12(tmp_path)
    _run(conn, "r1", "run", "2026-11-27")
    cid = _paper(conn, "Old citer", "citation", "r1", pub_date="2026-11-20")
    stays = _paper(conn, "Still old", "citation", "r1", pub_date="2025-01-01")
    conn.close()
    conn = _store(tmp_path)
    assert held_ids(conn) == {cid, stays}
    # A later real run: the journal feed reports one in its window; the other is sighted again by look-back only.
    upsert(conn, Candidate("Old citer", doi="10.9/old-citer", authors=({"family": "Roe"},)), "journal",
           "0021-9673", "r2", NOW, weekly=True)
    upsert(conn, Candidate("Still old", doi="10.9/still-old", authors=({"family": "Roe"},)), "s2_similar",
           "10.5/seed", "r2", NOW, weekly=True)
    assert release_held(conn, "r2", date(2026, 11, 29)) == 1
    assert held_ids(conn) == {stays}
    due = {int(r["cand_id"]) for r in due_rows(conn, VERSION, "p", set())}
    assert cid in due and stays not in due


def test_dry_runs_after_the_cutover_make_nothing_due(tmp_path):
    conn = _store(tmp_path)
    conn.execute("UPDATE store_state SET value = '2026-12-12T12:00:00+00:00' WHERE key = 'dry_run_cutover'")
    _run(conn, "d-old", "dry_run", "2026-11-28", start="2026-12-12T11:00:00-05:00")    # 16:00 UTC: after
    _run(conn, "d-older", "dry_run", "2026-11-28", start="2026-12-12T06:00:00-05:00")  # 11:00 UTC: before
    _run(conn, "r1", "run", "2026-11-28", start="2026-12-13T06:00:00+00:00")
    after = _paper(conn, "After the cutover", "journal", "d-old", pub_date="2026-12-01", detail="0021-9673")
    before = _paper(conn, "Before the cutover", "journal", "d-older", pub_date="2026-12-01", detail="0021-9673")
    real = _paper(conn, "Real run", "journal", "r1", pub_date="2026-12-01", detail="0021-9673")
    due = {int(r["cand_id"]) for r in due_rows(conn, VERSION, "p", set())}
    assert due == {before, real} and after not in due
    # A later real run's sighting still makes it due.
    upsert(conn, Candidate("After the cutover", doi="10.9/after-the-cutover", authors=({"family": "Roe"},)),
           "topic", "T1", "r1", NOW, weekly=True)
    assert after in {int(r["cand_id"]) for r in due_rows(conn, VERSION, "p", set())}


def test_the_held_count_leaves_out_merged_away_and_library_papers(tmp_path):
    conn = _store(tmp_path)
    _run(conn, "r1", "run", "2026-11-27")
    held = _paper(conn, "Old citer", "citation", "r1", pub_date="2025-03-02")
    owned = _paper(conn, "Old owned", "citation", "r1", pub_date="2025-03-02")
    gone = _paper(conn, "Old merged", "citation", "r1", pub_date="2025-03-02")
    for cid in (held, owned, gone):
        conn.execute("INSERT INTO held_for_explore (cand_id, reason, held_at) VALUES (?, 'lookback', 't')", (cid,))
    conn.execute("UPDATE candidates SET in_library = 1 WHERE cand_id = ?", (owned,))
    conn.execute("DELETE FROM candidates WHERE cand_id = ?", (gone,))
    conn.commit()
    assert held_count(conn) == 1
    assert held_above_bar(conn, VERSION) == 1
