"""Triage routes: subscription sessions, the Batch API with a fake client, the fallback
after a usage limit, resume by batch id, and keys kept out of output, logs and stored rows."""

import argparse
import dataclasses
import io
import json
import sqlite3
from types import SimpleNamespace

import pytest

from zotwise.discovery.store import open_store, store_path
from zotwise.discovery.triage.batch import BatchRoute, KeyFailure, keychain_key
from zotwise.discovery.triage.command import triage_command
from zotwise.discovery.triage.inputs import output_schema
from zotwise.discovery.triage.prices import cost
from zotwise.discovery.triage.store import ensure_tables

from triage_fakes import API_KEY, HUBS, MODEL, OA_KEY, FakeClient, FakeTriage, Outcome, add_candidates, \
    give_options, make_config, skill, verdict_line, write_hubs


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    write_hubs(cfg)
    give_options(monkeypatch)
    return cfg, skill(tmp_path)


def _triage(cfg, skill_dir, extractor=None, client=None, run_id="run1", route=None, batch=25, limit=None,
            usd_total=None):
    out = io.StringIO()
    args = argparse.Namespace(run_id=run_id, route=route, batch=batch, limit=limit, usd_total=usd_total)
    code = triage_command(cfg, [], args, out, extractor or FakeTriage(), (lambda: client) if client else None,
                          skill_dir)
    return code, out.getvalue()


def _rows(cfg):
    conn = sqlite3.connect(store_path(cfg.data_dir))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM triage ORDER BY cand_id")]
    finally:
        conn.close()


# Subscription

def test_subscription_triages_in_batches_and_stores_every_field(env):
    cfg, skill_dir = env
    ids = add_candidates(cfg, 30)
    fake = FakeTriage()
    code, text = _triage(cfg, skill_dir, fake)
    assert code == 0, text
    assert [len(b) for b in fake.batches] == [25, 5]
    assert [r["cand_id"] for r in fake.batches[0]][:3] == ids[:3]            # best score first
    assert fake.hubs_seen[0].splitlines()[0].startswith("Ion exchange\t")
    assert fake.batches[0][0]["hub_options"] == [h[0] for h in HUBS]
    rows = _rows(cfg)
    assert len(rows) == 30
    r = rows[0]
    assert (r["verdict"], r["model"], r["effort"], r["mode"], r["skill_version"]) == ("read", MODEL, "medium",
                                                                                      "subscription", "0.3.0")
    assert json.loads(r["hubs"]) == [HUBS[0][0]] and r["batch_id"] == "run1-1" and r["run_id"] == "run1"
    assert r["tokens_in"] == 1000 // 25 and r["tokens_out"] == 300 // 25 and r["prompt_hash"] and r["time"]
    assert "subscription 30, Batch API 0" in text and "tokens in 2000, out 600" in text
    # Nothing is due afterwards.
    assert "Triage: 0 due" in _triage(cfg, skill_dir, FakeTriage(), run_id="run2")[1]


def test_a_missing_line_goes_to_a_later_batch_then_could_not_triage(env):
    cfg, skill_dir = env
    ids = add_candidates(cfg, 3)
    skip = ids[1]
    fake = FakeTriage(write=lambda recs: "".join(verdict_line(r) + "\n" for r in recs if r["cand_id"] != skip))
    code, text = _triage(cfg, skill_dir, fake, batch=2)
    assert code == 0
    assert [[r["cand_id"] for r in b] for b in fake.batches] == [[ids[0], ids[1]], [ids[2], ids[1]]]
    assert {r["cand_id"] for r in _rows(cfg)} == {ids[0], ids[2]}
    assert "Could not triage, under this prompt in all (1, failed twice or refused by every model)" in text and "Paper 1 on chromatography" in text
    assert "https://doi.org/10.9/p1" in text


def test_bad_hub_and_long_reason_are_logged(env):
    cfg, skill_dir = env
    add_candidates(cfg, 1)
    fake = FakeTriage(write=lambda recs: verdict_line(recs[0], hubs=("Ion exchange", "Nope"),
                                                      reason=" ".join(["w"] * 26)) + "\n")
    code, text = _triage(cfg, skill_dir, fake)
    assert code == 0 and "hub not in the candidate's options, dropped" in text and "over 25 words, kept" in text
    assert json.loads(_rows(cfg)[0]["hubs"]) == ["Ion exchange"]


@pytest.mark.parametrize("mode", ["failed", "mismatch"])
def test_a_failed_session_counts_a_failed_attempt_and_retries(env, mode):
    cfg, skill_dir = env
    add_candidates(cfg, 2)
    fake = FakeTriage(modes=[mode, "ok"])
    code, text = _triage(cfg, skill_dir, fake)
    assert code == 0 and len(_rows(cfg)) == 2 and "failed     batch 1" in text


def test_refused_session_never_goes_to_the_batch_api(env):
    cfg, skill_dir = env
    add_candidates(cfg, 2)
    client = FakeClient()
    code, text = _triage(cfg, skill_dir, FakeTriage(mode="refused"), client=client)
    assert client.created == [] and _rows(cfg) == []
    assert "refused" in text and "Could not triage, under this prompt in all (2, failed twice or refused by every model)" in text


def test_login_stops_with_exit_2_and_does_not_fall_back(env):
    cfg, skill_dir = env
    add_candidates(cfg, 30)
    client = FakeClient()
    code, text = _triage(cfg, skill_dir, FakeTriage(mode="auth"), client=client)
    assert code == 2 and client.created == [] and "not logged in" in text


def test_usage_limit_falls_back_to_the_batch_api(env):
    from dataclasses import replace
    cfg, skill_dir = env
    cfg = replace(cfg, triage_fallback="batch_api")
    ids = add_candidates(cfg, 30)
    client = FakeClient(polls_before_end=0)
    code, text = _triage(cfg, skill_dir, FakeTriage(modes=["ok", "limit"]), client=client)
    assert code == 0, text
    (bid, requests), = client.created
    assert [int(r["custom_id"][1:]) for r in requests] == ids[25:]
    rows = _rows(cfg)
    assert sum(r["mode"] == "subscription" for r in rows) == 25 and sum(r["mode"] == "batch_api" for r in rows) == 5
    api = [r for r in rows if r["mode"] == "batch_api"][0]
    assert api["batch_id"] == bid and api["verdict"] == "read" and api["tokens_in"] == 4200
    assert "5 sent to the Batch API after a usage limit" in text and "subscription 25, Batch API 5" in text


def test_usage_limit_without_fallback_stops_with_exit_3(env):
    from dataclasses import replace
    cfg, skill_dir = env
    add_candidates(cfg, 3)
    client = FakeClient()
    code, text = _triage(replace(cfg, triage_fallback="none"), skill_dir, FakeTriage(mode="limit"), client=client)
    assert code == 3 and client.created == [] and "triage_fallback is none" in text


# Batch API route

def _route(client, sleeps=None):
    clock = [0.0]

    def sleep(s):
        clock[0] += s
        if sleeps is not None:
            sleeps.append(s)
    return BatchRoute(client, sleep=sleep, clock=lambda: clock[0])


RECS = [{"cand_id": i, "title": f"t{i}" * 10} for i in range(1, 5)]
MSGS = [(r["cand_id"], json.dumps(r)) for r in RECS]
SYSTEM = BatchRoute.system("skill text")
OPTIONS = {i: frozenset(h[0] for h in HUBS) for i in range(1, 5)}


def test_request_shape_skill_alone_in_the_cached_system_and_options_in_the_message():
    from zotwise.discovery.triage.inputs import API_PREAMBLE, Hub, api_message
    hubs = sorted((Hub(name, "line " + name, tuple(papers)) for name, _, papers in HUBS), key=lambda h: -len(h.papers))
    rec = {"cand_id": 7, "title": "t", "hub_options": ["Protein adsorption", "Ion exchange"]}
    p = BatchRoute.params(MODEL, "medium", SYSTEM, api_message(rec, hubs))
    assert p["max_tokens"] == 2000 and "thinking" not in p
    assert p["output_config"]["effort"] == "medium"
    assert p["output_config"]["format"]["type"] == "json_schema"
    assert p["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}      # the 1-hour cache
    # The cached system prompt is the skill text alone; the preamble opens the user message.
    assert p["system"][0]["text"] == "skill text\n"
    content = p["messages"][0]["content"]
    assert content.startswith(API_PREAMBLE)
    assert json.loads(content.split("candidates.jsonl line:\n")[1].splitlines()[0]) == rec
    # Its own options only, in the library's order (most papers first).
    assert content.split("hub_options:\n")[1] == "Ion exchange\tline Ion exchange\nProtein adsorption\tline Protein adsorption\n"


def test_estimate_counts_tokens_and_prices_at_batch_rates():
    client = FakeClient(system_tokens=4000)
    route = _route(client)
    est = route.estimate(MODEL, SYSTEM, MSGS)
    assert len(client.counted) == 2 and est.system_tokens == 4000 and est.requests == 4
    # No cache hits assumed, the worst case: every request writes the system prompt to the 1-hour
    # cache, at 2 times input.
    worst = {"input_tokens": est.user_tokens, "cache_creation_input_tokens": 16000}
    assert est.ceiling_usd == pytest.approx(cost(MODEL, {**worst, "output_tokens": 8000}, write_multiplier=2.0))
    assert est.expected_usd == pytest.approx(cost(MODEL, {**worst, "output_tokens": 3200}, write_multiplier=2.0))
    assert est.expected_usd > cost(MODEL, {"input_tokens": est.user_tokens + 16000, "output_tokens": 3200})
    assert "assumes no cache hits (worst case" in est.line(MODEL)
    assert route.fit(est.ceiling_usd, 4) == 4 and route.fit(route.prefix(2).ceiling_usd, 4) == 2
    assert route.fit(0.0, 4) == 0


def test_over_the_cap_nothing_is_submitted(env):
    from dataclasses import replace
    cfg, skill_dir = env
    add_candidates(cfg, 3)
    client = FakeClient()
    code, text = _triage(replace(cfg, api_usd_cap_per_run=0.0), skill_dir, route="batch_api", client=client)
    assert client.created == [] and "not submitted" in text and _rows(cfg) == []
    assert "over the Batch API cap, still due: 3" in text


def test_part_over_the_cap_submits_the_best_that_fit(env):
    from dataclasses import replace
    cfg, skill_dir = env
    ids = add_candidates(cfg, 10)
    client = FakeClient(polls_before_end=0, system_tokens=100_000)
    one = cost(MODEL, {"input_tokens": 200, "cache_creation_input_tokens": 100_000, "output_tokens": 2000},
               write_multiplier=2.0)
    code, text = _triage(replace(cfg, api_usd_cap_per_run=one * 3.5), skill_dir, route="batch_api", client=client)
    (_, requests), = client.created
    assert [int(r["custom_id"][1:]) for r in requests] == ids[:3]
    assert "3 of 10 requests fit" in text and "within this run's cap, api_usd_cap_per_run ($" in text, text


def test_a_run_total_lower_than_the_config_cap_caps_the_run(env):
    from dataclasses import replace
    cfg, skill_dir = env
    ids = add_candidates(cfg, 10)
    client = FakeClient(polls_before_end=0, system_tokens=100_000)
    one = cost(MODEL, {"input_tokens": 200, "cache_creation_input_tokens": 100_000, "output_tokens": 2000},
               write_multiplier=2.0)
    code, text = _triage(replace(cfg, api_usd_cap_per_run=one * 20), skill_dir, route="batch_api", client=client,
                         usd_total=one * 3.5)
    (_, requests), = client.created
    assert [int(r["custom_id"][1:]) for r in requests] == ids[:3]
    assert "3 of 10 requests fit" in text and "within this run's cap, --usd-total ($" in text, text
    # A total above the config cap is held to it, as every one-off run's --usd-total is (7 are still due).
    code, text = _triage(replace(cfg, api_usd_cap_per_run=one * 2.5), skill_dir, route="batch_api", client=client,
                         usd_total=one * 20, run_id="run2")
    assert len(client.created) == 2 and len(client.created[1][1]) == 2


def test_poll_every_five_minutes_until_ended():
    client = FakeClient(polls_before_end=3)
    sleeps = []
    route = _route(client, sleeps)
    bid = route.submit(MODEL, "medium", SYSTEM, MSGS)
    assert route.wait(bid) and sleeps == [300, 300, 300]
    client2 = FakeClient(polls_before_end=10_000)
    route2 = _route(client2)
    bid2 = route2.submit(MODEL, "medium", SYSTEM, MSGS)
    assert route2.wait(bid2, max_wait=900) is False


def test_results_by_custom_id_with_errored_expired_and_refusal():
    client = FakeClient(outcomes={2: Outcome("errored"), 3: Outcome("expired"), 4: Outcome(stop_reason="refusal")})
    route = _route(client)
    bid = route.submit(MODEL, "medium", SYSTEM, MSGS, output_schema(("read", "not")))
    res = route.collect(bid, [1, 2, 3, 4], OPTIONS, verdicts=("read", "not"))
    assert set(res.checked.verdicts) == {1}                         # results came back reversed
    assert res.failed == {2: "errored (overloaded_error)", 3: "expired", 4: "refusal"}
    assert (res.per_cand[1].tokens_in, res.per_cand[1].output_tokens) == (4200, 150)
    assert res.usage.output_tokens == 300


def test_a_stopped_run_resumes_its_batch_by_id(env):
    cfg, skill_dir = env
    ids = add_candidates(cfg, 2)
    client = FakeClient(polls_before_end=10_000)
    # api_batch_max_wait_hours bounds triage's wait as every Batch API wait: at 0 the first run gives up at once.
    code, text = _triage(dataclasses.replace(cfg, api_batch_max_wait_hours=0.0), skill_dir, route="batch_api",
                         client=client)
    assert "next run resumes it by id" in text and _rows(cfg) == []
    (bid, requests), = client.created
    # A new process: a new client that knows the batch; the run collects it before anything else.
    later = FakeClient(polls_before_end=0)
    later.known[bid] = requests
    code, text = _triage(cfg, skill_dir, route="batch_api", client=later, run_id="run2")
    assert code == 0 and f"resuming batch {bid}" in text and later.created == []
    # The resume waits as a new batch does, and says for how long, as the submit line does.
    hours = cfg.api_batch_max_wait_hours
    assert f"resuming batch {bid} (2 requests, run run1); polling every 5 minutes for up to {hours:g} hours" in text
    assert {r["cand_id"] for r in _rows(cfg)} == set(ids) and {r["batch_id"] for r in _rows(cfg)} == {bid}


def test_title_only_split_in_the_report(env):
    cfg, skill_dir = env
    add_candidates(cfg, 8, title_only_every=4, below=(0,))
    code, text = _triage(cfg, skill_dir)
    assert "with abstract: above the bar 5 of 6 (83.3%); verdicts this run: read 5 (100%), not 0 (0%)" in text
    assert "title only: above the bar 2 of 2 (100.0%); verdicts this run: read 2 (100%), not 0 (0%)" in text


# Secrets

def test_key_comes_from_the_keychain_and_never_shows():
    def ok(argv, **kw):
        assert argv == ["security", "find-generic-password", "-s", "zotwise-anthropic-api", "-w"]
        return SimpleNamespace(returncode=0, stdout=API_KEY + "\n")
    assert keychain_key(ok) == API_KEY
    with pytest.raises(KeyFailure) as exc:
        keychain_key(lambda argv, **kw: SimpleNamespace(returncode=44, stdout=""))
    assert "zotwise-anthropic-api" in str(exc.value)
    assert "`security add-generic-password -U -s zotwise-anthropic-api -a zotwise -w`" in str(exc.value)


def test_keys_never_appear_in_output_logs_or_rows(env, monkeypatch):
    from dataclasses import replace
    cfg, skill_dir = env
    cfg = replace(cfg, triage_fallback="batch_api")
    add_candidates(cfg, 30)
    made = []

    def factory():
        made.append(1)
        client = FakeClient(polls_before_end=0)
        client.api_key = API_KEY          # as the real client holds it
        return client
    out = io.StringIO()
    args = argparse.Namespace(run_id="run1", route=None, batch=25, limit=None)
    code = triage_command(cfg, [], args, out, FakeTriage(modes=["ok", "limit"]), factory, skill_dir)
    assert code == 0 and made == [1]
    texts = [out.getvalue()]
    for p in cfg.data_dir.rglob("*"):
        if p.is_file() and p.suffix != ".sqlite":
            texts.append(p.read_text(errors="replace"))
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)
    for table in ("triage", "triage_batches", "triage_failures"):
        texts += [json.dumps([list(r) for r in conn.execute(f"SELECT * FROM {table}")])]
    blob = "\n".join(texts)
    assert API_KEY not in blob and OA_KEY not in blob
    assert "api_key" not in repr(cfg) and OA_KEY not in repr(cfg)


def test_poll_interval_follows_the_setting():
    client = FakeClient(polls_before_end=2)
    sleeps = []
    route = _route(client, sleeps)
    route.poll_minutes = 2
    assert route.wait(route.submit(MODEL, "medium", SYSTEM, MSGS)) and sleeps == [120, 120]


def test_the_start_line_names_the_usd_cap_on_the_batch_api(env):
    # The cap the run enforces is api_usd_cap_per_run; the start line must not say none is set.
    cfg, skill_dir = env
    add_candidates(cfg, 2)
    cfg = dataclasses.replace(cfg, api_usd_cap_per_run=7.5)
    code, text = _triage(cfg, skill_dir, route="batch_api", client=FakeClient(polls_before_end=0))
    assert code == 0, text
    assert "route batch_api, 1 worker; USD cap $7.5" in text and "no USD cap set" not in text


def test_a_batch_api_run_says_its_configured_wait(env):
    from dataclasses import replace
    cfg, skill_dir = env
    add_candidates(cfg, 2)
    client = FakeClient(polls_before_end=0)
    code, text = _triage(replace(cfg, api_batch_max_wait_hours=6.0), skill_dir, route="batch_api", client=client)
    assert "for up to 6 hours" in text and "24 hours" not in text, text


def test_a_limit_of_zero_triages_nothing(env):
    # Zero is a limit like any other; only None means no limit.
    from zotwise.discovery.triage.command import triage_step
    from zotwise.discovery.triage.run import TriageOptions
    cfg, skill_dir = env
    add_candidates(cfg, 5)
    fake = FakeTriage()
    conn = open_store(store_path(cfg.data_dir))
    try:
        triage_step(cfg, conn, [], "run1", TriageOptions(limit=0), io.StringIO(), fake, None, skill_dir)
    finally:
        conn.close()
    assert fake.batches == [] and _rows(cfg) == []


def test_subscription_triage_with_no_claude_command_stops_as_not_signed_in(env, monkeypatch, capsys):
    # The real session runner and an empty PATH: no session starts, exit 2 (the login and PATH code), and the
    # reason goes to stderr.
    from zotwise.ingest.extract import run_claude
    cfg, skill_dir = env
    add_candidates(cfg, 3)
    monkeypatch.setenv("PATH", "")
    args = argparse.Namespace(run_id="run1", route="subscription", batch=25, limit=None, usd_total=None)
    code = triage_command(cfg, [], args, None, run_claude, None, skill_dir)
    got = capsys.readouterr()
    assert code == 2, got.out + got.err
    assert "the `claude` command is not on PATH" in got.err
    assert _rows(cfg) == []
