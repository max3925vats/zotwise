"""Unattended backlog triage: the helper's backlog
readings (scripts/auto_usage.py) and scripts/auto_run.sh handing `discovery backlog triage` to
scripts/auto_backlog.sh, end to end on a fake zotwise."""

import importlib.util
import json
import re
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from datetime import datetime
from typing import Any, Dict, List, Optional

import pytest

import script_procs
from zotwise.config import DEFAULT_API_USD_CAP, REPO_ROOT

SCRIPT = REPO_ROOT / "scripts" / "auto_run.sh"
_spec = importlib.util.spec_from_file_location("auto_usage", REPO_ROOT / "scripts" / "auto_usage.py")
au = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(au)
PREFIX = "backlog-triage-result: "


def _result(**kw: Any) -> str:
    base = {"window_id": 1, "route": "subscription", "triaged": 200, "usd_spent": 0.0, "queue_left": 100,
            "window_status": "open", "exit_reason": "limit"}
    base.update(kw)
    return PREFIX + json.dumps(base)


# The helper.

def test_backlog_result_reads_the_newest_log_since(tmp_path):
    runs = tmp_path / "logs" / "runs"
    runs.mkdir(parents=True)
    old = runs / "1-discovery-backlog-triage.log"
    old.write_text(_result(triaged=5) + "\n")
    os.utime(old, (100, 100))
    assert au.backlog_result(runs, 200) == {"found": 0}
    new = runs / "2-discovery-backlog-triage.log"
    new.write_text("noise\n" + _result(triaged=7, usd_spent=1.25, exit_reason="cap") + "\nLog: x\n")
    got = au.backlog_result(runs, 200)
    assert got["found"] == 1 and got["triaged"] == 7 and got["usd_spent"] == 1.25 and got["exit_reason"] == "cap"
    (runs / "3-discovery-ingest.log").write_text(_result(triaged=99) + "\n")      # another command: ignored
    assert au.backlog_result(runs, 200)["triaged"] == 7


def test_backlog_cap():
    assert au.backlog_cap(25, 50, 0) == {"action": "run", "cap": 25, "left": 50}
    assert au.backlog_cap(25, 50, 40) == {"action": "run", "cap": 10, "left": 10}
    assert au.backlog_cap(25, 50, 50)["action"] == "stop"
    assert au.backlog_cap(25, 50, 51.5)["action"] == "stop"


def test_usd_cap_per_run_from_config(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text("api_usd_cap_per_run = 12.5\n")
    assert au.usd_cap_per_run(cfg) == 12.5
    # With no value in config.toml, the per-run cap is zotwise's own default, never a number of the script's.
    cfg.write_text("")
    assert au.usd_cap_per_run(cfg) == DEFAULT_API_USD_CAP == 20.0


def _now_line(text):
    return f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}\n"


def test_the_helper_says_whether_a_weekly_run_is_in_progress(tmp_path):
    assert au.weekly_run(tmp_path, time.time()) == {"running": 0, "words": ""}
    log = tmp_path / "weekly_run.log"
    log.write_text(_now_line("start: weekly run"))
    got = au.weekly_run(tmp_path, time.time())
    assert got["running"] == 1 and got["words"].startswith("a weekly run is in progress (started ")
    log.write_text(log.read_text() + _now_line("end: completed"))
    assert au.weekly_run(tmp_path, time.time())["running"] == 0


# The script, on a fake zotwise.

FAKE_ZOTWISE = r"""#!/usr/bin/env bash
for a in "$@"; do [[ "$a" == --parse-only ]] && { echo "$*" >> "$FAKE_DIR/parsed"; exit 0; }; done
if [[ "$1 $3" == "discovery status" ]]; then echo "discovery $2 status (fake)"; exit 0; fi
for a in "$@"; do [[ "$a" == --left ]] && { echo "arm (fake): 0 of 500 judged, 500 left"; exit 0; }; done
echo "$*" >> "$FAKE_DIR/calls"
n=$(wc -l < "$FAKE_DIR/calls" | tr -d ' ')
# With $FAKE_DIR/block, the batch starts a stand-in for a claude session in a session of its own
# (script_procs.SESSION_PY), touches $FAKE_DIR/blocked and runs until a signal. It ends as every zotwise command does
# on SIGTERM or SIGHUP: the first one is recorded in $FAKE_DIR/signals, ends the session and exits 128 + the signal,
# and a later one is ignored. With $FAKE_DIR/slow_stop it takes a second first, as sessions take a moment to end,
# and records the last line of auto_run.log as it ends, in $FAKE_DIR/log_at_end.
if [[ -f "$FAKE_DIR/block" ]]; then
  stop() {
    trap '' TERM HUP
    echo "$1" >> "$FAKE_DIR/signals"
    kill "$(cat "$FAKE_DIR/session_pid")" 2>/dev/null || true
    if [[ -f "$FAKE_DIR/slow_stop" ]]; then
      touch "$FAKE_DIR/stopping"; /bin/sleep 1
      tail -n 1 "$FAKE_DATA/auto_run.log" > "$FAKE_DIR/log_at_end"
    fi
    exit "$2"
  }
  trap 'stop TERM 143' TERM
  trap 'stop HUP 129' HUP
@START_SESSION@
  touch "$FAKE_DIR/blocked"
  while :; do /bin/sleep 0.1; done
fi
# A weekly run starts while batch N runs, with $FAKE_DIR/weekly_starts_in holding N and $FAKE_DIR/weekly_line its line.
if [[ "$(cat "$FAKE_DIR/weekly_starts_in" 2>/dev/null)" == "$n" ]]; then cat "$FAKE_DIR/weekly_line" >> "$FAKE_DATA/weekly_run.log"; fi
read -r code reason triaged usd waiting < <(sed -n "${n}p" "$FAKE_DIR/plan")
waiting=${waiting:-0}
mkdir -p "$FAKE_DATA/logs/runs"
log="$FAKE_DATA/logs/runs/2026112${n}T000000Z-discovery-$2-triage.log"
prefix="$2"
# A trial arm logs as discovery-triage-trial, under its own prefix.
if [[ "$2" == triage-trial ]]; then log="$FAKE_DATA/logs/runs/2026112${n}T000000Z-discovery-triage-trial.log"; prefix=trial; fi
line=$(printf "$prefix"'-triage-result: {"exit_reason": "%s", "queue_left": 10, "route": "x", "triaged": %s, "usd_spent": %s, "waiting_rerank": %s, "window_id": 1, "window_status": "open"}' "$reason" "$triaged" "$usd" "$waiting")
echo "$line" | tee "$log"
echo "Log: $log"
exit "$code"
""".replace("@START_SESSION@", script_procs.START_SESSION)
FAKE_SLEEP = r"""#!/usr/bin/env bash
echo "$1" >> "$FAKE_DIR/sleeps"
# A wait a signal test stops: it says it is waiting, then waits for real (the script ends it).
if [[ -f "$FAKE_DIR/sleep_blocks" ]]; then touch "$FAKE_DIR/blocked"; exec /bin/sleep 600; fi
# At the third wait the weekly run ends: by its end line, or, with $FAKE_DIR/weekly_dies, killed with none.
if [[ $(wc -l < "$FAKE_DIR/sleeps") -eq 3 ]]; then
  if [[ -f "$FAKE_DIR/weekly_dies" ]]; then
    kill -9 "$(cat "$FAKE_DIR/weekly_dies")"; while kill -0 "$(cat "$FAKE_DIR/weekly_dies")" 2>/dev/null; do /bin/sleep 0.05; done
  else
    echo "$(date '+%Y-%m-%d %H:%M:%S') end: completed" >> "$FAKE_DATA/weekly_run.log"
  fi
fi
"""


@pytest.fixture()
def fake(tmp_path):
    bin_dir, fake_dir, data = tmp_path / "bin", tmp_path / "fake", tmp_path / "data"
    for d in (bin_dir, fake_dir, data / "logs"):
        d.mkdir(parents=True)
    for name, body in (("zotwise", FAKE_ZOTWISE), ("sleep", FAKE_SLEEP)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{data}"\napi_usd_cap_per_run = 25\n')
    (fake_dir / "session.py").write_text(script_procs.SESSION_PY)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_DIR": str(fake_dir),
           "FAKE_DATA": str(data), "AUTO_RUN_CONFIG": str(config), "AUTO_RUN_CAFFEINATED": "1"}
    yield {"dir": fake_dir, "data": data, "env": env}
    # A session stand-in left running ends with the test, whatever happened.
    script_procs.end_session(fake_dir)


def _script(fake, plan: List[str], *args: str, env: Dict[str, str] = None) -> Dict[str, Any]:
    (fake["dir"] / "plan").write_text("".join(p + "\n" for p in plan))
    # In its own process group, killed once read, so a stuck fake never outlives the test.
    proc = script_procs.start(["bash", str(SCRIPT), *args], env={**fake["env"], **(env or {})},
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    out, _ = script_procs.finish(proc, timeout=120)

    def read(name: str) -> List[str]:
        return (fake["dir"] / name).read_text().splitlines() if (fake["dir"] / name).exists() else []
    calls = read("calls")
    return {"code": proc.returncode, "out": out, "calls": [_unthreshold(c) for c in calls], "raw_calls": calls,
            "sleeps": read("sleeps"),
            "log": (fake["data"] / "auto_run.log").read_text() if (fake["data"] / "auto_run.log").exists() else ""}


@pytest.mark.parametrize("args,msg", [
    (["discovery", "backlog", "triage"], "--route subscription or --route batch_api is required"),
    (["discovery", "backlog", "triage", "--route", "subscription", "--limit", "5"], "do not pass --limit"),
    (["discovery", "backlog", "triage", "--route", "subscription", "--dry-run"], "do not pass --dry-run"),
    (["discovery", "backlog", "triage", "--route", "batch_api"], "--route batch_api needs --usd-total"),
    (["--weekly-max", "50", "--usd-total", "9", "discovery", "backlog", "triage", "--route", "batch_api"],
     "the Batch API does not use it"),
    (["--usd-total", "9", "discovery", "backlog", "triage", "--route", "subscription"],
     "--usd-total with --route subscription needs --fallback batch_api"),
    # The fallback sends refused batches to the Batch API, so the run may spend: a total is required.
    (["discovery", "backlog", "triage", "--route", "subscription", "--fallback", "batch_api"],
     "--fallback batch_api needs --usd-total"),
    (["discovery", "backfill", "triage", "--route", "subscription", "--fallback=batch_api"],
     "--fallback batch_api needs --usd-total"),
])
def test_arguments_are_refused_before_anything_runs(fake, args, msg):
    r = _script(fake, [], *args)
    assert r["code"] == 2 and msg in r["out"] and r["calls"] == []


def test_batch_api_runs_until_the_usd_total_and_passes_the_cap(fake):
    plan = ["0 limit 200 20", "0 limit 200 20", "0 limit 200 9.5", "0 limit 10 0.5"]
    r = _script(fake, plan, "--usd-total", "50", "discovery", "backlog", "triage", "--route", "batch_api",
                "--from", "2025-01")
    assert r["code"] == 0, r["out"]
    # Each run gets min(the per-run cap from config, what is left of --usd-total).
    caps = [float(c.split("--usd-cap ")[1].split()[0]) for c in r["calls"]]
    assert caps == [25, 25, 10, 0.5] and all("--limit 200" in c for c in r["calls"])
    assert "done: --usd-total $50 reached ($50.0 spent)" in r["log"]


def test_subscription_stops_when_the_window_is_done_and_respects_total(fake):
    r = _script(fake, ["0 limit 200 0", "0 done 50 0"], "discovery", "backlog", "triage", "--route", "subscription")
    assert r["code"] == 0 and len(r["calls"]) == 2 and "done: the window is done" in r["log"]
    r = _script(fake, ["0 limit 100 0"] * 5, "--batch", "100", "--total", "250", "discovery", "backlog", "triage",
                "--route", "subscription")
    assert r["code"] == 0 and "done: --total 250 reached" in r["log"]
    assert [c.split("--limit ")[1] for c in r["calls"][-3:]] == ["100", "100", "50"]


@pytest.mark.parametrize("kind", ["backlog", "backfill"])
def test_members_waiting_for_a_re_rank_end_the_script_with_the_rank_command(fake, kind):
    # Nothing left scored under the window's version, 7 members scored only under another: a re-rank is the next
    # step, so the loop ends there instead of calling it an error or the window done.
    r = _script(fake, ["0 limit 200 0", "0 waiting_rerank 3 0 7"], "discovery", kind, "triage", "--route",
                "subscription")
    assert r["code"] == 0 and len(r["calls"]) == 2, r["out"]
    assert f"done: 7 waiting for a re-rank; run `zotwise discovery {kind} rank`, then this again" in r["log"], r["log"]
    assert "the window is done" not in r["log"]


@pytest.mark.parametrize("route", ["subscription", "batch_api"])
def test_not_signed_in_keeps_exit_2_and_says_how_to_sign_in(fake, route):
    # zotwise exits 2 when claude is not logged in or the Anthropic API key is missing or refused (its arguments
    # were checked before the loop): the script stops with that code and the way to fix it, not a bare 1.
    more = ["--usd-total", "9"] if route == "batch_api" else []
    r = _script(fake, ["2 error 0 0", "0 done 1 0"], *more, "discovery", "backlog", "triage", "--route", route)
    assert r["code"] == 2 and len(r["calls"]) == 1, r["out"]
    assert "stop: zotwise exited 2, not signed in" in r["log"], r["log"]
    assert "claude auth login" in r["log"] and "Anthropic API key" in r["log"], r["log"]
    assert "(error)" not in r["log"], r["log"]


def test_a_held_lock_stops_with_a_line_that_says_so(fake):
    # The backlog's lock stop records its result as a plain error; the exit code 5 is what says a lock was held.
    r = _script(fake, ["5 error 0 0", "0 done 1 0"], "discovery", "backlog", "triage", "--route", "subscription")
    assert r["code"] == 1 and len(r["calls"]) == 1, r["out"]
    assert "stop: zotwise exited 5, another zotwise run holds a lock" in r["log"], r["log"]
    assert "start again once it has finished" in r["log"] and "(error)" not in r["log"]


def test_an_error_stops(fake):
    r = _script(fake, ["1 error 0 0"], "discovery", "backlog", "triage", "--route", "subscription")
    assert r["code"] == 1 and "stop: zotwise exited 1 (error)" in r["log"]


@pytest.mark.timeout(120)
@pytest.mark.parametrize("args", [
    ("discovery", "backlog", "triage", "--route", "subscription"),
    ("--usd-total", "90", "discovery", "backfill", "triage", "--route", "batch_api"),
    ("discovery", "triage-trial", "--sample", "s", "--variant", "B", "-r", "subscription")])
def test_a_weekly_run_that_starts_mid_batch_holds_the_next_one_until_it_ends(fake, args):
    # Both routes and the trial arm. The batch under way is finished; the next waits, asked again every 5 minutes
    # without a word, and starts once the weekly run has written its end line.
    (fake["dir"] / "weekly_starts_in").write_text("1")
    (fake["dir"] / "weekly_line").write_text(_now_line("start: weekly run"))
    r = _script(fake, ["0 limit 200 1", "0 done 50 1"], *args)
    assert r["code"] == 0 and len(r["calls"]) == 2, r["out"]
    assert r["sleeps"] == ["300"] * 3
    text = [x.split("] ", 1)[1] for x in r["log"].splitlines()]
    at = next(i for i, x in enumerate(text) if x.startswith("hold (pid "))
    assert text[at - 1].startswith("batch result: exit 0, limit"), text
    assert re.fullmatch(r"hold \(pid \d+\): a weekly run is in progress \(started [\d-]+ [\d:]+\); waiting for it to end",
                        text[at])
    assert text[at + 1] == "hold over: the weekly run has ended; going on" and text[at + 2].startswith("batch: ")
    assert sum("hold" in x for x in text) == 2


@pytest.mark.timeout(120)
def test_the_wait_ends_when_the_weekly_runs_process_dies_with_no_end_line(fake):
    weekly = script_procs.start(["/bin/sleep", "300"])
    try:
        (fake["dir"] / "weekly_dies").write_text(str(weekly.pid))
        # Reaped as it dies, so its id is free at once, as launchd reaps the real one.
        threading.Thread(target=weekly.wait, daemon=True).start()
        (fake["data"] / "weekly_run.log").write_text(_now_line(f"start: weekly run; pid {weekly.pid}"))
        r = _script(fake, ["0 done 50 0"], "discovery", "backlog", "triage", "--route", "subscription")
    finally:
        script_procs.kill_group(weekly)
    assert r["code"] == 0 and len(r["calls"]) == 1 and len(r["sleeps"]) == 3, r["out"]
    assert f"pid {weekly.pid}); waiting for it to end" in r["log"] and "hold over: " in r["log"]


@pytest.mark.timeout(120)
def test_a_signal_ends_the_wait_for_a_weekly_run_at_once(fake):
    (fake["dir"] / "sleep_blocks").touch()
    (fake["data"] / "weekly_run.log").write_text(_now_line("start: weekly run"))
    started = time.time()
    r = _signalled(fake, 15)
    assert r["code"] == 143 and r["calls"] == [], r["out"]
    assert r["lines"][-2].startswith(f"hold (pid {r['pid']}): ") and r["lines"][-1] == "end: stopped (SIGTERM)"
    assert time.time() - started < 60


def test_check_prints_status_and_runs_nothing(fake):
    r = _script(fake, [], "--check", "--usd-total", "30", "discovery", "backlog", "triage", "--route", "batch_api")
    assert r["code"] == 0 and r["calls"] == []
    assert "discovery backlog status (fake)" in r["out"] and "next --usd-cap 25" in r["out"]
    assert "would run:" in r["out"] and "--limit 200" in r["out"]
    assert "weekly run:    none in progress" in r["out"]
    (fake["data"] / "weekly_run.log").write_text(_now_line("start: weekly run"))
    r = _script(fake, [], "--check", "--usd-total", "30", "discovery", "backlog", "triage", "--route", "batch_api")
    assert r["code"] == 0 and r["calls"] == [] and r["sleeps"] == []
    assert re.search(r"weekly run:    a weekly run is in progress \(started .*\); would wait for it to end", r["out"])


def test_the_per_run_cap_is_zotwises_default_when_config_sets_none(fake):
    cfg = Path(fake["env"]["AUTO_RUN_CONFIG"])
    cfg.write_text(cfg.read_text().replace("api_usd_cap_per_run = 25\n", ""))
    r = _script(fake, [], "--check", "--usd-total", "30", "discovery", "backlog", "triage", "--route", "batch_api")
    assert r["code"] == 0 and "next --usd-cap 20" in r["out"]
    r = _script(fake, ["0 limit 200 20", "0 limit 200 10"], "--usd-total", "30", "discovery", "backlog", "triage",
                "--route", "batch_api")
    caps = [float(c.split("--usd-cap ")[1].split()[0]) for c in r["calls"]]
    assert r["code"] == 0 and caps == [20, 10]


def test_the_fallback_with_a_total_runs_on_the_subscription_and_passes_the_cap(fake):
    r = _script(fake, ["0 done 50 1.5"], "--usd-total", "9", "discovery", "backlog", "triage", "--route",
                "subscription", "--fallback", "batch_api")
    assert r["code"] == 0 and len(r["calls"]) == 1 and "--usd-cap 9" in r["calls"][0]


# Backfill triage: the same script and options.

def test_backfill_result_reads_its_own_prefix_and_logs(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "1-discovery-backlog-triage.log").write_text(PREFIX + '{"triaged": 3}\n')
    assert au.backlog_result(runs, 0, "backfill") == {"found": 0}
    (runs / "2-discovery-backfill-triage.log").write_text('backfill-triage-result: {"triaged": 9}\n')
    assert au.backlog_result(runs, 0, "backfill")["triaged"] == 9
    assert au.backlog_result(runs, 0)["triaged"] == 3


def test_backfill_triage_runs_under_the_same_rules(fake):
    plan = ["0 limit 200 20", "0 limit 200 20", "0 limit 200 9.5", "0 limit 10 0.5"]
    r = _script(fake, plan, "--usd-total", "50", "discovery", "backfill", "triage", "--route", "batch_api",
                "--from", "2024-03", "--to", "2024-05")
    assert r["code"] == 0, r["out"]
    assert all(c.startswith("discovery backfill triage") for c in r["calls"])
    caps = [float(c.split("--usd-cap ")[1].split()[0]) for c in r["calls"]]
    assert caps == [25, 25, 10, 0.5]
    assert "done: --usd-total $50 reached ($50.0 spent)" in r["log"]


def test_backfill_check_and_refusals(fake):
    r = _script(fake, [], "--check", "--usd-total", "30", "discovery", "backfill", "triage", "--route", "batch_api")
    assert r["code"] == 0 and r["calls"] == [] and "discovery backfill status (fake)" in r["out"]
    r = _script(fake, [], "discovery", "backfill", "triage")
    assert r["code"] == 2 and "--route subscription or --route batch_api is required" in r["out"]
    r = _script(fake, [], "discovery", "backfill", "harvest", "--from", "2024-03")
    assert r["code"] == 2 and "runs only 'discovery backlog triage', 'discovery backfill triage'" in r["out"]


THRESHOLDS = re.compile(r" --five-hour-max \S+ --weekly-max \S+$")


def _unthreshold(call: str) -> str:
    """Every zotwise call ends with the usage thresholds passed down; the older tests compare the rest."""
    return THRESHOLDS.sub("", call)


def test_the_triage_caps_are_the_defaults_and_check_names_them(fake):
    # [usage.triage] over [usage] over built-in; a flag wins.
    cfg = Path(fake["env"]["AUTO_RUN_CONFIG"])
    cfg.write_text(cfg.read_text() + "[usage]\nmax_wait_hours = 3\n[usage.triage]\nweekly_max = 45\n")
    args = ("discovery", "backlog", "triage", "--route", "subscription")
    r = _script(fake, [], "--check", *args)
    assert r["code"] == 0
    assert ("caps:          triage: 5-hour max 90% (built-in), weekly max 45% ([usage.triage]), max wait 3 h "
            "([usage])") in r["out"]
    assert "--five-hour-max 90 --weekly-max 45" in r["out"]
    r = _script(fake, [], "--check", "--weekly-max", "52", *args)
    assert "weekly max 52% (--weekly-max)" in r["out"] and "--weekly-max 52" in r["out"]


# A triage trial arm: the same waiting rules, on the subscription only.

ARM = ("discovery", "triage-trial", "--sample", "redesign-2026-12", "--variant", "B", "-r", "subscription")


def test_a_trial_arm_runs_until_its_sample_is_judged(fake):
    r = _script(fake, ["0 limit 200 0", "0 limit 200 0", "0 done 100 0"], *ARM)
    assert r["code"] == 0, r["out"]
    assert all(c.startswith("discovery triage-trial --sample redesign-2026-12 --variant B") for c in r["calls"])
    assert all("--limit 200" in c and "--five-hour-max" in c for c in r["raw_calls"])
    assert "done: the arm has judged its whole sample" in r["log"]


def test_a_trial_arm_is_refused_off_the_subscription_or_without_an_arm(fake):
    r = _script(fake, [], "discovery", "triage-trial", "--sample", "s", "-r", "subscription")
    assert r["code"] == 2 and "give --variant B, C or D" in r["out"]
    r = _script(fake, [], "--usd-total", "5", "discovery", "triage-trial", "--variant", "B", "-r", "batch_api")
    assert r["code"] == 2 and "on --route subscription only" in r["out"]
    r = _script(fake, [], *ARM, "--score-ticks")
    assert r["code"] == 2 and "only an arm's run goes unattended" in r["out"]


def test_a_trial_arm_check_says_what_is_left(fake):
    r = _script(fake, [], "--check", *ARM)
    assert r["code"] == 0 and r["calls"] == [] and "500 left" in r["out"] and "would run:" in r["out"]


def test_trial_result_reads_its_own_prefix(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "1-discovery-triage-trial.log").write_text('x trial-triage-result: {"triaged": 4, "exit_reason": "done"}\n')
    assert au.backlog_result(runs, 0, "trial")["triaged"] == 4


@pytest.mark.parametrize("cap_args", [["--usd-cap"], ["--usd-cap="]])
def test_a_usd_cap_with_no_value_is_refused(fake, cap_args):
    r = _script(fake, [], "--usd-total", "100", "discovery", "backlog", "triage", "--route", "batch_api", *cap_args)
    assert r["code"] == 2 and "--usd-cap needs a number of dollars" in r["out"] and r["calls"] == []


@pytest.mark.parametrize("cap_args", [["--usd-cap", "40"], ["--usd-cap=40"]])
def test_a_usd_cap_beside_the_total_is_each_batchs_cap(fake, cap_args):
    # The app sends both: the total for the whole run and its per-batch cap, which may be above
    # api_usd_cap_per_run (25 here).
    plan = ["0 limit 200 40", "0 limit 200 40", "0 limit 10 20"]
    r = _script(fake, plan, "--usd-total", "100", "discovery", "backlog", "triage", "--route", "batch_api",
                *cap_args)
    assert r["code"] == 0, r["out"]
    caps = [float(c.split("--usd-cap ")[1].split()[0]) for c in r["calls"]]
    assert caps == [40, 40, 20] and all(c.count("--usd-cap") == 1 for c in r["calls"])
    r = _script(fake, [], "--check", "--usd-total", "100", "discovery", "backlog", "triage", "--route", "batch_api",
                *cap_args)
    assert r["code"] == 0 and "next --usd-cap 40" in r["out"]


def _texts(log: str, pid: int) -> List[str]:
    """The log's lines without their time and process id; every line carries the script's own id."""
    lines = [x.split(" ", 4) for x in log.splitlines()]
    assert all(x[2:4] == ["[pid", f"{pid}]"] for x in lines), log
    return [x[4] for x in lines]


def _signalled(fake, signum: int, group: bool = False, second: int = 0, env: Optional[Dict[str, str]] = None,
               plan: List[str] = ()) -> Dict[str, Any]:
    """Starts a subscription backlog triage, waits for the fake to say it is blocked (a batch, or with
    $FAKE_DIR/sleep_blocks a wait), and sends the signal: to the script alone, or with `group` to its whole process
    group, as the app's Stop does (the script leads its group, from script_procs.start). `second`: once the fake is
    stopping, that signal the same way, as a restart may send while the run cleans up."""
    (fake["dir"] / "plan").write_text("".join(p + "\n" for p in plan))
    proc = script_procs.start(["bash", str(SCRIPT), "discovery", "backlog", "triage", "--route", "subscription"],
                              env={**fake["env"], **(env or {})}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True)

    def send(sig: int) -> None:
        if group:
            os.killpg(proc.pid, signal.Signals(sig))
        else:
            proc.send_signal(signal.Signals(sig))

    def wait_for(name: str) -> None:
        end = time.time() + 90
        while not (fake["dir"] / name).exists():
            if proc.poll() is not None or time.time() >= end:
                # Read only once the group is gone, so nothing left holding the pipe keeps the read waiting.
                script_procs.kill_group(proc)
                raise AssertionError(f"never {name}: " + proc.communicate(timeout=10)[0])
            time.sleep(0.05)
    try:
        wait_for("blocked")
        send(signum)
        if second:
            wait_for("stopping")
            send(second)
        proc.wait(timeout=90)
    finally:
        script_procs.kill_group(proc)
    out = proc.communicate(timeout=10)[0]

    def read(name: str) -> List[str]:
        path = fake["dir"] / name
        return path.read_text().splitlines() if path.exists() else []
    log = fake["data"] / "auto_run.log"
    return {"code": proc.returncode, "pid": proc.pid, "out": out, "calls": read("calls"), "signals": read("signals"),
            "sleeps": read("sleeps"), "log_at_end": read("log_at_end"),
            "lines": _texts(log.read_text(), proc.pid) if log.exists() else []}


@pytest.mark.timeout(120)
@pytest.mark.parametrize("signum,sig,code,passed", [(15, "SIGTERM", 143, "TERM"), (1, "SIGHUP", 129, "HUP"),
                                                    (2, "SIGINT", 130, "TERM")])
def test_a_signal_during_a_batch_writes_the_end_line_first_and_tells_zotwise(fake, signum, sig, code, passed):
    (fake["dir"] / "block").touch()
    (fake["dir"] / "slow_stop").touch()
    r = _signalled(fake, signum)
    assert r["code"] == code, r["out"]
    # The end line was in the log before zotwise had ended: it is written at once, then zotwise gets its time.
    assert r["log_at_end"] and r["log_at_end"][0].endswith(f"end: stopped ({sig})"), r["log_at_end"]
    assert r["lines"][-1] == f"end: stopped ({sig})", r["lines"]
    # A Ctrl-C reaches zotwise as SIGTERM, since a command started in the background ignores SIGINT.
    assert r["signals"] == [passed]
    assert script_procs.session_gone(fake["dir"])
    assert len(r["calls"]) == 1                 # no further batch


@pytest.mark.timeout(120)
def test_a_stop_of_the_whole_group_and_a_second_signal_end_the_run_once(fake):
    # The app's Stop reaches the script and zotwise together; a SIGHUP lands while zotwise is still stopping.
    (fake["dir"] / "block").touch()
    (fake["dir"] / "slow_stop").touch()
    r = _signalled(fake, 15, group=True, second=1)
    assert r["code"] == 143, r["out"]
    assert [x for x in r["lines"] if x.startswith("end: ")] == ["end: stopped (SIGTERM)"], r["lines"]
    assert r["signals"] == ["TERM"] and script_procs.session_gone(fake["dir"])


@pytest.mark.timeout(120)
def test_a_wait_for_the_five_hour_window_names_its_process(fake):
    # Over the 5-hour cap: the script waits for the reset, and its wait line names the waiting process, so status
    # reads a wait whose process is gone as over at once. The wait is ended by a signal.
    from test_auto_run import WARNING_LINE, _event, _log
    now = int(time.time())
    _log(fake["data"] / "logs" / "start.log", _event(WARNING_LINE, five=0.95, week=0.3, five_reset=now + 3600,
                                                      week_reset=now + 86400), mtime=now - 60)
    (fake["dir"] / "sleep_blocks").touch()
    r = _signalled(fake, 15)
    assert r["code"] == 143, r["out"]
    line = next(x for x in r["lines"] if x.startswith("wait "))
    assert line.startswith(f"wait {r['sleeps'][0]} s (pid {r['pid']}): 5-hour 95%"), line
    from zotwise.waiting import _WAIT
    found = _WAIT.match(f"2026-12-16 10:00:00 {line}")
    assert found is not None and found.group(3) == str(r["pid"]), line
    assert r["calls"] == []


def test_on_macos_caffeinate_watches_the_scripts_own_pid(fake):
    # Not restarted under caffeinate: the script stays the process a signal reaches (its trap writes the end line),
    # and caffeinate watches that pid. auto_run.sh hands over with exec, so it is the same process.
    bin_dir = Path(fake["env"]["PATH"].split(":")[0])
    for name, body in (("uname", "#!/bin/sh\necho Darwin\n"),
                       ("caffeinate", '#!/usr/bin/env bash\necho "$*" >> "$FAKE_DIR/caffeinate"\n')):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    env = {k: v for k, v in fake["env"].items() if k != "AUTO_RUN_CAFFEINATED"}
    (fake["dir"] / "plan").write_text("0 done 5 0\n")
    proc = script_procs.start(["bash", str(SCRIPT), "discovery", "backlog", "triage", "--route", "subscription"],
                              env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True)
    out, _ = script_procs.finish(proc, timeout=120)
    assert proc.returncode == 0, out
    end = time.time() + 10
    while not (fake["dir"] / "caffeinate").exists() and time.time() < end:
        time.sleep(0.05)
    assert (fake["dir"] / "caffeinate").read_text().splitlines() == [f"-i -w {proc.pid}"]


def test_the_help_names_the_stop_by_a_signal_and_its_exit_codes():
    text = (REPO_ROOT / "scripts" / "auto_backlog.sh").read_text()
    usage = text[text.index("Usage:"):text.index("\nEOF")]
    assert "`end: stopped (SIGTERM)` first" in usage
    assert "143, 129 or 130 stopped by SIGTERM, SIGHUP or SIGINT" in usage
