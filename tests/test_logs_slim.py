"""Slimming a transcript drops what the tools returned and keeps everything any reader takes from it: every
reader gives the same answer before and after, on recorded transcripts and on made-up ones of each session kind."""

import json
import os
from pathlib import Path

import pytest

from zotwise.ingest.pages_read import covered
from zotwise.ingest.reclassify import _ended
from zotwise.ingest.transcript import TIMEOUT_EVENT, is_fallback_line, read_transcript
from zotwise.logs.slim import is_mark, measure, slim_after_session, slim_file, slim_line
from zotwise.usage import last_event

RECORDED = sorted((Path(__file__).parent / "fixtures" / "transcripts").glob("*.log"))
PAGE_TEXT = "Retention of the protein rose with salt. " * 400


def _use(tool_id: str, name: str, given: dict) -> dict:
    return {"type": "assistant", "timestamp": "2026-11-30T10:00:00Z", "message": {
        "model": "claude-opus-5-5", "content": [{"type": "tool_use", "id": tool_id, "name": name, "input": given}]}}


def _result(tool_id: str, content, error: bool = False) -> dict:
    return {"type": "user", "timestamp": "2026-11-30T10:00:01Z",
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tool_id,
                                                     "is_error": error, "content": content}]},
            "tool_use_result": {"type": "text", "file": {"filePath": "x", "content": content}}}


def _made_up(kind: str) -> str:
    """A session of `kind` with an errored Read, a long and an image result, stderr, a fallback, usage."""
    reads = {"extract": "KEY1.pdf", "summaries": "inputs/packet.yaml", "equations": "inputs/page3.png",
             "triage": "inputs/records.jsonl", "consolidate": "inputs/dossier.md"}[kind]
    image = [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBOR" * 2000}}]
    events = [
        {"type": "system", "subtype": "init", "tools": ["Read", "Write"], "plugins": [], "mcp_servers": []},
        _use("r1", "Read", {"file_path": reads, "pages": "1-20"}),
        _result("r1", "File too large", error=True),
        _use("r2", "Read", {"file_path": reads, "pages": "1-10"}),
        _result("r2", PAGE_TEXT),
        _use("r3", "Read", {"file_path": reads, "pages": "11-20"}),
        _result("r3", image),
        _use("w1", "Write", {"file_path": "out.yaml", "content": "a: 1"}),
        _result("w1", [{"type": "text", "text": "File created"}]),
        {"type": "system", "subtype": "model_refusal_fallback", "original_model": "a", "fallback_model": "b"},
        {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed_warning", "rateLimitType": "five_hour",
                                                         "unifiedWindows": {"five_hour": {"utilization": 0.4}}}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "done", "num_turns": 5,
         "total_cost_usd": 1.5, "usage": {"input_tokens": 10, "output_tokens": 20}},
    ]
    lines = [json.dumps(e) for e in events]
    lines.insert(3, "Error: rate limit reached, resets 3pm")         # stderr shares the file
    lines.append(json.dumps({"type": TIMEOUT_EVENT, "minutes": 45}))
    return "\n".join(lines) + "\n"


def _readers(path: Path) -> tuple:
    text = path.read_text(encoding="utf-8", errors="replace")
    t = read_transcript(text)
    pages = covered(t, "KEY1.pdf", 20)
    fallbacks = [is_fallback_line(raw) for raw in path.read_bytes().splitlines()]
    return t, pages, fallbacks, last_event(path), _ended(path, text)


def _check_same(path: Path) -> None:
    before = _readers(path)
    mtime = path.stat().st_mtime_ns
    got = slim_file(path)
    assert path.stat().st_mtime_ns == mtime
    assert _readers(path) == before
    assert got.after <= got.before


@pytest.mark.parametrize("fixture", RECORDED, ids=lambda p: p.stem)
def test_recorded_transcripts_read_the_same_after_slimming(fixture, tmp_path):
    path = tmp_path / fixture.name
    path.write_bytes(fixture.read_bytes())
    _check_same(path)


@pytest.mark.parametrize("kind", ["extract", "summaries", "equations", "triage", "consolidate"])
def test_each_session_kind_reads_the_same_and_shrinks(kind, tmp_path):
    path = tmp_path / f"{kind}.log"
    path.write_text(_made_up(kind), encoding="utf-8")
    before = path.stat().st_size
    _check_same(path)
    t = read_transcript(path.read_text(encoding="utf-8"))
    assert t.failed_tool_ids == {"r1"} and t.timeout == "timed out after 45 minutes"
    assert t.refusal is not None and t.usage["output_tokens"] == 20
    assert path.stat().st_size < before / 5
    assert "Retention" not in path.read_text(encoding="utf-8")


def test_every_line_is_kept_in_order_and_stderr_byte_for_byte(tmp_path):
    path = tmp_path / "a.log"
    path.write_text(_made_up("extract"), encoding="utf-8")
    old = path.read_bytes().splitlines(keepends=True)
    slim_file(path)
    new = path.read_bytes().splitlines(keepends=True)
    assert len(new) == len(old)
    assert new[3] == old[3] == b"Error: rate limit reached, resets 3pm\n"
    for a, b in zip(old, new):
        if b'"type": "user"' not in a:
            assert a == b


def test_a_tool_result_keeps_its_id_and_error_and_the_length_of_its_content():
    line = json.dumps(_result("r9", PAGE_TEXT, error=True)).encode() + b"\n"
    event = json.loads(slim_line(line))
    block = event["message"]["content"][0]
    assert block == {"type": "tool_result", "tool_use_id": "r9", "is_error": True,
                     "content": {"slimmed": True, "chars": len(PAGE_TEXT)}}
    assert is_mark(event["tool_use_result"]) and event["timestamp"] == "2026-11-30T10:00:01Z"


def test_paper_text_naming_the_refusal_stays_unread_and_injected_text_stays():
    injected = {"type": "user", "message": {"content": [
        {"type": "text", "text": "Your response above was stopped by a safety classifier"}]}}
    line = json.dumps(injected).encode() + b"\n"
    assert slim_line(line) is line


def test_slimming_twice_changes_nothing(tmp_path):
    path = tmp_path / "a.log"
    path.write_text(_made_up("summaries"), encoding="utf-8")
    slim_file(path)
    once = path.read_bytes()
    again = slim_file(path)
    assert path.read_bytes() == once and again.saved == 0 and measure(path).saved == 0


def test_measure_writes_nothing_and_predicts_the_slimmed_size(tmp_path):
    path = tmp_path / "a.log"
    path.write_text(_made_up("equations"), encoding="utf-8")
    raw = path.read_bytes()
    predicted = measure(path)
    assert path.read_bytes() == raw
    assert slim_file(path).after == predicted.after == path.stat().st_size


def test_a_file_with_nothing_to_slim_is_not_rewritten(tmp_path):
    path = tmp_path / "run.log"
    path.write_text("plain run log line\n", encoding="utf-8")
    inode = path.stat().st_ino
    slim_file(path)
    assert path.stat().st_ino == inode and not list(tmp_path.glob(".*.slim"))


def test_mode_is_kept_and_no_temp_file_is_left(tmp_path):
    path = tmp_path / "a.log"
    path.write_text(_made_up("triage"), encoding="utf-8")
    os.chmod(path, 0o640)
    slim_file(path)
    assert path.stat().st_mode & 0o777 == 0o640 and [p.name for p in tmp_path.iterdir()] == ["a.log"]


def test_after_session_honours_keep_full_and_a_missing_log(tmp_path):
    path = tmp_path / "a.log"
    path.write_text(_made_up("extract"), encoding="utf-8")
    raw = path.read_bytes()
    assert slim_after_session(path, keep_full=True) is None and path.read_bytes() == raw
    assert slim_after_session(tmp_path / "none.log", keep_full=False) is None
    got = slim_after_session(path, keep_full=False)
    assert got is not None and got.saved > 0
