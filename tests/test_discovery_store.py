"""The candidates store: tables, merging, in_library."""

import dataclasses
import json
import sqlite3
from datetime import datetime, timedelta, timezone

from zotwise.discovery.store import (SCHEMA_VERSION, BY_KEY, BY_KEY_WITHOUT_DOI, TABLES, Candidate, candidate_count, mark_in_library, open_store,
                                      open_store_readonly, store_path, title_key, upsert)

T0 = datetime(2026, 11, 22, 6, tzinfo=timezone.utc)
SMITH = ({"family": "Smith", "given": "Jane"},)


def _store(tmp_path):
    return open_store(store_path(tmp_path))


def test_creates_the_tables_with_their_columns(tmp_path):
    conn = _store(tmp_path)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert set(TABLES) <= tables and len(TABLES) == 28
    cols = {r[1] for r in conn.execute("PRAGMA table_info(candidates)")}
    assert cols == {"cand_id", "doi", "openalex_id", "title", "abstract", "venue", "issns", "year", "pub_date",
                    "authors", "work_type", "is_preprint", "abstract_source", "title_only", "first_seen",
                    "last_seen", "in_library", "title_key", "library_cites", "enriched_at", "primary_topic_id",
                    "language", "preprint_doi", "library_has_preprint", "library_preprint_title", "retracted", "arxiv_id", "pmid", "pmcid", "isbn",
                    "published_checked_at", "published_source", "slimmed_at"}
    assert "raw_removed_at" in {r[1] for r in conn.execute("PRAGMA table_info(alert_messages)")}
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 18
    conn.close()
    open_store(store_path(tmp_path)).close()      # reopening an existing store changes nothing


def test_an_older_zotwise_never_stamps_a_newer_store_back(tmp_path):
    # A store a newer zotwise already moved past this code's schema (a long-running process, such as an app server
    # started before an update, opening it afterwards) keeps its number: stamping it down would make the next
    # newer open run its migrations again and the dry-run check report an upgrade still to come.
    conn = _store(tmp_path)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()
    conn = _store(tmp_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION + 1
    conn.close()


def test_readonly_open_never_creates(tmp_path):
    assert open_store_readonly(store_path(tmp_path)) is None and not store_path(tmp_path).exists()
    assert candidate_count(None) == 0


def test_merges_by_doi_and_normalises_it(tmp_path):
    conn = _store(tmp_path)
    a = upsert(conn, Candidate("Protein A capture", doi="https://doi.org/10.1/ABC", authors=SMITH),
               "journal", "1234-5678", "r1", T0)
    b = upsert(conn, Candidate("Protein A Capture.", doi="10.1/abc", abstract="We capture.",
                               abstract_source="crossref", venue="J. Chrom."), "topic", "T1", "r1",
               T0 + timedelta(days=1))
    assert a == b and candidate_count(conn) == 1
    row = conn.execute("SELECT * FROM candidates").fetchone()
    assert row["doi"] == "10.1/abc" and row["title"] == "Protein A capture"          # the first value stays
    assert row["abstract"] == "We capture." and row["abstract_source"] == "crossref" and row["title_only"] == 0
    assert row["first_seen"] == T0.isoformat() and row["last_seen"] == (T0 + timedelta(days=1)).isoformat()
    sightings = conn.execute("SELECT feed, detail FROM sightings ORDER BY feed").fetchall()
    assert [tuple(s) for s in sightings] == [("journal", "1234-5678"), ("topic", "T1")]


def test_merges_by_title_and_first_author_when_a_doi_is_missing(tmp_path):
    conn = _store(tmp_path)
    a = upsert(conn, Candidate("Viral clearance by   filtration!", authors=({"family": "Müller"},)),
               "alert", "m1", "r1", T0)
    b = upsert(conn, Candidate("Viral Clearance by Filtration", doi="10.2/x", authors=({"family": "Muller"},)),
               "journal", "1", "r1", T0)
    assert a == b and conn.execute("SELECT doi FROM candidates").fetchone()[0] == "10.2/x"
    # Another first author is another paper.
    c = upsert(conn, Candidate("Viral clearance by filtration", authors=({"family": "Jones"},)), "alert", "m2",
               "r1", T0)
    assert c != a and candidate_count(conn) == 2


def test_two_dois_under_one_title_stay_two_works(tmp_path):
    conn = _store(tmp_path)
    a = upsert(conn, Candidate("Same title", doi="10.1101/pre", authors=SMITH, is_preprint=True), "preprint",
               "bio", "r1", T0)
    b = upsert(conn, Candidate("Same title", doi="10.1/journal", authors=SMITH), "journal", "1", "r1", T0)
    assert a != b and candidate_count(conn) == 2


def test_a_repeat_sighting_is_recorded_once(tmp_path):
    conn = _store(tmp_path)
    for run in ("r1", "r2"):
        upsert(conn, Candidate("T", doi="10.1/t", authors=SMITH), "journal", "1234", run, T0)
    rows = conn.execute("SELECT run_id FROM sightings").fetchall()
    assert [r[0] for r in rows] == ["r1"]


def test_title_only_and_authors_json(tmp_path):
    conn = _store(tmp_path)
    upsert(conn, Candidate("T", doi="10.1/t", authors=SMITH, issns=("1234-5678",)), "journal", "1", "r", T0)
    row = conn.execute("SELECT * FROM candidates").fetchone()
    assert row["title_only"] == 1 and row["abstract_source"] is None
    assert json.loads(row["authors"]) == [{"family": "Smith", "given": "Jane"}] and json.loads(row["issns"]) == [
        "1234-5678"]


def test_mark_in_library_by_doi_then_title_and_author(tmp_path):
    conn = _store(tmp_path)
    by_doi = upsert(conn, Candidate("Anything", doi="10.1/lib", authors=SMITH), "journal", "1", "r", T0)
    by_title = upsert(conn, Candidate("Depth filtration of lysate", authors=({"family": "Ng"},)), "alert", "m",
                      "r", T0)
    new = upsert(conn, Candidate("Something new", doi="10.1/new", authors=SMITH), "journal", "1", "r", T0)
    items = [{"item_key": "A", "doi": "10.1/LIB", "title": "Other", "first_author": {"last": "X"}},
             {"item_key": "B", "doi": None, "title": "Depth Filtration of Lysate.", "first_author": {"last": "Ng"}}]
    assert mark_in_library(conn, items) == 2
    flags = dict(conn.execute("SELECT cand_id, in_library FROM candidates").fetchall())
    assert flags == {by_doi: 1, by_title: 1, new: 0}
    # Only rows whose state changes are written: the same library again writes none, and one paper leaving it
    # writes that one row.
    before = conn.total_changes
    assert mark_in_library(conn, items) == 2
    assert conn.total_changes == before
    assert mark_in_library(conn, items[1:]) == 1
    assert conn.total_changes == before + 1


def test_title_key_needs_both_parts():
    assert title_key("A title", None) is None and title_key("", "Smith") is None
    assert title_key("A Title.", "Smith") == title_key("a title", "SMITH")


# Schema 2: the indexed title key

V1_CANDIDATES = """CREATE TABLE candidates (cand_id INTEGER PRIMARY KEY, doi TEXT UNIQUE, openalex_id TEXT, title TEXT,
    abstract TEXT, venue TEXT, issns TEXT, year INTEGER, pub_date TEXT, authors TEXT, work_type TEXT,
    is_preprint INTEGER, abstract_source TEXT, title_only INTEGER, first_seen TEXT, last_seen TEXT,
    in_library INTEGER)"""


def _v1_store(tmp_path):
    """A schema 1 store: no title_key column."""
    path = store_path(tmp_path)
    path.parent.mkdir(parents=True)
    conn = sqlite3.connect(path)
    conn.execute(V1_CANDIDATES)
    conn.execute("INSERT INTO candidates (title, authors, title_only, in_library) VALUES (?, ?, 1, 0)",
                 ("Protein A Capture.", '[{"family": "Smith", "given": "Jane"}]'))
    conn.execute("INSERT INTO candidates (doi, title, authors, title_only, in_library) VALUES (?, ?, ?, 1, 0)",
                 ("10.1/x", "No author", None))
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()


def test_migration_adds_and_fills_the_title_key(tmp_path):
    _v1_store(tmp_path)
    conn = _store(tmp_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    keys = [r[0] for r in conn.execute("SELECT title_key FROM candidates ORDER BY cand_id")]
    assert keys == [title_key("Protein A capture", "Smith"), None]
    indexes = {r[1] for r in conn.execute("PRAGMA index_list(candidates)")}
    assert "candidates_title_key" in indexes
    # The merge finds the migrated row through the index, not a scan.
    cand = Candidate("Protein A capture", doi="10.1/new", authors=SMITH)
    assert upsert(conn, cand, "journal", "x", "r", T0) == 1
    for query in (BY_KEY, BY_KEY_WITHOUT_DOI):
        plan = " ".join(r[3] for r in conn.execute(f"EXPLAIN QUERY PLAN {query}", ("k",)))
        assert "USING INDEX candidates_title_key" in plan
    conn.close()


def test_a_row_without_a_key_gets_one_when_a_sighting_supplies_authors(tmp_path):
    conn = _store(tmp_path)
    first = upsert(conn, Candidate("Depth filtration", doi="10.1/d"), "journal", "x", "r", T0)
    assert conn.execute("SELECT title_key FROM candidates").fetchone()[0] is None
    assert upsert(conn, Candidate("Depth filtration", doi="10.1/d", authors=SMITH), "topic", "t", "r", T0) == first
    # Now a sighting without a DOI finds it by title and author.
    assert upsert(conn, Candidate("Depth Filtration", authors=SMITH), "europepmc", "q", "r", T0) == first
    conn.close()


def test_a_version_3_store_gains_alert_messages_with_its_rows_intact(tmp_path):
    conn = _store(tmp_path)
    conn.execute("DROP TABLE alert_messages")
    conn.execute("PRAGMA user_version = 3")
    cand_id = upsert(conn, Candidate("Kept paper", doi="10.1/kept", authors=SMITH), "journal", "x", "r", T0)
    conn.execute("INSERT INTO alert_listings (msg_uid, idx, raw_title) VALUES ('t-1-2', 0, 'A listing')")
    conn.commit()
    conn.close()
    conn = _store(tmp_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    cols = {r[1] for r in conn.execute("PRAGMA table_info(alert_messages)")}
    assert cols == {"msg_uid", "account", "uidvalidity", "uid", "mailbox", "message_id", "alert_date", "subject",
                    "kind", "alert_query", "path", "fetched_at", "parsed_at", "parser_version", "listings",
                    "status", "host", "reject_reason", "authserv_id", "dkim_domains", "raw_removed_at"}
    assert "alert_messages_message_id" in {r[1] for r in conn.execute("PRAGMA index_list(alert_messages)")}
    assert conn.execute("SELECT doi FROM candidates WHERE cand_id = ?", (cand_id,)).fetchone()[0] == "10.1/kept"
    assert conn.execute("SELECT raw_title FROM alert_listings").fetchone()[0] == "A listing"
    conn.close()


def test_a_snippet_keeps_title_only_and_a_later_abstract_replaces_it(tmp_path):
    conn = _store(tmp_path)
    snip = Candidate("Alert paper", authors=SMITH, abstract="Partial \u2026", abstract_source="alert_snippet")
    cid = upsert(conn, snip, "scholar_alert", "t-1-1", "r", T0)
    row = conn.execute("SELECT * FROM candidates WHERE cand_id = ?", (cid,)).fetchone()
    assert (row["abstract_source"], row["title_only"]) == ("alert_snippet", 1)
    # A second snippet changes nothing; a real abstract from another source replaces it.
    upsert(conn, dataclasses.replace(snip, abstract="Other partial"), "scholar_alert", "t-1-2", "r", T0)
    assert conn.execute("SELECT abstract FROM candidates").fetchone()[0] == "Partial \u2026"
    real = Candidate("Alert paper", doi="10.1/a", authors=SMITH, abstract="The full abstract.",
                     abstract_source="crossref")
    assert upsert(conn, real, "journal", "x", "r", T0) == cid
    row = conn.execute("SELECT * FROM candidates WHERE cand_id = ?", (cid,)).fetchone()
    assert (row["abstract"], row["abstract_source"], row["title_only"]) == ("The full abstract.", "crossref", 0)


def test_a_snippet_never_replaces_a_real_abstract(tmp_path):
    conn = _store(tmp_path)
    real = Candidate("Paper", doi="10.1/b", authors=SMITH, abstract="Real.", abstract_source="openalex")
    cid = upsert(conn, real, "topic", "T1", "r", T0)
    upsert(conn, Candidate("Paper", doi="10.1/b", authors=SMITH, abstract="Snip \u2026", abstract_source="alert_snippet"),
           "scholar_alert", "t-1-1", "r", T0)
    row = conn.execute("SELECT * FROM candidates WHERE cand_id = ?", (cid,)).fetchone()
    assert (row["abstract"], row["abstract_source"], row["title_only"]) == ("Real.", "openalex", 0)


def test_a_version_4_store_gains_the_backlog_tables_with_its_rows_intact(tmp_path):
    conn = _store(tmp_path)
    for table in ("backlog_months", "backlog_windows", "backlog_batches", "backlog_members", "backlog_state"):
        conn.execute(f"DROP TABLE {table}")
    conn.execute("PRAGMA user_version = 4")
    cand_id = upsert(conn, Candidate("Kept paper", doi="10.1/kept", authors=SMITH), "journal", "x", "r", T0)
    conn.execute("INSERT INTO alert_messages (msg_uid, account, status) VALUES ('t-1-2', 't', 'parsed')")
    conn.commit()
    conn.close()
    conn = _store(tmp_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"backlog_months", "backlog_windows", "backlog_batches", "backlog_members", "backlog_state"} <= names
    cols = {r[1] for r in conn.execute("PRAGMA table_info(backlog_batches)")}
    assert {"batch_no", "window_id", "kind", "share", "wilson_upper", "route", "usd"} <= cols
    assert conn.execute("SELECT doi FROM candidates WHERE cand_id = ?", (cand_id,)).fetchone()[0] == "10.1/kept"
    assert conn.execute("SELECT status FROM alert_messages WHERE msg_uid = 't-1-2'").fetchone()[0] == "parsed"
    conn.execute("INSERT INTO backlog_windows (date_from, date_to, status) VALUES ('2026-01-01', '2026-04-30', 'open')")
    try:
        conn.execute("INSERT INTO backlog_windows (date_from, date_to, status) VALUES ('2026-01-01', '2026-04-30', 'open')")
        raise AssertionError("a window is unique by its dates")
    except sqlite3.IntegrityError:
        pass


_V5_WINDOWS = """CREATE TABLE backlog_windows (
    window_id INTEGER PRIMARY KEY, date_from TEXT, date_to TEXT, status TEXT, stop_score REAL, check_seed INTEGER,
    recall TEXT, created_at TEXT, UNIQUE (date_from, date_to))"""


def test_a_version_5_store_opens_at_6_with_every_backlog_row_kept(tmp_path):
    conn = _store(tmp_path)
    conn.execute("DROP TABLE backlog_windows")
    conn.execute("DROP TABLE backfill_months")
    conn.execute(_V5_WINDOWS)
    conn.execute("PRAGMA user_version = 5")
    conn.execute("INSERT INTO backlog_windows VALUES (3, '2026-01-01', '2026-04-30', 'stopped', 0.41, 7, '[0.9]', 't')")
    conn.execute("INSERT INTO backlog_windows VALUES (5, '0000-01-01', '9999-12-31', 'open', NULL, NULL, '[]', 't')")
    conn.execute("INSERT INTO backlog_batches (batch_no, window_id, kind, size) VALUES (1, 3, 'ranked', 200)")
    conn.execute("INSERT INTO backlog_members (batch_no, cand_id, rank) VALUES (1, 42, 1)")
    conn.commit()
    conn.close()
    conn = _store(tmp_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    rows = [tuple(r) for r in conn.execute("SELECT window_id, date_from, date_to, status, stop_score, check_seed, "
                                           "recall, created_at, source FROM backlog_windows ORDER BY window_id")]
    assert rows == [(3, "2026-01-01", "2026-04-30", "stopped", 0.41, 7, "[0.9]", "t", "alerts"),
                    (5, "0000-01-01", "9999-12-31", "open", None, None, "[]", "t", "alerts")]
    assert tuple(conn.execute("SELECT batch_no, window_id FROM backlog_batches").fetchone()) == (1, 3)
    assert tuple(conn.execute("SELECT batch_no, cand_id FROM backlog_members").fetchone()) == (1, 42)
    assert {r[1] for r in conn.execute("PRAGMA table_info(backfill_months)")} == {
        "month", "feed", "run_id", "requests", "items", "new", "in_library", "error", "done_at"}
    # The same dates under the other source are a second window; under the same source, refused.
    conn.execute("INSERT INTO backlog_windows (date_from, date_to, status, source) "
                 "VALUES ('2026-01-01', '2026-04-30', 'open', 'backfill')")
    try:
        conn.execute("INSERT INTO backlog_windows (date_from, date_to, status, source) "
                     "VALUES ('2026-01-01', '2026-04-30', 'open', 'alerts')")
        raise AssertionError("the same dates and source made a second window")
    except sqlite3.IntegrityError:
        pass
    conn.commit()
    conn.close()
    reopened = _store(tmp_path)          # opening at 6 again changes nothing
    assert reopened.execute("SELECT COUNT(*) FROM backlog_windows").fetchone()[0] == 3


def test_a_new_store_is_created_at_6_with_window_source(tmp_path):
    conn = _store(tmp_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    conn.execute("INSERT INTO backlog_windows (date_from, date_to, status) VALUES ('a', 'b', 'open')")
    assert conn.execute("SELECT source FROM backlog_windows").fetchone()[0] == "alerts"


def test_a_schema_17_store_gains_the_seen_record_and_raw_removed_marks(tmp_path):
    conn = _store(tmp_path)
    conn.execute("INSERT INTO candidates (cand_id, title) VALUES (1, 'kept')")
    conn.execute("ALTER TABLE candidates DROP COLUMN slimmed_at")
    conn.execute("ALTER TABLE alert_messages DROP COLUMN raw_removed_at")
    conn.execute("PRAGMA user_version = 17")
    conn.commit()
    conn.close()
    conn = _store(tmp_path)
    row = conn.execute("SELECT title, slimmed_at FROM candidates WHERE cand_id = 1").fetchone()
    assert tuple(row) == ("kept", None)
    assert "raw_removed_at" in {r[1] for r in conn.execute("PRAGMA table_info(alert_messages)")}
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 18
    conn.close()


def test_a_read_only_open_of_a_schema_17_store_changes_nothing(tmp_path):
    from zotwise.discovery.store import open_store_readonly
    conn = _store(tmp_path)
    conn.execute("ALTER TABLE candidates DROP COLUMN slimmed_at")
    conn.execute("PRAGMA user_version = 17")
    conn.commit()
    conn.close()
    before = store_path(tmp_path).read_bytes()
    ro = open_store_readonly(store_path(tmp_path))
    assert ro is not None
    # Read as the upgrade will leave it: the new column is there, NULL, before any write open added it.
    assert ro.execute("SELECT COUNT(*) FROM candidates WHERE slimmed_at IS NULL").fetchone()[0] == 0
    ro.close()
    assert store_path(tmp_path).read_bytes() == before
