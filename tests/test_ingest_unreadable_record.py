"""Ingest's render step with a corpus JSON that will not parse: that one file is skipped and named, and the
index, the corpus database, the notes and the hubs are still built from every other record."""

import io
import json
import sqlite3
from pathlib import Path

import pytest

from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.refs.run import Clients

from ingest_fakes import FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def _run(cfg, z):
    out = io.StringIO()
    code = run_ingest(cfg, Options(limit=5), fetch=z, extractor=FakeExtractor(), out=out,
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    return code, out.getvalue()


def _gone_and_broken(tmp_path: Path):
    """KGOOD and KBAD ingested, then KBAD leaves Zotero (so no run sets its file aside or extracts it again)
    and its file turns into broken JSON, not just a bad field."""
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    cfg = config(tmp_path)
    z.item("KGOOD")
    z.item("KBAD")
    code, _ = _run(cfg, z)
    assert code == 0
    z.top = [i for i in z.top if i["key"] != "KBAD"]
    next(cfg.out_dir.glob("*/KBAD.json")).write_text("{not json")
    return cfg, z


def test_a_gone_paper_with_an_unparseable_record_leaves_the_database_and_the_rest_is_built(tmp_path: Path, caplog):
    cfg, z = _gone_and_broken(tmp_path)
    caplog.clear()
    z.item("KNEXT")
    code, text = _run(cfg, z)
    # An unreadable record is not a failure: the run still ends 0.
    assert code == 0, text
    assert "render failed" not in caplog.text and "Render: FAILED" not in text
    # KBAD is gone from Zotero like any gone paper, so nothing of it is carried from the previous database;
    # the file is still named, and its note is left as it is.
    assert "KBAD.json (cannot be read as JSON" in text
    conn = sqlite3.connect(cfg.corpus_db_path)
    keys = {r[0] for r in conn.execute("SELECT item_key FROM papers")}
    carried = {r[0] for r in conn.execute("SELECT item_key FROM paper_concepts")}
    conn.close()
    assert keys == {"KGOOD", "KNEXT"} and "KBAD" not in carried
    from zotwise.render.passes import INDEX_NAME
    assert (cfg.index_dir / INDEX_NAME).exists()
    assert json.loads(next(cfg.out_dir.glob("*/KNEXT.json")).read_text())["source"]["item_key"] == "KNEXT"


def _break_rows_of(monkeypatch, key: str) -> None:
    """One record whose rows cannot be built, while its JSON reads fine."""
    from zotwise.db import build
    real = build.paper_rows

    def rows(k, *args, **kwargs):
        if k == key:
            raise ValueError("not a date: 'x'")
        return real(k, *args, **kwargs)

    monkeypatch.setattr(build, "paper_rows", rows)


def test_a_database_that_skipped_a_record_is_built_again_by_the_next_run(tmp_path: Path, monkeypatch):
    # The notes are current, so no render is owed; the database stored no fingerprint after skipping, and the next
    # run builds it again rather than waiting for the JSON to change. KBAD stays in Zotero, so its previous
    # rows are the ones carried.
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    cfg = config(tmp_path)
    z.item("KGOOD")
    z.item("KBAD")
    assert _run(cfg, z)[0] == 0
    # A changed corpus JSON owes a render, which builds the database.
    path = next(cfg.out_dir.glob("*/KBAD.json"))
    record = json.loads(path.read_text())
    record["concepts"]["methods"].append({"name": "an added method", "used_as": "a change that owes a render"})
    path.write_text(json.dumps(record))
    _break_rows_of(monkeypatch, "KBAD")
    code, text = _run(cfg, z)
    assert code == 0 and "1 record skipped" in text
    code, text = _run(cfg, z)
    assert code == 0
    assert "Database (the last build skipped records): " in text and "1 record skipped" in text, text
    conn = sqlite3.connect(cfg.corpus_db_path)
    assert {r[0] for r in conn.execute("SELECT item_key FROM papers")} == {"KGOOD", "KBAD"}
    conn.close()


def test_the_render_line_says_which_unreadable_records_kept_their_concepts():
    from zotwise.ingest.summary import render_line
    base = {"papers": 3, "notes_changed": 0, "notes_renamed": 0, "hubs_written": 0, "hubs_renamed": [],
            "hubs_deleted": [], "hubs_parked": [], "concepts_added": [], "concepts_removed": []}
    kept = {**base, "unreadable": {"A.json": "x", "B.json": "x"}, "unreadable_kept": ["A.json", "B.json"]}
    assert "; 2 unreadable record(s), concepts kept from the database" in render_line(kept)
    some = {**base, "unreadable": {"A.json": "x", "B.json": "x"}, "unreadable_kept": ["A.json"]}
    assert "; 2 unreadable record(s), concepts of 1 kept from the database" in render_line(some)
    none = {**base, "unreadable": {"A.json": "x"}, "unreadable_kept": []}
    assert "; 1 unreadable record(s) skipped" in render_line(none)
    assert "kept" not in render_line(none)
