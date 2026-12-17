# Preconditions shared by scripts/weekly_run.sh and scripts/discovery_run.sh, and the check their --install and
# --uninstall make first. Sourced, never run. The sourcing script sets ZOTERO_URL and defines say().

ZOTERO_WAIT=${ZOTERO_WAIT:-120}       # seconds to wait for Zotero after opening it
ZOTERO_POLL=${ZOTERO_POLL:-10}

# pause (the Zotero wait below), run_child and the rest, so a trapped signal is acted on at once.
# shellcheck source=scripts/children.sh
source "$(dirname "${BASH_SOURCE[0]}")/children.sh"

# The process id of the agent's run while it is going (launchd's `pid = N` line), empty when it is not running or
# not loaded.
agent_pid() {
  { launchctl print "gui/$UID/$1" 2>/dev/null || true; } | awk '$1 == "pid" && $2 == "=" { print $3; exit }'
}

# Before --install or --uninstall, which unload the agent and so stop a run it started: while that run is going,
# refused with exit 5 (as a held lock is), naming its pid; with FORCE=1 it goes on, and says so.
# $1 the label, $2 what the run is called, $3 the script, $4 the option given.
guard_agent() {
  local pid
  pid="$(agent_pid "$1")"
  [[ -n "$pid" ]] || return 0
  if [[ ${FORCE:-0} -eq 1 ]]; then
    echo "$3: $2 is running (pid $pid); --force: unloading the agent stops it"
    FORCED_PID="$pid"
    return 0
  fi
  echo "$3: refused: $2 is running (pid $pid), and $4 would stop it; wait for the run to end and run $4 again, or pass --force to stop it" >&2
  exit 5
}

# Unloads agent $1. After --force stopped a run, waits until its process has ended and launchd no longer names a pid
# for it: its trap may take up to the agent's ExitTimeOut (60 s) to write its note, and a bootstrap while it ends
# fails. launchd may stop naming a job as soon as it is booted out, so the process itself is followed too. Gives up
# after AGENT_STOP_WAIT seconds (70), saying so, with exit 1. $2 the script, $3 the option given: an uninstall has
# removed the plist before it gets here, so there is nothing to run again; an install writes its new plist only
# after this returns, so a give-up leaves the plist on disk as it was.
FORCED_PID=""
AGENT_STOP_WAIT="${AGENT_STOP_WAIT:-70}"
unload_agent() {
  launchctl bootout "gui/$UID/$1" >/dev/null 2>&1 || true
  [[ -n "$FORCED_PID" ]] || return 0
  local waited=0
  echo "$2: waiting for pid $FORCED_PID to end (up to $AGENT_STOP_WAIT s)"
  while kill -0 "$FORCED_PID" 2>/dev/null || [[ -n "$(agent_pid "$1")" ]]; do
    if [[ $waited -ge $AGENT_STOP_WAIT ]]; then
      if [[ $3 == --uninstall* ]]; then
        echo "$2: pid $FORCED_PID still running after $AGENT_STOP_WAIT s; the agent is removed, so it does not start again" >&2
      else
        echo "$2: pid $FORCED_PID still running after $AGENT_STOP_WAIT s; the new plist is not written: the agent stays unloaded (an old plist, if any, loads again at the next login); run $3 again once it has ended" >&2
      fi
      exit 1
    fi
    pause 1
    waited=$((waited + 1))
  done
  echo "$2: pid $FORCED_PID ended after about $waited s"
}

# Loads the agent from plist $1 ($2 the script). launchd's own code for a failed load can be 5 (an agent still
# loaded or ending), the code a refusal while the run is going exits with, so a failure says what failed and exits 1.
load_agent() {
  local code=0
  launchctl bootstrap "gui/$UID" "$1" || code=$?
  [[ $code -ne 0 ]] || return 0
  echo "$2: launchctl could not load the agent (exit $code); its plist $1 is in place and loads at the next login, or run the install again" >&2
  exit 1
}

zotero_up() {
  [[ "$(curl -s -o /dev/null -m 5 -w '%{http_code}' "$ZOTERO_URL" 2>/dev/null || true)" == 200 ]]
}

# The login check: `claude auth status --json` (no model session) says whether claude is logged in. Prints why not.
# Only the top-level `loggedIn` flag is read, and nothing claude printed is repeated: the status also names the
# account, and this line goes into the run log, the run note and the notification.
claude_check() {
  command -v claude >/dev/null || { echo "claude command not found (install Claude Code or fix PATH)"; return 1; }
  local out repo
  # The project's Python reads the JSON, through uv as the scripts' helpers are run: it is there on macOS and on
  # Linux alike (plutil is macOS only), and a bare python3 can be the Xcode stub under launchd. A failed command,
  # output that is not JSON, a missing flag, or a flag that is not the boolean true (the string "true" included)
  # all read as not signed in, so an unknown or changed output format never passes as logged in.
  repo="${REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
  if out="$(claude auth status --json 2>/dev/null)" \
     && printf '%s' "$out" | uv run --project "$repo" python -c \
       'import json, sys; d = json.load(sys.stdin); sys.exit(0 if isinstance(d, dict) and d.get("loggedIn") is True else 1)' \
       >/dev/null 2>&1; then
    return 0
  fi
  echo "Claude is not signed in (claude auth login)"
  return 1
}

# Zotero's local API, opening Zotero once when it does not answer and waiting up to ZOTERO_WAIT seconds.
# Not run in a subshell (it says what it does), so it sets ZOTERO_WHY instead: empty when Zotero answers.
zotero_ensure() {
  ZOTERO_WHY=""
  zotero_up && return 0
  say "Zotero's local API does not answer; opening Zotero and waiting up to $ZOTERO_WAIT seconds"
  open -a Zotero >/dev/null 2>&1 || true
  local waited=0
  until zotero_up; do
    if [[ $waited -ge $ZOTERO_WAIT ]]; then
      ZOTERO_WHY="Zotero not running (its local API did not answer $ZOTERO_WAIT seconds after opening it)"
      return 1
    fi
    pause "$ZOTERO_POLL"
    waited=$(( waited + ZOTERO_POLL ))
  done
}
