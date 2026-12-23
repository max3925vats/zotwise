"""`zotwise ask eval`, run with a fake `claude` (no session starts)."""

import io
import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from ask_eval_fakes import MODEL, FakeClaude, Script, cite_of, questions_yaml, skill_folder
from ask_fakes import A, B, build
from zotwise.ask.eval_run import Options, run_dir, run_eval
from zotwise.lock import LIBRARY, lock_path


QUESTIONS = """\
  - id: 1
    type: value
    question: "Q-one: what binds?"
    must_cite: [[AAAA1111]]
  - id: 2
    type: lineage
    question: "Q-two: how did it develop?"
    must_cite: [[BBBB2222]]
  - id: 3
    type: follow_up
    follows: 2
    question: "Q-three: of those, which?"
    must_cite: [[AAAA1111]]
  - id: 4
    type: gap
    question: "Q-four: anything missing?"
    design_only: true
"""


@pytest.fixture(autouse=True)
def no_git(monkeypatch):
    # Tests start no process: the skill folder's commit is read with git in a real run.
    monkeypatch.setattr("zotwise.ask.eval_run.skill_commit", lambda folder: "94fce3b")


@pytest.fixture
def cfg(tmp_path):
    base = build(tmp_path)
    return replace(base, ask_eval_file=questions_yaml(tmp_path / "q.yaml", QUESTIONS),
                   ask_skill_dir=skill_folder(tmp_path / "skills"), model=MODEL, effort="high")


def _ok(cfg, session, key):
    c = cite_of(cfg, key)
    return (Script(session).skill().tool("paper", {"item_key": key}, {"cite": c, "markdown": "..."})
            .answer(f"It binds {c}.\n\n*Trace: read 1 note.*"))


def _scripts(cfg, **over):
    scripts = {"Q-one": _ok(cfg, "s1", A), "Q-two": _ok(cfg, "s2", B), "Q-three": _ok(cfg, "s2", A),
               "Q-four": _ok(cfg, "s4", A)}
    scripts.update(over)
    return scripts


def _run(cfg, fake, name="t1", **opts):
    out = io.StringIO()
    code = run_eval(cfg, Options(name=name, **opts), out, extractor=fake, verbose=False)
    return code, out.getvalue()


def _record(cfg, name="t1"):
    data = json.loads((run_dir(cfg, name) / "run.json").read_text())
    return data, {q["id"]: q for q in data["questions"]}


def test_a_run_asks_every_question_and_keeps_answers_streams_and_run_json(cfg):
    fake = FakeClaude(_scripts(cfg))
    code, text = _run(cfg, fake)
    assert code == 0, text
    folder = run_dir(cfg, "t1")
    for qid in (1, 2, 3, 4):
        assert (folder / f"{qid}.jsonl").is_file() and (folder / f"{qid}.md").is_file()
    assert (folder / "report.md").is_file() and (folder / "questions.yaml").is_file()
    data, qs = _record(cfg)
    assert data["model"] == MODEL and data["model_from"] == "model" and data["effort"] == "high"
    assert data["route"] == "subscription" and len(data["skill_hash"]) == 64 and data["ended"]
    assert data["skill_commit"] == "94fce3b"
    assert "corpus_built_at" in data and "corpus_schema_version" in data
    assert all(q["outcome"] == "ok" and q["skill_used"] for q in qs.values())
    assert qs[1]["tool_calls"] == {"Skill": 1, "paper": 1} and qs[1]["usage"]["output_tokens"] == 50
    # The lock was taken for the run and released; the session folders are gone.
    assert not lock_path(cfg.data_dir, LIBRARY).exists()
    assert all(not cwd.exists() for _, cwd in fake.calls)


def test_each_session_gets_the_tools_and_no_save_answer(cfg):
    fake = FakeClaude(_scripts(cfg))
    _run(cfg, fake)
    argv, cwd = fake.calls[0]
    assert argv[:3] == ["claude", "-p", "Q-one: what binds?"]      # as written, no slash command
    assert argv[argv.index("--tools") + 1] == "Skill"
    allowed = argv[argv.index("--allowedTools") + 1: argv.index("--disallowedTools")]
    assert "Skill" in allowed and "mcp__zotwise__pdf_pages" in allowed and len(allowed) == 11
    assert not any("save_answer" in a for a in allowed)
    assert argv[argv.index("--disallowedTools") + 1] == "mcp__zotwise__save_answer"
    assert "--strict-mcp-config" in argv and "--setting-sources" in argv
    assert Path(argv[argv.index("--mcp-config") + 1]).parent == cwd
    assert argv[argv.index("--model") + 1] == MODEL and argv[argv.index("--effort") + 1] == "high"


def test_the_follow_up_resumes_its_questions_session_in_its_folder(cfg):
    fake = FakeClaude(_scripts(cfg))
    _run(cfg, fake)
    by_q = {argv[2][:7]: (argv, cwd) for argv, cwd in fake.calls}
    two, three = by_q["Q-two: "], by_q["Q-three"]
    assert three[1] == two[1]
    assert three[0][three[0].index("--resume") + 1] == "s2" and "--resume" not in two[0]
    assert fake.question_order()[-1].startswith("Q-three")       # after the questions already queued
    _, qs = _record(cfg)
    assert qs[3]["resumed"] == "s2"


def test_a_refusal_is_recorded_its_follow_up_skipped_and_the_run_goes_on(cfg):
    fake = FakeClaude(_scripts(cfg, **{"Q-two": Script("s2").refused()}))
    code, _ = _run(cfg, fake)
    _, qs = _record(cfg)
    assert code == 0
    assert qs[2]["outcome"] == "refused" and "safety" in qs[2]["reason"]
    assert qs[3]["outcome"] == "skipped" and "follows 2" in qs[3]["reason"]
    assert qs[4]["outcome"] == "ok"
    assert not any(q.startswith("Q-three") for q in fake.question_order())
    assert not (run_dir(cfg, "t1") / "2.md").exists()


def test_a_timeout_is_the_questions_outcome(cfg):
    fake = FakeClaude(_scripts(cfg, **{"Q-one": Script("s1").skill().timed_out()}))
    code, _ = _run(cfg, fake)
    _, qs = _record(cfg)
    assert code == 0 and qs[1]["outcome"] == "timed_out" and "45 minutes" in qs[1]["reason"]
    assert qs[2]["outcome"] == "ok"


def test_a_usage_limit_ends_the_run_and_marks_the_rest_not_run(cfg):
    fake = FakeClaude(_scripts(cfg, **{"Q-two": Script("s2").usage_limit()}))
    code, text = _run(cfg, fake)
    _, qs = _record(cfg)
    assert code == 3
    assert qs[1]["outcome"] == "ok" and qs[2]["outcome"] == "usage_limit"
    # Q3 follows Q2, which ended at the limit: skipped for that reason, not merely not run.
    assert qs[4]["outcome"] == "not_run" and qs[3]["outcome"] == "skipped" and "follows 2" in qs[3]["reason"]
    assert len(fake.calls) == 2 and "stopped" in text


def test_a_capped_runs_totals_rate_only_the_questions_sent(cfg):
    fake = FakeClaude(_scripts(cfg, **{"Q-two": Script("s2").usage_limit()}))
    code, _ = _run(cfg, fake)
    assert code == 3
    report = (run_dir(cfg, "t1") / "report.md").read_text()
    totals = report.split("## Totals", 1)[1]
    # Q1 and Q2 were sent; Q3 and Q4 never were, so they sit on their own line and in no rate.
    assert "- Skill used: 1 of 2 asked" in totals
    assert "- Must-cite groups met: 1 of 2" in totals
    assert "- Trace lines: 1 of 2 asked and not stopped" in totals
    assert "- No answer file: 0 of 2 asked" in totals
    not_sent = next(line for line in totals.splitlines() if line.startswith("- Not sent:"))
    assert "Q3" in not_sent and "Q4 not_run" in not_sent and not_sent.startswith("- Not sent: 2 ")


def test_a_session_that_never_loads_the_skill_is_recorded_not_failed(cfg):
    c = cite_of(cfg, A)
    plain = Script("s1").tool("paper", {"item_key": A}, {"cite": c}).answer(f"{c}\n\nTrace: one note.")
    fake = FakeClaude(_scripts(cfg, **{"Q-one": plain}))
    _run(cfg, fake)
    _, qs = _record(cfg)
    assert qs[1]["outcome"] == "ok" and qs[1]["skill_used"] is False
    assert "skill not used" in (run_dir(cfg, "t1") / "report.md").read_text()


def test_an_existing_name_is_refused_and_nothing_starts(cfg):
    run_dir(cfg, "t1").mkdir(parents=True)
    fake = FakeClaude(_scripts(cfg))
    code, text = _run(cfg, fake)
    assert code == 1 and "never overwritten" in text and not fake.calls


def weekly_run_started(cfg):
    """A weekly run in progress, as its log says it: a start line, just written, and no end line."""
    (cfg.data_dir / "weekly_run.log").write_text(f"{datetime.now():%Y-%m-%d %H:%M:%S} start: weekly run\n")


def test_no_run_starts_while_a_weekly_run_is_in_progress(cfg):
    weekly_run_started(cfg)
    fake = FakeClaude(_scripts(cfg))
    code, text = _run(cfg, fake)
    # 3, at the start as partway, so a caller waits instead of failing.
    assert code == 3 and "not started: a weekly run is in progress (started " in text and not fake.calls
    assert not run_dir(cfg, "t1").exists()
    # The dry run says so and goes on.
    code, text = _run(cfg, fake, dry_run=True)
    assert code == 0 and "a real run would not start" in text


def test_a_weekly_run_that_starts_partway_stops_the_next_question_and_frees_the_library_lock(cfg):
    from zotwise.lock import LIBRARY, held_by, lock_path
    fake = FakeClaude(_scripts(cfg))

    def ask_as_the_weekly_run_starts(*args, **kwargs):
        weekly_run_started(cfg)
        return fake(*args, **kwargs)
    code, text = _run(cfg, ask_as_the_weekly_run_starts, workers=1)
    _, qs = _record(cfg)
    assert code == 3 and "stopped: a weekly run is in progress (started " in text
    outcomes = [q["outcome"] for q in qs.values()]
    assert outcomes.count("ok") == 1 and outcomes.count("not_run") >= 1, outcomes
    assert not lock_path(cfg.data_dir, LIBRARY).exists() and held_by(lock_path(cfg.data_dir, LIBRARY)) is None


def test_unset_paths_name_both_keys(cfg):
    code, text = _run(replace(cfg, ask_eval_file=None), FakeClaude({}))
    assert code == 1 and "ask_eval_file" in text and "ask_skill_dir" in text


def test_only_brings_the_question_a_follow_up_resumes(cfg):
    fake = FakeClaude(_scripts(cfg))
    code, _ = _run(cfg, fake, only="3")
    data, qs = _record(cfg)
    assert code == 0 and sorted(qs) == [2, 3] and data["added_for_follow_ups"] == [2]
    assert [q[:5] for q in fake.question_order()] == ["Q-two", "Q-thr"]


def test_model_and_effort_come_from_ask_keys_then_options(cfg):
    fake = FakeClaude(_scripts(cfg))
    _run(replace(cfg, ask_model="claude-sonnet-5-5", ask_effort="medium"), fake, only="1")
    data, _ = _record(cfg)
    assert (data["model"], data["model_from"], data["effort"], data["effort_from"]) == \
        ("claude-sonnet-5-5", "ask_model", "medium", "ask_effort")
    _run(cfg, FakeClaude(_scripts(cfg)), name="t2", only="1", model="m-x", effort="low")
    data, _ = _record(cfg, "t2")
    assert (data["model"], data["model_from"], data["effort"], data["effort_from"]) == ("m-x", "--model", "low", "--effort")


def test_a_dry_run_starts_nothing_takes_no_lock_and_shows_the_order(cfg):
    fake = FakeClaude({})
    # Each question's command is printed with --verbose; by default one line says so.
    code, short = _run(cfg, fake, dry_run=True)
    assert code == 0 and "--verbose prints each" in short and "Q-one" not in short
    out = io.StringIO()
    code = run_eval(cfg, Options(name="t1", dry_run=True), out, extractor=fake, verbose=True)
    text = out.getvalue()
    assert code == 0 and not fake.calls and not run_dir(cfg, "t1").exists()
    assert "Library lock: free" in text and "Order: Q1 Q2 Q4; then Q3 (resumes Q2)" in text
    assert "--resume '<session id of Q2>'" in text and "Q-one: what binds?" in text


def test_a_held_library_lock_stops_the_eval_with_5_and_nothing_starts(cfg):
    from zotwise.lock import LIBRARY, locks
    fake = FakeClaude(_scripts(cfg))
    with locks(cfg.data_dir, (LIBRARY,), "a weekly run", lambda m: None):
        code, text = _run(cfg, fake)
    assert code == 5 and not fake.calls, text


CHAIN = """\
  - id: 1
    type: value
    question: "Q-one: what binds?"
    must_cite: [[AAAA1111]]
  - id: 2
    type: follow_up
    follows: 1
    question: "Q-two: and then?"
    must_cite: [[BBBB2222]]
  - id: 3
    type: follow_up
    follows: 2
    question: "Q-three: of those, which?"
    must_cite: [[AAAA1111]]
"""


def test_a_follow_up_of_a_follow_up_resumes_the_chain_in_its_first_questions_folder(cfg, tmp_path):
    chained = replace(cfg, ask_eval_file=questions_yaml(tmp_path / "chain.yaml", CHAIN))
    fake = FakeClaude({"Q-one": _ok(cfg, "s1", A), "Q-two": _ok(cfg, "s2", B), "Q-three": _ok(cfg, "s3", A)})
    code, text = _run(chained, fake)
    assert code == 0, text
    by_q = {argv[2][:7]: (argv, cwd) for argv, cwd in fake.calls}
    one, two, three = by_q["Q-one: "], by_q["Q-two: "], by_q["Q-three"]
    # Every question of the chain runs where the first one's session is stored, with its MCP file.
    assert one[1] == two[1] == three[1]
    assert Path(three[0][three[0].index("--mcp-config") + 1]).parent == one[1]
    # Each resumes the session of the question it follows.
    assert two[0][two[0].index("--resume") + 1] == "s1"
    assert three[0][three[0].index("--resume") + 1] == "s2"
    _, qs = _record(chained)
    assert all(q["outcome"] == "ok" for q in qs.values())


def test_a_dry_run_shows_a_follow_up_of_a_follow_up(cfg, tmp_path):
    chained = replace(cfg, ask_eval_file=questions_yaml(tmp_path / "chain.yaml", CHAIN))
    out = io.StringIO()
    code = run_eval(chained, Options(name="t1", dry_run=True), out, extractor=FakeClaude({}),
                    verbose=True)
    text = out.getvalue()
    assert code == 0, text
    assert "Order: Q1; then Q2 (resumes Q1), Q3 (resumes Q2)" in text
    assert "--resume '<session id of Q2>'" in text and "Q-three: of those, which?" in text
    assert "in q1/" in text and "q2/" not in text
