"""Every subscription run checks its task's caps by default, one worker too, and never waits.

Fake usage logs (`rate_limit_event` lines) and fake sessions; no test starts `claude` or reaches the network.
"""

import io
import json
import time
from dataclasses import replace
from pathlib import Path

import pytest

from zotwise import sessions
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.extract import OK
from zotwise.ingest.protected import forget_writes
from zotwise.refs.run import Clients
from zotwise.usage import local
from zotwise.usage_caps import parse_usage

from ingest_fakes import FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex

RESETS = int(time.time()) + 3600


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)
    forget_writes()
    yield
    sessions.configure(sessions.Settings())


def usage_log(data_dir: Path, five: float, week: float) -> None:
    """One usage reading (utilization as a fraction) in a session log, as a real session writes it."""
    (data_dir / "logs").mkdir(parents=True, exist_ok=True)
    (data_dir / "logs" / "usage.log").write_text(json.dumps({"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "unifiedWindows": {"five_hour": {"utilization": five, "resetsAt": RESETS},
                                                "seven_day": {"utilization": week, "resetsAt": RESETS}}}}) + "\n")


# Ingest, one worker, typed by hand (no caps passed)

@pytest.fixture()
def env(tmp_path: Path):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    cfg = config(tmp_path)
    for i, key in enumerate(["K1", "K2"]):
        z.item(key, added=f"2024-01-{10 + i:02d}T00:00:00Z")
    return z, cfg


def _ingest(z, cfg, **opts):
    out, fake = io.StringIO(), FakeExtractor()
    code = run_ingest(cfg, Options(**opts), fetch=z, extractor=fake, out=out,
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    return code, out.getvalue(), fake


def test_a_hand_run_at_the_weekly_cap_starts_nothing_and_exits_3_with_the_line(env):
    z, cfg = env
    usage_log(cfg.data_dir, 0.2, 0.61)
    code, text, fake = _ingest(z, cfg)
    assert code == 3 and fake.calls == []
    # The reading, the cap, the task's cap and its source, when the window resets, and the flag that passes it.
    assert (f"weekly cap reached (weekly 61% >= 60%); the window resets {local(RESETS)} (ingest cap, built-in); "
            "to go past it for one run, add --weekly-max 100") in text


def test_a_hand_run_at_the_five_hour_cap_stops_without_waiting(env):
    z, cfg = env
    usage_log(cfg.data_dir, 0.93, 0.1)
    started = time.monotonic()
    code, text, fake = _ingest(z, cfg)
    assert code == 3 and fake.calls == [] and time.monotonic() - started < 30
    assert "5-hour 93% >= 90%; the window resets" in text and "add --five-hour-max 100" in text
    assert "sleeping" not in text


def test_the_task_table_sets_the_cap_and_is_named(env):
    z, cfg = env
    usage_log(cfg.data_dir, 0.2, 0.45)
    cfg = replace(cfg, usage=parse_usage({"usage": {"ingest": {"weekly_max": 40}}}, Path("c.toml")))
    code, text, _ = _ingest(z, cfg)
    assert code == 3 and "weekly 45% >= 40%" in text and "(ingest cap, [usage.ingest])" in text


def test_both_flags_at_100_run_past_the_caps(env):
    z, cfg = env
    usage_log(cfg.data_dir, 0.99, 0.99)
    code, text, fake = _ingest(z, cfg, five_hour_max=100, weekly_max=100)
    assert code == 0 and len(fake.calls) == 2 and "usage threshold" not in text


def test_a_flag_wins_over_the_config_cap(env):
    z, cfg = env
    usage_log(cfg.data_dir, 0.2, 0.65)
    code, _, fake = _ingest(z, cfg, weekly_max=70)
    assert code == 0 and len(fake.calls) == 2
    log = [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()]
    assert log[-1]["outcomes"] == {OK: 2}


def test_under_the_caps_a_hand_run_goes_on_as_before(env):
    z, cfg = env
    usage_log(cfg.data_dir, 0.5, 0.3)
    code, _, fake = _ingest(z, cfg)
    assert code == 0 and len(fake.calls) == 2


def test_the_batch_api_route_reads_no_usage(env, monkeypatch):
    # The Batch API spends money, not subscription usage: its branch never reaches the check.
    z, cfg = env
    usage_log(cfg.data_dir, 0.99, 0.99)
    seen = []
    monkeypatch.setattr(sessions, "usage_stop", lambda: seen.append(1))
    from zotwise.ingest import fallback as fb_mod
    monkeypatch.setattr(fb_mod, "extract_api", lambda *a, **k: None)
    code, text, fake = _ingest(z, cfg, route="batch_api", usd_total=1.0)
    assert fake.calls == [] and seen == [], text
    assert "usage threshold" not in text


# Summaries and equations, one worker

def test_summaries_by_hand_stop_at_the_weekly_cap_with_exit_3(tmp_path, monkeypatch):
    from summaries_fakes import FakeSummarize, library
    from zotwise.summaries.run import EXIT_LIMIT, SummaryOptions, run_summaries
    monkeypatch.setattr(extract_mod.subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
    cfg, _, skill = library(tmp_path)
    usage_log(cfg.data_dir, 0.2, 0.7)
    fake, out = FakeSummarize(data_dir=cfg.data_dir), io.StringIO()
    code = run_summaries(cfg, SummaryOptions(), extractor=fake, out=out, skill_dir=skill, verbose=True)
    assert code == EXIT_LIMIT and fake.calls == []
    assert "weekly 70% >= 60%" in out.getvalue() and "(summaries cap, built-in)" in out.getvalue()


def test_equations_by_hand_stop_at_the_weekly_cap_with_exit_3(tmp_path):
    from equations_fakes import FakeRenderer, FakeTranscribe, add_item, environment, equation, write_record
    from zotwise.equations.run import EXIT_LIMIT, FillOptions, run_fill
    cfg, skill = environment(tmp_path)
    write_record(cfg, "AAAA0001", [equation("(1)")])
    add_item(cfg, "AAAA0001")
    usage_log(cfg.data_dir, 0.2, 0.7)
    fake, out = FakeTranscribe(data_dir=cfg.data_dir), io.StringIO()
    code = run_fill(cfg, FillOptions(no_render=True), extractor=fake, out=out, skill_dir=skill, verbose=True,
                    renderer=FakeRenderer())
    assert code == EXIT_LIMIT and fake.calls == []
    assert "(equations cap, built-in)" in out.getvalue()


# Discovery triage by hand, one worker

def test_triage_by_hand_stops_at_its_cap_and_keeps_triage_fallback(tmp_path, monkeypatch):
    import argparse
    from zotwise.discovery.triage.command import triage_command
    from triage_fakes import FakeClient, FakeTriage, add_candidates, give_options, make_config, skill, write_hubs
    cfg = replace(make_config(tmp_path), triage_fallback="none")
    write_hubs(cfg)
    give_options(monkeypatch)
    add_candidates(cfg, 3)
    usage_log(cfg.data_dir, 0.2, 0.7)
    sessions.configure(sessions.settings_for(cfg, "triage"))
    fake, client, out = FakeTriage(), FakeClient(), io.StringIO()
    args = argparse.Namespace(run_id="r1", route=None, batch=25, limit=None)
    code = triage_command(cfg, [], args, out, fake, lambda: client, skill(tmp_path))
    assert code == 3 and fake.calls == [] and client.created == []
    assert "(triage cap, built-in)" in out.getvalue()


def test_the_dry_run_names_the_caps_and_their_sources(env, verbose):
    z, cfg = env
    cfg = replace(cfg, usage=parse_usage({"usage": {"weekly_max": 55}}, Path("c.toml")))
    code, text, fake = _ingest(z, cfg, dry_run=True)
    assert code == 0 and fake.calls == []
    assert ("usage caps (ingest): 5-hour max 90% (built-in), weekly max 55% ([usage]), max wait 6 h "
            "(built-in, scripts only); a run typed by hand stops at them") in text
    _, text, _ = _ingest(z, cfg, dry_run=True, weekly_max=100, five_hour_max=100)
    assert "usage caps (ingest): off for this run" in text
    _, text, _ = _ingest(z, cfg, dry_run=True, route="batch_api")
    assert "usage caps (ingest): none on the Batch API route" in text
