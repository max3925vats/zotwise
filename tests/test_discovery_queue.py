"""The queue's read-only counts beside the weekly queue: papers held out of weekly triage (and the explore run they
now belong to), explore-only papers and backlog or backfill papers, the papers a cut that is on removes left out of
both. Each is counted on a line of its own, never in the queue, and `discovery status` and the control status read
the same functions."""

import sqlite3
from dataclasses import replace

from zotwise.discovery import queue
from zotwise.discovery.explore.tables import ensure as ensure_explore
from zotwise.discovery.triage.store import ensure_tables
from zotwise.discovery.store import Candidate, open_store, open_store_readonly, store_path, upsert

from triage_fakes import NOW, add_candidates, make_config


def _run_row(conn, run_id, kind):
    conn.execute('INSERT OR IGNORE INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 (run_id, kind, NOW.isoformat(), NOW.isoformat(), "ok", "{}"))


def _hold(conn, ids):
    conn.executemany("INSERT INTO held_for_explore (cand_id, reason, held_at) VALUES (?, 'lookback', 't')",
                     [(i,) for i in ids])


def test_held_out_counts_above_the_bar_in_use_and_names_the_explore_run(tmp_path):
    cfg = make_config(tmp_path)
    ids = add_candidates(cfg, 4, below=(2,))          # 0, 1 and 3 above the bar in use, 2 under it
    conn = open_store(store_path(cfg.data_dir))
    _hold(conn, ids[:3])
    # A newer scoring under another version (a backlog rank, say) has none of them above: it is not the bar in use.
    conn.executemany("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                     "VALUES (?, 'other', '{}', 0.1, 0, '2099-01-01')", [(i,) for i in ids])
    conn.commit()
    assert queue.held_out(cfg, conn) == {"held": 3, "above_bar": 2, "explore_run": None}
    ensure_explore(conn)
    conn.executemany("INSERT INTO explore_papers (name, cand_id, seed_doi, source, dropped) VALUES (?,?,?,?,?)",
                     [("Look-back", ids[0], "s", "citers", None), ("Look-back", ids[1], "s", "citers", None),
                      ("Other run", ids[2], "s", "citers", None), ("Other run", ids[3], "s", "citers", None)])
    conn.commit()
    # The run that holds most of the held papers is the one they became.
    assert queue.held_out(cfg, conn)["explore_run"] == "Look-back"


def _seen(tmp_path):
    """Candidates sighted by each kind of run, one in the library; returns (cfg, open store, ids by name)."""
    cfg = make_config(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    for run_id, kind in (("w", "run"), ("b", "backlog"), ("f", "backfill"), ("e", "explore")):
        _run_row(conn, run_id, kind)
    seen = {"explore": [("e",)], "explore2": [("e",)], "backlog": [("b",)], "backfill": [("f",)],
            "both_backlogs": [("b",), ("f",)], "backlog_and_explore": [("b",), ("e",)], "weekly": [("w",), ("e",)],
            "explore_in_library": [("e",)]}
    ids = {}
    for name, runs in seen.items():
        for (run_id,) in runs:
            ids[name] = upsert(conn, Candidate(name, doi=f"10.1/{name}"), "citation", "s", run_id, NOW)
    conn.execute("UPDATE candidates SET in_library = 1 WHERE cand_id = ?", (ids["explore_in_library"],))
    conn.commit()
    return cfg, conn, ids


def test_explore_only_and_backlog_only_are_apart_and_leave_out_the_library(tmp_path):
    cfg, conn, ids = _seen(tmp_path)
    # Seen only by explore runs, outside the library: 2. A paper an explore run and the backlog both saw can be
    # reached by the backlog's triage, so it counts as backlog.
    assert queue.explore_only(conn, cfg) == 2
    assert queue.backlog_only(conn, cfg) == 4
    assert queue.explore_only_ids(conn) == {ids["explore"], ids["explore2"]}


def test_explore_only_and_backlog_only_leave_out_the_papers_a_cut_that_is_on_removes(tmp_path):
    cfg, conn, ids = _seen(tmp_path)
    conn.executemany("UPDATE candidates SET language = 'de' WHERE cand_id = ?",
                     [(ids["explore"],), (ids["backlog"],)])
    conn.commit()
    # The language cut off: both still count.
    assert queue.explore_only(conn, cfg) == 2 and queue.backlog_only(conn, cfg) == 4
    on = replace(cfg, discovery_cuts=["language"])
    assert queue.cut_ids(on, conn) == {ids["explore"], ids["backlog"]}
    assert queue.explore_only(conn, on) == 1 and queue.backlog_only(conn, on) == 3
    # discovery status and control status (and the app, which reads its JSON) count the same papers.
    from zotwise.control import status as control_status
    from zotwise.discovery.status import backlog_status_line, explore_only_line
    assert explore_only_line(conn, on).startswith("Explore only: 1 ")
    assert backlog_status_line(conn, None, queue.cut_ids(on, conn)).startswith(
        "Backlog and backfill candidates (not in the weekly run, outside the library, not cut): 3,")
    conn.close()
    found = control_status.discovery(on)
    assert found["explore_only"] == 1 and found["backlog_only"] == 3


def test_old_stores_without_the_tables_read_as_nothing(tmp_path):
    cfg = make_config(tmp_path)
    path = tmp_path / "old.sqlite"
    sqlite3.connect(path).close()
    conn = open_store_readonly(path)
    assert conn is not None
    assert queue.held_out(cfg, conn) == {"held": 0, "above_bar": 0, "explore_run": None}
    assert queue.explore_only(conn, cfg) == 0 and queue.backlog_only(conn, cfg) == 0
    assert queue.held_out(cfg, None) == {"held": 0, "above_bar": 0, "explore_run": None}
    assert queue.explore_only(None, cfg) == 0 and queue.backlog_only(None, cfg) == 0


def test_the_due_line_names_every_condition_of_the_queue(tmp_path):
    cfg = make_config(tmp_path)
    add_candidates(cfg, 3, below=(2,))
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)
    # Two above the bar, weekly, untriaged: the same count triage would take.
    assert queue.due_line(cfg, conn) == (
        "Due for weekly triage: 2 (above the bar in use or a weekly Scholar Alert, seen by a weekly run, outside the "
        "library, not triaged, not held, not cut, not in a pending batch)")


def test_the_due_line_says_no_pinned_skill_when_that_is_why_nothing_is_told(tmp_path):
    cfg = make_config(tmp_path)
    add_candidates(cfg, 3, below=(2,))
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)
    missing = tmp_path / "no-skill"
    assert queue.due_line(cfg, conn, missing) == (
        f"Due for weekly triage: unknown (no pinned paper-triage skill: {missing} has no SKILL.md)")


def test_the_control_status_works_out_the_cut_set_once(tmp_path, monkeypatch):
    # The cut set reads the whole store, and the app asks for the status every 30 seconds: one pass serves the
    # weekly queue, explore-only and backlog-only alike.
    cfg, conn, ids = _seen(tmp_path)
    add_candidates(cfg, 2)                            # a bar in use, so the weekly queue is counted too
    conn.execute("UPDATE candidates SET language = 'de' WHERE cand_id = ?", (ids["explore"],))
    conn.commit()
    conn.close()
    on = replace(cfg, discovery_cuts=["language"])
    calls = []
    real = queue.excluded

    def counted(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(queue, "excluded", counted)
    from zotwise.control import status as control_status
    found = control_status.discovery(on)
    assert len(calls) == 1, len(calls)
    assert found["explore_only"] == 1 and found["backlog_only"] == 4
