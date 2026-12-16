"""Keeping the Mac awake. The scripts that restart themselves under caffeinate do it through bash, so a copy without
the executable bit (a fresh checkout, a zip, a file synced without modes) still restarts instead of failing with
permission denied. The weekly run, the discovery run and auto_run.sh instead start caffeinate beside themselves,
watching their own process, so they stay the process a signal reaches (tests/test_weekly_run.py and
tests/test_discovery_run_script.py run those)."""

import re

import pytest

from zotwise.config import REPO_ROOT

RESTARTED = ["auto_backlog.sh", "rematch_run.sh"]
WATCHED = ["auto_run.sh", "discovery_run.sh", "weekly_run.sh"]


@pytest.mark.parametrize("name", RESTARTED)
def test_the_caffeinated_restart_goes_through_bash(name):
    text = (REPO_ROOT / "scripts" / name).read_text()
    restarts = re.findall(r"exec caffeinate -i (\S+) \"\$0\"", text)
    assert restarts == ["bash"], restarts


@pytest.mark.parametrize("name", WATCHED)
def test_caffeinate_watches_the_script_instead_of_running_it(name):
    text = (REPO_ROOT / "scripts" / name).read_text()
    assert "exec caffeinate" not in text
    assert re.findall(r"\( caffeinate -i -w \"\$\$\" >/dev/null 2>&1 & \)", text) != []
