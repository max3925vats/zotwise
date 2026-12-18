"""Every zotwise command ends its run log with `exit: N`, and History reads that line first.

A command typed in a terminal has no job record of its exit code, so without the line its result could only be
guessed from the log's last words and its run record; a run that exited 1 without an exception read finished.
"""
from __future__ import annotations

import signal
from pathlib import Path
from typing import Callable, List

import pytest

from zotwise import cli
from zotwise.console import run_console, step
from zotwise.control import results
from zotwise.lock import Interrupted


def _typed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: Callable[[], int]) -> List[str]:
    """Run cli.main with a stand-in command that opens a run console, does `body` inside it and returns or raises
    what `body` does; give back the lines of the run log it kept."""
    def command(argv: List[str]) -> int:
        with run_console(tmp_path, "20261218T120000Z-summaries"):
            step("summaries: 3 concepts")
            return body()

    monkeypatch.setattr(cli, "_dispatch_output", command)
    try:
        cli.main(["summaries"])
    except Exception:   # noqa: BLE001  (an exception leaves main as Python's own ending would)
        pass
    return (tmp_path / "logs" / "runs" / "20261218T120000Z-summaries.log").read_text().splitlines()


@pytest.mark.parametrize("code", [0, 1, 2, 3])
def test_a_typed_command_writes_its_exit_code_last(tmp_path, monkeypatch, code):
    lines = _typed(tmp_path, monkeypatch, lambda: code)
    assert lines[-1] == f"exit: {code}"
    assert sum(line.startswith("exit: ") for line in lines) == 1


def test_a_stop_by_signal_writes_128_plus_the_signal(tmp_path, monkeypatch):
    def stopped() -> int:
        raise Interrupted(signal.SIGTERM)

    lines = _typed(tmp_path, monkeypatch, stopped)
    assert lines[-1] == f"exit: {128 + signal.SIGTERM}"
    assert any("interrupted (SIGTERM)" in line for line in lines[:-1])


def test_an_exception_writes_exit_1(tmp_path, monkeypatch):
    def broke() -> int:
        raise RuntimeError("boom")

    lines = _typed(tmp_path, monkeypatch, broke)
    assert lines[-1] == "exit: 1"
    assert any("run ended by an exception" in line for line in lines)


def test_a_command_that_keeps_no_run_log_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_dispatch_output", lambda argv: 0)
    assert cli.main(["control", "status"]) == 0
    assert not (tmp_path / "logs").exists()


# The classifier: the exit line first, the log's own end and the run record only for older logs.

LOG = ["2026-12-18 12:00:00 INFO zotwise: summaries: 3 concepts", "2026-12-18 12:05:00 INFO zotwise: done: 3 written"]


@pytest.mark.parametrize("code, result", [(0, "finished"), (1, "error"), (2, "error"), (3, "stopped")])
def test_history_reads_the_exit_line(code, result):
    got, why = results.log_result([*LOG, f"exit: {code}"], None, live=False)
    assert got == result
    if code == 3:
        assert why == "stopped at a usage cap"


def test_exit_1_without_an_exception_is_an_error_not_finished():
    # The case an exit line exists for: the log ends normally, no record says anything, yet the command failed.
    assert results.log_result([*LOG, "exit: 1"], None, live=False) == ("error", "exit 1")
    assert results.log_result(LOG, None, live=False) == ("finished", "finished")


def test_a_signal_keeps_its_name():
    tail = [*LOG, "2026-12-18 12:06:00 ERROR zotwise.run: interrupted (SIGTERM)", "exit: 143"]
    assert results.log_result(tail, None, live=False) == ("stopped", "stopped by SIGTERM")


def test_an_exception_keeps_its_words():
    tail = [*LOG, "2026-12-18 12:06:00 ERROR zotwise.console: run ended by an exception", "Traceback ...",
            "RuntimeError: boom", "exit: 1"]
    assert results.log_result(tail, None, live=False) == ("error", "ended by an exception")


def test_a_refused_consolidate_still_reads_stopped():
    # A consolidate the safety check refused exits 1 too; its record's refused outcome tells it apart.
    record = {"type": "consolidate", "outcome": "refused"}
    assert results.log_result([*LOG, "exit: 1"], record, live=False) == ("stopped", results.REFUSED_PARTWAY)


def test_the_record_words_a_cap_stop():
    record = {"type": "summaries", "stopped": "usage or rate limit reached"}
    assert results.log_result([*LOG, "exit: 3"], record, live=False) == ("stopped", "usage limit")


def test_an_exit_line_means_the_run_is_over_whatever_the_lock_says():
    assert results.log_result([*LOG, "exit: 0"], None, live=True) == ("finished", "exit 0")


def test_an_old_log_falls_back_to_its_end_and_record():
    tail = [*LOG, "2026-12-18 12:06:00 ERROR zotwise.run: interrupted (SIGTERM)"]
    assert results.log_result(tail, None, live=False) == ("stopped", "stopped by SIGTERM")
    record = {"type": "run", "error": "Zotero not running"}
    assert results.log_result(LOG, record, live=False) == ("error", "Zotero not running")
    assert results.log_result(LOG, None, live=True) == ("running", "running")
