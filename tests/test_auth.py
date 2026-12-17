"""`claude` not logged in stops the run, no failure counted.

The transcript is TEST0056's session of run 20261111T021503Z (ingest_fakes.AUTH_EXPIRED), when the OAuth login
had expired and three papers were counted as failures. Ingest, `experiment run`, consolidate, summaries,
equations fill, ask eval and the experiment arms all stop on it with the one login line and exit 2.
`ingest reclassify-auth` takes the past three off the count. No test runs claude.
"""

import io
import json
import os
import sqlite3
from pathlib import Path

import pytest

from zotwise.consolidate.run import run_consolidate
from zotwise.equations.run import FillOptions, run_fill
from zotwise.experiment.consolidate import ConsolidateOptions, run_consolidate_experiment
from zotwise.experiment.equations import EquationsOptions, run_equations_experiment
from zotwise.experiment.run import RunOptions, run_experiment
from zotwise.experiment.summaries import SummariesOptions, run_summaries_experiment
from zotwise.ingest import extract as extract_mod
from zotwise.ingest import state as st
from zotwise.ingest.driver import EXIT_UNREACHABLE, Options, run_ingest
from zotwise.ingest.transcript import LOGIN_LINE, read_transcript
from zotwise.refs.run import Clients
from zotwise.summaries.run import SummaryOptions, run_summaries

import consolidate_fakes
import equations_fakes
import summaries_fakes
from consolidate_fakes import FakeConsolidate
from equations_fakes import FakeRenderer, FakeTranscribe
from ingest_fakes import AUTH_EXPIRED, CURRENT, MODEL, FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex
from summaries_fakes import FakeSummarize

EXPIRED = "Failed to authenticate: OAuth session expired and could not be refreshed"


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path: Path):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    return tmp_path, z, config(tmp_path)


def _ingest(cfg, z, fake, **opts):
    out = io.StringIO()
    code = run_ingest(cfg, Options(**opts), fetch=z, extractor=fake, out=out,
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    return code, out.getvalue()


def _db(cfg) -> sqlite3.Connection:
    conn = sqlite3.connect(cfg.data_dir / "state.sqlite")
    conn.row_factory = sqlite3.Row
    return conn


# --- reading the transcript ---------------------------------------------------------------------------------

def test_the_real_expired_login_is_recognized():
    t = read_transcript(AUTH_EXPIRED.read_text())
    assert t.auth == EXPIRED
    assert t.limit is None and t.refusal is None and not t.clean(1)


@pytest.mark.parametrize("lines", [
    # The error code alone, on an event with no text.
    [{"type": "assistant", "error": "authentication_failed", "message": {"model": "<synthetic>", "content": []}}],
    # The text alone, in an error result event.
    [{"type": "result", "subtype": "success", "is_error": True, "result": "Failed to authenticate: 401"}],
])
def test_either_mark_alone_is_enough(lines):
    assert read_transcript("\n".join(json.dumps(x) for x in lines)).auth is not None


def test_the_text_on_stderr_is_enough():
    assert read_transcript("Failed to authenticate: invalid API key\n").auth == "Failed to authenticate: invalid API key"


def test_paper_text_is_never_an_authentication_error():
    """The words in a tool result, a model's own reply or a clean result are paper text, not the CLI's error."""
    lines = [{"type": "user", "message": {"role": "user", "content": [
                 {"type": "tool_result", "content": "Failed to authenticate the sample by mass spectrometry"}]}},
             {"type": "assistant", "message": {"model": MODEL, "content": [
                 {"type": "text", "text": "Failed to authenticate is what the authors report"}]}},
             {"type": "result", "subtype": "success", "is_error": False, "result": "Failed to authenticate"}]
    assert read_transcript("\n".join(json.dumps(x) for x in lines)).auth is None


# --- ingest --------------------------------------------------------------------------------------------------

def test_an_expired_login_stops_ingest_at_once_and_counts_nothing(env):
    """Run 20261111T021503Z counted these three as failures and stopped on the third."""
    tmp, z, cfg = env
    keys = ["TEST0056", "TEST0044", "TEST0013", "KOK"]
    for i, key in enumerate(keys):
        z.item(key, added=f"2025-0{9 - i}-01")
    fake = FakeExtractor({k: "auth" for k in keys[:3]})
    code, text = _ingest(cfg, z, fake, limit=10)
    assert code == EXIT_UNREACHABLE == 2 and len(fake.calls) == 1
    assert LOGIN_LINE in text and f"at TEST0056: {EXPIRED}" in text
    assert "0 failed" in text
    db = _db(cfg)
    assert db.execute("SELECT COUNT(*) FROM failures").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM extractions WHERE item_key = 'TEST0056'").fetchone()[0] == 0
    # The paper stays queued: logged in again, the next run takes it first.
    fake = FakeExtractor()
    code, _ = _ingest(cfg, z, fake, limit=1)
    assert code == 0 and "item_key=TEST0056" in fake.calls[0][2]


def test_the_run_log_line_is_not_a_failure(env):
    tmp, z, cfg = env
    z.item("TEST0056")
    _ingest(cfg, z, FakeExtractor({"TEST0056": "auth"}), limit=1)
    lines = [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()]
    paper = [x for x in lines if x.get("type") == "paper"]
    assert [x["outcome"] for x in paper] == ["auth_failed"]
    run = [x for x in lines if x.get("type") == "run"][-1]
    assert LOGIN_LINE in run["stopped"]


# --- experiment, consolidate, summaries ----------------------------------------------------------------------

def test_an_experiment_stops_on_it_with_exit_2_and_records_no_session(env):
    tmp, z, cfg = env
    for i, key in enumerate(("K1", "K2")):
        z.item(key, added=f"202{i}-01-01T00:00:00Z")
    assert _ingest(cfg, z, FakeExtractor(), limit=2)[0] == 0
    out = io.StringIO()
    fake = FakeExtractor({"K1": "auth"})
    code = run_experiment(cfg, RunOptions(name="e1", repeats=2, items=["K1", "K2"]), extractor=fake, out=out)
    assert code == 2 and len(fake.calls) == 1 and LOGIN_LINE in out.getvalue()
    assert not (cfg.data_dir / "experiments" / "e1" / "manifest.jsonl").exists()


def test_consolidate_stops_on_it_with_exit_2(tmp_path, capsys):
    cfg, z, skill = consolidate_fakes.library(tmp_path)
    out = io.StringIO()
    code = run_consolidate(cfg, extractor=FakeConsolidate("[]\n", "auth"), out=out, skill_dir=skill, verbose=True)
    err = capsys.readouterr().err       # the stop line is an error: on stderr
    assert code == 2 and LOGIN_LINE in err and EXPIRED in err


def test_a_consolidate_experiment_stops_on_it(tmp_path):
    cfg, z, skill = consolidate_fakes.library(tmp_path)
    out = io.StringIO()
    code = run_consolidate_experiment(cfg, ConsolidateOptions("cons1", 2, skill_dir=skill),
                                      extractor=FakeConsolidate("[]\n", "auth"), out=out)
    assert code == 2 and f"{LOGIN_LINE} (at repeat 1" in out.getvalue()


def test_summaries_stop_on_it_with_exit_2_and_nothing_counted_failed(tmp_path):
    cfg, z, skill = summaries_fakes.library(tmp_path)
    fake = FakeSummarize(modes=["auth", "ok"], data_dir=cfg.data_dir)
    out = io.StringIO()
    code = run_summaries(cfg, SummaryOptions(), extractor=fake, out=out, skill_dir=skill, verbose=True)
    text = out.getvalue()
    assert code == 2 and len(fake.calls) == 1 and f"{LOGIN_LINE} (at batch 1" in text
    assert "Failed batches" not in text


def test_a_summaries_experiment_stops_on_it(tmp_path):
    cfg, z, skill = summaries_fakes.library(tmp_path)
    out = io.StringIO()
    code = run_summaries_experiment(cfg, SummariesOptions("sum1", ["salt expulsion"], 1, skill_dir=skill),
                                    extractor=FakeSummarize(mode="auth", data_dir=cfg.data_dir), out=out)
    assert code == 2 and f"{LOGIN_LINE} (at repeat 1 batch 1" in out.getvalue()


def test_equations_fill_stops_on_it_with_exit_2_and_nothing_counted_failed(tmp_path):
    cfg, skill = equations_fakes.environment(tmp_path)
    for key in ("AAAA0001", "BBBB0002"):
        equations_fakes.write_record(cfg, key, [equations_fakes.equation("(1)")])
        equations_fakes.add_item(cfg, key)
    fake = FakeTranscribe(mode="auth", data_dir=cfg.data_dir)
    out = io.StringIO()
    code = run_fill(cfg, FillOptions(no_render=True), extractor=fake, out=out, skill_dir=skill, verbose=True,
                    renderer=FakeRenderer())
    assert code == 2 and len(fake.calls) == 1 and LOGIN_LINE in out.getvalue(), out.getvalue()


def test_an_equations_experiment_stops_on_it(tmp_path):
    cfg, skill = equations_fakes.environment(tmp_path)
    equations_fakes.write_record(cfg, "AAAA0001", [equations_fakes.equation("(1)")])
    equations_fakes.add_item(cfg, "AAAA0001")
    fake = FakeTranscribe(mode="auth")
    out = io.StringIO()
    code = run_equations_experiment(cfg, EquationsOptions("eq1", ("AAAA0001",), 2, skill_dir=skill), fake, out,
                                    FakeRenderer())
    assert code == 2 and len(fake.calls) == 1 and f"{LOGIN_LINE} (at repeat 1" in out.getvalue(), out.getvalue()


def test_an_ask_eval_stops_on_it_with_exit_2_and_the_rest_not_run(tmp_path, monkeypatch):
    from dataclasses import replace
    from datetime import datetime

    import ask_eval_fakes
    import ask_fakes
    from zotwise.ask.eval_run import Options as EvalOptions, run_dir, run_eval
    monkeypatch.setattr("zotwise.ask.eval_run.skill_commit", lambda folder: None)
    base = ask_fakes.build(tmp_path)
    qfile = ask_eval_fakes.questions_yaml(tmp_path / "q.yaml", """\
  - id: 1
    type: value
    question: "Q-one"
  - id: 2
    type: value
    question: "Q-two"
""")
    cfg = replace(base, ask_eval_file=qfile, ask_skill_dir=ask_eval_fakes.skill_folder(tmp_path / "s"),
                  model=ask_eval_fakes.MODEL)
    lost = ask_eval_fakes.Script("s1")
    lost.lines.append({"type": "result", "subtype": "success", "is_error": True, "result": EXPIRED})
    lost.exit_code = 1
    fake = ask_eval_fakes.FakeClaude({"Q-one": lost, "Q-two": lost})
    out = io.StringIO()
    code = run_eval(cfg, EvalOptions(name="r"), out, extractor=fake, verbose=False,
                    now=lambda: datetime(2026, 11, 30, 10, 0))
    assert code == 2 and len(fake.calls) == 1, out.getvalue()
    outcomes = {q["id"]: q["outcome"] for q in json.loads((run_dir(cfg, "r") / "run.json").read_text())["questions"]}
    assert outcomes == {1: "auth_failed", 2: "not_run"}


# --- the one-time reclassification of past login failures ----------------------------------------------------

def _past(cfg) -> None:
    """Run 20261111T021503Z as it was left: three auth failures, each paper later retried (so the failed
    transcript was renamed). TEST0044 had one real failure before; KREAL failed for a real reason in the same run."""
    logs = cfg.data_dir / "logs" / CURRENT
    logs.mkdir(parents=True)
    auth = AUTH_EXPIRED.read_text()
    plain = json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": "API Error: 500",
                        "timestamp": "2026-11-11T02:15:19Z"}) + "\n"
    ends = {"TEST0056": "2026-11-11T02:15:16", "TEST0044": "2026-11-11T02:15:17", "TEST0013": "2026-11-11T02:15:18"}
    files = {"TEST0056": "TEST0056.20261111T021939Z.log", "TEST0044": "TEST0044.20261111T022332Z.log",
             "TEST0013": "TEST0013.log"}
    conn = st.connect(cfg.data_dir / "state.sqlite")
    st.record_failure(conn, "TEST0044", CURRENT, "FAILED: earlier")
    lines = []
    for key, end in ends.items():
        (logs / files[key]).write_text(auth.replace("2026-11-11T02:15:16.363Z", end + ".300Z"))
        st.record_failure(conn, key, CURRENT, "session ended in error (success, exit 1)")
        lines.append({"type": "paper", "ts": end + "Z", "run_id": "20261111T021503Z", "skill_version": CURRENT,
                      "item_key": key, "outcome": "failed", "extracted_at": end + "Z"})
    # The retries' own transcripts, from later and clean: never matched.
    (logs / "TEST0056.log").write_text(json.dumps({"type": "result", "is_error": False, "result": "ok"}) + "\n")
    (logs / "KREAL.log").write_text(plain)
    st.record_failure(conn, "KREAL", CURRENT, "API Error: 500")
    lines.append({"type": "paper", "ts": "2026-11-11T02:15:19Z", "run_id": "20261111T021503Z",
                  "skill_version": CURRENT, "item_key": "KREAL", "outcome": "failed",
                  "extracted_at": "2026-11-11T02:15:19Z"})
    conn.close()
    (cfg.data_dir / "run_log.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))


def test_past_login_failures_come_off_the_count_once(env):
    from zotwise.ingest.reclassify_auth import OUTCOME, find, reclassify_auth
    tmp, z, cfg = env
    _past(cfg)
    assert [f.item_key for f in find(cfg)] == ["TEST0056", "TEST0044", "TEST0013"]
    out = io.StringIO()
    before_db = (cfg.data_dir / "state.sqlite").read_bytes()
    before = (cfg.data_dir / "run_log.jsonl").read_text()
    assert reclassify_auth(cfg, out, dry_run=True) == 0
    assert "3 to reclassify (dry run, nothing changed)" in out.getvalue() and EXPIRED in out.getvalue()
    assert (cfg.data_dir / "state.sqlite").read_bytes() == before_db
    assert (cfg.data_dir / "run_log.jsonl").read_text() == before
    assert reclassify_auth(cfg, io.StringIO()) == 0
    failures = {r["item_key"]: (r["count"], r["held"]) for r in _db(cfg).execute("SELECT * FROM failures")}
    # TEST0044 was held on its second failure; with only the earlier one left, the hold goes.
    assert failures == {"TEST0056": (0, 0), "TEST0044": (1, 0), "TEST0013": (0, 0), "KREAL": (1, 0)}
    log = (cfg.data_dir / "run_log.jsonl").read_text()
    assert log.startswith(before)
    added = [json.loads(x) for x in log[len(before):].splitlines()]
    assert [(a["item_key"], a["outcome"], a["reclassified_run_id"]) for a in added] == \
        [(k, OUTCOME, "20261111T021503Z") for k in ("TEST0056", "TEST0044", "TEST0013")]
    assert added[0]["transcript"] == "TEST0056.20261111T021939Z.log" and added[1]["failure_count"] == 1
    # Twice is safe.
    out = io.StringIO()
    assert reclassify_auth(cfg, out) == 0 and "0 to reclassify" in out.getvalue()
    assert (cfg.data_dir / "run_log.jsonl").read_text() == log


def test_reclassify_auth_after_a_kill_between_state_and_log_writes_only_the_line(env, monkeypatch):
    from zotwise.ingest import reclassify_auth as mod
    tmp, z, cfg = env
    _past(cfg)

    def killed(path, line):
        raise KeyboardInterrupt
    monkeypatch.setattr(mod, "append_log", killed)
    with pytest.raises(KeyboardInterrupt):
        mod.reclassify_auth(cfg, io.StringIO())
    monkeypatch.undo()
    assert mod.reclassify_auth(cfg, io.StringIO()) == 0
    assert tuple(_db(cfg).execute("SELECT count FROM failures WHERE item_key = 'TEST0044'").fetchone()) == (1,)
    assert sum(1 for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines() if mod.OUTCOME in x) == 3


def test_the_dry_run_takes_no_lock(env):
    from zotwise.ingest.reclassify_auth import reclassify_auth
    from zotwise.lock import LIBRARY_LOCK as LOCK_NAME
    tmp, z, cfg = env
    _past(cfg)
    # Another run holds the lock (a live process id: this one): the dry run reads and lists all the same.
    (cfg.data_dir / LOCK_NAME).write_text(f"pid {os.getpid()} ingest\n")
    out = io.StringIO()
    assert reclassify_auth(cfg, out, dry_run=True) == 0 and "3 to reclassify" in out.getvalue()


def test_reclassify_auth_also_removes_the_matching_extractions_rows(env):
    # A session that never reached the model leaves no row in a run, so the corrected history has none either.
    from zotwise.ingest.reclassify_auth import reclassify_auth
    tmp, z, cfg = env
    _past(cfg)
    conn = st.connect(cfg.data_dir / "state.sqlite")
    for key in ("TEST0056", "KREAL"):
        st.record_extraction(conn, {"run_id": "20261111T021503Z", "item_key": key, "skill_version": CURRENT,
                                    "json_path": None, "model_requested": "m", "effort": "high", "models_served": [],
                                    "model_mismatch": 0, "sha256_zotero": None, "sha256_read": None,
                                    "extracted_at": None, "outcome": "failed", "reason": "session ended in error"})
    conn.close()
    assert reclassify_auth(cfg, io.StringIO()) == 0
    rows = {r["item_key"]: r["outcome"] for r in _db(cfg).execute("SELECT item_key, outcome FROM extractions")}
    assert rows == {"KREAL": "failed"}


def test_the_login_line_gives_the_same_command_as_doctor_and_the_scripts():
    # One fix everywhere: doctor, the scripts' stop lines and this line all name the same command.
    assert "`claude auth login`" in LOGIN_LINE and "/login" not in LOGIN_LINE
