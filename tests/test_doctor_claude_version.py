"""`zotwise doctor` warns when the installed Claude Code is older than a configured model needs."""

import json
from pathlib import Path

import pytest

from zotwise.config import Config
from zotwise.doctor import checks as c
from zotwise.doctor.command import run_checks

NEW, OLDER = "claude-opus-5-6", "claude-opus-5-5"
STEP_MODELS = ("model", "consolidate_model", "summary_model", "equations_model", "map_model", "triage_model",
               "ask_model")
FALLBACK_LISTS = ("extract_refusal_models", "summary_refusal_models", "equations_refusal_models",
                  "consolidate_refusal_models", "map_refusal_models", "triage_refusal_models")


def _probes(version: str, home: Path = Path("/nonexistent")) -> c.Probes:
    def run(cmd):
        if list(cmd) == ["claude", "--version"]:
            return 0, version
        if list(cmd[:3]) == ["claude", "auth", "status"]:
            return 0, json.dumps({"loggedIn": True, "authMethod": "claude.ai"})
        return 1, ""
    return c.Probes(run=run, http_ok=lambda url: False, which=lambda _name: "/usr/bin/claude", home=home,
                    local_writes=lambda root: "down")


def _config(**settings) -> Config:
    """Every step on a model with no minimum version, then `settings`, so one setting alone decides the result."""
    base = {name: OLDER for name in STEP_MODELS} | {name: () for name in FALLBACK_LISTS}
    return Config(vault_root=Path("v"), data_dir=Path("d"), **(base | settings))


def test_an_older_claude_code_warns_with_the_model_both_versions_and_the_fix():
    found = c.claude_cli(_probes("2.1.334 (Claude Code)"), _config(model=NEW))
    assert found.status == c.WARN and found.fix == "claude update"
    assert NEW in found.detail and "2.1.354" in found.detail and "2.1.334" in found.detail


# 2.1.1000 sorts before 2.1.354 as text: versions are compared as numbers.
@pytest.mark.parametrize("version", ["2.1.354", "2.1.1000", "2.2.0", "3.0.0"])
def test_a_new_enough_claude_code_is_ok(version):
    found = c.claude_cli(_probes(f"{version} (Claude Code)"), _config(model=NEW))
    assert found.status == c.OK and found.detail == f"{version} (Claude Code)" and found.fix == ""


@pytest.mark.parametrize("key", STEP_MODELS)
def test_each_steps_model_counts(key):
    assert c.claude_cli(_probes("2.1.334 (Claude Code)"), _config(**{key: NEW})).status == c.WARN


@pytest.mark.parametrize("key", FALLBACK_LISTS)
def test_a_model_only_in_a_fallback_list_counts(key):
    cfg = _config(**{key: (("claude-opus-5", "high"), (NEW, "high"))})
    found = c.claude_cli(_probes("2.1.334 (Claude Code)"), cfg)
    assert found.status == c.WARN and NEW in found.detail


@pytest.mark.parametrize("text", ["", "development build", "2.1 (Claude Code)"])
def test_a_version_it_cannot_read_is_not_a_warning(text):
    assert c.claude_cli(_probes(text), _config(model=NEW)).status == c.OK


def test_a_model_not_in_the_table_is_not_a_warning():
    assert c.claude_cli(_probes("1.0.0 (Claude Code)"), _config(model="claude-unknown-1")).status == c.OK


def test_without_a_config_only_the_command_is_checked():
    found = c.claude_cli(_probes("2.1.334 (Claude Code)"))
    assert found.status == c.OK and found.detail == "2.1.334 (Claude Code)"


def test_the_whole_doctor_run_hands_the_check_the_config(tmp_path):
    (tmp_path / "data").mkdir()
    path = tmp_path / "config.toml"
    path.write_text(f'vault_root = "{tmp_path}"\ndata_dir = "{tmp_path / "data"}"\nmodel = "{NEW}"\n')
    found = run_checks(True, _probes("2.1.334 (Claude Code)", tmp_path), path, tmp_path)
    assert [x.status for x in found if x.name == "claude"] == [c.WARN]
