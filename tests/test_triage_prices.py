"""Triage prices: Opus 5 at $5 in, $25 out, $0.50 cache read per million tokens,
half price on the Batch API; minimum cacheable prefixes; an unknown model refuses."""

import pytest

from zotwise.discovery.triage.prices import (CACHE_WRITE_MULTIPLIER_1H, KINDS, UnknownModel, cost, cost_split,
                                              min_cacheable, price_for)

USAGE = {"input_tokens": 1_000_000, "cache_creation_input_tokens": 1_000_000, "cache_read_input_tokens": 1_000_000,
         "output_tokens": 1_000_000}


def test_opus_5_split_per_kind_at_standard_price():
    got = cost_split("claude-opus-5", USAGE, batch=False)
    assert list(got) == list(KINDS)
    # One million tokens of each kind: input $5, cache write 1.25 times input, cache read $0.50, output $25.
    assert got == pytest.approx({"uncached input": 5.00, "cache writes": 6.25, "cache reads": 0.50, "output": 25.00})
    assert cost("claude-opus-5", USAGE, batch=False) == pytest.approx(36.75)


def test_opus_5_split_per_kind_at_batch_price():
    got = cost_split("claude-opus-5", USAGE)
    assert got == pytest.approx({"uncached input": 2.50, "cache writes": 3.125, "cache reads": 0.25, "output": 12.50})
    assert cost("claude-opus-5", USAGE) == pytest.approx(36.75 / 2)


def test_opus_5_6_has_a_batch_estimate():
    # Half of input $4, 1-hour cache write 2 times input, cache read $0.20 and output $20, a million tokens each.
    got = cost_split("claude-opus-5-6", USAGE, write_multiplier=CACHE_WRITE_MULTIPLIER_1H)
    assert got == pytest.approx({"uncached input": 2.00, "cache writes": 4.00, "cache reads": 0.10, "output": 10.00})
    assert cost("claude-opus-5-6", USAGE, write_multiplier=CACHE_WRITE_MULTIPLIER_1H) == pytest.approx(16.10)


def test_cache_read_is_a_tenth_of_input_on_opus_5():
    p = price_for("claude-opus-5")
    assert p.cache_read == pytest.approx(0.1 * p.input)


def test_min_cacheable():
    assert min_cacheable("claude-opus-5") == 512
    assert min_cacheable("claude-opus-5-5") == 512
    assert min_cacheable("claude-opus-5-6") == 512
    assert min_cacheable("claude-unknown-1") is None


def test_unknown_model_still_raises():
    with pytest.raises(UnknownModel):
        price_for("claude-unknown-1")
    with pytest.raises(UnknownModel):
        cost_split("claude-opus-4", USAGE)
