"""The summaries and equations stores wait for a writer the same time, and share one route marker."""

import sqlite3

import pytest

from zotwise import model_stores
from zotwise.equations import store as eq_store
from zotwise.summaries import store as sum_store


@pytest.mark.parametrize("module, read", [
    (eq_store, eq_store.read_current), (eq_store, eq_store.read_refused),
    (sum_store, sum_store.read_current), (sum_store, sum_store.read_refused),
])
def test_both_stores_wait_as_long_for_a_writer(tmp_path, monkeypatch, module, read):
    path = tmp_path / "store.sqlite"
    sqlite3.connect(path).close()
    seen = []
    real = sqlite3.connect

    def spy(*args, **kwargs):
        seen.append(kwargs.get("timeout"))
        return real(*args, **kwargs)

    monkeypatch.setattr(module.sqlite3, "connect", spy)
    read(path)
    assert seen == [model_stores.READ_TIMEOUT]


def test_mark_route_adds_the_column_once_and_marks_the_last_row():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.execute("INSERT INTO t VALUES (1)")
    model_stores.mark_route(conn, "t", "subscription")
    conn.execute("INSERT INTO t (x) VALUES (2)")
    model_stores.mark_route(conn, "t", "batch_api")
    assert conn.execute("SELECT x, route FROM t ORDER BY x").fetchall() == [(1, "subscription"), (2, "batch_api")]
