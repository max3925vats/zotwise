"""Enrichment, candidate vectors, features, the cold bar and model version,
against a fake web and a fake embedder."""

import json
import math
import urllib.parse
import urllib.request
from dataclasses import replace
from datetime import datetime, timezone

import numpy as np
import pytest

from zotwise.config import Config
from zotwise.discovery import bars, features
from zotwise.discovery import prefilter as pf
from zotwise.discovery.score import leave_one_out, percentile, top_k_to
from zotwise.discovery.store import Candidate, open_store, store_path, upsert
from zotwise.discovery.vectors import library_matrices
from zotwise.net import reset_hosts
from zotwise.net.services import openalex_client
from zotwise.related import cache
from zotwise.related.step import embed_profiles

from discovery_fakes import KEY, MAILTO, FakeWeb, openalex_page, openalex_work
from related_fakes import FAKE_MODEL, FAKE_REVISION, FakeFactory

NOW = datetime(2026, 11, 22, 6, tzinfo=timezone.utc)
TEXTS = [("Protein A chromatography of monoclonal antibodies", "Capture yields and host cell protein clearance."),
         ("Depth filtration of harvest material", "Turbidity and filter capacity in clarification."),
         ("Ion exchange polishing", None),
         ("Viral clearance by nanofiltration", "Parvovirus retention under pressure release."),
         ("Molecular dynamics of protein adsorption", "Simulations of lysozyme on charged surfaces."),
         ("Machine learning for resin selection", None)]
# Each with a PDF on file: an extracted item without one is out of the corpus.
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


def _cfg(tmp_path, items=LIBRARY) -> Config:
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data", crossref_mailto=MAILTO,
                 openalex_api_key=KEY, embedding_model=FAKE_MODEL, embedding_revision=FAKE_REVISION)
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": items, "collections": []}),
                                                         encoding="utf-8")
    return cfg


def _store(cfg: Config):
    conn = open_store(store_path(cfg.data_dir))
    # The library's OpenAlex IDs, as `discovery library-abstracts` leaves them: W900 + i.
    conn.executemany("INSERT INTO library_topics (doi, topic_id, topic_name, fetched_at, openalex_id) "
                     "VALUES (?, NULL, NULL, 't', ?)", [(f"10.5/lib{i}", f"W90{i}") for i in range(len(TEXTS))])
    conn.commit()
    return conn


def _add(conn, title, doi=None, abstract=None, feed="journal", detail="0021-9673", refs=None, library_ids=()):
    cand = Candidate(title, doi=doi, abstract=abstract, abstract_source="crossref" if abstract else None,
                     authors=({"family": "Lee"},), referenced_works=refs)
    return upsert(conn, cand, feed, detail, "r", NOW, set(library_ids))


def _oa(path, params):
    """OpenAlex: 10.6/a is known with an abstract and three references (two to library papers); the comma DOI
    is known through the single-work endpoint; 10.6/bad makes any filter fail with 400 and is unknown alone."""
    work_a = openalex_work("W1", "10.6/a", inverted={"Protein": [0], "capture": [1]})
    work_a["referenced_works"] = ["https://openalex.org/W900", "https://openalex.org/W901", "https://openalex.org/W999"]
    if path.startswith("/works/doi:"):
        doi = urllib.parse.unquote(path[len("/works/doi:"):])
        if doi == "10.6/x,y":
            work = openalex_work("W3", doi, inverted={"Comma": [0], "DOI": [1]})
            work["referenced_works"] = []
            return work
        return 404
    dois = params["filter"][4:].split("|")
    if "10.6/bad" in dois:
        return 400
    return openalex_page([work_a] if "10.6/a" in dois else [])


def test_enrichment_fills_abstracts_and_library_cites_and_splits_on_400(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    ids = {name: _add(conn, f"Candidate {name}", doi=doi, feed=feed)
           for name, doi, feed in (("a", "10.6/a", "journal"), ("unknown", "10.6/unknown", "journal"),
                                   ("comma", "10.6/x,y", "europepmc"), ("bad", "10.6/bad", "journal"),
                                   ("nodoi", None, "journal"))}
    # An OpenAlex feed brings its references: counted at once, never looked up.
    ids["topic"] = _add(conn, "Candidate topic", doi="10.6/t", feed="topic", detail="T7", refs=("W900", "W777"),
                        library_ids={"W900", "W901"})
    web = FakeWeb({"api.openalex.org": _oa})
    monkeypatch.setattr(urllib.request, "urlopen", web)
    stats = pf.score_candidates(cfg, conn, LIBRARY, openalex_client(KEY), NOW, FakeFactory())
    e = stats.enrich
    assert (e.due, e.enriched, e.abstracts_gained, e.unknown, e.failed) == (4, 2, 2, 2, 0)
    # [a, unknown, bad] 400 -> [a] + [unknown, bad] 400 -> [unknown] + [bad] 400 -> bad alone; the comma DOI alone.
    assert e.requests == 7
    rows = {r["cand_id"]: r for r in conn.execute("SELECT * FROM candidates")}
    a = rows[ids["a"]]
    assert (a["openalex_id"], a["abstract"], a["abstract_source"], a["title_only"], a["library_cites"]) == \
        ("W1", "Protein capture", "openalex", 0, 2)
    assert rows[ids["comma"]]["abstract"] == "Comma DOI" and rows[ids["comma"]]["library_cites"] == 0
    for name in ("unknown", "bad"):
        row = rows[ids[name]]
        assert row["enriched_at"] == NOW.isoformat() and row["library_cites"] is None and row["title_only"] == 1
    assert rows[ids["nodoi"]]["enriched_at"] is None
    assert rows[ids["topic"]]["library_cites"] == 1 and rows[ids["topic"]]["enriched_at"] is not None
    assert not any("10.6/t" in urllib.parse.unquote(u) for u, _ in web.requests)
    assert all(KEY not in u for u, _ in web.requests)
    assert all(h.get("Authorization") == f"Bearer {KEY}" for _, h in web.requests)
    # Every candidate is scored, and cites is log(1 + library_cites), unknown as 0.
    assert stats.scored == 6
    feats = {r[0]: json.loads(r[1]) for r in conn.execute("SELECT cand_id, features FROM scores")}
    assert feats[ids["a"]]["cites"] == pytest.approx(math.log(3), abs=1e-6)
    assert feats[ids["unknown"]]["cites"] == 0
    assert feats[ids["topic"]]["feed_topic"] == 1 and feats[ids["topic"]]["feed_journal"] == 0
    conn.close()


def test_budget_running_out_part_way_leaves_the_rest_unenriched_and_still_scored(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    for i in range(60):
        _add(conn, f"Paper number {i}", doi=f"10.7/{i}")
    low = {"X-RateLimit-Limit": "1000", "X-RateLimit-Remaining": "50", "X-RateLimit-Reset": "midnight"}
    web = FakeWeb({"api.openalex.org": lambda path, params: openalex_page([])}, headers={"api.openalex.org": low})
    monkeypatch.setattr(urllib.request, "urlopen", web)
    stats = pf.score_candidates(cfg, conn, LIBRARY, openalex_client(KEY), NOW, FakeFactory())
    assert len(web.requests) == 1
    assert stats.enrich.budget_stop and stats.enrich.failed == 10 and stats.enrich.unknown == 50
    assert conn.execute("SELECT COUNT(*) FROM candidates WHERE enriched_at IS NULL").fetchone()[0] == 10
    assert stats.scored == 60
    assert any("enrichment stopped" in line for line in pf.summary_lines(stats))
    conn.close()


def _corpus(cfg: Config) -> None:
    """Two extraction JSONs; only the first one's profile is in the related cache."""
    folder = cfg.out_dir / "0.5.2"
    folder.mkdir(parents=True)
    (folder / "LIB00000.json").write_text(json.dumps({"core_finding": "Protein A resin capacity."}), encoding="utf-8")
    (folder / "LIB00001.json").write_text(json.dumps({"core_finding": "Filter sizing."}), encoding="utf-8")
    profile = "Title: Protein A chromatography of monoclonal antibodies\nCore finding: Protein A resin capacity."
    embed_profiles({"LIB00000": profile}, FAKE_MODEL, FAKE_REVISION, cfg.embeddings_path, None, FakeFactory())


def test_features_bars_and_the_title_only_path(tmp_path):
    cfg = _cfg(tmp_path)
    _corpus(cfg)
    conn = _store(cfg)
    full = _add(conn, "Protein A capture of antibodies", abstract="Dynamic binding capacity and yields.")
    bare = _add(conn, "Nanofiltration of parvovirus")
    stats = pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory())
    assert stats.enrich is None and (stats.profiles, stats.profiles_missing) == (2, 1)
    assert (stats.scored_title_abstract, stats.scored_title_only) == (1, 1)
    lib = library_matrices(cfg, LIBRARY)
    assert len(lib.title_abstract_keys) == 4 and len(lib.title_only_keys) == 6
    bar = stats.bar
    assert bar.title_abstract == pytest.approx(percentile(leave_one_out(lib.title_abstract), 5))
    assert bar.title_only == pytest.approx(percentile(leave_one_out(lib.title_only), 5))
    assert (bar.n_title_abstract, bar.n_title_only) == (4, 6)
    rows = {r["cand_id"]: r for r in conn.execute("SELECT * FROM scores")}
    vec = lambda text: np.array([FakeFactory().embedder.embed(text)])   # noqa: E731
    f_bare = json.loads(rows[bare]["features"])
    # A title-only candidate against the library's title-only vectors, and the title-only bar.
    assert f_bare["title_only"] == 1
    assert f_bare["a"] == pytest.approx(top_k_to(vec("Nanofiltration of parvovirus"), lib.title_only, 5)[0], abs=1e-6)
    assert rows[bare]["above_bar"] == int(f_bare["a"] >= bar.title_only)
    f_full = json.loads(rows[full]["features"])
    text = "Protein A capture of antibodies[SEP]Dynamic binding capacity and yields."
    assert f_full["a"] == pytest.approx(top_k_to(vec(text), lib.title_abstract, 5)[0], abs=1e-6)
    assert rows[full]["score"] == f_full["a"] and rows[full]["above_bar"] == int(f_full["a"] >= bar.title_abstract)
    profile = vec("Title: Protein A chromatography of monoclonal antibodies\nCore finding: Protein A resin capacity.")
    assert f_full["p"] == pytest.approx(top_k_to(vec(text), profile, 5)[0], abs=1e-6)
    assert (f_full["s_pos"], f_full["s_neg"], f_full["cites"]) == (0, 0, 0)
    assert set(f_full) == {"a", "p", "s_pos", "s_neg", "cites", "title_only", "feed_author", "feed_europepmc",
                           "feed_journal", "feed_preprint", "feed_s2_recs", "feed_scholar_alert", "feed_topic",
                           "feed_citation", "feed_s2_similar", "feed_keyword"}
    conn.close()


def test_version_is_kept_until_the_library_vectors_change(tmp_path):
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    for i in range(4):
        _add(conn, f"Chromatography candidate {i}", abstract=f"Resin study {i}.")
    first = pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory())
    assert first.bar_computed and first.scored == 4
    assert first.bar.model_version.startswith("cold-2026-11-22-")
    # Same library: the stored bar is reused (even on another day) and nothing is scored again.
    later = datetime(2026, 11, 29, tzinfo=timezone.utc)
    again = pf.score_candidates(cfg, conn, LIBRARY, None, later, FakeFactory())
    assert not again.bar_computed and again.bar.model_version == first.bar.model_version and again.scored == 0
    # Labels: three positives give s_pos for a new candidate; negatives stay below three, so s_neg is 0.
    conn.executemany("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (?, 'pos', 1, 'tick', 't')",
                     [(i,) for i in (1, 2, 3)])
    new = _add(conn, "Chromatography candidate new", abstract="Resin study new.")
    pf.score_candidates(cfg, conn, LIBRARY, None, later, FakeFactory())
    f_new = json.loads(conn.execute("SELECT features FROM scores WHERE cand_id = ?", (new,)).fetchone()[0])
    assert f_new["s_pos"] > 0.9 and f_new["s_neg"] == 0
    # A library paper added: a new vector, a new version, a new bar, and every candidate scored again.
    grown = [*LIBRARY, {"item_key": "LIB00009", "title": "Membrane adsorbers", "abstract": "Flow through mode.",
                        "doi": "10.5/lib9"}]
    third = pf.score_candidates(_cfg(tmp_path, grown), conn, grown, None, later, FakeFactory())
    assert third.bar_computed and third.bar.model_version != first.bar.model_version
    assert third.bar.model_version.startswith("cold-2026-11-29-") and third.scored == 5
    assert conn.execute("SELECT COUNT(*) FROM bars").fetchone()[0] == 2
    assert bars.current_bar(conn).model_version == third.bar.model_version
    conn.close()


def test_in_library_candidates_are_not_scored(tmp_path):
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    _add(conn, "Protein A chromatography of monoclonal antibodies", doi="10.5/lib0")   # a library paper
    _add(conn, "Something new", abstract="New things.")
    stats = pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory())
    assert stats.scored == 1
    conn.close()


def test_no_model_is_an_error(tmp_path):
    cfg = replace(_cfg(tmp_path), embedding_model=None)
    conn = _store(cfg)
    with pytest.raises(ValueError, match="embedding_model"):
        pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory())
    conn.close()


def test_profiles_come_from_the_cache_only(tmp_path):
    cfg = _cfg(tmp_path)
    _corpus(cfg)
    matrix, total, missing, note = features.profile_matrix(cfg)
    assert (matrix.shape[0], total, missing, note) == (1, 2, 1, None)
    conn = cache.open_readonly(cfg.embeddings_path)
    assert conn.execute("SELECT COUNT(*) FROM vectors").fetchone()[0] == 1   # nothing embedded by reading
    conn.close()
