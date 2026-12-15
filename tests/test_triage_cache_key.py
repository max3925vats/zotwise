"""Cache accounting, prefix stability and the Anthropic API key's failures and expiry,
with fake clients only: no test calls the API or runs claude."""

import argparse
import io
import json
import sqlite3
from dataclasses import replace
from datetime import date
from types import SimpleNamespace

import pytest

from zotwise.config import ConfigError, load_config
from zotwise.discovery.store import open_store, store_path
from zotwise.discovery.triage import run as run_mod
from zotwise.discovery.triage.apikey import MISSING, REJECTED, KeyFailure, expiry_warning, keychain_key
from zotwise.discovery.triage.apirun import short_prefix_line
from zotwise.discovery.triage.batch import BatchRoute
from zotwise.discovery.triage.cachereport import cache_lines
from zotwise.discovery.triage.command import triage_command, trial_command
from zotwise.discovery.triage.context import load_context
from zotwise.discovery.triage.inputs import api_message
from zotwise.discovery.triage.prices import CACHE_WRITE_MULTIPLIER_1H, cost, cost_split
from zotwise.discovery.triage.store import CacheStats, Usage, ensure_tables

from triage_fakes import API_KEY, MODEL, OA_KEY, FakeClient, FakeTriage, add_candidates, give_options, make_config, \
    skill, write_hubs

STORE_LINE = "`security add-generic-password -U -s zotwise-anthropic-api -a zotwise -w`"
TODAY = date(2026, 11, 22)


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    write_hubs(cfg)
    give_options(monkeypatch)
    monkeypatch.setattr(run_mod, "_today", lambda: TODAY)
    return cfg, skill(tmp_path)


def _triage(cfg, skill_dir, extractor=None, client=None, factory=None, route="batch_api"):
    out = io.StringIO()
    args = argparse.Namespace(run_id="run1", route=route, batch=25, limit=None)
    code = triage_command(cfg, [], args, out, extractor or FakeTriage(), factory or (lambda: client), skill_dir)
    return code, out.getvalue()


def _rows(cfg, table="triage"):
    conn = sqlite3.connect(store_path(cfg.data_dir))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY cand_id")]
    finally:
        conn.close()


# 1. Cache accounting

def test_usage_fields_are_stored_per_row_and_priced_per_kind(env):
    cfg, skill_dir = env
    add_candidates(cfg, 3)
    # Writes large enough that the 1-hour cache's 2.0x and the 5-minute 1.25x differ in the printed cents.
    code, text = _triage(cfg, skill_dir, client=FakeClient(polls_before_end=0, cache="first_writes",
                                                           write_tokens=40000))
    assert code == 0, text
    rows = _rows(cfg)
    assert len(rows) == 3
    for r in rows:
        assert r["input_tokens"] == 200 and r["output_tokens"] == 150
    assert sorted(r["cache_creation_input_tokens"] for r in rows) == [0, 0, 40000]
    assert sorted(r["cache_read_input_tokens"] for r in rows) == [0, 4000, 4000]
    # Each kind at its own rate, at the batch half price (Sonnet 5.5: $2 in, $10 out, $0.10 cache read); the
    # requests ask for the 1-hour cache, so its writes cost 2.0x the input price.
    usage = {"input_tokens": 600, "cache_creation_input_tokens": 40000, "cache_creation_1h_input_tokens": 40000,
             "cache_read_input_tokens": 8000, "output_tokens": 450}
    split = cost_split(MODEL, usage)
    assert split == pytest.approx({"uncached input": 600 * 2 / 2e6, "cache writes": 40000 * 2 * 2.0 / 2e6,
                                   "cache reads": 8000 * 0.10 / 2e6, "output": 450 * 10 / 2e6})
    five_minute = cost_split(MODEL, {**usage, "cache_creation_1h_input_tokens": 0}, write_multiplier=1.25)
    assert f"{sum(split.values()):.2f}" != f"{sum(five_minute.values()):.2f}"
    line = next(x for x in text.splitlines() if "Batch API claude-sonnet-5-5:medium:" in x)
    assert "3 requests, cache hits 2 of 3 requests (67%)" in line
    assert f"cost at Batch API prices ${sum(split.values()):.2f}" in line
    for kind in ("uncached input $", "cache writes $", "cache reads $", "output $"):
        assert kind in line


def test_unsplit_batch_writes_are_priced_at_the_1_hour_rate(env):
    # An answer whose usage does not split its cache writes still asked for the 1-hour cache: the report prices
    # those writes at 2.0x the input price, never the 5-minute 1.25x.
    cfg, skill_dir = env
    add_candidates(cfg, 3)
    code, text = _triage(cfg, skill_dir, client=FakeClient(polls_before_end=0, cache="first_writes",
                                                           write_tokens=40000, split=False))
    assert code == 0, text
    usage = {"input_tokens": 600, "cache_creation_input_tokens": 40000, "cache_read_input_tokens": 8000,
             "output_tokens": 450}
    writes = 40000 * 2 * 2.0 / 2e6
    assert cost_split(MODEL, usage, write_multiplier=CACHE_WRITE_MULTIPLIER_1H)["cache writes"] == \
        pytest.approx(writes)
    line = next(x for x in text.splitlines() if "Batch API claude-sonnet-5-5:medium:" in x)
    assert f"cache writes ${writes:.2f}" in line
    assert f"cache writes ${40000 * 2 * 1.25 / 2e6:.2f}" not in line


def test_subscription_sessions_report_their_own_hit_rate_and_split_tokens_per_verdict(env):
    cfg, skill_dir = env
    add_candidates(cfg, 5)
    code, text = _triage(cfg, skill_dir, route="subscription")
    assert code == 0, text
    assert "Subscription claude-sonnet-5-5:medium: 1 requests, cache hits 1 of 1 requests (100%)" in text
    r = _rows(cfg)[0]
    # The session's 100 / 50 / 850 / 300 shared over its 5 verdicts.
    assert (r["input_tokens"], r["cache_creation_input_tokens"], r["cache_read_input_tokens"],
            r["output_tokens"]) == (20, 10, 170, 60)


def test_zero_hit_rate_over_20_requests_gets_its_line(env):
    cfg, skill_dir = env
    add_candidates(cfg, 20)
    code, text = _triage(cfg, skill_dir, client=FakeClient(polls_before_end=0, cache="none"))
    assert code == 0, text
    assert ("Batch API claude-sonnet-5-5:medium: no cache hits over 20 requests (the cached prefix may be too short "
            "or changing)") in text


def test_no_zero_hit_line_below_20_requests_or_with_hits():
    few = CacheStats()
    for _ in range(19):
        few.add(Usage(200, 4000, 0, 150))
    assert len(cache_lines("x", MODEL, few)) == 1
    hits = CacheStats()
    for i in range(25):
        hits.add(Usage(200, 0, 4000 if i else 0, 150))
    assert len(cache_lines("x", MODEL, hits)) == 1
    few.add(Usage(200, 4000, 0, 150))
    assert "no cache hits over 20 requests" in cache_lines("x", MODEL, few)[1]


def test_the_estimate_is_the_worst_case_and_says_so():
    route = BatchRoute(FakeClient(system_tokens=3000), sleep=lambda s: None, clock=lambda: 0.0)
    msgs = [(i, "x" * 400) for i in range(1, 6)]
    est = route.estimate(MODEL, BatchRoute.system("skill"), msgs)
    # Every request writing the system prompt to the 1-hour cache, at 2 times input.
    no_hits = cost(MODEL, {"input_tokens": est.user_tokens, "cache_creation_input_tokens": 5 * 3000,
                           "output_tokens": 5 * 800}, write_multiplier=CACHE_WRITE_MULTIPLIER_1H)
    assert est.expected_usd == pytest.approx(no_hits)
    assert est.expected_usd > cost(MODEL, {"input_tokens": est.user_tokens, "cache_read_input_tokens": 5 * 3000,
                                           "output_tokens": 5 * 800})
    assert "assumes no cache hits (worst case" in est.line(MODEL)


def test_trial_note_shows_hit_rate_and_split(env):
    cfg, skill_dir = env
    add_candidates(cfg, 30)
    p = argparse.Namespace(configs="claude-sonnet-5-5:medium", route="batch_api", limit=4, sample="main",
                           score=False, batch=25, run_id="trial1")
    out = io.StringIO()
    code = trial_command(cfg, [], p, out, FakeTriage(), lambda: FakeClient(polls_before_end=0), skill_dir, today=TODAY)
    assert code == 0, out.getvalue()
    body = (cfg.vault_root / cfg.discovery_dir / "Triage trial 2026-11-22.md").read_text()
    assert "| Requests | Cache hits | Input from cache |" in body
    assert "| Uncached input | Cache writes | Cache reads | Output |" in body
    assert "| claude-sonnet-5-5:medium (batch_api, skill 0.3.0) | 4 | 1 | 4 | 4 (100%) | 95% |" in body
    rows = _rows(cfg, "trial_verdicts")
    assert {r["cache_read_input_tokens"] for r in rows} == {4000} and {r["input_tokens"] for r in rows} == {200}


# 2. Prefix stability

def test_system_blocks_are_identical_across_candidates(env):
    cfg, skill_dir = env
    add_candidates(cfg, 2)
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)
    ctx = load_context(cfg, conn, [], skill_dir)
    rows = conn.execute("SELECT * FROM candidates ORDER BY cand_id").fetchall()
    a, b = ctx.records(rows)
    conn.close()
    pa = BatchRoute.params(MODEL, "medium", BatchRoute.system(ctx.skill_text), api_message(a, ctx.hubs))
    pb = BatchRoute.params(MODEL, "medium", BatchRoute.system(ctx.skill_text), api_message(b, ctx.hubs))
    assert pa["messages"] != pb["messages"]
    assert json.dumps(pa["system"], sort_keys=True) == json.dumps(pb["system"], sort_keys=True)
    assert pa["system"][0]["text"] == ctx.skill_text.strip() + "\n"


def test_every_request_of_a_run_carries_the_same_system_bytes(env):
    cfg, skill_dir = env
    add_candidates(cfg, 4)
    client = FakeClient(polls_before_end=0)
    _triage(cfg, skill_dir, client=client)
    (_, requests), = client.created
    assert len({json.dumps(r["params"]["system"], sort_keys=True) for r in requests}) == 1


def test_a_short_skill_text_is_reported_and_not_padded(env):
    cfg, skill_dir = env
    add_candidates(cfg, 2)
    client = FakeClient(polls_before_end=0, system_tokens=300)
    code, text = _triage(cfg, skill_dir, client=client)
    line = "the system prompt (the skill text) is 300 tokens, below the 512 that claude-sonnet-5-5 caches at least"
    assert line in text and text.count(line) == 2        # once as it happens, once in the report
    (_, requests), = client.created
    assert requests[0]["params"]["system"][0]["text"] == (skill_dir / "SKILL.md").read_text().strip() + "\n"
    assert short_prefix_line(MODEL, 512) == "" and short_prefix_line("unknown-model", 10) == ""


# 3. Key failure

@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("call", ["count_tokens", "create"])
def test_401_and_403_stop_the_route_with_the_line_and_no_retry(env, status, call):
    cfg, skill_dir = env
    add_candidates(cfg, 3)
    client = FakeClient(polls_before_end=0, fail=(call, status))
    code, text = _triage(cfg, skill_dir, client=client)
    assert code == 2 and client.failures == 1
    assert REJECTED in text and STORE_LINE in REJECTED
    assert "Not triaged (3, the Batch API route stopped; still due):" in text
    assert _rows(cfg) == [] and API_KEY not in text


def test_other_api_errors_are_not_turned_into_the_key_line(env):
    cfg, skill_dir = env
    add_candidates(cfg, 1)
    with pytest.raises(Exception) as exc:
        _triage(cfg, skill_dir, client=FakeClient(fail=("count_tokens", 500)))
    assert getattr(exc.value, "status_code", None) == 500


def test_missing_keychain_entry_gives_one_line_with_the_add_command(env):
    cfg, skill_dir = env
    add_candidates(cfg, 2)

    def factory():
        return keychain_key(lambda argv, **kw: SimpleNamespace(returncode=44, stdout=""))
    code, text = _triage(cfg, skill_dir, factory=factory)
    assert code == 2 and MISSING in text and STORE_LINE in MISSING
    with pytest.raises(KeyFailure, match="No Anthropic API key in the Keychain"):
        keychain_key(lambda argv, **kw: (_ for _ in ()).throw(OSError("no security")))


def test_a_fallback_keeps_the_subscription_results_and_lists_what_was_not_triaged(env):
    cfg, skill_dir = env
    cfg = replace(cfg, triage_fallback="batch_api")
    ids = add_candidates(cfg, 30)
    client = FakeClient(polls_before_end=0, fail=("count_tokens", 401))
    code, text = _triage(cfg, skill_dir, FakeTriage(modes=["ok", "limit"]), client=client, route=None)
    assert code == 2 and REJECTED in text and client.failures == 1
    stored = {r["cand_id"] for r in _rows(cfg)}
    assert stored == set(ids[:25])
    assert "Not triaged (5, the Batch API route stopped; still due):" in text
    for i in range(25, 30):
        assert f"Paper {i} on chromatography (https://doi.org/10.9/p{i})" in text


# 4. Expiry

def test_expiry_warning_from_7_days_and_the_line_after_the_date():
    d = date(2026, 12, 22)
    assert expiry_warning(None, TODAY) is None
    assert expiry_warning(d, date(2026, 12, 14)) is None                  # 8 days away
    warn = expiry_warning(d, date(2026, 12, 15))                          # 7 days away
    assert warn == ("Anthropic API key expires on 2026-12-22: make a new one and update Keychain and this date "
                    "(anthropic_key_expires)")
    assert expiry_warning(d, d) == warn
    assert expiry_warning(d, date(2026, 12, 23)) == REJECTED


def test_triage_and_its_report_warn_within_7_days(env, monkeypatch):
    cfg, skill_dir = env
    add_candidates(cfg, 2)
    monkeypatch.setattr(run_mod, "_today", lambda: date(2026, 12, 18))
    code, text = _triage(replace(cfg, anthropic_key_expires=date(2026, 12, 22)), skill_dir,
                         client=FakeClient(polls_before_end=0))
    assert code == 0 and text.count("Anthropic API key expires on 2026-12-22") == 2


def test_the_batch_api_route_refuses_after_the_date(env, monkeypatch):
    cfg, skill_dir = env
    add_candidates(cfg, 2)
    monkeypatch.setattr(run_mod, "_today", lambda: date(2026, 12, 23))
    client = FakeClient(polls_before_end=0)
    made = []
    code, text = _triage(replace(cfg, anthropic_key_expires=date(2026, 12, 22)), skill_dir,
                         factory=lambda: made.append(1) or client)
    assert code == 2 and REJECTED in text and made == [] and client.counted == []
    # The subscription route still runs after the date: only the Batch API is refused.
    code, text = _triage(replace(cfg, anthropic_key_expires=date(2026, 12, 22)), skill_dir, route="subscription")
    assert code == 0 and len(_rows(cfg)) == 2


def test_trial_on_the_batch_api_refuses_after_the_date(env):
    cfg, skill_dir = env
    add_candidates(cfg, 30)
    p = argparse.Namespace(configs="claude-sonnet-5-5:medium", route="batch_api", limit=4, sample="main",
                           score=False, batch=25, run_id="trial1")
    out = io.StringIO()
    client = FakeClient(polls_before_end=0)
    code = trial_command(replace(cfg, anthropic_key_expires=date(2026, 11, 21)), [], p, out, FakeTriage(),
                         lambda: client, skill_dir, today=TODAY)
    assert code == 2 and REJECTED in out.getvalue() and client.created == []


def test_status_warns_within_7_days(env):
    from zotwise.discovery.command import status_lines
    cfg, _ = env
    lines = status_lines(replace(cfg, anthropic_key_expires=date(2026, 11, 29)), [], today=TODAY)
    assert lines[-1].startswith("Anthropic API key expires on 2026-11-29")
    assert not any("Anthropic API key" in x for x in status_lines(cfg, [], today=TODAY))


def test_config_reads_the_date_as_string_or_toml_date(tmp_path):
    base = 'vault_root = "v"\ndata_dir = "d"\n'
    path = tmp_path / "config.toml"
    for line in ('anthropic_key_expires = "2026-12-22"\n', "anthropic_key_expires = 2026-12-22\n"):
        path.write_text(base + line)
        assert load_config(path).anthropic_key_expires == date(2026, 12, 22)
    path.write_text(base)
    assert load_config(path).anthropic_key_expires is None
    path.write_text(base + 'anthropic_key_expires = "next month"\n')
    with pytest.raises(ConfigError, match="anthropic_key_expires must be a date"):
        load_config(path)


# Secrets

def test_neither_key_appears_after_a_rejected_key(env):
    cfg, skill_dir = env
    add_candidates(cfg, 30)
    client = FakeClient(polls_before_end=0, fail=("count_tokens", 401))
    code, text = _triage(cfg, skill_dir, FakeTriage(modes=["ok", "limit"]), client=client, route=None)
    texts = [text]
    for p in cfg.data_dir.rglob("*"):
        if p.is_file() and p.suffix != ".sqlite":
            texts.append(p.read_text(errors="replace"))
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)
    for table in ("triage", "triage_batches", "triage_failures", "trial_verdicts", "trial_usage"):
        texts.append(json.dumps([list(r) for r in conn.execute(f"SELECT * FROM {table}")]))
    conn.close()
    blob = "\n".join(texts)
    assert API_KEY not in blob and OA_KEY not in blob


def test_a_submitted_triage_request_allows_only_the_skills_two_verdicts(env):
    cfg, skill_dir = env
    add_candidates(cfg, 2)
    client = FakeClient(polls_before_end=0)
    code, text = _triage(cfg, skill_dir, client=client)
    assert code == 0, text
    requests = [r for _, batch in client.created for r in batch]
    assert requests
    for r in requests:
        assert r["params"]["output_config"]["format"]["schema"]["properties"]["verdict"]["enum"] == ["read", "not"]
    assert {row["verdict"] for row in _rows(cfg)} == {"read"}
