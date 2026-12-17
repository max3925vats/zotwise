"""The corpus database: full rebuild into a temp file, checks, atomic swap; every table; both skill versions."""

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List

import pytest

from zotwise.config import Config
from zotwise.db.build import build_database
from zotwise.db.schema import COLUMNS
from zotwise.render.corpus import newest_per_key
from zotwise.render.passes import pass_a

from conftest import zotero_item

FIXTURES = Path(__file__).parent / "fixtures"
OLD = json.loads((FIXTURES / "Quillfeather_et_al-2003.json").read_text())        # string concepts, as in 0.5.2
NEW = json.loads((FIXTURES / "hand_made_0.6.0" / "TEST0103.json").read_text())   # concept objects, used_as
SNAPSHOT = {
    "AAAA0001": zotero_item("AAAA0001", "Zotero title for A", [("Odile", "Quillfeather"), ("Bertram", "Haskovane")], 2003,
                            doi="10.1/a", doi_source="DOI", publication_title="J. Invented Sep. Sci."),
    "BBBB0002": zotero_item("BBBB0002", "Zotero title for B", [("Bo", "Smith")], 2001),
}


def _cfg(tmp: Path) -> Config:
    return Config(vault_root=tmp / "vault", data_dir=tmp / "data")


def _put(cfg: Config, version: str, key: str, record: Dict[str, Any]) -> Path:
    record = json.loads(json.dumps(record))
    record["source"]["skill_version"] = version
    if "item_key" in record["source"]:
        record["source"]["item_key"] = key
    path = cfg.out_dir / version / f"{key}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record))
    return path


def _build(cfg: Config, index: bool = True):
    paths = newest_per_key(cfg.out_dir)
    if index:
        pass_a(paths, cfg.index_dir, None, SNAPSHOT)
    return build_database(cfg, SNAPSHOT, paths, cfg.index_dir, None, "fingerprint-1")


def _rows(cfg: Config, sql: str, *args: Any) -> List[tuple]:
    conn = sqlite3.connect(cfg.corpus_db_path)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


@pytest.fixture()
def cfg(tmp_path: Path) -> Config:
    c = _cfg(tmp_path)
    _put(c, "0.5.2", "AAAA0001", OLD)
    _put(c, "0.6.0", "BBBB0002", NEW)
    return c


def test_one_papers_row_per_corpus_item_and_every_table_exists(cfg):
    result = _build(cfg)
    assert result.ok, result.reason
    assert _rows(cfg, "SELECT item_key, skill_version FROM papers ORDER BY item_key") == [
        ("AAAA0001", "0.5.2"), ("BBBB0002", "0.6.0")]
    tables = {r[0] for r in _rows(cfg, "SELECT name FROM sqlite_master WHERE type IN ('table')")}
    assert set(COLUMNS) | {"meta"} <= tables
    meta = dict(_rows(cfg, "SELECT key, value FROM meta"))
    assert meta["schema_version"] == "5" and meta["corpus_fingerprint"] == "fingerprint-1"
    assert meta["rows.papers"] == "2" and meta["library_items"] == "2" and meta["extracted_items"] == "2"
    assert not cfg.corpus_db_path.with_name("corpus.sqlite.tmp").exists()


def test_zotero_first_json_second_and_authors_from_the_snapshot(cfg):
    _build(cfg)
    (title, year, doi), = _rows(cfg, "SELECT title, year, doi FROM papers WHERE item_key = 'AAAA0001'")
    assert (title, year, doi) == ("Zotero title for A", 2003, "10.1/a")
    assert _rows(cfg, "SELECT position, last_name, first_name FROM authors WHERE item_key = 'AAAA0001'") == [
        (1, "Quillfeather", "Odile"), (2, "Haskovane", "Bertram")]


def test_both_concept_shapes_load(cfg):
    _build(cfg)
    old = _rows(cfg, "SELECT name, used_as FROM paper_concepts WHERE item_key = 'AAAA0001'")
    new = _rows(cfg, "SELECT name, used_as FROM paper_concepts WHERE item_key = 'BBBB0002'")
    assert old and all(used_as is None for _, used_as in old)
    assert new and all(isinstance(used_as, str) for _, used_as in new)
    # Every link joins a concepts row (a build check, here from the outside).
    assert _rows(cfg, "SELECT count(*) FROM paper_concepts WHERE concept_key NOT IN "
                      "(SELECT concept_key FROM concepts)") == [(0,)]


def test_a_newer_skill_version_replaces_the_items_rows(cfg):
    _put(cfg, "0.6.0", "AAAA0001", NEW)
    assert _build(cfg).ok
    assert _rows(cfg, "SELECT skill_version FROM papers WHERE item_key = 'AAAA0001'") == [("0.6.0",)]
    n_new = len([x for b in NEW["concepts"].values() for x in b])
    assert _rows(cfg, "SELECT count(*) FROM paper_concepts WHERE item_key = 'AAAA0001'") == [(n_new,)]
    assert _rows(cfg, "SELECT count(*) FROM list_items WHERE item_key = 'AAAA0001' AND field = 'limitations'") == [
        (len(NEW["limitations"]),)]


def test_an_item_gone_from_the_corpus_leaves_no_rows(cfg):
    assert _build(cfg).ok
    (cfg.out_dir / "0.6.0" / "BBBB0002.json").unlink()
    assert _build(cfg).ok
    for table in ("papers", "authors", "paper_concepts", "results", "parameters", "equations", "exhibits",
                  "list_items", "key_citations", "issues", "fts"):
        assert _rows(cfg, f"SELECT count(*) FROM {table} WHERE item_key = 'BBBB0002'") == [(0,)], table


def test_a_failed_check_leaves_the_previous_database_byte_identical(cfg):
    assert _build(cfg).ok
    before = cfg.corpus_db_path.read_bytes()
    # A new paper whose concepts pass A has not indexed: paper_concepts would not join concepts.
    extra = json.loads(json.dumps(NEW))
    extra["concepts"] = {"methods": [{"name": "a concept nobody indexed", "used_as": "x"}]}
    _put(cfg, "0.6.0", "CCCC0003", extra)
    result = _build(cfg, index=False)
    assert not result.ok and "paper_concepts without a concepts row" in result.reason
    assert cfg.corpus_db_path.read_bytes() == before
    assert not cfg.corpus_db_path.with_name("corpus.sqlite.tmp").exists()


def test_fts_finds_a_word_from_a_limitation_with_diacritics_removed(cfg):
    _build(cfg)
    hits = _rows(cfg, "SELECT DISTINCT item_key, field FROM fts WHERE fts MATCH 'heuristic' ORDER BY item_key")
    assert ("AAAA0001", "limitations") in hits and ("BBBB0002", "limitations") in hits
    extra = json.loads(json.dumps(NEW))
    extra["limitations"] = ["Behaviour near the critical point is näive."]
    _put(cfg, "0.6.0", "BBBB0002", extra)
    _build(cfg)
    assert _rows(cfg, "SELECT item_key FROM fts WHERE fts MATCH 'naive'") == [("BBBB0002",)]


def test_child_tables_carry_the_record(cfg):
    _build(cfg)
    assert _rows(cfg, "SELECT count(*) FROM results WHERE item_key = 'BBBB0002'") == [
        (len(NEW["quantitative_results"]),)]
    assert _rows(cfg, "SELECT count(*) FROM key_citations WHERE item_key = 'BBBB0002'") == [
        (len(NEW["key_citations"]),)]
    labels = [r[0] for r in _rows(cfg, "SELECT label FROM equations WHERE item_key = 'BBBB0002' ORDER BY position")]
    assert labels and all(lab.startswith(("Eq. ", "Unnumbered eq. ")) for lab in labels)
    kinds = {r[0] for r in _rows(cfg, "SELECT kind FROM issues")}
    assert {"source_issue", "unextractable", "flag_reason"} <= kinds
    assert _rows(cfg, "SELECT count(*) FROM related") == [(0,)]   # no model configured


def test_a_number_equation_label_builds(cfg):
    bad = json.loads(json.dumps(NEW))
    bad["key_equations"][0]["label"] = 3
    _put(cfg, "0.6.0", "BBBB0002", bad)
    result = _build(cfg)
    assert result.ok, result.reason
    assert _rows(cfg, "SELECT label FROM equations WHERE item_key = 'BBBB0002' AND position = 1") == [("Eq. 3",)]


def _rows_of(cfg: Config, key: str) -> Dict[str, List[tuple]]:
    return {t: sorted(_rows(cfg, f"SELECT * FROM {t} WHERE item_key = ?", key), key=repr)
            for t in ("papers", "authors", "paper_concepts", "results", "parameters", "equations", "exhibits",
                      "list_items", "key_citations", "issues", "fts")}


def _break_rows(monkeypatch, key: str) -> None:
    """Make one record's rows fail as a value that cannot be read would (a ValueError, like a bad date)."""
    from zotwise.db import build

    real = build.paper_rows

    def rows(k, *args, **kwargs):
        if k == key:
            raise ValueError("not a date: 'x'")
        return real(k, *args, **kwargs)

    monkeypatch.setattr(build, "paper_rows", rows)


def test_a_record_that_fails_is_skipped_named_and_keeps_its_previous_rows(cfg, monkeypatch, caplog):
    assert _build(cfg).ok
    before = _rows_of(cfg, "BBBB0002")
    assert before["papers"] and before["equations"]
    _break_rows(monkeypatch, "BBBB0002")
    result = _build(cfg, index=False)
    assert result.ok, result.reason
    assert result.skipped == {"BBBB0002.json": "ValueError: not a date: 'x'"}
    assert "BBBB0002.json" in result.line() and "1 record skipped" in result.line()
    assert any("BBBB0002.json" in r.getMessage() and "ValueError" in r.getMessage() for r in caplog.records)
    # Still in the corpus database as it was, so it has not left the corpus.
    assert _rows_of(cfg, "BBBB0002") == before
    assert result.dangling == []
    assert _rows(cfg, "SELECT count(*) FROM papers") == [(2,)]


def test_a_record_with_a_wrong_shaped_field_is_skipped_and_keeps_its_previous_rows(cfg):
    assert _build(cfg).ok
    before = _rows_of(cfg, "BBBB0002")
    path = cfg.out_dir / "0.6.0" / "BBBB0002.json"
    record = json.loads(path.read_text())
    # Parses as JSON, but a hand edit left `concepts` a list where the row builders read an object.
    record["concepts"] = ["a list where an object belongs"]
    path.write_text(json.dumps(record))
    result = _build(cfg, index=False)
    # The real row builders meet the field: one record's problem, not the library's.
    assert result.ok, result.reason
    assert list(result.skipped) == ["BBBB0002.json"] and "AttributeError" in result.skipped["BBBB0002.json"]
    assert "BBBB0002.json" in result.line()
    assert _rows_of(cfg, "BBBB0002") == before
    assert _rows(cfg, "SELECT count(*) FROM papers") == [(2,)]


def test_a_code_error_outside_the_record_rows_fails_the_build_and_keeps_the_previous_database(cfg, monkeypatch):
    assert _build(cfg).ok
    before = _rows_of(cfg, "BBBB0002")
    from zotwise.db import build

    def broken(*args, **kwargs):
        raise AttributeError("'NoneType' object has no attribute 'get'")

    monkeypatch.setattr(build, "cooccurrence_rows", broken)
    result = _build(cfg, index=False)
    # Not one record's problem: the build fails and the last database stays.
    assert not result.ok and "AttributeError" in result.reason
    assert _rows_of(cfg, "BBBB0002") == before


def test_an_unreadable_record_is_skipped_and_keeps_its_previous_rows(cfg):
    assert _build(cfg).ok
    before = _rows_of(cfg, "BBBB0002")
    (cfg.out_dir / "0.6.0" / "BBBB0002.json").write_text("{cut")
    result = _build(cfg, index=False)
    assert result.ok, result.reason
    assert list(result.skipped) == ["BBBB0002.json"] and "JSONDecodeError" in result.skipped["BBBB0002.json"]
    assert _rows_of(cfg, "BBBB0002") == before


def test_a_record_that_fails_with_no_earlier_rows_is_left_out(cfg, monkeypatch):
    _break_rows(monkeypatch, "BBBB0002")
    result = _build(cfg)
    assert result.ok, result.reason
    assert list(result.skipped) == ["BBBB0002.json"]
    assert _rows(cfg, "SELECT item_key FROM papers") == [("AAAA0001",)]
    assert _rows(cfg, "SELECT value FROM meta WHERE key = 'extracted_items'") == [("1",)]


def test_previous_rows_are_not_carried_from_another_schema(cfg, monkeypatch):
    assert _build(cfg).ok
    conn = sqlite3.connect(cfg.corpus_db_path)
    conn.execute("UPDATE meta SET value = 'older' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    _break_rows(monkeypatch, "BBBB0002")
    result = _build(cfg, index=False)
    assert result.ok, result.reason
    assert _rows(cfg, "SELECT item_key FROM papers") == [("AAAA0001",)]


def test_a_failing_dangling_report_does_not_fail_a_finished_build(cfg, monkeypatch, caplog):
    # The database is already in place when the dangling report runs; a failure there only costs the report.
    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr("zotwise.db.build.hidden_citing", boom)
    result = _build(cfg)
    assert result.ok
    assert cfg.corpus_db_path.is_file()
    assert any("dangling" in r.getMessage() and "database is locked" in r.getMessage()
               and r.levelname == "WARNING" for r in caplog.records)


def _db_lines(cfg: Config) -> List[Dict[str, Any]]:
    path = cfg.data_dir / "run_log.jsonl"
    if not path.exists():
        return []
    return [line for line in map(json.loads, path.read_text().splitlines()) if line.get("type") == "corpus-db"]


def test_a_build_that_skips_stores_no_fingerprint_and_logs_the_keys(cfg, monkeypatch):
    assert _build(cfg).ok
    assert _db_lines(cfg) == []                      # a complete build after a complete one logs nothing
    _break_rows(monkeypatch, "BBBB0002")
    result = _build(cfg, index=False)
    assert result.ok and "1 record skipped" in result.line()
    meta = dict(_rows(cfg, "SELECT key, value FROM meta"))
    # No fingerprint, so the database never reads as current for this corpus and the next build tries again.
    assert "corpus_fingerprint" not in meta
    assert json.loads(meta["skipped_records"]) == ["BBBB0002"]
    assert [line["skipped"] for line in _db_lines(cfg)] == [["BBBB0002"]]
    # Fixed: the next build stores the fingerprint again and logs that nothing is skipped any more.
    monkeypatch.undo()
    assert _build(cfg, index=False).ok
    meta = dict(_rows(cfg, "SELECT key, value FROM meta"))
    assert meta["corpus_fingerprint"] == "fingerprint-1" and json.loads(meta["skipped_records"]) == []
    assert [line["skipped"] for line in _db_lines(cfg)] == [["BBBB0002"], []]


def test_the_weekly_note_reads_the_skipped_keys_from_the_line_the_build_writes(cfg, monkeypatch):
    # The writer and the reader joined: the weekly note compares the line's `started` with the run's start as
    # strings, so a change to the build's time format would drop the line with both sides' own tests green.
    import importlib.util
    from datetime import datetime, timedelta, timezone
    from zotwise.config import REPO_ROOT
    spec = importlib.util.spec_from_file_location("weekly_note", REPO_ROOT / "scripts" / "weekly_note.py")
    wn = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wn)
    since = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert _build(cfg).ok
    _break_rows(monkeypatch, "BBBB0002")
    assert _build(cfg, index=False).ok
    assert wn.week_of(_db_lines(cfg), since).db_skipped == ["BBBB0002"]
    later = (datetime.now(timezone.utc) + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert wn.week_of(_db_lines(cfg), later).db_skipped == []               # a build before the run is not its own


def test_db_status_after_a_build_that_skipped_a_record_names_it_and_promises_no_rebuild(cfg, monkeypatch, capsys):
    # A rebuild skips the broken JSON again, so status must not say the next render fixes it.
    from zotwise.db import command as db_command
    assert _build(cfg).ok
    (cfg.out_dir / "0.6.0" / "BBBB0002.json").write_text("{cut")
    assert _build(cfg, index=False).ok
    monkeypatch.setattr(db_command, "current_fingerprint", lambda c: "fingerprint-1")
    assert db_command.run_status(cfg, __import__("sys").stdout) == 0
    got = capsys.readouterr()
    # As of the last build: once the JSON is fixed, status still reads this until the next build, and says so.
    assert ("incomplete: 1 records skipped (BBBB0002) at the last build; fix or remove those JSONs, and the next "
            "ingest or `zotwise db build` builds it again") in got.out, got.out
    assert "rebuilt by the next render" not in got.out


def test_a_record_whose_related_profile_cannot_be_read_is_skipped_like_any_wrong_shaped_record(cfg, monkeypatch):
    # With Related on, the build also reads each record's profile (title, concepts, findings). That read is one
    # record's, so a field it cannot read skips that record and names it, as the row builders do; it never fails
    # the build for the library. The profile read is made to raise what it raises on a list where it reads a
    # mapping, for one record only.
    import dataclasses
    from zotwise.db import build
    related = dataclasses.replace(cfg, embedding_model="fake/model", embedding_revision="r1",
                                  related_min_similarity=0.5, related_min_shared_refs=2, related_min_coupling=0.1)
    assert related.related_configured
    assert _build(related).ok
    before = _rows_of(related, "BBBB0002")
    real = build.profile_text

    def profile(key, record, snapshot):
        if key == "BBBB0002":
            raise AttributeError("'list' object has no attribute 'get'")
        return real(key, record, snapshot)

    monkeypatch.setattr(build, "profile_text", profile)
    result = _build(related, index=False)
    assert result.ok, result.reason
    assert list(result.skipped) == ["BBBB0002.json"] and "AttributeError" in result.skipped["BBBB0002.json"]
    assert _rows_of(related, "BBBB0002") == before
    assert _rows(related, "SELECT count(*) FROM papers") == [(2,)]


def test_skipped_records_reads_none_from_a_missing_corrupt_or_older_database(tmp_path):
    import sqlite3
    from zotwise.db.build import skipped_records
    assert skipped_records(tmp_path / "none.sqlite") == []
    corrupt = tmp_path / "corrupt.sqlite"
    corrupt.write_bytes(b"not a database at all" * 50)
    assert skipped_records(corrupt) == []
    older = tmp_path / "older.sqlite"                 # built before the meta row existed
    conn = sqlite3.connect(older)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    conn.close()
    assert skipped_records(older) == []
    conn = sqlite3.connect(older)
    conn.execute("INSERT INTO meta VALUES ('skipped_records', ?)", ('["K1", "K2"]',))
    conn.commit()
    conn.close()
    assert skipped_records(older) == ["K1", "K2"]


def test_a_run_log_line_that_cannot_be_written_does_not_fail_the_build(tmp_path, caplog):
    import logging
    from zotwise.db import build as build_mod
    cfg = _cfg(tmp_path)
    cfg.data_dir.mkdir()
    (cfg.data_dir / "run_log.jsonl").mkdir()          # a folder where the file should be: open() fails
    with caplog.at_level(logging.WARNING):
        build_mod._log_skipped(cfg, ["K1"])
    assert any("the run log line could not be written" in r.getMessage() for r in caplog.records)
