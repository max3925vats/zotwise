"""scripts/discovery_run.sh end to end with fakes only, and scripts/discovery_report.py's
notification text as unit tests. On PATH: a fake `zotwise` (only `discovery run`, which records a `runs` row as
the real one does), and the weekly run's fakes for `claude`, `curl`, `open`, `osascript`, `launchctl` and `sleep`.
HOME, the config and data are under tmp_path, so nothing here touches data/, ~/Library, launchd or a model.
"""

import importlib.util
import json
import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest

import script_procs

from zotwise.config import REPO_ROOT
from zotwise.legacy_names import OLD_AGENT_LABELS

from test_weekly_run import FAKES, _dead_pid

SCRIPT = REPO_ROOT / "scripts" / "discovery_run.sh"
sys.path.insert(0, str(REPO_ROOT / "scripts"))
_spec = importlib.util.spec_from_file_location("discovery_report", REPO_ROOT / "scripts" / "discovery_report.py")
dr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dr)

FAKE_ZOTWISE = r"""#!/usr/bin/env bash
# Fake zotwise: `discovery run [--dry-run | --collect-only]` only. A real run exits $FAKE_DIR/run_code (0) and, when
# $FAKE_DIR/run_counts exists, writes its `runs` row of kind run at its start (outcome empty, as run.start_row does)
# and fills it in with that outcome and those counts at its end, as the feeds and sunday.py do. With
# $FAKE_DIR/dies_after_start it stops after the start row (a crash, say), leaving that row as it is.
# With $FAKE_DIR/block, a real or collect-only run holds the discovery lock under its run id, with its `runs` row
# written, starts a stand-in for a claude session in a session of its own (script_procs.SESSION_PY), touches
# $FAKE_DIR/blocked and runs until a signal. By default it ends as every zotwise command does on SIGTERM or
# SIGHUP: the first one is recorded in $FAKE_DIR/signals, ends the session, releases the lock and exits 128 + the
# signal (after a second with $FAKE_DIR/slow_stop, as sessions take a moment to end), and a later one is ignored.
# With $FAKE_DIR/no_handler it has no handler: the signal kills it at once,
# its lock file stays with its dead pid and the session runs on, out of reach.
set -euo pipefail
echo "$*" >> "$FAKE_DIR/calls"
[[ "$1 $2" == "discovery run" ]] || { echo "fake zotwise: unexpected $*" >&2; exit 9; }
[[ "${3:-}" == "--dry-run" ]] && exit 0
if [[ -f "$FAKE_DIR/block" ]]; then
  stop() {
    trap '' TERM HUP
    echo "$1" >> "$FAKE_DIR/signals"
    kill "$(cat "$FAKE_DIR/session_pid")" 2>/dev/null || true
    rm -f "$FAKE_DATA/discovery.lock"
    [[ ! -f "$FAKE_DIR/slow_stop" ]] || { touch "$FAKE_DIR/stopping"; /bin/sleep 1; }
    exit "$2"
  }
  if [[ ! -f "$FAKE_DIR/no_handler" ]]; then
    trap 'stop TERM 143' TERM
    trap 'stop HUP 129' HUP
  fi
  python3 - "$FAKE_DATA/discovery/discovery.sqlite" <<'EOF'
import os, sqlite3, sys
os.makedirs(os.path.dirname(sys.argv[1]), exist_ok=True)
c = sqlite3.connect(sys.argv[1])
c.execute('CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, kind TEXT, start TEXT, "end" TEXT, outcome TEXT, counts TEXT)')
c.execute("INSERT INTO runs VALUES (?,?,?,?,?,?)", ("20261216T060000Z-discovery-run", "run",
          "2026-12-16T06:00:00+00:00", "", "ok", "{}"))
c.commit()
EOF
  echo "pid $$ discovery run 20261216T060000Z-discovery-run" > "$FAKE_DATA/discovery.lock"
@START_SESSION@
  touch "$FAKE_DIR/blocked"
  while :; do /bin/sleep 0.1; done
fi
if [[ "${3:-}" == "--collect-only" ]]; then
  cat "$FAKE_DIR/collect_line" 2>/dev/null || echo "collect only: 12 new, 40 seen again"
  exit "$(cat "$FAKE_DIR/collect_code" 2>/dev/null || echo 0)"
fi
code=$(cat "$FAKE_DIR/run_code" 2>/dev/null || echo 0)
if [[ -f "$FAKE_DIR/run_counts" ]]; then
python3 - "$FAKE_DATA/discovery/discovery.sqlite" <<'EOF'
import datetime, os, sqlite3, sys
os.makedirs(os.path.dirname(sys.argv[1]), exist_ok=True)
c = sqlite3.connect(sys.argv[1])
c.execute('CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, kind TEXT, start TEXT, "end" TEXT, outcome TEXT, counts TEXT)')
c.execute('INSERT OR IGNORE INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
          ("discovery-1", "run", datetime.datetime.now(datetime.timezone.utc).isoformat(), None, "", "{}"))
c.commit()
EOF
[[ ! -f "$FAKE_DIR/dies_after_start" ]] || exit "$code"
python3 - "$FAKE_DATA/discovery/discovery.sqlite" "$FAKE_DIR/run_counts" "$(cat "$FAKE_DIR/run_outcome" 2>/dev/null || echo ok)" <<'EOF'
import datetime, sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute('UPDATE runs SET "end" = ?, outcome = ?, counts = ? WHERE run_id = ?',
          (datetime.datetime.now(datetime.timezone.utc).isoformat(), sys.argv[3], open(sys.argv[2]).read(),
           "discovery-1"))
c.commit()
EOF
fi
exit "$code"
""".replace("@START_SESSION@", script_procs.START_SESSION)

COUNTS = {"note": {"name": "2026-11-22 Discovery", "file": "Literature/Discovery/2026-11-22 Discovery.md",
                   "read": 5, "preprint": 3, "could_not_triage": 1, "top_not": 4},
          "past_notes": {"moved": 2, "notes_changed": ["x"], "missing": []},
          "triage": {"code": 0, "stopped": ""}}
# The run's outcome in parts, the note named by the run's own record, then the note's own counts.
SUCCESS = ("Scheduled discovery: feeds ok · triage done · note 2026-11-22 Discovery: read 5, preprints 3, could not triage 1, "
           "added to library 2")


OLD_LABEL = OLD_AGENT_LABELS.get("com.zotwise.discovery")
# The bootout of the agent from before the rename, when this copy still knows one.
OLD_BOOTOUT = [f"bootout gui/{os.getuid()}/{OLD_LABEL}"] if OLD_LABEL else []
needs_old = pytest.mark.skipif(not OLD_LABEL, reason="no name from before the rename")


@pytest.fixture()
def fake(tmp_path):
    bin_dir, fake_dir, data, home = (tmp_path / x for x in ("bin", "fake", "data", "home"))
    for d in (bin_dir, fake_dir, data, home):
        d.mkdir(parents=True)
    for name, body in {**FAKES, "zotwise": FAKE_ZOTWISE}.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    (fake_dir / "zotero_up").touch()
    (fake_dir / "session.py").write_text(script_procs.SESSION_PY)
    config = tmp_path / "config.toml"
    config.write_text(f'vault_root = "{tmp_path / "vault"}"\ndata_dir = "{data}"\n'
                      'zotero_api = "http://zotero.test/api/users/0"\n')
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_DIR": str(fake_dir), "FAKE_DATA": str(data),
           "AUTO_RUN_CONFIG": str(config), "DISCOVERY_RUN_CAFFEINATED": "1", "HOME": str(home)}
    yield {"dir": fake_dir, "data": data, "home": home, "env": env, "config": config}
    # A session stand-in a handler-less fake left running ends with the test, whatever happened.
    script_procs.end_session(fake_dir)


def _run(fake, *args: str) -> Dict[str, Any]:
    proc = script_procs.start(["bash", str(SCRIPT), *args], env=fake["env"], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True)
    out, _ = script_procs.finish(proc)

    def read(name: str) -> List[str]:
        path = fake["dir"] / name
        return path.read_text().splitlines() if path.exists() else []
    return {"code": proc.returncode, "out": out, "calls": read("calls"), "sleeps": read("sleeps"),
            "open": read("open"), "osascript": read("osascript"), "launchctl": read("launchctl"),
            "model": read("claude_model")}


def _counts(fake, counts=COUNTS, code=0, outcome="ok") -> None:
    (fake["dir"] / "run_counts").write_text(json.dumps(counts))
    (fake["dir"] / "run_code").write_text(str(code))
    (fake["dir"] / "run_outcome").write_text(outcome)


def test_a_finished_run_notifies_the_note_and_its_counts(fake):
    _counts(fake)
    r = _run(fake)
    assert r["code"] == 0, r["out"]
    assert r["calls"] == ["discovery run"] and r["model"] == []
    assert len(r["osascript"]) == 1 and SUCCESS in r["osascript"][0] and "Literature vault" in r["osascript"][0]
    assert "\u2014" not in r["out"] + r["osascript"][0]


def test_a_run_that_dies_after_its_start_row_is_named_stopped_before_the_feeds_finished(fake):
    # The run's row is written as it starts, so a run that dies early (a crash, a restart) leaves it with no outcome:
    # the notification reads it as what it is, not as "no run row".
    _counts(fake, code=1)
    (fake["dir"] / "dies_after_start").touch()
    r = _run(fake)
    assert r["code"] == 1, r["out"]
    assert len(r["osascript"]) == 1, r["out"]
    assert ("Scheduled discovery failed: zotwise discovery run exited 1; see its run log (stopped before the feeds "
            "finished · triage not started · no note)") in r["osascript"][0], r["osascript"]
    assert "end: failed" in r["out"]


def test_a_run_stopped_on_usage_says_why_and_still_names_the_note(fake):
    _counts(fake, {**COUNTS, "triage": {"code": 3, "stopped": "usage or rate limit at batch 4: resets 9pm"}}, code=3)
    r = _run(fake)
    assert r["code"] == 1
    assert ("Scheduled discovery stopped at a usage cap: usage or rate limit at batch 4: resets 9pm (feeds ok · triage "
            "stopped (usage or rate limit at batch 4: resets 9pm) · note 2026-11-22 Discovery: read 5") \
        in r["osascript"][0]
    assert "failed" not in r["osascript"][0] and "end: stopped" in r["out"]


def test_a_failed_feed_with_a_usage_stop_is_still_a_failure():
    counts = {**COUNTS, "triage": {"code": 3, "stopped": "usage cap: 5-hour"}}
    got = dr.notification({"outcome": "failed: crossref", "counts": counts}, 3)
    assert got["outcome"] == "failed"
    assert got["notification"].startswith("Scheduled discovery failed: triage stopped: usage cap: 5-hour; feeds failed")


def test_a_run_that_stopped_before_recording_says_why_from_its_exit_code(fake):
    # A lock still held after the wait (up to 2 hours per lock) is exit 5, as in every command.
    (fake["dir"] / "run_code").write_text("5")
    r = _run(fake)
    assert r["code"] == 1 and ("Scheduled discovery failed: the library or discovery lock was still held after waiting up "
                               "to 2 hours per lock") in r["osascript"][0]


def test_locks_not_taken_back_after_the_usage_wait_is_a_stop_with_the_next_step():
    # Triage waited for the 5-hour window, then could not take its locks back: exit 5 with its triage recorded, no
    # note. The run waits to be finished, as at a usage cap, so it is stopped, not failed.
    from zotwise.discovery.sunday_usage import LOCKS_NOT_BACK
    held = "the discovery lock is held by pid 4242 (discovery backlog triage)"
    counts = {"feeds": {"crossref": 4}, "triage": {"code": 5, "stopped": f"{LOCKS_NOT_BACK} ({held})"}}
    got = dr.notification({"outcome": "ok", "counts": counts}, 5)
    assert got["outcome"] == "stopped", got
    text = got["notification"]
    assert text.startswith(f"Scheduled discovery stopped: could not take the locks back after the usage wait ({held})"), text
    assert text.endswith("; run `zotwise discovery triage` later, then `zotwise discovery note`"), text
    assert "failed" not in text


def test_a_scheduled_run_that_could_not_take_its_locks_back_ends_stopped_through_the_script(fake):
    # The same stop end to end: exit 5 with the triage stop in the run's own row reads as stopped, not failed.
    from zotwise.discovery.sunday_usage import LOCKS_NOT_BACK
    held = "the discovery lock is held by pid 4242 (discovery backlog triage)"
    counts = {"feeds": {"crossref": 4}, "triage": {"code": 5, "stopped": f"{LOCKS_NOT_BACK} ({held})"}}
    _counts(fake, counts, code=5)
    r = _run(fake, "--scheduled")
    assert r["code"] == 1, r["out"]
    assert len(r["osascript"]) == 1 and "Scheduled discovery stopped: could not take the locks back" in r["osascript"][0]
    assert "failed" not in r["osascript"][0] and "end: stopped" in r["out"]


def test_the_script_does_not_wait_for_the_lock_itself(fake):
    (fake["data"] / "library.lock").write_text(f"pid {os.getpid()} ingest\n")
    _counts(fake)
    r = _run(fake)
    assert r["code"] == 0 and r["sleeps"] == [] and r["calls"] == ["discovery run"]


def test_zotero_down_then_up_after_opening_it(fake):
    (fake["dir"] / "zotero_up").unlink()
    (fake["dir"] / "zotero_starts").touch()
    _counts(fake)
    r = _run(fake)
    assert r["code"] == 0 and r["open"] == ["-a Zotero"] and r["calls"] == ["discovery run"]


def test_zotero_never_up_stops_with_a_notification(fake):
    (fake["dir"] / "zotero_up").unlink()
    r = _run(fake)
    assert r["code"] == 1 and r["calls"] == [] and r["open"] == ["-a Zotero"]
    assert sum(int(s) for s in r["sleeps"]) == 120
    assert "Scheduled discovery stopped: Zotero not running" in r["osascript"][0]


def test_claude_logged_out_stops_before_anything(fake):
    (fake["dir"] / "logged_out").touch()
    r = _run(fake)
    assert r["code"] == 1 and r["calls"] == [] and "Claude is not signed in" in r["osascript"][0]


def test_dry_run_checks_the_preconditions_and_runs_the_dry_run_without_a_notification(fake):
    (fake["dir"] / "zotero_up").unlink()
    (fake["dir"] / "zotero_starts").touch()
    r = _run(fake, "--dry-run")
    assert r["code"] == 0, r["out"]
    # The check probes Zotero and opens nothing: a closed Zotero is named, and the check goes on.
    assert r["calls"] == ["discovery run --dry-run"] and r["open"] == []
    assert "Zotero's local API does not answer; the real run would open Zotero" in r["out"]
    assert r["osascript"] == [] and r["launchctl"] == [] and "preconditions: ok" in r["out"]
    # The triage caps and the reading now.
    assert "triage caps: 5-hour max 90% (built-in), weekly max 60% (built-in), max wait 6 h (built-in)" in r["out"]
    assert "on the subscription route triage would run" in r["out"]


def test_collect_only_runs_the_collect_without_a_notification(fake):
    r = _run(fake, "--collect-only")
    assert r["code"] == 0, r["out"]
    assert r["calls"] == ["discovery run --collect-only"] and r["osascript"] == []
    assert "end: zotwise discovery run --collect-only exited 0" in r["out"]


def test_dry_run_reports_a_failed_login_check_and_goes_on_with_the_dry_run(fake):
    (fake["dir"] / "logged_out").touch()
    r = _run(fake, "--dry-run")
    # The check is reported, not exited on: the dry run still shows the caps, locks and what would run.
    assert r["code"] == 0 and r["calls"] == ["discovery run --dry-run"] and r["osascript"] == []
    assert "Claude is not signed in" in r["out"] and "the real run would stop here" in r["out"]
    assert "triage caps:" in r["out"] and "locks:" in r["out"]
    # The dry run does not then call the preconditions met.
    assert "preconditions: ok" not in r["out"]
    assert "preconditions: the real run would stop (Claude is not signed in" in r["out"]
    assert "); the dry run goes on" in r["out"]


def _claude_says(fake, text: str, code: int = 0) -> None:
    """Replace the fake claude by one whose `auth status` prints `text` and exits `code`."""
    path = Path(fake["env"]["PATH"].split(":")[0]) / "claude"
    path.write_text(f"#!/usr/bin/env bash\nprintf '%s\\n' '{text}'\nexit {code}\n")
    path.chmod(0o755)


def test_a_login_check_without_logged_in_true_refuses_and_never_repeats_what_claude_said(fake):
    _claude_says(fake, "Not authenticated as someone@example.org")
    r = _run(fake)
    assert r["code"] == 1 and r["calls"] == []
    assert "Claude is not signed in" in r["osascript"][0]
    assert "someone@example.org" not in r["osascript"][0] + r["out"]


def test_a_login_check_with_logged_in_true_passes_in_any_spacing(fake):
    _claude_says(fake, '{"loggedIn":true}')
    r = _run(fake)
    # Past the preconditions: the run itself started.
    assert r["calls"] == ["discovery run"] and "preconditions: ok" in r["out"]


def test_install_writes_the_sunday_plist_and_uninstall_removes_it(fake):
    plist = fake["home"] / "Library" / "LaunchAgents" / "com.zotwise.discovery.plist"
    for _ in range(2):
        r = _run(fake, "--install")
        assert r["code"] == 0, r["out"]
    got = plistlib.loads(plist.read_bytes())
    assert got["Label"] == "com.zotwise.discovery"
    assert got["StartCalendarInterval"] == {"Weekday": 0, "Hour": 6, "Minute": 0}
    assert got["ProgramArguments"] == ["/bin/bash", str(SCRIPT), "--scheduled"]
    assert got["WorkingDirectory"] == str(REPO_ROOT)
    log = str(fake["data"] / "logs" / "runs" / "discovery_launchd.log")
    assert got["StandardOutPath"] == log and got["StandardErrorPath"] == log and got["RunAtLoad"] is False
    assert str(Path(fake["env"]["PATH"].split(":")[0])) in got["EnvironmentVariables"]["PATH"].split(":")
    assert got["ExitTimeOut"] == 60                     # a minute for the run to end after launchd's SIGTERM
    uid = os.getuid()
    # launchd is asked first whether the job is running; it is not, so the install goes on.
    assert r["launchctl"] == [f"print gui/{uid}/com.zotwise.discovery", *OLD_BOOTOUT,
                              f"bootout gui/{uid}/com.zotwise.discovery", f"bootstrap gui/{uid} {plist}"] * 2
    assert r["calls"] == [] and r["osascript"] == []
    assert "every Sunday at 06:00 (follows the weekly run)" in r["out"]
    r = _run(fake, "--uninstall")
    assert r["code"] == 0 and not plist.exists()
    assert _run(fake, "--uninstall")["code"] == 0


@needs_old
def test_install_removes_the_agent_from_before_the_rename(fake):
    agents = fake["home"] / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    old = agents / f"{OLD_LABEL}.plist"
    old.write_text("old")
    r = _run(fake, "--install")
    assert r["code"] == 0, r["out"]
    assert not old.exists() and (agents / "com.zotwise.discovery.plist").exists()
    assert f"removed the old agent {old}" in r["out"]
    old.write_text("old")
    assert _run(fake, "--uninstall")["code"] == 0 and not old.exists()


def test_install_takes_the_configured_day_and_time(fake):
    # A weekly run moved to Friday moves a following discovery run to Wednesday; a set time is used as given.
    config = Path(fake["env"]["AUTO_RUN_CONFIG"])
    config.write_text(config.read_text() + '\n[weekly_run]\nweekday = "Friday"\n\n[discovery_run]\ntime = "07:15"\n')
    r = _run(fake, "--install")
    assert r["code"] == 0, r["out"]
    plist = fake["home"] / "Library" / "LaunchAgents" / "com.zotwise.discovery.plist"
    assert plistlib.loads(plist.read_bytes())["StartCalendarInterval"] == {"Weekday": 3, "Hour": 7, "Minute": 15}
    assert "every Wednesday at 07:15 (set in config.toml)" in r["out"]


def test_dry_run_names_the_schedule_and_its_source(fake):
    r = _run(fake, "--dry-run")
    assert "schedule: every Sunday at 06:00 (follows the weekly run; not installed)" in r["out"]


def _state(fake) -> Dict[str, str]:
    path = fake["data"] / "discovery" / "collect_nightly.txt"
    return dict(line.split("=", 1) for line in path.read_text().splitlines())


def test_nightly_is_one_quiet_line_and_records_the_result(fake):
    r = _run(fake, "--nightly")
    assert r["code"] == 0, r["out"]
    assert r["calls"] == ["discovery run --collect-only -q"] and r["osascript"] == [] and r["model"] == []
    lines = r["out"].strip().splitlines()
    assert len(lines) == 1 and lines[0].endswith("collect: ok: collect only: 12 new, 40 seen again")
    state = _state(fake)
    assert state["code"] == "0" and state["failures"] == "0" and state["result"] == "collect only: 12 new, 40 seen again"


def test_nightly_notifies_only_on_the_second_failure_in_a_row(fake):
    (fake["dir"] / "collect_code").write_text("1")
    first = _run(fake, "--nightly")
    assert first["code"] == 1 and first["osascript"] == [] and _state(fake)["failures"] == "1"
    second = _run(fake, "--nightly")
    assert len(second["osascript"]) == 1 and "Nightly discovery collect failed twice in a row" in second["osascript"][0]
    third = _run(fake, "--nightly")
    assert len(third["osascript"]) == 1 and _state(fake)["failures"] == "3"
    (fake["dir"] / "collect_code").write_text("0")
    assert _run(fake, "--nightly")["code"] == 0 and _state(fake)["failures"] == "0"


PARTIAL_LINE = ("Stored 13774 candidates from this run; nothing triaged, no note written (collect only). "
                "Feeds: partial (europepmc failed)")


def test_a_partial_night_exits_0_resets_the_count_and_names_the_failed_feed(fake):
    (fake["dir"] / "collect_code").write_text("1")
    _run(fake, "--nightly")
    assert _state(fake)["failures"] == "1"
    (fake["dir"] / "collect_code").write_text("0")
    (fake["dir"] / "collect_line").write_text(PARTIAL_LINE + "\n")
    r = _run(fake, "--nightly")
    assert r["code"] == 0 and r["osascript"] == [], r["out"]
    assert r["out"].strip().endswith(f"collect: partial (europepmc failed): {PARTIAL_LINE}")
    state = _state(fake)
    assert state["failures"] == "0" and state["partial"] == "europepmc" and state["result"] == PARTIAL_LINE


def _failing_row(fake, kind="dry_run", start="2099-01-01T02:30:00+00:00"):
    from zotwise.discovery.store import open_store, store_path
    conn = open_store(store_path(fake["data"]))
    counts = {"collect": True, "failing_twice": [{"feed": "europepmc", "through": "2026-12-10"}]}
    conn.execute("INSERT INTO runs (run_id, kind, start, outcome, counts) VALUES (?,?,?,?,?)",
                 ("night", kind, start, "partial: europepmc", json.dumps(counts)))
    conn.commit()
    conn.close()


def test_a_feed_failing_twice_is_one_notification_naming_it_and_its_day(fake):
    (fake["dir"] / "collect_line").write_text(PARTIAL_LINE + "\n")
    _failing_row(fake)
    r = _run(fake, "--nightly")
    assert r["code"] == 0
    assert len(r["osascript"]) == 1
    assert "Discovery feed: europepmc failed 2 runs in a row; collected through 2026-12-10" in r["osascript"][0]


def test_feed_alert_reads_only_the_newest_run_since_the_start(tmp_path):
    from zotwise.discovery.store import open_store, store_path
    conn = open_store(store_path(tmp_path))
    failing = json.dumps({"collect": True, "failing_twice": [{"feed": "europepmc", "through": "2026-12-10"}]})
    conn.execute("INSERT INTO runs (run_id, kind, start, outcome, counts) VALUES ('a', 'dry_run', "
                 "'2026-12-17T02:30:00+00:00', 'partial: europepmc', ?)", (failing,))
    conn.commit()
    assert dr.feed_alert(tmp_path, "2026-12-17T02:00:00+00:00") == \
        "europepmc failed 2 runs in a row; collected through 2026-12-10"
    assert dr.feed_alert(tmp_path, "2026-12-18T02:00:00+00:00") == ""      # nothing started since
    conn.execute("INSERT INTO runs (run_id, kind, start, outcome, counts) VALUES ('b', 'dry_run', "
                 "'2026-12-18T02:30:00+00:00', 'partial: europepmc', '{\"collect\": true}')")
    conn.commit()
    conn.close()
    assert dr.feed_alert(tmp_path, "2026-12-17T02:00:00+00:00") == ""      # the newest run, at 3, names none


def test_a_partial_real_run_is_ok_and_its_notification_says_partial():
    run = {"run_id": "r", "outcome": "partial: europepmc", "counts": COUNTS}
    got = dr.notification(run, 0)
    assert got["outcome"] == "ok"
    assert got["notification"].startswith("Scheduled discovery: feeds partial (europepmc failed) · triage done")


def test_nightly_does_nothing_when_switched_off(fake):
    config = Path(fake["env"]["AUTO_RUN_CONFIG"])
    config.write_text(config.read_text() + "discovery_collect_nightly = false\n")
    r = _run(fake, "--nightly")
    assert r["code"] == 0 and r["calls"] == [] and "collect: off" in r["out"]
    refused = _run(fake, "--install-nightly")
    assert refused["code"] == 1 and refused["launchctl"] == []


def test_install_nightly_writes_the_daily_plist_and_uninstall_removes_it(fake):
    config = Path(fake["env"]["AUTO_RUN_CONFIG"])
    config.write_text(config.read_text().replace('vault_root', 'discovery_collect_time = "03:15"\nvault_root', 1))
    plist = fake["home"] / "Library" / "LaunchAgents" / "com.zotwise.collect.plist"
    r = _run(fake, "--install-nightly")
    assert r["code"] == 0, r["out"]
    got = plistlib.loads(plist.read_bytes())
    assert got["Label"] == "com.zotwise.collect"
    assert got["StartCalendarInterval"] == {"Hour": 3, "Minute": 15}
    assert got["ProgramArguments"] == ["/bin/bash", str(SCRIPT), "--nightly"]
    assert got["StandardOutPath"] == str(fake["data"] / "logs" / "runs" / "collect_launchd.log")
    assert got["ExitTimeOut"] == 60
    uid = os.getuid()
    assert r["launchctl"] == [f"print gui/{uid}/com.zotwise.collect", f"bootout gui/{uid}/com.zotwise.collect",
                              f"bootstrap gui/{uid} {plist}"]
    assert "every night at 03:15" in r["out"]
    assert _run(fake, "--uninstall-nightly")["code"] == 0 and not plist.exists()


@pytest.mark.parametrize("args", [["--bogus"], ["--dry-run", "--install"]])
def test_bad_arguments(fake, args):
    r = _run(fake, *args)
    assert r["code"] == 2 and r["calls"] == []


# discovery_report.py, as units

def test_notification_texts():
    assert dr.notification({"outcome": "ok", "counts": COUNTS}, 0) == {"outcome": "ok", "notification": SUCCESS}
    feeds = dr.notification({"outcome": "failed: journal", "counts": COUNTS}, 1)
    assert feeds["outcome"] == "failed" and feeds["notification"].startswith("Scheduled discovery failed: feeds failed: journal")
    assert dr.notification(None, 2)["notification"] == ("Scheduled discovery failed: claude is not logged in, Zotero did not "
                                                        "answer, or the API key failed")
    assert "exited 9; see its run log" in dr.notification(None, 9)["notification"]


def test_exit_zero_with_no_run_row_is_its_own_outcome_not_a_failure():
    got = dr.notification(None, 0)
    assert got["outcome"] == "no_run_row"
    assert "no run row found" in got["notification"] and "failed" not in got["notification"]
    assert "exited 0" not in got["notification"]
    # A nonzero exit with no row is still a failure.
    assert dr.notification(None, 9)["outcome"] == "failed"


def test_the_notification_counts_the_notes_real_sections_and_names_the_runs_own_note():
    counts = {**COUNTS, "note": {"file": "Literature/Discovery/2026-11-29 Discovery.md", "read": 7, "preprint": 2,
                                 "scholar_alert": 4, "could_not_triage": 0}}
    text = dr.notification({"outcome": "ok", "counts": counts}, 0)["notification"]
    # Named from the run's record (no name stored: the file's), never the newest file in the folder.
    assert text == ("Scheduled discovery: feeds ok · triage done · note 2026-11-29 Discovery: read 7, preprints 2, Scholar "
                    "Alerts 4, could not triage 0, added to library 2")
    assert "close" not in text and "adjacent" not in text


def test_a_run_with_no_note_says_so_with_how_far_triage_got():
    counts = {"triage": {"code": 3, "stopped": "usage cap: 5-hour", "triaged": 72, "due_after": 238}}
    got = dr.notification({"outcome": "ok", "counts": counts}, 3)
    # A stop at a usage cap is expected by hand: stopped, not failed, with what finishes it.
    assert got["outcome"] == "stopped"
    assert got["notification"] == ("Scheduled discovery stopped at a usage cap: usage cap: 5-hour (feeds ok · triage "
                                   "stopped at 72 of 310 (usage cap: 5-hour) · no note); run `zotwise discovery "
                                   "triage` later, then `zotwise discovery note`")


def test_a_skipped_triage_is_ok_and_its_reason_is_in_the_parts():
    counts = {**COUNTS, "triage": {"code": 0, "stopped": "", "triaged": 0, "due_after": 40,
                                   "skipped": "Triage skipped: weekly usage 80% (cap 60%); the candidates wait"}}
    got = dr.notification({"outcome": "ok", "counts": counts}, 0)
    assert got["outcome"] == "ok"
    assert got["notification"].startswith("Scheduled discovery: feeds ok · triage skipped (weekly usage 80% (cap 60%)) · note "
                                          "2026-11-22 Discovery: read 5")


def test_latest_run_takes_only_a_run_started_since(tmp_path):
    from zotwise.discovery.store import open_store, store_path
    conn = open_store(store_path(tmp_path))
    conn.execute("INSERT INTO runs (run_id, kind, start, outcome, counts) VALUES ('old', 'run', "
                 "'2026-11-15T06:00:00+00:00', 'ok', '{}')")
    conn.execute("INSERT INTO runs (run_id, kind, start, outcome, counts) VALUES ('dry', 'dry_run', "
                 "'2026-11-22T06:01:00+00:00', 'ok', '{}')")
    conn.commit()
    assert dr.latest_run(tmp_path, "2026-11-22T06:00:00+00:00") is None
    conn.execute("INSERT INTO runs (run_id, kind, start, outcome, counts) VALUES ('new', 'run', "
                 "'2026-11-22T06:00:05+00:00', 'ok', '{\"note\": {}}')")
    conn.commit()
    conn.close()
    assert dr.latest_run(tmp_path, "2026-11-22T06:00:00+00:00")["run_id"] == "new"


def test_quiet_passes_down_and_prints_only_the_end(fake):
    _counts(fake)
    r = _run(fake, "-q")
    assert r["code"] == 0, r["out"]
    assert r["calls"] == ["discovery run --quiet"]
    own = [x for x in r["out"].splitlines() if x[:2] == "20"]
    assert len(own) == 1 and " end: " in own[0]


def test_quiet_and_verbose_are_refused(fake):
    r = _run(fake, "-q", "-v")
    assert r["code"] == 2 and "cannot be used together" in r["out"] and r["calls"] == []


# Only the run launchd starts waits at a cap; typed in a terminal or started from the app, it stops at once.

def test_the_scheduled_start_passes_scheduled_and_a_typed_one_does_not(fake):
    # The typed start is the plain one the tests above run: "discovery run", no flag.
    _counts(fake)
    r = _run(fake, "--scheduled")
    assert r["code"] == 0, r["out"]
    assert r["calls"] == ["discovery run --scheduled"]


def test_an_agent_installed_before_the_flag_still_runs_as_the_scheduled_run(fake):
    # launchd names the agent's label in XPC_SERVICE_NAME; a plist written before --scheduled existed has no flag.
    _counts(fake)
    fake["env"]["XPC_SERVICE_NAME"] = "com.zotwise.discovery"
    assert _run(fake)["calls"] == ["discovery run --scheduled"]


def test_a_hand_run_stopped_at_a_cap_names_the_cap(fake):
    stop = "usage threshold: 5-hour cap reached (5-hour 91% >= 90%)"
    _counts(fake, {**COUNTS, "triage": {"code": 3, "stopped": stop}}, code=3)
    r = _run(fake)
    assert r["code"] == 1 and r["calls"] == ["discovery run"]
    assert "5-hour cap reached" in r["osascript"][0]
    assert r["osascript"][0].count("Scheduled discovery stopped at a usage cap: ") == 1
    assert "failed" not in r["osascript"][0]
    assert "end: stopped" in r["out"] and "end: failed" not in r["out"]


def test_a_notify_helper_that_prints_nothing_still_notifies(fake):
    # N_ is preset, so an empty helper output cannot end the run under set -u with no notification.
    import shutil
    real = shutil.which("uv")
    bin_dir = Path(fake["env"]["PATH"].split(":")[0])
    (bin_dir / "uv").write_text(f"""#!/usr/bin/env bash
if [[ " $* " == *"discovery_report.py notify"* ]]; then exit 0; fi
exec "{real}" "$@"
""")
    (bin_dir / "uv").chmod(0o755)
    r = _run(fake)
    assert "unbound variable" not in r["out"], r["out"]
    assert r["code"] == 1 and len(r["osascript"]) == 1
    assert "the report could not be read" in r["osascript"][0]


def test_the_zotero_wait_named_is_the_one_set(fake):
    # The wait is a setting, so every line naming it says the set number, not a fixed 2 minutes.
    (fake["dir"] / "zotero_up").unlink()
    fake["env"]["ZOTERO_WAIT"] = "30"
    r = _run(fake)
    assert r["code"] == 1 and sum(int(s) for s in r["sleeps"]) == 30
    assert "waiting up to 30 seconds" in r["out"] and "2 minutes" not in r["out"] + r["osascript"][0]
    assert "did not answer 30 seconds after opening it" in r["osascript"][0]
    r = _run(fake, "--dry-run")
    assert "the real run would open Zotero and wait up to 30 seconds" in r["out"] and "2 minutes" not in r["out"]


@pytest.mark.parametrize("args", [["--dry-run", "-h"], ["--install", "--help"]])
def test_help_after_a_mode_prints_the_help(fake, args):
    r = _run(fake, *args)
    assert r["code"] == 0 and r["out"].startswith("Usage:") and r["calls"] == [] and r["launchctl"] == []


def test_the_reports_reasons_are_keyed_by_the_shared_exit_codes():
    # The report's reasons are typed by number; a renumbering of the shared codes must show here, not leave the
    # map and its own tests agreeing with each other.
    from zotwise.exit_codes import EXIT_LIMIT, EXIT_LOCK, EXIT_UNREACHABLE
    assert set(dr.WHY_BY_CODE) == {EXIT_UNREACHABLE, EXIT_LIMIT, EXIT_LOCK}
    assert "usage" in dr.WHY_BY_CODE[EXIT_LIMIT] and "lock" in dr.WHY_BY_CODE[EXIT_LOCK]


@pytest.mark.parametrize("mode,label,called", [
    ("--install", "com.zotwise.discovery", "the discovery run"),
    ("--uninstall", "com.zotwise.discovery", "the discovery run"),
    ("--install-nightly", "com.zotwise.collect", "the nightly collect"),
    ("--uninstall-nightly", "com.zotwise.collect", "the nightly collect")])
def test_installs_refuse_while_that_agents_run_is_running(fake, mode, label, called):
    # A pid known dead, so only launchd's naming it keeps the wait going (a live process of the host's could hold
    # any fixed one).
    pid = _dead_pid()
    (fake["dir"] / "agent_pid").write_text(str(pid))
    proc = script_procs.start(["bash", str(SCRIPT), mode], env=fake["env"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True)
    out, err = script_procs.finish(proc)
    assert proc.returncode == 5, out + err
    assert f"{called} is running (pid {pid})" in err and "--force" in err and out == ""
    assert (fake["dir"] / "launchctl").read_text().splitlines() == [f"print gui/{os.getuid()}/{label}"]
    assert not list((fake["home"] / "Library" / "LaunchAgents").glob("*.plist*"))
    # --force goes on (unloading the agent stops the run), says so, and waits for the run to end.
    (fake["dir"] / "agent_pid_prints").write_text("2")
    r = _run(fake, mode, "--force")
    assert f"waiting for pid {pid} to end" in r["out"] and f"pid {pid} ended" in r["out"]
    assert r["code"] == 0, r["out"]
    assert f"{called} is running (pid {pid}); --force: unloading the agent stops it" in r["out"]
    assert f"bootout gui/{os.getuid()}/{label}" in r["launchctl"]


def test_force_goes_only_with_an_install(fake):
    r = _run(fake, "--collect-only", "--force")
    assert r["code"] == 2 and r["calls"] == [] and "--force goes with" in r["out"]


@pytest.mark.parametrize("mode,name", [("--uninstall", "com.zotwise.discovery"),
                                       ("--uninstall-nightly", "com.zotwise.collect")])
def test_uninstall_with_force_removes_the_plist_before_it_stops_the_run(fake, mode, name):
    # The agent is gone whatever happens to the stop: a run that outlives the wait leaves no plist for launchd to
    # load again at the next login.
    plist = fake["home"] / "Library" / "LaunchAgents" / f"{name}.plist"
    plist.parent.mkdir(parents=True)
    plist.write_text("<plist/>")
    (fake["dir"] / "agent_pid").write_text(str(_dead_pid()))       # launchd keeps naming it: it never ends
    fake["env"]["AGENT_STOP_WAIT"] = "3"
    r = _run(fake, mode, "--force")
    assert r["code"] == 1, r["out"]
    assert not plist.exists()
    out = r["out"]
    assert out.index(f"removed {plist}") < out.index("waiting for pid"), out
    assert "still running after 3 s; the agent is removed, so it does not start again" in out, out


@pytest.mark.parametrize("mode,name", [("--install", "com.zotwise.discovery"),
                                       ("--install-nightly", "com.zotwise.collect")])
def test_install_unloads_the_agent_before_it_writes_the_new_plist(fake, mode, name):
    plist = fake["home"] / "Library" / "LaunchAgents" / f"{name}.plist"
    plist.parent.mkdir(parents=True)
    plist.write_text("<plist/> the old one\n")
    r = _run(fake, mode)
    assert r["code"] == 0, r["out"]
    label = f"gui/{os.getuid()}/{name}"
    bootouts = [c for c in r["launchctl"] if c.startswith("bootout ")]
    at = (fake["dir"] / "plist_at_bootout").read_text().splitlines()
    assert at[bootouts.index(f"bootout {label}")] == "<plist/> the old one", (bootouts, at)
    assert plistlib.loads(plist.read_bytes())["Label"] == name
    assert r["launchctl"][-1] == f"bootstrap gui/{os.getuid()} {plist}"


@pytest.mark.parametrize("mode,name", [("--install", "com.zotwise.discovery"),
                                       ("--install-nightly", "com.zotwise.collect")])
def test_install_with_force_that_gives_up_leaves_the_old_plist(fake, mode, name):
    plist = fake["home"] / "Library" / "LaunchAgents" / f"{name}.plist"
    plist.parent.mkdir(parents=True)
    plist.write_text("<plist/> the old one\n")
    (fake["dir"] / "agent_pid").write_text(str(_dead_pid()))       # launchd keeps naming it: it never ends
    fake["env"]["AGENT_STOP_WAIT"] = "3"
    r = _run(fake, mode, "--force")
    assert r["code"] == 1, r["out"]
    assert "still running after 3 s; the new plist is not written: the agent stays unloaded" in r["out"], r["out"]
    assert not any(c.startswith("bootstrap") for c in r["launchctl"])
    assert plist.read_text() == "<plist/> the old one\n"
    assert list(plist.parent.iterdir()) == [plist]                 # no half-written copy left beside it


@pytest.mark.parametrize("mode", ["--install", "--install-nightly"])
def test_a_failed_bootstrap_exits_1_not_launchds_own_code(fake, mode):
    # launchd's own code for a failed load can be 5, which the app and a terminal read as a refusal while the run
    # is going: the script says what failed and exits 1.
    (fake["dir"] / "bootstrap_fails").touch()
    r = _run(fake, mode)
    assert r["code"] == 1, r["out"]
    assert "launchctl could not load the agent (exit 5)" in r["out"], r["out"]
    assert "installed " not in r["out"]


# A run stopped from outside: launchd (an unload, a logout, a restart), the app's Stop (the whole group) or Ctrl-C.

def _sunday(fake) -> Dict[str, Any]:
    """The last discovery run as status reads it."""
    from zotwise.config import load_config
    from zotwise.control.status import _sunday_run
    got = _sunday_run(load_config(fake["config"]))
    assert got is not None
    return got


def _signalled(fake, signum: int, *args: str, group: bool = False, second: int = 0,
               before: Optional[Callable[[], None]] = None) -> Dict[str, Any]:
    """Starts the script, waits for the fake to say it is blocked, and sends the signal: to the script alone, as
    launchd does, or with `group` to its whole process group, as the app's Stop does (the script leads its group,
    from script_procs.start). `second`: once the fake is stopping (it says so with $FAKE_DIR/slow_stop), that
    signal the same way, as a restart may send while the run cleans up. `before` runs while the run is blocked."""
    import signal as _signal
    proc = script_procs.start(["bash", str(SCRIPT), *args], env=fake["env"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def send(sig: int) -> None:
        if group:
            os.killpg(proc.pid, _signal.Signals(sig))
        else:
            proc.send_signal(_signal.Signals(sig))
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
        if before is not None:
            before()
        send(signum)
        if second:
            wait_for("stopping")
            send(second)
        # The script's own end, then whatever it left in its group killed before the read: a command it did not
        # stop would hold the pipe and keep the read waiting.
        proc.wait(timeout=90)
    finally:
        script_procs.kill_group(proc)
    out = proc.communicate(timeout=10)[0]

    def read(name: str) -> List[str]:
        path = fake["dir"] / name
        return path.read_text().splitlines() if path.exists() else []
    lines = [x.split(" ", 2)[2] for x in out.splitlines() if x[:2] == "20"]
    return {"code": proc.returncode, "out": out, "lines": lines, "calls": read("calls"), "signals": read("signals"),
            "osascript": read("osascript")}


@pytest.mark.parametrize("signum,sig,code,passed", [(15, "SIGTERM", 143, "TERM"), (1, "SIGHUP", 129, "HUP"),
                                                    (2, "SIGINT", 130, "TERM")])
def test_a_signal_during_the_run_ends_it_with_its_end_line_and_zotwise_told(fake, signum, sig, code, passed):
    (fake["dir"] / "block").touch()
    seen: Dict[str, Any] = {}
    r = _signalled(fake, signum, before=lambda: seen.update(_sunday(fake)))
    assert r["code"] == code, r["out"]
    assert f"end: stopped ({sig})" in r["lines"], r["out"]
    # The signal reached zotwise (a Ctrl-C as SIGTERM, since a command started in the background ignores SIGINT),
    # which ended its session and let go of its lock.
    assert r["signals"] == [passed]
    assert script_procs.session_gone(fake["dir"])
    assert not (fake["data"] / "discovery.lock").exists()
    # No notification and no note: a stopped run is finished later by hand.
    assert r["osascript"] == []
    # Status read it as running while it held its lock, and reads it stopped now.
    assert seen["parts"]["triage"] == "not finished"
    assert _sunday(fake)["parts"]["triage"] == "stopped"
    assert "\u2014" not in r["out"]


def test_a_stop_of_the_whole_group_and_a_second_signal_end_the_run_once(fake):
    # The app's Stop reaches the script and zotwise together; a SIGHUP lands while zotwise is still stopping.
    (fake["dir"] / "block").touch()
    (fake["dir"] / "slow_stop").touch()
    r = _signalled(fake, 15, group=True, second=1)
    assert r["code"] == 143, r["out"]
    assert [x for x in r["lines"] if x.startswith("end: ")] == ["end: stopped (SIGTERM)"], r["out"]
    assert r["signals"] == ["TERM"] and script_procs.session_gone(fake["dir"])
    assert _sunday(fake)["parts"]["triage"] == "stopped"


def test_a_command_with_no_handler_dies_and_its_session_is_out_of_the_scripts_reach(fake):
    # Every zotwise command ends its sessions and lets go of its locks on SIGTERM. One that did not would die at
    # once: the script still ends with its end line, and status still reads the run as stopped (its lock file names
    # a dead process), but the session, in a session of its own, runs on. Only the command's own handler can end it.
    (fake["dir"] / "block").touch()
    (fake["dir"] / "no_handler").touch()
    r = _signalled(fake, 15, group=True)
    assert r["code"] == 143 and "end: stopped (SIGTERM)" in r["lines"], r["out"]
    assert r["signals"] == []
    assert (fake["data"] / "discovery.lock").exists()
    assert _sunday(fake)["parts"]["triage"] == "stopped"
    assert script_procs.session_alive(fake["dir"])


def test_a_signal_during_the_zotero_wait_ends_the_wait_at_once(fake):
    (fake["dir"] / "zotero_up").unlink()
    (fake["dir"] / "sleep_blocks").touch()
    started = time.time()
    r = _signalled(fake, 15)
    assert r["code"] == 143 and r["lines"][-1] == "end: stopped (SIGTERM)", r["out"]
    assert r["calls"] == [] and r["osascript"] == []
    assert time.time() - started < 60


def test_a_signal_during_a_collect_only_run_ends_it_the_same_way(fake):
    (fake["dir"] / "block").touch()
    r = _signalled(fake, 15, "--collect-only")
    assert r["code"] == 143 and r["lines"][-1] == "end: stopped (SIGTERM)", r["out"]
    assert r["calls"] == ["discovery run --collect-only"] and r["signals"] == ["TERM"]


def test_on_macos_caffeinate_watches_the_runs_own_pid(fake):
    # Not restarted under caffeinate: the script stays the process launchd starts and signals (its trap writes the
    # end line), and caffeinate watches that pid.
    bin_dir = Path(fake["env"]["PATH"].split(":")[0])
    for name, body in (("uname", "#!/usr/bin/env bash\necho Darwin\n"),
                       ("caffeinate", '#!/usr/bin/env bash\necho "$*" >> "$FAKE_DIR/caffeinate"\n')):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    fake["env"].pop("DISCOVERY_RUN_CAFFEINATED")
    _counts(fake)
    proc = script_procs.start(["bash", str(SCRIPT)], env=fake["env"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    out, _ = script_procs.finish(proc)
    assert proc.returncode == 0, out
    end = time.time() + 10
    while not (fake["dir"] / "caffeinate").exists() and time.time() < end:
        time.sleep(0.05)
    assert (fake["dir"] / "caffeinate").read_text().splitlines() == [f"-i -w {proc.pid}"]
    assert (fake["dir"] / "calls").read_text().splitlines() == ["discovery run"]


def test_a_signal_during_the_nightly_collect_ends_it_and_keeps_the_last_nights_result(fake):
    (fake["data"] / "discovery").mkdir(parents=True)
    state = fake["data"] / "discovery" / "collect_nightly.txt"
    state.write_text("last=2026-12-15T02:30:00+00:00\ncode=0\nfailures=0\nresult=collect only: 3 new\n")
    (fake["dir"] / "block").touch()
    r = _signalled(fake, 15, "--nightly")
    assert r["code"] == 143 and r["lines"] == ["collect: stopped (SIGTERM)"], r["out"]
    assert r["signals"] == ["TERM"] and r["osascript"] == []
    # A stop is no failure: the last night's result stands.
    assert state.read_text().startswith("last=2026-12-15T02:30:00+00:00\ncode=0\nfailures=0\n")
