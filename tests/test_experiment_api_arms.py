"""The `api-` arms of `experiment summaries`, `experiment equations` and `experiment consolidate`
with a fake Batch client: the dry run prices and writes nothing, a real arm keeps its repeats beside the session
arm's on the same inputs, and consolidate is measured only."""

import dataclasses
import io
import itertools
import json

import pytest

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


def _tree(root):
    return {p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else "dir") for p in sorted(root.rglob("*"))}


def _api(client, cap=50.0):
    """Built as a run builds it, from the config's defaults (cap, wait, poll interval, key expiry), with a fake
    client, no sleeping and a clock that moves an hour a reading."""
    from pathlib import Path
    from zotwise.batch_api import api_run
    from zotwise.config import Config
    tick = itertools.count(step=3600)
    defaults = dataclasses.replace(Config(vault_root=Path("vault"), data_dir=Path("data")), api_usd_cap_per_run=cap)
    return api_run(defaults, None, client=client, sleep=lambda s: None, clock=lambda: float(next(tick)))


def _summaries_make(folder):
    return dump([default_make(r, packet_keys((folder / "packets" / r["packet"]).read_text())) for r in rows(folder)])


def test_summaries_dry_run_prices_one_request_per_concept_and_writes_nothing(tmp_path):
    cfg, z, skill = library(tmp_path)
    out = io.StringIO()
    before = _tree(cfg.data_dir)
    code = run_summaries_experiment(cfg, SummariesOptions("sumapi", NAMES, 2, skill_dir=skill, route="batch_api",
                                                          dry_run=True), out=out, api=_api(FakeSkillClient(
                                                              _summaries_make, cfg.summary_model)))
    text = out.getvalue()
    assert code == 0 and "Route: batch_api; 4 requests (one per concept)" in text and "DRY RUN" in text
    # The whole data folder as it was: a lock taken on this path would leave a lock history line.
    assert _tree(cfg.data_dir) == before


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


def test_a_refused_only_equations_api_arm_exits_1(tmp_path):
    # A refused unit is no clean run on the Batch route either: a script or the app reads the exit code alone.
    cfg, skill = environment(tmp_path)
    write_record(cfg, "AAAA0001", [equation("(1)")])
    add_item(cfg, "AAAA0001")
    assert run_equations_experiment(cfg, EquationsOptions("eq9", ("AAAA0001",), 1, skill_dir=skill),
                                    FakeTranscribe(), io.StringIO(), FakeRenderer()) == 0
    client = FakeSkillClient(lambda f: eq_dump([good(r) for r in eq_rows(f)]), cfg.equations_model,
                             lambda f: "refusal")
    out = io.StringIO()
    code = run_equations_experiment(cfg, EquationsOptions("eq9", (), 1, skill_dir=skill, route="batch_api"),
                                    out=out, renderer=FakeRenderer(), api=_api(client))
    assert code == 1, out.getvalue()
    root = cfg.data_dir / "experiments" / "eq9"
    lines = [json.loads(x) for x in (root / "equations_manifest.jsonl").read_text().splitlines()]
    assert [x["outcome"] for x in lines if x.get("route") == "batch_api"] == ["refused"]


def test_a_refused_only_summaries_api_arm_exits_1(tmp_path):
    cfg, z, skill = library(tmp_path)
    assert run_summaries_experiment(cfg, SummariesOptions("sum9", NAMES[:1], 1, skill_dir=skill),
                                    FakeSummarize(data_dir=cfg.data_dir), io.StringIO()) == 0
    client = FakeSkillClient(_summaries_make, cfg.summary_model, lambda f: "refusal")
    out = io.StringIO()
    code = run_summaries_experiment(cfg, SummariesOptions("sum9", (), 1, skill_dir=skill, route="batch_api"),
                                    out=out, api=_api(client))
    assert code == 1, out.getvalue()
    lines = [json.loads(x) for x in
             (cfg.data_dir / "experiments" / "sum9" / "summaries_manifest.jsonl").read_text().splitlines()]
    assert [x["outcome"] for x in lines if x.get("route") == "batch_api"] == ["refused"]


def test_consolidate_has_no_batch_arm_and_its_dry_run_keeps_the_measurement(tmp_path):
    """Consolidate runs on the subscription only; the dry run still prints one request's size."""
    cfg, z, skill = library(tmp_path)
    out = io.StringIO()
    code = run_consolidate_experiment(cfg, ConsolidateOptions("c1", 1, dry_run=True), out=out)
    text = out.getvalue()
    assert code == 0 and "One Batch API request would hold: system about" in text and "DRY RUN" in text
    assert "subscription only" in text and not (cfg.data_dir / "experiments" / "c1").exists()
    assert "Would start 1 session: repeat 1" in text, text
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
    from zotwise.batch_api import api_run
    expired = dataclasses.replace(cfg, anthropic_key_expires=date(2026, 1, 1))
    api = dataclasses.replace(api_run(expired, None, client=client, sleep=lambda s: None), today=date(2026, 12, 15))
    out = io.StringIO()
    code = run_summaries_experiment(cfg, SummariesOptions("sum4", (), 1, skill_dir=skill, route="batch_api"),
                                    out=out, api=api)
    assert code == 2, out.getvalue()
    assert client.sent() == []


def test_the_batch_arms_give_up_with_exit_5_when_another_run_holds_the_lock(tmp_path, capsys):
    from zotwise.lock import LIBRARY, locks
    cfg, z, skill = library(tmp_path)
    ecfg, eskill = environment(tmp_path / "eq")
    write_record(ecfg, "AAAA0001", [equation("(1)")])
    add_item(ecfg, "AAAA0001")
    sclient = FakeSkillClient(_summaries_make, cfg.summary_model)
    eclient = FakeSkillClient(lambda f: eq_dump([good(r) for r in eq_rows(f)]), ecfg.equations_model)
    with locks(cfg.data_dir, (LIBRARY,), "a weekly run", lambda m: None):
        assert run_summaries_experiment(cfg, SummariesOptions("sl", NAMES, 1, skill_dir=skill, route="batch_api"),
                                        out=io.StringIO(), api=_api(sclient)) == 5
    with locks(ecfg.data_dir, (LIBRARY,), "a weekly run", lambda m: None):
        assert run_equations_experiment(ecfg, EquationsOptions("el", ("AAAA0001",), 1, skill_dir=eskill,
                                                               route="batch_api"),
                                        out=io.StringIO(), renderer=FakeRenderer(), api=_api(eclient)) == 5
    # Nothing was sent while the lock was another run's.
    assert sclient.sent() == [] and eclient.sent() == []


def test_a_batch_arm_sends_only_what_fits_under_a_small_cap(tmp_path):
    cfg, z, skill = library(tmp_path)
    client = FakeSkillClient(_summaries_make, cfg.summary_model)
    out = io.StringIO()
    code = run_summaries_experiment(cfg, SummariesOptions("cap", NAMES, 1, skill_dir=skill, route="batch_api"),
                                    out=out, api=_api(client, cap=0.0001))
    # Requests left over the cap wait for the next run, a normal finish: nothing sent, nothing spent.
    assert code == 0 and client.sent() == [] and "0 fit, 2 wait for the next run" in out.getvalue(), out.getvalue()


def test_a_batch_arm_that_cannot_take_the_lock_back_after_polling_exits_5_and_keeps_its_batch(tmp_path,
                                                                                                monkeypatch):
    # Another run takes the library lock while this arm polls with it released: the arm gives up with 5 (lock held)
    # once its wait for the lock runs out, writes nothing, and its batch stays open for the next run to collect.
    import contextlib
    from zotwise import skill_batch
    from zotwise.batch_api import BatchStore
    from zotwise.lock import LIBRARY, locks
    monkeypatch.setattr(skill_batch, "LOCK_WAIT_SECONDS", 0)
    cfg, z, skill = library(tmp_path)
    client = FakeSkillClient(_summaries_make, cfg.summary_model)
    other = contextlib.ExitStack()
    real_retrieve = client.messages.batches.retrieve

    def retrieve_while_another_run_starts(batch_id):
        if not other._exit_callbacks:
            other.enter_context(locks(cfg.data_dir, (LIBRARY,), "a weekly run", lambda m: None))
        return real_retrieve(batch_id)
    client.messages.batches.retrieve = retrieve_while_another_run_starts
    out = io.StringIO()
    try:
        code = run_summaries_experiment(cfg, SummariesOptions("lk", NAMES, 1, skill_dir=skill, route="batch_api"),
                                        out=out, api=_api(client))
    finally:
        other.close()
    assert code == 5, out.getvalue()
    assert len(client.messages.batches.created) == 1
    root = cfg.data_dir / "experiments" / "lk"
    api_arm = next(p for p in root.iterdir() if p.is_dir() and p.name.startswith("api-"))
    assert not (api_arm / "summaries.1.yaml").exists()
    assert [b["batch_id"] for b in BatchStore(root, "summaries-" + api_arm.name).pending()] == ["msgbatch_1"]
