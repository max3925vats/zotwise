"""The session runner's timeout, the usage check before each start, the worker pool, and the
protected check with parallel writers."""

import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from zotwise import sessions
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.protected import Watch, forget_writes, writing
from zotwise.ingest.transcript import read_transcript
from zotwise.lock import LIBRARY, history_path, locks
from zotwise.sessions import STOP_ALL, STOP_STARTING, Settings, Stop, run_pool
from zotwise.usage import Thresholds

REAL_POPEN = subprocess.Popen


@pytest.fixture(autouse=True)
def _clean():
    forget_writes()
    yield
    sessions.configure(Settings())
    forget_writes()


def _sleepy(seconds, log):
    """A work function that records its start and end and sleeps."""
    lock = threading.Lock()
    state = {"now": 0, "peak": 0}

    def work(item):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
            log.append(("start", item))
        time.sleep(seconds[item])
        with lock:
            state["now"] -= 1
        return item
    return work, state


def test_n_sessions_overlap_start_in_queue_order_and_finish_in_finish_order():
    log, finished = [], []
    work, state = _sleepy({"a": 0.8, "b": 0.3, "c": 0.3, "d": 0.05}, log)
    res = run_pool(["a", "b", "c", "d"], work, lambda item, r: finished.append(r), workers=3)
    assert state["peak"] == 3 and res.stopped is None and res.not_started == []
    assert [i for _, i in log] == ["a", "b", "c", "d"]
    assert finished[-1] == "a" and set(finished) == {"a", "b", "c", "d"}


def test_one_worker_is_the_plain_loop_in_the_calling_thread():
    threads = []
    run_pool([1, 2], lambda i: threads.append(threading.current_thread()), lambda i, r: None, workers=1)
    assert threads == [threading.current_thread()] * 2


def test_the_usage_check_stops_new_starts_and_running_ones_finish():
    log, finished = [], []
    work, _ = _sleepy({k: 0.1 for k in "abcde"}, log)
    calls = []

    def before():
        calls.append(1)
        return "usage threshold: weekly 61% >= 60%" if len(calls) > 2 else None

    res = run_pool(list("abcde"), work, lambda item, r: finished.append(r), workers=2, before_start=before)
    assert sorted(finished) == ["a", "b"] and res.not_started == ["c", "d", "e"]
    assert res.usage_stopped and res.stopped.startswith("usage threshold")


def test_a_stop_lets_running_sessions_finish_and_stop_all_kills_them(monkeypatch):
    killed = []
    monkeypatch.setattr(sessions, "kill_all", lambda: killed.append(1) or 0)
    log = []
    work, _ = _sleepy({"a": 0.05, "b": 0.3, "c": 0.3, "d": 0.01}, log)
    res = run_pool(list("abcd"), work, lambda item, r: Stop(STOP_STARTING, "3 failures") if item == "a" else None,
                   workers=3)
    assert res.stopped == "3 failures" and res.not_started == ["d"] and not killed
    res = run_pool(list("abcd"), work, lambda item, r: Stop(STOP_ALL, "changed") if item == "a" else None, workers=3)
    assert res.killed and killed and sorted(res.after_stop_all) == ["b", "c"]


def test_an_error_in_the_parent_kills_every_live_session(monkeypatch):
    killed = []
    monkeypatch.setattr(sessions, "kill_all", lambda: killed.append(1) or 0)

    def done(item, r):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_pool([0.01, 0.2], time.sleep, done, workers=2)
    assert killed


def test_a_timeout_kills_the_whole_process_group_and_keeps_the_transcript(tmp_path, monkeypatch):
    monkeypatch.setattr(extract_mod.subprocess, "Popen", REAL_POPEN)
    sessions.configure(Settings(timeout_minutes=1.5 / 60))
    child = tmp_path / "child.pid"
    script = f'echo \'{{"type":"system","subtype":"init"}}\'; sleep 60 & echo $! > {child}; wait'
    log = tmp_path / "s.log"
    started = time.monotonic()
    code = extract_mod.run_claude(["bash", "-c", script], tmp_path, log)
    assert code == extract_mod.TIMEOUT_EXIT and time.monotonic() - started < 20
    text = log.read_text()
    assert '"subtype":"init"' in text and json.loads(text.splitlines()[-1])["type"] == "zotwise_timeout"
    pid = int(child.read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("the session's child outlived the timeout")
    t = read_transcript(text)
    assert not t.clean(code) and t.ending(code) == "timed out after 0.025 minutes" and t.limit is None
    assert sessions.live_count() == 0


def test_a_timed_out_extraction_fails_with_the_reason(tmp_path):
    t = read_transcript('{"type":"rate_limit_event","rate_limit_info":{"status":"rejected"}}\n'
                        '{"type":"zotwise_timeout","minutes":45}\n')
    assert t.timeout == "timed out after 45 minutes" and t.limit is None and t.ending(124) == t.timeout


def _watched(tmp_path: Path):
    data = tmp_path / "data"
    (data / "out").mkdir(parents=True)
    (data / "state.sqlite").write_text("v0")
    return data, (data / "out", data / "state.sqlite")


def test_the_parents_own_writes_never_fail_a_running_session(tmp_path):
    data, paths = _watched(tmp_path)
    watch = Watch.start(paths, data)
    with writing(data / "state.sqlite", data / "out" / "K.json"):
        (data / "state.sqlite").write_text("v1 longer")
        (data / "out" / "K.json").write_text("{}")
    assert watch.finish().changed == []
    # A session writing the same path after the parent's write is a change again.
    watch = Watch.start(paths, data)
    with writing(data / "state.sqlite"):
        (data / "state.sqlite").write_text("v2")
    (data / "state.sqlite").write_text("v3 by the session")
    assert watch.finish().changed == ["state.sqlite"]


def test_a_change_while_another_process_held_the_library_lock_is_a_warning(tmp_path):
    data, paths = _watched(tmp_path)
    watch = Watch.start(paths, data)
    history_path(data).parent.mkdir(parents=True, exist_ok=True)
    other = os.getppid()
    with history_path(data).open("a") as fh:
        fh.write(json.dumps({"event": "take", "holder": "ingest run X", "lock": LIBRARY, "pid": other,
                             "t": time.time()}) + "\n")
    (data / "out" / "K.json").write_text("{}")
    v = watch.finish()
    assert v.changed == [] and "ingest run X held the library lock" in v.warning and "out/K.json" in v.warning


def test_a_change_while_the_library_lock_was_free_or_ours_fails(tmp_path):
    data, paths = _watched(tmp_path)
    with locks(data, (LIBRARY,), "this run", lambda m: None):
        watch = Watch.start(paths, data)
        (data / "out" / "K.json").write_text("{}")
        v = watch.finish()
    assert v.changed == ["out/K.json"] and v.warning is None


def _usage_log(root: Path, five: float, week: float) -> None:
    resets = time.time() + 3600
    event = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
        "five_hour": {"utilization": five, "resetsAt": resets}, "seven_day": {"utilization": week, "resetsAt": resets}}}}
    (root / "logs").mkdir(parents=True, exist_ok=True)
    (root / "logs" / "K.log").write_text(json.dumps(event) + "\n")


def test_usage_is_read_with_one_worker_too_unless_both_caps_are_100(tmp_path):
    # Every run checks; only both caps at 100 (or no data folder) turn the check off.
    _usage_log(tmp_path, 0.5, 0.65)
    assert Settings(workers=1).usage_check() is None
    assert Settings(workers=1, thresholds=Thresholds(100, 100), usage_root=tmp_path).usage_check() is None
    check = Settings(workers=1, usage_root=tmp_path).usage_check()
    assert check is not None and "weekly 65% >= 60%" in check()
    check = Settings(workers=2, usage_root=tmp_path).usage_check()
    assert check is not None and "weekly 65% >= 60%" in check()
    check = Settings(workers=1, thresholds=Thresholds(90, 70), usage_root=tmp_path).usage_check()
    assert check is not None and check() is None
    _usage_log(tmp_path, 0.95, 0.1)
    assert "5-hour 95%" in check()


def test_no_session_starts_once_the_run_is_stopping(tmp_path, monkeypatch):
    # Review of h59: a worker still preparing when the run stops never starts its session.
    monkeypatch.setattr(extract_mod.subprocess, "Popen", REAL_POPEN)
    sessions.kill_all()
    log = tmp_path / "s.log"
    assert extract_mod.run_claude(["bash", "-c", "echo started"], tmp_path, log) == extract_mod.STOPPED_EXIT
    assert "no session started" in log.read_text() and sessions.live_count() == 0
    sessions.configure(Settings())                     # a new command starts sessions again
    assert extract_mod.run_claude(["bash", "-c", "echo started"], tmp_path, log) == 0


def test_a_worker_error_still_stores_what_finished_with_it(monkeypatch):
    # All three finish before the pool looks, so they come back together, bad between the two in queue order:
    # the error is raised only after ok2, which finished with it, is stored too.
    from concurrent.futures import ALL_COMPLETED, wait as real_wait
    monkeypatch.setattr(sessions, "wait", lambda fs, return_when=None: real_wait(fs, return_when=ALL_COMPLETED))
    finished = []

    def work(item):
        if item == "bad":
            raise RuntimeError("boom")
        return item

    with pytest.raises(RuntimeError):
        run_pool(["ok1", "bad", "ok2"], work, lambda i, r: finished.append(r), workers=3)
    assert finished == ["ok1", "ok2"]


def test_a_hold_left_by_a_dead_process_does_not_excuse_a_reused_pid(tmp_path):
    from zotwise.lock import held_during
    history_path(tmp_path).parent.mkdir(parents=True)
    other = os.getppid()          # alive, but the lock file does not name it: a reused pid
    history_path(tmp_path).write_text(json.dumps({"event": "take", "holder": "ingest run", "lock": LIBRARY,
                                                  "pid": other, "t": 1.0}) + "\n")
    assert held_during(tmp_path, LIBRARY, 10, 20) is None
    (tmp_path / "library.lock").write_text(f"pid {other} ingest run\n")
    assert held_during(tmp_path, LIBRARY, 10, 20) == f"pid {other} ingest run"
