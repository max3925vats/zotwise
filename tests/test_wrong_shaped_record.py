"""A corpus JSON that parses but has a field of the wrong shape (a hand edit or an old record: `concepts` written as
a list) is skipped and named like a record that will not parse. Ingest's render and `zotwise all` still build the
index, the database, the notes and the hubs from every other record and end 0; the paper keeps its concepts and
rows from the corpus database, and its note is left as it is."""

import argparse
import io
import json
import logging
import sqlite3
from pathlib import Path

import pytest

from zotwise import cli
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.refs.run import Clients
from zotwise.render.passes import INDEX_NAME, _load_yaml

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


def _concept_names(cfg) -> set:
    return {e["canonical"] for e in _load_yaml(cfg.index_dir / INDEX_NAME) or []}


def _library_with_a_wrong_shaped_record(tmp_path: Path):
    """KGOOD and KBAD ingested; then KBAD's `concepts` becomes a list of names, which still parses as JSON. The
    file changed, so the next ingest owes a render."""
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    cfg = config(tmp_path)
    z.item("KGOOD")
    z.item("KBAD")
    code, text = _run(cfg, z)
    assert code == 0, text
    path = next(cfg.out_dir.glob("*/KBAD.json"))
    record = json.loads(path.read_text())
    bad_concepts = [c["name"] for bucket in record["concepts"].values() for c in bucket]
    assert bad_concepts
    record["concepts"] = bad_concepts
    path.write_text(json.dumps(record))
    note = next(p for p in cfg.vault_root.rglob("*.md") if "zotero_key: KBAD" in p.read_text())
    return cfg, z, note


def test_ingest_skips_a_wrong_shaped_record_names_it_and_builds_the_rest(tmp_path: Path, caplog):
    cfg, z, note = _library_with_a_wrong_shaped_record(tmp_path)
    concepts_before = _concept_names(cfg)
    note_before = note.read_text()
    caplog.clear()
    z.item("KNEXT")
    code, text = _run(cfg, z)
    assert code == 0, text
    assert "render failed" not in caplog.text and "Render: FAILED" not in text and "FAILED" not in text, text
    # Named, as a file that will not parse is.
    assert "KBAD.json (a field has the wrong shape" in text, text
    # The rest is built: the new paper is in the database and the index; KBAD keeps its rows and concepts from
    # the previous database, so no hub only it carried is lost, and its note is left as it is.
    conn = sqlite3.connect(cfg.corpus_db_path)
    keys = {r[0] for r in conn.execute("SELECT item_key FROM papers")}
    carried = {r[0] for r in conn.execute("SELECT item_key FROM paper_concepts")}
    conn.close()
    assert keys == {"KGOOD", "KBAD", "KNEXT"} and "KBAD" in carried
    assert concepts_before <= _concept_names(cfg)
    assert note.read_text() == note_before


@pytest.mark.parametrize("command", ["all", "index", "hubs"])
def test_zotwise_all_skips_a_wrong_shaped_record_names_it_and_fails_nothing(tmp_path: Path, caplog, capsys,
                                                                            command: str):
    cfg, _, note = _library_with_a_wrong_shaped_record(tmp_path)
    note_before = note.read_text()
    concepts_before = _concept_names(cfg)
    capsys.readouterr()
    args = argparse.Namespace(command=command, target=None, dry_run=False)
    with caplog.at_level(logging.INFO):
        code = cli._passes(args, cfg, cfg.vault_root, cfg.out_dir, cfg.index_dir)
    assert code == 0, caplog.text
    said = command if command in ("index", "hubs") else "render"
    assert any(r.levelno == logging.ERROR and f"{said}: skipped KBAD.json" in r.getMessage()
               and "wrong shape" in r.getMessage() for r in caplog.records)
    assert not any("FAILED KBAD.json" in r.getMessage() for r in caplog.records)
    assert note.read_text() == note_before
    assert concepts_before <= _concept_names(cfg)
