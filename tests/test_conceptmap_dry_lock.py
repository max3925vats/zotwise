"""`map build -n` and `map place -n` write nothing, so they take no lock and run while another run holds the
library lock; the real ones still stop on it."""

import io

import pytest

from zotwise.conceptmap import command
from zotwise.config import Config
from zotwise.lock import LIBRARY, locks


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    c = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data")
    c.data_dir.mkdir(parents=True)
    monkeypatch.setattr(command, "load_config", lambda: c)
    monkeypatch.setattr(command, "_run", lambda cfg, args, out, extractor: 0)
    return c


@pytest.mark.parametrize("action", ["build", "place"])
def test_a_dry_run_runs_while_the_library_lock_is_held(cfg, action):
    out = io.StringIO()
    with locks(cfg.data_dir, (LIBRARY,), "a weekly run", lambda m: None):
        assert command.map_main([action, "--dry-run"], out) == 0, out.getvalue()


@pytest.mark.parametrize("action", ["build", "place"])
def test_the_real_one_stops_on_the_held_lock(cfg, action):
    out = io.StringIO()
    with locks(cfg.data_dir, (LIBRARY,), "a weekly run", lambda m: None):
        assert command.map_main([action], out) == 5
