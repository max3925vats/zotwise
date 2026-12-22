"""Equations fill's opt-in refusal fallback, with fake sessions and a fake Batch client only.

A refused session's equations go to the listed model one session (or request) per paper, in the same run; refused by
every model: marked on each; equations marked on the run's model go straight on. No test runs claude."""

import dataclasses
import io
import itertools
import json
import re
import tempfile
from pathlib import Path
from typing import Dict, List, Set, Tuple

import pytest

from zotwise.config import DEFAULT_CONSOLIDATE_MODEL
from zotwise.batch_api import ApiRun
from zotwise.equations.run import EXIT_LIMIT, EXIT_OK, FillOptions, run_fill
from zotwise.equations.store import connect, mark_refused, read_current, read_refused
from zotwise.ingest import extract as extract_mod

from equations_fakes import EXTRACTED_AT, FakeRenderer, FakeTranscribe, add_item, dump, environment, equation, good, \
    rows, write_record
from skill_api_fakes import FakeSkillBatches, unpack

MAIN = DEFAULT_CONSOLIDATE_MODEL
OPUS5 = "claude-opus-5"
SONNET = "claude-sonnet-5-5"
A, B = "AAAA0001", "BBBB0002"


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path: Path):
    cfg, skill = environment(tmp_path)
    write_record(cfg, A, [equation("(1)"), equation("(2)", "x = 1"), equation("(3)", page=4)])
    write_record(cfg, B, [equation(None)])
    for key in (A, B):
        add_item(cfg, key)
    return cfg, skill


class ByModel:
    """One fake session per call, served as the model asked. `refuse[model]`: item keys whose sessions it refuses."""

    def __init__(self, data_dir: Path, refuse: Dict[str, Set[str]], modes: Dict[str, str] = None):
        self.data_dir, self.refuse, self.modes = data_dir, refuse, modes or {}
        self.calls: List[Tuple[str, str, List[str]]] = []

    def __call__(self, argv, cwd, log_path):
        model, effort = argv[argv.index("--model") + 1], argv[argv.index("--effort") + 1]
        folder = Path(re.search(r'^/transcribe-equations "([^"]+)"', argv[2]).group(1))
        folder = folder if folder.is_absolute() else cwd / folder
        keys = sorted({r[0].split("#")[0] for r in rows(folder) if "#" in r[0]})     # ids are ITEMKEY#position
        self.calls.append((model, effort, keys))
        bad = bool(set(keys) & self.refuse.get(model, set()))
        mode = self.modes.get(model, "refused" if bad else "ok")
        return FakeTranscribe(mode, data_dir=self.data_dir, model=model)(argv, cwd, log_path)


def _with(cfg, *models):
    return dataclasses.replace(cfg, equations_refusal_models=tuple(models))


def _run(cfg, skill, fake, api=None, **opts):
    out = io.StringIO()
    opts.setdefault("no_render", True)
    code = run_fill(cfg, FillOptions(**opts), extractor=fake, out=out, skill_dir=skill, verbose=True,
                    renderer=FakeRenderer(), api=api)
    return code, out.getvalue()


def _marks(cfg) -> Set[Tuple[str, str]]:
    return {(m.item_key, m.model) for m in read_refused(cfg.equations_path)}


def _stored_models(cfg) -> Dict[str, Tuple[str, str]]:
    conn = connect(cfg.equations_path)
    try:
        return {f"{k}#{p}": (m, e) for k, p, m, e in conn.execute("SELECT item_key, position, model, effort FROM fills")}
    finally:
        conn.close()


def _line(cfg):
    return [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()
            if json.loads(x)["type"] == "equations"][-1]


def test_empty_list_is_todays_behaviour(env):
    cfg, skill = env
    fake = ByModel(cfg.data_dir, {MAIN: {A}})
    code, text = _run(cfg, skill, fake)
    assert code == EXIT_OK, text
    assert [c[0] for c in fake.calls] == [MAIN]
    assert "refusal fallback" not in text and "Refusal fallback: sent" not in text
    assert _marks(cfg) == {(A, MAIN), (B, MAIN)}
    assert "refusal_fallback" not in _line(cfg)


def test_a_refused_session_goes_one_session_per_paper_and_is_stored_with_the_fallback_model(env):
    cfg, skill = env
    fake = ByModel(cfg.data_dir, {MAIN: {A}})
    code, text = _run(_with(cfg, (OPUS5, "high")), skill, fake)
    assert code == EXIT_OK, text
    assert [(m, k) for m, e, k in fake.calls] == [(MAIN, [A, B]), (OPUS5, [A]), (OPUS5, [B])]
    assert set(_stored_models(cfg).values()) == {(OPUS5, "high")} and len(_stored_models(cfg)) == 3
    assert _marks(cfg) == set()
    assert "Refusal fallback: sent 2 to claude-opus-5:high, 2 stored, 0 still refused" in text
    line = _line(cfg)
    assert line["refusal_fallback"] == [{"model": "claude-opus-5:high", "sent": 2, "ok": 2, "refused": 0}]
    assert line["batches_ok"] == 0 and line["equations_ok"] == 3 and len(line["refused"]) == 1


def test_refused_by_every_model_is_marked_on_each(env):
    cfg, skill = env
    fake = ByModel(cfg.data_dir, {MAIN: {A}, OPUS5: {A}, SONNET: {A}})
    code, text = _run(_with(cfg, (OPUS5, "high"), (SONNET, "medium")), skill, fake)
    assert code == EXIT_OK, text
    assert [(m, k) for m, e, k in fake.calls] == [(MAIN, [A, B]), (OPUS5, [A]), (OPUS5, [B]), (SONNET, [A])]
    assert _marks(cfg) == {(A, MAIN), (A, OPUS5), (A, SONNET)}


def test_marked_equations_go_straight_to_the_first_model_they_are_not_marked_on(env):
    cfg, skill = env
    conn = connect(cfg.equations_path)
    for model in (MAIN, OPUS5):
        mark_refused(conn, [(B, 1, EXTRACTED_AT, "Unnumbered eq. 1")], model, "earlier")
    conn.commit()
    conn.close()
    code, text = _run(cfg, skill, ByModel(cfg.data_dir, {}), dry_run=True)
    assert "Skipped, refused on this model before: 1" in text
    listed = _with(cfg, (OPUS5, "high"), (SONNET, "medium"))
    code, text = _run(listed, skill, ByModel(cfg.data_dir, {}), dry_run=True)
    assert "Marked refused on this model, going straight to the fallback: 1" in text
    fake = ByModel(cfg.data_dir, {})
    code, text = _run(listed, skill, fake)
    assert code == EXIT_OK, text
    assert [(m, k) for m, e, k in fake.calls] == [(MAIN, [A]), (SONNET, [B])]
    assert _stored_models(cfg)[f"{B}#1"] == (SONNET, "medium")


def test_a_batch_dry_run_says_the_straight_to_fallback_requests_are_not_priced(env):
    cfg, skill = env
    conn = connect(cfg.equations_path)
    mark_refused(conn, [(B, 1, EXTRACTED_AT, "Unnumbered eq. 1")], MAIN, "earlier")
    conn.commit()
    conn.close()
    listed = _with(cfg, (OPUS5, "high"))
    code, text = _run(listed, skill, ByModel(cfg.data_dir, {}), dry_run=True, route="batch_api")
    assert "going straight to the fallback: 1" in text
    assert "not in the price above: 1 sent straight to a refusal model" in text
    code, text = _run(listed, skill, ByModel(cfg.data_dir, {}), dry_run=True)
    assert "not in the price above" not in text


def test_a_batch_dry_run_with_only_straight_to_fallback_requests_has_no_price_to_point_at(env):
    cfg, skill = env
    from zotwise.equations.due import plan
    every = [(d.eq.item_key, d.eq.position, d.eq.extracted_at, d.eq.label) for d in plan(cfg, MAIN, (), False).due]
    conn = connect(cfg.equations_path)
    for model in (MAIN, OPUS5):
        mark_refused(conn, every, model, "earlier")
    conn.commit()
    conn.close()
    code, text = _run(_with(cfg, (OPUS5, "high"), (SONNET, "medium")), skill, ByModel(cfg.data_dir, {}),
                      dry_run=True, route="batch_api")
    assert code == EXIT_OK and "Route: batch_api" not in text, text
    assert f"not priced: {len(every)} would go straight to a refusal model" in text and "price above" not in text


def test_no_fallback_turns_it_off_for_one_run(env):
    cfg, skill = env
    fake = ByModel(cfg.data_dir, {MAIN: {A}})
    code, text = _run(_with(cfg, (OPUS5, "high")), skill, fake, no_fallback=True)
    assert code == EXIT_OK and [c[0] for c in fake.calls] == [MAIN] and "refusal fallback" not in text


def test_a_usage_limit_in_a_fallback_session_stops_as_today(env):
    cfg, skill = env
    fake = ByModel(cfg.data_dir, {MAIN: {A}}, {OPUS5: "limit"})
    code, text = _run(_with(cfg, (OPUS5, "high"), (SONNET, "medium")), skill, fake)
    assert code == EXIT_LIMIT, text
    assert [c[0] for c in fake.calls] == [MAIN, OPUS5]


def test_a_usage_reading_over_the_cap_before_a_fallback_session_stops_with_exit_3(env):
    # The run's own session leaves a reading over the weekly cap (60% by default): the fallback session for the
    # refused paper is not started, and the run stops as at a usage limit.
    from test_usage_caps_runs import usage_log
    cfg, skill = env
    base = ByModel(cfg.data_dir, {MAIN: {A}})

    def fake(argv, cwd, log_path):
        got = base(argv, cwd, log_path)
        usage_log(cfg.data_dir, 0.2, 0.7)
        return got
    code, text = _run(_with(cfg, (OPUS5, "high")), skill, fake)
    assert code == EXIT_LIMIT, text
    assert [c[0] for c in base.calls] == [MAIN], base.calls


# Batch API route.

def _make(folder):
    return dump([good(r) for r in rows(folder)])


class ModelBatches(FakeSkillBatches):
    """Replies as the model asked; `refuse[model]` the item keys that model refuses."""

    def __init__(self, refuse: Dict[str, Set[str]]):
        super().__init__(_make, MAIN, lambda f: "ok", ["ended"])
        self.refuse = refuse

    def results(self, batch_id):
        for r in self.by_id[batch_id]:
            with tempfile.TemporaryDirectory() as tmp:
                unpack(r["params"], Path(tmp))
                text = _make(Path(tmp))
            model = r["params"]["model"]
            refused = r["custom_id"].split("_")[0] in self.refuse.get(model, set())
            yield {"custom_id": r["custom_id"], "result": {"type": "succeeded", "message": {
                "model": model, "stop_reason": "refusal" if refused else "end_turn",
                "stop_details": {"type": "refusal", "category": "bio"} if refused else None,
                "content": [{"type": "text", "text": "" if refused else f"```yaml\n{text}```\n"}],
                "usage": {"input_tokens": 2000, "cache_creation_input_tokens": 3000, "cache_read_input_tokens": 0,
                          "output_tokens": 1500}}}}


def _api(refuse, cap=50.0):
    client = type("C", (), {})()
    client.messages = type("M", (), {})()
    client.messages.batches = ModelBatches(refuse)
    tick = itertools.count(step=3600)
    return client, ApiRun(cap=cap, max_wait_hours=6, client=client, sleep=lambda s: None,
                          clock=lambda: float(next(tick)))


def test_batch_api_sends_a_refused_paper_to_a_fallback_batch_in_the_same_run(env):
    cfg, skill = env
    client, api = _api({MAIN: {A}})
    code, text = _run(_with(cfg, (OPUS5, "high")), skill, ByModel(cfg.data_dir, {}), api, route="batch_api")
    assert code == EXIT_OK, text
    created = client.messages.batches.created
    assert [[(r["custom_id"], r["params"]["model"]) for r in b] for b in created] == \
        [[(f"{A}_1", MAIN), (f"{B}_1", MAIN)], [(f"{A}_1", OPUS5)]]
    assert _stored_models(cfg)[f"{A}#1"] == (OPUS5, "high") and _stored_models(cfg)[f"{B}#1"] == (MAIN, "high")
    assert len(read_current(cfg.equations_path).rows) == 3
    assert "Refusal fallback: sent 1 to claude-opus-5:high, 1 stored, 0 still refused" in text


def test_the_cap_stops_a_fallback_batch_before_submitting(env, monkeypatch):
    cfg, skill = env
    from zotwise.equations import api_route as equations_api
    real = equations_api.requests_for

    def ten_dollars(*args, **kwargs):
        requests, left = real(*args, **kwargs)
        return [dataclasses.replace(r, ceiling_usd=10.0) for r in requests], left

    monkeypatch.setattr(equations_api, "requests_for", ten_dollars)
    client, api = _api({MAIN: {A}}, cap=25.0)
    code, text = _run(_with(cfg, (OPUS5, "high")), skill, ByModel(cfg.data_dir, {}), api, route="batch_api")
    assert code == EXIT_OK, text
    assert [len(b) for b in client.messages.batches.created] == [2]
    assert "0 fit, 1 wait for the next run" in text


def test_a_papers_outcome_comes_from_any_of_its_equations_that_has_one():
    from types import SimpleNamespace

    from zotwise.equations.due import Due, Equation
    from zotwise.equations.fallback import _sorted

    def due(position: int) -> Due:
        return Due(Equation("AAAA0001", position, f"Eq. {position}", True, EXTRACTED_AT, 3), Path("a.pdf"))

    # The first equation's page failed to render, so only the second was sent, and it was refused.
    group = [due(1), due(2)]
    fb = SimpleNamespace(outcomes={"AAAA0001#2": "refused"}, totals=SimpleNamespace(stopped=None))
    result = _sorted(fb, [group])
    assert result.refused == [group] and result.ok == [] and result.failed == []


class SlowModelBatches(ModelBatches):
    """As ModelBatches, but a batch on a model in `running` has not ended yet."""

    def __init__(self, refuse: Dict[str, Set[str]], running: Set[str]):
        super().__init__(refuse)
        self.running = running

    def retrieve(self, batch_id):
        model = self.by_id[batch_id][0]["params"]["model"]
        return {"processing_status": "in_progress" if model in self.running else "ended"}


@pytest.mark.parametrize("route", ["batch_api", "subscription"])
def test_a_straight_to_fallback_batch_left_open_is_stored_by_a_later_run(env, route):
    # B's equation is marked on the run's model, so it goes straight to the fallback's batch, which outlives the
    # run's wait. The reply is paid for: the run that collects it (on either route) stores it, not "no longer due".
    cfg, skill = env
    conn = connect(cfg.equations_path)
    mark_refused(conn, [(B, 1, EXTRACTED_AT, "Unnumbered eq. 1")], MAIN, "earlier")
    conn.commit()
    conn.close()
    listed = _with(cfg, (OPUS5, "high"))
    client, api = _api({})
    batches = SlowModelBatches({}, running={OPUS5})
    client.messages.batches = batches
    code, text = _run(listed, skill, ByModel(cfg.data_dir, {}), api, route="batch_api")
    assert code == EXIT_OK, text
    assert [b[0]["params"]["model"] for b in batches.created] == [MAIN, OPUS5]
    assert "still open, collected by the next run" in text and f"{B}#1" not in _stored_models(cfg)
    batches.running = set()
    tick = itertools.count(step=3600)
    api = dataclasses.replace(api, clock=lambda: float(next(tick)))
    code, text = _run(listed, skill, ByModel(cfg.data_dir, {}), api, route=route)
    assert code == EXIT_OK, text
    assert "no longer due" not in text, text
    assert _stored_models(cfg)[f"{B}#1"] == (OPUS5, "high")
    assert len(batches.created) == 2                 # collected, nothing sent again


@pytest.mark.parametrize("route,marked", [("subscription", False), ("batch_api", False), ("batch_api", True)])
def test_a_dry_run_says_a_real_run_would_stop_without_pdftoppm_on_every_route(env, monkeypatch, tmp_path, route,
                                                                                marked):
    # The real run stops on a missing pdftoppm before anything, whatever the route; so does what its dry run says,
    # with sessions to start, requests to price, or only equations going straight to a refusal model.
    from zotwise.equations import pages
    cfg, skill = env
    if marked:
        conn = connect(cfg.equations_path)
        mark_refused(conn, [(A, 1, EXTRACTED_AT, "(1)"), (A, 3, EXTRACTED_AT, "(3)"),
                            (B, 1, EXTRACTED_AT, "Unnumbered eq. 1")], MAIN, "earlier")
        conn.commit()
        conn.close()
    monkeypatch.setattr(pages.shutil, "which", lambda name: None)
    monkeypatch.setattr(pages, "SEARCH_DIRS", (str(tmp_path / "nowhere"),))
    code, text = _run(_with(cfg, (OPUS5, "high")), skill, ByModel(cfg.data_dir, {}), dry_run=True, route=route)
    assert code == EXIT_OK, text
    if marked:
        assert "not priced: 3 would go straight to a refusal model" in text, text
    assert "A real run would stop: pdftoppm not found" in text, text


def test_a_batch_dry_run_cuts_the_straight_to_fallback_list_at_the_limit_as_the_run_does(env):
    # One due, two marked on the run's model: --limit 2 sends the due one and one of the marked, so the dry run
    # names one, not two, outside the price.
    cfg, skill = env
    conn = connect(cfg.equations_path)
    mark_refused(conn, [(A, 3, EXTRACTED_AT, "(3)"), (B, 1, EXTRACTED_AT, "Unnumbered eq. 1")], MAIN, "earlier")
    conn.commit()
    conn.close()
    listed = _with(cfg, (OPUS5, "high"))
    code, text = _run(listed, skill, ByModel(cfg.data_dir, {}), dry_run=True, route="batch_api", limit=2)
    assert code == EXIT_OK, text
    assert "not in the price above: 1 sent straight to a refusal model" in text, text


def test_with_two_models_a_paper_refused_only_by_the_main_one_stops_at_the_first(env):
    cfg, skill = env
    fake = ByModel(cfg.data_dir, {MAIN: {A}})
    code, text = _run(_with(cfg, (SONNET, "high"), (OPUS5, "high")), skill, fake)
    assert code == EXIT_OK, text
    assert [m for m, e, k in fake.calls] == [MAIN, SONNET, SONNET]
