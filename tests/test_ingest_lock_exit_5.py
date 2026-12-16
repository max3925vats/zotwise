"""Commands that write the library's stores take the library lock; held by another live run, each gives up at
once with exit 5 and its reason on stderr (stdout stays empty), end to end through the command, not only by
the static scan of the handlers."""

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from zotwise.config import Config
from zotwise.exit_codes import EXIT_LOCK
from zotwise.ingest import reclassify, reclassify_auth, reclassify_refusals

from ingest_fakes import config


@pytest.fixture
def held(tmp_path: Path) -> Config:
    cfg = config(tmp_path)
    cfg.data_dir.mkdir()
    (cfg.data_dir / "state.sqlite").write_bytes(b"")          # present, never opened: the lock is refused first
    (cfg.data_dir / "library.lock").write_text("pid 1 run X\n")
    return cfg


def _found() -> Any:
    return SimpleNamespace(item_key="K1", skill_version="0.6.1", run_id="r1", transcript=Path("t.log"),
                           stop_line="stopped", auth="login", marker="m", model="m", refusal="r")


@pytest.mark.parametrize("module, fn", [(reclassify, "reclassify"), (reclassify_refusals, "reclassify_refusals"),
                                        (reclassify_auth, "reclassify_auth")])
def test_a_reclassify_command_with_the_library_lock_held_exits_5(held, module, fn, monkeypatch, capsys):
    monkeypatch.setattr(module, "find", lambda cfg: [_found()])
    monkeypatch.setattr(module, "_logged", lambda cfg: set())
    code = getattr(module, fn)(held, sys.stdout, False)
    got = capsys.readouterr()
    assert code == EXIT_LOCK == 5
    assert "another zotwise run" in got.err and "another zotwise run" not in got.out


def test_related_compare_with_the_library_lock_held_exits_5(held, monkeypatch, capsys):
    from zotwise.related import compare
    monkeypatch.setattr(compare, "load_config", lambda: held)
    monkeypatch.setattr(compare, "run_compare", lambda cfg, out: pytest.fail("ran the comparison"))
    assert compare.related_main(["compare"]) == EXIT_LOCK
    got = capsys.readouterr()
    assert "another zotwise run" in got.err and "another zotwise run" not in got.out


def test_db_build_with_the_library_lock_held_exits_5(held, capsys):
    from zotwise.db.command import run_build
    assert run_build(held, sys.stdout) == EXIT_LOCK
    got = capsys.readouterr()
    assert "another zotwise run" in got.err and "another zotwise run" not in got.out


def test_zotero_inventory_with_the_library_lock_held_exits_5(held, capsys):
    from zotwise.zotero.command import run_inventory
    assert run_inventory(held) == EXIT_LOCK
    got = capsys.readouterr()
    assert "another zotwise run" in got.err and "another zotwise run" not in got.out


@pytest.mark.parametrize("sub", ["clear-hold", "release"])
def test_a_hold_helper_with_the_library_lock_held_exits_5_and_changes_nothing(held, sub, monkeypatch, capsys):
    # The helpers wait for the lock as a scheduled run does; with no wait left they give up at once.
    from zotwise.ingest import command
    monkeypatch.setattr(command, "LOCK_WAIT_SECONDS", 0)
    monkeypatch.setattr(command, "load_config", lambda: held)
    before = (held.data_dir / "state.sqlite").read_bytes()
    assert command.ingest_main([sub, "K1"]) == EXIT_LOCK
    got = capsys.readouterr()
    assert "another zotwise run" in got.err and "nothing changed" in got.err
    assert "another zotwise run" not in got.out
    assert (held.data_dir / "state.sqlite").read_bytes() == before
