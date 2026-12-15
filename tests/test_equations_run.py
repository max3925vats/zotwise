"""`zotwise equations fill` with a fake session and a fake page renderer.
The store, a missing id, the usage limit stop keeping earlier sessions, refusal marks, --redo, the stop rules,
the dry run, the run log line, status and the unpinned skill. No test runs claude or pdftoppm."""

import io
import json
import sqlite3
from pathlib import Path

import pytest

from zotwise.equations import run as run_mod
from zotwise.equations.command import run_status
from zotwise.equations.run import EXIT_LIMIT, EXIT_OK, EXIT_STOP, FillOptions, run_fill
from zotwise.equations.store import read_current, read_refused
from zotwise.ingest import extract as extract_mod

from equations_fakes import FakeRenderer, FakeTranscribe, add_item, environment, equation, good, write_record


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path: Path):
    cfg, skill = environment(tmp_path)
    write_record(cfg, "AAAA0001", [equation("(1)"), equation("(2)", "x = 1"), equation("(3)", page=4)])
    write_record(cfg, "BBBB0002", [equation(None)])
    for key in ("AAAA0001", "BBBB0002"):
        add_item(cfg, key)
    return cfg, skill


def _run(cfg, skill, fake=None, renderer=None, **opts):
    out = io.StringIO()
    opts.setdefault("no_render", True)
    code = run_fill(cfg, FillOptions(**opts), extractor=fake or FakeTranscribe(data_dir=cfg.data_dir), out=out,
                    skill_dir=skill, verbose=True, renderer=renderer or FakeRenderer())
    return code, out.getvalue()


def _many(cfg, n: int = 13) -> None:
    """n more items with one null equation each, on one page each: 13 pages make two sessions."""
    for i in range(n):
        key = f"C{i:07d}"
        write_record(cfg, key, [equation("(1)")])
        add_item(cfg, key)


def _log_line(cfg) -> dict:
    lines = [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()]
    return [x for x in lines if x["type"] == "equations"][-1]


def test_a_run_stores_each_answer_and_renders_each_page_once(env):
    cfg, skill = env
    renderer = FakeRenderer()
    fake = FakeTranscribe(data_dir=cfg.data_dir)
    code, out = _run(cfg, skill, fake, renderer)
    assert code == EXIT_OK, out
    assert len(fake.calls) == 1 and fake.calls[0][2].startswith('/transcribe-equations "inputs" out="equations.yaml"')
    assert fake.seen[0]["files"] == ["equations.tsv", "pages/AAAA0001_p3.png", "pages/AAAA0001_p4.png",
                                     "pages/BBBB0002_p3.png"]
    assert sorted(renderer.calls) == [("AAAAA0001", 3), ("AAAAA0001", 4), ("ABBBB0002", 3)]
    rows = read_current(cfg.equations_path).rows
    assert sorted(rows) == [("AAAA0001", 1), ("AAAA0001", 3), ("BBBB0002", 1)]
    assert rows[("AAAA0001", 3)].page == 4 and rows[("AAAA0001", 3)].dpi == 150
    line = _log_line(cfg)
    assert line["equations_ok"] == 3 and line["stored_by_status"] == {"transcribed": 3}
    assert line["transcribed_by_confidence"] == {"high": 3} and line["render_skipped"] is True
    assert "Render: skipped (--no-render)" in out
    # Nothing is due any more.
    code, out = _run(cfg, skill)
    assert code == EXIT_OK and "due: 0" in out


def test_a_missing_id_and_a_dropped_entry_stay_due(env):
    cfg, skill = env

    def make(row):
        if row[0] == "AAAA0001#1":
            return None
        if row[0] == "AAAA0001#3":
            return {**good(row), "expression": "\\frac{a}{b"}
        return good(row)
    code, out = _run(cfg, skill, FakeTranscribe(make=make))
    assert code == EXIT_OK
    assert sorted(read_current(cfg.equations_path).rows) == [("BBBB0002", 1)]
    line = _log_line(cfg)
    assert line["missing"] == ["AAAA0001#1"] and line["dropped"] == ["AAAA0001#3: unbalanced {}"]
    code, out = _run(cfg, skill, dry_run=True)
    assert "due: 2" in out


def test_other_statuses_are_stored_and_not_due_again(env):
    cfg, skill = env
    make = lambda row: {"id": row[0], "status": "ambiguous", "note": "grouping unclear"}  # noqa: E731
    assert _run(cfg, skill, FakeTranscribe(make=make))[0] == EXIT_OK
    assert {f.status for f in read_current(cfg.equations_path).rows.values()} == {"ambiguous"}
    assert "due: 0" in _run(cfg, skill, dry_run=True)[1]
    # --redo with --keys: that item's ambiguous answers are due again, and a new answer supersedes the old row.
    assert "due: 2" in _run(cfg, skill, dry_run=True, keys=("AAAA0001",), redo=True)[1]
    assert _run(cfg, skill, keys=("AAAA0001",), redo=True)[0] == EXIT_OK
    conn = sqlite3.connect(cfg.equations_path)
    rows = conn.execute("SELECT item_key, position, status, superseded_at IS NULL FROM fills ORDER BY id").fetchall()
    conn.close()
    assert rows[-2:] == [("AAAA0001", 1, "transcribed", 1), ("AAAA0001", 3, "transcribed", 1)]
    assert ("AAAA0001", 1, "ambiguous", 0) in rows


def test_a_usage_limit_mid_run_keeps_earlier_sessions(env):
    cfg, skill = env
    _many(cfg)
    fake = FakeTranscribe(modes=["ok", "limit"])
    code, out = _run(cfg, skill, fake)
    assert code == EXIT_LIMIT and "Stopped: usage or rate limit at session 2" in out
    stored = read_current(cfg.equations_path).rows
    assert len(stored) == len(fake.seen[0]["rows"]) and len(fake.calls) == 2


def test_a_refused_session_marks_its_equations_on_that_model(env):
    cfg, skill = env
    code, out = _run(cfg, skill, FakeTranscribe(mode="refused"))
    assert code == EXIT_OK and "refused" in out
    marks = read_refused(cfg.equations_path)
    assert sorted((m.item_key, m.position, m.model) for m in marks) == [
        ("AAAA0001", 1, "claude-opus-5-5"), ("AAAA0001", 3, "claude-opus-5-5"), ("BBBB0002", 1, "claude-opus-5-5")]
    # A plain run on that model skips them; another model or named keys run them; a stored answer clears the mark.
    code, out = _run(cfg, skill, dry_run=True)
    assert "due: 0" in out and "Skipped, refused on this model before: 3" in out
    assert "due: 3" in _run(cfg, skill, dry_run=True, model="claude-opus-5")[1]
    fake = FakeTranscribe()
    assert _run(cfg, skill, fake, keys=("BBBB0002",))[0] == EXIT_OK
    assert [r[0] for r in fake.seen[0]["rows"]] == ["BBBB0002#1"]
    assert sorted((m.item_key, m.position) for m in read_refused(cfg.equations_path)) == [
        ("AAAA0001", 1), ("AAAA0001", 3)]


def test_three_failed_sessions_stop_and_a_protected_write_stops(env):
    cfg, skill = env
    _many(cfg, 40)
    code, out = _run(cfg, skill, FakeTranscribe(mode="failed_reply"), limit=200)
    assert code == EXIT_STOP and "3 consecutive failed sessions" in out
    code, out = _run(cfg, skill, FakeTranscribe(mode="stray", data_dir=cfg.data_dir))
    assert code == EXIT_STOP and "a protected path changed" in out
    assert not cfg.equations_path.exists()


def test_bad_yaml_fails_the_session_and_stores_nothing(env):
    cfg, skill = env
    code, out = _run(cfg, skill, FakeTranscribe(mode="bad_yaml"))
    assert code == EXIT_OK and "does not parse" in out and not cfg.equations_path.exists()


def test_limit_caps_equations_and_the_dry_run_writes_nothing(env):
    cfg, skill = env
    code, out = _run(cfg, skill, dry_run=True, limit=1)
    assert code == EXIT_OK and "this run takes 1 (--limit 1)" in out and "no page: 0; no PDF: 0" in out
    assert "AAAA0001  1 equation  1 page (p. 3)" in out
    assert not cfg.equations_path.exists() and not (cfg.data_dir / "run_log.jsonl").exists()
    fake = FakeTranscribe()
    _run(cfg, skill, fake, limit=1)
    assert [r[0] for r in fake.seen[0]["rows"]] == ["AAAA0001#1"]


def test_the_render_runs_after_a_run_unless_no_render(env, monkeypatch):
    cfg, skill = env
    calls = []
    import zotwise.summaries.report as summaries_report
    monkeypatch.setattr(summaries_report, "render_after", lambda c: calls.append(c) or {"notes_changed": 1})
    code, out = _run(cfg, skill, no_render=False)
    assert code == EXIT_OK and len(calls) == 1 and "Render: notes changed 1" in out


def test_unpinned_skill_and_missing_pdftoppm_refuse_on_stderr(env, tmp_path, monkeypatch, capsys):
    # On the process's own stdout, as on a terminal: the reason goes to stderr, so a caller piping stdout or
    # running with --quiet still sees why nothing ran.
    cfg, _ = env
    assert run_fill(cfg, FillOptions(), FakeTranscribe(), None, skill_dir=tmp_path / "none") == EXIT_STOP
    got = capsys.readouterr()
    assert "not pinned yet" in got.err and "not pinned yet" not in got.out
    _, skill = env
    monkeypatch.setattr(run_mod, "pdftoppm_renderer", lambda: (_ for _ in ()).throw(
        run_mod.ToolMissing("pdftoppm not found on PATH")))
    assert run_fill(cfg, FillOptions(), FakeTranscribe(), None, skill_dir=skill) == EXIT_STOP
    got = capsys.readouterr()
    assert "pdftoppm not found" in got.err and "pdftoppm not found" not in got.out
    assert not cfg.equations_path.exists()


def test_status(env):
    cfg, skill = env
    write_record(cfg, "DDDD0004", [equation("(1)", page=None)])
    _run(cfg, skill, FakeTranscribe(make=lambda r: {**good(r), "confidence": "medium", "note": "subscript"}
                                    if r[0] == "BBBB0002#1" else good(r)))
    out = io.StringIO()
    assert run_status(cfg, out) == 0
    text = out.getvalue()
    assert "Null equations in the corpus: 4 in 3 papers" in text and "Due on claude-opus-5-5: 0" in text
    assert "Stored for the current extraction: 3 (transcribed 3 (high 2, medium 1))" in text
    assert "No page: 1" in text and "No PDF: 0" in text and "Refused on a model: none" in text


def test_without_a_snapshot_status_and_the_dry_run_say_why_nothing_is_due(env):
    cfg, skill = env
    (cfg.zotero_out_dir / "inventory.json").unlink()
    out = io.StringIO()
    assert run_status(cfg, out) == 0
    text = out.getvalue()
    assert "Due on claude-opus-5-5: 0" in text and "No PDF: 3" in text
    assert "No Zotero snapshot, so every equation counts as having no PDF" in text
    code, text = _run(cfg, skill, dry_run=True)
    assert code == EXIT_OK and "No Zotero snapshot, so every equation counts as having no PDF" in text


def test_without_a_snapshot_status_still_counts_the_stored_answers(env):
    """Stored answers are read before the PDF: with no snapshot they show as stored, not as having no PDF."""
    cfg, skill = env
    _run(cfg, skill)
    (cfg.zotero_out_dir / "inventory.json").unlink()
    out = io.StringIO()
    assert run_status(cfg, out) == 0
    text = out.getvalue()
    assert "Stored for the current extraction: 3" in text and "No PDF: 0" in text


def test_status_counts_equations_going_straight_to_a_refusal_model_as_due(env):
    """As a run sends them: an equation refused on equations_model goes straight to the first refusal model."""
    import dataclasses
    cfg, skill = env
    _run(cfg, skill, FakeTranscribe(mode="refused"))
    out = io.StringIO()
    assert run_status(cfg, out) == 0 and "Due on claude-opus-5-5: 0" in out.getvalue()
    with_fallback = dataclasses.replace(cfg, equations_refusal_models=(("claude-sonnet-5-5", "medium"),))
    out = io.StringIO()
    assert run_status(with_fallback, out) == 0
    assert "Due: 3 (0 on claude-opus-5-5, 3 straight to the refusal fallback)" in out.getvalue(), out.getvalue()


def test_weekly_gate_counts_what_a_plain_run_would_take(env, monkeypatch):
    import importlib.util
    import sys
    from zotwise.config import REPO_ROOT
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("weekly_report_eq", REPO_ROOT / "scripts" / "weekly_report.py")
    wr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wr)
    monkeypatch.delenv("WEEKLY_RUN_FACTS", raising=False)
    cfg, skill = env
    assert wr._equations_due(cfg) == 3
    _run(cfg, skill, FakeTranscribe(mode="refused"))
    assert wr._equations_due(cfg) == 0          # refused on equations_model: not taken by a plain run
    assert wr.gates(cfg)["equations_due"] == 0


def test_pinned_skill_is_in_place():
    """The pinned copy is transcribe-equations 0.1.0, the arm eqpilot1 ran, so the real run no longer
    refuses. A repin changes the tag and the hash here on purpose."""
    from zotwise.equations.session import EQUATIONS_SKILL_DIR, skill_missing
    from zotwise.experiment.plan import skill_hash
    assert skill_missing(EQUATIONS_SKILL_DIR) == ""
    assert (EQUATIONS_SKILL_DIR / "PINNED").read_text().startswith("transcribe-equations-v0.1.0 ")
    assert skill_hash(EQUATIONS_SKILL_DIR).startswith("b52d10b8")


def test_two_workers_store_what_one_does(env, tmp_path):
    # Sessions on two workers; the parent stores each as it finishes, so the rows are those of one worker.
    cfg, skill = env
    _many(cfg, 30)
    code, out = _run(cfg, skill, workers=2)
    assert code == EXIT_OK and "Stopped" not in out
    rows = sorted(read_current(cfg.equations_path).rows)
    assert len(rows) == 33 and _log_line(cfg)["equations_ok"] == 33
    code, out = _run(cfg, skill, dry_run=True, workers=2)
    assert "2 workers" in out and "due: 0" in out
