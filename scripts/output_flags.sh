# --quiet and --verbose for the four scripts, as zotwise takes them. Sourced, never run.
# The script's own log lines never change with them: only what reaches the terminal does, and both are passed
# on to every zotwise command the script runs (OUT_FLAG).

QUIET=0
VERBOSE=0
OUT_FLAG=()

# 0 when $1 is -q, --quiet, -v or --verbose (and records it), 1 otherwise.
take_output_flag() {
  case "$1" in
    -q|--quiet) QUIET=1; OUT_FLAG=(--quiet) ;;
    -v|--verbose) VERBOSE=1; OUT_FLAG=(--verbose) ;;
    *) return 1 ;;
  esac
  return 0
}

# After the options: both at once is refused before anything runs, as zotwise refuses it.
check_output_flags() {
  if [[ $QUIET -eq 1 && $VERBOSE -eq 1 ]]; then
    echo "--quiet and --verbose cannot be used together" >&2
    exit 2
  fi
}

# Whether a log line (`YYYY-MM-DD HH:MM:SS message`) also goes to the terminal: always, except under --quiet,
# where only the result lines (done:, stop:, end:) do.
to_terminal() {
  [[ $QUIET -eq 0 ]] && return 0
  local message="${1#* * }"
  [[ "$message" == done:* || "$message" == stop:* || "$message" == end:* ]]
}

# A check or dry run under --quiet: the same run without the flag, of which only the last line is shown
# (its verdict: what would run next). $1 is the script, the rest its arguments.
rerun_showing_last_line() {
  local script="$1" arg out code
  shift
  local args=()
  for arg in "$@"; do
    [[ "$arg" == -q || "$arg" == --quiet ]] || args+=("$arg")
  done
  set +e
  out="$(bash "$script" ${args[@]+"${args[@]}"})"
  code=$?
  set -e
  [[ -z "$out" ]] || printf '%s\n' "$out" | tail -n 1
  exit "$code"
}

# `; did you mean X?` for an unknown option $1 among the script's options (the rest), or nothing.
did_you_mean() {
  local near
  near="$(python3 -c 'import difflib, sys; m = difflib.get_close_matches(sys.argv[1], sys.argv[2:], n=2, cutoff=0.6)
print(" or ".join(m))' "$@" 2>/dev/null || true)"
  [[ -z "$near" ]] || printf '; did you mean %s?' "$near"
}

# A value given with a short letter that looks meant for the neighbouring letter: the hint, or nothing. The
# long spelling of the same value is taken as written.
suspicious_value() {
  local letter="$1" value="$2"
  case "$letter" in
    -W|-H)
      if [[ "$value" =~ ^[0-9]+([.][0-9]+)?$ ]] && [[ "${value%%.*}" -lt 10 ]]; then
        local long="--weekly-max"
        [[ "$letter" == -H ]] && long="--five-hour-max"
        echo "$letter $value: a cap of $value%? workers are zotwise's -w; write $long $value if you meant the cap"
      fi ;;
    -U)
      if [[ "$value" =~ ^0+([.]0+)?$ ]]; then
        echo "-U $value: a USD total of 0 sends nothing; write --usd-total $value if you meant it"
      fi ;;
  esac
}
