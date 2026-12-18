"""The dashboard's Last line: the most recent zotwise command that took the library or the discovery lock, wherever it
was started, read from the lock history and matched to its run log, so its result is History's. Temp folders only."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from test_control_runs_history import _ago, _local, _log, _record, _stamp

from zotwise.config import Config
from zotwise.control import history
from zotwise.lock import history_path


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    from zotwise import waiting
    monkeypatch.setattr(waiting, "boot_time", lambda: datetime.now().timestamp() - 30 * 24 * 3600)
    # No schedule is installed: the launch agents are looked for under this home.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    data = tmp_path / "data"
    (data / "logs" / "runs").mkdir(parents=True)
    (tmp_path / "vault").mkdir()
    return Config(vault_root=tmp_path / "vault", data_dir=data)


def _lock(cfg: Config, at: datetime, holder: str, ended: Optional[datetime], pid: int = 4242,
          locks: List[str] = ["library"]) -> None:   # noqa: B006  (never changed)
    """One take per lock, and its release when the process let go."""
    events = [(at.timestamp(), "take", lock) for lock in locks]
    if ended is not None:
        events += [(ended.timestamp(), "release", lock) for lock in locks]
    for t, event, lock in events:
        path = history_path(cfg.data_dir, t)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"t": round(t, 3), "pid": pid, "holder": holder, "lock": lock, "event": event}) + "\n")


def _exited(path: Path, code: int) -> Path:
    """The bare last line cli.main ends every run log with."""
    with path.open("a", encoding="utf-8") as fh:
        fh.write(f"exit: {code}\n")
    return path


def _last(cfg: Config) -> Optional[Dict[str, Any]]:
    return history.runs_history(cfg)["last"]


def test_a_typed_consolidate_is_named_with_its_result(cfg: Config) -> None:
    at = _ago(2)
    run_id = _stamp(at)
    log = _exited(_log(cfg, at, "consolidate", [f"Consolidate run {run_id}", "done: ok, 3 applied, 2 pending"]), 0)
    _record(cfg, {"type": "consolidate", "run_id": run_id, "outcome": "ok", "applied": 3,
                  "pending": [f"{run_id}-1", f"{run_id}-2"], "reason": None})
    _lock(cfg, at + timedelta(seconds=1), f"consolidate {run_id}", at + timedelta(minutes=30))
    last = _last(cfg)
    assert last is not None
    assert (last["name"], last["command"]) == ("Consolidate", f"consolidate {run_id}")
    assert (last["result"], last["outcome"], last["log"]) == ("finished", "3 applied, 2 to review", str(log))
    assert last["ended"] is not None and last["started"] < last["ended"]


def test_a_step_inside_the_weekly_run_is_named_for_the_weekly_run(cfg: Config) -> None:
    start = _ago(20)
    (cfg.data_dir / "weekly_run.log").write_text(
        f"{_local(start)} start: weekly run (max papers 40); usage 5-hour 0.0%, weekly 0.0%\n"
        f"{_local(start + timedelta(minutes=30))} consolidate: ok\n"
        f"{_local(start + timedelta(minutes=40))} end: completed\n", encoding="utf-8")
    at = start + timedelta(minutes=5)
    _exited(_log(cfg, at, "consolidate", ["done: ok, 1 applied, 0 pending"]), 0)
    _lock(cfg, at + timedelta(seconds=1), f"consolidate {_stamp(at)}", at + timedelta(minutes=20))
    last = _last(cfg)
    assert last is not None
    assert last["name"] == "Scheduled ingest" and last["command"].startswith("consolidate")
    assert last["result"] == "finished"


def test_a_batched_summaries_run_is_named_for_the_batched_run_and_takes_its_result(cfg: Config) -> None:
    start = _ago(10)
    lines = [f"{_local(start)} start: summaries (5-hour max 90%, weekly max 60%, batch 40, total 80, max wait 6 h)",
             f"{_local(start)} batch: 5-hour 1%, weekly 1%: under the caps; running summaries --no-render --limit 40",
             f"{_local(start + timedelta(minutes=20))} batch result: exit 3",
             f"{_local(start + timedelta(minutes=21))} stop: zotwise exited 3 (usage cap); 40 in all"]
    (cfg.data_dir / "auto_run.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    at = start + timedelta(seconds=1)
    _exited(_log(cfg, at, "summaries", ["Summaries run"]), 3)
    _lock(cfg, at + timedelta(seconds=1), "summaries --no-render --limit 40", at + timedelta(minutes=19))
    last = _last(cfg)
    assert last is not None
    assert last["name"] == "Batched run · summaries" and last["command"] == "summaries --no-render --limit 40"
    assert last["result"] == "stopped"


def test_a_stopped_run_reads_stopped_with_its_why(cfg: Config) -> None:
    at = _ago(1)
    _exited(_log(cfg, at, "equations", ["Equations run"]), 3)
    _lock(cfg, at + timedelta(seconds=2), "equations fill --limit 10", at + timedelta(minutes=5))
    last = _last(cfg)
    assert last is not None
    assert (last["name"], last["result"], last["result_why"]) == ("Equations fill", "stopped", "stopped at a usage cap")


def test_an_experiment_counts_though_history_leaves_it_out(cfg: Config) -> None:
    at = _ago(1)
    _exited(_log(cfg, at, "experiment-api", ["Experiment api"]), 0)
    _lock(cfg, at + timedelta(seconds=1), "experiment api --name trial", at + timedelta(minutes=50))
    got = history.runs_history(cfg)
    assert all(r["command"] != "experiment-api" for g in got["groups"] for r in g["rows"])
    assert got["last"] is not None
    assert got["last"]["result"] == "finished" and got["last"]["log"].endswith("-experiment-api.log")
    assert got["last"]["name"]


def test_a_take_with_no_run_log_keeps_the_holders_words(cfg: Config) -> None:
    at = _ago(1)
    _lock(cfg, at, "discovery ticks import", at + timedelta(seconds=4), locks=["discovery"])
    last = _last(cfg)
    assert last is not None
    assert (last["name"], last["command"], last["result"], last["log"]) == (
        "discovery ticks import", "discovery ticks import", None, None)


def test_the_newest_take_wins_and_a_dry_run_is_not_one(cfg: Config) -> None:
    older, newer = _ago(3), _ago(1)
    _exited(_log(cfg, older, "check", ["Check: 3 papers checked"]), 0)
    _lock(cfg, older + timedelta(seconds=1), "check", older + timedelta(minutes=2))
    _lock(cfg, newer, "discovery run --dry-run", newer + timedelta(minutes=1), pid=7, locks=["library", "discovery"])
    last = _last(cfg)
    assert last is not None and last["command"] == "check"


def test_no_lock_history_gives_none(cfg: Config) -> None:
    assert _last(cfg) is None


def test_a_lock_still_held_has_no_end(cfg: Config) -> None:
    at = _ago(0.2)
    _log(cfg, at, "summaries", ["Summaries run"])
    _lock(cfg, at + timedelta(seconds=1), "summaries --limit 40", None, locks=["library"])
    last = _last(cfg)
    assert last is not None
    assert last["ended"] is None and last["name"] == "Summaries"


def test_last_month_is_read_when_this_month_has_no_take(cfg: Config) -> None:
    # The month files are UTC months.
    first = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    at = first - timedelta(days=2)
    _lock(cfg, at, "map build", at + timedelta(minutes=3))
    last = _last(cfg)
    assert last is not None and last["command"] == "map build"


def test_the_nights_collect_is_named_for_the_night(cfg: Config, monkeypatch) -> None:
    at = _ago(3)
    log = _exited(_log(cfg, at, "discovery-collect", ["Stored 10 candidates (collect only)"]), 0)
    holder = f"discovery run --collect-only {log.stem}"
    _lock(cfg, at + timedelta(seconds=1), holder, at + timedelta(minutes=16), locks=["library", "discovery"])
    real = history._top

    def top(runs, sched, nightly_log):
        rows = real(runs, sched, nightly_log)
        rows[2]["last"] = {"started": None, "ended": None, "outcome": "ok", "result": "finished",
                           "result_why": None, "log": str(log), "note": None}
        return rows
    monkeypatch.setattr(history, "_top", top)
    last = _last(cfg)
    assert last is not None and last["name"] == "Nightly discovery collect" and last["result"] == "finished"


def test_the_apps_snapshot_check_is_skipped_so_the_run_before_shows(cfg: Config) -> None:
    older, newer = _ago(3), _ago(1)
    _exited(_log(cfg, older, "check", ["Check: 3 papers checked"]), 0)
    _lock(cfg, older + timedelta(seconds=1), "check", older + timedelta(minutes=2))
    _exited(_log(cfg, newer, "zotero-inventory", ["Zotero inventory: 812 items"]), 0)
    _lock(cfg, newer + timedelta(seconds=1), "zotero inventory --if-changed", newer + timedelta(seconds=9), pid=8)
    last = _last(cfg)
    assert last is not None and last["command"] == "check"


def test_a_typed_zotero_inventory_still_shows(cfg: Config) -> None:
    older, newer = _ago(3), _ago(1)
    _exited(_log(cfg, older, "check", ["Check: 3 papers checked"]), 0)
    _lock(cfg, older + timedelta(seconds=1), "check", older + timedelta(minutes=2))
    _exited(_log(cfg, newer, "zotero-inventory", ["Zotero inventory: 812 items"]), 0)
    _lock(cfg, newer + timedelta(seconds=1), "zotero inventory", newer + timedelta(seconds=9), pid=8)
    last = _last(cfg)
    assert last is not None and last["command"] == "zotero inventory" and last["result"] == "finished"


def test_only_snapshot_checks_in_the_history_gives_none(cfg: Config) -> None:
    for hours in (1, 2):
        at = _ago(hours)
        _exited(_log(cfg, at, "zotero-inventory", ["Zotero inventory: 812 items"]), 0)
        _lock(cfg, at + timedelta(seconds=1), "zotero inventory --if-changed", at + timedelta(seconds=9),
              pid=hours)
    assert _last(cfg) is None
