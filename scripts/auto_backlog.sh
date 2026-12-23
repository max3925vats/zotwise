#!/usr/bin/env bash
# Unattended backlog or backfill triage, and the arms of a triage trial.
# scripts/auto_run.sh hands over to this script when its zotwise arguments are `discovery backlog triage ...`,
# `discovery backfill triage ...` or `discovery triage-trial ... --variant V`. Decisions read by
# scripts/auto_usage.py.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/auto_run.sh [options] [--] discovery backlog|backfill triage -r ROUTE [--from D] [--to D]
                           [--fallback batch_api] [--usd-cap X]
       scripts/auto_run.sh [options] [--] discovery triage-trial --sample NAME --variant B|C|D -r subscription
                           [--skill-dir PATH]

Triages the backlog (or backfill) one batch at a time until the window is done or a stop rule fires
(starts model sessions; the Batch API route costs money). A trial arm runs on the subscription only, one batch
at a time, until the arm has judged its whole sample. Gives way to a weekly run in progress, whenever it
started: the batch under way is finished, no other starts until that run has ended (checked every 5 minutes), then
it goes on by itself. --limit and --dry-run are refused (use --check).

Options [default]:
  -H, --five-hour-max PCT   subscription: wait at or over this 5-hour percent [triage cap]
  -W, --weekly-max PCT      subscription: stop at or over this weekly percent [triage cap]
  -U, --usd-total X         batch_api or --fallback batch_api (required): stop once the spend reaches X;
                            zotwise's --usd-cap X beside it caps each batch [api_usd_cap_per_run]
  --batch N                 candidates per run [200]
  --total N                 stop after N triaged [unlimited]
  --max-wait HOURS          subscription: stop instead of waiting longer for a reset [triage cap]
  --check                   print the status, the usage now and what would run; run nothing
  -q, --quiet               the result lines only (done:, stop:); passed on to zotwise
  -v, --verbose             passed on to zotwise
  -h, --help                this help

Examples:
  scripts/auto_run.sh --check discovery backlog triage -r subscription
  scripts/auto_run.sh -U 20 discovery backfill triage -r batch_api
  scripts/auto_run.sh discovery triage-trial --sample redesign-2026-12 --variant B -r subscription

A signal (SIGTERM from the app's Stop, a logout or a restart; SIGHUP; Ctrl-C) ends the run cleanly:
`end: stopped (SIGTERM)` first, then the batch under way is told to stop (zotwise ends its sessions and lets go of
its locks) and given up to 30 seconds, or a wait is ended. What was triaged stays; start the script again to go on.

Exit: 0 done, a total reached or weekly cap; 1 stopped; 2 bad arguments, or not signed in (claude's login or
the Anthropic API key); 143, 129 or 130 stopped by SIGTERM, SIGHUP or SIGINT. Decisions go to
<data_dir>/auto_run.log.
EOF
}

ORIG_ARGS=("$@")
# shellcheck source=scripts/output_flags.sh
source "$(dirname "${BASH_SOURCE[0]}")/output_flags.sh"
# Empty until given: the triage caps from config.toml fill them.
FIVE_MAX=""
WEEKLY_MAX=""
MAX_WAIT=""
BATCH=200
TOTAL=""
USD_TOTAL=""
CHECK=0
USAGE_GIVEN=0
LV=()

refuse() { echo "auto_run.sh: $*" >&2; echo "Run scripts/auto_run.sh --help for usage." >&2; exit 2; }
is_number() { [[ "$1" =~ ^[0-9]+([.][0-9]+)?$ ]]; }
is_count() { [[ "$1" =~ ^[1-9][0-9]*$ ]]; }
is_percent() { is_number "$1" && [[ "${1%%.*}" -le 100 ]]; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --five-hour-max|-H) [[ $# -ge 2 ]] || refuse "$1 needs a value"; WHY="$(suspicious_value "$1" "$2")"
      [[ -z "$WHY" ]] || refuse "$WHY"; FIVE_MAX="$2"; USAGE_GIVEN=1; shift 2 ;;
    --weekly-max|-W) [[ $# -ge 2 ]] || refuse "$1 needs a value"; WHY="$(suspicious_value "$1" "$2")"
      [[ -z "$WHY" ]] || refuse "$WHY"; WEEKLY_MAX="$2"; USAGE_GIVEN=1; shift 2 ;;
    --max-wait) [[ $# -ge 2 ]] || refuse "$1 needs a value"; MAX_WAIT="$2"; shift 2 ;;
    --batch) [[ $# -ge 2 ]] || refuse "$1 needs a value"; BATCH="$2"; shift 2 ;;
    --total) [[ $# -ge 2 ]] || refuse "$1 needs a value"; TOTAL="$2"; shift 2 ;;
    --usd-total|-U) [[ $# -ge 2 ]] || refuse "$1 needs a value"; WHY="$(suspicious_value "$1" "$2")"
      [[ -z "$WHY" ]] || refuse "$WHY"; USD_TOTAL="$2"; shift 2 ;;
    --groups|--start) refuse "$1 is only for summaries" ;;
    --check) CHECK=1; shift ;;
    -q|--quiet|-v|--verbose) take_output_flag "$1"; shift ;;
    -h|--help) usage; exit 0 ;;
    --) shift; LV=("$@"); break ;;
    -*) refuse "unknown option $1$(did_you_mean "$1" --five-hour-max --weekly-max --usd-total --batch --total --max-wait --check --quiet --verbose --help) (the script's options come before the zotwise arguments)" ;;
    *) LV=("$@"); break ;;
  esac
done
check_output_flags
[[ $QUIET -eq 0 || $CHECK -eq 0 ]] || rerun_showing_last_line "${BASH_SOURCE[0]}" ${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}

# FIRST: where the zotwise options begin, after the command words.
FIRST=3
case "${LV[*]:0:3}" in
  "discovery backlog triage") KIND=backlog ;;
  "discovery backfill triage") KIND=backfill ;;
  "discovery triage-trial"*) KIND=trial; FIRST=2 ;;
  *) refuse "auto_backlog.sh runs only 'discovery backlog triage', 'discovery backfill triage' or 'discovery triage-trial --variant V'" ;;
esac
[[ -z "$FIVE_MAX" ]] || is_percent "$FIVE_MAX" || refuse "--five-hour-max must be a percent from 0 to 100, got '$FIVE_MAX'"
[[ -z "$WEEKLY_MAX" ]] || is_percent "$WEEKLY_MAX" || refuse "--weekly-max must be a percent from 0 to 100, got '$WEEKLY_MAX'"
[[ -z "$MAX_WAIT" ]] || is_number "$MAX_WAIT" || refuse "--max-wait must be a number of hours, got '$MAX_WAIT'"
is_count "$BATCH" || refuse "--batch must be a whole number of at least 1, got '$BATCH'"
[[ -z "$TOTAL" ]] || is_count "$TOTAL" || refuse "--total must be a whole number of at least 1, got '$TOTAL'"
[[ -z "$USD_TOTAL" ]] || is_number "$USD_TOTAL" || refuse "--usd-total must be a number of dollars, got '$USD_TOTAL'"
ROUTE=""
FALLBACK=0
VARIANT=0
for ((i = FIRST; i < ${#LV[@]}; i++)); do
  case "${LV[$i]}" in
    --limit|--limit=*|-l|-l?*) refuse "do not pass --limit: the script sets it from --batch and --total" ;;
    --dry-run|-n) refuse "do not pass --dry-run: use --check to see what would happen" ;;
    --batch|--batch=*) refuse "do not pass --batch to zotwise here: give the script's --batch before 'discovery'" ;;
    --route|-r) ROUTE="${LV[$((i + 1))]:-}" ;;
    --route=*) ROUTE="${LV[$i]#--route=}" ;;
    -r?*) ROUTE="${LV[$i]#-r}" ;;
    --fallback|--fallback=*) FALLBACK=1 ;;
    --variant|--variant=*) VARIANT=1 ;;
    --score|--score-ticks|--from-ticks|--left|--ticked) [[ $KIND != trial ]] || refuse "do not pass ${LV[$i]}: only an arm's run goes unattended" ;;
  esac
done
# --usd-cap beside --usd-total is each batch's own cap (the app sends both); the script passes each batch
# min(that cap, what is left of the total) and so takes the flag out of what it hands zotwise.
USER_CAP=""
CAP_GIVEN=0
if [[ -n "$USD_TOTAL" ]]; then
  KEPT=()
  for ((i = 0; i < ${#LV[@]}; i++)); do
    case "${LV[$i]}" in
      --usd-cap) USER_CAP="${LV[$((i + 1))]:-}"; CAP_GIVEN=1; i=$((i + 1)) ;;
      --usd-cap=*) USER_CAP="${LV[$i]#--usd-cap=}"; CAP_GIVEN=1 ;;
      *) KEPT+=("${LV[$i]}") ;;
    esac
  done
  LV=(${KEPT[@]+"${KEPT[@]}"})
  # The flag was taken out above, so zotwise never sees a typo: an empty value is refused here.
  [[ $CAP_GIVEN -eq 0 || -n "$USER_CAP" ]] || refuse "--usd-cap needs a number of dollars"
  [[ -z "$USER_CAP" ]] || is_number "$USER_CAP" || refuse "--usd-cap must be a number of dollars, got '$USER_CAP'"
fi
[[ "$ROUTE" == subscription || "$ROUTE" == batch_api ]] || refuse "--route subscription or --route batch_api is required"
if [[ $KIND == trial ]]; then
  [[ $VARIANT -eq 1 ]] || refuse "triage-trial runs unattended only as an arm: give --variant B, C or D"
  [[ "$ROUTE" == subscription ]] || refuse "a trial arm runs on --route subscription only"
  [[ -z "$USD_TOTAL" && $FALLBACK -eq 0 ]] || refuse "a trial arm runs on the subscription only: no --usd-total or --fallback"
fi
if [[ "$ROUTE" == batch_api ]]; then
  [[ -n "$USD_TOTAL" ]] || refuse "--route batch_api needs --usd-total X (the spend across runs)"
  [[ $USAGE_GIVEN -eq 0 ]] || refuse "--five-hour-max and --weekly-max read subscription usage; the Batch API does not use it"
else
  [[ -z "$USD_TOTAL" || $FALLBACK -eq 1 ]] || refuse "--usd-total with --route subscription needs --fallback batch_api"
  # The fallback sends refused batches to the Batch API, so without a total the loop could spend run after run.
  [[ $FALLBACK -eq 0 || -n "$USD_TOTAL" ]] || refuse "--fallback batch_api needs --usd-total X (it may spend on the Batch API; X is the spend across runs)"
fi
API=0
[[ "$ROUTE" == batch_api || -n "$USD_TOTAL" ]] && API=1

# macOS: keep the Mac from idle sleep for the whole run (a closed lid still sleeps it). caffeinate watches this
# process rather than running it, so a signal reaches this script and its trap below.
if [[ $CHECK -eq 0 && -z "${AUTO_RUN_CAFFEINATED:-}" && "$(uname)" == "Darwin" ]] && command -v caffeinate >/dev/null; then
  export AUTO_RUN_CAFFEINATED=1
  # In a subshell, so it is no job of this script and a signal passed on to zotwise never reaches it.
  ( caffeinate -i -w "$$" >/dev/null 2>&1 & )
fi

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# pause, run_child, pass_on and wait_children: zotwise and the waits run in the background, so a signal is acted on
# at once (bash runs a trap only once a command in the foreground has ended).
# shellcheck source=scripts/children.sh
source "$REPO/scripts/children.sh"
HELPER=(uv run --project "$REPO" python "$REPO/scripts/auto_usage.py")
if command -v zotwise >/dev/null; then ZOTWISE=(zotwise); else ZOTWISE=(uv run --project "$REPO" zotwise); fi
if ! PARSED="$("${ZOTWISE[@]}" "${LV[@]}" --limit 1 --parse-only 2>&1)"; then
  refuse "zotwise refuses these arguments: $(printf '%s' "$PARSED" | tail -n 1)"
fi
# The triage caps as defaults, each with its source; a flag given wins.
CAPS_OUT="$("${HELPER[@]}" caps --task triage)" || refuse "cannot read the usage caps from config.toml"
while IFS='=' read -r key value; do printf -v "TASKCAP_$key" '%s' "$value"; done <<< "$CAPS_OUT"
FIVE_FROM="--five-hour-max" WEEKLY_FROM="--weekly-max" WAIT_FROM="--max-wait"
[[ -n "$FIVE_MAX" ]] || { FIVE_MAX="$TASKCAP_five_hour_max"; FIVE_FROM="$TASKCAP_five_hour_source"; }
[[ -n "$WEEKLY_MAX" ]] || { WEEKLY_MAX="$TASKCAP_weekly_max"; WEEKLY_FROM="$TASKCAP_weekly_source"; }
[[ -n "$MAX_WAIT" ]] || { MAX_WAIT="$TASKCAP_max_wait_hours"; WAIT_FROM="$TASKCAP_max_wait_source"; }
DATA_DIR="$("${HELPER[@]}" data-dir)"
LOG="$DATA_DIR/auto_run.log"
RUN_LOGS="$DATA_DIR/logs/runs"
ESC=$'\x1b'
plain() { printf '%s\n' "$1" | LC_ALL=C sed -E "s/${ESC}\[[0-9;?]*[A-Za-z]//g" | LC_ALL=C tr -d "$ESC"; }
# The log first, then the terminal: a terminal gone with a SIGHUP must not keep the line from the log.
# In the log each line carries this process's id: a weekly run's steps write there while this script finishes a
# batch or gives way, and the readers (src/zotwise/auto_log.py) tell the two apart by it.
say() {
  local line now
  now="$(date '+%Y-%m-%d %H:%M:%S')"
  line="$(plain "$now $*")"
  if [[ $CHECK -eq 0 ]]; then mkdir -p "$DATA_DIR"; echo "$now [pid $$] ${line#"$now "}" >> "$LOG"; fi
  if to_terminal "$line"; then echo "$line" 2>/dev/null || true; fi
}
# key=value lines from the helper into PREFIX_<key> variables.
read_into() {
  local prefix="$1" key value
  shift
  while IFS='=' read -r key value; do printf -v "${prefix}_$key" '%s' "$value"; done < <("${HELPER[@]}" "$@")
}
read_usage() {
  READ_action="" READ_message="" READ_wait="" READ_reason=""
  read_into READ decide --five-hour-max "$FIVE_MAX" --weekly-max "$WEEKLY_MAX" --max-wait "$MAX_WAIT"
}
# Gives way to a weekly run in progress: returns once there is none. One line when the wait starts and one when it
# ends, nothing between. A reading that fails (the helper prints nothing) changes nothing: a wait goes on, and
# with no wait under way the batch starts, as with no weekly run.
HOLD_POLL=300
give_way() {
  local held=0
  while true; do
    WEEK_running="" WEEK_words=""
    read_into WEEK weekly-run
    if [[ "$WEEK_running" == 1 ]]; then
      [[ $held -eq 1 ]] || say "hold (pid $$): ${WEEK_words}; waiting for it to end"
      held=1
    elif [[ $held -eq 0 || "$WEEK_running" == 0 ]]; then
      [[ $held -eq 0 ]] || say "hold over: the weekly run has ended; going on"
      return 0
    fi
    pause "$HOLD_POLL"
  done
}
SPENT=0
cap_next() {
  CAP_action="" CAP_cap="" CAP_left=""
  read_into CAP backlog-cap --total "$USD_TOTAL" --spent "$SPENT" ${USER_CAP:+--per-run "$USER_CAP"}
}

# On the subscription route zotwise reads usage before each session start, so no session starts into a limit.
THRESH=()
[[ "$ROUTE" == subscription ]] && THRESH=(--five-hour-max "$FIVE_MAX" --weekly-max "$WEEKLY_MAX")
WORKERS="$("${HELPER[@]}" workers "${LV[@]}")"
WORKERS="${WORKERS#workers=}"

if [[ $CHECK -eq 1 ]]; then
  if [[ $KIND == trial ]]; then "${ZOTWISE[@]}" "${LV[@]}" --left || true; else "${ZOTWISE[@]}" discovery "$KIND" status || true; fi
  if [[ "$ROUTE" == subscription ]]; then
    echo "caps:          triage: 5-hour max ${FIVE_MAX}% (${FIVE_FROM}), weekly max ${WEEKLY_MAX}% (${WEEKLY_FROM}), max wait ${MAX_WAIT} h (${WAIT_FROM})"
    echo "workers:       ${WORKERS} (sessions at once; zotwise starts none at 5-hour ${FIVE_MAX}% or weekly ${WEEKLY_MAX}%)"
  fi
  if [[ "$ROUTE" == subscription ]]; then read_usage; echo "usage:         ${READ_action}: ${READ_message}"; fi
  if [[ $API -eq 1 ]]; then cap_next; echo "Batch API:     \$${USD_TOTAL} for this run of the script; next --usd-cap ${CAP_cap}"; fi
  WEEK_running="" WEEK_words=""
  read_into WEEK weekly-run
  case "$WEEK_running" in
    1) echo "weekly run:    ${WEEK_words}; would wait for it to end" ;;
    0) echo "weekly run:    none in progress" ;;
    *) echo "weekly run:    could not be read" ;;
  esac
  echo "would run:     ${ZOTWISE[*]} ${LV[*]} --limit $(( TOTAL && TOTAL < BATCH ? TOTAL : BATCH ))${THRESH[*]+ ${THRESH[*]}}"
  exit 0
fi

say "start: ${LV[*]} (batch ${BATCH}, total ${TOTAL:-unlimited}$([[ $API -eq 1 ]] && printf ', usd total %s' "$USD_TOTAL")$([[ $ROUTE == subscription ]] && printf ', 5-hour max %s%%, weekly max %s%%' "$FIVE_MAX" "$WEEKLY_MAX"))"
# Seconds the batch under way gets to end after the signal is passed on (zotwise ends its sessions and lets go of
# its locks).
CHILD_GRACE=30
# SIGTERM (the app's Stop, a logout or a restart), SIGHUP or SIGINT: the end line first, then the signal passed on
# to the zotwise batch under way and up to CHILD_GRACE seconds for it to end, or the wait under way ended. Nothing
# more starts; what was triaged stays, and the batch's own run log has its result.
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
DONE=0
AFTER_LIMIT=0
while true; do
  if [[ -n "$TOTAL" && $DONE -ge $TOTAL ]]; then say "done: --total ${TOTAL} reached"; exit 0; fi
  give_way
  if [[ "$ROUTE" == subscription ]]; then
    read_usage
    if [[ $AFTER_LIMIT -eq 1 && "$READ_action" == run ]]; then
      say "stop: zotwise stopped on a usage limit but the usage reading shows none (${READ_message}); not retrying"
      exit 1
    fi
    case "$READ_action" in
      stop) say "stop: ${READ_message}"; [[ "$READ_reason" == weekly ]] && exit 0; exit 1 ;;
      wait) say "wait ${READ_wait} s (pid $$): ${READ_message}"; pause "$READ_wait"; continue ;;
    esac
  fi
  AFTER_LIMIT=0
  EXTRA=()
  if [[ $API -eq 1 ]]; then
    cap_next
    if [[ "$CAP_action" == stop ]]; then say "done: --usd-total \$${USD_TOTAL} reached (\$${SPENT} spent)"; exit 0; fi
    EXTRA=(--usd-cap "$CAP_cap")
  fi
  LIMIT=$BATCH
  [[ -n "$TOTAL" && $(( TOTAL - DONE )) -lt $LIMIT ]] && LIMIT=$(( TOTAL - DONE ))
  SINCE="$(date '+%s')"
  say "batch: running ${LV[*]} ${EXTRA[*]+${EXTRA[*]}} --limit ${LIMIT}"
  # In the background (run_child), so a signal is acted on at once; CODE is its exit code.
  run_child "${ZOTWISE[@]}" "${LV[@]}" ${EXTRA[@]+"${EXTRA[@]}"} --limit "$LIMIT" ${THRESH[@]+"${THRESH[@]}"} \
    ${OUT_FLAG[@]+"${OUT_FLAG[@]}"}
  # A lock another run holds: nothing of this batch ran (its result line, if any, says only "error"), and waiting
  # here could block that run's next step, so stop as auto_run.sh does.
  if [[ "$CODE" -eq 5 ]]; then
    say "stop: zotwise exited 5, another zotwise run holds a lock (a command started by hand, or a scheduled run); start again once it has finished; see the newest log in ${RUN_LOGS}"
    exit 1
  fi
  RES_found=0 RES_triaged=0 RES_usd_spent=0 RES_exit_reason="" RES_queue_left="" RES_window_status="" RES_waiting_rerank=0
  read_into RES backlog-result --since "$((SINCE - 1))" --kind "$KIND"
  if [[ "$RES_found" -ne 1 ]]; then
    say "stop: zotwise exited ${CODE} with no ${KIND}-triage-result line; see the newest log in ${RUN_LOGS}"
    exit 1
  fi
  DONE=$(( DONE + RES_triaged ))
  SPENT="$(python3 -c "print(round($SPENT + $RES_usd_spent, 4))")"
  say "batch result: exit ${CODE}, ${RES_exit_reason}: triaged ${RES_triaged} (${DONE} in all), \$${RES_usd_spent} (\$${SPENT} in all); queue left ${RES_queue_left}; window ${RES_window_status}"
  case "$RES_exit_reason" in
    done) say "done: $([[ $KIND == trial ]] && echo "the arm has judged its whole sample" || echo "the window is done")"; exit 0 ;;
    # Nothing left scored under the window's version; the rest are scored only under another until a re-rank.
    waiting_rerank) say "done: ${RES_waiting_rerank} waiting for a re-rank; run \`zotwise discovery ${KIND} rank\`, then this again"; exit 0 ;;
    limit) ;;
    cap)
      if [[ "$RES_triaged" -eq 0 ]]; then say "stop: the cap left no room for one request; nothing triaged"; exit 1; fi ;;
    usage_limit)
      [[ "$ROUTE" == subscription ]] || { say "stop: a usage limit on the Batch API route"; exit 1; }
      AFTER_LIMIT=1 ;;
    *)
      # Exit 2 here is not signed in: the arguments passed zotwise's own check before the loop, so it is claude's
      # login or the Anthropic API key (missing or refused). Keep the code, so a caller sees a sign-in to fix.
      if [[ "$CODE" -eq 2 ]]; then
        say "stop: zotwise exited 2, not signed in: log in to claude again (claude auth login), or, on the Batch API, store a new Anthropic API key as the log's error line says; then start again; see the newest log in ${RUN_LOGS}"
        exit 2
      fi
      say "stop: zotwise exited ${CODE} (${RES_exit_reason}); see the newest log in ${RUN_LOGS}"; exit 1 ;;
  esac
done
