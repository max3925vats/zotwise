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


# The chat actions are run for real, and what they leave compared, in test_control_chat_reads.py.


def test_dry_runs_write_nothing_and_take_no_lock() -> None:
    # The dry flag may sit in the tail (after the action's own words), as explore.note.dry_run carries it.
    for a in actions():
        if any(f in (*a.fixed, *a.tail) for f in DRY_FLAGS):
            assert a.kind == "read" and a.model_task is None and a.paid == "" and a.locks == "none", a.name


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


def test_concept_names_from_control_or_chat_keep_their_spaces_and_commas_one_per_line() -> None:
    concepts = find("summaries").all_params()
    param = next(q for q in concepts if q.name == "concepts")
    # One name per --param, or several in one value one per line; a space or comma never splits a name.
    assert coerce(param, "protein A chromatography") == ["protein A chromatography"]
    assert coerce(param, ["ion exchange, salt", "Protein A"]) == ["ion exchange, salt", "Protein A"]
    assert coerce(param, "protein A chromatography\n ion exchange, salt \n\n") == ["protein A chromatography",
                                                                                     "ion exchange, salt"]


def test_calibrate_really_writes_its_report_so_no_chat_may_start_it(tmp_path, monkeypatch) -> None:
    # The chat flag is checked against what the command really writes, not against the kind it was given:
    # run the action's own argv on a fixture corpus and see what appears under data/.
    import io
    from zotwise.checks.command import check_main
    from zotwise.config import Config
    from test_checks_calibrate import _fixture
    data = _fixture(tmp_path)
    before = {p for p in data.rglob("*") if p.is_file()}
    monkeypatch.setattr("zotwise.checks.command.load_config",
                        lambda: Config(vault_root=tmp_path / "vault", data_dir=data))
    action = find("check.calibrate")
    argv, _ = action.argv({"sample": 3}, CAPS, prefix=["zotwise"])
    assert check_main(argv[2:], io.StringIO()) == 0
    written = {p for p in data.rglob("*") if p.is_file()} - before
    written = {p for p in written if "logs" not in p.relative_to(data).parts}
    assert written, "calibrate wrote nothing: the fixture no longer exercises it"
    assert not action.chat and action.kind == "write"


def test_writes_that_look_like_reads_are_kept_from_chat() -> None:
    # triage-trial --score opens the store read-only, but scoring a trial is the user's to run, so it is kept
    # from chat like calibrate.
    for name in ("check.calibrate", "discovery.triage_trial.score"):
        assert not find(name).chat and find(name).kind == "write", name


def test_weekly_run_now_is_model_work_on_the_network_so_its_dialog_has_a_cost_line() -> None:
    a = find("weekly_run.now")
    assert a.model_task == "ingest" and a.network and a.describe()["model_work"]


def _param(action: str, name: str) -> Any:
    return next((q for q in find(action).all_params() if q.name == name), None)


def test_an_auto_run_asks_for_the_whole_runs_total_at_any_amount() -> None:
    for name in ("auto_run.ingest", "auto_run.backlog_triage", "auto_run.backfill_triage"):
        total = _param(name, "usd_total")
        assert total.flag == "--usd-total" and total.maximum is None and "whole" in total.help, name
        assert total.describe()["prefill"] == ""


def test_the_cap_per_batch_and_a_one_off_cap_are_prefilled_with_the_config_cap() -> None:
    for name in ("auto_run.backlog_triage", "auto_run.backfill_triage"):
        cap = _param(name, "usd_cap")
        assert cap.flag == "--usd-cap" and cap.describe()["prefill"] == "api_usd_cap_per_run", name
    assert _param("auto_run.ingest", "usd_cap") is None          # auto_run.sh splits -U itself, batch by batch
    assert _param("ingest", "usd_total").describe()["prefill"] == "api_usd_cap_per_run"


def test_an_auto_runs_check_keeps_its_dollar_numbers() -> None:
    # The check refuses --route batch_api without --usd-total, as the real run does.
    for name in ("auto_run.ingest", "auto_run.backlog_triage"):
        names = {q.name for q in find(name + ".dry_run").all_params()}
        assert "usd_total" in names, name
    assert "usd_cap" in {q.name for q in find("auto_run.backlog_triage.dry_run").all_params()}


def test_the_discovery_run_now_says_when_it_falls_back_to_the_batch_api() -> None:
    text = find("discovery_run.now").help
    assert "usage-limit rejection" in text and "not a usage cap" in text and "api_usd_cap_per_run" in text


def test_the_backlog_gives_way_to_a_scheduled_ingest_in_progress_and_the_rematch_names_its_outputs() -> None:
    for name in ("auto_run.backlog_triage", "auto_run.backfill_triage"):
        text = find(name).help
        assert "Gives way to a scheduled ingest in progress" in text and "goes on by itself" in text
        assert "hours after" not in text
    text = find("rematch_run.now").help
    assert "rematch_report.md" in text and "alert_resolve_review.xlsx" in text and "--apply" in text


def test_the_actions_list_marks_network_and_paid_actions() -> None:
    from zotwise.control.text import actions_lines
    lines = {ln.split()[0]: ln for ln in actions_lines(groups(), actions()) if ln.startswith("  ")}
    assert "network" in lines["refs.resolve"] and "paid" not in lines["refs.resolve"]
    assert "paid" in lines["discovery_run.now"] and "network" in lines["discovery_run.now"]
    assert "paid" not in lines["db.status"] and "network" not in lines["db.status"]


def test_the_discovery_check_says_it_opens_nothing() -> None:
    text = find("discovery_run.dry_run").help
    assert "opens nothing" in text and "opening Zotero" not in text


def test_the_explore_estimate_is_a_write_with_a_read_only_twin() -> None:
    # It asks OpenAlex and stores the seeds' OpenAlex IDs and the explore tables.
    est = find("explore.estimate")
    assert est.kind == "write" and est.locks == "both" and not est.chat and "--estimate" in est.fixed
    twin = find("explore.estimate.dry_run")
    assert twin.kind == "read" and twin.locks == "none" and set(twin.fixed) == {"--estimate", "--dry-run"}
    assert not twin.network


@pytest.mark.parametrize("action", [a for a in actions() if a.paid == "route"], ids=lambda a: a.name)
def test_every_action_with_a_batch_api_route_takes_a_dollar_limit(action: Any) -> None:
    # The app's review asks for a dollar amount before any Batch API start, so each needs a field to give it in,
    # prefilled from the config cap (an auto run's whole-run total is any amount and starts empty).
    dollars = [q for q in action.all_params() if q.name in ("usd_total", "usd_cap")]
    assert dollars, action.name
    assert all(q.flag in ("--usd-total", "--usd-cap") for q in dollars), action.name
    assert any(q.describe()["prefill"] == "api_usd_cap_per_run" for q in dollars) or action.program != "zotwise", \
        action.name


def test_a_one_off_backlog_or_backfill_cap_starts_at_the_config_cap() -> None:
    for name in ("backlog.triage", "backfill.triage"):
        cap = _param(name, "usd_cap")
        assert cap.flag == "--usd-cap" and cap.describe()["prefill"] == "api_usd_cap_per_run", name


def test_a_triage_that_falls_back_by_config_names_its_key_so_the_app_can_count_it_as_paid() -> None:
    # Weekly and explore triage send the rest to the Batch API at a usage limit when triage_fallback says so; the
    # backlog and backfill take their fallback as an option instead, and the trial never falls back.
    for name in ("discovery.triage", "explore.triage"):
        assert find(name).fallback_key == "triage_fallback", name
        assert find(name).describe()["fallback_key"] == "triage_fallback", name
    for name in ("backlog.triage", "backfill.triage", "discovery.triage_trial"):
        assert find(name).fallback_key == "", name
    # A dry run sends nothing, so its twin carries no fallback key.
    from zotwise.control.model import dry
    assert dry(find("explore.triage")).fallback_key == "" and find("db.status").describe()["fallback_key"] == ""


@pytest.mark.parametrize("name, key", [
    ("ingest", "extract_fallback"), ("ingest.refused", "extract_fallback"), ("ingest.rerun", "extract_fallback"),
    ("ingest.rerun_older", "extract_fallback"), ("ingest.rerun_model", "extract_fallback"),
    ("summaries", "summary_fallback"), ("equations.fill", "equations_fallback")])
def test_an_ingest_summaries_or_equations_start_names_its_config_fallback(name: str, key: str) -> None:
    # Each sends what a usage limit left to the Batch API when its config key says so, from the app as from the
    # schedule or a terminal, so the app must know the key to count such a start as paid.
    assert find(name).fallback_key == key and find(name).describe()["fallback_key"] == key
    from zotwise.control.model import dry
    assert dry(find(name)).fallback_key == ""


def test_the_dollar_help_says_a_config_fallback_spends_too() -> None:
    text = _param("ingest", "usd_total").help
    assert "config.toml" in text and "fallback" in text


def test_the_experiment_report_reads_embedding_models_from_the_cache_only() -> None:
    report = find("experiment.report")
    assert not report.network
    assert "Hugging Face" not in report.help and "download" not in report.help
    assert "cache" in report.help


def test_naming_the_concept_map_has_a_dry_run_a_chat_may_start() -> None:
    twin = find("map.name.dry_run")
    assert twin.dry and twin.chat
    assert {q.name for q in twin.all_params()} >= {"machine", "try_n"}


def test_an_unknown_parameter_names_every_parameter_of_the_action() -> None:
    # An action with options before and after its command words lists both, not only the ones after.
    action = find("auto_run.ingest")
    with pytest.raises(ParamError, match="unknown parameter") as err:
        action.argv({"total": 2, "bogus": 1}, {k: 10 ** 6 for k in CAPS}, prefix=["zotwise"])
    text = str(err.value)
    assert "bogus" in text and "total" in text and "route" in text


@pytest.mark.parametrize("name", ["experiment.consolidate", "experiment.summaries", "experiment.equations"])
def test_the_experiment_arms_take_the_usage_caps_their_commands_take(name: str) -> None:
    flags = {q.flag for q in find(name).all_params()}
    assert {"--five-hour-max", "--weekly-max"} <= flags


@pytest.mark.parametrize("name", ["experiment.summaries.dry_run", "experiment.equations.dry_run",
                                  "experiment.consolidate.dry_run"])
def test_an_arm_dry_run_counts_the_repeats_it_would_send(name: str) -> None:
    # The arms' dry runs price one request per repeat; consolidate's counts the sessions it would start, one per
    # repeat. A plan without the repeats counts one.
    assert "--repeats" in {q.flag for q in find(name).all_params()}


@pytest.mark.parametrize("name", ["map.build", "map.regroup.accept"])
def test_a_map_change_that_retires_groups_warns_their_notes_go(name: str) -> None:
    # Both write the map notes again: a retired group's note is moved to _orphaned or deleted.
    assert "_orphaned" in find(name).warning and "deleted" in find(name).warning


@pytest.mark.parametrize("name", ["discovery.triage_trial", "experiment.summaries", "experiment.equations"])
def test_a_run_with_no_fallback_says_its_dollars_go_on_its_route_alone(name: str) -> None:
    usd = next(q for q in find(name).all_params() if q.name == "usd_total")
    assert "fallback" not in usd.help and "route" in usd.help
