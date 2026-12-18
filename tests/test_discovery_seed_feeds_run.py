"""citation, s2_similar and keyword in the weekly run."""

import json
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from zotwise.discovery import command
from zotwise.discovery import findpapers_feed as fpf
from zotwise.discovery.backfill import harvest as bh
from zotwise.discovery.feeds import BUILT
from zotwise.discovery.fit.data import FEATURES
from zotwise.discovery.fit.result import predict
from zotwise.discovery.pruning import FEED, units_by_candidate
from zotwise.discovery.store import open_store, store_path

from discovery_fakes import FakeWeb, openalex_page, openalex_work
from test_discovery_findpapers import FakeEngine, paper
from test_discovery_run import _crossref, _main, _no_waiting, _openalex, _setup  # noqa: F401

RECENT = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
SEEDED = [{"item_key": f"K{i}", "title": f"Seed paper {i}", "abstract": None, "doi": f"10.5/seed{i}",
           "first_author": {"last": "Doe"}, "date_added": RECENT, "item_type": "journalArticle"} for i in range(2)]
SEEDED.append({"item_key": "KOLD", "title": "Old addition", "abstract": None, "doi": "10.5/old",
               "first_author": {"last": "Roe"}, "date_added": "2020-01-01T00:00:00Z"})


def _oa(path, params):
    flt = params.get("filter", "")
    if flt.startswith("cites:"):
        w = openalex_work("W900", "10.8/citer")
        w["referenced_works"] = ["https://openalex.org/W1"]
        return openalex_page([w])
    if flt.startswith("doi:"):
        dois = flt[4:].split("|")
        return openalex_page([openalex_work(f"W{d[-1]}", d) for d in dois])
    return _openalex(path, params)


@pytest.fixture(autouse=True)
def agents(monkeypatch):
    """The arXiv User-Agent each run would set, recorded instead of installed on findpapers' real connector, which
    would keep it for every later test in the process."""
    seen = []
    monkeypatch.setattr(fpf, "arxiv_user_agent", lambda agent: seen.append(agent) or True)
    return seen


def _run(tmp_path, monkeypatch, eng, feeds="citation,s2_similar,keyword", argv=("--collect-only",)):
    web = FakeWeb({"api.crossref.org": _crossref, "api.openalex.org": _oa})
    cfg = _setup(tmp_path, monkeypatch, web, items=SEEDED)
    built = []
    monkeypatch.setattr(fpf, "engine", lambda key: built.append(key) or eng)
    code, text = _main(["run", *argv, "--feeds", feeds])
    return cfg, code, text, built


def test_order_after_s2_recs():
    assert BUILT[-4:] == ("s2_recs", "citation", "s2_similar", "keyword")


def test_a_dry_run_runs_the_three_with_one_engine(tmp_path, monkeypatch):
    eng = FakeEngine(papers=[paper(doi="10.7/similar")])
    cfg, code, text, built = _run(tmp_path, monkeypatch, eng)
    assert code == 0, text
    assert built == [None]           # one Engine for both feeds, no key in this config
    lines = text.splitlines()
    assert lines[0].endswith("feeds citation, s2_similar, keyword")
    assert ("citation: seeds 2 (2 first run, 0 without an OpenAlex ID skipped; 2 IDs looked up); "
            "1 citing works, 0 unattributed") in lines
    assert any(ln.startswith("s2_similar: seeds run 2, 0 already asked or without a title; 2 papers returned")
               for ln in lines)
    assert "keyword: queries run 0, 1 without a findpapers string; 0 papers returned" in lines
    assert [c[0] for c in eng.calls] == ["similar", "similar"]
    conn = open_store(store_path(cfg.data_dir))
    rows = sorted(tuple(r) for r in conn.execute(
        "SELECT g.feed, g.detail, c.doi FROM sightings g JOIN candidates c USING (cand_id)"))
    assert rows == [("citation", "10.5/seed1", "10.8/citer"), ("s2_similar", "10.5/seed0", "10.7/similar")]
    seeds = sorted(tuple(r) for r in conn.execute("SELECT feed, doi FROM findpapers_seeds"))
    assert seeds == [("citation", "10.5/seed0"), ("citation", "10.5/seed1"), ("s2_similar", "10.5/seed0"),
                     ("s2_similar", "10.5/seed1")]
    counts = json.loads(conn.execute("SELECT counts FROM runs").fetchone()[0])
    assert counts["citation"]["seeds"] == 2 and counts["s2_similar"]["run"] == 2 and counts["keyword"]["skipped"] == 1
    conn.close()


def test_the_key_reaches_the_engine_only(tmp_path, monkeypatch):
    web = FakeWeb({"api.crossref.org": _crossref, "api.openalex.org": _oa})
    cfg = _setup(tmp_path, monkeypatch, web, items=SEEDED)
    from dataclasses import replace
    monkeypatch.setattr(command, "load_config", lambda: replace(cfg, s2_api_key="s2-secret"))
    built = []
    monkeypatch.setattr(fpf, "engine", lambda key: built.append(key) or FakeEngine(papers=[]))
    code, text = _main(["run", "--collect-only", "--feeds", "s2_similar"])
    assert code == 0 and built == ["s2-secret"] and "s2-secret" not in text


def test_the_run_sets_the_arxiv_agent_with_the_arxiv_address(tmp_path, monkeypatch, agents):
    web = FakeWeb({"api.crossref.org": _crossref, "api.openalex.org": _oa})
    cfg = _setup(tmp_path, monkeypatch, web, items=SEEDED)
    from dataclasses import replace
    monkeypatch.setattr(command, "load_config", lambda: replace(cfg, arxiv_mailto="arxiv@example.org"))
    monkeypatch.setattr(fpf, "engine", lambda key: FakeEngine(papers=[]))
    code, text = _main(["run", "--collect-only", "--feeds", "s2_similar"])
    assert code == 0, text
    assert agents == ["zotwise/1.0 (mailto:arxiv@example.org)"]


def test_with_no_arxiv_address_the_agent_is_the_bare_zotwise_one(tmp_path, monkeypatch, agents):
    # arxiv_mailto unset (the test config sets none): the agent is zotwise's own, with no contact, and nothing else.
    from zotwise.net.services import USER_AGENT
    _, code, text, _ = _run(tmp_path, monkeypatch, FakeEngine(papers=[]), feeds="s2_similar")
    assert code == 0, text
    assert agents == [USER_AGENT] and "mailto" not in USER_AGENT


def test_s2_similar_asks_a_seed_once(tmp_path, monkeypatch):
    eng = FakeEngine(papers=[])
    _run(tmp_path, monkeypatch, eng, feeds="s2_similar")
    assert len(eng.calls) == 2
    code, text = _main(["run", "--collect-only", "--feeds", "s2_similar"])
    assert len(eng.calls) == 2 and "s2_similar: seeds run 0, 2 already asked or without a title" in text


def test_findpapers_missing_skips_both_with_one_line(tmp_path, monkeypatch):
    cfg, code, text, built = _run(tmp_path, monkeypatch, None, feeds="s2_similar,keyword")
    assert code == 0, text
    assert text.splitlines().count(fpf.MISSING_LINE) == 1 and built == [None]
    assert not any(ln.startswith(("s2_similar:", "keyword:")) for ln in text.splitlines())


def test_a_findpapers_failure_fails_that_feed_only(tmp_path, monkeypatch):
    eng = FakeEngine(fail_on=2, papers=[paper(doi="10.7/first")])
    cfg, code, text, _ = _run(tmp_path, monkeypatch, eng, feeds="citation,s2_similar")
    assert code == 0        # citation finished: a partial run
    assert "s2_similar failed: RuntimeError: Semantic Scholar answered 500" in text.splitlines()
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT outcome FROM runs").fetchone()[0] == "partial: s2_similar"
    feeds = {r[0] for r in conn.execute("SELECT feed FROM sightings")}
    assert feeds == {"citation", "s2_similar"}       # the first seed's paper is kept
    conn.close()


def test_plan_lists_them_and_builds_no_engine(tmp_path, monkeypatch, verbose):
    web = FakeWeb({})
    cfg = _setup(tmp_path, monkeypatch, web, items=SEEDED)
    monkeypatch.setattr(fpf, "engine", lambda key: pytest.fail("a plan builds no Engine"))
    code, text = _main(["run", "--plan", "--feeds", "citation,s2_similar,keyword"])
    assert code == 0 and web.requests == []
    lines = [ln.strip() for ln in text.splitlines()]
    assert "citation: 1 first requests (OpenAlex; more pages follow while a page comes back full)" in lines
    assert ("seeds: 2 library items with a DOI added in the last 90 days; 0 with a stored OpenAlex ID, "
            "2 to look up first (1 requests like GET https://api.openalex.org/works?filter=doi:<up to 50 DOIs>)"
            in lines)
    assert "s2_similar: 2 findpapers calls (its own requests and pacing, not counted below)" in lines
    assert "keyword: 0 findpapers calls (its own requests and pacing, not counted below)" in lines
    assert not store_path(cfg.data_dir).exists()


@pytest.mark.parametrize("feed", ["citation", "s2_similar", "keyword"])
def test_backfill_refuses_them(feed):
    assert feed not in bh.FEEDS
    with pytest.raises(bh.BackfillError) as err:
        bh.choose_feeds(f"journal,{feed}")
    assert str(err.value) == f"--feeds: {feed} has no backfill; it runs weekly only"


def test_pruning_units(tmp_path):
    conn = open_store(store_path(tmp_path))
    conn.execute("INSERT INTO runs (run_id, kind, start, outcome) VALUES ('r', 'run', 't', 'ok')")
    conn.execute("INSERT INTO candidates (cand_id, title) VALUES (1, 'x')")
    conn.executemany("INSERT INTO sightings (cand_id, feed, detail, run_id, first_seen) VALUES (1, ?, ?, 'r', 't')",
                     [("citation", "10.5/seed0"), ("s2_similar", "10.5/seed0"), ("keyword", "mmc")])
    units = units_by_candidate(conn, {1})[1]
    assert units == {(FEED, "citation"), (FEED, "s2_similar"), (FEED, "keyword"), ("keyword", "mmc")}
    conn.close()


def test_a_model_stored_before_the_new_flags_still_predicts():
    before = [f for f in FEATURES if f not in ("feed_citation", "feed_s2_similar", "feed_keyword")]
    assert len(before) == len(FEATURES) - 3
    rng = np.random.default_rng(3)
    X = rng.normal(size=(5, len(FEATURES)))
    params = {"features": before, "mean": rng.normal(size=len(before)).tolist(),
              "scale": (1 + rng.random(len(before))).tolist(), "coef": rng.normal(size=len(before)).tolist(),
              "intercept": -0.2}
    X_before = X[:, [FEATURES.index(f) for f in before]]
    assert np.allclose(predict(params, X), predict({**params, "features": None}, X_before), atol=1e-12, rtol=0)


def test_an_engine_that_cannot_be_built_fails_both_feeds_not_the_run(tmp_path, monkeypatch):
    web = FakeWeb({"api.crossref.org": _crossref, "api.openalex.org": _oa})
    cfg = _setup(tmp_path, monkeypatch, web, items=SEEDED)

    def broken(key):
        raise ValueError("bad configuration")
    monkeypatch.setattr(fpf, "engine", broken)
    code, text = _main(["run", "--collect-only", "--feeds", "citation,s2_similar,keyword"])
    assert code == 0        # citation finished: a partial run
    lines = text.splitlines()
    assert "s2_similar failed: ValueError: bad configuration" in lines
    assert "keyword failed: ValueError: bad configuration" in lines
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT outcome FROM runs").fetchone()[0] == "partial: s2_similar, keyword"
    conn.close()
