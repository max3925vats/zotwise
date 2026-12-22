"""Usage limits recognized by the `rejected` status, the session
loading nothing from the user's own setup, and the one-time reclassification; the exit codes.
Built from the real transcript of the first limit hit (tests/fixtures/transcripts). No test runs claude."""

import contextlib
import io
import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from zotwise.consolidate import session as consolidate_session
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.extract import USAGE_LIMIT
from zotwise.ingest.reclassify import OUTCOME, find, reclassify
from zotwise.ingest.skill import ISOLATION, build_command
from zotwise.ingest.transcript import read_transcript, setup_warning
from zotwise.lock import LIBRARY_LOCK as LOCK_NAME
from zotwise.refs.run import Clients

from ingest_fakes import REAL_LIMIT, FakeExtractor, FakeZotero, assistant, config, result
from refs_fakes import FakeCrossref, FakeOpenAlex

RESETS_AT = 1792564800      # resetsAt of the real rejected event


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


def _run(env, extractor=None, **opts):
    tmp, z, cfg = env
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = run_ingest(cfg, Options(**opts), fetch=z, extractor=extractor or FakeExtractor(), out=out,
                          refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    return code, out.getvalue() + err.getvalue()   # as a terminal shows them, 2>&1


def _log(cfg):
    return [json.loads(line) for line in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()]


# A: recognition


def test_real_rejected_transcript_is_a_usage_limit_naming_window_and_local_reset():
    t = read_transcript(REAL_LIMIT.read_text())
    assert t.rejected is not None and t.rejected["rateLimitType"] == "five_hour"
    local = datetime.fromtimestamp(RESETS_AT).astimezone().strftime("%Y-%m-%d %H:%M %Z")
    assert t.limit == f"five_hour window rejected, resets {local}: You've hit your session limit · resets 2:40am " \
                      "(America/New_York)"


def test_text_fallback_now_matches_the_session_limit_wording():
    # The same transcript without its rate_limit_event: the old pattern missed "hit your session limit".
    lines = [line for line in REAL_LIMIT.read_text().splitlines() if "rate_limit_event" not in line]
    t = read_transcript("\n".join(lines))
    assert t.rejected is None and t.limit and "session limit" in t.limit
    assert read_transcript("Error: resets 2:40am (America/New_York)").limit is not None
    assert read_transcript("Error: limit resets 14:05").limit is not None


WINDOWS = ("weekly", "Opus", "Sonnet", "5-hour", "session", "org's monthly spend", "org\u2019s monthly spend",
           "individual usage", "monthly spend")


@pytest.mark.parametrize("window", WINDOWS)
def test_every_window_in_the_limit_message_is_a_limit_without_a_rejected_event(window):
    said = f"You've hit your {window} limit"
    for text in ("\n".join([assistant("<synthetic>", said), result("x", is_error=True)]), result(said, is_error=True),
                 f"Error: {said}"):
        t = read_transcript(text)
        assert t.rejected is None and t.limit and said in t.limit


@pytest.mark.parametrize("window", WINDOWS)
def test_the_limit_message_quoted_outside_an_error_is_not_a_limit(window):
    said = f"You've hit your {window} limit · resets Mon 12:00am"
    quoted = json.dumps({"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": said, "is_error": True}, {"type": "text", "text": said}]}})
    t = read_transcript("\n".join([quoted, assistant("claude-opus-5-6", said), result(said)]))
    assert t.limit is None


@pytest.mark.parametrize("text", ["API Error: 529 Overloaded. This is a temporary server issue, try again shortly",
                                  "You've hit your stride with all of these many columns at the limit"])
def test_a_slowdown_or_another_sentence_is_not_a_limit(text):
    assert read_transcript(result(text, is_error=True)).limit is None


def test_allowed_and_warning_statuses_are_not_limits():
    base = json.loads(REAL_LIMIT.read_text().splitlines()[5])
    for status in ("allowed", "allowed_warning"):
        base["rate_limit_info"]["status"] = status
        assert read_transcript(json.dumps(base)).limit is None


@pytest.mark.parametrize("mode, said", [
    ("limit_real", "five_hour window rejected, resets "),
    ("limit_weekly", "You've hit your weekly limit · resets Mon 12:00am")])      # the message alone, no rejected event
def test_real_limit_stops_the_run_uncounted_with_exit_3(env, mode, said):
    tmp, z, cfg = env
    for key, added in (("K1", "2025-03-01"), ("K2", "2025-02-01"), ("K3", "2025-01-01")):
        z.item(key, added=added)
    fake = FakeExtractor({"K2": mode})
    code, text = _run(env, fake, limit=5)
    assert code == 3
    assert f"usage or rate limit at K2: {said}" in text
    assert len(fake.calls) == 2                                    # K3 never ran
    conn = sqlite3.connect(cfg.data_dir / "state.sqlite")
    assert conn.execute("SELECT COUNT(*) FROM failures").fetchone()[0] == 0
    assert _log(cfg)[-2]["outcome"] == USAGE_LIMIT


def test_real_limit_in_a_consolidate_session(tmp_path):
    def fake(argv, cwd, log):
        log.write_text(REAL_LIMIT.read_text())
        return 1
    inputs = tmp_path / "in"
    inputs.mkdir()
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("x")
    res = consolidate_session.run_session(inputs, tmp_path / "data" / "tmp" / "s", tmp_path / "data" / "s.log",
                                          (tmp_path / "data" / "out",), "claude-opus-5-5", "high", fake, skill)
    assert res.outcome == consolidate_session.USAGE_LIMIT and res.limit_text.startswith("five_hour window")
    assert res.setup_warning is not None


# B: session isolation


def test_every_session_command_carries_the_isolation_flags(tmp_path):
    argv = build_command(tmp_path / "K.pdf", tmp_path / "K.json", "m", "s" * 64, "t", "K", tmp_path, "high", 3)
    c = consolidate_session.build_command(tmp_path / "in", tmp_path / "p.yaml", tmp_path / "parts", "m", "high", tmp_path)
    for cmd in (argv, c):
        i = cmd.index(ISOLATION[0])
        assert cmd[i:i + len(ISOLATION)] == ISOLATION
    assert ISOLATION == ["--setting-sources", "project", "--strict-mcp-config"]
    assert "--bare" not in argv and "--safe-mode" not in argv


def test_transcript_check_names_hooks_and_user_plugins_not_builtins():
    t = read_transcript(REAL_LIMIT.read_text())
    assert t.hooks == ["SessionStart:startup", "SessionStart:startup"]
    assert t.user_plugins == ["example-vcs@example-marketplace", "example-workflows@example-marketplace",
                              "example-synced-plugin@synced"]
    assert setup_warning(t).startswith(
        "hooks ran (SessionStart:startup); user plugins loaded (example-vcs@example-marketplace, "
        "example-workflows@example-marketplace, example-synced-plugin@synced); MCP servers configured "
        "(plugin:example-vcs:example-vcs, claude.ai Example Docs,")


def test_isolated_transcript_has_no_warning_and_each_leak_warns():
    """What --setting-sources project and --strict-mcp-config should leave: built-in plugins only, no MCP server,
    no hook. Each of the three put back on its own is a warning."""
    lines = REAL_LIMIT.read_text().splitlines()
    init = json.loads(lines[4])
    builtin = [p for p in init["plugins"] if p["path"] == "builtin"]
    isolated = {**init, "plugins": builtin, "mcp_servers": []}
    assert setup_warning(read_transcript(json.dumps(isolated))) is None
    assert "user plugins" in setup_warning(read_transcript(json.dumps({**isolated, "plugins": init["plugins"]})))
    assert "MCP servers" in setup_warning(read_transcript(json.dumps({**isolated, "mcp_servers": init["mcp_servers"]})))
    assert "hooks ran" in setup_warning(read_transcript(lines[0] + "\n" + json.dumps(isolated)))


def test_user_setup_is_a_report_warning_and_the_paper_still_ok(env):
    tmp, z, cfg = env
    z.item("KHOOK")
    code, text = _run(env, FakeExtractor({"KHOOK": "ok_user_setup"}))
    assert code == 0 and "Summary: 1 ok" in text
    # A count by default, the warning line itself only with --verbose; the log holds it either way.
    assert "Sessions that loaded the user's own setup: 1" in text and "WARNING" not in text
    log = next((cfg.data_dir / "logs" / "runs").glob("*.log")).read_text()
    assert "WARNING zotwise.ingest.driver: KHOOK: the session loaded the user's own setup: hooks ran" in log
    assert _log(cfg)[-2]["setup_warning"].startswith("hooks ran")


# Exit codes


@pytest.mark.parametrize("behaviour, limit, code", [
    ({}, 1, 0),                                         # finished
    ({"K0": "no_json"}, 1, 0),                          # finished, one paper failed (counted, reported)
    ({f"K{i}": "no_json" for i in range(4)}, 4, 1),     # 3 consecutive failures
    ({"K0": "escape"}, 1, 1),                           # out/ changed during a session
    ({"K0": "limit"}, 1, 3),                            # usage limit, text fallback
    ({"K0": "limit_real"}, 1, 3),                       # usage limit, rejected status
])
def test_exit_code_for_each_stop_rule(env, behaviour, limit, code):
    tmp, z, cfg = env
    for i in range(4):
        z.item(f"K{i}", added=f"2025-0{9 - i}-01")
    assert _run(env, FakeExtractor(behaviour), limit=limit)[0] == code


def test_exit_codes_for_lock_and_unreachable(env, monkeypatch):
    tmp, z, cfg = env
    z.item("K0")
    cfg.data_dir.mkdir(parents=True)
    (cfg.data_dir / LOCK_NAME).write_text(f"pid {os.getpid()} ingest run other\n")
    assert _run(env, FakeExtractor(), limit=1)[0] == 5                          # lock held
    (cfg.data_dir / LOCK_NAME).unlink()
    z.down = True
    assert _run(env, FakeExtractor(), limit=1)[0] == 2                          # Zotero unreachable
    z.down = False
    monkeypatch.setattr("zotwise.ingest.driver.shutil.which", lambda name: None)
    assert _run(env, extract_mod.run_claude, limit=1)[0] == 2                   # claude not on PATH


def test_limit_after_a_failure_is_still_exit_3(env):
    tmp, z, cfg = env
    for i in range(3):
        z.item(f"K{i}", added=f"2025-0{9 - i}-01")
    code, _ = _run(env, FakeExtractor({"K0": "no_json", "K1": "limit_real"}), limit=3)
    assert code == 3


def test_nothing_to_do_is_0(env):
    assert _run(env, FakeExtractor(), limit=1)[0] == 0


# A: the one-time reclassification


def _failed_history(env):
    """A paper that failed on the real limit before this rule: its state row, its failed run log line, and
    its transcript kept as <key>.<retry timestamp>.log, as a retry leaves it."""
    tmp, z, cfg = env
    logs = cfg.data_dir / "logs" / "0.6.1"
    logs.mkdir(parents=True)
    (logs / "TEST0028.20261021T095424Z.log").write_text(REAL_LIMIT.read_text())
    (logs / "OTHER001.20261021T095424Z.log").write_text(REAL_LIMIT.read_text().replace('"status": "rejected"', '"status": "allowed"'))
    from zotwise.ingest import state as st
    conn = st.connect(cfg.data_dir / "state.sqlite")
    for key in ("TEST0028", "OTHER001"):
        st.record_failure(conn, key, "0.6.1", "session ended in error (success, exit 1)")
    st.record_failure(conn, "TEST0028", "0.6.1", "a second, real failure")      # held at 2
    conn.close()
    lines = [{"type": "paper", "ts": "2026-10-21T05:52:58Z", "run_id": "R1", "skill_version": "0.6.1",
              "item_key": key, "outcome": "failed", "extracted_at": "2026-10-21T05:52:50Z"}
             for key in ("TEST0028", "OTHER001")]
    (cfg.data_dir / "run_log.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    return cfg


def test_reclassification_removes_the_failure_once(env):
    cfg = _failed_history(env)
    assert [f.item_key for f in find(cfg)] == ["TEST0028"]
    out = io.StringIO()
    assert reclassify(cfg, out, dry_run=True) == 0 and "1 to reclassify (dry run" in out.getvalue()
    before = (cfg.data_dir / "run_log.jsonl").read_text()
    assert reclassify(cfg, io.StringIO()) == 0
    conn = sqlite3.connect(cfg.data_dir / "state.sqlite")
    rows = dict((k, (c, h)) for k, c, h in conn.execute("SELECT item_key, count, held FROM failures"))
    assert rows == {"TEST0028": (1, 0), "OTHER001": (1, 0)}
    log = (cfg.data_dir / "run_log.jsonl").read_text()
    assert log.startswith(before)                                         # earlier lines unchanged
    added = [json.loads(x) for x in log[len(before):].splitlines()]
    assert [(a["item_key"], a["outcome"], a["reclassified_run_id"], a["failure_count"]) for a in added] == \
        [("TEST0028", OUTCOME, "R1", 1)]
    # Twice is safe: nothing changes the second time.
    out = io.StringIO()
    assert reclassify(cfg, out) == 0 and "already reclassified" in out.getvalue()
    assert (cfg.data_dir / "run_log.jsonl").read_text() == log
    assert dict((k, (c, h)) for k, c, h in conn.execute("SELECT item_key, count, held FROM failures")) == rows


def test_reclassification_after_a_kill_between_state_and_log_writes_only_the_line(env, monkeypatch):
    cfg = _failed_history(env)
    from zotwise.ingest import reclassify as mod

    def killed(path, line):
        raise KeyboardInterrupt
    monkeypatch.setattr(mod, "append_log", killed)
    with pytest.raises(KeyboardInterrupt):
        reclassify(cfg, io.StringIO())
    monkeypatch.undo()
    assert reclassify(cfg, io.StringIO()) == 0
    conn = sqlite3.connect(cfg.data_dir / "state.sqlite")
    assert conn.execute("SELECT count FROM failures WHERE item_key = 'TEST0028'").fetchone()[0] == 1
    assert sum(1 for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines() if OUTCOME in x) == 1


def test_reclassification_ignores_a_timestamp_without_zone(env):
    cfg = _failed_history(env)
    log = cfg.data_dir / "logs" / "0.6.1" / "TEST0028.20261021T095424Z.log"
    log.write_text(log.read_text().replace('"timestamp": "2026-10-21T05:52:57.931Z"', '"timestamp": "2026-10-21T05:52:57"'))
    os.utime(log, (1792561977, 1792561977))      # 2026-10-21T05:52:57Z: the mtime stands in
    assert [f.item_key for f in find(cfg)] == ["TEST0028"]


def test_reclassification_waits_for_the_lock(env):
    cfg = _failed_history(env)
    (cfg.data_dir / LOCK_NAME).write_text(f"pid {os.getpid()} ingest run other\n")
    out = io.StringIO()
    assert reclassify(cfg, out) == 5 and "another zotwise run" in out.getvalue()


def test_an_unstable_library_read_exits_1_writing_nothing(env, capsys):
    # Zotero answered, but the library moved under the read: an error (1), not "Zotero unreachable" (2).
    tmp, z, cfg = env
    z.item("K0")

    def moving(url):
        headers, page = z(url)
        if "items/top" in url and "start=" in url:               # the paged read, not the one-record probe
            # Another item lands mid-read: Total-Results counts it but no page carries it, so the pager's own
            # check, not the fake, finds the read unstable.
            headers = {**headers, "Total-Results": str(int(headers["Total-Results"]) + 1)}
        return headers, page
    out = io.StringIO()
    code = run_ingest(cfg, Options(limit=1), fetch=moving, extractor=FakeExtractor(), out=out)
    assert code == 1 and "Total-Results" in capsys.readouterr().err
    assert not (cfg.zotero_out_dir / "inventory.json").exists()


def _failed_row(cfg, key: str, run_id: str) -> None:
    from zotwise.ingest import state as st
    conn = st.connect(cfg.data_dir / "state.sqlite")
    st.record_extraction(conn, {"run_id": run_id, "item_key": key, "skill_version": "0.6.1", "json_path": None,
                                "model_requested": "m", "effort": "high", "models_served": [], "model_mismatch": 0,
                                "sha256_zotero": None, "sha256_read": None, "extracted_at": None,
                                "outcome": "failed", "reason": "session ended in error"})
    conn.close()


def test_reclassification_also_removes_the_matching_extractions_row(env):
    # Left at `failed`, the paper's own record would still say it failed after its failure came off the count; a
    # session stopped by a usage limit leaves no row at all, so the corrected history has none either.
    cfg = _failed_history(env)
    _failed_row(cfg, "TEST0028", "R1")
    _failed_row(cfg, "TEST0028", "R0")          # an earlier run's failure, not the one reclassified
    _failed_row(cfg, "OTHER001", "R1")
    assert reclassify(cfg, io.StringIO()) == 0
    conn = sqlite3.connect(cfg.data_dir / "state.sqlite")
    rows = sorted(conn.execute("SELECT item_key, run_id, outcome FROM extractions"))
    assert rows == [("OTHER001", "R1", "failed"), ("TEST0028", "R0", "failed")]
