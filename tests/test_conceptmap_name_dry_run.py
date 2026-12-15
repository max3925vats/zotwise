"""`map name -n` says which groups a naming run would send and writes nothing but its run log: no session, no
check file, the map file as it was, and no lock needed."""

import io

import pytest

from map_fakes import make_db
from zotwise.conceptmap import command, store
from zotwise.conceptmap.grouping import group_hubs
from zotwise.conceptmap.inputs import read_inputs
from zotwise.conceptmap.place import fold_in
from zotwise.config import Config
from zotwise.lock import LIBRARY, locks


def _no_session(*args, **kwargs):
    raise AssertionError("a dry run started a model session")


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    c = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data")
    c.data_dir.mkdir(parents=True)
    make_db(c.corpus_db_path)
    inputs = read_inputs(c.corpus_db_path, c.summary_min_papers)
    store.save(c.map_path, fold_in(None, group_hubs(inputs), inputs)[0])
    monkeypatch.setattr(command, "load_config", lambda: c)
    return c


def _files(root):
    return sorted(p.relative_to(root) for p in root.rglob("*") if p.is_file())


def test_name_dry_run_lists_the_groups_and_writes_nothing(cfg):
    before = cfg.map_path.read_bytes()
    files = _files(cfg.data_dir)
    out = io.StringIO()
    assert command.map_main(["name", "-n"], out, extractor=_no_session) == 0, out.getvalue()
    text = out.getvalue()
    assert "3 groups" in text and "DRY RUN" in text
    assert cfg.map_path.read_bytes() == before
    # The one new file is the dry run's own log, as every command keeps one.
    new = [p for p in _files(cfg.data_dir) if p not in files]
    assert len(new) == 1 and new[0].parts[:2] == ("logs", "runs"), new
    assert not (cfg.vault_root / cfg.map_dir).exists()


def test_name_try_dry_run_names_only_the_first_n(cfg):
    out = io.StringIO()
    assert command.map_main(["name", "--try", "2", "-n"], out, extractor=_no_session) == 0, out.getvalue()
    assert "2 groups" in out.getvalue()
    assert not (cfg.data_dir / "logs" / "map").exists()


def test_name_dry_run_needs_neither_claude_nor_the_lock(cfg, monkeypatch):
    monkeypatch.setattr(command.shutil, "which", lambda name: None)
    out = io.StringIO()
    with locks(cfg.data_dir, (LIBRARY,), "a weekly run", lambda m: None):
        assert command.map_main(["name", "--dry-run"], out) == 0, out.getvalue()


def test_name_dry_run_without_a_map_says_so(cfg, capsys):
    cfg.map_path.unlink()
    out = io.StringIO()
    assert command.map_main(["name", "-n"], out, extractor=_no_session) == 1
    assert "map build" in capsys.readouterr().err
