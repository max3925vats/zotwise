"""A scheduled run waiting for the 5-hour usage window holds no lock, so the locks alone would show nothing running.
The status reads the wait from the run's own log: its waiting line, while that is the log's last and its time has
not run out. Then the status, the control status text and a discovery run's outcome say it waits, never idle or
stopped. Temp folders only."""

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from zotwise.config import Config
from zotwise.control import status
from zotwise.control.text import status_lines
from zotwise.discovery.store import open_store, store_path


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "vault").mkdir()
    return Config(vault_root=tmp_path / "vault", data_dir=data)


def _at(minutes_ago: float) -> str:
    """A log line's local time stamp, `minutes_ago` before now."""
    return (datetime.now() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _waits(cfg: Config) -> list:
    return status.last_runs(cfg)["waiting"]


def _text(cfg: Config) -> str:
    return "\n".join(status_lines(status.snapshot(cfg, ["locks", "jobs", "last_runs"])))


def test_the_weekly_run_waiting_before_consolidate_is_waiting_for_usage(cfg: Config) -> None:
    (cfg.data_dir / "weekly_run.log").write_text(
        f"{_at(90)} start: weekly run\n{_at(80)} ingest: ok\n"
        f"{_at(10)} consolidate: wait 3600 s: 5-hour 95% >= 90%, sleeping until 21:12 EST\n")
    waits = _waits(cfg)
    assert [w["run"] for w in waits] == ["weekly run"]
    assert waits[0]["message"] == "5-hour 95% >= 90%, sleeping until 21:12 EST" and waits[0]["until"]
    text = _text(cfg)
    assert "waiting for usage (weekly run)" in text and "locks: free" in text
    assert waits[0]["kind"] == "usage"


def test_the_weekly_scripts_own_lock_wait_reads_as_waiting_for_a_lock(cfg: Config) -> None:
    # The line scripts/weekly_run.sh writes while another run holds the library lock: the run is waiting, not idle.
    (cfg.data_dir / "weekly_run.log").write_text(
        f"{_at(30)} start: weekly run\n"
        f"{_at(5)} wait: the library lock is held (pid 4242 ingest); waited 25 of 120 minutes\n")
    waits = _waits(cfg)
    assert [(w["run"], w["kind"]) for w in waits] == [("weekly run", "lock")], waits
    assert waits[0]["message"] == "the library lock is held (pid 4242 ingest)" and waits[0]["until"]
    assert "waiting for a lock (weekly run)" in _text(cfg)
    # Past the 2-hour wait with nothing after it, the run gave up or was killed: not waiting.
    (cfg.data_dir / "weekly_run.log").write_text(
        f"{_at(300)} start: weekly run\n"
        f"{_at(200)} wait: the library lock is held (pid 4242 ingest); waited 115 of 120 minutes\n")
    assert _waits(cfg) == []


def test_the_weekly_lock_wait_line_is_the_one_the_script_writes() -> None:
    # The status reads the script's own line: the two stay joined.
    from zotwise.config import REPO_ROOT
    script = (REPO_ROOT / "scripts" / "weekly_run.sh").read_text()
    assert 'say "wait: the $L_name is held ($L_holder); waited $(( waited / 60 )) of 120 minutes"' in script


def test_the_weekly_runs_ingest_step_waits_in_the_auto_run_log(cfg: Config) -> None:
    (cfg.data_dir / "weekly_run.log").write_text(f"{_at(30)} start: weekly run\n")
    (cfg.data_dir / "auto_run.log").write_text(
        f"{_at(29)} start: ingest (5-hour max 90%)\n{_at(5)} wait 1800 s: 5-hour 92% >= 90%, sleeping until x\n")
    assert [w["run"] for w in _waits(cfg)] == ["weekly run"]


def test_an_auto_run_on_its_own_waiting_is_named_as_such(cfg: Config) -> None:
    (cfg.data_dir / "weekly_run.log").write_text(f"{_at(3000)} start: weekly run\n{_at(2900)} end: completed\n")
    (cfg.data_dir / "auto_run.log").write_text(f"{_at(5)} wait 1800 s: 5-hour 92% >= 90%, sleeping until x\n")
    assert [w["run"] for w in _waits(cfg)] == ["auto run"]
    assert "waiting for usage (auto run)" in _text(cfg)


def test_a_weekly_run_killed_without_its_end_line_does_not_claim_later_auto_run_waits(cfg: Config) -> None:
    # Killed three days ago before its end line: its block stays open in the log, but no weekly run lasts that long.
    (cfg.data_dir / "weekly_run.log").write_text(f"{_at(3 * 24 * 60)} start: weekly run\n")
    (cfg.data_dir / "auto_run.log").write_text(f"{_at(5)} wait 1800 s: 5-hour 92% >= 90%, sleeping until x\n")
    assert [w["run"] for w in _waits(cfg)] == ["auto run"]


def test_a_wait_that_ran_out_or_was_followed_by_more_work_is_not_waiting(cfg: Config) -> None:
    log = cfg.data_dir / "weekly_run.log"
    # The run was killed during its wait long ago: the wait's own time has run out.
    log.write_text(f"{_at(300)} start: weekly run\n{_at(200)} consolidate: wait 600 s: 5-hour 95% >= 90%\n")
    assert _waits(cfg) == []
    # The wait ended and the run went on.
    log.write_text(f"{_at(30)} start: weekly run\n{_at(20)} consolidate: wait 3600 s: 5-hour 95% >= 90%\n"
                   f"{_at(2)} consolidate: ok\n")
    assert _waits(cfg) == []
    assert "waiting for usage" not in _text(cfg)


def _discovery_run(cfg: Config, run_id: str) -> None:
    conn = open_store(store_path(cfg.data_dir))
    try:
        start = (datetime.now().astimezone() - timedelta(hours=1)).isoformat()
        conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                     (run_id, "run", start, None, "ok", json.dumps({"total": {}})))
        conn.commit()
    finally:
        conn.close()


def test_the_discovery_run_waiting_for_usage_holds_no_lock_and_is_not_finished_not_stopped(cfg: Config) -> None:
    run_id = "20261214T110000Z-discovery-run"
    _discovery_run(cfg, run_id)
    logs = cfg.data_dir / "logs" / "runs"
    logs.mkdir(parents=True)
    # The run's own log, as its console writes it: the waiting line, then the line about letting go of the locks.
    (logs / f"{run_id}.log").write_text(
        f"{_at(20)},100 INFO zotwise.run: Triage caps: 5-hour max 90%, weekly max 60%, max wait 6 h\n"
        f"{_at(10)},200 INFO zotwise.run: wait 3600 s: 5-hour 90% >= 90%, sleeping until 11:12 EST\n"
        f"{_at(10)},201 INFO zotwise.run: Both locks are let go while waiting; they are taken again before "
        "triage goes on\n")
    runs = status.last_runs(cfg)
    assert [w["run"] for w in runs["waiting"]] == ["discovery run"]
    assert runs["sunday"]["parts"]["text"] == "feeds ok · triage not finished · no note"
    assert "waiting for usage (discovery run)" in _text(cfg)


def test_the_describe_block_says_what_waiting_means_and_that_a_stopped_weekly_run_may_have_a_note(
        cfg: Config) -> None:
    describe = status.snapshot(cfg, ["last_runs", "notes"])["describe"]
    assert "holds no lock" in describe["last_runs.waiting"]
    # The weekly script writes its note on a stopped run too, so the screens must not say otherwise.
    assert "a stopped run writes no note" not in describe["last_runs.weekly"]
    assert "may still have a note" in describe["last_runs.weekly"]
    assert "(stopped, or still running)" not in describe["notes.weekly"]
    assert "stopped" in describe["last_runs.sunday"] and "holds its lock" in describe["last_runs.sunday"]


def test_the_backlog_scripts_wait_for_the_weekly_window_is_not_a_wait_for_usage(cfg: Config) -> None:
    (cfg.data_dir / "auto_run.log").write_text(
        f"{_at(5)} wait 1800 s: the weekly run's usage window (Tue 18:00 to Wed 06:30) is kept free; it ends x\n")
    assert _waits(cfg) == []


def test_a_discovery_run_still_fetching_its_feeds_is_the_last_run_not_the_one_before(cfg: Config) -> None:
    # A real run writes its `runs` row only when its feeds end; until then it holds the discovery lock, and the
    # status, the app and a chat name it, as discovery status does, never the previous run.
    import os
    from zotwise.lock import lock_path
    _discovery_run(cfg, "20261207T110000Z-discovery-run")
    lock_path(cfg.data_dir, "discovery").write_text(f"pid {os.getppid()} discovery run 20261214T110000Z-discovery-run\n")
    sunday = status.last_runs(cfg)["sunday"]
    assert sunday["run_id"] == "20261214T110000Z-discovery-run"
    assert sunday["parts"]["text"] == "feeds running · triage not started · no note"
    assert sunday["note"] is None and sunday["outcome"] == "" and sunday["started"].startswith("2026-12-14T11:00")
    assert sunday["log"].endswith("20261214T110000Z-discovery-run.log")
    assert "feeds running" in _text(cfg)
    # A collect-only run holding the lock is not a real run: the newest row is still the last run.
    lock_path(cfg.data_dir, "discovery").write_text(
        f"pid {os.getppid()} discovery run 20261214T020000Z-discovery-collect\n")
    assert status.last_runs(cfg)["sunday"]["run_id"] == "20261207T110000Z-discovery-run"
