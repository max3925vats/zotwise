"""Every run and control job carries a result the screens colour by (running, finished, stopped, error) with a short
why, read from what the run records: end lines, exit codes and the discovery outcome parts, never loose words.
The auto run's "nothing extracted (... failing papers left)" is finished, not an error. Temp folders only."""

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from zotwise.config import Config
from zotwise.control import records, status
from zotwise.control.results import auto_result, discovery_result, job_result, weekly_result
from zotwise.discovery.outcome import run_outcome


def _line(text: str, minutes_ago: float = 5) -> str:
    return f"{(datetime.now() - timedelta(minutes=minutes_ago)):%Y-%m-%d %H:%M:%S} {text}"


START = _line("start: weekly run (max papers 40); usage 5-hour 0.0%, weekly 0.0%; pid 41601", 120)


# ---------- weekly ----------

def test_weekly_completed_is_finished() -> None:
    assert weekly_result("ended", "completed", [START, _line("end: completed")]) == ("finished", "completed")


def test_weekly_stopped_by_a_signal_is_stopped() -> None:
    assert weekly_result("ended", "stopped (SIGTERM)", [START]) == ("stopped", "stopped by SIGTERM")


def test_weekly_stopped_during_the_note_is_stopped() -> None:
    got = weekly_result("ended", "completed; stopped during the note by SIGHUP", [START])
    assert got == ("stopped", "stopped by SIGHUP")


def test_weekly_with_no_end_line_and_its_process_gone_is_stopped() -> None:
    assert weekly_result("stopped", None, [START]) == ("stopped", "no end line; its process is gone")


def test_weekly_running_and_unknown_read_running() -> None:
    assert weekly_result("running", None, [START])[0] == "running"
    assert weekly_result("unknown", None, [START])[0] == "running"


def test_weekly_failed_is_an_error() -> None:
    assert weekly_result("ended", "failed", [START])[0] == "error"


def test_weekly_stopped_at_a_step_gives_that_steps_why() -> None:
    block = [START, _line("ingest: ok (25 in all)"),
             _line("consolidate: stopped (zotwise consolidate stopped: another zotwise run holds a lock)"),
             _line("summaries: skipped (an earlier step stopped)"), _line("end: stopped")]
    assert weekly_result("ended", "stopped", block) == (
        "stopped", "consolidate: zotwise consolidate stopped: another zotwise run holds a lock")


def test_weekly_failed_at_a_step_is_an_error_naming_the_step_and_its_code() -> None:
    block = [START, _line("consolidate: failed (zotwise consolidate exited 1; see its run log)"),
             _line("end: failed (consolidate exited 1)")]
    assert weekly_result("ended", "failed (consolidate exited 1)", block) == ("error", "consolidate exited 1")
    # A signal during the note leaves the failure first in the end line: still an error.
    during = "failed (consolidate exited 1); stopped during the note by SIGTERM"
    assert weekly_result("ended", during, block) == ("error", "consolidate exited 1")


def test_a_consolidate_refused_partway_reads_stopped_new_and_old_records_alike() -> None:
    refused = _line("consolidate: partial (consolidate refused partway: parts 4 of 10 applied; part 5 refused)")
    assert weekly_result("ended", "stopped", [START, refused, _line("end: stopped")]) == (
        "stopped", "consolidate refused partway")
    # Runs from before: the partial line names the refused part, and the run ended stopped, or failed while a
    # refusal's exit 1 failed the run.
    old = _line("consolidate: partial (parts 4 of 10 applied; part 5 refused (safety check))")
    assert weekly_result("ended", "stopped", [START, old, _line("end: stopped")]) == (
        "stopped", "consolidate refused partway")
    for end in ("failed (consolidate exited 1)", "failed (consolidate exited 1); stopped during the note by SIGTERM"):
        assert weekly_result("ended", end, [START, old, _line(f"end: {end}")]) == (
            "stopped", "consolidate refused partway")
    # A later step that broke still makes the run an error.
    render = _line("render: failed (zotwise all exited 1; see its run log)")
    assert weekly_result("ended", "failed (consolidate exited 1)",
                         [START, old, render, _line("end: failed (consolidate exited 1)")]) == ("error", "render exited 1")
    # Some parts applied, then an error: still an error.
    broke = _line("consolidate: partial (parts 4 of 10 applied; part 5 failed)")
    assert weekly_result("ended", "failed (consolidate exited 1)",
                         [START, broke, _line("end: failed (consolidate exited 1)")]) == ("error", "consolidate exited 1")


@pytest.mark.parametrize("why, code", [("zotwise consolidate exited 1; see its run log", 1),
                                       ("zotwise exited 2; its full output: x.log", 2),
                                       ("auto_run.sh exited 4", 4)])
def test_an_old_stopped_end_whose_step_exited_1_2_or_4_reads_as_an_error(why: str, code: int) -> None:
    # Runs from before the failed end line wrote `end: stopped` for a step that broke; its why names the code.
    block = [START, _line("ingest: stopped (weekly cap reached (weekly 61% >= 60%))"),
             _line(f"consolidate: stopped ({why})"), _line("end: stopped")]
    assert weekly_result("ended", "stopped", block) == ("error", f"consolidate exited {code}")


@pytest.mark.parametrize("why", ["zotwise consolidate stopped on a usage limit",
                                 "zotwise exited 5, another zotwise run holds a lock",
                                 "zotwise exited 3 on the Batch API route (a usage or rate limit)",
                                 "auto_run.sh exited 143"])
def test_an_old_stopped_end_at_a_cap_a_lock_or_a_signal_stays_stopped(why: str) -> None:
    block = [START, _line(f"ingest: stopped ({why})"), _line("end: stopped")]
    assert weekly_result("ended", "stopped", block)[0] == "stopped"


def test_weekly_stopped_at_a_usage_cap_names_the_cap() -> None:
    block = [START, _line("summaries: stopped (usage threshold: weekly cap reached (weekly 61% >= 60%); the window "
                          "resets Tue 18:00)"), _line("end: stopped")]
    assert weekly_result("ended", "stopped", block) == ("stopped", "summaries: weekly usage cap")


# ---------- auto run ----------

AUTO_START = _line("start: ingest (5-hour max 90%, weekly max 60%, batch 10, total 40, max wait 6 h)", 90)


def test_auto_nothing_extracted_is_finished_though_it_says_failing() -> None:
    block = [AUTO_START, _line("done: exit 0 and nothing extracted (queue empty, or only held or failing papers "
                               "left); 25 in all")]
    assert auto_result(block, live=False) == ("finished", "nothing extracted")


def test_auto_nothing_due_is_finished() -> None:
    block = [AUTO_START, _line("done: exit 0 and no batch run (nothing due, or only concepts skipped after "
                               "refusals left); 0 in all")]
    assert auto_result(block, live=False) == ("finished", "nothing due")


def test_auto_total_reached_is_finished() -> None:
    block = [AUTO_START, _line("done: --total 40 reached; to go on: scripts/auto_run.sh ...")]
    assert auto_result(block, live=False) == ("finished", "--total 40 reached")


def test_auto_usage_cap_stop_is_stopped() -> None:
    block = [AUTO_START, _line("stop: weekly cap reached (weekly 61% >= 60%); the window resets Tue 18:00")]
    assert auto_result(block, live=False) == ("stopped", "weekly usage cap")
    five = [AUTO_START, _line("stop: 5-hour 92% >= 90%, wait 7.0 h is over --max-wait 6 h")]
    assert auto_result(five, live=False) == ("stopped", "5-hour usage cap")


def test_auto_stopped_by_a_signal_is_stopped() -> None:
    block = [AUTO_START, _line("end: stopped (SIGTERM)")]
    assert auto_result(block, live=False) == ("stopped", "stopped by SIGTERM")


def test_auto_exit_2_is_an_error() -> None:
    block = [AUTO_START, _line("stop: zotwise exited 2, claude is not logged in; log in again (claude auth login) "
                               "and start again")]
    assert auto_result(block, live=False) == ("error", "exit 2")


def test_auto_exit_5_and_exit_3_are_stops() -> None:
    lock = [AUTO_START, _line("stop: zotwise exited 5, another zotwise run holds a lock (a command started by hand, "
                              "or a scheduled run); start again once it has finished")]
    assert auto_result(lock, live=False)[0] == "stopped"
    batch = [AUTO_START, _line("stop: zotwise exited 3 on the Batch API route (a usage or rate limit); no usage "
                               "reading changes that, so not retrying")]
    assert auto_result(batch, live=False)[0] == "stopped"


def test_auto_every_batch_failed_is_an_error() -> None:
    block = [AUTO_START, _line("stop: exit 0 but all 3 batches failed (none stored, none refused); its full output")]
    assert auto_result(block, live=False) == ("error", "every batch failed")


def test_auto_with_no_end_line_is_running_while_live_and_stopped_after() -> None:
    block = [AUTO_START, _line("batch: 5-hour 15%, weekly 42%: under the caps; running ingest --limit 10")]
    assert auto_result(block, live=True)[0] == "running"
    assert auto_result(block, live=False) == ("stopped", "no end line; its process is gone")


# ---------- discovery ----------

def _parts(outcome: str, triage: object = None, live: bool = False) -> dict:
    counts = {"triage": triage} if triage is not None else {}
    return run_outcome(outcome, counts, None, live=live)


def test_discovery_triage_done_is_finished() -> None:
    parts = _parts("ok", {"triaged": 310, "due_after": 0})
    assert discovery_result(parts, live=False) == ("finished", "triage done")


def test_discovery_triage_skipped_is_finished() -> None:
    parts = _parts("ok", {"skipped": "Triage skipped: nothing new; the candidates wait for next week"})
    assert discovery_result(parts, live=False) == ("finished", "triage skipped (nothing new)")


def test_discovery_triage_stopped_at_a_cap_is_stopped() -> None:
    parts = _parts("ok", {"triaged": 72, "due_after": 238,
                          "stopped": "usage cap: weekly cap reached (weekly 61% >= 60%)"})
    assert discovery_result(parts, live=False) == ("stopped", "triage: weekly usage cap")


def test_discovery_feeds_failed_is_an_error() -> None:
    assert discovery_result(_parts("failed: crossref 503"), live=False) == ("error", "feeds failed")


def test_a_partial_discovery_run_follows_its_triage_and_names_the_failed_feeds() -> None:
    done = _parts("partial: europepmc", {"triaged": 310, "due_after": 0})
    assert discovery_result(done, live=False) == ("finished", "Europe PMC failed; asked again next run")
    capped = _parts("partial: europepmc, journal", {"triaged": 72, "due_after": 238,
                                                    "stopped": "usage cap: weekly cap reached (weekly 61% >= 60%)"})
    assert discovery_result(capped, live=False) == \
        ("stopped", "Europe PMC and Journals failed; asked again next run; triage: weekly usage cap")
    # Every feed failing stays an error.
    assert discovery_result(_parts("failed: europepmc"), live=False) == ("error", "feeds failed")


def test_discovery_stopped_before_the_triage_record_is_stopped() -> None:
    assert discovery_result(_parts("ok"), live=False) == ("stopped", "stopped before the triage record")
    assert discovery_result(_parts("ok", live=True), live=True)[0] == "running"


def test_discovery_stopped_before_the_feeds_finished_is_stopped() -> None:
    assert discovery_result(_parts(""), live=False) == ("stopped", "stopped before the feeds finished")


# ---------- control jobs ----------

@pytest.mark.parametrize("code, result", [(0, "finished"), (1, "error"), (2, "error"), (3, "stopped"),
                                          (4, "error"), (5, "stopped"), (None, "stopped")])
def test_job_result_follows_its_exit_code(code: object, result: str) -> None:
    assert job_result(False, code)[0] == result  # type: ignore[arg-type]


def test_a_running_job_reads_running() -> None:
    assert job_result(True, None) == ("running", "running")


def test_a_job_record_describes_its_result(tmp_path: Path) -> None:
    rec = {"id": "20261217T1200Z-ingest", "action": "ingest", "pid": None, "started": "2026-12-17T12:00:00+00:00"}
    records.save_job(tmp_path, rec)
    records.exit_path(tmp_path, rec["id"]).write_text("3\n")
    job = records.load_job(tmp_path, rec["id"])
    assert job is not None
    got = job.describe()
    assert (got["result"], got["result_why"]) == ("stopped", "stopped at a usage cap")


@pytest.mark.parametrize("code, why", [(3, "stopped at a usage cap"), (5, "stopped: another run holds the lock"),
                                       (143, "stopped by SIGTERM"), (130, "stopped by SIGINT"), (1, "exit 1")])
def test_a_jobs_outcome_words_follow_its_exit_code(code: int, why: str) -> None:
    assert job_result(False, code)[1] == why


def test_control_jobs_prints_each_jobs_outcome_words() -> None:
    from zotwise.control.text import job_lines

    def row(code: object, result: str, why: str) -> dict:
        return {"id": f"J{code}", "state": "finished", "exit_code": code, "ended": "2026-12-17T12:00:00+00:00",
                "caller": "app", "log": "x.log", "result": result, "result_why": why}
    lines = job_lines([row(3, *job_result(False, 3)), row(5, *job_result(False, 5)), row(1, *job_result(False, 1)),
                       row(0, *job_result(False, 0))])
    assert lines[0].startswith("J3  stopped at a usage cap, exit 3 at "), lines
    assert lines[1].startswith("J5  stopped: another run holds the lock, exit 5 at "), lines
    assert lines[2].startswith("J1  error, exit 1 at ") and lines[3].startswith("J0  finished, exit 0 at "), lines


# ---------- the status snapshot ----------

@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    from zotwise import waiting
    monkeypatch.setattr(waiting, "boot_time", lambda: datetime.now().timestamp() - 30 * 24 * 3600)
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "vault").mkdir()
    return Config(vault_root=tmp_path / "vault", data_dir=data)


def test_last_runs_carry_a_result_for_the_weekly_and_auto_runs(cfg: Config) -> None:
    (cfg.data_dir / "weekly_run.log").write_text("\n".join([START, _line("end: stopped (SIGTERM)")]) + "\n")
    (cfg.data_dir / "auto_run.log").write_text("\n".join([
        AUTO_START, _line("done: exit 0 and nothing extracted (queue empty, or only held or failing papers left); "
                          "25 in all")]) + "\n")
    runs = status.last_runs(cfg)
    assert (runs["weekly"]["result"], runs["weekly"]["result_why"]) == ("stopped", "stopped by SIGTERM")
    assert (runs["auto_run"]["result"], runs["auto_run"]["result_why"]) == ("finished", "nothing extracted")


def test_the_snapshot_describes_the_result_fields(cfg: Config) -> None:
    snap = status.snapshot(cfg, only=["last_runs"])
    text = json.dumps(snap["describe"])
    assert "result_why" in text
