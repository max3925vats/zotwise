"""`zotwise ask bench paperqa run`, with a fake runner subprocess and fake replies: cost, cap, ledger,
refusals and re-runs, the follow-up, the questions left out, and where the key may and may not go."""

import io
import json
import sys
from datetime import date
from pathlib import Path

import pytest

from bench_fakes import KEY, FakeRunner, answering, library, session
from zotwise.ask.bench import common
from zotwise.ask.bench.ledger import ledger_path
from zotwise.ask.bench.run import Options, run_bench
from zotwise.ask.eval_run import run_dir
from zotwise.discovery.triage import prices

sys.path.insert(0, str(common.BENCH_DIR))
from pqa_bench.job import Rates  # noqa: E402  (the runner's stdlib-only modules, from the bench folder)
from pqa_bench.pricing import usd as runner_usd  # noqa: E402

M55, M5 = "claude-opus-5-5", "claude-opus-5"


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    return library(tmp_path, monkeypatch)


def go(cfg, runner, out=None, key=lambda: KEY, **opts):
    out = out or io.StringIO()
    code = run_bench(cfg, Options(**{"name": "pqa-t", **opts}), out, run=runner, key=key,
                     today=lambda: date(2026, 11, 30))
    return code, out.getvalue()


def record(cfg, name="pqa-t"):
    return json.loads((run_dir(cfg, name) / "run.json").read_text())


@pytest.mark.parametrize("model", sorted(prices.PRICES))
def test_the_runner_prices_a_call_as_prices_py_does(model):
    usage = {"input_tokens": 1234, "output_tokens": 567, "cache_read_input_tokens": 8910,
             "cache_creation_input_tokens": 3000, "cache_creation_1h_input_tokens": 1000}
    assert runner_usd(Rates(**common.rates(model)), usage) == pytest.approx(prices.cost(model, usage, batch=False))


def test_seventeen_and_eighteen_are_never_asked_and_only_17_is_refused(cfg):
    runner = FakeRunner(answering())
    code, _ = go(cfg, runner)
    assert code == 0
    asked = [q for q, _ in runner.asked()]
    assert "Q-seventeen" not in asked and "Q-eighteen" not in asked
    assert record(cfg)["left_out"]["17"].startswith("left out: needs data PaperQA2 does not have")
    code, text = go(cfg, FakeRunner(answering()), name="other", only="17")
    assert code == 1 and "17: left out: needs data PaperQA2 does not have" in text


def test_main_answers_first_then_refused_questions_on_the_fallback_never_a_third_time(cfg):
    def script(q, m):
        if q.startswith("Q-thirteen"):
            return session(m, refuse="answer")          # refused on both models
        if q.startswith("Q-two") and m == M55:
            return session(m, refuse="agent")
        return answering()(q, m)
    runner = FakeRunner(script)
    code, text = go(cfg, runner)
    assert code == 0
    order = runner.asked()
    mains = [x for x in order if x[1] == M55]
    assert order[:len(mains)] == mains                   # every main attempt before any re-run
    assert [q for q, m in order if m == M5] == ["Q-two", "Q-thirteen"]
    rec = {q["id"]: q for q in record(cfg)["questions"]}
    assert rec[13]["outcome"] == "refused on both" and len(rec[13]["attempts"]) == 2
    assert rec[2]["graded"] == M5 and rec[2]["graded_file"] == "2.opus5.md"
    folder = run_dir(cfg, "pqa-t")
    assert (folder / "2.opus5.md").exists() and (folder / "2.json").exists() and not (folder / "2.md").exists()
    assert rec[2]["attempts"][0]["refusal_category"] == "content_filter"


def test_a_quarter_of_summaries_refused_reruns_and_less_does_not(cfg):
    def script(q, m):
        if q.startswith("Q-one"):
            return session(m, answer="a", summaries=8, summary_refused=2 if m == M55 else 0)
        if q.startswith("Q-two"):
            return session(m, answer="b", summaries=5, summary_refused=1)
        return answering()(q, m)
    runner = FakeRunner(script)
    go(cfg, runner)
    assert [q for q, m in runner.asked() if m == M5] == ["Q-one"]
    rec = {q["id"]: q for q in record(cfg)["questions"]}
    assert rec[1]["attempts"][0]["outcome"] == "lost evidence"
    assert rec[1]["attempts"][0]["summary_refusals"] == "2 of 8" and rec[1]["both_shown"] is True
    assert rec[2]["attempts"][0]["summary_refusals"] == "1 of 5" and rec[2]["outcome"] == "ok"


def test_follow_up_carries_the_graded_answer_and_is_skipped_without_one(cfg):
    def script(q, m):
        if q.startswith("Q-six") and m == M55:
            return session(m, refuse="answer")
        return answering()(q, m)
    runner = FakeRunner(script)
    go(cfg, runner)
    nineteen = [c["job"]["question"] for c in runner.calls if "Q-nineteen" in c["job"]["question"]]
    assert len(nineteen) == 1
    assert nineteen[0].startswith("Earlier question: Q-six: compare them\n\nEarlier answer: It binds")
    assert "[Q-six]" in nineteen[0] and nineteen[0].endswith("Follow-up: Q-nineteen: and then?")
    assert runner.asked().index(("Earlier question", M55)) > runner.asked().index(("Q-six", M5))


def test_follow_up_skipped_after_a_failed_question(cfg):
    runner = FakeRunner(lambda q, m: session(m, refuse="answer") if q.startswith("Q-six") else answering()(q, m))
    go(cfg, runner, only="19")
    rec = {q["id"]: q for q in record(cfg)["questions"]}
    assert rec[19]["outcome"] == "skipped" and rec[19]["reason"] == "follows 6, which has no answer"
    assert [q for q, _ in runner.asked()] == ["Q-six", "Q-six"]


def test_mid_question_crossing_stops_the_run_and_marks_the_rest_not_run(cfg):
    runner = FakeRunner(lambda q, m: session(m, answer="x", stopped="cap: $24.10 spent, limit $25.00")
                        if q.startswith("Q-two") else answering()(q, m))
    code, text = go(cfg, runner)
    assert code == 3                                     # a dollar-cap stop, as a usage cap
    rec = {q["id"]: q for q in record(cfg)["questions"]}
    assert rec[2]["outcome"] == "stopped: cap" and rec[6]["outcome"] == "not run"
    assert [q for q, _ in runner.asked()] == ["Q-one", "Q-two"]
    assert runner.calls[0]["job"]["usd_limit"] == pytest.approx(25.0)


def test_a_question_starts_only_with_the_ceiling_left_and_a_rerun_that_does_not_fit_is_listed(tmp_path, monkeypatch):
    cfg = library(tmp_path, monkeypatch, cap=4.0)
    runner = FakeRunner(lambda q, m: session(m, refuse="answer") if q.startswith("Q-one") else answering()(q, m))
    code, text = go(cfg, runner)
    asked = runner.asked()
    # $0.78 after Q1 leaves room for a $3 question under $4; $1.56 after Q2 does not, so the run stops there.
    assert asked == [("Q-one", M55), ("Q-two", M55)]
    run = record(cfg)
    assert run["reruns_not_run"]["ids"] == [1]
    assert ("zotwise ask bench paperqa run --name pqa-t-rerun --only 1 --model claude-opus-5 --summary-model "
            "claude-opus-5 --effort high --fallback-model none") in text
    assert code == 3 and {q["id"]: q["outcome"] for q in run["questions"]}[6] == "not run"


def test_usd_total_lowers_the_cap(cfg):
    go(cfg, FakeRunner(answering()), usd_total=5.0)
    assert record(cfg)["cap_usd"] == 5.0


def test_cost_is_priced_by_zotwise_and_the_ledger_says_once_when_past_the_target(cfg):
    path = ledger_path(cfg)
    path.write_text(json.dumps({"name": "earlier", "usd": 29.5}) + "\n")
    code, text = go(cfg, FakeRunner(answering()))
    assert code == 0
    run = record(cfg)
    per_call = prices.cost(M55, {"input_tokens": 10000, "output_tokens": 1000}, batch=False)
    assert run["totals"]["usd"] == pytest.approx(13 * per_call * 5)    # 5 questions, 13 calls each
    assert "Benchmark spend so far $29.50 of the $30 target, $0.50 left" in text
    assert text.count("past the $30 target") == 1
    lines = [json.loads(x) for x in path.read_text().splitlines()]
    assert lines[-1]["name"] == "pqa-t" and lines[-1]["usd"] == pytest.approx(run["totals"]["usd"])


def test_key_goes_to_the_runner_env_only_and_openai_key_never(cfg):
    runner = FakeRunner(answering())
    go(cfg, runner)
    for c in runner.calls:
        assert c["env"]["ANTHROPIC_API_KEY"] == KEY
        assert "OPENAI_API_KEY" not in c["env"] and KEY not in c["job_text"]
    for path in list(run_dir(cfg, "pqa-t").rglob("*")) + [ledger_path(cfg)]:
        if path.is_file():
            assert KEY not in path.read_text(encoding="utf-8", errors="replace"), path


def test_a_rejected_key_stops_the_run_with_one_line(cfg):
    from bench_fakes import call
    runner = FakeRunner(lambda q, m: session(m, extra_calls=[call("agent", m, error="AuthenticationError: 401")]))
    code, text = go(cfg, runner)
    assert code == 2 and "Anthropic API key rejected" in text and len(runner.calls) == 1
    # The calls before the rejected one were paid for: the ledger records all 13 of them (4 agent, 8 summary and
    # the answer), not $0 and not one call's price; the rejected call itself carries no usage.
    line = json.loads(ledger_path(cfg).read_text().splitlines()[-1])
    per_call = prices.cost(M55, {"input_tokens": 10000, "output_tokens": 1000}, batch=False)
    assert line["name"] == "pqa-t" and line["usd"] == pytest.approx(13 * per_call)


def test_a_key_missing_or_expired_before_the_run_exits_2_as_a_rejected_one_does(cfg):
    import dataclasses
    from zotwise.discovery.triage.apikey import KeyFailure

    def missing():
        raise KeyFailure("no Anthropic API key in the Keychain")
    runner = FakeRunner(answering())
    code, text = go(cfg, runner, key=missing)
    assert code == 2 and "no Anthropic API key" in text and runner.calls == []
    expired = dataclasses.replace(cfg, anthropic_key_expires=date(2026, 1, 1))
    code, text = go(expired, runner, name="pqa-e")
    assert code == 2 and runner.calls == []


def test_refuses_an_existing_name_a_changed_index_and_reads_no_key_in_a_dry_run(cfg):
    def no_key():
        raise AssertionError("the dry run read the Keychain")
    code, text = go(cfg, FakeRunner(answering()), key=no_key, dry_run=True)
    assert code == 0 and "Q19 after Q6 is settled" in text and "pqa_test" in text
    run_dir(cfg, "pqa-t").mkdir(parents=True)
    code, text = go(cfg, FakeRunner(answering()))
    assert code == 1 and "never overwritten" in text
    rec_path = common.index_record_path(cfg)
    rec = json.loads(rec_path.read_text())
    rec_path.write_text(json.dumps({**rec, "settings_hash": "other"}))
    runner = FakeRunner(answering())
    code, text = go(cfg, runner, name="fresh")
    assert code == 1 and "built under other settings" in text and not runner.calls
    assert not Path(run_dir(cfg, "fresh")).exists()
