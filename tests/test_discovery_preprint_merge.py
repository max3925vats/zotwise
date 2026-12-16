"""A preprint and its published version as one candidate, and a library preprint's published version flagged and
listed in its own note section. Synthetic records only."""

from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from zotwise.config import Config
from zotwise.discovery import library_preprints
from zotwise.discovery.explore import tables as explore_tables
from zotwise.discovery.store import SCHEMA_VERSION, Candidate, mark_in_library, open_store, store_path, upsert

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
    conn.execute("INSERT INTO rank_unscored (cand_id, model_version, tried_at) VALUES (?, 'v0', 't')", (cid,))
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
    # A rank's mark goes with the scores: the merged candidate is ranked afresh, and no mark is left behind.
    assert conn.execute("SELECT COUNT(*) FROM rank_unscored").fetchone()[0] == 0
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


def _held_added_explored(conn, cid, name="ex1", item="PRE00001"):
    explore_tables.ensure(conn)
    conn.execute("INSERT INTO held_for_explore (cand_id, reason, held_at) VALUES (?, 'lookback', 't')", (cid,))
    conn.execute("INSERT INTO zotero_adds (cand_id, item_key, outcome, added_at, note_file) "
                 "VALUES (?, ?, 'added', 't', 'n.md')", (cid, item))
    conn.execute("INSERT INTO explore_papers (name, cand_id, seed_doi, source) VALUES (?, ?, '10.5/seed', 'citers')",
                 (name, cid))
    conn.commit()


def _run(conn, run_id, kind):
    conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 (run_id, kind, NOW.isoformat(), NOW.isoformat(), "ok", "{}"))
    conn.commit()


def test_a_merge_moves_the_hold_the_zotero_add_and_explore_membership(tmp_path):
    conn = open_store(store_path(tmp_path))
    pre_id = _seed_preprint(conn)
    _held_added_explored(conn, pre_id)
    moved = Counter()
    # The published version comes in through a backlog run, not the weekly feeds: the hold goes with the paper.
    _run(conn, "run-2", "backlog")
    pub_id = upsert(conn, _cand(PUB, preprint_doi=PRE), "scholar_alert", "msg-1", "run-2", NOW, moved=moved)
    for table in ("held_for_explore", "zotero_adds", "explore_papers"):
        ids = [r[0] for r in conn.execute(f"SELECT cand_id FROM {table}")]
        assert ids == [pub_id], table
        assert moved[table] == 1, table


def test_a_merge_keeps_the_published_candidates_own_rows(tmp_path):
    conn = open_store(store_path(tmp_path))
    pre_id = _seed_preprint(conn)
    _held_added_explored(conn, pre_id)
    pub_id = upsert(conn, _cand(PUB), "journal", "issn", "run-1", NOW)
    conn.execute("INSERT INTO zotero_adds (cand_id, item_key, outcome, added_at, note_file) "
                 "VALUES (?, 'PUB00001', 'already', 't', 'm.md')", (pub_id,))
    conn.commit()
    upsert(conn, _cand(PUB, preprint_doi=PRE), "scholar_alert", "msg-1", "run-2", NOW, moved=Counter())
    assert [tuple(r) for r in conn.execute("SELECT cand_id, item_key FROM zotero_adds")] == [(pub_id, "PUB00001")]
    for table in ("held_for_explore", "zotero_adds", "explore_papers"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE cand_id = ?", (pre_id,)).fetchone()[0] == 0


def _held_preprint(conn):
    pre_id = upsert(conn, _cand(PRE, is_preprint=True), "citation", "10.5/seed", "explore-1", NOW)
    conn.execute("INSERT INTO held_for_explore (cand_id, reason, held_at) VALUES (?, 'lookback', 't')", (pre_id,))
    conn.commit()
    return pre_id


def _held(conn):
    return [r[0] for r in conn.execute("SELECT cand_id FROM held_for_explore")]


def test_a_merge_carries_the_explore_hold_when_only_explore_saw_the_published_version(tmp_path):
    conn = open_store(store_path(tmp_path))
    explore_tables.ensure(conn)
    _run(conn, "explore-1", "explore")
    pre_id = _held_preprint(conn)
    pub_id = upsert(conn, _cand(PUB), "citation", "10.5/other", "explore-1", NOW)
    moved = Counter()
    upsert(conn, _cand(PUB, preprint_doi=PRE), "citation", "10.5/third", "explore-1", NOW, moved=moved)
    assert pub_id != pre_id and _held(conn) == [pub_id] and moved["held_for_explore"] == 1


def test_a_merge_drops_the_hold_when_the_weekly_feeds_sighted_the_published_version(tmp_path):
    # Sighted by a weekly run before the merge: the merged paper is due in the weekly triage like any new paper.
    conn = open_store(store_path(tmp_path))
    explore_tables.ensure(conn)
    _run(conn, "explore-1", "explore")
    _run(conn, "week-1", "run")
    pre_id = _held_preprint(conn)
    pub_id = upsert(conn, _cand(PUB), "journal", "0021-9673", "week-1", NOW, weekly=True)
    moved = Counter()
    upsert(conn, _cand(PUB, preprint_doi=PRE), "citation", "10.5/third", "explore-1", NOW, moved=moved)
    assert pub_id != pre_id and _held(conn) == [] and moved["held_for_explore"] == 0
    assert moved["holds dropped"] == 1
    # The counts print as "<key> <n>" in a comma list, so the key is a short label like the table names.
    from zotwise.discovery.backlog.match import LinkReport, link_lines
    line = link_lines(LinkReport(run_id="b1", preprint_moves=dict(moved)))[-1]
    assert "holds dropped 1" in line and ":" not in line.split(": ", 1)[1], line


def test_a_merge_by_a_weekly_sighting_of_the_published_version_drops_the_hold(tmp_path):
    # The weekly feed that brings the published version in is the sighting itself.
    conn = open_store(store_path(tmp_path))
    explore_tables.ensure(conn)
    _run(conn, "explore-1", "explore")
    _held_preprint(conn)
    upsert(conn, _cand(PUB, preprint_doi=PRE), "journal", "0021-9673", "week-2", NOW, weekly=True, moved=Counter())
    assert _held(conn) == []


def test_the_migration_clears_rows_an_earlier_merge_left_on_no_paper(tmp_path, capsys):
    path = store_path(tmp_path)
    conn = open_store(path)
    gone = _seed_preprint(conn)
    kept = upsert(conn, _cand(PUB), "journal", "issn", "run-1", NOW)
    _held_added_explored(conn, gone)
    _held_added_explored(conn, kept, item="PUB00001")
    # As a merge before the fix left them: the candidate gone, its rows still there.
    conn.execute("DELETE FROM candidates WHERE cand_id = ?", (gone,))
    conn.execute("PRAGMA user_version = 14")
    conn.commit()
    conn.close()
    conn = open_store(path)
    for table in ("held_for_explore", "zotero_adds", "explore_papers"):
        assert [r[0] for r in conn.execute(f"SELECT cand_id FROM {table}")] == [kept], table
    assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == SCHEMA_VERSION
    assert "3 rows of merged-away papers" in capsys.readouterr().err
