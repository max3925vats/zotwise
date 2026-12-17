"""scripts/rematch_run.sh with fakes only: a fake `zotwise` on PATH (`discovery alerts rematch` exits with the codes
it is given, one per call) and the weekly run's fake `sleep`. Config and data are under tmp_path."""

import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

from zotwise.config import REPO_ROOT

import script_procs
from test_weekly_run import FAKES, REAL_POPEN

SCRIPT = REPO_ROOT / "scripts" / "rematch_run.sh"
FAKE_ZOTWISE = r"""#!/usr/bin/env bash
# Fake zotwise: `discovery alerts rematch [...]` only. Each call takes the first line of $FAKE_DIR/codes as its exit.
set -euo pipefail
echo "$*" >> "$FAKE_DIR/calls"
[[ "$1 $2 $3" == "discovery alerts rematch" ]] || { echo "fake zotwise: unexpected $*" >&2; exit 9; }
if [[ "${4:-}" == "--status" ]]; then echo "rematch: 300 of 95,347 listings (0.3%)"; exit 0; fi
# With $FAKE_DIR/block, the pass starts a stand-in for a claude session in a session of its own
# (script_procs.SESSION_PY), touches $FAKE_DIR/blocked and runs until a signal. It ends as every zotwise command does
# on SIGTERM or SIGHUP: the first one is recorded in $FAKE_DIR/signals, ends the session and exits 128 + the signal
# (after a second with $FAKE_DIR/slow_stop, as sessions take a moment to end, saying so on its output), and a later
# one is ignored.
if [[ -f "$FAKE_DIR/block" ]]; then
  stop() {
    trap '' TERM HUP
    echo "$1" >> "$FAKE_DIR/signals"
    kill "$(cat "$FAKE_DIR/session_pid")" 2>/dev/null || true
    [[ ! -f "$FAKE_DIR/slow_stop" ]] || { touch "$FAKE_DIR/stopping"; /bin/sleep 1; }
    echo "fake zotwise: stopped on SIG$1"
    exit "$2"
  }
  trap 'stop TERM 143' TERM
  trap 'stop HUP 129' HUP
@START_SESSION@
  touch "$FAKE_DIR/blocked"
  while :; do /bin/sleep 0.1; done
fi
code=$(head -n 1 "$FAKE_DIR/codes"); sed -i.bak '1d' "$FAKE_DIR/codes"
# A code with an "e" (1be) is a pass that handled one odd listing on the way: the console prints the ERROR record
# with its traceback on stderr (logger.exception), and the pass goes on to its summary lines.
if [[ "$code" == *e ]]; then
  printf 'ERROR alert listing 4412 #3: unexpected error, left unmatched\nTraceback (most recent call last):\n  File "/x/zotwise/discovery/alerts/matching.py", line 210, in _one\n    res = resolver.finish(res)\nKeyError: %s\n' "'doi'" >&2
  echo "discovery alerts rematch: 1,200 listings this pass in 58.0 min: matched 1,150, unmatched 50"
  echo "  time waiting per service: crossref 3.1 min, openalex 20.4 min"
  code=${code%e}
fi
echo "discovery alerts rematch: a pass (exit $code)"
# A code with a "b" (1b) is a pass stopped by the OpenAlex budget, 600 seconds before its reset.
if [[ "$code" == *b ]]; then
  echo "Stopped: OpenAlex daily budget below 10%; list and search calls wait for the reset (600): x; run again"
  code=${code%b}
fi
# A code with a "c" (1c) is a config error: the command prints the message, naming the file, and it exits 1.
if [[ "$code" == *c ]]; then
  # As the command logs it: cli.py's logging format puts the level first (`ERROR <path>: <message>`).
  echo "ERROR /x/config.toml: alert_page_hosts must be a list of host names" >&2
  code=${code%c}
fi
# A code with a "w" (1w) prints the warning an old config key gives on every load (stderr, captured in the log),
# then stops as an ordinary pass does: not a config error.
if [[ "$code" == *w ]]; then
  echo "warning: config.toml: [weekly_run] five_hour_max has moved to five_hour_max in [usage]; it is used there until you move it" >&2
  code=${code%w}
fi
# A code with a "t" (1t) is an uncaught crash: Python's traceback, then exit 1.
if [[ "$code" == *t ]]; then
  printf 'Traceback (most recent call last):\n  File "/x/zotwise/discovery/alerts/rematch.py", line 1, in run\nKeyError: %s\n' "'doi'" >&2
  code=${code%t}
fi
# A code with a "g" (0g) is a pass that gave way to a scheduled run waiting for the discovery lock.
if [[ "$code" == *g ]]; then
  echo "Gave way to a scheduled run waiting for the discovery lock; run again to carry on"
  code=${code%g}
fi
exit "$code"
""".replace("@START_SESSION@", script_procs.START_SESSION)


@pytest.fixture()
def fake(tmp_path):
    bin_dir, fake_dir, data = (tmp_path / x for x in ("bin", "fake", "data"))
    for d in (bin_dir, fake_dir, data):
        d.mkdir(parents=True)
    for name, body in {**FAKES, "zotwise": FAKE_ZOTWISE}.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    config = tmp_path / "config.toml"
    config.write_text(f'vault_root = "{tmp_path / "vault"}"\ndata_dir = "{data}"\n')
    (fake_dir / "session.py").write_text(script_procs.SESSION_PY)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_DIR": str(fake_dir),
           "AUTO_RUN_CONFIG": str(config), "REMATCH_RUN_CAFFEINATED": "1", "HOME": str(tmp_path)}
    yield {"dir": fake_dir, "data": data, "env": env}
    # A session stand-in left running ends with the test, whatever happened.
    script_procs.end_session(fake_dir)


def _run(fake, *args: str, codes: List[Any] = ()) -> Dict[str, Any]:
    (fake["dir"] / "codes").write_text("".join(f"{c}\n" for c in codes))
    # In a session of its own, killed as a group once read, so a hung pass never outlives the test.
    proc = script_procs.start(["bash", str(SCRIPT), *args], env=fake["env"], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True)
    out, _ = script_procs.finish(proc, timeout=120)

    def read(name: str) -> List[str]:
        path = fake["dir"] / name
        return path.read_text().splitlines() if path.exists() else []
    return {"code": proc.returncode, "out": out, "calls": read("calls"), "sleeps": read("sleeps")}


def test_check_runs_nothing(fake):
    r = _run(fake, "--check")
    assert r["code"] == 0 and r["calls"] == ["discovery alerts rematch --status"]
    assert "would run:" in r["out"] and "for at most 7 days" in r["out"]
    assert not (fake["data"] / "logs").exists()


def test_a_stopped_pass_is_run_again_after_a_wait_until_complete(fake):
    r = _run(fake, "--wait-minutes", "5", codes=[1, 1, 0])
    assert r["code"] == 0, r["out"]
    assert r["calls"] == ["discovery alerts rematch"] * 3
    assert len(r["sleeps"]) == 2 and "done: the pass is complete after 3 run(s)" in r["out"]
    logs = list((fake["data"] / "logs").glob("rematch-*.log"))
    assert len(logs) == 1 and "a pass (exit 1)" in logs[0].read_text()


def test_a_held_lock_waits_and_tries_again_as_a_stopped_pass_does(fake):
    # Exit 5 is another run holding the lock (a scheduled run, say); the multi-day script waits it out.
    r = _run(fake, "--wait-minutes", "5", codes=[5, 0])
    assert r["code"] == 0, r["out"]
    assert r["calls"] == ["discovery alerts rematch"] * 2 and len(r["sleeps"]) == 1


def test_a_config_error_stops_with_a_line_naming_it_instead_of_retrying(fake):
    r = _run(fake, codes=["1c", 0])
    assert r["code"] == 1 and len(r["calls"]) == 1 and r["sleeps"] == []
    # The level the log line starts with is not repeated in the stop line.
    assert ("stop: config error, not retrying: /x/config.toml: alert_page_hosts must be a list of host names; fix "
            "config.toml") in r["out"], r["out"]
    assert "ERROR /x/config.toml" not in r["out"].split("stop: ")[1]


def test_an_old_key_warning_is_no_config_error_and_the_pass_is_retried(fake):
    # The warning names config.toml, but it is a warning: the ordinary exit 1 after it waits and tries again.
    r = _run(fake, "--wait-minutes", "5", codes=["1w", 0])
    assert r["code"] == 0, r["out"]
    assert r["calls"] == ["discovery alerts rematch"] * 2 and len(r["sleeps"]) == 1
    assert "config error" not in r["out"]


def test_an_uncaught_crash_stops_at_once_and_says_so(fake):
    # A traceback will come back on every pass: retrying hourly for days would only hide it.
    r = _run(fake, "--wait-minutes", "5", codes=["1t", 0])
    assert r["code"] == 1 and len(r["calls"]) == 1 and r["sleeps"] == [], r["out"]
    assert "stop: zotwise crashed" in r["out"] and "KeyError: 'doi'" in r["out"]


def test_a_handled_error_mid_pass_then_a_budget_stop_is_no_crash_and_waits_for_the_reset(fake):
    # One odd listing is logged with its traceback and left unmatched; the pass goes on and then stops on the
    # OpenAlex budget (exit 1). That is a budget stop, retried after the reset, not a crash that ends the days.
    r = _run(fake, codes=["1be", 0])
    assert r["code"] == 0, r["out"]
    assert r["calls"] == ["discovery alerts rematch"] * 2 and r["sleeps"] == ["900"], r["out"]
    assert "crashed" not in r["out"] and "next one after its reset, in 15 min" in r["out"]


def test_a_handled_error_mid_pass_then_an_incomplete_pass_is_retried(fake):
    r = _run(fake, "--wait-minutes", "5", codes=["1e", 0])
    assert r["code"] == 0, r["out"]
    assert r["calls"] == ["discovery alerts rematch"] * 2 and len(r["sleeps"]) == 1
    assert "crashed" not in r["out"]


def test_a_crash_after_a_handled_error_still_stops_and_names_the_crash(fake):
    # The pass's output ends in a traceback: that one is uncaught, whatever was handled before it.
    r = _run(fake, "--wait-minutes", "5", codes=["1te", 0])
    assert r["code"] == 1 and len(r["calls"]) == 1 and r["sleeps"] == [], r["out"]
    assert "stop: zotwise crashed, not retrying: KeyError: 'doi'" in r["out"]


@pytest.mark.parametrize("line", ["/x y/config.toml not found: copy config.example.toml to config.toml and set its paths",
                                  "/x/config.toml unreadable: Expected '=' after a key"])
def test_the_other_config_messages_stop_too(fake, line):
    (fake["dir"] / "codes").write_text("1\n0\n")
    # A fake of its own: exit 1 with only that line.
    (Path(fake["env"]["PATH"].split(":")[0]) / "zotwise").write_text(
        f'#!/usr/bin/env bash\necho "$*" >> "$FAKE_DIR/calls"\n[[ "${{4:-}}" == --status ]] && exit 0\n'
        f'echo "{line}"\nexit 1\n')
    proc = REAL_POPEN(["bash", str(SCRIPT)], env=fake["env"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 1 and "stop: config error" in out


def test_a_failure_stops_and_bad_arguments_are_refused(fake):
    r = _run(fake, codes=[3])
    assert r["code"] == 1 and "stop: zotwise exited 3" in r["out"]
    assert _run(fake, "--days", "0")["code"] == 2
    assert _run(fake, "--bogus")["code"] == 2


def test_macos_bash_3_2_runs_it_with_no_arguments(fake):
    """macOS's /bin/bash is 3.2, where "${a[@]}" of an empty array under `set -u` is an unbound-variable error."""
    if not os.path.exists("/bin/bash"):
        pytest.skip("no /bin/bash")
    env = {k: v for k, v in fake["env"].items() if k != "REMATCH_RUN_CAFFEINATED"}
    # A fake caffeinate and a Darwin uname, so the start of caffeinate beside the script runs under bash 3.2 too.
    (fake["dir"].parent / "bin" / "uname").write_text("#!/bin/sh\necho Darwin\n")
    (fake["dir"].parent / "bin" / "uname").chmod(0o755)
    (fake["dir"].parent / "bin" / "caffeinate").write_text('#!/bin/bash\necho "$*" >> "$FAKE_DIR/caffeinate"\n')
    (fake["dir"].parent / "bin" / "caffeinate").chmod(0o755)
    (fake["dir"] / "codes").write_text("0\n")
    proc = REAL_POPEN(["/bin/bash", str(SCRIPT)], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    out, _ = proc.communicate(timeout=120)
    assert proc.returncode == 0, out
    assert "unbound variable" not in out and "done: the pass is complete after 1 run(s)" in out
    for args in (["--check"], ["-q", "--check"], ["-v", "--wait-minutes", "1", "--days", "1"]):
        (fake["dir"] / "codes").write_text("0\n")
        proc = REAL_POPEN(["/bin/bash", str(SCRIPT), *args], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True)
        out, _ = proc.communicate(timeout=120)
        assert proc.returncode == 0 and "unbound variable" not in out, (args, out)


def test_macos_bash_3_2_runs_the_whole_body_with_no_arguments(fake):
    """The same with caffeinate already started, so every line after it runs under /bin/bash 3.2 as well."""
    if not os.path.exists("/bin/bash"):
        pytest.skip("no /bin/bash")
    (fake["dir"] / "codes").write_text("0\n")
    proc = REAL_POPEN(["/bin/bash", str(SCRIPT)], env=fake["env"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                      text=True)
    out, _ = proc.communicate(timeout=120)
    assert proc.returncode == 0 and "unbound variable" not in out, out
    assert "done: the pass is complete after 1 run(s)" in out


def test_a_pass_stopped_by_the_openalex_budget_waits_for_its_reset_and_five_minutes(fake):
    r = _run(fake, codes=["1b", 1, 0])
    assert r["code"] == 0, r["out"]
    assert r["sleeps"] == ["900", "3600"]
    assert "next one after its reset, in 15 min" in r["out"]


def test_a_pass_that_gave_way_exits_0_and_is_run_again_not_taken_as_complete(fake):
    r = _run(fake, "--wait-minutes", "5", codes=["0g", 0])
    assert r["code"] == 0, r["out"]
    assert r["calls"] == ["discovery alerts rematch"] * 2 and len(r["sleeps"]) == 1
    assert "gave way to a scheduled run" in r["out"] and "done: the pass is complete after 2 run(s)" in r["out"]


def test_a_wait_of_zero_minutes_is_refused(fake):
    # No wait between stopped passes would hammer the services a stopped pass just backed off from.
    r = _run(fake, "--wait-minutes", "0")
    assert r["code"] == 2 and "--wait-minutes needs a whole number of minutes, at least 1" in r["out"]
    assert r["calls"] == []


def test_check_goes_on_when_the_status_cannot_be_read(fake):
    # No discovery store yet: the status line fails, and the check still says what would run.
    (fake["dir"].parent / "bin" / "zotwise").write_text('#!/usr/bin/env bash\necho "$*" >> "$FAKE_DIR/calls"\n'
                                                        'echo "no discovery store" >&2\nexit 1\n')
    r = _run(fake, "--check")
    assert r["code"] == 0 and "no discovery store" in r["out"] and "would run:" in r["out"]


def test_the_help_says_a_held_lock_is_waited_out_and_tried_again():
    text = SCRIPT.read_text()
    usage = text[text.index("Usage:"):text.index("\nEOF")]
    assert "another\nrun holds a lock (zotwise exit 5), is run again after a wait" in usage


def test_the_help_names_the_stop_by_a_signal_and_its_exit_codes():
    text = SCRIPT.read_text()
    usage = text[text.index("Usage:"):text.index("\nEOF")]
    assert "`end: stopped (SIGTERM)` first" in usage
    assert "143, 129 or 130 stopped by SIGTERM, SIGHUP or SIGINT" in usage


def test_a_held_lock_says_so_in_the_retry_line(fake):
    # Exit 5 is no stopped pass: another run holds the discovery lock, and the line says that is what it waits out.
    r = _run(fake, "--wait-minutes", "5", codes=[5, 0])
    assert r["code"] == 0, r["out"]
    assert "another run holds a lock (zotwise exit 5); next one in 5 min" in r["out"], r["out"]
    assert "stopped pass; next one" not in r["out"]


def test_on_macos_caffeinate_watches_the_scripts_own_pid(fake):
    # Not restarted under caffeinate: the script stays the process a signal reaches (its trap writes the end line),
    # and caffeinate watches that pid.
    env = {k: v for k, v in fake["env"].items() if k != "REMATCH_RUN_CAFFEINATED"}
    bin_dir = fake["dir"].parent / "bin"
    for name, body in (("uname", "#!/bin/sh\necho Darwin\n"),
                       ("caffeinate", '#!/usr/bin/env bash\necho "$*" >> "$FAKE_DIR/caffeinate"\n')):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    (fake["dir"] / "codes").write_text("0\n")
    proc = script_procs.start(["bash", str(SCRIPT)], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True)
    out, _ = script_procs.finish(proc, timeout=120)
    assert proc.returncode == 0, out
    end = time.time() + 10
    while not (fake["dir"] / "caffeinate").exists() and time.time() < end:
        time.sleep(0.05)
    assert (fake["dir"] / "caffeinate").read_text().splitlines() == [f"-i -w {proc.pid}"]
    assert "exec caffeinate" not in SCRIPT.read_text()


def _signalled(fake, signum: int, group: bool = False, second: int = 0, codes: List[Any] = ()) -> Dict[str, Any]:
    """Starts the script, waits for the fake to say it is blocked (a pass, or with $FAKE_DIR/sleep_blocks the wait
    after one), and sends the signal: to the script alone, or with `group` to its whole process group, as the app's
    Stop does (the script leads its group, from script_procs.start). `second`: once the fake is stopping, that
    signal the same way, as a restart may send while the run cleans up."""
    (fake["dir"] / "codes").write_text("".join(f"{c}\n" for c in codes))
    proc = script_procs.start(["bash", str(SCRIPT), "--wait-minutes", "5"], env=fake["env"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def send(sig: int) -> None:
        if group:
            os.killpg(proc.pid, signal.Signals(sig))
        else:
            proc.send_signal(signal.Signals(sig))

    def wait_for(name: str) -> None:
        end = time.time() + 90
        while not (fake["dir"] / name).exists():
            if proc.poll() is not None or time.time() >= end:
                # Read only once the group is gone, so nothing left holding the pipe keeps the read waiting.
                script_procs.kill_group(proc)
                raise AssertionError(f"never {name}: " + proc.communicate(timeout=10)[0])
            time.sleep(0.05)
    try:
        wait_for("blocked")
        send(signum)
        if second:
            wait_for("stopping")
            send(second)
        proc.wait(timeout=90)
    finally:
        script_procs.kill_group(proc)
    out = proc.communicate(timeout=10)[0]

    def read(name: str) -> List[str]:
        path = fake["dir"] / name
        return path.read_text().splitlines() if path.exists() else []
    logs = list((fake["data"] / "logs").glob("rematch-*.log"))
    log = logs[0].read_text().splitlines() if logs else []
    return {"code": proc.returncode, "out": out, "calls": read("calls"), "signals": read("signals"),
            "sleeps": read("sleeps"), "log": [x.split(" ", 2)[2] if x[:2] == "20" else x for x in log]}


@pytest.mark.timeout(120)
@pytest.mark.parametrize("signum,sig,code,passed", [(15, "SIGTERM", 143, "TERM"), (1, "SIGHUP", 129, "HUP"),
                                                    (2, "SIGINT", 130, "TERM")])
def test_a_signal_during_a_pass_writes_the_end_line_first_and_tells_zotwise(fake, signum, sig, code, passed):
    (fake["dir"] / "block").touch()
    (fake["dir"] / "slow_stop").touch()
    r = _signalled(fake, signum)
    assert r["code"] == code, r["out"]
    # The end line before zotwise's own last line: it is written at once, then zotwise is given time to end.
    end = r["log"].index(f"end: stopped ({sig})")
    assert r["log"].index(f"fake zotwise: stopped on SIG{passed}") > end, r["log"]
    # A Ctrl-C reaches zotwise as SIGTERM, since a command started in the background ignores SIGINT.
    assert r["signals"] == [passed]
    assert script_procs.session_gone(fake["dir"])
    # No second pass and no wait.
    assert r["calls"] == ["discovery alerts rematch"] and r["sleeps"] == []
    assert f"end: stopped ({sig})" in r["out"]


@pytest.mark.timeout(120)
def test_a_stop_of_the_whole_group_and_a_second_signal_end_the_script_once(fake):
    # The app's Stop reaches the script and zotwise together; a SIGHUP lands while zotwise is still stopping.
    (fake["dir"] / "block").touch()
    (fake["dir"] / "slow_stop").touch()
    r = _signalled(fake, 15, group=True, second=1)
    assert r["code"] == 143, r["out"]
    assert [x for x in r["log"] if x.startswith("end: ")] == ["end: stopped (SIGTERM)"], r["log"]
    assert r["signals"] == ["TERM"] and script_procs.session_gone(fake["dir"])


@pytest.mark.timeout(120)
def test_a_signal_during_the_wait_between_passes_ends_it_at_once(fake):
    (fake["dir"] / "sleep_blocks").touch()
    started = time.time()
    r = _signalled(fake, 15, codes=[1, 0])
    assert r["code"] == 143, r["out"]
    assert r["log"][-1] == "end: stopped (SIGTERM)", r["log"]
    assert r["calls"] == ["discovery alerts rematch"] and r["sleeps"] == ["300"]
    assert time.time() - started < 60
