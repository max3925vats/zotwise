"""Starting and reading a script under test in its own process group.

A script that runs fakes in the background (a blocked zotwise loop, a long sleep) can leave them behind when a
test fails or times out, and they then hold the test's pipes and load the rest of the suite. Each script starts
in a new session, and its whole group is killed once the test has read it, whatever happened.
"""

import os
import signal
import subprocess
from typing import Any, Optional, Tuple

# Taken at import, before the conftest guard replaces subprocess.Popen for each test.
REAL_POPEN = subprocess.Popen

# Long enough for the slowest script run under a loaded machine (the weekly run's 30 s grace for a stopped
# step and about ten helper calls); a timeout fails the test instead of hanging it.
TIMEOUT = 300


def start(args: Any, **kwargs: Any) -> "subprocess.Popen[str]":
    """Starts args in a new session, so finish() can end every process it left."""
    return REAL_POPEN(args, start_new_session=True, **kwargs)


def kill_group(proc: "subprocess.Popen[Any]") -> None:
    """Kills the process group of proc (its own, from start()); a group already gone is fine."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def finish(proc: "subprocess.Popen[str]", timeout: int = TIMEOUT) -> Tuple[str, Optional[str]]:
    """proc.communicate(), then the whole group killed, even when the wait timed out."""
    try:
        return proc.communicate(timeout=timeout)
    finally:
        kill_group(proc)
