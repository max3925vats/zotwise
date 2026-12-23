"""Two runs can write to auto_run.log at once: the weekly run's steps, and a backlog triage that finishes its batch
and gives way. The backlog script's lines carry its process id, so each reader takes only the lines of the run it
reads, and the screens show both: the weekly run's own wait, and the backlog run as running while it gives way.
Temp folders only."""

import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest

from zotwise import auto_log, lock
from zotwise.config import Config
from zotwise.control import history, status
from zotwise.control.text import status_lines

REAL_POPEN = subprocess.Popen
HOLD = "hold (pid {pid}): a weekly run is in progress (started 2026-12-22 18:30, pid 77); waiting for it to end"


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "vault").mkdir()
    return Config(vault_root=tmp_path / "vault", data_dir=data)


@pytest.fixture(autouse=True)
def long_since_booted(monkeypatch: pytest.MonkeyPatch) -> None:
    from zotwise import waiting
    booted = datetime.now().timestamp() - 30 * 24 * 3600
    monkeypatch.setattr(waiting, "boot_time", lambda: booted)
    monkeypatch.setattr(lock, "boot_time", lambda: booted)


@pytest.fixture
def live_pid(monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    from zotwise import waiting
    monkeypatch.setattr(subprocess, "Popen", REAL_POPEN)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    began, real = datetime.now().timestamp() - 4 * 24 * 3600, lock.process_start
    for module in (lock, waiting):
        monkeypatch.setattr(module, "process_start", lambda pid: began if pid == proc.pid else real(pid))
    try:
        yield proc.pid
    finally:
        proc.kill()
        proc.wait(timeout=10)


@pytest.fixture
def dead_pid(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(subprocess, "Popen", REAL_POPEN)
    proc = subprocess.Popen([sys.executable, "-c", ""])
    proc.wait(timeout=10)
    return proc.pid


def _at(minutes_ago: float) -> str:
    return (datetime.now() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _backlog(pid: int, minutes_ago: float, text: str) -> str:
    return f"{_at(minutes_ago)} [pid {pid}] {text}"


def _write(cfg: Config, *lines: str) -> None:
    (cfg.data_dir / "auto_run.log").write_text("".join(f"{x}\n" for x in lines))


def _weekly_running(cfg: Config) -> None:
    # This test's own process stands for the weekly script; a young line with no id counts as well.
    (cfg.data_dir / "weekly_run.log").write_text(f"{_at(60)} start: weekly run\n")


def _giving_way(pid: int) -> List[str]:
    """A backlog batch under way as the weekly run's ingest starts and waits for usage; then it gives way."""
    return [_backlog(pid, 70, "start: discovery backlog triage -r subscription (batch 200, total unlimited)"),
            _backlog(pid, 69, "batch: running discovery backlog triage -r subscription --limit 200"),
            f"{_at(59)} start: ingest (total 40, 5-hour max 90%, weekly max 60%)",
            f"{_at(58)} wait 7200 s: 5-hour 95% >= 90%, sleeping until 21:12 EST",
            _backlog(pid, 50, "batch result: exit 0, limit: triaged 200 (200 in all), $0 ($0 in all); queue left 9"),
            _backlog(pid, 50, HOLD.format(pid=pid))]


def _batched(cfg: Config) -> Dict[str, Dict[str, Any]]:
    groups = history.runs_history(cfg)["groups"]
    return {r["command"].split(" -")[0]: r for g in groups if g["kind"] == "batched" for r in g["rows"]}


def test_a_backlog_run_giving_way_never_hides_the_weekly_runs_usage_wait(cfg: Config, live_pid: int) -> None:
    _weekly_running(cfg)
    _write(cfg, *_giving_way(live_pid))
    waits = {w["kind"]: w for w in status.last_runs(cfg)["waiting"]}
    assert waits["usage"]["run"] == "weekly run" and waits["usage"]["until"]
    assert waits["weekly_run"]["run"] == "auto run" and waits["weekly_run"]["until"] is None
    text = "\n".join(status_lines(status.snapshot(cfg, ["last_runs"])))
    assert "waiting for usage (weekly run): until " in text
    assert "waiting for the weekly run (auto run): a weekly run is in progress (started 2026-12-22 18:30" in text


def test_a_backlog_run_stopped_while_giving_way_does_not_end_the_weekly_runs_wait(cfg: Config, dead_pid: int) -> None:
    _weekly_running(cfg)
    _write(cfg, *_giving_way(dead_pid), _backlog(dead_pid, 40, "end: stopped (SIGTERM)"))
    assert [(w["run"], w["kind"]) for w in status.last_runs(cfg)["waiting"]] == [("weekly run", "usage")]


def test_a_backlog_run_giving_way_reads_as_running_while_its_process_lives(cfg: Config, live_pid: int) -> None:
    _weekly_running(cfg)
    _write(cfg, *_giving_way(live_pid)[:2], _backlog(live_pid, 50, HOLD.format(pid=live_pid)))
    auto = status.last_runs(cfg)["auto_run"]
    assert (auto["result"], auto["result_why"]) == ("running", "waiting for the weekly run")
    row = _batched(cfg)["discovery backlog triage"]
    assert (row["result"], row["result_why"]) == ("running", "waiting for the weekly run")


def test_one_killed_while_giving_way_reads_as_stopped(cfg: Config, dead_pid: int) -> None:
    _weekly_running(cfg)
    _write(cfg, *_giving_way(dead_pid)[:2], _backlog(dead_pid, 50, HOLD.format(pid=dead_pid)))
    assert status.last_runs(cfg)["auto_run"]["result"] == "stopped"
    assert status.last_runs(cfg)["waiting"] == []
    assert _batched(cfg)["discovery backlog triage"]["result"] == "stopped"


def test_each_run_keeps_its_own_lines_and_result(cfg: Config, live_pid: int) -> None:
    # The weekly run's ingest ends between the backlog's lines; then the backlog goes on and ends.
    _write(cfg, *_giving_way(live_pid), f"{_at(30)} done: exit 0 and nothing extracted; nothing due",
           _backlog(live_pid, 20, "hold over: the weekly run has ended; going on"),
           _backlog(live_pid, 10, "done: the window is done"))
    rows = _batched(cfg)
    assert (rows["ingest"]["result"], rows["ingest"]["result_why"]) == ("finished", "nothing extracted")
    assert rows["discovery backlog triage"]["result"] == "finished"
    assert "the window is done" in rows["discovery backlog triage"]["outcome"]
    # The newest start is the ingest's: the last batched run is that one, with its own last line.
    auto = status.last_runs(cfg)["auto_run"]
    assert auto["first"].startswith("start: ingest") and auto["last"].endswith("nothing due")


def test_the_weekly_runs_ingest_still_reads_as_running_when_a_backlog_run_starts_after_it(
        cfg: Config, live_pid: int) -> None:
    from zotwise.lock import lock_path
    _weekly_running(cfg)
    _write(cfg, f"{_at(59)} start: ingest (total 40)", f"{_at(59)} batch: running ingest --limit 10",
           _backlog(live_pid, 20, "start: discovery backlog triage -r subscription (batch 200)"),
           _backlog(live_pid, 20, HOLD.format(pid=live_pid)))
    lock_path(cfg.data_dir, "library").write_text(f"pid {os.getppid()} ingest run X\n")
    rows = _batched(cfg)
    assert rows["ingest"]["result"] == "running" and rows["discovery backlog triage"]["result"] == "running"


def test_a_backlog_runs_own_usage_wait_is_an_auto_runs(cfg: Config, live_pid: int) -> None:
    _write(cfg, _backlog(live_pid, 20, "start: discovery backlog triage -r subscription (batch 200)"),
           _backlog(live_pid, 10, f"wait 3600 s (pid {live_pid}): 5-hour 95% >= 90%, sleeping until x"))
    assert [(w["run"], w["kind"]) for w in status.last_runs(cfg)["waiting"]] == [("auto run", "usage")]
    # It went on after its wait: a line of its own ends it.
    with (cfg.data_dir / "auto_run.log").open("a") as fh:
        fh.write(_backlog(live_pid, 1, "batch: running discovery backlog triage --limit 200") + "\n")
    assert status.last_runs(cfg)["waiting"] == []


def test_lines_with_no_tag_read_as_one_run_after_another() -> None:
    lines = ["2026-12-01 10:00:00 start: ingest (total 4)", "2026-12-01 10:01:00 done: x",
             "2026-12-02 10:00:00 start: summaries (total 4)", "2026-12-02 10:01:00 stop: y"]
    assert [b.lines for b in auto_log.blocks(lines)] == [lines[:2], lines[2:]]
