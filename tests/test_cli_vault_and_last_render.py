"""`zotwise hubs` and `all` into the configured vault, however the vault path is written, keep the concept map;
a last-render record that cannot be written warns and the render still succeeds. Fakes only."""

import logging
from pathlib import Path
from typing import List

import pytest

from zotwise import cli
from zotwise.config import Config
from zotwise.conceptmap.step import MapStep
from zotwise.render.hub_orphans import HubReport

from ingest_fakes import config


@pytest.fixture()
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    c = config(tmp_path)
    (tmp_path / "vault").mkdir(exist_ok=True)
    (c.data_dir / "out" / "0.6.0").mkdir(parents=True)
    monkeypatch.setattr(cli, "load_config", lambda: c)
    return c


def test_the_concept_map_runs_for_the_configured_vault_written_another_way(cfg: Config, tmp_path: Path,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    prepared: List[bool] = []
    monkeypatch.setattr(cli, "load_snapshot", lambda path: {})
    monkeypatch.setattr(cli, "_load_yaml", lambda path: [])
    monkeypatch.setattr(cli, "load_notenames", lambda index_dir: {})
    monkeypatch.setattr(cli, "map_prepare", lambda *a, **k: prepared.append(True) or MapStep())
    monkeypatch.setattr(cli, "pass_c", lambda *a, **k: HubReport())
    (tmp_path / "elsewhere").mkdir()
    # The configured vault, through `..`: the same folder, so its concept map is prepared.
    assert cli.main(["hubs", "--vault", str(tmp_path / "elsewhere" / ".." / "vault")]) == 0
    assert prepared == [True]


def test_a_last_render_record_that_cannot_be_written_warns_and_succeeds(cfg: Config, caplog,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_passes", lambda *a: 0)

    def full(data_dir: Path, by: str) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(cli.last_render, "record", full)
    with caplog.at_level(logging.WARNING):
        assert cli.main(["all"]) == 0
    assert any(r.levelno == logging.WARNING and "last render" in r.getMessage()
               and "No space left on device" in r.getMessage() for r in caplog.records)
