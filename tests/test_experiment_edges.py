"""Experiment commands on awkward inputs: a failed first repeat, stray files, malformed manifests and reference
files, half-built inputs, a missing pdftoppm or inventory, a bad page-marker pattern, and the dry runs of the
subscription arms. No test runs claude or sends a request."""

import io
import itertools
import json
import shutil
from pathlib import Path
from typing import Any, Dict

import pytest

from zotwise.batch_api import ApiRun
from zotwise.checks.pages import PdfText
from zotwise.checks.quotes import NO_PAGE, NOT_VERIFIABLE
from zotwise.checks.rows import Thresholds
from zotwise.experiment import equations as equations_mod
from zotwise.experiment.alternatives import PRODUCTION, check_record, first_repeats, latest_lines, usage_section
from zotwise.experiment.command import experiment_main
from zotwise.experiment.consolidate_report import read_repeats
from zotwise.experiment.equations import EquationsOptions, run_equations_experiment
from zotwise.experiment.equations_report import load_reference, write_report as equations_report
from zotwise.experiment.metrics import load_runs
from zotwise.experiment.skill_arms import equations_units, summaries_units
from zotwise.experiment.summaries import SummariesOptions, run_summaries_experiment
from zotwise.ingest import extract as extract_mod
from zotwise.equations.pages import ToolMissing
from zotwise.lock import LIBRARY, locks

from equations_fakes import FakeRenderer, FakeTranscribe, add_item, environment, equation, good, write_record
from equations_fakes import dump as eq_dump, rows as eq_rows
from skill_api_fakes import FakeSkillClient
from summaries_fakes import FakeSummarize, default_make, dump, library, packet_keys, rows
from test_experiment_inputs import MD_TEXT, ModeSession, _add_markdown, env  # noqa: F401  (the fixture)
from test_experiment_inputs import _run as _inputs_run

NAMES = ["salt expulsion", "pore salt depletion"]
T = Thresholds(quote=80.0, title=80.0, min_chars=10, max_bad_share=0.05, suspect_rows=3, suspect_share=0.2)


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def _api(client):
    tick = itertools.count(step=3600)
    return ApiRun(cap=50.0, max_wait_hours=6, client=client, sleep=lambda s: None, clock=lambda: float(next(tick)))


def _summaries_make(folder):
    return dump([default_make(r, packet_keys((folder / "packets" / r["packet"]).read_text())) for r in rows(folder)])


def _line(arm: str, key: str, n: int, outcome: str, **extra: Any) -> Dict[str, Any]:
    return {"arm": arm, "item_key": key, "repeat": n, "outcome": outcome, "model_requested": "m", "effort": "high",
            "skill_version": "0.1.0", "skill_hash": "h", "input": "md", **extra}


# ---- the alternatives report -----------------------------------------------------------------------------------

def test_the_usage_row_is_the_repeat_whose_record_is_used():
    # Repeat 1 failed, repeat 2 is the record the tables use: its manifest line is the one described.
    manifest = [_line("md_x", "K1", 1, "failed", input_tokens=1), _line("md_x", "K1", 2, "ok", input_tokens=500),
                _line("md_x", "K2", 1, "failed", input_tokens=7)]
    runs = {"md_x": {"K1": {2: {"title": "t"}}}}
    got = latest_lines(manifest, first_repeats(runs))
    assert got[("md_x", "K1")]["repeat"] == 2 and got[("md_x", "K1")]["input_tokens"] == 500
    # A paper with no ok run is described by its first repeat, the failure.
    assert got[("md_x", "K2")]["outcome"] == "failed"


def test_the_production_count_is_found_by_name_not_position():
    rows = {(PRODUCTION, "K1"): {"outcome": "ok", "input_tokens": 1000, "cost_usd": 1.0},
            (PRODUCTION, "K2"): {"outcome": "ok", "input_tokens": 1000, "cost_usd": 1.0},
            ("md_x", "K1"): {"outcome": "ok", "input_tokens": 500, "cost_usd": 0.5}}
    text = "\n".join(usage_section(["md_x", PRODUCTION], ["K1", "K2"], rows))
    assert "production over 2" in text


def test_a_pdf_without_pages_makes_a_row_not_verifiable_not_no_page():
    record = {"quantitative_results": [{"value": "42", "evidence_location": "Results",
                                        "evidence_quote": "the measured capacity was 42 mg/mL"}]}
    got = check_record(record, PdfText(sha256_read="x", pages=[]), T)
    assert NO_PAGE not in got["results"] and got["results"].get(NOT_VERIFIABLE) == 1


# ---- the extraction report -------------------------------------------------------------------------------------

def test_a_malformed_manifest_line_is_skipped(tmp_path: Path):
    root = tmp_path / "exp"
    root.mkdir()
    lines = [_line("md_x", "K1", 1, "ok"), {"arm": "md_x", "outcome": "ok"}, _line("md_x", "K2", "x", "ok"), [1, 2]]
    (root / "manifest.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    runs, arms, outcomes, manifest = load_runs(root)
    assert list(arms) == ["md_x"] and outcomes == {"md_x": {"ok": 1}} and len(manifest) == 1


def test_report_without_an_inventory_says_so_in_one_line(tmp_path: Path, monkeypatch, capsys):
    cfg, z, skill = library(tmp_path)
    root = cfg.data_dir / "experiments" / "x"
    root.mkdir(parents=True)
    (root / "manifest.jsonl").write_text(json.dumps(_line("md_x", "K1", 1, "failed")) + "\n")
    (cfg.zotero_out_dir / "inventory.json").unlink()
    monkeypatch.setattr("zotwise.experiment.command.load_config", lambda: cfg)
    out = io.StringIO()
    assert experiment_main(["report", "--name", "x"], out) == 1
    err = capsys.readouterr().err       # an error line: on stderr, not in the run's stdout
    assert "inventory.json" in err and "inventory.json" not in out.getvalue() and "Traceback" not in err


# ---- stray files -----------------------------------------------------------------------------------------------

def test_a_stray_proposals_file_is_not_a_repeat(tmp_path: Path):
    (tmp_path / "proposals.1.yaml").write_text("- absorb_into: a\n  absorb: [b]\n  confidence: high\n")
    (tmp_path / "proposals.old.yaml").write_text("- [unclosed\n")
    got, bad = read_repeats(tmp_path)
    assert list(got) == [1] and bad == {}


def test_a_stray_batch_folder_is_not_a_batch(tmp_path: Path):
    for name in ("batch-1", "batch-x", "batch-2.bak"):
        (tmp_path / name).mkdir()
    (tmp_path / "batch-1" / "concepts.tsv").write_text("key\tcanonical\tpacket\nc1\tone\tc1.md\n")
    (tmp_path / "batch-1" / "equations.tsv").write_text("K1#1\t(1)\tp1.png\n")
    assert [k for k, _ in summaries_units(tmp_path)] == ["c1"]
    assert [k for k, _ in equations_units(tmp_path)] == ["K1"]


# ---- the equations report --------------------------------------------------------------------------------------

def test_a_reference_row_with_a_non_number_position_is_skipped(tmp_path: Path):
    ref = tmp_path / "ref.yaml"
    ref.write_text("- {item_key: K1, position: 1, expected_status: transcribed}\n"
                   "- {item_key: K1, position: two, expected_status: transcribed}\n")
    assert list(load_reference(ref)) == ["K1#1"]


def test_an_unreadable_equations_repeat_is_named(tmp_path: Path):
    root = tmp_path / "exp"
    (root / "equations-inputs").mkdir(parents=True)
    (root / "equations-inputs" / "due.json").write_text(json.dumps(
        {"batches": 1, "keys": ["K1"], "equations": [{"id": "K1#1", "label": "(1)", "page": 1}], "skipped": []}))
    arm = root / "arm"
    arm.mkdir()
    (arm / "equations.1.yaml").write_text("- [unclosed\n")
    text = equations_report(root)
    assert "unreadable: 1" in text


# ---- half-built inputs and the lock ----------------------------------------------------------------------------

@pytest.mark.parametrize("action,flag,folder", [("summaries", "--concepts", "summaries-inputs"),
                                                ("equations", "--keys", "equations-inputs")])
def test_a_half_built_inputs_folder_still_needs_the_names(tmp_path: Path, monkeypatch, action, flag, folder):
    cfg, z, skill = library(tmp_path)
    (cfg.data_dir / "experiments" / "x" / folder / "batch-1").mkdir(parents=True)
    monkeypatch.setattr("zotwise.experiment.command.load_config", lambda: cfg)
    with pytest.raises(SystemExit) as exc:
        experiment_main([action, "--name", "x"], io.StringIO())
    assert exc.value.code == 2


def test_consolidate_report_only_waits_for_the_library_lock(tmp_path: Path, monkeypatch):
    cfg, z, skill = library(tmp_path)
    arm = cfg.data_dir / "experiments" / "c1" / "a"
    arm.mkdir(parents=True)
    (arm / "proposals.1.yaml").write_text("- absorb_into: a\n  absorb: [b]\n  confidence: high\n")
    monkeypatch.setattr("zotwise.experiment.command.load_config", lambda: cfg)
    with locks(cfg.data_dir, (LIBRARY,), "another run", lambda m: None):
        out = io.StringIO()
        assert experiment_main(["consolidate", "--name", "c1", "--report-only"], out) == 5
    assert not (cfg.data_dir / "experiments" / "c1" / "consolidate_report.md").exists()


# ---- the Batch API arms ----------------------------------------------------------------------------------------

def _tree(root: Path) -> dict:
    """Every file and folder under the data folder with its bytes: a lock taken leaves a lock history line."""
    return {p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else "dir") for p in sorted(root.rglob("*"))}


def test_the_batch_arm_says_named_concepts_are_not_used_once_inputs_exist(tmp_path: Path):
    cfg, z, skill = library(tmp_path)
    assert run_summaries_experiment(cfg, SummariesOptions("s1", NAMES, 1, skill_dir=skill),
                                    FakeSummarize(data_dir=cfg.data_dir), io.StringIO()) == 0
    out = io.StringIO()
    before = _tree(cfg.data_dir)
    code = run_summaries_experiment(cfg, SummariesOptions("s1", ("salt expulsion",), 1, skill_dir=skill,
                                                          route="batch_api", dry_run=True), out=out,
                                    api=_api(FakeSkillClient(_summaries_make, cfg.summary_model)))
    assert code == 0 and "the concepts named now are not used" in out.getvalue()
    # A dry run takes no lock: a lock taken would leave a line in the lock history.
    assert _tree(cfg.data_dir) == before


def test_replies_from_an_earlier_batch_keep_that_batch_id(tmp_path: Path):
    cfg, z, skill = library(tmp_path)
    assert run_summaries_experiment(cfg, SummariesOptions("s2", NAMES, 1, skill_dir=skill),
                                    FakeSummarize(data_dir=cfg.data_dir), io.StringIO()) == 0
    client = FakeSkillClient(_summaries_make, cfg.summary_model, status=["in_progress"])
    assert run_summaries_experiment(cfg, SummariesOptions("s2", (), 1, skill_dir=skill, route="batch_api"),
                                    out=io.StringIO(), api=_api(client)) == 0
    client.messages.batches.status = ["ended"]
    out = io.StringIO()
    assert run_summaries_experiment(cfg, SummariesOptions("s2", (), 2, skill_dir=skill, route="batch_api"), out=out,
                                    api=_api(client)) == 0
    root = cfg.data_dir / "experiments" / "s2"
    lines = [json.loads(x) for x in (root / "summaries_manifest.jsonl").read_text().splitlines()]
    by_repeat = {(x["repeat"], x["batch_id"]) for x in lines if x.get("route") == "batch_api"}
    assert by_repeat == {(1, "msgbatch_1"), (2, "msgbatch_2")}, out.getvalue()


def test_an_equations_batch_arm_over_kept_inputs_needs_no_pdftoppm(tmp_path: Path, monkeypatch):
    cfg, skill = environment(tmp_path)
    write_record(cfg, "AAAA0001", [equation("(1)")])
    add_item(cfg, "AAAA0001")
    assert run_equations_experiment(cfg, EquationsOptions("e1", ("AAAA0001",), 1, skill_dir=skill),
                                    FakeTranscribe(), io.StringIO(), FakeRenderer()) == 0

    def missing():
        raise ToolMissing("pdftoppm is not installed")
    monkeypatch.setattr(equations_mod, "pdftoppm_renderer", missing)
    client = FakeSkillClient(lambda f: eq_dump([good(r) for r in eq_rows(f)]), cfg.equations_model)
    out = io.StringIO()
    before = _tree(cfg.data_dir)
    code = run_equations_experiment(cfg, EquationsOptions("e1", (), 1, skill_dir=skill, route="batch_api",
                                                          dry_run=True), out=out, api=_api(client))
    assert code == 0 and "pdftoppm" not in out.getvalue(), out.getvalue()
    assert _tree(cfg.data_dir) == before
    # The real arm over the same kept inputs sends its requests without a renderer too.
    out = io.StringIO()
    code = run_equations_experiment(cfg, EquationsOptions("e1", (), 1, skill_dir=skill, route="batch_api"),
                                    out=out, api=_api(client))
    assert code == 0, out.getvalue()
    assert client.sent(), out.getvalue()


# ---- the docling page-marker pattern ---------------------------------------------------------------------------

def test_a_bad_page_marker_pattern_does_not_stop_a_dry_run(env, caplog):  # noqa: F811
    # config.toml refuses such a pattern when it loads; a config made another way must not end the plan.
    tmp, cfg, lab = env
    _add_markdown(cfg, "K3", MD_TEXT.format(key="K3") + "<!-- page 1 -->\n", tmp)
    cfg = cfg.__class__(**{**cfg.__dict__, "docling_page_marker": "<!-- page (\\d+ -->"})
    with caplog.at_level("WARNING"):
        code, text = _inputs_run(cfg, ModeSession(), "md", lab, "md-paper-extract", items=("K3",), dry=True)
    assert code == 0 and "DRY RUN" in text and "page markers" not in text
    assert "docling_page_marker is not a valid pattern" in caplog.text


def test_a_bad_page_marker_pattern_warns_and_counts_no_markers(caplog):
    from zotwise.experiment.docling import usable_marker
    assert usable_marker(r"<!-- page \d+ -->") == r"<!-- page \d+ -->"
    assert usable_marker("") == ""
    with caplog.at_level("WARNING"):
        assert usable_marker("page (") == ""
    assert "docling_page_marker is not a valid pattern" in caplog.text


# ---- the subscription arms' dry runs ---------------------------------------------------------------------------

def _no_claude(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)


def test_a_summaries_dry_run_plans_the_sessions_and_writes_nothing(tmp_path: Path, monkeypatch):
    cfg, z, skill = library(tmp_path)
    _no_claude(monkeypatch)
    fake = FakeSummarize(data_dir=cfg.data_dir)
    out = io.StringIO()
    before = _tree(cfg.data_dir)
    code = run_summaries_experiment(cfg, SummariesOptions("s3", NAMES, 2, skill_dir=skill, dry_run=True), fake, out)
    text = out.getvalue()
    assert code == 0 and fake.calls == [] and "DRY RUN" in text, text
    assert "2 sessions" in text
    # No lock, no session, nothing written: the whole data folder as it was.
    assert _tree(cfg.data_dir) == before


def test_the_dry_runs_need_no_claude_command(tmp_path: Path, monkeypatch):
    # With the real extractor (the default) and `claude` off the PATH, a dry run still plans and exits 0.
    cfg, z, skill = library(tmp_path)
    _no_claude(monkeypatch)
    out = io.StringIO()
    assert run_summaries_experiment(cfg, SummariesOptions("s5", NAMES, 1, skill_dir=skill, dry_run=True), out=out) == 0
    assert "DRY RUN" in out.getvalue() and "not on PATH" not in out.getvalue()
    cfg, skill = environment(tmp_path / "eq")
    write_record(cfg, "AAAA0001", [equation("(1)")])
    add_item(cfg, "AAAA0001")
    out = io.StringIO()
    code = run_equations_experiment(cfg, EquationsOptions("e5", ("AAAA0001",), 1, skill_dir=skill, dry_run=True),
                                    out=out, renderer=FakeRenderer())
    assert code == 0 and "DRY RUN" in out.getvalue() and "not on PATH" not in out.getvalue(), out.getvalue()


def test_a_summaries_dry_run_skips_kept_repeats(tmp_path: Path):
    cfg, z, skill = library(tmp_path)
    assert run_summaries_experiment(cfg, SummariesOptions("s4", NAMES, 1, skill_dir=skill),
                                    FakeSummarize(data_dir=cfg.data_dir), io.StringIO()) == 0
    root = cfg.data_dir / "experiments" / "s4"
    before = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
    fake = FakeSummarize(data_dir=cfg.data_dir)
    out = io.StringIO()
    code = run_summaries_experiment(cfg, SummariesOptions("s4", (), 3, skill_dir=skill, dry_run=True), fake, out)
    assert code == 0 and fake.calls == [] and "2 sessions" in out.getvalue(), out.getvalue()
    assert sorted(p.relative_to(root).as_posix() for p in root.rglob("*")) == before


def test_an_equations_dry_run_plans_the_sessions_and_writes_nothing(tmp_path: Path, monkeypatch):
    cfg, skill = environment(tmp_path)
    write_record(cfg, "AAAA0001", [equation("(1)"), equation("(3)")])
    add_item(cfg, "AAAA0001")
    _no_claude(monkeypatch)
    fake = FakeTranscribe()
    out = io.StringIO()
    before = _tree(cfg.data_dir)
    code = run_equations_experiment(cfg, EquationsOptions("e2", ("AAAA0001",), 2, skill_dir=skill, dry_run=True),
                                    fake, out, FakeRenderer())
    text = out.getvalue()
    assert code == 0 and fake.calls == [] and "DRY RUN" in text and "2 sessions" in text, text
    assert _tree(cfg.data_dir) == before


@pytest.mark.parametrize("action,names", [("summaries", ["--concepts", "salt expulsion"]),
                                          ("equations", ["--keys", "AAAA0001"])])
def test_the_subscription_dry_run_is_accepted_on_the_command_line(tmp_path: Path, monkeypatch, action, names):
    cfg, z, skill = library(tmp_path)
    monkeypatch.setattr("zotwise.experiment.command.load_config", lambda: cfg)
    seen: Dict[str, Any] = {}

    def fake_run(cfg, opts, out=None):
        seen["opts"] = opts
        return 0
    monkeypatch.setattr(f"zotwise.experiment.command.run_{action}_experiment", fake_run)
    assert experiment_main([action, "--name", "x", *names, "-n"], io.StringIO()) == 0
    assert seen["opts"].dry_run and seen["opts"].route == "subscription"


# ---- `experiment run` exit codes -------------------------------------------------------------------------------

def test_an_empty_plan_exits_1_with_or_without_dry_run(env):  # noqa: F811
    tmp, cfg, lab = env
    from zotwise.experiment.run import RunOptions, run_experiment
    for dry in (True, False):
        out = io.StringIO()
        code = run_experiment(cfg, RunOptions(name="none", repeats=1, items=["NOPE"], dry_run=dry),
                              extractor=ModeSession(), out=out)
        assert code == 1, (dry, out.getvalue())


def test_a_failed_repeat_exits_1_and_a_usage_limit_still_exits_3(tmp_path: Path):
    from ingest_fakes import FakeExtractor, FakeZotero, config
    from refs_fakes import FakeCrossref, FakeOpenAlex
    from zotwise.experiment.run import RunOptions, run_experiment
    from zotwise.ingest.driver import Options, run_ingest
    from zotwise.refs.run import Clients
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    for key in ("K1", "K2"):
        z.item(key)
    cfg = config(tmp_path)
    assert run_ingest(cfg, Options(limit=2), fetch=z, extractor=FakeExtractor(), out=io.StringIO(),
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex())) == 0
    out = io.StringIO()
    code = run_experiment(cfg, RunOptions(name="f1", repeats=1, items=["K1", "K2"]),
                          extractor=FakeExtractor({"K1": "no_json"}), out=out)
    assert code == 1, out.getvalue()
    out = io.StringIO()
    code = run_experiment(cfg, RunOptions(name="f2", repeats=1, items=["K1", "K2"]),
                          extractor=FakeExtractor({"K1": "no_json", "K2": "limit"}), out=out)
    assert code == 3, out.getvalue()
