"""`zotero` takes no --dry-run, whichever subcommand: the refusal names the command, not one subcommand."""

import pytest

from zotwise import cli


@pytest.mark.parametrize("sub", ["inventory", "authorize"])
def test_zotero_dry_run_is_refused_for_every_subcommand(sub, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["zotero", sub, "--dry-run"])
    assert exc.value.code == 2
    assert "`zotero` has no --dry-run" in capsys.readouterr().err


def test_the_command_list_names_zotero_authorize():
    assert "zotwise zotero authorize" in (cli.__doc__ or "")
