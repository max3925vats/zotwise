"""The lines other programs read from zotwise's output and logs. Terminal output may change freely; these may
not, so each is pinned here by name: a change that breaks one fails in this file first."""

import importlib.util
import io
import json
import re

import pytest

from zotwise.config import REPO_ROOT
from zotwise.console import run_console, say
from zotwise.discovery.backlog.triage import BACKFILL_RESULT_PREFIX, RESULT_PREFIX
from zotwise.ingest.transcript import LOGIN_LINE, login_stop
from zotwise.summaries.command import NAME_PROBLEM
from zotwise.usage import decide

from ingest_fakes import config


def _script_module(name: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


au = _script_module("auto_usage")
wr = _script_module("weekly_report")
SCRIPTS = REPO_ROOT / "scripts"


# auto_run.log: `YYYY-MM-DD HH:MM:SS <message>`, read by weekly_report.auto_step by the `done: ` and `stop: ` prefixes.

def test_auto_run_log_done_and_stop_lines_are_read_by_the_weekly_report():
    log = ["2026-11-30 10:00:00 batch: under the caps; running ingest --limit 10",
           "2026-11-30 10:20:00 done: exit 0 and nothing extracted (queue empty); 12 in all"]
    assert wr.auto_step(log, 0) == {"status": "ok", "why": "exit 0 and nothing extracted (queue empty); 12 in all"}
    stopped = ["2026-11-30 10:00:00 stop: zotwise exited 1; its full output: x.log"]
    assert wr.auto_step(stopped, 1)["why"] == "zotwise exited 1; its full output: x.log"


def test_a_backlog_runs_tagged_lines_are_never_the_weekly_steps_own():
    # A backlog batch that ends or stops while the weekly run's step runs must not decide that step's result.
    own = "2026-11-30 10:20:00 done: exit 0 and nothing extracted (queue empty); 12 in all"
    other = ["2026-11-30 10:20:05 [pid 4242] stop: zotwise exited 1; its full output: x.log",
             "2026-11-30 10:20:06 [pid 4242] hold (pid 4242): a weekly run is in progress"]
    assert wr.auto_step([own, *other], 0) == wr.auto_step([own], 0)


def test_weekly_cap_stop_line_comes_from_the_usage_decision():
    # auto_run.sh writes `stop: ${READ_message}`; the weekly report spots the cap by WEEKLY_CAP.
    reading = {"seven_day": {"pct": 70.0, "resets": 0}, "five_hour": {"pct": 0.0, "resets": 0},
               "rejected": False, "type": "", "rejected_resets": 0}
    message = decide(reading, 90, 60, 6, 0)["message"]
    line = f"2026-11-30 10:00:00 stop: {message}"
    assert line.split(" ", 2)[2].startswith(wr.WEEKLY_CAP)
    assert wr.auto_step([line], 0)["status"] == "stopped"


def test_scripts_still_write_their_log_prefixes():
    run, backlog = (SCRIPTS / "auto_run.sh").read_text(), (SCRIPTS / "auto_backlog.sh").read_text()
    assert "$(date '+%Y-%m-%d %H:%M:%S') $*" in run
    # The backlog script shares the log with a weekly run going on beside it, so its lines carry its process id.
    assert "$(date '+%Y-%m-%d %H:%M:%S')" in backlog and '"$now [pid $$] ' in backlog
    for text in (run, backlog):
        assert 'say "done: ' in text and 'say "stop: ' in text
    assert 'say "stop: ${READ_message}' in run


# The login line: auto_run.sh greps a run log for this phrase after exit 2.

def test_login_line_holds_the_phrase_auto_run_greps_for():
    phrase = "claude is not logged in"
    assert f'grep -q "{phrase}"' in (SCRIPTS / "auto_run.sh").read_text()
    assert LOGIN_LINE.startswith(phrase) and login_stop("KEY", "401").startswith(phrase)


# run_log.jsonl: one JSON object per line, found by its `type` and `started` (auto_usage, weekly_note).

def test_run_log_lines_are_read_by_type_and_start(tmp_path):
    log = tmp_path / "run_log.jsonl"
    rows = [{"type": "run", "started": "2026-11-30T10:00:00Z", "outcomes": {"ok": 3}},
            {"type": "summaries", "started": "2026-11-30T11:00:00Z", "concepts_ok": 7, "batches": 2, "batches_ok": 2}]
    log.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert au.ran_ok(log, "2026-11-30T09:00:00Z") == 3
    assert au.summaries_run(log, "2026-11-30T09:00:00Z")["ok"] == 7


# The triage result line: written to the run log by every backlog and backfill triage, read by auto_usage.

@pytest.mark.parametrize("kind, prefix", [("backlog", RESULT_PREFIX), ("backfill", BACKFILL_RESULT_PREFIX)])
@pytest.mark.parametrize("verbose", [False, True])
def test_triage_result_line_in_a_real_run_log_is_found(tmp_path, kind, prefix, verbose):
    assert au.PREFIXES[kind] == prefix
    data = {"exit_reason": "done", "queue_left": 0, "route": "subscription", "triaged": 4, "usd_spent": 0.0,
            "window_id": 1, "window_status": "done"}
    run_id = f"20261130T100000Z-discovery-{kind}-triage"
    with run_console(tmp_path, run_id, out=io.StringIO(), err=io.StringIO(), verbose=verbose):
        say(prefix + json.dumps(data, sort_keys=True))
    got = au.backlog_result(tmp_path / "logs" / "runs", 0, kind)
    assert got["found"] == 1 and got["triaged"] == 4 and got["exit_reason"] == "done"


# --parse-only: auto_run.sh and auto_backlog.sh show the last line of a refusal as the reason.

def test_parse_only_refusal_ends_with_its_reason(tmp_path, monkeypatch, capsys):
    from zotwise.ingest import command
    monkeypatch.setattr(command, "load_config", lambda: config(tmp_path))
    assert command.ingest_main(["--bogus", "--limit", "1", "--parse-only"], io.StringIO()) != 0
    last = capsys.readouterr().err.strip().splitlines()[-1]
    assert "--bogus" in last
    for script in ("auto_run.sh", "auto_backlog.sh"):
        assert "tail -n 1" in (SCRIPTS / script).read_text()


# Unknown concept names: one tab-separated line each on stderr, read by `auto_usage.py groups --problems`.

def test_unknown_concept_lines_match_the_groups_reader():
    assert au.NAME_PROBLEM == NAME_PROBLEM
    groups = [[(1, "Alpha"), (2, "Bogus")]]
    checked = f"{NAME_PROBLEM}\tBogus\tnot a qualifying concept\n"
    assert au.name_problems(groups, checked) == ["line 2: 'Bogus' not a qualifying concept"]


# zotwise mcp --print-config: bare JSON for the desktop configuration.

def test_print_config_is_bare_json(capsys):
    from zotwise.ask.command import mcp_main
    assert mcp_main(["--print-config"]) == 0
    assert "mcpServers" in json.loads(capsys.readouterr().out)


def test_mcp_server_prints_nothing_of_its_own_on_stdout():
    # stdout is the JSON-RPC channel: the server module writes nothing there itself.
    text = (REPO_ROOT / "src" / "zotwise" / "ask" / "command.py").read_text()
    calls = re.findall(r"print\(|sys\.stdout\.write", text)
    assert len(calls) == 1      # the --print-config block only


# Discovery notes: the past-notes updater and the tick reader find items by these lines, the app by the headings.

def test_discovery_note_headings_and_passed_over_callout_are_fixed():
    from zotwise.discovery import note
    from zotwise.discovery.pastnotes import ADDED_HEADING, QUOTE
    assert dict(note.TITLES) == {"read": "Read", "preprint": "Preprints (not peer reviewed)",
                                 "scholar_alert": "From your Scholar Alerts", "could_not_triage": "Could not triage"}
    assert note.TOP_NOT_TITLE == "Highest-scored papers triage passed over" and ADDED_HEADING == "## Added to library"
    item = note.Item(7, "T", "J", 2026, "Lee", True, "10.9/x", "Off topic", "not", (), ("journal",), False, 0.5)
    lines = note.passed_over_lines([item], lambda h: h)
    assert lines[:3] == ["## Highest-scored papers triage passed over", "",
                         "> [!note]- 1 paper triage judged not worth reading, highest score first"]
    assert all(line.startswith(QUOTE) for line in lines[2:-1]) and lines[-1] == ""


# The discovery run's live progress lines: the app's job view and anyone tailing the log read them.

def test_discovery_progress_lines_are_fixed():
    from zotwise.discovery.progress import Ticker, feed_line, step_line
    assert feed_line("journal", 1234, 120, 56, 42) == "journal feed done: 1,234 items, 120 new, 56 requests, 42 s"
    assert (step_line("preprints", {"crossref": 2310, "arxiv": 24}, 7500)
            == "preprints done in 2 h 5 min; requests arxiv 24, crossref 2,310")
    clock = [0.0]
    ticker = Ticker("preprints", "looked up", 4800, clock=lambda: clock[0],
                    reading=lambda: {"crossref": int(clock[0]), "arxiv": 24, "biorxiv": 310})
    ticker.before = {}
    clock[0] = 2310.0
    assert (ticker.line(1200, 37, clock[0])
            == "preprints 1,200 of 4,800 looked up, 37 found; requests arxiv 24, biorxiv 310, crossref 2,310; "
               "about 2 h left")
