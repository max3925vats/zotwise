"""`zotwise discovery status` on a fake inventory: reads only, creates nothing."""

import dataclasses
import io
import json

from zotwise.discovery import command
from zotwise.discovery.store import Candidate, open_store, store_path, upsert
from zotwise.discovery.vectors import embed_library

from related_fakes import FakeFactory
from test_discovery_store import T0
from test_discovery_vectors import ITEMS, _cfg


def _run(cfg, monkeypatch) -> str:
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": ITEMS}), encoding="utf-8")
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    out = io.StringIO()
    assert command.discovery_main(["status"], out) == 0
    return out.getvalue()


def test_status_on_a_fresh_library_creates_nothing(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    text = _run(cfg, monkeypatch)
    assert text.splitlines() == [
        "discovery status",
        "Library papers used by discovery: 3 (0 Reference papers left out; 1 without a title)",
        "  with an abstract: 1 (Zotero 1, OpenAlex 0)",
        "  title only: 2",
        "Vectors cached (fake/letters): title and abstract 0 of 1, title only 0 of 3",
        "Candidates in the store: 0",
        "Due for weekly triage: unknown (no store, no bar or no triage tables yet)",
        "Reference collections: none (discovery_reference_collections is empty)",
        'Ticked papers: added to "zotwise discovery"; 0 added so far, 0 were in Zotero already',
        "Cuts on: none",
        "Scholar Alerts: off (scholar_imap_user not set)",
        "Backlog candidates: none",
        "Backfill candidates: none",
        "Score in use: cold (no store yet)",
        "OpenAlex budget left today: unknown (no openalex_api_key in config.toml; add one)",
    ]
    assert not store_path(cfg.data_dir).exists() and not cfg.embeddings_path.exists()
    assert not cfg.refs_dir.exists()


def test_status_counts_vectors_and_candidates(tmp_path, monkeypatch):
    cfg = dataclasses.replace(_cfg(tmp_path), openalex_api_key="KEY")
    embed_library(cfg, ITEMS, FakeFactory())
    conn = open_store(store_path(cfg.data_dir))
    upsert(conn, Candidate("New paper", doi="10.1/n", authors=({"family": "Lee"},)), "journal", "1", "r", T0)
    conn.close()
    lines = _run(cfg, monkeypatch).splitlines()
    assert "Vectors cached (fake/letters): title and abstract 1 of 1, title only 3 of 3" in lines
    assert "Candidates in the store: 1" in lines
    assert lines[-1] == "OpenAlex budget left today: unknown (no call since the reset at midnight UTC)"
    assert "KEY" not in "\n".join(lines)


def test_status_without_a_model(tmp_path, monkeypatch):
    cfg = dataclasses.replace(_cfg(tmp_path), embedding_model=None)
    assert "Vectors cached: none (no embedding_model configured)" in _run(cfg, monkeypatch)


def test_status_shows_the_budget_the_last_run_saved(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from zotwise.discovery.budget_file import save, status_line
    from zotwise.net.hosts import Budget
    cfg = dataclasses.replace(_cfg(tmp_path), openalex_api_key="KEY")
    budget = Budget(limit=10000.0, remaining=9881.0)
    save(cfg.data_dir, budget, datetime(2026, 12, 13, 19, 20, tzinfo=timezone.utc))
    line = status_line(cfg.data_dir, "KEY", datetime(2026, 12, 13, 22, 0, tzinfo=timezone.utc))
    assert line.startswith("OpenAlex budget left today: 9,881 of 10,000 (as of ") and "midnight UTC" in line
    # The next day the reading says nothing about today's budget.
    assert "unknown" in status_line(cfg.data_dir, "KEY", datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc))
    assert "KEY" not in line


def test_reference_papers_are_counted_apart_from_untitled(tmp_path, monkeypatch):
    from zotwise.discovery.reference import REFERENCE
    cfg = _cfg(tmp_path)
    items = [dict(ITEMS[0], **{REFERENCE: True}), *ITEMS[1:]]
    lines = command.status_lines(cfg, items)
    assert lines[0] == "Library papers used by discovery: 2 (1 Reference paper left out; 1 without a title)"
