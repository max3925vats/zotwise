"""The two guards against a paper queued on every
run. A JSON whose `source.pdf_sha256` is not the hash given fails (and is held after two failures); whether a PDF
changed is judged on state's `sha256_read`. A re-extraction queued because the PDF changed keeps a model-mismatch
JSON, while an explicit rerun on an unchanged PDF still restores the old one. No test runs claude."""

import hashlib
import io
import json
import sqlite3
from pathlib import Path

import pytest

from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.refs.run import Clients

from ingest_fakes import CURRENT, FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex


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
    z.item("GOOD0001")
    return z, cfg


def _papers(cfg):
    return {r[0] for r in sqlite3.connect(cfg.corpus_db_path).execute("SELECT item_key FROM papers")}


def _sessions(fake):
    return [a[2].split("item_key=")[1].split()[0] for a in fake.calls]


def _out(cfg, key):
    return cfg.data_dir / "out" / CURRENT / f"{key}.json"


def test_a_wrong_hash_fails_is_held_after_the_second_failure_and_spends_no_third_session(lib):
    z, cfg = lib
    z.item("BADH0002")
    fake = FakeExtractor({"BADH0002": "wrong_sha"})
    _run(cfg, z, fake)
    assert not _out(cfg, "BADH0002").exists()
    assert list((cfg.data_dir / "out" / CURRENT / "_invalid").glob("BADH0002.*.json"))
    log = [json.loads(line) for line in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()]
    bad = [line for line in log if line.get("item_key") == "BADH0002"]
    assert bad[-1]["outcome"] == "failed" and "pdf_sha256 is not the hash given" in bad[-1]["reason"]
    fake2 = FakeExtractor({"BADH0002": "wrong_sha"})
    _run(cfg, z, fake2)
    assert _sessions(fake2) == ["BADH0002"]
    fake3 = FakeExtractor({"BADH0002": "wrong_sha"})
    _run(cfg, z, fake3)
    assert _sessions(fake3) == []


def test_the_state_hash_decides_and_a_stale_json_field_does_not_requeue(lib):
    z, cfg = lib
    _run(cfg, z)
    # A JSON whose own field is wrong (as one written before the guard could be) but whose state row matches
    # the current PDF stays in the corpus and is not queued again.
    path = _out(cfg, "GOOD0001")
    record = json.loads(path.read_text())
    record["source"]["pdf_sha256"] = "f" * 64
    path.write_text(json.dumps(record))
    fake = FakeExtractor()
    code, text = _run(cfg, z, fake)
    assert _sessions(fake) == []
    assert "GOOD0001" in _papers(cfg)


def test_a_changed_pdf_reextraction_ending_in_a_model_mismatch_is_kept(lib):
    z, cfg = lib
    _run(cfg, z)
    new_pdf = b"%PDF-1.4\nnew bytes\n%%EOF\n"
    (z.storage / "A0GOOD00" / "paper.pdf").write_bytes(new_pdf)
    fake = FakeExtractor({"GOOD0001": "mismatch"})
    _run(cfg, z, fake)
    assert _sessions(fake) == ["GOOD0001"]
    assert list((cfg.data_dir / "out" / CURRENT / "_superseded").glob("GOOD0001.*.json"))
    assert not list((cfg.data_dir / "out" / CURRENT / "_invalid").glob("GOOD0001.*.json"))
    assert json.loads(_out(cfg, "GOOD0001").read_text())["source"]["pdf_sha256"] == hashlib.sha256(new_pdf).hexdigest()
    # Not queued on the next run, and back in the corpus.
    fake2 = FakeExtractor()
    _run(cfg, z, fake2)
    assert _sessions(fake2) == []
    assert "GOOD0001" in _papers(cfg)


def test_an_explicit_rerun_ending_in_a_mismatch_still_restores_the_old_json(lib):
    z, cfg = lib
    _run(cfg, z)
    before = _out(cfg, "GOOD0001").read_text()
    fake = FakeExtractor({"GOOD0001": "mismatch"})
    _run(cfg, z, fake, rerun=["GOOD0001"])
    assert _sessions(fake) == ["GOOD0001"]
    assert _out(cfg, "GOOD0001").read_text() == before
    assert list((cfg.data_dir / "out" / CURRENT / "_invalid").glob("GOOD0001.*.json"))
