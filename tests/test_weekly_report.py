"""The weekly run's settings, decisions, note and plist (scripts/weekly_report.py and
scripts/weekly_note.py), as unit tests. The script end to end is in test_weekly_run.py. Every path is under
tmp_path; nothing here runs a process.
"""

import importlib.util
import json
import plistlib
import sys
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from zotwise.config import REPO_ROOT, ConfigError, load_config

sys.path.insert(0, str(REPO_ROOT / "scripts"))
_spec = importlib.util.spec_from_file_location("weekly_report", REPO_ROOT / "scripts" / "weekly_report.py")
wr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wr)
wn = wr.weekly_note


def _cfg(tmp_path: Path, extra: str = ""):
    path = tmp_path / "config.toml"
    path.write_text(f'vault_root = "{tmp_path / "vault"}"\ndata_dir = "{tmp_path / "data"}"\n{extra}')
    return load_config(path)


# Settings

def test_weekly_run_defaults(tmp_path):
    cfg = _cfg(tmp_path)
    w = cfg.weekly_run
    # The caps live in [usage]; the two old keys are None unless set.
    assert (w.weekday, w.time, w.five_hour_max, w.weekly_max, w.max_papers) == ("Tuesday", "18:30", None, None, 40)
    assert (w.weekday_number, w.hour, w.minute) == (2, 18, 30)
    assert str(cfg.runs_dir) == "Literature/Runs"


def test_weekly_run_table_is_read(tmp_path):
    cfg = _cfg(tmp_path, 'runs_dir = "Logs/Weekly"\n[weekly_run]\nweekday = "sunday"\ntime = "7:05"\n'
                         'five_hour_max = 80\nweekly_max = 50.5\nmax_papers = 12\n')
    w = cfg.weekly_run
    assert (w.weekday, w.weekday_number, w.time, w.hour, w.minute) == ("Sunday", 0, "07:05", 7, 5)
    assert (w.five_hour_max, w.weekly_max, w.max_papers) == (80, 50.5, 12)
    assert str(cfg.runs_dir) == "Logs/Weekly"


@pytest.mark.parametrize("table, says", [
    ('weekday = "Tues"', "weekday"), ('time = "25:00"', "time"), ('time = "6pm"', "time"),
    ("weekly_max = 120", "weekly_max"), ("max_papers = 0", "max_papers"), ("max_paper = 5", "max_paper"),
])
def test_bad_weekly_run_values_are_refused_naming_the_key(tmp_path, table, says):
    with pytest.raises(ConfigError, match=says):
        _cfg(tmp_path, f"[weekly_run]\n{table}\n")


@pytest.mark.parametrize("runs", ["Literature/Extractions/Runs", "Literature/Answers", "/abs", "../out"])
def test_runs_dir_must_stay_apart_from_the_written_folders(tmp_path, runs):
    with pytest.raises(ConfigError, match="runs_dir"):
        _cfg(tmp_path, f'runs_dir = "{runs}"\n')


def test_plist_from_settings(tmp_path):
    cfg = _cfg(tmp_path, '[weekly_run]\nweekday = "Wednesday"\ntime = "06:45"\n')
    got = plistlib.loads(wr.plist(cfg, Path("/repo"), "/u/bin:/c/bin:/usr/bin"))
    assert got["Label"] == "com.zotwise.weekly"
    assert got["ProgramArguments"] == ["/bin/bash", "/repo/scripts/weekly_run.sh", "--now"]
    assert got["WorkingDirectory"] == "/repo"
    assert got["EnvironmentVariables"] == {"PATH": "/u/bin:/c/bin:/usr/bin"}
    assert got["StartCalendarInterval"] == {"Weekday": 3, "Hour": 6, "Minute": 45}
    log = str(tmp_path / "data" / "logs" / "weekly_launchd.log")
    assert got["StandardOutPath"] == got["StandardErrorPath"] == log


# Step results

def test_auto_step_reads_this_steps_auto_run_lines():
    done = ["2026-11-24 18:31:00 start: ingest", "2026-11-24 19:00:00 done: --total 40 reached"]
    assert wr.auto_step(done, 0) == {"status": "ok", "why": "--total 40 reached"}
    cap = ["2026-11-24 18:31:00 batch: ...", "2026-11-24 19:00:00 stop: weekly cap reached (weekly 61% >= 60%); "
           "the window resets 2026-12-01 18:00 EST"]
    assert wr.auto_step(cap, 0) == {"status": "stopped", "why": "weekly cap reached (weekly 61% >= 60%); the "
                                                                "window resets 2026-12-01 18:00 EST", "cap": "1"}
    err = ["2026-11-24 19:00:00 stop: zotwise exited 1; its full output: x.log", "2026-11-24 19:00:00 its last lines:"]
    assert wr.auto_step(err, 1) == {"status": "failed", "why": "zotwise exited 1; its full output: x.log",
                                    "code": "1"}
    assert wr.auto_step([], 2) == {"status": "failed", "why": "auto_run.sh refused its arguments (exit 2)",
                                   "code": "2"}
    assert wr.auto_step([], 0) == {"status": "ok", "why": ""}


def test_auto_step_marks_every_subscription_usage_stop_but_no_other():
    # `cap`: a stop on subscription usage, which a later step on the Batch API route does not read.
    five = ["2026-11-24 19:00:00 stop: 5-hour 95% >= 90%, wait 4.2 h is over --max-wait 2 h; resume with x"]
    assert wr.auto_step(five, 1) == {"status": "stopped", "why": five[0].split("stop: ", 1)[1], "cap": "1"}
    no_reset = ["2026-11-24 19:00:00 stop: 5-hour 95% with no reset time"]
    assert wr.auto_step(no_reset, 1)["cap"] == "1"
    none = ["2026-11-24 19:00:00 stop: zotwise stopped on a usage limit but the usage reading shows none (5-hour "
            "10%, weekly 20%: under the caps); not retrying"]
    assert wr.auto_step(none, 1)["cap"] == "1"
    for other in ("stop: zotwise exited 9; its full output: x.log",
                  "stop: zotwise exited 3 on the Batch API route (a usage or rate limit); no usage reading changes "
                  "that, so not retrying",
                  "stop: zotwise exited 5, another zotwise run holds a lock",
                  "stop: zotwise exited 2, claude is not logged in; log in again"):
        assert "cap" not in wr.auto_step([f"2026-11-24 19:00:00 {other}"], 1), other
    assert "cap" not in wr.auto_step([], 1) and "cap" not in wr.auto_step(five, 2)


def test_consolidate_at_a_usage_limit_is_a_subscription_stop(tmp_path):
    cfg = _cfg(tmp_path)
    assert wr.code_step("consolidate", 3)["cap"] == "1"
    assert wr.consolidate_step(cfg, 3, "2026-11-24T23:30:00Z")["cap"] == "1"
    assert "cap" not in wr.code_step("consolidate", 1) and "cap" not in wr.code_step("all", 3)


REFUSAL = ("check --items refused: the thresholds or match rules changed since the stored results; run a full "
           "`zotwise check` first")


def test_a_check_refused_after_a_threshold_change_reads_as_a_stop_with_the_full_check(tmp_path):
    said = tmp_path / "said.txt"
    said.write_text(f"some progress\n{REFUSAL}\n")
    got = wr.code_step("check", 1, said.read_text())
    assert got["status"] == "stopped"
    assert got["why"] == ("zotwise check --items refused: the thresholds or match rules changed since the stored "
                          "results; run a full `zotwise check`")
    # The line alone decides nothing: another exit, or exit 1 without it, reads as before.
    assert wr.code_step("check", 1, "something else\n")["why"] == "zotwise check exited 1; see its run log"
    assert wr.code_step("check", 4, REFUSAL)["why"] == "zotwise check refused: the check thresholds are not set"
    assert wr.main(["code-step", "--step", "check", "--code", "1", "--said", str(said)]) == 0


def test_code_step_by_exit_code():
    assert wr.code_step("consolidate", 0) == {"status": "ok", "why": ""}
    assert "usage limit" in wr.code_step("consolidate", 3)["why"]
    assert "not logged in" in wr.code_step("consolidate", 2)["why"]
    assert wr.code_step("all", 1) == {"status": "failed", "why": "zotwise all exited 1; see its run log", "code": "1"}
    # Only consolidate starts a model session: for the render, 2 is Zotero unreachable or refused arguments.
    assert wr.code_step("all", 2) == {
        "status": "failed",
        "why": "zotwise all could not reach Zotero, or refused its arguments (exit 2); see its run log", "code": "2"}


# A step that exits 1, 2 or 4 broke, so the run fails; a cap (3), a held lock (5) or a signal is a stop.

@pytest.mark.parametrize("code", [1, 2, 4, 9])
def test_a_code_step_that_breaks_is_failed_with_its_code(code):
    got = wr.code_step("consolidate", code)
    assert (got["status"], got["code"]) == ("failed", str(code)) and "cap" not in got


@pytest.mark.parametrize("code", [3, 5, 143, 129, 130])
def test_a_code_step_at_a_cap_a_lock_or_a_signal_is_stopped_with_no_code(code):
    got = wr.code_step("consolidate", code)
    assert got["status"] == "stopped" and "code" not in got


def test_auto_step_takes_zotwises_own_code_from_its_stop_line():
    for code in (1, 2, 4, 9):
        got = wr.auto_step([f"2026-11-24 19:00:00 stop: zotwise exited {code}; its full output: x.log"], 1)
        assert (got["status"], got["code"]) == ("failed", str(code)), got
    for stop in ("stop: zotwise exited 3 on the Batch API route (a usage or rate limit); no usage reading changes "
                 "that, so not retrying",
                 "stop: zotwise exited 5, another zotwise run holds a lock (a command started by hand, or a "
                 "scheduled run); start again once it has finished",
                 "stop: the lock another zotwise run took while this run waited is still held after 2 hours"):
        got = wr.auto_step([f"2026-11-24 19:00:00 {stop}"], 1)
        assert got["status"] == "stopped" and "code" not in got, stop
    every = ["2026-11-24 19:00:00 stop: exit 0 but all 3 batches failed (none stored, none refused); its full "
             "output: x.log"]
    assert wr.auto_step(every, 1)["status"] == "failed" and wr.auto_step(every, 1)["code"] == "1"
    # auto_run.sh itself ended by a signal, with no stop line: a stop.
    assert wr.auto_step([], 143) == {"status": "stopped", "why": "auto_run.sh exited 143"}
    assert wr.auto_step([], 1) == {"status": "failed", "why": "auto_run.sh exited 1", "code": "1"}


def test_a_failed_step_fails_the_run_and_names_its_exit_code_in_the_end_line():
    failed = {"status": "failed", "why": "zotwise consolidate exited 1; see its run log", "code": "1"}
    out = wn.outcome({**STEPS_OK, "consolidate": failed})
    assert out == {"outcome": "failed", "step": "consolidate", "why": failed["why"], "code": "1"}
    assert wn.end_line(out) == "failed (consolidate exited 1)"
    assert wn.notification(wn.Week(), 0, out) == "Scheduled ingest failed: zotwise consolidate exited 1; see its run log"
    text = wn.note_text(SINCE, SINCE, {**STEPS_OK, "consolidate": failed}, wn.Week(), {}, [], {}, {}, [])
    assert "outcome: failed" in text
    assert "Outcome: failed at consolidate: zotwise consolidate exited 1; see its run log." in text
    assert "- Consolidate: failed (zotwise consolidate exited 1; see its run log)" in text
    line = wn.weekly_line(SINCE, SINCE, {**STEPS_OK, "consolidate": failed}, wn.Week(), 0, {}, {}, "n.md")
    assert (line["outcome"], line["stopped_at"]) == ("failed", "consolidate")
    assert wn.end_line(wn.outcome(STEPS_OK)) == "completed"
    stopped = wn.outcome({**STEPS_OK, "ingest": {"status": "stopped", "why": "weekly cap reached"}})
    assert wn.end_line(stopped) == "stopped"


def test_a_failure_outranks_an_earlier_stop_but_not_a_signal():
    cap = {"status": "stopped", "why": "weekly cap reached", "cap": "1"}
    broke = {"status": "failed", "why": "zotwise all exited 1; see its run log", "code": "1"}
    out = wn.outcome({**STEPS_OK, "ingest": cap, "render": broke})
    assert (out["outcome"], out["step"]) == ("failed", "render")
    # A signal ended the run where it was: its end line is already written as stopped, and the outcome agrees.
    sig = {"status": "stopped", "why": "stopped by SIGTERM (a Stop from the app, a restart or logout, or the job "
                                       "was unloaded)"}
    out = wn.outcome({**STEPS_OK, "consolidate": broke, "render": sig})
    assert (out["outcome"], out["step"]) == ("stopped", "render")


def test_a_failed_add_ticked_never_fails_the_run():
    # Its ticks wait for the next run, so it records no code and the run still completes.
    steps = {**STEPS_OK, "add_ticked": {"status": "failed", "why": "Zotero did not answer; the ticks wait"}}
    assert wn.outcome(steps)["outcome"] == "completed"


# The note

LINES = [
    {"type": "run", "run_id": "OLD", "started": "2026-11-17T23:00:00Z", "newly_held": ["OLDHELD1"]},
    {"type": "paper", "run_id": "OLD", "item_key": "OLDKEY01", "outcome": "ok"},
    {"type": "run", "run_id": "R1", "started": "2026-11-24T23:31:00Z", "newly_held": ["HELD0001"],
     "newly_refusal_held": []},
    {"type": "paper", "run_id": "R1", "item_key": "AAAA1111", "outcome": "ok"},
    {"type": "paper", "run_id": "R1", "item_key": "BBBB2222", "outcome": "failed"},
    {"type": "run", "run_id": "R2", "started": "2026-11-24T23:50:00Z", "newly_held": []},
    {"type": "paper", "run_id": "R2", "item_key": "CCCC3333", "outcome": "ok"},
    {"type": "paper", "run_id": "R2", "item_key": "DDDD4444", "outcome": "refused"},
    {"type": "consolidate", "run_id": "C1", "started": "2026-11-25T00:10:00Z", "applied": 3, "pending": ["p1"]},
    {"type": "summaries", "run_id": "S1", "started": "2026-11-25T00:20:00Z", "summaries": 2, "explainers": 4},
    {"type": "equations", "run_id": "E1", "started": "2026-11-25T00:40:00Z", "equations_ok": 5,
     "stored_by_status": {"transcribed": 4, "not_on_page": 1}, "transcribed_by_confidence": {"high": 3, "low": 1}},
]
SINCE = "2026-11-24T23:30:00Z"


def test_week_reads_only_this_runs_lines():
    w = wn.week_of(LINES, SINCE)
    assert (w.ok, w.failed, w.refused, w.held) == (["AAAA1111", "CCCC3333"], ["BBBB2222"], ["DDDD4444"],
                                                   ["HELD0001"])
    assert (w.merges_applied, w.merges_pending, w.summaries, w.explainers) == (3, 1, 2, 4)
    assert w.summaries_run_ids == ["S1"]


def _stamp(iso_utc: str, plus_s: int = 0) -> str:
    """An auto_run.log time stamp (local time) for a UTC instant."""
    when = datetime.fromisoformat(iso_utc.replace("Z", "+00:00")).astimezone() + timedelta(seconds=plus_s)
    return when.strftime("%Y-%m-%d %H:%M:%S")


def _auto_log(*spans: tuple) -> list:
    """Batch start and result lines, as auto_run.sh writes them, for (start, end) UTC instants."""
    out = []
    for begin, end in spans:
        out += [f"{_stamp(begin)} batch: usage ok; running ingest --limit 10", f"{_stamp(end)} batch result: exit 0"]
    return out


def test_runs_outside_every_auto_run_batch_are_named_as_hand_runs_and_still_counted():
    lines = LINES + [{"type": "run", "run_id": "H1", "started": "2026-11-25T00:00:00Z", "outcomes": {"ok": 6},
                      "usd_spent": 0.0}]
    # The weekly run's batches cover R1 and R2 only; H1 started between them.
    spans = wn.batch_spans(_auto_log(("2026-11-24T23:30:30Z", "2026-11-24T23:45:00Z"),
                                      ("2026-11-24T23:49:50Z", "2026-11-24T23:55:00Z"),
                                      ("2026-11-25T00:15:00Z", "2026-11-25T00:30:00Z"),
                                      ("2026-11-25T00:39:50Z", "2026-11-25T00:45:00Z")))
    w = wn.week_of(lines, SINCE)
    wn.mark_hand_runs(w, lines, SINCE, spans)
    assert w.hand_runs == ["ingest, 6 papers, $0.00"]
    text = wn.note_text(SINCE, SINCE, STEPS_OK, w, {}, [], {}, {}, [])
    assert "1 hand run overlapped the scheduled ingest (ingest, 6 papers, $0.00); counted above" in text
    # Counted as before: the week's totals still include the hand run's papers.
    assert wn.week_of(lines, SINCE).ok == w.ok


def test_spans_come_only_from_the_log_lines_of_the_weekly_runs_own_steps():
    # A hand auto_run batch covering H1 sits in the log outside the lines the weekly run's ingest step wrote.
    log = _auto_log(("2026-11-24T23:30:30Z", "2026-11-24T23:45:00Z"),        # weekly ingest: lines 0-1
                    ("2026-11-25T00:15:00Z", "2026-11-25T00:30:00Z"))        # a hand batch: lines 2-3
    state = {"autospan_ingest": "0,2"}
    spans = wr.weekly_batch_spans(log, state)
    assert len(spans) == 1
    lines = LINES + [{"type": "run", "run_id": "H1", "started": "2026-11-25T00:20:00Z", "outcomes": {"ok": 2},
                      "usd_spent": 0.0}]
    w = wn.week_of(lines, SINCE)
    wn.mark_hand_runs(w, lines, SINCE, spans)
    assert "ingest, 2 papers, $0.00" in w.hand_runs
    # A state with no step ranges (an older run) reads every batch, as before.
    assert len(wr.weekly_batch_spans(log, {})) == 2
    # A run that marks its state but ran no model step owns no batch: none of the log's batches is its.
    assert wr.weekly_batch_spans(log, {"autospans": "1"}) == []


def test_a_hand_batch_written_inside_a_weekly_steps_lines_is_not_the_weekly_runs(tmp_path):
    # A hand auto_run batch that ran during the weekly ingest step's wait for the 5-hour window (which holds no
    # lock) wrote its lines into the range the step's own lines span. The weekly run's own auto_run.sh copies its
    # lines aside (`autocopy`), so only those count as its batches, and the hand run in the other batch is named.
    log = _auto_log(("2026-11-24T23:30:30Z", "2026-11-24T23:45:00Z"),        # weekly ingest, first batch
                    ("2026-11-25T00:15:00Z", "2026-11-25T00:30:00Z"),        # a hand batch, during the wait
                    ("2026-11-25T01:30:00Z", "2026-11-25T01:35:00Z"))        # weekly ingest, after the wait
    copy = tmp_path / "auto_copy.log"
    copy.write_text("\n".join(log[:2] + log[4:]) + "\n")
    state = {"autospans": "1", "autospan_ingest": "0,6", "autocopy": str(copy)}
    spans = wr.weekly_batch_spans(log, state)
    assert len(spans) == 2
    lines = LINES + [{"type": "run", "run_id": "H1", "started": "2026-11-25T00:20:00Z", "outcomes": {"ok": 2},
                      "usd_spent": 0.0}]
    w = wn.week_of(lines, SINCE)
    wn.mark_hand_runs(w, lines, SINCE, spans)
    assert "ingest, 2 papers, $0.00" in w.hand_runs
    # A copy named but never written: no model step ran, so no batch is the weekly run's.
    assert wr.weekly_batch_spans(log, {"autospans": "1", "autocopy": str(tmp_path / "none.log")}) == []


def test_the_spend_line_says_hand_runs_are_counted_in_it():
    w = wn.Week()
    w.usd_spent = 1.5
    w.hand_runs = ["ingest, 6 papers, $1.00"]
    text = wn.note_text(SINCE, SINCE, STEPS_OK, w, {}, [], {}, {}, [])
    assert "Spent on the Batch API: $1.50 (hand runs overlapping the scheduled ingest are counted in it)" in text
    w.hand_runs = []
    assert "Spent on the Batch API: $1.50\n" in wn.note_text(SINCE, SINCE, STEPS_OK, w, {}, [], {}, {}, [])


def test_no_hand_run_line_when_every_run_sits_in_a_batch_or_the_auto_log_is_unreadable():
    spans = wn.batch_spans(_auto_log(("2026-11-24T23:30:30Z", "2026-11-24T23:55:00Z"),
                                      ("2026-11-25T00:15:00Z", "2026-11-25T00:30:00Z"),
                                      ("2026-11-25T00:39:50Z", "2026-11-25T00:45:00Z")))
    w = wn.week_of(LINES, SINCE)
    wn.mark_hand_runs(w, LINES, SINCE, spans)
    assert w.hand_runs == []
    assert "hand run" not in wn.note_text(SINCE, SINCE, STEPS_OK, w, {}, [], {}, {}, [])
    # No auto_run.log to tell the weekly run's batches by: nothing is called a hand run.
    wn.mark_hand_runs(w, LINES, SINCE, None)
    assert w.hand_runs == []


def test_note_names_from_frontmatter(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "Smith 2020 Resin.md").write_text("---\nzotero_key: AAAA1111\ntitle: x\n---\nbody\n")
    (tmp_path / "Other.md").write_text("---\nzotero_key: ZZZZ9999\n---\n")
    assert wn.note_names(tmp_path, ["AAAA1111", "CCCC3333"]) == {"AAAA1111": "Smith 2020 Resin"}



def _corpus(path: Path, rows) -> Path:
    import sqlite3
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE papers (item_key TEXT PRIMARY KEY, note_path TEXT)")
    con.executemany("INSERT INTO papers VALUES (?, ?)", rows)
    con.commit()
    con.close()
    return path


def test_note_names_come_from_the_corpus_database_without_walking_the_notes(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    papers = vault / "Literature" / "Extractions"
    papers.mkdir(parents=True)
    (papers / "Smith 2020 Resin.md").write_text("---\nzotero_key: AAAA1111\n---\n")
    db = _corpus(tmp_path / "corpus.sqlite", [("AAAA1111", "Literature/Extractions/Smith 2020 Resin.md")])

    def no_walk(self, pattern):
        raise AssertionError("walked the notes")
    monkeypatch.setattr(Path, "rglob", no_walk)
    assert wn.note_names(papers, ["AAAA1111"], db, vault) == {"AAAA1111": "Smith 2020 Resin"}


def test_note_names_walk_the_notes_for_keys_the_database_lacks_or_names_wrongly(tmp_path):
    # A paper ingested since the last build, or a note renamed since, is found by its frontmatter.
    vault = tmp_path / "vault"
    papers = vault / "Literature" / "Extractions"
    papers.mkdir(parents=True)
    (papers / "Smith 2020 Resin.md").write_text("---\nzotero_key: AAAA1111\n---\n")
    (papers / "Jones 2021 New.md").write_text("---\nzotero_key: BBBB2222\n---\n")
    (papers / "Lee 2019 Renamed.md").write_text("---\nzotero_key: CCCC3333\n---\n")
    db = _corpus(tmp_path / "corpus.sqlite", [("AAAA1111", "Literature/Extractions/Smith 2020 Resin.md"),
                                              ("CCCC3333", "Literature/Extractions/Lee 2019 Old.md")])
    assert wn.note_names(papers, ["AAAA1111", "BBBB2222", "CCCC3333"], db, vault) == {
        "AAAA1111": "Smith 2020 Resin", "BBBB2222": "Jones 2021 New", "CCCC3333": "Lee 2019 Renamed"}


@pytest.mark.parametrize("db_text", [None, "not a database"])
def test_note_names_walk_the_notes_when_the_database_is_missing_or_unreadable(tmp_path, db_text):
    papers = tmp_path / "vault" / "Literature" / "Extractions"
    papers.mkdir(parents=True)
    (papers / "Smith 2020 Resin.md").write_text("---\nzotero_key: AAAA1111\n---\n")
    db = tmp_path / "corpus.sqlite"
    if db_text is not None:
        db.write_text(db_text)
    assert wn.note_names(papers, ["AAAA1111"], db, tmp_path / "vault") == {"AAAA1111": "Smith 2020 Resin"}


STEPS_OK = {n: {"status": "ok", "why": ""} for n in wn.STEPS}


def test_note_and_notification_for_a_completed_run():
    w = wn.week_of(LINES, SINCE)
    retry = ["Refused on a model: 1 concepts", "  on claude-opus-5-5: 1", "    resin  (marked 2026-11-25)",
             '  retry: uv run zotwise summaries --concepts "resin" --model claude-opus-5']
    text = wn.note_text(SINCE, "2026-11-25T01:00:00Z", STEPS_OK, w, {"AAAA1111": "Smith 2020 Resin"}, retry,
                        {"five": 0.0, "weekly": 12.0}, {"five": 30.0, "weekly": 20.5}, ["/d/weekly_run.log"])
    assert "Outcome: completed." in text
    assert "Ingested: 2: [[Smith 2020 Resin]], CCCC3333" in text
    assert "Failed: 1 (BBBB2222)" in text and "Refused: 1 (DDDD4444)" in text and "Held: 1 (HELD0001)" in text
    assert "Merges applied: 3; pending review: 1" in text
    assert "Summaries written: 2; explainers written: 4" in text
    assert "Equations filled: 5 (transcribed 4: high 3, low 1; not_on_page 1)" in text
    assert retry[-1] in text
    assert "Weekly window: 12% before, 20.5% after" in text
    assert "\u2014" not in text
    assert wn.notification(w, 1, wn.outcome(STEPS_OK)) == "Scheduled ingest: 2 papers, 2 summaries, 3 merges, 2 refused"


def test_notification_for_a_stop():
    steps = {"preconditions": {"status": "stopped", "why": "Zotero not running"}}
    assert wn.notification(wn.Week(), 0, wn.outcome(steps)) == "Scheduled ingest stopped: Zotero not running"
    steps = {**STEPS_OK, "ingest": {"status": "stopped", "why": "weekly cap reached"},
             "consolidate": {"status": "skipped", "why": "an earlier step stopped"}}
    w = wn.week_of(LINES, SINCE)
    out = wn.outcome(steps)
    assert out == {"outcome": "stopped", "step": "ingest", "why": "weekly cap reached"}
    assert wn.notification(w, 0, out).startswith("Scheduled ingest stopped: weekly cap reached (2 papers")


def test_report_writes_the_note_and_one_weekly_line(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg.data_dir.mkdir()
    (cfg.data_dir / "run_log.jsonl").write_text("".join(json.dumps(x) + "\n" for x in LINES))
    facts = tmp_path / "facts.json"
    facts.write_text(json.dumps({"concepts_refused": 0, "refused_lines": []}))
    monkeypatch.setenv("WEEKLY_RUN_FACTS", str(facts))
    state = {"started": SINCE, "usage_before_five": "1", "usage_before_weekly": "2",
             **{f"step_{n}": "ok" for n in wn.STEPS}}
    out = wr.report(cfg, state, 1795000000.0)
    note = Path(out["note"])
    assert note.parent == cfg.vault_root / "Literature" / "Runs" and note.name.startswith("Weekly run 2026-11-2")
    assert out["notification"].startswith("Scheduled ingest: 2 papers")
    wr.report(cfg, state, 1795000000.0)            # the same day again: the note is replaced, not added
    assert len(list(note.parent.iterdir())) == 1
    weekly = [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()
              if json.loads(x)["type"] == "weekly"]
    assert len(weekly) == 2 and weekly[0]["outcome"] == "completed" and weekly[0]["papers_ok"] == ["AAAA1111", "CCCC3333"]


# Saved from discovery, waiting for a PDF

def test_waiting_for_a_pdf_lists_shown_saves_without_a_pdf(tmp_path, monkeypatch):
    from zotwise.discovery.labels import sync_labels
    from sunday_fakes import NOW, add, config, item, show, store
    cfg = config(tmp_path)
    conn = store(cfg)
    waiting = add(conn, "Waiting paper", doi="10.9/w")
    with_pdf = add(conn, "Has its PDF", doi="10.9/p")
    add(conn, "In the library when found", doi="10.9/l", verdict=None)
    show(conn, waiting, 20)
    show(conn, with_pdf, 20)
    items = [item("Waiting paper", doi="10.9/w", added_days_ago=12, pdf=False),
             item("Has its PDF", doi="10.9/p", pdf=True),
             item("In the library when found", doi="10.9/l", added_days_ago=300, pdf=False)]
    sync_labels(conn, items, NOW)
    conn.close()
    cfg.zotero_out_dir.mkdir(parents=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": items}))
    lines = wr.waiting_lines(cfg, NOW.timestamp())
    assert lines == ["- **Waiting paper** [doi.org/10.9/w](https://doi.org/10.9/w), waiting 12 days"]
    w = wn.week_of(LINES, SINCE)
    args = (SINCE, "2026-11-25T01:00:00Z", STEPS_OK, w, {}, [], {}, {}, [])
    text = wn.note_text(*args, lines)
    assert "## Saved from discovery, waiting for a PDF\n\n" + lines[0] + "\n\n## Consolidate" in text
    assert "waiting for a PDF" not in wn.note_text(*args)                # the heading is left out when empty
    (tmp_path / "none").mkdir()
    assert wr.waiting_lines(_cfg(tmp_path / "none"), NOW.timestamp()) == []     # no inventory, no store: none


# The check step

CHECK_KEYS = ('check_quote_threshold = 85\ncheck_title_threshold = 80\ncheck_unreadable_min_chars = 20\n'
              'check_unreadable_max_bad_share = 0.3\ncheck_suspect_rows = 2\n')


def test_check_gate_gives_the_new_extractions_and_whether_the_thresholds_are_set(tmp_path):
    cfg = _cfg(tmp_path)
    (tmp_path / "data").mkdir()
    lines = LINES + [{"type": "paper", "run_id": "R2", "item_key": "EEEE5555", "outcome": "model_mismatch"}]
    (tmp_path / "data" / "run_log.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    assert wr.check_gate(cfg, SINCE) == {"configured": 1, "keys": "AAAA1111 CCCC3333 EEEE5555", "stale": 0}
    assert wr.check_gate(_cfg(tmp_path, CHECK_KEYS), SINCE)["configured"] == 1
    # A value left unset (only possible in code, since config gives every one a default) skips the check.
    assert wr.check_gate(replace(cfg, check_suspect_share=None), SINCE)["configured"] == 0


def _checks_store(cfg, thresholds_key: str, papers: int = 1) -> None:
    from zotwise.checks import store
    conn = store.connect(cfg.checks_path)
    store.set_meta(conn, "thresholds", thresholds_key)
    for i in range(papers):
        store.write_paper(conn, f"AAAA000{i}", [], None, None, "2026-12-01T00:00:00Z", None, None)
    conn.commit()
    conn.close()


def test_check_gate_says_when_check_items_would_be_refused(tmp_path):
    # Results stored under other thresholds or match rules: `check --items` refuses, so the dry run says so.
    from zotwise.checks.rows import thresholds
    from zotwise.checks.run import _threshold_key
    cfg = _cfg(tmp_path)
    assert wr.check_gate(cfg, SINCE)["stale"] == 0                          # no store yet
    _checks_store(cfg, "decided under older thresholds")
    assert wr.check_gate(cfg, SINCE)["stale"] == 1
    _checks_store(cfg, _threshold_key(thresholds(cfg)))
    assert wr.check_gate(cfg, SINCE)["stale"] == 0                          # the same thresholds
    cfg.checks_path.unlink()
    _checks_store(cfg, "decided under older thresholds", papers=0)
    assert wr.check_gate(cfg, SINCE)["stale"] == 0                          # nothing stored, nothing to redo


def test_the_note_gives_the_check_line():
    lines = LINES + [{"type": "check", "run_id": "K1", "started": "2026-11-25T00:50:00Z", "new_suspects": ["AAAA1111"],
                      "flagged_rows": 3, "flagged_keys": ["AAAA1111", "CCCC3333"]}]
    w = wn.week_of(lines, SINCE)
    assert wn.check_line(w) == ("Check: 1 new suspects, 3 flagged rows (new suspects AAAA1111; flagged in AAAA1111, "
                                "CCCC3333) (`uv run zotwise check --suspects`)")
    assert wn.check_line(wn.week_of(LINES, SINCE)) == "Check: not run"
    assert "## Check\n\nCheck: 1 new suspects" in wn.note_text(SINCE, SINCE, STEPS_OK, w, {}, [], {}, {}, [])
    assert wr.code_step("check", 4)["why"] == "zotwise check refused: the check thresholds are not set"


def test_the_check_line_counts_rows_citing_pages_the_pdf_lacks():
    lines = LINES + [{"type": "check", "run_id": "K1", "started": "2026-11-25T00:50:00Z", "new_suspects": [],
                      "flagged_rows": 0, "flagged_keys": [], "page_out_of_range_rows": 2,
                      "page_out_of_range_keys": ["BBBB2222"]}]
    w = wn.week_of(lines, SINCE)
    assert wn.check_line(w) == ("Check: 0 new suspects, 0 flagged rows, 2 rows citing pages the PDF lacks "
                                "(page out of range in BBBB2222)")
    # A run log line from before the outcome existed reads as none.
    old = wn.week_of(LINES + [{"type": "check", "run_id": "K0", "started": "2026-11-25T00:50:00Z",
                               "flagged_rows": 1, "flagged_keys": ["AAAA1111"]}], SINCE)
    assert wn.check_line(old) == "Check: 0 new suspects, 1 flagged rows (flagged in AAAA1111)"


def test_a_consolidate_that_applied_some_parts_is_partial_and_stops_the_run(tmp_path):
    # `consolidate: partial, parts 4 of 10` with the reason.
    cfg = _cfg(tmp_path)
    (tmp_path / "data").mkdir()
    old = {"type": "consolidate", "started": "2026-11-17T23:00:00Z", "parts_total": 10, "parts_applied": ["a"]}
    line = {"type": "consolidate", "started": "2026-11-25T00:40:00Z", "outcome": "refused", "reason": "safety check",
            "parts_total": 10, "parts_applied": [f"part-0{n}.yaml" for n in range(1, 5)],
            "parts": "parts 4 of 10 applied; part 5 refused"}
    log = tmp_path / "data" / "run_log.jsonl"
    log.write_text(json.dumps(old) + "\n" + json.dumps(line) + "\n")
    step = wr.consolidate_step(cfg, 1, SINCE)
    # A safety refusal (the session's outcome refused, exit 1) is a stop, not breakage: the step stays partial
    # in the note, carries no exit code, and the run reads stopped.
    why = "consolidate refused partway: parts 4 of 10 applied; part 5 refused (safety check)"
    assert step == {"status": "partial", "why": why}
    assert wn.outcome({**STEPS_OK, "consolidate": step}) == {"outcome": "stopped", "step": "consolidate", "why": why}
    assert "- Consolidate: partial (consolidate refused partway: parts 4 of 10 applied; part 5 refused" in \
        wn.note_text(SINCE, SINCE, {**STEPS_OK, "consolidate": step}, wn.Week(), {}, [], {}, {}, [])
    # The same parts ending on an error (exit 1, outcome failed) broke: still partial, and the run fails.
    log.write_text(json.dumps({**line, "outcome": "failed", "parts": "parts 4 of 10 applied; part 5 failed"}) + "\n")
    step = wr.consolidate_step(cfg, 1, SINCE)
    assert step == {"status": "partial", "why": "parts 4 of 10 applied; part 5 failed (safety check)", "code": "1"}
    out = wn.outcome({**STEPS_OK, "consolidate": step})
    assert out == {"outcome": "failed", "step": "consolidate", "why": step["why"], "code": "1"}
    # A refusal before any part applied is a stop too; every part applied, or an error, goes by the exit code.
    log.write_text(json.dumps({**line, "parts_applied": 0, "parts": "parts 0 of 10 applied; part 1 refused"}) + "\n")
    assert wr.consolidate_step(cfg, 1, SINCE) == {
        "status": "stopped", "why": "consolidate refused partway: parts 0 of 10 applied; part 1 refused (safety check)"}
    for applied, outcome in ((10, "refused"), (0, "failed")):
        log.write_text(json.dumps({**line, "parts_applied": applied, "outcome": outcome}) + "\n")
        assert wr.consolidate_step(cfg, 1, SINCE) == wr.code_step("consolidate", 1)
    log.write_text(json.dumps(old) + "\n")
    assert wr.consolidate_step(cfg, 0, SINCE) == {"status": "ok", "why": ""}


def test_merges_applied_counts_this_runs_consolidate_a_part_finished_one_included(tmp_path):
    cfg = _cfg(tmp_path)
    (tmp_path / "data").mkdir()
    assert wr.merges_applied(cfg, SINCE) == 0                        # no run log yet
    rows = [{"type": "consolidate", "started": "2026-11-17T23:00:00Z", "applied": 9},
            {"type": "consolidate", "started": "2026-11-25T00:40:00Z", "applied": 4, "parts_total": 10,
             "parts_applied": ["part-01.yaml"], "outcome": "usage_limit"},
            {"type": "summaries", "started": "2026-11-25T00:50:00Z", "applied": 7}]
    (tmp_path / "data" / "run_log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert wr.merges_applied(cfg, SINCE) == 4


def test_a_partial_consolidate_at_a_usage_limit_keeps_the_cap_mark(tmp_path):
    # Exit 3 after some parts: a subscription stop, so a Batch API step later in the run still runs; the note keeps
    # the parts. A partial that ended on a refusal or an error (exit 1) carries no cap mark.
    cfg = _cfg(tmp_path)
    (tmp_path / "data").mkdir()
    line = {"type": "consolidate", "started": "2026-11-25T00:40:00Z", "outcome": "usage_limit", "reason": None,
            "parts_total": 10, "parts_applied": [f"part-0{n}.yaml" for n in range(1, 5)],
            "parts": "parts 4 of 10 applied; part 5 usage limit"}
    (tmp_path / "data" / "run_log.jsonl").write_text(json.dumps(line) + "\n")
    step = wr.consolidate_step(cfg, 3, SINCE)
    assert step == {"status": "partial", "why": "parts 4 of 10 applied; part 5 usage limit", "cap": "1"}
    assert "- Consolidate: partial (parts 4 of 10 applied; part 5 usage limit" in wn.note_text(
        SINCE, SINCE, {**STEPS_OK, "consolidate": step}, wn.Week(), {}, [], {}, {}, [])
    assert "cap" not in wr.consolidate_step(cfg, 1, SINCE)


# The refusal fallback's lines in the note, one per step and model, only when one ran.

def test_the_note_has_a_refusal_fallback_line_per_step_only_when_one_ran():
    w = wn.week_of(LINES, SINCE)
    plain = wn.note_text(SINCE, SINCE, STEPS_OK, w, {}, [], {}, {}, [])
    assert "Refusal fallback (" not in plain and "never sent to another model" in plain
    lines = LINES + [
        {"type": "run", "run_id": "R3", "started": "2026-11-25T00:01:00Z",
         "refusal_fallback": [{"model": "claude-opus-5:high", "sent": 2, "ok": 1, "refused": 1}]},
        {"type": "summaries", "run_id": "S2", "started": "2026-11-25T00:30:00Z",
         "refusal_fallback": [{"model": "claude-opus-5:high", "sent": 3, "ok": 3, "refused": 0}]},
        {"type": "consolidate", "run_id": "C1-fallback1", "started": "2026-11-25T00:15:00Z",
         "refusal_fallback": [{"model": "claude-opus-5:high", "sent": 1, "ok": 1, "refused": 0}]}]
    w = wn.week_of(lines, SINCE)
    text = wn.note_text(SINCE, SINCE, STEPS_OK, w, {}, [], {}, {}, [], fallback_on=True)
    assert "Refusal fallback (claude-opus-5:high): 2 sent, 1 stored, 1 still refused" in text.split("## Consolidate")[0]
    assert "Refusal fallback (claude-opus-5:high): 1 sent, 1 stored, 0 still refused" in \
        text.split("## Consolidate")[1].split("## Summaries")[0]
    assert "Refusal fallback (claude-opus-5:high): 3 sent, 3 stored, 0 still refused" in \
        text.split("## Summaries")[1].split("## Equations")[0]
    assert "never sent to another model" not in text
    assert wn.weekly_line(SINCE, SINCE, STEPS_OK, w, 0, {}, {}, "n")["refusal_fallback"]["ingest"] == \
        {"claude-opus-5:high": [2, 1, 1]}
    assert "refusal_fallback" not in wn.weekly_line(SINCE, SINCE, STEPS_OK, wn.week_of(LINES, SINCE), 0, {}, {}, "n")


def test_a_paper_refused_then_extracted_by_the_fallback_is_ingested_only():
    # Listed under Ingested with the model that wrote it, not also under Refused.
    lines = LINES + [
        {"type": "run", "run_id": "R4", "started": "2026-11-25T00:05:00Z"},
        {"type": "paper", "run_id": "R4", "item_key": "EEEE5555", "outcome": "refused",
         "model_requested": "claude-opus-5-5"},
        {"type": "paper", "run_id": "R4", "item_key": "EEEE5555", "outcome": "ok", "model_requested": "claude-opus-5"}]
    w = wn.week_of(lines, SINCE)
    assert "EEEE5555" in w.ok and "EEEE5555" not in w.refused and w.refused == ["DDDD4444"]
    text = wn.note_text(SINCE, SINCE, STEPS_OK, w, {"EEEE5555": "Lee 2021 Membranes"}, [], {}, {}, [],
                        fallback_on=True)
    assert "[[Lee 2021 Membranes]] (claude-opus-5 after a refusal)" in text and "Refused: 1 (DDDD4444)" in text


def test_the_note_names_the_logs_size_and_unslimmed_transcripts(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg.data_dir.mkdir()
    (cfg.data_dir / "run_log.jsonl").write_text("".join(json.dumps(x) + "\n" for x in LINES))
    facts = tmp_path / "facts.json"
    facts.write_text(json.dumps({"concepts_refused": 0, "refused_lines": []}))
    monkeypatch.setenv("WEEKLY_RUN_FACTS", str(facts))
    log = cfg.data_dir / "logs" / "0.6.1" / "K1.log"
    log.parent.mkdir(parents=True)
    log.write_text(json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "r1", "content": "page text " * 300}]}}) + "\n")
    state = {"started": SINCE, **{f"step_{n}": "ok" for n in wn.STEPS}}
    text = Path(wr.report(cfg, state, 1795000000.0)["note"]).read_text()
    assert "## Logs\n\nLogs hold " in text
    assert "some transcripts are not slimmed (`uv run zotwise logs slim --apply`)." in text
    from zotwise.logs.slim import slim_file
    slim_file(log)
    text = Path(wr.report(cfg, state, 1795000000.0)["note"]).read_text()
    assert "every transcript is slimmed." in text


def test_the_logs_line_is_left_out_when_not_given():
    w = wn.week_of(LINES, SINCE)
    assert "## Logs\n\n- `/d/a.log`" in wn.note_text(SINCE, SINCE, STEPS_OK, w, {}, [], {}, {}, ["/d/a.log"])


def test_the_note_gives_the_concept_map_line():
    # The first line comes from a render before the second pass existed: no by_meaning, counted as none.
    lines = [*LINES, {"type": "map-place", "started": "2026-11-25T00:30:00Z", "placed": ["a", "b"], "unplaced": 1},
             {"type": "map-place", "started": "2026-11-25T00:50:00Z", "placed": ["c", "d"], "by_meaning": ["d"],
              "unplaced": 0}]
    w = wn.week_of(lines, SINCE)
    assert (w.map_placed, w.map_by_meaning, w.map_unplaced) == (4, 1, 0)
    text = wn.note_text(SINCE, "2026-11-25T01:00:00Z", STEPS_OK, w, {}, [], {}, {}, [])
    assert "Map: 4 new hubs placed (1 by meaning), 0 unplaced" in text
    # A week without a render on a map says nothing about the map.
    assert "## Concept map" not in wn.note_text(SINCE, "2026-11-25T01:00:00Z", STEPS_OK, wn.week_of(LINES, SINCE),
                                               {}, [], {}, {}, [])


# The first step after the preconditions: papers ticked in Discovery notes go to Zotero.

def _adds_store(cfg, rows):
    import sqlite3
    from zotwise.discovery.store import store_path
    path = store_path(cfg.data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE zotero_adds (cand_id INTEGER PRIMARY KEY, item_key TEXT, outcome TEXT, "
                 "added_at TEXT, note_file TEXT)")
    conn.executemany("INSERT INTO zotero_adds VALUES (?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


def test_add_ticked_is_a_step_of_the_note_after_the_preconditions():
    assert wn.STEPS[:3] == ("preconditions", "add_ticked", "ingest")
    steps = {**STEPS_OK, "add_ticked": {"status": "ok", "why": "2 added to Zotero, 1 already in Zotero"}}
    text = wn.note_text(SINCE, "2026-11-25T01:00:00Z", steps, wn.Week(), {}, [], {}, {}, [])
    assert "- Add ticked papers: ok (2 added to Zotero, 1 already in Zotero)" in text


def test_add_ticked_counts_what_this_run_added(tmp_path):
    cfg = _cfg(tmp_path)
    _adds_store(cfg, [(1, "K1", "added", "2026-11-24T23:30:00.500000+00:00", "n.md"),
                      (2, "K2", "already", "2026-11-24T23:31:00+00:00", "n.md"),
                      (3, "K3", "added", "2026-11-20T10:00:00+00:00", "n.md")])   # an earlier run's
    assert wr.add_step(cfg, 0, SINCE) == {"status": "ok", "why": "1 added to Zotero, 1 already in Zotero"}


def test_add_ticked_counts_follow_the_commands_own_line_so_skips_and_repeats_show(tmp_path):
    cfg = _cfg(tmp_path)
    _adds_store(cfg, [(1, "K1", "added", "2026-11-24T23:30:00.500000+00:00", "n.md")])
    said = "Ticked papers: 1 added to Zotero, 3 already in Zotero, 2 with no identifier, not added\n"
    assert wr.add_step(cfg, 0, SINCE, said) == {
        "status": "ok", "why": "1 added to Zotero, 3 already in Zotero, 2 with no identifier, not added"}
    # Ticked lines the run left are counted too, behind papers still waiting for Zotero as well.
    for more in ("", ", 1 waiting (Zotero does not answer (refused, timeout))"):
        said = f"Ticked papers: 1 added to Zotero, 3 already in Zotero{more}, 2 ticked lines left\n"
        assert wr.add_step(cfg, 0, SINCE, said)["why"] == (
            "1 added to Zotero, 3 already in Zotero, 2 ticked lines left (its run log names them)")
    # Without the line (nothing kept) the store's counts stand, as before.
    assert wr.add_step(cfg, 0, SINCE, "")["why"] == "1 added to Zotero, 0 already in Zotero"


def test_add_ticked_counts_come_from_the_commands_run_log(tmp_path):
    # The run log keeps the result line whatever reached the terminal: the first add-ticked log of this run counts.
    cfg = _cfg(tmp_path)
    runs = cfg.data_dir / "logs" / "runs"
    runs.mkdir(parents=True)
    line = "2026-11-24 18:31:00,120 INFO zotwise.run: Ticked papers: {} added to Zotero, 0 already in Zotero{}\n"
    (runs / "20261124T233000Z-discovery-add-ticked.log").write_text(line.format(9, ""))       # before the run
    (runs / "20261124T233100Z-discovery-add-ticked.log").write_text(line.format(1, ", 2 with no identifier, not added"))
    (runs / "20261124T235000Z-discovery-add-ticked.log").write_text(line.format(7, ""))       # a later hand run
    assert wr.add_step(cfg, 0, "2026-11-24T23:30:30Z") == {
        "status": "ok", "why": "1 added to Zotero, 0 already in Zotero, 2 with no identifier, not added"}


def test_a_failed_add_ticked_is_failed_and_does_not_stop_the_run(tmp_path):
    cfg = _cfg(tmp_path)
    step = wr.add_step(cfg, 2, SINCE)
    assert step["status"] == "failed" and "Zotero did not answer" in step["why"] and "wait" in step["why"]
    assert "a lock was still held" in wr.add_step(cfg, 5, SINCE)["why"]
    _adds_store(cfg, [(1, "K1", "added", "2026-11-25T00:00:00+00:00", "n.md")])
    some = wr.add_step(cfg, 1, SINCE)
    assert some["status"] == "failed" and some["why"].startswith("1 added to Zotero, 0 already in Zotero;")
    # 1 is also a library read that failed though Zotero answered (it moved under the read), so the note says both.
    assert "a Zotero write or the library read failed; see its run log" in some["why"]
    steps = {**STEPS_OK, "add_ticked": step}
    assert wn.outcome(steps)["outcome"] == "completed"


def test_add_ticked_off_is_skipped(tmp_path):
    cfg = _cfg(tmp_path, 'discovery_add_collection = ""\n')
    assert wr.add_step(cfg, 0, SINCE) == {"status": "skipped", "why": "off (discovery_add_collection is empty)"}


def test_the_usage_text_names_the_add_ticked_step():
    text = (REPO_ROOT / "scripts" / "weekly_run.sh").read_text()
    usage = text[text.index("Usage: scripts/weekly_run.sh"):text.index("\nEOF")]
    assert "ticked" in usage and "Zotero" in usage


def test_the_note_says_when_each_usage_reading_was_taken_and_what_the_batch_api_cost():
    lines = [{"type": "run", "run_id": "r1", "started": SINCE, "route": "batch_api", "usd_spent": 1.25},
             {"type": "summaries", "run_id": "s1", "started": SINCE, "usd_spent": 0.5},
             {"type": "run", "run_id": "old", "started": "2020-01-01T00:00:00Z", "usd_spent": 9.0}]
    w = wn.week_of(lines, SINCE)
    assert w.usd_spent == pytest.approx(1.75)
    text = wn.note_text(SINCE, "2026-11-25T01:00:00Z", STEPS_OK, w, {}, [],
                        {"five": 0.0, "weekly": 12.0, "at": "2026-11-24 18:30 CET"},
                        {"five": 30.0, "weekly": 20.5, "at": "2026-11-25 01:00 CET"}, [])
    assert "Weekly window: 12% before (read 2026-11-24 18:30 CET), 20.5% after (read 2026-11-25 01:00 CET)" in text
    assert "Spent on the Batch API: $1.75" in text
    line = wn.weekly_line(SINCE, "2026-11-25T01:00:00Z", STEPS_OK, w, 0, {}, {}, "n.md")
    assert line["usd_spent"] == pytest.approx(1.75)


def test_the_usage_reading_carries_the_time_of_its_log(tmp_path):
    data = tmp_path / "data"
    logs = data / "logs"
    logs.mkdir(parents=True)
    event = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
        "five_hour": {"utilization": 0.1, "resetsAt": 4e9}, "seven_day": {"utilization": 0.2, "resetsAt": 4e9}}}}
    log = logs / "session.log"
    log.write_text(json.dumps(event) + "\n")
    import os
    os.utime(log, (1_700_000_000, 1_700_000_000))
    u = wr.usage(data, 60.0, 1_700_000_100)
    assert u["at"] == wr.auto_usage.local(1_700_000_000)
    assert wr.usage(tmp_path / "none", 60.0, 1_700_000_100)["at"] == ""


def test_refused_reads_the_summaries_store_when_no_facts_are_given(tmp_path, monkeypatch):
    """Without WEEKLY_RUN_FACTS the note's refused concepts come from the summaries store, this run's marks only."""
    import contextlib
    import io
    from summaries_fakes import FakeSummarize, library
    from zotwise.summaries import inputs as inputs_mod
    from zotwise.summaries.run import SummaryOptions, run_summaries
    from zotwise.summaries.store import read_refused
    monkeypatch.delenv("WEEKLY_RUN_FACTS", raising=False)
    cfg, z, skill = library(tmp_path)
    monkeypatch.setattr(inputs_mod, "BATCH_MAX", 3)
    fake = FakeSummarize(modes=["refused", "ok", "ok", "ok", "ok"], data_dir=cfg.data_dir)
    with contextlib.redirect_stderr(io.StringIO()):
        assert run_summaries(cfg, SummaryOptions(), extractor=fake, out=io.StringIO(), skill_dir=skill,
                             verbose=True) == 0
    run_id = read_refused(cfg.summaries_path)[0].run_id
    got = wr.refused(cfg, [run_id])
    assert got["count"] == 3 and any("summaries" in line for line in got["lines"]), got
    assert wr.refused(cfg, ["another-run"]) == {"count": 0, "lines": []}
    # The retry command names the configured list's model, not a fixed one.
    import dataclasses
    listed = dataclasses.replace(cfg, summary_refusal_models=(("claude-sonnet-5-5", "high"), ("claude-opus-5", "high")))
    assert wr.refused(listed, [run_id])["lines"][-1].endswith("--model claude-sonnet-5-5")


def test_the_check_refusal_the_weekly_run_reads_is_the_one_check_prints():
    # The weekly run tells a refused `check --items` from a failure by the start of the command's own line; the
    # weekly run's fake check prints that line in full.
    from zotwise.checks.run import ITEMS_REFUSED
    from test_weekly_run import FAKE_ZOTWISE
    assert ITEMS_REFUSED.startswith(wr.CHECK_REFUSED)
    assert ITEMS_REFUSED.replace("`", "\\`") in FAKE_ZOTWISE


# A run stopped by a signal, and the run after one that ended without an end line

SIGNAL_WHY = "stopped by SIGTERM (a Stop from the app, a restart or logout, or the job was unloaded)"
CTRL_C_WHY = "stopped by Ctrl-C"


def test_a_signal_stop_is_the_outcome_and_the_notification_says_how_to_resume():
    steps = {**STEPS_OK, "check": {"status": "stopped", "why": "zotwise check exited 1; see its run log"},
             "render": {"status": "stopped", "why": SIGNAL_WHY}}
    out = wn.outcome(steps)
    assert (out["step"], out["why"]) == ("render", SIGNAL_WHY)      # the run ended there, whatever stopped before
    w = wn.Week(ok=["AAAA1111"])
    assert wn.notification(w, 0, out) == (f"Scheduled ingest {SIGNAL_WHY} at render (1 papers, 0 summaries); "
                                          "run `scripts/weekly_run.sh --now`")
    text = wn.note_text(SINCE, SINCE, steps, w, {}, [], {}, {}, [])
    assert f"Outcome: stopped at render: {SIGNAL_WHY}." in text
    assert "Nothing resumes it on its own: run `scripts/weekly_run.sh --now`." in text


def test_a_ctrl_c_stop_is_a_signal_stop_too():
    # Ctrl-C's why names no signal, and is still the run's outcome and still says how to resume.
    steps = {**STEPS_OK, "check": {"status": "stopped", "why": "zotwise check exited 1; see its run log"},
             "render": {"status": "stopped", "why": CTRL_C_WHY}}
    out = wn.outcome(steps)
    assert (out["step"], out["why"]) == ("render", CTRL_C_WHY)
    assert wn.notification(wn.Week(ok=["AAAA1111"]), 0, out) == (
        "Scheduled ingest stopped by Ctrl-C at render (1 papers, 0 summaries); run `scripts/weekly_run.sh --now`")
    text = wn.note_text(SINCE, SINCE, steps, wn.Week(), {}, [], {}, {}, [])
    assert "Nothing resumes it on its own: run `scripts/weekly_run.sh --now`." in text


def test_a_run_stopped_with_the_old_wording_still_reads_as_a_signal_stop():
    # Notes and run log lines written before the wording changed.
    old = "stopped by SIGTERM (the Mac restarted or logged out, or the job was unloaded)"
    out = wn.outcome({**STEPS_OK, "render": {"status": "stopped", "why": old}})
    assert out["why"] == old and wn.notification(wn.Week(), 0, out).endswith("run `scripts/weekly_run.sh --now`")



def test_a_signal_during_the_note_is_said_under_the_outcome_once_and_in_the_notification(tmp_path):
    text = wn.note_text(SINCE, SINCE, STEPS_OK, wn.Week(ok=["AAAA1111"]), {}, [], {}, {}, [])
    note = tmp_path / "Weekly run.md"
    note.write_text(text)
    got = wr.during_note(note, "SIGTERM", "Scheduled ingest: 1 papers, 0 summaries")
    assert got == {"notification": "Scheduled ingest: 1 papers, 0 summaries; stopped during the note (SIGTERM)"}
    lines = note.read_text().splitlines()
    at = lines.index("Outcome: completed.")
    assert lines[at + 1] == wn.during_note_line("SIGTERM") and "--now" not in lines[at + 1]
    wr.during_note(note, "SIGTERM", "x")
    assert note.read_text().count("Stopped during the note") == 1
    # No note written (the report never got that far): only the notification says it.
    assert wr.during_note(tmp_path / "none written", "SIGHUP", "y") == {"notification": "y; stopped during the note (SIGHUP)"}

START = "2026-12-15 18:30:00 start: weekly run (max papers 40); usage 5-hour 3%, weekly 2%; pid 4321"


@pytest.mark.parametrize("lines, alive, said", [
    ([START, "2026-12-15 18:30:05 preconditions: ok", "2026-12-15 20:26:39 add_ticked: ok"], False,
     {"started": "2026-12-15 18:30:00", "last_line_at": "2026-12-15 20:26:39"}),
    ([START, "2026-12-15 20:26:39 add_ticked: ok", "2026-12-15 20:27:00 end: completed"], False, None),
    ([START, "2026-12-15 20:26:39 add_ticked: ok"], True, None),                 # still running
    (["2026-12-08 18:30:00 start: weekly run (max papers 40); usage 1%, weekly 1%", "2026-12-08 19:00:00 ingest: ok"],
     True, {"started": "2026-12-08 18:30:00", "last_line_at": "2026-12-08 19:00:00"}),   # a start line with no pid
    ([], False, None),
])
def test_the_previous_run_without_an_end_line(lines, alive, said):
    assert wn.previous_without_end(lines, lambda pid: alive) == said


def test_a_young_previous_run_with_no_pid_may_still_be_running_as_status_reads_it():
    # A start line with no pid (written before the script recorded one) started minutes ago: the note does not
    # call it dead, as status reads it unknown; two days on, both read it stopped.
    from datetime import datetime
    lines = ["2026-12-15 18:30:00 start: weekly run (max papers 40); usage 1%, weekly 1%",
             "2026-12-15 18:31:00 ingest: ok"]
    started = datetime(2026, 12, 15, 18, 30).timestamp()
    assert wn.previous_without_end(lines, lambda pid: False, now=started + 600) is None
    assert wn.previous_without_end(lines, lambda pid: False, now=started + wn.OPEN_MAX_S + 60) == {
        "started": "2026-12-15 18:30:00", "last_line_at": "2026-12-15 18:31:00"}


def test_a_previous_run_from_before_the_last_boot_ended_though_its_pid_is_in_use():
    # A restart killed it and a new process now has its pid: as the status reads it, it stopped.
    from datetime import datetime
    lines = [START, "2026-12-15 20:26:39 add_ticked: ok"]
    after = datetime(2026, 12, 15, 21, 0).timestamp()
    before = datetime(2026, 12, 15, 9, 0).timestamp()
    assert wn.previous_without_end(lines, lambda pid: True, booted=after) == {
        "started": "2026-12-15 18:30:00", "last_line_at": "2026-12-15 20:26:39"}
    assert wn.previous_without_end(lines, lambda pid: True, booted=before) is None


def test_the_note_names_the_previous_run_that_ended_without_an_end_line():
    # The last line in weekly_run.log is not when the run died (the steps log little there while they run), so
    # the note gives it as the last line's time, not as an end; the date is said once.
    previous = {"started": "2026-12-15 18:30:00", "last_line_at": "2026-12-15 18:30:26"}
    text = wn.note_text(SINCE, SINCE, STEPS_OK, wn.Week(), {}, [], {}, {}, [], previous=previous)
    assert ("Last run, started 2026-12-15 18:30:00, ended without an end line; its last line in weekly_run.log "
            "was at 18:30:26.") in text
    assert "ended without an end line at" not in text
    # A last line on a later day than the start gives its date too.
    late = {"started": "2026-12-15 18:30:00", "last_line_at": "2026-12-16 00:10:02"}
    assert ("its last line in weekly_run.log was at 2026-12-16 00:10:02." in
            wn.note_text(SINCE, SINCE, STEPS_OK, wn.Week(), {}, [], {}, {}, [], previous=late))
    assert "without an end line" not in wn.note_text(SINCE, SINCE, STEPS_OK, wn.Week(), {}, [], {}, {}, [])


def test_the_run_log_line_comes_before_the_note(tmp_path, monkeypatch):
    # A run cut short after the line still leaves what status and the next run read.
    cfg = _cfg(tmp_path)
    (tmp_path / "data").mkdir()
    order = []
    real_write = Path.write_text

    def write_text(self, *a, **k):
        if self.suffix == ".md":
            order.append("note" if (tmp_path / "data" / "run_log.jsonl").exists() else "note before the line")
        return real_write(self, *a, **k)
    monkeypatch.setattr(Path, "write_text", write_text)
    monkeypatch.setattr(wr, "waiting_lines", lambda cfg, now: [])
    monkeypatch.setattr(wr, "open_batch_lines", lambda cfg: [])
    wr.report(cfg, {"started": SINCE, **{f"step_{n}": "ok" for n in wn.STEPS}}, 1795000000.0)
    assert order == ["note"]


def test_the_plist_gives_launchd_a_minute_to_stop_the_run(tmp_path):
    got = plistlib.loads(wr.plist(_cfg(tmp_path), Path("/repo"), "/usr/bin"))
    assert got["ExitTimeOut"] == 60


NO_PID = "2026-12-15 18:30:00 start: weekly run (max papers 40); usage 5-hour 3%, weekly 2%"


def test_a_previous_run_with_no_pid_reads_as_the_status_reads_it():
    from datetime import datetime
    lines = [NO_PID, "2026-12-15 20:26:39 add_ticked: ok"]
    named = {"started": "2026-12-15 18:30:00", "last_line_at": "2026-12-15 20:26:39"}
    started = datetime(2026, 12, 15, 18, 30).timestamp()
    # Started before the last boot: a restart killed it, so it is named at once.
    assert wn.previous_without_end(lines, lambda pid: True, booted=started + 3600, now=started + 7200) == named
    # Started after the boot and under two days old: it may still be going, so nothing is said.
    assert wn.previous_without_end(lines, lambda pid: True, booted=started - 3600, now=started + 7200) is None
    assert wn.previous_without_end(lines, lambda pid: True, booted=None, now=started + 7200) is None
    # Past two days with no end line: stopped.
    assert wn.previous_without_end(lines, lambda pid: True, booted=started - 3600,
                                   now=started + 3 * 24 * 3600) == named
