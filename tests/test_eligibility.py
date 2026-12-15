"""Items gone from
Zotero, without a PDF, or whose PDF changed since extraction are out of every corpus table, hub row and related
list; their notes render with the not-in-corpus line; a restored item or matching PDF brings them back; a changed PDF is
queued for extraction. No test runs claude: every extraction goes through FakeExtractor."""

import io
import sqlite3
from pathlib import Path

import pytest

from zotwise import eligibility as el
from zotwise.db import build as build_mod
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.refs.run import Clients
from zotwise.render.head import NOT_IN_ZOTERO, PDF_HELD_OUT

from ingest_fakes import CURRENT, FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex

KEYS = ("KEEP0001", "GONE0002", "NOPD0003", "CHNG0004")


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def _run(cfg, z, extractor=None, **opts):
    out = io.StringIO()
    code = run_ingest(cfg, Options(**opts), fetch=z, extractor=extractor or FakeExtractor(), out=out,
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    return code, out.getvalue()


@pytest.fixture()
def lib(tmp_path: Path):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    cfg = config(tmp_path)
    for key in KEYS:
        z.item(key)
    _run(cfg, z)
    return z, cfg


def _held_cases(z, cfg):
    """GONE0002 leaves Zotero, NOPD0003's file is deleted, CHNG0004's file gets new bytes. CHNG0004's new
    extraction fails, so its old JSON stays and it is held out until a good one is kept."""
    z.top = [t for t in z.top if t["key"] != "GONE0002"]
    z.atts = [a for a in z.atts if a["data"]["parentItem"] != "GONE0002"]
    (z.storage / "A0NOPD00" / "paper.pdf").unlink()
    (z.storage / "A0CHNG00" / "paper.pdf").write_bytes(b"%PDF-1.4\nanother file\n%%EOF\n")
    return _run(cfg, z, FakeExtractor({"CHNG0004": "no_json"}))


def _note(cfg, key):
    notes = [p for p in (cfg.vault_root / "Literature" / "Extractions").glob("*.md") if f"zotero_key: {key}" in
             p.read_text()]
    assert len(notes) == 1
    return notes[0].read_text()


def test_held_out_items_are_in_no_corpus_table_or_hub_and_their_notes_say_why(lib):
    z, cfg = lib
    code, text = _held_cases(z, cfg)
    conn = sqlite3.connect(cfg.corpus_db_path)
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    for table in ("papers", "authors", "paper_concepts", "results", "parameters", "equations", "list_items",
                  "key_citations", "issues", "fts"):
        assert table in tables
        keys = {r[0] for r in conn.execute(f"SELECT item_key FROM {table}")}
        assert keys <= {"KEEP0001"}, table
    assert {r[0] for r in conn.execute("SELECT item_key FROM papers")} == {"KEEP0001"}
    hubs = "".join(p.read_text() for p in (cfg.vault_root / "Literature" / "Connections" / "Concepts").rglob("*.md"))
    assert "Keep0001" in hubs and not any(k.title() in hubs for k in KEYS[1:])
    assert NOT_IN_ZOTERO in _note(cfg, "GONE0002")
    assert PDF_HELD_OUT in _note(cfg, "NOPD0003") and PDF_HELD_OUT in _note(cfg, "CHNG0004")
    keep = _note(cfg, "KEEP0001")
    assert NOT_IN_ZOTERO not in keep and PDF_HELD_OUT not in keep


def test_a_restored_item_and_a_matching_pdf_bring_them_back(lib):
    z, cfg = lib
    tops, atts = list(z.top), list(z.atts)
    _held_cases(z, cfg)
    assert {r[0] for r in sqlite3.connect(cfg.corpus_db_path).execute("SELECT item_key FROM papers")} == {"KEEP0001"}
    # Restored in Zotero, and the original files back (FakeZotero's default bytes for each key).
    z.top, z.atts = tops, atts
    (z.storage / "A0NOPD00" / "paper.pdf").write_bytes(b"%PDF-1.4\nNOPD0003\n%%EOF\n")
    (z.storage / "A0CHNG00" / "paper.pdf").write_bytes(b"%PDF-1.4\nCHNG0004\n%%EOF\n")
    code, text = _run(cfg, z)
    papers = {r[0] for r in sqlite3.connect(cfg.corpus_db_path).execute("SELECT item_key FROM papers")}
    assert papers == set(KEYS)
    assert PDF_HELD_OUT not in _note(cfg, "CHNG0004") and NOT_IN_ZOTERO not in _note(cfg, "GONE0002")


def test_a_changed_pdf_is_queued_and_the_dry_run_lists_it(lib):
    z, cfg = lib
    (z.storage / "A0CHNG00" / "paper.pdf").write_bytes(b"%PDF-1.4\nanother file\n%%EOF\n")
    code, text = _run(cfg, z, dry_run=True)
    assert "CHNG0004" in text.split("Queue:")[1].split("Held back")[0]
    assert "PDF changed since extraction, queued again (held out of the corpus until then): CHNG0004" in text
    fake = FakeExtractor()
    code, text = _run(cfg, z, fake)
    assert [a[2].split("item_key=")[1].split()[0] for a in fake.calls] == ["CHNG0004"]
    assert "Queued again, PDF changed since extraction: CHNG0004" in text
    assert list((cfg.data_dir / "out" / CURRENT / "_superseded").glob("CHNG0004.*.json"))
    assert PDF_HELD_OUT not in _note(cfg, "CHNG0004")


def test_split_and_why_out_cases():
    pdf = {"attachment_key": "A", "is_pdf": True, "link_mode": "imported_file", "path": "/x", "exists": True,
           "sha256": "z1", "sha256_read": "r1"}
    record = {"source": {"pdf_sha256": "r1"}}
    assert el.why_out(None, record, None) == el.GONE
    assert el.why_out({"attachments": []}, record, None) == el.NO_PDF
    assert el.why_out({"attachments": [{**pdf, "exists": False}]}, record, None) == el.NO_PDF
    assert el.why_out({"attachments": [pdf]}, record, None) is None
    assert el.why_out({"attachments": [{**pdf, "sha256_read": "r2"}]}, record, None) == el.PDF_CHANGED
    # A JSON from before 0.6.0: state's sha256_read at extraction is compared.
    assert el.why_out({"attachments": [pdf]}, {}, el.Extracted("r1", "z1")) is None
    assert el.why_out({"attachments": [pdf]}, {}, el.Extracted("r9", "z9")) == el.PDF_CHANGED
    # No hash anywhere: cannot compare, so it stays in.
    assert el.why_out({"attachments": [pdf]}, {}, None) is None
    # An inventory from before sha256_read, a wrapped file: its Zotero hash against state's.
    old = {**pdf, "sha256_read": None, "mime_wrapped": True}
    assert el.why_out({"attachments": [old]}, {}, el.Extracted("r1", "z1")) is None


def test_a_held_out_item_is_no_related_neighbour(lib, monkeypatch):
    z, cfg = lib
    seen = {}

    def spy(refs_dir, keys):
        seen["keys"] = set(keys)
        return {}
    monkeypatch.setattr(build_mod, "_reference_lists", spy)
    from dataclasses import replace
    cfg2 = replace(cfg, embedding_model="m", embedding_revision="r", related_min_similarity=0.5,
                   related_min_shared_refs=2, related_min_coupling=0.1)
    build_mod._related_rows(cfg2, {"KEEP0001": {}}, {k: {} for k in KEYS}, [], [], {"NOPD0003", "CHNG0004"})
    assert seen["keys"] == {"KEEP0001", "GONE0002"}


def test_a_model_mismatch_row_whose_json_was_moved_aside_is_not_the_newest(tmp_path):
    import sqlite3 as sq
    from zotwise.ingest import state as st
    path = tmp_path / "state.sqlite"
    conn = st.connect(path)
    for json_path, read, outcome in (("out/0.5.2/K.json", "old", "ok"),
                                     ("out/0.6.1/_invalid/K.20261127T000000Z.json", "new", "model_mismatch")):
        st.record_extraction(conn, {"item_key": "K", "json_path": json_path, "sha256_read": read, "outcome": outcome,
                                    "models_served": []})
    conn.close()
    assert el.latest_from_state(path)["K"].sha256_read == "old"
    assert isinstance(sq.connect(path), sq.Connection)


def test_a_changed_pdf_left_out_of_this_run_is_not_said_to_be_queued_again(lib):
    z, cfg = lib
    (z.storage / "A0CHNG00" / "paper.pdf").write_bytes(b"%PDF-1.4\nanother file\n%%EOF\n")
    # --limit 0: nothing runs this time, so no paper may be reported as queued again.
    code, text = _run(cfg, z, limit=0, dry_run=True)
    assert "queued again" not in text
    fake = FakeExtractor()
    code, text = _run(cfg, z, fake, limit=0)
    assert fake.calls == [] and "Queued again" not in text
