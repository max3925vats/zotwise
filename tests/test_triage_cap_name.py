"""A Batch API triage round that cannot submit everything names the cap that applies: the config's
api_usd_cap_per_run, the run's --usd-cap, or a lower --usd-total. Fake route; nothing reaches the network."""

import argparse
import io
from contextlib import redirect_stderr
from typing import Any, List

import pytest

from zotwise.config import Config
from zotwise.discovery.explore.triage import run_cap, run_cap_name
from zotwise.discovery.triage.apirun import Spend, api_round
from zotwise.discovery.triage.run import spend_for
from zotwise.discovery.triage.store import BatchRecord


class Stop(Exception):
    pass


class _Estimate:
    system_tokens = 10_000

    def line(self, model: str) -> str:
        return f"Batch API: estimate for {model}"


class FakeRoute:
    """Fits `k` requests; anything past the cap lines stops the test."""

    def __init__(self, k: int) -> None:
        self.k = k

    def estimate(self, model: str, system: Any, messages: List[Any]) -> _Estimate:
        return _Estimate()

    def fit(self, left: float, n: int) -> int:
        return self.k

    def prefix(self, k: int) -> Any:
        raise Stop


def _round(k: int, spend: Spend) -> str:
    template = BatchRecord("", "run1", "triage", "claude-opus-5", "medium", "h", "0.3.0")
    records = [{"cand_id": i, "title": f"Paper {i}", "hub_options": ()} for i in (1, 2, 3)]
    err = io.StringIO()
    with redirect_stderr(err):
        try:
            api_round(FakeRoute(k), None, template, [], records, [], spend, None)
        except Stop:
            pass
    return err.getvalue()


@pytest.mark.parametrize("k", [0, 2])
def test_the_round_names_the_run_cap_it_was_given(k):
    text = _round(k, Spend(4.0, name="--usd-cap"))
    assert "--usd-cap ($4.00)" in text and "api_usd_cap_per_run" not in text, text


def test_the_round_names_the_config_cap_by_default():
    assert "api_usd_cap_per_run ($20.00)" in _round(0, Spend(20.0))


def test_the_weekly_spend_names_a_lower_usd_total(tmp_path):
    cfg = Config(vault_root=tmp_path, data_dir=tmp_path, api_usd_cap_per_run=20.0)
    assert (spend_for(cfg, None).cap, spend_for(cfg, None).name) == (20.0, "api_usd_cap_per_run")
    assert (spend_for(cfg, 5.0).cap, spend_for(cfg, 5.0).name) == (5.0, "--usd-total")
    assert spend_for(cfg, 50.0).name == "api_usd_cap_per_run"


def test_an_explore_run_names_its_usd_cap_or_a_lower_usd_total(tmp_path):
    cfg = Config(vault_root=tmp_path, data_dir=tmp_path, api_usd_cap_per_run=20.0)
    args = argparse.Namespace(usd_cap=30.0, usd_total=None)
    assert (run_cap(cfg, args), run_cap_name(cfg, args)) == (30.0, "--usd-cap")
    args = argparse.Namespace(usd_cap=30.0, usd_total=10.0)
    assert (run_cap(cfg, args), run_cap_name(cfg, args)) == (10.0, "--usd-total")
    args = argparse.Namespace(usd_cap=None, usd_total=None)
    assert run_cap_name(cfg, args) == "api_usd_cap_per_run"


def test_a_backlog_run_names_its_usd_cap(tmp_path, monkeypatch):
    from zotwise.discovery.backlog import command as backlog_command
    cfg = Config(vault_root=tmp_path, data_dir=tmp_path / "data", api_usd_cap_per_run=20.0)
    seen = []
    monkeypatch.setattr(backlog_command, "_triage_window", lambda cfg_, conn, items, args, opts, *a, **k:
                        seen.append(opts) or 0)
    for given in (None, 7.0):
        args = argparse.Namespace(route="batch_api", batch=None, limit=None, usd_cap=given, fallback=None,
                                  date_from=None, date_to=None, run_id="r1")
        assert backlog_command.triage_source(cfg, [], args, io.StringIO(), None, backlog_command.ALERTS) == 0
    assert [(o.usd_cap, o.cap_name) for o in seen] == [(20.0, "api_usd_cap_per_run"), (7.0, "--usd-cap")]
    assert Spend(seen[1].usd_cap, name=seen[1].cap_name).name == "--usd-cap"


def test_a_trial_takes_a_dollar_total_and_spends_under_the_lower_cap(monkeypatch) -> None:
    from types import SimpleNamespace
    from zotwise.discovery import args as discovery_args
    from zotwise.discovery.triage import trial
    assert "usd_total" in discovery_args.ACTIONS["triage-trial"][2]
    seen = []
    real = trial.spend_for
    monkeypatch.setattr(trial, "spend_for", lambda cfg, usd: seen.append(usd) or real(cfg, usd))
    ctx = SimpleNamespace(cfg=SimpleNamespace(api_usd_cap_per_run=20.0))
    t = trial.run_trial(ctx, "s", [], [], "subscription", None, "R", None, 1, lambda: None, None,  # type: ignore[arg-type]
                        usd_total=3.0)
    assert seen == [3.0] and t.code == 0
