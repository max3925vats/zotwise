"""The experiment report for input modes: extraction_alternatives.md and spot_check.md,
with fake sessions, a fake Batch client and the fake embedder. Nothing is written to checks.sqlite."""

import io
from pathlib import Path
from typing import Any, Dict

import pytest

from zotwise.checks.pages import PdfText, make_page
from zotwise.checks.rows import Thresholds
from zotwise.experiment import report as report_mod
from zotwise.checks.rows import whole_pdf as _whole_pdf
from zotwise.experiment.alternatives import PRODUCTION, check_record, usage_section, wanted
from zotwise.experiment.plan import Arm
from zotwise.experiment.report import run_report
from zotwise.experiment.run import RunOptions, run_experiment
from zotwise.ingest import extract as extract_mod

from related_fakes import fake_loader
from test_experiment_api import FakeClient, _api, env  # noqa: F401  (the fixture)
from test_experiment_inputs import ModeSession

T = Thresholds(quote=80.0, title=80.0, min_chars=10, max_bad_share=0.05, suspect_rows=3, suspect_share=0.2)


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def test_both_reports_beside_production(env):  # noqa: F811
    tmp, cfg, lab = env
    assert run_experiment(cfg, RunOptions(name="alt", repeats=1, items=["K1", "K2"], input="md", skill_dir=lab),
                          extractor=ModeSession(), out=io.StringIO()) == 0
    _api(cfg, FakeClient({"K2": "refusal"}), input="md", items=["K1", "K2"], skill_dir=lab)
    checks_before = cfg.checks_path.read_bytes() if cfg.checks_path.exists() else None
    out = io.StringIO()
    assert run_report(cfg, "alt", out, loader=fake_loader) == 0
    root = cfg.data_dir / "experiments" / "alt"
    alt = (root / "extraction_alternatives.md").read_text()
    spot = (root / "spot_check.md").read_text()
    assert "`production`" in alt and "api-md_claude-opus-5-5_high_" in alt and "md_claude-opus-5-5_high_" in alt
    for head in ("## 1. Outcome", "## 2. Array counts", "## 3. Checks against the PDF", "## 4. Agreement",
                 "## 5 and 6.", "## 7. Refusals"):
        assert head in alt
    assert "refusal (cyber)" in alt and "report no input tokens or cost" in alt
    assert "## K1" in spot and "### production" in spot and "Equations:" in spot
    assert (cfg.checks_path.read_bytes() if cfg.checks_path.exists() else None) == checks_before
    assert "\u2014" not in alt + spot


def test_a_pdf_only_experiment_writes_no_alternatives(env):  # noqa: F811
    tmp, cfg, lab = env
    from ingest_fakes import FakeExtractor
    run_experiment(cfg, RunOptions(name="alt", repeats=1, items=["K1"]), extractor=FakeExtractor(), out=io.StringIO())
    assert run_report(cfg, "alt", io.StringIO(), loader=fake_loader) == 0
    assert not (cfg.data_dir / "experiments" / "alt" / "extraction_alternatives.md").exists()
    assert report_mod.ALTERNATIVES == "extraction_alternatives.md"


def test_wanted():
    def arm(mode: str) -> Arm:
        return Arm("m", "high", Path("."), "0.1.0", "h", False, mode)
    assert not wanted({"a": arm("pdf")}) and wanted({"a": arm("pdf"), "b": arm("md")})
    assert wanted({"a": arm("api")})


def _pdf(*texts: str) -> PdfText:
    return PdfText(sha256_read="x", pages=[make_page(i + 1, t) for i, t in enumerate(texts)])


def test_a_row_without_a_page_is_searched_over_the_whole_pdf():
    pdf = _pdf("an introduction with enough words here", "the measured capacity was 42 mg/mL at pH 7 overall")
    assert _whole_pdf("Results; Table 2", 2) == ("Results; Table 2; PDF p. 1; PDF p. 2", True)
    assert _whole_pdf("p. 3; PDF p. 2; Results", 2) == ("p. 3; PDF p. 2; Results", False)
    record: Dict[str, Any] = {"quantitative_results": [
        {"value": "42", "units": "mg/mL", "evidence_location": "Results",
         "evidence_quote": "the measured capacity was 42 mg/mL at pH 7"}], "key_parameters": [{"value": "7"}]}
    got = check_record(record, pdf, T)
    assert got["results"] == {"found": 1, "whole PDF": 1} and got["parameters"] == {"found": 1}


def test_a_row_citing_a_page_past_the_end_has_its_own_column():
    from zotwise.experiment.alternatives import _check_cells
    pdf = _pdf("an introduction with enough words here", "the measured capacity was 42 mg/mL at pH 7 overall")
    record: Dict[str, Any] = {"quantitative_results": [
        {"value": "42", "evidence_location": "PDF p. 9", "evidence_quote": "the measured capacity was 42 mg/mL"},
        {"value": "42", "evidence_location": "PDF p. 2", "evidence_quote": "the measured capacity was 42 mg/mL"}]}
    got = check_record(record, pdf, T)
    assert got["results"] == {"page_out_of_range": 1, "found": 1}
    # Shown, not lost, and not judged: the share found is over found, number_mismatch and not_found only.
    cells = _check_cells(got["results"], True)
    assert cells == ["1", "0", "0", "0", "1", "1.00", "0"]


def test_usage_ratio_against_production():
    rows = {(PRODUCTION, "K1"): {"outcome": "ok", "input_tokens": 100, "cache_creation_input_tokens": 900,
                                 "cache_read_input_tokens": 1000, "output_tokens": 50, "cost_usd": 2.0},
            ("md_x", "K1"): {"outcome": "ok", "input_tokens": 500, "output_tokens": 40, "cost_usd": 0.5}}
    text = "\n".join(usage_section([PRODUCTION, "md_x"], ["K1"], rows))
    assert "`md_x`: input 0.25 x production's, cost 0.25 x production's" in text
