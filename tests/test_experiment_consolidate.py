"""`zotwise experiment consolidate` with a fake session, and the agreement report on
fixture proposals with known overlaps. Nothing is applied. No test runs claude."""

import io
import json
from pathlib import Path

import pytest

from zotwise.consolidate.store import review_path
from zotwise.experiment.consolidate import INPUTS, ConsolidateOptions, arm_name, run_consolidate_experiment
from zotwise.experiment.command import experiment_main
from zotwise.experiment.consolidate_report import MANIFEST, REPORT, write_report
from zotwise.ingest import extract as extract_mod
from zotwise.session_tmp import session_tmp

from consolidate_fakes import FakeConsolidate, library

FIXTURES = Path(__file__).parent / "fixtures" / "transcripts"

R1 = """\
- absorb_into: salt mediated adsorption
  absorb: [salt mediated binding]
  evidence: [A 2001]
  confidence: high
- broader: salt mediated adsorption
  narrower: [salt expulsion, pore salt depletion]
  evidence: [A 2001]
  confidence: high
- relate: [mean field theory, gradient lattice salt model]
  evidence: [A 2001]
  confidence: medium
"""
R2 = """\
- absorb_into: Salt mediated adsorption
  absorb: [salt mediated binding]
  evidence: [A 2001]
  confidence: high
- broader: salt mediated adsorption
  narrower: [salt expulsion]
  evidence: [A 2001]
  confidence: medium
- relate: [gradient lattice salt model, mean field theory, lattice gas equation of state]
  evidence: [A 2001]
  confidence: low
"""
R3 = """\
- absorb_into: salt mediated adsorption
  absorb: [salt mediated binding]
  evidence: [A 2001]
  confidence: high
- broader: salt mediated adsorption
  narrower: [salt expulsion]
  evidence: [A 2001]
  confidence: high
"""


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def test_report_on_fixture_proposals_with_known_overlaps(tmp_path: Path):
    arm = tmp_path / "exp" / "claude-opus-5-5_high_abcdef12"
    arm.mkdir(parents=True)
    for n, text in enumerate((R1, R2, R3), 1):
        (arm / f"proposals.{n}.yaml").write_text(text)
    text = write_report(tmp_path / "exp")
    assert (tmp_path / "exp" / REPORT).read_text() == text
    assert "No consolidate-inputs/vocabulary.tsv: names compared normalized" in text
    # absorb: one pair, every repeat (case does not matter). broader: salt expulsion in all three,
    # pore salt depletion in one. relate: mean field / gradient lattice in two, the two lattice gas pairs in one.
    assert "| absorb | 1 | 1 | 1 | 0 | 1.00 | 1.00 |" in text
    assert "| broader | 2 | 1 | 1 | 1 | 0.50 | 0.50 |" in text
    assert "| relate | 3 | 0 | 1 | 2 | 0.00 | 0.33 |" in text
    # Per repeat: absorb entries, pairs by verb, then high, medium, low.
    assert "| 1 | 1 | 1 | 2 | 1 | 2 | 1 | 0 |" in text
    assert "| 2 | 1 | 1 | 1 | 3 | 1 | 1 | 1 |" in text
    assert "session:" not in text and "survivor" not in text
    assert "Verb disagreements: 0" in text
    assert "Other pairs not found by every repeat: 4" in text
    assert "- salt mediated adsorption broader than pore salt depletion: repeats 1 (high)" in text
    assert "- relate gradient lattice salt model / mean field theory: repeats 1, 2 (medium, low)" in text
    assert "- relate lattice gas equation of state / mean field theory: repeats 2 (low)" in text


def _entry(verb_line: str, conf: str = "high") -> str:
    return f"- {verb_line}\n  evidence: [A 2001]\n  confidence: {conf}\n"


def _arm(tmp_path: Path, *repeats: str, vocabulary: str = "") -> str:
    root = tmp_path / "exp"
    arm = root / "a"
    arm.mkdir(parents=True)
    for n, text in enumerate(repeats, 1):
        (arm / f"proposals.{n}.yaml").write_text(text)
    if vocabulary:
        (root / INPUTS).mkdir()
        (root / INPUTS / "vocabulary.tsv").write_text("canonical\taliases\tkinds\tpapers\tnew\n" + vocabulary)
    return write_report(root)


VOCAB = ("size exclusion chromatography\tSEC\tmethods\t5\t\ngel filtration\t\tmethods\t9\t\n"
         "gel permeation chromatography\t\tmethods\t2\t\nion exchange\t\tmethods\t4\t\n"
         "cation exchange\t\tmethods\t3\t\n")


def test_a_direction_flip_is_one_pair_whichever_name_survives(tmp_path: Path):
    text = _arm(tmp_path, _entry("absorb_into: SEC\n  absorb: [gel filtration]"),
                _entry("absorb_into: gel filtration\n  absorb: [size exclusion chromatography]"),
                vocabulary=VOCAB)
    assert "Names compared through consolidate-inputs/vocabulary.tsv." in text
    # SEC is an alias of size exclusion chromatography: both repeats make the same pair.
    assert "| absorb | 1 | 1 | 1 | 0 | 1.00 | 1.00 |" in text
    assert "Other pairs not found by every repeat: 0" in text


def test_a_split_group_agrees_on_the_pairs_it_shares(tmp_path: Path):
    one = _entry("absorb_into: gel filtration\n  absorb: [size exclusion chromatography, gel permeation chromatography]")
    # Repeat 2 splits it in two entries sharing a name: still one group of three, so the same three pairs.
    two = (_entry("absorb_into: gel filtration\n  absorb: [size exclusion chromatography]")
           + _entry("absorb_into: size exclusion chromatography\n  absorb: [gel permeation chromatography]", "medium"))
    # Repeat 3 keeps gel permeation chromatography apart: one of the three pairs.
    three = _entry("absorb_into: gel filtration\n  absorb: [size exclusion chromatography]")
    text = _arm(tmp_path, one, two, three, vocabulary=VOCAB)
    assert "| absorb | 3 | 1 | 3 | 0 | 0.33 | 1.00 |" in text
    # The joined group in repeat 2 carries its weakest confidence.
    assert ("- absorb gel filtration / gel permeation chromatography: repeats 1, 2 (high, medium)") in text
    assert "| 2 | 2 | 3 | 0 | 0 | 1 | 1 | 0 |" in text


def test_absorb_in_one_repeat_and_broader_in_another_is_a_verb_disagreement(tmp_path: Path):
    text = _arm(tmp_path, _entry("absorb_into: ion exchange\n  absorb: [cation exchange]"),
                _entry("broader: ion exchange\n  narrower: [cation exchange]", "medium"),
                _entry("absorb_into: cation exchange\n  absorb: [ion exchange]"), vocabulary=VOCAB)
    assert "Verb disagreements: 1" in text
    assert ("- cation exchange / ion exchange: absorb cation exchange / ion exchange in 1, 3; "
            "ion exchange broader than cation exchange in 2") in text
    # Listed once: not again among the pairs some repeats missed.
    assert "Other pairs not found by every repeat: 0" in text
    assert "| absorb | 1 | 0 | 1 | 0 | 0.00 | 1.00 |" in text and "| broader | 1 | 0 | 0 | 1 | 0.00 | 0.00 |" in text


def test_report_warns_on_tools_outside_the_list_per_repeat(tmp_path: Path):
    _arm(tmp_path, _entry("absorb_into: a\n  absorb: [b]"), _entry("absorb_into: a\n  absorb: [b]"))
    arm = tmp_path / "exp" / "a"
    (arm / "proposals.1.log").write_text((FIXTURES / "tools_cons1_repeat1.log").read_text())
    (arm / "proposals.2.log").write_text(json.dumps({"type": "system", "subtype": "init",
                                                     "tools": ["Read", "Write", "Bash"]}) + "\n")
    text = write_report(tmp_path / "exp")
    assert "### Tool warnings" in text
    assert "- repeat 1: offered tools outside the list (" in text and "used tools outside the list (Agent 4x)" in text
    assert "- repeat 2:" not in text


def test_report_only_rebuilds_from_saved_proposals_without_a_session(verbose, tmp_path: Path, monkeypatch, capsys):
    cfg, z, skill = library(tmp_path)
    root = cfg.data_dir / "experiments" / "cons1"
    arm = root / "a"
    arm.mkdir(parents=True)
    for n, text in enumerate((R1, R2, R3), 1):
        (arm / f"proposals.{n}.yaml").write_text(text)
    monkeypatch.setattr("zotwise.experiment.command.load_config", lambda: cfg)
    out = io.StringIO()
    assert experiment_main(["consolidate", "--name", "cons1", "--report-only"], out) == 0
    assert "| absorb | 1 | 1 | 1 | 0 | 1.00 | 1.00 |" in out.getvalue()
    assert (root / REPORT).exists() and not (root / INPUTS).exists()      # nothing built, no session
    assert experiment_main(["consolidate", "--name", "nothing", "--report-only"], out) == 1
    err = capsys.readouterr().err       # an error line: on stderr, not in the run's stdout
    assert "No consolidate proposals" in err and "No consolidate proposals" not in out.getvalue()


def test_an_unreadable_repeat_is_named_and_left_out(tmp_path: Path):
    arm = tmp_path / "exp" / "a"
    arm.mkdir(parents=True)
    (arm / "proposals.1.yaml").write_text(R1)
    (arm / "proposals.2.yaml").write_text("- [unclosed\n")
    text = write_report(tmp_path / "exp")
    assert "Repeats compared: 1 (1); unreadable: 2" in text


def test_runs_n_repeats_on_inputs_built_once_and_applies_nothing(tmp_path: Path):
    cfg, z, skill = library(tmp_path)
    fake = FakeConsolidate(R3)
    out = io.StringIO()
    code = run_consolidate_experiment(cfg, ConsolidateOptions("cons1", 3, skill_dir=skill, effort="medium"),
                                      extractor=fake, out=out)
    assert code == 0 and len(fake.calls) == 3
    assert fake.seen[0] == fake.seen[1] == fake.seen[2]                        # identical inputs
    root = cfg.data_dir / "experiments" / "cons1"
    arm = arm_name(cfg.consolidate_model, "medium", skill)
    assert arm.startswith("claude-opus-5-5_medium_")                           # not the pinned copy
    assert all((root / arm / f"proposals.{n}.yaml").read_text() == R3 for n in (1, 2, 3))
    assert all((root / arm / f"proposals.{n}.log").exists() for n in (1, 2, 3))
    assert (root / INPUTS / "vocabulary.tsv").exists() and not (session_tmp(cfg.data_dir) / "experiments" / root.name).exists()
    lines = [json.loads(x) for x in (root / MANIFEST).read_text().splitlines()]
    assert [x["repeat"] for x in lines] == [1, 2, 3] and {x["outcome"] for x in lines} == {"ok"}
    assert not cfg.merges_path.exists() and not review_path(cfg).exists()      # nothing applied
    assert "| absorb | 1 | 1 | 1 | 0 | 1.00 | 1.00 |" in out.getvalue()
    # The same command again runs nothing new.
    again = FakeConsolidate(R3)
    run_consolidate_experiment(cfg, ConsolidateOptions("cons1", 3, skill_dir=skill, effort="medium"),
                               extractor=again, out=io.StringIO())
    assert again.calls == []


def test_inputs_cut_short_before_parts_tsv_are_built_again(tmp_path: Path):
    """A build stopped before its last file (parts.tsv) is not used: the run builds the inputs again."""
    cfg, z, skill = library(tmp_path)
    inputs = cfg.data_dir / "experiments" / "cons5" / INPUTS
    inputs.mkdir(parents=True)
    (inputs / "vocabulary.tsv").write_text("half written\n")
    fake = FakeConsolidate(R3)
    out = io.StringIO()
    code = run_consolidate_experiment(cfg, ConsolidateOptions("cons5", 1, skill_dir=skill), extractor=fake, out=out)
    assert code == 0, out.getvalue()
    assert "Inputs built once" in out.getvalue() and (inputs / "parts.tsv").is_file()
    assert (inputs / "vocabulary.tsv").read_text() != "half written\n"


def test_complete_inputs_from_before_parts_tsv_are_kept_untouched(tmp_path: Path):
    """A build from before parts.tsv existed wrote five files, review.tsv last: those inputs are whole and frozen,
    so a later repeat reads them as they are rather than rebuilding from today's vocabulary."""
    cfg, z, skill = library(tmp_path)
    inputs = cfg.data_dir / "experiments" / "cons6" / INPUTS
    inputs.mkdir(parents=True)
    old = {"vocabulary.tsv": "canonical\taliases\tkinds\tpapers\tnew\nold name\t\t\t1\t\n",
           "dossier.md": "# Dossier\n", "decisions.yaml": "[]\n", "rejected.yaml": "[]\n", "review.tsv": ""}
    for name, text in old.items():
        (inputs / name).write_text(text)
    fake = FakeConsolidate(R3)
    out = io.StringIO()
    code = run_consolidate_experiment(cfg, ConsolidateOptions("cons6", 1, skill_dir=skill), extractor=fake, out=out)
    assert code == 0, out.getvalue()
    assert "Inputs built once" not in out.getvalue()
    assert {p.name: p.read_text() for p in inputs.iterdir()} == old


def test_a_usage_limit_stops_and_the_same_command_resumes(tmp_path: Path):
    cfg, z, skill = library(tmp_path)
    out = io.StringIO()
    code = run_consolidate_experiment(cfg, ConsolidateOptions("cons1", 2, skill_dir=skill),
                                      extractor=FakeConsolidate(R1, "limit"), out=out)
    assert code == 3 and "Stopped: usage or rate limit at repeat 1" in out.getvalue()
    fake = FakeConsolidate(R1)
    assert run_consolidate_experiment(cfg, ConsolidateOptions("cons1", 2, skill_dir=skill),
                                      extractor=fake, out=io.StringIO()) == 0
    assert len(fake.calls) == 2


def test_refuses_without_a_skill_folder(tmp_path: Path, monkeypatch):
    cfg, z, skill = library(tmp_path)
    # As today: skill/consolidate is not pinned until an experiment decides.
    monkeypatch.setattr("zotwise.experiment.consolidate.CONSOLIDATE_SKILL_DIR", tmp_path / "not-pinned")
    out = io.StringIO()
    code = run_consolidate_experiment(cfg, ConsolidateOptions("cons1", 1), extractor=FakeConsolidate(R1), out=out)
    assert code == 1 and "no SKILL.md" in out.getvalue()
    assert not (cfg.data_dir / "experiments" / "cons1").exists()


ABSORB_PART = """\
- absorb_into: cluster size dependence of retention
  absorb: [salt expulsion]
  reason: same
  evidence: [Fennimore 2001]
  confidence: high
"""


def test_repeats_writing_parts_are_joined_and_the_report_counts_the_parts(tmp_path: Path, monkeypatch):
    # Each repeat's parts read as the run reads them, the joined
    # proposals compared as before, the parts written per repeat in consolidate_report.md.
    from zotwise.consolidate import inputs as inputs_mod
    from zotwise.consolidate.checks import parse_proposals
    from zotwise.consolidate.inputs import PARTS, build_inputs, read_parts_table

    monkeypatch.setattr(inputs_mod, "VOCABULARY_PER_PART", 3)
    cfg, z, skill = library(tmp_path)
    build_inputs(cfg, tmp_path / "probe", None)
    names = read_parts_table(tmp_path / "probe" / PARTS)
    whole = [(names[0], ABSORB_PART)] + [(n, "[]\n") for n in names[1:]]
    fakes = [FakeConsolidate(parts=whole), FakeConsolidate(mode="refused", parts=whole[:2])]

    def by_repeat(argv, cwd, log_path):
        return fakes.pop(0)(argv, cwd, log_path)

    out = io.StringIO()
    code = run_consolidate_experiment(cfg, ConsolidateOptions("cons2", 2, skill_dir=skill), extractor=by_repeat, out=out)
    assert code == 1                                                  # repeat 2 refused: not a clean run
    root = cfg.data_dir / "experiments" / "cons2"
    arm = arm_name(cfg.consolidate_model, cfg.consolidate_effort, skill)
    kept = (root / arm / "proposals.1.yaml").read_text()
    assert kept.startswith(f"# parts {len(names)} of {len(names)} taken: ")
    assert [e["absorb"] for e in parse_proposals(kept)] == [["salt expulsion"]]
    assert not (root / arm / "proposals.2.yaml").exists()           # refused: not compared, the command resumes
    assert sorted(p.name for p in (root / arm / "parts.1").iterdir()) == names
    assert sorted(p.name for p in (root / arm / "parts.2").iterdir()) == names[:2]
    lines = [json.loads(x) for x in (root / MANIFEST).read_text().splitlines()]
    assert [len(x["parts_written"]) for x in lines] == [len(names), 2]
    report = (root / REPORT).read_text()
    n = len(names)
    assert "### Parts written per repeat" in report
    assert f"| 1 | ok | {n} | {n} | {n} | 0 |" in report and f"| 2 | refused | {n} | 2 | 0 | {n - 2} |" in report


def test_a_refused_only_run_exits_1(tmp_path: Path):
    # A refused session is no clean run: a script or the app reads the exit code alone.
    cfg, z, skill = library(tmp_path)
    out = io.StringIO()
    code = run_consolidate_experiment(cfg, ConsolidateOptions("cons3", 1, skill_dir=skill),
                                      extractor=FakeConsolidate(mode="refused"), out=out)
    assert code == 1, out.getvalue()
    lines = [json.loads(x) for x in (cfg.data_dir / "experiments" / "cons3" / MANIFEST).read_text().splitlines()]
    assert [x["outcome"] for x in lines] == ["refused"]


def test_a_skill_before_0_2_0_has_no_parts_table(tmp_path: Path):
    cfg, z, skill = library(tmp_path)
    run_consolidate_experiment(cfg, ConsolidateOptions("cons3", 1, skill_dir=skill), extractor=FakeConsolidate(R1),
                               out=io.StringIO())
    root = cfg.data_dir / "experiments" / "cons3"
    assert "Parts written" not in (root / REPORT).read_text()
    arm = arm_name(cfg.consolidate_model, cfg.consolidate_effort, skill)
    assert (root / arm / "proposals.1.yaml").read_text() == R1 and not (root / arm / "parts.1").exists()


def test_a_failed_repeat_exits_1_and_a_later_usage_limit_still_exits_3(tmp_path: Path):
    cfg, z, skill = library(tmp_path)
    out = io.StringIO()
    code = run_consolidate_experiment(cfg, ConsolidateOptions("cons4", 1, skill_dir=skill),
                                      extractor=FakeConsolidate(R1, "failed_reply"), out=out)
    assert code == 1, out.getvalue()
    fakes = [FakeConsolidate(R1, "failed_reply"), FakeConsolidate(R1, "limit")]

    def by_repeat(argv, cwd, log_path):
        return fakes.pop(0)(argv, cwd, log_path)

    code = run_consolidate_experiment(cfg, ConsolidateOptions("cons5", 2, skill_dir=skill), extractor=by_repeat,
                                      out=io.StringIO())
    assert code == 3
