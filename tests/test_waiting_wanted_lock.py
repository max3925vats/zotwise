"""A discovery run waiting to take its locks back after a usage wait is still running: the screens must not call
its triage stopped. Files only; nothing here locks anything or reaches the network."""

import os
import time
from datetime import datetime, timedelta
from pathlib import Path

from zotwise.config import Config
from zotwise.discovery.outcome import run_outcome
from zotwise.lock import lock_path, wanted_path
from zotwise.waiting import discovery_run_live

RUN_ID = "20261214T110000Z-discovery-run"


def _at(minutes_ago: float) -> str:
    return (datetime.now() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _log(cfg: Config) -> None:
    # The usage wait ended an hour ago; since then the run has been waiting for a lock another run holds, and its
    # log's last line is the lock wait's own line.
    logs = cfg.data_dir / "logs" / "runs"
    logs.mkdir(parents=True)
    (logs / f"{RUN_ID}.log").write_text(
        f"{_at(130)},200 INFO zotwise.run: wait 3600 s: 5-hour 90% >= 90%, sleeping until 11:12 EST\n"
        f"{_at(70)},100 INFO zotwise.run: the library lock is held by pid 1 zotwise ingest; waited 0 of 120 "
        "minutes, checking every 1 minutes\n")


def test_a_run_waiting_for_its_locks_back_is_live(tmp_path: Path) -> None:
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data")
    cfg.data_dir.mkdir()
    _log(cfg)
    now = time.time()
    assert not discovery_run_live(cfg.data_dir, RUN_ID, now)          # no lock held and no usage wait
    # The run's `.wanted` file, written by a live process that is not this one.
    wanted_path(lock_path(cfg.data_dir, "library")).write_text(f"pid {os.getppid()} discovery run {RUN_ID}\n")
    assert discovery_run_live(cfg.data_dir, RUN_ID, now)
    text = run_outcome("ok", {"total": {}}, triaged_now=4, live=discovery_run_live(cfg.data_dir, RUN_ID, now))["text"]
    assert "triage not finished (4 triaged)" in text and "stopped" not in text


def test_another_runs_wanted_file_does_not_make_this_run_live(tmp_path: Path) -> None:
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data")
    cfg.data_dir.mkdir()
    _log(cfg)
    wanted_path(lock_path(cfg.data_dir, "discovery")).write_text(
        f"pid {os.getppid()} discovery run 20261207T110000Z-discovery-run\n")
    assert not discovery_run_live(cfg.data_dir, RUN_ID, time.time())
