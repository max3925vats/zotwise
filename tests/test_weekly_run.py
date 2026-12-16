"""scripts/weekly_run.sh end to end, with fakes only. On PATH: a fake `zotwise` (ingest,
consolidate, summaries, all), `claude` (only `auth status`), `curl` (Zotero's local API), `open`, `osascript`,
`launchctl` and `sleep`. scripts/auto_run.sh runs for real on the fake zotwise, as in test_auto_run.py. The
library gates come from WEEKLY_RUN_FACTS. HOME, the config, data and vault are all under tmp_path, so nothing
here touches data/, ~/Library or a real model, Zotero or launchd.
"""

import json
import os
import plistlib
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

import script_procs

from zotwise.config import REPO_ROOT
from zotwise.legacy_names import OLD_AGENT_LABELS

# The conftest guard refuses every subprocess; these tests run the script on purpose, with fakes only.
REAL_POPEN = subprocess.Popen
SCRIPT = REPO_ROOT / "scripts" / "weekly_run.sh"
WARNING_LINE = (Path(__file__).parent / "fixtures" / "transcripts" / "rate_limit_allowed_warning.jsonl").read_text().strip()

FAKE_ZOTWISE = r"""#!/usr/bin/env bash
# Fake zotwise. Plans, one line per call of that command, in $FAKE_DIR:
#   ingest_plan:    <exit> <5-hour> <weekly> <ok keys|-> <failed keys|-> <refused keys|->
#   summaries_plan: <exit> <5-hour> <weekly> <summaries written> <refused batches>
#   equations_plan: <exit> <5-hour> <weekly> <transcribed high> <ambiguous>
# A command past the end of its plan finds nothing to do. consolidate exits $FAKE_DIR/consolidate_code (0) and
# writes its parts from $FAKE_DIR/consolidate_parts;
# discovery add-ticked exits $FAKE_DIR/add_ticked_code (0) and skips $FAKE_DIR/add_no_identifier papers (none) for
# want of an identifier. check refuses (exit 1, the refusal line on stderr) while $FAKE_DIR/check_refuses exists.
# A command named in $FAKE_DIR/block (one per line, `<command> [<call number>]`, every call when none) touches
# $FAKE_DIR/blocked and runs until a SIGTERM or SIGHUP, which it records in $FAKE_DIR/signals and ends on with
# 128 + the signal, as zotwise's own handlers do.
set -euo pipefail
if [[ " $* " == *" --parse-only "* ]]; then exit 0; fi
echo "$*" >> "$FAKE_DIR/calls"
cmd="$1"
n=$(grep -c "^$cmd" "$FAKE_DIR/calls" || true)
if grep -qx "$cmd\( $n\)\{0,1\}" "$FAKE_DIR/block" 2>/dev/null; then
  trap 'echo "$cmd TERM" >> "$FAKE_DIR/signals"; exit 143' TERM
  trap 'echo "$cmd HUP" >> "$FAKE_DIR/signals"; exit 129' HUP
  # With $FAKE_DIR/signal_parent, it sends its parent a SIGTERM first, at once, as a restart would.
  [[ ! -f "$FAKE_DIR/signal_parent" ]] || kill -TERM "$PPID"
  touch "$FAKE_DIR/blocked"
  while :; do /bin/sleep 0.1; done
fi
started=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
run_id="$cmd$n"
mkdir -p "$FAKE_DATA/logs/runs" "$FAKE_DATA/logs/sessions"
echo "fake $cmd output" > "$FAKE_DATA/logs/runs/$run_id.log"
case "$cmd" in
  ingest)
    line=$(sed -n "${n}p" "$FAKE_DIR/ingest_plan" 2>/dev/null || true)
    read -r code five week ok failed refused <<< "${line:-0 0.1 0.1 - - -}"
    nok=0
    for outcome in ok failed refused; do
      keys="${!outcome}"
      [[ "$keys" == - ]] && continue
      for k in ${keys//,/ }; do
        printf '{"type": "paper", "run_id": "%s", "item_key": "%s", "outcome": "%s"}\n' "$run_id" "$k" "$outcome" >> "$FAKE_DATA/run_log.jsonl"
        if [[ $outcome == ok ]]; then
          nok=$((nok + 1))
          mkdir -p "$FAKE_VAULT/Literature/Extractions"
          printf -- '---\nzotero_key: %s\n---\n' "$k" > "$FAKE_VAULT/Literature/Extractions/Note $k.md"
        fi
      done
    done
    printf '{"type": "run", "run_id": "%s", "started": "%s", "outcomes": {"ok": %s}, "newly_held": []}\n' "$run_id" "$started" "$nok" >> "$FAKE_DATA/run_log.jsonl"
    python3 "$FAKE_DIR/event.py" "$FAKE_DATA/logs/sessions/$run_id.log" "$five" "$week"
    exit "$code" ;;
  summaries)
    line=$(sed -n "${n}p" "$FAKE_DIR/summaries_plan" 2>/dev/null || true)
    read -r code five week written refused <<< "${line:-0 0.1 0.1 0 0}"
    batches=$(( (written > 0 ? 1 : 0) + refused ))
    printf '{"type": "summaries", "run_id": "%s", "started": "%s", "batches": %s, "batches_ok": %s, "concepts_ok": %s, "summaries": %s, "explainers": 0, "refused": [%s]}\n' \
      "$run_id" "$started" "$batches" "$(( written > 0 ? 1 : 0 ))" "$written" "$written" \
      "$(for ((i = 1; i <= refused; i++)); do printf '%s"concept %s"' "$([[ $i -gt 1 ]] && echo ', ')" "$i"; done)" \
      >> "$FAKE_DATA/run_log.jsonl"
    python3 "$FAKE_DIR/event.py" "$FAKE_DATA/logs/sessions/$run_id.log" "$five" "$week"
    exit "$code" ;;
  equations)
    line=$(sed -n "${n}p" "$FAKE_DIR/equations_plan" 2>/dev/null || true)
    read -r code five week high amb <<< "${line:-0 0.1 0.1 0 0}"
    stored=$(( high + amb ))
    printf '{"type": "equations", "run_id": "%s", "started": "%s", "batches": %s, "batches_ok": %s, "equations_ok": %s, "stored_by_status": {"transcribed": %s, "ambiguous": %s}, "transcribed_by_confidence": {"high": %s}, "refused": []}\n' \
      "$run_id" "$started" "$(( stored > 0 ? 1 : 0 ))" "$(( stored > 0 ? 1 : 0 ))" "$stored" "$high" "$amb" "$high" >> "$FAKE_DATA/run_log.jsonl"
    python3 "$FAKE_DIR/event.py" "$FAKE_DATA/logs/sessions/$run_id.log" "$five" "$week"
    exit "$code" ;;
  consolidate)
    code=$(cat "$FAKE_DIR/consolidate_code" 2>/dev/null || echo 0)
    # The parts as production writes them: $FAKE_DIR/consolidate_parts holds <total> <applied> <outcome>
    # (default: one part, applied, ok).
    read -r ptotal papplied poutcome < "$FAKE_DIR/consolidate_parts" 2>/dev/null || true
    ptotal=${ptotal:-1} papplied=${papplied:-1} poutcome=${poutcome:-ok}
    plist=$(for ((i = 1; i <= papplied; i++)); do printf '%s"part-%02d.yaml"' "$([[ $i -gt 1 ]] && echo ', ')" "$i"; done)
    pwhy=""
    [[ $papplied -lt $ptotal ]] && pwhy="; part $(( papplied + 1 )) ${poutcome//_/ }"
    printf '{"type": "consolidate", "run_id": "%s", "started": "%s", "outcome": "%s", "reason": null, "applied": 2, "pending": [], "parts_total": %s, "parts_written": %s, "parts_applied": [%s], "parts": "parts %s of %s applied%s"}\n' \
      "$run_id" "$started" "$poutcome" "$ptotal" "$papplied" "$plist" "$papplied" "$ptotal" "$pwhy" >> "$FAKE_DATA/run_log.jsonl"
    exit "$code" ;;
  check)
    # One line on each stream, stderr first and a moment before: the terminal must show them in that order.
    if [[ -f "$FAKE_DIR/check_talks" ]]; then
      echo "check warning on stderr" >&2; /bin/sleep 0.5; echo "check line on stdout"
    fi
    if [[ -f "$FAKE_DIR/check_refuses" ]]; then
      echo "check --items refused: the thresholds or match rules changed since the stored results; run a full \`zotwise check\` first" >&2
      exit 1
    fi
    printf '{"type": "check", "run_id": "%s", "started": "%s", "checked": [], "new_suspects": ["AAAA1111"], "flagged_rows": 2, "flagged_keys": ["AAAA1111"]}\n' "$run_id" "$started" >> "$FAKE_DATA/run_log.jsonl"
    exit 0 ;;
  all) exit 0 ;;
  discovery)
    if [[ "${2:-}" == "add-ticked" ]]; then
      # The result line as the command words it (no "0 waiting" part when none wait), kept in its run log under
      # its production name, and printed only without --quiet, as the console withholds a plain line under it.
      noid=$(cat "$FAKE_DIR/add_no_identifier" 2>/dev/null || echo 0)
      said="Ticked papers: 1 added to Zotero, 0 already in Zotero"
      [[ $noid -eq 0 ]] || said="$said, $noid with no identifier, not added"
      printf '%s INFO zotwise.run: %s\n' "$(date '+%Y-%m-%d %H:%M:%S,000')" "$said" \
        > "$FAKE_DATA/logs/runs/$(date -u '+%Y%m%dT%H%M%SZ')-discovery-add-ticked.log"
      [[ " $* " == *" --quiet "* ]] || echo "$said"
      exit "$(cat "$FAKE_DIR/add_ticked_code" 2>/dev/null || echo 0)"
    fi ;;
esac
echo "fake zotwise: unexpected command $*" >&2
exit 9
"""

EVENT_PY = """import json, sys, time
path, five, week = sys.argv[1], float(sys.argv[2]), float(sys.argv[3])
e = json.loads(%r)
info = e["rate_limit_info"]
info["status"] = "allowed"
info["unifiedWindows"]["five_hour"] = {"utilization": five, "resetsAt": int(time.time()) + 3600}
info["unifiedWindows"]["seven_day"] = {"utilization": week, "resetsAt": int(time.time()) + 86400}
info["resetsAt"] = int(time.time()) + 3600
open(path, "w").write(json.dumps(e) + "\\n")
""" % WARNING_LINE

FAKES = {
    # Records the seconds and returns at once. A lock held "until N sleeps" is removed at the Nth.
    "sleep": r"""#!/usr/bin/env bash
echo "$1" >> "$FAKE_DIR/sleeps"
# A wait a signal test stops: it says it is waiting, then waits for real (the script ends it).
if [[ -f "$FAKE_DIR/sleep_blocks" ]]; then touch "$FAKE_DIR/blocked"; exec /bin/sleep 600; fi
# A wait for the 5-hour window ends with a fresh low reading when the test says so.
if [[ -f "$FAKE_DIR/sleep_resets_usage" ]]; then
  python3 "$FAKE_DIR/event.py" "$FAKE_DATA/logs/sessions/after_sleep.log" 0.05 0.2
fi
# Another run takes the library lock during the first wait when the test says so (its holder in the file).
if [[ -f "$FAKE_DIR/take_lock_at_first_sleep" ]] && [[ $(wc -l < "$FAKE_DIR/sleeps") -eq 1 ]]; then
  cp "$FAKE_DIR/take_lock_at_first_sleep" "$FAKE_DATA/library.lock"
fi
if [[ -f "$FAKE_DIR/release_lock_after" ]] && [[ $(wc -l < "$FAKE_DIR/sleeps") -ge $(cat "$FAKE_DIR/release_lock_after") ]]; then
  rm -f "$FAKE_DATA/library.lock" "$FAKE_DATA/ingest.lock"
fi
""",
    # Zotero's local API answers 200 while $FAKE_DIR/zotero_up exists.
    "curl": r"""#!/usr/bin/env bash
echo "$*" >> "$FAKE_DIR/curl"
if [[ -f "$FAKE_DIR/zotero_up" ]]; then printf 200; else printf 000; exit 7; fi
""",
    # `open -a Zotero` starts Zotero when the test says it will.
    "open": r"""#!/usr/bin/env bash
echo "$*" >> "$FAKE_DIR/open"
[[ -f "$FAKE_DIR/zotero_starts" ]] && touch "$FAKE_DIR/zotero_up"
exit 0
""",
    "osascript": "#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> \"$FAKE_DIR/osascript\"\n",
    "launchctl": r"""#!/usr/bin/env bash
echo "$*" >> "$FAKE_DIR/launchctl"
# With $FAKE_DIR/forget_on_bootout, a bootout removes the job at once, as launchd may while its process still ends:
# print names nothing after it. A bootstrap while the pid still lives is recorded in $FAKE_DIR/bootstrap_while_alive.
if [[ "$1" == bootout && -f "$FAKE_DIR/forget_on_bootout" ]]; then mv "$FAKE_DIR/agent_pid" "$FAKE_DIR/agent_pid_was"; fi
if [[ "$1" == bootstrap && -f "$FAKE_DIR/agent_pid_was" ]] && kill -0 "$(cat "$FAKE_DIR/agent_pid_was")" 2>/dev/null; then
  touch "$FAKE_DIR/bootstrap_while_alive"
fi
# `print` names the job's pid while $FAKE_DIR/agent_pid holds one, as launchd does for a running job; with
# $FAKE_DIR/agent_pid_prints, only for that many more prints (the run then ends).
if [[ "$1" == print && -f "$FAKE_DIR/agent_pid" ]]; then
  left=-1
  [[ -f "$FAKE_DIR/agent_pid_prints" ]] && left=$(cat "$FAKE_DIR/agent_pid_prints")
  if [[ $left -ne 0 ]]; then
    [[ $left -lt 0 ]] || echo $((left - 1)) > "$FAKE_DIR/agent_pid_prints"
    printf '%s = {\n\tstate = running\n\tpid = %s\n}\n' "$2" "$(cat "$FAKE_DIR/agent_pid")"
  fi
fi
""",
    # Only `claude auth status`; anything else would be a model session and fails the test.
    "claude": r"""#!/usr/bin/env bash
if [[ "$1 $2" == "auth status" ]]; then
  if [[ -f "$FAKE_DIR/logged_out" ]]; then echo '{"loggedIn": false}'; exit 1; fi
  echo '{"loggedIn": true, "authMethod": "claude.ai"}'; exit 0
fi
echo "$*" >> "$FAKE_DIR/claude_model"
exit 99
""",
}


OLD_LABEL = OLD_AGENT_LABELS.get("com.zotwise.weekly")
# The bootout of the agent from before the rename, when this copy still knows one.
OLD_BOOTOUT = [f"bootout gui/{os.getuid()}/{OLD_LABEL}"] if OLD_LABEL else []
needs_old = pytest.mark.skipif(not OLD_LABEL, reason="no name from before the rename")


@pytest.fixture()
def fake(tmp_path):
    bin_dir, fake_dir, data, vault, home = (tmp_path / x for x in ("bin", "fake", "data", "vault", "home"))
    for d in (bin_dir, fake_dir, data / "logs", vault, home):
        d.mkdir(parents=True)
    for name, body in {**FAKES, "zotwise": FAKE_ZOTWISE}.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    (fake_dir / "event.py").write_text(EVENT_PY)
    (fake_dir / "zotero_up").touch()
    config = tmp_path / "config.toml"
    config.write_text(f'vault_root = "{vault}"\ndata_dir = "{data}"\nzotero_api = "http://zotero.test/api/users/0"\n'
                      '[weekly_run]\nmax_papers = 25\n')
    facts = fake_dir / "facts.json"
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_DIR": str(fake_dir), "FAKE_DATA": str(data),
           "FAKE_VAULT": str(vault), "AUTO_RUN_CONFIG": str(config), "WEEKLY_RUN_FACTS": str(facts),
           "AUTO_RUN_CAFFEINATED": "1", "WEEKLY_RUN_CAFFEINATED": "1", "HOME": str(home)}
    return {"dir": fake_dir, "data": data, "vault": vault, "home": home, "env": env, "facts": facts}


def _facts(fake, consolidate_new: int = 0, summaries_due: int = 0, refused_lines: Optional[List[str]] = None,
           equations_due: int = 0, **errors: str) -> None:
    # errors: `<gate>_error` keys, a gate the library could not read.
    fake["facts"].write_text(json.dumps({"consolidate_new": consolidate_new, "summaries_due": summaries_due,
                                         "equations_due": equations_due,
                                         "concepts_refused": 1 if refused_lines else 0,
                                         "refused_lines": refused_lines or [], **errors}))


def _plan(fake, name: str, lines: List[str]) -> None:
    (fake["dir"] / name).write_text("".join(x + "\n" for x in lines))


def _run(fake, *args: str) -> Dict[str, Any]:
    # No terminal on stdin, as under launchd, whether or not pytest itself runs in one.
    proc = script_procs.start(["bash", str(SCRIPT), *args], env=fake["env"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    out, _ = script_procs.finish(proc)

    def read(name: str) -> List[str]:
        path = fake["dir"] / name
        return path.read_text().splitlines() if path.exists() else []
    notes = list((fake["vault"] / "Literature" / "Runs").glob("Weekly run *.md"))
    run_log = fake["data"] / "run_log.jsonl"
    weekly = [json.loads(x) for x in run_log.read_text().splitlines() if '"weekly"' in x] if run_log.exists() else []
    return {"code": proc.returncode, "out": out, "calls": read("calls"), "sleeps": read("sleeps"),
            "open": read("open"), "osascript": read("osascript"), "launchctl": read("launchctl"),
            "model": read("claude_model"), "note": notes[0].read_text() if notes else "", "notes": notes,
            "weekly": weekly,
            "log": (fake["data"] / "weekly_run.log").read_text() if (fake["data"] / "weekly_run.log").exists() else ""}


def _commands(r) -> List[str]:
    return [c.split()[0] for c in r["calls"]]


def _ok(r) -> None:
    assert r["model"] == [], "a real claude session was started"
    assert len(r["notes"]) == 1 and len(r["weekly"]) == 1 and len(r["osascript"]) == 1, r["out"]
    assert "Literature vault" in r["osascript"][0]
    assert "\u2014" not in r["note"] + r["log"] + r["osascript"][0]


def test_full_run(fake):
    _facts(fake, consolidate_new=3, summaries_due=12)
    _plan(fake, "ingest_plan", ["0 0.1 0.2 AAAA1111,BBBB2222 CCCC3333 -"])
    _plan(fake, "summaries_plan", ["0 0.2 0.3 5 0"])
    r = _run(fake, "--now")
    _ok(r)
    assert r["code"] == 0, r["out"]
    assert _commands(r) == ["discovery", "ingest", "ingest", "consolidate", "summaries", "summaries", "check", "all"]
    assert r["calls"][0] == "discovery add-ticked"                     # ticked papers go to Zotero first
    assert "add_ticked: ok (1 added to Zotero, 0 already in Zotero)" in r["log"]
    assert "--limit 10" in r["calls"][1] and r["calls"][4].startswith("summaries --no-render --limit 40")
    assert "Outcome: completed." in r["note"]
    assert "[[Note AAAA1111]], [[Note BBBB2222]]" in r["note"] and "Failed: 1 (CCCC3333)" in r["note"]
    assert "Merges applied: 2" in r["note"] and "Summaries written: 5" in r["note"]
    assert 'Weekly run: 2 papers, 5 summaries, 2 merges' in r["osascript"][0]
    w = r["weekly"][0]
    assert w["outcome"] == "completed" and w["steps"]["consolidate"]["status"] == "ok"
    assert "ingest: ok" in r["log"]
    auto_log = (fake["data"] / "auto_run.log").read_text()
    assert "weekly max 60%, batch 10, total 25," in auto_log           # max_papers reached auto_run as --total


def test_zotero_down_then_up_after_open(fake):
    (fake["dir"] / "zotero_up").unlink()
    (fake["dir"] / "zotero_starts").touch()
    _facts(fake)
    r = _run(fake, "--now")
    _ok(r)
    assert r["code"] == 0 and r["open"] == ["-a Zotero"]
    assert "preconditions: ok" in r["log"] and "ingest" in _commands(r)


def test_zotero_never_up_stops_and_still_reports(fake):
    (fake["dir"] / "zotero_up").unlink()
    _facts(fake, consolidate_new=3, summaries_due=3)
    r = _run(fake, "--now")
    _ok(r)
    assert r["code"] == 1 and r["open"] == ["-a Zotero"]
    assert r["calls"] == []                                             # nothing ran, not even the render
    assert sum(int(s) for s in r["sleeps"]) == 120                      # waited 2 minutes after opening it
    assert "Weekly run stopped: Zotero not running" in r["osascript"][0]
    assert "stopped at preconditions: Zotero not running" in r["note"]
    assert r["weekly"][0]["stopped_at"] == "preconditions"


def _hold_lock(fake, name: str = "library.lock") -> None:
    # A live process: this test's own pytest.
    (fake["data"] / name).write_text(f"pid {os.getpid()} ingest 20261124T000000Z\n")


def test_lock_held_then_released(fake):
    _hold_lock(fake)
    (fake["dir"] / "release_lock_after").write_text("3")
    _facts(fake)
    r = _run(fake, "--now")
    _ok(r)
    assert r["code"] == 0 and r["sleeps"] == ["60", "60", "60"]
    assert "the library lock is held" in r["log"] and "ingest" in _commands(r)


def test_an_old_ingest_lock_counts_as_held(fake):
    # A run started before the two locks existed still holds ingest.lock; the weekly run waits for it.
    _hold_lock(fake, "ingest.lock")
    (fake["dir"] / "release_lock_after").write_text("2")
    _facts(fake)
    r = _run(fake, "--now")
    _ok(r)
    assert r["code"] == 0 and r["sleeps"] == ["60", "60"]
    assert "the old ingest lock is held" in r["log"] and "ingest" in _commands(r)


def test_lock_held_past_the_wait(fake):
    _hold_lock(fake)
    _facts(fake, consolidate_new=1, summaries_due=1)
    r = _run(fake, "--now")
    _ok(r)
    assert r["code"] == 1 and r["calls"] == []
    assert sum(int(s) for s in r["sleeps"]) == 7200
    assert "library lock still held after 2 hours" in r["osascript"][0]
    assert (fake["data"] / "library.lock").exists()                     # never taken or removed


def test_ingest_stops_on_the_weekly_cap(fake):
    _facts(fake, consolidate_new=5, summaries_due=20)
    _plan(fake, "ingest_plan", ["0 0.1 0.65 AAAA1111 - -"])
    r = _run(fake, "--now")
    _ok(r)
    assert r["code"] == 1
    # No consolidate, no summaries; the check (code only) and the render ran.
    assert _commands(r) == ["discovery", "ingest", "check", "all"]
    assert "Consolidate: skipped (an earlier step stopped)" in r["note"]
    assert "Summaries: skipped (an earlier step stopped)" in r["note"]
    assert "stopped at ingest: weekly cap reached" in r["note"]
    assert r["osascript"][0].count("Weekly run stopped: weekly cap reached") == 1 and "1 papers" in r["osascript"][0]


def test_nothing_new_runs_no_model_step(fake):
    _facts(fake)
    r = _run(fake, "--now")
    _ok(r)
    assert r["code"] == 0 and _commands(r) == ["discovery", "ingest", "all"]
    assert "Consolidate: skipped (no new concept names)" in r["note"]
    assert "Summaries: skipped (nothing due)" in r["note"]
    assert "Equations fill: skipped (nothing due)" in r["note"] and "Equations filled: 0" in r["note"]
    assert "Weekly run: 0 papers, 0 summaries" in r["osascript"][0]


def test_equations_fill_runs_when_due_after_summaries(fake):
    _facts(fake, summaries_due=2, equations_due=7)
    _plan(fake, "summaries_plan", ["0 0.1 0.1 2 0"])
    _plan(fake, "equations_plan", ["0 0.1 0.1 5 1"])
    r = _run(fake, "--now")
    _ok(r)
    assert r["code"] == 0, r["out"]
    assert _commands(r) == ["discovery", "ingest", "summaries", "summaries", "equations", "equations", "all"]
    assert r["calls"][4].startswith("equations fill --no-render --limit 80")
    assert "Equations fill: ok" in r["note"]
    assert "Equations filled: 6 (transcribed 5: high 5; ambiguous 1)" in r["note"]
    assert r["weekly"][0]["equations_filled"] == {"transcribed": 5, "ambiguous": 1}


def test_a_summaries_stop_skips_the_equations_fill(fake):
    _facts(fake, summaries_due=2, equations_due=7)
    _plan(fake, "summaries_plan", ["1 0.1 0.1 0 0"])
    r = _run(fake, "--now")
    assert "equations" not in _commands(r) and "all" in _commands(r)
    assert "Equations fill: skipped (an earlier step stopped)" in r["note"]


def test_an_unreadable_gate_stops_only_its_own_step_and_fails_the_run(fake):
    _facts(fake, equations_due=7, summaries_due_error="KeyError: 'plan'")
    _plan(fake, "equations_plan", ["0 0.1 0.1 5 1"])
    r = _run(fake, "--now")
    _ok(r)
    assert r["code"] == 1, r["out"]
    # The equations fill still runs: one unreadable gate stops nothing else.
    assert _commands(r) == ["discovery", "ingest", "equations", "equations", "all"]
    assert "Summaries: stopped (cannot tell whether it is due: KeyError: 'plan')" in r["note"]
    assert "Equations fill: ok" in r["note"]
    w = r["weekly"][0]
    assert w["outcome"] == "stopped" and w["steps"]["summaries"]["status"] == "stopped"
    assert "KeyError: 'plan'" in w["reason"]


def test_summaries_refused_lists_the_retry_command(fake):
    retry = '  retry: uv run zotwise summaries --concepts "protein A resin" --model claude-opus-5'
    _facts(fake, summaries_due=4, refused_lines=["Refused on a model: 1 concepts", retry])
    _plan(fake, "summaries_plan", ["0 0.1 0.1 3 1"])
    r = _run(fake, "--now")
    _ok(r)
    assert r["code"] == 0 and "summaries" in _commands(r)
    assert retry in r["note"]
    assert "3 summaries, 1 refused" in r["osascript"][0]


def test_claude_logged_out_stops_before_anything(fake):
    (fake["dir"] / "logged_out").touch()
    _facts(fake)
    r = _run(fake, "--now")
    _ok(r)
    assert r["code"] == 1 and r["calls"] == [] and "Claude is not signed in" in r["osascript"][0]


def test_the_dry_run_names_the_add_collection_or_says_it_is_off(fake):
    r = _run(fake, "--dry-run")
    assert "into the collection 'zotwise discovery'; one Crossref request per added paper" in r["out"]
    path = fake["data"].parent / "config.toml"
    path.write_text('discovery_add_collection = ""\n' + path.read_text())
    r = _run(fake, "--dry-run")
    assert "add ticked:    skipped (discovery_add_collection is empty)" in r["out"]


def test_dry_run_runs_nothing(fake):
    _hold_lock(fake)
    (fake["dir"] / "zotero_up").unlink()
    _facts(fake, consolidate_new=2, summaries_due=9)
    r = _run(fake, "--dry-run")
    assert r["code"] == 0, r["out"]
    assert r["calls"] == [] and r["sleeps"] == [] and r["open"] == [] and r["osascript"] == []
    assert r["launchctl"] == [] and r["notes"] == [] and r["weekly"] == [] and r["log"] == ""
    assert "DRY RUN" in r["out"] and "would wait up to 2 h" in r["out"] and "would open Zotero" in r["out"]
    assert "2 new concept names; would run zotwise consolidate" in r["out"]
    assert "9 concepts due" in r["out"] and "--total 25 ingest" in r["out"]
    assert not (fake["data"] / "auto_run.log").exists()
    # Each step's refusal fallback list, off by default.
    assert "fallback:      ingest off; consolidate off; summaries off; equations off" in r["out"]


def test_install_writes_the_plist_and_loads_it_idempotently(fake):
    plist = fake["home"] / "Library" / "LaunchAgents" / "com.zotwise.weekly.plist"
    for _ in range(2):
        r = _run(fake, "--install")
        assert r["code"] == 0, r["out"]
    got = plistlib.loads(plist.read_bytes())
    assert got["StartCalendarInterval"] == {"Weekday": 2, "Hour": 18, "Minute": 30}
    assert got["ProgramArguments"][-2:] == [str(SCRIPT), "--now"] and got["WorkingDirectory"] == str(REPO_ROOT)
    path = got["EnvironmentVariables"]["PATH"].split(":")
    assert str(Path(fake["env"]["PATH"].split(":")[0])) in path            # the fake claude's folder
    # launchd's stop gives the run a minute for its note, not its default 20 seconds.
    assert got["ExitTimeOut"] == 60
    uid = os.getuid()
    # launchd is asked first whether the job is running; it is not, so the install goes on as before.
    assert r["launchctl"] == [f"print gui/{uid}/com.zotwise.weekly", *OLD_BOOTOUT,
                              f"bootout gui/{uid}/com.zotwise.weekly", f"bootstrap gui/{uid} {plist}"] * 2
    r = _run(fake, "--uninstall")
    assert r["code"] == 0 and not plist.exists()
    assert r["launchctl"][0] == f"print gui/{uid}/com.zotwise.weekly"
    assert r["launchctl"][-1 - len(OLD_BOOTOUT):] == [f"bootout gui/{uid}/com.zotwise.weekly", *OLD_BOOTOUT]
    assert _run(fake, "--uninstall")["code"] == 0                          # again: nothing to remove, still fine


@needs_old
def test_install_removes_the_agent_from_before_the_rename(fake):
    agents = fake["home"] / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    old = agents / f"{OLD_LABEL}.plist"
    old.write_text("old")
    r = _run(fake, "--install")
    assert r["code"] == 0, r["out"]
    assert not old.exists() and (agents / "com.zotwise.weekly.plist").exists()
    assert f"removed the old agent {old}" in r["out"]


@needs_old
def test_uninstall_removes_the_agent_from_before_the_rename_too(fake):
    agents = fake["home"] / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    old = agents / f"{OLD_LABEL}.plist"
    old.write_text("old")
    r = _run(fake, "--uninstall")
    assert r["code"] == 0 and not old.exists()


@pytest.mark.parametrize("args", [[], ["--bogus"], ["--now", "--dry-run"]])
def test_bad_arguments(fake, args):
    r = _run(fake, *args)
    assert r["code"] == 2 and r["calls"] == []


def test_the_check_runs_on_the_new_extractions_once_the_thresholds_are_set(fake):
    config = Path(fake["env"]["AUTO_RUN_CONFIG"])
    config.write_text(config.read_text().replace("[weekly_run]", 'check_quote_threshold = 85\ncheck_title_threshold = 80\n'
                      'check_unreadable_min_chars = 20\ncheck_unreadable_max_bad_share = 0.3\ncheck_suspect_rows = 2\n'
                      "[weekly_run]"))
    _facts(fake)
    _plan(fake, "ingest_plan", ["0 0.1 0.2 AAAA1111,BBBB2222 CCCC3333 -"])
    r = _run(fake, "--now")
    _ok(r)
    assert "check --items AAAA1111 BBBB2222" in r["calls"]
    assert _commands(r).index("check") < _commands(r).index("all")
    assert "- Check: ok" in r["note"] and "Check: 1 new suspects, 2 flagged rows" in r["note"]


def test_the_check_runs_on_the_default_values(fake):
    # Every check value has a default, so a config.toml that sets none still runs the check.
    _facts(fake)
    _plan(fake, "ingest_plan", ["0 0.1 0.2 AAAA1111 - -"])
    r = _run(fake, "--now")
    assert "check --items AAAA1111" in r["calls"]
    assert "- Check: ok" in r["note"]


def test_a_batch_api_route_key_caps_the_step_by_the_api_cap(fake):
    # Each step follows its route key; on batch_api it gets --usd-total, not the usage caps.
    path = fake["data"].parent / "config.toml"
    path.write_text(path.read_text().replace("[weekly_run]", 'extract_route = "batch_api"\napi_usd_cap_per_run = 7\n'
                                             "[weekly_run]"))
    _facts(fake)
    r = _run(fake, "--dry-run")
    assert r["code"] == 0, r["out"]
    assert "would run auto_run.sh --usd-total 7 --total 25 ingest (route batch_api)" in r["out"]


def test_a_batch_api_step_skips_the_subscription_gate_and_keeps_its_dollar_cap(fake):
    # Over the weekly subscription cap, a step whose route is batch_api still runs, within api_usd_cap_per_run.
    path = fake["data"].parent / "config.toml"
    path.write_text(path.read_text().replace("[weekly_run]", 'summary_route = "batch_api"\napi_usd_cap_per_run = 7\n'
                                             "[weekly_run]"))
    _over_the_weekly_cap(fake)
    _facts(fake, summaries_due=3)
    _plan(fake, "summaries_plan", ["0 0 0 5 0"])
    r = _run(fake, "--now")
    # Not skipped at the cap; its line names the cap only as why the earlier step stopped.
    line = r["note"].split("Summaries", 1)[-1].split("\n", 1)[0]
    assert line.startswith(": ok (") and "on the Batch API route after ingest stopped: weekly cap" in line, r["note"]
    summaries = [c for c in r["calls"] if c.startswith("summaries")]
    assert summaries and "--usd-total" in summaries[0], (r["calls"], r["log"], r["note"])


def test_each_step_passes_its_own_tasks_caps(fake):
    # Per-step caps from [usage], not one pair from [weekly_run]; the dry run prints each with its source.
    path = fake["data"].parent / "config.toml"
    path.write_text(path.read_text() + "[usage]\nweekly_max = 55\n[usage.ingest]\nfive_hour_max = 85\n"
                                       "[usage.summaries]\nweekly_max = 40\n")
    _facts(fake, summaries_due=3)
    r = _run(fake, "--dry-run")
    assert r["code"] == 0, r["out"]
    assert "caps ingest:      5-hour max 85% ([usage.ingest]), weekly max 55% ([usage]), max wait 6 h (built-in)" \
        in r["out"]
    assert "caps summaries:   5-hour max 90% (built-in), weekly max 40% ([usage.summaries])" in r["out"]
    assert "would run auto_run.sh --five-hour-max 85 --weekly-max 55 --max-wait 6 --total 25 ingest" in r["out"]
    _plan(fake, "ingest_plan", ["0 0.1 0.2 AAAA1111 - -"])
    _plan(fake, "summaries_plan", ["0 0.2 0.3 5 0"])
    r = _run(fake, "--now")
    auto_log = (fake["data"] / "auto_run.log").read_text()
    assert "start: ingest (5-hour max 85%, weekly max 55%" in auto_log
    assert "start: summaries --no-render (5-hour max 90%, weekly max 40%" in auto_log


def _usage_tables(fake, text: str) -> None:
    path = fake["data"].parent / "config.toml"
    path.write_text(path.read_text() + text)


def test_consolidate_waits_out_the_five_hour_window_then_runs(fake):
    # [usage.consolidate] at or over its 5-hour cap waits for the reset, then runs.
    _usage_tables(fake, "[usage.consolidate]\nfive_hour_max = 50\n")
    _facts(fake, consolidate_new=2)
    _plan(fake, "ingest_plan", ["0 0.6 0.2 AAAA1111 - -", "0 0.6 0.2 - - -"])
    (fake["dir"] / "sleep_resets_usage").touch()
    r = _run(fake, "--now")
    assert r["code"] == 0, r["out"]
    assert "consolidate" in _commands(r)
    assert "consolidate: wait" in r["log"] and "5-hour 60% >= 50%, sleeping until" in r["log"]
    assert len(r["sleeps"]) == 1 and 3600 <= int(r["sleeps"][0]) <= 3800


def test_a_lock_taken_during_the_consolidate_wait_is_waited_for(fake):
    # The wait for the 5-hour window holds no lock; a run that took the library lock meanwhile is waited for.
    _usage_tables(fake, "[usage.consolidate]\nfive_hour_max = 50\n")
    _facts(fake, consolidate_new=2)
    _plan(fake, "ingest_plan", ["0 0.6 0.2 AAAA1111 - -", "0 0.6 0.2 - - -"])
    (fake["dir"] / "sleep_resets_usage").touch()
    (fake["dir"] / "take_lock_at_first_sleep").write_text(f"pid {os.getpid()} summaries 20261124T000000Z\n")
    (fake["dir"] / "release_lock_after").write_text("3")
    r = _run(fake, "--now")
    assert r["code"] == 0, r["out"]
    assert "consolidate" in _commands(r)
    assert r["sleeps"][1:] == ["60", "60"] and "the library lock is held" in r["log"]


def test_consolidate_is_skipped_at_its_own_weekly_cap(fake):
    _usage_tables(fake, "[usage.consolidate]\nweekly_max = 50\n")
    _facts(fake, consolidate_new=2)
    _plan(fake, "ingest_plan", ["0 0.1 0.55 AAAA1111 - -", "0 0.1 0.55 - - -"])
    r = _run(fake, "--now")
    assert "consolidate" not in _commands(r) and r["sleeps"] == []
    assert "consolidate: skipped (weekly cap reached (weekly 55% >= 50%)" in r["log"]


def test_consolidate_is_skipped_when_the_wait_is_over_its_max(fake):
    _usage_tables(fake, "[usage.consolidate]\nfive_hour_max = 50\nmax_wait_hours = 0.5\n")
    _facts(fake, consolidate_new=2)
    _plan(fake, "ingest_plan", ["0 0.6 0.2 AAAA1111 - -", "0 0.6 0.2 - - -"])
    r = _run(fake, "--now")
    assert "consolidate" not in _commands(r) and r["sleeps"] == []
    assert "consolidate: skipped (usage: 5-hour 60% >= 50%, wait" in r["log"]
    assert "is over --max-wait 0.5 h (max_wait_hours of [usage.consolidate])" in r["log"]
    assert "consolidate" in r["note"]


def test_the_dry_run_says_consolidate_would_wait(fake):
    _usage_tables(fake, "[usage.consolidate]\nfive_hour_max = 50\n")
    _facts(fake, consolidate_new=2)
    # A reading of 60% in the 5-hour window, as a session log holds it.
    e = json.loads(WARNING_LINE)
    e["rate_limit_info"]["status"] = "allowed"
    e["rate_limit_info"]["unifiedWindows"] = {"five_hour": {"utilization": 0.6, "resetsAt": int(time.time()) + 3600},
                                             "seven_day": {"utilization": 0.2, "resetsAt": int(time.time()) + 86400}}
    (fake["data"] / "logs" / "sessions").mkdir(parents=True, exist_ok=True)
    (fake["data"] / "logs" / "sessions" / "x.log").write_text(json.dumps(e) + "\n")
    r = _run(fake, "--dry-run")
    assert r["code"] == 0 and r["sleeps"] == [] and r["calls"] == []
    assert "would run zotwise consolidate (read again after ingest); usage now: wait" in r["out"]
    assert "5-hour 60% >= 50%, sleeping until" in r["out"]


def test_quiet_full_run_prints_only_its_end_and_passes_quiet_down(fake):
    _facts(fake, consolidate_new=3, summaries_due=12)
    _plan(fake, "ingest_plan", ["0 0.1 0.2 AAAA1111,BBBB2222 CCCC3333 -"])
    _plan(fake, "summaries_plan", ["0 0.2 0.3 5 0"])
    r = _run(fake, "--now", "-q")
    _ok(r)
    assert r["code"] == 0, r["out"]
    assert all("--quiet" in c for c in r["calls"])
    own = [x for x in r["out"].splitlines() if x[:2] == "20"]     # the script's own lines, time-stamped
    assert own and all(" end: " in x or " done: " in x or " stop: " in x for x in own), own
    assert "ingest: ok" in r["log"]                              # weekly_run.log as without the flag


def test_quiet_and_verbose_are_refused(fake):
    r = _run(fake, "--dry-run", "--quiet", "--verbose")
    assert r["code"] == 2 and "cannot be used together" in r["out"] and r["calls"] == []


def _over_the_weekly_cap(fake) -> None:
    e = json.loads(WARNING_LINE)
    e["rate_limit_info"]["status"] = "allowed"
    e["rate_limit_info"]["unifiedWindows"] = {"five_hour": {"utilization": 0.1, "resetsAt": int(time.time()) + 3600},
                                             "seven_day": {"utilization": 0.8, "resetsAt": int(time.time()) + 86400}}
    (fake["data"] / "logs" / "sessions").mkdir(parents=True, exist_ok=True)
    (fake["data"] / "logs" / "sessions" / "x.log").write_text(json.dumps(e) + "\n")


def test_now_typed_in_a_terminal_stops_at_a_cap_before_anything(fake):
    # As control start refuses it: one line, exit 3, no step, no note, no notification.
    _over_the_weekly_cap(fake)
    fake["env"]["WEEKLY_RUN_TERMINAL"] = "1"
    r = _run(fake, "--now")
    assert r["code"] == 3, r["out"]
    assert r["calls"] == [] and r["notes"] == [] and r["osascript"] == []
    assert "weekly cap reached" in r["out"] and "(ingest cap, " in r["out"]
    # The script takes no cap flags, so the line names the cap and where it is set, never a flag to pass it.
    assert "--weekly-max" not in r["out"] and "--five-hour-max" not in r["out"]


def test_now_typed_with_ingest_on_the_batch_api_is_not_stopped_by_the_subscription_cap(fake):
    path = fake["data"].parent / "config.toml"
    path.write_text(path.read_text().replace("[weekly_run]", 'extract_route = "batch_api"\napi_usd_cap_per_run = 7\n'
                                             "[weekly_run]"))
    _over_the_weekly_cap(fake)
    _facts(fake)
    fake["env"]["WEEKLY_RUN_TERMINAL"] = "1"
    r = _run(fake, "--now")
    assert "weekly cap reached" not in r["out"].split("\n", 3)[0]
    assert any(c.startswith("ingest") and "--usd-total" in c for c in r["calls"]), (r["calls"], r["out"])


def test_now_from_the_schedule_starts_and_lets_each_step_check_its_caps(fake):
    _over_the_weekly_cap(fake)
    _facts(fake)
    r = _run(fake, "--now")
    assert r["code"] == 1 and r["notes"] and "stopped at ingest: weekly cap reached" in r["note"]


def _silence(fake, subcommand: str) -> None:
    """A `uv` first on PATH that runs the real one, except that the helper subcommand named prints nothing."""
    import shutil
    real = shutil.which("uv")
    bin_dir = Path(fake["env"]["PATH"].split(":")[0])
    (bin_dir / "uv").write_text(f"""#!/usr/bin/env bash
if [[ " $* " == *"_report.py {subcommand}"* ]]; then exit 0; fi
exec "{real}" "$@"
""")
    (bin_dir / "uv").chmod(0o755)


@pytest.mark.parametrize("subcommand", ["usage", "report"])
def test_a_helper_that_prints_nothing_never_ends_the_run_without_a_notification(fake, subcommand):
    # Every helper value the script reads is preset, so an empty output cannot stop it under set -u: the run goes
    # on, and the notification still goes out.
    _facts(fake)
    _silence(fake, subcommand)
    r = _run(fake, "--now")
    assert "unbound variable" not in r["out"], r["out"]
    assert len(r["osascript"]) == 1, r["out"]
    if subcommand == "report":
        assert r["code"] == 1 and "the report could not be read" in r["osascript"][0]


def test_the_zotero_wait_named_is_the_one_set(fake):
    (fake["dir"] / "zotero_up").unlink()
    fake["env"]["ZOTERO_WAIT"] = "30"
    _facts(fake)
    r = _run(fake, "--dry-run")
    assert "would open Zotero and wait up to 30 seconds" in r["out"] and "2 minutes" not in r["out"]
    r = _run(fake, "--now")
    assert r["code"] == 1 and sum(int(s) for s in r["sleeps"]) == 30
    assert "waiting up to 30 seconds" in r["log"] and "30 seconds after opening it" in r["note"]


@pytest.mark.parametrize("args", [["--now", "-h"], ["--dry-run", "--help"], ["-h", "--now"]])
def test_help_after_a_mode_prints_the_help(fake, args):
    r = _run(fake, *args)
    assert r["code"] == 0 and r["out"].startswith("Usage:") and r["calls"] == []


# A step on the Batch API route reads no subscription usage, so any subscription stop before it leaves it to run;
# only a stop for another reason skips it.

def _batch_summaries(fake) -> None:
    path = fake["data"].parent / "config.toml"
    path.write_text(path.read_text().replace("[weekly_run]", 'summary_route = "batch_api"\napi_usd_cap_per_run = 7\n'
                                             "[weekly_run]"))


def _summaries_line(note: str) -> str:
    return next(x for x in note.splitlines() if x.startswith("- Summaries:"))


@pytest.mark.parametrize("kind", ["weekly_cap", "five_hour_past_max_wait", "limit_with_no_reading",
                                  "consolidate_exit_3"])
def test_a_batch_api_summaries_step_runs_after_any_subscription_stop(fake, kind):
    _batch_summaries(fake)
    _facts(fake, summaries_due=3, consolidate_new=2 if kind == "consolidate_exit_3" else 0)
    stopped = "consolidate" if kind == "consolidate_exit_3" else "ingest"
    if kind == "weekly_cap":
        _plan(fake, "ingest_plan", ["0 0.1 0.65 AAAA1111 - -"])
    elif kind == "five_hour_past_max_wait":
        _usage_tables(fake, "[usage.ingest]\nfive_hour_max = 50\nmax_wait_hours = 0.5\n")
        _plan(fake, "ingest_plan", ["0 0.6 0.2 AAAA1111 - -"])
    elif kind == "limit_with_no_reading":
        _plan(fake, "ingest_plan", ["3 0.1 0.2 - - -"])
    else:
        _plan(fake, "ingest_plan", ["0 0.1 0.2 AAAA1111 - -"])
        (fake["dir"] / "consolidate_code").write_text("3")
    _plan(fake, "summaries_plan", ["0 0 0 5 0"])
    r = _run(fake, "--now")
    _ok(r)
    assert r["code"] == 1, r["out"]
    summaries = [c for c in r["calls"] if c.startswith("summaries")]
    assert summaries and "--usd-total" in summaries[0], (r["calls"], r["log"], r["note"])
    line = _summaries_line(r["note"])
    # The note says the step ran on the Batch API route and why the earlier step stopped.
    assert line.startswith("- Summaries: ok (") and f"on the Batch API route after {stopped} stopped: " in line, line
    assert f"stopped at {stopped}: " in r["note"]
    assert r["sleeps"] == []


def test_a_batch_api_summaries_step_is_still_skipped_after_a_stop_that_is_no_usage_stop(fake):
    _batch_summaries(fake)
    _facts(fake, summaries_due=3)
    _plan(fake, "ingest_plan", ["9 0.1 0.2 - - -"])
    r = _run(fake, "--now")
    _ok(r)
    assert r["code"] == 1 and not any(c.startswith("summaries") for c in r["calls"]), r["calls"]
    assert "- Summaries: skipped (an earlier step stopped)" in r["note"]


@pytest.mark.parametrize("code,outcome,runs", [(3, "usage_limit", True), (1, "refused", False)])
def test_a_partial_consolidate_lets_a_batch_api_step_run_only_after_a_usage_stop(fake, code, outcome, runs):
    # Some parts applied, then exit 3: a subscription stop, so the Batch API summaries still run. Then exit 1 (a
    # refusal): the later model steps stop, the Batch API one included.
    _batch_summaries(fake)
    _facts(fake, summaries_due=3, consolidate_new=2)
    _plan(fake, "ingest_plan", ["0 0.1 0.2 AAAA1111 - -"])
    (fake["dir"] / "consolidate_code").write_text(str(code))
    (fake["dir"] / "consolidate_parts").write_text(f"10 4 {outcome}\n")
    _plan(fake, "summaries_plan", ["0 0 0 5 0"])
    r = _run(fake, "--now")
    _ok(r)
    assert r["code"] == 1, r["out"]
    assert "- Consolidate: partial (parts 4 of 10 applied; part 5 " in r["note"], r["note"]
    ran = any(c.startswith("summaries") for c in r["calls"])
    assert ran is runs, (r["calls"], r["log"])
    if runs:
        assert "on the Batch API route after consolidate stopped: " in _summaries_line(r["note"])
    else:
        assert "- Summaries: skipped (an earlier step stopped)" in r["note"]


# A check refused because the thresholds or match rules changed is a stop with the command that clears it.

def test_a_check_refused_after_a_threshold_change_is_stopped_and_names_the_full_check(fake):
    _facts(fake)
    _plan(fake, "ingest_plan", ["0 0.1 0.2 AAAA1111 - -"])
    (fake["dir"] / "check_refuses").touch()
    r = _run(fake, "--now")
    _ok(r)
    assert r["code"] == 1, r["out"]
    assert _commands(r)[-2:] == ["check", "all"]                         # the render still runs
    line = next(x for x in r["note"].splitlines() if x.startswith("- Check:"))
    assert line.startswith("- Check: stopped (") and "the thresholds or match rules changed" in line, line
    assert "run a full `zotwise check`" in line and "exited 1" not in line
    w = r["weekly"][0]
    assert w["steps"]["check"]["status"] == "stopped" and w["stopped_at"] == "check"
    assert "zotwise check" in r["osascript"][0]


def test_a_failed_add_ticked_is_named_and_the_run_goes_on(fake):
    # Ticked papers that could not go to Zotero are a failed step of their own; the model steps still run.
    _facts(fake)
    _plan(fake, "ingest_plan", ["0 0.1 0.2 AAAA1111 - -"])
    (fake["dir"] / "add_ticked_code").write_text("2")
    r = _run(fake, "--now")
    _ok(r)
    assert r["calls"][0] == "discovery add-ticked" and "ingest" in _commands(r), r["calls"]
    assert "add_ticked: failed" in r["log"], r["log"]
    assert r["code"] == 0 and "Outcome: completed." in r["note"], r["out"]
    assert "- Add ticked papers: failed (Zotero did not answer; the ticks wait for the next run)" in r["note"]


# A run stopped from outside, and the install that would stop one.

def _runs_detail(r) -> str:
    return r["out"] + "\n--- log ---\n" + r["log"]


@pytest.mark.parametrize("mode", ["--install", "--uninstall"])
def test_install_and_uninstall_refuse_while_the_scheduled_run_is_running(fake, mode):
    (fake["dir"] / "agent_pid").write_text("4242")
    proc = script_procs.start(["bash", str(SCRIPT), mode], env=fake["env"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out, err = script_procs.finish(proc)
    assert proc.returncode == 5, out + err
    assert "the weekly run is running (pid 4242)" in err and "wait for the run to end" in err and "--force" in err
    assert out == ""
    calls = (fake["dir"] / "launchctl").read_text().splitlines()
    assert calls == [f"print gui/{os.getuid()}/com.zotwise.weekly"]            # no bootout, no bootstrap
    assert not (fake["home"] / "Library" / "LaunchAgents" / "com.zotwise.weekly.plist").exists()


def test_install_with_force_stops_the_running_run_and_waits_for_it_before_loading(fake):
    # The guard's print and two more name the pid: the run takes a moment to end after the bootout.
    (fake["dir"] / "agent_pid").write_text("4242")
    (fake["dir"] / "agent_pid_prints").write_text("3")
    r = _run(fake, "--install", "--force")
    assert r["code"] == 0, r["out"]
    assert "the weekly run is running (pid 4242); --force: unloading the agent stops it" in r["out"]
    assert "waiting for pid 4242 to end" in r["out"] and "pid 4242 ended" in r["out"]
    label = f"gui/{os.getuid()}/com.zotwise.weekly"
    calls = r["launchctl"]
    boot = calls.index(f"bootout {label}")
    # Bootstrap only once launchd names no pid: two prints still did, the third did not.
    assert calls[boot + 1:] == [f"print {label}"] * 3 + [calls[-1]] and calls[-1].startswith("bootstrap ")
    assert len(r["sleeps"]) == 2
    (fake["dir"] / "agent_pid_prints").write_text("1")
    r = _run(fake, "--uninstall", "--force")
    assert r["code"] == 0 and "--force" in r["out"]


def test_install_with_force_waits_for_the_process_itself_once_launchd_forgets_the_job(fake):
    # launchd may stop naming the job as soon as it is booted out, while its process is still in its trap writing
    # the note: the wait follows the process too, and the agent is loaded again only once it has ended.
    # The run: a sleep left to launchd by a shell that exits at once, so it is reaped when it ends (a child of this
    # test would stay a zombie, which kill -0 still finds).
    shell = script_procs.start(["bash", "-c", "/bin/sleep 1.5 >/dev/null 2>&1 & echo $!"], stdout=subprocess.PIPE,
                               text=True)
    pid = int(shell.stdout.readline().strip())
    shell.wait()
    # The fake sleep returns at once, so the wait counts its rounds, not seconds: room for the process's 1.5 s.
    fake["env"]["AGENT_STOP_WAIT"] = "100000"
    try:
        (fake["dir"] / "agent_pid").write_text(str(pid))
        (fake["dir"] / "forget_on_bootout").touch()
        r = _run(fake, "--install", "--force")
    finally:
        script_procs.kill_group(shell)
    assert r["code"] == 0, r["out"]
    assert f"waiting for pid {pid} to end" in r["out"] and f"pid {pid} ended" in r["out"], r["out"]
    assert any(c.startswith("bootstrap ") for c in r["launchctl"]), r["launchctl"]
    assert not (fake["dir"] / "bootstrap_while_alive").exists()
    assert len(r["sleeps"]) >= 1, r["out"]


def test_install_with_force_gives_up_on_a_run_that_does_not_end(fake):
    (fake["dir"] / "agent_pid").write_text("4242")
    fake["env"]["AGENT_STOP_WAIT"] = "3"
    r = _run(fake, "--install", "--force")
    assert r["code"] == 1, r["out"]
    assert "pid 4242 still running after 3 s; run --install again once it has ended" in r["out"]
    assert not any(c.startswith("bootstrap") for c in r["launchctl"])


def test_force_goes_only_with_an_install(fake):
    r = _run(fake, "--now", "--force")
    assert r["code"] == 2 and r["calls"] == [] and "--force goes with --install or --uninstall" in r["out"]


def _wait_for(path: Path, proc, seconds: float = 90) -> None:
    end = time.time() + seconds
    while not path.exists():
        assert proc.poll() is None, proc.communicate()[0]
        assert time.time() < end, f"{path.name} never appeared"
        time.sleep(0.05)


def _signalled(fake, signum: int, *args: str) -> Dict[str, Any]:
    """Starts `--now`, waits for the fake to say it is blocked, sends the signal to the script, and reads all."""
    import signal as _signal
    proc = script_procs.start(["bash", str(SCRIPT), "--now", *args], env=fake["env"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        _wait_for(fake["dir"] / "blocked", proc)
        proc.send_signal(_signal.Signals(signum))
    except BaseException:
        script_procs.kill_group(proc)
        raise
    out, _ = script_procs.finish(proc)
    r = _run_result(fake, proc.returncode, out)
    return r


def _run_result(fake, code: int, out: str) -> Dict[str, Any]:
    def read(name: str) -> List[str]:
        path = fake["dir"] / name
        return path.read_text().splitlines() if path.exists() else []
    notes = list((fake["vault"] / "Literature" / "Runs").glob("Weekly run *.md"))
    run_log = fake["data"] / "run_log.jsonl"
    weekly = [json.loads(x) for x in run_log.read_text().splitlines() if '"weekly"' in x] if run_log.exists() else []
    log = fake["data"] / "weekly_run.log"
    return {"code": code, "out": out, "calls": read("calls"), "osascript": read("osascript"),
            "signals": read("signals"), "note": notes[0].read_text() if notes else "", "weekly": weekly,
            "log": log.read_text() if log.exists() else ""}


STOPPED_WHY = "stopped by {sig} (the Mac restarted or logged out, or the job was unloaded)"


def _assert_stopped(r, sig: str, step: str) -> None:
    lines = [x.split(" ", 2)[2] for x in r["log"].splitlines() if x[:2] == "20"]
    # The end line comes first, the step after it, then the note and the notification; nothing ends the block.
    end = lines.index(f"end: stopped ({sig})")
    assert lines[end + 1] == f"{step}: stopped ({STOPPED_WHY.format(sig=sig)})", lines
    assert any(x.startswith("note: ") for x in lines[end:]) and any(x.startswith("notification: ") for x in lines[end:])
    assert len(r["weekly"]) == 1, _runs_detail(r)
    w = r["weekly"][0]
    assert (w["outcome"], w["stopped_at"]) == ("stopped", step) and w["reason"] == STOPPED_WHY.format(sig=sig)
    assert f"- {wn_title(step)}: stopped ({STOPPED_WHY.format(sig=sig)})" in r["note"], r["note"]
    assert "run `scripts/weekly_run.sh --now`" in r["note"]
    assert len(r["osascript"]) == 1 and f"stopped by {sig}" in r["osascript"][0]
    assert "scripts/weekly_run.sh --now" in r["osascript"][0]
    assert "\u2014" not in r["note"] + r["log"] + r["osascript"][0]


def wn_title(step: str) -> str:
    return {"preconditions": "Preconditions", "ingest": "Ingest", "consolidate": "Consolidate",
            "summaries": "Summaries", "equations": "Equations fill", "check": "Check"}[step]


# SIGINT reaches the step's command as SIGTERM: a command started in the background ignores SIGINT.
@pytest.mark.parametrize("signum,sig,code,passed", [(15, "SIGTERM", 143, "TERM"), (1, "SIGHUP", 129, "HUP"),
                                                    (2, "SIGINT", 130, "TERM")])
def test_a_signal_during_ingest_ends_the_run_with_its_end_line_note_and_notification(fake, signum, sig, code, passed):
    _facts(fake, consolidate_new=3, summaries_due=12)
    (fake["dir"] / "block").write_text("ingest\n")
    r = _signalled(fake, signum)
    assert r["code"] == code, _runs_detail(r)
    _assert_stopped(r, sig, "ingest")
    # The signal reached the running zotwise through auto_run.sh, and no later step started.
    assert r["signals"] == [f"ingest {passed}"]
    assert _commands(r) == ["discovery", "ingest"], r["calls"]
    auto_log = (fake["data"] / "auto_run.log").read_text()
    assert f"batch result: exit {128 + (1 if passed == 'HUP' else 15)}, zotwise stopped by SIG{passed}" in auto_log
    assert auto_log.rstrip().endswith(f"end: stopped (SIG{passed})"), auto_log


def test_a_signal_during_the_lock_wait_stops_the_preconditions(fake):
    _hold_lock(fake)
    _facts(fake, consolidate_new=1)
    (fake["dir"] / "sleep_blocks").touch()
    r = _signalled(fake, 15)
    assert r["code"] == 143, _runs_detail(r)
    _assert_stopped(r, "SIGTERM", "preconditions")
    assert r["calls"] == []
    assert (fake["data"] / "library.lock").exists()                     # the other run's lock, untouched


def test_a_signal_during_the_consolidate_wait_stops_consolidate(fake):
    _usage_tables(fake, "[usage.consolidate]\nfive_hour_max = 50\n")
    _facts(fake, consolidate_new=3, summaries_due=4)
    _plan(fake, "ingest_plan", ["0 0.6 0.2 AAAA1111 - -", "0 0.6 0.2 - - -"])
    (fake["dir"] / "sleep_blocks").touch()
    r = _signalled(fake, 15)
    assert r["code"] == 143, _runs_detail(r)
    _assert_stopped(r, "SIGTERM", "consolidate")
    assert "consolidate" not in _commands(r) and "summaries" not in _commands(r), r["calls"]


@pytest.mark.parametrize("step", ["summaries", "equations"])
def test_a_signal_during_summaries_or_the_equations_fill_stops_that_step(fake, step):
    _facts(fake, summaries_due=2, equations_due=7)
    _plan(fake, "summaries_plan", ["0 0.1 0.1 2 0"])
    (fake["dir"] / "block").write_text(f"{step}\n")
    r = _signalled(fake, 15)
    assert r["code"] == 143, _runs_detail(r)
    _assert_stopped(r, "SIGTERM", step)
    # Passed on through auto_run.sh to the running zotwise; the render after it did not start.
    assert r["signals"] == [f"{step} TERM"]
    assert "all" not in _commands(r), r["calls"]
    if step == "summaries":
        assert "equations" not in _commands(r), r["calls"]


def test_a_signal_during_the_check_stops_the_check(fake):
    _facts(fake)
    _plan(fake, "ingest_plan", ["0 0.1 0.2 AAAA1111 - -"])
    (fake["dir"] / "block").write_text("check\n")
    r = _signalled(fake, 15)
    assert r["code"] == 143, _runs_detail(r)
    _assert_stopped(r, "SIGTERM", "check")
    # The check runs in a pipeline through tee: the signal reaches the check itself.
    assert r["signals"] == ["check TERM"]
    assert "all" not in _commands(r), r["calls"]


def test_a_signal_that_lands_as_a_step_starts_still_reaches_it(fake):
    # The step signals the weekly run as soon as it starts, so the trap may run before the run has recorded the
    # step's process id: the step must still get the signal and end, not run on after the end line.
    _facts(fake, consolidate_new=3)
    (fake["dir"] / "block").write_text("consolidate\n")
    (fake["dir"] / "signal_parent").touch()
    r = _run(fake, "--now")
    assert r["code"] == 143, _runs_detail(r)
    _assert_stopped(r, "SIGTERM", "consolidate")
    assert (fake["dir"] / "signals").read_text().splitlines() == ["consolidate TERM"]


def test_the_start_line_ends_with_the_scripts_pid(fake):
    _facts(fake)
    r = _run(fake, "--now")
    start = next(x for x in r["log"].splitlines() if " start: weekly run" in x)
    assert re.search(r"; pid \d+$", start), start


def _dead_pid() -> int:
    proc = REAL_POPEN(["true"])
    proc.wait()
    return proc.pid


def test_the_next_note_says_the_previous_run_ended_without_an_end_line(fake):
    (fake["data"] / "weekly_run.log").write_text(
        f"2026-12-15 18:30:00 start: weekly run (max papers 40); usage 5-hour 3%, weekly 2%; pid {_dead_pid()}\n"
        "2026-12-15 18:30:05 preconditions: ok\n2026-12-15 20:26:39 add_ticked: ok\n")
    _facts(fake)
    r = _run(fake, "--now")
    assert r["code"] == 0, r["out"]
    assert ("Last run, 2026-12-15, ended without an end line at 2026-12-15 20:26:39 "
            "(its last line in weekly_run.log).") in r["note"], r["note"]
    assert r["weekly"][0]["previous_without_end"] == {"started": "2026-12-15 18:30:00",
                                                      "last_line_at": "2026-12-15 20:26:39"}
    # This run ended with its end line: the run after it says nothing of the kind.
    r = _run(fake, "--now")
    assert "without an end line" not in r["note"] and "previous_without_end" not in r["weekly"][-1]


def test_add_ticked_counts_reach_the_note_under_quiet_too(fake):
    # The no-identifier count comes from the command's run log, so neither --quiet nor a terminal loses it.
    _facts(fake)
    (fake["dir"] / "add_no_identifier").write_text("2")
    r = _run(fake, "--now", "-q")
    assert r["code"] == 0, r["out"]
    assert "Ticked papers" not in r["out"]                       # the fake withholds it under --quiet, as zotwise does
    assert ("- Add ticked papers: ok (1 added to Zotero, 0 already in Zotero, 2 with no identifier, not added)"
            in r["note"]), r["note"]


def test_the_checks_stderr_reaches_the_terminal_as_it_comes(fake):
    _facts(fake)
    _plan(fake, "ingest_plan", ["0 0.1 0.2 AAAA1111 - -"])
    (fake["dir"] / "check_talks").touch()
    r = _run(fake, "--now")
    assert r["code"] == 0, r["out"]
    out = r["out"]
    assert out.index("check warning on stderr") < out.index("check line on stdout"), out
    assert out.count("check warning on stderr") == 1


def test_on_macos_caffeinate_watches_the_runs_own_pid(fake):
    # Not restarted under caffeinate: the script stays the process launchd starts and signals, and caffeinate
    # watches that pid, the one the start line names.
    bin_dir = Path(fake["env"]["PATH"].split(":")[0])
    for name, body in (("uname", "#!/usr/bin/env bash\necho Darwin\n"),
                       ("caffeinate", '#!/usr/bin/env bash\necho "$*" >> "$FAKE_DIR/caffeinate"\n')):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    for key in ("WEEKLY_RUN_CAFFEINATED", "AUTO_RUN_CAFFEINATED"):
        fake["env"].pop(key)
    _facts(fake)
    r = _run(fake, "--now")
    assert r["code"] == 0, r["out"]
    pid = re.search(r"; pid (\d+)$", next(x for x in r["log"].splitlines() if " start: weekly run" in x)).group(1)
    end = time.time() + 10
    while not (fake["dir"] / "caffeinate").exists() and time.time() < end:
        time.sleep(0.05)
    # Once: auto_run.sh, started by the run, sees it is already kept awake.
    assert (fake["dir"] / "caffeinate").read_text().splitlines() == [f"-i -w {pid}"]


def test_the_dry_run_says_the_check_step_would_be_refused_after_a_threshold_change(fake):
    from zotwise.checks import store
    from zotwise.config import load_config
    _facts(fake)
    r = _run(fake, "--dry-run")
    assert "check:         would run zotwise check --items <this run's new extractions>\n" in r["out"], r["out"]
    # Results stored under other thresholds: the real step's `check --items` refuses, and the dry run says so.
    conn = store.connect(load_config(Path(fake["env"]["AUTO_RUN_CONFIG"])).checks_path)
    store.set_meta(conn, "thresholds", "decided under older thresholds")
    store.write_paper(conn, "AAAA1111", [], None, None, "2026-12-01T00:00:00Z", None, None)
    conn.commit()
    conn.close()
    r = _run(fake, "--dry-run")
    assert r["code"] == 0 and r["calls"] == []
    assert ("which would be refused: the thresholds or match rules changed since the stored results; "
            "run a full `zotwise check` first") in r["out"], r["out"]


def test_a_signal_after_a_batch_keeps_that_batch_the_runs_own(fake):
    # The first ingest batch writes its run line; the second is stopped. The note must not call the first a hand run.
    _facts(fake)
    _plan(fake, "ingest_plan", ["0 0.1 0.2 AAAA1111 - -"])
    (fake["dir"] / "block").write_text("ingest 2\n")
    r = _signalled(fake, 15)
    assert r["code"] == 143, _runs_detail(r)
    _assert_stopped(r, "SIGTERM", "ingest")
    assert _commands(r) == ["discovery", "ingest", "ingest"], r["calls"]
    assert "hand run" not in r["note"], r["note"]
