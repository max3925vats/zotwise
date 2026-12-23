#!/usr/bin/env bash
# The triage redesign test, start to end, resumable: imports the reading ticks, draws the sample, runs arms B, C and
# D on the subscription through scripts/auto_run.sh (which waits out usage resets), scores them against the ticks,
# and sends a macOS notification when it finishes or stops. Re-running it skips what is done.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/redesign_test.sh [options]

Runs the triage redesign test (starts model sessions on the subscription): tick import, sample, arms B, C and D,
score. Resumable: each step skips what is already done. Log: <data_dir>/discovery/redesign_test.log; report:
<data_dir>/discovery/redesign_test_report.md.

Options [default]:
  -H, --five-hour-max PCT   wait at or over this 5-hour percent [the triage cap]
  -W, --weekly-max PCT      stop at or over this weekly percent [the triage cap]
  --max-wait HOURS          stop instead of waiting longer for a reset [the triage cap]
  --skill-dir PATH          the paper-triage 0.3.0 checkout [data/skills/paper-triage-v0.3.0]
  --check                   print the steps, what is done, and the usage now; run nothing
  -h, --help                this help

Exit: 0 the report is written; 1 stopped (the reason is in the notification and the log); 2 bad arguments.
EOF
}

SAMPLE=redesign-2026-12
ARMS=(B C D)
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SKILL_DIR="data/skills/paper-triage-v0.3.0"
CHECK=0
CAPS=()

refuse() { echo "redesign_test.sh: $*" >&2; echo "Run scripts/redesign_test.sh --help for usage." >&2; exit 2; }
while [[ $# -gt 0 ]]; do
  case "$1" in
    -H|--five-hour-max|-W|--weekly-max|--max-wait)
      [[ $# -ge 2 ]] || refuse "$1 needs a value"; CAPS+=("$1" "$2"); shift 2 ;;
    --skill-dir) [[ $# -ge 2 ]] || refuse "$1 needs a value"; SKILL_DIR="$2"; shift 2 ;;
    --check) CHECK=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) refuse "unknown argument $1" ;;
  esac
done

cd "$REPO"
if command -v zotwise >/dev/null; then ZOTWISE=(zotwise); else ZOTWISE=(uv run --project "$REPO" zotwise); fi
# One config key's value from `zotwise config show --json` (empty when not set).
config_value() {
  "${ZOTWISE[@]}" config show --json 2>/dev/null | python3 -c \
    'import json, sys; print(next((r.get("value") or "" for r in json.load(sys.stdin)["keys"] if r["key"] == sys.argv[1]), ""))' \
    "$1" || true
}
DATA_DIR="$(config_value data_dir)"
[[ -n "$DATA_DIR" ]] || refuse "cannot read data_dir from config.toml (zotwise config show)"
[[ "$DATA_DIR" == /* ]] || DATA_DIR="$REPO/$DATA_DIR"
LOG="$DATA_DIR/discovery/redesign_test.log"
REPORT="$DATA_DIR/discovery/redesign_test_report.md"
# The tick files sit under the configured data folder, so the test reads the same ticks wherever data_dir points.
TICKS="$DATA_DIR/tmp_design/discovery_rethink"
SKILL=(--skill-dir "$SKILL_DIR")
AUTO_RUN="$REPO/scripts/auto_run.sh"
IMPORTS=(
  "$TICKS/close_papers.md|close-2026-12|"
  "$TICKS/adjacent_sample_300.md|adjacent-sample-2026-12|--all-seen"
  "$TICKS/not_sample_200.md|not-sample-2026-12|--all-seen"
)

notify() {
  # A macOS notification; elsewhere, or when it fails, the log line is enough.
  osascript -e "display notification \"$1\" with title \"zotwise redesign test\"" >/dev/null 2>&1 || true
}
STAGE="starting"
finish() {
  local code=$?
  [[ $CHECK -eq 1 ]] && return
  if [[ $code -eq 0 ]]; then
    echo "$(date '+%Y-%m-%d %H:%M:%S') done: report $REPORT"
    notify "Done. Report: $REPORT"
  else
    echo "$(date '+%Y-%m-%d %H:%M:%S') stop: ${STAGE} (exit ${code}); see $LOG"
    notify "Stopped at ${STAGE}. See $LOG"
  fi
}
trap finish EXIT

# The arm's line from `--left` ends "N left"; prints N, or nothing when it cannot be read.
left_of() {
  "${ZOTWISE[@]}" discovery triage-trial --sample "$SAMPLE" --variant "$1" "${SKILL[@]}" --left 2>/dev/null \
    | sed -nE 's/.* ([0-9]+) left$/\1/p' | tail -n 1 || true
}

skill_ok() { [[ -f "$SKILL_DIR/SKILL.md" ]] && grep -qE '^Version 0\.3\.[0-9]+\.?$' "$SKILL_DIR/SKILL.md"; }
interests() { config_value triage_interests_file; }

if [[ $CHECK -eq 1 ]]; then
  echo "skill:      $SKILL_DIR ($(skill_ok && echo "0.3.x, ok" || echo "missing or not 0.3.x"))"
  echo "interests:  $(interests | sed 's/^$/not set (triage_interests_file; arm D needs it)/')"
  for spec in "${IMPORTS[@]}"; do
    IFS='|' read -r file name flag <<< "$spec"
    echo "would run:  zotwise discovery ticks import $file --list $name${flag:+ $flag} --dry-run"
    "${ZOTWISE[@]}" discovery ticks import "$file" --list "$name" ${flag:+"$flag"} --dry-run 2>&1 | grep -v '^Log:' \
      | sed 's/^/  /' || true
  done
  echo "would run:  zotwise discovery triage-trial --sample $SAMPLE --from-ticks"
  for arm in "${ARMS[@]}"; do
    LEFT="$(left_of "$arm")"
    echo "arm $arm:      ${LEFT:+$LEFT of the sample left}${LEFT:-the sample is not drawn yet}"
  done
  echo "usage now (arm B's unattended check):"
  bash "$AUTO_RUN" --check ${CAPS[@]+"${CAPS[@]}"} discovery triage-trial --sample "$SAMPLE" --variant B \
    -r subscription "${SKILL[@]}" 2>&1 | grep -E '^(caps|usage|weekly run|would run):' | sed 's/^/  /' || true
  echo "then:       zotwise discovery triage-trial --sample $SAMPLE --score-ticks -> $REPORT"
  exit 0
fi

mkdir -p "$(dirname "$LOG")"
exec > >(tee -a "$LOG") 2>&1
echo "$(date '+%Y-%m-%d %H:%M:%S') start: triage redesign test, sample $SAMPLE, skill $SKILL_DIR"
STAGE="the skill check"
skill_ok || { echo "the paper-triage 0.3.0 checkout is missing at $SKILL_DIR (SKILL.md with Version 0.3.x)"; exit 1; }

STAGE="the tick import"
for spec in "${IMPORTS[@]}"; do
  IFS='|' read -r file name flag <<< "$spec"
  "${ZOTWISE[@]}" discovery ticks import "$file" --list "$name" ${flag:+"$flag"}
done

STAGE="the sample"
"${ZOTWISE[@]}" discovery triage-trial --sample "$SAMPLE" --from-ticks

for arm in "${ARMS[@]}"; do
  STAGE="arm $arm"
  LEFT="$(left_of "$arm")"
  if [[ "$LEFT" == 0 ]]; then echo "arm $arm: already judged its whole sample, skipped"; continue; fi
  if [[ "$arm" == D && -z "$(interests)" ]]; then
    STAGE="arm D: triage_interests_file is not set in config.toml"
    exit 1
  fi
  set +e
  bash "$AUTO_RUN" ${CAPS[@]+"${CAPS[@]}"} discovery triage-trial --sample "$SAMPLE" --variant "$arm" \
    -r subscription "${SKILL[@]}"
  CODE=$?
  set -e
  LEFT="$(left_of "$arm")"
  if [[ "$LEFT" != 0 ]]; then
    # auto_run.sh ends with 0 at the weekly cap too: what is left decides.
    STAGE="arm $arm, ${LEFT:-an unknown number} left (auto_run exit $CODE; the weekly cap, a wait past --max-wait, or an error)"
    exit 1
  fi
done

STAGE="the score"
"${ZOTWISE[@]}" discovery triage-trial --sample "$SAMPLE" --score-ticks
