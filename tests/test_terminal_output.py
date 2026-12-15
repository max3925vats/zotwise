"""Terminal output: plain lines when not a terminal, errors and
failures always shown, warnings only with --verbose, every run's full log in logs/runs/, the summary's caps.
No test runs claude."""

import io
import logging
import os
import pty
from pathlib import Path

import pytest

from zotwise import cli, console
from zotwise.console import Console, run_console
from zotwise.ingest import driver
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.report import RunReport
from zotwise.ingest.summary import capped, summary
from zotwise.refs.run import Clients

from ingest_fakes import FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path: Path, monkeypatch):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    for key, added in (("KOK", "2025-03-01"), ("KFAIL", "2025-02-01")):
        z.item(key, added=added)
    real = driver.render_corpus

    def render_with_an_error(*args, **kwargs):
        # An error from inside a step, as a broken note would log it; the render itself goes on.
        logging.getLogger("renderer").error("FAILED KOK.json: a forced render error")
        return real(*args, **kwargs)
    monkeypatch.setattr(driver, "render_corpus", render_with_an_error)
    return z, config(tmp_path)


def _run(env, verbose):
    z, cfg = env
    out = io.StringIO()
    code = run_ingest(cfg, Options(verbose=verbose), fetch=z, extractor=FakeExtractor({"KFAIL": "failed_reply"}),
                      out=out, refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    return code, out.getvalue()


def _run_log(cfg) -> str:
    logs = sorted((cfg.data_dir / "logs" / "runs").glob("*.log"))
    assert len(logs) == 1
    return logs[0].read_text()


def test_plain_output_shows_the_error_and_the_failure_and_no_warning(env, capsys):
    z, cfg = env
    code, text = _run(env, verbose=False)
    err = capsys.readouterr().err
    assert code == 0
    # Not a terminal: no bar, no spinner, no escape codes; one plain line per finished paper.
    assert "\r" not in text and "\x1b[" not in text
    assert "\nok             KOK  Title of KOK  " in text
    assert "\nfailed         KFAIL  Title of KFAIL  0s  (" in text
    assert "  failed KFAIL: " in text                                     # the failure again in the summary
    assert "ERROR FAILED KOK.json: a forced render error" in err          # errors always print
    assert "WARNING" not in text and "WARNING" not in err and "INFO" not in err
    # The hidden warnings are counted on the last line, with the log's path.
    last = text.rstrip().splitlines()[-1]
    assert last.startswith(f"Log: {cfg.data_dir / 'logs' / 'runs'}") and "warnings hidden, --verbose shows them" in last
    # The log holds everything, whatever the flag: the warnings, the error, the printed lines.
    log = _run_log(cfg)
    assert "WARNING zotwise.ingest.extract: KOK: page count failed" in log
    assert "ERROR renderer: FAILED KOK.json: a forced render error" in log
    assert "INFO renderer: pass B:" in log and "Summary: 1 ok, 1 failed" in log


def test_verbose_shows_the_warnings_and_the_log_holds_them_too(env, capsys):
    z, cfg = env
    code, text = _run(env, verbose=True)
    err = capsys.readouterr().err
    assert "WARNING KOK: page count failed" in err and "INFO pass B:" in err
    assert "ERROR FAILED KOK.json: a forced render error" in err
    assert "warnings hidden" not in text
    assert "WARNING zotwise.ingest.extract: KOK: page count failed" in _run_log(cfg)


def test_the_summary_caps_key_lists_at_five():
    keys = [f"K{i}" for i in range(1, 8)]
    assert capped(keys) == "K1, K2, K3, K4, K5, +2 more"
    assert capped(keys, verbose=True) == ", ".join(keys)
    assert capped(keys[:5]) == "K1, K2, K3, K4, K5" and capped([]) == "none"
    r = RunReport(run_id="R", version="0.6.1", model="m", held=keys, shared=keys[:2], gone=keys)
    lines = summary(r, 75)
    assert lines[0] == "Summary: 0 ok, 0 failed, 0 refused, 0 model mismatches, 1m 15s"
    assert "Held after failures: 7 (K1, K2, K3, K4, K5, +2 more)" in lines and "Shared-PDF holds: 2 (K1, K2)" in lines
    assert "Items gone from Zotero: 7" in lines                           # other sections: a count by default
    full = summary(r, 75, verbose=True)
    assert f"Held after failures: 7 ({', '.join(keys)})" in full and "  K7" in full
    assert len(lines) <= 10


def test_the_summary_lists_papers_passed_without_a_usable_title():
    from zotwise.ingest.extract import OK, Outcome
    r = RunReport(run_id="R", version="0.6.1", model="m")
    r.outcomes = [Outcome("K1", OK, gate="title_too_short"), Outcome("K2", OK, gate="no_title"),
                  Outcome("K3", OK, gate="title_found")]
    assert "Attachment gate passed without a usable title: K1 (title_too_short), K2 (no_title)" in summary(r, 1)


def test_the_summary_tells_unreadable_records_kept_from_the_database_from_those_left_out():
    r = RunReport(run_id="R", version="0.6.1", model="m")
    r.render = {"unreadable": {"KA.json": "cannot be read as JSON", "KB.json": "cannot be read as JSON"},
                "unreadable_kept": ["KA.json"]}
    text = "\n".join(summary(r, 1))
    assert ("the index and hubs keep their concepts from the corpus database): KA.json (cannot be read as JSON)"
            in text)
    assert "no earlier rows to keep, so not in the index or hubs; notes left as they are): KB.json" in text


def test_every_command_takes_verbose_wherever_it_is_written(monkeypatch):
    seen = []
    monkeypatch.setattr("zotwise.db.command.db_main", lambda argv: seen.append((argv, console.is_verbose())) or 0)
    token = console._verbose.set(False)
    try:
        assert cli.main(["db", "--verbose", "status"]) == 0
    finally:
        console._verbose.reset(token)
    assert seen == [(["status"], True)]


def test_a_terminal_gets_the_live_line_and_colors(tmp_path):
    out = io.StringIO()
    con = Console(out, io.StringIO(), tmp_path / "x.log", verbose=False, live=True)
    with con.running():
        with con.progress(3, "papers") as bar:
            bar.active("KOK  Title of KOK")
            bar.advance()
            con.line(con.paint("ok", "ok") + " KOK")
    text = out.getvalue()
    assert "papers [######..............] 1/3  KOK  Title of KOK 0s" in text
    assert "\r\x1b[2K" in text and "\x1b[32mok\x1b[0m KOK\n" in text
    assert "KOK" in (tmp_path / "x.log").read_text()


def test_a_run_on_a_pseudo_terminal_shows_colors_on_screen_and_none_in_its_log(tmp_path):
    # A real terminal (a pty), detected by the console itself, not forced with live=True.
    master, slave = pty.openpty()
    screen = os.fdopen(slave, "w", encoding="utf-8")
    try:
        with run_console(tmp_path, "R", screen, screen, verbose=True) as con:
            assert con.live
            con.line(con.paint("ok", "ok") + " KOK")
            con.error("something failed")
            logging.getLogger("zotwise.test").warning("a warning")
        screen.flush()
        shown = os.read(master, 65536).decode()
    finally:
        screen.close()
        os.close(master)
    assert "\x1b[32mok\x1b[0m KOK" in shown and "\x1b[31m" in shown
    log = (tmp_path / "logs" / "runs" / "R.log").read_text()
    assert "ok KOK" in log and "something failed" in log and "a warning" in log
    assert "\x1b" not in log


def test_a_run_without_a_data_dir_still_counts_hidden_warnings():
    out = io.StringIO()
    with run_console(None, "R", out, io.StringIO(), verbose=False):
        logging.getLogger("zotwise.test").warning("hidden")
    assert out.getvalue() == "1 warning hidden, --verbose shows them\n"


@pytest.mark.parametrize("verbose", [False, True])
def test_library_warnings_go_to_the_log_only_and_leave_the_bar_alone(tmp_path, verbose):
    import sys
    import warnings
    # A fake library set up like transformers: its own stderr handler, not propagating.
    lib = logging.getLogger("fakelib.tokenization")
    own = logging.StreamHandler(sys.stderr)
    lib.addHandler(own)
    lib.propagate = False
    out, err = io.StringIO(), io.StringIO()
    con = Console(out, err, tmp_path / "x.log", verbose=verbose, live=True)
    try:
        with con.running():
            with con.progress(2, "papers") as bar:
                bar.active("KOK")
                # A library configured after the run began (a lazy import) is adopted when asked.
                late = logging.getLogger("fakelib.late")
                late.addHandler(logging.StreamHandler(sys.stderr))
                late.propagate = False
                console.adopt_library_loggers()
                lib.warning("Token indices sequence length is longer than the specified maximum (600 > 512)")
                late.warning("late library warning")
                warnings.warn("a python warning from a library", UserWarning)
                bar.advance()
        log = (tmp_path / "x.log").read_text()
        assert "Token indices sequence length" in log and "late library warning" in log
        assert "a python warning from a library" in log
        assert "Token indices" not in out.getvalue() + err.getvalue()
        assert "python warning" not in out.getvalue() + err.getvalue()
        # Not counted as hidden either: the last line is the log path alone.
        assert out.getvalue().rstrip("\n").endswith(f"Log: {tmp_path / 'x.log'}")
        # The library's own handlers are back after the run.
        assert own in lib.handlers and lib.propagate is False and late.propagate is False
    finally:
        lib.removeHandler(own)
        for h in list(logging.getLogger("fakelib.late").handlers):
            logging.getLogger("fakelib.late").removeHandler(h)


def test_an_error_line_is_colored_by_its_own_stream_not_by_stdout(tmp_path):
    # stdout is a terminal, stderr goes to a file: the file must get no escape codes.
    out, err = io.StringIO(), io.StringIO()
    con = Console(out, err, tmp_path / "x.log", verbose=False, live=True)
    con.error("something failed")
    assert err.getvalue() == "something failed\n"
