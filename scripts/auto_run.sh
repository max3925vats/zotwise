#!/usr/bin/env bash
# Unattended batches. Runs `zotwise ingest`, `zotwise ingest rerun --older-only`,
# `zotwise discovery backlog triage` and `discovery backfill triage` (handed to scripts/auto_backlog.sh),
# `zotwise ingest rerun --extracted-with MODEL`, `zotwise summaries` or `zotwise equations
# fill` in batches, waits out the 5-hour usage window, and stops at a weekly usage cap. Usage and run log readings come
# from scripts/auto_usage.py (run with `uv run python`), so the decisions are unit-tested in Python.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/auto_run.sh [options] [--] ZOTWISE ARGUMENTS

Runs zotwise ingest, summaries or equations fill in batches within the usage caps, waiting out the
5-hour window, until nothing is left (starts model sessions). The script adds --limit; --dry-run is
refused (use --check). discovery backlog|backfill triage and a trial arm (discovery triage-trial --variant V)
run under scripts/auto_backlog.sh.

Options [default]:
  -H, --five-hour-max PCT   wait at or over this 5-hour percent [the task's cap]
  -W, --weekly-max PCT      stop at or over this weekly percent [the task's cap]
  -U, --usd-total X         --route batch_api: spend at most X dollars across the runs (required there)
  --batch N                 papers per run [10]; for summaries: concepts per batch; use --batch 40
  --total N                 stop after N extracted (summaries: concepts stored) [unlimited]
  --max-wait HOURS          stop instead of waiting longer for a reset [the task's cap]
  --groups FILE             summaries: one run per concept group in FILE
  --start N                 with --groups: begin at group N [1]
  --check                   print the caps, the usage now and what would run; run nothing
  -q, --quiet               the result lines only (done:, stop:); passed on to zotwise
  -v, --verbose             passed on to zotwise
  -h, --help                this help

Examples:
  scripts/auto_run.sh -W 60 ingest -c Chromatography
  scripts/auto_run.sh --batch 40 summaries -m claude-opus-5-6

A lock another run takes while this run waits for the 5-hour window is waited for (every 5 minutes, up to 2
hours) before the next batch; a lock held when no such wait came before stops the run.

A signal (SIGTERM, SIGHUP, Ctrl-C) is passed on to the running zotwise; once it has ended, its result and
`end: stopped (SIGTERM)` go to the log. Backlog, backfill and trial-arm triage write `end: stopped (SIGTERM)`
first, then pass the signal on (scripts/auto_backlog.sh).

Exit: 0 done or weekly cap reached; 1 stopped (a lock another run holds, or exit 3 on the Batch API route,
among them); 2 bad arguments; 143, 129 or 130 stopped by SIGTERM, SIGHUP or SIGINT. Decisions go to
<data_dir>/auto_run.log.
EOF
}

ORIG_ARGS=("$@")
# shellcheck source=scripts/output_flags.sh
source "$(dirname "${BASH_SOURCE[0]}")/output_flags.sh"
# `discovery backlog|backfill triage` runs under scripts/auto_backlog.sh, which
# takes its own options (--usd-total among them). Found by skipping the script's options and their values.
for ((i = 1; i <= $#; i++)); do
  case "${!i}" in
    --five-hour-max|--weekly-max|--batch|--total|--max-wait|--groups|--start|--usd-total|-H|-W|-U) i=$((i + 1)) ;;
    --check|--|-q|--quiet|-v|--verbose) ;;
    discovery) exec bash "$(dirname "${BASH_SOURCE[0]}")/auto_backlog.sh" "$@" ;;
    *) break ;;
  esac
done
# Empty until given: the task's caps from config.toml fill them once the command is known.
FIVE_MAX=""
WEEKLY_MAX=""
BATCH=10
TOTAL=""
MAX_WAIT=""
CHECK=0
GROUP_FILE=""
START=""
USD_TOTAL=""
USAGE_GIVEN=0
LV=()

refuse() { echo "auto_run.sh: $*" >&2; echo "Run scripts/auto_run.sh --help for usage." >&2; exit 2; }
is_number() { [[ "$1" =~ ^[0-9]+([.][0-9]+)?$ ]]; }
is_count() { [[ "$1" =~ ^[1-9][0-9]*$ ]]; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --five-hour-max|-H) [[ $# -ge 2 ]] || refuse "$1 needs a value"; WHY="$(suspicious_value "$1" "$2")"
      [[ -z "$WHY" ]] || refuse "$WHY"; FIVE_MAX="$2"; USAGE_GIVEN=1; shift 2 ;;
    --weekly-max|-W) [[ $# -ge 2 ]] || refuse "$1 needs a value"; WHY="$(suspicious_value "$1" "$2")"
      [[ -z "$WHY" ]] || refuse "$WHY"; WEEKLY_MAX="$2"; USAGE_GIVEN=1; shift 2 ;;
    --usd-total|-U) [[ $# -ge 2 ]] || refuse "$1 needs a value"; WHY="$(suspicious_value "$1" "$2")"
      [[ -z "$WHY" ]] || refuse "$WHY"; USD_TOTAL="$2"; shift 2 ;;
    --batch) [[ $# -ge 2 ]] || refuse "$1 needs a value"; BATCH="$2"; shift 2 ;;
    --total) [[ $# -ge 2 ]] || refuse "$1 needs a value"; TOTAL="$2"; shift 2 ;;
    --max-wait) [[ $# -ge 2 ]] || refuse "$1 needs a value"; MAX_WAIT="$2"; shift 2 ;;
    --groups) [[ $# -ge 2 ]] || refuse "$1 needs a value"; GROUP_FILE="$2"; shift 2 ;;
    --start) [[ $# -ge 2 ]] || refuse "$1 needs a value"; START="$2"; shift 2 ;;
    --check) CHECK=1; shift ;;
    -q|--quiet|-v|--verbose) take_output_flag "$1"; shift ;;
    -h|--help) usage; exit 0 ;;
    --) shift; LV=("$@"); break ;;
    -*) refuse "unknown option $1$(did_you_mean "$1" --five-hour-max --weekly-max --usd-total --batch --total --max-wait --groups --start --check --quiet --verbose --help) (the script's options come before the zotwise arguments)" ;;
    *) LV=("$@"); break ;;
  esac
done

# Everything is checked before anything runs.
check_output_flags
[[ $QUIET -eq 0 || $CHECK -eq 0 ]] || rerun_showing_last_line "${BASH_SOURCE[0]}" ${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}
is_percent() { is_number "$1" && [[ "${1%%.*}" -le 100 ]]; }
[[ -z "$FIVE_MAX" ]] || is_percent "$FIVE_MAX" || refuse "--five-hour-max must be a percent from 0 to 100, got '$FIVE_MAX'"
[[ -z "$WEEKLY_MAX" ]] || is_percent "$WEEKLY_MAX" || refuse "--weekly-max must be a percent from 0 to 100, got '$WEEKLY_MAX'"
[[ -z "$MAX_WAIT" ]] || is_number "$MAX_WAIT" || refuse "--max-wait must be a number of hours, got '$MAX_WAIT'"
is_count "$BATCH" || refuse "--batch must be a whole number of at least 1, got '$BATCH'"
[[ -z "$TOTAL" ]] || is_count "$TOTAL" || refuse "--total must be a whole number of at least 1, got '$TOTAL'"
[[ ${#LV[@]} -gt 0 ]] || refuse "give the zotwise arguments after the options, e.g. ingest"
[[ "${LV[0]}" == "ingest" || "${LV[0]}" == "summaries" || "${LV[0]}" == "equations" ]] || refuse "only 'ingest', 'ingest rerun --older-only', 'ingest rerun --extracted-with', 'summaries' or 'equations fill' can run unattended, got '${LV[0]}'"
# SUMMARIES: a run whose batches are model sessions over a due queue (summaries, equations fill), counted by
# what was stored; KIND names its run log line for the helper.
SUMMARIES=0
KIND=summaries
NOUN=concepts
[[ "${LV[0]}" == "summaries" ]] && SUMMARIES=1
if [[ "${LV[0]}" == "equations" ]]; then
  [[ "${LV[1]:-}" == "fill" ]] || refuse "'equations ${LV[1]:-}' is not a batch command; only 'equations fill' runs unattended"
  for arg in "${LV[@]:2}"; do
    case "$arg" in
      --keys|--keys=*|-k|-k?*|--redo) refuse "do not pass $arg: 'equations fill $arg' is a one-off run, not an unattended one" ;;
    esac
  done
  SUMMARIES=1
  KIND=equations
  NOUN=equations
fi
[[ -z "$START" || -n "$GROUP_FILE" ]] || refuse "--start goes with --groups"
[[ -z "$START" ]] || is_count "$START" || refuse "--start must be a whole number of at least 1, got '$START'"
START="${START:-1}"
if [[ -n "$GROUP_FILE" ]]; then
  [[ $SUMMARIES -eq 1 && $KIND == summaries ]] || refuse "--groups is only for summaries"
  [[ -f "$GROUP_FILE" ]] || refuse "--groups: no such file '$GROUP_FILE'"
fi
if [[ $SUMMARIES -eq 1 ]]; then
  for arg in "${LV[@]:1}"; do
    case "$arg" in
      status) refuse "'summaries status' is not a batch command" ;;
      --all|--concepts|--concepts=*) refuse "do not pass $arg: 'summaries $arg' is a one-off run, not an unattended one" ;;
    esac
  done
else
case "${LV[1]:-}" in
  rerun)
    # The selecting flag may come after others (`rerun --model M --older-only`), so every argument is scanned.
    RERUN_OK=0
    for arg in "${LV[@]:2}"; do
      case "$arg" in --older-only|--extracted-with|--extracted-with=*) RERUN_OK=1 ;; esac
    done
    [[ $RERUN_OK -eq 1 ]] || refuse "'ingest rerun' runs unattended only as 'ingest rerun --older-only' or 'ingest rerun --extracted-with MODEL'" ;;
  status|clear-hold|adopt|reclassify-limits|reclassify-refusals|reclassify-auth) refuse "'ingest ${LV[1]}' is not a batch command" ;;
esac
fi
for arg in "${LV[@]}"; do
  case "$arg" in
    --limit|--limit=*|-l|-l?*) refuse "do not pass --limit: the script sets it from --batch and --total" ;;
    --dry-run|-n) refuse "do not pass --dry-run: use --check to see what would happen" ;;
    # A bundle of the letters that take no value (-nq); `-mclaude-...` or `-cName` is a letter and its value.
    -[nhqv][nhqv]*)
      [[ "$arg" != -*n* ]] || refuse "do not pass --dry-run (-n): use --check to see what would happen" ;;
  esac
done

# macOS: keep the Mac from idle sleep for the whole run (a closed lid still sleeps it). caffeinate watches this
# process rather than running it, so a signal reaches this script and its trap below.
if [[ $CHECK -eq 0 && -z "${AUTO_RUN_CAFFEINATED:-}" && "$(uname)" == "Darwin" ]] && command -v caffeinate >/dev/null; then
  export AUTO_RUN_CAFFEINATED=1
  # In a subshell, so it is no job of this script and a signal passed on to zotwise never reaches it.
  ( caffeinate -i -w "$$" >/dev/null 2>&1 & )
fi

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HELPER=(uv run --project "$REPO" python "$REPO/scripts/auto_usage.py")
# pause, run_child, pass_on and wait_children: zotwise and the waits run in the background, so a signal is acted on
# at once.
# shellcheck source=scripts/children.sh
source "$REPO/scripts/children.sh"
# A zotwise on PATH (an activated venv, or a test's fake) is used as is; otherwise the project's.
if command -v zotwise >/dev/null; then ZOTWISE=(zotwise); else ZOTWISE=(uv run --project "$REPO" zotwise); fi
# zotwise itself checks the rest of its arguments, as a real batch would get them, before any wait or run: an
# option it does not take is refused now, not after an hour's wait.
if ! PARSED="$("${ZOTWISE[@]}" "${LV[@]}" --limit 1 --parse-only 2>&1)"; then
  refuse "zotwise refuses these arguments: $(printf '%s' "$PARSED" | tail -n 1)"
fi
# Groups file: parsed by the helper, every name resolved by zotwise itself (as --concepts is),
# before any wait or run. An unknown name stops here with its line number.
GROUP_COUNT=0
if [[ -n "$GROUP_FILE" ]]; then
  GROUP_COUNT="$("${HELPER[@]}" groups "$GROUP_FILE" --count)" || refuse "--groups: cannot read '$GROUP_FILE'"
  [[ "$GROUP_COUNT" -gt 0 ]] || refuse "--groups: '$GROUP_FILE' has no concept names"
  [[ "$START" -le "$GROUP_COUNT" ]] || refuse "--start $START is past the last group ($GROUP_COUNT in '$GROUP_FILE')"
  ALL_NAMES=()
  while IFS= read -r name; do ALL_NAMES+=("$name"); done < <("${HELPER[@]}" groups "$GROUP_FILE" --names)
  if ! CHECKED="$("${ZOTWISE[@]}" "${LV[@]}" --concepts ${ALL_NAMES[@]+"${ALL_NAMES[@]}"} --limit 1 --parse-only 2>&1)"; then
    echo "auto_run.sh: --groups: zotwise refuses names in '$GROUP_FILE':" >&2
    printf '%s\n' "$CHECKED" | "${HELPER[@]}" groups "$GROUP_FILE" --problems | sed 's/^/  /' >&2
    exit 2
  fi
fi
G=$START          # the group to run next
CUT=0             # 1 when --total cut the group just run short

# Reads the names of group $G into NAMES.
group_names() {
  NAMES=()
  while IFS= read -r name; do NAMES+=("$name"); done < <("${HELPER[@]}" groups "$GROUP_FILE" --index "$G")
}
# What a stop says in groups mode: where to resume.
resume() { [[ -n "$GROUP_FILE" ]] && printf '; resume with --start %s' "$1"; return 0; }

# The defaults of the three caps are the task's (ingest, summaries or equations), each said with its
# source by --check; a flag given wins and is named as the source.
TASK=ingest
[[ $SUMMARIES -eq 1 ]] && TASK=$KIND
CAPS_OUT="$("${HELPER[@]}" caps --task "$TASK")" || refuse "cannot read the usage caps from config.toml"
while IFS='=' read -r key value; do printf -v "TASKCAP_$key" '%s' "$value"; done <<< "$CAPS_OUT"
FIVE_FROM="--five-hour-max" WEEKLY_FROM="--weekly-max" WAIT_FROM="--max-wait"
[[ -n "$FIVE_MAX" ]] || { FIVE_MAX="$TASKCAP_five_hour_max"; FIVE_FROM="$TASKCAP_five_hour_source"; }
[[ -n "$WEEKLY_MAX" ]] || { WEEKLY_MAX="$TASKCAP_weekly_max"; WEEKLY_FROM="$TASKCAP_weekly_source"; }
[[ -n "$MAX_WAIT" ]] || { MAX_WAIT="$TASKCAP_max_wait_hours"; WAIT_FROM="$TASKCAP_max_wait_source"; }

DATA_DIR="$("${HELPER[@]}" data-dir)"
LOG="$DATA_DIR/auto_run.log"
RUN_LOGS="$DATA_DIR/logs/runs"

# Terminal escape codes (colors) removed, and any stray escape character: auto_run.log is plain text,
# also when a line is copied from a run log.
ESC=$'\x1b'
plain() { printf '%s\n' "$1" | LC_ALL=C sed -E "s/${ESC}\[[0-9;?]*[A-Za-z]//g" | LC_ALL=C tr -d "$ESC"; }

# The log first, then the terminal: a terminal gone with a SIGHUP must not keep the line from the log. With
# AUTO_RUN_ALSO_LOG set (the weekly run sets it for its steps) each line goes to that file too: auto_run.log is shared
# with batches started by hand, and the weekly run reads its own batches from the copy.
say() {
  local line
  line="$(plain "$(date '+%Y-%m-%d %H:%M:%S') $*")"
  if [[ $CHECK -eq 0 ]]; then
    mkdir -p "$DATA_DIR"
    echo "$line" >> "$LOG"
    [[ -z "${AUTO_RUN_ALSO_LOG:-}" ]] || echo "$line" >> "$AUTO_RUN_ALSO_LOG"
  fi
  if to_terminal "$line"; then echo "$line" 2>/dev/null || true; fi
}

# The newest command run log (empty when none), and its last lines said under a stop line.
# Only a log written at or after this batch started counts (as `backlog-result` picks one): the newest log
# may belong to another process, and then there is no output of this batch to name. BATCH_T0 is set per batch.
BATCH_T0=0
newest_run_log() {
  local f mtime
  f="$(ls -t "$RUN_LOGS"/*.log 2>/dev/null | head -n 1 || true)"
  [[ -n "$f" ]] || return 0
  # GNU stat first: on Linux `stat -f` is filesystem status and prints no file time; BSD stat refuses `-c`.
  mtime="$(stat -c %Y "$f" 2>/dev/null || stat -f %m "$f" 2>/dev/null || echo 0)"
  [[ "$mtime" =~ ^[0-9]+$ ]] || mtime=0
  [[ "$mtime" -ge "$BATCH_T0" ]] && echo "$f"
  return 0
}
# How a stop line names the batch's log. The run log is found by time only, so when more than one log was written
# since the batch began another zotwise process wrote one too, and the newest may not be this batch's: the line says
# so and gives the count instead of presenting the newest as certain.
log_ref() {
  local n=0 f mtime
  [[ -n "${RUN_LOG:-}" ]] || { echo "no run log found in $RUN_LOGS"; return 0; }
  for f in "$RUN_LOGS"/*.log; do
    mtime="$(stat -c %Y "$f" 2>/dev/null || stat -f %m "$f" 2>/dev/null || echo 0)"
    [[ "$mtime" =~ ^[0-9]+$ && "$mtime" -ge "$BATCH_T0" ]] && n=$(( n + 1 ))
  done
  if [[ $n -gt 1 ]]; then
    echo "$RUN_LOG (the newest of $n logs written since this batch began; another zotwise run may have written it, so look at the others in $RUN_LOGS)"
  else
    echo "$RUN_LOG"
  fi
}
last_lines() {
  [[ -n "$1" ]] || return 0
  say "its last lines:"
  tail -n 15 "$1" | while IFS= read -r line; do say "  | $line"; done
}

# Reads the helper's key=value lines into READ_<key> variables.
read_usage() {
  local key value
  READ_five_hour_pct="" READ_five_hour_resets="" READ_weekly_pct="" READ_weekly_resets="" READ_status=""
  READ_log="" READ_action="" READ_reason="" READ_wait="" READ_message=""
  while IFS='=' read -r key value; do
    printf -v "READ_$key" '%s' "$value"
  done < <("${HELPER[@]}" decide --five-hour-max "$FIVE_MAX" --weekly-max "$WEEKLY_MAX" --max-wait "$MAX_WAIT")
}

# zotwise reads usage before each session start and starts none at or over
# these, so a run with several sessions at once never starts one into a known limit.
THRESH=(--five-hour-max "$FIVE_MAX" --weekly-max "$WEEKLY_MAX")
WORKERS="$("${HELPER[@]}" workers "${LV[@]}")"
WORKERS="${WORKERS#workers=}"
# The route: the zotwise arguments' --route, else the command's config key.
# The helper says why it refused (a bad --route, or a config it cannot read) in its last line, after any warning
# uv printed first: that line is the refusal, not a guess about the cause.
ROUTE_ERR="$(mktemp)"
ROUTE="$("${HELPER[@]}" route --kind "$([[ $SUMMARIES -eq 1 ]] && echo "$KIND" || echo run)" "${LV[@]}" 2> "$ROUTE_ERR")" \
  || { ROUTE_MSG="$(grep -v '^[[:space:]]*$' "$ROUTE_ERR" | tail -n 1)"; rm -f "$ROUTE_ERR"; refuse "${ROUTE_MSG:-the route could not be read}"; }
rm -f "$ROUTE_ERR"
ROUTE="${ROUTE#route=}"
# The command's refusal fallback list (off by default), said by --check.
FALLBACK="$("${HELPER[@]}" fallback "${LV[@]}")"
FALLBACK="${FALLBACK#fallback=}"
SPENT=0
if [[ "$ROUTE" == batch_api ]]; then
  [[ -n "$USD_TOTAL" ]] || refuse "--route batch_api needs --usd-total X (the spend across runs)"
  is_number "$USD_TOTAL" || refuse "--usd-total must be a number, got '$USD_TOTAL'"
  [[ $USAGE_GIVEN -eq 0 ]] || refuse "--five-hour-max and --weekly-max read subscription usage; the Batch API does not use it"
  for arg in "${LV[@]}"; do
    case "$arg" in --usd-total|--usd-total=*) refuse "do not pass --usd-total to zotwise: give the script's --usd-total" ;; esac
  done
  THRESH=()
else
  [[ -z "$USD_TOTAL" ]] || refuse "--usd-total goes with --route batch_api"
fi
# The next run's cap: what is left of --usd-total, at most api_usd_cap_per_run (CAP_action=stop once spent).
cap_next() {
  local key value
  CAP_action="" CAP_cap=""
  while IFS='=' read -r key value; do printf -v "CAP_$key" '%s' "$value"; done \
    < <("${HELPER[@]}" backlog-cap --total "$USD_TOTAL" --spent "$SPENT")
}

if [[ $CHECK -eq 1 && "$ROUTE" == batch_api ]]; then
  cap_next
  echo "route:         batch_api (no subscription usage read; costs money)"
  echo "Batch API:     \$${USD_TOTAL} for this run of the script; next --usd-total ${CAP_cap}"
  [[ -z "$FALLBACK" ]] || echo "refusal fallback: $FALLBACK"
  echo "would run:     ${ZOTWISE[*]} ${LV[*]} --limit $(( TOTAL && TOTAL < BATCH ? TOTAL : BATCH )) --usd-total ${CAP_cap}"
  exit 0
fi
if [[ $CHECK -eq 1 ]]; then
  read_usage
  echo "caps:          ${TASK}: 5-hour max ${FIVE_MAX}% (${FIVE_FROM}), weekly max ${WEEKLY_MAX}% (${WEEKLY_FROM}), max wait ${MAX_WAIT} h (${WAIT_FROM})"
  echo "workers:       ${WORKERS} (sessions at once; zotwise starts none at 5-hour ${FIVE_MAX}% or weekly ${WEEKLY_MAX}%)"
  echo "5-hour window: ${READ_five_hour_pct}% (resets ${READ_five_hour_resets})"
  echo "weekly window: ${READ_weekly_pct}% (resets ${READ_weekly_resets})"
  echo "last status:   ${READ_status}"
  echo "read from:     ${READ_log:-no usage reading found}"
  echo "next:          ${READ_action}: ${READ_message}"
  [[ -z "$FALLBACK" ]] || echo "refusal fallback: $FALLBACK"
  if [[ -n "$GROUP_FILE" ]]; then
    group_names
    echo "would run:     group ${G} of ${GROUP_COUNT}: ${ZOTWISE[*]} ${LV[*]} --concepts ${NAMES[*]+${NAMES[*]}} --limit ${#NAMES[@]}${THRESH[*]+ ${THRESH[*]}}"
  else
    echo "would run:     ${ZOTWISE[*]} ${LV[*]} --limit $(( TOTAL && TOTAL < BATCH ? TOTAL : BATCH ))${THRESH[*]+ ${THRESH[*]}}"
  fi
  exit 0
fi

if [[ -n "$GROUP_FILE" ]]; then
  say "start: ${LV[*]} with groups ${G} to ${GROUP_COUNT} of ${GROUP_FILE} (5-hour max ${FIVE_MAX}%, weekly max ${WEEKLY_MAX}%, total ${TOTAL:-unlimited}, max wait ${MAX_WAIT} h)"
else
  say "start: ${LV[*]} (5-hour max ${FIVE_MAX}%, weekly max ${WEEKLY_MAX}%, batch ${BATCH}, total ${TOTAL:-unlimited}, max wait ${MAX_WAIT} h)"
fi
# SIGTERM, SIGHUP or SIGINT: passed on to the running zotwise, whose own result is logged once it has ended (up
# to 20 seconds; its sessions get 10 to stop), then `end: stopped (SIGTERM)`; nothing more starts.
on_signal() {   # $1 the signal's name without SIG, $2 the exit code
  # A restart sends every process a signal, so a second one may follow: it must not cut this short.
  trap '' TERM HUP INT PIPE
  local sig="SIG$1" child code=0
  child="$(child_pid)"
  end_pause
  pass_on "$1"
  if [[ -n "$child" ]]; then
    if wait_children 20 "$child"; then
      wait "$child" || code=$?
      # bash 4 and later may already have collected a job that ended before this trap ran (a stop sent to the
      # whole group can end it first), and then reports 127 for it: its code is not known.
      local shown="exit ${code}"
      [[ $code -ne 127 ]] || shown="exit unknown"
      # Named as zotwise got it: a command started in the background ignores SIGINT, so pass_on sends SIGTERM.
      say "batch result: ${shown}, zotwise stopped by $([[ $1 == INT ]] && echo "SIGTERM (passed on for SIGINT)" || echo "$sig"); ${DONE:-0} in all"
    else
      say "batch result: zotwise (pid ${child}) still running 20 s after ${sig}; ${DONE:-0} in all"
    fi
  fi
  say "end: stopped (${sig})"
  exit "$2"
}
trap 'on_signal TERM 143' TERM
trap 'on_signal HUP 129' HUP
trap 'on_signal INT 130' INT
DONE=0
AFTER_LIMIT=0
# A wait for the 5-hour window holds no lock: each batch is its own zotwise run. If another run takes a lock during
# that wait, the next batch waits for it (every 5 minutes, up to 2 hours, as the weekly run waits at its start)
# instead of ending the run.
USAGE_WAITED=0
LOCK_WAITED=0
LOCK_WAIT="${AUTO_RUN_LOCK_WAIT:-7200}"
LOCK_POLL=300
while true; do
  if [[ -n "$GROUP_FILE" && $G -gt $GROUP_COUNT ]]; then
    say "done: last group (${GROUP_COUNT}) run; ${DONE} concepts stored ok in all"
    exit 0
  fi
  if [[ "$ROUTE" == batch_api ]]; then
    READ_action=run READ_message="route batch_api"
    cap_next
    if [[ "$CAP_action" == stop ]]; then say "done: --usd-total \$${USD_TOTAL} reached (\$${SPENT} spent); ${DONE} in all"; exit 0; fi
    THRESH=(--usd-total "$CAP_cap")
  else
    read_usage
  fi
  if [[ $AFTER_LIMIT -eq 1 && "$READ_action" == run ]]; then
    # zotwise stopped on a limit (perhaps by its text fallback) but the reading shows none in force: running
    # again would hit it at once, over and over. Stop instead of looping.
    say "stop: zotwise stopped on a usage limit but the usage reading shows none (${READ_message}); not retrying$(resume "$G")"
    exit 1
  fi
  AFTER_LIMIT=0
  case "$READ_action" in
    stop)
      say "stop: ${READ_message}$(resume "$G")"
      [[ "$READ_reason" == weekly ]] && exit 0
      exit 1 ;;
    wait)
      say "wait ${READ_wait} s (pid $$): ${READ_message}"
      pause "$READ_wait"
      USAGE_WAITED=1
      continue ;;
  esac
  LIMIT=$BATCH
  RUN_ARGS=("${LV[@]}")
  if [[ -n "$GROUP_FILE" ]]; then
    # Groups file: --batch is ignored, each group is its own run.
    group_names
    LIMIT=${#NAMES[@]}
    RUN_ARGS=("${LV[@]}" --concepts ${NAMES[@]+"${NAMES[@]}"})
  fi
  if [[ -n "$TOTAL" ]]; then
    LEFT=$(( TOTAL - DONE ))
    if [[ $LEFT -le 0 ]]; then say "done: --total ${TOTAL} reached$(resume $(( CUT ? G - 1 : G )))"; exit 0; fi
    CUT=0
    [[ $LEFT -lt $LIMIT ]] && LIMIT=$LEFT && CUT=1
  fi
  SINCE="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  # One second back, as the backlog helper does, so a log written within the batch's first second still counts.
  BATCH_T0=$(( $(date +%s) - 1 ))
  if [[ -n "$GROUP_FILE" ]]; then
    say "group ${G} of ${GROUP_COUNT}: ${READ_message}; running ${LV[*]} --concepts (${#NAMES[@]} names: ${NAMES[*]+${NAMES[*]}}) --limit ${LIMIT}"
  else
    say "batch: ${READ_message}; running ${LV[*]} --limit ${LIMIT}"
  fi
  # Straight to the terminal, not through a pipe, so zotwise sees one and shows its progress bar and colors.
  # Its full output is in its own run log; auto_run.log keeps only this script's lines.
  run_child "${ZOTWISE[@]}" "${RUN_ARGS[@]}" --limit "$LIMIT" ${THRESH[@]+"${THRESH[@]}"} ${OUT_FLAG[@]+"${OUT_FLAG[@]}"}
  if [[ "$CODE" -ne 5 ]]; then USAGE_WAITED=0 LOCK_WAITED=0; fi
  if [[ "$ROUTE" == batch_api ]]; then
    RS_usd=0
    while IFS='=' read -r key value; do printf -v "RS_$key" '%s' "$value"; done \
      < <("${HELPER[@]}" run-spend --since "$SINCE" --kind "$([[ $SUMMARIES -eq 1 ]] && echo "$KIND" || echo run)")
    SPENT="$(python3 -c "print(round($SPENT + $RS_usd, 4))")"
    say "spend: \$${RS_usd} this run, \$${SPENT} of \$${USD_TOTAL} in all"
  fi
  case "$CODE" in
    0)
      if [[ $SUMMARIES -eq 1 ]]; then
        # A refused batch marks its concepts, which are skipped from then on,
        # so a run with a batch stored or refused shrinks what is left and the next one goes on. A run with no
        # batch is done; one whose batches all failed for another reason would only repeat, so it stops.
        # RUN_fallback, items the refusal fallback stored or marked, is progress too.
        RUN_ok=0 RUN_batches=0 RUN_batches_ok=0 RUN_refused=0 RUN_fallback=0
        while IFS='=' read -r key value; do
          printf -v "RUN_$key" '%s' "$value"
        done < <("${HELPER[@]}" summaries-run --since "$SINCE" --kind "$KIND")
        DONE=$(( DONE + RUN_ok ))
        if [[ -n "$GROUP_FILE" ]]; then
          # Groups file: stored or refused, next group; all failed for another reason, stop.
          if [[ "$RUN_batches" -gt 0 && "$RUN_batches_ok" -eq 0 && "$RUN_refused" -eq 0 && "$RUN_fallback" -eq 0 ]]; then
            RUN_LOG="$(newest_run_log)"
            say "stop: group ${G}: exit 0 but all ${RUN_batches} batches failed (none stored, none refused); its full output: $(log_ref)$(resume "$G")"
            exit 1
          fi
          say "group ${G} result: exit 0, ${RUN_batches} batches: ${RUN_batches_ok} stored ok, ${RUN_refused} refused; ${RUN_ok} concepts stored ok, ${DONE} in all"
          G=$(( G + 1 ))
        elif [[ "$RUN_batches_ok" -gt 0 || "$RUN_refused" -gt 0 || "$RUN_fallback" -gt 0 ]]; then
          say "batch result: exit 0, ${RUN_batches} batches: ${RUN_batches_ok} stored ok (${RUN_ok} ${NOUN}), ${RUN_refused} refused (their ${NOUN} are skipped from now on)$([[ "$RUN_fallback" -gt 0 ]] && echo ", ${RUN_fallback} settled by the refusal fallback"); ${DONE} ${NOUN} in all"
        elif [[ "$RUN_batches" -eq 0 ]]; then
          say "done: exit 0 and no batch run (nothing due, or only ${NOUN} skipped after refusals left); ${DONE} in all"
          exit 0
        else
          RUN_LOG="$(newest_run_log)"
          say "stop: exit 0 but all ${RUN_batches} batches failed (none stored, none refused); its full output: $(log_ref)"
          exit 1
        fi
      else
        OK="$("${HELPER[@]}" ran-ok --since "$SINCE")"
        DONE=$(( DONE + OK ))
        if [[ "$OK" -gt 0 ]]; then
          say "batch result: exit 0, ${OK} extracted ok (${DONE} in all)"
        else
          say "done: exit 0 and nothing extracted (queue empty, or only held or failing papers left); ${DONE} in all"
          exit 0
        fi
      fi ;;
    3)
      if [[ "$ROUTE" == batch_api ]]; then
        # No usage reading changes on the Batch API route, so a rerun would stop the same way at once, over and
        # over, and could spend each time.
        RUN_LOG="$(newest_run_log)"
        say "stop: zotwise exited 3 on the Batch API route (a usage or rate limit); no usage reading changes that, so not retrying; its full output: $(log_ref)$(resume "$G")"
        last_lines "$RUN_LOG"
        exit 1
      fi
      AFTER_LIMIT=1
      if [[ -n "$GROUP_FILE" ]]; then
        say "group ${G} result: exit 3, stopped on a usage limit; reading usage again, then group ${G} again"
      else
        say "batch result: exit 3, stopped on a usage limit; reading usage again"
      fi ;;
    5)
      # A lock held by another process: a command started by hand or a scheduled run. Taken while this run waited
      # for the 5-hour window, it is waited for; otherwise waiting here could block that run's next step, so stop
      # on every route. Nothing of this batch ran either way.
      if [[ $USAGE_WAITED -eq 1 && $LOCK_WAITED -lt $LOCK_WAIT ]]; then
        # The `wait:` form of the weekly script's own lock wait: the screens read it as waiting for a lock.
        say "wait: a lock is held by another zotwise run, taken while this run waited for the 5-hour window; waited $(( LOCK_WAITED / 60 )) of $(( LOCK_WAIT / 60 )) minutes, checking every $(( LOCK_POLL / 60 )) minutes"
        pause "$LOCK_POLL"
        LOCK_WAITED=$(( LOCK_WAITED + LOCK_POLL ))
        continue
      fi
      RUN_LOG="$(newest_run_log)"
      if [[ $USAGE_WAITED -eq 1 ]]; then
        say "stop: the lock another zotwise run took while this run waited is still held after $(( LOCK_WAIT / 3600 )) hours; its full output: $(log_ref)$(resume "$G")"
        last_lines "$RUN_LOG"
        exit 1
      fi
      say "stop: zotwise exited 5, another zotwise run holds a lock (a command started by hand, or a scheduled run); start again once it has finished; its full output: $(log_ref)$(resume "$G")"
      last_lines "$RUN_LOG"
      exit 1 ;;
    *)
      RUN_LOG="$(newest_run_log)"
      # Exit 2 is also an expired or missing claude login; say so first.
      if [[ "$CODE" -eq 2 && -n "$RUN_LOG" ]] && grep -q "claude is not logged in" "$RUN_LOG"; then
        say "stop: zotwise exited 2, claude is not logged in; log in again (claude auth login) and start again"
      fi
      say "stop: zotwise exited ${CODE}; its full output: $(log_ref)$(resume "$G")"
      last_lines "$RUN_LOG"
      exit 1 ;;
  esac
done
