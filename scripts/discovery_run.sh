#!/usr/bin/env bash
# The discovery run, on the pattern of scripts/weekly_run.sh: preconditions, `zotwise discovery run`, then a macOS
# notification. Started by a launchd agent (--install) at the day and time of [discovery_run] in config.toml, which
# follow the weekly run when left empty (Sunday 06:00 with the weekly run's defaults).
# Readings and the notification text are in scripts/discovery_report.py (run with `uv run python`), so they are
# unit-tested in Python.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/discovery_run.sh [-n | --collect-only | --nightly | --install | --uninstall
                                 | --install-nightly | --uninstall-nightly [--force]] [--scheduled] [-q | -v]

The discovery run: preconditions, zotwise discovery run (starts model sessions for triage), a notification.
With no option it runs once now and stops at once at a usage cap (exit 1, naming the cap): the papers it
fetched are stored, and `zotwise discovery triage` then `zotwise discovery note` finish it later.

  -n, --dry-run    the preconditions (Zotero probed, never opened), then zotwise discovery run --dry-run: a
                   check that sends one small request to each service and writes nothing
  --collect-only   the preconditions, then zotwise discovery run --collect-only: fetch, store and score, no
                   triage and no note; the weekly window stays where it is
  --nightly        what the nightly agent runs: Zotero opened if closed, then a quiet collect-only run; one
                   line a night, a notification only after two failures in a row (a night where only some
                   feeds failed is partial, not a failure) or a feed failing two runs in a row; nothing
                   when discovery_collect_nightly is false
  --install        write and load the launchd agent at the day and time of [discovery_run] in config.toml
                   (empty keys follow the weekly run: two days before it, at 06:00); install again after
                   changing them, or the weekly run's day while discovery follows it
  --uninstall      remove the agent's plist and unload it
  --install-nightly    write and load the nightly collect agent (com.zotwise.collect) at
                       discovery_collect_time; refused while discovery_collect_nightly is false
  --uninstall-nightly  remove the nightly agent's plist and unload it
  --force          with an install or uninstall: go on while that agent's run is running, which stops it;
                   waits up to 70 seconds for it to end, and exits 1 if it is still going (an install then
                   leaves the old plist as it was)
  --scheduled      how the launchd agent starts it: at the 5-hour cap it waits for the reset (up to
                   max_wait_hours), at the weekly cap it skips triage and still writes the note
  -q, --quiet      the end line only; passed on to zotwise
  -v, --verbose    passed on to zotwise
  -h, --help       this help

Examples:
  scripts/discovery_run.sh -n
  scripts/discovery_run.sh --install

A signal (SIGTERM from launchd, a logout, a restart or the app's Stop; SIGHUP; Ctrl-C) ends the run cleanly:
`end: stopped (SIGTERM)` first, then zotwise is told to stop (it ends its sessions and lets go of its locks) and
given up to 30 seconds. No notification and no note: what it stored stays, and zotwise discovery triage then
zotwise discovery note finish it later. A stopped nightly collect logs `collect: stopped (SIGTERM)` and keeps the
last night's result. An uninstall removes the plist before it stops a run, so the agent is gone whatever happens.

Exit: 0 completed; 1 stopped, failed, or no run row was written; 2 bad arguments; 5 an install or uninstall
refused while that agent's run is running (pass --force to stop it); 143, 129 or 130 stopped by SIGTERM, SIGHUP
or SIGINT.
EOF
}

# shellcheck source=scripts/output_flags.sh
source "$(dirname "${BASH_SOURCE[0]}")/output_flags.sh"
MODE=""
SCHEDULED=""
FORCE=0
for arg in "$@"; do
  take_output_flag "$arg" && continue
  [[ $arg == --scheduled ]] && { SCHEDULED=1; continue; }
  [[ $arg == --force ]] && { FORCE=1; continue; }
  # Help wins wherever it is typed, a mode before it included.
  case "$arg" in -h|--help) usage; exit 0 ;; esac
  [[ -z "$MODE" ]] || { usage >&2; exit 2; }
  case "$arg" in
    --dry-run|-n) MODE=dry ;;
    --collect-only) MODE=collect ;;
    --nightly) MODE=nightly ;;
    --install) MODE=install ;;
    --uninstall) MODE=uninstall ;;
    --install-nightly) MODE=install_nightly ;;
    --uninstall-nightly) MODE=uninstall_nightly ;;
    *) echo "discovery_run.sh: unknown option $arg$(did_you_mean "$arg" --dry-run --collect-only --nightly --install --uninstall --install-nightly --uninstall-nightly --force --scheduled --quiet --verbose --help)" >&2
       exit 2 ;;
  esac
done
MODE="${MODE:-now}"
[[ $FORCE -eq 0 || $MODE == install* || $MODE == uninstall* ]] \
  || { echo "discovery_run.sh: --force goes with --install, --uninstall, --install-nightly or --uninstall-nightly" >&2; exit 2; }
check_output_flags
# An agent installed before --scheduled existed starts the script bare; launchd names it in XPC_SERVICE_NAME.
[[ ${XPC_SERVICE_NAME:-} == com.zotwise.discovery ]] && SCHEDULED=1

# macOS: keep the Mac from idle sleep for the whole run, the lock wait included. caffeinate watches this process
# rather than running it, so this script stays the process launchd starts and signals, and its trap below writes
# the end line.
if [[ $MODE == now && -z "${DISCOVERY_RUN_CAFFEINATED:-}" && "$(uname)" == "Darwin" ]] && command -v caffeinate >/dev/null; then
  export DISCOVERY_RUN_CAFFEINATED=1
  # In a subshell, so it is no job of this script and a signal passed on to zotwise never reaches it.
  ( caffeinate -i -w "$$" >/dev/null 2>&1 & )
fi

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HELPER=(uv run --project "$REPO" python "$REPO/scripts/discovery_report.py")
USAGE_HELPER=(uv run --project "$REPO" python "$REPO/scripts/auto_usage.py")
# A zotwise on PATH (an activated venv, or a test's fake) is used as is; otherwise the project's.
if command -v zotwise >/dev/null; then ZOTWISE=(zotwise); else ZOTWISE=(uv run --project "$REPO" zotwise); fi
LABEL="com.zotwise.discovery"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
# The agent from before the rename: install replaces it and uninstall removes it too, so two never run.
OLD_LABEL=""
OLD_PLIST="$HOME/Library/LaunchAgents/$OLD_LABEL.plist"
remove_old_agent() {
  [[ -n "$OLD_LABEL" ]] || return 0
  launchctl bootout "gui/$UID/$OLD_LABEL" >/dev/null 2>&1 || true
  if [[ -f "$OLD_PLIST" ]]; then rm "$OLD_PLIST"; echo "removed the old agent $OLD_PLIST"; fi
}

NIGHTLY_LABEL="com.zotwise.collect"
NIGHTLY_PLIST="$HOME/Library/LaunchAgents/$NIGHTLY_LABEL.plist"

# Reads a helper's key=value lines into <prefix><key> variables.
read_into() {
  local prefix="$1" key value; shift
  while IFS='=' read -r key value; do printf -v "$prefix$key" '%s' "$value"; done < <("$@")
}

S_data_dir=""
read_into S_ "${HELPER[@]}" settings
[[ -n "$S_data_dir" ]] || { echo "discovery_run.sh: cannot read the settings from config.toml" >&2; exit 1; }
DATA_DIR="$S_data_dir"
LOG_DIR="$DATA_DIR/logs/runs"

# zotero_up, claude_check, zotero_ensure, pause and guard_agent, shared with weekly_run.sh.
# shellcheck source=scripts/preconditions.sh
source "$REPO/scripts/preconditions.sh"

# launchd starts agents with a bare PATH: give it the folders of uv and claude, then the usual ones.
agent_path() {
  local uv_bin claude_bin p
  uv_bin="$(command -v uv || true)"
  claude_bin="$(command -v claude || true)"
  [[ -n "$uv_bin" ]] || { echo "discovery_run.sh: uv is not on PATH; install it first" >&2; return 1; }
  [[ -n "$claude_bin" ]] || { echo "discovery_run.sh: claude is not on PATH; install Claude Code first" >&2; return 1; }
  p="$(dirname "$uv_bin"):$(dirname "$claude_bin"):/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
  printf '%s' "$p" | tr ':' '\n' | awk '!seen[$0]++' | paste -sd: -
}

if [[ $MODE == install_nightly ]]; then
  if [[ $S_collect_nightly != on ]]; then
    echo "discovery_run.sh: discovery_collect_nightly is false in config.toml; set it to true to install the nightly collect" >&2
    exit 1
  fi
  AGENT_PATH="$(agent_path)" || exit 1
  mkdir -p "$(dirname "$NIGHTLY_PLIST")" "$LOG_DIR"
  # The new plist is made aside first (the slow part), so the guard and the unload follow each other at once; it
  # is written only once the agent is unloaded, so a --force that gives up on the run leaves the old one as it was.
  trap 'rm -f "$NIGHTLY_PLIST.tmp"' EXIT
  "${HELPER[@]}" plist --nightly --repo "$REPO" --path "$AGENT_PATH" > "$NIGHTLY_PLIST.tmp"
  # Unloading an agent stops a run it started: refused while one is going, unless --force (as for each below).
  guard_agent "$NIGHTLY_LABEL" "the nightly collect" discovery_run.sh --install-nightly
  unload_agent "$NIGHTLY_LABEL" discovery_run.sh --install-nightly
  mv "$NIGHTLY_PLIST.tmp" "$NIGHTLY_PLIST"
  load_agent "$NIGHTLY_PLIST" discovery_run.sh
  echo "installed $NIGHTLY_PLIST: every night at $S_collect_time; one line a night in $LOG_DIR/collect_launchd.log"
  exit 0
fi
if [[ $MODE == uninstall_nightly ]]; then
  guard_agent "$NIGHTLY_LABEL" "the nightly collect" discovery_run.sh --uninstall-nightly
  # The plist goes first, so the agent is gone (launchd loads no plist at the next login) whatever happens to the
  # stop of a run still going; the same for --uninstall below.
  if [[ -f "$NIGHTLY_PLIST" ]]; then rm "$NIGHTLY_PLIST"; echo "removed $NIGHTLY_PLIST"; else echo "not installed: no $NIGHTLY_PLIST"; fi
  unload_agent "$NIGHTLY_LABEL" discovery_run.sh --uninstall-nightly
  exit 0
fi

if [[ $MODE == install ]]; then
  AGENT_PATH="$(agent_path)" || exit 1
  mkdir -p "$(dirname "$PLIST")" "$LOG_DIR"
  # Made aside, then guard and unload at once, then written: as for the nightly agent above.
  trap 'rm -f "$PLIST.tmp"' EXIT
  "${HELPER[@]}" plist --repo "$REPO" --path "$AGENT_PATH" > "$PLIST.tmp"
  guard_agent "$LABEL" "the discovery run" discovery_run.sh --install
  # Idempotent: an agent already loaded is unloaded first.
  remove_old_agent
  unload_agent "$LABEL" discovery_run.sh --install
  mv "$PLIST.tmp" "$PLIST"
  load_agent "$PLIST" discovery_run.sh
  echo "installed $PLIST: every $S_weekday at $S_time ($S_source); launchd output in $LOG_DIR/discovery_launchd.log"
  exit 0
fi
if [[ $MODE == uninstall ]]; then
  guard_agent "$LABEL" "the discovery run" discovery_run.sh --uninstall
  if [[ -f "$PLIST" ]]; then rm "$PLIST"; echo "removed $PLIST"; else echo "not installed: no $PLIST"; fi
  unload_agent "$LABEL" discovery_run.sh --uninstall
  remove_old_agent
  exit 0
fi

ZOTERO_URL="$S_zotero_api/items/top?format=json&limit=1"
say() {
  local line
  line="$(date '+%Y-%m-%d %H:%M:%S') $*"
  # A terminal gone with a SIGHUP must not end the script before its end line's turn.
  if to_terminal "$line"; then echo "$line" 2>/dev/null || true; fi
}

notify() {
  local text="${1//\\/}"
  text="${text//\"/\'}"
  say "notification: $text"
  osascript -e "display notification \"$text\" with title \"Literature vault\"" >/dev/null 2>&1 \
    || say "the notification could not be shown (osascript failed)"
}

# Seconds zotwise gets to end after the signal is passed on (it ends its sessions and lets go of its locks);
# launchd's 60 seconds bound the whole.
CHILD_GRACE=30
# The line a signal writes first: the run's end line, or the nightly collect's one line a night.
STOP_LINE="end: stopped"
# SIGTERM (launchd unloading the job, a logout or a restart, the app's Stop), SIGHUP or SIGINT: the end line first,
# then the signal passed on to the zotwise command under way and up to CHILD_GRACE seconds for it to end, or the
# Zotero wait ended. No notification and no note: what the run stored stays, `zotwise discovery triage` then
# `zotwise discovery note` finish it later, and status reads it as stopped once zotwise has let go of its lock. The
# nightly collect's state file keeps the last night that ended: a stop is not a failure.
on_signal() {   # $1 the signal's name without SIG, $2 the exit code
  # A restart sends every process a signal, so a second one may follow: it must not cut this short.
  trap '' TERM HUP INT PIPE
  local child
  child="$(child_pid)"
  end_pause
  pass_on "$1"
  say "$STOP_LINE (SIG$1)"
  if [[ -n "$child" ]] && ! wait_children "$CHILD_GRACE" "$child"; then
    say "zotwise (pid $child) still running $CHILD_GRACE s after SIG$1"
  fi
  exit "$2"
}
trap_signals() {
  trap 'on_signal TERM 143' TERM
  trap 'on_signal HUP 129' HUP
  trap 'on_signal INT 130' INT
}

# The nightly collect: quiet, one line a night (launchd sends it to collect_launchd.log), the run's own log in
# data/logs/runs as always. The failures in a row are kept in data/discovery/collect_nightly.txt with the last
# result, which status and the app read; the second failure in a row is the only notification about the night.
# A night where some feeds failed and the others finished is partial: it stored what it fetched and the failed
# feeds are asked again from their own days, so it exits 0 and resets the count. zotwise counts each feed's
# failures in a row itself (nightly and real runs alike); a feed reaching two is one notification of its own.
if [[ $MODE == nightly ]]; then
  STATE="$DATA_DIR/discovery/collect_nightly.txt"
  stamp() { date '+%Y-%m-%d %H:%M:%S'; }
  if [[ $S_collect_nightly != on ]]; then
    echo "$(stamp) collect: off (discovery_collect_nightly is false)"
    exit 0
  fi
  FAILURES=0
  [[ -f "$STATE" ]] && FAILURES="$(sed -n 's/^failures=//p' "$STATE")"
  [[ "$FAILURES" =~ ^[0-9]+$ ]] || FAILURES=0
  CODE=0 RESULT="" PARTIAL=""
  NIGHT_STARTED="$(date -u '+%Y-%m-%dT%H:%M:%S+00:00')"
  STOP_LINE="collect: stopped"
  NIGHT_OUT="$(mktemp "${TMPDIR:-/tmp}/discovery_nightly.XXXXXX")"
  trap 'rm -f "$NIGHT_OUT"' EXIT
  trap_signals
  if ! zotero_ensure >/dev/null; then
    CODE=1 RESULT="stopped: $ZOTERO_WHY"
  else
    # In the background (run_child), so a signal is acted on at once; its output is read once it has ended. The
    # redirection is the job's own (exec, so the job is zotwise itself): one around run_child would take the
    # trap's line too.
    collect_quietly() { exec "${ZOTWISE[@]}" discovery run --collect-only -q > "$NIGHT_OUT" 2>&1; }
    run_child collect_quietly
    RESULT="$(awk 'NF { last = $0 } END { print last }' "$NIGHT_OUT")"
  fi
  if [[ $CODE -eq 0 ]]; then FAILURES=0; else FAILURES=$((FAILURES + 1)); fi
  # The run's last line ends `Feeds: partial (<feeds> failed)` when only some feeds failed (it exits 0 then).
  PARTIAL_RE='Feeds: partial \((.*) failed\)$'
  if [[ $CODE -eq 0 && $RESULT =~ $PARTIAL_RE ]]; then PARTIAL="${BASH_REMATCH[1]}"; fi
  mkdir -p "$(dirname "$STATE")"
  printf 'last=%s\ncode=%s\nfailures=%s\npartial=%s\nresult=%s\n' "$(date -u '+%Y-%m-%dT%H:%M:%S+00:00')" \
    "$CODE" "$FAILURES" "$PARTIAL" "${RESULT//$'\n'/ }" > "$STATE"
  if [[ $CODE -ne 0 ]]; then WORD="failed (exit $CODE)"
  elif [[ -n $PARTIAL ]]; then WORD="partial ($PARTIAL failed)"
  else WORD=ok; fi
  echo "$(stamp) collect: $WORD: $RESULT"
  if [[ $FAILURES -eq 2 ]]; then
    text="Nightly discovery collect failed twice in a row: $RESULT"
    text="${text//\\/}"
    text="${text//\"/\'}"
    osascript -e "display notification \"$text\" with title \"Literature vault\"" >/dev/null 2>&1 || true
  fi
  # A feed that failed for the second run in a row, whatever the night as a whole did.
  F_alert=""
  read_into F_ "${HELPER[@]}" feed-alert --since "$NIGHT_STARTED"
  if [[ -n "$F_alert" ]]; then
    text="Discovery feed: $F_alert"
    text="${text//\\/}"
    text="${text//\"/\'}"
    osascript -e "display notification \"$text\" with title \"Literature vault\"" >/dev/null 2>&1 || true
  fi
  [[ $CODE -eq 0 ]] && exit 0
  exit 1
fi

STARTED="$(date -u '+%Y-%m-%dT%H:%M:%S+00:00')"
say "start: discovery run$([[ $MODE == dry ]] && echo " (dry run)")$([[ $MODE == collect ]] && echo " (collect only)")"
# From the start line on, a signal ends the run with its end line.
trap_signals
if [[ $MODE == dry ]]; then
  say "schedule: every $S_weekday at $S_time ($S_source; $([[ -f "$PLIST" ]] && echo installed || echo not installed))"
fi

PRE_WHY=""
PRE_WHY="$(claude_check)" && PRE_WHY=""
if [[ $MODE == dry ]]; then
  # A dry run reports the login check and goes on, so the rest of the preview is still shown.
  [[ -n "$PRE_WHY" ]] && say "claude login check: $PRE_WHY; the real run would stop here"
  # The check only probes Zotero: it opens nothing, as weekly_run.sh's dry run does.
  zotero_up || say "Zotero's local API does not answer; the real run would open Zotero and wait up to $ZOTERO_WAIT seconds"
  # Not "ok" after a failed check: the preview goes on, but the real run would not.
  if [[ -n "$PRE_WHY" ]]; then
    say "preconditions: the real run would stop ($PRE_WHY); the dry run goes on"
  else
    say "preconditions: ok"
  fi
  PRE_WHY=""
elif [[ -z "$PRE_WHY" ]] && ! zotero_ensure; then
  PRE_WHY="$ZOTERO_WHY"
fi
if [[ -n "$PRE_WHY" ]]; then
  say "preconditions: stopped ($PRE_WHY)"
  [[ $MODE == now ]] && notify "Scheduled discovery stopped: $PRE_WHY"
  exit 1
fi
[[ $MODE == dry ]] || say "preconditions: ok"

# The locks a discovery run takes: library then discovery, each free, held or stale; a live
# ingest.lock from a run started before the two locks counts as holding both.
lock_report() {
  local name f holder state parts=()
  for name in library discovery; do
    state=free holder=""
    for f in "$name.lock" ingest.lock; do
      [[ -f "$DATA_DIR/$f" ]] || continue
      holder="$(head -n 1 "$DATA_DIR/$f" 2>/dev/null || true)"
      if [[ "$holder" =~ ^pid\ ([0-9]+)\  ]] && ! kill -0 "${BASH_REMATCH[1]}" 2>/dev/null; then
        state=stale holder=""
        continue
      fi
      state="held ($holder)"
      break
    done
    parts+=("$name $state")
  done
  echo "${parts[0]}, ${parts[1]}"
}

if [[ $MODE == dry ]]; then
  say "locks: $(lock_report); the real run and a collect-only run wait for each"
  # The triage caps ([usage.triage], else [usage], else built in) and the reading now. On the
  # subscription route the real run waits out the 5-hour window and skips triage at the weekly cap.
  # Preset, so a reading that prints nothing leaves them empty instead of stopping the check under set -u.
  T_five_hour_max="" D_action="" D_message="" D_five_hour_pct="" D_weekly_pct=""
  read_into T_ "${USAGE_HELPER[@]}" caps --task triage
  if [[ -n "$T_five_hour_max" ]]; then
    read_into D_ "${USAGE_HELPER[@]}" decide --five-hour-max "$T_five_hour_max" --weekly-max "$T_weekly_max" \
      --max-wait "$T_max_wait_hours"
    say "triage caps: 5-hour max ${T_five_hour_max}% (${T_five_hour_source}), weekly max ${T_weekly_max}% (${T_weekly_source}), max wait ${T_max_wait_hours} h (${T_max_wait_source})"
    say "triage usage now: 5-hour ${D_five_hour_pct}%, weekly ${D_weekly_pct}%; on the subscription route triage would ${D_action}: ${D_message}"
  else
    say "triage caps: cannot read them from config.toml"
  fi
  # In the background (run_child), so a signal is acted on at once; CODE is its exit code.
  run_child "${ZOTWISE[@]}" discovery run --dry-run ${OUT_FLAG[@]+"${OUT_FLAG[@]}"}
  say "end: zotwise discovery run --dry-run exited $CODE"
  [[ $CODE -eq 0 ]] && exit 0
  exit 1
fi

# A feed that failed for the second run in a row (zotwise counts them per feed): one notification of its own.
feed_alert() {
  F_alert=""
  read_into F_ "${HELPER[@]}" feed-alert --since "$STARTED"
  [[ -z "$F_alert" ]] || notify "Discovery feed: $F_alert"
}

if [[ $MODE == collect ]]; then
  run_child "${ZOTWISE[@]}" discovery run --collect-only ${OUT_FLAG[@]+"${OUT_FLAG[@]}"}
  feed_alert
  say "end: zotwise discovery run --collect-only exited $CODE"
  [[ $CODE -eq 0 ]] && exit 0
  exit 1
fi

# Only the launchd run passes --scheduled: it waits out a 5-hour usage cap and skips triage at the weekly one. A
# run typed in a terminal or started from the app stops at once at either cap, holding no lock while you wait.
run_child "${ZOTWISE[@]}" discovery run ${SCHEDULED:+--scheduled} ${OUT_FLAG[@]+"${OUT_FLAG[@]}"}
# Preset, so a helper that prints nothing still notifies and ends the run as failed instead of stopping it under
# set -u.
N_outcome=failed N_notification="Scheduled discovery: the report could not be read; see its run log"
read_into N_ "${HELPER[@]}" notify --since "$STARTED" --code "$CODE"
notify "$N_notification"
feed_alert
# ok, stopped (at a usage cap during triage, the expected stop by hand), no_run_row or failed.
say "end: $N_outcome"
[[ $N_outcome == ok ]] && exit 0
exit 1
