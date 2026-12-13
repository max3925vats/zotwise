"""Crossref's rate handling: long backoff after a 429, slow recovery with a low floor, the rate headers logged
once per kind, and the per-lane 429 counts."""

import io
import json
import logging
import urllib.error
from typing import Dict, List, Optional

import pytest

from zotwise.net import http
from zotwise.net.hosts import (CROSSREF_POLITE, OPENALEX_WITH_KEY, HostState, crossref_429s, format_crossref_429s,
                               requests_by_service)
from zotwise.net.limits import RateLimiter
from zotwise.net.services import CROSSREF_BACKOFF_S, crossref_client

MAILTO = "someone@example.com"
SINGLE = "https://api.crossref.org/works/10.1%2Fx"
LIST = "https://api.crossref.org/works"
POLITE_HEADERS = {"X-Api-Pool": "polite-array", "X-Rate-Limit-Limit": "3", "X-Rate-Limit-Interval": "1s",
                  "X-Rate-Limit-Type": "search", "X-Concurrency-Limit": "3", "Set-Cookie": "secret-cookie"}


class _Resp(io.BytesIO):
    def __init__(self, body: bytes, headers: Optional[Dict[str, str]] = None) -> None:
        super().__init__(body)
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _answers(monkeypatch, answers: list, headers: Optional[Dict[str, str]] = None) -> None:
    """Each request takes the next answer: an int is an HTTP error (a 429 with no headers unless a tuple gives
    them), anything else a JSON body."""
    def urlopen(request, timeout):
        a = answers.pop(0)
        if isinstance(a, tuple):
            raise urllib.error.HTTPError(request.full_url, a[0], "x", a[1], None)
        if isinstance(a, int):
            raise urllib.error.HTTPError(request.full_url, a, "x", {}, None)
        return _Resp(json.dumps(a).encode(), headers)
    monkeypatch.setattr(http.urllib.request, "urlopen", urlopen)


def _client(sleeps: List[float]) -> http.HttpClient:
    client = crossref_client(MAILTO)
    client.sleep = sleeps.append
    return client


# Backoff after a 429

def test_crossref_waits_5_10_20_40_after_429s_without_retry_after(monkeypatch):
    _answers(monkeypatch, [429, 429, 429, 429, {"message": {}}])
    sleeps: List[float] = []
    assert _client(sleeps).get(LIST, {"query.bibliographic": "a title"}) == {"message": {}}
    assert CROSSREF_BACKOFF_S == 5.0 and sleeps == [5.0, 10.0, 20.0, 40.0]


def test_crossref_fails_after_the_last_wait(monkeypatch):
    _answers(monkeypatch, [429] * 5)
    sleeps: List[float] = []
    with pytest.raises(http.NetworkError) as err:
        _client(sleeps).get(LIST, {"query.bibliographic": "a title"})
    assert err.value.status == 429 and sleeps == [5.0, 10.0, 20.0, 40.0]


def test_a_crossref_retry_after_still_wins(monkeypatch):
    _answers(monkeypatch, [(429, {"Retry-After": "2"}), (429, {"Retry-After": "30"}), {"message": {}}])
    sleeps: List[float] = []
    _client(sleeps).get(SINGLE, {})
    assert sleeps == [2.0, 30.0]


# Recovery and floor: Crossref's own, every other service the defaults

def test_crossref_lanes_recover_after_five_minutes_and_floor_at_a_sixteenth():
    now = [0.0]
    state = HostState(CROSSREF_POLITE, clock=lambda: now[0], sleep=lambda s: None)
    lists = state.limiters["list"]
    for _ in range(10):
        state.halve("list")
    assert lists.rate == pytest.approx(0.5 / 16)
    now[0] = 299.0
    lists.wait()
    assert lists.rate == pytest.approx(0.5 / 16)     # 60 s would have raised it long ago
    now[0] = 300.0
    lists.wait()
    assert lists.rate == pytest.approx(0.5 / 8)


def test_openalex_keeps_the_60_second_recovery_and_an_eighth_floor():
    now = [0.0]
    state = HostState(OPENALEX_WITH_KEY, clock=lambda: now[0], sleep=lambda s: None)
    lane = state.limiters["all"]
    for _ in range(10):
        state.halve()
    assert lane.rate == pytest.approx(10.0 / 8)
    now[0] = 60.0
    lane.wait()
    assert lane.rate == pytest.approx(10.0 / 4)


def test_the_limiter_defaults_are_unchanged():
    limiter = RateLimiter(8.0)
    assert (limiter.recover_after_s, limiter.min_share) == (60.0, 1 / 8)
    with pytest.raises(ValueError):
        RateLimiter(1.0, min_share=0.0)


# The rate headers, logged once per kind

def test_rate_headers_logged_once_per_kind_without_url_or_mailto(monkeypatch, caplog):
    _answers(monkeypatch, [{"message": {}}] * 4, POLITE_HEADERS)
    client = _client([])
    with caplog.at_level(logging.INFO, logger="zotwise.net.http"):
        client.get(SINGLE, {})
        client.get(SINGLE, {})
        client.get(LIST, {"query.bibliographic": "a secret title"})
        client.get(LIST, {"query.bibliographic": "a secret title"})
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("net-limits")]
    assert lines == [
        "net-limits crossref single: x-api-pool polite-array, x-rate-limit-limit 3, x-rate-limit-interval 1s, "
        "x-rate-limit-type search, x-concurrency-limit 3",
        "net-limits crossref list: x-api-pool polite-array, x-rate-limit-limit 3, x-rate-limit-interval 1s, "
        "x-rate-limit-type search, x-concurrency-limit 3",
    ]
    for text in (MAILTO, "mailto", "secret title", "api.crossref.org", "secret-cookie"):
        assert text not in caplog.text


def test_a_missing_rate_header_shows_a_dash(monkeypatch, caplog):
    _answers(monkeypatch, [{"message": {}}], {"x-api-pool": "polite-array"})
    with caplog.at_level(logging.INFO, logger="zotwise.net.http"):
        _client([]).get(SINGLE, {})
    assert "x-api-pool polite-array, x-rate-limit-limit -," in caplog.text


def test_a_refused_answer_logs_no_rate_headers(monkeypatch, caplog):
    _answers(monkeypatch, [(429, POLITE_HEADERS), {"message": {}}])
    with caplog.at_level(logging.INFO, logger="zotwise.net.http"):
        _client([]).get(SINGLE, {})
    assert len([r for r in caplog.records if r.getMessage().startswith("net-limits")]) == 1


def test_other_services_log_no_rate_headers(monkeypatch, caplog):
    from zotwise.net.services import openalex_client
    _answers(monkeypatch, [{"results": []}], POLITE_HEADERS)
    with caplog.at_level(logging.DEBUG):
        openalex_client(None).get("https://api.openalex.org/works", {"filter": "doi:10.1/x"})
    assert "net-limits" not in caplog.text and "polite-array" not in caplog.text


# The 429 counts

def test_crossref_429s_counted_per_lane(monkeypatch):
    assert crossref_429s() == {"list": 0, "single": 0}
    assert format_crossref_429s() == "crossref 429s: list 0, single 0"
    _answers(monkeypatch, [429, 429, {"message": {}}, 429, {"message": {}}, (500, {}), {"message": {}}])
    client = _client([])
    client.get(LIST, {"query.bibliographic": "a"})
    client.get(SINGLE, {})
    client.get(SINGLE, {})                                   # a 500 is not a 429
    assert crossref_429s() == {"list": 2, "single": 1}
    assert format_crossref_429s() == "crossref 429s: list 2, single 1"
    assert requests_by_service()["crossref"] == 7


def test_the_public_pool_counts_with_the_polite_one(monkeypatch):
    _answers(monkeypatch, [429, {"message": {}}, 429, {"message": {}}])
    polite, public = crossref_client(MAILTO), crossref_client(None)
    polite.sleep = public.sleep = lambda s: None
    polite.get(LIST, {"query.bibliographic": "a"})
    public.get(LIST, {"query.bibliographic": "a"})
    assert crossref_429s() == {"list": 2, "single": 0}


def test_format_crossref_429s_takes_given_counts():
    assert format_crossref_429s({"list": 3}) == "crossref 429s: list 3, single 0"
