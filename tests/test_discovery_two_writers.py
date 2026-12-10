"""discovery.sqlite under two writers: the
busy timeout and WAL on every read-write open, and the backlog match giving way to a run holding the lock."""

import argparse
import io
import os
import sqlite3
import threading
import time
import urllib.request
from datetime import datetime, timezone

import pytest

from zotwise.config import Config
from zotwise.discovery.backlog import command as backlog_command
from zotwise.discovery.backlog import match as backlog_match
from zotwise.discovery.backlog.match import match_step
from zotwise.discovery.store import BUSY_TIMEOUT_S, open_store, open_store_readonly, store_path
from zotwise.lock import LIBRARY_LOCK as LOCK_NAME, held_by
from zotwise.net import crossref_client, openalex_client, reset_hosts

from discovery_fakes import KEY, MAILTO, FakeWeb, crossref_page, openalex_page

NOW = datetime(2026, 11, 27, 6, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _no_waiting():
    reset_hosts(clock=lambda: 0.0, sleep=lambda s: None)
    yield
    reset_hosts()


def _cfg(tmp_path):
    return Config(vault_root=tmp_path / "v", data_dir=tmp_path / "d", crossref_mailto=MAILTO, openalex_api_key=KEY)


def test_every_open_sets_the_busy_timeout_and_a_write_open_sets_wal(tmp_path):
    path = tmp_path / "discovery.sqlite"
    conn = open_store(path)
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == int(BUSY_TIMEOUT_S * 1000)
    conn.close()
    plain = sqlite3.connect(path)
    assert plain.execute("PRAGMA journal_mode").fetchone()[0] == "wal"      # it persists in the file
    plain.close()
    ro = open_store_readonly(path)
    assert ro is not None and ro.execute("PRAGMA busy_timeout").fetchone()[0] == int(BUSY_TIMEOUT_S * 1000)
    ro.close()


def test_a_read_only_open_leaves_the_journal_mode(tmp_path):
    path = tmp_path / "old.sqlite"
    plain = sqlite3.connect(path)
    plain.execute("CREATE TABLE t (x)")
    plain.commit()
    plain.close()
    ro = open_store_readonly(path)
    assert ro is not None and ro.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    ro.close()


def test_two_writers_at_once_wait_rather_than_fail(tmp_path):
    path = tmp_path / "discovery.sqlite"
    first = open_store(path)
    first.execute("BEGIN IMMEDIATE")                  # holds the write lock
    first.execute("INSERT INTO runs (run_id, kind, start, outcome) VALUES ('r1', 'run', 't', 'ok')")
    got = {}

    def second_writer() -> None:
        started = time.monotonic()
        try:
            other = open_store(path)
            other.execute("INSERT INTO runs (run_id, kind, start, outcome) VALUES ('r2', 'run', 't', 'ok')")
            other.commit()
            other.close()
        except sqlite3.OperationalError as exc:      # "database is locked" without the timeout
            got["error"] = str(exc)
        got["waited"] = time.monotonic() - started

    t = threading.Thread(target=second_writer)
    t.start()
    time.sleep(0.5)
    first.commit()
    first.close()
    t.join(10)
    assert "error" not in got and got["waited"] >= 0.4
    check = sqlite3.connect(path)
    assert sorted(r[0] for r in check.execute("SELECT run_id FROM runs")) == ["r1", "r2"]
    check.close()


def test_held_by_names_a_live_holder_and_ignores_a_stale_or_missing_lock(tmp_path):
    path = tmp_path / LOCK_NAME
    assert held_by(path) is None
    path.write_text(f"pid {os.getppid()} weekly run\n")
    assert held_by(path) == f"pid {os.getppid()} weekly run"
    path.write_text("pid 999999999 gone\n")
    assert held_by(path) is None and path.exists()   # left for a taker to clear


def _listings(cfg, n):
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    conn = open_store(store_path(cfg.data_dir))
    for i in range(n):
        conn.execute("INSERT INTO alert_messages (msg_uid, account, status, alert_date) VALUES (?, 'a', 'parsed', ?)",
                     (f"a-{i}", f"2021-01-{i + 1:02d}"))
        conn.execute("INSERT INTO alert_listings (msg_uid, idx, alert_date, raw_title, raw_authors_venue) "
                     "VALUES (?, 0, ?, ?, 'A Lee - J, 2021')", (f"a-{i}", f"2021-01-{i + 1:02d}", f"Title {i}"))
    conn.commit()
    return conn


def _null(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM alert_listings WHERE match IS NULL").fetchone()[0]


def test_a_match_stops_after_its_batch_when_the_lock_is_held_and_a_second_call_resumes(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn = _listings(cfg, 5)
    monkeypatch.setattr(backlog_match, "MATCH_BATCH", 2)
    web = FakeWeb({"api.crossref.org": lambda path, params: crossref_page([], None),
                   "api.openalex.org": lambda path, params: openalex_page([])})
    monkeypatch.setattr(urllib.request, "urlopen", web)
    # A library lock holder is no reason to give way; a process waiting for the discovery lock is.
    (cfg.data_dir / LOCK_NAME).write_text(f"pid {os.getppid()} ingest run\n")
    lock = cfg.data_dir / "discovery.lock.wanted"
    holder = f"pid {os.getppid()} discovery run"
    lock.write_text(holder + "\n")
    step = match_step(conn, cfg, [], crossref_client(MAILTO), openalex_client(KEY), None, NOW)
    assert step.gave_way == holder and step.match.listings == 2 and _null(conn) == 3
    assert "gave way" in step.enrich_note
    # The command: one line naming the holder, exit 0.
    out = io.StringIO()
    code = backlog_command._match(cfg, [], argparse.Namespace(limit=None), out, None)
    assert code == 0 and f"Gave way to another zotwise run waiting for the discovery lock ({holder})" in out.getvalue()
    assert _null(conn) == 1
    lock.unlink()
    step = match_step(conn, cfg, [], crossref_client(MAILTO), openalex_client(KEY), None, NOW)
    assert step.gave_way is None and step.match.listings == 1 and _null(conn) == 0


def _asked_for_failed(tmp_path, monkeypatch, batch):
    """Runs one match over five listings whose newest title always fails at Crossref; returns how often that
    title was asked, the listings taken and those left NULL."""
    cfg = _cfg(tmp_path)
    conn = _listings(cfg, 5)
    monkeypatch.setattr(backlog_match, "MATCH_BATCH", batch)
    asked = []

    def crossref(path, params):
        if "Title 4" in str(params):
            asked.append(params)
            raise OSError("connection reset")         # its listing stays NULL
        return crossref_page([], None)

    web = FakeWeb({"api.crossref.org": crossref, "api.openalex.org": lambda path, params: openalex_page([])})
    monkeypatch.setattr(urllib.request, "urlopen", web)
    crossref_c, openalex_c = crossref_client(MAILTO), openalex_client(KEY)
    crossref_c.sleep = openalex_c.sleep = lambda seconds: None      # no real backoff in a test
    step = match_step(conn, cfg, [], crossref_c, openalex_c, None, NOW)
    return len(asked), step.match.listings, _null(conn)


def test_a_listing_a_batch_left_null_is_not_asked_again_by_the_next_batches(tmp_path, monkeypatch):
    one_call = _asked_for_failed(tmp_path / "one", monkeypatch, 100)
    batched = _asked_for_failed(tmp_path / "batched", monkeypatch, 2)
    assert one_call[0] > 0 and batched == one_call and batched[1:] == (5, 1)


def test_batches_keep_the_limit(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn = _listings(cfg, 5)
    monkeypatch.setattr(backlog_match, "MATCH_BATCH", 2)
    web = FakeWeb({"api.crossref.org": lambda path, params: crossref_page([], None),
                   "api.openalex.org": lambda path, params: openalex_page([])})
    monkeypatch.setattr(urllib.request, "urlopen", web)
    step = match_step(conn, cfg, [], crossref_client(MAILTO), openalex_client(KEY), 3, NOW)
    assert step.match.listings == 3 and step.match.unmatched == 3 and _null(conn) == 2
