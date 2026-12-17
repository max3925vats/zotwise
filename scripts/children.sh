# shellcheck shell=bash
# The commands and waits of scripts/weekly_run.sh, auto_run.sh, auto_backlog.sh, discovery_run.sh and
# rematch_run.sh, run in the background so a trapped signal is acted on at once: bash runs a trap only after a
# command in the foreground has ended. Sourced, never run.

# A trap may run between starting a background job and recording its process id (bash runs a pending trap between
# two commands, even on one line), so PAUSING and RUNNING are set before the job starts: while PAUSE or CHILD is
# still empty, the trap finds the job in the shell's own jobs list. Nothing else runs in the background then
# (caffeinate runs in a detached subshell, and a process substitution is not a job).

# A wait of $1 seconds. PAUSE is its process id while it lasts, for a trap to end it.
PAUSE=""
PAUSING=0
pause() {
  PAUSING=1
  sleep "$1" &
  PAUSE=$!
  wait "$PAUSE" || true
  PAUSE=""
  PAUSING=0
}

# Runs "$@" with this script's stdin (a background command would get /dev/null) and waits for it; CODE is its
# exit code. CHILD is its process id while it runs, for a trap to pass the signal on to.
CHILD=""
RUNNING=0
CODE=0
run_child() {
  RUNNING=1
  "$@" <&0 &
  CHILD=$!
  CODE=0
  wait "$CHILD" || CODE=$?
  CHILD=""
  RUNNING=0
}

# The process id of the command under way, for a trap: CHILD, or the last job while its id is not recorded yet.
child_pid() {
  if [[ -n "$CHILD" ]]; then
    echo "$CHILD"
  elif [[ $RUNNING -eq 1 ]]; then
    jobs -p | tail -n 1
  fi
}

# Ends a pause at once, quietly (bash would report a background sleep a signal ended).
end_pause() {
  [[ $PAUSING -eq 1 ]] || return 0
  local p
  for p in ${PAUSE:-$(jobs -p)}; do
    disown "$p" 2>/dev/null || true
    kill "$p" 2>/dev/null || true
  done
}

# Passes signal $1 (a name without SIG) on to the command under way. A command started in the background ignores
# SIGINT, so Ctrl-C reaches it as SIGTERM, which every zotwise command and auto_run.sh end cleanly on: zotwise ends
# its claude sessions (they run in sessions of their own, out of reach of any signal sent here), lets go of its
# locks and exits 143. Only the command can do that; the script cannot reach its sessions.
pass_on() {
  local p
  p="$(child_pid)"
  [[ -n "$p" ]] || return 0
  kill -s "$([[ $1 == INT ]] && echo TERM || echo "$1")" "$p" 2>/dev/null || true
}

# Up to $1 seconds for the processes named after it to end. Plain /bin/sleep: the wait has to be real (a test's
# fake sleep returns at once), and launchd's ExitTimeOut bounds it anyway.
wait_children() {
  local limit="$1" i=0 pid alive
  shift
  while [[ $i -lt $(( limit * 5 )) ]]; do
    alive=0
    for pid in "$@"; do kill -0 "$pid" 2>/dev/null && alive=1; done
    [[ $alive -eq 1 ]] || return 0
    /bin/sleep 0.2
    i=$(( i + 1 ))
  done
  return 1
}
