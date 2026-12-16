"""Starting and reading a script under test in its own process group.

A script that runs fakes in the background (a blocked zotwise loop, a long sleep) can leave them behind when a
test fails or times out, and they then hold the test's pipes and load the rest of the suite. Each script starts
in a new session, and its whole group is killed once the test has read it, whatever happened.
"""

import os
import signal
import subprocess
import time
from pathlib import Path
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


# A stand-in for a `claude` session, as a fake zotwise starts one: in a session of its own, as every real session
# is, so no signal to the command or its group reaches it. It writes its pid to <dir>/session_pid and runs until
# <dir>/session_stop exists (at most 120 s), so a test ends it with a file, never a signal to a process it cannot
# vouch for.
SESSION_PY = """import os, sys, time
d = sys.argv[1]
os.setsid()
with open(os.path.join(d, "session_pid.tmp"), "w") as fh:
    fh.write(str(os.getpid()))
os.replace(os.path.join(d, "session_pid.tmp"), os.path.join(d, "session_pid"))
end = time.time() + 120
while time.time() < end and not os.path.exists(os.path.join(d, "session_stop")):
    time.sleep(0.1)
"""

# The shell lines a fake zotwise runs to start that stand-in and wait until its pid is written.
START_SESSION = r"""python3 "$FAKE_DIR/session.py" "$FAKE_DIR" </dev/null >/dev/null 2>&1 &
for _ in $(seq 1 100); do [[ -f "$FAKE_DIR/session_pid" ]] && break; /bin/sleep 0.05; done"""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _session_pid(fake_dir: Any) -> Optional[int]:
    pid_file = Path(fake_dir) / "session_pid"
    return int(pid_file.read_text()) if pid_file.exists() else None


def session_alive(fake_dir: Any) -> bool:
    """Whether the session stand-in a fake started runs now."""
    pid = _session_pid(fake_dir)
    return pid is not None and _alive(pid)


def session_gone(fake_dir: Any, seconds: float = 5) -> bool:
    """Whether the session stand-in a fake started has ended, given up to `seconds` (a killed one is reaped by the
    system, not by the test)."""
    pid = _session_pid(fake_dir)
    end = time.time() + seconds
    while pid is not None and _alive(pid):
        if time.time() >= end:
            return False
        time.sleep(0.05)
    return True


def end_session(fake_dir: Any) -> None:
    """Asks a session stand-in left running to end, and waits up to 5 s for it."""
    (Path(fake_dir) / "session_stop").touch()
    session_gone(fake_dir)
