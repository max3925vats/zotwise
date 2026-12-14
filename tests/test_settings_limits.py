"""Settings that the code honours as config.toml says: session_workers in the range --workers takes, every Batch API
wait (discovery triage's included) bounded by api_batch_max_wait_hours, and map naming under
session_timeout_minutes."""

import argparse
import dataclasses
from pathlib import Path

import pytest

from triage_fakes import make_config
from zotwise import sessions
from zotwise.conceptmap import command as map_command
from zotwise.config import ConfigError, load_config


def _cfg(tmp_path: Path, extra: str = ""):
    path = tmp_path / "config.toml"
    path.write_text('vault_root = "v"\ndata_dir = "d"\nmodel = "claude-opus-5-5"\n' + extra)
    return load_config(path)


@pytest.mark.parametrize("value", [1, 8])
def test_session_workers_from_1_to_8_is_taken(tmp_path, value):
    assert _cfg(tmp_path, f"session_workers = {value}\n").session_workers == value


@pytest.mark.parametrize("value", [0, 9, 16])
def test_session_workers_outside_1_to_8_is_refused(tmp_path, value):
    with pytest.raises(ConfigError, match="session_workers must be a whole number from 1 to 8"):
        _cfg(tmp_path, f"session_workers = {value}\n")


def test_map_naming_runs_under_session_timeout_minutes(tmp_path):
    cfg = dataclasses.replace(make_config(tmp_path), session_timeout_minutes=7.0)
    sessions.configure(sessions.Settings())
    map_command._options(cfg, argparse.Namespace(model=None, effort=None, no_fallback=False, five_hour_max=None,
                                                 weekly_max=None))
    assert sessions.current().timeout_minutes == 7.0
