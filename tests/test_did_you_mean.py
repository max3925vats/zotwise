"""No prefix guessing, "did you mean" for an unknown option or command, and hints for a suspicious value typed with
a short letter (the long spelling of the same value runs)."""

import pytest

from zotwise import cli
from zotwise.cli_args import Parser, known_models, suspicious
from zotwise.run_options import add_model_options, add_route_options, add_session_options


def _parser() -> Parser:
    p = Parser(prog="zotwise x")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--limit", type=int)
    add_model_options(p)
    add_session_options(p)
    add_route_options(p, "extract_route")
    return p


def _refused(argv, capsys) -> str:
    with pytest.raises(SystemExit) as exc:
        _parser().parse_args(argv)
    assert exc.value.code == 2
    err = capsys.readouterr().err.strip()
    assert len(err.splitlines()) == 1          # one line, the reason last (auto_run.sh shows the last line)
    return err


def test_a_prefix_is_no_longer_taken_for_the_option(capsys):
    assert _refused(["--mod", "m"], capsys) == "zotwise x: unknown option --mod; did you mean --model?"


def test_a_misspelt_option_gets_the_closest_names(capsys):
    assert _refused(["--weeky-max", "50"], capsys).endswith("unknown option --weeky-max; did you mean --weekly-max?")


def test_a_misspelt_choice_gets_the_closest_value(capsys):
    assert "unknown value 'batchapi'; did you mean batch_api?" in _refused(["-r", "batchapi"], capsys)


@pytest.mark.parametrize("argv, hint", [
    (["-w", "85"], "did you mean -W 85, the weekly cap (--weekly-max 85)?"),
    (["-w85"], "did you mean -W 85"),
    (["-W", "4"], "did you mean -w 4 workers? Write --weekly-max 4 if you meant the cap"),
    (["-H", "4"], "Write --five-hour-max 4"),
    (["-l", "0"], "a limit must be at least 1"),
    (["-U", "0"], "write --usd-total 0 if you meant it"),
])
def test_a_suspicious_short_value_is_refused_with_the_long_form_to_use(argv, hint, capsys):
    assert hint in _refused(argv, capsys)


def test_the_long_form_of_a_suspicious_value_runs():
    a = _parser().parse_args(["--weekly-max", "4", "--limit", "0", "--usd-total", "0"])
    assert (a.weekly_max, a.limit, a.usd_total) == (4, 0, 0)


@pytest.mark.parametrize("argv", [["-w", "9"], ["--workers", "9"], ["--workers", "0"]])
def test_workers_are_one_to_eight_in_either_spelling(argv, capsys):
    err = _refused(argv, capsys)
    assert ("from 1 to 8" in err) or ("workers go from 1 to 8" in err)


def test_a_near_miss_model_name_with_m_gets_the_known_names(capsys, monkeypatch):
    # No config.toml read: the machine's own config would change the names, and it holds secrets.
    from zotwise import config as config_mod

    def no_config(*a, **k):
        raise config_mod.ConfigError("no config in this test")
    monkeypatch.setattr(config_mod, "load_config", no_config)
    assert {"claude-opus-5", "claude-opus-5-5", "claude-opus-5-6"} <= set(known_models())
    err = _refused(["-m", "claude-opus5"], capsys)
    assert "did you mean claude-opus-5" in err and "Write --model claude-opus5 to use it anyway" in err
    assert _parser().parse_args(["--model", "claude-opus5"]).model == "claude-opus5"
    assert _parser().parse_args(["-m", "some-new-model-name"]).model == "some-new-model-name"   # not near: as today
    assert suspicious("-m", "claude-opus-5") is None


def test_an_unknown_command_gets_the_closest_command(capsys):
    assert cli.main(["ingset", "status"]) == 2
    assert capsys.readouterr().err.strip() == "zotwise: unknown command 'ingset'; did you mean ingest?"


def test_a_subcommand_says_did_you_mean_with_its_own_options(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["discovery", "triage", "--rout", "x"])
    assert exc.value.code == 2
    assert capsys.readouterr().err.strip() == "zotwise discovery triage: unknown option --rout; did you mean --route?"


def test_a_model_one_version_step_from_a_known_one_is_not_a_typo():
    assert suspicious("-m", "claude-sonnet-5") is None
