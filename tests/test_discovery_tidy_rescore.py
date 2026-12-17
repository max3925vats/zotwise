"""`discovery tidy`, retired scores: a paper whose every score row is under a retired version is scored again under
the score in use from its cached vector before those rows go, so no paper is left with no score at all."""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from zotwise.config import Config
from zotwise.discovery import prefilter as pf
from zotwise.discovery.store import open_store, open_store_readonly, store_path
from zotwise.discovery.tidy import tidy

from related_fakes import FAKE_MODEL, FAKE_REVISION, FakeFactory

NOW = datetime(2026, 12, 17, 6, tzinfo=timezone.utc)
RECENT = (NOW - timedelta(days=20)).isoformat()
OLDER = "cold-2026-11-01-bbbbbbbb"
LIBRARY = [{"item_key": "LIB00001", "title": "Protein A chromatography of antibodies",
            "abstract": "Capture yields and clearance.", "doi": "10.5/lib1", "first_author": {"last": "Doe"}}]


def _cfg(tmp_path: Path) -> Config:
    # Slimming off: these tests are about part 1 alone.
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data", embedding_model=FAKE_MODEL,
                 embedding_revision=FAKE_REVISION, discovery_slim_after_days=0)
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": LIBRARY, "collections": []}),
                                                         encoding="utf-8")
    return cfg


def _cand(conn, cid, title, abstract="Its abstract.", run_id="run-weekly"):
    conn.execute("INSERT INTO candidates (cand_id, doi, title, abstract, year, work_type, is_preprint, title_only, "
                 "first_seen, last_seen, in_library, title_key) VALUES (?, ?, ?, ?, 2026, 'article', 0, ?, ?, ?, 0, ?)",
                 (cid, f"10.6/p{cid}", title, abstract, int(abstract is None), RECENT, RECENT, f"key{cid}"))
    conn.execute("INSERT INTO sightings (cand_id, feed, detail, first_seen, run_id) VALUES (?, 'journal', "
                 "'0021-9673', ?, ?)", (cid, RECENT, run_id))


def _old_row(conn, cid, score=0.42):
    conn.execute("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                 "VALUES (?, ?, '{\"a\": 0.42, \"title_only\": 0}', ?, 0, '2026-11-01T00:00:00+00:00')",
                 (cid, OLDER, score))
    conn.execute("INSERT OR IGNORE INTO bars (model_version, kind, bar_title_abstract, bar_title_only, "
                 "n_title_abstract, n_title_only, computed_at) VALUES (?, 'cold', 0.5, 0.5, 1, 1, "
                 "'2026-11-01T00:00:00+00:00')", (OLDER,))


def _store(cfg):
    """Papers 1 to 3 scored by the real scorer with the fake embedder, so their vectors are cached and the cold bar
    in use is the one this library gives. Paper 1 then loses its row under it (an orphan: its only row is under a
    retired version); paper 2 keeps it and gains an old row; paper 3 is a seen record whose one row is old; paper 4
    came after scoring, so its text was never embedded."""
    conn = open_store(store_path(cfg.data_dir))
    _cand(conn, 1, "Multimodal chromatography of antibodies", "Ligand binding and elution.")
    _cand(conn, 2, "Antibody capture on protein A", "Capture yields.")
    _cand(conn, 3, "A seen record", "Its abstract.")
    # A backlog-only paper: the weekly scorer leaves it alone, the tidy's re-score does not.
    conn.execute("INSERT INTO runs (run_id, kind, start, outcome) VALUES ('run-backlog', 'backlog', ?, 'ok')",
                 (RECENT,))
    _cand(conn, 5, "Chromatography of antibodies on mixed mode resins", "Backlog abstract.", run_id="run-backlog")
    conn.commit()
    pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory())
    pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory(), only=frozenset({5}))
    version = conn.execute("SELECT model_version FROM bars WHERE kind = 'cold' ORDER BY computed_at DESC").fetchone()[0]
    first = {int(r[0]): (r[1], r[2]) for r in conn.execute(
        "SELECT cand_id, score, above_bar FROM scores WHERE model_version = ?", (version,))}
    for cid in (1, 3, 5):
        conn.execute("DELETE FROM scores WHERE cand_id = ?", (cid,))
        _old_row(conn, cid)
    _old_row(conn, 2)
    conn.execute("UPDATE candidates SET slimmed_at = ?, abstract = NULL WHERE cand_id = 3", (RECENT,))
    _cand(conn, 4, "Never embedded", "No vector for this text.")
    _old_row(conn, 4)
    conn.commit()
    return conn, version, first


def _rows(conn, cid):
    return {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT model_version, score, above_bar FROM scores WHERE cand_id = ?", (cid,))}


@pytest.fixture
def no_model(monkeypatch):
    """Armed once the store is built (its setup scores with the fake embedder): from then on any attempt to load or
    construct the embedding model, or to embed a text, fails the test."""
    def refuse(*args, **kwargs):
        raise AssertionError("the tidy must not load the embedding model or embed a text")

    def arm():
        from zotwise.discovery import vectors
        from zotwise.related import embeddings
        monkeypatch.setattr(embeddings, "load_embedder", refuse)
        monkeypatch.setattr(vectors, "load_embedder", refuse, raising=False)
        monkeypatch.setattr(vectors, "embed_profiles", refuse)
        monkeypatch.setattr(vectors, "embed_texts", refuse)
        monkeypatch.setattr(vectors, "embed_library", refuse)
        monkeypatch.setattr(pf, "embed_texts", refuse)
        monkeypatch.setattr(pf, "embed_library", refuse)
    return arm


def test_an_orphan_is_scored_again_under_the_score_in_use_before_its_old_row_goes(tmp_path, no_model):
    cfg = _cfg(tmp_path)
    conn, version, first = _store(cfg)
    no_model()
    report = tidy(cfg, conn, LIBRARY, NOW)
    # The same score a run gave it, from the same features and the same cached vector.
    assert _rows(conn, 1) == {version: first[1]}
    assert json.loads(conn.execute("SELECT features FROM scores WHERE cand_id = 1").fetchone()[0])["a"] == first[1][0]
    # A backlog-only paper is scored again too.
    assert _rows(conn, 5) == {version: first[5]}
    assert "re-scored 2, kept 1 (no cached vector)" in report.parts[0].line


def test_a_paper_with_no_cached_vector_keeps_its_old_row(tmp_path, no_model):
    cfg = _cfg(tmp_path)
    conn, _, _ = _store(cfg)
    no_model()
    tidy(cfg, conn, LIBRARY, NOW)
    assert _rows(conn, 4) == {OLDER: (0.42, 0)}


def test_a_seen_record_is_untouched(tmp_path, no_model):
    cfg = _cfg(tmp_path)
    conn, _, _ = _store(cfg)
    no_model()
    tidy(cfg, conn, LIBRARY, NOW)
    assert _rows(conn, 3) == {OLDER: (0.42, 0)}


def test_a_paper_with_a_row_under_a_kept_version_is_not_scored_again(tmp_path, no_model):
    cfg = _cfg(tmp_path)
    conn, version, first = _store(cfg)
    no_model()
    stamp = conn.execute("SELECT scored_at FROM scores WHERE cand_id = 2 AND model_version = ?",
                         (version,)).fetchone()[0]
    conn.execute("UPDATE scores SET scored_at = '2026-12-01T00:00:00+00:00' WHERE cand_id = 2 AND model_version = ?",
                 (version,))
    conn.commit()
    tidy(cfg, conn, LIBRARY, NOW)
    # Its old row goes; its row under the score in use is the one it had, not written afresh.
    assert _rows(conn, 2) == {version: first[2]} and stamp
    assert conn.execute("SELECT scored_at FROM scores WHERE cand_id = 2").fetchone()[0] == "2026-12-01T00:00:00+00:00"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_a_dry_run_says_what_it_would_score_again_and_writes_nothing(tmp_path, no_model):
    cfg = _cfg(tmp_path)
    conn, _, _ = _store(cfg)
    no_model()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    path = store_path(cfg.data_dir)
    before = (_sha(path), _sha(cfg.embeddings_path))
    ro = open_store_readonly(path)
    report = tidy(cfg, ro, LIBRARY, NOW, dry_run=True)
    ro.close()
    assert (_sha(path), _sha(cfg.embeddings_path)) == before
    line = report.parts[0].line
    assert "would re-score 2, keep 1 (no cached vector)" in line
    # The old rows of the papers kept are not counted among those that would go: 2 of the 5 old rows stay
    # (paper 4's, kept; paper 3's, a seen record's).
    assert line.startswith("3 score rows under 1 retired versions")


def test_when_the_library_vectors_changed_since_the_bar_every_orphan_keeps_its_row(tmp_path, no_model):
    cfg = _cfg(tmp_path)
    conn, version, _ = _store(cfg)
    no_model()
    # A cold bar in use whose library is not today's: scoring under it now would not be the score it stands for.
    conn.execute("UPDATE bars SET model_version = 'cold-2026-12-20-00000000', computed_at = '2026-12-20T00:00:00' "
                 "WHERE model_version = ?", (version,))
    conn.execute("UPDATE scores SET model_version = 'cold-2026-12-20-00000000' WHERE model_version = ?", (version,))
    conn.commit()
    report = tidy(cfg, conn, LIBRARY, NOW)
    assert _rows(conn, 1) == {OLDER: (0.42, 0)} and _rows(conn, 5) == {OLDER: (0.42, 0)}
    assert "re-scored 0, kept 3" in report.parts[0].line and "library vectors changed" in report.parts[0].line
