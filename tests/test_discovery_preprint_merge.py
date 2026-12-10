"""A preprint and its published version as one candidate, and a library preprint's published version flagged and
listed in its own note section. Synthetic records only."""

from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from zotwise.config import Config
from zotwise.discovery import library_preprints
from zotwise.discovery.store import Candidate, mark_in_library, open_store, store_path, upsert

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
PRE, PUB = "10.26434/chemrxiv-2021-abc12-v2", "10.1021/acs.jcim.2c00001"
TITLE = "Learning contact maps for antibody chromatography"


def _cand(doi, preprint_doi=None, is_preprint=False):
    return Candidate(title=TITLE, doi=doi, authors=({"family": "Holloway", "given": "B"},), year=2026,
                     is_preprint=is_preprint, preprint_doi=preprint_doi)


def _seed_preprint(conn):
    cid = upsert(conn, _cand(PRE, is_preprint=True), "preprint", "chemrxiv", "run-1", NOW)
    conn.execute("INSERT INTO triage (cand_id, prompt_hash, verdict, reason, time) VALUES (?, 'h', 'close', 'r', 't')",
                 (cid,))
    conn.execute("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (?, 'pos', 1.0, 'tick', 't')", (cid,))
    conn.execute("INSERT INTO shown (cand_id, note_date, section, doi) VALUES (?, '2026-11-22', 'preprint', ?)",
                 (cid, PRE))
    conn.execute("INSERT INTO scores (cand_id, model_version, score) VALUES (?, 'v1', 0.5)", (cid,))
    conn.commit()
    return cid


def test_a_published_version_takes_its_preprints_candidate_in(tmp_path):
    conn = open_store(store_path(tmp_path))
    pre_id = _seed_preprint(conn)
    moved = Counter()
    pub_id = upsert(conn, _cand(PUB, preprint_doi=PRE), "scholar_alert", "msg-1", "run-2", NOW, moved=moved)
    assert pub_id != pre_id
    assert conn.execute("SELECT COUNT(*) FROM candidates WHERE cand_id = ?", (pre_id,)).fetchone()[0] == 0
    row = conn.execute("SELECT doi, preprint_doi FROM candidates WHERE cand_id = ?", (pub_id,)).fetchone()
    assert tuple(row) == (PUB, PRE)
    feeds = {r[0] for r in conn.execute("SELECT feed FROM sightings WHERE cand_id = ?", (pub_id,))}
    assert feeds == {"preprint", "scholar_alert"}
    assert conn.execute("SELECT verdict FROM triage WHERE cand_id = ?", (pub_id,)).fetchone()[0] == "close"
    assert conn.execute("SELECT source FROM labels WHERE cand_id = ?", (pub_id,)).fetchone()[0] == "tick"
    assert conn.execute("SELECT COUNT(*) FROM shown WHERE cand_id = ?", (pub_id,)).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM scores WHERE cand_id IN (?, ?)", (pre_id, pub_id)).fetchone()[0] == 0
    assert moved["sightings"] == 1 and moved["triage"] == 1 and moved["labels"] == 1 and moved["candidates merged"] == 1


def test_the_published_candidates_own_verdict_and_label_win(tmp_path):
    conn = open_store(store_path(tmp_path))
    _seed_preprint(conn)
    pub_id = upsert(conn, _cand(PUB), "journal", "issn", "run-1", NOW)
    conn.execute("INSERT INTO triage (cand_id, prompt_hash, verdict, reason, time) VALUES (?, 'h2', 'adjacent', 'r', 't')",
                 (pub_id,))
    conn.execute("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (?, 'neg', 1.0, 'unsaved', 't')",
                 (pub_id,))
    conn.commit()
    moved = Counter()
    assert upsert(conn, _cand(PUB, preprint_doi=PRE), "scholar_alert", "msg-1", "run-2", NOW, moved=moved) == pub_id
    assert [r[0] for r in conn.execute("SELECT verdict FROM triage WHERE cand_id = ?", (pub_id,))] == ["adjacent"]
    assert conn.execute("SELECT source FROM labels WHERE cand_id = ?", (pub_id,)).fetchone()[0] == "unsaved"
    assert moved["triage kept on the published"] == 1 and moved["labels kept on the published"] == 1


def _flagged(tmp_path):
    conn = open_store(store_path(tmp_path))
    upsert(conn, _cand(PUB, preprint_doi=PRE), "scholar_alert", "msg-1", "run-2", NOW)
    items = [{"doi": PRE, "title": "Contact maps (preprint)", "first_author": {"last": "Holloway"}}]
    mark_in_library(conn, items)
    return conn


def test_mark_in_library_counts_a_library_preprint_and_flags_the_published_version(tmp_path):
    conn = _flagged(tmp_path)
    row = conn.execute("SELECT in_library, library_has_preprint, library_preprint_title FROM candidates").fetchone()
    assert tuple(row) == (1, 1, "Contact maps (preprint)")
    # The published version itself in the library: in the library, no flag.
    mark_in_library(conn, [{"doi": PUB, "title": TITLE}])
    assert tuple(conn.execute("SELECT in_library, library_has_preprint FROM candidates").fetchone()) == (1, 0)


def test_the_sunday_section_lists_it_once_with_both_dois(tmp_path):
    conn = _flagged(tmp_path)
    rows = library_preprints.due(conn, weekly=True)
    text = "\n".join(library_preprints.lines(rows))
    assert text.startswith("## Published version of a preprint in your library")
    assert f"(https://doi.org/{PUB})" in text and f"[{PRE}](https://doi.org/{PRE})" in text
    assert "in your library as Contact maps (preprint)." in text
    library_preprints.record_shown(conn, rows, "2026-12-06", "Discovery/2026-12-06 Discovery.md")
    assert library_preprints.due(conn, weekly=True) == []
    assert library_preprints.due(conn, weekly=False) == []


def test_the_backlog_lists_its_own_in_one_note(tmp_path):
    conn = open_store(store_path(tmp_path / "data"))
    conn.execute("INSERT INTO runs (run_id, kind) VALUES ('backlog-1', 'backlog')")
    upsert(conn, _cand(PUB, preprint_doi=PRE), "scholar_alert", "msg-1", "backlog-1", NOW)
    mark_in_library(conn, [{"doi": PRE, "title": "Contact maps (preprint)"}])
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data")
    written = {}

    def write(path: Path, text: str) -> None:
        written[path.name] = text

    line = library_preprints.write_backlog_note(cfg, conn, "2026-12-01", write)
    assert "1 listed" in line
    assert f"https://doi.org/{PUB}" in written[library_preprints.BACKLOG_NOTE]
    assert library_preprints.write_backlog_note(cfg, conn, "2026-12-02", write) == ""


def test_a_preprint_in_a_batch_still_out_is_not_merged(tmp_path):
    from zotwise.discovery.triage.store import ensure_tables
    conn = open_store(store_path(tmp_path))
    ensure_tables(conn)
    pre_id = _seed_preprint(conn)
    conn.execute("INSERT INTO triage_batches (batch_id, purpose, cand_ids, status) VALUES ('b1', 'triage', ?, "
                 "'submitted')", (f"[{pre_id}]",))
    conn.commit()
    moved = Counter()
    upsert(conn, _cand(PUB, preprint_doi=PRE), "scholar_alert", "msg-1", "run-2", NOW, moved=moved)
    assert conn.execute("SELECT COUNT(*) FROM candidates WHERE cand_id = ?", (pre_id,)).fetchone()[0] == 1
    assert moved["merges waiting for a batch"] == 1
