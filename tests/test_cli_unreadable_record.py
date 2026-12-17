"""`zotwise render` and `zotwise all` treat a corpus JSON that will not parse as the ingest render does: the
note is left as it is and nothing fails, since the paper has not left the corpus."""

import argparse
import io
import logging
from pathlib import Path

import pytest

from zotwise import cli
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.refs.run import Clients

from ingest_fakes import FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def _broken_library(tmp_path: Path):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    cfg = config(tmp_path)
    z.item("KGOOD")
    z.item("KBAD")
    assert run_ingest(cfg, Options(limit=5), fetch=z, extractor=FakeExtractor(), out=io.StringIO(),
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex())) == 0
    note = next(p for p in cfg.vault_root.rglob("*.md") if "zotero_key: KBAD" in p.read_text())
    next(cfg.out_dir.glob("*/KBAD.json")).write_text("{not json")
    return cfg, note


@pytest.mark.parametrize("command", ["render", "all"])
def test_the_pass_skips_an_unreadable_record_names_it_and_fails_nothing(tmp_path: Path, caplog, capsys, command: str) -> None:
    cfg, note = _broken_library(tmp_path)
    before = note.read_text()
    capsys.readouterr()
    args = argparse.Namespace(command=command, target=None, dry_run=False)
    with caplog.at_level(logging.INFO):
        code = cli._passes(args, cfg, cfg.vault_root, cfg.out_dir, cfg.index_dir)
    assert code == 0
    assert note.read_text() == before
    # Named as an error, as the ingest render names it, and not counted as a failed note.
    assert any(r.levelno == logging.ERROR and "render: skipped KBAD.json" in r.getMessage() for r in caplog.records)
    assert not any("FAILED KBAD.json" in r.getMessage() for r in caplog.records)
    assert capsys.readouterr().out == ""


def test_rendering_one_unreadable_record_by_its_path_fails(tmp_path: Path, caplog, capsys) -> None:
    # Asked for that one note, a record that cannot be read is a failure, not a silent "0 rendered".
    cfg, note = _broken_library(tmp_path)
    before = note.read_text()
    target = next(cfg.out_dir.glob("*/KBAD.json"))
    args = argparse.Namespace(command="render", target=str(target), dry_run=False)
    with caplog.at_level(logging.INFO):
        code = cli._passes(args, cfg, cfg.vault_root, target, cfg.index_dir)
    assert code == 1
    assert note.read_text() == before
    assert any(r.levelno == logging.ERROR and "render: skipped KBAD.json" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("command", ["index", "hubs"])
def test_index_and_hubs_name_an_unreadable_record_under_their_own_name(tmp_path: Path, caplog, command: str) -> None:
    cfg, _ = _broken_library(tmp_path)
    args = argparse.Namespace(command=command, target=None, dry_run=False)
    with caplog.at_level(logging.INFO):
        code = cli._passes(args, cfg, cfg.vault_root, cfg.out_dir, cfg.index_dir)
    assert code == 0
    assert any(r.levelno == logging.ERROR and f"{command}: skipped KBAD.json" in r.getMessage()
               for r in caplog.records)
    assert not any("render: skipped" in r.getMessage() for r in caplog.records)
