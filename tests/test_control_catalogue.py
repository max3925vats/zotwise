"""The control catalogue: it covers every CLI command, each entry is well formed, and every argv it builds parses
with the CLI's own parsers."""

import re
from pathlib import Path
from typing import Any, Dict

import pytest

from zotwise.config import REPO_ROOT, ConfigError, load_config
from zotwise.control.actions import EXCLUDED, ActionError, actions, find, groups
from zotwise.control.cli_tree import cli_paths, parses
from zotwise.control.model import DRY_FLAGS, KINDS, LOCKS, PAID
from zotwise.control.params import KINDS as PARAM_KINDS, Param, ParamError, coerce
from zotwise.control.settings import ControlCaps

CAPS = ControlCaps().as_dict()
# The kinds the handoff names as destructive, and must stay so.
MUST_BE_DESTRUCTIVE = ("ingest.release", "merges.accept", "merges.reject", "merges.revert", "logs.slim.apply",
                       "consolidate", "ingest.adopt")
SAMPLE: Dict[str, Any] = {
    "key": "ABCD1234", "key_repeat": "ABCD1234=2", "merge_id": "20261201T120000Z-3", "run_id": "20261201T120000Z", "name": "trial-1",
    "model": "claude-opus-5-5", "model_effort": "claude-opus-5-5:high", "date": "2026-11-01", "month": "2026-11",
    "month_or_date": "2026-11", "ids": "1,2", "uid": "42", "text": "Chromatography", "path": "notes.txt",
    "int": 2, "float": 5, "bool": True,
}


def _sentences(text: str) -> int:
    return len([s for s in re.split(r"(?<=[.;!?])\s+", text.strip()) if s])


def _sample(param: Any) -> Any:
    if param.kind == "enum":
        return param.choices[0]
    if param.kind in ("int", "float") and param.minimum is not None:
        return max(param.minimum, 1)
    return SAMPLE[param.kind]


def test_every_cli_command_is_an_action_or_excluded() -> None:
    covered = {a.covers for a in actions()}
    missing = [" ".join(p) for p in cli_paths() if p not in covered and p[:1] not in EXCLUDED and p not in EXCLUDED]
    assert not missing, f"CLI commands with no action and not excluded: {missing}"


def test_every_action_names_a_real_command() -> None:
    real = set(cli_paths())
    wrong = [a.name for a in actions() if a.program == "zotwise" and a.covers not in real]
    assert not wrong


def test_entries_are_well_formed() -> None:
    names = [a.name for a in actions()]
    assert len(names) == len(set(names)), "duplicate action names"
    group_names = {g.name for g in groups()}
    for a in actions():
        assert a.group in group_names, a.name
        assert a.kind in KINDS and a.locks in LOCKS and a.paid in PAID, a.name
        assert a.line and "\n" not in a.line, a.name
        assert 2 <= _sentences(a.help) <= 6, f"{a.name}: help should be two to four sentences: {a.help!r}"
        assert all(q.kind in PARAM_KINDS for q in a.all_params()), a.name
        assert len({q.name for q in a.all_params()}) == len(a.all_params()), a.name
        if a.program != "zotwise":
            assert (REPO_ROOT / a.program).is_file(), a.program
    for g in groups():
        assert 2 <= _sentences(g.help) <= 6, g.name


def test_destructive_actions_carry_a_warning() -> None:
    for name in MUST_BE_DESTRUCTIVE:
        assert find(name).kind == "destructive", name
    for a in actions():
        if a.kind == "destructive":
            assert len(a.warning) > 40, f"{a.name} is destructive and has no warning"


def test_chat_entries_are_read_only_or_dry_runs() -> None:
    chat = [a for a in actions() if a.chat]
    assert len(chat) > 20
    for a in chat:
        assert a.kind == "read" and a.model_task is None and a.paid == "" and not a.network, a.name
        # No flag that makes a command write.
        assert not set(a.fixed) & {"--apply", "--fill", "--recompute", "--now", "--install", "--uninstall",
                                   "--refresh", "--redo", "--override"}, a.name


def test_dry_runs_write_nothing_and_take_no_lock() -> None:
    for a in actions():
        if any(f in a.fixed for f in DRY_FLAGS):
            assert a.kind == "read" and a.model_task is None and a.paid == "", a.name


def test_model_size_parameters_are_capped() -> None:
    for name in ("ingest", "ingest.rerun", "summaries", "equations.fill", "discovery.triage", "backlog.triage",
                 "backfill.triage", "auto_run.ingest", "auto_run.summaries", "auto_run.backlog_triage"):
        caps = [q for q in find(name).all_params() if q.cap]
        assert len(caps) == 1, name


@pytest.mark.parametrize("action", [a for a in actions() if a.program == "zotwise"], ids=lambda a: a.name)
def test_argv_parses_with_the_cli(action: Any) -> None:
    given = {q.name: _sample(q) for q in action.all_params() if q.required or q.cap or q.name in action.one_of[:1]}
    argv, _ = action.argv(given, CAPS, prefix=["zotwise"])
    assert argv[0] == "zotwise" and all(isinstance(w, str) for w in argv)
    problem = parses(action.covers, argv[1:])
    assert problem is None, f"{action.name}: {argv} -> {problem}"


@pytest.mark.parametrize("action", [a for a in actions() if a.program == "zotwise"], ids=lambda a: a.name)
def test_every_parameter_parses_with_the_cli(action: Any) -> None:
    given = {q.name: _sample(q) for q in action.all_params()}
    # Mutually exclusive choices of one command are tried one at a time.
    for drop in action.one_of[1:2] or action.one_of[:1] or ((),):
        trial = {k: v for k, v in given.items() if k != drop}
        argv, _ = action.argv(trial, {k: 10 ** 6 for k in CAPS}, prefix=["zotwise"])
        if parses(action.covers, argv[1:]) is None:
            return
    pytest.fail(f"{action.name}: {argv} does not parse: {parses(action.covers, argv[1:])}")


def test_cap_refuses_over_the_limit_and_names_the_key() -> None:
    with pytest.raises(ParamError, match=r"over the cap of 40; change max_papers in the \[control\] table"):
        find("ingest").argv({"limit": 41}, CAPS, prefix=["zotwise"])
    with pytest.raises(ParamError, match="limit is required"):
        find("ingest").argv({}, CAPS, prefix=["zotwise"])


def test_values_never_become_options() -> None:
    with pytest.raises(ParamError):
        find("ingest").argv({"limit": 2, "collection": "--vault=/tmp"}, CAPS, prefix=["zotwise"])
    with pytest.raises(ParamError):
        find("ingest.clear_hold").argv({"keys": ["abcd"]}, CAPS, prefix=["zotwise"])
    with pytest.raises(ParamError):
        find("merges.revert").argv({"run_id": "x; rm -rf /"}, CAPS, prefix=["zotwise"])
    with pytest.raises(ParamError, match="unknown parameter"):
        find("doctor").argv({"vault": "/tmp"}, CAPS, prefix=["zotwise"])


def test_unknown_action_names_the_closest() -> None:
    with pytest.raises(ActionError, match="did you mean"):
        find("ingest.clear-hold")


def test_control_table_defaults_and_errors(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(f'vault_root = "{tmp_path}"\ndata_dir = "{tmp_path}"\n')
    assert load_config(cfg_path).control.max_candidates == 200
    cfg_path.write_text(f'vault_root = "{tmp_path}"\ndata_dir = "{tmp_path}"\n[control]\nmax_papers = 5\n')
    assert load_config(cfg_path).control.max_papers == 5
    cfg_path.write_text(f'vault_root = "{tmp_path}"\ndata_dir = "{tmp_path}"\n[control]\nmax_paper = 5\n')
    with pytest.raises(ConfigError, match="unknown key"):
        load_config(cfg_path)
    cfg_path.write_text(f'vault_root = "{tmp_path}"\ndata_dir = "{tmp_path}"\n[control]\nmax_papers = 0\n')
    with pytest.raises(ConfigError, match="whole number"):
        load_config(cfg_path)


def test_example_config_has_the_control_table() -> None:
    caps = load_config.__globals__["parse_control"]
    import tomllib
    raw = tomllib.loads((REPO_ROOT / "config.example.toml").read_text())
    assert caps(raw["control"], REPO_ROOT).as_dict() == CAPS


def test_a_merge_id_is_the_form_a_consolidate_run_writes() -> None:
    ids = Param("ids", "merge_id", "ids", many=True)
    # A consolidate run names each pending entry "<run stamp>-<n>", and accept and reject take those ids as written.
    assert coerce(ids, "20261209T021213Z-1,20261209T021213Z-12") == ["20261209T021213Z-1", "20261209T021213Z-12"]
    for wrong in ("3", "20261209T021213Z", "20261209T021213Z-0", "-20261209T021213Z-1"):
        with pytest.raises(ParamError):
            coerce(ids, wrong)
