"""The pool puts a rerun's JSON back when the run is stopped, and the startup repair moves back
superseded JSONs that earlier stopped runs left aside."""

import io
import json
import os
import signal
import sqlite3
import time
from pathlib import Path

import pytest

from zotwise import sessions
from zotwise.ingest import command, orphans
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.protected import forget_writes
from zotwise.refs.run import Clients

from ingest_fakes import CURRENT, FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)
    forget_writes()
    yield
    sessions.configure(sessions.Settings())


@pytest.fixture()
def env(tmp_path: Path):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    return tmp_path, z, config(tmp_path)


class CtrlC(FakeExtractor):
    """Ctrl-C arrives while `key`'s session runs (the signal reaches the parent, as a terminal's would)."""

    def __init__(self, key):
        super().__init__()
        self.key = key

    def __call__(self, argv, cwd, log_path):
        if f"item_key={self.key}" in argv[2]:
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.2)             # the parent raises KeyboardInterrupt while this session still runs
        return super().__call__(argv, cwd, log_path)


def _run(env, extractor=None, **opts):
    tmp, z, cfg = env
    out = io.StringIO()
    code = run_ingest(cfg, Options(**opts), fetch=z, extractor=extractor or FakeExtractor(), out=out,
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    return code, out.getvalue()


def _vdir(cfg) -> Path:
    return cfg.data_dir / "out" / CURRENT


def _out(cfg, key) -> Path:
    return _vdir(cfg) / f"{key}.json"


def _aside(cfg, key):
    folder = _vdir(cfg) / "_superseded"
    return sorted(folder.glob(f"{key}.*.json")) if folder.exists() else []


def _last_run(cfg):
    return [json.loads(ln) for ln in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()][-1]


def _extracted(env, keys):
    tmp, z, cfg = env
    for i, key in enumerate(keys):
        z.item(key, added=f"2024-01-{10 + i:02d}T00:00:00Z")
    assert _run(env, limit=len(keys))[0] == 0
    return {k: _out(cfg, k).read_bytes() for k in keys}


@pytest.mark.parametrize("stop, exit_code", [("sigterm", 143), ("ctrlc", 130)])
def test_a_pool_run_stopped_during_a_rerun_session_puts_the_old_json_back(env, stop, exit_code):
    tmp, z, cfg = env
    old = _extracted(env, ["KRE", "KOK"])
    fake = FakeExtractor({"KRE": "sigterm"}) if stop == "sigterm" else CtrlC("KRE")
    code, text = _run(env, fake, rerun=["KRE"], workers=2)
    assert code == exit_code
    assert _out(cfg, "KRE").read_bytes() == old["KRE"] and not _aside(cfg, "KRE")
    run = _last_run(cfg)
    assert run["outcome"] == "interrupted" and [p.split(" ")[0] for p in run["put_back"]] == ["KRE"]
    assert "KRE: its session was stopped before it ended; the previous JSON is back in out/" in text


def _orphan(cfg, key) -> Path:
    """What a run stopped before the put-back existed (or by SIGKILL) left: the JSON aside, none in out/."""
    aside = _vdir(cfg) / "_superseded" / f"{key}.deadbeef.json"
    aside.parent.mkdir(parents=True, exist_ok=True)
    _out(cfg, key).rename(aside)
    # Its extraction was long before it went aside (a test runs both in the same second, which counts as later).
    with _db(cfg) as conn:
        conn.execute("UPDATE extractions SET extracted_at = '2000-01-01T00:00:00Z' WHERE item_key = ?", (key,))
    return aside


def test_the_startup_repair_moves_an_orphaned_superseded_json_back(env, verbose):
    tmp, z, cfg = env
    old = _extracted(env, ["KORPH"])
    _orphan(cfg, "KORPH")
    code, text = _run(env, dry_run=True)
    assert code == 0 and "KORPH: rerun JSON left aside by a stopped run, would be put back" in text
    assert not _out(cfg, "KORPH").exists()                          # a dry run names it only
    status = io.StringIO()
    command._status(cfg, status)
    assert "Rerun JSONs left aside by a stopped run: 1\n" in status.getvalue()
    assert not _out(cfg, "KORPH").exists()
    code, text = _run(env)
    assert code == 0 and "KORPH: rerun JSON left aside by a stopped run, put back" in text
    assert _out(cfg, "KORPH").read_bytes() == old["KORPH"] and not _aside(cfg, "KORPH")
    assert _last_run(cfg)["queued"] == []                           # extracted again in out/, nothing to run


def _db(cfg) -> sqlite3.Connection:
    return sqlite3.connect(cfg.data_dir / "state.sqlite")


def test_the_startup_repair_leaves_a_paper_extracted_again_since(env):
    tmp, z, cfg = env
    _extracted(env, ["KNEW"])
    aside = _orphan(cfg, "KNEW")
    with _db(cfg) as conn:                                          # an ok extraction recorded after it went aside
        conn.execute("UPDATE extractions SET extracted_at = '2999-01-01T00:00:00Z' WHERE item_key = 'KNEW'")
    assert orphans.find(cfg.out_dir, _db(cfg)) == []
    assert orphans.repair(cfg.out_dir, cfg.data_dir / "state.sqlite", dry_run=False) == []
    assert aside.exists() and not _out(cfg, "KNEW").exists()


def test_an_extraction_in_the_same_second_the_json_went_aside_counts_as_later(env):
    # The rerun's extracted_at is stamped in whole seconds, the move's ctime is not: a rerun that starts in the
    # second its JSON went aside is still after it.
    from datetime import datetime, timezone
    tmp, z, cfg = env
    _extracted(env, ["KSAME"])
    aside = _orphan(cfg, "KSAME")
    same = datetime.fromtimestamp(aside.stat().st_ctime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with _db(cfg) as conn:
        conn.execute("UPDATE extractions SET extracted_at = ? WHERE item_key = 'KSAME'", (same,))
    assert orphans.find(cfg.out_dir, _db(cfg)) == []


def test_the_startup_repair_lists_instead_of_moving_when_a_newer_json_went_to_invalid(env):
    tmp, z, cfg = env
    _extracted(env, ["KINV"])
    aside = _orphan(cfg, "KINV")
    time.sleep(0.01)
    invalid = _vdir(cfg) / "_invalid" / "KINV.20990101T000000Z.json"
    invalid.parent.mkdir(parents=True, exist_ok=True)
    invalid.write_text("{}")
    lines = orphans.repair(cfg.out_dir, cfg.data_dir / "state.sqlite", dry_run=False)
    assert lines == [f"KINV: rerun JSON left aside ({CURRENT}/_superseded/{aside.name}), not moved: "
                     "a newer JSON of KINV is in _invalid/; check by hand"]
    assert aside.exists() and not _out(cfg, "KINV").exists()
