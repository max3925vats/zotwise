"""`last render` is the last render that succeeded, recorded by every step that renders the configured vault (the
plain `all`, `render` and `hubs`, and the corpus render of ingest, summaries and the weekly run), never the newest
`all` log, which a failed run writes too. Fakes only."""

from pathlib import Path
from typing import List, Optional, Tuple

import pytest

from zotwise import cli
from zotwise.config import Config
from zotwise.control import status
from zotwise.ingest import render_step
from zotwise.render import last_render

from ingest_fakes import config


@pytest.fixture()
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    c = config(tmp_path)
    (tmp_path / "vault").mkdir(exist_ok=True)
    (c.data_dir / "out" / "0.6.0").mkdir(parents=True)
    monkeypatch.setattr(cli, "load_config", lambda: c)
    return c


def _passes(monkeypatch: pytest.MonkeyPatch, code: int) -> List[Tuple[str, Optional[str]]]:
    calls: List[Tuple[str, Optional[str]]] = []
    monkeypatch.setattr(cli, "_passes", lambda args, *rest: calls.append((args.command, args.target)) or code)
    return calls


@pytest.mark.parametrize("command", ["all", "render", "hubs"])
def test_a_plain_render_that_succeeds_is_recorded(cfg: Config, monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    _passes(monkeypatch, 0)
    assert cli.main([command]) == 0
    got = last_render.read(cfg.data_dir)
    assert got is not None and got["by"] == command
    assert status.corpus(cfg)["render"]["by"] == command and status.corpus(cfg)["render"]["last"]


def test_a_failed_render_and_a_comparison_or_dry_run_are_not(cfg: Config, monkeypatch: pytest.MonkeyPatch,
                                                             tmp_path: Path) -> None:
    _passes(monkeypatch, 1)
    assert cli.main(["all"]) == 1
    _passes(monkeypatch, 0)
    assert cli.main(["hubs", "--dry-run"]) == 0
    assert cli.main(["render", "0.6.0", "--vault", str(tmp_path / "c"), "--index-dir", str(tmp_path / "ci")]) == 0
    assert cli.main(["index"]) == 0
    assert last_render.read(cfg.data_dir) is None


def test_the_corpus_render_of_ingest_records_only_when_it_succeeds(cfg: Config,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(render_step, "_render_corpus", lambda *a, **k: {"failed": ["boom"]})
    assert render_step.render_corpus(cfg, {}) == {"failed": ["boom"]}
    assert last_render.read(cfg.data_dir) is None
    monkeypatch.setattr(render_step, "_render_corpus", lambda *a, **k: {"papers": 3})
    render_step.render_corpus(cfg, {})
    got = last_render.read(cfg.data_dir)
    assert got is not None and got["by"] == "corpus render"


def test_status_reads_the_record_not_the_newest_all_log(cfg: Config) -> None:
    runs = cfg.data_dir / "logs" / "runs"
    runs.mkdir(parents=True)
    (runs / "20261213T150000Z-all.log").write_text("a failed all run still writes its log\n")
    assert status.corpus(cfg)["render"]["last"] is None
    last_render.record(cfg.data_dir, "hubs")
    got = status.corpus(cfg)["render"]
    assert got["last"] is not None and got["by"] == "hubs"


def test_the_status_line_with_no_render_recorded_says_so_never_none(cfg: Config) -> None:
    from zotwise.control.text import status_lines
    text = "\n".join(status_lines(status.snapshot(cfg, ["corpus"])))
    assert "last render not recorded yet" in text and "database built not built yet" not in text
    assert "None" not in text


def test_a_single_file_render_is_not_the_last_render(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    # One note rendered says nothing about the hubs or the other notes, so the status must not call it a render.
    one = cfg.data_dir / "out" / "0.6.0" / "KONE.json"
    one.write_text("{}\n")
    _passes(monkeypatch, 0)
    assert cli.main(["render", str(one)]) == 0
    assert last_render.read(cfg.data_dir) is None


def test_the_corpus_render_goes_on_when_its_record_cannot_be_written(cfg: Config, monkeypatch: pytest.MonkeyPatch,
                                                                    caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(render_step, "_render_corpus", lambda *a, **k: {"papers": 3})

    def full(data_dir: Path, by: str) -> None:
        raise OSError("No space left on device")
    monkeypatch.setattr(render_step.last_render, "record", full)
    assert render_step.render_corpus(cfg, {}) == {"papers": 3}
    assert "last render record could not be written" in caplog.text
