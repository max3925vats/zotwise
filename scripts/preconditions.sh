# Preconditions shared by scripts/weekly_run.sh and scripts/discovery_run.sh.
# Sourced, never run. The sourcing script sets ZOTERO_URL and defines say().

ZOTERO_WAIT=${ZOTERO_WAIT:-120}       # seconds to wait for Zotero after opening it
ZOTERO_POLL=${ZOTERO_POLL:-10}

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
  echo "Claude is not signed in (run claude, then /login)"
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
    sleep "$ZOTERO_POLL"
    waited=$(( waited + ZOTERO_POLL ))
  done
}
