"""doctor's sign-in check reads only the two flags it needs, and each warn or fail that one command fixes names it
in --json, for the app's fix panels."""

import json
from pathlib import Path
from typing import Sequence, Tuple

from zotwise.doctor import checks as c
from zotwise.doctor.command import as_json


def _probes(status: str, code: int = 0) -> c.Probes:
    def run(argv: Sequence[str]) -> Tuple[int, str]:
        return (code, status) if list(argv[:3]) == ["claude", "auth", "status"] else (1, "")
    return c.Probes(run=run, which=lambda _name: "/usr/bin/claude", home=Path("/nonexistent"))


def test_signed_in_is_ok_and_never_names_the_account() -> None:
    found = c.claude_login(_probes(json.dumps({"loggedIn": True, "authMethod": "claude.ai",
                                               "email": "someone@example.org"})))
    assert found.status == c.OK and "claude.ai" in found.detail and "example.org" not in found.detail


def test_signed_out_fails_with_the_login_command_and_never_names_the_account() -> None:
    # A signed-out status can still carry the last account; it is never printed. The fix is a command the app
    # types into a terminal for the person to run, so it is one: `claude auth login` opens the browser sign-in.
    found = c.claude_login(_probes(json.dumps({"loggedIn": False, "authMethod": "none",
                                               "email": "someone@example.org"})))
    assert found.status == c.FAIL and found.fix == "claude auth login"
    assert "example.org" not in found.detail + found.fix


def test_an_unreadable_status_counts_as_signed_out() -> None:
    assert c.claude_login(_probes("not json", code=1)).status == c.FAIL


def test_json_carries_each_fix() -> None:
    body = as_json([c.Check(c.WARN, "anthropic key", "missing", c.ANTHROPIC_STORE), c.Check(c.OK, "python", "3.11")])
    assert body["checks"][0]["fix"].startswith("security add-generic-password -U -s zotwise-anthropic-api")
    assert body["checks"][1]["fix"] == ""
