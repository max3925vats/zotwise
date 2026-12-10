"""Ingest's opt-in refusal fallback, with fake sessions and a fake Batch client only.

The fallback starts once a refusal holds the paper on the run's model (its third); a paper already held there
goes straight to the first listed model it is not held on. No test runs claude."""

import dataclasses
import io
import itertools
import json
import sqlite3
from typing import Dict, List, Optional

import pytest

from zotwise.ingest import api_route
from zotwise.ingest import extract as extract_mod
from zotwise.ingest import state as st
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.fallback import starts_fallback
from zotwise.refs.run import Clients

from ingest_fakes import MODEL, FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex
from test_experiment_api import FakeBatches, FakeClient, _reply

VERSION = "0.6.1"
OPUS5 = "claude-opus-5"
SONNET = "claude-sonnet-5-5"
REFUSE = "refusal:TEST0019"


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    z.item("K1", added="2024-02-01T00:00:00Z")      # the newer, so first in the queue
    z.item("K2")
    return tmp_path, z, config(tmp_path)


class ByModel:
    """A fake session per model: `refuse[model]` is the keys that model refuses; `modes[model]` other behaviour."""

    def __init__(self, refuse: Dict[str, set], modes: Optional[Dict[str, Dict[str, str]]] = None):
        self.refuse, self.modes = refuse, modes or {}
        self.calls: List[tuple] = []

    def __call__(self, argv, cwd, log_path):
        model, key = argv[argv.index("--model") + 1], argv[2].split("item_key=")[1].split()[0]
        self.calls.append((key, model, argv[argv.index("--effort") + 1]))
        behaviour = {k: REFUSE for k in self.refuse.get(model, set())}
        behaviour.update(self.modes.get(model, {}))
        return FakeExtractor(behaviour)(argv, cwd, log_path)


def _with(cfg, *models):
    return dataclasses.replace(cfg, extract_refusal_models=tuple(models))


def _ingest(cfg, z, extractor, api=None, **opts):
    out = io.StringIO()
    code = run_ingest(cfg, Options(**opts), fetch=z, extractor=extractor, out=out,
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()), api=api)
    return code, out.getvalue()


def _refused_before(cfg, key, times, model=MODEL):
    """`times` refusals of `key` on `model` already counted, as earlier runs would have left them."""
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    conn = st.connect(cfg.data_dir / "state.sqlite")
    for _ in range(times):
        st.record_refusal(conn, key, VERSION, model, "refused before")
    conn.close()


def _q(cfg, sql):
    conn = sqlite3.connect(cfg.data_dir / "state.sqlite")
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql)]
    finally:
        conn.close()


def _counts(cfg):
    return {(r["item_key"], r["model"]): (r["count"], r["held"]) for r in _q(cfg, "SELECT * FROM refusals")}


def _log(cfg):
    return [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()]


def test_the_trigger_is_the_hold_on_the_runs_model():
    assert starts_fallback(True) and not starts_fallback(False)


def test_empty_list_is_todays_behaviour(env):
    tmp, z, cfg = env
    _refused_before(cfg, "K1", 2)
    fake = ByModel({MODEL: {"K1"}})
    code, text = _ingest(cfg, z, fake)
    assert code == 0, text
    assert [c[:2] for c in fake.calls] == [("K1", MODEL), ("K2", MODEL)]
    assert "refusal fallback" not in text and "Refusal fallback: sent" not in text
    assert _counts(cfg) == {("K1", MODEL): (3, 1)}
    run = _log(cfg)[-1]
    assert run["type"] == "run" and "refusal_fallback" not in run


@pytest.mark.parametrize("before", [0, 1])
def test_a_first_or_second_refusal_does_not_start_the_fallback(env, before):
    tmp, z, cfg = env
    _refused_before(cfg, "K1", before)
    fake = ByModel({MODEL: {"K1"}})
    code, text = _ingest(_with(cfg, (OPUS5, "high")), z, fake)
    assert code == 0, text
    assert [c[:2] for c in fake.calls] == [("K1", MODEL), ("K2", MODEL)]
    assert "refusal fallback: claude-opus-5:high" in text


def test_the_third_refusal_starts_the_fallback_at_once_and_it_is_stored_with_the_fallback_model(env):
    tmp, z, cfg = env
    _refused_before(cfg, "K1", 2)
    fake = ByModel({MODEL: {"K1"}})
    code, text = _ingest(_with(cfg, (OPUS5, "high")), z, fake)
    assert code == 0, text
    # After the refused session, before the next paper.
    assert fake.calls == [("K1", MODEL, "high"), ("K1", OPUS5, "high"), ("K2", MODEL, "high")]
    assert _counts(cfg) == {("K1", MODEL): (3, 1)}          # counted on the run's model only
    rows = {(r["item_key"], r["model_requested"]): r["outcome"] for r in _q(cfg, "SELECT * FROM extractions")}
    assert rows[("K1", MODEL)] == "refused" and rows[("K1", OPUS5)] == "ok"
    assert (cfg.out_dir / VERSION / "K1.json").exists()
    papers = [e for e in _log(cfg) if e["type"] == "paper" and e["item_key"] == "K1"]
    assert [(p["model_requested"], p["outcome"]) for p in papers] == [(MODEL, "refused"), (OPUS5, "ok")]
    assert "Refusal fallback: sent 1 to claude-opus-5:high, 1 extracted, 0 still refused" in text
    # Listed once, as extracted, with the model that wrote it; not also as refused.
    assert "Summary: 2 ok, 0 failed, 0 refused" in text and "  refused K1" not in text
    assert "Extracted by the refusal fallback: K1 (claude-opus-5 after a refusal)" in text
    assert _log(cfg)[-1]["refusal_fallback"] == [{"model": "claude-opus-5:high", "sent": 1, "ok": 1, "refused": 0}]


def test_refused_by_every_model_counts_on_each(env):
    tmp, z, cfg = env
    _refused_before(cfg, "K1", 2)
    fake = ByModel({MODEL: {"K1"}, OPUS5: {"K1"}, SONNET: {"K1"}})
    code, text = _ingest(_with(cfg, (OPUS5, "high"), (SONNET, "medium")), z, fake, items=["K1"])
    assert code == 0, text
    assert fake.calls == [("K1", MODEL, "high"), ("K1", OPUS5, "high"), ("K1", SONNET, "medium")]
    assert _counts(cfg) == {("K1", MODEL): (3, 1), ("K1", OPUS5): (1, 0), ("K1", SONNET): (1, 0)}
    assert "Refusal fallback: sent 1 to claude-opus-5:high, 0 extracted, 1 still refused" in text


def test_a_held_paper_goes_straight_to_the_first_model_it_is_not_held_on(env):
    tmp, z, cfg = env
    _refused_before(cfg, "K1", 3)
    _refused_before(cfg, "K1", 3, OPUS5)
    # Without a list it stays held, as today.
    fake = ByModel({})
    code, text = _ingest(cfg, z, fake)
    assert [c[0] for c in fake.calls] == ["K2"]
    fake = ByModel({})
    code, text = _ingest(_with(cfg, (OPUS5, "high"), (SONNET, "medium")), z, fake, dry_run=True)
    assert "Held for refusals, going straight to the fallback: K1 (claude-sonnet-5-5:medium)" in text
    code, text = _ingest(_with(cfg, (OPUS5, "high"), (SONNET, "medium")), z, fake)
    assert code == 0, text
    assert fake.calls == [("K1", SONNET, "medium")]


def test_no_fallback_turns_it_off_for_one_run(env):
    tmp, z, cfg = env
    _refused_before(cfg, "K1", 3)
    _refused_before(cfg, "K2", 2)
    fake = ByModel({MODEL: {"K2"}})
    code, text = _ingest(_with(cfg, (OPUS5, "high")), z, fake, no_fallback=True)
    assert code == 0, text
    assert fake.calls == [("K2", MODEL, "high")] and "refusal fallback" not in text


def test_a_usage_limit_in_a_fallback_session_stops_as_today(env):
    tmp, z, cfg = env
    _refused_before(cfg, "K1", 2)
    fake = ByModel({MODEL: {"K1"}}, {OPUS5: {"K1": "limit"}})
    code, text = _ingest(_with(cfg, (OPUS5, "high"), (SONNET, "medium")), z, fake)
    assert code == 3, text
    assert fake.calls == [("K1", MODEL, "high"), ("K1", OPUS5, "high")]
    assert "usage or rate limit at K1" in text


def test_parallel_runs_queue_the_fallback_on_the_same_pool(env):
    tmp, z, cfg = env
    _refused_before(cfg, "K1", 2)
    fake = ByModel({MODEL: {"K1"}})
    code, text = _ingest(_with(cfg, (OPUS5, "high")), z, fake, workers=2)
    assert code == 0, text
    assert sorted(c[:2] for c in fake.calls) == sorted([("K1", MODEL), ("K1", OPUS5), ("K2", MODEL)])
    assert fake.calls.index(("K1", OPUS5, "high")) > fake.calls.index(("K1", MODEL, "high"))
    assert "Refusal fallback: sent 1 to claude-opus-5:high, 1 extracted, 0 still refused" in text


# Batch API route.

class ModelBatches(FakeBatches):
    """Replies as the model asked; `refuse[model]` the keys it refuses."""

    def __init__(self, refuse: Dict[str, set]):
        super().__init__({}, ["ended"])
        self.refuse = refuse

    def results(self, batch_id):
        for r in self.by_id[batch_id]:
            model = r["params"]["model"]
            reply = _reply(r["params"], "refusal" if r["custom_id"] in self.refuse.get(model, set()) else "ok")
            reply["model"] = model
            yield {"custom_id": r["custom_id"], "result": {"type": "succeeded", "message": reply}}


def _api(refuse: Dict[str, set], cap: float = 50.0):
    client = FakeClient()
    client.messages.batches = ModelBatches(refuse)
    tick = itertools.count(step=3600)
    return client, api_route.ApiRun(cap=cap, max_wait_hours=6.0, client=client, sleep=lambda s: None,
                                    clock=lambda: float(next(tick)))


def test_batch_api_sends_the_held_refusals_to_one_fallback_batch_per_model(env):
    tmp, z, cfg = env
    _refused_before(cfg, "K1", 2)
    client, api = _api({MODEL: {"K1"}, OPUS5: {"K1"}})
    code, text = _ingest(_with(cfg, (OPUS5, "high"), (SONNET, "medium")), z, ByModel({}), api, route="batch_api",
                         limit=2)
    assert code == 0, text
    created = client.messages.batches.created
    assert [[(r["custom_id"], r["params"]["model"]) for r in b] for b in created] == \
        [[("K1", MODEL), ("K2", MODEL)], [("K1", OPUS5)], [("K1", SONNET)]]
    assert _counts(cfg) == {("K1", MODEL): (3, 1), ("K1", OPUS5): (1, 0)}
    run = _log(cfg)[-1]
    assert run["batch_submitted"] == "msgbatch_1" and run["fallback_batches"] == ["msgbatch_2", "msgbatch_3"]
    assert json.loads((cfg.out_dir / VERSION / "K1.json").read_text())["source"]["route"] == "batch_api"


def test_the_cap_stops_a_fallback_batch_before_submitting(env, monkeypatch):
    tmp, z, cfg = env
    _refused_before(cfg, "K1", 2)
    real = api_route.build

    def ten_dollars(*args, **kwargs):
        # Every request's ceiling set to $10, so the cap below fits the run's request and not the fallback's.
        built = real(*args, **kwargs)
        built.requests = [dataclasses.replace(r, ceiling_usd=10.0) for r in built.requests]
        return built

    monkeypatch.setattr(api_route, "build", ten_dollars)
    client, api = _api({MODEL: {"K1"}}, cap=15.0)
    code, text = _ingest(_with(cfg, (OPUS5, "high")), z, ByModel({}), api, route="batch_api", items=["K1"])
    assert code == 0, text
    assert [[r["params"]["model"] for r in b] for b in client.messages.batches.created] == [[MODEL]]
    assert "Refusal fallback: 1 papers go to claude-opus-5:high on the Batch API ($5.00 of the cap left)" in text
    assert "0 fit, 1 wait for the next run" in text
    assert _log(cfg)[-1]["over_cap"] == ["K1"]
