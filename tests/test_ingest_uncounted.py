"""Outcomes that say nothing about the paper are skipped, not failed, so they never count toward a failure hold or
the consecutive-failures stop: a final JSON already in place, and a worker the run stopped before its session
started. The reason stays in the outcome for the report."""

from zotwise.ingest.extract import FAILED, SKIPPED, STOPPED_EXIT, Context, Outcome, classify, extract_session
from zotwise.ingest.queue import Candidate


def _candidate(key: str) -> Candidate:
    return Candidate(item_key=key, title="T", date_added=None, pdf_path=None, sha256_zotero=None,
                     attachment_key=None, mime_wrapped=False, reason=None)


def test_a_final_json_already_in_place_is_skipped_with_its_reason(tmp_path):
    final = tmp_path / "out" / "0.6.1" / "K1.json"
    final.parent.mkdir(parents=True)
    final.write_text("{}")
    ctx = Context(run_id="r1", data_dir=tmp_path, version="0.6.1", model="m",
                  tmp_root=tmp_path / "tmp")
    out, _pending = extract_session(_candidate("K1"), ctx)
    assert out.outcome == SKIPPED and "already exists" in (out.reason or "")
    assert final.read_text() == "{}"


def test_a_worker_stopped_before_its_session_is_skipped(tmp_path):
    out = Outcome(item_key="K1", outcome=FAILED, exit_code=STOPPED_EXIT)
    classify("K1", "m", tmp_path / "K1.json", "zotwise: the run was stopping; no session started\n", out)
    assert out.outcome == SKIPPED and "stopping" in (out.reason or "")
