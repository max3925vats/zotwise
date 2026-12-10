"""`zotwise ask eval` usage thresholds (--five-hour-max, --weekly-max, ask_five_hour_max,
ask_weekly_max), and the follow-up under several workers. A fake `claude`: no session starts."""

import io
import json
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from ask_eval_fakes import MODEL, FakeClaude, Script, questions_yaml, skill_folder
from ask_fakes import build
from zotwise.ask import eval_run
from zotwise.ask.eval_command import ask_main
from zotwise.ask.eval_run import Options, run_dir, run_eval, session_settings
from zotwise.config import ConfigError, load_config
from zotwise.usage_caps import caps_for, parse_usage

# The questions and scripts of the main eval tests, so both files ask the same four questions.
from test_ask_eval_run import MONDAY, QUESTIONS, _record, _scripts


@pytest.fixture(autouse=True)
def no_git(monkeypatch):
    monkeypatch.setattr("zotwise.ask.eval_run.skill_commit", lambda folder: "94fce3b")


@pytest.fixture
def cfg(tmp_path):
    return replace(build(tmp_path), ask_eval_file=questions_yaml(tmp_path / "q.yaml", QUESTIONS),
                   ask_skill_dir=skill_folder(tmp_path / "skills"), model=MODEL, effort="high")


def _usage(cfg, five: float, week: float) -> None:
    """A session log holding one usage reading (utilization as a fraction), as a real session writes it."""
    resets = time.time() + 3600
    (cfg.data_dir / "logs").mkdir(parents=True, exist_ok=True)
    (cfg.data_dir / "logs" / "usage.log").write_text(json.dumps({"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "unifiedWindows": {"five_hour": {"utilization": five, "resetsAt": resets},
                                                "seven_day": {"utilization": week, "resetsAt": resets}}}}) + "\n")


def _run(cfg, fake, name="t1", **opts):
    out = io.StringIO()
    code = run_eval(cfg, Options(name=name, **opts), out, extractor=fake, now=lambda: MONDAY, verbose=False)
    return code, out.getvalue()


def test_both_options_reach_the_settings_and_the_start_line(cfg, monkeypatch):
    seen = []
    real = eval_run.sessions.configure
    monkeypatch.setattr(eval_run.sessions, "configure", lambda s: (seen.append(s), real(s)))
    code, text = _run(cfg, FakeClaude(_scripts(cfg)), workers=4, five_hour_max=95, weekly_max=96)
    assert code == 0, text
    assert seen[0].workers == 4 and seen[0].thresholds is not None
    assert (seen[0].thresholds.five_hour_max, seen[0].thresholds.weekly_max) == (95, 96)
    # The start line shows the values; run.json keeps where each came from.
    assert "route subscription, 4 workers; caps 5-hour 95%, weekly 96%" in text
    data, _ = _record(cfg)
    assert data["sessions"] == "workers 4, five-hour max 95% (--five-hour-max), weekly max 96% (--weekly-max)"


@pytest.mark.parametrize("flag", ["--five-hour-max", "--weekly-max"])
@pytest.mark.parametrize("value", ["120", "-1", "lots"])
def test_a_percent_out_of_range_is_refused(flag, value, capsys):
    with pytest.raises(SystemExit) as exc:
        ask_main(["eval", "--name", "x", flag, value])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert flag in err and ("from 0 to 100" in err or "invalid" in err)


def test_one_worker_with_a_weekly_max_checks_usage_and_names_what_stopped_it(cfg):
    _usage(cfg, 0.2, 0.97)
    fake = FakeClaude(_scripts(cfg))
    code, text = _run(cfg, fake, workers=1, weekly_max=95)
    assert code == 2 and not fake.calls
    assert "1 worker; caps 5-hour 90%, weekly 95%" in text
    data, qs = _record(cfg)
    # The reason names the threshold that stopped the run and the percent read, in run.json and the report.
    assert "weekly 97% >= 95%" in data["stopped"]
    assert all(q["outcome"] in ("not_run", "skipped") for q in qs.values())
    assert "weekly 97% >= 95%" in qs[1]["reason"]
    assert "weekly 97% >= 95%" in (run_dir(cfg, "t1") / "report.md").read_text()


def test_one_worker_with_no_option_checks_the_caps_and_100_turns_it_off(cfg):
    # Every run checks its task's caps, one worker too; --five-hour-max 100 --weekly-max 100 is off.
    _usage(cfg, 0.99, 0.99)
    fake = FakeClaude(_scripts(cfg))
    code, text = _run(cfg, fake, workers=1)
    assert code == 2 and not fake.calls
    assert "1 worker; caps 5-hour 90%, weekly 60%" in text
    code, text = _run(cfg, fake, name="t2", workers=1, five_hour_max=100, weekly_max=100)
    assert code == 0 and len(fake.calls) == 4
    assert "1 worker; usage caps off" in text


def test_several_workers_with_no_threshold_check_the_built_in_ones(cfg):
    _, line = session_settings(cfg, Options(name="x", workers=4))
    assert line == "workers 4, five-hour max 90% (built-in), weekly max 60% (built-in)"


def test_the_config_keys_are_used_when_no_option_is_given_and_lose_to_one(cfg):
    keyed = replace(cfg, usage=parse_usage({"ask_five_hour_max": 93, "ask_weekly_max": 95}, Path("c.toml")))
    _, line = session_settings(keyed, Options(name="x", workers=1))
    assert line == "workers 1, five-hour max 93% (ask_five_hour_max), weekly max 95% (ask_weekly_max)"
    _, line = session_settings(keyed, Options(name="x", workers=1, weekly_max=99))
    assert line == "workers 1, five-hour max 93% (ask_five_hour_max), weekly max 99% (--weekly-max)"
    _usage(cfg, 0.2, 0.97)
    code, text = _run(keyed, FakeClaude(_scripts(cfg)), name="k1", workers=1)
    assert code == 2 and "weekly 97% >= 95%" in text
    fake = FakeClaude(_scripts(cfg))
    code, _ = _run(keyed, fake, name="k2", workers=1, weekly_max=99)
    assert code == 0 and len(fake.calls) == 4


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text('vault_root = "v"\ndata_dir = "d"\n' + text, encoding="utf-8")
    return path


def test_the_config_keys_are_empty_by_default_and_checked_as_percents(tmp_path):
    # The two keys now stand in for [usage.ask_eval]; empty is still "not set".
    cfg = load_config(_write(tmp_path, ""))
    assert caps_for(cfg, "ask_eval").weekly_source == "built-in"
    cfg = load_config(_write(tmp_path, 'ask_five_hour_max = ""\nask_weekly_max = 95\n'))
    caps = caps_for(cfg, "ask_eval")
    assert caps.five_hour_source == "built-in" and (caps.weekly_max, caps.weekly_source) == (95.0, "ask_weekly_max")
    with pytest.raises(ConfigError, match="ask_weekly_max must be a percent from 0 to 100"):
        load_config(_write(tmp_path, "ask_weekly_max = 120\n"))


class SlowFake(FakeClaude):
    """FakeClaude whose sessions run at once in threads; each question takes its own time, and the run's answers
    folder is looked at when the follow-up starts."""

    def __init__(self, scripts, seconds, folder: Path) -> None:
        super().__init__(scripts)
        self.seconds, self.folder = seconds, folder
        self.lock = threading.Lock()
        self.stored_before_follow_up = None

    def __call__(self, argv, cwd, log):
        question = argv[2]
        if question.startswith("Q-three"):
            self.stored_before_follow_up = (self.folder / "2.md").is_file()
        time.sleep(next((s for k, s in self.seconds.items() if question.startswith(k)), 0))
        with self.lock:
            return super().__call__(argv, cwd, log)


def test_a_follow_up_under_three_workers_waits_for_its_stored_answer_and_resumes_its_session(cfg):
    fake = SlowFake(_scripts(cfg), {"Q-two": 0.3, "Q-one": 0.05, "Q-four": 0.05}, run_dir(cfg, "t1"))
    code, text = _run(cfg, fake, workers=3)
    assert code == 0, text
    order = fake.question_order()
    assert order[-1].startswith("Q-three") and len(order) == 4
    assert fake.stored_before_follow_up is True
    three = next(argv for argv, _ in fake.calls if argv[2].startswith("Q-three"))
    assert three[three.index("--resume") + 1] == "s2"
    _, qs = _record(cfg)
    assert qs[3]["outcome"] == "ok" and qs[3]["resumed"] == "s2"


def test_a_follow_up_under_three_workers_is_skipped_when_its_question_is_refused(cfg):
    scripts = _scripts(cfg, **{"Q-two": Script("s2").refused()})
    fake = SlowFake(scripts, {"Q-two": 0.2}, run_dir(cfg, "t1"))
    code, _ = _run(cfg, fake, workers=3)
    _, qs = _record(cfg)
    assert code == 0 and qs[2]["outcome"] == "refused"
    assert qs[3]["outcome"] == "skipped" and "follows 2" in qs[3]["reason"]
    assert not any(q.startswith("Q-three") for q in fake.question_order())
