"""Reference resolution fixes from a code audit: R1 surname joining, R3 record types, the one-time re-check of
matches, R2 outage counting,
R4 batch splitting, R5 the Retry-After cap, R6 non-object bodies, R7 list 404s, R8 paging."""

import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

import pytest

from zotwise.refs.cache import CROSSREF_NAME, CROSSREF_SCHEMA, open_cache
from zotwise.refs.client import OPENALEX_API, NetworkError
from zotwise.refs.crossref import MATCHED, _row, _store
from zotwise.refs.match import BIBLIOGRAPHIC, check, string_surname_ok, work_from_message
from zotwise.refs.run import Clients, resolve, status

from refs_fakes import FakeCrossref, FakeOpenAlex, http_client, message
from test_refs_resolve import ACS, T0, _client, _crossref_ready, _item, _paper, make_env


@pytest.fixture()
def env(tmp_path: Path):
    return make_env(tmp_path)


# R1: leading tokens join only across name particles, never with an initial.

@pytest.mark.parametrize("text, family, ok", [
    ("Li, N. Title. 2010.", "Lin", False),
    ("Lee, S. Title. 2010.", "Lees", False),
    ("Ma, I. Title. 2010.", "Mai", False),
    ("Li N, Wang X. Title. 2010.", "Lin", False),
    ("Li, N. Title. 2010.", "Li", True),
    ("van der Brakel, J. D. On continuity. 1873.", "van der Brakel", True),
    ("de la Cruz, M. Title. 2001.", "de la Cruz", True),
    ("De Vries, H. Title. 2001.", "de Vries", True),
])
def test_surname_joins_only_across_particles(text, family, ok):
    assert string_surname_ok(text, family) is ok


# R3: a preprint or an update notice is never accepted.

def _hit(kind: str, update: bool = False) -> Dict[str, Any]:
    msg = message("10.1/x", "Varnley", 2019, "Formation of ligand patches on invented chromatographic surfaces",
                  "35", "16770-16779")
    msg["type"] = kind
    if update:
        msg["update-to"] = [{"DOI": "10.1/orig", "type": "correction"}]
    return msg


@pytest.mark.parametrize("kind, update, ok", [("journal-article", False, True), ("posted-content", False, False),
                                              ("journal-article", True, False)])
def test_preprints_and_update_notices_rejected(kind, update, ok):
    verdict = check(ACS, work_from_message(_hit(kind, update)), BIBLIOGRAPHIC)
    assert verdict.accepted is ok and (ok or verdict.reason == "record_type")


def test_search_selects_type_and_update_to(env):
    cfg, out = env
    seen = []

    class Spy(FakeCrossref):
        def get(self, url, params):
            seen.append(params.get("select", ""))
            return super().get(url, params)

    resolve(cfg, [], [_paper(out, "P1", (ACS, "background"))], Clients(Spy(), FakeOpenAlex()), now=T0)
    assert "type" in seen[0].split(",") and "update-to" in seen[0].split(",")


# The one-time re-check of matches.

LI = "Li, N.; Wang, X. Salt tolerance of invented mixed-mode media. J. Chromatogr. A 2015, 1400, 1."
GOOD = "Harlow, J.; Pemberly, R. M. Development and testing of an invented resin model. J. Comput. Chem. 2004, 25, 1157."
PRE = "Tarvo, G. M. Preprint of a method. 2021."


def _matched_under_rule_2(cfg, out: Path) -> FakeCrossref:
    """A cache whose matches were made before the fix: one surname slip (Li taken for Lin), one preprint,
    one good match, all stored as the old code stored them: rule version 2 and no record type."""
    hits = {LI: message("10.1/lin", "Lin", 2015, "Salt tolerance of invented mixed-mode media", "1400", "1-9"),
            GOOD: message("10.5555/jcc.test.0001", "Harlow", 2004, "Development and testing of an invented "
                          "resin model", "25", "1157-1174"),
            PRE: message("10.5555/pre", "Tarvo", 2021, "Preprint of a method")}
    _paper(out, "P1", (LI, "background"), (GOOD, "method_borrowed"), (PRE, "background"))
    conn = open_cache(cfg.refs_dir / CROSSREF_NAME, CROSSREF_SCHEMA, "strings")
    for text, hit in hits.items():
        _store(conn, {**_row(text, MATCHED, BIBLIOGRAPHIC, work_from_message(hit), None, {}),
                      "rule_version": 2, "cr_type": None}, T0)
    conn.close()
    cr = FakeCrossref()
    cr.by_doi = {"10.1/lin": {**hits[LI], "type": "journal-article"},
                 "10.5555/jcc.test.0001": {**hits[GOOD], "type": "journal-article"},
                 "10.5555/pre": {**hits[PRE], "type": "posted-content"}}
    return cr


def _rows(cfg) -> Dict[str, sqlite3.Row]:
    conn = sqlite3.connect(cfg.refs_dir / "crossref_cache.sqlite")
    conn.row_factory = sqlite3.Row
    return {r["reference_string"]: r for r in conn.execute("SELECT * FROM strings")}


def test_recheck_demotes_failed_matches_once_and_keeps_the_record(env):
    cfg, out = env
    cr = _matched_under_rule_2(cfg, out)
    assert {r["status"] for r in _rows(cfg).values()} == {"matched"}
    paths = sorted(out.glob("*.json"))
    summary = resolve(cfg, [], paths, Clients(cr, FakeOpenAlex()), now=T0 + timedelta(days=1))
    rows = _rows(cfg)
    assert rows[LI]["status"] == "unmatched" and rows[LI]["reason"] == "surname" and rows[LI]["cr_doi"] == "10.1/lin"
    assert rows[PRE]["status"] == "unmatched" and rows[PRE]["reason"] == "record_type"
    assert rows[GOOD]["status"] == "matched" and rows[GOOD]["cr_type"] == "journal-article"
    assert [d["reference_string"] for d in summary.recheck.demoted] == [LI, PRE]
    assert summary.recheck.demoted[1]["cr_doi"] == "10.5555/pre"
    # LI failed on the stored surname, so only the two survivors of that rule were re-queried for their type.
    assert sorted(cr.calls) == ["doi:10.5555/jcc.test.0001", "doi:10.5555/pre"]
    cr.calls.clear()
    resolve(cfg, [], paths, Clients(cr, FakeOpenAlex()), now=T0 + timedelta(days=2))
    assert cr.calls == []                                     # once only


def test_recheck_failure_keeps_the_match_for_the_next_run(env):
    cfg, out = env
    cr = _matched_under_rule_2(cfg, out)
    cr.down = True
    resolve(cfg, [], sorted(out.glob("*.json")), Clients(cr, FakeOpenAlex()), now=T0 + timedelta(days=1))
    assert _rows(cfg)[GOOD]["status"] == "matched" and _rows(cfg)[GOOD]["rule_version"] == 2


# R2: only transport errors, 429 and 5xx count toward an outage; other failures go last next run.

class Refusing(FakeCrossref):
    def __init__(self, bad):
        super().__init__()
        self.bad = set(bad)

    def get(self, url, params):
        if params.get("query.bibliographic") in self.bad:
            self.calls.append(params["query.bibliographic"])
            raise NetworkError("HTTP 400 from crossref", outage=False, status=400)
        return super().get(url, params)


def test_non_outage_failures_never_stop_the_run_and_go_last_next_time(env):
    cfg, out = env
    bad = [f"Bad{n}, A. Title {n}. J. X 2001, 1, {n}." for n in range(4)]
    paths = [_paper(out, "P1", *[(t, "background") for t in bad], (ACS, "background"))]
    cr = Refusing(bad)
    cr.by_query.update(_crossref_ready().by_query)
    summary = resolve(cfg, [], paths, Clients(cr, FakeOpenAlex()), now=T0)
    assert summary.crossref.stopped is None and summary.crossref.failed == 4 and summary.crossref.matched == 1
    cr.calls.clear()
    _paper(out, "P0", ("Fresh, A. Another title. J. X 2002, 2, 2.", "background"))
    resolve(cfg, [], sorted(out.glob("*.json")), Clients(cr, FakeOpenAlex()), now=T0 + timedelta(days=1))
    assert cr.calls[0].startswith("Fresh") and cr.calls[1:] == bad


# R4, R7, R8: OpenAlex batches.

class Strict(FakeOpenAlex):
    """Behaves as OpenAlex does with filter syntax: `,` or `|` inside a DOI breaks the filter (400);
    pages by `page` and `per-page` with `meta.count`; `missing_list` answers 404."""

    def __init__(self, works, page_size: int = 200, missing_list: bool = False):
        super().__init__(works)
        self.page_size = page_size
        self.missing_list = missing_list

    def get(self, url: str, params: Mapping[str, str]) -> Optional[Dict[str, Any]]:
        if url.startswith(f"{OPENALEX_API}/works/doi:"):
            self.calls.append({"single": url})
            doi = url[len(f"{OPENALEX_API}/works/doi:"):].replace("%2C", ",").replace("%7C", "|").replace("%2F", "/")
            if doi not in self.works:
                return None
            wid, refs = self.works[doi]
            return {"id": f"https://openalex.org/{wid}", "doi": f"https://doi.org/{doi}",
                    "referenced_works": [f"https://openalex.org/{w}" for w in refs], "is_retracted": False}
        if self.missing_list:
            self.calls.append(dict(params))
            return None
        raw = params["filter"][len("doi:"):]
        if any("," in d for d in raw.split("|")) or raw.count("|") >= len(self.works) + 5:
            self.calls.append(dict(params))
            raise NetworkError("HTTP 400 from openalex", outage=False, status=400)
        body = super().get(url, params)
        results = body["results"]
        page, per = int(params.get("page", 1)), min(int(params["per-page"]), self.page_size)
        return {"meta": {"count": len(results)}, "results": results[(page - 1) * per:page * per]}


def test_doi_with_a_comma_or_pipe_is_fetched_alone(env):
    cfg, out = env
    items = [_item("A", "10.1/a"), _item("B", "10.1/b,c"), _item("C", "10.1/c|d")]
    oa = Strict({"10.1/a": ("WA", []), "10.1/b,c": ("WB", ["WA"]), "10.1/c|d": ("WC", [])})
    summary = resolve(cfg, items, [], Clients(FakeCrossref(), oa), now=T0)
    assert summary.openalex.failed == 0 and summary.openalex.fetched == 3
    assert oa.calls[0]["filter"] == "doi:10.1/a"
    assert sorted(c["single"].rsplit(":", 1)[1] for c in oa.calls[1:]) == ["10.1%2Fb%2Cc", "10.1%2Fc%7Cd"]
    assert status(cfg, items, [])["coverage"]["with_list"] == 1


def test_a_400_on_a_batch_splits_it(env, monkeypatch):
    cfg, out = env
    items = [_item(f"K{n}", f"10.1/{n}") for n in range(8)]

    class FourHundred(Strict):
        def get(self, url, params):
            if "filter" in params and "10.1/5" in params["filter"].split("doi:")[1].split("|") \
                    and "|" in params["filter"]:
                self.calls.append(dict(params))
                raise NetworkError("HTTP 400 from openalex", outage=False, status=400)
            return super().get(url, params)

    oa = FourHundred({f"10.1/{n}": (f"W{n}", []) for n in range(8)})
    summary = resolve(cfg, items, [], Clients(FakeCrossref(), oa), now=T0)
    assert summary.openalex.fetched == 8 and summary.openalex.failed == 0 and summary.openalex.stopped is None


def test_list_404_is_a_failed_fetch_not_a_cached_absence(env):
    cfg, out = env
    items = [_item("A", "10.1/a")]
    summary = resolve(cfg, items, [], Clients(FakeCrossref(), Strict({}, missing_list=True)), now=T0)
    assert summary.openalex.failed == 1 and status(cfg, items, [])["coverage"]["not_fetched"] == 1


def test_results_are_paged_until_the_count(env, monkeypatch):
    cfg, out = env
    items = [_item(f"K{n}", f"10.1/{n}") for n in range(5)]
    oa = Strict({f"10.1/{n}": (f"W{n}", ["WX"]) for n in range(5)}, page_size=2)
    resolve(cfg, items, [], Clients(FakeCrossref(), oa), now=T0)
    assert [c.get("page") for c in oa.calls] == ["1", "2", "3"]
    assert status(cfg, items, [])["coverage"]["with_list"] == 5


# R5: Retry-After capped at 5 minutes. R6: a body that is not an object is a failure.

def test_long_retry_after_fails_instead_of_waiting(monkeypatch):
    import urllib.error
    from zotwise.net import http as client_mod

    def urlopen(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 429, "x", {"Retry-After": "86400"}, None)

    monkeypatch.setattr(client_mod.urllib.request, "urlopen", urlopen)
    sleeps = []
    client = http_client({}, {}, sleeps.append)
    with pytest.raises(NetworkError) as err:
        client.get("https://api.crossref.org/works", {})
    assert err.value.outage and all(s <= 300 for s in sleeps) and "Retry-After" in str(err.value)


def test_a_body_that_is_not_an_object_is_a_network_error(monkeypatch):
    client, _, _ = _client(monkeypatch, [[1, 2, 3]])
    with pytest.raises(NetworkError):
        client.get("https://api.crossref.org/works", {})

