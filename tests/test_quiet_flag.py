"""--quiet: the start line of model work, the live line, one result line; errors always; never with --verbose."""

import io
import sys

import pytest

from zotwise import cli, console, sessions
from zotwise.console import Console
from zotwise.output_flags import BOTH, LastLine, split_flags
from zotwise.run_lines import start_line


@pytest.mark.parametrize("argv, rest, verbose, quiet", [
    (["db", "status", "-q"], ["db", "status"], False, True),
    (["--quiet", "ingest", "--dry-run"], ["ingest", "--dry-run"], False, True),
    (["ingest", "-nq"], ["ingest", "-n"], False, True),
    (["ingest", "-qv"], ["ingest"], True, True),
    (["ingest", "--verbose"], ["ingest"], True, False),
    (["ingest", "-1"], ["ingest", "-1"], False, False),               # not a bundle of letters
    (["ask", "--", "-q"], ["ask", "--", "-q"], False, False),         # after --, passed on untouched
    (["ingest", "-cDevelopment"], ["ingest", "-cDevelopment"], False, False),   # a letter and its value
    (["experiment", "-Nquick"], ["experiment", "-Nquick"], False, False),
])
def test_flags_are_taken_off_in_any_spelling(argv, rest, verbose, quiet):
    assert split_flags(argv) == (rest, verbose, quiet)


@pytest.mark.parametrize("argv", [["db", "status", "-q", "-v"], ["--verbose", "ingest", "--quiet"], ["ingest", "-qv"]])
def test_quiet_and_verbose_together_are_refused_before_anything_runs(argv, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_dispatch", lambda a: pytest.fail("ran"))
    assert cli.main(argv) == 2
    assert capsys.readouterr().err.strip() == BOTH


def test_a_quiet_run_prints_the_start_line_and_the_result_only(tmp_path):
    out, err = io.StringIO(), io.StringIO()
    con = Console(out, err, tmp_path / "r.log", False, live=False, quiet=True)
    sessions.configure(sessions.Settings(workers=2))
    with con.running():
        con.line("Ingest run X: 3 queued of 3 eligible\n" + start_line("m", "high"))
        con.line("ok  K1")
        con.error("failed K2: no PDF")
        con.result("done: 1 ok, 1 failed")
    assert out.getvalue().splitlines() == [
        "Start: model m, effort high, route subscription, 2 workers; caps 5-hour 90%, weekly 60%",
        "done: 1 ok, 1 failed"]
    assert err.getvalue().splitlines() == ["failed K2: no PDF"]              # errors print under --quiet, on stderr
    assert "ok  K1" in (tmp_path / "r.log").read_text()               # the log keeps everything


def test_with_no_result_line_the_last_line_stands_for_it(tmp_path):
    out = io.StringIO()
    con = Console(out, io.StringIO(), tmp_path / "r.log", False, live=False, quiet=True)
    with con.running():
        con.line("Index: 3 concepts")
        con.line("Hubs: 3, 0 written")
    assert out.getvalue() == "Hubs: 3, 0 written\n"


def test_output_that_bypasses_the_console_prints_its_last_line(monkeypatch, capsys):
    def status(argv):
        sys.stdout.write("Corpus database x\nSchema version 5\nBuilt today\n")
        return 0
    monkeypatch.setattr(cli, "_dispatch", status)
    assert cli.main(["db", "status", "-q"]) == 0
    assert capsys.readouterr().out == "Built today\n"


def test_the_ask_server_is_never_cut_down(monkeypatch, capsys):
    def server(argv):
        sys.stdout.write('{"jsonrpc": "2.0"}\n{"jsonrpc": "2.0", "id": 1}\n')
        return 0
    monkeypatch.setattr(cli, "_dispatch", server)
    assert cli.main(["mcp", "-q"]) == 0
    assert capsys.readouterr().out.count("jsonrpc") == 2


def test_a_console_on_the_quiet_stand_in_prints_to_the_stream_beneath(tmp_path):
    real = io.StringIO()
    sink = LastLine(real)
    con = Console(sink, io.StringIO(), None, False, live=False)
    assert con.quiet and con.out is real
    with con.running():
        con.result("done: 2 ok")
    sink.finish()                                   # the result was shown: nothing more
    assert real.getvalue() == "done: 2 ok\n" and console.current() is None


def test_quiet_help_prints_the_whole_help(capsys):
    with pytest.raises(SystemExit):
        cli.main(["-q", "ingest", "--help"])
    out = capsys.readouterr().out
    assert out.startswith("usage: zotwise ingest") and "examples:" in out


def test_after_the_result_line_only_later_output_can_follow(tmp_path):
    out = io.StringIO()
    con = Console(out, io.StringIO(), tmp_path / "r.log", False, live=False, quiet=True)
    with con.running():
        con.result("done: 2 ok")
        con.line("Usage now: 5-hour 1%, weekly 2%")
    assert out.getvalue() == "done: 2 ok\n"


def test_ingest_help_needs_no_config(monkeypatch, capsys):
    """A new install reads --help before it has a config.toml."""
    from zotwise.ingest import command as ingest_command
    from zotwise.config import ConfigError

    def missing():
        raise ConfigError("config.toml not found")
    monkeypatch.setattr(ingest_command, "load_config", missing)
    with pytest.raises(SystemExit):
        cli.main(["ingest", "--help"])
    assert capsys.readouterr().out.startswith("usage: zotwise ingest")
    assert cli.main(["ingest", "status"]) == 1
