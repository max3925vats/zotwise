"""Seen records stay out of the way: a feed that returns one only moves `last_seen` and adds its sighting, and no
reader that picks candidates (enrichment, scoring under any version, the centering means, published-version
lookups, the weekly due query, the backlog, backfill and explore lists, the learned score's week) takes one.
Temp stores and a fake web only."""

import json
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from zotwise.config import Config
from zotwise.discovery import bars, preprints, queue
from zotwise.discovery import prefilter as pf
from zotwise.discovery.explore.tables import ensure as ensure_explore
from zotwise.discovery.explore.triage import explore_rows
from zotwise.discovery.fit.week import week_ids
from zotwise.discovery.store import (Candidate, alert_backlog_only, backfill_only, open_store, store_path,
                                     upsert)
from zotwise.discovery.triage import inputs
from zotwise.discovery.triage.store import ensure_tables
from zotwise.net import reset_hosts
from zotwise.net.services import openalex_client

from discovery_fakes import KEY, MAILTO, FakeWeb, openalex_page
from related_fakes import FAKE_MODEL, FAKE_REVISION, FakeFactory

NOW = datetime(2026, 11, 22, 6, tzinfo=timezone.utc)
SLIMMED = NOW + timedelta(days=1)
LATER = NOW + timedelta(days=8)
TEXTS = [("Protein A chromatography of monoclonal antibodies", "Capture yields and host cell protein clearance."),
         ("Depth filtration of harvest material", "Turbidity and filter capacity in clarification."),
         ("Ion exchange polishing", None),
         ("Viral clearance by nanofiltration", "Parvovirus retention under pressure release.")]
LIBRARY = [{"item_key": f"LIB0000{i}", "title": t, "abstract": a, "doi": f"10.5/lib{i}",
            "first_author": {"last": "Doe"},
            "attachments": [{"attachment_key": f"ATT0000{i}", "is_pdf": True, "link_mode": "imported_file",
                             "path": "/x.pdf", "exists": True}]}
           for i, (t, a) in enumerate(TEXTS)]


@pytest.fixture(autouse=True)
def _no_waiting():
    reset_hosts(clock=lambda: 0.0, sleep=lambda s: None)
    yield
    reset_hosts()


def _cfg(tmp_path) -> Config:
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data", crossref_mailto=MAILTO,
                 openalex_api_key=KEY, embedding_model=FAKE_MODEL, embedding_revision=FAKE_REVISION)
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": LIBRARY, "collections": []}),
                                                         encoding="utf-8")
    return cfg


def _run(conn, run_id, kind, start=NOW):
    conn.execute('INSERT OR IGNORE INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 (run_id, kind, start.isoformat(), start.isoformat(), "ok", "{}"))


def _add(conn, title, doi=None, abstract=None, feed="journal", detail="0021-9673", run_id="w", when=NOW):
    cand = Candidate(title, doi=doi, abstract=abstract, abstract_source="crossref" if abstract else None,
                     authors=({"family": "Lee", "given": "Ann"},), venue="J Chromatogr A", issns=("0021-9673",))
    return upsert(conn, cand, feed, detail, run_id, when)


def _slim(conn, cand_id, version="cold-old", above=0):
    """What the tidy leaves of a paper: identifiers, title and dates, one score row with its features cleared."""
    conn.execute("UPDATE candidates SET abstract = NULL, abstract_source = NULL, authors = NULL, venue = NULL, "
                 "issns = NULL, slimmed_at = ? WHERE cand_id = ?", (SLIMMED.isoformat(), cand_id))
    conn.execute("DELETE FROM scores WHERE cand_id = ?", (cand_id,))
    conn.execute("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                 "VALUES (?, ?, NULL, 0.1, ?, ?)", (cand_id, version, above, NOW.isoformat()))
    conn.commit()


def _row(conn, cand_id):
    return conn.execute("SELECT * FROM candidates WHERE cand_id = ?", (cand_id,)).fetchone()


def test_a_feed_returning_a_seen_record_only_moves_last_seen_and_adds_its_sighting(tmp_path):
    conn = open_store(store_path(tmp_path))
    cid = _add(conn, "Ion exchange of bispecifics", doi="10.6/seen", abstract="Old abstract.")
    _slim(conn, cid)
    # An OpenAlex feed brings an abstract, authors, a venue and its references (which would mark it enriched).
    again = Candidate("Ion exchange of bispecifics", doi="10.6/seen", abstract="A fresh abstract.",
                      abstract_source="openalex", authors=({"family": "Lee", "given": "Ann"},), venue="Biotechnol Bioeng",
                      issns=("0006-3592",), referenced_works=("W900",), primary_topic="T1", retracted=1)
    assert upsert(conn, again, "topic", "T1", "w2", LATER, {"W900"}) == cid
    row = _row(conn, cid)
    assert row["last_seen"] == LATER.isoformat() and row["slimmed_at"] == SLIMMED.isoformat()
    for col in ("abstract", "abstract_source", "authors", "venue", "issns", "enriched_at", "library_cites",
                "primary_topic_id", "retracted"):
        assert row[col] is None, col
    sightings = {(r["feed"], r["detail"]) for r in conn.execute("SELECT * FROM sightings WHERE cand_id = ?", (cid,))}
    assert sightings == {("journal", "0021-9673"), ("topic", "T1")}


def test_enrichment_never_asks_openalex_for_a_seen_record(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    seen = _add(conn, "Seen paper on resins", doi="10.6/seen")
    _slim(conn, seen)
    _add(conn, "Fresh paper on resins", doi="10.6/fresh")
    web = FakeWeb({"api.openalex.org": lambda path, params: openalex_page([])})
    monkeypatch.setattr(urllib.request, "urlopen", web)
    stats = pf.score_candidates(cfg, conn, LIBRARY, openalex_client(KEY), NOW, FakeFactory())
    asked = " ".join(urllib.parse.unquote(u) for u, _ in web.requests)
    assert "10.6/fresh" in asked and "10.6/seen" not in asked
    assert stats.enrich is not None and stats.enrich.due == 1
    assert _row(conn, seen)["enriched_at"] is None


def test_scoring_never_scores_a_seen_record_not_under_a_new_version_either(tmp_path):
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    seen = _add(conn, "Seen paper on resins", doi="10.6/seen")
    _slim(conn, seen)
    fresh = _add(conn, "Fresh paper on resins", doi="10.6/fresh")
    stats = pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory())
    version = stats.bar.model_version
    assert version != "cold-old" and stats.scored == 1
    scored = {(r[0], r[1]) for r in conn.execute("SELECT cand_id, model_version FROM scores")}
    assert scored == {(seen, "cold-old"), (fresh, version)}
    # The learned score reads the same unscored list under its own version.
    assert [int(r["cand_id"]) for r in pf.unscored(conn, "learned-2026-12-01-abcd")] == [fresh]


def test_the_centering_means_leave_seen_records_out(tmp_path):
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    # Title only, so the text a seen record keeps is the text that was embedded: its vector can still be in the
    # cache (another candidate with the same title, or a cache the tidy did not reach).
    ids = [_add(conn, f"Paper {i} on protein adsorption") for i in range(3)]
    pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory())
    assert bars.candidate_vectors(cfg, conn, set())[1].shape[0] == 3
    _slim(conn, ids[0])
    assert bars.candidate_vectors(cfg, conn, set())[1].shape[0] == 2


def test_published_version_lookups_and_the_recheck_skip_seen_records(tmp_path):
    conn = open_store(store_path(tmp_path))
    seen = _add(conn, "A seen preprint", doi="10.48550/arxiv.2601.00001")
    fresh = _add(conn, "A fresh preprint", doi="10.48550/arxiv.2601.00002")
    # Above the bar under the version asked about, so only the seen mark can keep it out.
    _slim(conn, seen, version="v1", above=1)
    conn.execute("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                 "VALUES (?, 'v1', '{}', 0.9, 1, 't')", (fresh,))
    conn.commit()
    assert [int(r["cand_id"]) for r in preprints.new_due(conn, "w", version="v1")] == [fresh]
    assert [int(r["cand_id"]) for r in preprints.catchup_due(conn, version="v1")] == [fresh]
    assert preprints.all_preprints(conn, version="v1") == 1
    conn.execute("UPDATE candidates SET published_checked_at = ?", ((NOW - timedelta(days=400)).isoformat(),))
    conn.commit()
    got = preprints.recheck_due(conn, NOW, days=30, years=5, cap=10, version="v1")
    assert [int(r["cand_id"]) for r in got] == [fresh]


def test_the_weekly_due_query_leaves_a_seen_record_out_even_with_an_old_alert_sighting(tmp_path):
    conn = open_store(store_path(tmp_path))
    ensure_tables(conn)
    _run(conn, "w", "run")
    # Any weekly alert paper is due whatever its score: this one's alert came before it was slimmed.
    seen = _add(conn, "Seen alert paper", doi="10.6/seen", feed="scholar_alert", detail="msg1")
    _slim(conn, seen, version="v1")
    fresh = _add(conn, "Fresh alert paper", doi="10.6/fresh", feed="scholar_alert", detail="msg1")
    conn.execute("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                 "VALUES (?, 'v1', '{}', 0.1, 0, 't')", (fresh,))
    conn.commit()
    assert [int(r["cand_id"]) for r in inputs.due_rows(conn, "v1", "h", set())] == [fresh]


def test_backlog_and_backfill_selection_leave_seen_records_out(tmp_path):
    conn = open_store(store_path(tmp_path))
    _run(conn, "b", "backlog")
    _run(conn, "f", "backfill")
    ids = {name: _add(conn, f"Paper {name}", doi=f"10.6/{name}", feed=feed, detail="d", run_id=run)
           for name, feed, run in (("alert_seen", "scholar_alert", "b"), ("alert", "scholar_alert", "b"),
                                   ("fill_seen", "citation", "f"), ("fill", "citation", "f"))}
    _slim(conn, ids["alert_seen"])
    _slim(conn, ids["fill_seen"])
    assert alert_backlog_only(conn) == {ids["alert"]}
    assert backfill_only(conn) == {ids["fill"]}
    # The status lines count the same papers.
    assert queue.backlog_only_ids(conn) == {ids["alert"], ids["fill"]}


def test_explore_selection_leaves_seen_records_out(tmp_path):
    conn = open_store(store_path(tmp_path))
    ensure_tables(conn)
    ensure_explore(conn)
    _run(conn, "e", "explore")
    seen = _add(conn, "Seen explore paper", doi="10.6/seen", feed="citation", detail="s", run_id="e")
    fresh = _add(conn, "Fresh explore paper", doi="10.6/fresh", feed="citation", detail="s", run_id="e")
    _slim(conn, seen, version="v1", above=1)
    conn.execute("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                 "VALUES (?, 'v1', '{}', 0.9, 1, 't')", (fresh,))
    conn.executemany("INSERT INTO explore_papers (name, cand_id, seed_doi, source, dropped) VALUES (?,?,?,?,?)",
                     [("Look", seen, "s", "citers", None), ("Look", fresh, "s", "citers", None)])
    conn.commit()
    assert [int(r["cand_id"]) for r in explore_rows(conn, "Look", "v1", "h", set())] == [fresh]
    assert queue.explore_only_ids(conn) == {fresh}


def test_the_learned_scores_week_leaves_seen_records_out(tmp_path):
    conn = open_store(store_path(tmp_path))
    _run(conn, "w", "run")
    seen = _add(conn, "Seen paper", doi="10.6/seen")
    fresh = _add(conn, "Fresh paper", doi="10.6/fresh")
    _slim(conn, seen)
    run = conn.execute("SELECT run_id, start FROM runs WHERE run_id = 'w'").fetchone()
    assert week_ids(conn, run) == [fresh]
