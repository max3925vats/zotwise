"""Every command that starts a `claude` session exits 2 when the `claude` command is not on the PATH: consolidate,
summaries, equations fill, ask eval, map name, discovery triage on the subscription, `experiment run` and the
experiment arms (consolidate, summaries, equations). "Zotero or claude unreachable" in every command, never an error (1) or done (0), and the reason goes
to stderr, so a caller piping stdout or running with --quiet still sees it. Every command here writes to the
process's own stdout (out None), as on a terminal, so the two streams are read apart."""

import io
import sys
from pathlib import Path

import pytest

from zotwise.ask.eval_run import Options, run_eval
from zotwise.conceptmap import command as map_command
from zotwise.config import Config
from zotwise.consolidate.run import run_consolidate
from zotwise.equations.run import FillOptions, run_fill
from zotwise.experiment.consolidate import ConsolidateOptions, run_consolidate_experiment
from zotwise.experiment.equations import EquationsOptions, run_equations_experiment
from zotwise.experiment.run import RunOptions, run_experiment
from zotwise.experiment.summaries import SummariesOptions, run_summaries_experiment
from zotwise.ingest.driver import Options as IngestOptions, run_ingest
from zotwise.refs.run import Clients
from zotwise.summaries.run import SummaryOptions, run_summaries

import consolidate_fakes
import equations_fakes
import summaries_fakes
from equations_fakes import FakeRenderer
from ingest_fakes import FakeExtractor, FakeZotero, config as ingest_config
from refs_fakes import FakeCrossref, FakeOpenAlex
from test_ask_eval_run import MONDAY, _scripts, cfg  # noqa: F401

MISSING = "The `claude` command is not on PATH"


@pytest.fixture(autouse=True)
def no_claude(monkeypatch):
    import shutil
    real = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: None if name == "claude" else real(name, *a, **k))


def _on_stderr(capsys) -> None:
    got = capsys.readouterr()
    assert MISSING in got.err, got
    assert MISSING not in got.out, got


def test_consolidate_exits_2(tmp_path: Path, capsys):
    lib, _, skill = consolidate_fakes.library(tmp_path)
    assert run_consolidate(lib, skill_dir=skill, verbose=False) == 2
    _on_stderr(capsys)


def test_summaries_exits_2(tmp_path: Path, capsys):
    lib, _, skill = summaries_fakes.library(tmp_path)
    assert run_summaries(lib, SummaryOptions(), skill_dir=skill, verbose=False) == 2
    _on_stderr(capsys)


def test_equations_fill_exits_2(tmp_path: Path, capsys):
    lib, skill = equations_fakes.environment(tmp_path)
    equations_fakes.write_record(lib, "AAAA0001", [equations_fakes.equation("(1)")])
    equations_fakes.add_item(lib, "AAAA0001")
    assert run_fill(lib, FillOptions(no_render=True), skill_dir=skill, verbose=False, renderer=FakeRenderer()) == 2
    _on_stderr(capsys)


def test_ask_eval_exits_2(cfg, capsys):  # noqa: F811
    assert run_eval(cfg, Options(name="t1"), None, now=lambda: MONDAY, verbose=False) == 2
    _on_stderr(capsys)


def test_map_name_exits_2(tmp_path: Path, monkeypatch, capsys):
    c = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data")
    monkeypatch.setattr(map_command, "load_config", lambda: c)
    # stdout itself, so a line sent to the wrong stream shows.
    assert map_command.map_main(["name"], sys.stdout) == 2
    got = capsys.readouterr()
    assert "claude" in got.err and "claude" not in got.out


def test_experiment_run_exits_2(tmp_path: Path, capsys):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    lib = ingest_config(tmp_path)
    z.item("K1", added="2020-01-01T00:00:00Z")
    # An ingest first, with a fake session, so the experiment has a paper to plan.
    assert run_ingest(lib, IngestOptions(limit=1), fetch=z, extractor=FakeExtractor(), out=io.StringIO(),
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex())) == 0
    capsys.readouterr()
    assert run_experiment(lib, RunOptions(name="e1", repeats=1, items=["K1"])) == 2
    _on_stderr(capsys)
    assert not (lib.data_dir / "experiments" / "e1").exists()


def test_experiment_consolidate_exits_2(tmp_path: Path, capsys):
    lib, _, skill = consolidate_fakes.library(tmp_path)
    assert run_consolidate_experiment(lib, ConsolidateOptions("c1", 1, skill_dir=skill)) == 2
    _on_stderr(capsys)
    assert not (lib.data_dir / "experiments" / "c1").exists()


def test_experiment_summaries_exits_2(tmp_path: Path, capsys):
    lib, _, skill = summaries_fakes.library(tmp_path)
    assert run_summaries_experiment(lib, SummariesOptions("s1", ("salt expulsion",), 1, skill_dir=skill)) == 2
    _on_stderr(capsys)
    assert not (lib.data_dir / "experiments" / "s1").exists()


def test_experiment_equations_exits_2(tmp_path: Path, capsys):
    lib, skill = equations_fakes.environment(tmp_path)
    equations_fakes.write_record(lib, "AAAA0001", [equations_fakes.equation("(1)")])
    equations_fakes.add_item(lib, "AAAA0001")
    assert run_equations_experiment(lib, EquationsOptions("eq1", ("AAAA0001",), 1, skill_dir=skill),
                                    renderer=FakeRenderer()) == 2
    _on_stderr(capsys)
    assert not (lib.data_dir / "experiments" / "eq1").exists()


def test_discovery_triage_on_the_subscription_exits_2(tmp_path: Path, monkeypatch, capsys):
    import argparse
    from zotwise.discovery.triage.command import triage_command
    from zotwise.ingest.extract import run_claude
    from triage_fakes import add_candidates, give_options, make_config, skill, write_hubs
    lib = make_config(tmp_path)
    write_hubs(lib)
    give_options(monkeypatch)
    add_candidates(lib, 3)
    args = argparse.Namespace(run_id="run1", route=None, batch=25, limit=None, usd_total=None)
    # The real session runner, so the run asks for `claude` on the PATH before starting any session.
    assert triage_command(lib, [], args, None, run_claude, None, skill(tmp_path)) == 2
    # The reason is on stderr; stdout keeps only the run's own result line ("Stopped: ...").
    got = capsys.readouterr()
    assert MISSING.lower() in got.err.lower(), got
    assert [line for line in got.out.splitlines() if MISSING.lower() in line.lower()] == \
        [f"Stopped: {MISSING[0].lower()}{MISSING[1:]}"], got
