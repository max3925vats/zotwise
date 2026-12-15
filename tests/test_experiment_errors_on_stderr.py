"""Error lines of the experiment commands (`experiment run`, `api`, `equations`, `summaries`, `consolidate`,
`report`, the Batch API arms), of `merges accept` and `revert`, `consolidate`, `check`, `check calibrate`,
`db status`, `summaries status` and `ask eval report` go to stderr, never stdout, so a caller piping stdout or
running with --quiet still sees them; plan, progress and report lines stay on stdout."""

import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from zotwise.ask import eval_command
from zotwise.ask.eval_command import ask_main
from zotwise.checks import command as checks_command
from zotwise.checks import run as checks_run
from zotwise.checks.command import check_main
from zotwise.checks.run import EXIT_UNSET, REFUSED, run_check
from zotwise.config import Config, ConfigError
from zotwise.consolidate.apply import accept, revert
from zotwise.consolidate.run import run_consolidate
from zotwise.db.command import run_status as db_status
from zotwise.experiment import skill_arms
from zotwise.experiment.api import ApiOptions, run_api
from zotwise.experiment.consolidate import ConsolidateOptions, run_consolidate_experiment
from zotwise.experiment.equations import EquationsOptions, run_equations_experiment
from zotwise.experiment.report import run_report
from zotwise.experiment.run import RunOptions, run_experiment
from zotwise.experiment.summaries import SummariesOptions, run_summaries_experiment
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.transcript import LOGIN_LINE
from zotwise.summaries import command as summaries_command
from zotwise.summaries.command import run_status as summaries_status
from zotwise.summaries.library import LibraryError

from consolidate_fakes import FakeConsolidate, library

BAD = "bad name"     # a space: refused by every experiment command before anything is read


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def _cfg(tmp_path: Path) -> Config:
    return Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data",
                  zotero_api="http://localhost:23119/api/users/0", zotero_data_dir=tmp_path / "Zotero")


def _on_stderr_only(capsys, text: str) -> None:
    got = capsys.readouterr()
    assert text in got.err and text not in got.out


@pytest.mark.parametrize("call, text", [
    (lambda cfg: run_api(cfg, ApiOptions(BAD)), "nothing sent"),
    (lambda cfg: run_equations_experiment(cfg, EquationsOptions(BAD, [])), "nothing written"),
    (lambda cfg: run_summaries_experiment(cfg, SummariesOptions(BAD, [])), "nothing written"),
    (lambda cfg: run_consolidate_experiment(cfg, ConsolidateOptions(BAD, 1)), "nothing written"),
    (lambda cfg: run_experiment(cfg, RunOptions(BAD, 1)), "nothing written"),
    (lambda cfg: run_report(cfg, BAD, sys.stdout), "experiment name"),
])
def test_a_refused_name_goes_to_stderr(tmp_path, capsys, call, text):
    assert call(_cfg(tmp_path)) == 1
    _on_stderr_only(capsys, text)


def test_experiment_report_with_no_manifest_goes_to_stderr(tmp_path, capsys):
    assert run_report(_cfg(tmp_path), "nothing-here", sys.stdout) == 1
    _on_stderr_only(capsys, "No experiment 'nothing-here' yet")


def test_equations_experiment_without_a_skill_goes_to_stderr(tmp_path, capsys):
    opts = EquationsOptions("eq1", [], skill_dir=tmp_path / "no-skill")
    assert run_equations_experiment(_cfg(tmp_path), opts) == 1
    _on_stderr_only(capsys, "has no SKILL.md")


def test_consolidate_experiment_stop_goes_to_stderr_and_its_report_stays_on_stdout(tmp_path, capsys):
    cfg, _, skill = library(tmp_path)
    code = run_consolidate_experiment(cfg, ConsolidateOptions("cons1", 2, skill_dir=skill),
                                      extractor=FakeConsolidate("", "limit"))
    assert code == 3
    got = capsys.readouterr()
    assert "Stopped: usage or rate limit at repeat 1" in got.err and "Stopped:" not in got.out
    assert "Inputs built once" in got.out


def test_a_batch_api_arm_stop_goes_to_stderr(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(skill_arms, "send_and_collect",
                        lambda *a, **k: SimpleNamespace(stopped="usage cap reached", key_failed=False, replies=[],
                                                        still_open=[]))
    code = skill_arms.run_arm("summaries", tmp_path, "api-arm", [], SimpleNamespace(cap=1.0), False, None,
                              lambda s: [], lambda e: "", "concept", sys.stdout, 1, 1)
    assert code == 1
    _on_stderr_only(capsys, "Stopped: usage cap reached")


def test_merges_accept_of_an_unknown_id_goes_to_stderr(tmp_path, capsys):
    cfg, _, _ = library(tmp_path)
    assert accept(cfg, ["nope-1"], sys.stdout) == 1
    _on_stderr_only(capsys, "Not in the pending list: nope-1")


def test_merges_revert_of_an_unknown_run_goes_to_stderr(tmp_path, capsys):
    cfg, _, _ = library(tmp_path)
    assert revert(cfg, "20260101T000000Z", sys.stdout) == 1
    _on_stderr_only(capsys, "comes from run 20260101T000000Z")


def test_consolidate_login_stop_goes_to_stderr(tmp_path, capsys):
    cfg, _, skill = library(tmp_path)
    code = run_consolidate(cfg, extractor=FakeConsolidate("[]\n", "auth"), out=sys.stdout, skill_dir=skill)
    assert code == 2
    _on_stderr_only(capsys, LOGIN_LINE)


def test_check_refusal_before_calibration_goes_to_stderr(tmp_path, capsys):
    cfg = replace(_cfg(tmp_path), check_suspect_rows=None)
    assert run_check(cfg, None, False, False, sys.stdout) == EXIT_UNSET
    _on_stderr_only(capsys, REFUSED)


@pytest.mark.parametrize("argv", [["calibrate"], []])
def test_check_config_errors_go_to_stderr(monkeypatch, capsys, argv):
    def broken():
        raise ConfigError("config.toml: broken on purpose")

    monkeypatch.setattr(checks_command, "load_config", broken)
    monkeypatch.setattr(checks_run, "load_config", broken)
    assert check_main(argv) == 1
    _on_stderr_only(capsys, "broken on purpose")


def test_calibration_not_run_goes_to_stderr(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(checks_command, "load_config", lambda: _cfg(tmp_path))

    def missing(*args, **kwargs):
        raise FileNotFoundError("no extractions yet")

    monkeypatch.setattr(checks_command, "run_calibration", missing)
    assert check_main(["calibrate"]) == 1
    _on_stderr_only(capsys, "Calibration not run: no extractions yet")


def test_db_status_of_an_unreadable_database_goes_to_stderr(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    cfg.corpus_db_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.corpus_db_path.write_bytes(b"not a database at all, just bytes" * 100)
    assert db_status(cfg, sys.stdout) == 1
    _on_stderr_only(capsys, "unreadable")


def test_summaries_status_without_a_library_goes_to_stderr(tmp_path, monkeypatch, capsys):
    def broken(cfg):
        raise LibraryError("no concept index yet")

    monkeypatch.setattr(summaries_command, "load_library", broken)
    assert summaries_status(_cfg(tmp_path), sys.stdout) == 1
    _on_stderr_only(capsys, "no concept index yet")


def test_ask_eval_report_of_an_unknown_run_goes_to_stderr(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(eval_command, "load_config", lambda: _cfg(tmp_path))
    assert ask_main(["eval", "report", "--name", "nope"]) == 1
    _on_stderr_only(capsys, "no ask eval run named nope")
