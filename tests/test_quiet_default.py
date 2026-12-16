"""The quiet default: lists cut to a few examples, per-item lines on the live line, one start line and one usage
line for model work, stage lines when piped."""

import io
import json
import os
import time

from zotwise import console, sessions
from zotwise.console import cut, examples, item, run_console, stage
from zotwise.run_lines import start_line, usage_line


def test_a_long_list_is_cut_to_five_and_a_count():
    rows = [f"  K{i}" for i in range(8)]
    assert cut(rows) == rows[:5] + ["  +3 more (--verbose lists them all)"]
    assert cut(rows[:5]) == rows[:5]
    assert examples([f"K{i}" for i in range(7)]) == "K0, K1, K2, K3, K4, +2 more; --verbose lists them all"


def test_verbose_lists_everything(verbose):
    rows = [f"  K{i}" for i in range(8)]
    assert cut(rows) == rows and examples(["a", "b", "c", "d", "e", "f"]) == "a, b, c, d, e, f"


def test_an_item_line_prints_when_piped_and_goes_to_the_log_on_a_terminal(tmp_path):
    piped = io.StringIO()
    with run_console(tmp_path, "r1", out=piped, err=io.StringIO(), verbose=False):
        item("ok  K1")
        item("failed  K2", problem=True)
    assert "ok  K1" in piped.getvalue() and "failed  K2" in piped.getvalue()

    term = io.StringIO()
    con = console.Console(term, io.StringIO(), tmp_path / "r2.log", False, live=True)
    with con.running():
        item("ok  K1")
        item("failed  K2", problem=True)
    shown = console.plain(term.getvalue())
    assert "ok  K1" not in shown and "failed  K2" in shown
    assert "ok  K1" in (tmp_path / "r2.log").read_text()          # the log keeps every item line


def test_a_stage_prints_one_plain_line_when_piped(tmp_path):
    out = io.StringIO()
    with run_console(tmp_path, "r", out=out, err=io.StringIO(), verbose=False):
        with stage("scores (3)"):
            pass
    assert "scores (3) ..." in out.getvalue()


def test_the_start_line_names_model_route_workers_and_caps():
    sessions.configure(sessions.Settings(workers=3, thresholds=sessions.Thresholds(80, 55)))
    assert start_line("claude-opus-5-5", "high") == \
        "Start: model claude-opus-5-5, effort high, route subscription, 3 workers; caps 5-hour 80%, weekly 55%"
    assert start_line("m", "low", "batch_api", 12.5, workers=1) == \
        "Start: model m, effort low, route batch_api, 1 worker; USD cap $12.5"
    sessions.configure(sessions.Settings(thresholds=sessions.Thresholds(100, 100)))
    assert start_line("m", None).endswith("1 worker; usage caps off")


def test_the_start_line_per_route():
    sessions.configure(sessions.Settings(workers=2, thresholds=sessions.Thresholds(80, 55)))
    # Subscription with a dollar cap: the Batch API is the fallback after a real usage limit.
    assert start_line("m", "low", "subscription", 5.0) == (
        "Start: model m, effort low, route subscription, 2 workers; caps 5-hour 80%, weekly 55%; "
        "Batch API fallback after a real usage limit, USD cap $5")
    # The Batch API route names its dollar cap, or says there is none, and no usage caps.
    assert start_line("m", "low", "batch_api", None, workers=2) == \
        "Start: model m, effort low, route batch_api, 2 workers; no USD cap set"
    assert start_line("m", None, "batch_api", 12.5, workers=1) == \
        "Start: model m, route batch_api, 1 worker; USD cap $12.5"


def test_the_usage_line_reads_the_newest_session_log(tmp_path):
    assert usage_line(tmp_path) == "Usage now: no reading found"
    soon = time.time() + 3600
    event = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
        "five_hour": {"utilization": 0.42, "resetsAt": soon}, "seven_day": {"utilization": 0.61, "resetsAt": soon}}}}
    log = tmp_path / "s.log"
    log.write_text(json.dumps(event) + "\n")
    # The reading is the newest session log's, which may be hours old. The usage event carries no time of its
    # own, so the line gives what is known: when the log was last written (which is no earlier than the reading).
    assert usage_line(tmp_path) == "Usage now: 5-hour 42%, weekly 61% (log last written just now)"
    os.utime(log, (time.time() - 2 * 3600, time.time() - 2 * 3600))
    assert usage_line(tmp_path) == "Usage now: 5-hour 42%, weekly 61% (log last written 2 h ago)"
    os.utime(log, (time.time() - 5 * 60, time.time() - 5 * 60))
    assert usage_line(tmp_path) == "Usage now: 5-hour 42%, weekly 61% (log last written 5 min ago)"
    assert usage_line(None) is None
