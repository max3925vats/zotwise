"""`zotwise logs status` and `zotwise logs slim`: sizes by kind, a dry run that writes nothing, and --apply
slimming every transcript but the ask eval's, the recent ones and those under a lock held now."""

import io
import json
import os
import time
from pathlib import Path

import pytest

from zotwise.lock import DISCOVERY, LIBRARY, lock_path, locks
from zotwise.logs.command import run_slim, run_status
from zotwise.logs.inventory import any_unslimmed, kinds, size_text, total_size

from ingest_fakes import config

PAGE = "Dynamic binding capacity fell at short residence time. " * 500
OLD = time.time() - 2 * 86400


def _transcript(path: Path, old: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    events = [{"type": "assistant", "message": {"model": "m", "content": [
                  {"type": "tool_use", "id": "r1", "name": "Read", "input": {"file_path": "K.pdf"}}]}},
              {"type": "user", "message": {"content": [
                  {"type": "tool_result", "tool_use_id": "r1", "is_error": False, "content": PAGE}]},
               "tool_use_result": {"file": {"content": PAGE}}},
              {"type": "result", "subtype": "success", "is_error": False, "result": "ok"}]
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    if old:
        os.utime(path, (OLD, OLD))
    return path


@pytest.fixture()
def env(tmp_path):
    cfg = config(tmp_path)
    d = cfg.data_dir
    paths = {
        "extraction": _transcript(d / "logs" / "0.6.1" / "K1.log"),
        "retry": _transcript(d / "logs" / "0.6.1" / "K1.20261101T000000Z.log"),
        "old_version": _transcript(d / "logs" / "0.5.2" / "K2.log"),
        "equations": _transcript(d / "logs" / "equations" / "r1-1.log"),
        "summaries": _transcript(d / "logs" / "summaries" / "r1-1.log"),
        "triage": _transcript(d / "logs" / "triage" / "b1.log"),
        "consolidate": _transcript(d / "logs" / "consolidate" / "r1.log"),
        "experiment": _transcript(d / "experiments" / "e1" / "arm" / "K1.1.log"),
        "recent": _transcript(d / "logs" / "0.6.1" / "K9.log", old=False),
        "ask_eval": _transcript(d / "ask_eval" / "v1" / "1.jsonl"),
    }
    (d / "logs" / "runs").mkdir(parents=True)
    (d / "logs" / "runs" / "x.log").write_text("a run\n")
    (d / "logs" / "ask").mkdir()
    (d / "logs" / "ask" / "2026-11-30.log").write_text("tool search\n")
    (d / "run_log.jsonl").write_text("{}\n")
    (d / "auto_run.log").write_text("auto\n")
    return cfg, paths


def _bytes(paths):
    return {k: p.read_bytes() for k, p in paths.items()}


def test_kinds_put_transcripts_first_and_never_the_ask_eval(env):
    cfg, _ = env
    got = {k.label: (len(k.files), k.transcripts) for k in kinds(cfg.data_dir)}
    assert got["extraction 0.5.2"] == (1, True) and got["extraction 0.6.1"] == (3, True)
    assert list(got)[:2] == ["extraction 0.5.2", "extraction 0.6.1"]
    for label in ("equations", "summaries", "triage", "consolidate", "experiments"):
        assert got[label] == (1, True), label
    assert got["ask eval"] == (1, False) and got["ask server"] == (1, False) and got["runs"] == (1, False)
    assert got["run_log.jsonl"] == (1, False) and got["auto_run.log"] == (1, False)


def test_status_reads_only_and_names_the_saving(env):
    cfg, paths = env
    before = _bytes(paths)
    out = io.StringIO()
    assert run_status(cfg, out) == 0
    text = out.getvalue()
    assert _bytes(paths) == before
    assert text.splitlines()[0].startswith(f"Logs under {cfg.data_dir}: ")
    assert "extraction 0.6.1" in text and "3 not slimmed" in text and "(never slimmed)" in text
    assert text.splitlines()[-1].startswith("Slimming 9 transcripts would save ")


def test_dry_run_writes_nothing(env):
    cfg, paths = env
    before = _bytes(paths)
    out = io.StringIO()
    assert run_slim(cfg, False, out) == 0
    assert _bytes(paths) == before
    assert "Dry run: 8 transcripts would be slimmed" in out.getvalue()
    assert "skipped: 1" in out.getvalue()


def test_apply_slims_all_but_the_ask_eval_and_the_recent(env):
    cfg, paths = env
    before = _bytes(paths)
    out = io.StringIO()
    assert run_slim(cfg, True, out) == 0
    after = _bytes(paths)
    for key in ("extraction", "retry", "old_version", "equations", "summaries", "triage", "consolidate",
                "experiment"):
        assert len(after[key]) < len(before[key]) / 5, key
        assert paths[key].stat().st_mtime == pytest.approx(OLD, abs=1), key
    assert after["recent"] == before["recent"] and after["ask_eval"] == before["ask_eval"]
    assert "Slimmed 8 transcripts" in out.getvalue() and "1 skipped" in out.getvalue()
    out = io.StringIO()
    assert run_slim(cfg, True, out) == 0 and "Slimmed 0 transcripts" in out.getvalue()


def test_apply_refuses_while_the_discovery_lock_is_held(env):
    cfg, paths = env
    before = _bytes(paths)
    out = io.StringIO()
    # Held by another live process (a lock this process holds counts as its own): a triage run may be writing its
    # transcripts, and one checked free at the start could be taken while slimming, so --apply takes both locks.
    lock_path(cfg.data_dir, DISCOVERY).write_text(f"pid {os.getppid()} discovery triage run1\n")
    assert run_slim(cfg, True, out) == 5
    assert _bytes(paths) == before


def test_apply_refuses_while_the_library_lock_is_held(env):
    cfg, paths = env
    before = _bytes(paths)
    out = io.StringIO()
    with locks(cfg.data_dir, (LIBRARY,), "an ingest run"):
        assert run_slim(cfg, True, out) == 5
    assert _bytes(paths) == before


def test_unslimmed_check_and_total(env):
    cfg, paths = env
    assert any_unslimmed(cfg.data_dir)
    total = total_size(cfg.data_dir)
    assert total == sum(p.stat().st_size for k in kinds(cfg.data_dir) for p in k.files)
    paths["recent"].unlink()
    run_slim(cfg, True, io.StringIO())
    assert not any_unslimmed(cfg.data_dir) and total_size(cfg.data_dir) < total


def test_size_text():
    assert size_text(512) == "512 B" and size_text(2048) == "2.0 KB" and size_text(5 * (1 << 30)) == "5.0 GB"
