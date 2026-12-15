"""The `api-` arms of `experiment summaries`, `experiment equations` and `experiment consolidate`
with a fake Batch client: the dry run prices and writes nothing, a real arm keeps its repeats beside the session
arm's on the same inputs, and consolidate is measured only."""

import io
import itertools
import json

import pytest

from zotwise.batch_api import ApiRun
from zotwise.experiment.consolidate import ConsolidateOptions, run_consolidate_experiment
from zotwise.experiment.equations import EquationsOptions, run_equations_experiment
from zotwise.experiment.summaries import SummariesOptions, run_summaries_experiment
from zotwise.ingest import extract as extract_mod

from equations_fakes import FakeRenderer, FakeTranscribe, add_item, environment, equation, good, write_record
from equations_fakes import dump as eq_dump, rows as eq_rows
from skill_api_fakes import FakeSkillClient
from summaries_fakes import FakeSummarize, default_make, dump, library, packet_keys, rows

NAMES = ["salt expulsion", "pore salt depletion"]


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


def test_summaries_dry_run_prices_one_request_per_concept_and_writes_nothing(tmp_path):
    cfg, z, skill = library(tmp_path)
    out = io.StringIO()
    code = run_summaries_experiment(cfg, SummariesOptions("sumapi", NAMES, 2, skill_dir=skill, route="batch_api",
                                                          dry_run=True), out=out, api=_api(FakeSkillClient(
                                                              _summaries_make, cfg.summary_model)))
    text = out.getvalue()
    assert code == 0 and "Route: batch_api; 4 requests (one per concept)" in text and "DRY RUN" in text
    assert not (cfg.data_dir / "experiments" / "sumapi").exists()


def test_a_summaries_api_arm_runs_beside_the_session_arm_on_the_same_inputs(tmp_path):
    cfg, z, skill = library(tmp_path)
    assert run_summaries_experiment(cfg, SummariesOptions("sum1", NAMES, 1, skill_dir=skill),
                                    FakeSummarize(data_dir=cfg.data_dir), io.StringIO()) == 0
    client = FakeSkillClient(_summaries_make, cfg.summary_model)
    out = io.StringIO()
    code = run_summaries_experiment(cfg, SummariesOptions("sum1", (), 2, skill_dir=skill, route="batch_api"),
                                    out=out, api=_api(client))
    assert code == 0, out.getvalue()
    root = cfg.data_dir / "experiments" / "sum1"
    api_arm = next(p for p in root.iterdir() if p.is_dir() and p.name.startswith("api-"))
    assert sorted(p.name for p in api_arm.glob("summaries.?.yaml")) == ["summaries.1.yaml", "summaries.2.yaml"]
    lines = [json.loads(x) for x in (root / "summaries_manifest.jsonl").read_text().splitlines()]
    assert {x.get("route") for x in lines} == {None, "batch_api"} and len(client.sent()) == 4
    assert api_arm.name in (root / "summaries_report.md").read_text()
    assert not cfg.summaries_path.exists()


def test_an_equations_api_arm_sends_one_request_per_paper(tmp_path):
    cfg, skill = environment(tmp_path)
    write_record(cfg, "AAAA0001", [equation("(1)"), equation("(3)")])
    write_record(cfg, "BBBB0002", [equation(None)])
    for key in ("AAAA0001", "BBBB0002"):
        add_item(cfg, key)
    assert run_equations_experiment(cfg, EquationsOptions("eq1", ("AAAA0001", "BBBB0002"), 1, skill_dir=skill),
                                    FakeTranscribe(), io.StringIO(), FakeRenderer()) == 0
    client = FakeSkillClient(lambda f: eq_dump([good(r) for r in eq_rows(f)]), cfg.equations_model)
    out = io.StringIO()
    code = run_equations_experiment(cfg, EquationsOptions("eq1", (), 1, skill_dir=skill, route="batch_api"),
                                    out=out, renderer=FakeRenderer(), api=_api(client))
    assert code == 0, out.getvalue()
    assert sorted(r["custom_id"] for r in client.sent()) == ["r1-u1", "r1-u2"]
    root = cfg.data_dir / "experiments" / "eq1"
    api_arm = next(p for p in root.iterdir() if p.is_dir() and p.name.startswith("api-"))
    assert (api_arm / "equations.1.yaml").is_file()


def test_consolidate_has_no_batch_arm_and_its_dry_run_keeps_the_measurement(tmp_path):
    """Consolidate runs on the subscription only; the dry run still prints one request's size."""
    cfg, z, skill = library(tmp_path)
    out = io.StringIO()
    code = run_consolidate_experiment(cfg, ConsolidateOptions("c1", 1, dry_run=True), out=out)
    text = out.getvalue()
    assert code == 0 and "One Batch API request would hold: system about" in text and "DRY RUN" in text
    assert "subscription only" in text and not (cfg.data_dir / "experiments" / "c1").exists()
    assert not hasattr(ConsolidateOptions("c1", 1), "route")


def test_a_resumed_batch_keeps_its_replies_rather_than_sending_them_again(tmp_path):
    """A batch still open when a run stops is collected by the next one, and its replies make the repeat file."""
    cfg, z, skill = library(tmp_path)
    assert run_summaries_experiment(cfg, SummariesOptions("sum2", NAMES, 1, skill_dir=skill),
                                    FakeSummarize(data_dir=cfg.data_dir), io.StringIO()) == 0
    client = FakeSkillClient(_summaries_make, cfg.summary_model, status=["in_progress"])
    opts = SummariesOptions("sum2", (), 1, skill_dir=skill, route="batch_api")
    out = io.StringIO()
    assert run_summaries_experiment(cfg, opts, out=out, api=_api(client)) == 0, out.getvalue()
    root = cfg.data_dir / "experiments" / "sum2"
    api_arm = next(p for p in root.iterdir() if p.is_dir() and p.name.startswith("api-"))
    assert not (api_arm / "summaries.1.yaml").exists() and len(client.sent()) == 2
    client.messages.batches.status = ["ended"]
    out = io.StringIO()
    assert run_summaries_experiment(cfg, opts, out=out, api=_api(client)) == 0, out.getvalue()
    assert (api_arm / "summaries.1.yaml").is_file(), out.getvalue()
    assert len(client.sent()) == 2


def test_a_partly_ok_repeat_sends_only_its_missing_units_next_time(tmp_path):
    cfg, z, skill = library(tmp_path)
    assert run_summaries_experiment(cfg, SummariesOptions("sum3", NAMES, 1, skill_dir=skill),
                                    FakeSummarize(data_dir=cfg.data_dir), io.StringIO()) == 0
    refuse = {"on": True}

    def behaviour(folder):
        return "refusal" if refuse["on"] and "pore salt depletion" in (folder / "concepts.tsv").read_text() \
            else "ok"

    client = FakeSkillClient(_summaries_make, cfg.summary_model, behaviour)
    opts = SummariesOptions("sum3", (), 1, skill_dir=skill, route="batch_api")
    out = io.StringIO()
    # A refused unit leaves the repeat unfinished, so the arm exits 1 as a session arm with a failed repeat does.
    assert run_summaries_experiment(cfg, opts, out=out, api=_api(client)) == 1, out.getvalue()
    root = cfg.data_dir / "experiments" / "sum3"
    api_arm = next(p for p in root.iterdir() if p.is_dir() and p.name.startswith("api-"))
    assert not (api_arm / "summaries.1.yaml").exists() and len(client.sent()) == 2, out.getvalue()
    refuse["on"] = False
    out = io.StringIO()
    assert run_summaries_experiment(cfg, opts, out=out, api=_api(client)) == 0, out.getvalue()
    assert len(client.sent()) == 3, out.getvalue()
    (resent,) = client.messages.batches.created[-1]
    assert "pore salt depletion" in json.dumps(resent["params"]["messages"])
    kept = (api_arm / "summaries.1.yaml").read_text()
    assert "salt expulsion" in kept and "pore salt depletion" in kept


def test_an_api_arm_stopped_by_the_key_exits_2(tmp_path):
    """An expired key stops the arm before anything is sent: exit 2, the code a missing or rejected key gives."""
    from datetime import date
    cfg, z, skill = library(tmp_path)
    assert run_summaries_experiment(cfg, SummariesOptions("sum4", NAMES, 1, skill_dir=skill),
                                    FakeSummarize(data_dir=cfg.data_dir), io.StringIO()) == 0
    client = FakeSkillClient(_summaries_make, cfg.summary_model)
    api = ApiRun(cap=50.0, max_wait_hours=6, client=client, sleep=lambda s: None, today=date(2026, 12, 15),
                 expires=date(2026, 1, 1))
    out = io.StringIO()
    code = run_summaries_experiment(cfg, SummariesOptions("sum4", (), 1, skill_dir=skill, route="batch_api"),
                                    out=out, api=api)
    assert code == 2, out.getvalue()
    assert client.sent() == []
