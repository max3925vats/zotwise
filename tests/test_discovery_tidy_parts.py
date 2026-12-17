"""`discovery tidy`: its four parts on a store in a temporary folder, the dry run that writes nothing, and the
command under both locks."""

import contextlib
import hashlib
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from zotwise.config import Config
from zotwise.discovery import command
from zotwise.discovery import prefilter as pf
from zotwise.discovery.alerts.parse import ALERT_PARSER_VERSION
from zotwise.discovery.explore.tables import ensure as ensure_explore
from zotwise.discovery.features import candidate_text
from zotwise.discovery.store import open_store, store_path
from zotwise.discovery.tidy import COMPACT_ABOVE, Part, TidyReport, kept_versions, tidy
from zotwise.discovery.vectors import separator_for
from zotwise.exit_codes import EXIT_LOCK
from zotwise.lock import LIBRARY as LIBRARY_LOCK, locks
from zotwise.related import cache
from zotwise.related.embeddings import cache_revision

from related_fakes import FAKE_MODEL, FAKE_REVISION, FakeFactory

NOW = datetime(2026, 12, 17, 6, tzinfo=timezone.utc)
OLD = (NOW - timedelta(days=200)).isoformat()
RECENT = (NOW - timedelta(days=20)).isoformat()
COLD = "cold-2026-12-01-aaaaaaaaaaaa"
OLDER = "cold-2026-11-01-bbbbbbbbbbbb"
OLDEST = "cold-2026-10-01-cccccccccccc"
LIBRARY = [{"item_key": "LIB00001", "title": "Protein A chromatography of antibodies",
            "abstract": "Capture yields and clearance.", "doi": "10.5/lib1", "first_author": {"last": "Doe"}}]


def _cfg(tmp_path: Path, **kw) -> Config:
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data", embedding_model=FAKE_MODEL,
                 embedding_revision=FAKE_REVISION, **kw)
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": LIBRARY, "collections": []}),
                                                         encoding="utf-8")
    return cfg


def _bar(conn, version, kind="cold", at="2026-12-01T00:00:00+00:00", base=None):
    conn.execute("INSERT INTO bars (model_version, kind, bar_title_abstract, bar_title_only, n_title_abstract, "
                 "n_title_only, computed_at, base_version) VALUES (?, ?, 0.5, 0.5, 1, 1, ?, ?)",
                 (version, kind, at, base))


def _cand(conn, cid, title="A paper", abstract="Its abstract.", first_seen=OLD, in_library=0):
    conn.execute("INSERT INTO candidates (cand_id, doi, title, abstract, venue, issns, year, pub_date, authors, "
                 "work_type, is_preprint, abstract_source, title_only, first_seen, last_seen, in_library, title_key, "
                 "arxiv_id) VALUES (?, ?, ?, ?, 'J. Sep.', '[\"0021-9673\"]', 2026, '2026-05-01', "
                 "'[{\"family\": \"Holloway\", \"given\": \"Ann\"}]', 'article', 0, 'crossref', ?, ?, ?, ?, ?, ?)",
                 (cid, f"10.6/p{cid}", title, abstract, int(abstract is None), first_seen, first_seen, in_library,
                  f"key{cid}", f"2605.{cid:05d}"))
    # A weekly sighting, so the weekly scorer takes it up.
    conn.execute("INSERT INTO sightings (cand_id, feed, detail, first_seen, run_id) VALUES (?, 'journal', "
                 "'0021-9673', ?, 'run-weekly')", (cid, first_seen))


def _score(conn, cid, version, above=0, at="2026-12-01T00:00:00+00:00", score=0.1):
    conn.execute("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                 "VALUES (?, ?, ?, ?, ?, ?)", (cid, version, json.dumps({"a": score, "title_only": 0}), score, above,
                                               at))


def _store(cfg):
    return open_store(store_path(cfg.data_dir))


def _versions(conn):
    return {r[0] for r in conn.execute("SELECT DISTINCT model_version FROM scores")}


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---- retired scores -----------------------------------------------------------------------------------------------


def _fit(conn, fit_id, at, active=None):
    conn.execute("INSERT INTO fits (fit_id, kind, base_version, fitted_at, model_kind, active_from) "
                 "VALUES (?, 'run', ?, ?, 'logistic', ?)", (fit_id, COLD, at, active))
    _bar(conn, fit_id, "learned", at, COLD)


def test_retired_scores_go_and_every_version_still_read_stays(tmp_path):
    cfg = _cfg(tmp_path, discovery_slim_after_days=0)
    conn = _store(cfg)
    _bar(conn, OLDEST, at="2026-10-01T00:00:00+00:00")
    _bar(conn, OLDER, at="2026-11-01T00:00:00+00:00")
    _bar(conn, COLD)
    _fit(conn, "learned-2026-11-20-in-use", "2026-11-20T00:00:00+00:00", active="2026-11-20T00:00:00+00:00")
    _fit(conn, "learned-2026-12-10-newest", "2026-12-10T00:00:00+00:00")
    _fit(conn, "learned-2026-11-01-old", "2026-11-01T00:00:00+00:00")
    for cid in range(1, 4):
        _cand(conn, cid, first_seen=RECENT)
        for v in (COLD, OLDER, OLDEST, "learned-2026-11-20-in-use", "learned-2026-12-10-newest",
                  "learned-2026-11-01-old"):
            _score(conn, cid, v)
    conn.commit()
    kept = kept_versions(cfg, conn)
    assert kept == {COLD: "cold score in use", "learned-2026-11-20-in-use": "learned score in use",
                    "learned-2026-12-10-newest": "newest learned fit"}
    report = tidy(cfg, conn, LIBRARY, NOW)
    assert _versions(conn) == {COLD, "learned-2026-11-20-in-use", "learned-2026-12-10-newest"}
    assert "9 score rows under 3 retired versions" in report.parts[0].line
    # Bars and fits stay whatever happens to their scores.
    assert conn.execute("SELECT COUNT(*) FROM bars").fetchone()[0] == 6
    assert conn.execute("SELECT COUNT(*) FROM fits").fetchone()[0] == 3


def test_a_pending_explore_backlog_or_backfill_run_keeps_its_version(tmp_path):
    cfg = _cfg(tmp_path, discovery_slim_after_days=0)
    conn = _store(cfg)
    for i, v in enumerate(("cold-2026-09-01-explore00000", "cold-2026-09-02-backlog00000",
                           "cold-2026-09-03-backfill0000", "cold-2026-09-04-donewindow00", "cold-2026-09-05-triaged0000",
                           OLDER)):
        _bar(conn, v, at=f"2026-09-0{i + 1}T00:00:00+00:00")
    _bar(conn, COLD)
    for cid in range(1, 7):
        _cand(conn, cid, first_seen=RECENT)
        _score(conn, cid, COLD)
    # An explore run with a kept paper above the bar and not triaged yet, under an older version.
    ensure_explore(conn)
    conn.execute("INSERT INTO explore_papers (name, cand_id, seed_doi, source, dropped) "
                 "VALUES ('Multimodal', 1, '10.5/lib1', 'citers', NULL)")
    _score(conn, 1, "cold-2026-09-01-explore00000", above=1)
    # Another explore paper, already triaged: its version is read by nothing still to finish.
    conn.execute("INSERT INTO explore_papers (name, cand_id, seed_doi, source, dropped) "
                 "VALUES ('Multimodal', 5, '10.5/lib1', 'citers', NULL)")
    _score(conn, 5, "cold-2026-09-05-triaged0000", above=1)
    conn.execute("INSERT INTO triage (cand_id, prompt_hash, verdict) VALUES (5, 'h', 'not')")
    # A backlog window still open and a backfill window stopped, each with a batch under its own version, and a
    # finished window whose version is read by nothing.
    for wid, (source, status, version, cid) in enumerate((
            ("alerts", "open", "cold-2026-09-02-backlog00000", 2),
            ("backfill", "stopped", "cold-2026-09-03-backfill0000", 3),
            ("alerts", "done", "cold-2026-09-04-donewindow00", 4)), start=1):
        conn.execute("INSERT INTO backlog_windows (window_id, date_from, date_to, status, recall, created_at, source) "
                     "VALUES (?, ?, '2020-12-31', ?, '[]', ?, ?)", (wid, f"2020-0{wid}-01", status, OLD, source))
        conn.execute("INSERT INTO backlog_batches (batch_no, window_id, kind, model_version) VALUES (?, ?, 'ranked', ?)",
                     (wid, wid, version))
        _score(conn, cid, version)
    _score(conn, 6, OLDER)
    conn.commit()
    tidy(cfg, conn, LIBRARY, NOW)
    assert _versions(conn) == {COLD, "cold-2026-09-01-explore00000", "cold-2026-09-02-backlog00000",
                               "cold-2026-09-03-backfill0000"}


def test_with_no_cold_bar_nothing_is_retired(tmp_path):
    cfg = _cfg(tmp_path, discovery_slim_after_days=0)
    conn = _store(cfg)
    _cand(conn, 1)
    _score(conn, 1, OLDER)
    conn.commit()
    report = tidy(cfg, conn, LIBRARY, NOW)
    assert _versions(conn) == {OLDER} and "no cold bar yet" in report.parts[0].line


# ---- match records ------------------------------------------------------------------------------------------------


def _listing(conn, idx, record, cache_record, doi="10.6/x"):
    conn.execute("INSERT INTO alert_listings (msg_uid, idx, raw_title, match, doi, record) VALUES ('m-1-1', ?, 'T', "
                 "'crossref', ?, ?)", (idx, doi, record))
    conn.execute("INSERT INTO alert_resolve (msg_uid, idx, match, doi, record, match_note) VALUES ('m-1-1', ?, "
                 "'crossref', ?, ?, 'title rank 1')", (idx, doi if cache_record else None, cache_record))


def test_only_a_cache_record_equal_to_its_listings_is_cleared(tmp_path):
    cfg = _cfg(tmp_path, discovery_slim_after_days=0)
    conn = _store(cfg)
    _listing(conn, 0, '{"doi": "10.6/x"}', '{"doi": "10.6/x"}')
    _listing(conn, 1, '{"doi": "10.6/x"}', '{"doi": "10.6/y"}')       # a rematch not applied yet
    _listing(conn, 2, '{"doi": "10.6/x"}', None)                     # the resolver found nothing
    conn.commit()
    report = tidy(cfg, conn, LIBRARY, NOW)
    got = [r[0] for r in conn.execute("SELECT record FROM alert_resolve ORDER BY idx")]
    assert got == [None, '{"doi": "10.6/y"}', None]
    assert report.parts[1].line.startswith("1 rematch cache copies")


# ---- raw alerts ---------------------------------------------------------------------------------------------------


def _message(cfg, conn, uid, fetched, status="parsed", version=ALERT_PARSER_VERSION, size=100):
    rel = f"discovery/alerts_raw/abcd1234/2026-05/7-{uid}.eml"
    path = cfg.data_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    conn.execute("INSERT INTO alert_messages (msg_uid, account, uidvalidity, uid, mailbox, message_id, alert_date, "
                 "path, fetched_at, parsed_at, parser_version, status) VALUES (?, 'abcd1234', 7, ?, 'INBOX', ?, "
                 "'2026-05-02T00:00:00+00:00', ?, ?, ?, ?, ?)",
                 (f"abcd1234-7-{uid}", uid, f"<m{uid}@google.com>", rel, fetched, fetched, version, status))
    return path


def test_only_old_files_of_messages_parsed_at_the_current_version_go(tmp_path):
    cfg = _cfg(tmp_path, discovery_slim_after_days=0)
    conn = _store(cfg)
    gone = _message(cfg, conn, 1, OLD, size=300)
    recent = _message(cfg, conn, 2, RECENT)
    unparsed = _message(cfg, conn, 3, OLD, status="unparsed")
    old_parser = _message(cfg, conn, 4, OLD, version=ALERT_PARSER_VERSION - 1)
    conn.commit()
    report = tidy(cfg, conn, LIBRARY, NOW)
    assert not gone.exists() and recent.exists() and unparsed.exists() and old_parser.exists()
    rows = dict(conn.execute("SELECT uid, raw_removed_at FROM alert_messages").fetchall())
    # The row stays, marked, so a fetch still skips the message.
    assert rows[1] == NOW.isoformat() and rows[2] is None and rows[3] is None and rows[4] is None
    assert report.parts[2].disk == 300


def test_keep_days_zero_keeps_every_file(tmp_path):
    cfg = _cfg(tmp_path, discovery_slim_after_days=0, alerts_raw_keep_days=0)
    conn = _store(cfg)
    path = _message(cfg, conn, 1, OLD)
    conn.commit()
    report = tidy(cfg, conn, LIBRARY, NOW)
    assert path.exists() and "0: every cached file is kept" in report.parts[2].line


# ---- seen records -------------------------------------------------------------------------------------------------


def _scored_store(cfg):
    """Candidates scored by the real scorer with the fake embedder, so their vectors are in the cache under the keys
    scoring wrote."""
    conn = _store(cfg)
    _cand(conn, 1, "Below the bar and old", "Nothing on chromatography.")
    _cand(conn, 2, "Below the bar but recent", "Recent abstract.", first_seen=RECENT)
    _cand(conn, 3, "Triaged long ago", "Judged abstract.")
    _cand(conn, 4, "Labelled long ago", "Labelled abstract.")
    _cand(conn, 5, "Shown long ago", "Shown abstract.")
    _cand(conn, 6, "Ticked into Zotero", "Ticked abstract.")
    _cand(conn, 7, "Out in a batch", "Pending abstract.")
    _cand(conn, 8, "Title only and old", None)
    conn.commit()
    stats = pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory())
    conn.execute("UPDATE scores SET above_bar = 0")
    conn.execute("INSERT INTO triage (cand_id, prompt_hash, verdict) VALUES (3, 'h', 'not')")
    conn.execute("INSERT INTO labels (cand_id, label, weight, source) VALUES (4, 'neg', 1, 'unsaved')")
    conn.execute("INSERT INTO shown (cand_id, note_date, section) VALUES (5, '2026-06-01', 'read')")
    conn.execute("INSERT INTO zotero_adds (cand_id, item_key, outcome) VALUES (6, 'ZK', 'added')")
    from zotwise.discovery.triage.store import ensure_tables
    ensure_tables(conn)
    conn.execute("INSERT INTO triage_batches (batch_id, purpose, cand_ids, status) VALUES ('b1', 'triage', '[7]', "
                 "'submitted')")
    conn.commit()
    return conn, stats.bar.model_version


def _vector_shas(cfg):
    conn = cache.open_readonly(cfg.embeddings_path)
    try:
        return cache.cached_shas(conn, FAKE_MODEL, cache_revision(FAKE_MODEL, FAKE_REVISION))
    finally:
        conn.close()


def test_a_seen_record_keeps_what_it_is_and_drops_its_text_scores_and_vector(tmp_path):
    cfg = _cfg(tmp_path)
    conn, version = _scored_store(cfg)
    sep = separator_for(cfg.embedding_model)
    texts = {int(r["cand_id"]): candidate_text(r, sep) for r in conn.execute("SELECT * FROM candidates")}
    _score(conn, 1, OLDER)          # an older row the paper loses; the row under the score in use judged it
    conn.commit()
    before = _vector_shas(cfg)
    assert cache.profile_sha(texts[1]) in before and cache.profile_sha(texts[8]) in before
    report = tidy(cfg, conn, LIBRARY, NOW)
    slim = {int(r[0]) for r in conn.execute("SELECT cand_id FROM candidates WHERE slimmed_at IS NOT NULL")}
    assert slim == {1, 8}
    row = conn.execute("SELECT * FROM candidates WHERE cand_id = 1").fetchone()
    assert (row["doi"], row["arxiv_id"], row["title"], row["title_key"], row["year"], row["pub_date"],
            row["work_type"], row["is_preprint"], row["first_seen"], row["last_seen"]) == \
        ("10.6/p1", "2605.00001", "Below the bar and old", "key1", 2026, "2026-05-01", "article", 0, OLD, OLD)
    assert (row["abstract"], row["authors"], row["venue"], row["issns"], row["abstract_source"]) == (None,) * 5
    assert row["slimmed_at"] == NOW.isoformat()
    scores = conn.execute("SELECT model_version, features, score, above_bar FROM scores WHERE cand_id = 1").fetchall()
    assert [tuple(s) for s in scores] == [(version, None, scores[0]["score"], 0)] and scores[0]["score"] is not None
    after = _vector_shas(cfg)
    assert cache.profile_sha(texts[1]) not in after and cache.profile_sha(texts[8]) not in after
    for kept in (2, 3, 4, 5, 6, 7):
        assert cache.profile_sha(texts[kept]) in after
        assert conn.execute("SELECT abstract FROM candidates WHERE cand_id = ?", (kept,)).fetchone()[0]
    assert "2 papers first seen over 183 days ago" in report.parts[3].line and "2 vectors dropped" in report.parts[3].line


def test_a_paper_above_the_bar_under_the_score_in_use_is_not_slimmed(tmp_path):
    cfg = _cfg(tmp_path)
    conn, version = _scored_store(cfg)
    conn.execute("UPDATE scores SET above_bar = 1 WHERE cand_id = 1 AND model_version = ?", (version,))
    # Below the bar under an older version scored later does not count: the score in use judged it.
    _score(conn, 1, OLDER, above=0, at="2026-12-16T00:00:00+00:00")
    conn.commit()
    tidy(cfg, conn, LIBRARY, NOW)
    assert conn.execute("SELECT slimmed_at FROM candidates WHERE cand_id = 1").fetchone()[0] is None


def test_a_vector_another_paper_still_needs_is_kept(tmp_path):
    cfg = _cfg(tmp_path)
    conn, _ = _scored_store(cfg)
    # A recent paper with the same text as the old one shares its vector.
    _cand(conn, 9, "Below the bar and old", "Nothing on chromatography.", first_seen=RECENT)
    conn.commit()
    sep = separator_for(cfg.embedding_model)
    text = candidate_text(conn.execute("SELECT * FROM candidates WHERE cand_id = 1").fetchone(), sep)
    tidy(cfg, conn, LIBRARY, NOW)
    assert conn.execute("SELECT slimmed_at FROM candidates WHERE cand_id = 1").fetchone()[0] is not None
    assert cache.profile_sha(text) in _vector_shas(cfg)


def test_slim_after_zero_turns_slimming_off(tmp_path):
    cfg = _cfg(tmp_path, discovery_slim_after_days=0)
    conn, _ = _scored_store(cfg)
    report = tidy(cfg, conn, LIBRARY, NOW)
    assert conn.execute("SELECT COUNT(*) FROM candidates WHERE slimmed_at IS NOT NULL").fetchone()[0] == 0
    assert "is 0" in report.parts[3].line


# ---- the dry run and the command ----------------------------------------------------------------------------------


def _main(argv):
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = command.discovery_main(argv, out)
    return code, out.getvalue() + err.getvalue()


def _full_store(cfg):
    conn, _ = _scored_store(cfg)
    _bar(conn, OLDER, at="2026-01-01T00:00:00+00:00")
    _score(conn, 2, OLDER)
    _listing(conn, 0, '{"doi": "10.6/x"}', '{"doi": "10.6/x"}')
    eml = _message(cfg, conn, 1, OLD)
    conn.commit()
    conn.close()
    return eml


def test_dry_run_writes_nothing_and_says_what_each_part_would_remove(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    eml = _full_store(cfg)
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    store, vectors = store_path(cfg.data_dir), cfg.embeddings_path
    before = {p: _sha(p) for p in (store, vectors, eml)}
    code, text = _main(["tidy", "-n"])
    assert code == 0
    assert {p: _sha(p) for p in (store, vectors, eml)} == before
    assert not Path(str(store) + "-wal").exists() or Path(str(store) + "-wal").stat().st_size == 0
    assert "dry run, nothing written; space estimated" in text
    assert "Retired scores: 1 score rows under 1 retired versions; would re-score 0, keep 0" in text
    assert "Match records: 1 rematch cache copies" in text
    assert "Raw alerts: 1 cached files" in text and "on disk" in text
    assert "Seen records: 2 papers" in text and "in the embedding cache" in text
    # The real run then does what the dry run said.
    code, real = _main(["tidy"])
    assert code == 0 and not eml.exists()
    assert "space from the size of what each part removed" in real and "Seen records: 2 papers" in real


def test_the_tidy_refuses_while_a_lock_is_held(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _full_store(cfg)
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    with locks(cfg.data_dir, (LIBRARY_LOCK,), "someone else", lambda m: None):
        code, text = _main(["tidy"])
    assert code == EXIT_LOCK
    conn = _store(cfg)
    assert conn.execute("SELECT COUNT(*) FROM candidates WHERE slimmed_at IS NOT NULL").fetchone()[0] == 0


@pytest.mark.parametrize("free, suggested", [(COMPACT_ABOVE + 1, True), (COMPACT_ABOVE, False)])
def test_the_summary_suggests_compact_above_200_mb_free(free, suggested):
    report = TidyReport(False, [Part("Retired scores", "x")], free_store=free, free_cache=0)
    assert ("`zotwise discovery compact`" in report.summary()) is suggested


def test_a_dry_run_reads_a_store_not_upgraded_yet_and_leaves_it_as_it_was(tmp_path):
    # The real store stays at its old schema until a read-write open; the first `tidy -n` comes before that.
    import sqlite3 as _sqlite3
    from zotwise.discovery.store import open_store as _open, store_path as _path
    from zotwise.discovery.tidy import tidy_command
    from zotwise.config import Config
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data")
    conn = _open(_path(cfg.data_dir))
    conn.execute("INSERT INTO candidates (cand_id, title, first_seen, in_library) VALUES (1, 't', '2020-01-01', 0)")
    conn.execute("ALTER TABLE candidates DROP COLUMN slimmed_at")
    conn.execute("ALTER TABLE alert_messages DROP COLUMN raw_removed_at")
    conn.execute("PRAGMA user_version = 17")
    conn.commit()
    conn.close()
    before = _path(cfg.data_dir).read_bytes()
    out = io.StringIO()
    assert tidy_command(cfg, [], True, datetime(2026, 12, 17, tzinfo=timezone.utc), out) == 0
    assert "Seen records" in out.getvalue()
    assert _path(cfg.data_dir).read_bytes() == before
    cols = {r[1] for r in _sqlite3.connect(_path(cfg.data_dir)).execute("PRAGMA table_info(candidates)")}
    assert "slimmed_at" not in cols


def test_a_dry_run_takes_no_lock_and_refuses_while_a_run_holds_one(tmp_path, monkeypatch):
    import os
    from zotwise.lock import DISCOVERY, lock_path
    cfg = _cfg(tmp_path)
    _full_store(cfg)
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    history = cfg.data_dir / "logs" / "lock_history"
    code, _ = _main(["tidy", "-n"])
    assert code == 0 and not history.exists()        # a lock taken would be a line there
    # Another live process (this test's parent) holds the discovery lock, as a run would.
    lock_path(cfg.data_dir, DISCOVERY).write_text(f"pid {os.getppid()} discovery run 20261217T020000Z-discovery-collect\n")
    code, text = _main(["tidy", "-n"])
    assert code == 5 and "lock is held" in text and "Seen records" not in text
