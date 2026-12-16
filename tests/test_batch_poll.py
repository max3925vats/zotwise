"""api_batch_poll_minutes and --poll-minutes: how often a Batch API run checks its batch."""

import argparse
from pathlib import Path

import pytest

from zotwise.batch_api import api_run, minutes, wait
from zotwise.config import Config
from zotwise.run_options import add_route_options, with_poll


class Ended:
    def __init__(self, polls: int) -> None:
        self.polls = polls
        self.messages = self
        self.batches = self

    def retrieve(self, batch_id):
        self.polls -= 1
        return {"processing_status": "ended" if self.polls < 0 else "in_progress"}


def _cfg(**kw):
    return Config(vault_root=Path("."), data_dir=Path("data"), **kw)


def test_config_default_and_run_carry_the_interval():
    assert _cfg().api_batch_poll_minutes == 5
    assert api_run(_cfg(api_batch_poll_minutes=3), None).poll_minutes == 3


def test_a_run_carries_the_configured_longest_wait():
    assert api_run(_cfg(api_batch_max_wait_hours=2.5), None).max_wait_hours == 2.5
    assert api_run(_cfg(api_batch_max_wait_hours=0.5), None).max_wait_hours == 0.5


def test_wait_sleeps_the_interval():
    sleeps = []
    assert wait(Ended(2), "b", sleeps.append, lambda: 0.0, 1, poll_minutes=3) and sleeps == [180, 180]


def test_flag_overrides_the_setting_for_one_run():
    parser = argparse.ArgumentParser()
    add_route_options(parser, "extract_route")
    cfg = _cfg(api_batch_poll_minutes=5)
    assert with_poll(cfg, parser.parse_args(["--poll-minutes", "1"])).api_batch_poll_minutes == 1
    assert with_poll(cfg, parser.parse_args([])) is cfg
    with pytest.raises(SystemExit):
        parser.parse_args(["--poll-minutes", "0"])


def test_log_words():
    assert minutes(1) == "minute" and minutes(5) == "5 minutes"


def test_config_file_value_is_read_and_checked(tmp_path):
    from zotwise.config import ConfigError, load_config
    path = tmp_path / "config.toml"
    path.write_text(f'vault_root = "{tmp_path}"\ndata_dir = "{tmp_path}"\napi_batch_poll_minutes = 2\n')
    assert load_config(path).api_batch_poll_minutes == 2
    path.write_text(f'vault_root = "{tmp_path}"\ndata_dir = "{tmp_path}"\napi_batch_poll_minutes = 0\n')
    with pytest.raises(ConfigError):
        load_config(path)
