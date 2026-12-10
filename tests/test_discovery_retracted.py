"""The `retracted` flag from each feed's own fields (OpenAlex, Crossref, Europe PMC, findpapers, enrichment), a
later "not retracted" never clearing it, and the `retracted` cut with its lines in `discovery cuts`. No network."""

import io
import urllib.request
from datetime import datetime, timezone

import pytest

from zotwise.config import DISCOVERY_CUTS
from zotwise.discovery import command
from zotwise.discovery import enrich as en
from zotwise.discovery import findpapers_feed as fpf
from zotwise.discovery.cuts import RETRACTED, removal_sets
from zotwise.discovery.feeds.common import FeedResult
from zotwise.discovery.feeds.journal import CROSSREF_SELECT
from zotwise.discovery.records import OPENALEX_SELECT, from_crossref, from_europepmc, from_openalex
from zotwise.discovery.store import Candidate, open_store, raise_retracted, store_path, upsert

from discovery_fakes import crossref_item, europepmc_result, openalex_work
from related_fakes import FakeFactory
from test_discovery_cuts import _put, _retired_store
from test_discovery_findpapers import SEEDS, FakeEngine, paper

NOW = datetime(2026, 12, 8, 6, tzinfo=timezone.utc)


def test_the_feeds_ask_for_the_fields_they_read():
    assert "is_retracted" in OPENALEX_SELECT.split(",") and "is_retracted" in en.SELECT.split(",")
    assert "updated-by" in CROSSREF_SELECT.split(",")
    assert "retracted" in DISCOVERY_CUTS


def test_openalex_flag():
    work = openalex_work("W1", "10.1/a")
    assert from_openalex(work).retracted is None              # not selected: unknown
    assert from_openalex({**work, "is_retracted": False}).retracted == 0
    assert from_openalex({**work, "is_retracted": True}).retracted == 1


def test_crossref_flag_from_updated_by_any_source():
    assert from_crossref(crossref_item("10.1/a")).retracted is None
    notice = {"updated-by": [{"DOI": "10.1/n", "type": "retraction", "source": "publisher"}]}
    assert from_crossref(crossref_item("10.1/a", **notice)).retracted == 1
    watch = {"updated-by": [{"type": "Retraction", "source": "retraction-watch", "record-id": 5}]}
    assert from_crossref(crossref_item("10.1/a", **watch)).retracted == 1
    gone = {"updated-by": [{"DOI": "10.1101/n", "type": "withdrawal"}]}
    assert from_crossref(crossref_item("10.1101/a", **gone), is_preprint=True).retracted == 2
    corrected = {"updated-by": [{"DOI": "10.1/c", "type": "correction"}]}
    assert from_crossref(crossref_item("10.1/a", **corrected)).retracted == 0


def test_europepmc_flag():
    assert from_europepmc(europepmc_result("10.1/a")).retracted == 0
    marked = europepmc_result("10.1/a")
    marked["pubTypeList"] = {"pubType": ["research-article", "Retracted Publication"]}
    assert from_europepmc(marked).retracted == 1


def test_findpapers_keeps_its_drop_and_flags_a_stored_candidate(tmp_path):
    assert fpf.to_candidate(paper(is_retracted=False)).retracted == 0
    conn = open_store(store_path(tmp_path))
    stored = upsert(conn, Candidate("A found paper", doi="10.7/found"), "journal", "x", "r", NOW)
    eng = FakeEngine(papers=[paper(is_retracted=True), paper(doi="10.7/kept")])
    result, stats = FeedResult("s2_similar"), fpf.FindpapersStats("s2_similar")
    fpf.similar_feed(eng, conn, SEEDS[:1], [], NOW, result, stats)
    assert [c.doi for c, _ in result.records] == ["10.7/kept"] and result.retracted_dois == ["10.7/found"]
    assert raise_retracted(conn, result.retracted_dois, 1) == 1
    assert conn.execute("SELECT retracted FROM candidates WHERE cand_id = ?", (stored,)).fetchone()[0] == 1
    assert raise_retracted(conn, ["10.7/found"], 1) == 0      # already raised


def test_the_flag_only_goes_up(tmp_path):
    conn = open_store(store_path(tmp_path))

    def flag():
        return conn.execute("SELECT retracted FROM candidates").fetchone()[0]

    upsert(conn, Candidate("A paper", doi="10.1/a"), "journal", "x", "r", NOW)
    assert flag() is None
    upsert(conn, Candidate("A paper", doi="10.1/a", retracted=0), "topic", "T1", "r", NOW)
    assert flag() == 0
    upsert(conn, Candidate("A paper", doi="10.1/a", retracted=2), "preprint", "10.1101", "r", NOW)
    assert flag() == 2
    upsert(conn, Candidate("A paper", doi="10.1/a", retracted=0), "author", "A", "r", NOW)
    upsert(conn, Candidate("A paper", doi="10.1/a", retracted=1), "author", "B", "r", NOW)
    assert flag() == 2
    raise_retracted(conn, ["10.1/a"], 1)
    assert flag() == 2


def test_enrichment_sets_the_flag_and_never_lowers_it(tmp_path):
    conn = open_store(store_path(tmp_path))
    a = upsert(conn, Candidate("Paper A", doi="10.1/a"), "journal", "x", "r", NOW)
    b = upsert(conn, Candidate("Paper B", doi="10.1/b", retracted=1), "journal", "x", "r", NOW)
    works = {"10.1/a": {**openalex_work("W1", "10.1/a"), "is_retracted": True},
             "10.1/b": {**openalex_work("W2", "10.1/b"), "is_retracted": False}}
    en._apply(conn, {"10.1/a": a, "10.1/b": b}, ["10.1/a", "10.1/b"], works, set(), NOW.isoformat(), en.EnrichStats())
    got = dict(conn.execute("SELECT cand_id, retracted FROM candidates").fetchall())
    assert got == {a: 1, b: 1}


def test_retracted_cut_and_its_report(tmp_path, monkeypatch):
    cfg, conn, ids = _retired_store(tmp_path)
    gone = _put(conn, "A retracted study", [("topic", "T1")], doi="10.1/r")
    withdrawn = _put(conn, "A withdrawn preprint", [("journal", "0021-9673")], doi="10.1101/w")
    owned = _put(conn, "An owned retracted paper", [("journal", "0021-9673")], doi="10.1/o")
    clean = _put(conn, "A clean paper", [("journal", "0021-9673")], doi="10.1/c")
    conn.executemany("UPDATE candidates SET retracted = ? WHERE cand_id = ?",
                     [(1, gone), (2, withdrawn), (1, owned), (0, clean)])
    conn.execute("UPDATE candidates SET in_library = 1 WHERE cand_id = ?", (owned,))
    conn.commit()
    assert removal_sets(conn, cfg.data_dir, {RETRACTED}).removed[RETRACTED] == {gone, withdrawn}
    conn.close()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("no network"))
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    out = io.StringIO()
    assert command.discovery_main(["cuts"], out, FakeFactory()) == 0
    lines = out.getvalue().splitlines()
    i = lines.index("retracted: off, would remove 2")
    assert lines[i + 1] == "  by feed: journal 1, topic 1"
