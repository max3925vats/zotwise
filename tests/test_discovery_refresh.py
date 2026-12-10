"""`discovery enrich --refresh primary-topic`, against recorded-style fake
OpenAlex responses: filled, unknown DOI, a work with no primary topic, a budget stop part way and the resume."""

import sqlite3
from datetime import datetime, timezone

import pytest

from zotwise.discovery.store import Candidate, open_store, store_path, upsert
from zotwise.net import reset_hosts

from discovery_fakes import KEY, FakeWeb, openalex_page, openalex_work
from test_discovery_run import _main, _setup

NOW = datetime(2026, 11, 22, 6, tzinfo=timezone.utc)
LOW = {"X-RateLimit-Limit": "1000", "X-RateLimit-Remaining": "50", "X-RateLimit-Reset": "midnight"}


@pytest.fixture(autouse=True)
def _no_waiting():
    reset_hosts(clock=lambda: 0.0, sleep=lambda s: None)
    yield
    reset_hosts()


def _topics(known):
    """OpenAlex list endpoint: each asked DOI in `known` comes back with its primary topic (None: no topic)."""
    def route(path, params):
        assert params["select"] == "id,doi,primary_topic"
        works = []
        for doi in params["filter"][len("doi:"):].split("|"):
            if doi in known:
                work = openalex_work("W" + doi.rsplit("/", 1)[1], doi)
                work["primary_topic"] = {"id": f"https://openalex.org/{known[doi]}"} if known[doi] else None
                works.append(work)
        return openalex_page(works)
    return route


def _add(conn, doi, title="A candidate", in_library=False, topic=None):
    cand = Candidate(title, doi=doi, abstract="Kept as it was.", abstract_source="crossref",
                     authors=({"family": "Lee"},), primary_topic=topic)
    cand_id = upsert(conn, cand, "journal", "0021-9673", "r", NOW, set())
    if in_library:
        conn.execute("UPDATE candidates SET in_library = 1 WHERE cand_id = ?", (cand_id,))
    conn.commit()
    return cand_id


def _rows(cfg):
    conn = sqlite3.connect(store_path(cfg.data_dir))
    conn.row_factory = sqlite3.Row
    try:
        return {r["doi"]: dict(r) for r in conn.execute("SELECT * FROM candidates")}
    finally:
        conn.close()


def test_refresh_fills_primary_topics_and_changes_nothing_else(tmp_path, monkeypatch):
    web = FakeWeb({"api.openalex.org": _topics({"10.6/a": "T7", "10.6/none": None, "10.6/lib": "T9"})})
    cfg = _setup(tmp_path, monkeypatch, web)
    conn = open_store(store_path(cfg.data_dir))
    for doi in ("10.6/a", "10.6/unknown", "10.6/none"):
        _add(conn, doi)
    _add(conn, "10.6/lib", in_library=True)
    _add(conn, "10.6/has", topic="T1")
    _add(conn, None, title="No DOI at all")
    conn.close()
    before = _rows(cfg)

    code, text = _main(["enrich", "--refresh", "primary-topic"])
    assert code == 0, text
    assert "3 candidates with a DOI and no primary topic" in text
    assert ("requests 1, filled 1, unknown to OpenAlex 1, no primary topic in OpenAlex 1, "
            "failed (still due) 0") in text
    # Only not-in-library candidates with a DOI and no topic were asked about.
    asked = web.params_of("api.openalex.org")[0]["filter"][len("doi:"):].split("|")
    assert sorted(asked) == ["10.6/a", "10.6/none", "10.6/unknown"]
    after = _rows(cfg)
    assert after["10.6/a"]["primary_topic_id"] == "T7"
    assert after["10.6/has"]["primary_topic_id"] == "T1" and after["10.6/lib"]["primary_topic_id"] is None
    # Nothing but primary_topic_id changes, on any candidate.
    for doi, row in before.items():
        assert {k: v for k, v in after[doi].items() if k != "primary_topic_id"} == \
            {k: v for k, v in row.items() if k != "primary_topic_id"}
    # The key travels only in the header: never in a URL, the output or the run log.
    assert all(KEY not in u for u, _ in web.requests)
    assert all(h.get("Authorization") == f"Bearer {KEY}" for _, h in web.requests)
    assert KEY not in text
    log = next((cfg.data_dir / "logs" / "runs").glob("*.log")).read_text(encoding="utf-8")
    assert KEY not in log

    # A second pass asks again only about what is still empty.
    code, text = _main(["enrich", "--refresh", "primary-topic"])
    assert "2 candidates with a DOI and no primary topic" in text and "filled 0" in text


def test_refresh_stops_on_the_budget_and_resumes(tmp_path, monkeypatch):
    dois = [f"10.7/{i}" for i in range(120)]
    web = FakeWeb({"api.openalex.org": _topics({d: "T3" for d in dois})}, headers={"api.openalex.org": LOW})
    cfg = _setup(tmp_path, monkeypatch, web)
    conn = open_store(store_path(cfg.data_dir))
    for doi in dois:
        _add(conn, doi)
    conn.close()

    code, text = _main(["enrich", "--refresh", "primary-topic"])
    # The first answer says the budget is low, so the second batch is never sent.
    assert code == 1 and len(web.requests) == 1
    assert "requests 1, filled 50," in text and "failed (still due) 70" in text
    assert "Stopped: OpenAlex daily budget below 10%" in text and "run again after the reset" in text
    assert sum(r["primary_topic_id"] == "T3" for r in _rows(cfg).values()) == 50

    # After the reset: only the 70 still due are asked about, in two batches.
    reset_hosts(clock=lambda: 0.0, sleep=lambda s: None)
    web.headers = {}
    web.requests.clear()
    code, text = _main(["enrich", "--refresh", "primary-topic"])
    assert code == 0, text
    assert "70 candidates with a DOI and no primary topic" in text and "requests 2, filled 70," in text
    assert all(r["primary_topic_id"] == "T3" for r in _rows(cfg).values())
    assert all(KEY not in u for u, _ in web.requests) and KEY not in text


def test_enrich_without_refresh_says_what_to_refresh(tmp_path, monkeypatch):
    web = FakeWeb({"api.openalex.org": _topics({})})
    _setup(tmp_path, monkeypatch, web)
    code, text = _main(["enrich"])
    assert code == 2 and "--refresh primary-topic" in text and not web.requests
