"""The unattended scripts restart themselves under caffeinate through bash, so a copy without the executable bit
(a fresh checkout, a zip, a file synced without modes) still restarts instead of failing with permission denied."""

import re

import pytest

from zotwise.config import REPO_ROOT

SCRIPTS = ["auto_run.sh", "auto_backlog.sh", "weekly_run.sh", "discovery_run.sh", "rematch_run.sh"]


@pytest.mark.parametrize("name", SCRIPTS)
def test_the_caffeinated_restart_goes_through_bash(name):
    text = (REPO_ROOT / "scripts" / name).read_text()
    restarts = re.findall(r"exec caffeinate -i (\S+) \"\$0\"", text)
    assert restarts == ["bash"], restarts
