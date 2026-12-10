"""Each session kind slims its transcript once its run has read it, and keeps it whole with
keep_full_transcripts = true. Every fake session also returns a long tool result, as a real Read of a PDF does."""

import argparse
import dataclasses
import io
import json
from pathlib import Path
from typing import Any, List

import pytest

from zotwise.consolidate.run import run_consolidate
from zotwise.discovery.triage.command import triage_command
from zotwise.equations.run import FillOptions, run_fill
from zotwise.experiment.run import RunOptions, run_experiment
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.refs.run import Clients
from zotwise.summaries.run import SummaryOptions, run_summaries

import consolidate_fakes
import summaries_fakes
from equations_fakes import FakeRenderer, FakeTranscribe, add_item, environment, equation, write_record
from ingest_fakes import CURRENT, FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex
from summaries_fakes import FakeSummarize
from triage_fakes import FakeTriage, add_candidates, give_options, make_config, skill, write_hubs
from test_consolidate_run import PROPOSALS

PAGE = "The resin bound the antibody at low salt. " * 2000


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


class Bulky:
    """A fake session that also returns PAGE to a Read, as the last event of its transcript."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def __call__(self, argv: List[str], cwd: Path, log_path: Path) -> int:
        code = self.inner(argv, cwd, log_path)
        event = {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "bulk", "is_error": False, "content": PAGE}]},
            "tool_use_result": {"file": {"content": PAGE}}}
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event) + "\n")
        return code


def _logs(folder: Path) -> List[Path]:
    return sorted(p for p in folder.rglob("*.log") if "runs" not in p.relative_to(folder).parts)


def _check(logs: List[Path], keep_full: bool) -> None:
    assert logs
    for log in logs:
        text = log.read_text(encoding="utf-8")
        assert ("antibody" in text) is keep_full, log
        assert ('"slimmed": true' in text or '"slimmed":true' in text) is not keep_full, log


def _keep(cfg: Any, keep_full: bool) -> Any:
    return dataclasses.replace(cfg, keep_full_transcripts=keep_full)


def _ingested(tmp_path: Path, keep_full: bool) -> Any:
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    for key in ("K1", "K2"):
        z.item(key)
    cfg = _keep(config(tmp_path), keep_full)
    code = run_ingest(cfg, Options(limit=2), fetch=z, extractor=Bulky(FakeExtractor()), out=io.StringIO(),
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    assert code == 0
    return cfg


KEEP = pytest.mark.parametrize("keep_full", [False, True], ids=["slimmed", "kept"])


@KEEP
def test_ingest(tmp_path, keep_full):
    cfg = _ingested(tmp_path, keep_full)
    _check(_logs(cfg.data_dir / "logs" / CURRENT), keep_full)


@KEEP
def test_experiment_run(tmp_path, keep_full):
    cfg = _ingested(tmp_path, True)
    cfg = _keep(cfg, keep_full)
    code = run_experiment(cfg, RunOptions(name="e1", repeats=1, items=["K1"]), extractor=Bulky(FakeExtractor()),
                          out=io.StringIO())
    assert code == 0
    _check(_logs(cfg.data_dir / "experiments" / "e1"), keep_full)


@KEEP
def test_summaries(tmp_path, keep_full):
    cfg, _, skill_dir = summaries_fakes.library(tmp_path)
    cfg = _keep(cfg, keep_full)
    run_summaries(cfg, SummaryOptions(), extractor=Bulky(FakeSummarize(data_dir=cfg.data_dir)), out=io.StringIO(),
                  skill_dir=skill_dir, verbose=True)
    _check(_logs(cfg.data_dir / "logs" / "summaries"), keep_full)


@KEEP
def test_equations_fill(tmp_path, keep_full):
    cfg, skill_dir = environment(tmp_path)
    write_record(cfg, "AAAA0001", [equation("(1)")])
    add_item(cfg, "AAAA0001")
    cfg = _keep(cfg, keep_full)
    run_fill(cfg, FillOptions(no_render=True), extractor=Bulky(FakeTranscribe(data_dir=cfg.data_dir)),
             out=io.StringIO(), skill_dir=skill_dir, verbose=True, renderer=FakeRenderer())
    _check(_logs(cfg.data_dir / "logs" / "equations"), keep_full)


@KEEP
def test_consolidate(tmp_path, keep_full):
    cfg, _, skill_dir = consolidate_fakes.library(tmp_path)
    cfg = _keep(cfg, keep_full)
    run_consolidate(cfg, dry_run=False, extractor=Bulky(consolidate_fakes.FakeConsolidate(PROPOSALS)), out=io.StringIO(),
                    skill_dir=skill_dir, verbose=True)
    _check(_logs(cfg.data_dir / "logs" / "consolidate"), keep_full)


@KEEP
def test_discovery_triage(tmp_path, monkeypatch, keep_full):
    cfg = _keep(make_config(tmp_path), keep_full)
    write_hubs(cfg)
    give_options(monkeypatch)
    add_candidates(cfg, 3)
    args = argparse.Namespace(run_id="run1", route=None, batch=25, limit=None)
    triage_command(cfg, [], args, io.StringIO(), Bulky(FakeTriage()), None, skill(tmp_path))
    _check(_logs(cfg.data_dir / "logs" / "triage"), keep_full)
