"""A seen record a new weekly Scholar Alert sights is due as any alert paper is: the scoring step gives it its full
record back from OpenAlex by its DOI, clears the seen mark and scores it afresh. An older or backlog alert sighting
does not, and with the switch off the seen mark wins. Temp stores and a fake OpenAlex only."""

import json
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from zotwise.config import Config
from zotwise.discovery import prefilter as pf
from zotwise.discovery.feeds import scholar_alert
from zotwise.discovery.store import Candidate, open_store, store_path, upsert
from zotwise.net import reset_hosts
from zotwise.net.services import openalex_client

from discovery_fakes import KEY, MAILTO, FakeWeb, openalex_page, openalex_work
from related_fakes import FAKE_MODEL, FAKE_REVISION, FakeFactory

NOW = datetime(2026, 11, 22, 6, tzinfo=timezone.utc)
SLIMMED = NOW + timedelta(days=1)
LATER = NOW + timedelta(days=8)
DOI = "10.6/seen"
LIBRARY = [{"item_key": f"LIB0000{i}", "title": t, "abstract": a, "doi": f"10.5/lib{i}",
            "first_author": {"last": "Doe"},
            "attachments": [{"attachment_key": f"ATT0000{i}", "is_pdf": True, "link_mode": "imported_file",
                             "path": "/x.pdf", "exists": True}]}
           for i, (t, a) in enumerate((("Protein A chromatography", "Capture yields and host cell proteins."),
                                       ("Depth filtration of harvest", "Turbidity and filter capacity."),
                                       ("Ion exchange polishing", None)))]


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


def _openalex(path, params):
    """The list endpoint as OpenAlex answers it: only the works whose DOI the filter names, each cut down to the
    fields `select` asks for."""
    work = openalex_work("W5", DOI, title="Seen paper on multimodal resins", author="Ann Lee",
                         inverted={"Multimodal": [0], "ligands": [1]})
    work["referenced_works"] = ["https://openalex.org/W900", "https://openalex.org/W5"]
    work["primary_topic"] = {"id": "https://openalex.org/T11"}
    assert path == "/works"
    asked = params["filter"][len("doi:"):].split("|")
    keep = params["select"].split(",")
    return openalex_page([{k: v for k, v in work.items() if k in keep}] if DOI in asked else [])


def _seen_store(cfg):
    """A store holding one seen record: sighted by a journal feed, scored below the bar, then slimmed."""
    conn = open_store(store_path(cfg.data_dir))
    conn.execute("INSERT INTO library_topics (doi, topic_id, topic_name, fetched_at, openalex_id) "
                 "VALUES ('10.5/lib0', NULL, NULL, 't', 'W900')")
    cand = Candidate("Seen paper on multimodal resins", doi=DOI, abstract="Old abstract.", abstract_source="crossref",
                     authors=({"family": "Lee", "given": "Ann"},), venue="J Chromatogr A")
    cid = upsert(conn, cand, "journal", "0021-9673", "w0", NOW)
    conn.execute("UPDATE candidates SET abstract = NULL, abstract_source = NULL, authors = NULL, venue = NULL, "
                 "issns = NULL, slimmed_at = ? WHERE cand_id = ?", (SLIMMED.isoformat(), cid))
    conn.execute("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                 "VALUES (?, 'cold-old', NULL, 0.1, 0, 't')", (cid,))
    conn.commit()
    return conn, cid


def _alert(conn, run_id, kind, when, msg="msg1"):
    conn.execute('INSERT OR IGNORE INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 (run_id, kind, when.isoformat(), when.isoformat(), "ok", "{}"))
    upsert(conn, Candidate("Seen paper on multimodal resins", doi=DOI), "scholar_alert", msg, run_id, when,
           weekly=kind == "run")


def test_a_new_weekly_alert_brings_a_seen_record_back_and_it_is_scored_again(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn, cid = _seen_store(cfg)
    _alert(conn, "wk", "run", LATER)
    # The sighting alone fills nothing back.
    assert conn.execute("SELECT abstract FROM candidates WHERE cand_id = ?", (cid,)).fetchone()[0] is None
    web = FakeWeb({"api.openalex.org": _openalex})
    monkeypatch.setattr(urllib.request, "urlopen", web)
    stats = pf.score_candidates(cfg, conn, LIBRARY, openalex_client(KEY), LATER, FakeFactory())
    row = conn.execute("SELECT * FROM candidates WHERE cand_id = ?", (cid,)).fetchone()
    assert row["slimmed_at"] is None
    assert (row["abstract"], row["abstract_source"], row["title_only"]) == ("Multimodal ligands", "openalex", 0)
    assert json.loads(row["authors"])[0]["family"] == "Lee" and row["venue"] == "Biotechnol Bioeng"
    assert json.loads(row["issns"]) == ["0006-3592"]
    # Its own ID is never one of its library cites.
    assert (row["openalex_id"], row["primary_topic_id"], row["library_cites"]) == ("W5", "T11", 1)
    assert row["enriched_at"] == LATER.isoformat()
    # The old verdict went with the seen mark: one score, under the bar in use.
    assert [tuple(r) for r in conn.execute("SELECT model_version FROM scores WHERE cand_id = ?", (cid,))] == \
        [(stats.bar.model_version,)]
    assert stats.seen_back is not None and (stats.seen_back.enriched, stats.seen_back.unknown) == (1, 0)
    assert any("Seen records back from a weekly alert: 1" in line for line in pf.summary_lines(stats))
    # One request, through the enrichment client: the full record's fields, never asked again by enrichment.
    assert len(web.requests) == 1
    params = web.params_of("api.openalex.org")[0]
    assert "authorships" in params["select"] and urllib.parse.unquote(params["filter"]) == f"doi:{DOI}"


def test_with_the_switch_off_the_seen_mark_wins(tmp_path, monkeypatch):
    monkeypatch.setattr(scholar_alert, "ALERT_BRINGS_BACK_SEEN", False)
    cfg = _cfg(tmp_path)
    conn, cid = _seen_store(cfg)
    _alert(conn, "wk", "run", LATER)
    web = FakeWeb({"api.openalex.org": _openalex})
    monkeypatch.setattr(urllib.request, "urlopen", web)
    stats = pf.score_candidates(cfg, conn, LIBRARY, openalex_client(KEY), LATER, FakeFactory())
    assert web.requests == [] and stats.seen_back is None
    assert conn.execute("SELECT slimmed_at FROM candidates WHERE cand_id = ?", (cid,)).fetchone()[0] is not None
    assert [tuple(r) for r in conn.execute("SELECT model_version FROM scores WHERE cand_id = ?", (cid,))] == \
        [("cold-old",)]


@pytest.mark.parametrize("kind, when", [("run", NOW), ("backlog", LATER)])
def test_an_alert_from_before_the_slimming_or_from_the_backlog_brings_nothing_back(tmp_path, monkeypatch, kind, when):
    cfg = _cfg(tmp_path)
    conn, cid = _seen_store(cfg)
    _alert(conn, "a", kind, when)
    assert scholar_alert.seen_to_bring_back(conn) == []
    web = FakeWeb({"api.openalex.org": _openalex})
    monkeypatch.setattr(urllib.request, "urlopen", web)
    pf.score_candidates(cfg, conn, LIBRARY, openalex_client(KEY), LATER, FakeFactory())
    assert web.requests == []
    assert conn.execute("SELECT slimmed_at FROM candidates WHERE cand_id = ?", (cid,)).fetchone()[0] is not None


def test_without_enrichment_it_waits_as_a_seen_record(tmp_path):
    cfg = _cfg(tmp_path)
    conn, cid = _seen_store(cfg)
    _alert(conn, "wk", "run", LATER)
    stats = pf.score_candidates(cfg, conn, LIBRARY, None, LATER, FakeFactory())
    assert stats.scored == 0
    assert scholar_alert.seen_to_bring_back(conn) == [cid]
