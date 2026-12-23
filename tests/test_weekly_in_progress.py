"""Whether a weekly run is in progress: the one question triage, the ask eval and the bench ask before they start
model work. It is read from the last block of weekly_run.log and the process its start line names, never from the
clock, so a run started by hand or late counts and one that ended early does not. Temp folders only."""

import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterator

import pytest

from zotwise import waiting

REAL_POPEN = subprocess.Popen


@pytest.fixture(autouse=True)
def long_since_booted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(waiting, "boot_time", lambda: datetime.now().timestamp() - 30 * 24 * 3600)


@pytest.fixture
def live_pid(monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    """A live process that reads as started four days ago, before every block here."""
    monkeypatch.setattr(subprocess, "Popen", REAL_POPEN)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    began, real = datetime.now().timestamp() - 4 * 24 * 3600, waiting.process_start
    monkeypatch.setattr(waiting, "process_start", lambda pid: began if pid == proc.pid else real(pid))
    try:
        yield proc.pid
    finally:
        proc.kill()
        proc.wait(timeout=10)


def _at(minutes_ago: float) -> str:
    return (datetime.now() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _start(minutes_ago: float, pid: int = 0) -> str:
    return f"{_at(minutes_ago)} start: weekly run (max papers 40); usage 5-hour 2%" + (f"; pid {pid}" if pid else "")


def _log(data: Path, *lines: str) -> None:
    (data / "weekly_run.log").write_text("".join(f"{x}\n" for x in lines))


def test_a_run_whose_process_lives_is_in_progress_with_its_start_and_pid(tmp_path: Path, live_pid: int) -> None:
    _log(tmp_path, _start(90, live_pid), f"{_at(60)} ingest: ok")
    found = waiting.weekly_in_progress(tmp_path)
    assert found is not None and found.pid == live_pid
    assert found.since is not None and abs(datetime.now().timestamp() - found.since - 90 * 60) < 5
    assert found.words == f"a weekly run is in progress (started {_at(90)[:16]}, pid {live_pid})"


def test_a_run_waiting_for_usage_holds_no_lock_and_still_counts(tmp_path: Path, live_pid: int) -> None:
    _log(tmp_path, _start(90, live_pid), f"{_at(10)} consolidate: wait 3600 s (pid {live_pid}): 5-hour 95% >= 90%")
    assert not list(tmp_path.glob("*.lock"))
    assert waiting.weekly_in_progress(tmp_path) is not None


@pytest.mark.parametrize("end", ["completed", "stopped", "stopped (SIGTERM)"])
def test_a_run_with_its_end_line_is_over_though_its_process_lives(tmp_path: Path, live_pid: int, end: str) -> None:
    _log(tmp_path, _start(90, live_pid), f"{_at(1)} end: {end}")
    assert waiting.weekly_in_progress(tmp_path) is None


def test_a_run_killed_by_a_restart_is_over(tmp_path: Path, live_pid: int, monkeypatch: pytest.MonkeyPatch) -> None:
    _log(tmp_path, _start(90, live_pid))
    monkeypatch.setattr(waiting, "boot_time", lambda: datetime.now().timestamp() - 60)
    assert waiting.weekly_in_progress(tmp_path) is None


def test_a_run_whose_process_id_was_handed_on_is_over(tmp_path: Path, live_pid: int,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    _log(tmp_path, _start(90, live_pid))
    monkeypatch.setattr(waiting, "process_start", lambda pid: datetime.now().timestamp() - 600)
    assert waiting.weekly_in_progress(tmp_path) is None


def test_a_start_line_with_no_process_id_counts_for_two_days(tmp_path: Path) -> None:
    _log(tmp_path, _start(47 * 60))
    found = waiting.weekly_in_progress(tmp_path)
    assert found is not None and found.pid is None and "pid" not in found.words
    _log(tmp_path, _start(49 * 60))
    assert waiting.weekly_in_progress(tmp_path) is None


def test_no_log_or_an_unreadable_one_is_no_run(tmp_path: Path) -> None:
    assert waiting.weekly_in_progress(tmp_path) is None
    (tmp_path / "weekly_run.log").mkdir()
    assert waiting.weekly_in_progress(tmp_path) is None


def test_only_the_last_run_counts(tmp_path: Path, live_pid: int) -> None:
    _log(tmp_path, _start(600, live_pid), _start(90, live_pid), f"{_at(5)} end: completed")
    assert waiting.weekly_in_progress(tmp_path) is None
