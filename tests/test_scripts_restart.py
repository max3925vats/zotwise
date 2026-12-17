"""Keeping the Mac awake. Every script that runs unattended starts caffeinate beside itself, watching its own
process, instead of restarting itself under caffeinate: it stays the process a signal reaches, so its trap writes the
end line (tests/test_weekly_run.py, tests/test_discovery_run_script.py, tests/test_auto_run.py,
tests/test_auto_backlog.py and tests/test_rematch_run_script.py run each)."""

import re

import pytest

from zotwise.config import REPO_ROOT

WATCHED = ["auto_backlog.sh", "auto_run.sh", "discovery_run.sh", "rematch_run.sh", "weekly_run.sh"]


@pytest.mark.parametrize("name", WATCHED)
def test_caffeinate_watches_the_script_instead_of_running_it(name):
    text = (REPO_ROOT / "scripts" / name).read_text()
    assert "exec caffeinate" not in text
    assert re.findall(r"\( caffeinate -i -w \"\$\$\" >/dev/null 2>&1 & \)", text) != []


@pytest.mark.parametrize("name", WATCHED)
def test_every_unattended_script_traps_the_three_stop_signals(name):
    text = (REPO_ROOT / "scripts" / name).read_text()
    for sig, code in (("TERM", 143), ("HUP", 129), ("INT", 130)):
        assert f"trap 'on_signal {sig} {code}' {sig}" in text, (name, sig)
