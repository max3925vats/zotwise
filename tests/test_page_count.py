"""The runner counts the pages of the file the skill will
read and passes `pages=<N>` after `item_key`. No test runs claude: every extraction goes through
FakeExtractor, which sees the invocation exactly as `claude -p` would."""

import hashlib
import io
import json
import logging
import re
from pathlib import Path

import pytest
from pypdf import PdfWriter

from zotwise.experiment.run import RunOptions, run_experiment
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.extract import OK, count_pages
from zotwise.refs.run import Clients

from ingest_fakes import CLEAN, FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex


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


def _pdf(pages: int) -> bytes:
    """A real PDF the library can open, unlike the fakes' placeholder bytes."""
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=612, height=792)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def _wrapped(pdf: bytes) -> bytes:
    # The MIME wrapper preflight repairs (as ingest_fakes.WRAPPED, around a real PDF).
    return (b"--BOUND\r\nContent-Disposition: form-data; name=\"file\"; filename=\"w.pdf\"\r\n\r\n"
            + pdf + b"\r\n--BOUND--\r\n")


def _ingest(cfg, z, fake):
    return run_ingest(cfg, Options(limit=5), fetch=z, extractor=fake, out=io.StringIO(),
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))


def _papers(cfg):
    lines = [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()]
    return {x["item_key"]: x for x in lines if x["type"] == "paper"}


def test_invocation_carries_the_count_after_item_key(env):
    tmp, z, cfg = env
    z.item("K1", pdf=_pdf(7))
    fake = FakeExtractor()
    assert _ingest(cfg, z, fake) == 0
    assert re.search(r"item_key=K1 pages=7$", fake.calls[0][2])
    paper = _papers(cfg)["K1"]
    assert paper["outcome"] == OK and paper["pages"] == 7


def test_unopenable_pdf_leaves_pages_out_and_the_run_continues(env, caplog):
    tmp, z, cfg = env
    z.item("K1", pdf=CLEAN)                 # starts like a PDF, but has no xref: the library cannot open it
    z.item("K2", pdf=_pdf(3), added="2025-01-01T00:00:00Z")
    fake = FakeExtractor()
    with caplog.at_level(logging.WARNING, logger="zotwise.ingest.extract"):
        assert _ingest(cfg, z, fake) == 0
    prompts = {re.search(r"item_key=(\w+)", a[2]).group(1): a[2] for a in fake.calls}
    assert "pages=" not in prompts["K1"] and prompts["K2"].endswith("item_key=K2 pages=3")
    papers = _papers(cfg)
    assert papers["K1"]["outcome"] == OK and papers["K1"]["pages"] is None and papers["K2"]["pages"] == 3
    # One line for the paper that could not be counted, none for the one that could.
    counted = [r.getMessage() for r in caplog.records if "page count failed" in r.getMessage()]
    assert len(counted) == 1 and counted[0].startswith("K1: ")


def test_mime_repaired_file_is_counted_after_repair(env, monkeypatch):
    tmp, z, cfg = env
    z.item("K1", pdf=_wrapped(_pdf(4)))
    # pypdf tolerates the wrapper, so the count alone cannot show the order: record which bytes were counted.
    counted = []
    real = extract_mod.count_pages

    def spy(pdf: Path, key: str):
        counted.append(hashlib.sha256(pdf.read_bytes()).hexdigest())
        return real(pdf, key)
    monkeypatch.setattr(extract_mod, "count_pages", spy)
    fake = FakeExtractor()
    assert _ingest(cfg, z, fake) == 0
    paper = _papers(cfg)["K1"]
    assert paper["repaired"] and paper["pages"] == 4
    assert counted == [paper["sha256_read"]] and paper["sha256_read"] != paper["sha256_zotero"]
    assert fake.calls[0][2].endswith("item_key=K1 pages=4")


def test_count_pages_never_guesses(tmp_path):
    good, bad, empty = tmp_path / "g.pdf", tmp_path / "b.pdf", tmp_path / "e.pdf"
    good.write_bytes(_pdf(2))
    bad.write_bytes(b"not a pdf at all")
    empty.write_bytes(b"")
    assert count_pages(good, "G") == 2
    assert count_pages(bad, "B") is None and count_pages(empty, "E") is None


def test_experiment_passes_and_records_the_count(env):
    tmp, z, cfg = env
    z.item("K1", pdf=_pdf(5))
    z.item("K2", pdf=CLEAN, added="2025-01-01T00:00:00Z")
    assert _ingest(cfg, z, FakeExtractor()) == 0
    fake = FakeExtractor()
    code = run_experiment(cfg, RunOptions(name="pages", repeats=1, items=["K1", "K2"]), extractor=fake,
                          out=io.StringIO())
    assert code == 0
    prompts = {re.search(r"item_key=(\w+)", a[2]).group(1): a[2] for a in fake.calls}
    assert prompts["K1"].endswith("item_key=K1 pages=5") and "pages=" not in prompts["K2"]
    manifest = cfg.data_dir / "experiments" / "pages" / "manifest.jsonl"
    rows = {r["item_key"]: r for r in map(json.loads, manifest.read_text().splitlines())}
    assert rows["K1"]["pages"] == 5 and rows["K2"]["pages"] is None and rows["K2"]["outcome"] == OK
