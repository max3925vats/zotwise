"""Summaries on the Batch API route with a fake client: one request per concept, ok, refused, a
malformed reply, the cap, an open batch resumed, and the fallback after a usage limit. No network, no Keychain."""

import io
import itertools
import json
import sqlite3

import pytest

from zotwise.batch_api import ApiRun
from zotwise.ingest import extract as extract_mod
from zotwise.summaries.run import EXIT_LIMIT, EXIT_OK, SummaryOptions, run_summaries
from zotwise.summaries.store import read_current, read_refused

from skill_api_fakes import FakeSkillClient
from summaries_fakes import FakeSummarize, default_make, dump, library, packet_keys, rows


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path):
    return library(tmp_path)


def make(folder):
    return dump([default_make(r, packet_keys((folder / "packets" / r["packet"]).read_text())) for r in rows(folder)])


def _api(client, cap=50.0):
    tick = itertools.count(step=3600)
    return ApiRun(cap=cap, max_wait_hours=6, client=client, sleep=lambda s: None, clock=lambda: float(next(tick)))


def _run(cfg, skill, api, fake=None, **opts):
    out = io.StringIO()
    code = run_summaries(cfg, SummaryOptions(**opts), extractor=fake or FakeSummarize(data_dir=cfg.data_dir), out=out,
                         skill_dir=skill, verbose=True, api=api)
    return code, out.getvalue()


def _line(cfg):
    return [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()
            if json.loads(x)["type"] == "summaries"][-1]


def _routes(cfg):
    conn = sqlite3.connect(cfg.summaries_path)
    try:
        return {r[0] for r in conn.execute("SELECT route FROM texts WHERE superseded_at IS NULL")}
    finally:
        conn.close()


def test_one_request_per_concept_stored_as_a_session_would_with_the_route(env):
    cfg, z, skill = env
    client = FakeSkillClient(make, cfg.summary_model)
    code, text = _run(cfg, skill, _api(client), route="batch_api")
    assert code == EXIT_OK, text
    sent = client.sent()
    stored = read_current(cfg.summaries_path).keys()
    assert len(sent) == len(stored) > 1                              # one request per concept
    first = sent[0]["params"]
    assert "tools" not in first and first["system"][0]["cache_control"]["ttl"] == "1h"
    assert first["messages"][0]["content"][-1]["text"] == '/summarize-concepts "inputs" out="summaries.yaml"'
    assert "You have no tools in this request" in first["system"][0]["text"]
    assert _routes(cfg) == {"batch_api"}
    line = _line(cfg)
    assert line["route"] == "batch_api" and line["usd_spent"] > 0 and line["batches_open"] == []
    assert (cfg.data_dir / "summaries_batches.jsonl").exists() and not (cfg.data_dir / "library.lock").exists()


def test_the_subscription_route_writes_no_route(env):
    cfg, z, skill = env
    code, text = _run(cfg, skill, None)
    conn = sqlite3.connect(cfg.summaries_path)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(texts)")}
    conn.close()
    assert code == EXIT_OK and "route" not in columns and "route" not in _line(cfg)   # the store as before


def test_a_refusal_marks_only_its_own_concept_and_a_malformed_reply_fails(env):
    cfg, z, skill = env
    names = []

    def behaviour(folder):
        # In request order: the first concept refused, the second a reply without a fenced block, the rest ok.
        names.append(rows(folder)[0]["canonical"])
        return {1: "refusal", 2: "malformed"}.get(len(names), "ok")

    client = FakeSkillClient(make, cfg.summary_model, behaviour)
    code, text = _run(cfg, skill, _api(client), route="batch_api")
    assert code == EXIT_OK, text
    marked = [m.canonical for m in read_refused(cfg.summaries_path)]
    assert marked == [names[0]]                                     # only the refused concept
    assert len(read_current(cfg.summaries_path).keys()) == len(names) - 2
    line = _line(cfg)
    assert len(line["refused"]) == 1 and any("no fenced block" in f for f in line["failed"])


def test_concepts_over_the_cap_wait_and_nothing_is_sent(env):
    cfg, z, skill = env
    client = FakeSkillClient(make, cfg.summary_model)
    code, text = _run(cfg, skill, _api(client), route="batch_api", usd_total=0.0001)
    assert code == EXIT_OK and client.sent() == [] and "0 fit" in text and _line(cfg)["over_cap"]


def test_an_open_batch_is_skipped_meanwhile_and_collected_by_the_next_run(env):
    cfg, z, skill = env
    client = FakeSkillClient(make, cfg.summary_model, status=["in_progress"])
    code, text = _run(cfg, skill, _api(client), route="batch_api")
    assert code == EXIT_OK and _line(cfg)["batches_open"] == ["msgbatch_1"]
    assert not cfg.summaries_path.exists() or read_current(cfg.summaries_path).keys() == []
    fake = FakeSummarize(data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, _api(client), fake)             # a subscription run meanwhile: nothing due
    assert code == EXIT_OK, text
    assert fake.calls == [] and "In an open Batch API batch" in text
    assert "0 concepts brought in" in text and len(client.messages.batches.created) == 1
    client.messages.batches.status = ["ended"]
    code, text = _run(cfg, skill, _api(client), route="batch_api")
    assert code == EXIT_OK and len(client.messages.batches.created) == 1
    assert len(read_current(cfg.summaries_path).keys()) == len(client.sent())


def test_a_subscription_run_collects_an_ended_fallback_batch_at_start_without_a_new_request(env):
    cfg, z, skill = env
    cfg = cfg.__class__(**{**cfg.__dict__, "summary_fallback": "batch_api"})
    # A usage limit sent the run to the Batch API, and the batch outlived the run's wait.
    client = FakeSkillClient(make, cfg.summary_model, status=["in_progress"])
    code, text = _run(cfg, skill, _api(client), FakeSummarize(mode="limit", data_dir=cfg.data_dir))
    assert code == EXIT_OK, text
    sent = len(client.sent())
    assert sent > 0 and _line(cfg)["batches_open"] == ["msgbatch_1"]
    assert not cfg.summaries_path.exists() or read_current(cfg.summaries_path).keys() == []
    client.messages.batches.status = ["ended"]
    fake = FakeSummarize(data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, _api(client), fake)             # the plain subscription run, no --route
    assert code == EXIT_OK, text
    # Collected and stored at the start: no new submit, and nothing left due for a session.
    assert len(client.messages.batches.created) == 1 and fake.calls == []
    assert len(read_current(cfg.summaries_path).keys()) == sent
    assert f"{sent} concepts brought in" in text
    assert "In an open Batch API batch" not in text
    line = _line(cfg)
    assert line["collected"] == sent and line["summaries"] > 0 and line["batches_open"] == []
    assert "Render:" in text                                        # what was brought in reaches the hubs
    from zotwise.summaries.api_route import open_keys
    assert open_keys(cfg.data_dir) == set()


def test_a_subscription_run_with_no_open_batch_never_reaches_the_api(env, monkeypatch):
    cfg, z, skill = env
    from zotwise.discovery.triage import batch as triage_batch

    def no_key(*args, **kwargs):
        raise AssertionError("a run with no open batch read the Keychain key")

    monkeypatch.setattr(triage_batch, "default_client", no_key)
    fake = FakeSummarize(data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, None, fake)                       # the real Batch API handle, no client given
    assert code == EXIT_OK, text
    assert fake.calls and "brought in" not in text


def test_a_subscription_run_whose_key_fails_leaves_the_batch_open_and_runs_its_sessions(env):
    from datetime import date
    cfg, z, skill = env
    client = FakeSkillClient(make, cfg.summary_model, status=["in_progress"])
    code, text = _run(cfg, skill, _api(client), route="batch_api")
    assert code == EXIT_OK and _line(cfg)["batches_open"] == ["msgbatch_1"]
    client.messages.batches.status = ["ended"]
    expired = ApiRun(cap=50.0, max_wait_hours=6, client=client, sleep=lambda s: None, clock=lambda: 0.0,
                     today=date(2026, 12, 2), expires=date(2026, 12, 1))
    fake = FakeSummarize(data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, expired, fake)
    # The key is a Batch API matter: the subscription run goes on, and the batch waits for a run that can reach it.
    assert code == EXIT_OK, text
    assert "not collected" in text and "Stopped" not in text
    from zotwise.summaries.api_route import open_keys
    assert open_keys(cfg.data_dir)
    assert not cfg.summaries_path.exists() or read_current(cfg.summaries_path).keys() == []


def test_the_fallback_sends_what_a_usage_limit_left(env):
    cfg, z, skill = env
    cfg = cfg.__class__(**{**cfg.__dict__, "summary_fallback": "batch_api"})
    client = FakeSkillClient(make, cfg.summary_model)
    code, text = _run(cfg, skill, _api(client), FakeSummarize(mode="limit", data_dir=cfg.data_dir))
    assert code == EXIT_OK, text
    assert "go to the Batch API (summary_fallback)" in text and _line(cfg)["fell_back"] == len(client.sent()) > 0
    assert len(read_current(cfg.summaries_path).keys()) == len(client.sent())


def test_a_usage_fallback_adds_its_requests_to_the_batches_counts(env, monkeypatch):
    from zotwise.summaries import inputs as inputs_mod
    monkeypatch.setattr(inputs_mod, "BATCH_MAX", 1)
    monkeypatch.setattr(inputs_mod, "BATCH_MAX_LONG", 1)
    cfg, z, skill = env
    cfg = cfg.__class__(**{**cfg.__dict__, "summary_fallback": "batch_api"})
    client = FakeSkillClient(make, cfg.summary_model)
    code, text = _run(cfg, skill, _api(client), FakeSummarize(modes=["ok", "limit"], data_dir=cfg.data_dir))
    assert code == EXIT_OK, text
    line = _line(cfg)
    # The batch stored before the limit and every request after it count; the ones planned but never started
    # before the limit do not, so every one that ran came back ok.
    # The fallback sent something: with nothing sent the equality would hold as 1 == 1.
    assert client.sent() and line["batches_ok"] == 1 + len(client.sent()) == line["batches"]


def test_without_the_fallback_a_usage_limit_stops_with_exit_3(env):
    cfg, z, skill = env
    client = FakeSkillClient(make, cfg.summary_model)
    code, text = _run(cfg, skill, _api(client), FakeSummarize(mode="limit", data_dir=cfg.data_dir))
    assert code == EXIT_LIMIT and client.sent() == []


def test_dry_run_prices_one_request_per_concept(env):
    cfg, z, skill = env
    code, text = _run(cfg, skill, None, dry_run=True, route="batch_api")
    assert code == EXIT_OK and "Route: batch_api;" in text and "(one per concept)" in text


def test_the_dry_run_prices_with_the_given_skill(env, monkeypatch):
    from zotwise.summaries import api_route
    cfg, z, skill = env
    seen = []
    real = api_route.requests_for

    def spy(items, tmp_root, model, effort, skill_dir, *rest, **kw):
        seen.append(skill_dir)
        return real(items, tmp_root, model, effort, skill_dir, *rest, **kw)

    monkeypatch.setattr(api_route, "requests_for", spy)
    code, text = _run(cfg, skill, None, dry_run=True, route="batch_api")
    assert code == EXIT_OK, text
    assert seen == [skill]


def test_the_fallback_collects_an_open_batch_instead_of_dropping_it(env):
    # Review of h59: a batch left open by an earlier Batch API run is stored by a later run's fallback.
    cfg, z, skill = env
    client = FakeSkillClient(make, cfg.summary_model, status=["in_progress"])
    _run(cfg, skill, _api(client), route="batch_api", limit=2)          # two concepts in a batch left open
    assert len(client.sent()) == 2
    client.messages.batches.status = ["ended"]
    cfg = cfg.__class__(**{**cfg.__dict__, "summary_fallback": "batch_api"})
    code, text = _run(cfg, skill, _api(client), FakeSummarize(mode="limit", data_dir=cfg.data_dir))
    assert code == EXIT_OK, text
    stored = read_current(cfg.summaries_path).keys()
    assert len(stored) == len(client.sent()) > 2 and "no longer due" not in text      # the open batch's two too


def test_a_usage_cap_never_falls_back_to_the_batch_api(env):
    from test_usage_caps_runs import usage_log
    cfg, z, skill = env
    cfg = cfg.__class__(**{**cfg.__dict__, "summary_fallback": "batch_api"})
    usage_log(cfg.data_dir, 0.95, 0.1)
    client = FakeSkillClient(make, cfg.summary_model)
    code, text = _run(cfg, skill, _api(client), FakeSummarize(data_dir=cfg.data_dir))
    assert code == EXIT_LIMIT, text
    assert client.sent() == [] and "summary_fallback" not in text


def _open_batch(cfg, skill):
    client = FakeSkillClient(make, cfg.summary_model, status=["in_progress"])
    code, text = _run(cfg, skill, _api(client), route="batch_api")
    assert code == EXIT_OK and _line(cfg)["batches_open"] == ["msgbatch_1"], text
    return len(client.sent())


def test_status_due_leaves_out_concepts_in_an_open_batch(env):
    from zotwise.summaries.command import run_status
    cfg, z, skill = env
    sent = _open_batch(cfg, skill)
    out = io.StringIO()
    assert run_status(cfg, out) == 0
    text = out.getvalue()
    assert "Due: 0 concepts" in text and f"In an open Batch API batch: {sent}" in text


def test_the_dry_run_leaves_out_concepts_in_an_open_batch(env):
    cfg, z, skill = env
    sent = _open_batch(cfg, skill)
    fake = FakeSummarize(data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, None, fake, dry_run=True)
    assert code == EXIT_OK and fake.calls == []
    assert "; due: 0 (" in text and "--limit" not in text and "Batches:" not in text
    assert f"In an open Batch API batch, collected when it ends: {sent} concepts" in text


def test_a_batch_dry_run_with_no_skill_says_what_the_run_would(env, tmp_path):
    """The run refuses a skill folder without SKILL.md: its dry run gives the same line and exit 1, no traceback."""
    cfg, z, skill = env
    empty = tmp_path / "no-skill"
    empty.mkdir()
    code, text = _run(cfg, empty, None, dry_run=True, route="batch_api")
    real, said = _run(cfg, empty, None, route="batch_api")
    assert code == real == 1 and "no SKILL.md" in text and "Traceback" not in text
    assert said.strip().splitlines()[0] in text
