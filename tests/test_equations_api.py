"""Equations fill on the Batch API route with a fake client: one request per paper, the page
images attached, ok, refused, a malformed reply, the cap, an open batch resumed, a paper split, and the fallback."""

import io
import itertools
import json
import sqlite3

import pytest

from zotwise.batch_api import ApiRun
from zotwise.equations import inputs as inputs_mod
from zotwise.equations.run import EXIT_OK, FillOptions, run_fill
from zotwise.equations.store import read_current, read_refused
from zotwise.ingest import extract as extract_mod

from equations_fakes import FakeRenderer, FakeTranscribe, add_item, dump, environment, equation, good, rows, \
    write_record
from skill_api_fakes import FakeSkillClient


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path):
    cfg, skill = environment(tmp_path)
    write_record(cfg, "AAAA0001", [equation("(1)"), equation("(2)", "x = 1"), equation("(3)", page=4)])
    write_record(cfg, "BBBB0002", [equation(None)])
    for key in ("AAAA0001", "BBBB0002"):
        add_item(cfg, key)
    return cfg, skill


def make(folder):
    return dump([good(r) for r in rows(folder)])


def _api(client, cap=50.0):
    tick = itertools.count(step=3600)
    return ApiRun(cap=cap, max_wait_hours=6, client=client, sleep=lambda s: None, clock=lambda: float(next(tick)))


def _run(cfg, skill, api, fake=None, **opts):
    out = io.StringIO()
    opts.setdefault("no_render", True)
    code = run_fill(cfg, FillOptions(**opts), extractor=fake or FakeTranscribe(data_dir=cfg.data_dir), out=out,
                    skill_dir=skill, verbose=True, renderer=FakeRenderer(), api=api)
    return code, out.getvalue()


def _line(cfg):
    return [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()
            if json.loads(x)["type"] == "equations"][-1]


def test_one_request_per_paper_with_its_page_images(env):
    cfg, skill = env
    client = FakeSkillClient(make, cfg.equations_model)
    code, text = _run(cfg, skill, _api(client), route="batch_api")
    assert code == EXIT_OK, text
    sent = {r["custom_id"]: r["params"] for r in client.sent()}
    assert sorted(sent) == ["AAAA0001_1", "BBBB0002_1"]
    kinds = [b["type"] for b in sent["AAAA0001_1"]["messages"][0]["content"]]
    assert kinds.count("image") == 2 and kinds[-1] == "text"           # pages 3 and 4, then the invocation
    assert sorted(read_current(cfg.equations_path).rows) == [("AAAA0001", 1), ("AAAA0001", 3), ("BBBB0002", 1)]
    conn = sqlite3.connect(cfg.equations_path)
    assert {r[0] for r in conn.execute("SELECT route FROM fills")} == {"batch_api"}
    conn.close()
    line = _line(cfg)
    assert line["route"] == "batch_api" and line["equations_ok"] == 3 and line["usd_spent"] > 0


def test_a_refusal_marks_only_its_paper_and_a_malformed_reply_fails(env):
    cfg, skill = env

    def behaviour(folder):
        return "refusal" if rows(folder)[0][0].startswith("AAAA") else "malformed"

    code, text = _run(cfg, skill, _api(FakeSkillClient(make, cfg.equations_model, behaviour)), route="batch_api")
    assert code == EXIT_OK, text
    assert {m.item_key for m in read_refused(cfg.equations_path)} == {"AAAA0001"}
    assert read_current(cfg.equations_path).rows == {}
    assert any("no fenced block" in f for f in _line(cfg)["failed"])


def test_over_the_cap_nothing_is_sent(env):
    cfg, skill = env
    client = FakeSkillClient(make, cfg.equations_model)
    code, text = _run(cfg, skill, _api(client), route="batch_api", usd_total=0.0001)
    assert code == EXIT_OK and client.sent() == [] and sorted(_line(cfg)["over_cap"]) == ["AAAA0001_1", "BBBB0002_1"]


def test_an_open_batch_waits_and_the_next_run_collects_it(env):
    cfg, skill = env
    client = FakeSkillClient(make, cfg.equations_model, status=["in_progress"])
    code, text = _run(cfg, skill, _api(client), route="batch_api")
    assert code == EXIT_OK and _line(cfg)["batches_open"] == ["msgbatch_1"]
    fake = FakeTranscribe(data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, _api(client), fake)              # a subscription run meanwhile: nothing due
    assert code == EXIT_OK, text
    assert fake.calls == [] and "In an open Batch API batch" in text
    assert "0 equations brought in" in text and len(client.messages.batches.created) == 1
    client.messages.batches.status = ["ended"]
    code, text = _run(cfg, skill, _api(client), route="batch_api")
    assert code == EXIT_OK and len(client.messages.batches.created) == 1
    assert len(read_current(cfg.equations_path).rows) == 3


def test_a_subscription_run_collects_an_ended_fallback_batch_at_start_without_a_new_request(env):
    cfg, skill = env
    cfg = cfg.__class__(**{**cfg.__dict__, "equations_fallback": "batch_api"})
    # A usage limit sent the run to the Batch API, and the batch outlived the run's wait.
    client = FakeSkillClient(make, cfg.equations_model, status=["in_progress"])
    code, text = _run(cfg, skill, _api(client), FakeTranscribe(mode="limit", data_dir=cfg.data_dir))
    assert code == EXIT_OK, text
    assert _line(cfg)["batches_open"] == ["msgbatch_1"] and read_current(cfg.equations_path).rows == {}
    client.messages.batches.status = ["ended"]
    fake = FakeTranscribe(data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, _api(client), fake)              # the plain subscription run, no --route
    assert code == EXIT_OK, text
    # Collected and stored at the start: no new submit, and nothing left due for a session.
    assert len(client.messages.batches.created) == 1 and fake.calls == []
    assert len(read_current(cfg.equations_path).rows) == 3
    assert "3 equations brought in" in text and "In an open Batch API batch" not in text
    line = _line(cfg)
    assert line["collected"] == 3 and line["equations_ok"] == 3 and line["batches_open"] == []
    from zotwise.equations.api_route import open_ids
    assert open_ids(cfg.data_dir) == set()


def test_a_subscription_run_with_no_open_batch_never_reaches_the_api(env, monkeypatch):
    cfg, skill = env
    from zotwise.discovery.triage import batch as triage_batch

    def no_key(*args, **kwargs):
        raise AssertionError("a run with no open batch read the Keychain key")

    monkeypatch.setattr(triage_batch, "default_client", no_key)
    fake = FakeTranscribe(data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, None, fake)                       # the real Batch API handle, no client given
    assert code == EXIT_OK, text
    assert fake.calls and "brought in" not in text


def test_a_subscription_run_whose_key_fails_leaves_the_batch_open_and_runs_its_sessions(env):
    from datetime import date
    cfg, skill = env
    client = FakeSkillClient(make, cfg.equations_model, status=["in_progress"])
    code, text = _run(cfg, skill, _api(client), route="batch_api")
    assert code == EXIT_OK and _line(cfg)["batches_open"] == ["msgbatch_1"]
    client.messages.batches.status = ["ended"]
    expired = ApiRun(cap=50.0, max_wait_hours=6, client=client, sleep=lambda s: None, clock=lambda: 0.0,
                     today=date(2026, 12, 2), expires=date(2026, 12, 1))
    code, text = _run(cfg, skill, expired, FakeTranscribe(data_dir=cfg.data_dir))
    # The key is a Batch API matter: the subscription run goes on, and the batch waits for a run that can reach it.
    assert code == EXIT_OK, text
    assert "not collected" in text and "Stopped" not in text
    from zotwise.equations.api_route import open_ids
    assert open_ids(cfg.data_dir) and read_current(cfg.equations_path).rows == {}


def test_a_paper_past_one_requests_limits_is_split_and_said(env, monkeypatch):
    cfg, skill = env
    monkeypatch.setattr(inputs_mod, "MAX_PAGES", 1)
    client = FakeSkillClient(make, cfg.equations_model)
    code, text = _run(cfg, skill, _api(client), route="batch_api")
    assert code == EXIT_OK, text
    assert sorted(r["custom_id"] for r in client.sent()) == ["AAAA0001_1", "AAAA0001_2", "BBBB0002_1"]
    assert "AAAA0001: 2 equations in 2 requests" in text and _line(cfg)["split_papers"]


def test_the_fallback_sends_what_a_usage_limit_left(env):
    cfg, skill = env
    cfg = cfg.__class__(**{**cfg.__dict__, "equations_fallback": "batch_api"})
    client = FakeSkillClient(make, cfg.equations_model)
    code, text = _run(cfg, skill, _api(client), FakeTranscribe(mode="limit", data_dir=cfg.data_dir))
    assert code == EXIT_OK, text
    assert "go to the Batch API (equations_fallback)" in text and _line(cfg)["fell_back"] == 3
    assert len(read_current(cfg.equations_path).rows) == 3


def test_a_usage_fallback_adds_its_requests_to_the_sessions_counts(env, monkeypatch):
    cfg, skill = env
    monkeypatch.setattr(inputs_mod, "MAX_PAGES", 1)
    cfg = cfg.__class__(**{**cfg.__dict__, "equations_fallback": "batch_api"})
    client = FakeSkillClient(make, cfg.equations_model)
    fake = FakeTranscribe(modes=["ok", "limit"], data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, _api(client), fake)
    assert code == EXIT_OK, text
    line = _line(cfg)
    # The session stored before the limit and every request after it count; the ones planned but never started
    # before the limit do not, so every one that ran came back ok.
    # The fallback sent something: with nothing sent the equality would hold as 1 == 1.
    assert client.sent() and line["batches_ok"] == 1 + len(client.sent()) == line["batches"]


def test_a_usage_cap_never_falls_back_to_the_batch_api(env):
    from test_usage_caps_runs import usage_log
    cfg, skill = env
    cfg = cfg.__class__(**{**cfg.__dict__, "equations_fallback": "batch_api"})
    usage_log(cfg.data_dir, 0.95, 0.1)
    client = FakeSkillClient(make, cfg.equations_model)
    code, text = _run(cfg, skill, _api(client), FakeTranscribe(data_dir=cfg.data_dir))
    assert code == 3, text
    assert client.sent() == [] and "equations_fallback" not in text


def _open_batch(cfg, skill):
    client = FakeSkillClient(make, cfg.equations_model, status=["in_progress"])
    code, text = _run(cfg, skill, _api(client), route="batch_api")
    assert code == EXIT_OK and _line(cfg)["batches_open"] == ["msgbatch_1"], text
    return client


def test_status_due_leaves_out_equations_in_an_open_batch(env):
    from zotwise.equations.command import run_status
    cfg, skill = env
    _open_batch(cfg, skill)
    out = io.StringIO()
    assert run_status(cfg, out) == 0
    text = out.getvalue()
    assert f"Due on {cfg.equations_model}: 0" in text
    assert "In an open Batch API batch: 3" in text


@pytest.mark.parametrize("dry", [False, True])
def test_the_plan_line_claims_no_limit_cut_for_equations_in_an_open_batch(env, dry):
    cfg, skill = env
    client = _open_batch(cfg, skill)
    fake = FakeTranscribe(data_dir=cfg.data_dir)
    # The batch is still running: a real run looks at it once, at the start, and leaves it open.
    code, text = _run(cfg, skill, _api(client), fake, dry_run=dry)
    assert code == EXIT_OK and fake.calls == []
    assert "--limit" not in text and "due: 0" in text
    assert "In an open Batch API batch, collected when it ends: 3 equations" in text


def test_a_page_that_failed_is_not_sent_again_on_the_usage_fallback(env):
    cfg, skill = env
    cfg = cfg.__class__(**{**cfg.__dict__, "equations_fallback": "batch_api"})
    renderer = FakeRenderer(fail=[4])
    client = FakeSkillClient(make, cfg.equations_model)
    out = io.StringIO()
    code = run_fill(cfg, FillOptions(no_render=True), extractor=FakeTranscribe(mode="limit", data_dir=cfg.data_dir),
                    out=out, skill_dir=skill, verbose=True, renderer=renderer, api=_api(client))
    assert code == EXIT_OK, out.getvalue()
    assert sum(1 for c in renderer.calls if c[1] == 4) == 1          # rendered once, not again on the fallback
    line = _line(cfg)
    assert len(line["page_failed"]) == 1 and line["fell_back"] == 2


def test_the_batch_dry_run_prices_without_rendering_a_page(env, monkeypatch):
    from zotwise.equations import run as run_mod

    def no_render(*args, **kwargs):
        raise AssertionError("the dry run rendered a page")

    monkeypatch.setattr(run_mod, "pdftoppm_renderer", lambda *a, **k: no_render)
    cfg, skill = env
    code, text = _run(cfg, skill, None, dry_run=True, route="batch_api")
    assert code == EXIT_OK, text
    assert "Route: batch_api; 2 requests (one per paper)" in text


def test_the_dry_estimate_is_never_below_what_the_run_prices(env, tmp_path):
    from types import SimpleNamespace
    from zotwise.equations import api_route
    from zotwise.equations.due import plan
    cfg, skill = env
    groups, _ = api_route.pieces(plan(cfg, cfg.equations_model).due)
    runner = SimpleNamespace(cfg=cfg, skill_dir=skill, render=FakeRenderer(), run_id="r",
                             totals=SimpleNamespace(page_failed=[]))
    real, _ = api_route.requests_for(runner, groups, tmp_path / "real")
    dry, left = api_route.estimated_requests(cfg, groups, skill)
    assert not left and [r.custom_id for r in dry] == [r.custom_id for r in real]
    for d, r in zip(dry, real):
        assert d.expected_usd >= r.expected_usd and d.ceiling_usd >= r.ceiling_usd


# What the API charged for one rendered letter page at 150 dpi on the configured models, measured; a page image priced
# below it makes the run's estimate low.
MEASURED_PAGE_IMAGE_TOKENS = 2714


def test_a_page_image_is_priced_at_least_at_its_measured_cost_in_the_run_and_the_dry_run():
    from zotwise import skill_api
    from zotwise.equations import api_route
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}
    run_tokens = skill_api.size([{"type": "text", "text": ""}], [image]).input_tokens
    assert run_tokens >= MEASURED_PAGE_IMAGE_TOKENS
    assert api_route.IMAGE_TOKENS is skill_api.IMAGE_TOKENS
    assert not hasattr(api_route, "PAGE_IMAGE_TOKENS")


def test_the_run_and_the_dry_run_fit_the_same_requests_under_any_cap(env, tmp_path):
    from types import SimpleNamespace
    from zotwise.batch_api import fit
    from zotwise.equations import api_route
    from zotwise.equations.due import plan
    cfg, skill = env
    groups, _ = api_route.pieces(plan(cfg, cfg.equations_model).due)
    runner = SimpleNamespace(cfg=cfg, skill_dir=skill, render=FakeRenderer(), run_id="r",
                             totals=SimpleNamespace(page_failed=[]))
    real, _ = api_route.requests_for(runner, groups, tmp_path / "real")
    dry, _ = api_route.estimated_requests(cfg, groups, skill)
    for d, r in zip(dry, real):
        assert d.ceiling_usd == pytest.approx(r.ceiling_usd, rel=1e-3)
    edges = sorted({sum(x.ceiling_usd for x in side[:n]) for side in (real, dry) for n in range(1, len(real) + 1)})
    for cap in [e * f for e in edges for f in (0.9995, 1.0005)]:
        assert [x.custom_id for x in fit(dry, cap)[0]] == [x.custom_id for x in fit(real, cap)[0]], cap


def test_a_batch_dry_run_with_no_skill_says_what_the_run_would(env, tmp_path):
    """The run refuses a skill folder without SKILL.md: its dry run gives the same line and exit 1, no traceback."""
    cfg, skill = env
    empty = tmp_path / "no-skill"
    empty.mkdir()
    code, text = _run(cfg, empty, None, dry_run=True, route="batch_api")
    real, said = _run(cfg, empty, None, route="batch_api")
    assert code == real == 1 and "no SKILL.md" in text and "Traceback" not in text
    assert said.strip().splitlines()[0] in text
