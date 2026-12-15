# Preconditions shared by scripts/weekly_run.sh and scripts/discovery_run.sh.
# Sourced, never run. The sourcing script sets ZOTERO_URL and defines say().

ZOTERO_WAIT=${ZOTERO_WAIT:-120}       # seconds to wait for Zotero after opening it
ZOTERO_POLL=${ZOTERO_POLL:-10}

zotero_up() {
  [[ "$(curl -s -o /dev/null -m 5 -w '%{http_code}' "$ZOTERO_URL" 2>/dev/null || true)" == 200 ]]
}

# The login check: `claude auth status` (no model session) says whether claude is logged in. Prints why not.
claude_check() {
  command -v claude >/dev/null || { echo "claude command not found (install Claude Code or fix PATH)"; return 1; }
  local out code=0
  out="$(claude auth status 2>&1)" || code=$?
  # Logged in only when the output says so: an unknown or changed output format must not pass as logged in.
  if [[ $code -ne 0 ]] || ! printf '%s' "$out" | grep -Eq '"loggedIn"[[:space:]]*:[[:space:]]*true'; then
    # Say what claude printed (one line), so a changed output format is obvious.
    echo "claude is not logged in (run claude, then /login); claude auth status said: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-200)"
    return 1
  fi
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
