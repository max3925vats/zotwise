"""Ingest with several sessions at once, the usage check before each start, and the stops."""

import io
import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from zotwise import sessions
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.extract import FAILED, OK, SKIPPED
from zotwise.ingest.protected import forget_writes
from zotwise.refs.run import Clients
from zotwise.session_tmp import session_tmp

from refs_fakes import FakeCrossref, FakeOpenAlex
from ingest_fakes import CURRENT, FakeExtractor, FakeZotero, config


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


class Sleepy(FakeExtractor):
    """FakeExtractor whose sessions take `seconds[key]` (default 0.05) and that records how many ran at once."""

    def __init__(self, behaviour=None, seconds=None, together=()):
        super().__init__(behaviour)
        self.seconds = seconds or {}
        # Sessions of these keys wait for each other inside the session: they can only all arrive if they overlap.
        self.together = set(together)
        self.barrier = threading.Barrier(len(together), timeout=10) if together else None
        self.now = self.peak = 0
        self.finish_order = []
        self._lock = threading.Lock()

    def __call__(self, argv, cwd, log_path):
        key = argv[2].split("item_key=")[1].split()[0]
        with self._lock:
            self.now += 1
            self.peak = max(self.peak, self.now)
        if self.barrier is not None and key in self.together:
            self.barrier.wait()
        time.sleep(self.seconds.get(key, 0.05))
        try:
            return super().__call__(argv, cwd, log_path)
        finally:
            with self._lock:
                self.now -= 1
                self.finish_order.append(key)


def _run(env, extractor, **opts):
    tmp, z, cfg = env
    out = io.StringIO()
    code = run_ingest(cfg, Options(**opts), fetch=z, extractor=extractor, out=out,
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    return code, out.getvalue()


def _log(cfg):
    return [json.loads(line) for line in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()]


def _items(z, keys):
    for i, key in enumerate(keys):
        z.item(key, added=f"2024-01-{10 + i:02d}T00:00:00Z")     # newest last, so the queue is reversed


def test_three_workers_overlap_and_the_parents_writes_fail_no_session(env):
    tmp, z, cfg = env
    _items(z, ["K1", "K2", "K3", "K4", "K5"])
    fake = Sleepy(seconds={"K5": 0.4}, together=("K5", "K4", "K3"))
    code, text = _run(env, fake, workers=3)
    assert code == 0 and fake.peak == 3
    assert "protected path" not in text and "3 workers" in text
    lines = _log(cfg)
    papers = [ln for ln in lines if ln["type"] == "paper"]
    assert {p["item_key"] for p in papers} == {"K1", "K2", "K3", "K4", "K5"}
    assert all(p["outcome"] == OK for p in papers)
    assert lines[-1]["outcomes"] == {OK: 5} and lines[-1]["workers"] == 3
    # The queue starts newest first (K5) but K5 finishes last: lines print in finish order.
    assert fake.finish_order[-1] == "K5" and papers[-1]["item_key"] == "K5"
    for key in ("K1", "K5"):
        assert (cfg.data_dir / "out" / CURRENT / f"{key}.json").exists()
    assert not list(session_tmp(cfg.data_dir).iterdir())


def _usage(cfg, five, week):
    resets = time.time() + 3600
    (cfg.data_dir / "logs").mkdir(parents=True, exist_ok=True)
    (cfg.data_dir / "logs" / "usage.log").write_text(json.dumps({"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "unifiedWindows": {"five_hour": {"utilization": five, "resetsAt": resets},
                                                "seven_day": {"utilization": week, "resetsAt": resets}}}}) + "\n")


def test_a_usage_threshold_starts_nothing_and_exits_3_with_the_papers_still_queued(env):
    tmp, z, cfg = env
    _items(z, ["K1", "K2"])
    _usage(cfg, 0.2, 0.7)
    fake = Sleepy()
    code, text = _run(env, fake, workers=2)
    assert code == 3 and fake.calls == [] and "usage threshold" in text and "weekly 70% >= 60%" in text
    assert [ln["type"] for ln in _log(cfg)] == ["run"]
    # A higher threshold passed down (as auto_run.sh does) lets the run go, with one worker too.
    code, _ = _run(env, Sleepy(), workers=1, weekly_max=80)
    assert code == 0 and _log(cfg)[-1]["outcomes"] == {OK: 2}


def test_a_usage_limit_lets_running_sessions_finish_and_leaves_its_paper_queued(env):
    tmp, z, cfg = env
    _items(z, ["K1", "K2", "K3", "K4"])
    fake = Sleepy({"K4": "limit"}, seconds={"K4": 0.01, "K3": 0.3})
    code, text = _run(env, fake, workers=2)
    assert code == 3
    papers = {ln["item_key"]: ln["outcome"] for ln in _log(cfg) if ln["type"] == "paper"}
    assert papers == {"K4": "usage_limit", "K3": OK}       # K3 was running; nothing new started after K4
    run = _log(cfg)[-1]
    assert run["stopped"].startswith("usage or rate limit at K4")
    code, again = _run(env, Sleepy(), workers=2)
    assert code == 0, again
    assert {ln["item_key"] for ln in _log(cfg) if ln["type"] == "paper"} >= {"K1", "K2", "K4"}


def test_a_session_writing_out_stops_the_running_ones_and_skips_them(env):
    # The papers running beside the change are stopped for something that says nothing about them: skipped, with
    # the reason kept, so they count toward no failure hold. The session that first saw the change fails.
    tmp, z, cfg = env
    _items(z, ["K1", "K2", "K3"])
    fake = Sleepy({"K3": "escape"}, seconds={"K3": 0.01, "K2": 0.3, "K1": 0.3})
    code, text = _run(env, fake, workers=3)
    assert code == 1
    papers = {ln["item_key"]: ln for ln in _log(cfg) if ln["type"] == "paper"}
    assert set(papers) == {"K1", "K2", "K3"}
    assert papers["K3"]["outcome"] == FAILED and "protected path changed" in papers["K3"]["reason"]
    for key in ("K1", "K2"):
        assert papers[key]["outcome"] == SKIPPED and "first seen in K3's session" in papers[key]["reason"]
    conn = sqlite3.connect(cfg.data_dir / "state.sqlite")
    try:
        counted = {k for (k,) in conn.execute("SELECT item_key FROM failures")}
    finally:
        conn.close()
    assert counted == {"K3"}
    run = _log(cfg)[-1]
    assert "cannot be pinned to one session" in run["stopped"] and "K1" in run["stopped"]
    assert not (cfg.data_dir / "out" / CURRENT / "K1.json").exists()


def test_lines_print_in_finish_order_and_the_run_line_keeps_queue_order(env):
    tmp, z, cfg = env
    _items(z, ["K1", "K2", "K3"])
    # All three are running together; K3, first in the queue, then takes longest.
    fake = Sleepy(seconds={"K3": 0.6}, together=("K1", "K2", "K3"))
    code, text = _run(env, fake, workers=3)
    assert code == 0 and fake.finish_order[-1] == "K3"
    printed = [line.split()[1] for line in text.splitlines() if line.startswith("ok ")]
    assert printed[-1] == "K3" and _log(cfg)[-1]["queued"] == ["K3", "K2", "K1"]


class WritesOutside(Sleepy):
    """K2's transcript shows a Write to a path outside its folder that it never actually made."""

    def __call__(self, argv, cwd, log_path):
        code = super().__call__(argv, cwd, log_path)
        if "item_key=K2 " in argv[2] or argv[2].rstrip().endswith("item_key=K2"):
            stray = {"type": "assistant", "message": {"model": "m", "content": [
                {"type": "tool_use", "id": "w1", "name": "Write",
                 "input": {"file_path": str(cwd.parent.parent / "elsewhere.json"), "content": "x"}}]}}
            lines = log_path.read_text().splitlines()
            log_path.write_text("\n".join([lines[0], json.dumps(stray), *lines[1:]]) + "\n")
        return code


def test_a_transcript_write_outside_the_folder_fails_only_that_paper(env):
    tmp, z, cfg = env
    _items(z, ["K1", "K2", "K3"])
    code, text = _run(env, WritesOutside(), workers=2)
    papers = {ln["item_key"]: ln for ln in _log(cfg) if ln["type"] == "paper"}
    assert papers["K2"]["outcome"] == FAILED and papers["K2"]["reason"].startswith("wrote outside its folder: ")
    assert papers["K1"]["outcome"] == OK and papers["K3"]["outcome"] == OK
    assert not (cfg.data_dir / "out" / CURRENT / "K2.json").exists()
