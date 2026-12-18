"""A weekly run killed from outside (a restart, a logout) leaves its block in weekly_run.log with no end line. The
script's start line ends with its process id, so the status, the control status text and doctor tell a live run
from a dead one: a dead one reads `stopped (no end line)`, with the time of its last line and the fix. Temp folders
only."""

import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterator

import pytest

from zotwise.config import Config
from zotwise.control import status
from zotwise.control.text import status_lines
from zotwise.doctor import checks as c

REAL_POPEN = subprocess.Popen
FIX = "scripts/weekly_run.sh --now"


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "vault").mkdir()
    return Config(vault_root=tmp_path / "vault", data_dir=data)


@pytest.fixture(autouse=True)
def long_since_booted(monkeypatch: pytest.MonkeyPatch) -> None:
    # A test machine may have booted minutes ago (a fresh CI runner); these blocks started an hour or more back.
    from zotwise import waiting
    monkeypatch.setattr(waiting, "boot_time", lambda: datetime.now().timestamp() - 30 * 24 * 3600)


@pytest.fixture
def live_pid(monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    """A live process standing for the weekly script. These blocks began up to three days back, and a real run's
    process starts before its block's first line, so its start is read as four days ago; a process that started
    after its block is another one holding a reused id (tests/test_liveness_after_restart.py)."""
    from zotwise import waiting
    monkeypatch.setattr(subprocess, "Popen", REAL_POPEN)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    began = datetime.now().timestamp() - 4 * 24 * 3600
    real = waiting.process_start
    monkeypatch.setattr(waiting, "process_start", lambda pid: began if pid == proc.pid else real(pid))
    try:
        yield proc.pid
    finally:
        proc.kill()
        proc.wait(timeout=10)


def _at(minutes_ago: float) -> str:
    return (datetime.now() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _start(minutes_ago: float, pid: int = 0) -> str:
    """The weekly script's start line, as it writes it, ending with its process id when `pid` is given."""
    tail = f"; pid {pid}" if pid else ""
    return (f"{_at(minutes_ago)} start: weekly run (max papers 10; caps per step: ingest 5-hour 90%); usage 5-hour "
            f"3%, weekly 2%{tail}\n")


def _write(cfg: Config, text: str) -> None:
    (cfg.data_dir / "weekly_run.log").write_text(text)


def test_a_block_whose_process_is_gone_reads_stopped_with_its_last_line_and_the_fix(cfg: Config, dead_pid: int) -> None:
    last = _at(50)
    _write(cfg, _start(60, dead_pid) + f"{last} ingest: started\n")
    weekly = status.last_runs(cfg)["weekly"]
    assert weekly["state"] == "stopped" and weekly["outcome"] == "stopped (no end line)"
    assert weekly["ended"] is None and weekly["last_line_at"] == last and weekly["fix"] == FIX
    assert weekly["pid"] == dead_pid
    line = next(x for x in status_lines(status.snapshot(cfg, ["last_runs"])) if x.startswith("last scheduled ingest"))
    assert "stopped (no end line)" in line and last in line and FIX in line


def test_a_block_whose_process_lives_is_running(cfg: Config, live_pid: int) -> None:
    _write(cfg, _start(60, live_pid) + f"{_at(50)} ingest: started\n")
    weekly = status.last_runs(cfg)["weekly"]
    assert weekly["state"] == "running" and weekly["outcome"] is None and weekly["fix"] is None
    line = next(x for x in status_lines(status.snapshot(cfg, ["last_runs"])) if x.startswith("last scheduled ingest"))
    assert line.endswith("running") and "stopped" not in line


def test_a_live_runs_wait_still_reads_as_waiting_and_a_dead_runs_does_not(cfg: Config, live_pid: int, dead_pid: int) -> None:
    wait = f"{_at(10)} consolidate: wait 3600 s: 5-hour 95% >= 90%\n"
    _write(cfg, _start(60, live_pid) + wait)
    assert [w["run"] for w in status.last_runs(cfg)["waiting"]] == ["weekly run"]
    _write(cfg, _start(60, dead_pid) + wait)
    runs = status.last_runs(cfg)
    assert runs["waiting"] == [] and runs["weekly"]["state"] == "stopped"


def test_an_auto_run_wait_after_a_dead_weekly_block_is_not_the_weekly_runs(cfg: Config, dead_pid: int) -> None:
    _write(cfg, _start(60, dead_pid))
    (cfg.data_dir / "auto_run.log").write_text(f"{_at(5)} wait 3600 s: 5-hour 95% >= 90%\n")
    assert [w["run"] for w in status.last_runs(cfg)["waiting"]] == ["auto run"]


def test_a_block_with_no_pid_keeps_the_age_rule(cfg: Config) -> None:
    # Runs from before the script wrote its process id: young, it may still be going; past two days, stopped.
    _write(cfg, _start(60) + f"{_at(50)} ingest: started\n")
    weekly = status.last_runs(cfg)["weekly"]
    assert weekly["state"] == "unknown" and weekly["outcome"] is None and weekly["fix"] is None
    line = next(x for x in status_lines(status.snapshot(cfg, ["last_runs"])) if x.startswith("last scheduled ingest"))
    assert "running or stopped (no end line)" in line
    old_last = _at(3 * 24 * 60 - 10)
    _write(cfg, _start(3 * 24 * 60) + f"{old_last} ingest: started\n")
    weekly = status.last_runs(cfg)["weekly"]
    assert weekly["state"] == "stopped" and weekly["outcome"] == "stopped (no end line)"
    assert weekly["last_line_at"] == old_last and weekly["fix"] == FIX


def test_a_signalled_run_has_an_ordinary_end_line_and_the_fix(cfg: Config, dead_pid: int, tmp_path: Path) -> None:
    # Stopped by a signal (an unload, a logout, a stop from the app): it ended, but nothing resumes it, so the
    # status, its text and doctor all give the command that runs it again.
    _write(cfg, _start(60, dead_pid) + f"{_at(50)} end: stopped (SIGTERM)\n")
    weekly = status.last_runs(cfg)["weekly"]
    assert weekly["state"] == "ended" and weekly["outcome"] == "stopped (SIGTERM)" and weekly["fix"] == FIX
    line = next(x for x in status_lines(status.snapshot(cfg, ["last_runs"])) if "last scheduled ingest" in x)
    assert "stopped (SIGTERM)" in line and f"run {FIX}" in line, line
    found = c.weekly_run(cfg, _probes(tmp_path, alive=False))
    assert found.status == c.WARN and "stopped (SIGTERM)" in found.detail and found.fix == FIX, found


def test_a_completed_or_failed_run_has_no_fix(cfg: Config, dead_pid: int, tmp_path: Path) -> None:
    for end in ("completed", "failed", "stopped"):
        _write(cfg, _start(60, dead_pid) + f"{_at(50)} end: {end}\n")
        assert status.last_runs(cfg)["weekly"]["fix"] is None, end
        assert c.weekly_run(cfg, _probes(tmp_path, alive=False)).status == c.OK, end


def test_a_run_that_failed_at_a_step_reads_as_an_error_everywhere(cfg: Config, dead_pid: int, tmp_path: Path) -> None:
    # `end: failed (<step> exited N)`: the status gives the end line as the outcome and an error, its text shows
    # the line, and doctor reads a run that ended (no fix: running it again is not what a failure needs first).
    _write(cfg, _start(60, dead_pid) + f"{_at(55)} consolidate: failed (zotwise consolidate exited 1; see its run "
                                       f"log)\n{_at(50)} end: failed (consolidate exited 1)\n")
    weekly = status.last_runs(cfg)["weekly"]
    assert weekly["state"] == "ended" and weekly["outcome"] == "failed (consolidate exited 1)"
    assert (weekly["result"], weekly["result_why"], weekly["fix"]) == ("error", "consolidate exited 1", None)
    line = next(x for x in status_lines(status.snapshot(cfg, ["last_runs"])) if "last scheduled ingest" in x)
    assert line.endswith("failed (consolidate exited 1)"), line
    assert c.weekly_run(cfg, _probes(tmp_path, alive=False)).status == c.OK


def test_the_describe_block_says_how_a_dead_block_reads(cfg: Config) -> None:
    text = status.snapshot(cfg, ["last_runs"])["describe"]["last_runs.weekly"]
    assert "stopped (no end line)" in text and FIX in text


def _probes(tmp_path: Path, alive: bool) -> c.Probes:
    # A made-up pid: its start is not read, so whichever real process has that id now cannot change the answer.
    return c.Probes(alive=lambda pid: alive, started=lambda pid: None, home=tmp_path / "home")


def test_doctor_warns_of_a_weekly_run_that_stopped_without_its_end_line(cfg: Config, tmp_path: Path) -> None:
    last = _at(50)
    _write(cfg, _start(60, 4242) + f"{last} ingest: started\n")
    found = c.weekly_run(cfg, _probes(tmp_path, alive=False))
    assert found.status == c.WARN and found.name == "weekly run"
    assert "stopped (no end line)" in found.detail and last in found.detail and found.fix == FIX
    running = c.weekly_run(cfg, _probes(tmp_path, alive=True))
    assert running.status == c.OK and "running" in running.detail
    _write(cfg, _start(60, 4242) + f"{_at(50)} end: completed\n")
    assert c.weekly_run(cfg, _probes(tmp_path, alive=False)).status == c.OK


def test_a_block_started_before_the_machine_booted_reads_stopped_though_its_pid_is_in_use(
        cfg: Config, live_pid: int, monkeypatch: pytest.MonkeyPatch) -> None:
    # A restart killed the run, and a new process now holds its old pid.
    from zotwise import waiting
    _write(cfg, _start(60, live_pid) + f"{_at(50)} ingest: started\n")
    monkeypatch.setattr(waiting, "boot_time", lambda: datetime.now().timestamp() - 30 * 60)
    weekly = status.last_runs(cfg)["weekly"]
    assert weekly["state"] == "stopped" and weekly["outcome"] == "stopped (no end line)"
    # Booted before the run started: the pid is the run's.
    monkeypatch.setattr(waiting, "boot_time", lambda: datetime.now().timestamp() - 2 * 3600)
    assert status.last_runs(cfg)["weekly"]["state"] == "running"
    # No boot time to be had: the pid is followed.
    monkeypatch.setattr(waiting, "boot_time", lambda: None)
    assert status.last_runs(cfg)["weekly"]["state"] == "running"


def test_a_block_with_a_live_pid_is_running_whatever_its_age(cfg: Config, live_pid: int,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    from zotwise import waiting
    monkeypatch.setattr(waiting, "boot_time", lambda: datetime.now().timestamp() - 10 * 24 * 3600)
    _write(cfg, _start(3 * 24 * 60, live_pid) + f"{_at(60)} ingest: started\n")
    assert status.last_runs(cfg)["weekly"]["state"] == "running"


def test_the_boot_time_is_read_and_in_the_past() -> None:
    from zotwise.waiting import _read_boot_time
    found = _read_boot_time()
    if sys.platform in ("darwin", "linux"):
        assert found is not None and 0 < found < datetime.now().timestamp()


@pytest.mark.parametrize("pid", [0, -1, 2 ** 40])
def test_a_pid_that_cannot_be_a_process_is_not_alive(pid: int) -> None:
    from zotwise.lock import alive
    assert alive(pid) is False


def test_a_block_with_no_pid_started_before_the_last_boot_reads_stopped_at_once(
        cfg: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A run from before the script wrote its process id, killed by a restart an hour into it: a process never
    # outlives a boot, so it is stopped now, not "running or stopped" for two days.
    from zotwise import waiting
    last = _at(50)
    _write(cfg, _start(60) + f"{last} ingest: started\n")
    monkeypatch.setattr(waiting, "boot_time", lambda: datetime.now().timestamp() - 30 * 60)
    weekly = status.last_runs(cfg)["weekly"]
    assert weekly["state"] == "stopped" and weekly["outcome"] == "stopped (no end line)"
    assert weekly["last_line_at"] == last and weekly["fix"] == FIX
    line = next(x for x in status_lines(status.snapshot(cfg, ["last_runs"])) if x.startswith("last scheduled ingest"))
    assert "stopped (no end line)" in line and FIX in line and "running or stopped" not in line
    found = c.weekly_run(cfg, _probes(tmp_path, alive=True))
    assert found.status == c.WARN and found.fix == FIX and "stopped (no end line)" in found.detail
    # Nor does it claim an auto run's wait as the weekly run's.
    (cfg.data_dir / "auto_run.log").write_text(f"{_at(5)} wait 3600 s: 5-hour 95% >= 90%\n")
    assert [w["run"] for w in status.last_runs(cfg)["waiting"]] == ["auto run"]


def test_an_auto_run_wait_under_a_live_weekly_run_is_the_weekly_runs(cfg: Config, live_pid: int) -> None:
    # The weekly run's model steps run through the auto run, which logs its waits in its own file.
    _write(cfg, _start(60, live_pid) + f"{_at(50)} ingest: started\n")
    (cfg.data_dir / "auto_run.log").write_text(
        f"{_at(50)} start: ingest (5-hour max 90%)\n{_at(5)} wait 3600 s: 5-hour 95% >= 90%\n")
    assert [w["run"] for w in status.last_runs(cfg)["waiting"]] == ["weekly run"]


def test_a_weekly_run_stopped_by_ctrl_c_during_its_ingest_wait_is_not_waiting(cfg: Config, dead_pid: int) -> None:
    # Ctrl-C a moment after the auto run's wait line: both scripts write their end lines within the minute.
    _write(cfg, _start(60, dead_pid) + f"{_at(1)} end: stopped (SIGINT)\n")
    (cfg.data_dir / "auto_run.log").write_text(
        f"{_at(50)} start: ingest (5-hour max 90%)\n{_at(1)} wait 9000 s: 5-hour 95% >= 90%\n"
        f"{_at(1)} end: stopped (SIGINT)\n")
    assert status.last_runs(cfg)["waiting"] == []
