"""A corpus JSON that will not parse keeps its concepts in the index from the corpus database, so the hubs of
concepts only it carried are neither deleted nor parked, and every hub reads as it did before the file broke."""

import io
import json
import logging
import sqlite3
from pathlib import Path

import pytest

from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.render_step import render_corpus
from zotwise.refs.run import Clients
from zotwise.render.passes import INDEX_NAME, _load_yaml
from zotwise.render.zotero_meta import load_snapshot

from ingest_fakes import FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex

ONLY_BAD = "zanzibar flux model"


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def _hubs(vault: Path) -> dict:
    return {p.relative_to(vault).as_posix(): p.read_text() for p in vault.rglob("*.md")
            if "Extractions" not in p.parts}


def test_an_unreadable_record_keeps_its_concepts_and_hubs(tmp_path: Path, caplog):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    cfg = config(tmp_path)
    z.item("KGOOD")
    z.item("KBAD")
    assert run_ingest(cfg, Options(limit=5), fetch=z, extractor=FakeExtractor(), out=io.StringIO(),
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex())) == 0
    bad = next(cfg.out_dir.glob("*/KBAD.json"))
    record = json.loads(bad.read_text())
    record["concepts"]["methods"].append({"name": ONLY_BAD, "used_as": "a model only this paper uses"})
    bad.write_text(json.dumps(record))
    snapshot = load_snapshot(cfg.zotero_out_dir / "inventory.json")
    first = render_corpus(cfg, snapshot)
    assert not first.get("failed"), first
    before_hubs = _hubs(cfg.vault_root)
    assert any(ONLY_BAD in text for text in before_hubs.values())
    before_index = _load_yaml(cfg.index_dir / INDEX_NAME)

    bad.write_text("{not json")
    caplog.clear()
    with caplog.at_level(logging.INFO):
        result = render_corpus(cfg, snapshot)
    assert not result.get("failed"), result
    assert "KBAD.json" in result["unreadable"]
    assert result["hubs_deleted"] == [] and result["hubs_parked"] == []
    assert result["concepts_removed"] == []
    # The index, and so every hub, reads as it did while the file was readable.
    assert _load_yaml(cfg.index_dir / INDEX_NAME) == before_index
    assert _hubs(cfg.vault_root) == before_hubs
    # The pass A line names the file and says where its concepts came from.
    assert any("KBAD.json" in r.getMessage() and "kept from the corpus database" in r.getMessage()
               for r in caplog.records)
    conn = sqlite3.connect(cfg.corpus_db_path)
    names = {r[0] for r in conn.execute("SELECT name FROM paper_concepts WHERE item_key = 'KBAD'")}
    conn.close()
    assert ONLY_BAD in names
