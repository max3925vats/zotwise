"""Queue eligibility and order, and the transcript rules, as pure functions."""

import json
from pathlib import Path

import pytest

from zotwise.ingest.queue import (EXTRACTED, HELD, MULTIPLE_PDFS, NO_PDF, PDF_MISSING, SHARED_PDF, TYPE, decide,
                                   order, shared_hashes)
from zotwise.ingest.skill import build_command, skill_version
from zotwise.ingest.transcript import read_transcript, replied_failed

from ingest_fakes import assistant, result


def _item(key, item_type="journalArticle", tags=(), pdfs=(("sha-" + "x", True),), added="2024-01-01", cols=()):
    return {"item_key": key, "item_type": item_type, "tags": list(tags), "date_added": added, "title": key,
            "collections": list(cols),
            "attachments": [{"attachment_key": f"AT{key}{i}", "is_pdf": True, "link_mode": "imported_file",
                             "exists": exists, "sha256": f"{sha}{key}{i}", "path": "/z/p.pdf"}
                            for i, (sha, exists) in enumerate(pdfs)]}


def _reason(item, tmp_path, shared=frozenset(), held=frozenset()):
    return decide(item, set(shared), set(held), tmp_path).reason


# Eligibility, rule by rule.

def test_item_type_rule_and_extract_tag_override(tmp_path):
    assert _reason(_item("K1"), tmp_path) is None
    for ok_type in ("conferencePaper", "preprint", "report", "magazineArticle", "bookSection"):
        assert _reason(_item("K1", ok_type), tmp_path) is None
    assert _reason(_item("K1", "book"), tmp_path) == TYPE
    assert _reason(_item("K1", "thesis", tags=["extract"]), tmp_path) is None


def test_exactly_one_existing_pdf(tmp_path):
    assert _reason(_item("K1", pdfs=()), tmp_path) == NO_PDF
    assert _reason(_item("K1", pdfs=(("a", True), ("b", True))), tmp_path) == MULTIPLE_PDFS
    assert _reason(_item("K1", pdfs=(("a", False),)), tmp_path) == PDF_MISSING
    web_only = _item("K1")
    web_only["attachments"][0]["link_mode"] = "linked_url"
    assert _reason(web_only, tmp_path) == NO_PDF


def test_shared_pdf_hold(tmp_path):
    a, b = _item("K1"), _item("K2")
    b["attachments"][0]["sha256"] = a["attachments"][0]["sha256"]
    shared = shared_hashes([a, b, _item("K3")])
    assert shared == {a["attachments"][0]["sha256"]}
    assert _reason(a, tmp_path, shared) == SHARED_PDF and _reason(b, tmp_path, shared) == SHARED_PDF


def test_held_and_already_extracted(tmp_path):
    assert _reason(_item("K1"), tmp_path, held={"K1"}) == HELD
    (tmp_path / "K1.json").write_text("{}")
    assert _reason(_item("K1"), tmp_path) == EXTRACTED
    (tmp_path / "K1.json").write_text("{broken")
    c = decide(_item("K1"), set(), set(), tmp_path)
    assert c.reason is None and c.invalid_json


# Order.

COLS = [{"key": "C1", "name": "Chromatography", "parent_key": None},
        {"key": "C1A", "name": "Multimodal", "parent_key": "C1"},
        {"key": "C2", "name": "Filtration", "parent_key": None},
        {"key": "C3", "name": "Other", "parent_key": None}]


def _ordered(items, priority, explicit=None, tmp_path=Path("/nonexistent")):
    cands = [decide(i, set(), set(), tmp_path) for i in items]
    return [c.item_key for c in order(cands, {i["item_key"]: i for i in items}, priority, COLS, explicit)]


def test_order_by_priority_collection_then_newest_first():
    items = [_item("OLD", added="2020-01-01"), _item("NEW", added="2025-01-01"),
             _item("FIL", added="2019-01-01", cols=["C2"]),
             _item("SUB", added="2018-01-01", cols=["C1A"]),          # sub-collection counts for its parent
             _item("BOTH", added="2017-01-01", cols=["C3", "C2"]),
             _item("NODATE", added=None)]
    assert _ordered(items, ["Chromatography", "Filtration"]) == ["SUB", "FIL", "BOTH", "NEW", "OLD", "NODATE"]
    assert _ordered(items, []) == ["NEW", "OLD", "FIL", "SUB", "BOTH", "NODATE"]


def test_items_restricts_and_sets_order_only():
    items = [_item("A", added="2025-01-01"), _item("B", added="2020-01-01"), _item("C")]
    assert _ordered(items, [], explicit=["B", "A", "ZZ", "B"]) == ["B", "A"]


# Skill and invocation.

def test_skill_version_and_exact_session_flags(tmp_path):
    assert skill_version() == "0.6.1"
    argv = build_command(tmp_path / "K1.pdf", tmp_path / "out" / "K1.json", "claude-opus-5-5", "ab" * 32,
                         "2026-10-13T09:00:00Z", "K1", effort="high")
    assert argv[:2] == ["claude", "-p"]
    assert argv[2] == (f'/paper-extract "{tmp_path / "K1.pdf"}" model_id=claude-opus-5-5 '
                       f'out="{tmp_path / "out" / "K1.json"}" pdf_sha256={"ab" * 32} '
                       "extracted_at=2026-10-13T09:00:00Z item_key=K1")
    assert argv[3:] == ["--model", "claude-opus-5-5", "--effort", "high", "--permission-mode", "acceptEdits",
                        "--tools", "Read,Write,Edit", "--setting-sources", "project", "--strict-mcp-config",
                        "--output-format", "stream-json", "--verbose"]
    # No shell command in the session, so nothing allows a tool and nothing names Bash.
    assert not any(a.startswith(("--allowed", "--allowedTools")) or "Bash" in a for a in argv)


# Transcript: serving models, FAILED reply, usage limit.

def test_served_models_skip_synthetic_and_non_json_lines():
    t = read_transcript("\n".join(["warning: something on stderr", assistant("claude-opus-5-5"),
                                   assistant("<synthetic>", "client note"), assistant("claude-opus-5-5"),
                                   result("data/out/0.6.0/K1.json")]))
    assert t.served == ["claude-opus-5-5"] and t.limit is None and replied_failed(t) is None


def test_failed_reply():
    t = read_transcript(result("FAILED: Read tool error"))
    assert replied_failed(t) == "FAILED: Read tool error"


@pytest.mark.parametrize("text", [
    result("Claude AI usage limit reached|1760400000", is_error=True),
    result("API Error: 429 rate_limit_error", is_error=False, subtype="error_during_execution"),
    "\n".join([assistant("<synthetic>", "You've hit your limit · resets 3pm"), result("x", is_error=True)]),
    'API Error: 429 {"type":"error","error":{"type":"rate_limit_error"}}',
    json.dumps({"type": "result", "is_error": True, "result": "", "errors": ["Rate limit exceeded"]}),
])
def test_usage_limit_detected(text):
    assert read_transcript(text).limit


def test_limit_words_in_a_successful_reply_are_not_a_limit():
    # The paper itself may discuss rate limits; only error-shaped content is matched.
    t = read_transcript("\n".join([assistant("claude-opus-5-5", "the rate limit of adsorption"),
                                   result("data/out/0.6.0/K1.json, usage limit discussed")]))
    assert t.limit is None
