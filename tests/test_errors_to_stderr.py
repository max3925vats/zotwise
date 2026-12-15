"""Errors and alerts go to stderr, so a caller that pipes stdout (or keeps only its last line) still sees them."""

import io
import sys

from zotwise import console
from zotwise.console import Console
from zotwise.output_flags import LastLine


def test_a_console_error_goes_to_err_and_the_log(tmp_path):
    out, err = io.StringIO(), io.StringIO()
    with Console(out, err, tmp_path / "r.log", False, live=False).running() as con:
        con.line("a normal line")
        con.error("failed K2: no PDF")
    assert "failed K2" not in out.getvalue()
    assert err.getvalue().splitlines() == ["failed K2: no PDF"]
    assert "a normal line" in out.getvalue()
    assert "failed K2: no PDF" in (tmp_path / "r.log").read_text()


def test_an_alert_through_the_console_goes_to_err(tmp_path):
    out, err = io.StringIO(), io.StringIO()
    with Console(out, err, None, False, live=False).running():
        console.alert("Zotero is not running")
        console.alert("refused", out)                 # the console's own stream, named
    assert out.getvalue() == ""
    assert err.getvalue().splitlines() == ["Zotero is not running", "refused"]


def test_an_alert_with_no_console_goes_to_stderr(capsys):
    console.alert("no stream given")
    console.alert("stdout named", sys.stdout)
    got = capsys.readouterr()
    assert got.out == ""
    assert got.err.splitlines() == ["no stream given", "stdout named"]


def test_an_alert_to_a_callers_own_stream_stays_there(capsys, tmp_path):
    mine = io.StringIO()
    console.alert("collected", mine)
    with Console(io.StringIO(), io.StringIO(), None, False, live=False).running():
        console.alert("collected in a run", mine)
    assert mine.getvalue().splitlines() == ["collected", "collected in a run"]
    got = capsys.readouterr()
    assert got.out == "" and got.err == ""


def test_under_quiet_an_alert_with_no_console_still_reaches_stderr(capsys, monkeypatch):
    sink = LastLine(sys.stdout)
    monkeypatch.setattr(sys, "stdout", sink)
    console.alert("an error under --quiet")
    console.alert("named the stand-in", sink)
    console.say("the last line")
    sink.finish()
    monkeypatch.setattr(sys, "stdout", sink.real)
    got = capsys.readouterr()
    assert got.out.splitlines() == ["the last line"]
    assert got.err.splitlines() == ["an error under --quiet", "named the stand-in"]


def test_under_quiet_a_console_error_reaches_err(tmp_path):
    real, err = io.StringIO(), io.StringIO()
    sink = LastLine(real)
    with Console(sink, err, None, False, live=False).running():
        console.alert("failed K2", sink)
        console.result("done: 0 ok, 1 failed")
    sink.finish()
    assert err.getvalue().splitlines() == ["failed K2"]
    assert real.getvalue().splitlines() == ["done: 0 ok, 1 failed"]
