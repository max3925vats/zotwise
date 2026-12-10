"""`--model` and `--effort` for
one consolidate or summaries run, as for ingest. The override reaches the `claude`
argv, the header and run log record it, config.toml is never written, and an unknown effort is refused.
No test runs claude: the sessions are fakes."""

import io
import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from zotwise.config import load_config
from zotwise.consolidate import command as consolidate_command
from zotwise.consolidate.run import run_consolidate
from zotwise.ingest import extract as extract_mod
from zotwise.summaries import command as summaries_command

import consolidate_fakes
import summaries_fakes
from test_consolidate_run import PROPOSALS

OTHER_MODEL = "claude-opus-5"
CONFIG_TOML = ('vault_root = "v"\ndata_dir = "d"\nconsolidate_model = "claude-opus-5-5"\nconsolidate_effort = "high"\n'
               'summary_model = "claude-opus-5-5"\nsummary_effort = "high"\n')


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def _config_toml(tmp_path: Path, cfg, monkeypatch, module) -> Path:
    """A real config.toml on disk, read by the command through load_config, so a test can check that the run
    leaves its bytes as they were. The library's own paths come from the fake environment's config."""
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TOML)

    def load() -> object:
        read = load_config(path)
        return replace(cfg, consolidate_model=read.consolidate_model, consolidate_effort=read.consolidate_effort,
                       summary_model=read.summary_model, summary_effort=read.summary_effort)
    monkeypatch.setattr(module, "load_config", load)
    return path


def _arg(argv, name: str) -> str:
    return argv[argv.index(name) + 1]


def _last_log_line(cfg) -> dict:
    return json.loads((cfg.data_dir / "run_log.jsonl").read_text().splitlines()[-1])


# consolidate

def test_consolidate_override_reaches_the_argv_header_log_and_proposals(tmp_path, monkeypatch):
    cfg, z, skill = consolidate_fakes.library(tmp_path)
    path = _config_toml(tmp_path, cfg, monkeypatch, consolidate_command)
    fake = consolidate_fakes.FakeConsolidate(PROPOSALS, model=OTHER_MODEL)   # serves the model asked for
    # The command's own parser, then the run with the fake session and the test's skill folder.
    monkeypatch.setattr(consolidate_command, "run_consolidate",
                        lambda c, **kw: run_consolidate(c, extractor=fake, skill_dir=skill, verbose=True, **kw))
    out = io.StringIO()
    code = consolidate_command.consolidate_main(["--model", OTHER_MODEL, "--effort", "xhigh"], out=out)
    text = out.getvalue()
    assert code == 0
    argv = fake.calls[0]
    assert _arg(argv, "--model") == OTHER_MODEL and _arg(argv, "--effort") == "xhigh"
    assert f"Start: model {OTHER_MODEL}, effort xhigh, " in text
    assert f"model {OTHER_MODEL} for this run only (config.toml: claude-opus-5-5)" in text
    assert "effort xhigh for this run only (config.toml: high)" in text
    line = _last_log_line(cfg)
    assert line["type"] == "consolidate" and line["model"] == OTHER_MODEL and line["effort"] == "xhigh"
    kept = (cfg.data_dir / "logs" / "consolidate" / f"{line['run_id']}.proposals.yaml").read_text()
    assert kept.splitlines()[0] == f"# consolidate run {line['run_id']}: model {OTHER_MODEL}, effort xhigh"
    assert kept.endswith(PROPOSALS)
    # config.toml is the default, never written.
    assert path.read_text() == CONFIG_TOML and load_config(path).consolidate_model == "claude-opus-5-5"


def test_consolidate_without_options_uses_config_and_says_nothing_differs(tmp_path):
    cfg, z, skill = consolidate_fakes.library(tmp_path)
    fake = consolidate_fakes.FakeConsolidate(PROPOSALS)
    out = io.StringIO()
    assert run_consolidate(cfg, extractor=fake, out=out, skill_dir=skill, verbose=True) == 0
    assert _arg(fake.calls[0], "--model") == cfg.consolidate_model and "for this run only" not in out.getvalue()


def test_consolidate_dry_run_accepts_and_prints_both(tmp_path, monkeypatch):
    cfg, z, skill = consolidate_fakes.library(tmp_path)
    path = _config_toml(tmp_path, cfg, monkeypatch, consolidate_command)
    log_before = (cfg.data_dir / "run_log.jsonl").read_bytes()     # the library's own ingest wrote it
    out = io.StringIO()
    code = consolidate_command.consolidate_main(["--dry-run", "--model", OTHER_MODEL, "--effort", "medium"], out=out)
    text = out.getvalue()
    assert code == 0 and "DRY RUN" in text and f"Start: model {OTHER_MODEL}, effort medium" in text
    assert f"model {OTHER_MODEL} for this run only (config.toml: claude-opus-5-5)" in text
    assert (cfg.data_dir / "run_log.jsonl").read_bytes() == log_before and path.read_text() == CONFIG_TOML


# summaries

def test_summaries_override_reaches_the_argv_header_log_and_stored_rows(tmp_path, monkeypatch):
    cfg, z, skill = summaries_fakes.library(tmp_path)
    path = _config_toml(tmp_path, cfg, monkeypatch, summaries_command)
    fake = summaries_fakes.FakeSummarize(data_dir=cfg.data_dir, model=OTHER_MODEL)   # serves the model asked for
    real = summaries_command.run_summaries
    monkeypatch.setattr(summaries_command, "run_summaries",
                        lambda c, opts, out: real(c, opts, extractor=fake, out=out, skill_dir=skill, verbose=True))
    out = io.StringIO()
    code = summaries_command.summaries_main(["--model", OTHER_MODEL, "--effort", "low", "--limit", "5"], out=out)
    text = out.getvalue()
    assert code == 0
    for argv in fake.calls:
        assert _arg(argv, "--model") == OTHER_MODEL and _arg(argv, "--effort") == "low"
    assert f"Start: model {OTHER_MODEL}, effort low, " in text
    assert f"model {OTHER_MODEL} for this run only (config.toml: claude-opus-5-5)" in text
    assert "effort low for this run only (config.toml: high)" in text
    line = _last_log_line(cfg)
    assert line["type"] == "summaries" and line["model"] == OTHER_MODEL and line["effort"] == "low"
    # Each stored row records the model it was written with, the override and not config.toml's.
    conn = sqlite3.connect(cfg.summaries_path)
    try:
        rows = conn.execute("SELECT DISTINCT model, effort FROM texts").fetchall()
    finally:
        conn.close()
    assert rows == [(OTHER_MODEL, "low")]
    assert path.read_text() == CONFIG_TOML and load_config(path).summary_model == "claude-opus-5-5"


def test_summaries_dry_run_accepts_and_prints_both(tmp_path, monkeypatch):
    cfg, z, skill = summaries_fakes.library(tmp_path)
    path = _config_toml(tmp_path, cfg, monkeypatch, summaries_command)
    out = io.StringIO()
    code = summaries_command.summaries_main(["--dry-run", "--model", OTHER_MODEL, "--limit", "5"], out=out)
    text = out.getvalue()
    assert code == 0 and "DRY RUN" in text and f"Start: model {OTHER_MODEL}, effort high" in text
    assert f"model {OTHER_MODEL} for this run only (config.toml: claude-opus-5-5)" in text
    assert "effort high for this run only" not in text      # only what differs is said
    assert not cfg.summaries_path.exists() and path.read_text() == CONFIG_TOML


# both

@pytest.mark.parametrize("main", [consolidate_command.consolidate_main, summaries_command.summaries_main])
def test_an_unknown_effort_is_refused(main, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--dry-run", "--effort", "extreme"], out=io.StringIO())
    assert exc.value.code == 2 and "unknown value 'extreme'" in capsys.readouterr().err
