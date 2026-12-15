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
  local out flag
  # A failed command, output that is not JSON, or a flag that is not the boolean true all read as not signed in,
  # so an unknown or changed output format never passes as logged in. plutil (part of macOS) reads JSON on stdin.
  if out="$(claude auth status --json 2>/dev/null)" \
     && flag="$(printf '%s' "$out" | plutil -extract loggedIn raw -expect bool -o - - 2>/dev/null)" \
     && [[ "$flag" == true ]]; then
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
