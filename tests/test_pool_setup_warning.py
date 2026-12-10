"""With several workers, the setup warning reaches the run log as the same line the one-worker loop
writes (ingest, summaries, equations). Fake sessions only."""

import io
import json
import re
from pathlib import Path
from typing import List

import pytest

from zotwise import sessions
from zotwise.equations.run import FillOptions, run_fill
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.protected import forget_writes
from zotwise.refs.run import Clients
from zotwise.summaries import inputs as inputs_mod
from zotwise.summaries.run import SummaryOptions, run_summaries

from equations_fakes import FakeRenderer, FakeTranscribe, add_item, environment, equation, write_record
from ingest_fakes import FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex
from summaries_fakes import FakeSummarize, library

HOOK = json.dumps({"type": "system", "subtype": "hook_started", "hook_name": "SessionStart:startup",
                   "hook_event": "SessionStart"})


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)
    forget_writes()
    yield
    sessions.configure(sessions.Settings())


class WithHook:
    """Wraps a fake session: its transcript starts with a user SessionStart hook, as a leaked setup's would."""

    def __init__(self, inner):
        self.inner = inner

    def __call__(self, argv, cwd, log_path: Path) -> int:
        code = self.inner(argv, cwd, log_path)
        log_path.write_text(HOOK + "\n" + log_path.read_text())
        return code


def _warnings(data_dir: Path) -> List[str]:
    """The setup warning lines of every run log, timestamps dropped, sorted (the summary's count line is not one)."""
    found = []
    for log in (data_dir / "logs" / "runs").glob("*.log"):
        for line in log.read_text().splitlines():
            if " WARNING " in line and "loaded the user's own setup" in line:
                found.append(re.sub(r"^\S+ \S+ ", "", line))
    return sorted(found)


def _ingest(tmp: Path, workers: int) -> List[str]:
    z = FakeZotero(tmp / "Zotero" / "storage")
    (tmp / "vault").mkdir(exist_ok=True)
    cfg = config(tmp)
    z.item("KHOOK", added="2024-01-10T00:00:00Z")
    z.item("KTWO", added="2024-01-11T00:00:00Z")
    code = run_ingest(cfg, Options(workers=workers), fetch=z, extractor=WithHook(FakeExtractor()), out=io.StringIO(),
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    assert code == 0
    return _warnings(cfg.data_dir)


def _summaries(tmp: Path, workers: int) -> List[str]:
    cfg, _, skill = library(tmp)
    code = run_summaries(cfg, SummaryOptions(limit=6, workers=workers, weekly_max=100),
                         extractor=WithHook(FakeSummarize()), out=io.StringIO(), skill_dir=skill, verbose=True)
    assert code == 0
    return _warnings(cfg.data_dir)


def _equations(tmp: Path, workers: int) -> List[str]:
    cfg, skill = environment(tmp)
    for i in range(13):                 # 13 pages: two sessions
        key = f"C{i:07d}"
        write_record(cfg, key, [equation("(1)")])
        add_item(cfg, key)
    code = run_fill(cfg, FillOptions(no_render=True, workers=workers), extractor=WithHook(FakeTranscribe()),
                    out=io.StringIO(), skill_dir=skill, verbose=True, renderer=FakeRenderer())
    assert code == 0
    return _warnings(cfg.data_dir)


@pytest.mark.parametrize("task", [_ingest, _summaries, _equations])
def test_the_pool_logs_the_setup_warning_as_one_worker_does(tmp_path, monkeypatch, task):
    monkeypatch.setattr(inputs_mod, "BATCH_MAX", 3)      # summaries: two batches of the six
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
    one = task(tmp_path / "one", 1)
    sessions.configure(sessions.Settings())
    two = task(tmp_path / "two", 2)
    assert len(one) == 2 and all("hooks ran (SessionStart:startup)" in line for line in one)
    assert two == one
