#!/usr/bin/env bash
# The alert rematch pass, unattended: `zotwise discovery alerts rematch` again and again until every listing is
# resolved into the rematch cache, or until the given number of days has passed. Run by hand in Terminal (no
# launchd agent): it keeps the Mac awake (caffeinate) and logs to <data_dir>/logs/rematch-<stamp>.log.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/rematch_run.sh [--check] [--days N] [--wait-minutes M] [-q | -v]

Runs `zotwise discovery alerts rematch` (Crossref, OpenAlex, DataCite, Europe PMC, arXiv, bioRxiv and allowed
article pages; no model calls) until the pass is complete. A pass that stops (the OpenAlex daily budget, a
Crossref block, repeated outages, a scheduled run waiting for the discovery lock), and one refused because another
run holds a lock (zotwise exit 5), is run again after a wait; one
stopped by the OpenAlex daily budget waits until 5 minutes after the budget's reset instead. It
writes only the rematch cache; when the pass completes, zotwise writes data/discovery/rematch_report.md and
data/discovery/alert_resolve_review.xlsx. Apply afterwards with `zotwise discovery alerts rematch --apply`.

  --check            print how far the pass is and what would run; run nothing
  --days N           give up after N days [7]
  --wait-minutes M   wait between a stopped pass and the next [60]
  -q, --quiet        the result lines only (done:, stop:); passed on to zotwise
  -v, --verbose      passed on to zotwise
  -h, --help         this help

Examples:
  scripts/rematch_run.sh --check
  scripts/rematch_run.sh

A signal (SIGTERM from the app's Stop, a logout or a restart; SIGHUP; Ctrl-C) ends the script cleanly:
`end: stopped (SIGTERM)` first, then the pass under way is told to stop and given up to 30 seconds. What the
pass resolved stays in the rematch cache; run the script again to carry on.

Exit: 0 the pass is complete; 1 stopped (days ran out, or zotwise failed); 2 bad arguments;
143, 129 or 130 stopped by SIGTERM, SIGHUP or SIGINT. A pass refused because another run holds a lock (zotwise
exit 5) is waited out and tried again, as a stopped pass is.
EOF
}

ORIG_ARGS=("$@")
# shellcheck source=scripts/output_flags.sh
source "$(dirname "${BASH_SOURCE[0]}")/output_flags.sh"
CHECK=0
DAYS=7
WAIT_MINUTES=60
refuse() { echo "rematch_run.sh: $*" >&2; echo "Run scripts/rematch_run.sh --help for usage." >&2; exit 2; }
while [[ $# -gt 0 ]]; do
  case "$1" in
    --check) CHECK=1; shift ;;
    --days) [[ $# -ge 2 && "$2" =~ ^[1-9][0-9]*$ ]] || refuse "--days needs a whole number of days"; DAYS="$2"; shift 2 ;;
    --wait-minutes) [[ $# -ge 2 && "$2" =~ ^[1-9][0-9]*$ ]] || refuse "--wait-minutes needs a whole number of minutes, at least 1"
      WAIT_MINUTES="$2"; shift 2 ;;
    -q|--quiet|-v|--verbose) take_output_flag "$1"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) refuse "unknown option $1$(did_you_mean "$1" --check --days --wait-minutes --quiet --verbose --help)" ;;
  esac
done
check_output_flags
[[ $QUIET -eq 0 || $CHECK -eq 0 ]] || rerun_showing_last_line "${BASH_SOURCE[0]}" ${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}

# macOS: keep the Mac from idle sleep for the whole pass, the waits included. caffeinate watches this process
# rather than running it, so a signal reaches this script and its trap below.
if [[ $CHECK -eq 0 && -z "${REMATCH_RUN_CAFFEINATED:-}" && "$(uname)" == "Darwin" ]] && command -v caffeinate >/dev/null; then
  export REMATCH_RUN_CAFFEINATED=1
  # In a subshell, so it is no job of this script and a signal passed on to zotwise never reaches it.
  ( caffeinate -i -w "$$" >/dev/null 2>&1 & )
fi

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# pause, run_child, pass_on and wait_children: zotwise and the waits run in the background, so a signal is acted on
# at once (bash runs a trap only once a command in the foreground has ended).
# shellcheck source=scripts/children.sh
source "$REPO/scripts/children.sh"
HELPER=(uv run --project "$REPO" python "$REPO/scripts/discovery_report.py")
# A zotwise on PATH (an activated venv, or a test's fake) is used as is; otherwise the project's.
if command -v zotwise >/dev/null; then ZOTWISE=(zotwise); else ZOTWISE=(uv run --project "$REPO" zotwise); fi

read_into() {
  local prefix="$1" key value; shift
  while IFS='=' read -r key value; do printf -v "$prefix$key" '%s' "$value"; done < <("$@")
}
S_data_dir=""
read_into S_ "${HELPER[@]}" settings
[[ -n "$S_data_dir" ]] || { echo "rematch_run.sh: cannot read the settings from config.toml" >&2; exit 1; }
LOG_DIR="$S_data_dir/logs"
STAMP="$(date -u '+%Y%m%dT%H%M%SZ')"
LOG="$LOG_DIR/rematch-$STAMP.log"

# The log first, then the terminal: a terminal gone with a SIGHUP must not keep the line from the log.
say() {
  local line
  line="$(date '+%Y-%m-%d %H:%M:%S') $*"
  if [[ $CHECK -eq 0 ]]; then echo "$line" >> "$LOG"; fi
  if to_terminal "$line"; then echo "$line" 2>/dev/null || true; fi
}

if [[ $CHECK -eq 1 ]]; then
  # No discovery store yet makes the status fail; the check still says what would run.
  "${ZOTWISE[@]}" discovery alerts rematch --status || true
  echo "would run: ${ZOTWISE[*]} discovery alerts rematch${OUT_FLAG[*]:+ ${OUT_FLAG[*]}} until complete, waiting $WAIT_MINUTES min" \
       "after a stopped pass, for at most $DAYS days; log $LOG_DIR/rematch-<stamp>.log"
  exit 0
fi

mkdir -p "$LOG_DIR"
END=$(( $(date +%s) + DAYS * 86400 ))
PASS=0
say "start: alert rematch, at most $DAYS days; log $LOG"
# Seconds the pass gets to end after the signal is passed on (it lets go of its lock and writes its run log line).
CHILD_GRACE=30
# SIGTERM (the app's Stop, a logout or a restart), SIGHUP or SIGINT: the end line first, then the signal passed on
# to the pass under way and up to CHILD_GRACE seconds for it to end, or the wait between passes ended. What the
# pass resolved stays in the rematch cache, and the next run of the script carries on from there.
on_signal() {   # $1 the signal's name without SIG, $2 the exit code
  # A restart sends every process a signal, so a second one may follow: it must not cut this short.
  trap '' TERM HUP INT PIPE
  local child
  child="$(child_pid)"
  end_pause
  pass_on "$1"
  say "end: stopped (SIG$1)"
  if [[ -n "$child" ]] && ! wait_children "$CHILD_GRACE" "$child"; then
    say "zotwise (pid $child) still running $CHILD_GRACE s after SIG$1"
  fi
  exit "$2"
}
trap 'on_signal TERM 143' TERM
trap 'on_signal HUP 129' HUP
trap 'on_signal INT 130' INT
# The pass, its output into the log. The job's own redirection (exec, so the job is zotwise itself): one around
# run_child would take the trap's lines too.
rematch_pass() { exec "${ZOTWISE[@]}" discovery alerts rematch ${OUT_FLAG[@]+"${OUT_FLAG[@]}"} >> "$LOG" 2>&1; }
while :; do
  PASS=$(( PASS + 1 ))
  say "pass $PASS"
  BEFORE=$(wc -l < "$LOG")
  # In the background (run_child), so a signal is acted on at once; CODE is its exit code.
  run_child rematch_pass
  # The pass's last lines (its result and progress) on the terminal too, unless --quiet.
  [[ $QUIET -eq 1 ]] || tail -n 2 "$LOG" | sed 's/^/  /' 
  # A pass that gave way to a scheduled run exits 0, as every command does, and says so: it is not complete, so it
  # waits and tries again like a stopped pass.
  GAVE_WAY="$(tail -n "+$(( BEFORE + 1 ))" "$LOG" | grep -c 'Gave way to a scheduled run' || true)"
  if [[ $CODE -eq 0 && "$GAVE_WAY" == "0" ]]; then
    say "done: the pass is complete after $PASS run(s); send data/discovery/rematch_report.md and alert_resolve_review.xlsx"
    exit 0
  fi
  # 1 is a pass that stopped partway, 5 a lock another run holds (a scheduled run, say): both wait and try again.
  if [[ $CODE -ne 0 && $CODE -ne 1 && $CODE -ne 5 ]]; then
    say "stop: zotwise exited $CODE; see $LOG"
    exit 1
  fi
  # An uncaught crash will come back on every pass, so retrying for days would only hide it: stop and name the
  # exception. Python prints an uncaught one's traceback as the process ends, so only a pass whose lines end in a
  # traceback crashed: the exception line (the first unindented line after the last `Traceback` line) with no
  # unindented line after it. A listing the pass handled is logged with its traceback too, and the pass goes on to
  # its summary and its stop line (the OpenAlex budget, an incomplete pass): that is no crash, and it retries.
  CRASH_LINE="$(tail -n "+$(( BEFORE + 1 ))" "$LOG" \
    | awk '/^Traceback \(most recent call last\):/ { tb = 1; exc = ""; next }
           tb && /^[^ \t]/ { if (exc == "") { exc = $0 } else { tb = 0; exc = "" } }
           END { print exc }')"
  if [[ $CODE -eq 1 && -n "$CRASH_LINE" ]]; then
    say "stop: zotwise crashed, not retrying: $CRASH_LINE; see $LOG"
    exit 1
  fi
  # A config error (the command prints the message, which names config.toml) will fail the same way every time, so waiting and
  # trying again would only burn the days: stop and say which line it was. Only error lines count: a `warning:`
  # line (an old key's, printed on every load) names config.toml too, but the pass did not stop on it. Budget
  # stops and incomplete passes have their own lines and still retry.
  CONFIG_LINE="$(tail -n "+$(( BEFORE + 1 ))" "$LOG" | grep -v -E '^(warning:|WARNING )' \
    | grep -E '^(ERROR )?.*\.toml(:| not found| unreadable)' | head -n 1 || true)"
  if [[ $CODE -eq 1 && -n "$CONFIG_LINE" ]]; then
    say "stop: config error, not retrying: ${CONFIG_LINE#ERROR }; fix config.toml and run the script again"
    exit 1
  fi
  # A pass that its own lines say the OpenAlex daily budget stopped waits for the reset (the seconds its stop
  # line gives, else the next 00:00 UTC) and 5 minutes more: run sooner, it would stop again at once.
  WAIT=$(( WAIT_MINUTES * 60 ))
  BUDGET_LINE="$(tail -n "+$(( BEFORE + 1 ))" "$LOG" | grep 'Stopped: OpenAlex daily budget' | tail -n 1 || true)"
  if [[ -n "$BUDGET_LINE" ]]; then
    RESET="$(sed -n 's/.*wait for the reset (\([0-9][0-9]*\)).*/\1/p' <<< "$BUDGET_LINE")"
    if [[ -z "$RESET" ]]; then NOW=$(date -u +%s); RESET=$(( (NOW / 86400 + 1) * 86400 - NOW )); fi
    WAIT=$(( RESET + 300 ))
  fi
  if (( $(date +%s) + WAIT > END )); then
    say "stop: $DAYS days are up and the pass is not complete; run the script again to carry on"
    exit 1
  fi
  if [[ -n "$BUDGET_LINE" ]]; then
    say "stopped pass on the OpenAlex daily budget; next one after its reset, in $(( WAIT / 60 )) min"
  elif [[ $CODE -eq 0 ]]; then
    say "the pass gave way to a scheduled run; next one in $WAIT_MINUTES min"
  elif [[ $CODE -eq 5 ]]; then
    say "another run holds a lock (zotwise exit 5); next one in $WAIT_MINUTES min"
  else
    say "stopped pass; next one in $WAIT_MINUTES min"
  fi
  pause "$WAIT"
done
