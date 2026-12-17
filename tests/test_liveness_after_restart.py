"""A process id names a run only while the process that wrote it lives. After a restart, or when the id is handed
to a new process, the id can be alive though the run is long gone: a lock, a `.wanted` line, a weekly block or a
usage wait written before the last boot, or before the process now holding the id started, is a dead run's.

Real processes this test starts (a sleeping child), each killed and reaped in teardown; the boot time is set by
the test. Temp folders only."""

import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterator

import pytest

from zotwise import lock, waiting
from zotwise.config import Config
from zotwise.control import status
from zotwise.discovery.store import open_store, store_path
from zotwise.doctor import checks as c
from zotwise.lock import held_by, lock_path, waiters, wanted_path

from conftest import _POPEN_FOR_PIDS

pytestmark = pytest.mark.timeout(60)

RUN_ID = "20261214T110000Z-discovery-run"


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "vault").mkdir()
    return Config(vault_root=tmp_path / "vault", data_dir=data)


@pytest.fixture
def live_pid() -> Iterator[int]:
    """A live process this test started, in its own group, killed with its group at the end."""
    proc = _POPEN_FOR_PIDS([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        yield proc.pid
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=10)


def _booted_after(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The machine booted after `path` was written: whatever process holds its id now is not its writer."""
    booted = path.stat().st_mtime + 60
    monkeypatch.setattr(lock, "boot_time", lambda: booted)
    monkeypatch.setattr(waiting, "boot_time", lambda: booted)
    monkeypatch.setattr(c, "boot_time", lambda: booted)


def _older(path: Path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then))


def _at(minutes_ago: float) -> str:
    return (datetime.now() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")


# ---- locks --------------------------------------------------------------------------------------------------------

def test_a_lock_written_before_the_last_boot_is_free_though_its_pid_is_alive(
        cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    path = lock_path(cfg.data_dir, "library")
    path.write_text(f"pid {os.getppid()} zotwise ingest\n")
    assert held_by(path) == f"pid {os.getppid()} zotwise ingest"
    _booted_after(path, monkeypatch)
    assert held_by(path) is None
    # Taking the lock agrees with the screens: the dead run's file is cleared, never waited on.
    said = []
    with lock.lock(path, "zotwise db build", notify=said.append):
        assert path.read_text().startswith(f"pid {os.getpid()} ")
    assert said and "no longer running" in said[0]


def test_a_lock_whose_pid_now_names_a_later_process_is_free(cfg: Config, live_pid: int) -> None:
    # Killed without a restart (kill -9), and its id handed to a process that started after the lock was taken.
    path = lock_path(cfg.data_dir, "discovery")
    path.write_text(f"pid {live_pid} discovery run {RUN_ID}\n")
    assert held_by(path) is not None
    _older(path, 3600)
    assert held_by(path) is None


def test_a_wanted_line_written_before_the_last_boot_is_no_waiter(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    wanted = wanted_path(lock_path(cfg.data_dir, "library"))
    wanted.write_text(f"pid {os.getppid()} discovery run {RUN_ID}\n")
    assert waiters(cfg.data_dir, "library") == [f"pid {os.getppid()} discovery run {RUN_ID}"]
    _booted_after(wanted, monkeypatch)
    assert waiters(cfg.data_dir, "library") == []


# ---- the discovery run --------------------------------------------------------------------------------------------

def _start_row(cfg: Config) -> None:
    conn = open_store(store_path(cfg.data_dir))
    try:
        conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                     (RUN_ID, "run", "2026-12-14T11:00:00+00:00", None, "", "{}"))
        conn.commit()
    finally:
        conn.close()


def test_a_discovery_run_whose_lock_predates_the_boot_reads_stopped_not_running(
        cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    # The run wrote its start row and took its lock; a restart killed it, and its pid now names a live process.
    _start_row(cfg)
    path = lock_path(cfg.data_dir, "discovery")
    path.write_text(f"pid {os.getppid()} discovery run {RUN_ID}\n")
    assert waiting.discovery_run_live(cfg.data_dir, RUN_ID, time.time())
    assert status.last_runs(cfg)["sunday"]["parts"]["text"].startswith("feeds running")
    _booted_after(path, monkeypatch)
    assert not waiting.discovery_run_live(cfg.data_dir, RUN_ID, time.time())
    assert status.last_runs(cfg)["sunday"]["parts"]["text"].startswith("stopped before the feeds finished")


def test_a_discovery_run_with_no_row_whose_lock_predates_the_boot_is_not_fetching(
        cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    from zotwise.discovery.status import fetching_run
    open_store(store_path(cfg.data_dir)).close()
    path = lock_path(cfg.data_dir, "discovery")
    path.write_text(f"pid {os.getppid()} discovery run {RUN_ID}\n")
    conn = open_store(store_path(cfg.data_dir))
    try:
        assert fetching_run(conn, cfg.data_dir) is not None
        _booted_after(path, monkeypatch)
        assert fetching_run(conn, cfg.data_dir) is None
    finally:
        conn.close()


# ---- the weekly block ---------------------------------------------------------------------------------------------

def test_a_weekly_block_whose_pid_now_names_a_later_process_reads_stopped(
        cfg: Config, live_pid: int, monkeypatch: pytest.MonkeyPatch) -> None:
    # The run was killed hard an hour ago with no restart, and its id is now a process that started since.
    monkeypatch.setattr(waiting, "boot_time", lambda: time.time() - 30 * 24 * 3600)
    (cfg.data_dir / "weekly_run.log").write_text(
        f"{_at(60)} start: weekly run (max papers 10); pid {live_pid}\n{_at(50)} ingest: started\n")
    weekly = status.last_runs(cfg)["weekly"]
    assert weekly["state"] == "stopped" and weekly["fix"] == waiting.WEEKLY_FIX
    # The block written as the process started: running.
    (cfg.data_dir / "weekly_run.log").write_text(
        f"{_at(0)} start: weekly run (max papers 10); pid {live_pid}\n")
    assert status.last_runs(cfg)["weekly"]["state"] == "running"


# ---- doctor -------------------------------------------------------------------------------------------------------

def test_doctor_warns_of_a_lock_left_before_the_last_boot(cfg: Config, tmp_path: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    path = lock_path(cfg.data_dir, "library")
    path.write_text(f"pid {os.getppid()} zotwise ingest\n")
    probes = c.Probes(home=tmp_path / "home")
    assert c.stale_locks(cfg.data_dir, probes)[0].status == c.OK
    _booted_after(path, monkeypatch)
    found = c.stale_locks(cfg.data_dir, probes)
    assert found[0].status == c.WARN and "gone" in found[0].detail


# ---- usage waits --------------------------------------------------------------------------------------------------

def test_a_usage_wait_whose_process_is_gone_is_over_at_once(cfg: Config, dead_pid: int, live_pid: int,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(waiting, "boot_time", lambda: time.time() - 30 * 24 * 3600)
    log = cfg.data_dir / "auto_run.log"
    log.write_text(f"{_at(0)} wait 3000 s (pid {live_pid}): 5-hour 92% >= 90%, sleeping until x\n")
    waits = status.last_runs(cfg)["waiting"]
    assert [(w["run"], w["message"]) for w in waits] == [("auto run", "5-hour 92% >= 90%, sleeping until x")]
    # Killed during its wait with no end line (kill -9): over now, not at the wait's end.
    log.write_text(f"{_at(0)} wait 3000 s (pid {dead_pid}): 5-hour 92% >= 90%, sleeping until x\n")
    assert status.last_runs(cfg)["waiting"] == []
    # Its id since handed to a process that started after the wait began.
    log.write_text(f"{_at(10)} wait 3000 s (pid {live_pid}): 5-hour 92% >= 90%, sleeping until x\n")
    assert status.last_runs(cfg)["waiting"] == []
    # The line from before waits named their process still reads as before.
    log.write_text(f"{_at(10)} wait 3000 s: 5-hour 92% >= 90%, sleeping until x\n")
    assert [w["run"] for w in status.last_runs(cfg)["waiting"]] == ["auto run"]


def test_a_discovery_run_log_wait_with_a_dead_pid_is_not_live(cfg: Config, dead_pid: int, live_pid: int,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(waiting, "boot_time", lambda: time.time() - 30 * 24 * 3600)
    logs = cfg.data_dir / "logs" / "runs"
    logs.mkdir(parents=True)
    (logs / f"{RUN_ID}.log").write_text(
        f"{_at(0)},200 INFO zotwise.run: wait 3600 s (pid {live_pid}): 5-hour 95% >= 90%, sleeping until x\n")
    assert waiting.discovery_run_live(cfg.data_dir, RUN_ID, time.time())
    (logs / f"{RUN_ID}.log").write_text(
        f"{_at(1)},200 INFO zotwise.run: wait 3600 s (pid {dead_pid}): 5-hour 95% >= 90%, sleeping until x\n")
    assert not waiting.discovery_run_live(cfg.data_dir, RUN_ID, time.time())


def test_the_process_start_is_read_for_a_live_process_and_none_for_a_gone_one(dead_pid: int) -> None:
    found = lock.process_start(os.getpid())
    if sys.platform in ("darwin", "linux"):
        assert found is not None and found <= time.time()
        parent = lock.process_start(os.getppid())
        assert parent is not None and parent <= found
    assert lock.process_start(dead_pid) is None


def test_nothing_here_starts_a_process(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    path = lock_path(cfg.data_dir, "library")
    path.write_text(f"pid {os.getppid()} zotwise ingest\n")

    def refuse(*args, **kwargs):
        raise AssertionError("a liveness read started a process")
    monkeypatch.setattr(subprocess, "Popen", refuse)
    assert held_by(path) is not None and lock.process_start(os.getppid()) is not None or sys.platform not in (
        "darwin", "linux")
