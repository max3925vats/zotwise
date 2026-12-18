"""The History page's run list: the scheduled runs on top with their next start, then every other run grouped by
kind, newest first, read from each command's run log, the run records, the auto run log and the control jobs. A
control job shows once, dry runs, read-only commands and lab experiments are left out, and a consolidate run says
whether Revert still applies. Temp folders only."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

from zotwise.config import Config
from zotwise.control import history, records, status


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


def _ago(hours: float) -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=hours)


def _stamp(at: datetime) -> str:
    return at.strftime("%Y%m%dT%H%M%SZ")


def _local(at: datetime) -> str:
    return at.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _log(cfg: Config, at: datetime, command: str, lines: List[str]) -> Path:
    """A run log as run_console names it: `<stamp>-<command>.log`, or `<stamp>.log` for an ingest run."""
    name = f"{_stamp(at)}{'-' + command if command else ''}.log"
    path = cfg.data_dir / "logs" / "runs" / name
    path.write_text("".join(f"{_local(at)},000 INFO zotwise.run: {line}\n" for line in lines), encoding="utf-8")
    return path


def _record(cfg: Config, record: Dict[str, Any]) -> None:
    with (cfg.data_dir / "run_log.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


def _merges(cfg: Config, run_id: str, n: int) -> None:
    rows = "".join(f"- {{a: x{i}, b: y{i}, decision: absorb, decided_by: pass2-{run_id}}}\n" for i in range(n))
    cfg.merges_path.write_text(rows or "[]\n", encoding="utf-8")


def _group(got: Dict[str, Any], kind: str) -> Dict[str, Any]:
    return next(g for g in got["groups"] if g["kind"] == kind)


def _rows(got: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [r for g in got["groups"] for r in g["rows"]]


def test_a_typed_consolidate_run_is_listed_with_its_outcome_and_revert(cfg: Config) -> None:
    at = _ago(5)
    run_id = _stamp(at)
    _log(cfg, at, "consolidate", [f"Consolidate run {run_id}: skill abc", "done: ok, 3 applied, 2 pending"])
    _record(cfg, {"type": "consolidate", "run_id": run_id, "outcome": "ok", "applied": 3,
                  "pending": [f"{run_id}-1", f"{run_id}-2"], "reason": None})
    _merges(cfg, run_id, 3)
    got = history.runs_history(cfg)
    row = _group(got, "consolidate")["rows"][0]
    assert row["name"] == "Consolidate" and row["started_by"] == "typed" and row["started_in"] is None
    assert row["outcome"] == "3 applied, 2 to review"
    assert (row["result"], row["run_id"]) == ("finished", run_id)
    assert row["revert"] == {"applies": True, "still_applied": 3, "applied": 3, "reverted": False}
    assert row["log"].endswith(f"{run_id}-consolidate.log")


def test_a_fully_reverted_consolidate_run_reads_reverted(cfg: Config) -> None:
    at = _ago(30)
    run_id = _stamp(at)
    _log(cfg, at, "consolidate", ["done: ok, 5 applied, 0 pending"])
    _record(cfg, {"type": "consolidate", "run_id": run_id, "outcome": "ok", "applied": 5, "pending": []})
    _merges(cfg, run_id, 0)
    row = _group(history.runs_history(cfg), "consolidate")["rows"][0]
    assert row["revert"] == {"applies": False, "still_applied": 0, "applied": 5, "reverted": True}


def test_a_control_job_is_listed_once_as_started_by_the_app(cfg: Config) -> None:
    at = _ago(2)
    job = {"id": f"{at:%Y%m%dT%H%M}Z-summaries", "action": "summaries", "params": {}, "caller": "app",
           "argv": ["/usr/bin/uv", "run", "zotwise", "summaries", "--limit", "5"], "pid": None,
           "started": at.isoformat(timespec="seconds"), "log": "job.log"}
    records.save_job(cfg.data_dir, job)
    records.exit_path(cfg.data_dir, job["id"]).write_text("0\n")
    _log(cfg, at + timedelta(seconds=2), "summaries", ["Summaries run: 5 concepts"])
    _record(cfg, {"type": "summaries", "run_id": _stamp(at + timedelta(seconds=2)), "concepts_ok": 5,
                  "refused": [], "stopped": None})
    got = history.runs_history(cfg)
    rows = _group(got, "summaries")["rows"]
    assert len(rows) == 1 and len(_rows(got)) == 1
    assert (rows[0]["started_by"], rows[0]["job"]) == ("app", job["id"])
    assert rows[0]["outcome"] == "5 concepts"


def test_a_control_job_with_no_run_log_is_its_own_row(cfg: Config) -> None:
    at = _ago(3)
    job = {"id": f"{at:%Y%m%dT%H%M}Z-db.build", "action": "db.build", "params": {}, "caller": "app",
           "argv": ["/usr/bin/uv", "run", "zotwise", "db", "build"], "pid": None,
           "started": at.isoformat(timespec="seconds"), "log": str(cfg.data_dir / "logs" / "control" / "j.log")}
    records.save_job(cfg.data_dir, job)
    records.exit_path(cfg.data_dir, job["id"]).write_text("1\n")
    rows = _group(history.runs_history(cfg), "other")["rows"]
    assert len(rows) == 1
    assert (rows[0]["name"], rows[0]["started_by"], rows[0]["result"]) == ("Database build", "app", "error")
    assert rows[0]["log"] == job["log"]


def test_a_batched_summaries_run_and_the_runs_it_started(cfg: Config) -> None:
    start = _ago(10)
    lines = [f"{_local(start)} start: summaries (5-hour max 90%, weekly max 60%, batch 40, total 80, max wait 6 h)",
             f"{_local(start)} batch: 5-hour 1%, weekly 1%: under the caps; running summaries --no-render --limit 40",
             f"{_local(start + timedelta(minutes=20))} batch result: exit 0, 2 batches: 2 stored ok (40 concepts)",
             f"{_local(start + timedelta(minutes=20))} batch: running summaries --no-render --limit 40",
             f"{_local(start + timedelta(minutes=40))} batch result: exit 0, 2 batches: 2 stored ok (40 concepts)",
             f"{_local(start + timedelta(minutes=41))} done: exit 0 and no batch run (nothing due); 80 in all"]
    (cfg.data_dir / "auto_run.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    for minutes in (0, 20):
        _log(cfg, start + timedelta(minutes=minutes, seconds=1), "summaries", ["Summaries run"])
    # A summaries run typed after the batched run ended is not one of its runs.
    _log(cfg, start + timedelta(hours=2), "summaries", ["Summaries run"])
    got = history.runs_history(cfg)
    batched = _group(got, "batched")["rows"]
    assert len(batched) == 1
    assert batched[0]["name"] == "Batched run · summaries" and batched[0]["result"] == "finished"
    assert batched[0]["command"].startswith("summaries")
    rows = _group(got, "summaries")["rows"]
    assert [r["started_in"] for r in rows] == [None, "Batched run · summaries", "Batched run · summaries"]
    assert [r["started_by"] for r in rows] == ["typed", "batched", "batched"]


def test_a_run_inside_the_weekly_run_says_so(cfg: Config) -> None:
    start = _ago(20)
    (cfg.data_dir / "weekly_run.log").write_text(
        f"{_local(start)} start: weekly run (max papers 40); usage 5-hour 0.0%, weekly 0.0%\n"
        f"{_local(start + timedelta(minutes=30))} consolidate: ok\n"
        f"{_local(start + timedelta(minutes=40))} end: completed\n", encoding="utf-8")
    _log(cfg, start + timedelta(minutes=5), "consolidate", ["done: ok, 1 applied, 0 pending"])
    row = _group(history.runs_history(cfg), "consolidate")["rows"][0]
    assert (row["started_by"], row["started_in"]) == ("scheduled_ingest", "Scheduled ingest")


def test_dry_runs_read_only_commands_and_experiments_are_left_out(cfg: Config) -> None:
    at = _ago(4)
    for i, command in enumerate(["summaries-dry-run", "dry-run", "consolidate-dry-run", "zotero-inventory",
                                 "merges-review", "doctor", "experiment-api", "experiment-report",
                                 "ask-eval-v1-012", "ask-eval-dry-run", "pqa-index-dry-run"]):
        _log(cfg, at + timedelta(seconds=i), command, ["something"])
    # A command whose log names it a dry run in its first line, though its name does not.
    _log(cfg, at + timedelta(minutes=1), "hubs", ["zotwise hubs out, vault v (dry run)"])
    # Or in its result line: `discovery add-ticked -n`.
    _log(cfg, at + timedelta(minutes=3), "discovery-add-ticked", ["Ticked papers: 0 added (dry run: would add them)"])
    _log(cfg, at + timedelta(minutes=2), "check", ["Check: 3 papers checked"])
    got = history.runs_history(cfg)
    assert [r["command"] for r in _rows(got)] == ["check"]


def test_left_out_is_one_list(cfg: Config) -> None:
    for slug in ("experiment-run", "ask-eval-x", "zotero-inventory", "merges-review", "doctor", "summaries-dry-run"):
        assert history.left_out(slug), slug
    for slug in ("summaries", "consolidate", "discovery-backlog-triage", "map-name", "all"):
        assert not history.left_out(slug), slug


def test_groups_come_in_order_newest_first_with_typed_ingest_under_other(cfg: Config) -> None:
    _log(cfg, _ago(9), "check", ["Check"])
    _log(cfg, _ago(8), "map-name", ["done: 5 groups named"])
    _log(cfg, _ago(7), "discovery-backlog-triage", ["done: triaged 10, $0.10; limit"])
    _log(cfg, _ago(6), "equations", ["Equations"])
    _log(cfg, _ago(5), "", ["done: 3 ok, 0 failed, 0 refused, 0 model mismatches, 40s; 5-hour 15%"])
    got = history.runs_history(cfg)
    assert [g["kind"] for g in got["groups"]] == list(history.GROUP_ORDER)
    assert [r["command"] for r in _group(got, "checks_map")["rows"]] == ["map-name", "check"]
    assert _group(got, "triage")["rows"][0]["outcome"] == "triaged 10, $0.10; limit"
    ingest = _group(got, "other")["rows"][0]
    assert (ingest["name"], ingest["outcome"]) == ("Ingest", "3 ok, 0 failed, 0 refused, 0 model mismatches, 40s")


def test_a_run_ended_by_a_signal_or_an_exception(cfg: Config) -> None:
    path = _log(cfg, _ago(3), "summaries", ["Summaries run"])
    with path.open("a") as fh:
        fh.write("2026-12-17 10:00:00,000 ERROR zotwise.console: interrupted (SIGTERM)\n")
    path = _log(cfg, _ago(2), "equations", ["Equations run"])
    with path.open("a") as fh:
        fh.write("2026-12-17 10:00:00,000 ERROR zotwise.console: run ended by an exception\n")
    equations, summaries = _group(history.runs_history(cfg), "summaries")["rows"]
    assert (summaries["result"], summaries["result_why"]) == ("stopped", "stopped by SIGTERM")
    assert equations["result"] == "error"


def test_the_scheduled_runs_lead_with_their_next_start_or_not_installed(cfg: Config) -> None:
    got = history.runs_history(cfg)
    assert [t["kind"] for t in got["top"]] == ["scheduled_ingest", "scheduled_discovery", "nightly_collect"]
    assert [t["name"] for t in got["top"]] == ["Scheduled ingest", "Scheduled discovery", "Nightly discovery collect"]
    for top in got["top"]:
        assert top["installed"] is False and top["next"] is None and top["last"] is None


def test_the_bounds_are_stated(cfg: Config) -> None:
    bounds = history.runs_history(cfg)["bounds"]
    assert bounds == {"max_runs": history.MAX_RUNS, "max_days": history.MAX_DAYS, "left_out_by_cap": 0}


def test_old_runs_past_the_cap_are_left_out(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(history, "MAX_RUNS", 2)
    for hours in (1, 2, 3):
        _log(cfg, _ago(hours), "check", ["Check"])
    _log(cfg, _ago(24 * 100), "check", ["Check"])
    # The cap is per group: newer runs of another kind never push an older consolidate run out.
    _log(cfg, _ago(50), "consolidate", ["done: ok, 1 applied, 0 pending"])
    got = history.runs_history(cfg)
    assert len(_group(got, "checks_map")["rows"]) == 2 and got["bounds"]["left_out_by_cap"] == 1
    assert len(_group(got, "consolidate")["rows"]) == 1


def test_the_snapshot_carries_runs_history(cfg: Config) -> None:
    snap = status.snapshot(cfg)
    assert snap["runs_history"]["ok"], snap["runs_history"]
    assert "runs_history.groups" in snap["describe"]


def _job_record(cfg: Config, at: datetime, action: str, words: List[str], code: int) -> Dict[str, Any]:
    job = {"id": f"{at:%Y%m%dT%H%M}Z-{action}", "action": action, "params": {}, "caller": "app",
           "argv": ["/usr/bin/uv", "run", "zotwise", *words], "pid": None,
           "started": at.isoformat(timespec="seconds"), "log": "job.log"}
    records.save_job(cfg.data_dir, job)
    records.exit_path(cfg.data_dir, job["id"]).write_text(f"{code}\n")
    return job


def test_a_consolidate_job_that_ended_before_its_run_log_has_no_revert(cfg: Config) -> None:
    job = _job_record(cfg, _ago(1), "consolidate", ["consolidate"], 4)
    got = history.runs_history(cfg)
    row = _group(got, "consolidate")["rows"][0]
    assert (row["job"], row["result"]) == (job["id"], "error") and "revert" not in row


def test_an_equations_job_is_listed_once_though_its_words_differ_from_its_log_name(cfg: Config) -> None:
    at = _ago(2)
    job = _job_record(cfg, at, "equations.fill", ["equations", "fill", "--limit", "3"], 0)
    _log(cfg, at + timedelta(seconds=2), "equations", ["Equations run"])
    rows = _rows(history.runs_history(cfg))
    assert len(rows) == 1 and rows[0]["job"] == job["id"]


def test_a_read_only_job_is_left_out(cfg: Config) -> None:
    _job_record(cfg, _ago(2), "summaries.status", ["summaries", "status"], 0)
    _job_record(cfg, _ago(3), "ingest.dry_run", ["ingest", "--dry-run"], 0)
    assert _rows(history.runs_history(cfg)) == []


def test_only_the_command_holding_the_lock_reads_running(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    _log(cfg, _ago(1), "discovery-backlog-triage", ["Backlog triage run"])
    _log(cfg, _ago(1.5), "discovery-collect", ["Collecting"])
    monkeypatch.setattr(history, "_holders", lambda cfg: ["discovery collect"])
    row = _group(history.runs_history(cfg), "triage")["rows"][0]
    assert row["result"] == "finished"
    monkeypatch.setattr(history, "_holders", lambda cfg: ["discovery backlog triage -r subscription"])
    assert _group(history.runs_history(cfg), "triage")["rows"][0]["result"] == "running"
    _log(cfg, _ago(0.5), "equations", ["Equations run"])
    monkeypatch.setattr(history, "_holders", lambda cfg: ["equations fill 20261208T183005Z"])
    assert _group(history.runs_history(cfg), "summaries")["rows"][0]["result"] == "running"


def test_a_dry_run_told_by_its_words_takes_no_place_under_the_cap(cfg: Config,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(history, "MAX_RUNS", 2)
    _log(cfg, _ago(1), "logs-slim", ["logs slim (dry run)"])
    _log(cfg, _ago(2), "db-build", ["Database built"])
    _log(cfg, _ago(3), "all", ["Rendered"])
    rows = _group(history.runs_history(cfg), "other")["rows"]
    assert [r["command"] for r in rows] == ["db-build", "all"]
