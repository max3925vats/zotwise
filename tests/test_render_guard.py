"""A render with a version is a comparison and never touches the configured vault or index; the plain render,
hubs and index passes take the library lock whenever they write the configured vault or index. Fakes only."""

import logging
from pathlib import Path
from typing import List, Optional, Tuple

import pytest

from zotwise import cli
from zotwise.config import Config

from ingest_fakes import config


@pytest.fixture()
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    c = config(tmp_path)
    (tmp_path / "vault").mkdir()
    (c.data_dir / "out" / "0.6.0").mkdir(parents=True)
    monkeypatch.setattr(cli, "load_config", lambda: c)
    return c


@pytest.fixture()
def ran(monkeypatch: pytest.MonkeyPatch) -> List[Tuple[str, Optional[str]]]:
    calls: List[Tuple[str, Optional[str]]] = []
    monkeypatch.setattr(cli, "_passes", lambda args, *rest: calls.append((args.command, args.target)) or 0)
    return calls


def _hold(c: Config) -> Path:
    # pid 1 is always alive, so the lock reads as held by a live process.
    path = c.data_dir / "library.lock"
    path.write_text("pid 1 ingest run X\n")
    return path


@pytest.mark.parametrize("command", ["all", "render", "hubs"])
def test_a_version_render_without_both_other_folders_is_refused(cfg, ran, tmp_path, command, capsys):
    other_vault, other_index = tmp_path / "compare", tmp_path / "compare" / ".index"
    refused = [
        [command, "0.6.0"],
        [command, "0.6.0", "--vault", str(other_vault)],
        [command, "0.6.0", "--index-dir", str(other_index)],
        [command, "0.6.0", "--vault", str(cfg.vault_root), "--index-dir", str(other_index)],
        [command, "0.6.0", "--vault", str(other_vault), "--index-dir", str(cfg.index_dir)],
    ]
    for argv in refused:
        assert cli.main(argv) == 2, argv
        err = capsys.readouterr().err
        assert "a render with a version is a comparison" in err and "--vault" in err and "--index-dir" in err
    assert ran == []
    assert cli.main([command, "0.6.0", "--vault", str(other_vault), "--index-dir", str(other_index)]) == 0
    assert ran == [(command, "0.6.0")]


def test_the_same_folder_written_another_way_is_still_the_configured_one(cfg, ran, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["all", "0.6.0", "--vault", "vault/.", "--index-dir", "elsewhere"]) == 2
    assert ran == []


def test_a_comparison_render_takes_no_lock(cfg, ran, tmp_path):
    lock = _hold(cfg)
    for command in ("all", "render", "hubs"):
        assert cli.main([command, "0.6.0", "--vault", str(tmp_path / "c"), "--index-dir", str(tmp_path / "ci")]) == 0
    assert [c for c, _ in ran] == ["all", "render", "hubs"] and lock.exists()


@pytest.mark.parametrize("command", ["render", "hubs", "index", "all"])
def test_plain_passes_refuse_while_the_library_lock_is_held(cfg, ran, command, caplog):
    lock = _hold(cfg)
    with caplog.at_level(logging.ERROR):
        assert cli.main([command]) == 5
    assert "another zotwise run" in caplog.text and ran == [] and lock.exists()
    assert not any(cfg.vault_root.iterdir()) and not cfg.index_dir.exists()
    lock.unlink()
    assert cli.main([command]) == 0 and ran == [(command, None)] and not lock.exists()


def test_index_of_a_version_writes_only_another_index_folder(cfg, ran, tmp_path, capsys):
    # A version's index would replace the canonical one, so it needs an index folder of its own.
    assert cli.main(["index", "0.6.0"]) == 2
    assert cli.main(["index", "0.6.0", "--index-dir", str(cfg.index_dir)]) == 2
    assert ran == [] and "needs --index-dir" in capsys.readouterr().err
    lock = _hold(cfg)
    assert cli.main(["index", "0.6.0", "--index-dir", str(tmp_path / "ci")]) == 0 and lock.exists()


def test_hubs_dry_run_writes_nothing_and_takes_no_lock(cfg, ran):
    lock = _hold(cfg)
    assert cli.main(["hubs", "--dry-run"]) == 0 and ran == [("hubs", None)] and lock.exists()
