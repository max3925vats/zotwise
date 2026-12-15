"""Ingest safety: killed runs, sessions that errored or wrote elsewhere, reruns, signals and the lock
Each test pins one way a run could lose or wrongly accept an extraction. No test runs claude: every session is FakeExtractor."""

import contextlib
import io
import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from zotwise import lock as lock_mod
from zotwise.ingest import driver
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.extract import FAILED
from zotwise.ingest.transcript import read_transcript
from zotwise.refs.run import Clients
from zotwise.zotero.command import run_inventory
from zotwise.session_tmp import session_tmp

from ingest_fakes import CURRENT, FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex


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


def _db(cfg) -> sqlite3.Connection:
    conn = sqlite3.connect(cfg.data_dir / "state.sqlite")
    conn.row_factory = sqlite3.Row
    return conn


def _log(cfg):
    return [json.loads(line) for line in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()]


def _vdir(cfg) -> Path:
    return cfg.data_dir / "out" / CURRENT


def _out(cfg, key) -> Path:
    return _vdir(cfg) / f"{key}.json"


def _invalid(cfg, key):
    return sorted((_vdir(cfg) / "_invalid").glob(f"{key}.*.json")) if (_vdir(cfg) / "_invalid").exists() else []


# A current-version JSON with no ok row is unverified: set aside and requeued.

def test_unverified_json_is_set_aside_and_requeued(env):
    tmp, z, cfg = env
    z.item("KLEFT")
    _vdir(cfg).mkdir(parents=True)
    _out(cfg, "KLEFT").write_text(json.dumps({"partial": True}))      # left by a killed session
    fake = FakeExtractor()
    code, _ = _run(env, fake)
    assert code == 0 and len(fake.calls) == 1
    assert json.loads(_invalid(cfg, "KLEFT")[0].read_text()) == {"partial": True}
    assert json.loads(_out(cfg, "KLEFT").read_text())["source"]["item_key"] == "KLEFT"
    again = FakeExtractor()
    _run(env, again)
    assert again.calls == []                                            # verified now: not requeued


# `ok` needs a successful result event and exit 0.

@pytest.mark.parametrize("mode", ["max_turns", "api_error", "killed", "exit_nonzero"])
def test_session_that_ended_in_error_is_failed_and_its_json_set_aside(env, mode):
    tmp, z, cfg = env
    z.item("KERR")
    code, text = _run(env, FakeExtractor({"KERR": mode}))
    assert code == 0 and not _out(cfg, "KERR").exists() and len(_invalid(cfg, "KERR")) == 1
    row = _db(cfg).execute("SELECT outcome, reason FROM extractions").fetchone()
    assert row["outcome"] == FAILED and "session" in row["reason"]
    assert _db(cfg).execute("SELECT count FROM failures").fetchone()[0] == 1


# A cut last line is not limit-matched against paper text.

def test_truncated_last_line_is_not_a_usage_limit():
    text = '{"type":"assistant","message":{"content":[{"type":"text","text":"the rate limit of'
    assert read_transcript(text).limit is None
    assert read_transcript("API Error: 429 rate_limit_error").limit is not None


# The session writes only in the temp folder; out/ is checked across the session.

def test_session_runs_in_its_temp_folder_with_the_pinned_skill(env):
    tmp, z, cfg = env
    z.item("KCWD")
    seen = {}

    def extractor(argv, cwd, log):
        seen["cwd"], seen["skill"] = cwd, (cwd / ".claude" / "skills" / "paper-extract" / "SKILL.md").is_file()
        seen["prompt"] = argv[2]
        return FakeExtractor()(argv, cwd, log)

    assert _run(env, extractor)[0] == 0
    assert seen["cwd"].parent == session_tmp(cfg.data_dir) and seen["skill"]
    assert '/paper-extract "KCWD.pdf"' in seen["prompt"] and 'out="KCWD.json"' in seen["prompt"]
    assert _out(cfg, "KCWD").exists() and not seen["cwd"].exists()


def test_json_reaches_out_only_after_classification(env):
    tmp, z, cfg = env
    z.item("KONE", added="2025-02-01")
    z.item("KTWO", added="2025-01-01")
    fake = FakeExtractor({"KTWO": "bad_json"})
    _run(env, fake, limit=2)
    assert fake.out_seen == [[], [f"{CURRENT}/KONE.json"]]           # never the session's own JSON
    assert _out(cfg, "KONE").exists() and not _out(cfg, "KTWO").exists()


def test_a_write_into_out_during_the_session_is_detected_and_stops_the_run(env):
    tmp, z, cfg = env
    z.item("KESC", added="2025-02-01")
    z.item("KNEXT", added="2025-01-01")
    fake = FakeExtractor({"KESC": "escape"})
    code, text = _run(env, fake, limit=2)
    assert code == 1 and len(fake.calls) == 1
    assert not _out(cfg, "KESC").exists() and len(_invalid(cfg, "KESC")) == 1
    row = _db(cfg).execute("SELECT outcome, reason FROM extractions").fetchone()
    assert row["outcome"] == FAILED and "a protected path changed during the session" in row["reason"]
    assert "STRAY001.json" in row["reason"] and "a protected path changed" in text



def test_a_finder_ds_store_in_out_during_the_session_is_ignored(env):
    # Hidden files anywhere under out/ are not stray writes.
    tmp, z, cfg = env
    z.item("KFIND", added="2025-02-01")
    z.item("KNEXT", added="2025-01-01")
    code, text = _run(env, FakeExtractor({"KFIND": "finder"}), limit=2)
    assert code == 0 and "a protected path changed" not in text
    assert _out(cfg, "KFIND").exists() and _out(cfg, "KNEXT").exists() and _invalid(cfg, "KFIND") == []
    assert {r["outcome"] for r in _db(cfg).execute("SELECT outcome FROM extractions")} == {"ok"}


def test_a_finder_ds_store_during_a_rerun_is_ignored(env):
    tmp, z, cfg = env
    z.item("KA", added="2025-02-01")
    _run(env, limit=1)
    code, text = _run(env, FakeExtractor({"KA": "finder"}), limit=1, rerun=["KA"])
    assert code == 0 and "a protected path changed" not in text and _out(cfg, "KA").exists()


def test_a_real_stray_file_still_stops_the_run_beside_a_ds_store(env):
    tmp, z, cfg = env
    z.item("KESC", added="2025-02-01")
    z.item("KNEXT", added="2025-01-01")
    (_vdir(cfg)).mkdir(parents=True, exist_ok=True)
    (_vdir(cfg) / ".DS_Store").write_text("finder")
    code, text = _run(env, FakeExtractor({"KESC": "escape"}), limit=2)
    assert code == 1 and "STRAY001.json" in text and ".DS_Store" not in text

# Rerun supersedes one paper at a time and restores the JSON on a non-ok outcome.

def test_rerun_supersedes_each_paper_just_before_its_session_and_restores_on_failure(env):
    tmp, z, cfg = env
    z.item("KA", added="2025-02-01")
    z.item("KB", added="2025-01-01")
    _run(env, limit=2)
    old_a, old_b = _out(cfg, "KA").read_bytes(), _out(cfg, "KB").read_bytes()
    fake = FakeExtractor({"KA": "no_json"})
    _run(env, fake, limit=2, rerun=["KA", "KB"])
    assert f"{CURRENT}/KB.json" in fake.out_seen[0]                    # B untouched while A ran
    assert _out(cfg, "KA").read_bytes() == old_a                   # A failed: its JSON moved back
    assert not list((_vdir(cfg) / "_superseded").glob("KA.*"))
    superseded = list((_vdir(cfg) / "_superseded").glob("KB.*.json"))
    # B ran: its old JSON is the superseded copy, byte for byte, and a new one is in its place.
    assert len(superseded) == 1 and superseded[0].read_bytes() == old_b
    assert _out(cfg, "KB").exists() and _out(cfg, "KB").read_bytes() != b""


# Signals, the lock's process id, stale locks, owner-only removal, the temp sweep.

def test_sigterm_mid_session_cleans_up_and_logs_interrupted(env):
    tmp, z, cfg = env
    z.item("KSIG")
    code, text = _run(env, FakeExtractor({"KSIG": "sigterm"}))
    assert code == 143
    assert not (cfg.data_dir / "library.lock").exists() and not list(session_tmp(cfg.data_dir).iterdir())
    assert _log(cfg)[-1]["type"] == "run" and _log(cfg)[-1]["outcome"] == "interrupted"
    assert not _out(cfg, "KSIG").exists()
    assert _db(cfg).execute("SELECT COUNT(*) FROM failures").fetchone()[0] == 0


def test_sigterm_during_a_rerun_puts_the_old_json_back(env):
    tmp, z, cfg = env
    z.item("KRE")
    _run(env)
    old = _out(cfg, "KRE").read_bytes()
    code, _ = _run(env, FakeExtractor({"KRE": "sigterm"}), rerun=["KRE"])
    assert code == 143 and _out(cfg, "KRE").read_bytes() == old


def _dead_pid() -> int:
    pid = 999_999
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return pid
        except PermissionError:
            pass
        pid -= 1


def test_stale_lock_is_removed_with_a_message(env):
    tmp, z, cfg = env
    z.item("K1")
    cfg.data_dir.mkdir()
    (cfg.data_dir / "library.lock").write_text(f"pid {_dead_pid()} ingest run X\n")
    code, text = _run(env)
    assert code == 0 and "stale lock" in text and not (cfg.data_dir / "library.lock").exists()


def test_lock_records_the_process_id_and_only_the_owner_removes_it(tmp_path):
    path = tmp_path / "library.lock"
    with lock_mod.lock(path, "test"):
        assert path.read_text().startswith(f"pid {os.getpid()} ")
        path.write_text("pid 1 another run\n")                    # someone else's lock now
    assert path.read_text() == "pid 1 another run\n"


def test_old_temp_folders_are_swept_at_run_start(env):
    tmp, z, cfg = env
    z.item("K1")
    old = session_tmp(cfg.data_dir) / "20260101T000000Z"
    old.mkdir(parents=True)
    (old / "K0.pdf").write_bytes(b"%PDF")
    _run(env)
    assert not old.exists()


# A missing claude is exit 2 before the queue; a PDF missing at copy is a non-counting skip.

def test_missing_claude_exits_2_counting_nothing(env, monkeypatch, capsys):
    tmp, z, cfg = env
    z.item("K1")
    monkeypatch.setattr(driver.shutil, "which", lambda name: None)
    out = io.StringIO()
    code = run_ingest(cfg, Options(), fetch=z, out=out, refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    err = capsys.readouterr().err
    # The log path on stdout, the one error line on stderr.
    assert code == 2 and out.getvalue().startswith("Log: ") and out.getvalue().count("\n") == 1
    assert err.count("\n") == 1 and "claude" in err
    assert not (cfg.data_dir / "state.sqlite").exists() and not (cfg.data_dir / "library.lock").exists()


def test_pdf_missing_at_copy_skips_without_counting(env, monkeypatch):
    tmp, z, cfg = env
    z.item("KGONE")
    real = driver.build_inventory

    def build_then_lose_the_file(*args, **kwargs):
        inventory = real(*args, **kwargs)
        shutil.rmtree(tmp / "Zotero" / "storage")
        return inventory

    monkeypatch.setattr(driver, "build_inventory", build_then_lose_the_file)
    fake = FakeExtractor()
    code, text = _run(env, fake)
    assert fake.calls == [] and code == 0 and "Skipped (not counted): KGONE" in text
    assert _db(cfg).execute("SELECT COUNT(*) FROM failures").fetchone()[0] == 0
    assert _db(cfg).execute("SELECT COUNT(*) FROM extractions").fetchone()[0] == 0


# The state row is committed before the run log line.

def test_state_is_recorded_before_the_paper_log_line(env, monkeypatch):
    tmp, z, cfg = env
    z.item("K1")
    rows_at_log = []
    real = driver.append_log

    def spy(path, line):
        if line["type"] == "paper":
            rows_at_log.append(_db(cfg).execute("SELECT COUNT(*) FROM extractions").fetchone()[0])
        real(path, line)

    monkeypatch.setattr(driver, "append_log", spy)
    _run(env)
    assert rows_at_log == [1]


# `zotwise zotero inventory` takes the lock.

def test_zotero_inventory_refuses_while_the_lock_is_held(env):
    tmp, z, cfg = env
    z.item("K1")
    cfg.data_dir.mkdir()
    (cfg.data_dir / "library.lock").write_text(f"pid {os.getpid()} ingest run X\n")
    out = io.StringIO()
    assert run_inventory(cfg, fetch=z, out=out) == 5 and "another zotwise run" in out.getvalue()
    assert not (cfg.data_dir / "zotero" / "inventory.json").exists()



def test_a_serial_run_never_excuses_a_session_write_by_an_earlier_runs_own_write(env):
    import hashlib
    from zotwise.ingest.protected import forget_writes, wrote
    tmp, z, cfg = env
    z.item("KESC", added="2025-02-01")
    stray = _vdir(cfg) / "STALE001.json"
    # An earlier run in this process recorded these bytes at this path as its own write.
    forget_writes()
    wrote(stray, hashlib.sha256(b"stale").hexdigest())

    class Writes(FakeExtractor):
        def __call__(self, argv, cwd, log_path):
            stray.parent.mkdir(parents=True, exist_ok=True)
            stray.write_bytes(b"stale")
            return super().__call__(argv, cwd, log_path)

    code, text = _run(env, Writes(), limit=1)
    forget_writes()
    assert code == 1 and "STALE001.json" in text and "a protected path changed" in text
