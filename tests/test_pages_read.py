"""The session's Read calls on its PDF must cover pages 1 to `pages`;
a gap fails the paper with `pages not read: N, M`. No test runs claude: every extraction goes through FakeExtractor."""

import io
import json

import pytest

from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.extract import FAILED, OK
from zotwise.ingest.pages_read import covered, gap_reason, parse_pages, ranges
from zotwise.ingest.transcript import read_transcript
from zotwise.refs.run import Clients

from checks_fakes import text_pdf
from ingest_fakes import FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def _event(read_id, path, pages=None, error=False):
    use = {"type": "assistant", "message": {"model": "m", "content": [
        {"type": "tool_use", "id": read_id, "name": "Read",
         "input": {"file_path": path, **({"pages": pages} if pages else {})}}]}}
    res = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": read_id,
                                                    "is_error": error, "content": "x"}]}}
    return json.dumps(use) + "\n" + json.dumps(res)


def test_full_coverage_passes_over_several_calls_and_a_relative_path():
    t = read_transcript("\n".join([_event("a", "/tmp/run/KEY1.pdf", "1-20"), _event("b", "KEY1.pdf", "21-24")]))
    assert covered(t, "KEY1.pdf", 24) == set(range(1, 25)) and gap_reason(t, "KEY1.pdf", 24) is None


def test_a_missing_range_fails_naming_the_pages():
    t = read_transcript("\n".join([_event("a", "/t/KEY1.pdf", "1-4"), _event("b", "/t/KEY1.pdf", "10, 12"),
                                   _event("c", "/t/other.pdf", "5-9")]))
    assert gap_reason(t, "KEY1.pdf", 12) == "pages not read: 5-9, 11"


def test_a_read_that_errored_covers_nothing():
    t = read_transcript(_event("a", "/t/KEY1.pdf", "1-30", error=True))
    assert gap_reason(t, "KEY1.pdf", 3) == "pages not read: 1-3"


def test_a_whole_file_read_that_succeeded_covers_every_page_and_a_refused_one_none():
    assert gap_reason(read_transcript(_event("a", "/t/KEY1.pdf")), "KEY1.pdf", 14) is None
    assert gap_reason(read_transcript(_event("a", "/t/KEY1.pdf", error=True)), "KEY1.pdf", 14) == "pages not read: 1-14"


def test_an_en_dash_range_counts():
    assert gap_reason(read_transcript(_event("a", "/t/KEY1.pdf", "1\u20135")), "KEY1.pdf", 5) is None


def test_skipped_when_pages_was_not_counted():
    assert gap_reason(read_transcript(""), "KEY1.pdf", None) is None


def test_parsing_and_ranges():
    assert parse_pages("1-3, 7, x, 9-99", 10) == {1, 2, 3, 7, 9, 10}
    assert ranges([1, 2, 3, 5, 7, 8]) == "1-3, 5, 7-8"


@pytest.mark.parametrize("mode, outcome", [("ok", OK), ("whole_file", OK), ("skip_pages", FAILED)])
def test_in_an_ingest_run(tmp_path, mode, outcome):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    cfg = config(tmp_path)
    z.item("PAGE0001", pdf=text_pdf(["one", "two", "three"]))
    out = io.StringIO()
    run_ingest(cfg, Options(), fetch=z, extractor=FakeExtractor({"PAGE0001": mode}), out=out,
               refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    line = [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()
            if '"paper"' in x][-1]
    assert line["outcome"] == outcome
    if outcome == FAILED:
        assert line["reason"].startswith("pages not read: 2-3")
