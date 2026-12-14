"""Batch API requests ask for the 1-hour cache; writes are priced at 2
times input in the worst-case estimate and for unsplit writes, and a result splitting 5-minute and 1-hour writes is
priced per cache. The subscription route is unchanged."""

from types import SimpleNamespace

import pytest

from zotwise.discovery.triage.batch import BatchRoute
from zotwise.discovery.triage.cachereport import split
from zotwise.discovery.triage.prices import (BATCH_DISCOUNT, CACHE_WRITE_MULTIPLIER, CACHE_WRITE_MULTIPLIER_1H,
                                              PRICES, cost, cost_split, write_multiplier_for)
from zotwise.discovery.triage.store import CacheStats, Usage

from triage_fakes import MODEL, FakeClient, HUBS

P = PRICES[MODEL]
SCALE = BATCH_DISCOUNT / 1_000_000


def test_the_request_body_asks_for_the_1_hour_cache():
    assert BatchRoute.system("skill")[0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}


def test_the_estimate_prices_every_write_at_2x_and_the_cap_still_holds():
    route = BatchRoute(FakeClient(system_tokens=10_000), sleep=lambda s: None, clock=lambda: 0.0)
    est = route.estimate(MODEL, BatchRoute.system("skill"), [(i, "x" * 400) for i in range(1, 5)])
    writes = cost_split(MODEL, {"cache_creation_input_tokens": 40_000}, write_multiplier=CACHE_WRITE_MULTIPLIER_1H)
    assert writes["cache writes"] == pytest.approx(40_000 * P.input * 2.0 * SCALE)
    assert est.ceiling_usd == pytest.approx(cost(MODEL, {"input_tokens": est.user_tokens,
                                                         "cache_creation_input_tokens": 40_000,
                                                         "output_tokens": 4 * 2000}, write_multiplier=2.0))
    # The cap: the largest prefix whose ceiling fits, at the 2x price.
    cap = route.prefix(3).ceiling_usd
    assert route.fit(cap, 4) == 3 and route.fit(cap - 1e-9, 4) == 2


def test_mixed_5m_and_1h_usage_prices_each_at_its_own_rate():
    usage = {"input_tokens": 100, "cache_creation_input_tokens": 3000, "cache_read_input_tokens": 0,
             "output_tokens": 0, "cache_creation_5m_input_tokens": 1000, "cache_creation_1h_input_tokens": 2000}
    got = cost_split(MODEL, usage, write_multiplier=CACHE_WRITE_MULTIPLIER_1H)["cache writes"]
    assert got == pytest.approx((1000 * CACHE_WRITE_MULTIPLIER + 2000 * CACHE_WRITE_MULTIPLIER_1H) * P.input * SCALE)
    # Writes the record does not split go at the route's rate: 2x on the Batch API, 1.25x on the subscription.
    part = {**usage, "cache_creation_input_tokens": 3500}
    extra = cost_split(MODEL, part, write_multiplier=write_multiplier_for("batch_api"))["cache writes"] - got
    assert extra == pytest.approx(500 * 2.0 * P.input * SCALE)
    assert write_multiplier_for("subscription") == CACHE_WRITE_MULTIPLIER == 1.25


def test_a_result_with_split_writes_is_kept_split_through_collect_and_the_report():
    client = FakeClient()
    route = BatchRoute(client, sleep=lambda s: None, clock=lambda: 0.0)
    bid = route.submit(MODEL, "medium", BatchRoute.system("s"), [(1, "m")])
    results = client.messages.batches.results(bid)
    msg = results[0].result.message
    msg.usage = SimpleNamespace(input_tokens=200, cache_creation_input_tokens=4000, cache_read_input_tokens=0,
                                output_tokens=150, cache_creation=SimpleNamespace(ephemeral_5m_input_tokens=0,
                                                                                  ephemeral_1h_input_tokens=4000))
    client.messages.batches.results = lambda batch_id: results
    res = route.collect(bid, [1], {1: frozenset({HUBS[1][0]})}, verdicts=("read", "not"))
    assert res.per_cand[1].cache_creation_1h_input_tokens == 4000
    stats = CacheStats()
    stats.merge(res.cache)
    assert stats.usage.cache_creation_1h_input_tokens == 4000
    # Priced at 2x even with the subscription's default multiplier, because the split says these were 1-hour writes.
    assert split(MODEL, stats)["cache writes"] == pytest.approx(4000 * 2.0 * P.input * SCALE)


def test_usage_reads_the_api_nested_split_and_flat_keys():
    u = Usage()
    u.add({"cache_creation_input_tokens": 10, "cache_creation": {"ephemeral_5m_input_tokens": 4,
                                                                 "ephemeral_1h_input_tokens": 6}})
    assert (u.cache_creation_5m_input_tokens, u.cache_creation_1h_input_tokens) == (4, 6)
    v = Usage()
    v.add(u.as_dict())
    assert v == u
