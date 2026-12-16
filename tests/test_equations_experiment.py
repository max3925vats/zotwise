"""`zotwise experiment equations` with a fake session and page renderer: inputs
built once, repeats kept, nothing stored, and the comparison with a small reference (whitespace removed, differing
pairs side by side in equations_report.md). No test runs claude or pdftoppm."""

import io
from pathlib import Path

import pytest

from zotwise.equations.store import Fill, Provenance, connect, write_fill
from zotwise.experiment.equations import EquationsOptions, run_equations_experiment
from zotwise.experiment.equations_report import compare, squash
from zotwise.ingest import extract as extract_mod

from equations_fakes import EXTRACTED_AT, FakeRenderer, FakeTranscribe, add_item, environment, equation, write_record

REFERENCE = """\
- item_key: AAAA0001
  position: 1
  label: "Eq. 1"
  page: 3
  expected_status: transcribed
  expected_expression: |-
    k = \\frac{a}{b}
- item_key: AAAA0001
  position: 3
  label: "Eq. 3"
  page: 3
  expected_status: transcribed
  expected_expression: |-
    q = c + d
- item_key: BBBB0002
  position: 1
  label: "Unnumbered eq. 1"
  page: 3
  expected_status: ambiguous
  expected_expression: null
"""


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path: Path):
    cfg, skill = environment(tmp_path)
    write_record(cfg, "AAAA0001", [equation("(1)"), equation("(2)", "x = 1"), equation("(3)")])
    write_record(cfg, "BBBB0002", [equation(None)])
    for key in ("AAAA0001", "BBBB0002"):
        add_item(cfg, key)
    ref = tmp_path / "reference.yaml"
    ref.write_text(REFERENCE)
    return cfg, skill, ref


def make(row):
    if row[0] == "AAAA0001#1":
        return {"id": row[0], "status": "transcribed", "expression": "k=\\frac{a}{b}", "confidence": "high",
                "unlisted_symbols": [], "note": None}
    if row[0] == "AAAA0001#3":
        return {"id": row[0], "status": "transcribed", "expression": "q = c \\pm d", "confidence": "high",
                "unlisted_symbols": [], "note": None}
    return {"id": row[0], "status": "transcribed", "expression": "z", "confidence": "low", "note": "guess"}


def test_compare_ignores_whitespace_only():
    assert squash(" a \\, b\n c ") == "a\\,bc"
    ref = {"expected_status": "transcribed", "expected_expression": "a + b"}
    assert compare({"status": "transcribed", "expression": "a+b"}, ref) == (True, "")
    assert compare({"status": "transcribed", "expression": "a-b"}, ref) == (False, "expression differs")
    assert compare({"status": "ambiguous"}, ref) == (False, "status ambiguous, expected transcribed")
    assert compare(None, ref) == (False, "no entry")


def test_experiment_compares_with_the_reference_and_stores_nothing(env):
    cfg, skill, ref = env
    # A stored answer does not stop the experiment from running the equation.
    conn = connect(cfg.equations_path)
    write_fill(conn, Fill("AAAA0001", 1, EXTRACTED_AT, "transcribed", "", "Eq. 1", 3, 150, "k", "high"),
               Provenance("r", "m", "high", "h"))
    conn.commit()
    conn.close()
    fake, renderer, out = FakeTranscribe(make=make), FakeRenderer(), io.StringIO()
    code = run_equations_experiment(cfg, EquationsOptions("eqpilot", ("AAAA0001", "BBBB0002"), 2, skill_dir=skill,
                                                          reference=ref), fake, out, renderer)
    assert code == 0, out.getvalue()
    assert len(fake.calls) == 2 and len(renderer.calls) == 2          # pages rendered once, for both repeats
    assert [r[0] for r in fake.seen[0]["rows"]] == ["AAAA0001#1", "AAAA0001#3", "BBBB0002#1"]
    root = cfg.data_dir / "experiments" / "eqpilot"
    arms = [p.name for p in root.iterdir() if p.is_dir() and p.name != "equations-inputs"]
    assert len(arms) == 1 and sorted(p.name for p in (root / arms[0]).glob("equations.?.yaml")) == [
        "equations.1.yaml", "equations.2.yaml"]
    # Its own report file: an extraction experiment's report.md of the same name is left alone.
    assert not (root / "report.md").exists()
    report = (root / "equations_report.md").read_text()
    assert "Matches the reference (whitespace removed): repeat 1 1 of 3, repeat 2 1 of 3" in report
    assert "| AAAA0001#1 | Eq. 1 | 3 | transcribed high, match | transcribed high, match |" in report
    assert "#### AAAA0001#3 (Eq. 3), repeat 1" in report
    assert "Expected (transcribed):\n\n```latex\nq = c + d\n```\n\nGot (transcribed, high):\n\n```latex\nq = c \\pm d\n```" \
        in report
    assert "status transcribed, expected ambiguous" in report
    # Nothing stored: the one row is the one written above.
    conn = connect(cfg.equations_path)
    assert conn.execute("SELECT count(*) FROM fills").fetchone()[0] == 1
    conn.close()
    # The same command resumes: kept repeats are skipped, the inputs are not rebuilt.
    fake2 = FakeTranscribe(make=make)
    assert run_equations_experiment(cfg, EquationsOptions("eqpilot", (), 2, skill_dir=skill), fake2,
                                    io.StringIO(), FakeRenderer()) == 0
    assert fake2.calls == []


def test_items_without_page_or_pdf_are_left_out_and_said(env):
    cfg, skill, _ = env
    write_record(cfg, "CCCC0003", [equation("(1)", page=None)])
    write_record(cfg, "DDDD0004", [equation("(1)")])                   # no attachment
    out = io.StringIO()
    code = run_equations_experiment(cfg, EquationsOptions("e2", ("CCCC0003", "DDDD0004", "BBBB0002"), 1,
                                                          skill_dir=skill), FakeTranscribe(), out, FakeRenderer())
    assert code == 0
    assert "left out: 2 (CCCC0003#1 no page; DDDD0004#1 no PDF)" in out.getvalue()


def test_unknown_key_and_missing_skill_write_nothing(env, tmp_path):
    cfg, skill, _ = env
    out = io.StringIO()
    assert run_equations_experiment(cfg, EquationsOptions("e3", ("ZZZZ9999",), skill_dir=skill), FakeTranscribe(),
                                    out, FakeRenderer()) == 1
    assert "not in the corpus" in out.getvalue()
    assert run_equations_experiment(cfg, EquationsOptions("e4", ("AAAA0001",), skill_dir=tmp_path / "no"),
                                    FakeTranscribe(), io.StringIO(), FakeRenderer()) == 1


def test_without_a_snapshot_every_equation_counts_as_having_no_pdf(env):
    cfg, skill, _ = env
    # Without the snapshot a held-out paper cannot be told apart, and its current PDF may not be the one its
    # equations were read from: no PDF is read for anyone, and the reason is said.
    (cfg.zotero_out_dir / "inventory.json").unlink()
    out, renderer, fake = io.StringIO(), FakeRenderer(), FakeTranscribe()
    code = run_equations_experiment(cfg, EquationsOptions("e5", ("AAAA0001", "BBBB0002"), 1, skill_dir=skill),
                                    fake, out, renderer)
    assert code == 1, out.getvalue()
    assert renderer.calls == [] and fake.calls == []
    assert "No Zotero snapshot" in out.getvalue() and "nothing written" in out.getvalue()
    assert "left out: 3 (AAAA0001#1 no PDF; AAAA0001#3 no PDF; BBBB0002#1 no PDF)" in out.getvalue()
    # No inputs are kept, so the same command builds them once the snapshot is back.
    assert not (cfg.data_dir / "experiments" / "e5" / "equations-inputs").exists()


def test_a_failed_repeat_exits_1(env):
    cfg, skill, _ = env
    out = io.StringIO()
    code = run_equations_experiment(cfg, EquationsOptions("e6", ("AAAA0001",), 2, skill_dir=skill),
                                    FakeTranscribe(modes=["bad_yaml", "bad_yaml"]), out, FakeRenderer())
    assert code == 1, out.getvalue()
    assert "2 of 2 repeats failed" in out.getvalue()


def test_a_refused_only_session_run_exits_1(env):
    # A refused session is no clean run, as a failed one: a script or the app reads the exit code alone.
    cfg, skill, _ = env
    out = io.StringIO()
    code = run_equations_experiment(cfg, EquationsOptions("e7", ("AAAA0001",), 1, skill_dir=skill),
                                    FakeTranscribe(mode="refused"), out, FakeRenderer())
    assert code == 1, out.getvalue()
    assert "refused" in out.getvalue() and "1 of 1 repeats failed" in out.getvalue()


def test_a_session_usage_limit_stops_with_exit_3_and_a_manifest_row(env):
    # The second repeat's session meets a usage limit: the run stops there (exit 3, as at a cap), the session is
    # in the manifest as usage_limit, and the same command resumes it.
    import json
    from zotwise.experiment.equations import MANIFEST
    cfg, skill, ref = env
    fake, out = FakeTranscribe(make=make, modes=["ok", "limit"]), io.StringIO()
    code = run_equations_experiment(cfg, EquationsOptions("eqlimit", ("AAAA0001", "BBBB0002"), 2, skill_dir=skill),
                                    fake, out, FakeRenderer())
    assert code == 3, out.getvalue()
    rows = [json.loads(x) for x in (cfg.data_dir / "experiments" / "eqlimit" / MANIFEST).read_text().splitlines()]
    assert [(r["repeat"], r["outcome"]) for r in rows] == [(1, "ok"), (2, "usage_limit")]
    again = FakeTranscribe(make=make)
    assert run_equations_experiment(cfg, EquationsOptions("eqlimit", ("AAAA0001", "BBBB0002"), 2, skill_dir=skill),
                                    again, io.StringIO(), FakeRenderer()) == 0
    assert len(again.calls) == 1
