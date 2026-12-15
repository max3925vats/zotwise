"""The shared HTTP layer: rates, in-flight caps, budget, 429, 403, secrets."""

import io
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
from datetime import datetime, timezone
from typing import Dict, List

import pytest

from zotwise.net import hosts, http
from zotwise.net.hosts import (CROSSREF_POLITE, CROSSREF_PUBLIC, EUROPE_PMC, OPENALEX_NO_KEY, OPENALEX_WITH_KEY,
                                SEMANTIC_SCHOLAR, HostState)
from zotwise.net.http import Blocked, BudgetExhausted
from zotwise.net.limits import InFlightCap, Prefetch, RateLimiter, map_ordered
from zotwise.net.services import crossref_client, crossref_kind, openalex_client, openalex_kind
from zotwise.refs import crossref as cr_mod
from zotwise.refs import openalex as oa_mod
from zotwise.refs.cache import CROSSREF_SCHEMA, OPENALEX_SCHEMA, open_cache

from refs_fakes import FakeCrossref, FakeOpenAlex, message

KEY = "oa_SECRET_KEY_123"
MAILTO = "someone@example.com"
T0 = datetime(2026, 11, 21, tzinfo=timezone.utc)


class _Resp(io.BytesIO):
    def __init__(self, body: bytes, headers: Dict[str, str] = None) -> None:
        super().__init__(body)
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# The profiles: each lane's rate and in-flight cap

def test_profiles_rates_and_in_flight_caps():
    def lanes(p):
        return {n: (lane.rate, lane.in_flight) for n, lane in p.lanes.items()}, p.in_flight
    assert lanes(OPENALEX_WITH_KEY) == ({"all": (10.0, 4)}, 4)
    assert lanes(OPENALEX_NO_KEY) == ({"all": (2.0, 1)}, 1)
    assert lanes(CROSSREF_POLITE) == ({"single": (5.0, 1), "list": (0.5, 1)}, 1)
    assert (CROSSREF_POLITE.recover_after_s, CROSSREF_POLITE.min_share) == (300.0, 1 / 16)
    assert lanes(CROSSREF_PUBLIC) == ({"single": (2.0, 1), "list": (0.5, 1)}, 1)
    assert lanes(EUROPE_PMC) == lanes(SEMANTIC_SCHOLAR) == ({"all": (1.0, 1)}, 1)


def test_clients_pick_the_profile_by_key_and_contact():
    assert openalex_client(KEY).host.profile is OPENALEX_WITH_KEY
    assert openalex_client(None).host.profile is OPENALEX_NO_KEY
    assert crossref_client(MAILTO).host.profile is CROSSREF_POLITE
    assert crossref_client(None).host.profile is CROSSREF_PUBLIC
    # Two clients of one host share its limiters: the caps are totals for the process.
    assert crossref_client(MAILTO).host is crossref_client(MAILTO).host


def test_endpoint_kinds():
    assert openalex_kind("https://api.openalex.org/works/W123", {}) == "get"
    assert openalex_kind("https://api.openalex.org/works/doi:10.1%2Fx", {}) == "get"
    assert openalex_kind("https://api.openalex.org/works", {"filter": "doi:10.1/x"}) == "list"
    assert openalex_kind("https://api.openalex.org/works", {"search": "protein a"}) == "search"
    assert openalex_kind("https://api.openalex.org/works", {"filter": "title.search:x"}) == "search"
    assert crossref_kind("https://api.crossref.org/works/10.1%2Fx", {}) == "single"
    assert crossref_kind("https://api.crossref.org/works", {"query.bibliographic": "x"}) == "list"
    assert crossref_kind("https://api.crossref.org/journals/1234-5678/works", {}) == "list"


# Rate limiter and caps under concurrency

def test_rate_limiter_never_above_the_rate_under_threads():
    sleeps: List[float] = []
    limiter = RateLimiter(10.0, clock=lambda: 0.0, sleep=sleeps.append)
    slots: List[float] = []
    lock = threading.Lock()

    def go():
        s = limiter.wait()
        with lock:
            slots.append(s)

    threads = [threading.Thread(target=go) for _ in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    slots.sort()
    gaps = [b - a for a, b in zip(slots, slots[1:])]
    assert len(slots) == 40 and all(g >= 0.1 - 1e-9 for g in gaps)
    # 40 requests at 10 per second take 3.9 seconds of waiting for the last one.
    assert max(sleeps) == pytest.approx(3.9)


def test_rate_limiter_halving():
    limiter = RateLimiter(8.0, clock=lambda: 0.0, sleep=lambda s: None)
    limiter.halve()
    assert limiter.rate == 4.0 and [limiter.wait(), limiter.wait()] == [0.0, 0.25]


def test_a_halved_rate_doubles_after_each_quiet_stretch_up_to_its_start():
    from zotwise.net.limits import RECOVER_AFTER_S
    now = [0.0]
    limiter = RateLimiter(2.0, clock=lambda: now[0], sleep=lambda s: None)
    for _ in range(3):                                  # three 429s in a row: 2 -> 0.25
        limiter.halve()
    assert limiter.rate == 0.25
    now[0] = RECOVER_AFTER_S - 1
    limiter.wait()
    assert limiter.rate == 0.25                         # not quiet long enough yet
    now[0] = RECOVER_AFTER_S
    limiter.wait()
    assert limiter.rate == 0.5                          # one step per quiet stretch, not straight back
    now[0] += RECOVER_AFTER_S / 2
    limiter.halve()                                     # a 429 midway restarts the stretch
    now[0] += RECOVER_AFTER_S - 1
    limiter.wait()
    assert limiter.rate == 0.25
    for _ in range(5):
        now[0] += RECOVER_AFTER_S
        limiter.wait()
    assert limiter.rate == 2.0 == limiter.base          # never above the rate it started with


def test_an_idle_lane_catches_up_before_the_next_halving():
    # A 429 on lists halves every lane of the host; the unused single lane must not ratchet down meanwhile.
    from zotwise.net.limits import RECOVER_AFTER_S
    now = [0.0]
    lane = RateLimiter(8.0, clock=lambda: now[0], sleep=lambda s: None)
    for _ in range(4):
        lane.halve()
        now[0] += RECOVER_AFTER_S + 5
    assert lane.rate == 4.0
    now[0] += 3 * RECOVER_AFTER_S
    lane.wait()
    assert lane.rate == 8.0


def test_in_flight_cap_never_exceeded():
    cap = InFlightCap(3)
    peak = {"n": 0, "max": 0}
    lock = threading.Lock()

    def counted(i):
        with cap.held():
            with lock:
                peak["n"] += 1
                peak["max"] = max(peak["max"], peak["n"])
            time.sleep(0.003)
            with lock:
                peak["n"] -= 1

    map_ordered(counted, list(range(30)), 10)
    assert peak["max"] <= 3


def test_map_ordered_keeps_input_order():
    assert map_ordered(lambda x: x * 2, list(range(20)), 6) == [x * 2 for x in range(20)]


def test_crossref_single_and_list_never_overlap(monkeypatch):
    open_now = {"all": 0, "list": 0, "max_all": 0, "max_list": 0}
    lock = threading.Lock()

    def urlopen(request, timeout):
        kind = "list" if "/works?" in request.full_url else "single"
        with lock:
            open_now["all"] += 1
            open_now[kind] = open_now.get(kind, 0) + 1
            open_now["max_all"] = max(open_now["max_all"], open_now["all"])
            open_now["max_list"] = max(open_now["max_list"], open_now["list"])
        time.sleep(0.005)
        with lock:
            open_now["all"] -= 1
            open_now[kind] -= 1
        return _Resp(b'{"message": {}}')

    monkeypatch.setattr(http.urllib.request, "urlopen", urlopen)
    client = crossref_client(MAILTO)
    urls = [("https://api.crossref.org/works", {"query.bibliographic": f"q{i}"}) if i % 2 else
            (f"https://api.crossref.org/works/10.1%2F{i}", {}) for i in range(40)]
    map_ordered(lambda u: client.get(*u), urls, 12)     # far more threads than the cap
    assert open_now["max_all"] == 1 and open_now["max_list"] == 1


def test_crossref_rates_are_per_kind_under_a_fake_clock():
    state = HostState(CROSSREF_POLITE, clock=lambda: 0.0, sleep=lambda s: None)
    singles = [state.limiters[state.lane("single")].wait() for _ in range(3)]
    lists = [state.limiters[state.lane("list")].wait() for _ in range(3)]
    assert singles == [0.0, 0.2, 0.4] and lists == [0.0, 2.0, 4.0]


# OpenAlex budget, key and mailto

def _budget_headers(limit: str, remaining: str) -> Dict[str, str]:
    return {"X-RateLimit-Limit": limit, "X-RateLimit-Remaining": remaining, "X-RateLimit-Reset": "3600"}


def test_budget_below_ten_percent_refuses_lists_but_not_gets(monkeypatch):
    calls: List[str] = []

    def urlopen(request, timeout):
        calls.append(request.full_url)
        return _Resp(b'{"results": []}', _budget_headers("10000", "999"))

    monkeypatch.setattr(http.urllib.request, "urlopen", urlopen)
    client = openalex_client(KEY)
    client.get("https://api.openalex.org/works", {"filter": "doi:10.1/a"})      # learns the budget: 9.99%
    with pytest.raises(BudgetExhausted) as err:
        client.get("https://api.openalex.org/works", {"filter": "doi:10.1/b"})
    assert err.value.reset == "3600" and not err.value.outage
    with pytest.raises(BudgetExhausted):
        client.get("https://api.openalex.org/works", {"search": "chromatography"})
    assert client.get("https://api.openalex.org/works/W1", {}) == {"results": []}
    assert len(calls) == 2           # the refused calls made no request


def test_budget_at_ten_percent_still_allows_lists(monkeypatch):
    monkeypatch.setattr(http.urllib.request, "urlopen",
                        lambda request, timeout: _Resp(b'{"results": []}', _budget_headers("10000", "1000")))
    client = openalex_client(KEY)
    for _ in range(3):
        client.get("https://api.openalex.org/works", {"filter": "doi:10.1/a"})
    assert hosts.host(OPENALEX_WITH_KEY).budget.remaining == 1000


def test_budget_unknown_until_a_call():
    budget = hosts.host(OPENALEX_WITH_KEY).budget
    assert (budget.limit, budget.remaining, budget.reset) == (None, None, None) and not budget.exhausted()


@pytest.mark.parametrize("answer", [200, 500, 429])
def test_openalex_key_in_header_never_in_url_or_logs(monkeypatch, caplog, answer):
    seen: List[urllib.request.Request] = []

    def urlopen(request, timeout):
        seen.append(request)
        if answer != 200:
            raise urllib.error.HTTPError(request.full_url, answer, "x", {"Retry-After": "9999"}, None)
        return _Resp(b"{}")

    monkeypatch.setattr(http.urllib.request, "urlopen", urlopen)
    client = openalex_client(KEY)
    client.sleep = lambda s: None
    with caplog.at_level(logging.DEBUG):
        try:
            client.get("https://api.openalex.org/works", {"filter": "doi:10.1/x"})
        except http.NetworkError as exc:
            assert KEY not in str(exc)
    assert seen and all(r.get_header("Authorization") == f"Bearer {KEY}" for r in seen)
    for r in seen:
        assert KEY not in urllib.parse.unquote(r.full_url) and "mailto" not in r.full_url
    assert KEY not in caplog.text


def test_crossref_sends_the_mailto_on_the_query_and_in_the_user_agent(monkeypatch):
    seen: List[urllib.request.Request] = []
    monkeypatch.setattr(http.urllib.request, "urlopen",
                        lambda request, timeout: seen.append(request) or _Resp(b"{}"))
    crossref_client(MAILTO).get("https://api.crossref.org/works/10.1%2Fx", {})
    assert f"mailto={urllib.parse.quote(MAILTO)}" in seen[0].full_url
    assert MAILTO in seen[0].get_header("User-agent")


def test_the_new_keys_stay_out_of_the_config_repr(tmp_path):
    from zotwise.config import Config
    text = repr(Config(vault_root=tmp_path, data_dir=tmp_path, openalex_api_key=KEY, s2_api_key="s2_SECRET"))
    assert KEY not in text and "s2_SECRET" not in text


# 429 and 403

def test_429_halves_the_host_rate_across_its_clients(monkeypatch):
    answers = [429, {"ok": 1}]

    def urlopen(request, timeout):
        a = answers.pop(0)
        if isinstance(a, int):
            raise urllib.error.HTTPError(request.full_url, a, "x", {"Retry-After": "2"}, None)
        return _Resp(json.dumps(a).encode())

    monkeypatch.setattr(http.urllib.request, "urlopen", urlopen)
    sleeps: List[float] = []
    client = crossref_client(MAILTO)
    client.sleep = sleeps.append
    assert client.get("https://api.crossref.org/works/10.1%2Fx", {}) == {"ok": 1}
    assert sleeps == [2.0]
    rates = {n: lim.rate for n, lim in crossref_client(MAILTO).host.limiters.items()}
    assert rates == {"single": 2.5, "list": 0.5}       # only the refused lane is halved


def test_crossref_403_blocks_every_further_crossref_call(monkeypatch):
    calls: List[str] = []

    def urlopen(request, timeout):
        calls.append(request.full_url)
        raise urllib.error.HTTPError(request.full_url, 403, "x", {}, None)

    monkeypatch.setattr(http.urllib.request, "urlopen", urlopen)
    with pytest.raises(Blocked):
        crossref_client(MAILTO).get("https://api.crossref.org/works/10.1%2Fx", {})
    with pytest.raises(Blocked):
        crossref_client(MAILTO).get("https://api.crossref.org/works", {"query.bibliographic": "x"})
    assert len(calls) == 1


def test_openalex_403_is_an_ordinary_failure(monkeypatch):
    def urlopen(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 403, "x", {}, None)

    monkeypatch.setattr(http.urllib.request, "urlopen", urlopen)
    with pytest.raises(http.NetworkError) as err:
        openalex_client(KEY).get("https://api.openalex.org/works", {"filter": "doi:10.1/x"})
    assert not isinstance(err.value, Blocked) and err.value.status == 403


def test_resolve_strings_stops_on_a_block_and_caches_nothing(tmp_path):
    class BlockedCrossref(FakeCrossref):
        def get(self, url, params):
            self.calls.append(url)
            raise Blocked("HTTP 403 from crossref")

    conn = open_cache(tmp_path / "cr.sqlite", CROSSREF_SCHEMA, "strings")
    fake = BlockedCrossref()
    stats = cr_mod.resolve_strings(fake, ["A, B. (2020) x.", "C, D. (2021) y."], conn, T0)
    assert stats.stopped and "403" in stats.stopped and len(fake.calls) == 1
    assert conn.execute("SELECT COUNT(*) FROM strings").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM failed").fetchone()[0] == 0


def test_fetch_lists_stops_when_the_budget_runs_low(tmp_path):
    class Spent(FakeOpenAlex):
        def get(self, url, params):
            raise BudgetExhausted("OpenAlex daily budget below 10%", "3600")

    conn = open_cache(tmp_path / "oa.sqlite", OPENALEX_SCHEMA, "works")
    due = [{"item_key": f"K{i}", "doi": f"10.1/{i}", "version": 1} for i in range(120)]
    stats = oa_mod.fetch_lists(Spent(), due, conn, T0)
    assert stats.stopped and "budget" in stats.stopped and stats.fetched == 0
    assert conn.execute("SELECT COUNT(*) FROM works").fetchone()[0] == 0


# References: concurrent results identical to sequential

class _Threaded:
    """Wraps a fake with an in-flight cap, so the refs loops run it on threads."""

    def __init__(self, fake, in_flight: int) -> None:
        self.fake, self.in_flight = fake, in_flight
        self._lock = threading.Lock()

    def get(self, url, params):
        time.sleep(0.001)          # lets threads interleave
        with self._lock:           # the fakes' call lists are not meant for threads
            return self.fake.get(url, params)


def _dump(conn, table: str, cols: str) -> list:
    return [tuple(r) for r in conn.execute(f"SELECT {cols} FROM {table} ORDER BY 1")]


def test_fetch_lists_concurrent_equals_sequential(tmp_path):
    works = {f"10.1/{i}": (f"W{i}", [f"W{i + 1}"]) for i in range(0, 230, 3)}
    due = [{"item_key": f"K{i:03d}", "doi": f"10.1/{i}", "version": 1} for i in range(230)]
    out = []
    for name, client in (("seq", FakeOpenAlex(works)), ("par", _Threaded(FakeOpenAlex(works), 4))):
        conn = open_cache(tmp_path / f"{name}.sqlite", OPENALEX_SCHEMA, "works")
        stats = oa_mod.fetch_lists(client, due, conn, T0)
        out.append((stats, _dump(conn, "works", "item_key, doi, work_id, referenced_works, has_list, is_retracted")))
    assert out[0] == out[1] and out[0][0].fetched == 230


def test_resolve_strings_concurrent_equals_sequential(tmp_path):
    strings = [f"Smith, J. ({2000 + i % 20}) Title number {i}. J. Chrom. {i}, {i * 10}." for i in range(60)]
    strings += ["Lee, K. (2019) doi:10.5555/printed-1"]

    def fake():
        f = FakeCrossref()
        for i, s in enumerate(strings[:-1]):
            if i % 2:
                f.by_query[s] = message(f"10.9/{i}", "Smith", 2000 + i % 20, volume=str(i), page=str(i * 10))
        f.by_doi["10.5555/printed-1"] = message("10.5555/printed-1", "Lee", 2019)
        return f

    out = []
    for name, client in (("seq", fake()), ("par", _Threaded(fake(), 3))):
        conn = open_cache(tmp_path / f"{name}.sqlite", CROSSREF_SCHEMA, "strings")
        stats = cr_mod.resolve_strings(client, strings, conn, T0)
        out.append((stats, _dump(conn, "strings", "ref_hash, status, doi, rule, reason, checks, cr_doi")))
    assert out[0] == out[1] and out[0][0].matched >= 30


def test_prefetch_wastes_at_most_one_window_on_a_stop():
    calls: List[int] = []
    lock = threading.Lock()

    def fn(i):
        with lock:
            calls.append(i)
        return i

    pre = Prefetch(fn, list(range(100)), 4)
    assert [pre[i] for i in range(5)] == [0, 1, 2, 3, 4]
    assert sorted(calls) == list(range(8))


# POST and the Semantic Scholar client

S2_KEY = "s2_SECRET_KEY_456"
S2_URL = "https://api.semanticscholar.org/graph/v1/paper/batch"


def _fresh_s2_host():
    # The host registry is process-wide: reset the lane so an earlier 429 test cannot slow this one.
    from zotwise.net.services import s2_client
    client = s2_client(S2_KEY)
    client.host.__init__(SEMANTIC_SCHOLAR)
    return client


def test_post_sends_the_json_body_and_content_type(monkeypatch):
    seen: List[urllib.request.Request] = []
    monkeypatch.setattr(http.urllib.request, "urlopen",
                        lambda request, timeout: seen.append(request) or _Resp(b'[{"paperId": "p1"}, null]'))
    client = _fresh_s2_host()
    body = client.post(S2_URL, {"fields": "paperId"}, {"ids": ["DOI:10.1/a", "DOI:10.1/b"]})
    assert body == [{"paperId": "p1"}, None]
    r = seen[0]
    assert r.get_method() == "POST"
    assert json.loads(r.data) == {"ids": ["DOI:10.1/a", "DOI:10.1/b"]}
    assert r.get_header("Content-type") == "application/json"
    assert r.full_url == S2_URL + "?fields=paperId"


def test_get_is_unchanged_by_post(monkeypatch):
    seen: List[urllib.request.Request] = []
    monkeypatch.setattr(http.urllib.request, "urlopen",
                        lambda request, timeout: seen.append(request) or _Resp(b"{}"))
    crossref_client(MAILTO).get("https://api.crossref.org/works/10.1%2Fx", {})
    r = seen[0]
    assert r.get_method() == "GET" and r.data is None and r.get_header("Content-type") is None


def test_post_retries_a_5xx(monkeypatch):
    answers: list = [503, [None]]

    def urlopen(request, timeout):
        a = answers.pop(0)
        if isinstance(a, int):
            raise urllib.error.HTTPError(request.full_url, a, "x", {}, None)
        return _Resp(json.dumps(a).encode())

    monkeypatch.setattr(http.urllib.request, "urlopen", urlopen)
    client = _fresh_s2_host()
    sleeps: List[float] = []
    client.sleep = sleeps.append
    assert client.post(S2_URL, {}, {"ids": ["DOI:10.1/a"]}) == [None]
    assert sleeps == [1.0]


def test_post_429_waits_and_halves_then_recovers(monkeypatch):
    answers: list = [429, {"recommendedPapers": []}]

    def urlopen(request, timeout):
        a = answers.pop(0)
        if isinstance(a, int):
            raise urllib.error.HTTPError(request.full_url, a, "x", {"Retry-After": "3"}, None)
        return _Resp(json.dumps(a).encode())

    monkeypatch.setattr(http.urllib.request, "urlopen", urlopen)
    client = _fresh_s2_host()
    sleeps: List[float] = []
    client.sleep = sleeps.append
    assert client.post(S2_URL, {}, {}) == {"recommendedPapers": []}
    assert sleeps == [3.0]
    assert {n: lim.rate for n, lim in client.host.limiters.items()} == {"all": 0.5}
    client.host.__init__(SEMANTIC_SCHOLAR)


@pytest.mark.parametrize("answer", [200, 500, 400])
def test_s2_key_in_header_never_in_url_logs_or_errors(monkeypatch, caplog, answer):
    seen: List[urllib.request.Request] = []

    def urlopen(request, timeout):
        seen.append(request)
        if answer != 200:
            raise urllib.error.HTTPError(request.full_url, answer, "x", {"Retry-After": "9999"}, None)
        return _Resp(b"{}")

    monkeypatch.setattr(http.urllib.request, "urlopen", urlopen)
    client = _fresh_s2_host()
    client.sleep = lambda s: None
    with caplog.at_level(logging.DEBUG):
        try:
            client.post(S2_URL, {"fields": "paperId"}, {"ids": ["DOI:10.1/a"]})
        except http.NetworkError as exc:
            assert S2_KEY not in str(exc)
    assert seen and all(r.get_header("X-api-key") == S2_KEY for r in seen)
    for r in seen:
        assert S2_KEY not in urllib.parse.unquote(r.full_url) and "mailto" not in r.full_url
        assert S2_KEY not in r.data.decode()
    assert S2_KEY not in caplog.text


def test_s2_without_a_key_sends_no_key_header():
    from zotwise.net.services import s2_client
    client = s2_client(None)
    assert client.host.profile is SEMANTIC_SCHOLAR
    assert "x-api-key" not in {k.lower() for k in client.headers}
    assert s2_client("").headers == {"User-Agent": "zotwise/1.0"}


def test_arxiv_user_agent_carries_the_arxiv_contact(tmp_path):
    from zotwise.config import load_config
    from zotwise.net.services import arxiv_client
    # arXiv gets arxiv_mailto, its own key, and never crossref_mailto, which goes to Crossref only.
    path = tmp_path / "config.toml"
    path.write_text(f'vault_root = "v"\ndata_dir = "d"\ncrossref_mailto = "crossref-{MAILTO}"\n'
                    f'arxiv_mailto = "{MAILTO}"\n')
    cfg = load_config(path)
    assert arxiv_client(cfg.arxiv_mailto).headers == {"User-Agent": f"zotwise/1.0 (mailto:{MAILTO})"}
    # Empty sends no address at all, the bare User-Agent.
    path.write_text(f'vault_root = "v"\ndata_dir = "d"\ncrossref_mailto = "crossref-{MAILTO}"\n')
    assert arxiv_client(load_config(path).arxiv_mailto).headers == {"User-Agent": "zotwise/1.0"}
    assert arxiv_client(None).headers == {"User-Agent": "zotwise/1.0"}


def test_arxiv_backs_off_longer_on_503(monkeypatch):
    from zotwise.net.services import ARXIV_API_URL, arxiv_client
    answers: list = [503, 503, b"<feed/>"]

    def urlopen(request, timeout):
        a = answers.pop(0)
        if isinstance(a, int):
            raise urllib.error.HTTPError(request.full_url, a, "x", {}, None)
        return _Resp(a)

    monkeypatch.setattr(http.urllib.request, "urlopen", urlopen)
    client = arxiv_client(MAILTO)
    sleeps: List[float] = []
    client.sleep = sleeps.append
    client.host.limiters = {k: RateLimiter(1000.0) for k in client.host.limiters}
    assert client.get_text(ARXIV_API_URL, {"id_list": "2105.12873"}) == "<feed/>"
    assert sleeps == [5.0, 10.0]


def test_a_list_429_leaves_the_single_lane_alone(monkeypatch):
    answers: list = [429, {"message": {"items": []}}]

    def urlopen(request, timeout):
        a = answers.pop(0)
        if isinstance(a, int):
            raise urllib.error.HTTPError(request.full_url, a, "x", {}, None)
        return _Resp(json.dumps(a).encode())

    monkeypatch.setattr(http.urllib.request, "urlopen", urlopen)
    client = crossref_client(MAILTO)
    client.host.__init__(CROSSREF_POLITE)
    client.sleep = lambda s: None
    client.get("https://api.crossref.org/works", {"query.bibliographic": "a title"})
    rates = {n: lim.rate for n, lim in client.host.limiters.items()}
    assert rates == {"single": 5.0, "list": 0.25}


def test_halving_stops_at_an_eighth_of_the_start_rate():
    limiter = RateLimiter(8.0, clock=lambda: 0.0, sleep=lambda s: None)
    for _ in range(10):
        limiter.halve()
    assert limiter.rate == 1.0


def test_a_url_that_cannot_be_sent_is_refused_at_once_without_retries_or_the_query(monkeypatch):
    import http.client as hc
    calls = []

    def urlopen(request, timeout):
        calls.append(request.full_url)
        raise hc.InvalidURL(f"URL can't contain control characters. {request.full_url!r}")

    monkeypatch.setattr(http.urllib.request, "urlopen", urlopen)
    with pytest.raises(http.NetworkError) as err:
        crossref_client("someone@example.org").get("https://api.crossref.org/works/a b", {})
    assert len(calls) == 1 and not err.value.outage
    assert "example.org" not in str(err.value) and "/works/a b" in str(err.value)

    def urlopen_unicode(request, timeout):
        calls.append(request.full_url)
        "ê".encode("ascii")

    monkeypatch.setattr(http.urllib.request, "urlopen", urlopen_unicode)
    with pytest.raises(http.NetworkError) as err:
        crossref_client("someone@example.org").get("https://api.crossref.org/works/10.1/ê", {})
    assert len(calls) == 2 and not err.value.outage


def test_no_caller_hands_the_crossref_address_to_arxiv() -> None:
    # arXiv's User-Agent takes arxiv_mailto; crossref_mailto goes to Crossref only.
    import re as _re
    from pathlib import Path as _Path
    src = _Path(__file__).resolve().parents[1] / "src" / "zotwise"
    bad = _re.compile(r"more_clients\([^)]*\)?[^)]*crossref_mailto|contact=cfg\.crossref_mailto")
    hits = [str(p) for p in src.rglob("*.py") if bad.search(p.read_text(encoding="utf-8"))]
    assert hits == []


def test_every_arxiv_client_the_discovery_steps_build_gets_the_arxiv_address(tmp_path, monkeypatch) -> None:
    # Two distinct addresses, so a caller that hands arXiv the Crossref one shows, whatever shape its call takes.
    from pathlib import Path as _Path

    from zotwise.config import Config
    from zotwise.discovery import command as disc_command
    from zotwise.discovery import preprints
    from zotwise.discovery.alerts import matching
    from zotwise.net import services
    cfg = Config(vault_root=_Path(tmp_path / "vault"), data_dir=_Path(tmp_path / "data"),
                 crossref_mailto="crossref@example.org", arxiv_mailto="arxiv@example.org",
                 scholar_imap_user="alerts@example.org")
    seen: List[object] = []

    def recording(contact=None):
        seen.append(contact)
        return services.arxiv_client(contact)
    monkeypatch.setattr(matching, "arxiv_client", recording)
    monkeypatch.setattr(disc_command, "arxiv_client", recording)
    disc_command._alert_source(cfg)          # the alert resolver
    disc_command.check_probes(cfg)           # the dry run's reachability probe
    preprints.finder_for(cfg)                # the preprint catch-up
    engine = disc_command._seed_feeds(cfg).engine     # the findpapers feeds
    assert len(seen) == 3 and set(seen) == {"arxiv@example.org"}
    assert engine.contact == "arxiv@example.org"
