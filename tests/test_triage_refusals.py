"""Refusals in `discovery triage`: halving on the main model, the fallback
list on either route, Claude Code's own switch counted as a refusal, and refusals never stopping a run."""

import dataclasses
import argparse
import io
import json
import re
import sqlite3

import pytest

from zotwise.config import ConfigError, load_config
from zotwise.discovery.store import store_path
from zotwise.discovery.triage.command import triage_command
from zotwise.discovery.triage.inputs import CANDIDATES_FILE

from test_config import _write as write_config
from ingest_fakes import data_dir_of
from triage_fakes import _real_ids, FakeClient, FakeTriage, Outcome, add_candidates, give_options, make_config, skill, \
    write_hubs

# The defaults: Opus 5, then Sonnet 5.5 for papers it refuses.
MAIN, SONNET = "claude-opus-5", "claude-sonnet-5-5"
# A second fallback model, only for the test of an explicit list longer than the default one.
HAIKU = "claude-haiku-5-5"


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = make_config(tmp_path, triage_model=MAIN, triage_refusal_models=((SONNET, "medium"),))
    write_hubs(cfg)
    give_options(monkeypatch)
    return cfg, skill(tmp_path)


def _triage(cfg, skill_dir, extractor, client=None, route=None, batch=25, run_id="run1"):
    out = io.StringIO()
    args = argparse.Namespace(run_id=run_id, route=route, batch=batch, limit=None)
    code = triage_command(cfg, [], args, out, extractor, (lambda: client) if client else None, skill_dir)
    return code, out.getvalue()


def _models(cfg):
    conn = sqlite3.connect(store_path(cfg.data_dir))
    try:
        return dict(conn.execute("SELECT cand_id, model FROM triage").fetchall())
    finally:
        conn.close()


class Refuses(FakeTriage):
    """A session on model M is refused when its batch holds any candidate in `refuse[M]`; else every verdict.
    `sessions` records (model, cand_ids) per call."""

    def __init__(self, refuse, refused_mode="refused"):
        super().__init__()
        self.refuse, self.refused_mode = refuse, refused_mode
        self.sessions = []

    def __call__(self, argv, cwd, log_path):
        model = argv[argv.index("--model") + 1]
        folder = cwd / re.search(r'^/paper-triage "([^"]+)"', argv[2]).group(1)
        sent = [json.loads(x) for x in (folder / CANDIDATES_FILE).read_text().splitlines()]
        real = _real_ids(data_dir_of(cwd), [r["title"] for r in sent])     # the session is sent aliases
        ids = [real[r["title"]] for r in sent]
        self.sessions.append((model, ids))
        self.model, self.modes = model, None
        self.mode = self.refused_mode if set(ids) & set(self.refuse.get(model, ())) else "ok"
        return super().__call__(argv, cwd, log_path)

    def on(self, model):
        return [ids for m, ids in self.sessions if m == model]


def test_config_refusal_models(tmp_path):
    base = 'vault_root = "v"\ndata_dir = "d"\n'
    cfg = load_config(write_config(tmp_path, base))
    assert cfg.triage_model == MAIN and cfg.triage_effort == "medium"
    assert cfg.triage_refusal_models == ((SONNET, "medium"),)
    assert load_config(write_config(tmp_path, base + "triage_refusal_models = []\n")).triage_refusal_models == ()
    with pytest.raises(ConfigError, match="triage_refusal_models: 'claude-opus-5' is not MODEL:EFFORT"):
        load_config(write_config(tmp_path, base + 'triage_refusal_models = ["claude-opus-5"]\n'))


def test_a_refused_batch_of_8_is_halved_down_to_the_one_refused_paper(env):
    cfg, skill_dir = env
    ids = add_candidates(cfg, 8)
    bad = ids[5]
    fake = Refuses({MAIN: {bad}, SONNET: set()}, refused_mode="hard_refused")
    code, text = _triage(cfg, skill_dir, fake)
    assert code == 0, text
    assert fake.on(MAIN) == [ids, ids[:4], ids[4:], ids[4:6], [ids[4]], [bad], ids[6:]]
    assert fake.on(SONNET) == [[bad]]
    models = _models(cfg)
    assert models == {**{c: MAIN for c in ids if c != bad}, bad: SONNET}
    assert ("Refusals: refused batches 4, splits 3, refused Batch API requests 0; sent to fallback models: "
            "claude-sonnet-5-5:medium 1; still refused 0") in text
    assert "Stopped" not in text


def test_an_explicit_three_model_list_sends_a_refused_fallback_session_whole_to_the_next(env):
    # The default list holds one model; an explicit longer one is walked in order, a refused fallback session
    # going on whole, never split.
    cfg, skill_dir = env
    cfg = type(cfg)(**{**cfg.__dict__, "triage_refusal_models": ((SONNET, "medium"), (HAIKU, "medium"))})
    ids = add_candidates(cfg, 2)
    fake = Refuses({MAIN: set(ids), SONNET: {ids[0]}})
    code, text = _triage(cfg, skill_dir, fake)
    assert code == 0, text
    assert fake.on(MAIN) == [ids, [ids[0]], [ids[1]]]
    assert fake.on(SONNET) == [ids] and fake.on(HAIKU) == [ids]
    assert _models(cfg) == {ids[0]: HAIKU, ids[1]: HAIKU}
    assert "claude-sonnet-5-5:medium 2, claude-haiku-5-5:medium 2; still refused 0" in text


def test_refused_by_every_model_is_listed_as_could_not_triage(env):
    cfg, skill_dir = env
    ids = add_candidates(cfg, 2)
    fake = Refuses({MAIN: {ids[1]}, SONNET: {ids[1]}})
    code, text = _triage(cfg, skill_dir, fake)
    assert code == 0, text
    assert _models(cfg) == {ids[0]: MAIN}
    assert "still refused 1" in text
    assert "Could not triage, under this prompt in all (1, failed twice or refused by every model)" in text
    assert "https://doi.org/10.9/p1): refused by every model" in text
    again = Refuses({})
    _triage(cfg, skill_dir, again, run_id="run2")
    assert again.sessions == []                                     # not due again under this prompt


def test_an_empty_list_turns_the_fallback_off(env):
    cfg, skill_dir = env
    cfg = type(cfg)(**{**cfg.__dict__, "triage_refusal_models": ()})
    ids = add_candidates(cfg, 1)
    fake = Refuses({MAIN: {ids[0]}})
    code, text = _triage(cfg, skill_dir, fake)
    assert code == 0 and fake.on(MAIN) == [ids] and len(fake.sessions) == 1
    assert "sent to fallback models: none; still refused 1" in text and "refused by every model" in text


class ModelClient(FakeClient):
    """The Batch API, refusing a request when its candidate is in `refuse[model]`."""

    def __init__(self, refuse):
        super().__init__(polls_before_end=0)
        self.refuse = refuse
        plain = self.messages.batches.results

        def results(batch_id):
            model = dict(self.created)[batch_id][0]["params"]["model"]
            self.outcomes = {c: Outcome(stop_reason="refusal") for c in self.refuse.get(model, ())}
            return plain(batch_id)
        self.messages.batches.results = results

    def models(self):
        return [(reqs[0]["params"]["model"], sorted(int(r["custom_id"][1:]) for r in reqs)) for _, reqs in self.created]


def test_a_batch_api_refusal_walks_the_list_one_request_per_model(env):
    cfg, skill_dir = env
    ids = add_candidates(cfg, 3)
    client = ModelClient({MAIN: {ids[0], ids[2]}, SONNET: {ids[2]}})
    code, text = _triage(cfg, skill_dir, FakeTriage(), client=client, route="batch_api")
    assert code == 0, text
    assert client.models() == [(MAIN, ids), (SONNET, [ids[0], ids[2]])]
    assert _models(cfg) == {ids[0]: SONNET, ids[1]: MAIN}
    assert ("refused Batch API requests 2; sent to fallback models: claude-sonnet-5-5:medium 2; "
            "still refused 1") in text


def test_a_session_claude_code_would_switch_counts_as_refused_and_goes_through_the_split(env):
    # Claude Code's own switch stays off in triage: even when the transcript shows its fallback model writing
    # every verdict (fallback_ok), the session is refused, halved on the main model, then sent down the list.
    cfg, skill_dir = env
    ids = add_candidates(cfg, 3)
    fake = Refuses({MAIN: {ids[1]}}, refused_mode="fallback_ok")
    code, text = _triage(cfg, skill_dir, fake)
    assert code == 0, text
    assert fake.on(MAIN) == [ids, [ids[0]], ids[1:], [ids[1]], [ids[2]]]
    assert fake.on(SONNET) == [[ids[1]]]
    assert _models(cfg) == {ids[0]: MAIN, ids[1]: SONNET, ids[2]: MAIN}
    assert ("Refusals: refused batches 3, splits 2, refused Batch API requests 0; sent to fallback models: "
            "claude-sonnet-5-5:medium 1; still refused 0") in text
    assert "moved to its fallback model" not in text


def test_refusals_never_trip_the_failure_stop(env):
    cfg, skill_dir = env
    ids = add_candidates(cfg, 5)
    fake = Refuses({MAIN: set(ids)})
    code, text = _triage(cfg, skill_dir, fake, batch=1)
    assert code == 0 and "Stopped" not in text
    assert fake.on(MAIN) == [[c] for c in ids] and fake.on(SONNET) == [[c] for c in ids]    # sessions of --batch
    assert set(_models(cfg).values()) == {SONNET} and len(_models(cfg)) == 5


class Serial(Refuses):
    """Refuses keeps per-call state on itself, so calls from worker threads take turns."""

    def __init__(self, *args, **kwargs):
        import threading
        super().__init__(*args, **kwargs)
        self._turn = threading.Lock()

    def __call__(self, argv, cwd, log_path):
        with self._turn:
            return super().__call__(argv, cwd, log_path)


def test_three_workers_halve_refused_batches_and_store_what_one_does(env):
    # Batches and their halves go through the worker pool; every candidate ends on the same model.
    from zotwise import sessions
    cfg, skill_dir = env
    ids = add_candidates(cfg, 12)
    bad = ids[5]
    sessions.configure(sessions.Settings(workers=3))
    fake = Serial({MAIN: {bad}, SONNET: set()}, refused_mode="hard_refused")
    code, text = _triage(cfg, skill_dir, fake, batch=4)
    assert code == 0, text
    assert _models(cfg) == {**{c: MAIN for c in ids if c != bad}, bad: SONNET}
    assert sorted(sum(fake.on(MAIN)[:3], [])) == sorted(ids) and fake.on(SONNET) == [[bad]]


class FallbackStops(Refuses):
    """The main model refuses every candidate; the fallback model's session ends in `stop` (limit or auth)."""

    def __init__(self, ids, stop):
        super().__init__({MAIN: set(ids)}, refused_mode="hard_refused")
        self.stop = stop

    def __call__(self, argv, cwd, log_path):
        if argv[argv.index("--model") + 1] == SONNET:
            self.model, self.modes, self.mode = SONNET, None, self.stop
            self.sessions.append((SONNET, []))
            return FakeTriage.__call__(self, argv, cwd, log_path)
        return super().__call__(argv, cwd, log_path)


@pytest.mark.parametrize("stop, code", [("limit", 3), ("auth", 2)])
def test_a_refusal_fallback_session_that_stops_exits_with_its_code(env, stop, code):
    # A usage limit in a fallback session is a usage-limit stop (3), a login error a login stop (2): the
    # refused candidates not judged stay due, and a script reading the exit code must not take it as done.
    cfg, skill_dir = env
    ids = add_candidates(cfg, 1)
    got, text = _triage(cfg, skill_dir, FallbackStops(ids, stop))
    assert got == code, text
    assert "in a refusal fallback session" in text and _models(cfg) == {}


def _left_out(cfg, skill_dir):
    """A Batch API run that gives up waiting at once, leaving its batch out; returns (batch id, its requests)."""
    client = FakeClient(polls_before_end=10_000)
    _triage(dataclasses.replace(cfg, api_batch_max_wait_hours=0.0), skill_dir, FakeTriage(), client=client,
            route="batch_api")
    (bid, requests), = client.created
    return bid, requests


@pytest.mark.parametrize("route", ["subscription", "batch_api"])
def test_a_resumed_paid_batch_sends_its_refusals_down_the_list_on_this_runs_route(env, route):
    # The batch still out is collected first (it is paid already); the candidates it refused go to the refusal
    # models on the route this run was given, so a subscription run spends nothing new on the API.
    cfg, skill_dir = env
    ids = add_candidates(cfg, 2)
    bid, requests = _left_out(cfg, skill_dir)
    later = ModelClient({MAIN: {ids[0]}})
    later.created.append((bid, requests))     # the batch the first run sent; a new one would be msgbatch_002
    fake = Refuses({})
    code, text = _triage(cfg, skill_dir, fake, client=later, route=route, run_id="run2")
    assert code == 0, text
    assert f"resuming batch {bid}" in text
    assert _models(cfg) == {ids[0]: SONNET, ids[1]: MAIN}, text
    if route == "subscription":
        assert later.created[1:] == [] and fake.on(SONNET) == [[ids[0]]]
    else:
        assert fake.sessions == [] and [len(reqs) for _, reqs in later.created[1:]] == [1]


class CapAfterMain(Refuses):
    """The main model refuses every candidate, and its session leaves usage over the 5-hour cap."""

    def __call__(self, argv, cwd, log_path):
        code = super().__call__(argv, cwd, log_path)
        from test_usage_caps_runs import usage_log
        usage_log(data_dir_of(cwd), 0.95, 0.2)
        return code


def test_a_refusal_fallback_session_checks_the_caps_before_it_starts(env):
    from zotwise import sessions
    from test_usage_caps_runs import usage_log
    cfg, skill_dir = env
    ids = add_candidates(cfg, 1)
    usage_log(cfg.data_dir, 0.2, 0.2)
    sessions.configure(sessions.settings_for(cfg, "triage"))
    fake = CapAfterMain({MAIN: set(ids)}, refused_mode="hard_refused")
    got, text = _triage(cfg, skill_dir, fake)
    assert fake.on(SONNET) == [], text
    assert got == 3 and "5-hour" in text and _models(cfg) == {}


def _due(cfg, cid, above):
    conn = sqlite3.connect(store_path(cfg.data_dir))
    conn.execute("UPDATE scores SET above_bar = ? WHERE cand_id = ?", (int(above), cid))
    conn.commit()
    conn.close()


class ResumeFallbackStops(Refuses):
    """No main-model session should start; the fallback model's session ends in `stop` (limit or auth)."""

    def __init__(self, stop):
        super().__init__({})
        self.stop = stop

    def __call__(self, argv, cwd, log_path):
        if argv[argv.index("--model") + 1] == SONNET:
            self.model, self.modes, self.mode = SONNET, None, self.stop
            self.sessions.append((SONNET, []))
            return FakeTriage.__call__(self, argv, cwd, log_path)
        return super().__call__(argv, cwd, log_path)


@pytest.mark.parametrize("stop, code", [("limit", 3), ("auth", 2)])
def test_a_resumed_batchs_fallback_that_stops_ends_the_run_before_the_due_papers(env, stop, code):
    # A usage limit or a login failure in the fallback for a resumed batch's refusals is a stop: the papers due
    # now are not sent to sessions that would meet the same limit or login failure.
    cfg, skill_dir = env
    ids = add_candidates(cfg, 3)
    _due(cfg, ids[2], False)                  # the third is due only after the batch went out
    bid, requests = _left_out(cfg, skill_dir)
    _due(cfg, ids[2], True)
    later = ModelClient({MAIN: {ids[0]}})
    later.created.append((bid, requests))
    fake = ResumeFallbackStops(stop)
    got, text = _triage(cfg, skill_dir, fake, client=later, route="subscription", run_id="run2")
    assert got == code, text
    assert fake.on(MAIN) == [] and [m for m, _ in fake.sessions] == [SONNET], text
    assert _models(cfg) == {ids[1]: MAIN}, text
    # The papers left due are counted all the same, so the report does not say "of 0 due".
    assert "of 1 due" in text and "of 0 due" not in text, text


def test_a_resumed_fallback_stop_names_its_model_work_and_counts_every_resumed_batchs_refusals(env):
    # Two batches left out by earlier runs, each with one request the main model refuses. The first batch's
    # refusal goes down the list on this subscription run and meets a usage limit, which ends the walk; the
    # second batch's refusal is still a refused request, so the report counts both. The run's head and start line
    # are written, as on any run that started sessions, so the log names the model, effort and route they ran on.
    cfg, skill_dir = env
    ids = add_candidates(cfg, 2)
    _due(cfg, ids[1], False)
    first = _left_out(cfg, skill_dir)
    _due(cfg, ids[1], True)
    client = FakeClient(polls_before_end=10_000)
    client.created.append(first)
    _triage(dataclasses.replace(cfg, api_batch_max_wait_hours=0.0), skill_dir, FakeTriage(), client=client,
            route="batch_api", run_id="run1b")
    second = client.created[-1]
    assert second[0] != first[0], client.created
    later = ModelClient({MAIN: {ids[0], ids[1]}})
    later.created += [first, second]
    fake = ResumeFallbackStops("limit")
    got, text = _triage(cfg, skill_dir, fake, client=later, route="subscription", run_id="run2")
    assert got == 3, text
    assert "refused Batch API requests 2" in text, text
    assert "Start: model" in text and "route subscription" in text, text
