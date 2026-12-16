"""An ingest run that cannot start says why on stderr and nothing on stdout, so a caller that pipes stdout (or
--quiet) still sees the reason."""

import dataclasses
from pathlib import Path

import pytest

from zotwise.ingest import driver
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.skill import SkillError

from ingest_fakes import FakeExtractor, FakeZotero, config


def test_missing_config_keys_go_to_stderr(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    cfg = dataclasses.replace(config(tmp_path), zotero_api="")
    assert run_ingest(cfg, Options(limit=1), fetch=FakeZotero(tmp_path / "z"), extractor=FakeExtractor()) == 1
    got = capsys.readouterr()
    assert got.out == "" and "config.toml needs zotero_api, zotero_data_dir and model" in got.err


def test_a_bad_skill_pin_goes_to_stderr(tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch) -> None:
    def broken() -> str:
        raise SkillError("the pinned skill is missing")

    monkeypatch.setattr(driver, "skill_version", broken)
    cfg = config(tmp_path)
    (tmp_path / "vault").mkdir()
    assert run_ingest(cfg, Options(limit=1), fetch=FakeZotero(tmp_path / "z"), extractor=FakeExtractor()) == 1
    got = capsys.readouterr()
    assert got.out == "" and "the pinned skill is missing" in got.err


def test_a_folder_setting_error_goes_to_stderr(tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch) -> None:
    from zotwise.render.passes import RenderError

    def refuse(*args, **kwargs):
        raise RenderError("folder setting changed without moving the folder")

    monkeypatch.setattr(driver, "check_paths", refuse)
    assert run_ingest(config(tmp_path), Options(limit=1), fetch=FakeZotero(tmp_path / "z"),
                      extractor=FakeExtractor()) == 1
    got = capsys.readouterr()
    assert got.out == "" and "folder setting changed" in got.err


def test_a_markdown_input_mode_without_its_skill_goes_to_stderr(tmp_path: Path, capsys: pytest.CaptureFixture,
                                                                monkeypatch) -> None:
    monkeypatch.setattr(driver.input_items, "config_error", lambda cfg: "input mode needs its skill")
    (tmp_path / "vault").mkdir()
    assert run_ingest(config(tmp_path), Options(limit=1), fetch=FakeZotero(tmp_path / "z"),
                      extractor=FakeExtractor()) == 1
    got = capsys.readouterr()
    assert got.out == "" and "input mode needs its skill" in got.err


def test_a_skill_error_of_a_subcommand_goes_to_stderr(tmp_path: Path, capsys: pytest.CaptureFixture,
                                                      monkeypatch) -> None:
    from zotwise.ingest import command

    def broken(*args, **kwargs):
        raise SkillError("the pinned skill is missing")

    monkeypatch.setattr(command, "load_config", lambda: config(tmp_path))
    monkeypatch.setattr(command, "_status", broken)
    assert command.ingest_main(["status"]) == 1
    got = capsys.readouterr()
    assert got.out == "" and "the pinned skill is missing" in got.err
