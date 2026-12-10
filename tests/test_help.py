"""--help for every command: exit 0, one line on what it does, at most two examples, and the commands that start
model sessions say so."""

import contextlib
import io
import re

import pytest

from zotwise import cli
from zotwise.cli_args import RESERVED, SHORT
from zotwise.help_text import HELP, MODEL

from test_short_flags import PATHS, seen  # noqa: F401  (the fixture fakes config.toml)

EXTRA = [["ingest", "status"], ["summaries", "status"], ["equations"], ["equations", "status"], ["db"],
         ["db", "build"], ["db", "status"], ["related"], ["related", "compare"], ["logs"], ["logs", "status"],
         ["logs", "slim"]]


def _help(path, monkeypatch, tmp_path) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        with pytest.raises(SystemExit) as exc:
            cli.main(path + ["--help"])
    assert exc.value.code == 0, path
    return out.getvalue()


@pytest.mark.usefixtures("seen")
@pytest.mark.parametrize("path", PATHS + EXTRA, ids=lambda p: " ".join(p) or "zotwise")
def test_help_is_a_line_options_and_at_most_two_examples(path, monkeypatch, tmp_path):
    text = _help(path, monkeypatch, tmp_path)
    assert text.startswith("usage: ")
    blocks = text.split("\n\n")
    assert len(blocks[1].splitlines()) <= 2, blocks[1]          # the line on what it does
    if "examples:" in text:
        examples = text.split("examples:\n", 1)[1].strip().splitlines()
        assert 1 <= len(examples) <= 2


def test_model_commands_say_they_start_sessions():
    for prog in ("zotwise ingest", "zotwise summaries", "zotwise equations fill", "zotwise consolidate",
                 "zotwise ask eval", "zotwise experiment run"):
        assert HELP[prog][0].endswith(MODEL), prog


@pytest.mark.usefixtures("seen")
def test_status_help_no_longer_runs_the_status(monkeypatch, tmp_path):
    text = _help(["ingest", "status"], monkeypatch, tmp_path)
    assert "usage: zotwise ingest status" in text and "Skill version" not in text


def test_every_short_flag_in_an_example_is_in_the_table():
    letters = set(SHORT.values()) | set(RESERVED)
    for prog, (_, examples) in HELP.items():
        for e in examples:
            for flag in re.findall(r"\s(-[A-Za-z])(?=\s|$)", " " + e):
                assert flag in letters, (prog, e, flag)
