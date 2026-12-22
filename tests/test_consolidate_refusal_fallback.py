"""Consolidate's opt-in refusal fallback, with fake sessions only. A refused run is followed in
the same invocation by one run on the first listed model, then the next; the parts applied before the refusal are
inputs; the weekly gate advances once; usage is read before a fallback session starts. No test runs claude."""

import contextlib
import dataclasses
import io
import json
from pathlib import Path
from typing import Dict, List

import pytest

from zotwise.config import DEFAULT_CONSOLIDATE_MODEL
from zotwise.consolidate import inputs as inputs_mod
from zotwise.consolidate.inputs import PARTS, build_inputs, read_parts_table
from zotwise.consolidate.run import last_run, run_consolidate
from zotwise.ingest import extract as extract_mod

from consolidate_fakes import FakeConsolidate, library
from test_consolidate_parts_run import ABSORB, BROADER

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
    monkeypatch.setattr(inputs_mod, "VOCABULARY_PER_PART", 3)
    cfg, z, skill = library(tmp_path)
    build_inputs(cfg, tmp_path / "probe", None)
    return cfg, skill, read_parts_table(tmp_path / "probe" / PARTS)


class ByModel:
    """One fake session per call, served as the model asked: `modes[model]` its mode (default ok), `parts[model]` the
    part files it writes."""

    def __init__(self, modes: Dict[str, str], parts: Dict[str, list]):
        self.modes, self.parts = modes, parts
        self.calls: List[tuple] = []
        self.seen: List[Dict[str, str]] = []

    def __call__(self, argv, cwd, log_path):
        model, effort = argv[argv.index("--model") + 1], argv[argv.index("--effort") + 1]
        fake = FakeConsolidate(mode=self.modes.get(model, "ok"), model=model, parts=self.parts.get(model, []))
        self.calls.append((model, effort))
        code = fake(argv, cwd, log_path)
        self.seen += fake.seen
        return code


def _with(cfg, *models):
    return dataclasses.replace(cfg, consolidate_refusal_models=tuple(models))


def _run(cfg, skill, fake, usage=lambda: None, **kw):
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = run_consolidate(cfg, extractor=fake, out=out, skill_dir=skill, verbose=True, usage=usage, **kw)
    return code, out.getvalue() + err.getvalue()   # as a terminal shows them, 2>&1


def _lines(cfg):
    return [x for x in (json.loads(y) for y in (cfg.data_dir / "run_log.jsonl").read_text().splitlines())
            if x["type"] == "consolidate"]


def test_empty_list_is_todays_behaviour(env):
    cfg, skill, names = env
    fake = ByModel({MAIN: "refused"}, {MAIN: [(names[0], ABSORB)]})
    code, text = _run(cfg, skill, fake)
    assert code == 1 and fake.calls == [(MAIN, "high")]
    assert "refusal fallback" not in text and "Refusal fallback:" not in text
    assert last_run(cfg) is not None and len(_lines(cfg)) == 1 and "refusal_fallback" not in _lines(cfg)[0]


def test_a_refused_run_is_followed_by_one_run_on_the_fallback_model(env):
    cfg, skill, names = env
    fake = ByModel({MAIN: "refused"}, {MAIN: [(names[0], ABSORB)], OPUS5: [(names[0], BROADER)]})
    code, text = _run(_with(cfg, (OPUS5, "high")), skill, fake)
    assert code == 0, text
    assert fake.calls == [(MAIN, "high"), (OPUS5, "high")]
    main, fb = _lines(cfg)
    assert main["outcome"] == "refused" and fb["outcome"] == "ok" and fb["model"] == OPUS5
    assert fb["run_id"] == f"{main['run_id']}-fallback1" and fb["fallback_of"] == main["run_id"]
    assert fb["refusal_fallback"] == [{"model": "claude-opus-5:high", "sent": 1, "ok": 1, "refused": 0}]
    # The part applied before the refusal is an input of the fallback run, as of any later run.
    assert "salt expulsion" not in fake.seen[0]["decisions.yaml"]
    assert "salt expulsion" in fake.seen[1]["decisions.yaml"]
    assert "Refusal fallback: sent 1 to claude-opus-5:high, 1 ok, 0 still refused" in text


def test_refused_on_every_model_runs_each_once_and_the_gate_advances_once(env):
    cfg, skill, names = env
    fake = ByModel({MAIN: "refused", OPUS5: "refused", SONNET: "refused"}, {})
    code, text = _run(_with(cfg, (OPUS5, "high"), (SONNET, "medium")), skill, fake)
    assert code == 1 and fake.calls == [(MAIN, "high"), (OPUS5, "high"), (SONNET, "medium")]
    assert [x["outcome"] for x in _lines(cfg)] == ["refused"] * 3
    # One gate, from the invocation's start: not later than the first fallback run's start.
    gate = last_run(cfg)
    assert gate is not None and gate.replace(microsecond=0).isoformat() <= \
        _lines(cfg)[1]["started"].replace("Z", "+00:00")


def test_the_usage_caps_keep_the_fallback_from_starting(env):
    cfg, skill, names = env
    fake = ByModel({MAIN: "refused"}, {})
    readings = iter([None, "usage threshold: weekly 81%"])     # the main session starts, the fallback does not
    code, text = _run(_with(cfg, (OPUS5, "high")), skill, fake, usage=lambda: next(readings))
    assert code == 3 and fake.calls == [(MAIN, "high")]
    assert "Refusal fallback: no run on claude-opus-5:high: usage threshold: weekly 81%" in text
    assert last_run(cfg) is not None                     # advanced for the refusal, as today


def test_the_usage_caps_keep_the_main_session_from_starting(env):
    # The main session checks [usage.consolidate] too; the weekly gate is left for the next run.
    cfg, skill, names = env
    fake = ByModel({MAIN: "ok"}, {})
    code, text = _run(cfg, skill, fake, usage=lambda: "usage threshold: weekly 81%")
    assert code == 3 and fake.calls == []
    assert "Stopped: usage threshold: weekly 81%" in text
    assert last_run(cfg) is None


def test_the_real_consolidate_cap_in_config_keeps_the_main_session_from_starting(env):
    # No injected reading: the rule built from `[usage.consolidate]` reads the usage log, as a hand run does.
    from pathlib import Path
    from zotwise.usage_caps import parse_usage
    from test_usage_caps_runs import usage_log
    cfg, skill, names = env
    cfg = dataclasses.replace(cfg, usage=parse_usage({"usage": {"consolidate": {"weekly_max": 40}}}, Path("c.toml")))
    usage_log(cfg.data_dir, 0.2, 0.45)
    fake = ByModel({MAIN: "ok"}, {})
    code, text = _run(cfg, skill, fake, usage=None)      # None: the run builds its own rule from the config
    assert code == 3 and fake.calls == [], text
    assert "weekly 45% >= 40%" in text
    assert last_run(cfg) is None


def test_a_usage_limit_in_the_fallback_run_stops_as_today(env):
    cfg, skill, names = env
    fake = ByModel({MAIN: "refused", OPUS5: "limit"}, {})
    code, text = _run(_with(cfg, (OPUS5, "high"), (SONNET, "medium")), skill, fake)
    assert code == 3 and fake.calls == [(MAIN, "high"), (OPUS5, "high")]


def test_no_fallback_and_an_ok_run_start_nothing(env):
    cfg, skill, names = env
    fake = ByModel({MAIN: "refused"}, {})
    code, text = _run(_with(cfg, (OPUS5, "high")), skill, fake, no_fallback=True)
    assert fake.calls == [(MAIN, "high")] and "refusal fallback" not in text
    fake = ByModel({}, {MAIN: [(names[0], ABSORB)]})
    code, text = _run(_with(cfg, (OPUS5, "high")), skill, fake)
    assert code == 0 and fake.calls == [(MAIN, "high")] and "refusal fallback: claude-opus-5:high" in text


def test_a_cap_before_the_main_session_still_writes_the_run_line(env):
    # A cap stop ends the run as a usage limit does, and a usage limit leaves a run log line: the weekly note and
    # the app read the run's outcome from it, so a run stopped before its session must not read as never run.
    cfg, skill, names = env
    code, text = _run(cfg, skill, ByModel({MAIN: "ok"}, {}), usage=lambda: "usage threshold: weekly 81%")
    assert code == 3
    [line] = _lines(cfg)
    assert line["outcome"] == "usage_limit" and line["reason"] == "usage threshold: weekly 81%"
    assert line["model"] == MAIN and line["applied"] == 0 and line["pending"] == [] and line["served"] == []
    assert line["started"] <= line["ended"]


def test_with_two_models_a_run_refused_only_by_the_main_one_stops_at_the_first(env):
    cfg, skill, names = env
    fake = ByModel({MAIN: "refused"}, {SONNET: [(names[0], BROADER)]})
    code, text = _run(_with(cfg, (SONNET, "high"), (OPUS5, "high")), skill, fake)
    assert code == 0, text
    assert fake.calls == [(MAIN, "high"), (SONNET, "high")]
