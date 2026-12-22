"""Summaries' opt-in refusal fallback, with fake sessions and a fake Batch client only.

A refused batch's concepts go to the listed model one concept per session; with --split-refused only those still
refused alone; a concept marked on the run's model goes straight on; refused by every model: marked on each."""

import dataclasses
import io
import itertools
import json
import re
from pathlib import Path
from typing import Dict, List, Set, Tuple

import pytest

from zotwise.config import DEFAULT_CONSOLIDATE_MODEL
from zotwise.batch_api import ApiRun
from zotwise.ingest import extract as extract_mod
from zotwise.summaries import inputs as inputs_mod
from zotwise.summaries.run import EXIT_LIMIT, EXIT_OK, SummaryOptions, run_summaries
from zotwise.summaries.store import connect, mark_refused, read_current, read_refused

from skill_api_fakes import FakeSkillBatches, unpack
from summaries_fakes import FakeSummarize, default_make, dump, library, packet_keys, rows

MAIN = DEFAULT_CONSOLIDATE_MODEL
OPUS5 = "claude-opus-5"
SONNET = "claude-sonnet-5-5"


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(inputs_mod, "BATCH_MAX", 4)        # one batch of the four concepts a run takes
    return library(tmp_path)


class ByModel:
    """One fake session per call, served as the model asked. `refuse[model]`: a session on that model holding any
    concept at these positions of the run's first session is refused (or every session, with "all")."""

    def __init__(self, data_dir: Path, refuse: Dict[str, object], modes: Dict[str, str] = None):
        self.data_dir, self.refuse, self.modes = data_dir, refuse, modes or {}
        self.first: List[str] = []
        self.calls: List[Tuple[str, str, List[str]]] = []

    def __call__(self, argv, cwd, log_path):
        model, effort = argv[argv.index("--model") + 1], argv[argv.index("--effort") + 1]
        folder = Path(re.search(r'^/summarize-concepts "([^"]+)"', argv[2]).group(1))
        folder = folder if folder.is_absolute() else cwd / folder
        names = [r["canonical"] for r in rows(folder)]
        self.first = self.first or names
        self.calls.append((model, effort, names))
        rule = self.refuse.get(model, ())
        bad = rule == "all" or bool({self.first[p] for p in rule} & set(names))     # type: ignore[union-attr]
        fake = FakeSummarize(self.modes.get(model, "refused" if bad else "ok"), data_dir=self.data_dir, model=model)
        return fake(argv, cwd, log_path)


def _with(cfg, *models):
    return dataclasses.replace(cfg, summary_refusal_models=tuple(models))


def _run(cfg, skill, fake, api=None, limit=4, **opts):
    out = io.StringIO()
    code = run_summaries(cfg, SummaryOptions(limit=limit, **opts), extractor=fake, out=out, skill_dir=skill,
                         verbose=True, api=api)
    return code, out.getvalue()


def _marks(cfg) -> Set[Tuple[str, str]]:
    return {(m.canonical, m.model) for m in read_refused(cfg.summaries_path)}


def _line(cfg):
    return [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()
            if json.loads(x)["type"] == "summaries"][-1]


def _models_stored(cfg) -> Dict[str, Tuple[str, str]]:
    conn = connect(cfg.summaries_path)
    try:
        return {c: (m, e) for c, m, e in conn.execute(
            "SELECT canonical, model, effort FROM texts WHERE superseded_at IS NULL AND part = 'summary'")}
    finally:
        conn.close()


def test_empty_list_is_todays_behaviour(env):
    cfg, z, skill = env
    fake = ByModel(cfg.data_dir, {MAIN: (1,)})
    code, text = _run(cfg, skill, fake)
    assert code == EXIT_OK, text
    assert [c[0] for c in fake.calls] == [MAIN]
    assert "refusal fallback" not in text and "Refusal fallback: sent" not in text
    assert _marks(cfg) == {(n, MAIN) for n in fake.first}
    assert "refusal_fallback" not in _line(cfg)


def test_a_refused_batch_goes_one_concept_per_session_and_is_stored_with_the_fallback_model(env):
    cfg, z, skill = env
    fake = ByModel(cfg.data_dir, {MAIN: (1,)})
    code, text = _run(_with(cfg, (OPUS5, "high")), skill, fake)
    assert code == EXIT_OK, text
    assert [(m, len(n)) for m, e, n in fake.calls] == [(MAIN, 4)] + [(OPUS5, 1)] * 4
    assert [n[0] for m, e, n in fake.calls[1:]] == fake.first         # run order kept
    stored = _models_stored(cfg)
    assert set(stored) == set(fake.first) and set(stored.values()) == {(OPUS5, "high")}
    assert _marks(cfg) == set()             # a stored ok result clears the concept's marks
    assert "Refusal fallback: sent 4 to claude-opus-5:high, 4 stored, 0 still refused" in text
    assert _line(cfg)["refusal_fallback"] == [{"model": "claude-opus-5:high", "sent": 4, "ok": 4, "refused": 0}]
    assert _line(cfg)["batches_ok"] == 0 and _line(cfg)["concepts_ok"] == 4


def test_refused_by_every_model_is_marked_on_each(env):
    cfg, z, skill = env
    fake = ByModel(cfg.data_dir, {MAIN: (1,), OPUS5: (1,), SONNET: (1,)})
    code, text = _run(_with(cfg, (OPUS5, "high"), (SONNET, "medium")), skill, fake)
    assert code == EXIT_OK, text
    bad = fake.first[1]
    assert [(m, n) for m, e, n in fake.calls[5:]] == [(SONNET, [bad])]
    assert {m for n, m in _marks(cfg) if n == bad} == {MAIN, OPUS5, SONNET}
    assert {n for n, m in _marks(cfg)} == {bad}
    assert "Refusal fallback: sent 1 to claude-sonnet-5-5:medium, 0 stored, 1 still refused" in text


def test_split_refused_runs_first_and_only_the_lone_refusals_go_on(env):
    cfg, z, skill = env
    fake = ByModel(cfg.data_dir, {MAIN: (2,)})
    code, text = _run(_with(cfg, (OPUS5, "high")), skill, fake, split_refused=True)
    assert code == EXIT_OK, text
    on_main = [n for m, e, n in fake.calls if m == MAIN]
    assert len(on_main) > 1                                   # the split ran on the run's model
    assert [n for m, e, n in fake.calls if m == OPUS5] == [[fake.first[2]]]


def test_a_marked_concept_goes_straight_to_the_first_model_it_is_not_marked_on(env):
    cfg, z, skill = env
    from zotwise.summaries.run import _plan
    due = _plan(cfg, SummaryOptions())[2]
    name, key = due[0].concept.canonical, due[0].concept.key
    # Marked on the run's model and on the first listed model, as earlier runs would have left it.
    conn = connect(cfg.summaries_path)
    mark_refused(conn, {key: name}, MAIN, "earlier")
    mark_refused(conn, {key: name}, OPUS5, "earlier")
    conn.commit()
    conn.close()
    code, text = _run(cfg, skill, ByModel(cfg.data_dir, {}), limit=40, dry_run=True)
    assert f"Skipped, refused on {MAIN} before: 1" in text and "straight to the fallback" not in text
    listed = _with(cfg, (OPUS5, "high"), (SONNET, "medium"))
    code, text = _run(listed, skill, ByModel(cfg.data_dir, {}), limit=40, dry_run=True)
    assert "Marked refused on this model, going straight to the fallback: 1" in text and "Skipped, refused" not in text
    fake = ByModel(cfg.data_dir, {})
    code, text = _run(listed, skill, fake, limit=40)
    assert code == EXIT_OK, text
    assert fake.calls[-1] == (SONNET, "medium", [name]) and OPUS5 not in [c[0] for c in fake.calls]
    assert _models_stored(cfg)[name] == (SONNET, "medium")


def test_a_batch_dry_run_says_the_straight_to_fallback_requests_are_not_priced(env):
    cfg, z, skill = env
    from zotwise.summaries.run import _plan
    due = _plan(cfg, SummaryOptions())[2]
    name, key = due[0].concept.canonical, due[0].concept.key
    conn = connect(cfg.summaries_path)
    mark_refused(conn, {key: name}, MAIN, "earlier")
    conn.commit()
    conn.close()
    listed = _with(cfg, (OPUS5, "high"))
    code, text = _run(listed, skill, ByModel(cfg.data_dir, {}), limit=40, dry_run=True, route="batch_api")
    assert "going straight to the fallback: 1" in text
    assert "not in the price above: 1 sent straight to a refusal model" in text
    # On the subscription route nothing is priced, so the line would only confuse.
    code, text = _run(listed, skill, ByModel(cfg.data_dir, {}), limit=40, dry_run=True)
    assert "not in the price above" not in text


def test_a_batch_dry_run_with_only_straight_to_fallback_requests_has_no_price_to_point_at(env, capsys):
    cfg, z, skill = env
    from zotwise.summaries.run import _plan
    due = _plan(cfg, SummaryOptions())[2]
    conn = connect(cfg.summaries_path)
    for model in (MAIN, OPUS5):
        mark_refused(conn, {d.concept.key: d.concept.canonical for d in due}, model, "earlier")
    conn.commit()
    conn.close()
    code, text = _run(_with(cfg, (OPUS5, "high"), (SONNET, "medium")), skill, ByModel(cfg.data_dir, {}), limit=40, dry_run=True,
                      route="batch_api")
    assert "going straight to the fallback: 14" in text and "Route: batch_api" not in text, text
    assert "not priced: 14 would go straight to a refusal model" in text and "price above" not in text


def test_no_fallback_turns_it_off_for_one_run(env):
    cfg, z, skill = env
    fake = ByModel(cfg.data_dir, {MAIN: (1,)})
    code, text = _run(_with(cfg, (OPUS5, "high")), skill, fake, no_fallback=True)
    assert code == EXIT_OK and [c[0] for c in fake.calls] == [MAIN] and "refusal fallback" not in text


def test_a_usage_limit_in_a_fallback_session_stops_as_today(env):
    cfg, z, skill = env
    fake = ByModel(cfg.data_dir, {MAIN: (1,)}, {OPUS5: "limit"})
    code, text = _run(_with(cfg, (OPUS5, "high"), (SONNET, "medium")), skill, fake)
    assert code == EXIT_LIMIT, text
    assert [c[0] for c in fake.calls] == [MAIN, OPUS5]
    assert SONNET not in [c[0] for c in fake.calls]


def test_a_usage_reading_over_the_cap_before_a_fallback_session_stops_with_exit_3(env):
    # The run's own session leaves a reading over the weekly cap (60% by default): no fallback session starts for
    # the refused batch's concepts, and the run stops as at a usage limit.
    from test_usage_caps_runs import usage_log
    cfg, z, skill = env
    base = ByModel(cfg.data_dir, {MAIN: (1,)})

    def fake(argv, cwd, log_path):
        got = base(argv, cwd, log_path)
        usage_log(cfg.data_dir, 0.2, 0.7)
        return got
    code, text = _run(_with(cfg, (OPUS5, "high")), skill, fake)
    assert code == EXIT_LIMIT, text
    assert [c[0] for c in base.calls] == [MAIN], base.calls


# Batch API route.

def _make(folder):
    return dump([default_make(r, packet_keys((folder / "packets" / r["packet"]).read_text())) for r in rows(folder)])


class ModelBatches(FakeSkillBatches):
    """Replies as the model asked; `refuse[model]` the concept names that model refuses."""

    def __init__(self, refuse: Dict[str, Set[str]]):
        super().__init__(_make, MAIN, lambda f: "ok", ["ended"])
        self.refuse = refuse

    def results(self, batch_id):
        for r in self.by_id[batch_id]:
            import tempfile
            with tempfile.TemporaryDirectory() as tmp:
                unpack(r["params"], Path(tmp))
                name = rows(Path(tmp))[0]["canonical"]
                text = _make(Path(tmp))
            model = r["params"]["model"]
            refused = name in self.refuse.get(model, set())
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


def test_batch_api_sends_a_refused_concept_to_a_fallback_batch_in_the_same_run(env):
    cfg, z, skill = env
    from zotwise.summaries.run import _plan
    first = _plan(cfg, SummaryOptions())[2][0].concept.canonical
    client, api = _api({MAIN: {first}})
    code, text = _run(_with(cfg, (OPUS5, "high")), skill, ByModel(cfg.data_dir, {}), api, route="batch_api")
    assert code == EXIT_OK, text
    created = client.messages.batches.created
    assert [len(b) for b in created] == [4, 1] and created[1][0]["params"]["model"] == OPUS5
    assert _models_stored(cfg)[first] == (OPUS5, "high")
    assert len(read_current(cfg.summaries_path).keys()) == 4
    assert "Refusal fallback: sent 1 to claude-opus-5:high, 1 stored, 0 still refused" in text


def test_the_cap_stops_a_fallback_batch_before_submitting(env, monkeypatch):
    cfg, z, skill = env
    from zotwise.summaries import api_route as summaries_api
    from zotwise.summaries.run import _plan
    real = summaries_api.requests_for

    def ten_dollars(*args, **kwargs):
        requests, left = real(*args, **kwargs)
        return [dataclasses.replace(r, ceiling_usd=10.0) for r in requests], left

    monkeypatch.setattr(summaries_api, "requests_for", ten_dollars)
    first = _plan(cfg, SummaryOptions())[2][0].concept.canonical
    client, api = _api({MAIN: {first}}, cap=45.0)
    code, text = _run(_with(cfg, (OPUS5, "high")), skill, ByModel(cfg.data_dir, {}), api, route="batch_api")
    assert code == EXIT_OK, text
    assert [len(b) for b in client.messages.batches.created] == [4]          # the fallback's did not fit
    assert "0 fit, 1 wait for the next run" in text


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
    # A concept marked on the run's model goes straight to the fallback's batch; that batch outlives the run's wait.
    # Its reply is paid for, so the run that collects it (on either route) stores it, not "no longer due".
    cfg, z, skill = env
    from zotwise.summaries.run import _plan
    due = _plan(cfg, SummaryOptions())[2]
    name, key = due[0].concept.canonical, due[0].concept.key
    conn = connect(cfg.summaries_path)
    mark_refused(conn, {key: name}, MAIN, "earlier")
    conn.commit()
    conn.close()
    listed = _with(cfg, (OPUS5, "high"))
    client, api = _api({})
    batches = SlowModelBatches({}, running={OPUS5})
    client.messages.batches = batches
    code, text = _run(listed, skill, ByModel(cfg.data_dir, {}), api, limit=40, route="batch_api")
    assert code == EXIT_OK, text
    assert [b[0]["params"]["model"] for b in batches.created] == [MAIN, OPUS5]
    assert "still open, collected by the next run" in text and name not in _models_stored(cfg)
    batches.running = set()
    tick = itertools.count(step=3600)
    api = dataclasses.replace(api, clock=lambda: float(next(tick)))
    code, text = _run(listed, skill, ByModel(cfg.data_dir, {}), api, limit=40, route=route)
    assert code == EXIT_OK, text
    assert "no longer due" not in text, text
    assert _models_stored(cfg)[name] == (OPUS5, "high")
    assert len(batches.created) == 2                 # collected, nothing sent again


def test_a_run_that_only_resumes_an_open_batch_says_it_polls_and_how_long(env):
    # Nothing new to send, but a batch left open: the run releases the lock and waits for it, and says so with the
    # run's own poll interval and wait, as a run that submits does.
    cfg, z, skill = env
    from zotwise.summaries.run import _plan
    due = _plan(cfg, SummaryOptions())[2]
    name, key = due[0].concept.canonical, due[0].concept.key
    conn = connect(cfg.summaries_path)
    mark_refused(conn, {key: name}, MAIN, "earlier")
    conn.commit()
    conn.close()
    listed = _with(cfg, (OPUS5, "high"))
    client, api = _api({})
    batches = SlowModelBatches({}, running={OPUS5})
    client.messages.batches = batches
    assert _run(listed, skill, ByModel(cfg.data_dir, {}), api, limit=40, route="batch_api")[0] == EXIT_OK
    tick = itertools.count(step=3600)
    api = dataclasses.replace(api, clock=lambda: float(next(tick)), poll_minutes=7, max_wait_hours=2.5)
    code, text = _run(listed, skill, ByModel(cfg.data_dir, {}), api, limit=40, route="batch_api")
    assert code == EXIT_OK, text
    assert ("Batch API: resuming 1 open batch; polling every 7 minutes for up to 2.5 hours, the library lock "
            "released meanwhile") in text, text
    assert len(batches.created) == 2


def test_a_batch_dry_run_cuts_the_straight_to_fallback_list_at_the_limit_as_the_run_does(env):
    # Two concepts marked on the run's model and a limit one above the rest of the due: the run sends one of the
    # marked, so the dry run names one, not two, outside the price.
    cfg, z, skill = env
    from zotwise.summaries.run import _plan
    due = _plan(cfg, SummaryOptions())[2]
    conn = connect(cfg.summaries_path)
    for d in due[:2]:
        mark_refused(conn, {d.concept.key: d.concept.canonical}, MAIN, "earlier")
    conn.commit()
    conn.close()
    rest = len(due) - 2
    listed = _with(cfg, (OPUS5, "high"))
    code, text = _run(listed, skill, ByModel(cfg.data_dir, {}), limit=rest + 1, dry_run=True, route="batch_api")
    assert code == EXIT_OK, text
    assert "going straight to the fallback: 1" in text, text
    assert "not in the price above: 1 sent straight to a refusal model" in text, text


def test_with_two_models_a_batch_refused_only_by_the_main_one_stops_at_the_first(env):
    cfg, z, skill = env
    fake = ByModel(cfg.data_dir, {MAIN: (1,)})
    code, text = _run(_with(cfg, (SONNET, "high"), (OPUS5, "high")), skill, fake)
    assert code == EXIT_OK, text
    assert [m for m, e, n in fake.calls] == [MAIN] + [SONNET] * 4
