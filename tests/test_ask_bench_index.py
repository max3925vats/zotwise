"""The PaperQA2 benchmark's index step, with a fake runner subprocess: which papers go in, how their PDFs are
placed, the manifest, the record, reuse, and the refusals. Nothing here starts PaperQA2."""

import csv
import io
import json
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ask_fakes import A, B, C, build
from zotwise.ask.bench import common
from zotwise.ask.bench import index as ix

MONDAY = datetime(2026, 11, 30, 12, 0)
TUESDAY_EVENING = datetime(2026, 12, 1, 19, 0)


class FakeRunner:
    """Stands in for `uv run ... python -m pqa_bench job.json`: reads the job, writes a result, records the
    environment it was given."""

    def __init__(self, failed: List[str] = ()) -> None:   # type: ignore[assignment]
        self.calls: List[Dict[str, Any]] = []
        self.failed = list(failed)

    def __call__(self, argv: List[str], cwd: str, env: Dict[str, str], check: bool) -> Any:
        job = json.loads(Path(argv[-1]).read_text())
        self.calls.append({"argv": argv, "env": env, "job": job})
        (Path(job["index_dir"]) / job["index_name"]).mkdir(parents=True, exist_ok=True)
        listed = list(csv.DictReader(Path(job["manifest"]).open()))
        Path(job["out"]).write_text(json.dumps({"indexed": len(listed) - len(self.failed), "failed": self.failed,
                                                "versions": {"paper-qa": "2026.8.12"}}))
        return subprocess.CompletedProcess(argv, 0)


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    c = build(tmp_path)
    conn = sqlite3.connect(c.corpus_db_path)
    conn.execute("INSERT INTO meta VALUES ('built_at', '2026-11-30T21:26:53+00:00')")
    conn.commit()
    conn.close()
    model = tmp_path / "hf" / "bge"
    model.mkdir(parents=True)
    monkeypatch.setattr(ix, "embedding_snapshot", lambda: model)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-pass")
    return c


def test_plan_takes_papers_with_one_pdf_and_says_why_others_are_left_out(cfg):
    plan = ix.plan_index(cfg)
    assert [p.key for p in plan.papers] == [A]
    assert dict(plan.left_out) == {B: "no PDF file in Zotero", C: "2 PDFs, of which ingest reads none"}
    assert plan.papers[0].authors == ("Smith", "Zhou")      # by position, not insertion order
    assert plan.index_name.startswith(f"pqa_{plan.hash[:12]}_20261130212653")


def test_plain_pdf_is_a_symlink_and_a_wrapped_one_a_repaired_copy(tmp_path):
    plain = build(tmp_path / "p")
    paper = ix.plan_index(plain).papers[0]
    folder = tmp_path / "out"
    folder.mkdir()
    assert ix.place_pdf(paper, folder) is None
    assert (folder / f"{A}.pdf").is_symlink()
    wrapped = build(tmp_path / "w", mime_wrapped=True)
    paper = ix.plan_index(wrapped).papers[0]
    source = Path(paper.source).read_bytes()
    assert ix.place_pdf(paper, folder) is None             # replaces the earlier link
    target = folder / f"{A}.pdf"
    assert not target.is_symlink() and target.read_bytes().startswith(b"%PDF")
    assert Path(paper.source).read_bytes() == source       # the Zotero file is only read


def test_build_writes_manifest_and_record_and_passes_no_provider_key(cfg):
    run, out = FakeRunner(), io.StringIO()
    assert ix.run_index(cfg, out, run=run, now=lambda: MONDAY) == 0
    rows = list(csv.DictReader(common.manifest_path(cfg).open()))
    assert [(r["file_location"], r["docname"], r["year"]) for r in rows] == [(f"{A}.pdf", A, "2019")]
    assert json.loads(rows[0]["authors"]) == ["Smith", "Zhou"]
    rec = json.loads(common.index_record_path(cfg).read_text())
    assert rec["papers_indexed"] == 1 and rec["settings_hash"] == common.settings_hash()
    assert rec["item_keys"] == [A]
    assert {r["item_key"] for r in rec["left_out"]} == {B, C}
    assert rec["corpus_built_at"] == "2026-11-30T21:26:53+00:00"
    env = run.calls[0]["env"]
    assert "OPENAI_API_KEY" not in env and "ANTHROPIC_API_KEY" not in env
    assert env["PQA_HOME"] == str(common.home(cfg))
    assert run.calls[0]["job"]["action"] == "index" and "models" not in run.calls[0]["job"]


def test_same_corpus_reuses_the_index_and_a_new_corpus_builds_another(cfg):
    run = FakeRunner()
    assert ix.run_index(cfg, io.StringIO(), run=run, now=lambda: MONDAY) == 0
    out = io.StringIO()
    assert ix.run_index(cfg, out, run=run, now=lambda: MONDAY) == 0
    assert len(run.calls) == 1 and "reused" in out.getvalue()
    conn = sqlite3.connect(cfg.corpus_db_path)
    conn.execute("UPDATE meta SET value = '2026-12-02T08:00:00+00:00' WHERE key = 'built_at'")
    conn.commit()
    conn.close()
    assert ix.run_index(cfg, io.StringIO(), run=run, now=lambda: MONDAY) == 0
    assert len(run.calls) == 2
    assert run.calls[1]["job"]["index_name"] != run.calls[0]["job"]["index_name"]


def test_a_file_paperqa_cannot_parse_is_recorded_as_left_out(cfg):
    assert ix.run_index(cfg, io.StringIO(), run=FakeRunner(failed=[f"{A}.pdf"]), now=lambda: MONDAY) == 0
    rec = json.loads(common.index_record_path(cfg).read_text())
    assert {"item_key": A, "reason": "PaperQA2 could not parse it"} in rec["left_out"]


def test_refuses_without_the_embedding_model_and_in_the_weekly_window(cfg, monkeypatch):
    run, out = FakeRunner(), io.StringIO()
    assert ix.run_index(cfg, out, run=run, now=lambda: TUESDAY_EVENING) == 1
    assert "weekly run window" in out.getvalue()
    monkeypatch.setattr(ix, "embedding_snapshot", lambda: None)
    out = io.StringIO()
    assert ix.run_index(cfg, out, run=run, now=lambda: MONDAY) == 1
    assert "not in the Hugging Face cache" in out.getvalue() and not run.calls


def test_dry_run_builds_nothing_and_names_what_is_left_out(cfg):
    run, out = FakeRunner(), io.StringIO()
    assert ix.run_index(cfg, out, dry=True, run=run, now=lambda: MONDAY) == 0
    text = out.getvalue()
    assert "Papers: 1 of 3" in text and f"left out {C}: 2 PDFs" in text and "would be built" in text
    assert not run.calls and not common.home(cfg).exists()


def test_a_corpus_database_without_a_meta_table_is_one_line_not_a_traceback(cfg):
    conn = sqlite3.connect(cfg.corpus_db_path)
    conn.execute("DROP TABLE meta")
    conn.commit()
    conn.close()
    run, out = FakeRunner(), io.StringIO()
    assert ix.run_index(cfg, out, dry=True, run=run, now=lambda: MONDAY) == 1
    assert "meta" in out.getvalue() and "zotwise db build" in out.getvalue() and not run.calls


def test_a_failed_file_reported_as_a_path_is_still_its_paper(cfg):
    """PaperQA2 may name a failed document by its path: the paper is still left out and not counted as indexed."""
    assert ix.run_index(cfg, io.StringIO(), run=FakeRunner(failed=[f"papers/{A}.pdf"]), now=lambda: MONDAY) == 0
    rec = json.loads(common.index_record_path(cfg).read_text())
    assert {"item_key": A, "reason": "PaperQA2 could not parse it"} in rec["left_out"]
    assert A not in rec["item_keys"]


def test_a_held_library_lock_ends_the_index_with_exit_5_and_builds_nothing(cfg, capsys):
    from zotwise.lock import LIBRARY, locks
    run = FakeRunner()
    with locks(cfg.data_dir, (LIBRARY,), "a weekly run", lambda m: None):
        assert ix.run_index(cfg, sys.stdout, run=run, now=lambda: MONDAY) == 5
    got = capsys.readouterr()
    assert "a weekly run" in got.err and run.calls == []
