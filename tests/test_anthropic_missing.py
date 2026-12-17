"""A missing `anthropic` package exits 1, a plain failure, on every Batch API path: weekly, explore, backlog,
backfill and trial triage, `experiment api` and the experiment Batch arms. Exit 2 is kept for what a login or a key
fixes (unreachable, not signed in, a refused key, arguments refused), and a missing package is neither.

The package is made unimportable (`sys.modules["anthropic"] = None`), so each command reaches the real
`default_client` and its real error, not a stand-in raising it. The error line goes to stderr (a run's summary on
stdout may repeat the reason it stopped).

The ingest, summaries and equations Batch routes are pinned here too, so every path is in one place."""

import argparse
import io
import itertools
import sys
import time
from typing import Tuple

import pytest

from zotwise.batch_api import ApiRun
from zotwise.discovery import command
from zotwise.discovery.explore import fetch
from zotwise.discovery.triage.command import trial_command, triage_command
from zotwise.ingest import extract as extract_mod

from related_fakes import FakeFactory
from triage_fakes import FakeTriage, add_candidates, give_options, make_config, skill, write_hubs

MISSING = "the `anthropic` package is not installed"


@pytest.fixture(autouse=True)
def no_anthropic(monkeypatch):
    monkeypatch.setitem(sys.modules, "anthropic", None)
    monkeypatch.setattr(time, "sleep", lambda s: None)

    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def _streams(capsys) -> Tuple[str, str]:
    got = capsys.readouterr()
    return got.out, got.err


def _triage_env(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    write_hubs(cfg)
    give_options(monkeypatch)
    return cfg


def test_weekly_triage(tmp_path, monkeypatch, capsys):
    cfg = _triage_env(tmp_path, monkeypatch)
    add_candidates(cfg, 3)
    args = argparse.Namespace(run_id="run1", route="batch_api", batch=25, limit=None, usd_total=None)
    code = triage_command(cfg, [], args, None, FakeTriage(), None, skill(tmp_path))
    out, err = _streams(capsys)
    assert code == 1, out + err
    assert MISSING in err


def test_triage_trial(tmp_path, monkeypatch, capsys):
    cfg = _triage_env(tmp_path, monkeypatch)
    add_candidates(cfg, 10)
    args = argparse.Namespace(configs="claude-sonnet-5-5:medium", route="batch_api", limit=5, sample="main",
                              score=False, batch=25, run_id="trial1", usd_total=None, variant=None,
                              from_ticks=None, score_ticks=None)
    code = trial_command(cfg, [], args, None, FakeTriage(), None, skill(tmp_path))
    out, err = _streams(capsys)
    assert code == 1, out + err
    assert MISSING in err


def _backlog_env(tmp_path, monkeypatch):
    cfg = _triage_env(tmp_path, monkeypatch)
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text('{"items": []}')
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    return cfg


def test_backlog_triage(tmp_path, monkeypatch, capsys):
    from test_discovery_backlog_triage import _seed
    cfg = _backlog_env(tmp_path, monkeypatch)
    _seed(cfg, 3)
    code = command.discovery_main(["backlog", "triage", "--route", "batch_api"], extractor=FakeTriage())
    out, err = _streams(capsys)
    assert code == 1, out + err
    assert MISSING in err
    assert '"exit_reason": "error"' in out


def test_backfill_triage(tmp_path, monkeypatch, capsys):
    from test_discovery_backfill_triage import _seed
    cfg = _backlog_env(tmp_path, monkeypatch)
    _seed(cfg, 3)
    code = command.discovery_main(["backfill", "triage", "--route", "batch_api"], extractor=FakeTriage())
    out, err = _streams(capsys)
    assert code == 1, out + err
    assert MISSING in err


def test_weekly_triage_keeps_what_its_sessions_judged_when_the_fallback_finds_no_package(tmp_path, monkeypatch,
                                                                                          capsys):
    # A subscription run whose usage limit falls back to the Batch API: the session before the limit stored its
    # verdicts, and the report counts them, though the fallback then stops on the missing package.
    import dataclasses
    cfg = dataclasses.replace(_triage_env(tmp_path, monkeypatch), triage_fallback="batch_api")
    add_candidates(cfg, 3)
    args = argparse.Namespace(run_id="run1", route="subscription", batch=1, limit=None, usd_total=None)
    code = triage_command(cfg, [], args, None, FakeTriage(modes=["ok", "limit", "limit"]), None, skill(tmp_path))
    out, err = _streams(capsys)
    assert code == 1, out + err
    assert MISSING in err
    assert "Triaged: 1 of 3 due (subscription 1, Batch API 0)" in out, out + err


def test_explore_triage(tmp_path, monkeypatch, capsys):
    from zotwise.discovery.explore import triage as explore_triage
    from test_discovery_explore import _setup
    from test_explore_dry_runs import _similar
    # Outside the weekly run's window whatever the wall clock says: inside it triage would not start at all.
    monkeypatch.setattr(explore_triage, "weekly_window", lambda cfg, now: None)
    monkeypatch.setattr(explore_triage.Gate, "stop", lambda self: None)
    cfg, _ = _setup(tmp_path, monkeypatch, {"W900": 4, "W901": 5000, "W902": 2})
    monkeypatch.setattr(fetch, "similar_one", _similar)
    monkeypatch.setattr(fetch.LazyEngine, "get", lambda self: object())
    assert command.discovery_main(["explore", "--collection", "Multimodal", "--name", "MM"], io.StringIO(),
                                  factory=FakeFactory()) == 0
    write_hubs(cfg)
    capsys.readouterr()
    code = command.discovery_main(["explore", "triage", "MM", "-r", "batch_api"], factory=FakeFactory())
    out, err = _streams(capsys)
    assert code == 1, out + err
    assert MISSING in err


def test_experiment_api(tmp_path, monkeypatch, capsys):
    from zotwise.experiment.api import ApiOptions, run_api
    from test_experiment_api import env as api_env
    _, cfg, lab = api_env.__wrapped__(tmp_path)
    code = run_api(cfg, ApiOptions(name="alt", input="md", items=["K1"], skill_dir=lab), client=None,
                   sleep=lambda s: None)
    out, err = _streams(capsys)
    assert code == 1, out + err
    assert MISSING in err


def _no_client_api() -> ApiRun:
    # client None: the run opens the real client, as a run started from the terminal does.
    tick = itertools.count(step=3600)
    return ApiRun(cap=50.0, max_wait_hours=6, client=None, sleep=lambda s: None, clock=lambda: float(next(tick)))


def test_experiment_summaries_batch_arm(tmp_path, capsys):
    from zotwise.experiment.summaries import SummariesOptions, run_summaries_experiment
    from summaries_fakes import FakeSummarize, library
    cfg, _, skill_dir = library(tmp_path)
    names = ["salt expulsion", "pore salt depletion"]
    assert run_summaries_experiment(cfg, SummariesOptions("sum1", names, 1, skill_dir=skill_dir),
                                    FakeSummarize(data_dir=cfg.data_dir), io.StringIO()) == 0
    capsys.readouterr()
    code = run_summaries_experiment(cfg, SummariesOptions("sum1", (), 1, skill_dir=skill_dir, route="batch_api"),
                                    api=_no_client_api())
    out, err = _streams(capsys)
    assert code == 1, out + err
    assert MISSING in err


def test_experiment_equations_batch_arm(tmp_path, capsys):
    from zotwise.experiment.equations import EquationsOptions, run_equations_experiment
    from equations_fakes import FakeRenderer, FakeTranscribe, add_item, environment, equation, write_record
    cfg, skill_dir = environment(tmp_path)
    write_record(cfg, "AAAA0001", [equation("(1)")])
    add_item(cfg, "AAAA0001")
    assert run_equations_experiment(cfg, EquationsOptions("eq1", ("AAAA0001",), 1, skill_dir=skill_dir),
                                    FakeTranscribe(), io.StringIO(), FakeRenderer()) == 0
    capsys.readouterr()
    code = run_equations_experiment(cfg, EquationsOptions("eq1", (), 1, skill_dir=skill_dir, route="batch_api"),
                                    renderer=FakeRenderer(), api=_no_client_api())
    out, err = _streams(capsys)
    assert code == 1, out + err
    assert MISSING in err


def test_ingest_batch_route(tmp_path, capsys):
    from zotwise.ingest.driver import Options, run_ingest
    from zotwise.refs.run import Clients
    from ingest_fakes import FakeExtractor, FakeZotero, config
    from refs_fakes import FakeCrossref, FakeOpenAlex
    from test_ingest_api_route import _pdf
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    z.item("K1", pdf=_pdf(2))
    cfg = config(tmp_path)
    code = run_ingest(cfg, Options(limit=1, route="batch_api"), fetch=z, extractor=FakeExtractor(),
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()), api=_no_client_api())
    out, err = _streams(capsys)
    assert code == 1, out + err
    assert MISSING in err


def test_summaries_batch_route(tmp_path, capsys):
    from zotwise.summaries.run import SummaryOptions, run_summaries
    from summaries_fakes import FakeSummarize, library
    cfg, _, skill_dir = library(tmp_path)
    code = run_summaries(cfg, SummaryOptions(route="batch_api"), extractor=FakeSummarize(data_dir=cfg.data_dir),
                         skill_dir=skill_dir, api=_no_client_api())
    out, err = _streams(capsys)
    assert code == 1, out + err
    assert MISSING in err


def test_equations_fill_batch_route(tmp_path, capsys):
    from zotwise.equations.run import FillOptions, run_fill
    from equations_fakes import FakeRenderer, FakeTranscribe, add_item, environment, equation, write_record
    cfg, skill_dir = environment(tmp_path)
    write_record(cfg, "AAAA0001", [equation("(1)")])
    add_item(cfg, "AAAA0001")
    code = run_fill(cfg, FillOptions(no_render=True, route="batch_api"), extractor=FakeTranscribe(data_dir=cfg.data_dir),
                    skill_dir=skill_dir, renderer=FakeRenderer(), api=_no_client_api())
    out, err = _streams(capsys)
    assert code == 1, out + err
    assert MISSING in err
