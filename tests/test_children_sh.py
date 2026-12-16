"""scripts/children.sh, sourced by the weekly, auto and discovery scripts: a trapped signal must reach the pause or
the command under way even when it lands between starting the background job and recording its process id. bash
runs a pending trap between those two commands, so the trap may see PAUSE or CHILD still empty. These tests put
the shell in exactly that state (the job started, its id not yet recorded) and call the trap's helpers.
"""

import os
import signal
import subprocess
from pathlib import Path

from zotwise.config import REPO_ROOT

# The conftest guard refuses every subprocess; these tests run bash on purpose, on the sourced file only.
REAL_POPEN = subprocess.Popen
CHILDREN = REPO_ROOT / "scripts" / "children.sh"


def _bash(script: str, tmp_path: Path) -> subprocess.CompletedProcess:
    proc = REAL_POPEN(["bash", "-c", f'source "{CHILDREN}"\n{script}'], stdout=subprocess.PIPE,
                      stderr=subprocess.PIPE, text=True, cwd=tmp_path, start_new_session=True)
    try:
        out, err = proc.communicate(timeout=60)
    finally:
        # A failed check must not leave a sleep behind for the rest of the suite.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def test_end_pause_ends_a_pause_whose_id_is_not_recorded_yet(tmp_path):
    # pause() has started its sleep, and the trap runs before `PAUSE=$!`.
    r = _bash('PAUSING=1\n/bin/sleep 30 >/dev/null 2>&1 &\nP=$!\nend_pause\n'
              'for i in 1 2 3 4 5 6 7 8 9 10; do kill -0 "$P" 2>/dev/null || { echo ended; exit 0; }; '
              '/bin/sleep 0.2; done\necho alive', tmp_path)
    assert r.stdout.strip() == "ended", r.stdout + r.stderr


def test_pass_on_reaches_a_child_whose_id_is_not_recorded_yet(tmp_path):
    # run_child() has started its command, and the trap runs before `CHILD=$!`.
    script = ('RUNNING=1\nbash -c \'trap "echo got TERM > got; exit 143" TERM; touch up; '
              'while :; do /bin/sleep 0.1; done\' >/dev/null 2>&1 &\nP=$!\n'
              'until [[ -f up ]]; do /bin/sleep 0.05; done\n'
              'echo "pid=$(child_pid)" > seen\npass_on TERM\nwait_children 10 "$P" && echo ended || echo alive')
    r = _bash(script, tmp_path)
    assert r.stdout.strip() == "ended", r.stdout + r.stderr
    assert (tmp_path / "got").read_text().strip() == "got TERM"
    assert (tmp_path / "seen").read_text().strip() != "pid="


def test_pass_on_turns_sigint_into_sigterm_for_an_unrecorded_child(tmp_path):
    script = ('RUNNING=1\nbash -c \'trap "echo got TERM > got; exit 143" TERM; touch up; '
              'while :; do /bin/sleep 0.1; done\' >/dev/null 2>&1 &\nP=$!\n'
              'until [[ -f up ]]; do /bin/sleep 0.05; done\npass_on INT\nwait_children 10 "$P" && echo ended')
    r = _bash(script, tmp_path)
    assert r.stdout.strip() == "ended", r.stdout + r.stderr
    assert (tmp_path / "got").read_text().strip() == "got TERM"


def test_end_pause_leaves_a_running_command_alone(tmp_path):
    # Between pauses, with a command under way, the jobs list holds the command: end_pause must not end it.
    script = ('RUNNING=1\n/bin/sleep 30 >/dev/null 2>&1 &\nP=$!\nend_pause\n/bin/sleep 0.3\n'
              'kill -0 "$P" 2>/dev/null && echo alive || echo ended\nkill "$P"')
    r = _bash(script, tmp_path)
    assert r.stdout.strip() == "alive", r.stdout + r.stderr


def test_nothing_is_signalled_outside_a_pause_or_a_command(tmp_path):
    # A background job that is neither (none exists today, but the helpers must not guess).
    r = _bash('/bin/sleep 30 >/dev/null 2>&1 &\nP=$!\nend_pause\npass_on TERM\necho "[$(child_pid)]"\n/bin/sleep 0.3\n'
              'kill -0 "$P" 2>/dev/null && echo alive || echo ended\nkill "$P"', tmp_path)
    assert r.stdout.split() == ["[]", "alive"], r.stdout + r.stderr


def test_a_pause_and_a_command_still_clear_their_ids_when_done(tmp_path):
    r = _bash('pause 0\nrun_child true\necho "[$PAUSE][$CHILD][$PAUSING][$RUNNING][$CODE]"', tmp_path)
    assert r.stdout.strip() == "[][][0][0][0]", r.stdout + r.stderr
