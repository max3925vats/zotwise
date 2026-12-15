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


def test_an_unparseable_record_is_skipped_and_named_and_the_rest_is_built(tmp_path: Path, caplog):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    cfg = config(tmp_path)
    z.item("KGOOD")
    z.item("KBAD")
    code, text = _run(cfg, z)
    assert code == 0
    first = sqlite3.connect(cfg.corpus_db_path)
    assert {r[0] for r in first.execute("SELECT item_key FROM papers")} == {"KGOOD", "KBAD"}
    first.close()
    # KBAD leaves Zotero (so no run sets its file aside or extracts it again), and its file turns into broken
    # JSON, not just a bad field.
    z.top = [i for i in z.top if i["key"] != "KBAD"]
    next(cfg.out_dir.glob("*/KBAD.json")).write_text("{not json")
    caplog.clear()
    z.item("KNEXT")
    code, text = _run(cfg, z)
    logs = caplog.text
    # A skipped record is not a failure: the run still ends 0.
    assert code == 0, text
    assert "render failed" not in logs and "Render: FAILED" not in text
    # KBAD was in the corpus database, so the index and hubs keep its concepts from there.
    assert "Unreadable records (notes left as they are; the index and hubs keep their concepts" in text
    assert "KBAD.json (cannot be read as JSON" in text and "Unreadable records skipped" not in text
    conn = sqlite3.connect(cfg.corpus_db_path)
    keys = {r[0] for r in conn.execute("SELECT item_key FROM papers")}
    conn.close()
    # The new paper is in; the unreadable one keeps its rows from the previous database.
    assert {"KGOOD", "KNEXT", "KBAD"} <= keys
    from zotwise.render.passes import INDEX_NAME
    assert (cfg.index_dir / INDEX_NAME).exists()
    assert json.loads(next(cfg.out_dir.glob("*/KNEXT.json")).read_text())["source"]["item_key"] == "KNEXT"


def test_a_database_that_skipped_a_record_is_built_again_by_the_next_run(tmp_path: Path):
    # The notes are current, so no render is owed; the database stored no fingerprint after skipping, and the next
    # run builds it again rather than waiting for the JSON to change.
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    cfg = config(tmp_path)
    z.item("KGOOD")
    z.item("KBAD")
    assert _run(cfg, z)[0] == 0
    z.top = [i for i in z.top if i["key"] != "KBAD"]
    next(cfg.out_dir.glob("*/KBAD.json")).write_text("{not json")
    code, text = _run(cfg, z)
    assert code == 0 and "1 record skipped" in text
    code, text = _run(cfg, z)
    assert code == 0
    assert "Database (the last build skipped records): " in text and "1 record skipped" in text, text
