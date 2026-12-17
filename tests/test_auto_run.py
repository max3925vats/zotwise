"""Unattended batches: scripts/auto_usage.py (unit tests) and scripts/auto_run.sh (end to end with a fake
`zotwise` and a fake `sleep` on PATH). Nothing here runs zotwise, claude or a real wait, and every path is
under tmp_path: the script reads its data_dir from a temp config.toml named by AUTO_RUN_CONFIG.

Usage fixtures are real lines from data/logs/0.6.1 (TEST0047's allowed_warning event, TEST0028's rejected one);
the tests move `resetsAt` and `utilization` where a case needs it.
"""

import copy
import importlib.util
import json
import re
import os
import pty
import select
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

import script_procs

from zotwise.config import REPO_ROOT

# The conftest guard refuses every subprocess; these tests run the script on purpose, with fakes only.
REAL_POPEN = subprocess.Popen
SCRIPT = REPO_ROOT / "scripts" / "auto_run.sh"
FIXTURES = Path(__file__).parent / "fixtures" / "transcripts"
WARNING_LINE = (FIXTURES / "rate_limit_allowed_warning.jsonl").read_text().strip()
REJECTED_LINE = (FIXTURES / "limit_rejected.log").read_text().splitlines()[5]

_spec = importlib.util.spec_from_file_location("auto_usage", REPO_ROOT / "scripts" / "auto_usage.py")
au = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(au)


def _event(line: str, five: Optional[float] = None, week: Optional[float] = None, five_reset: Optional[int] = None,
           week_reset: Optional[int] = None, status: Optional[str] = None, kind: Optional[str] = None) -> str:
    e = copy.deepcopy(json.loads(line))
    info = e["rate_limit_info"]
    w = info["unifiedWindows"]
    if five is not None:
        w["five_hour"]["utilization"] = five
    if week is not None:
        w["seven_day"]["utilization"] = week
    if five_reset is not None:
        w["five_hour"]["resetsAt"] = info["resetsAt"] = five_reset
    if week_reset is not None:
        w["seven_day"]["resetsAt"] = week_reset
    if status is not None:
        info["status"] = status
    if kind is not None:
        info["rateLimitType"] = kind
    return json.dumps(e)


def _log(path: Path, *lines: str, mtime: Optional[float] = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(x + "\n" for x in lines))
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


# The helper

NOW = 1792564800 - 3600     # an hour before the real events' five_hour reset


def test_newest_log_by_mtime_and_last_event_in_it(tmp_path):
    _log(tmp_path / "logs" / "A.log", _event(WARNING_LINE, five=0.5), mtime=1000)
    newest = _log(tmp_path / "logs" / "B.log", _event(WARNING_LINE, five=0.2), "not json {",
                  _event(WARNING_LINE, five=0.3), '{"type": "result"}', mtime=2000)
    _log(tmp_path / "auto_run.log", "2026-10-21 own log line", mtime=3000)       # never a session log
    _log(tmp_path / "logs" / "runs" / "20261022T000000Z.log", "INFO a zotwise run log", mtime=4000)   # nor this
    assert au.newest_log(tmp_path) == newest
    r = au.reading(tmp_path, NOW)
    assert r["five_hour"] == {"pct": 30.0, "resets": 1792564800}
    assert r["seven_day"] == {"pct": 23.0, "resets": 1793142000}
    assert r["status"] == "allowed_warning" and r["log"] == str(newest)


def test_resets_at_is_seconds_and_a_passed_window_reads_0(tmp_path):
    _log(tmp_path / "x.log", WARNING_LINE)
    assert au.reading(tmp_path, NOW)["five_hour"]["pct"] == 99.0               # seconds: still ahead
    after = au.reading(tmp_path, 1792564800 + 1)
    assert after["five_hour"] == {"pct": 0.0, "resets": 0} and after["seven_day"]["pct"] == 23.0


def test_no_events_or_no_logs_read_0(tmp_path):
    empty = au.reading(tmp_path, NOW)
    assert (empty["five_hour"]["pct"], empty["seven_day"]["pct"], empty["log"]) == (0.0, 0.0, "")
    _log(tmp_path / "s.log", '{"type": "system", "subtype": "init"}', "stderr text")
    r = au.reading(tmp_path, NOW)
    assert (r["five_hour"]["pct"], r["seven_day"]["pct"], r["status"]) == (0.0, 0.0, "none")


def test_rejected_status_is_read(tmp_path):
    _log(tmp_path / "s.log", REJECTED_LINE)
    r = au.reading(tmp_path, NOW)
    assert r["rejected"] and r["type"] == "five_hour" and r["five_hour"]["pct"] == 100.0
    d = au.decide(r, 90, 60, 6, NOW)
    assert d["action"] == "wait" and d["wait"] == 3600 + 120
    assert not au.reading(tmp_path, 1792564800 + 1)["rejected"]                 # its window has reset
    # A rejected reading waits even when utilization is under the max (e.g. --five-hour-max 100 and 99%).
    _log(tmp_path / "s.log", _event(REJECTED_LINE, five=0.5))
    d = au.decide(au.reading(tmp_path, NOW), 100, 60, 6, NOW)
    assert d["action"] == "wait" and d["reason"] == "five_hour"


def test_decide_rules():
    def r(five=0.0, week=0.0, rejected=False, kind="five_hour", five_reset=NOW + 600):
        return {"five_hour": {"pct": five, "resets": five_reset if five else 0},
                "seven_day": {"pct": week, "resets": NOW + 86400}, "rejected": rejected, "type": kind,
                "rejected_resets": NOW + 86400}
    assert au.decide(r(), 90, 60, 6, NOW)["action"] == "run"
    assert au.decide(r(week=60), 90, 60, 6, NOW)["action"] == "stop"                     # at the weekly max
    assert au.decide(r(rejected=True, kind="seven_day"), 90, 60, 6, NOW)["message"].startswith("weekly cap")
    assert au.decide(r(rejected=True, kind="overage"), 90, 60, 6, NOW)["action"] == "stop"
    waited = au.decide(r(five=90), 90, 60, 6, NOW)
    assert (waited["action"], waited["reason"], waited["wait"]) == ("wait", "five_hour", 720)
    assert au.decide(r(week=60), 90, 60, 6, NOW)["reason"] == "weekly"
    far = au.decide(r(five=95, five_reset=NOW + 7 * 3600), 90, 60, 6, NOW)
    assert far["action"] == "stop" and "--max-wait 6 h" in far["message"]


def test_a_caller_that_cannot_wait_is_told_the_reset_time_not_a_sleep(tmp_path):
    # Thresholds.stop_reason passes no wait, and its message used to say "--max-wait 0 h".
    from zotwise.usage import Thresholds, local
    _log(tmp_path / "s.log", _event(WARNING_LINE, five=0.97, week=0.1))
    said = Thresholds(95, 60).stop_reason(tmp_path, NOW)
    assert said == f"usage threshold: 5-hour 97% >= 95%; the window resets {local(1792564800)}"
    assert "sleep" not in said and "--max-wait" not in said
    # auto_run.sh's own path still waits, with the sleep message and the same wait as before.
    d = au.decide(au.reading(tmp_path, NOW), 95, 60, 6, NOW)
    assert (d["action"], d["reason"], d["wait"]) == ("wait", "five_hour", 3600 + 120)
    assert "sleeping until" in d["message"]


def test_ran_ok_reads_the_run_line_of_this_batch(tmp_path):
    log = tmp_path / "run_log.jsonl"
    lines = [{"type": "run", "started": "2026-10-21T01:00:00Z", "outcomes": {"ok": 9}},
             {"type": "paper", "outcome": "ok"},
             {"type": "run", "started": "2026-10-21T10:00:00Z", "outcomes": {"failed": 1}},
             {"type": "run", "started": "2026-10-21T10:05:00Z", "outcomes": {"ok": 2, "failed": 1}}]
    log.write_text("".join(json.dumps(x) + "\n" for x in lines) + "cut line {\n")
    assert au.ran_ok(log, "2026-10-21T10:01:00Z") == 2
    assert au.ran_ok(log, "2026-10-21T09:59:00Z") == 2      # the newest one at or after
    assert au.ran_ok(log, "2026-10-21T10:06:00Z") == 0      # no run line yet (zotwise stopped before one)
    log.write_text(json.dumps(lines[2]) + "\n")
    assert au.ran_ok(log, "2026-10-21T09:00:00Z") == 0      # outcomes without "ok": none ended ok


def test_ran_ok_for_summaries_reads_the_summaries_line(tmp_path):
    # Concepts in batches stored ok, from that run's `summaries` line only.
    log = tmp_path / "run_log.jsonl"
    lines = [{"type": "run", "started": "2026-11-18T10:00:00Z", "outcomes": {"ok": 9}},
             {"type": "summaries", "started": "2026-11-18T10:01:00Z", "batches_ok": 3, "concepts_ok": 31},
             {"type": "consolidate", "started": "2026-11-18T10:02:00Z"}]
    log.write_text("".join(json.dumps(x) + "\n" for x in lines))
    assert au.ran_ok(log, "2026-11-18T09:00:00Z", summaries=True) == 31
    assert au.ran_ok(log, "2026-11-18T09:00:00Z") == 9                      # ingest reads its own line only
    assert au.ran_ok(log, "2026-11-18T10:01:30Z", summaries=True) == 0      # no summaries line yet
    log.write_text(json.dumps({"type": "summaries", "started": "2026-11-18T11:00:00Z", "batches_ok": 0,
                               "concepts_ok": 0}) + "\n")
    assert au.ran_ok(log, "2026-11-18T09:00:00Z", summaries=True) == 0      # none stored: done
    log.write_text(json.dumps({"type": "summaries", "started": "2026-11-18T11:00:00Z", "batches_ok": 2}) + "\n")
    assert au.ran_ok(log, "2026-11-18T09:00:00Z", summaries=True) == 2      # a line from before concepts_ok


def test_a_summaries_session_log_is_a_usage_reading(tmp_path):
    _log(tmp_path / "logs" / "0.6.1" / "K1.log", _event(WARNING_LINE, five=0.2), mtime=1000)
    newest = _log(tmp_path / "logs" / "summaries" / "20261118T100000Z-1.log", _event(WARNING_LINE, five=0.4),
                  mtime=2000)
    r = au.reading(tmp_path, NOW)
    assert r["log"] == str(newest) and r["five_hour"]["pct"] == 40.0



# Eventless logs (a log with no event is skipped, never read as 0)

def test_the_newest_log_without_an_event_is_skipped_for_an_older_one_with_one(tmp_path):
    older = _log(tmp_path / "logs" / "equations" / "20261121T135322Z-2.log",
                 _event(WARNING_LINE, five=0.2, week=0.66), mtime=1000)
    _log(tmp_path / "logs" / "ask" / "2026-11-21.log", "INFO ask server started", mtime=2000)
    r = au.reading(tmp_path, NOW)
    assert r["log"] == str(older) and r["found"]
    assert r["seven_day"]["pct"] == 66.0 and r["five_hour"]["pct"] == 20.0
    assert "no usage reading" not in au.decide(r, 90, 60, 6, NOW)["message"]
    assert au.decide(r, 90, 60, 6, NOW)["action"] == "stop"          # weekly 66% is over a 60% cap


def test_several_eventless_logs_are_all_skipped(tmp_path):
    older = _log(tmp_path / "logs" / "0.6.1" / "K1.log", _event(WARNING_LINE, five=0.1, week=0.4), mtime=1000)
    _log(tmp_path / "logs" / "0.6.1" / "K2.log", '{"type": "system", "subtype": "init"}', mtime=2000)
    _log(tmp_path / "logs" / "ask" / "2026-11-21.log", "INFO ask", mtime=3000)
    _log(tmp_path / "logs" / "summaries" / "20261121T100000Z-1.log", "stderr text", "not json {", mtime=4000)
    _log(tmp_path / "logs" / "runs" / "20261121T164750Z-all.log", "INFO render", mtime=5000)
    _log(tmp_path / "auto_run.log", "2026-11-21 own log line", mtime=6000)
    assert au.newest_log(tmp_path) == older
    assert au.reading(tmp_path, NOW)["seven_day"]["pct"] == 40.0


def test_no_event_in_any_log_reads_0_and_says_so(tmp_path):
    _log(tmp_path / "logs" / "ask" / "2026-11-21.log", "INFO ask", mtime=1000)
    _log(tmp_path / "logs" / "0.6.1" / "K2.log", '{"type": "system", "subtype": "init"}', mtime=2000)
    r = au.reading(tmp_path, NOW)
    assert (r["five_hour"]["pct"], r["seven_day"]["pct"], r["log"], r["found"]) == (0.0, 0.0, "", False)
    d = au.decide(r, 90, 60, 6, NOW)
    assert d["action"] == "run" and d["message"].startswith("no usage reading found; ")


def test_a_passed_window_in_an_older_log_still_reads_0(tmp_path):
    older = _log(tmp_path / "logs" / "K1.log", _event(WARNING_LINE, five=0.8, week=0.5, five_reset=NOW - 10,
                                                      week_reset=NOW + 86400), mtime=1000)
    _log(tmp_path / "logs" / "ask" / "2026-11-21.log", "INFO ask", mtime=2000)
    r = au.reading(tmp_path, NOW)
    assert r["log"] == str(older) and r["found"]
    assert r["five_hour"] == {"pct": 0.0, "resets": 0} and r["seven_day"]["pct"] == 50.0
    assert "no usage reading" not in au.decide(r, 90, 60, 6, NOW)["message"]


# The script

FAKE_ZOTWISE = r"""#!/usr/bin/env bash
# Fake zotwise: one plan line per call, "<exit code> <papers ok> <5-hour after> <weekly after> [status [render_failed]]".
# For `summaries`, <papers ok> is the concepts in batches stored ok, optionally "/<batches>/<refused>", and the
# session log is under logs/summaries/.
set -euo pipefail
if [[ " $* " == *" --parse-only "* ]]; then
  # As zotwise's parser: an option it does not take is refused with argparse's message, exit 1.
  echo "$*" >> "$FAKE_DIR/parsed"
  bad=0
  for a in "$@"; do
    if [[ "$a" == --check || "$a" == --bogus ]]; then
      echo "usage: zotwise ingest [-h] ..." >&2
      echo "zotwise ingest: error: unrecognized arguments: $a" >&2
      exit 1
    fi
    # As zotwise's name check (summaries --concepts ... --parse-only): a name starting "Bogus" is unknown.
    if [[ "$a" == Bogus* ]]; then
      printf 'summaries: unknown concept\t%s\tis not a concept in concepts.yaml\n' "$a" >&2
      bad=1
    fi
  done
  exit "$bad"
fi
echo "$*" >> "$FAKE_DIR/calls"
n=$(wc -l < "$FAKE_DIR/calls" | tr -d ' ')
# $FAKE_DIR/block: this call starts a stand-in for a claude session in a session of its own
# (script_procs.SESSION_PY), touches $FAKE_DIR/blocked and runs until a signal. By default it ends as every zotwise
# command does on SIGTERM or SIGHUP: the first one is recorded in $FAKE_DIR/signals, ends the session and exits 128 +
# the signal (after a second with $FAKE_DIR/slow_stop, as sessions take a moment to end), and a later one is
# ignored. With $FAKE_DIR/no_handler it has no handler: the signal kills it at once and the session runs on, out of
# reach.
if [[ -f "$FAKE_DIR/block" ]]; then
  stop() {
    trap '' TERM HUP
    echo "$1" >> "$FAKE_DIR/signals"
    kill "$(cat "$FAKE_DIR/session_pid")" 2>/dev/null || true
    [[ ! -f "$FAKE_DIR/slow_stop" ]] || { touch "$FAKE_DIR/stopping"; /bin/sleep 1; }
    exit "$2"
  }
  if [[ ! -f "$FAKE_DIR/no_handler" ]]; then
    trap 'stop TERM 143' TERM
    trap 'stop HUP 129' HUP
  fi
@START_SESSION@
  touch "$FAKE_DIR/blocked"
  while :; do /bin/sleep 0.1; done
fi
# $FAKE_DIR/other_log: another zotwise process writes a run log while this batch runs.
if [[ -f "$FAKE_DIR/other_log" ]]; then
  mkdir -p "$FAKE_DATA/logs/runs"
  echo "not ours" > "$FAKE_DATA/logs/runs/20261201T000000Z-other.log"
fi
read -r code ok five week status render_failed < <(sed -n "${n}p" "$FAKE_DIR/plan")
started=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
session_dir="$FAKE_DATA/logs"
if [[ "$1" == summaries ]]; then
  session_dir="$FAKE_DATA/logs/summaries"
  mkdir -p "$session_dir"
  if [[ "$code" == 0 || "$code" == 3 ]]; then
    # <papers ok> may be "<concepts ok>/<batches>/<refused>": batches not stored ok or refused failed.
    IFS=/ read -r ok batches refused fallback <<< "$ok"
    batches_ok=$(( ok > 0 ? 1 : 0 ))
    [[ -z "${fallback:-}" ]] || batches_ok=0
    batches=${batches:-$batches_ok}
    refused_list=$(python3 -c "import json, sys; print(json.dumps(['refused'] * int(sys.argv[1])))" "${refused:-0}")
    extra=""
    [[ -z "${fallback:-}" ]] || extra=", \"refusal_fallback\": [{\"model\": \"claude-opus-5:high\", \"sent\": $fallback, \"ok\": $fallback, \"refused\": 0}]"
    printf '{"type": "summaries", "started": "%s", "batches": %s, "batches_ok": %s, "concepts_ok": %s, "refused": %s%s}\n' \
      "$started" "$batches" "$batches_ok" "$ok" "$refused_list" "$extra" >> "$FAKE_DATA/run_log.jsonl"
  fi
elif [[ "$code" == 0 || "$code" == 3 ]]; then
  printf '{"type": "run", "started": "%s", "outcomes": {"ok": %s}, "usd_spent": %s}\n' "$started" "$ok" \
    "${FAKE_USD_PER_RUN:-0}" >> "$FAKE_DATA/run_log.jsonl"
fi
python3 "$FAKE_DIR/event.py" "$session_dir/call$n.log" "$five" "$week" "${status:-allowed}"
# As zotwise does: the full output in a run log, its path last; and whether stdout is a terminal.
mkdir -p "$FAKE_DATA/logs/runs"
run_log="$FAKE_DATA/logs/runs/call$n-ingest.log"
if [[ -f "$FAKE_DIR/no_run_log" ]]; then
  # A run that failed before it opened a log (a lock held by another process, say).
  echo "fake zotwise output line for call $n"
else
  echo "fake zotwise output line for call $n" | tee "$run_log"
  # A colored outcome word, as the console writes it on a terminal: auto_run.log must not copy the codes.
  printf '\033[32mok\033[0m K%s\n' "$n" >> "$run_log"
  # A test can put more into this call's run log, e.g. zotwise's not-logged-in line.
  [[ -f "$FAKE_DIR/run_log_extra" ]] && cat "$FAKE_DIR/run_log_extra" >> "$run_log"
fi
[[ -n "${render_failed:-}" ]] && echo "Render failures: K2: unassigned field(s): key_citations.evidence_location"
if [[ -t 1 ]]; then echo terminal >> "$FAKE_DIR/stdout"; else echo "not a terminal" >> "$FAKE_DIR/stdout"; fi
echo "Log: $run_log"
exit "$code"
""".replace("@START_SESSION@", script_procs.START_SESSION)

FAKE_SLEEP = r"""#!/usr/bin/env bash
# Fake sleep: records the seconds and returns at once; the window has "reset" by the time it returns.
echo "$1" >> "$FAKE_DIR/sleeps"
python3 "$FAKE_DIR/event.py" "$FAKE_DATA/logs/after_sleep.log" 0.05 "${FAKE_WEEK_AFTER_SLEEP:-0.3}" allowed
"""

EVENT_PY = """import json, sys, time
path, five, week, status = sys.argv[1], float(sys.argv[2]), float(sys.argv[3]), sys.argv[4]
e = json.loads(%r)
info = e["rate_limit_info"]
info["status"] = status
info["unifiedWindows"]["five_hour"] = {"utilization": five, "resetsAt": int(time.time()) + 3600}
info["unifiedWindows"]["seven_day"] = {"utilization": week, "resetsAt": int(time.time()) + 86400}
info["resetsAt"] = int(time.time()) + 3600
open(path, "w").write(json.dumps(e) + "\\n")
""" % WARNING_LINE


@pytest.fixture()
def fake(tmp_path):
    bin_dir, fake_dir, data = tmp_path / "bin", tmp_path / "fake", tmp_path / "data"
    for d in (bin_dir, fake_dir, data / "logs"):
        d.mkdir(parents=True)
    for name, body in (("zotwise", FAKE_ZOTWISE), ("sleep", FAKE_SLEEP)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    (fake_dir / "event.py").write_text(EVENT_PY)
    (fake_dir / "session.py").write_text(script_procs.SESSION_PY)
    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{data}"\n')
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_DIR": str(fake_dir),
           "FAKE_DATA": str(data), "AUTO_RUN_CONFIG": str(config), "AUTO_RUN_CAFFEINATED": "1"}
    yield {"dir": fake_dir, "data": data, "env": env}
    # A session stand-in a handler-less fake left running ends with the test, whatever happened.
    script_procs.end_session(fake_dir)


def _start(fake, five: float, week: float, five_reset_in: int = 3600, status: str = "allowed") -> None:
    now = int(time.time())
    _log(fake["data"] / "logs" / "start.log",
         _event(WARNING_LINE, five=five, week=week, five_reset=now + five_reset_in, week_reset=now + 86400,
                status=status), mtime=now - 60)


def _script(fake, plan: List[str], *args: str) -> Dict[str, Any]:
    (fake["dir"] / "plan").write_text("".join(p + "\n" for p in plan))
    proc = script_procs.start(["bash", str(SCRIPT), *args], env=fake["env"], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True)
    out, _ = script_procs.finish(proc)

    def read(name: str) -> List[str]:
        return (fake["dir"] / name).read_text().splitlines() if (fake["dir"] / name).exists() else []
    calls = read("calls")
    return {"code": proc.returncode, "pid": proc.pid, "out": out, "calls": [_unthreshold(c) for c in calls],
            "raw_calls": calls,
            "sleeps": read("sleeps"),
            "parsed": read("parsed"),
            "log": (fake["data"] / "auto_run.log").read_text() if (fake["data"] / "auto_run.log").exists() else ""}


def test_a_copy_of_every_log_line_goes_where_auto_run_also_log_names(fake, tmp_path):
    # The weekly run reads its own batches from the copy: auto_run.log is shared with runs started by hand.
    _start(fake, five=0.95, week=0.3, five_reset_in=3600)
    copy = tmp_path / "copy.log"
    fake["env"]["AUTO_RUN_ALSO_LOG"] = str(copy)
    r = _script(fake, ["0 2 0.1 0.3", "0 0 0.1 0.3"], "--", "ingest")
    assert r["code"] == 0, r["out"]
    assert copy.read_text() == r["log"] and "batch result: " in r["log"]


def test_weekly_cap_reached_before_the_first_batch(fake):
    _start(fake, five=0.1, week=0.6)
    r = _script(fake, [], "--", "ingest")
    assert r["code"] == 0 and r["calls"] == [] and "stop: weekly cap reached (weekly 60% >= 60%)" in r["log"]


def test_five_hour_wait_then_resume(fake):
    _start(fake, five=0.95, week=0.3, five_reset_in=3600)
    r = _script(fake, ["0 2 0.1 0.3", "0 0 0.1 0.3"], "--", "ingest", "--collection", "Chromatography")
    assert r["code"] == 0
    assert len(r["sleeps"]) == 1 and 3600 + 60 <= int(r["sleeps"][0]) <= 3600 + 120
    assert r["calls"] == ["ingest --collection Chromatography --limit 10"] * 2
    assert "wait " in r["log"] and "2 extracted ok" in r["log"] and "done: exit 0 and nothing extracted" in r["log"]
    # The wait line names the waiting process, so status reads a wait whose process is gone as over at once.
    from zotwise.waiting import _WAIT
    line = next(x for x in r["log"].splitlines() if f" wait {r['sleeps'][0]} s" in x)
    assert f" wait {r['sleeps'][0]} s (pid {r['pid']}): 5-hour 95%" in line, line
    found = _WAIT.match(line)
    assert found is not None and found.group(3) == str(r["pid"]), line


def test_wait_longer_than_max_wait_stops(fake):
    _start(fake, five=0.95, week=0.3, five_reset_in=7 * 3600)
    r = _script(fake, [], "--max-wait", "6", "--", "ingest")
    assert r["code"] == 1 and r["calls"] == [] and r["sleeps"] == [] and "over --max-wait 6 h" in r["log"]


def test_exit_3_loops_back_to_the_usage_check(fake):
    _start(fake, five=0.5, week=0.3)
    r = _script(fake, ["3 1 1.0 0.3 rejected", "0 1 0.1 0.3", "0 0 0.1 0.3"], "--", "ingest")
    assert r["code"] == 0 and len(r["calls"]) == 3
    assert len(r["sleeps"]) == 1                     # the rejected reading waited for the reset
    assert "exit 3, stopped on a usage limit" in r["log"]


def test_exit_3_with_no_limit_in_the_reading_stops_instead_of_looping(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["3 0 0.1 0.3", "3 0 0.1 0.3"], "--", "ingest")
    assert r["code"] == 1 and len(r["calls"]) == 1 and "not retrying" in r["log"]


def test_exit_3_on_the_subscription_reads_usage_again_before_the_next_batch(fake):
    # The reading after the stop is over the 5-hour cap: the script waits for the reset, then runs again.
    _start(fake, five=0.5, week=0.3)
    r = _script(fake, ["3 1 0.95 0.3", "0 0 0.1 0.3"], "--", "ingest")
    assert r["code"] == 0 and len(r["calls"]) == 2 and len(r["sleeps"]) == 1


def test_exit_3_on_the_batch_api_route_stops_after_one_call(fake):
    # No usage reading changes on this route, so running again would only repeat the stop (and might spend).
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["3 0 0 0", "0 1 0 0", "0 1 0 0"], "--usd-total", "5", "ingest", "--route", "batch_api")
    assert r["code"] == 1 and len(r["calls"]) == 1 and r["sleeps"] == []
    assert "stop: zotwise exited 3 on the Batch API route" in r["log"] and "not retrying" in r["log"]
    run_log = fake["data"] / "logs" / "runs" / "call1-ingest.log"
    assert f"its full output: {run_log}" in r["log"]


@pytest.mark.parametrize("route_args", [(), ("--usd-total", "5", "ingest", "--route", "batch_api")])
def test_exit_5_lock_held_stops_on_every_route(fake, route_args):
    _start(fake, five=0.1, week=0.3)
    args = route_args or ("ingest",)
    r = _script(fake, ["5 0 0.1 0.3", "0 1 0.1 0.3", "0 0 0.1 0.3"], *args)
    assert r["code"] == 1 and len(r["calls"]) == 1 and r["sleeps"] == []
    assert "stop: zotwise exited 5, another zotwise run holds a lock" in r["log"]


def test_the_batch_api_per_run_cap_is_zotwises_default_when_config_sets_none(fake):
    r = _script(fake, [], "--check", "--usd-total", "30", "ingest", "--route", "batch_api")
    assert r["code"] == 0 and "next --usd-total 20" in r["out"]
    _config(fake, "api_usd_cap_per_run = 7\n")
    r = _script(fake, [], "--check", "--usd-total", "30", "ingest", "--route", "batch_api")
    assert r["code"] == 0 and "next --usd-total 7" in r["out"]


def test_exit_0_with_ok_continues_and_without_ok_ends(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 10 0.2 0.3", "0 4 0.3 0.31", "0 0 0.3 0.31"], "--batch", "10", "--", "ingest")
    assert r["code"] == 0 and len(r["calls"]) == 3 and r["sleeps"] == []
    assert "14 in all" in r["log"]


@pytest.mark.parametrize("code", ["1", "2"])
def test_exit_1_and_2_stop_and_name_the_run_log(fake, code):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, [f"{code} 0 0.1 0.3", "0 5 0.1 0.3"], "--", "ingest")
    assert r["code"] == 1 and len(r["calls"]) == 1
    run_log = fake["data"] / "logs" / "runs" / "call1-ingest.log"
    assert f"stop: zotwise exited {code}; its full output: {run_log}" in r["log"]
    assert "| fake zotwise output line for call 1" in r["log"]          # its last lines, from the run log


def test_exit_2_for_the_login_names_it(fake):
    # zotwise's stop line in its run log tells the login apart from Zotero.
    (fake["dir"] / "run_log_extra").write_text(
        "Summary: 0 ok, 0 failed; stopped: claude is not logged in: log in again (run `claude`, then `/login`), "
        "then start the run again (at TEST0056: Failed to authenticate)\n")
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["2 0 0.1 0.3", "0 5 0.1 0.3"], "--", "ingest")
    assert r["code"] == 1 and len(r["calls"]) == 1
    assert "stop: zotwise exited 2, claude is not logged in; log in again (claude auth login)" in r["log"]
    assert "stop: zotwise exited 2; its full output:" in r["log"]


def test_exit_2_without_the_login_line_does_not_name_it(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["2 0 0.1 0.3"], "--", "ingest")
    assert "not logged in" not in r["log"]


def test_auto_run_log_never_holds_an_escape_character(fake):
    # The stopped run's last lines are copied from its run log, which holds a colored line here.
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["1 0 0.1 0.3"], "--", "ingest")
    assert r["code"] == 1 and "| ok K1" in r["log"]
    assert "\x1b" not in r["log"]


def _script_on_a_terminal(fake, plan: List[str], *args: str) -> Dict[str, Any]:
    """As _script, with stdout and stderr on a pseudo-terminal, as when the script is run from a terminal."""
    (fake["dir"] / "plan").write_text("".join(p + "\n" for p in plan))
    master, slave = pty.openpty()
    proc = script_procs.start(["bash", str(SCRIPT), *args], env=fake["env"], stdout=slave, stderr=slave)
    os.close(slave)
    chunks: List[bytes] = []
    # Bounded, as every wait here is: a script that never ends fails the test instead of hanging it.
    deadline = time.time() + script_procs.TIMEOUT
    while time.time() < deadline:
        # Drain as it runs, or a full pty buffer would block the script.
        ready, _, _ = select.select([master], [], [], 0.2)
        if ready:
            try:
                data = os.read(master, 4096)
            except OSError:
                break
            if not data:
                break
            chunks.append(data)
        elif proc.poll() is not None:
            break
    try:
        proc.wait(timeout=10)
    finally:
        script_procs.kill_group(proc)
        os.close(master)
    log = fake["data"] / "auto_run.log"
    return {"code": proc.returncode, "out": b"".join(chunks).decode(), "log": log.read_text() if log.exists() else ""}


def test_zotwise_output_reaches_the_terminal_directly(fake):
    # Not through a pipe: zotwise sees a terminal, so its progress bar and colors show.
    _start(fake, five=0.1, week=0.3)
    r = _script_on_a_terminal(fake, ["0 1 0.1 0.3", "0 0 0.1 0.3"], "--", "ingest")
    assert r["code"] == 0 and "fake zotwise output line for call 1" in r["out"]
    assert (fake["dir"] / "stdout").read_text().splitlines() == ["terminal", "terminal"]
    # auto_run.log keeps the script's own decision lines only.
    assert "fake zotwise output line" not in r["log"] and "batch result: exit 0, 1 extracted ok" in r["log"]


def test_a_render_failure_exits_0_and_the_run_continues(fake):
    # Render failures are listed, never an exit code, so the batches go on.
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 3 0.1 0.3 allowed render_failed", "0 2 0.1 0.3", "0 0 0.1 0.3"], "--", "ingest")
    assert r["code"] == 0 and len(r["calls"]) == 3 and "Render failures: K2" in r["out"]
    assert "5 in all" in r["log"] and "stop:" not in r["log"]


def test_total_trims_the_last_batch(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 10 0.1 0.3", "0 10 0.1 0.3", "0 5 0.1 0.3"],
                "--batch", "10", "--total", "25", "--", "ingest", "rerun", "--older-only")
    assert [c.split()[-1] for c in r["calls"]] == ["10", "10", "5"]
    assert r["calls"][0] == "ingest rerun --older-only --limit 10"
    assert r["code"] == 0 and "done: --total 25 reached" in r["log"]


def test_extracted_with_runs_in_batches_after_its_parse_step(fake):
    # `ingest rerun --extracted-with MODEL` runs unattended, checked
    # by zotwise first as every batch command is.
    _start(fake, five=0.1, week=0.3)
    args = ("ingest", "rerun", "--extracted-with", "claude-opus-5", "--model", "claude-opus-5-5")
    r = _script(fake, ["0 2 0.1 0.3", "0 0 0.1 0.3"], *args)
    assert r["code"] == 0 and r["parsed"] == [" ".join(args) + " --limit 1 --parse-only"]
    assert r["calls"] == [" ".join(args) + " --limit 10"] * 2


@pytest.mark.parametrize("flags", [["--model", "claude-opus-5-5", "--older-only"],
                                   ["--model=claude-opus-5-5", "--extracted-with", "claude-opus-5"]])
def test_rerun_accepts_its_flag_after_other_flags(fake, flags):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 1 0.1 0.3", "0 0 0.1 0.3"], "ingest", "rerun", *flags)
    assert r["code"] == 0 and r["calls"] == [" ".join(["ingest", "rerun", *flags, "--limit 10"])] * 2


def test_rerun_with_only_other_flags_is_still_refused(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 1 0.1 0.3"], "ingest", "rerun", "--model", "claude-opus-5-5")
    assert r["code"] == 2 and r["calls"] == [] and "only as 'ingest rerun --older-only'" in r["out"]


def test_the_full_output_says_so_when_another_process_wrote_a_log_during_the_batch(fake):
    _start(fake, five=0.1, week=0.3)
    # The fake zotwise writes its own log in a failing batch; another process writes a second one during the call,
    # so it is newer than the batch's start however long the script took to get there.
    (fake["dir"] / "other_log").touch()
    r = _script(fake, ["1 0 0.1 0.3"], "ingest")
    assert r["code"] == 1
    assert "the newest of 2 logs written since this batch began" in r["log"]


def test_the_full_output_never_names_a_log_older_than_the_batch(fake):
    # Another process's log, written before this batch started, is not this batch's output.
    _start(fake, five=0.1, week=0.3)
    runs = fake["data"] / "logs" / "runs"
    runs.mkdir(parents=True)
    stale = runs / "other-process.log"
    stale.write_text("not ours\n")
    old = time.time() - 3600
    os.utime(stale, (old, old))
    (fake["dir"] / "no_run_log").touch()
    r = _script(fake, ["1 0 0.1 0.3"], "ingest")
    assert r["code"] == 1 and "other-process.log" not in r["log"]
    assert "its full output: no run log found" in r["log"]


def test_check_accepts_extracted_with(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 1 0.1 0.3"], "--check", "ingest", "rerun", "--extracted-with=claude-opus-5")
    assert r["code"] == 0 and r["calls"] == [] and "ingest rerun --extracted-with=claude-opus-5 --limit 10" in r["out"]
    assert r["parsed"] == ["ingest rerun --extracted-with=claude-opus-5 --limit 1 --parse-only"]


def test_a_route_helper_failure_is_refused_with_the_helpers_own_line(fake, tmp_path):
    # A `uv` that fails only the helper's `route` command, as an unreadable config at that moment would.
    real_uv = shutil.which("uv")
    wrapper = Path(fake["env"]["PATH"].split(":")[0]) / "uv"
    wrapper.write_text(f'#!/usr/bin/env bash\n'
                       f'for a in "$@"; do if [[ "$a" == route ]]; then '
                       f'echo "warning: VIRTUAL_ENV=/x does not match the project environment" >&2; '
                       f'echo "cannot read data_dir from config.toml: boom" >&2; exit 1; fi; done\n'
                       f'exec "{real_uv}" "$@"\n')
    wrapper.chmod(0o755)
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 1 0.1 0.3"], "--", "ingest")
    assert r["code"] == 2 and "cannot read data_dir from config.toml: boom" in r["out"]
    # The reason is the helper's last line; uv's own warning before it is not the refusal.
    assert "auto_run.sh: cannot read data_dir from config.toml: boom" in r["out"]
    assert "--route must be subscription or batch_api" not in r["out"] and r["calls"] == []


@pytest.mark.parametrize("args, says", [
    (["--", "ingest", "--limit", "5"], "do not pass --limit"),
    (["--", "ingest", "--limit=5"], "do not pass --limit"),
    (["--", "ingest", "--dry-run"], "do not pass --dry-run"),
    (["--", "refs", "resolve"], "only 'ingest', 'ingest rerun --older-only', 'ingest rerun --extracted-with', "
                                "'summaries' or 'equations fill'"),
    (["--", "equations", "status"], "'equations status' is not a batch command"),
    (["--", "equations", "fill", "--keys", "K1"], "do not pass --keys"),
    (["--", "equations", "fill", "--redo"], "do not pass --redo"),
    (["--", "ingest", "rerun", "KEY1"], "only as 'ingest rerun --older-only' or 'ingest rerun --extracted-with MODEL'"),
    (["--", "ingest", "status"], "not a batch command"),
    (["--batch", "0", "--", "ingest"], "--batch must be"),
    (["--weekly-max", "lots", "--", "ingest"], "--weekly-max must be"),
    (["--five-hour-max", "150", "--", "ingest"], "--five-hour-max must be a percent"),
    ([], "give the zotwise arguments"),
    (["--bogus", "ingest"], "unknown option --bogus"),
    # 2026-10-25: accepted, then an hour's wait before zotwise refused it. Now zotwise refuses it first.
    (["--", "ingest", "--check"], "zotwise refuses these arguments: zotwise ingest: error: unrecognized "
                                  "arguments: --check"),
    (["ingest", "--bogus"], "unrecognized arguments: --bogus"),
    # A route that is not one is refused even where the parser let it through.
    (["--", "ingest", "--route", "batch"], "--route must be subscription or batch_api"),
])
def test_bad_arguments_are_refused_before_anything_runs(fake, args, says):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 1 0.1 0.3"], *args)
    assert r["code"] == 2 and says in r["out"] and r["calls"] == [] and r["log"] == ""


def test_arguments_are_checked_by_zotwise_before_any_wait(fake):
    _start(fake, five=0.95, week=0.3, five_reset_in=3600)       # a run would wait an hour first
    r = _script(fake, ["0 1 0.1 0.3"], "ingest", "--collection", "RPI", "--check")
    assert r["code"] == 2 and r["sleeps"] == [] and r["calls"] == [] and r["log"] == ""
    assert r["parsed"] == ["ingest --collection RPI --check --limit 1 --parse-only"]


@pytest.mark.parametrize("args", [
    ["--weekly-max", "80", "ingest", "--collection", "RPI"],
    ["--weekly-max", "80", "--", "ingest", "--collection", "RPI"],
])
def test_the_separator_is_optional(fake, args):
    # The first word that is not an option of the script starts
    # the zotwise arguments; `--` is still accepted.
    _start(fake, five=0.1, week=0.7)
    r = _script(fake, ["0 1 0.1 0.3", "0 0 0.1 0.3"], *args)
    assert r["code"] == 0 and r["calls"] == ["ingest --collection RPI --limit 10"] * 2
    assert "weekly max 80%" in r["log"]


def test_check_without_the_separator(fake):
    _start(fake, five=0.42, week=0.3)
    r = _script(fake, ["0 1 0.1 0.3"], "--check", "ingest", "--collection", "RPI")
    assert r["code"] == 0 and r["calls"] == [] and "would run:" in r["out"] and "ingest --collection RPI --limit 10" in r["out"]


def test_check_reads_and_runs_nothing(fake):
    _start(fake, five=0.42, week=0.3)
    r = _script(fake, ["0 1 0.1 0.3"], "--check", "--", "ingest")
    assert r["code"] == 0 and r["calls"] == [] and r["log"] == ""
    assert "5-hour window: 42.0%" in r["out"] and "next:          run:" in r["out"]
    assert "ingest --limit 10" in r["out"]



def test_check_skips_a_newer_log_without_an_event(fake):
    _start(fake, five=0.2, week=0.66)
    _log(fake["data"] / "logs" / "ask" / "2026-11-21.log", "INFO ask server started")    # newer, no event
    r = _script(fake, ["0 1 0.1 0.3"], "--check", "equations", "fill")
    assert r["code"] == 0 and r["calls"] == []
    assert "weekly window: 66.0%" in r["out"] and "start.log" in r["out"]
    assert "next:          stop: weekly cap reached" in r["out"]


def test_check_and_the_batch_line_say_when_no_log_has_an_event(fake):
    _log(fake["data"] / "logs" / "ask" / "2026-11-21.log", "INFO ask server started")
    r = _script(fake, ["0 1 0.1 0.3"], "--check", "ingest")
    assert "read from:     no usage reading found" in r["out"]
    assert "next:          run: no usage reading found; 5-hour 0%, weekly 0%" in r["out"]
    r = _script(fake, ["0 0 0.1 0.3"], "ingest")
    assert "batch: no usage reading found; 5-hour 0%, weekly 0%: under the caps; running" in r["log"]

def test_help_lists_every_option_with_its_default(fake):
    r = _script(fake, [], "--help")
    # The three usage defaults are the task's caps from config.toml.
    for option, default in (("--five-hour-max", "[the task's cap]"), ("--weekly-max", "[the task's cap]"),
                            ("--batch", "[10]"), ("--total", "[unlimited]"), ("--max-wait", "[the task's cap]"),
                            ("--check", "")):
        # An option with a short letter is listed as `-W, --weekly-max PCT`.
        line = next(x for x in r["out"].splitlines() if re.match(rf"\s*(-\w, )?{option}\b", x))
        assert default in line
    assert "for summaries: concepts per batch; use --batch 40" in r["out"]


# Summaries

def test_summaries_loops_until_no_batch_is_stored(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 40 0.2 0.3", "0 12 0.3 0.31", "0 0 0.3 0.31"],
                "--batch", "40", "summaries", "--model", "claude-opus-5-5")
    assert r["code"] == 0 and r["calls"] == ["summaries --model claude-opus-5-5 --limit 40"] * 3
    assert r["parsed"] == ["summaries --model claude-opus-5-5 --limit 1 --parse-only"]
    assert "1 stored ok (40 concepts), 0 refused" in r["log"] and "52 concepts in all" in r["log"]
    assert "done: exit 0 and no batch run" in r["log"]


def test_summaries_exit_3_waits_on_the_summaries_session_log(fake):
    # The reading after the batch comes from logs/summaries/, the newest session log: rejected, so it waits.
    _start(fake, five=0.5, week=0.3)
    r = _script(fake, ["3 40 1.0 0.3 rejected", "0 0 0.1 0.3"], "--batch", "40", "summaries")
    assert r["code"] == 0 and len(r["calls"]) == 2 and len(r["sleeps"]) == 1
    assert "exit 3, stopped on a usage limit" in r["log"]


def test_summaries_total_counts_concepts(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 40 0.1 0.3", "0 20 0.1 0.3"], "--batch", "40", "--total", "60", "summaries")
    assert [c.split()[-1] for c in r["calls"]] == ["40", "20"] and "done: --total 60 reached" in r["log"]


def test_summaries_an_all_refused_run_goes_on(fake):
    # Run 20261118T123830Z had 2 batches, both refused, and the auto run ended
    # with 850 concepts still due. Refused concepts are skipped from then on, so the next run goes on.
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 0/2/2 0.1 0.3", "0 40 0.2 0.3", "0 0/0/0 0.2 0.3"], "--batch", "40", "summaries")
    assert r["code"] == 0 and len(r["calls"]) == 3
    assert "2 batches: 0 stored ok (0 concepts), 2 refused" in r["log"] and "40 concepts in all" in r["log"]
    assert "done: exit 0 and no batch run" in r["log"]


def test_summaries_a_no_batch_run_is_done(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 0/0/0 0.1 0.3", "0 40 0.1 0.3"], "--batch", "40", "summaries")
    assert r["code"] == 0 and len(r["calls"]) == 1
    assert "done: exit 0 and no batch run (nothing due, or only concepts skipped after refusals left)" in r["log"]


def test_summaries_an_all_failed_run_stops(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 0/2/0 0.1 0.3", "0 40 0.1 0.3"], "--batch", "40", "summaries")
    assert r["code"] == 1 and len(r["calls"]) == 1
    assert "stop: exit 0 but all 2 batches failed (none stored, none refused)" in r["log"]
    assert "logs/runs/call1-ingest.log" in r["log"]


def test_summaries_run_reads_batches_and_refusals(tmp_path):
    log = tmp_path / "run_log.jsonl"
    assert au.summaries_run(log, "2026-11-18T00:00:00Z") == {"ok": 0, "batches": 0, "batches_ok": 0, "refused": 0,
                                                              "fallback": 0}
    log.write_text("".join(json.dumps(e) + "\n" for e in (
        {"type": "summaries", "started": "2026-11-18T12:38:30Z", "batches": 2, "batches_ok": 0, "concepts_ok": 0,
         "refused": ["batch 1: safety check", "batch 2: safety check"], "failed": []},
        {"type": "run", "started": "2026-11-18T12:41:00Z", "outcomes": {"ok": 3}})))
    assert au.summaries_run(log, "2026-11-18T12:00:00Z") == {"ok": 0, "batches": 2, "batches_ok": 0, "refused": 2,
                                                              "fallback": 0}
    assert au.summaries_run(log, "2026-11-18T12:39:00Z")["batches"] == 0       # started before --since
    # A line from before `batches` and `refused` were logged never reads as all failed.
    log.write_text(json.dumps({"type": "summaries", "started": "2026-11-18T11:00:00Z", "batches_ok": 2}) + "\n")
    assert au.summaries_run(log, "2026-11-18T09:00:00Z") == {"ok": 2, "batches": 2, "batches_ok": 2, "refused": 0,
                                                              "fallback": 0}


def test_equations_run_reads_the_equations_line(tmp_path):
    log = tmp_path / "run_log.jsonl"
    log.write_text("".join(json.dumps(e) + "\n" for e in (
        {"type": "summaries", "started": "2026-11-21T12:00:00Z", "batches": 1, "batches_ok": 1, "concepts_ok": 9},
        {"type": "equations", "started": "2026-11-21T12:10:00Z", "batches": 3, "batches_ok": 2, "equations_ok": 31,
         "refused": ["session 3: safety check"]})))
    assert au.summaries_run(log, "2026-11-21T00:00:00Z", "equations") == {"ok": 31, "batches": 3, "batches_ok": 2,
                                                                         "refused": 1, "fallback": 0}
    assert au.summaries_run(log, "2026-11-21T00:00:00Z")["ok"] == 9


@pytest.mark.parametrize("code", ["1", "2"])
def test_summaries_exit_1_and_2_stop(fake, code):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, [f"{code} 0 0.1 0.3", "0 5 0.1 0.3"], "summaries")
    assert r["code"] == 1 and len(r["calls"]) == 1 and f"stop: zotwise exited {code}" in r["log"]


def test_check_works_for_summaries(fake):
    _start(fake, five=0.42, week=0.3)
    r = _script(fake, [], "--check", "--batch", "40", "summaries")
    assert r["code"] == 0 and r["calls"] == [] and r["log"] == ""
    assert "summaries --limit 40" in r["out"] and r["parsed"] == ["summaries --limit 1 --parse-only"]


@pytest.mark.parametrize("args, says", [
    (["summaries", "--limit", "5"], "do not pass --limit"),
    (["summaries", "--dry-run"], "do not pass --dry-run"),
    (["summaries", "--all"], "do not pass --all"),
    (["summaries", "--all", "--explainers"], "do not pass --all"),
    (["summaries", "--concepts", "salt expulsion"], "do not pass --concepts"),
    (["summaries", "status"], "'summaries status' is not a batch command"),
])
def test_summaries_one_off_options_are_refused(fake, args, says):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 1 0.1 0.3"], *args)
    assert r["code"] == 2 and says in r["out"] and r["calls"] == [] and r["parsed"] == []


# Split and retry passed through; groups file

def test_summaries_split_refused_is_passed_through(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 40 0.1 0.3", "0 0/0/0 0.1 0.3"], "--batch", "40", "summaries", "--split-refused")
    assert r["code"] == 0 and r["calls"] == ["summaries --split-refused --limit 40"] * 2
    assert r["parsed"] == ["summaries --split-refused --limit 1 --parse-only"]



def test_summaries_no_render_is_passed_through(fake):
    # --no-render goes to zotwise as any argument, checked by --parse-only first.
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 40 0.1 0.3", "0 0/0/0 0.1 0.3"], "--batch", "40", "summaries", "--no-render")
    assert r["code"] == 0 and r["calls"] == ["summaries --no-render --limit 40"] * 2
    assert r["parsed"] == ["summaries --no-render --limit 1 --parse-only"]

GROUPS = """# retry of the concepts marked refused
Alpha one
Beta two

# a comment alone is no group


Gamma three
"""


def _groups(fake, text: str = GROUPS) -> str:
    path = fake["dir"].parent / "groups.txt"
    path.write_text(text)
    return str(path)


def test_groups_run_in_file_order_one_run_each(fake):
    _start(fake, five=0.1, week=0.3)
    groups = _groups(fake)
    r = _script(fake, ["0 2 0.1 0.3", "0 0/1/1 0.1 0.3"], "--batch", "40", "--groups", groups,
                "summaries", "--split-refused")
    assert r["code"] == 0
    assert r["calls"] == ["summaries --split-refused --concepts Alpha one Beta two --limit 2",
                          "summaries --split-refused --concepts Gamma three --limit 1"]
    # Every name checked by zotwise once, before anything ran.
    assert r["parsed"][-1] == ("summaries --split-refused --concepts Alpha one Beta two Gamma three --limit 1 "
                               "--parse-only")
    assert "group 1 of 2: " in r["log"] and "group 2 of 2: " in r["log"]
    assert "group 2 result: exit 0, 1 batches: 0 stored ok, 1 refused" in r["log"]
    assert "done: last group (2) run; 2 concepts stored ok in all" in r["log"]



def test_groups_pass_no_render_through(fake):
    _start(fake, five=0.1, week=0.3)
    groups = _groups(fake)
    r = _script(fake, ["0 2 0.1 0.3", "0 0/1/1 0.1 0.3"], "--batch", "40", "--groups", groups,
                "summaries", "--no-render")
    assert r["code"] == 0
    assert r["calls"] == ["summaries --no-render --concepts Alpha one Beta two --limit 2",
                          "summaries --no-render --concepts Gamma three --limit 1"]
    assert r["parsed"][-1] == ("summaries --no-render --concepts Alpha one Beta two Gamma three --limit 1 "
                               "--parse-only")

def test_groups_start_skips_the_groups_before_it(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 1 0.1 0.3"], "--groups", _groups(fake), "--start", "2", "summaries")
    assert r["code"] == 0 and r["calls"] == ["summaries --concepts Gamma three --limit 1"]


def test_groups_an_unknown_name_is_refused_with_its_line_before_any_run(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 1 0.1 0.3"], "--groups", _groups(fake, "Alpha one\n\nBogus name\n"), "summaries")
    assert r["code"] == 2 and r["calls"] == [] and r["sleeps"] == []
    assert "line 3: 'Bogus name' is not a concept in concepts.yaml" in r["out"]


def test_groups_exit_3_reruns_the_same_group(fake):
    _start(fake, five=0.5, week=0.3)
    r = _script(fake, ["3 1 1.0 0.3 rejected", "0 2 0.1 0.3", "0 1 0.1 0.3"], "--groups", _groups(fake),
                "summaries")
    assert r["code"] == 0 and len(r["sleeps"]) == 1
    assert r["calls"] == ["summaries --concepts Alpha one Beta two --limit 2"] * 2 + \
        ["summaries --concepts Gamma three --limit 1"]
    assert "group 1 result: exit 3, stopped on a usage limit; reading usage again, then group 1 again" in r["log"]


def test_groups_an_all_failed_group_stops_and_says_where_to_resume(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 2 0.1 0.3", "0 0/2/0 0.1 0.3"], "--groups", _groups(fake), "summaries")
    assert r["code"] == 1 and len(r["calls"]) == 2
    assert "stop: group 2: exit 0 but all 2 batches failed" in r["log"] and "resume with --start 2" in r["log"]


def test_groups_total_counts_concepts_stored_ok(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 2 0.1 0.3"], "--total", "2", "--groups", _groups(fake), "summaries")
    assert r["code"] == 0 and len(r["calls"]) == 1
    assert "done: --total 2 reached; resume with --start 2" in r["log"]


@pytest.mark.parametrize("args, says", [
    (["--groups", "GROUPS", "ingest"], "--groups is only for summaries"),
    (["--start", "2", "summaries"], "--start goes with --groups"),
    (["--groups", "GROUPS", "--start", "3", "summaries"], "--start 3 is past the last group (2 in"),
    (["--groups", "/no/such/file", "summaries"], "--groups: no such file"),
    (["--groups", "GROUPS", "summaries", "--concepts", "X"], "do not pass --concepts"),
])
def test_groups_bad_arguments_are_refused(fake, args, says):
    _start(fake, five=0.1, week=0.3)
    groups = _groups(fake)
    r = _script(fake, [], *[groups if a == "GROUPS" else a for a in args])
    assert r["code"] == 2 and r["calls"] == [] and says in r["out"]


def test_groups_check_says_what_group_would_run(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, [], "--check", "--groups", _groups(fake), "--start", "2", "summaries")
    assert r["code"] == 0 and r["calls"] == []
    assert "would run:     group 2 of 2: zotwise summaries --concepts Gamma three --limit 1" in r["out"]


def test_groups_file_parsing():
    groups = au.parse_groups(GROUPS)
    assert groups == [[(2, "Alpha one"), (3, "Beta two")], [(8, "Gamma three")]]
    checked = "summaries: unknown concept\tGamma three\tis not a concept in concepts.yaml\n"
    assert au.name_problems(groups, checked) == ["line 8: 'Gamma three' is not a concept in concepts.yaml"]
    assert au.name_problems(groups, "warning\nconfig.toml: no such file\n") == ["config.toml: no such file"]


THRESHOLDS = re.compile(r" --five-hour-max \S+ --weekly-max \S+$")


def _unthreshold(call: str) -> str:
    """Every zotwise call ends with the usage thresholds passed down; the older tests compare the rest."""
    return THRESHOLDS.sub("", call)


def test_the_thresholds_go_down_to_zotwise_and_check_prints_the_workers(fake):
    # zotwise reads usage before each session start with the script's own thresholds.
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 1 0.1 0.3", "0 0 0.1 0.3"], "--five-hour-max", "80", "--weekly-max", "70", "--", "ingest",
                "--workers", "3")
    assert r["code"] == 0 and r["raw_calls"][0].endswith("--workers 3 --limit 10 --five-hour-max 80 --weekly-max 70")
    r = _script(fake, ["0 1 0.1 0.3"], "--check", "ingest", "--workers", "2")
    assert "workers:       2 (sessions at once; zotwise starts none at 5-hour 90% or weekly 60%)" in r["out"]
    assert "--limit 10 --five-hour-max 90 --weekly-max 60" in r["out"]
    r = _script(fake, ["0 1 0.1 0.3"], "--check", "ingest")
    assert "workers:       1 " in r["out"]


def test_the_batch_api_route_needs_a_total_reads_no_usage_and_splits_it_over_the_runs(fake):
    # `ingest --route batch_api` runs batches as auto_backlog.sh does.
    _start(fake, five=0.99, week=0.99)              # subscription usage is not read on this route
    r = _script(fake, ["0 1 0 0"], "ingest", "--route", "batch_api")
    assert r["code"] == 2 and "--route batch_api needs --usd-total" in r["out"]
    r = _script(fake, ["0 1 0 0"], "--weekly-max", "50", "--usd-total", "5", "ingest", "--route", "batch_api")
    assert r["code"] == 2 and "read subscription usage" in r["out"]
    r = _script(fake, ["0 1 0 0"], "--usd-total", "5", "ingest")
    assert r["code"] == 2 and "--usd-total goes with --route batch_api" in r["out"]
    r = _script(fake, ["0 1 0 0"], "--check", "--usd-total", "5", "ingest", "--route", "batch_api")
    assert r["code"] == 0 and "route:         batch_api" in r["out"] and "--usd-total 5" in r["out"]
    fake["env"]["FAKE_USD_PER_RUN"] = "2"
    r = _script(fake, ["0 1 0 0", "0 1 0 0", "0 1 0 0", "0 1 0 0"], "--usd-total", "5", "ingest", "--route",
                "batch_api")
    caps = [c.split("--usd-total ")[1] for c in r["raw_calls"]]
    assert r["code"] == 0 and r["sleeps"] == [] and caps == ["5.0", "3.0", "1.0"]
    assert "done: --usd-total $5 reached ($6.0 spent)" in r["log"] and "five-hour" not in "".join(r["raw_calls"])


# --check says each command's refusal fallback list, off by default.

def test_check_says_the_refusal_fallback_is_off_by_default(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 1 0.1 0.3"], "--check", "ingest")
    assert r["code"] == 0 and "refusal fallback: off" in r["out"]


def test_fallback_from_reads_the_commands_list(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text('extract_refusal_models = ["claude-opus-5:high"]\n')
    assert au.fallback_from(["ingest"], config) == "claude-opus-5:high"
    assert au.fallback_from(["ingest", "--no-fallback"], config) == "off"
    assert au.fallback_from(["summaries"], config) == "off"
    assert au.fallback_from(["discovery", "backlog", "triage"], config) == ""


# Results the refusal fallback stored count as progress for the keep-going rule.

def test_summaries_run_counts_what_the_fallback_settled(tmp_path):
    log = tmp_path / "run_log.jsonl"
    log.write_text(json.dumps({"type": "summaries", "started": "2026-11-30T12:00:00Z", "batches": 0, "batches_ok": 0,
                               "concepts_ok": 3, "refused": [], "refusal_fallback": [
                                   {"model": "claude-opus-5:high", "sent": 4, "ok": 3, "refused": 1}]}) + "\n")
    assert au.summaries_run(log, "2026-11-30T00:00:00Z") == {"ok": 3, "batches": 0, "batches_ok": 0, "refused": 0,
                                                              "fallback": 4}


def test_a_run_only_the_fallback_stored_in_keeps_the_auto_run_going(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 3/0/0/3 0.1 0.3", "0 0/0/0 0.1 0.3"], "--total", "20", "summaries")
    assert len(r["calls"]) == 2, r["log"]
    assert "3 settled by the refusal fallback" in r["log"] and "done: exit 0 and no batch run" in r["log"]


def test_ingest_counts_a_paper_the_fallback_extracted_as_ok(tmp_path):
    # The run line's outcomes count the fallback session's ok, so the auto run goes on.
    log = tmp_path / "run_log.jsonl"
    log.write_text(json.dumps({"type": "run", "started": "2026-11-30T12:00:00Z",
                               "outcomes": {"refused": 1, "ok": 1},
                               "refusal_fallback": [{"model": "claude-opus-5:high", "sent": 1, "ok": 1,
                                                     "refused": 0}]}) + "\n")
    assert au.ran_ok(log, "2026-11-30T00:00:00Z") == 1


# The defaults come from the task's caps in config.toml, the flags win, --check names the source.

def _config(fake, extra: str) -> None:
    path = Path(fake["env"]["AUTO_RUN_CONFIG"])
    path.write_text(f'data_dir = "{fake["data"]}"\n{extra}')


def test_the_defaults_come_from_the_tasks_caps(fake):
    _config(fake, "[usage]\nweekly_max = 50\nmax_wait_hours = 2\n[usage.ingest]\nfive_hour_max = 80\n")
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, [], "--check", "ingest")
    assert r["code"] == 0
    assert ("caps:          ingest: 5-hour max 80% ([usage.ingest]), weekly max 50% ([usage]), max wait 2 h "
            "([usage])") in r["out"]
    assert "--five-hour-max 80 --weekly-max 50" in r["out"]
    # summaries reads its own table, here none: [usage] and built-in.
    r = _script(fake, [], "--check", "summaries")
    assert "summaries: 5-hour max 90% (built-in), weekly max 50% ([usage])" in r["out"]


def test_a_flag_wins_over_the_config_cap_and_is_named(fake):
    _config(fake, "[usage.ingest]\nweekly_max = 50\n")
    _start(fake, five=0.1, week=0.55)
    r = _script(fake, [], "--check", "--weekly-max", "58", "ingest")
    assert "weekly max 58% (--weekly-max)" in r["out"] and "next:          run" in r["out"]
    r = _script(fake, [], "--", "ingest")
    assert r["code"] == 0 and r["calls"] == [] and "weekly 55% >= 50%" in r["log"]


def test_the_built_in_caps_without_a_table_and_the_old_key_with_its_warning(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, [], "--check", "ingest")
    assert "ingest: 5-hour max 90% (built-in), weekly max 60% (built-in), max wait 6 h (built-in)" in r["out"]
    _config(fake, "[weekly_run]\nweekly_max = 55\n")
    r = _script(fake, [], "--check", "ingest")
    assert "weekly max 55% ([weekly_run] weekly_max)" in r["out"]
    assert "warning: config.toml: [weekly_run] weekly_max has moved to weekly_max in [usage]" in r["out"]


def test_quiet_passes_down_and_shows_only_the_result_line(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["0 4 0.2 0.3", "0 0 0.3 0.31"], "-q", "--", "ingest")
    assert r["code"] == 0 and all(c.endswith("--quiet") for c in r["raw_calls"])
    script_lines = [x for x in r["out"].splitlines() if x[:2] == "20"]      # the script's own, time-stamped
    assert len(script_lines) == 1 and " done: " in script_lines[0]
    # auto_run.log keeps every line, as without the flag.
    assert "batch: " in r["log"] and "batch result: exit 0, 4 extracted ok" in r["log"]


def test_quiet_check_shows_its_last_line(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, [], "--quiet", "--check", "ingest")
    assert r["code"] == 0 and r["out"].strip().startswith("would run:") and len(r["out"].strip().splitlines()) == 1


def test_quiet_with_verbose_is_refused_before_anything_runs(fake):
    r = _script(fake, [], "-q", "-v", "--", "ingest")
    assert r["code"] == 2 and r["out"].strip() == "--quiet and --verbose cannot be used together"
    assert r["calls"] == [] and r["parsed"] == []


@pytest.mark.parametrize("arg", ["-n", "-nq", "-l", "-l5"])
def test_the_short_forms_of_dry_run_and_limit_are_refused_too(fake, arg):
    r = _script(fake, [], "--", "ingest", arg)
    assert r["code"] == 2 and "do not pass --" in r["out"] and r["calls"] == []


def test_the_scripts_own_short_options(fake):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, [], "-H", "80", "-W", "55", "--check", "ingest")
    assert r["code"] == 0 and "5-hour max 80% (--five-hour-max), weekly max 55% (--weekly-max)" in r["out"]


def test_a_misspelt_script_option_gets_the_closest_name(fake):
    r = _script(fake, [], "--weeky-max", "50", "ingest")
    assert r["code"] == 2 and "unknown option --weeky-max; did you mean --weekly-max?" in r["out"]


@pytest.mark.parametrize("args, runs", [(["-W", "4"], False), (["--weekly-max", "4"], True), (["-U", "0"], False)])
def test_a_suspicious_short_value_in_the_script_is_refused(fake, args, runs):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, [], *args, "--check", "ingest")
    assert (r["code"] == 0) is runs, r["out"]
    if not runs:
        assert "if you meant" in r["out"]


@pytest.mark.parametrize("arg", ["-mclaude-sonnet-5-5", "-elow", "-cDownstream"])
def test_a_short_letter_with_its_value_attached_is_not_taken_for_a_bundle(fake, arg):
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, [], "--check", "ingest", arg)
    assert r["code"] == 0, r["out"]


# A wait for the 5-hour window holds no lock (each batch is its own zotwise run); a lock another run took meanwhile
# is waited for, as the weekly run waits for it at its start, instead of ending the run.

def test_a_lock_taken_during_a_usage_wait_is_waited_for(fake):
    _start(fake, five=0.95, week=0.3, five_reset_in=3600)
    r = _script(fake, ["5 0 0.1 0.3", "5 0 0.1 0.3", "0 1 0.1 0.3", "0 0 0.1 0.3"], "--", "ingest")
    assert r["code"] == 0, r["log"]
    assert len(r["calls"]) == 4 and r["sleeps"][1:] == ["300", "300"]
    assert "wait: a lock is held by another zotwise run, taken while this run waited" in r["log"]
    # The screens read the line the script wrote as a lock wait, not as an idle run.
    from datetime import datetime
    from zotwise.waiting import log_wait
    line = next(x for x in r["log"].splitlines() if " wait: a lock is held" in x)
    at = datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S").timestamp()
    read = log_wait([line], now=at + 1)
    assert read is not None and read["kind"] == "lock", line


def test_a_lock_still_held_after_two_hours_ends_the_run(fake):
    _start(fake, five=0.95, week=0.3, five_reset_in=3600)
    r = _script(fake, ["5 0 0.1 0.3"] * 30, "--", "ingest")
    assert r["code"] == 1 and len(r["calls"]) == 25 and r["sleeps"][1:] == ["300"] * 24
    assert "still held after 2 hours" in r["log"]


GNU_STAT = """#!/usr/bin/env python3
# GNU coreutils' stat, as on Linux: -f is filesystem status (no file time, exit 0), -c %Y the file's mtime.
import os, sys
args = sys.argv[1:]
if args[:1] == ["-c"] and args[1] == "%Y":
    print(int(os.stat(args[2]).st_mtime))
elif args[:1] == ["-f"]:
    print("  File: \\"%s\\"\\n    ID: 0 Namelen: 255 Type: ext2/ext3" % args[-1])
else:
    sys.exit(1)
"""


def test_the_run_log_is_named_where_stat_is_gnu_stat(fake):
    # Linux runs GNU stat, where `stat -f` prints filesystem status and still exits 0.
    stat = Path(fake["env"]["PATH"].split(":")[0]) / "stat"
    stat.write_text(GNU_STAT)
    stat.chmod(0o755)
    _start(fake, five=0.1, week=0.3)
    r = _script(fake, ["1 0 0.1 0.3"], "--", "ingest")
    run_log = fake["data"] / "logs" / "runs" / "call1-ingest.log"
    assert r["code"] == 1 and f"stop: zotwise exited 1; its full output: {run_log}" in r["log"]


def _signalled(fake, signum: int, group: bool = False, again: str = "", second: int = 0) -> Dict[str, Any]:
    """Runs one ingest batch that blocks, and sends the signal once the fake says it is blocked: to the script
    alone, as launchd does, or with `group` to its whole process group, as the app's Stop does (the script leads
    its group, from script_procs.start). `again`: a file the fake writes while it stops; once it is there, signal
    `second` the same way, as a restart may send while the run cleans up."""
    import signal as _signal
    sig = _signal.Signals(signum)
    _start(fake, five=0.1, week=0.3)
    (fake["dir"] / "plan").write_text("0 1 0.1 0.3\n")
    (fake["dir"] / "block").touch()
    proc = script_procs.start(["bash", str(SCRIPT), "ingest"], env=fake["env"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def wait_for(path: Path) -> None:
        end = time.time() + 90
        while not path.exists():
            if proc.poll() is not None or time.time() >= end:
                # Read only once the group is gone, so nothing left holding the pipe keeps the read waiting.
                script_procs.kill_group(proc)
                raise AssertionError(f"{path.name} never appeared: " + proc.communicate(timeout=10)[0])
            time.sleep(0.05)

    def send(sig: int) -> None:
        if group:
            os.killpg(proc.pid, sig)
        else:
            proc.send_signal(sig)
    try:
        wait_for(fake["dir"] / "blocked")
        send(sig)
        if again:
            wait_for(fake["dir"] / again)
            send(_signal.Signals(second))
    except BaseException:
        script_procs.kill_group(proc)
        raise
    out, _ = script_procs.finish(proc)
    signals = fake["dir"] / "signals"
    return {"code": proc.returncode, "out": out, "signals": signals.read_text().splitlines() if signals.exists() else [],
            "lines": [x.split(" ", 2)[2] for x in (fake["data"] / "auto_run.log").read_text().splitlines()],
            "calls": (fake["dir"] / "calls").read_text().splitlines()}


@pytest.mark.parametrize("signum,sig,code,passed", [(15, "SIGTERM", 143, "TERM"), (1, "SIGHUP", 129, "HUP"),
                                                    (2, "SIGINT", 130, "TERM")])
def test_a_signal_is_passed_on_and_the_log_ends_with_the_childs_result_and_an_end_line(fake, signum, sig, code,
                                                                                        passed):
    r = _signalled(fake, signum)
    assert r["code"] == code, r["out"]
    # SIGINT reaches zotwise as SIGTERM: a command started in the background ignores SIGINT.
    assert r["signals"] == [passed]
    # The result line names the signal zotwise was sent and its exit (128 + that signal); the end line the one this
    # script got.
    sent = {"SIGTERM": "SIGTERM", "SIGHUP": "SIGHUP", "SIGINT": "SIGTERM (passed on for SIGINT)"}[sig]
    assert r["lines"][-2:] == [f"batch result: exit {128 + (1 if passed == 'HUP' else 15)}, zotwise stopped by {sent}; 0 in all",
                               f"end: stopped ({sig})"], r["lines"]
    assert len(r["calls"]) == 1             # no further batch
    # zotwise's handler ended its session.
    assert script_procs.session_gone(fake["dir"])


# A stop of the whole group reaches zotwise and the script together, so zotwise may have ended before the script's
# trap reads its code; bash 4 and later (Linux) have then collected it already, and the line says the code is not
# known. bash 3.2 (macOS's, which the scheduled runs use) still reads it.
_GROUP_STOPPED = ["batch result: exit 143, zotwise stopped by SIGTERM; 0 in all", "end: stopped (SIGTERM)"]
_GROUP_STOPPED_UNKNOWN = ["batch result: exit unknown, zotwise stopped by SIGTERM; 0 in all", "end: stopped (SIGTERM)"]


def test_a_stop_of_the_whole_group_and_a_second_signal_during_the_cleanup_end_the_run_once(fake):
    # The app's Stop reaches the script and zotwise together; the second signal lands while zotwise is still
    # stopping and the script waits for it. Neither may cut the cleanup short or write a line twice. (A second
    # SIGTERM would wait for the first one's trap anyway; a SIGHUP would not, were it not ignored.)
    (fake["dir"] / "slow_stop").touch()
    r = _signalled(fake, 15, group=True, again="stopping", second=1)
    assert r["code"] == 143, r["out"]
    assert r["signals"] == ["TERM"]
    assert r["lines"][-2:] in (_GROUP_STOPPED, _GROUP_STOPPED_UNKNOWN), r["lines"]
    assert len([x for x in r["lines"] if x.startswith(("end: ", "batch result: "))]) == 2, r["lines"]
    assert script_procs.session_gone(fake["dir"])


def test_a_command_with_no_handler_dies_at_once_and_its_session_is_out_of_the_scripts_reach(fake):
    # Every zotwise command ends its sessions on SIGTERM. One that did not would die at once: the script still
    # logs its result and its end line, but the session, in a session of its own, runs on. Only the command's own
    # handler can end it.
    (fake["dir"] / "no_handler").touch()
    r = _signalled(fake, 15, group=True)
    assert r["code"] == 143, r["out"]
    assert r["signals"] == []
    assert r["lines"][-2:] in (_GROUP_STOPPED, _GROUP_STOPPED_UNKNOWN), r["lines"]
    assert script_procs.session_alive(fake["dir"])
