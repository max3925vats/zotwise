#!/usr/bin/env bash
# The discovery run, on the pattern of scripts/weekly_run.sh: preconditions, `zotwise discovery run`, then a macOS
# notification. Started by a launchd agent (--install) at the day and time of [discovery_run] in config.toml, which
# follow the weekly run when left empty (Sunday 06:00 with the weekly run's defaults).
# Readings and the notification text are in scripts/discovery_report.py (run with `uv run python`), so they are
# unit-tested in Python.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/discovery_run.sh [-n | --install | --uninstall] [-q | -v]

The discovery run: preconditions, zotwise discovery run (starts model sessions for triage), a notification.
With no option it runs once now, as the launchd agent does.

  -n, --dry-run    the preconditions, then zotwise discovery run --dry-run; no notification
  --install        write and load the launchd agent at the day and time of [discovery_run] in config.toml
                   (empty keys follow the weekly run: two days before it, at 06:00); install again after
                   changing them, or the weekly run's day while discovery follows it
  --uninstall      unload the agent and remove its plist
  -q, --quiet      the end line only; passed on to zotwise
  -v, --verbose    passed on to zotwise
  -h, --help       this help

Examples:
  scripts/discovery_run.sh -n
  scripts/discovery_run.sh --install

Exit: 0 completed; 1 stopped or failed; 2 bad arguments.
EOF
}

# shellcheck source=scripts/output_flags.sh
source "$(dirname "${BASH_SOURCE[0]}")/output_flags.sh"
MODE=""
for arg in "$@"; do
  take_output_flag "$arg" && continue
  [[ -z "$MODE" ]] || { usage >&2; exit 2; }
  case "$arg" in
    --dry-run|-n) MODE=dry ;;
    --install) MODE=install ;;
    --uninstall) MODE=uninstall ;;
    -h|--help) usage; exit 0 ;;
    *) echo "discovery_run.sh: unknown option $arg$(did_you_mean "$arg" --dry-run --install --uninstall --quiet --verbose --help)" >&2
       exit 2 ;;
  esac
done
MODE="${MODE:-now}"
check_output_flags

# macOS: keep the Mac from idle sleep for the whole run, the lock wait included.
if [[ $MODE == now && -z "${DISCOVERY_RUN_CAFFEINATED:-}" && "$(uname)" == "Darwin" ]] && command -v caffeinate >/dev/null; then
  export DISCOVERY_RUN_CAFFEINATED=1
  exec caffeinate -i "$0" "$@"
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

if [[ $MODE == install ]]; then
  UV_BIN="$(command -v uv || true)"
  CLAUDE_BIN="$(command -v claude || true)"
  [[ -n "$UV_BIN" ]] || { echo "discovery_run.sh: uv is not on PATH; install it first" >&2; exit 1; }
  [[ -n "$CLAUDE_BIN" ]] || { echo "discovery_run.sh: claude is not on PATH; install Claude Code first" >&2; exit 1; }
  # launchd starts agents with a bare PATH: give it the folders of uv and claude, then the usual ones.
  AGENT_PATH="$(dirname "$UV_BIN"):$(dirname "$CLAUDE_BIN"):/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
  AGENT_PATH="$(printf '%s' "$AGENT_PATH" | tr ':' '\n' | awk '!seen[$0]++' | paste -sd: -)"
  mkdir -p "$(dirname "$PLIST")" "$LOG_DIR"
  "${HELPER[@]}" plist --repo "$REPO" --path "$AGENT_PATH" > "$PLIST.tmp"
  mv "$PLIST.tmp" "$PLIST"
  # Idempotent: an agent already loaded is unloaded first.
  remove_old_agent
  launchctl bootout "gui/$UID/$LABEL" >/dev/null 2>&1 || true
  launchctl bootstrap "gui/$UID" "$PLIST"
  echo "installed $PLIST: every $S_weekday at $S_time ($S_source); launchd output in $LOG_DIR/discovery_launchd.log"
  exit 0
fi
if [[ $MODE == uninstall ]]; then
  launchctl bootout "gui/$UID/$LABEL" >/dev/null 2>&1 || true
  remove_old_agent
  if [[ -f "$PLIST" ]]; then rm "$PLIST"; echo "removed $PLIST"; else echo "not installed: no $PLIST"; fi
  exit 0
fi

ZOTERO_URL="$S_zotero_api/items/top?format=json&limit=1"
say() {
  local line
  line="$(date '+%Y-%m-%d %H:%M:%S') $*"
  if to_terminal "$line"; then echo "$line"; fi
}
# zotero_up, claude_check and zotero_ensure, shared with weekly_run.sh.
# shellcheck source=scripts/preconditions.sh
source "$REPO/scripts/preconditions.sh"

notify() {
  local text="${1//\\/}"
  text="${text//\"/\'}"
  say "notification: $text"
  osascript -e "display notification \"$text\" with title \"Literature vault\"" >/dev/null 2>&1 \
    || say "the notification could not be shown (osascript failed)"
}

STARTED="$(date -u '+%Y-%m-%dT%H:%M:%S+00:00')"
say "start: discovery run$([[ $MODE == dry ]] && echo " (dry run)")"
if [[ $MODE == dry ]]; then
  say "schedule: every $S_weekday at $S_time ($S_source; $([[ -f "$PLIST" ]] && echo installed || echo not installed))"
fi

PRE_WHY=""
PRE_WHY="$(claude_check)" && PRE_WHY=""
if [[ -z "$PRE_WHY" ]] && ! zotero_ensure; then
  PRE_WHY="$ZOTERO_WHY"
fi
if [[ -n "$PRE_WHY" ]]; then
  say "preconditions: stopped ($PRE_WHY)"
  [[ $MODE == now ]] && notify "Discovery run stopped: $PRE_WHY"
  exit 1
fi
say "preconditions: ok"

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
  say "locks: $(lock_report); the real run waits up to 2 hours for each, the dry run stops at a held one"
  # The triage caps ([usage.triage], else [usage], else built in) and the reading now. On the
  # subscription route the real run waits out the 5-hour window and skips triage at the weekly cap.
  T_five_hour_max="" D_action="" D_message=""
  read_into T_ "${USAGE_HELPER[@]}" caps --task triage
  if [[ -n "$T_five_hour_max" ]]; then
    read_into D_ "${USAGE_HELPER[@]}" decide --five-hour-max "$T_five_hour_max" --weekly-max "$T_weekly_max" \
      --max-wait "$T_max_wait_hours"
    say "triage caps: 5-hour max ${T_five_hour_max}% (${T_five_hour_source}), weekly max ${T_weekly_max}% (${T_weekly_source}), max wait ${T_max_wait_hours} h (${T_max_wait_source})"
    say "triage usage now: 5-hour ${D_five_hour_pct}%, weekly ${D_weekly_pct}%; on the subscription route triage would ${D_action}: ${D_message}"
  else
    say "triage caps: cannot read them from config.toml"
  fi
  set +e
  "${ZOTWISE[@]}" discovery run --dry-run ${OUT_FLAG[@]+"${OUT_FLAG[@]}"}
  CODE=$?
  set -e
  say "end: zotwise discovery run --dry-run exited $CODE"
  [[ $CODE -eq 0 ]] && exit 0
  exit 1
fi

set +e
"${ZOTWISE[@]}" discovery run ${OUT_FLAG[@]+"${OUT_FLAG[@]}"}
CODE=$?
set -e
read_into N_ "${HELPER[@]}" notify --since "$STARTED" --code "$CODE"
notify "$N_notification"
say "end: $N_outcome"
[[ $N_outcome == ok ]] && exit 0
exit 1
