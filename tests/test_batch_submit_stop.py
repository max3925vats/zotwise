"""A stop that arrives while a Batch API batch is being submitted ends the command with one stop line naming the
batch it recorded, exit 128 + the signal, and no traceback: the submit finishes and is recorded first, and the
next run collects the batch. Through the real CLI entry, with a fake Batch API client that is sent the signal
while it creates the batch. No network, no Keychain."""

import itertools
import json
import os
import signal
from pathlib import Path

import pytest

import zotwise.summaries.command as summaries_command
import zotwise.summaries.run as summaries_run
from zotwise.batch_api import ApiRun
from zotwise.batch_intent import deferred_signals
from zotwise.cli import main
from zotwise.ingest import extract as extract_mod
from zotwise.lock import LIBRARY, Interrupted, held_by, lock_path

from skill_api_fakes import FakeSkillClient
from summaries_fakes import default_make, dump, library, packet_keys, rows


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def _make(folder: Path) -> str:
    return dump([default_make(r, packet_keys((folder / "packets" / r["packet"]).read_text())) for r in rows(folder)])


def test_a_signal_during_a_summaries_submit_names_the_recorded_batch(tmp_path, monkeypatch, capsys):
    cfg, _, _ = library(tmp_path)
    client = FakeSkillClient(_make, cfg.summary_model)
    create = client.messages.batches.create

    def create_then_stopped(requests):
        os.kill(os.getpid(), signal.SIGTERM)       # the stop arrives in the middle of the submit
        return create(requests)

    client.messages.batches.create = create_then_stopped
    tick = itertools.count(step=3600)
    api = ApiRun(cap=50.0, max_wait_hours=6, client=client, sleep=lambda s: None, clock=lambda: float(next(tick)))
    monkeypatch.setattr(summaries_command, "load_config", lambda *a, **k: cfg)
    monkeypatch.setattr(summaries_run, "api_run", lambda *a, **k: api)
    code = main(["summaries", "--route", "batch_api"])
    err = capsys.readouterr().err
    assert code == 128 + signal.SIGTERM
    assert "Traceback" not in err
    assert "Interrupted (SIGTERM)" in err and "batch msgbatch_1 was submitted and recorded" in err
    rows_ = [json.loads(x) for x in (cfg.data_dir / "summaries_batches.jsonl").read_text().splitlines()]
    assert any(r.get("batch_id") == "msgbatch_1" for r in rows_)
    assert held_by(lock_path(cfg.data_dir, LIBRARY)) is None
    log = max((cfg.data_dir / "logs" / "runs").glob("*summaries.log"), key=lambda p: p.stat().st_mtime)
    # The interrupted line, then the exit code every command ends its run log with.
    *_, stop, code = log.read_text().strip().splitlines()
    assert stop.split(": ", 1)[-1].startswith("interrupted (SIGTERM)") and code == "exit: 143"


def test_a_deferred_stop_names_the_batch_only_once_recorded():
    with pytest.raises(Interrupted) as before:
        with deferred_signals():
            os.kill(os.getpid(), signal.SIGTERM)
    assert before.value.detail == ""
    with pytest.raises(Interrupted) as after:
        with deferred_signals() as deferred:
            os.kill(os.getpid(), signal.SIGTERM)
            deferred.recorded = "msgbatch_9"
    assert "msgbatch_9" in after.value.detail and after.value.signum == signal.SIGTERM
