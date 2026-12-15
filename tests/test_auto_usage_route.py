"""The route auto_run.sh reads for a zotwise run: a run started without Batch API permission counts as a
subscription run whatever config.toml says. zotwise itself reads the config the same way; a `--route batch_api`
typed under the switch is not rewritten there, and that run stops at the Keychain refusal, so no money moves."""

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
    # auto_run's own gates treat it as a subscription run; the zotwise run it starts stops at the key refusal.
    assert au.route_from(["ingest", "--route", "batch_api"], "run", batch_config) == "subscription"


@pytest.mark.parametrize("only", [False, True])
def test_a_typed_route_that_is_not_a_route_is_refused(batch_config, monkeypatch, only):
    # Checked whether or not the run is held to the subscription, so a typo never passes as a route.
    for name in env_names("ZOTWISE_SUBSCRIPTION_ONLY"):
        monkeypatch.delenv(name, raising=False)
    if only:
        monkeypatch.setenv("ZOTWISE_SUBSCRIPTION_ONLY", "1")
    au = _auto_usage()
    for argv in (["ingest", "--route", "batch"], ["ingest", "--route=subs"], ["ingest", "-rbatchapi"]):
        with pytest.raises(ValueError, match="subscription or batch_api"):
            au.route_from(argv, "run", batch_config)


def test_the_route_command_exits_2_on_a_route_that_is_not_one(batch_config, monkeypatch, capsys, tmp_path):
    for name in env_names("ZOTWISE_SUBSCRIPTION_ONLY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AUTO_RUN_CONFIG", str(batch_config))
    au = _auto_usage()
    assert au.main(["--data-dir", str(tmp_path), "route", "ingest", "--route", "batch"]) == 2
    assert "batch" in capsys.readouterr().err
