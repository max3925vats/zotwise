#!/usr/bin/env bash
# The weekly run: preconditions, ingest, summaries and the equations fill through
# scripts/auto_run.sh,
# consolidate when due, a render, then a vault note and a macOS notification. Started by a launchd agent
# (--install). Decisions, readings and the note are in scripts/weekly_report.py (run with `uv run python`), so
# they are unit-tested in Python, as auto_run.sh's are in auto_usage.py.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/weekly_run.sh (--now | -n | --install | --uninstall [--force]) [-q | -v]

The weekly run: preconditions, then the papers ticked in Discovery notes added to Zotero (a failure
there stops nothing; the ticks wait), ingest, consolidate, summaries and equations when due (starts model
sessions), the check, a render, then a note in runs_dir and a notification. When consolidate applied merges, the
notes are rendered right after it too, so the summaries step sees the merged concepts. Adding the ticked papers
asks Crossref once per added paper (for its metadata) as well as writing to Zotero.

  --now            run once now, in the foreground (what the launchd agent runs)
  -n, --dry-run    print what each step would do; run nothing, write nothing
  --install        write and load the launchd agent from [weekly_run] in config.toml
  --uninstall      remove the agent's plist and unload it
  --force          with --install or --uninstall: go on while the scheduled run is running, which stops it;
                   waits up to 70 seconds for it to end, and exits 1 if it is still going (an install then
                   leaves the old plist as it was)
  -q, --quiet      the result lines only; passed on to every zotwise run
  -v, --verbose    passed on to every zotwise run
  -h, --help       this help

Examples:
  scripts/weekly_run.sh -n
  scripts/weekly_run.sh --now -q

The library lock is waited for up to 2 hours at the start, and again before consolidate when that step first
waited for the 5-hour window (no lock is held while waiting). Adding the ticked papers waits up to 30 minutes for
the library and discovery locks, then leaves the ticks for the next run.

A signal (SIGTERM from launchd, a logout, a restart or the app's Stop; SIGHUP; Ctrl-C) ends the run cleanly:
`end: stopped (SIGTERM)` first, the step it was in recorded as stopped (its zotwise command told to stop and
given up to 30 seconds), then the run log line, the note and the notification. No later step starts and nothing
resumes it on its own: run scripts/weekly_run.sh --now. A signal during the note, once every step has its
result, stops nothing: the run counts as it stands, and the note, the notification and the end line (`end:
completed; stopped during the note by SIGTERM`) say so. An uninstall removes the plist before it stops a run.

Exit: 0 completed; 1 stopped or failed at a step (a step whose command exits 1, 2 or 4 broke: the run ends
`end: failed (<step> exited N)`; a usage cap, a held lock, a signal or a consolidate refused partway reads
stopped); 2 bad arguments; 3 --now typed in a terminal found a usage cap
reached before its first step (nothing started); 5 --install or --uninstall refused while the scheduled run is
running (pass --force to stop it); 143, 129 or 130 stopped by SIGTERM, SIGHUP or SIGINT (0 or 1, as for a run
that ended, when the signal came during the note). Lines go to
<data_dir>/weekly_run.log.
EOF
}

# shellcheck source=scripts/output_flags.sh
source "$(dirname "${BASH_SOURCE[0]}")/output_flags.sh"
MODE=""
FORCE=0
for arg in "$@"; do
  take_output_flag "$arg" && continue
  [[ $arg == --force ]] && { FORCE=1; continue; }
  # Help wins wherever it is typed, a mode before it included.
  case "$arg" in -h|--help) usage; exit 0 ;; esac
  [[ -z "$MODE" ]] || { usage >&2; exit 2; }
  case "$arg" in
    --now) MODE=now ;;
    --dry-run|-n) MODE=dry ;;
    --install) MODE=install ;;
    --uninstall) MODE=uninstall ;;
    *) echo "weekly_run.sh: unknown option $arg$(did_you_mean "$arg" --now --dry-run --install --uninstall --force --quiet --verbose --help)" >&2
       exit 2 ;;
  esac
done
[[ -n "$MODE" ]] || { usage >&2; exit 2; }
[[ $FORCE -eq 0 || $MODE == install || $MODE == uninstall ]] \
  || { echo "weekly_run.sh: --force goes with --install or --uninstall" >&2; exit 2; }
check_output_flags
[[ $QUIET -eq 0 || $MODE != dry ]] || rerun_showing_last_line "${BASH_SOURCE[0]}" "$@"

# macOS: keep the Mac from idle sleep for the whole run, waits included (as auto_run.sh does). caffeinate watches
# this process rather than running it, so this script stays the process launchd starts and signals: its trap
# below then writes the end line, and the pid in the start line is the one `launchctl print` names.
if [[ $MODE == now && -z "${WEEKLY_RUN_CAFFEINATED:-}" && "$(uname)" == "Darwin" ]] && command -v caffeinate >/dev/null; then
  export WEEKLY_RUN_CAFFEINATED=1 AUTO_RUN_CAFFEINATED=1
  # In a subshell, so it is no job of this script and a signal passed on to the step's command never reaches it.
  ( caffeinate -i -w "$$" >/dev/null 2>&1 & )
fi

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HELPER=(uv run --project "$REPO" python "$REPO/scripts/weekly_report.py")
USAGE_HELPER=(uv run --project "$REPO" python "$REPO/scripts/auto_usage.py")
AUTO_RUN=(bash "$REPO/scripts/auto_run.sh")
# A zotwise on PATH (an activated venv, or a test's fake) is used as is; otherwise the project's.
if command -v zotwise >/dev/null; then ZOTWISE=(zotwise); else ZOTWISE=(uv run --project "$REPO" zotwise); fi
LABEL="com.zotwise.weekly"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
# The agent from before the rename: install replaces it and uninstall removes it too, so two never run.
OLD_LABEL=""
OLD_PLIST="$HOME/Library/LaunchAgents/$OLD_LABEL.plist"
remove_old_agent() {
  [[ -n "$OLD_LABEL" ]] || return 0
  launchctl bootout "gui/$UID/$OLD_LABEL" >/dev/null 2>&1 || true
  if [[ -f "$OLD_PLIST" ]]; then rm "$OLD_PLIST"; echo "removed the old agent $OLD_PLIST"; fi
}
LOCK_WAIT=7200          # wait up to 2 hours for the library lock
LOCK_POLL=60
ADD_LOCK_WAIT=30        # minutes add-ticked waits for its two locks: a triage batch may be under way at the start

# Reads a helper's key=value lines into <prefix><key> variables.
read_into() {
  local prefix="$1" key value; shift
  while IFS='=' read -r key value; do printf -v "$prefix$key" '%s' "$value"; done < <("$@")
}
# A step's result (R_status, R_why, R_cap=1 when it stopped only at a usage cap, and R_code, the exit code of a
# step that broke), preset so an empty helper output reads as a stopped step instead of ending the run under set -u.
step_result() {
  R_status=stopped R_why="its result could not be read" R_cap=0 R_code="" R_applied=0
  read_into R_ "$@"
}

S_data_dir=""
read_into S_ "${HELPER[@]}" settings
[[ -n "$S_data_dir" ]] || { echo "weekly_run.sh: cannot read the settings from config.toml" >&2; exit 1; }
DATA_DIR="$S_data_dir"

# zotero_up, claude_check, zotero_ensure (Zotero opened once, up to ZOTERO_WAIT seconds), pause and guard_agent,
# shared with discovery_run.sh.
# shellcheck source=scripts/preconditions.sh
source "$REPO/scripts/preconditions.sh"

if [[ $MODE == uninstall ]]; then
  # Unloading the agent stops a run it started: refused while one is going, unless --force (as for --install below).
  guard_agent "$LABEL" "the weekly run" weekly_run.sh --uninstall
fi
if [[ $MODE == install ]]; then
  UV_BIN="$(command -v uv || true)"
  CLAUDE_BIN="$(command -v claude || true)"
  [[ -n "$UV_BIN" ]] || { echo "weekly_run.sh: uv is not on PATH; install it first" >&2; exit 1; }
  [[ -n "$CLAUDE_BIN" ]] || { echo "weekly_run.sh: claude is not on PATH; install Claude Code first" >&2; exit 1; }
  # launchd starts agents with a bare PATH: give it the folders of uv and claude, then the usual ones.
  AGENT_PATH="$(dirname "$UV_BIN"):$(dirname "$CLAUDE_BIN"):/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
  AGENT_PATH="$(printf '%s' "$AGENT_PATH" | tr ':' '\n' | awk '!seen[$0]++' | paste -sd: -)"
  mkdir -p "$(dirname "$PLIST")" "$DATA_DIR/logs"
  # The new plist is made aside first (the slow part), so the guard and the unload follow each other at once: a
  # scheduled start in between would be stopped unguarded.
  trap 'rm -f "$PLIST.tmp"' EXIT
  "${HELPER[@]}" plist --repo "$REPO" --path "$AGENT_PATH" > "$PLIST.tmp"
  # Unloading the agent stops a run it started: refused while one is going, unless --force.
  guard_agent "$LABEL" "the weekly run" weekly_run.sh --install
  # Idempotent: an agent already loaded is unloaded first, so the new schedule takes effect. The plist is written
  # only once that is done, so a --force that gives up on the run leaves the old one as it was.
  remove_old_agent
  unload_agent "$LABEL" weekly_run.sh --install
  mv "$PLIST.tmp" "$PLIST"
  load_agent "$PLIST" weekly_run.sh
  echo "installed $PLIST: every $S_weekday at $S_time; launchd output in $DATA_DIR/logs/weekly_launchd.log"
  exit 0
fi
if [[ $MODE == uninstall ]]; then
  # The plist goes first, so the agent is gone (launchd loads no plist at the next login) whatever happens to the
  # stop of a run still going.
  if [[ -f "$PLIST" ]]; then rm "$PLIST"; echo "removed $PLIST"; else echo "not installed: no $PLIST"; fi
  unload_agent "$LABEL" weekly_run.sh --uninstall
  remove_old_agent
  exit 0
fi

LOG="$DATA_DIR/weekly_run.log"
AUTO_LOG="$DATA_DIR/auto_run.log"
ZOTERO_URL="$S_zotero_api/items/top?format=json&limit=1"
STATE=""

# The log first, then the terminal: a terminal gone with a SIGHUP must not keep the line from the log.
say() {
  local line
  line="$(date '+%Y-%m-%d %H:%M:%S') $*"
  if [[ $MODE == now ]]; then mkdir -p "$DATA_DIR"; echo "$line" >> "$LOG"; fi
  if to_terminal "$line"; then echo "$line" 2>/dev/null || true; fi
}

# Records a step's result for the report: status ok, skipped, stopped, partial or failed, and why; $4 the exit code
# of a step that broke, which fails the run and is named in its end line.
record() {
  local step="$1" status="$2" why="${3:-}" code="${4:-}"
  printf 'step_%s=%s\nwhy_%s=%s\n' "$step" "$status" "$step" "${why//$'\n'/ }" >> "$STATE"
  [[ -z "$code" ]] || printf 'code_%s=%s\n' "$step" "$code" >> "$STATE"
  # The step has its result: a signal from here on stops the next one.
  [[ "$step" != "${CURRENT_STEP:-}" ]] || { CURRENT_STEP=""; STEP_FROM=""; }
  say "$step: $status${why:+ ($why)}"
}

# The library lock, the one every step of this run takes: free, held, or
# stale (its process is gone; zotwise removes a stale lock itself, so the run need not wait for one). A live
# ingest.lock from a run started before the two locks counts as held. Sets L_state, L_holder and
# L_name. Plain bash, as it is polled.
lock_state() {
  L_holder="" L_state=free L_name="library lock"
  local f
  for f in library.lock ingest.lock; do
    [[ -f "$DATA_DIR/$f" ]] || continue
    L_holder="$(head -n 1 "$DATA_DIR/$f" 2>/dev/null || true)"
    if [[ "$L_holder" =~ ^pid\ ([0-9]+)\  ]] && ! kill -0 "${BASH_REMATCH[1]}" 2>/dev/null; then
      L_state=stale
      continue
    fi
    L_state=held
    [[ $f == ingest.lock ]] && L_name="old ingest lock"
    return 0
  done
  return 0
}

# A step on the subscription route runs within the usage caps; one whose route
# key is batch_api runs within api_usd_cap_per_run instead (auto_run.sh refuses the usage caps there).
# Each step passes its own task's caps ($2: ingest, summaries or equations), not one pair for the whole run.
caps_for() {
  local five weekly wait
  five="S_${2}_five" weekly="S_${2}_weekly" wait="S_${2}_wait"
  if [[ "$1" == batch_api ]]; then CAPS=(--usd-total "$S_api_usd_cap"); else
    CAPS=(--five-hour-max "${!five}" --weekly-max "${!weekly}" --max-wait "${!wait}"); fi
}
# One step's caps and their sources, as the dry run prints them.
caps_line() {
  local f="S_${1}_five" ff="S_${1}_five_from" w="S_${1}_weekly" wf="S_${1}_weekly_from" m="S_${1}_wait" mf="S_${1}_wait_from"
  echo "5-hour max ${!f}% (${!ff}), weekly max ${!w}% (${!wf}), max wait ${!m} h (${!mf})"
}
# Waits for the library lock, every LOCK_POLL seconds up to LOCK_WAIT; false with LW_WHY when it is still held.
lock_wait() {
  local waited=0
  LW_WHY=""
  while :; do
    lock_state
    [[ $L_state == held ]] || return 0
    if [[ $waited -ge $LOCK_WAIT ]]; then LW_WHY="$L_name still held after 2 hours ($L_holder)"; return 1; fi
    say "wait: the $L_name is held ($L_holder); waited $(( waited / 60 )) of 120 minutes"
    pause "$LOCK_POLL"
    waited=$(( waited + LOCK_POLL ))
  done
}
# Before consolidate, its own caps ([usage.consolidate]) through auto_usage.py decide, as auto_run.sh
# reads them: 5-hour at or over its cap waits until the reset plus 2 minutes (no lock is held while waiting), at most
# max_wait_hours in all, then reads again; weekly at or over its cap, or a wait past the max, skips it. Sets
# CW_WHY when consolidate does not run, and CW_LOCK=1 when that is a lock still held 2 hours after the wait: due
# work blocked, so a stop, not a skip. $1 dry: say what would happen, never sleep.
consolidate_usage() {
  CW_WHY="" CW_PLAN="under its caps" CW_LOCK=0
  local waited=0 left
  while :; do
    left="$(awk -v h="$S_consolidate_wait" -v w="$waited" 'BEGIN { x = h - w / 3600; print (x < 0 ? 0 : x) }')"
    D_action="" D_reason="" D_wait=0 D_message=""
    read_into D_ "${USAGE_HELPER[@]}" decide --five-hour-max "$S_consolidate_five" \
      --weekly-max "$S_consolidate_weekly" --max-wait "$left"
    case "$D_action" in
      run)
        # After a wait, a lock another run took meanwhile is waited for as at the start.
        if [[ $waited -gt 0 ]] && ! lock_wait; then CW_WHY="$LW_WHY"; CW_PLAN="skip ($CW_WHY)"; CW_LOCK=1; fi
        return 0 ;;
      wait)
        if [[ "${1:-}" == dry ]]; then CW_PLAN="wait ${D_wait} s (${D_message}), then run"; return 0; fi
        say "consolidate: wait ${D_wait} s (pid $$): ${D_message}"
        pause "$D_wait"
        waited=$(( waited + D_wait )) ;;
      *)
        if [[ "$D_reason" == max_wait ]]; then CW_WHY="usage: ${D_message} (max_wait_hours of [usage.consolidate])"
        else CW_WHY="usage: ${D_message}"; fi
        CW_PLAN="skip ($CW_WHY)"
        return 0 ;;
    esac
  done
}

S_extract_route="${S_extract_route:-subscription}" S_summary_route="${S_summary_route:-subscription}"
S_equations_route="${S_equations_route:-subscription}" S_add_collection="${S_add_collection:-}"

if [[ $MODE == dry ]]; then
  lock_state
  # Preset, so a helper that prints nothing leaves them unknown instead of ending the check under set -u.
  U_five="?" U_weekly="?"
  G_consolidate_new=0 G_consolidate_new_error="" G_summaries_due=0 G_summaries_due_error="" G_equations_due=0
  G_equations_due_error=""
  read_into U_ "${HELPER[@]}" usage
  read_into G_ "${HELPER[@]}" gates
  echo "DRY RUN: nothing runs and nothing is written."
  echo "schedule:      every $S_weekday at $S_time ($([[ -f "$PLIST" ]] && echo installed || echo not installed))"
  echo "usage now:     5-hour ${U_five}%, weekly ${U_weekly}%"
  # One line when every step runs under the same caps, as they do unless config.toml sets a step's own.
  if [[ "$(caps_line ingest)" == "$(caps_line consolidate)" && "$(caps_line ingest)" == "$(caps_line summaries)" \
        && "$(caps_line ingest)" == "$(caps_line equations)" ]]; then
    echo "caps:          every step: $(caps_line ingest)"
  else
    for step in ingest consolidate summaries equations; do printf 'caps %-12s %s\n' "$step:" "$(caps_line "$step")"; done
  fi
  echo "library lock:  $L_state${L_holder:+ ($L_holder)}$([[ $L_state == held ]] && echo "; would wait up to 2 h")"
  if WHY="$(claude_check)"; then echo "claude:        logged in"; else echo "claude:        $WHY; would stop"; fi
  if zotero_up; then echo "Zotero:        up"; else echo "Zotero:        not answering; would open Zotero and wait up to $ZOTERO_WAIT seconds"; fi
  if [[ -n "$S_add_collection" ]]; then
    echo "add ticked:    would run zotwise discovery add-ticked --lock-wait $ADD_LOCK_WAIT (papers ticked in the Discovery notes go to Zotero, into the collection '$S_add_collection'; one Crossref request per added paper)"
  else
    echo "add ticked:    skipped (discovery_add_collection is empty)"
  fi
  caps_for "$S_extract_route" ingest
  echo "ingest:        would run auto_run.sh ${CAPS[*]} --total $S_max_papers ingest (route $S_extract_route)"
  consolidate_usage dry
  echo "consolidate:   $G_consolidate_new new concept names${G_consolidate_new_error:+ (cannot read: $G_consolidate_new_error)}; would $([[ $G_consolidate_new -gt 0 ]] && echo "run zotwise consolidate" || echo skip) (read again after ingest); usage now: $CW_PLAN"
  echo "merges render: would run zotwise all right after consolidate when it applied a merge and a later model step can run"
  echo "summaries:     $G_summaries_due concepts due${G_summaries_due_error:+ (cannot read: $G_summaries_due_error)}; would $([[ $G_summaries_due -gt 0 ]] && echo "run auto_run.sh ... --batch 40 summaries --no-render" || echo skip) (read again after consolidate)"
  echo "equations:     $G_equations_due null equations due${G_equations_due_error:+ (cannot read: $G_equations_due_error)}; would $([[ $G_equations_due -gt 0 ]] && echo "run auto_run.sh ... --batch 80 equations fill --no-render" || echo skip)"
  echo "fallback:      ingest $S_fallback_ingest; consolidate $S_fallback_consolidate; summaries $S_fallback_summaries; equations $S_fallback_equations (refusal fallback lists)"
  K_configured=0 K_stale=0
  read_into K_ "${HELPER[@]}" check-gate --since "$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  if [[ $K_configured -ne 1 ]]; then
    echo "check:         skipped: the check thresholds are not set yet"
  elif [[ $K_stale -eq 1 ]]; then
    # What the real step would meet: `check --items` refuses on stored results decided under other thresholds.
    echo "check:         would run zotwise check --items <this run's new extractions>, which would be refused: the thresholds or match rules changed since the stored results; run a full \`zotwise check\` first"
  else
    echo "check:         would run zotwise check --items <this run's new extractions>"
  fi
  echo "render:        would run zotwise all"
  echo "report:        would write the note in runs_dir and a notification"
  exit 0
fi

# Typed in a terminal, --now checks the usage caps of its first model step before anything, as the app's start
# does, and stops there with nothing written. launchd's run has no terminal: it starts, and each step checks its own.
if [[ $MODE == now ]] && [[ -t 0 || -n "${WEEKLY_RUN_TERMINAL:-}" ]]; then
  C_stop=""
  read_into C_ "${HELPER[@]}" start-cap
  if [[ -n "$C_stop" ]]; then
    echo "weekly_run.sh: not started: $C_stop (the caps of its first step, ingest; each step checks its own)" >&2
    exit 3
  fi
fi
# After the cap check, so a run that stops there has created nothing.
mkdir -p "$DATA_DIR"

STATE="$(mktemp "${TMPDIR:-/tmp}/weekly_run_state.XXXXXX")"
CHECK_SAID=""
# What the report helper prints (step 7), kept in a file so a signal during it can wait for it and still read it.
REPORT_OUT="$(mktemp "${TMPDIR:-/tmp}/weekly_run_report.XXXXXX")"
# The auto_run.log lines of this run's own steps, copied aside by auto_run.sh (which it hands on to the steps): the
# log is shared with batches started by hand, and the report tells this run's batches from theirs by the copy.
AUTO_COPY="$(mktemp "${TMPDIR:-/tmp}/weekly_run_auto.XXXXXX")"
rm -f "$AUTO_COPY"
export AUTO_RUN_ALSO_LOG="$AUTO_COPY"
trap 'rm -f "$STATE" "$REPORT_OUT" "$AUTO_COPY" ${CHECK_SAID:+"$CHECK_SAID"}' EXIT

# The step under way, recorded as stopped when a signal ends the run; empty between steps. REPORTING: step 7 began.
CURRENT_STEP=""
# The auto_run.log line the model step under way started at; empty outside ingest, summaries and equations.
STEP_FROM=""
REPORTING=0
# How far step 7 got: 1 the report is being written, 2 its lines are in the log, 3 the notification was shown.
REPORT_STAGE=0
begin() { CURRENT_STEP="$1"; }
# The first step with no result yet, the one a signal between two steps stopped.
next_step() {
  local s
  for s in preconditions add_ticked ingest consolidate summaries equations check render; do
    grep -q "^step_$s=" "$STATE" || { echo "$s"; return 0; }
  done
}
# Seconds the step's command gets to end after the signal is passed on, so the note counts what it finished; the
# end line is written before, and launchd's 60 seconds bound the whole.
CHILD_GRACE=30
# The why of the step a signal stopped, naming where such a signal comes from. weekly_note.py reads a why that starts
# "stopped by SIG" or "stopped by Ctrl-C" as a stop by a signal.
stop_why() {   # $1 the signal's name without SIG
  case "$1" in
    TERM) echo "stopped by SIGTERM (a Stop from the app, a restart or logout, or the job was unloaded)" ;;
    INT) echo "stopped by Ctrl-C" ;;
    *) echo "stopped by SIG$1 (its terminal was closed)" ;;
  esac
}
# SIGTERM (launchd unloading the job, a logout or a restart, the app's Stop), SIGHUP or SIGINT: the end line first,
# the part that must survive a short grace, then the step under way recorded as stopped, the run log line, the note
# and the notification. No further step starts.
on_signal() {   # $1 the signal's name without SIG, $2 the exit code
  # A restart sends every process a signal, so a second one may follow: it must not cut this short.
  trap '' TERM HUP INT PIPE
  [[ $REPORTING -eq 0 ]] || during_note "$1"
  local sig="SIG$1" step="$CURRENT_STEP" child from="$STEP_FROM"
  child="$(child_pid)"
  end_pause
  pass_on "$1"
  say "end: stopped ($sig)"
  [[ -n "$step" ]] || step="$(next_step)"
  [[ -z "$step" ]] || record "$step" stopped "$(stop_why "$1")"
  echo "signal=$sig" >> "$STATE"
  [[ -z "$child" ]] || wait_children "$CHILD_GRACE" "$child" || true
  # The stopped step's auto_run.log lines, its result line included, are this run's: without them the note
  # would count its finished batches as hand runs.
  [[ -z "$from" || -z "$step" ]] || record_span "$step" "$from"
  report
  exit "$2"
}
# A signal during step 7: every step already had its result, so the run counts as it stands, stopped during the
# note, and nothing needs running again (no step is recorded stopped, and no screen suggests --now). The report
# under way is not told (it ignores the signal) but waited for; the note then gets a line saying so, and the
# notification too unless it was already shown. The end line is the run's outcome with the stop after it.
during_note() {   # $1 the signal's name without SIG
  local sig="SIG$1" child
  child="$(child_pid)"
  [[ -z "$child" ]] || wait_children "$CHILD_GRACE" "$child" || true
  [[ $REPORT_STAGE -ge 2 ]] || read_report
  read_into N_ "${HELPER[@]}" during-note --note "$N_note" --signal "$sig" --notification "$N_notification"
  [[ $REPORT_STAGE -ge 2 ]] || say "note: $N_note"
  if [[ $REPORT_STAGE -lt 3 ]]; then
    say "notification: $N_notification"
    notify_report
  fi
  say "end: $N_end; stopped during the note by $sig"
  [[ $N_outcome == completed ]] && exit 0
  exit 1
}
# Step 7: the note and the notification, whatever happened (a stop by a signal included, through on_signal).
# Preset, so a report that prints nothing still notifies and ends the run as failed instead of stopping it under
# set -u. The helper runs in the background (run_child), so a signal during it is acted on at once.
report() {
  REPORTING=1
  REPORT_STAGE=1
  N_note="none written" N_notification="Scheduled ingest: the report could not be read; see weekly_run.log" N_outcome=failed
  N_end=failed
  run_child write_report
  read_report
  say "note: $N_note"
  say "notification: $N_notification"
  REPORT_STAGE=2
  notify_report
}
# The job's own redirection (exec, so the job is the helper itself): one around run_child would take a trap's lines
# too.
write_report() { exec "${HELPER[@]}" report --state "$STATE" > "$REPORT_OUT"; }
read_report() { read_into N_ cat "$REPORT_OUT"; }
notify_report() {
  # Counted as shown before it is: a signal while it shows must not show a second one.
  REPORT_STAGE=3
  TEXT="${N_notification//\\/}"
  TEXT="${TEXT//\"/\'}"
  osascript -e "display notification \"$TEXT\" with title \"Literature vault\"" >/dev/null 2>&1 \
    || say "the notification could not be shown (osascript failed); the note has the detail"
}

STARTED="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
echo "started=$STARTED" >> "$STATE"
# The lines of weekly_run.log before this run: the report reads the previous run's block from them, to say when it
# ended with no end line (a run killed with no time for one).
echo "log_from=$( [[ -f "$LOG" ]] && wc -l < "$LOG" | tr -d ' ' || echo 0)" >> "$STATE"
# Says this run records its steps' auto_run.log lines (autospan_*), so none recorded means none ran.
echo "autospans=1" >> "$STATE"
echo "autocopy=$AUTO_COPY" >> "$STATE"
# Preset: a usage reading that prints nothing is unknown, not the end of the run under set -u.
U_five="?" U_weekly="?" U_at=""
read_into U_ "${HELPER[@]}" usage
printf 'usage_before_five=%s\nusage_before_weekly=%s\nusage_before_at=%s\n' "$U_five" "$U_weekly" "$U_at" >> "$STATE"
# The process id last, so status can tell a run still going from one that died with no end line.
say "start: weekly run (max papers ${S_max_papers}; caps per step: ingest $(caps_line ingest); consolidate $(caps_line consolidate); summaries $(caps_line summaries); equations $(caps_line equations)); usage 5-hour ${U_five}%, weekly ${U_weekly}%; pid $$"
# From the start line on, a signal ends the run with an end line, a note and a notification.
trap 'on_signal TERM 143' TERM
trap 'on_signal HUP 129' HUP
trap 'on_signal INT 130' INT

# Step 1: preconditions. A failed one ends the run with the note and the notification.
begin preconditions
PRE_WHY=""
lock_wait || PRE_WHY="$LW_WHY"
if [[ -z "$PRE_WHY" ]]; then
  PRE_WHY="$(claude_check)" && PRE_WHY=""
fi
if [[ -z "$PRE_WHY" ]] && ! zotero_ensure; then
  PRE_WHY="$ZOTERO_WHY"
fi
# MODEL_STOP: a step stopped or failed, so the later model steps are skipped. HARD_STOP: it stopped for a reason
# other than subscription usage (the weekly cap, a 5-hour limit past max_wait_hours, a usage limit, consolidate's
# exit 3), or failed; a step on the Batch API route reads no subscription usage, so only that skips it. STOP_WHY:
# the first stop, named in the note's line of a Batch API step that ran after it; STOP_WORD: stopped or failed, as
# the skipped steps say it.
MODEL_STOP=0
HARD_STOP=0
STOP_WHY=""
STOP_WORD=stopped
stopped_here() {   # $1 the step that stopped or failed
  MODEL_STOP=1
  [[ ${R_cap:-0} == 1 ]] || HARD_STOP=1
  if [[ -z "$STOP_WHY" ]]; then
    [[ -z "${R_code:-}" ]] || STOP_WORD=failed
    STOP_WHY="$1 $STOP_WORD: $R_why"
  fi
}
# The steps whose results stop the later model steps: a stop, a partial consolidate, or a failure.
stops_run() { [[ $R_status == stopped || $R_status == partial || $R_status == failed ]]; }
# The why of a Batch API step that ran though an earlier step stopped on subscription usage, so the note says both.
after_stop() { if [[ $MODEL_STOP -eq 1 ]]; then echo "$1; on the Batch API route after $STOP_WHY"; else echo "$1"; fi; }
if [[ -n "$PRE_WHY" ]]; then
  record preconditions stopped "$PRE_WHY"
  MODEL_STOP=1 HARD_STOP=1
else
  record preconditions ok
fi

# Papers ticked in the Discovery notes go to Zotero first, so this week's ingest sees them. Zotero answers once the
# preconditions pass; a failure here stops nothing (the ticks wait for the next run).
if [[ -z "$PRE_WHY" ]]; then
  begin add_ticked
  # Its output is left alone (live line, colour, --quiet): the note's counts come from the command's own run log,
  # which keeps its result line whatever reached the terminal, and counts what the store cannot.
  run_child "${ZOTWISE[@]}" discovery add-ticked --lock-wait "$ADD_LOCK_WAIT" ${OUT_FLAG[@]+"${OUT_FLAG[@]}"}
  step_result "${HELPER[@]}" add-step --code "$CODE" --since "$STARTED"
  record add_ticked "$R_status" "$R_why"
else
  record add_ticked skipped "a precondition failed"
fi

auto_lines() { if [[ -f "$AUTO_LOG" ]]; then wc -l < "$AUTO_LOG" | tr -d ' '; else echo 0; fi; }
# The auto_run.log lines a step wrote, kept for the note: a batch started by hand outside them is not this run's.
record_span() { printf 'autospan_%s=%s,%s\n' "$1" "$2" "$(auto_lines)" >> "$STATE"; }
skip_reason() { if [[ -n "$PRE_WHY" ]]; then echo "a precondition failed"; else echo "an earlier step $STOP_WORD"; fi; }

# Step 2: ingest, within the caps of auto_run.sh.
if [[ $MODEL_STOP -eq 1 ]]; then
  record ingest skipped "$(skip_reason)"
else
  begin ingest
  FROM="$(auto_lines)"
  STEP_FROM="$FROM"
  caps_for "$S_extract_route" ingest
  run_child "${AUTO_RUN[@]}" ${OUT_FLAG[@]+"${OUT_FLAG[@]}"} "${CAPS[@]}" --total "$S_max_papers" ingest
  step_result "${HELPER[@]}" auto-step --code "$CODE" --from-line "$FROM"
  record_span ingest "$FROM"
  record ingest "$R_status" "$R_why" "$R_code"
  stops_run && stopped_here ingest
fi

# Steps 3 and 4 run only when due, and are skipped when the weekly cap is already reached.
# $5 the step's route: a step on batch_api reads no subscription usage (as auto_run.sh); its dollar cap applies,
# and it runs after any earlier stop on subscription usage.
# A gate that cannot be read (a bug in its planner) records its step as stopped, so the run fails and the note
# names the error instead of the step being skipped quietly every week; it does not set MODEL_STOP, so the
# other steps still run.
gate() {   # $1 the gate's count, $2 its read error, $3 what none means, $4 the step (its weekly cap); sets GATE_WHY, GATE_STATUS
  GATE_WHY="" GATE_STATUS=skipped
  if [[ $MODEL_STOP -eq 1 ]] && ! [[ "${5:-subscription}" == batch_api && $HARD_STOP -eq 0 ]]; then
    GATE_WHY="$(skip_reason)"; return; fi
  if [[ -n "$2" ]]; then GATE_WHY="cannot tell whether it is due: $2" GATE_STATUS=stopped; return; fi
  if [[ "$1" -eq 0 ]]; then GATE_WHY="$3"; return; fi
  [[ "${5:-subscription}" == batch_api ]] && return
  U_weekly_cap=0 U_message=""
  read_into U_ "${HELPER[@]}" usage --task "$4"
  if [[ "$U_weekly_cap" -eq 1 ]]; then GATE_WHY="$U_message"; fi
}

# Whether summaries or equations could still run: nothing stopped, or only subscription usage did and one of them is
# on the Batch API route (as gate decides).
later_step_can_run() {
  [[ $MODEL_STOP -eq 1 ]] || return 0
  [[ $HARD_STOP -eq 0 && ( "$S_summary_route" == batch_api || "$S_equations_route" == batch_api ) ]]
}
# The render after applied merges. A failure stops nothing: summaries work from the older index and the last step
# renders again; the note's consolidate line names it, beside that step's own result, which stays as it was.
render_merges() {
  local status="$R_status" why="$R_why"
  say "merges render: $R_applied merges applied; running zotwise all before the summaries"
  run_child "${ZOTWISE[@]}" all ${OUT_FLAG[@]+"${OUT_FLAG[@]}"}
  if [[ $CODE -eq 0 ]]; then say "merges render: ok"; return 0; fi
  step_result "${HELPER[@]}" code-step --step all --code "$CODE"
  say "merges render: did not finish ($R_why); going on, the last step renders again"
  # Only the why changes: the last value of a key in the state wins.
  why="${why:+$why; }the merges were not rendered before the summaries: $R_why"
  printf 'step_consolidate=%s\nwhy_consolidate=%s\n' "$status" "$why" >> "$STATE"
}

G_consolidate_new=0 G_consolidate_new_error="" G_summaries_due=0 G_summaries_due_error="" G_equations_due=0
G_equations_due_error=""
[[ $HARD_STOP -eq 1 ]] || read_into G_ "${HELPER[@]}" gates
gate "$G_consolidate_new" "$G_consolidate_new_error" "no new concept names" consolidate
if [[ -z "$GATE_WHY" ]]; then
  begin consolidate
  consolidate_usage
  GATE_WHY="$CW_WHY"
fi
if [[ ${CW_LOCK:-0} -eq 1 ]]; then
  # Another run held the library lock for 2 hours after the wait: the later model steps would meet it too.
  R_why="$GATE_WHY" R_cap=0 R_code=""
  record consolidate stopped "$GATE_WHY"
  stopped_here consolidate
elif [[ -n "$GATE_WHY" ]]; then
  record consolidate "$GATE_STATUS" "$GATE_WHY"
else
  say "consolidate: $G_consolidate_new new concept names; running zotwise consolidate"
  run_child "${ZOTWISE[@]}" consolidate ${OUT_FLAG[@]+"${OUT_FLAG[@]}"}
  step_result "${HELPER[@]}" code-step --step consolidate --code "$CODE" --since "$STARTED"
  record consolidate "$R_status" "$R_why" "$R_code"
  # partial: some parts applied, not all; it stops the model steps as stopped does. Exit 3 marks it a cap stop
  # (R_cap), so a step on the Batch API route still runs; a partial on a refusal or an error stops them all.
  if stops_run; then stopped_here consolidate; fi
  # Applied merges change what is due, and the summaries step reads that from the concept index, which only a render
  # brings up to date. Skipped when no later model step can run: the render at the end covers it.
  if [[ "$R_applied" -gt 0 ]] && later_step_can_run; then render_merges; fi
  [[ $HARD_STOP -eq 1 ]] || read_into G_ "${HELPER[@]}" gates
fi

gate "$G_summaries_due" "$G_summaries_due_error" "nothing due" summaries "$S_summary_route"
if [[ -n "$GATE_WHY" ]]; then
  record summaries "$GATE_STATUS" "$GATE_WHY"
else
  begin summaries
  FROM="$(auto_lines)"
  STEP_FROM="$FROM"
  caps_for "$S_summary_route" summaries
  run_child "${AUTO_RUN[@]}" ${OUT_FLAG[@]+"${OUT_FLAG[@]}"} "${CAPS[@]}" --batch 40 summaries --no-render
  step_result "${HELPER[@]}" auto-step --code "$CODE" --from-line "$FROM"
  record_span summaries "$FROM"
  record summaries "$R_status" "$(after_stop "$R_why")" "$R_code"
  stops_run && stopped_here summaries
fi

# Step 5: fill null equations from page images when any is due.
gate "$G_equations_due" "$G_equations_due_error" "nothing due" equations "$S_equations_route"
if [[ -n "$GATE_WHY" ]]; then
  record equations "$GATE_STATUS" "$GATE_WHY"
else
  begin equations
  FROM="$(auto_lines)"
  STEP_FROM="$FROM"
  caps_for "$S_equations_route" equations
  run_child "${AUTO_RUN[@]}" ${OUT_FLAG[@]+"${OUT_FLAG[@]}"} "${CAPS[@]}" --batch 80 equations fill --no-render
  step_result "${HELPER[@]}" auto-step --code "$CODE" --from-line "$FROM"
  record_span equations "$FROM"
  record equations "$R_status" "$(after_stop "$R_why")" "$R_code"
fi

# Step 5b: check the week's new extractions. Code only, no model; skipped until the
# check thresholds are set, and when a precondition failed (as the render is).
K_configured=0 K_keys=""
read_into K_ "${HELPER[@]}" check-gate --since "$STARTED"
if [[ -n "$PRE_WHY" ]]; then
  record check skipped "a precondition failed"
elif [[ $K_configured -ne 1 ]]; then
  record check skipped "the check thresholds are not set yet"
elif [[ -z "$K_keys" ]]; then
  record check skipped "no new extractions"
else
  begin check
  # Its stderr is kept as well as shown, as it comes: a refusal after a threshold change (exit 1 and one line) is
  # a stop that a full `zotwise check` clears, not a failure. stderr goes through tee and stdout around it (fd 3);
  # the job ends with tee, after the last line is in the file, and pipefail gives the check's own exit code.
  CHECK_SAID="$(mktemp "${TMPDIR:-/tmp}/weekly_run_check.XXXXXX")"
  exec 3>&1
  # Set before the job starts, so a trap that runs before CHILD is set finds the check in the jobs list.
  RUNNING=1
  # shellcheck disable=SC2086  # the keys are one word each
  "${ZOTWISE[@]}" check --items $K_keys ${OUT_FLAG[@]+"${OUT_FLAG[@]}"} <&0 2>&1 1>&3 3>&- \
    | tee "$CHECK_SAID" >&2 3>&- &
  TEE=$!
  # The job's first process, the check, is the one a signal is passed on to.
  CHILD="$(jobs -p | tail -n 1)"
  CODE=0
  wait "$TEE" || CODE=$?
  CHILD=""
  RUNNING=0
  exec 3>&-
  step_result "${HELPER[@]}" code-step --step check --code "$CODE" --said "$CHECK_SAID"
  rm -f "$CHECK_SAID"
  record check "$R_status" "$R_why" "$R_code"
fi

# Step 6: render, whatever stopped before, unless a precondition failed.
if [[ -n "$PRE_WHY" ]]; then
  record render skipped "a precondition failed"
else
  begin render
  run_child "${ZOTWISE[@]}" all ${OUT_FLAG[@]+"${OUT_FLAG[@]}"}
  step_result "${HELPER[@]}" code-step --step all --code "$CODE"
  record render "$R_status" "$R_why" "$R_code"
fi

# Step 7: the note and the notification (report, above), whatever happened.
report
# The run is over: a signal from here on has nothing left to stop.
trap '' TERM HUP INT
say "end: $N_end"
[[ $N_outcome == completed ]] && exit 0
exit 1
