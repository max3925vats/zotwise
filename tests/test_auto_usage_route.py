"""The route auto_run.sh reads for a zotwise run: a run started without Batch API permission stays on the
subscription whatever config.toml says, as the zotwise run itself does."""

import importlib.util
from pathlib import Path

import pytest

from zotwise.legacy_names import env_names

ROOT = Path(__file__).resolve().parents[1]


def _auto_usage():
    spec = importlib.util.spec_from_file_location("auto_usage_route", ROOT / "scripts" / "auto_usage.py")
    au = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(au)
    return au


@pytest.fixture
def batch_config(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text('extract_route = "batch_api"\nsummary_route = "batch_api"\n', encoding="utf-8")
    return path


def test_the_config_route_is_read_without_the_switch(batch_config, monkeypatch):
    for name in env_names("ZOTWISE_SUBSCRIPTION_ONLY"):        # the old name too
        monkeypatch.delenv(name, raising=False)
    au = _auto_usage()
    assert au.route_from(["ingest"], "run", batch_config) == "batch_api"
    assert au.route_from(["summaries"], "summaries", batch_config) == "batch_api"


def test_a_subscription_only_run_takes_the_subscription_whatever_config_says(batch_config, monkeypatch):
    monkeypatch.setenv("ZOTWISE_SUBSCRIPTION_ONLY", "1")
    au = _auto_usage()
    assert au.route_from(["ingest"], "run", batch_config) == "subscription"
    assert au.route_from(["summaries"], "summaries", batch_config) == "subscription"
    assert au.route_from(["ingest", "--route", "batch_api"], "run", batch_config) == "subscription"
