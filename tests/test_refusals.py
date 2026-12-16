"""Safety-check refusals.

A refusal is its own outcome, recognized from the transcript whatever the skill replied; it never counts toward
the consecutive-failures stop; it has its own count per skill version and model and holds a paper after the
third; `ingest --refused` runs exactly the refused papers. Transcripts come from three real sessions
(ingest_fakes.REFUSALS). No test runs claude: ingest goes through FakeExtractor, and run_claude's
stream watching is tested with a small Python script standing in for the `claude` command.
"""

import io
import json
import sqlite3
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from zotwise.ingest import command
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.extract import OK, REFUSED, run_claude
from zotwise.ingest.transcript import read_transcript, replied_failed
from zotwise.refs.run import Clients

from refs_fakes import FakeCrossref, FakeOpenAlex
from ingest_fakes import CURRENT, MODEL, FakeExtractor, FakeZotero, config, refusal_fixture

REAL = ("TEST0019", "TEST0035", "TEST0009")
# The conftest guard refuses every subprocess; the run_claude tests start the stand-in script on purpose.
REAL_POPEN = subprocess.Popen


@pytest.fixture()
def env(tmp_path: Path):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    return tmp_path, z, config(tmp_path)


def _run(env, extractor, **opts):
    tmp, z, cfg = env
    out = io.StringIO()
    code = run_ingest(cfg, Options(**opts), fetch=z, extractor=extractor, out=out,
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    return code, out.getvalue()


def _db(cfg) -> sqlite3.Connection:
    conn = sqlite3.connect(cfg.data_dir / "state.sqlite")
    conn.row_factory = sqlite3.Row
    return conn


def _status(cfg) -> str:
    out = io.StringIO()
    command._status(cfg, out)
    return out.getvalue()


# --- reading the transcript ---------------------------------------------------------------------------------

@pytest.mark.parametrize("key", REAL)
def test_the_real_refusals_are_recognized(key):
    t = read_transcript(refusal_fixture(key))
    assert t.refusal is not None and t.refusal.startswith("safety check stopped the session")


def test_the_fallback_event_names_the_models_and_wins_over_the_reply():
    t = read_transcript(refusal_fixture("TEST0009"))
    assert "model_refusal_fallback from claude-opus-5-5 to claude-opus-5" in t.refusal
    assert "category bio" in t.refusal
    # Why it was once misread: its FAILED line is not at the start of the reply.
    assert replied_failed(t) is None and t.served == ["claude-opus-5", "claude-opus-5-5"]


def test_paper_text_in_a_tool_result_is_never_a_refusal():
    lines = [json.dumps({"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "content": "a model output was stopped by a safety classifier in this study"}]}}),
        json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "done"})]
    assert read_transcript("\n".join(lines)).refusal is None


# --- ingest: outcome, counts, holds, the stop rule -----------------------------------------------------------

def test_three_real_refusals_in_a_row_do_not_stop_the_run(env):
    """An auto run once stopped on these three as "3 consecutive failures"."""
    tmp, z, cfg = env
    for i, key in enumerate(REAL + ("KOK",)):
        z.item(key, added=f"2025-0{9 - i}-01")
    fake = FakeExtractor({k: f"refusal:{k}" for k in REAL})
    code, text = _run(env, fake, limit=10)
    assert code == 0 and "; stopped:" not in text and len(fake.calls) == 4
    assert "Summary: 1 ok, 0 failed, 3 refused" in text
    assert all(f"refused {k}: safety check stopped the session" in text for k in REAL)
    rows = _db(cfg).execute("SELECT item_key, model, count, held FROM refusals ORDER BY item_key").fetchall()
    assert [tuple(r) for r in rows] == [(k, MODEL, 1, 0) for k in sorted(REAL)]
    assert _db(cfg).execute("SELECT COUNT(*) FROM failures").fetchone()[0] == 0
    outcomes = {r["item_key"]: r["outcome"] for r in _db(cfg).execute("SELECT item_key, outcome FROM extractions")}
    assert outcomes == {**{k: REFUSED for k in REAL}, "KOK": OK}


def test_a_refusal_between_failures_does_not_break_the_run_of_failures(env):
    tmp, z, cfg = env
    keys = ["K1", "K2", "K3", "K4", "K5"]
    for i, key in enumerate(keys):
        z.item(key, added=f"2025-0{9 - i}-01")
    fake = FakeExtractor({"K1": "no_json", "K2": "refusal:TEST0019", "K3": "no_json", "K4": "no_json"})
    code, text = _run(env, fake, limit=10)
    assert "stopped: 3 consecutive failures" in text and len(fake.calls) == 4


def test_a_refused_session_json_goes_to_invalid(env):
    tmp, z, cfg = env
    z.item("KREF")
    code, text = _run(env, FakeExtractor({"KREF": "refused_json"}))
    assert "refused" in text and not (cfg.data_dir / "out" / CURRENT / "KREF.json").exists()
    assert len(list((cfg.data_dir / "out" / CURRENT / "_invalid").glob("KREF.*.json"))) == 1


def test_held_after_the_third_refusal_and_listed_apart_from_failures(env, verbose):
    tmp, z, cfg = env
    z.item("KREF")
    z.item("KFAIL")
    fake = FakeExtractor({"KREF": "refusal:TEST0035", "KFAIL": "no_json"})
    for _ in range(3):
        code, text = _run(env, fake)
    assert tuple(_db(cfg).execute("SELECT count, held FROM refusals").fetchone()) == (3, 1)
    assert "Newly held after refusals: KREF" in text and f"Held after refusals: 1 (KREF (on {MODEL}))" in text
    assert "Held after failures: 1 (KFAIL)" in text
    calls = len(fake.calls)
    _run(env, fake)
    assert len(fake.calls) == calls                     # both held: nothing queued
    status = _status(cfg)
    assert "Refused papers: 1\n  KREF with claude-opus-5-5: 3 held" in status
    assert f"Held after refusals: 1\n  KREF (on {MODEL})\n" in status and "Held after failures: 1\n  KFAIL" in status
    # clear-hold releases a refusal hold as it does a failure hold: the flag only.
    out = io.StringIO()
    command._clear_hold(cfg, ["KREF"], out)
    assert "Released: KREF" in out.getvalue()
    assert tuple(_db(cfg).execute("SELECT count, held FROM refusals").fetchone()) == (3, 0)


# --- ingest --refused -----------------------------------------------------------------------------------------

def test_refused_runs_the_refused_papers_with_the_named_model(env, verbose):
    tmp, z, cfg = env
    for key in ("KA", "KB", "KNEW"):
        z.item(key)
    refuse = FakeExtractor({"KA": "refusal:TEST0019", "KB": "refusal:TEST0009", "KNEW": "no_json"})
    for _ in range(3):
        _run(env, refuse, items=["KA", "KB"])
    assert {r["item_key"] for r in _db(cfg).execute("SELECT item_key FROM refusals WHERE held = 1")} == {"KA", "KB"}
    # Held on claude-opus-5-5 only: holds on other models do not apply to a claude-opus-5 run. Nothing changes.
    code, text = _run(env, FakeExtractor(), refused=True, dry_run=True, model="claude-opus-5")
    assert code == 0 and "Queue: 2 of 3 eligible" in text and "KA" in text and "KB" in text and "KNEW" not in text
    fake = FakeExtractor()
    code, text = _run(env, fake, refused=True, model="claude-opus-5")
    assert code == 0 and len(fake.calls) == 2
    assert all(c[c.index("--model") + 1] == "claude-opus-5" for c in fake.calls)
    # Served by the model asked for: ok, not a model mismatch, though config.toml names another.
    rows = _db(cfg).execute("SELECT item_key, outcome, model_mismatch FROM extractions "
                            "WHERE model_requested = 'claude-opus-5'").fetchall()
    assert sorted(tuple(r) for r in rows) == [("KA", OK, 0), ("KB", OK, 0)]
    # Every refusal count stays in status, extracted papers included; no hold is listed.
    status = _status(cfg)
    assert f"Refused papers: 2\n  KA with {MODEL}: 3 held, extracted" in status
    assert "Held after refusals: 0" in status
    # The refusal holds were not changed by the run, and no longer matter: the papers are extracted.
    assert "Queue: 0 of 1 eligible" in _run(env, FakeExtractor(), refused=True, dry_run=True)[1]


def test_refused_with_items_takes_only_refused_ones_and_names_the_rest(env):
    tmp, z, cfg = env
    for key in ("KA", "KB", "KC"):
        z.item(key)
    _run(env, FakeExtractor({"KA": "refusal:TEST0019", "KB": "refusal:TEST0035"}), items=["KA", "KB"])
    fake = FakeExtractor()
    code, text = _run(env, fake, refused=True, items=["KB", "KC"])
    assert len(fake.calls) == 1 and "item_key=KB" in fake.calls[0][2]
    assert "KC (not refused)" in text


def test_refused_is_counted_like_any_other_refusal(env):
    tmp, z, cfg = env
    z.item("KA")
    _run(env, FakeExtractor({"KA": "refusal:TEST0019"}))
    _run(env, FakeExtractor({"KA": "refusal:TEST0019"}), refused=True, model="claude-opus-5")
    rows = _db(cfg).execute("SELECT model, count FROM refusals ORDER BY model").fetchall()
    assert [tuple(r) for r in rows] == [("claude-opus-5", 1), (MODEL, 1)]


def test_refused_takes_no_collection(env, monkeypatch):
    tmp, z, cfg = env
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    assert command.ingest_main(["--refused", "--collection", "X"], io.StringIO()) == 2       # arguments refused


# --- run_claude: no automatic fallback ----------------------------------------------------------------------

FAKE_CLAUDE = r'''
import json, os, signal, sys, time
mode = sys.argv[1]
if mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
def say(**e):
    print(json.dumps(e), flush=True)
say(type="system", subtype="init", model="claude-opus-5-5",
    env=os.environ.get("CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK"))
say(type="assistant", message={"model": "claude-opus-5-5", "content": [{"type": "text", "text": "reading"}]})
if mode != "clean":
    say(type="system", subtype="model_refusal_fallback", trigger="refusal", original_model="claude-opus-5-5",
        fallback_model="claude-opus-5", api_refusal_category="bio")
    for _ in range(300):
        say(type="assistant", message={"model": "claude-opus-5", "content": [{"type": "text", "text": "after"}]})
        time.sleep(0.1)
    with open(sys.argv[2], "w") as fh:
        fh.write("{}")
say(type="result", subtype="success", is_error=False, result="done")
'''


@pytest.fixture()
def fake_claude(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(subprocess, "Popen", REAL_POPEN)
    script = tmp_path / "fake_claude.py"
    script.write_text(FAKE_CLAUDE)
    return script


def test_the_session_is_stopped_at_the_first_fallback_event(tmp_path, fake_claude):
    log, written = tmp_path / "s.log", tmp_path / "fallback.json"
    started = time.monotonic()
    code = run_claude([sys.executable, str(fake_claude), "fallback", str(written)], tmp_path, log)
    assert time.monotonic() - started < 10 and code == -signal.SIGTERM
    text = log.read_text()
    t = read_transcript(text)
    assert t.refusal is not None and "to claude-opus-5" in t.refusal
    # Stopped at once: nothing the fallback model wrote reaches a file.
    assert not written.exists() and text.count('"after"') < 5 and '"type": "result"' not in text
    # The CLI's own switch is set in every session's environment.
    assert json.loads(text.splitlines()[0])["env"] == "1"


def test_a_session_that_ignores_sigterm_is_killed(tmp_path, fake_claude, monkeypatch):
    monkeypatch.setattr(extract_mod, "STOP_GRACE", 0.5)
    log, written = tmp_path / "s.log", tmp_path / "fallback.json"
    started = time.monotonic()
    code = run_claude([sys.executable, str(fake_claude), "stubborn", str(written)], tmp_path, log)
    assert time.monotonic() - started < 10 and code == -signal.SIGKILL and not written.exists()


def test_a_clean_session_runs_to_its_end(tmp_path, fake_claude):
    log = tmp_path / "s.log"
    assert run_claude([sys.executable, str(fake_claude), "clean", "-"], tmp_path, log) == 0
    t = read_transcript(log.read_text())
    assert t.refusal is None and t.clean(0) and t.reply == "done"


# --- the one-time reclassification of past refusals ----------------------------------------------------------

def _past(cfg) -> None:
    """Three papers whose refusals were counted as failures before the refused outcome existed.
    KA: two failures, both refusals (held). KB: one refusal and one real failure (held). KC: three refusals."""
    from zotwise.ingest import state as st
    logs = cfg.data_dir / "logs" / CURRENT
    logs.mkdir(parents=True)
    ends = {"TEST0019": "2026-10-28T04:21:03Z", "TEST0035": "2026-10-28T04:23:30Z", "TEST0009": "2026-10-28T04:25:04Z"}
    plain = refusal_fixture("TEST0019").replace("safety classifier", "tool error")   # no marker left: a failure
    history = [("KA", "TEST0019", "R1", "KA.20261028T050000Z.log"), ("KA", "TEST0035", "R2", "KA.log"),
               ("KB", "TEST0019", "R1", "KB.20261028T050000Z.log"), ("KB", None, "R2", "KB.log"),
               ("KC", "TEST0019", "R1", "KC.20261028T050000Z.log"), ("KC", "TEST0035", "R2", "KC.20261028T060000Z.log"),
               ("KC", "TEST0009", "R3", "KC.log")]
    conn = st.connect(cfg.data_dir / "state.sqlite")
    lines = []
    for key, real, run, name in history:
        (logs / name).write_text(refusal_fixture(real) if real else plain.replace("04:21:03", "04:23:30"))
        end = ends[real or "TEST0035"]
        st.record_failure(conn, key, CURRENT, "FAILED: something")
        st.record_extraction(conn, {"run_id": run, "item_key": key, "skill_version": CURRENT, "models_served": [],
                                    "outcome": "failed", "model_requested": MODEL})
        lines.append({"type": "paper", "ts": end, "run_id": run, "skill_version": CURRENT, "item_key": key,
                      "outcome": "failed", "model_requested": MODEL, "extracted_at": end[:-3] + "00Z"})
    conn.close()
    (cfg.data_dir / "run_log.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))


def test_past_refusals_move_from_failures_to_refusals_once(env):
    from zotwise.ingest.reclassify_refusals import OUTCOME, find, reclassify_refusals
    tmp, z, cfg = env
    _past(cfg)
    assert [(f.item_key, f.run_id) for f in find(cfg)] == [("KA", "R1"), ("KA", "R2"), ("KB", "R1"), ("KC", "R1"),
                                                          ("KC", "R2"), ("KC", "R3")]
    out = io.StringIO()
    assert reclassify_refusals(cfg, out, dry_run=True) == 0
    assert "6 failures of 3 papers to reclassify (dry run" in out.getvalue()
    before = (cfg.data_dir / "run_log.jsonl").read_text()
    assert reclassify_refusals(cfg, io.StringIO()) == 0
    db = _db(cfg)
    failures = {r["item_key"]: (r["count"], r["held"]) for r in db.execute("SELECT * FROM failures")}
    refusals = {r["item_key"]: (r["model"], r["count"], r["held"]) for r in db.execute("SELECT * FROM refusals")}
    # KA's hold rested on two refusals: released. KB keeps one failure, no longer held. KC is held for refusals.
    assert failures == {"KA": (0, 0), "KB": (1, 0), "KC": (0, 0)}
    assert refusals == {"KA": (MODEL, 2, 0), "KB": (MODEL, 1, 0), "KC": (MODEL, 3, 1)}
    outcomes = sorted(tuple(r) for r in db.execute("SELECT item_key, run_id, outcome FROM extractions"))
    assert ("KB", "R2", "failed") in outcomes and ("KA", "R1", "refused") in outcomes
    log = (cfg.data_dir / "run_log.jsonl").read_text()
    assert log.startswith(before)                                        # earlier lines unchanged
    added = [json.loads(x) for x in log[len(before):].splitlines()]
    assert [(a["item_key"], a["outcome"], a["reclassified_run_id"]) for a in added][:2] == \
        [("KA", OUTCOME, "R1"), ("KA", OUTCOME, "R2")]
    assert added[-1]["refusal_count"] == 3 and added[-1]["failure_count"] == 0
    # Twice is safe: nothing changes the second time.
    out = io.StringIO()
    assert reclassify_refusals(cfg, out) == 0 and "0 failures of 0 papers" in out.getvalue()
    assert (cfg.data_dir / "run_log.jsonl").read_text() == log
    assert {r["item_key"]: (r["model"], r["count"], r["held"]) for r in db.execute("SELECT * FROM refusals")} == refusals


def test_reclassification_after_a_kill_between_state_and_log_writes_only_the_line(env, monkeypatch):
    from zotwise.ingest import reclassify_refusals as mod
    tmp, z, cfg = env
    _past(cfg)

    def killed(path, line):
        raise KeyboardInterrupt
    monkeypatch.setattr(mod, "append_log", killed)
    with pytest.raises(KeyboardInterrupt):
        mod.reclassify_refusals(cfg, io.StringIO())
    monkeypatch.undo()
    assert mod.reclassify_refusals(cfg, io.StringIO()) == 0
    assert tuple(_db(cfg).execute("SELECT count FROM refusals WHERE item_key = 'KA'").fetchone()) == (2,)
    assert sum(1 for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines() if mod.OUTCOME in x) == 6


def test_refused_without_model_sends_every_paper_to_the_first_listed_model(env):
    # KA was refused once (not held), KB three times (held): both go to the first listed model, so neither is
    # retried on the configured model that refused it.
    from dataclasses import replace
    tmp, z, cfg = env
    for key in ("KA", "KB"):
        z.item(key)
    _run(env, FakeExtractor({"KA": "refusal:TEST0019"}), items=["KA"])
    for _ in range(3):
        _run(env, FakeExtractor({"KB": "refusal:TEST0009"}), items=["KB"])
    listed = replace(cfg, extract_refusal_models=(("claude-opus-5", "high"),))
    fake = FakeExtractor()
    code = run_ingest(listed, Options(refused=True), fetch=z, extractor=fake, out=io.StringIO(),
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    assert code == 0 and len(fake.calls) == 2
    assert [(c[c.index("--model") + 1], c[c.index("--effort") + 1]) for c in fake.calls] == \
        [("claude-opus-5", "high")] * 2
