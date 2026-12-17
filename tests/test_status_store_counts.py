"""The corpus card's numbers in the status snapshot: the weekly run's paper cap and the snapshot's library version,
the three triage piles (weekly, look-back, backlog) each by the selection its own triage uses, the store's make-up
and its file size, all read without writing the store. Temp folders and fake stores only."""

import json
import os
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Dict, List, Set, Tuple

import pytest

from zotwise.config import Config
from zotwise.control import status
from zotwise.discovery.backlog import windows as W
from zotwise.discovery.bars import active_model
from zotwise.discovery.explore.tables import ensure as ensure_explore
from zotwise.discovery.explore.triage import triage_skip
from zotwise.discovery.store import open_store, open_store_readonly, store_path
from zotwise.discovery.triage.inputs import due_rows, prompt_hash
from zotwise.discovery.triage.subscription import TRIAGE_SKILL_DIR, skill_version
from zotwise.experiment.plan import skill_hash
from zotwise.weekly_settings import WeeklyRun

from test_discovery_backfill_triage import _seed as backfill_seed
from test_discovery_backlog_triage import _seed as alert_seed
from triage_fakes import VERSION, add_candidates, make_config

LOOKBACK = "Look-back, Nov to Dec 2026"


def _piles(tmp_path: Path) -> Tuple[Config, Dict[str, List[int]]]:
    """A store with every pile: weekly papers (two of them held for the look-back's explore run), Scholar Alert
    backlog papers and backfill papers, with one of each kind the backlog's triage leaves out: below the bar,
    triaged, cut, in an open backlog batch, in a pending Batch API batch and in the library."""
    cfg = make_config(tmp_path, discovery_cuts=["language"])
    weekly = add_candidates(cfg, 5, below=(4,))
    alerts = alert_seed(cfg, 9, below_bar=(1,), in_library=(8,))
    fills = backfill_seed(cfg, 3, start=100)
    conn = open_store(store_path(cfg.data_dir))
    ensure_explore(conn)
    conn.execute("INSERT INTO explore_runs (name, target, created_at, years, options, counts) "
                 "VALUES (?, 'recent:60', '2026-12-01', 5, '{}', '{}')", (LOOKBACK,))
    conn.executemany("INSERT INTO held_for_explore (cand_id, reason, held_at) VALUES (?, 'lookback', 't')",
                     [(weekly[0],), (weekly[1],)])
    conn.executemany("INSERT INTO explore_papers (name, cand_id, seed_doi, source, dropped) VALUES (?,?,?,?,?)",
                     [(LOOKBACK, weekly[0], "s", "citers", None), (LOOKBACK, weekly[1], "s", "citers", None)])
    conn.execute("INSERT INTO triage (cand_id, prompt_hash, verdict, reason, hubs, model, mode, time) "
                 "VALUES (?, 'p', 'not', 'r', '[]', 'm', 'subscription', 't')", (alerts[2],))
    conn.execute("UPDATE candidates SET language = 'de' WHERE cand_id = ?", (alerts[3],))
    conn.execute("INSERT INTO backlog_windows (window_id, date_from, date_to, status, source) "
                 "VALUES (1, '2026-03-01', '2026-03-31', 'open', 'alerts')")
    conn.execute("INSERT INTO backlog_batches (batch_no, window_id, kind, model_version, size) "
                 "VALUES (1, 1, 'ranked', ?, 1)", (VERSION,))
    conn.execute("INSERT INTO backlog_members (batch_no, cand_id, rank) VALUES (1, ?, 1)", (alerts[4],))
    conn.execute("INSERT INTO triage_batches (batch_id, run_id, purpose, status, cand_ids, submitted_at) "
                 "VALUES ('b1', 'r', 'triage', 'submitted', ?, 't')", (json.dumps([alerts[5]]),))
    conn.commit()
    conn.close()
    return cfg, {"weekly": weekly, "alerts": alerts, "fills": fills}


def _section(cfg: Config) -> Dict:
    return status.discovery(cfg)


def _queue_ids(cfg: Config) -> Tuple[Set[int], Set[int], Set[int]]:
    """The three piles' own selections, called as their triage calls them: the weekly triage's due rows, the
    explore triage's rows for the look-back run, and the backlog and backfill triage's window queue over every
    alert date and every month, under the bar in use, above it."""
    conn = open_store_readonly(store_path(cfg.data_dir))
    assert conn is not None
    try:
        version = active_model(conn, cfg).model_version
        phash = prompt_hash(skill_hash(TRIAGE_SKILL_DIR), skill_version(TRIAGE_SKILL_DIR))
        skip = triage_skip(cfg, conn)
        weekly = {int(r["cand_id"]) for r in due_rows(conn, version, phash, skip)}
        from zotwise.discovery.explore.triage import explore_rows
        look = {int(r["cand_id"]) for r in explore_rows(conn, LOOKBACK, version, phash, skip)}
        backlog: Set[int] = set()
        for source in (W.ALERTS, W.BACKFILL):
            whole = W.Window(0, "0001-01-01", "9999-12-31", W.OPEN, source=source)
            backlog |= {int(r["cand_id"]) for r in W.queue(conn, whole, version, phash, skip) if r["above_bar"]}
        return weekly, look, backlog
    finally:
        conn.close()


def test_the_three_piles_are_each_their_own_triages_selection_and_never_overlap(tmp_path: Path) -> None:
    cfg, ids = _piles(tmp_path)
    got = _section(cfg)
    weekly, look, backlog = _queue_ids(cfg)
    assert got["waiting_for_triage"] == len(weekly) == 2
    assert got["lookback_to_triage"] == len(look) == 2
    # Alerts: 9 less below the bar, triaged, cut, in an open batch, in a pending batch and in the library; and the
    # three backfill papers.
    assert got["backlog_to_triage"] == len(backlog) == 3 + 3
    assert backlog == {ids["alerts"][i] for i in (0, 6, 7)} | set(ids["fills"])
    assert not (weekly & look) and not (weekly & backlog) and not (look & backlog)


def test_backlog_to_triage_counts_above_the_bar_in_use_not_a_windows_older_version(tmp_path: Path) -> None:
    cfg, ids = _piles(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    # A newer cold bar under which only the first alert paper is above: the bar in use moves, and so does the count.
    conn.execute("INSERT INTO bars (model_version, kind, bar_title_abstract, bar_title_only, n_title_abstract, "
                 "n_title_only, computed_at) VALUES ('cold-newer', 'cold', 0.5, 0.4, 10, 10, '2099-01-01')")
    conn.executemany("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                     "VALUES (?, 'cold-newer', '{}', ?, ?, '2099-01-01')",
                     [(c, 0.9 if c == ids["alerts"][0] else 0.1, int(c == ids["alerts"][0]))
                      for c in ids["alerts"] + ids["fills"]])
    conn.commit()
    conn.close()
    assert active_model(open_store_readonly(store_path(cfg.data_dir)), cfg).model_version == "cold-newer"
    assert _section(cfg)["backlog_to_triage"] == 1


def test_lookback_to_triage_is_the_held_runs_own_count_and_zero_without_one(tmp_path: Path) -> None:
    cfg, _ = _piles(tmp_path)
    got = _section(cfg)
    run = next(r for r in got["explore_runs"] if r["name"] == got["held_explore_run"])
    assert got["lookback_to_triage"] == run["to_triage"] == 2
    bare = make_config(tmp_path / "bare")
    add_candidates(bare, 2)
    assert _section(bare)["lookback_to_triage"] == 0


def test_the_store_line_counts_where_papers_came_from(tmp_path: Path) -> None:
    cfg, ids = _piles(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    conn.execute("UPDATE candidates SET slimmed_at = 't' WHERE cand_id = ?", (ids["weekly"][4],))
    conn.commit()
    conn.close()
    got = _section(cfg)
    store = got["store"]
    assert store["total"] == got["candidates"] == 5 + 9 + 3
    # Weekly: a weekly sighting, outside the library, not held, not a seen record, not cut: weekly 2 and 3.
    assert store["weekly"] == 2
    assert store["backlog_only"] == got["backlog_only"]
    assert store["lookback"] == got["held_out_of_weekly"] == 2
    assert store["slimmed"] == 1


def test_the_store_file_size_and_free_space_come_from_its_page_counts(tmp_path: Path) -> None:
    cfg, _ = _piles(tmp_path)
    path = store_path(cfg.data_dir)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE filler (x BLOB)")
    conn.executemany("INSERT INTO filler VALUES (?)", [(os.urandom(4096),) for _ in range(400)])
    conn.commit()
    conn.execute("DROP TABLE filler")
    conn.commit()
    pages, free, size = (conn.execute(f"PRAGMA {p}").fetchone()[0] for p in ("page_count", "freelist_count",
                                                                              "page_size"))
    conn.close()
    got = _section(cfg)
    assert got["store_file_mb"] == round(pages * size / 1e6, 1)
    assert got["free_inside_mb"] == round(free * size / 1e6, 1) > 1


def test_status_never_opens_the_store_read_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, _ = _piles(tmp_path)
    import zotwise.discovery.store as store_mod
    monkeypatch.setattr(store_mod, "open_store", lambda *a, **k: pytest.fail("status opened the store to write"))
    real = sqlite3.connect
    modes: List[str] = []

    def spy(target, *a, **k):
        modes.append(str(target))
        return real(target, *a, **k)
    monkeypatch.setattr(sqlite3, "connect", spy)
    got = _section(cfg)
    assert got["backlog_to_triage"] == 6
    opened = [m for m in modes if "discovery.sqlite" in m]
    assert opened and all("mode=ro" in m for m in opened)


def test_the_store_line_reads_a_store_from_before_the_seen_records(tmp_path: Path) -> None:
    cfg, _ = _piles(tmp_path)
    conn = sqlite3.connect(store_path(cfg.data_dir))
    conn.execute("ALTER TABLE candidates DROP COLUMN slimmed_at")
    conn.commit()
    conn.close()
    ro = open_store_readonly(store_path(cfg.data_dir))
    try:
        from zotwise.discovery.store import slimmed
        assert slimmed(ro) == set()
        assert status._weekly_papers(ro, set(), set()) == 3      # five weekly papers, two of them held
    finally:
        ro.close()


def test_no_store_gives_zeros_and_no_triage_numbers(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    got = _section(cfg)
    assert got["lookback_to_triage"] == 0 and got["backlog_to_triage"] is None
    assert got["store"] == {"total": 0, "weekly": 0, "backlog_only": 0, "lookback": 0, "slimmed": 0}
    assert got["store_file_mb"] is None and got["free_inside_mb"] is None


def test_corpus_gives_the_weekly_runs_paper_cap_and_the_snapshots_library_version(tmp_path: Path,
                                                                                  monkeypatch) -> None:
    cfg = replace(make_config(tmp_path), weekly_run=WeeklyRun(max_papers=25))
    monkeypatch.setattr(status, "_state", lambda _cfg: None)
    papers = status.corpus(cfg)["papers"]
    assert papers["weekly_max_papers"] == 25 and papers["inventory_version"] is None
    cfg.zotero_out_dir.mkdir(parents=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"library_version": 4812, "items": []}))
    assert status.corpus(cfg)["papers"]["inventory_version"] == 4812


def test_each_new_field_has_its_describe_entry() -> None:
    from zotwise.control.describe import DESCRIBE
    for key in ("corpus.papers.weekly_max_papers", "corpus.papers.inventory_version", "discovery.lookback_to_triage",
                "discovery.backlog_to_triage", "discovery.store", "discovery.store_file_mb",
                "discovery.free_inside_mb"):
        assert key in DESCRIBE, key
    # The three piles are never added up: each one's entry says so.
    for key in ("discovery.lookback_to_triage", "discovery.backlog_to_triage"):
        assert "never added" in DESCRIBE[key], key
