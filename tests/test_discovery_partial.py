"""Runs where some feeds fail: a partial run is a good run. The window moves, each failed feed keeps its own
collected-through day, and a feed failing two runs in a row is named once."""

import argparse
import contextlib
import io
import json
from datetime import date, datetime, timedelta, timezone

from zotwise.discovery import command
from zotwise.discovery.backfill.harvest import first_weekly_start
from zotwise.discovery.collect import DATED_FEEDS, collected_through, feed_window
from zotwise.discovery.feeds import Window
from zotwise.discovery.fit.week import last_run
from zotwise.discovery.fit.weekly import _since_last_run
from zotwise.discovery.outcome import (feed_failures, feeds_outcome, good_run, run_outcome)
from zotwise.discovery.run import last_ok_start, window_for
from zotwise.discovery.store import open_store, set_state, store_path
from zotwise.discovery.sunday import hand_stop_next

from discovery_fakes import FakeWeb
from test_discovery_run import BUDGET, _crossref, _main, _no_waiting, _openalex, _setup  # noqa: F401  (autouse)

# Europe PMC refusing: a 400 fails the feed at once (a 5xx would fail it too, after the client's backoff).
EPMC_DOWN = {"api.crossref.org": _crossref, "api.openalex.org": _openalex, "www.ebi.ac.uk": lambda path, params: 400}


def _row(conn, run_id, start, outcome, kind="run"):
    conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 (run_id, kind, start, start, outcome, "{}"))
    conn.commit()


# The outcome words

def test_the_feeds_outcome_is_partial_when_some_fail_and_failed_only_when_all_do():
    assert feeds_outcome([], ["journal", "europepmc"]) == "ok"
    assert feeds_outcome(["europepmc"], ["journal", "europepmc"]) == "partial: europepmc"
    assert feeds_outcome(["journal", "europepmc"], ["journal", "europepmc"]) == "failed: journal, europepmc"
    assert good_run("ok") and good_run("partial: europepmc")
    assert not good_run("failed: europepmc") and not good_run("") and not good_run(None)


def test_a_partial_outcome_reads_feeds_partial_naming_the_failed_feed():
    parts = run_outcome("partial: europepmc", {"triage": {"triaged": 3, "due_after": 0}})
    assert parts["text"].startswith("feeds partial (europepmc failed) · triage done")
    assert run_outcome("failed: europepmc", {})["text"].startswith("feeds failed (europepmc)")


# A run where one feed fails

def test_one_feed_failing_is_a_partial_collect_that_exits_0(tmp_path, monkeypatch):
    cfg = _setup(tmp_path, monkeypatch, FakeWeb(EPMC_DOWN, headers={"api.openalex.org": BUDGET}))
    today = datetime.now(timezone.utc).date()
    code, text = _main(["run", "--collect-only", "--feeds", "journal,europepmc"])
    assert code == 0, text
    assert "Feeds: partial (europepmc failed)" in text
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT outcome FROM runs").fetchone()[0] == "partial: europepmc"
    # The finished feed moves to today; the failed one, with no day before, gets the window's start.
    assert collected_through(conn, "journal") == today
    assert collected_through(conn, "europepmc") == today - timedelta(days=14)
    conn.close()


def test_a_failed_feed_keeps_the_day_it_had(tmp_path, monkeypatch):
    cfg = _setup(tmp_path, monkeypatch, FakeWeb(EPMC_DOWN, headers={"api.openalex.org": BUDGET}))
    conn = open_store(store_path(cfg.data_dir))
    set_state(conn, "collected_through:europepmc", "2026-12-10")
    conn.commit()
    conn.close()
    assert _main(["run", "--collect-only", "--feeds", "journal,europepmc"])[0] == 0
    conn = open_store(store_path(cfg.data_dir))
    assert collected_through(conn, "europepmc") == date(2026, 12, 10)
    conn.close()


def test_every_feed_failing_is_failed_and_exits_1(tmp_path, monkeypatch):
    cfg = _setup(tmp_path, monkeypatch, FakeWeb(EPMC_DOWN, headers={"api.openalex.org": BUDGET}))
    code, text = _main(["run", "--collect-only", "--feeds", "europepmc"])
    assert code == 1
    assert "Feeds: failed: europepmc" in text
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT outcome FROM runs").fetchone()[0] == "failed: europepmc"
    conn.close()


def _real_run(cfg, run_id, feeds):
    args = argparse.Namespace(plan=False, collect_only=False, feeds=feeds, since=None, scheduled=False, run_id=run_id)
    items = json.loads((cfg.zotero_out_dir / "inventory.json").read_text())["items"]
    with contextlib.redirect_stderr(io.StringIO()):
        out = io.StringIO()
        code = command._run(cfg, items, args, out)
    return code, out.getvalue()


def test_a_partial_real_run_moves_the_window_and_a_failed_one_does_not(tmp_path, monkeypatch):
    from zotwise.discovery.sunday_usage import SundayTriage
    cfg = _setup(tmp_path, monkeypatch, FakeWeb(EPMC_DOWN, headers={"api.openalex.org": BUDGET}))
    # Triage stops at a cap, so the run ends with its feeds' row written and no model.
    monkeypatch.setattr(command, "sunday_triage",
                        lambda *a, **k: SundayTriage(3, "usage cap: 5-hour 91% over 90%", hand_stop=True))
    code, text = _real_run(cfg, "20261215T060000Z-discovery-run", "journal,europepmc")
    assert code == 3            # the triage stop's own code: the feeds part did not fail the run
    assert "the window moved" in text
    conn = open_store(store_path(cfg.data_dir))
    row = conn.execute("SELECT outcome, start FROM runs WHERE kind = 'run'").fetchone()
    assert row[0] == "partial: europepmc"
    started = datetime.fromisoformat(row[1])
    later = started.date() + timedelta(days=7)
    assert window_for(conn, later, 7).start == started.date() - timedelta(days=7)
    conn.close()
    # Every feed failing: the window stays where the partial run put it.
    _real_run(cfg, "20261222T060000Z-discovery-run", "europepmc")
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT outcome FROM runs WHERE run_id = '20261222T060000Z-discovery-run'"
                        ).fetchone()[0] == "failed: europepmc"
    assert last_ok_start(conn) == started
    conn.close()


# Every reader of the last good run

def test_each_reader_of_the_last_good_run_takes_a_partial_row(tmp_path):
    conn = open_store(store_path(tmp_path))
    _row(conn, "a", "2026-12-06T06:00:00+00:00", "ok")
    _row(conn, "b", "2026-12-13T06:00:00+00:00", "partial: europepmc")
    _row(conn, "c", "2026-12-17T06:00:00+00:00", "failed: europepmc, journal")
    _row(conn, "d", "2026-12-18T06:00:00+00:00", "ok", kind="dry_run")
    assert last_ok_start(conn) == datetime.fromisoformat("2026-12-13T06:00:00+00:00")
    assert window_for(conn, date(2026, 12, 20), 7).start == date(2026, 12, 6)
    assert _since_last_run(conn) == "2026-12-13T06:00:00+00:00"
    assert last_run(conn)["run_id"] == "b"
    conn.close()
    conn = open_store(store_path(tmp_path / "first"))
    _row(conn, "p", "2026-11-01T06:00:00+00:00", "partial: topic")
    _row(conn, "q", "2026-11-08T06:00:00+00:00", "ok")
    assert first_weekly_start(conn) == datetime.fromisoformat("2026-11-01T06:00:00+00:00")
    conn.close()


def test_the_hand_stop_line_says_the_window_moved_after_a_partial_run():
    assert "the window moved" in hand_stop_next("partial: europepmc")
    assert "the window did not move" in hand_stop_next("failed: europepmc")


# The alert feed keeps its own day

def test_scholar_alert_is_asked_from_its_own_day():
    assert "scholar_alert" in DATED_FEEDS


def test_scholar_alert_window_starts_at_its_day_less_the_overlap(tmp_path):
    conn = open_store(store_path(tmp_path))
    window = Window(date(2026, 12, 6), date(2026, 12, 20))
    set_state(conn, "collected_through:scholar_alert", "2026-12-17")
    assert feed_window(conn, "scholar_alert", window, 7, False).start == date(2026, 12, 10)
    conn.close()


def test_a_failed_feed_is_asked_from_its_own_day_even_before_the_moved_window(tmp_path):
    conn = open_store(store_path(tmp_path))
    window = Window(date(2026, 12, 10), date(2026, 12, 20))       # moved by a partial run on Dec 17
    set_state(conn, "collected_through:europepmc", "2026-12-04")
    set_state(conn, "feed_failures:europepmc", "1")
    assert feed_window(conn, "europepmc", window, 7, False).start == date(2026, 11, 27)
    # A feed that last finished with an old day (switched off, then on) stays within the window.
    set_state(conn, "collected_through:journal", "2026-11-01")
    set_state(conn, "feed_failures:journal", "0")
    assert feed_window(conn, "journal", window, 7, False).start == date(2026, 12, 10)
    conn.close()


def test_after_a_partial_real_run_the_failed_feed_is_asked_again_from_its_day(tmp_path, monkeypatch):
    from zotwise.discovery.sunday_usage import SundayTriage
    web = FakeWeb(EPMC_DOWN, headers={"api.openalex.org": BUDGET})
    cfg = _setup(tmp_path, monkeypatch, web)
    monkeypatch.setattr(command, "sunday_triage", lambda *a, **k: SundayTriage(3, "usage cap", hand_stop=True))
    today = datetime.now(timezone.utc).date()
    conn = open_store(store_path(cfg.data_dir))
    # A good run three weeks ago, so this run's window starts four weeks back.
    _row(conn, "old", (datetime.now(timezone.utc) - timedelta(days=21)).isoformat(), "ok")
    conn.close()
    _real_run(cfg, "20261215T060000Z-discovery-run", "journal,europepmc")
    conn = open_store(store_path(cfg.data_dir))
    assert collected_through(conn, "europepmc") == today - timedelta(days=28)
    later = window_for(conn, today + timedelta(days=7), 7)
    assert later.start == today - timedelta(days=7)                   # the window moved
    assert feed_window(conn, "europepmc", later, 7, False).start == today - timedelta(days=35)
    assert feed_window(conn, "journal", later, 7, False).start == today - timedelta(days=7)
    conn.close()


# The failure count per feed

def test_feed_failures_count_up_reset_and_name_the_feed_once_at_two(tmp_path, monkeypatch):
    cfg = _setup(tmp_path, monkeypatch, FakeWeb(EPMC_DOWN, headers={"api.openalex.org": BUDGET}))

    def newest_counts():
        conn = open_store(store_path(cfg.data_dir))
        try:
            row = conn.execute("SELECT counts FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
            return json.loads(row[0]), feed_failures(conn, "europepmc"), feed_failures(conn, "journal")
        finally:
            conn.close()
    _, text = _main(["run", "--collect-only", "--feeds", "journal,europepmc"])
    counts, epmc, journal = newest_counts()
    assert (epmc, journal) == (1, 0) and "failing_twice" not in counts
    _, text = _main(["run", "--collect-only", "--feeds", "journal,europepmc"])
    counts, epmc, _ = newest_counts()
    through = (datetime.now(timezone.utc).date() - timedelta(days=14)).isoformat()
    assert epmc == 2 and counts["failing_twice"] == [{"feed": "europepmc", "through": through}]
    assert f"europepmc failed 2 runs in a row; collected through {through}" in text
    _main(["run", "--collect-only", "--feeds", "journal,europepmc"])
    counts, epmc, _ = newest_counts()
    assert epmc == 3 and "failing_twice" not in counts       # once, at exactly 2
    monkeypatch.setitem(EPMC_DOWN, "www.ebi.ac.uk",
                        lambda path, params: {"resultList": {"result": []}, "nextCursorMark": "*"})
    _setup_web = FakeWeb(EPMC_DOWN, headers={"api.openalex.org": BUDGET})
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _setup_web)
    assert _main(["run", "--collect-only", "--feeds", "journal,europepmc"])[0] == 0
    assert newest_counts()[1] == 0
