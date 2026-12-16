"""The experiment commands that start subscription sessions (consolidate, summaries, equations) check the
experiment task's usage caps before each session, with -H and -W over them for one run, as `experiment run` does."""

import io
from pathlib import Path

import pytest

from zotwise import sessions
from zotwise.experiment import command
from zotwise.experiment.consolidate import ConsolidateOptions, run_consolidate_experiment
from zotwise.experiment.equations import EquationsOptions, run_equations_experiment
from zotwise.experiment.summaries import SummariesOptions, run_summaries_experiment
from zotwise.ingest import extract as extract_mod

from consolidate_fakes import FakeConsolidate, library as consolidate_library
from equations_fakes import FakeRenderer, FakeTranscribe, add_item, environment, equation, write_record
from summaries_fakes import FakeSummarize, library as summaries_library
from test_experiment_consolidate import R1
from test_usage_caps_runs import usage_log


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def _over_the_cap(cfg) -> None:
    usage_log(cfg.data_dir, 0.95, 0.2)
    sessions.configure(sessions.settings_for(cfg, "experiment"))


def test_experiment_consolidate_at_a_cap_starts_no_session(tmp_path: Path):
    cfg, _, skill = consolidate_library(tmp_path)
    _over_the_cap(cfg)
    fake, out = FakeConsolidate(R1), io.StringIO()
    code = run_consolidate_experiment(cfg, ConsolidateOptions("cons1", 2, skill_dir=skill), extractor=fake, out=out)
    assert code == 3 and fake.calls == [], out.getvalue()
    assert "5-hour" in out.getvalue()


def test_experiment_summaries_at_a_cap_starts_no_session(tmp_path: Path):
    cfg, _, skill = summaries_library(tmp_path)
    _over_the_cap(cfg)
    fake, out = FakeSummarize(data_dir=cfg.data_dir), io.StringIO()
    code = run_summaries_experiment(cfg, SummariesOptions("sum1", ("salt expulsion", "pore salt depletion"), 1,
                                                          skill_dir=skill), extractor=fake, out=out)
    assert code == 3 and fake.calls == [], out.getvalue()


def test_experiment_equations_at_a_cap_starts_no_session(tmp_path: Path):
    cfg, skill = environment(tmp_path)
    write_record(cfg, "AAAA0001", [equation("(1)")])
    add_item(cfg, "AAAA0001")
    _over_the_cap(cfg)
    fake, out = FakeTranscribe(), io.StringIO()
    code = run_equations_experiment(cfg, EquationsOptions("eq1", ("AAAA0001",), 1, skill_dir=skill), fake, out,
                                    FakeRenderer())
    assert code == 3 and fake.calls == [], out.getvalue()


@pytest.mark.parametrize("argv, runner", [
    (["consolidate", "--name", "c", "--repeats", "1"], "run_consolidate_experiment"),
    (["summaries", "--name", "s", "--concepts", "x"], "run_summaries_experiment"),
    (["equations", "--name", "e", "--keys", "K"], "run_equations_experiment"),
])
def test_the_cap_options_reach_the_sessions(tmp_path: Path, monkeypatch, argv, runner):
    cfg, _, _ = consolidate_library(tmp_path)
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    seen = {}
    monkeypatch.setattr(command, runner, lambda *a, **k: seen.setdefault("caps", sessions.current().thresholds) and 0)
    assert command.experiment_main([*argv, "-H", "40", "-W", "50"], io.StringIO()) == 0
    caps = seen["caps"]
    assert (caps.five_hour_max, caps.weekly_max, caps.task) == (40, 50, "experiment")


def _caps_40_50(cfg) -> None:
    # Two workers are configured: the arms run one session at a time whatever the setting says.
    sessions.configure(sessions.settings_for(cfg, "experiment", 2, 40, 50))


def _says_the_caps(text: str) -> None:
    start = next((line for line in text.splitlines() if line.startswith("Start: model")), None)
    assert start is not None, text
    assert "caps 5-hour 40%, weekly 50%" in start, start
    assert ", 1 worker;" in start, start


def test_the_consolidate_dry_run_prints_the_caps_in_force(tmp_path: Path):
    cfg, _, skill = consolidate_library(tmp_path)
    _caps_40_50(cfg)
    fake, out = FakeConsolidate(R1), io.StringIO()
    code = run_consolidate_experiment(cfg, ConsolidateOptions("cons1", 2, skill_dir=skill, dry_run=True),
                                      extractor=fake, out=out)
    assert code == 0 and fake.calls == [], out.getvalue()
    _says_the_caps(out.getvalue())


def test_the_summaries_dry_run_prints_the_caps_in_force(tmp_path: Path):
    cfg, _, skill = summaries_library(tmp_path)
    _caps_40_50(cfg)
    fake, out = FakeSummarize(data_dir=cfg.data_dir), io.StringIO()
    code = run_summaries_experiment(cfg, SummariesOptions("sum1", ("salt expulsion", "pore salt depletion"), 1,
                                                          skill_dir=skill, dry_run=True), extractor=fake, out=out)
    assert code == 0 and fake.calls == [], out.getvalue()
    _says_the_caps(out.getvalue())


def test_the_equations_dry_run_prints_the_caps_in_force(tmp_path: Path):
    cfg, skill = environment(tmp_path)
    write_record(cfg, "AAAA0001", [equation("(1)")])
    add_item(cfg, "AAAA0001")
    _caps_40_50(cfg)
    fake, out = FakeTranscribe(), io.StringIO()
    code = run_equations_experiment(cfg, EquationsOptions("eq1", ("AAAA0001",), 1, skill_dir=skill, dry_run=True),
                                    fake, out, FakeRenderer())
    assert code == 0 and fake.calls == [], out.getvalue()
    _says_the_caps(out.getvalue())


def test_experiment_run_at_a_cap_starts_no_session_and_exits_3(tmp_path: Path):
    from zotwise.experiment.run import RunOptions, run_experiment
    from zotwise.ingest.driver import Options as IngestOptions, run_ingest
    from zotwise.refs.run import Clients

    from ingest_fakes import FakeExtractor, FakeZotero, config as ingest_config
    from refs_fakes import FakeCrossref, FakeOpenAlex
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    cfg = ingest_config(tmp_path)
    z.item("K1", added="2020-01-01T00:00:00Z")
    assert run_ingest(cfg, IngestOptions(limit=1), fetch=z, extractor=FakeExtractor(), out=io.StringIO(),
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex())) == 0
    usage_log(cfg.data_dir, 0.95, 0.2)
    fake, out = FakeExtractor(), io.StringIO()
    code = run_experiment(cfg, RunOptions(name="e1", repeats=2, items=["K1"]), extractor=fake, out=out)
    assert code == 3 and fake.calls == [], out.getvalue()
    assert "5-hour" in out.getvalue()
