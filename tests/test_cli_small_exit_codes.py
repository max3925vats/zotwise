"""Exit codes of two small refusals at the command line, each read by the scripts and the app."""

import io

import pytest

from zotwise import cli
from zotwise.checks import command as checks_command
from zotwise.config import ConfigError


@pytest.mark.parametrize("command", ["render", "hubs", "index", "all"])
def test_a_config_error_exits_1_with_the_reason(command, monkeypatch, caplog):
    # 1: an error the user fixes in config.toml, not 2 (unreachable or arguments refused).
    def broken(*args, **kwargs):
        raise ConfigError("config.toml: vault_root: no such folder")
    monkeypatch.setattr(cli, "load_config", broken)
    assert cli.main([command]) == 1
    # Logged as an error, which the command line sends to stderr.
    assert any(r.levelname == "ERROR" and "vault_root: no such folder" in r.getMessage() for r in caplog.records)


def test_calibrate_with_a_sample_of_one_is_an_argument_refused(capsys):
    with pytest.raises(SystemExit) as stop:
        checks_command.calibrate_main(["--sample", "1"], io.StringIO())
    assert stop.value.code == 2
    assert "--sample must be at least 2" in capsys.readouterr().err
