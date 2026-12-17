"""`zotwise --help` lists `--version`, which prints the version and commit and keeps no run log."""

import pytest

from zotwise import cli


def test_the_top_help_names_version(capsys) -> None:
    with pytest.raises(SystemExit) as stop:
        cli.main(["--help"])
    assert stop.value.code == 0
    out = capsys.readouterr().out
    assert "--version" in out and "commit" in out


def test_version_after_a_command_is_refused_not_ignored(capsys) -> None:
    # Only `zotwise --version` prints it; written after a command it would otherwise be dropped silently.
    with pytest.raises(SystemExit) as stop:
        cli.main(["all", "--version"])
    assert stop.value.code == 2
    assert "--version" in capsys.readouterr().err
