"""The `[usage]` table, per-task sub-tables, and the old keys mapped in with a warning."""

from pathlib import Path

import pytest

from zotwise import config as config_module
from zotwise.config import ConfigError, load_config
from zotwise.usage_caps import TASKS, caps_for


def _cfg(tmp_path: Path, text: str = ""):
    path = tmp_path / "config.toml"
    path.write_text(f'vault_root = "{tmp_path / "v"}"\ndata_dir = "{tmp_path / "d"}"\n{text}', encoding="utf-8")
    return load_config(path)


@pytest.fixture(autouse=True)
def fresh_warnings(monkeypatch):
    # Each test sees its own warnings: the module prints each one once per process.
    monkeypatch.setattr(config_module, "_WARNED", set())


@pytest.mark.parametrize("task", TASKS)
def test_no_table_gives_the_built_in_caps_for_every_task(tmp_path, task):
    caps = caps_for(_cfg(tmp_path), task)
    assert (caps.five_hour_max, caps.weekly_max, caps.max_wait_hours) == (90, 60, 6)
    assert {caps.five_hour_source, caps.weekly_source, caps.max_wait_source} == {"built-in"}


def test_a_task_table_overrides_only_its_own_keys(tmp_path):
    cfg = _cfg(tmp_path, "[usage]\nweekly_max = 70\nmax_wait_hours = 3\n[usage.ingest]\nweekly_max = 50\n")
    ingest, summaries = caps_for(cfg, "ingest"), caps_for(cfg, "summaries")
    assert (ingest.five_hour_max, ingest.weekly_max, ingest.max_wait_hours) == (90, 50, 3)
    assert (ingest.five_hour_source, ingest.weekly_source, ingest.max_wait_source) == \
        ("built-in", "[usage.ingest]", "[usage]")
    assert (summaries.weekly_max, summaries.weekly_source) == (70, "[usage]")


@pytest.mark.parametrize("text, says", [
    ("[usage]\nweekly = 50\n", "weekly"),
    ("[usage.ingset]\nweekly_max = 50\n", "ingset"),
    ("[usage.triage]\nfive_hour = 50\n", "five_hour"),
    ("[usage]\nweekly_max = 120\n", "weekly_max must be a percent"),
    ("[usage.ask_eval]\nmax_wait_hours = -1\n", "max_wait_hours must be 0 or more"),
    ("usage = 5\n", "usage must be a table"),
])
def test_unknown_or_bad_keys_are_config_errors_naming_them(tmp_path, text, says):
    with pytest.raises(ConfigError, match=says):
        _cfg(tmp_path, text)


def test_old_weekly_run_keys_become_the_usage_defaults_with_one_warning_each(tmp_path, capsys):
    cfg = _cfg(tmp_path, "[weekly_run]\nfive_hour_max = 80\nweekly_max = 55\n")
    caps = caps_for(cfg, "consolidate")
    assert (caps.five_hour_max, caps.weekly_max) == (80, 55)
    assert (caps.five_hour_source, caps.weekly_source) == ("[weekly_run] five_hour_max", "[weekly_run] weekly_max")
    err = capsys.readouterr().err
    assert err.count("warning:") == 2
    assert "[weekly_run] weekly_max has moved to weekly_max in [usage]" in err
    _cfg(tmp_path, "[weekly_run]\nfive_hour_max = 80\nweekly_max = 55\n")
    assert capsys.readouterr().err == ""         # once per process


def test_old_ask_keys_become_usage_ask_eval(tmp_path, capsys):
    cfg = _cfg(tmp_path, "ask_weekly_max = 95\n[usage]\nweekly_max = 50\n")
    assert (caps_for(cfg, "ask_eval").weekly_max, caps_for(cfg, "ask_eval").weekly_source) == (95, "ask_weekly_max")
    assert caps_for(cfg, "ingest").weekly_max == 50
    assert "ask_weekly_max has moved to weekly_max in [usage.ask_eval]" in capsys.readouterr().err


def test_new_wins_over_old_and_the_warning_says_so(tmp_path, capsys):
    cfg = _cfg(tmp_path, "ask_weekly_max = 95\n[usage]\nweekly_max = 50\n[usage.ask_eval]\nweekly_max = 40\n"
                         "[weekly_run]\nweekly_max = 70\n")
    assert caps_for(cfg, "ask_eval").weekly_max == 40
    assert (caps_for(cfg, "ingest").weekly_max, caps_for(cfg, "ingest").weekly_source) == (50, "[usage]")
    err = capsys.readouterr().err
    assert "[weekly_run] weekly_max is set, and so is weekly_max in [usage], which wins" in err
    assert "ask_weekly_max is set, and so is weekly_max in [usage.ask_eval], which wins" in err


def test_flags_win_and_both_at_100_turn_the_check_off(tmp_path):
    caps = caps_for(_cfg(tmp_path, "[usage.triage]\nweekly_max = 30\n"), "triage")
    flagged = caps.with_flags(weekly_max=45)
    assert (flagged.weekly_max, flagged.weekly_source, flagged.five_hour_source) == (45, "--weekly-max", "built-in")
    assert not flagged.off and caps.with_flags(100, 100).off
    assert "weekly max 45% (--weekly-max)" in flagged.describe()


def test_the_example_config_loads_without_warnings(tmp_path, capsys):
    # config.example.toml carries [usage] and none of the old keys.
    text = (config_module.REPO_ROOT / "config.example.toml").read_text(encoding="utf-8")
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    cfg = load_config(path)
    assert caps_for(cfg, "ingest").weekly_source == "[usage]"
    assert "warning" not in capsys.readouterr().err
