"""The ask tools `schema()` and `sql(query)`, read-only and capped."""

import sqlite3
from pathlib import Path

import pytest

from ask_fakes import A, build
from zotwise.ask import query
from zotwise.ask.common import Refusal
from zotwise.ask.query import run_sql, schema_text


@pytest.fixture
def cfg(tmp_path):
    return build(tmp_path)


def test_select_returns_columns_and_rows(cfg):
    out = run_sql(cfg, "SELECT item_key, year FROM papers ORDER BY year")
    assert out["columns"] == ["item_key", "year", "cite"] and out["row_count"] == 3 and not out["truncated"]


def test_with_statement_and_trailing_semicolon_and_comment(cfg):
    out = run_sql(cfg, "-- papers after 2016\nWITH recent AS (SELECT * FROM papers WHERE year > 2016) "
                       "SELECT count(*) FROM recent;")
    assert out["rows"] == [[2]]


def test_fts_match_is_allowed(cfg):
    out = run_sql(cfg, "SELECT item_key, snippet(fts, 2, '[', ']', '...', 8) FROM fts WHERE fts MATCH 'patch'")
    assert out["rows"][0][0] == "BBBB2222" and "[patch]" in out["rows"][0][1]


def test_semicolon_inside_a_string_is_one_statement(cfg):
    assert run_sql(cfg, "SELECT 'a;b'")["rows"] == [["a;b"]]


@pytest.mark.parametrize("literal", ["a--b", "a/*b", "x -- y; z", "/* kept */"])
def test_comment_marks_inside_a_string_are_text_not_comments(cfg, literal):
    # Comments are stripped outside literals only, and the literal reaches SQLite unchanged.
    assert run_sql(cfg, f"SELECT '{literal}' -- trailing comment\n;")["rows"] == [[literal]]


def test_a_comment_holding_quotes_or_a_semicolon_is_still_a_comment(cfg):
    assert run_sql(cfg, "SELECT 1 /* it's; here */ -- don't;\n")["rows"] == [[1]]


@pytest.mark.parametrize("statement, reason", [
    ("DELETE FROM papers", "only a single SELECT or WITH"),
    ("UPDATE papers SET year = 1", "only a single SELECT or WITH"),
    ("INSERT INTO meta VALUES ('a', 'b')", "only a single SELECT or WITH"),
    ("DROP TABLE papers", "only a single SELECT or WITH"),
    ("SELECT 1; SELECT 2", "only one statement"),
    ("SELECT 1; DELETE FROM papers", "only one statement"),
    ("PRAGMA table_info(papers)", "only a single SELECT or WITH"),
    ("PRAGMA query_only = 0", "only a single SELECT or WITH"),
    ("ATTACH DATABASE 'other.db' AS other", "only a single SELECT or WITH"),
    ("VACUUM", "only a single SELECT or WITH"),
    ("", "empty query"),
    # Past the text check: the authorizer refuses whatever is not a read.
    ("WITH a AS (SELECT 1) DELETE FROM papers", "does more than read"),
    ("WITH a AS (SELECT 1) INSERT INTO meta SELECT 'a', 'b'", "does more than read"),
    ("SELECT * FROM pragma_table_info('papers')", "does more than read"),
])
def test_refusals(cfg, statement, reason):
    with pytest.raises(Refusal, match=reason):
        run_sql(cfg, statement)


def test_nothing_changes_after_refused_writes(cfg):
    for statement in ("DELETE FROM papers", "WITH a AS (SELECT 1) DELETE FROM papers"):
        with pytest.raises(Refusal):
            run_sql(cfg, statement)
    conn = sqlite3.connect(cfg.corpus_db_path)
    assert conn.execute("SELECT count(*) FROM papers").fetchone()[0] == 3
    conn.close()


def test_the_connection_is_query_only_and_read_only(cfg):
    from zotwise.ask.common import connect_ro
    conn = connect_ro(cfg.corpus_db_path)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM papers")
    conn.execute("PRAGMA query_only = 0")
    # mode=ro holds even when query_only is switched off.
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        conn.execute("DELETE FROM papers")
    conn.close()


def test_row_cap_says_it_cut(cfg):
    out = run_sql(cfg, "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 500) SELECT i FROM n")
    assert out["row_count"] == query.SQL_MAX_ROWS and out["truncated"] and "200 rows" in out["note"]


def test_timeout_stops_a_long_query(cfg):
    endless = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT count(*) FROM n"
    with pytest.raises(Refusal, match="stopped after"):
        run_sql(cfg, endless, timeout_s=0.2)


def test_missing_database_is_a_refusal_and_creates_nothing(cfg):
    cfg.corpus_db_path.unlink()
    with pytest.raises(Refusal, match="not found"):
        run_sql(cfg, "SELECT 1")
    assert not cfg.corpus_db_path.exists()


def test_sql_error_comes_back_as_a_refusal(cfg):
    with pytest.raises(Refusal, match="no such table"):
        run_sql(cfg, "SELECT * FROM nonexistent")


def test_schema_has_live_tables_enums_and_the_guide(cfg):
    text = schema_text(cfg)
    assert "CREATE TABLE papers" in text and "fts_data" not in text
    assert "- papers.study_type: computational, experimental" in text
    assert "- paper_concepts.category: materials" in text
    assert "Counts of rows are not comparable" in text and "concept_key" in text
    assert f"'{A}'" not in text   # no data beyond enum values


def test_the_guide_ships_inside_the_package():
    # The website owns docs/; the guide must travel with an installed package instead.
    assert query.GUIDE_PATH.is_file()
    assert query.GUIDE_PATH.parent == Path(query.__file__).resolve().parent


def test_a_free_text_column_is_named_not_listed(cfg, monkeypatch):
    # The fixture's study_type has two values; with a cap of one it reads as free text, fts.field (one value) does not.
    monkeypatch.setattr(query, "ENUM_MAX_VALUES", 1)
    text = schema_text(cfg)
    assert "- papers.study_type: free text, 2 distinct values (not listed; query them with sql)" in text
    assert "- fts.field: core_finding" in text


def test_schema_of_an_older_build_skips_missing_tables(cfg):
    conn = sqlite3.connect(cfg.corpus_db_path)
    conn.execute("DROP TABLE concept_summaries")
    conn.commit()
    conn.close()
    assert "concept_summaries.explainer_kind" not in schema_text(cfg)
