"""OpenAlex reference lists, the Crossref cache, the library join, when it runs and the signals, against fake
clients. No test touches the network."""

import io
import json
import sqlite3
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from zotwise.config import Config
from zotwise.net import http as client_mod
from zotwise.refs.client import NetworkError
from zotwise.refs.crossref import string_hash
from zotwise.refs.graph import build_rows, load_view, Work
from zotwise.refs.run import Clients, plan, resolve, signal, status

from conftest import zotero_item
from refs_fakes import FakeCrossref, FakeOpenAlex, http_client, message

T0 = datetime(2026, 10, 14, tzinfo=timezone.utc)
ACS = ("Varnley, C. L.; Osk, E. Y. Formation of Ligand Patches on Invented Chromatographic Surfaces. "
       "Langmuir 2019, 35, 16770–16779.")
OUTSIDE = "Harlow, J.; Pemberly, R. M. Development and testing of an invented resin model. J. Comput. Chem. 2004, 25, 1157."
MISS = "Nobody, X. A paper that does not exist. J. Nowhere 1999, 1, 1."


def _item(key: str, doi=None, version: int = 1, last: str = "Author", year: int = 2010) -> dict:
    return zotero_item(key, f"{key} title", [("A.", last)], year, doi=doi.lower() if doi else None, version=version)


@pytest.fixture()
def env(tmp_path: Path):
    return make_env(tmp_path)


def make_env(tmp_path: Path):
    """A config and a corpus folder; shared with tests/test_refs_audit.py."""
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data")
    out = tmp_path / "data" / "out" / "0.5.2"
    out.mkdir(parents=True)
    return cfg, out


def _paper(out: Path, key: str, *cites) -> Path:
    path = out / f"{key}.json"
    path.write_text(json.dumps({"key_citations": [
        {"ref_marker": str(i + 1), "reference_string": text, "relation": relation}
        for i, (text, relation) in enumerate(cites)]}))
    return path


def _crossref_ready() -> FakeCrossref:
    cr = FakeCrossref()
    cr.by_query[ACS] = message("10.5555/LA1", "Varnley", 2019, "Formation of ligand patches on invented "
                               "chromatographic surfaces", "35", "16770-16779")
    cr.by_query[OUTSIDE] = message("10.5555/jcc.test.0001", "Harlow", 2004, "Development and testing of an invented "
                                   "resin model", "25", "1157-1174")
    cr.by_query[MISS] = message("10.9/other", "Somebody", 1999, "Unrelated", "2", "3")
    return cr


# 2a OpenAlex.

def test_openalex_batches_of_50_selecting_only_needed_fields(env):
    cfg, out = env
    items = [_item(f"K{n:04d}", f"10.1/{n}") for n in range(120)] + [_item("NODOI")]
    oa = FakeOpenAlex({f"10.1/{n}": (f"W{n}", []) for n in range(120)})
    resolve(cfg, items, [], Clients(FakeCrossref(), oa), now=T0)
    assert [len(c["filter"].split("|")) for c in oa.calls] == [50, 50, 20]
    assert {c["select"] for c in oa.calls} == {"id,doi,referenced_works,is_retracted"}
    assert all("NODOI" not in c["filter"] for c in oa.calls)


def test_partial_coverage_unknown_doi_and_empty_list_cached_without_list(env):
    cfg, out = env
    items = [_item("A", "10.1/a"), _item("B", "10.1/b"), _item("C", "10.1/c"), _item("D")]
    oa = FakeOpenAlex({"10.1/a": ("WA", ["WB"]), "10.1/b": ("WB", [])})
    resolve(cfg, items, [], Clients(FakeCrossref(), oa), now=T0)
    cov = status(cfg, items, [])["coverage"]
    assert cov == {"library": 4, "no_doi": 1, "with_list": 1, "without_list": 2, "not_in_openalex": 1,
                   "not_fetched": 0, "flag_known": 2}


def test_openalex_refetch_on_doi_change_or_after_180_days_only(env):
    cfg, out = env
    items = [_item("A", "10.1/a"), _item("B", "10.1/b")]
    oa = FakeOpenAlex({"10.1/a": ("WA", []), "10.1/b": ("WB", []), "10.1/a2": ("WA2", [])})
    clients = Clients(FakeCrossref(), oa)
    resolve(cfg, items, [], clients, now=T0)
    resolve(cfg, items, [], clients, now=T0 + timedelta(days=179))
    assert len(oa.calls) == 1
    # A Zotero edit that leaves the DOI alone (a tag, a note) bumps the version but fetches nothing.
    resolve(cfg, [_item("A", "10.1/a", version=2), items[1]], [], clients, now=T0 + timedelta(days=179))
    assert len(oa.calls) == 1
    resolve(cfg, [_item("A", "10.1/a2", version=3), items[1]], [], clients, now=T0 + timedelta(days=179))
    assert oa.calls[-1]["filter"] == "doi:10.1/a2"
    resolve(cfg, items, [], clients, now=T0 + timedelta(days=181))
    assert "10.1/b" in oa.calls[-1]["filter"]


def test_openalex_failed_fetch_not_cached_and_retried(env):
    cfg, out = env
    items = [_item("A", "10.1/a")]
    oa = FakeOpenAlex({"10.1/a": ("WA", [])})
    oa.down = True
    summary = resolve(cfg, items, [], Clients(FakeCrossref(), oa), now=T0)
    assert summary.openalex.failed == 1 and status(cfg, items, [])["coverage"]["not_fetched"] == 1
    oa.down = False
    resolve(cfg, items, [], Clients(FakeCrossref(), oa), now=T0)
    assert status(cfg, items, [])["coverage"]["not_fetched"] == 0


# 3 Crossref cache.

def test_matched_never_requeried_unmatched_retried_after_90_days(env):
    cfg, out = env
    paths = [_paper(out, "P1", (ACS, "method_borrowed"), (MISS, "background"))]
    cr = _crossref_ready()
    clients = Clients(cr, FakeOpenAlex())
    resolve(cfg, [], paths, clients, now=T0)
    assert cr.calls == [ACS, MISS]
    resolve(cfg, [], paths, clients, now=T0 + timedelta(days=89))
    assert cr.calls == [ACS, MISS]
    resolve(cfg, [], paths, clients, now=T0 + timedelta(days=400))
    assert cr.calls == [ACS, MISS, MISS]


def test_outage_leaves_strings_uncached_and_stops_after_three(env):
    cfg, out = env
    texts = [f"Author{n}, A. Title {n}. J. X 2001, 1, {n}." for n in range(6)]
    paths = [_paper(out, "P1", *[(t, "background") for t in texts])]
    cr = _crossref_ready()
    cr.down = True
    summary = resolve(cfg, [], paths, Clients(cr, FakeOpenAlex()), now=T0)
    assert summary.crossref.failed == 3 and summary.crossref.stopped
    assert status(cfg, [], paths)["key_citations"]["pending"] == 6
    assert plan(cfg, [], paths, now=T0)["strings_due"] == 6


def test_evidence_stored_per_string(env):
    cfg, out = env
    paths = [_paper(out, "P1", (ACS, "method_borrowed"), (MISS, "background"))]
    resolve(cfg, [], paths, Clients(_crossref_ready(), FakeOpenAlex()), now=T0)
    conn = sqlite3.connect(cfg.refs_dir / "crossref_cache.sqlite")
    rows = {r[0]: r[1:] for r in conn.execute("SELECT reference_string, status, doi, rule, score, reason, checks, "
                                              "queried_at FROM strings")}
    status_, doi, rule, score, reason, checks, when = rows[ACS]
    assert (status_, doi, rule, score, reason) == ("matched", "10.5555/la1", "bibliographic", 70.0, None)
    assert json.loads(checks)["volume_page"]["ok"] and when == T0.isoformat()
    assert rows[MISS][0] == "unmatched" and rows[MISS][1] is None and rows[MISS][4] == "surname"


def test_printed_doi_rejected_when_surname_disagrees(env):
    cfg, out = env
    text = "Smith, J. Some title. J. X 2001, 1, 2. doi:10.5555/printed."
    paths = [_paper(out, "P1", (text, "background"))]
    cr = FakeCrossref()
    cr.by_doi["10.5555/printed"] = message("10.5555/printed", "Jones", 2001, "Some title", "1", "2")
    resolve(cfg, [], paths, Clients(cr, FakeOpenAlex()), now=T0)
    assert cr.calls == ["doi:10.5555/printed"]   # looked up by DOI, never searched afterwards
    assert status(cfg, [], paths)["key_citations"]["unmatched"] == 1


def test_unmatched_under_older_rule_version_requeried_once_matched_never(env):
    cfg, out = env
    paths = [_paper(out, "P1", (ACS, "method_borrowed"), (MISS, "background"))]
    cr = _crossref_ready()
    clients = Clients(cr, FakeOpenAlex())
    resolve(cfg, [], paths, clients, now=T0)
    # Simulate an unmatched verdict from the first run's rules: no rule version recorded. (A match from
    # then is re-checked once instead; tests/test_refs_audit.py.)
    conn = sqlite3.connect(cfg.refs_dir / "crossref_cache.sqlite")
    conn.execute("UPDATE strings SET rule_version = NULL WHERE status = 'unmatched'")
    conn.commit()
    conn.close()
    assert plan(cfg, [], paths, now=T0 + timedelta(days=1))["strings_due"] == 1
    resolve(cfg, [], paths, clients, now=T0 + timedelta(days=1))
    assert cr.calls == [ACS, MISS, MISS]
    resolve(cfg, [], paths, clients, now=T0 + timedelta(days=2))
    assert cr.calls == [ACS, MISS, MISS]


def test_cache_from_before_rule_versions_gains_columns_and_is_due(env):
    cfg, out = env
    paths = [_paper(out, "P1", (MISS, "background"))]
    cfg.refs_dir.mkdir(parents=True)
    old = sqlite3.connect(cfg.refs_dir / "crossref_cache.sqlite")
    old.execute("CREATE TABLE strings (ref_hash TEXT PRIMARY KEY, reference_string TEXT, status TEXT, doi TEXT, "
                "rule TEXT, score REAL, reason TEXT, checks TEXT, cr_doi TEXT, cr_title TEXT, cr_family TEXT, "
                "cr_year INTEGER, cr_volume TEXT, cr_page TEXT, queried_at TEXT)")
    old.execute("INSERT INTO strings (ref_hash, reference_string, status, queried_at) VALUES (?, ?, 'unmatched', ?)",
                (string_hash(MISS), MISS, T0.isoformat()))
    old.commit()
    old.close()
    assert plan(cfg, [], paths, now=T0)["strings_due"] == 1     # read-only, old schema
    cr = _crossref_ready()
    resolve(cfg, [], paths, Clients(cr, FakeOpenAlex()), now=T0)
    assert cr.calls == [MISS]
    conn = sqlite3.connect(cfg.refs_dir / "crossref_cache.sqlite")
    assert conn.execute("SELECT rule_version FROM strings").fetchone()[0] == 3


def test_article_number_match_through_resolve(env):
    cfg, out = env
    text = "Orl, H.; Venn, Y. Title words. Phys. Rev. Lett. 2006, 88, 120345."
    paths = [_paper(out, "P1", (text, "background"))]
    cr = FakeCrossref()
    hit = message("10.5555/PhysRevLett.88.120345", "Orl", 2006, "Something else", "88")
    hit["article-number"] = "120345"
    cr.by_query[text] = hit
    resolve(cfg, [], paths, Clients(cr, FakeOpenAlex()), now=T0)
    conn = sqlite3.connect(cfg.refs_dir / "crossref_cache.sqlite")
    assert conn.execute("SELECT status, cr_page, cr_article FROM strings").fetchone() == ("matched", None, "120345")


# 4 Library join and edges.

def test_exact_doi_join_only_and_rows_by_layer(env):
    cfg, out = env
    items = [_item("P1", "10.1/p1"), _item("CITED", "10.5555/LA1"), _item("NEAR", "10.5555/la10"), _item("NODOI")]
    paths = [_paper(out, "P1", (ACS, "method_borrowed"), (OUTSIDE, "background"))]
    oa = FakeOpenAlex({"10.1/p1": ("W1", ["WC", "WN"]), "10.5555/la1": ("WC", []), "10.5555/la10": ("WN", [])})
    resolve(cfg, items, paths, Clients(_crossref_ready(), oa), now=T0)
    conn = sqlite3.connect(cfg.state_path)
    rows = conn.execute("SELECT citing_key, cited_key, doi, in_openalex, key_citation, relations FROM citations "
                        "ORDER BY cited_key").fetchall()
    assert rows == [("P1", None, "10.5555/jcc.test.0001", 0, 1, '["background"]'),
                    ("P1", "CITED", "10.5555/la1", 1, 1, '["method_borrowed"]'),
                    ("P1", "NEAR", "10.5555/la10", 1, 0, "[]")]
    edges = status(cfg, items, paths)["edges"]
    assert edges == {"openalex_only": 1, "key_only": 0, "both": 1, "outside_library_dois": 1}


def test_key_only_edge_and_no_self_citation():
    items = [_item("A", "10.1/a"), _item("B", "10.1/b")]
    cites = {"A": [{"ref_marker": "1", "reference_string": "x", "relation": "contrasts"},
                   {"ref_marker": "2", "reference_string": "self", "relation": "background"}]}
    rows = build_rows(items, cites, {"A": Work("WA", ("WA",), True)},
                      {string_hash("x"): "10.1/b", string_hash("self"): "10.1/a"})
    assert [(r["citing_key"], r["cited_key"], r["in_openalex"], r["key_citation"]) for r in rows] == [("A", "B", 0, 1)]


def test_own_doi_gets_no_link_even_when_a_duplicate_item_shares_it():
    items = [_item("A", "10.1/a"), _item("A2", "10.1/a"), _item("B", "10.1/b")]
    cites = {"A": [{"ref_marker": "1", "reference_string": "self", "relation": "background"},
                   {"ref_marker": "2", "reference_string": "x", "relation": "contrasts"}]}
    rows = build_rows(items, cites, {}, {string_hash("self"): "10.1/a", string_hash("x"): "10.1/b"})
    assert [(r["citing_key"], r["cited_key"], r["ref_hashes"]) for r in rows] == [("A", "B", [string_hash("x")])]


def test_view_absent_before_any_resolution(env):
    cfg, out = env
    assert load_view(cfg.state_path, cfg.refs_dir) is None


# 6 Signal.

def test_signal_needs_five_citations_and_forty_percent_unmatched():
    def cites(n):
        return [{"reference_string": f"s{i}"} for i in range(n)]
    status_of = {string_hash(f"s{i}"): "unmatched" for i in range(2)}
    # B: 50% but only 4 citations; C: 6 citations but 33%.
    assert signal({"A": cites(5), "B": cites(4), "C": cites(6)}, status_of) == [
        {"item_key": "A", "unmatched": 2, "total": 5}]


# The HTTP client itself, with urlopen replaced.

class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _client(monkeypatch, answers):
    sleeps, urls = [], []

    def urlopen(request, timeout):
        urls.append(request.full_url)
        answer = answers.pop(0)
        if isinstance(answer, int):
            raise urllib.error.HTTPError(request.full_url, answer, "x", {}, None)
        return _Resp(json.dumps(answer).encode())

    monkeypatch.setattr(client_mod.urllib.request, "urlopen", urlopen)
    return http_client({"User-Agent": "t"}, {"mailto": "m"}, sleeps.append), sleeps, urls


def test_client_backs_off_on_429_and_5xx_then_answers(monkeypatch):
    client, sleeps, urls = _client(monkeypatch, [429, 503, {"ok": 1}])
    assert client.get("https://api.crossref.org/works", {"q": "a b"}) == {"ok": 1}
    assert sleeps == [1.0, 2.0] and urls[0].endswith("?q=a+b&mailto=m")


def test_client_404_is_none_and_exhausted_retries_raise(monkeypatch):
    client, _, _ = _client(monkeypatch, [404])
    assert client.get("https://x/u", {}) is None
    client, sleeps, _ = _client(monkeypatch, [500] * 5)
    with pytest.raises(NetworkError):
        client.get("https://x/u", {})
    assert sleeps == [1.0, 2.0, 4.0, 8.0]


def test_refs_command_imports_first_without_a_cycle(monkeypatch):
    """`zotwise refs` imports refs.command before anything in ingest; the CLI died on a cycle once."""
    import importlib
    import sys
    for name in [m for m in sys.modules if m.startswith(("zotwise.refs", "zotwise.ingest"))]:
        monkeypatch.delitem(sys.modules, name)
    importlib.import_module("zotwise.refs.command")


def test_client_retries_a_mid_read_failure(monkeypatch):
    import http.client
    client, sleeps, _ = _client(monkeypatch, [{"ok": 1}])

    class Broken(_Resp):
        def read(self, *a):
            raise http.client.IncompleteRead(b"")

    answers = [Broken(b""), _Resp(b'{"ok": 2}')]
    monkeypatch.setattr(client_mod.urllib.request, "urlopen", lambda request, timeout: answers.pop(0))
    assert client.get("https://x/u", {}) == {"ok": 2} and sleeps == [1.0]


def test_openalex_duplicate_works_keep_the_one_with_references(env):
    cfg, out = env

    class Dup(FakeOpenAlex):
        def get(self, url, params):
            body = super().get(url, params)
            body["results"].append({"id": "https://openalex.org/WDUP", "doi": "https://doi.org/10.1/a",
                                    "referenced_works": []})
            return body

    oa = Dup({"10.1/a": ("WA", ["WX"])})
    resolve(cfg, [_item("A", "10.1/a")], [], Clients(FakeCrossref(), oa), now=T0)
    assert status(cfg, [_item("A", "10.1/a")], [])["coverage"]["with_list"] == 1
    assert oa.calls[0]["per-page"] == "200"
