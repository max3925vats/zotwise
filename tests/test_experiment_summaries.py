"""`zotwise experiment summaries`, repeats on named concepts, nothing stored, and
its report (check results, word counts, kind, cited keys and their overlap, length warnings). No test runs claude."""

import io
from pathlib import Path

import pytest

from zotwise.experiment.summaries import SummariesOptions, report_only, run_summaries_experiment
from zotwise.ingest import extract as extract_mod

from summaries_fakes import FakeSummarize, default_make, library

NAMES = ["salt expulsion", "pore salt depletion"]


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def _run(cfg, skill, fake, name="sum1", concepts=NAMES, repeats=2):
    out = io.StringIO()
    code = run_summaries_experiment(cfg, SummariesOptions(name, concepts, repeats, skill_dir=skill), extractor=fake,
                                    out=out)
    return code, out.getvalue()


def test_repeats_write_their_files_store_nothing_and_report(tmp_path: Path):
    cfg, z, skill = library(tmp_path)
    calls = {"n": 0}

    def varying(row, keys):
        # In the second repeat, salt expulsion's explainer is under its length target (kept, a warning) and
        # its summary fails on an uncited bullet, citing the same keys as the first repeat.
        calls["n"] += 1
        entry = default_make(row, keys)
        if calls["n"] > 2 and row["canonical"] == "salt expulsion":
            entry["explainer"] = "Too short."
            entry["roles"] = [*entry["roles"], "An uncited bullet"]
        return entry
    fake = FakeSummarize(make=varying, data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, fake)
    assert code == 0 and len(fake.calls) == 2
    root = cfg.data_dir / "experiments" / "sum1"
    arm = next(p for p in root.iterdir() if p.is_dir() and p.name.startswith("claude-opus-5-5_high"))
    assert (arm / "summaries.1.yaml").is_file() and (arm / "summaries.2.yaml").is_file()
    assert not cfg.summaries_path.exists()
    # Both parts due for every named concept.
    rows = fake.seen[0]["concepts.tsv"].splitlines()[1:]
    assert sorted(r.split("\t")[1] for r in rows) == sorted(NAMES) and all("\tboth\tshort\t" in r for r in rows)
    report = (root / "summaries_report.md").read_text()
    assert "| salt expulsion | 3 | short | 1 | ok |" in report
    assert "| salt expulsion | 3 | short | 2 | FAIL: a roles bullet has no citation" in report
    assert "| ok | short | 2 |" in report
    assert "### Cited keys across repeats" in report and "| pore salt depletion | 2 | 2 | 1.00 |  |" in report
    # Agreement is read from the raw output: the failed repeat cites what the first did, not nothing.
    assert "| salt expulsion | 2 | 2 | 1.00 | 2 |" in report
    assert "### Stored off the length target" in report
    assert "- salt expulsion, repeat 2: short explainer of 2 words, outside 60 to 220" in report
    # Resumes: kept repeats are skipped.
    again = FakeSummarize(data_dir=cfg.data_dir)
    assert _run(cfg, skill, again)[0] == 0 and again.calls == []
    # --report-only rebuilds the report with no session.
    out = io.StringIO()
    assert report_only(cfg, "sum1", out) == 0 and "Report: " in out.getvalue()


def test_refuses_without_a_skill_or_with_an_unknown_concept(tmp_path: Path):
    cfg, z, skill = library(tmp_path)
    code, text = _run(cfg, tmp_path / "nowhere", FakeSummarize())
    assert code == 1 and "has no SKILL.md" in text
    code, text = _run(cfg, skill, FakeSummarize(), concepts=["no such concept"])
    assert code == 1 and "'no such concept' is not a concept" in text
    assert not (cfg.data_dir / "experiments" / "sum1" / "summaries-inputs").exists()


def test_a_usage_limit_stops_and_the_same_command_resumes(tmp_path: Path):
    cfg, z, skill = library(tmp_path)
    code, text = _run(cfg, skill, FakeSummarize(modes=["ok", "limit"], data_dir=cfg.data_dir))
    assert code == 3 and "The same command resumes" in text
    fake = FakeSummarize(data_dir=cfg.data_dir)
    assert _run(cfg, skill, fake)[0] == 0 and len(fake.calls) == 1


def test_a_failed_repeat_exits_1_and_a_rerun_tries_it_again(tmp_path: Path):
    cfg, z, skill = library(tmp_path)
    # The first repeat fails, the second is kept: the run is not a success, and the failed repeat comes due again.
    code, text = _run(cfg, skill, FakeSummarize(modes=["failed_reply", "ok"], data_dir=cfg.data_dir))
    assert code == 1, text
    assert "1 of 2 repeats failed" in text
    fake = FakeSummarize(data_dir=cfg.data_dir)
    assert _run(cfg, skill, fake)[0] == 0 and len(fake.calls) == 1


def test_a_refused_only_session_run_exits_1(tmp_path: Path):
    # A refused session is no clean run, as a failed one: a script or the app reads the exit code alone.
    cfg, z, skill = library(tmp_path)
    code, text = _run(cfg, skill, FakeSummarize(mode="refused", data_dir=cfg.data_dir), repeats=1)
    assert code == 1, text
    assert "refused" in text and "1 of 1 repeats failed" in text


def test_two_repeats_citing_nothing_are_not_counted_as_agreeing():
    from zotwise.experiment.summaries_report import cited_agreement
    # Nothing cited by either repeat says nothing about agreement: that pair is left out of the mean.
    assert cited_agreement([set(), set()]) == ""
    assert cited_agreement([{"A"}, {"A", "B"}, set()]) == "0.17"     # pairs 0.5, 0, 0
    assert cited_agreement([{"A"}, set(), set()]) == "0.00"          # pairs 0, 0; the empty pair is out
    assert cited_agreement([{"A"}]) == ""
