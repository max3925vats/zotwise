"""A rerun whose result is a model mismatch leaves the paper's earlier JSON as its newest record, wherever that
JSON lives; `rerun --older-only` and `--extracted-with` then skip the paper, `ingest status` lists it and
`ingest rerun KEY` still runs it. Fake Zotero and fake extractor only; no test runs claude."""

import hashlib
import io
import json
from pathlib import Path

import pytest

from zotwise.ingest import command
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.refs.run import Clients

from ingest_fakes import CURRENT, FIXTURE_060, MODEL, FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex

OLD = "0.6.0"
OPUS5 = "claude-opus-5"
SKIPS = "last rerun ended in a model mismatch"


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path: Path):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    return tmp_path, z, config(tmp_path)


def _run(env, extractor=None, **opts):
    tmp, z, cfg = env
    out = io.StringIO()
    code = run_ingest(cfg, Options(**opts), fetch=z, extractor=extractor or FakeExtractor(), out=out,
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    return code, out.getvalue()


def _put(cfg, version: str, key: str, model: str = MODEL, pdf: bytes = b"") -> Path:
    """A JSON at out/<version>/<key>.json read from the item's own PDF (FakeZotero's default bytes)."""
    record = json.loads(FIXTURE_060.read_text())
    record["source"]["item_key"] = key
    record["source"]["model"] = model
    record["source"]["pdf_sha256"] = hashlib.sha256(pdf or b"%PDF-1.4\n" + key.encode() + b"\n%%EOF\n").hexdigest()
    path = cfg.data_dir / "out" / version / f"{key}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record))
    return path


def _keys(fake):
    return [a[2].split("item_key=")[1] for a in fake.calls]


def _invalid(cfg, key: str):
    return list((cfg.data_dir / "out" / CURRENT / "_invalid").glob(f"{key}.*.json"))


def _status(cfg) -> str:
    out = io.StringIO()
    command._status(cfg, out)
    return out.getvalue()


def test_an_older_only_mismatch_moves_to_invalid_and_the_older_json_stays_newest(env):
    tmp, z, cfg = env
    z.item("KOLD")
    old = _put(cfg, OLD, "KOLD")
    before = old.read_bytes()
    fake = FakeExtractor({"KOLD": "mismatch"})
    code, text = _run(env, fake, older_only=True)
    assert code == 0 and _keys(fake) == ["KOLD"]
    assert not (cfg.data_dir / "out" / CURRENT / "KOLD.json").exists()
    assert _invalid(cfg, "KOLD") and old.read_bytes() == before


def test_both_selections_skip_a_paper_whose_last_rerun_was_a_mismatch_and_status_lists_it(env):
    tmp, z, cfg = env
    z.item("KOLD")
    z.item("KOPUS")
    _put(cfg, OLD, "KOLD")
    _put(cfg, OLD, "KOPUS", model=OPUS5)
    _run(env, FakeExtractor({"KOLD": "mismatch"}), older_only=True, rerun=["KOLD"], limit=1)
    _run(env, FakeExtractor({"KOPUS": "mismatch"}), extracted_with=OPUS5, model=MODEL)
    assert _invalid(cfg, "KOLD") and _invalid(cfg, "KOPUS")
    # Neither selection picks them again, with or without keys, and a dry run says why.
    fake = FakeExtractor()
    code, text = _run(env, fake, older_only=True)
    assert code == 0 and "KOLD" not in _keys(fake)
    code, text = _run(env, FakeExtractor(), older_only=True, rerun=["KOLD"], limit=1, dry_run=True)
    assert f"KOLD ({SKIPS})" in text and "Queue: 0 " in text, text
    fake = FakeExtractor()
    code, text = _run(env, fake, extracted_with=OPUS5, model=MODEL, dry_run=True)
    assert code == 0 and f"KOPUS ({SKIPS})" in text and "Queue: 0 " in text, text
    status = _status(cfg)
    assert "Last rerun ended in a model mismatch (skipped by --older-only and --extracted-with): 2" in status
    # They are not counted as kept mismatches: their newest JSON is the earlier one.
    assert "Model mismatches" not in status


def test_naming_the_key_in_a_plain_rerun_still_runs_it(env):
    tmp, z, cfg = env
    z.item("KOLD")
    _put(cfg, OLD, "KOLD")
    _run(env, FakeExtractor({"KOLD": "mismatch"}), older_only=True)
    fake = FakeExtractor()
    code, text = _run(env, fake, rerun=["KOLD"], limit=1)
    assert code == 0 and _keys(fake) == ["KOLD"]
    assert (cfg.data_dir / "out" / CURRENT / "KOLD.json").exists()
    # Ok now: no longer skipped, no longer listed.
    assert "Last rerun ended in a model mismatch" not in _status(cfg)


def test_a_plain_rerun_of_an_older_paper_ending_in_a_mismatch_keeps_the_older_json_too(env):
    tmp, z, cfg = env
    z.item("KOLD")
    old = _put(cfg, OLD, "KOLD")
    code, text = _run(env, FakeExtractor({"KOLD": "mismatch"}), rerun=["KOLD"], limit=1)
    assert code == 0 and not (cfg.data_dir / "out" / CURRENT / "KOLD.json").exists()
    assert _invalid(cfg, "KOLD") and old.exists()


def test_a_changed_pdf_older_paper_ending_in_a_mismatch_keeps_the_new_json(env):
    # The older JSON was read from another PDF: putting it back would queue the paper again on every run.
    tmp, z, cfg = env
    z.item("KOLD")
    _put(cfg, OLD, "KOLD", pdf=b"%PDF-1.4\nthe earlier file\n%%EOF\n")
    code, text = _run(env, FakeExtractor({"KOLD": "mismatch"}), limit=1)
    assert code == 0 and (cfg.data_dir / "out" / CURRENT / "KOLD.json").exists()
    assert not _invalid(cfg, "KOLD")
