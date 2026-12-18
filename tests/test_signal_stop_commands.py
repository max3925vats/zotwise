"""A stop (SIGTERM or SIGHUP) ends every model step cleanly: its `claude` sessions are gone, its lock is free, its
run log ends with an interrupted line, and it exits 128 + the signal.

Each test runs the real CLI entry in its own process (tests/signal_harness.py) on a small library under tmp_path,
with a stand-in `claude` first on PATH that records its pid and that of a child, then sleeps. The sessions run in a
session of their own, so only the command itself can end them: the signal is sent to the command alone, as the
scripts pass it on. Every process the test started is killed in teardown, the stand-ins included.
"""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterator, List

import pytest

import script_procs

from zotwise.lock import DISCOVERY, LIBRARY, held_by, lock_path

HARNESS = Path(__file__).parent / "signal_harness.py"
# Long enough to build the small library and start the first session on a loaded machine.
START_WAIT = 120
END_WAIT = 60

FAKE_CLAUDE = """#!/bin/bash
# A stand-in claude: answers the login check, otherwise records its pid and a child's, and sleeps.
if [[ "$1" == "auth" ]]; then echo '{"loggedIn": true}'; exit 0; fi
/bin/sleep 600 &
echo "$$ $!" >> "$SIGNAL_TEST_DIR/claude_pids"
wait
"""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.fixture()
def stand_in(tmp_path: Path) -> Iterator[Path]:
    """The folder holding the stand-in claude; kills every process it recorded when the test ends."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    claude = bin_dir / "claude"
    claude.write_text(FAKE_CLAUDE)
    claude.chmod(0o755)
    yield bin_dir
    for pid in _pids(tmp_path):
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def _pids(tmp: Path) -> List[int]:
    path = tmp / "claude_pids"
    return [int(p) for line in path.read_text().splitlines() for p in line.split()] if path.exists() else []


def _start(name: str, tmp: Path, bin_dir: Path) -> "subprocess.Popen[str]":
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "SIGNAL_TEST_DIR": str(tmp),
           "PYTHONPATH": os.pathsep.join([str(Path(__file__).parent), *sys.path])}
    return script_procs.start([sys.executable, str(HARNESS), name, str(tmp / "lib")], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _wait_for_session(proc: "subprocess.Popen[str]", tmp: Path) -> None:
    deadline = time.monotonic() + START_WAIT
    while not _pids(tmp):
        if proc.poll() is not None:
            out, err = script_procs.finish(proc, timeout=5)
            pytest.fail(f"the command ended (exit {proc.returncode}) before a session started:\n{out}\n{err}")
        if time.monotonic() > deadline:
            script_procs.kill_group(proc)
            pytest.fail("no session started in time")
        time.sleep(0.1)


def _gone(pids: List[int]) -> bool:
    deadline = time.monotonic() + 10
    while any(_alive(p) for p in pids):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.1)
    return True


def _last_log_lines(data_dir: Path, name: str) -> List[str]:
    runs = sorted((data_dir / "logs" / "runs").glob("*.log"), key=lambda p: p.stat().st_mtime)
    mine = [p for p in runs if name.split()[0] in p.name] or runs
    assert mine, "no run log"
    lines = [x for x in mine[-1].read_text().splitlines() if x.strip()]
    return lines[-2:]


def _stop(name: str, tmp: Path, bin_dir: Path, signum: int) -> None:
    proc = _start(name, tmp, bin_dir)
    _wait_for_session(proc, tmp)
    pids = _pids(tmp)
    os.kill(proc.pid, signum)
    out, err = script_procs.finish(proc, timeout=END_WAIT)
    assert proc.returncode == 128 + signum, f"exit {proc.returncode}\n{out}\n{err}"
    assert "Traceback" not in err, err
    assert _gone(pids), "a claude session outlived the stopped command"
    data_dir = Path((tmp / "lib" / "data_dir").read_text())
    assert held_by(lock_path(data_dir, LIBRARY)) is None and held_by(lock_path(data_dir, DISCOVERY)) is None
    # The interrupted line, then the exit code every command ends its run log with.
    assert _last_log_lines(data_dir, name)[-1] == f"exit: {128 + signum}"
    assert "interrupted" in _last_log_lines(data_dir, name)[0].lower()
    sessions_dir = Path((tmp / "lib" / "session_tmp").read_text())
    leftovers = [p.name for p in sessions_dir.glob("*")] if sessions_dir.exists() else []
    assert leftovers == []


@pytest.mark.parametrize("name", ["summaries", "equations", "consolidate", "discovery run", "backlog triage"])
def test_sigterm_ends_the_command_and_its_sessions(name: str, tmp_path: Path, stand_in: Path) -> None:
    _stop(name, tmp_path, stand_in, signal.SIGTERM)


def test_sighup_ends_summaries_with_129(tmp_path: Path, stand_in: Path) -> None:
    _stop("summaries", tmp_path, stand_in, signal.SIGHUP)
