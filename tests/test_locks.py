"""The library and discovery locks, the transition from ingest.lock, the lock history and `.wanted`."""

import calendar
import json
import os
import time

import pytest

from zotwise import lock as lock_mod
from zotwise.lock import (BOTH, DISCOVERY, DISCOVERY_LOCK, LIBRARY, LIBRARY_LOCK, LockHeld, held_during, holds,
                           history_path, locks, wanted_by)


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


def test_both_locks_are_taken_library_first_and_released(tmp_path):
    with locks(tmp_path, (DISCOVERY, LIBRARY), "test run", lambda m: None):
        assert (tmp_path / LIBRARY_LOCK).read_text().startswith(f"pid {os.getpid()} test run")
        assert (tmp_path / DISCOVERY_LOCK).exists()
    assert not (tmp_path / LIBRARY_LOCK).exists() and not (tmp_path / DISCOVERY_LOCK).exists()
    events = [(h.lock, h.end is not None) for h in holds(tmp_path)]
    assert events == [(LIBRARY, True), (DISCOVERY, True)] or events == [(DISCOVERY, True), (LIBRARY, True)]
    lines = history_path(tmp_path).read_text().splitlines()
    assert [('"take"' in line, LIBRARY in line) for line in lines[:2]] == [(True, True), (True, False)]


def test_a_held_discovery_lock_releases_the_library_lock_taken_first(tmp_path):
    (tmp_path / DISCOVERY_LOCK).write_text(f"pid {os.getppid()} discovery run X\n")
    with pytest.raises(LockHeld, match="the discovery lock"):
        with locks(tmp_path, BOTH, "ingest", lambda m: None):
            pass
    assert not (tmp_path / LIBRARY_LOCK).exists()


def test_the_two_domains_do_not_block_each_other(tmp_path):
    (tmp_path / LIBRARY_LOCK).write_text(f"pid {os.getppid()} ingest run X\n")
    with locks(tmp_path, (DISCOVERY,), "triage", lambda m: None):
        pass
    with pytest.raises(LockHeld, match="the library lock"):
        with locks(tmp_path, (LIBRARY,), "summaries", lambda m: None):
            pass


def test_a_live_old_ingest_lock_counts_as_both_and_a_stale_one_is_removed(tmp_path):
    (tmp_path / "ingest.lock").write_text(f"pid {os.getppid()} ingest run X\n")
    for domains in ((LIBRARY,), (DISCOVERY,)):
        with pytest.raises(LockHeld, match="started before the two locks"):
            with locks(tmp_path, domains, "x", lambda m: None):
                pass
    (tmp_path / "ingest.lock").write_text(f"pid {_dead_pid()} ingest run X\n")
    told = []
    with locks(tmp_path, (DISCOVERY,), "x", told.append):
        pass
    assert not (tmp_path / "ingest.lock").exists() and "stale lock" in told[0]


def test_held_during_names_another_process_only_while_its_hold_overlaps(tmp_path):
    history_path(tmp_path).parent.mkdir(parents=True)
    other = os.getppid()
    history_path(tmp_path).write_text(
        f'{{"event": "take", "holder": "ingest run", "lock": "library", "pid": {other}, "t": 100.0}}\n'
        f'{{"event": "release", "holder": "ingest run", "lock": "library", "pid": {other}, "t": 200.0}}\n'
        f'{{"event": "take", "holder": "mine", "lock": "library", "pid": {os.getpid()}, "t": 300.0}}\n'
        '{"torn": \n')
    assert held_during(tmp_path, LIBRARY, 150, 400) == f"pid {other} ingest run"
    assert held_during(tmp_path, LIBRARY, 250, 400) is None            # only this process held it then
    assert held_during(tmp_path, DISCOVERY, 0, 400) is None


def test_waiting_writes_the_wanted_file_and_removes_it(tmp_path):
    (tmp_path / DISCOVERY_LOCK).write_text(f"pid {os.getppid()} backlog match\n")
    seen = []

    # wanted_by ignores this process's own file, so the check reads the file itself.
    def sleep_reading(_):
        seen.append((tmp_path / "discovery.lock.wanted").read_text())
        (tmp_path / DISCOVERY_LOCK).unlink()

    with locks(tmp_path, (DISCOVERY,), "discovery run R", lambda m: None, wait=600, poll=60, sleep=sleep_reading):
        assert not (tmp_path / "discovery.lock.wanted").exists()
    assert seen == [f"pid {os.getpid()} discovery run R\n"]
    (tmp_path / "discovery.lock.wanted").write_text(f"pid {os.getppid()} discovery run S\n")
    assert wanted_by(tmp_path, DISCOVERY) == f"pid {os.getppid()} discovery run S"


# ---- monthly history files ----------------------------------------------------------------------------------------

def _line(pid: int, event: str, t: float, lock: str = "library") -> str:
    return json.dumps({"event": event, "holder": "run", "lock": lock, "pid": pid, "t": t}) + "\n"


def _epoch(day: str) -> float:
    return calendar.timegm(time.strptime(day, "%Y-%m-%d %H:%M"))


def test_events_go_to_the_month_file_of_the_event(tmp_path):
    with locks(tmp_path, (LIBRARY,), "test run", lambda m: None):
        pass
    month = time.strftime("%Y-%m", time.gmtime())
    path = tmp_path / "logs" / "lock_history" / f"{month}.jsonl"
    assert path == history_path(tmp_path) and len(path.read_text().splitlines()) == 2
    assert not (tmp_path / "logs" / "lock_history.jsonl").exists()


def test_a_take_removes_months_older_than_the_previous_one_and_moves_the_old_file(tmp_path):
    folder = tmp_path / "logs" / "lock_history"
    folder.mkdir(parents=True)
    now = time.time()
    this = time.strftime("%Y-%m", time.gmtime(now))
    prev = lock_mod._previous_month(this)
    older = lock_mod._previous_month(prev)
    for m in (older, prev, this):
        (folder / f"{m}.jsonl").write_text(_line(1, "take", 1.0))
    (folder / "notes.jsonl").write_text("kept: not a month file\n")
    legacy = tmp_path / "logs" / "lock_history.jsonl"
    legacy.write_text(_line(os.getppid(), "take", now - 60) + _line(os.getppid(), "release", now - 30) + '{"torn": \n')
    with locks(tmp_path, (LIBRARY,), "test run", lambda m: None):
        pass
    assert sorted(p.name for p in folder.iterdir()) == sorted([f"{prev}.jsonl", f"{this}.jsonl", "notes.jsonl"])
    assert not legacy.exists() and not list((tmp_path / "logs").glob("lock_history.jsonl.moving.*"))
    lines = (folder / f"{this}.jsonl").read_text().splitlines()
    assert len(lines) == 1 + 2 + 2          # the line there, the two moved, this take and release
    assert held_during(tmp_path, LIBRARY, now - 45, now - 40) == f"pid {os.getppid()} run"


def test_the_previous_month_is_read_only_near_the_start_of_a_month(tmp_path):
    folder = tmp_path / "logs" / "lock_history"
    folder.mkdir(parents=True)
    other = os.getppid()
    (folder / "2026-11.jsonl").write_text(_line(other, "take", _epoch("2026-11-30 23:00")))
    (folder / "2026-12.jsonl").write_text(_line(other, "release", _epoch("2026-12-01 01:00")))
    early = _epoch("2026-12-01 02:00")
    [h] = holds(tmp_path, now=early)
    assert h.pid == other and h.end == _epoch("2026-12-01 01:00")       # a hold across the month's turn
    assert holds(tmp_path, now=_epoch("2026-12-20 00:00")) == []       # the release alone pairs with nothing


# A scheduled run waiting for a 5-hour window holds no lock, and takes its locks again before the next session.

def test_a_wait_lets_go_of_the_locks_and_takes_them_again(tmp_path):
    from zotwise.lock import Held, lock_path
    held = Held(tmp_path, BOTH, "discovery run r1", lambda m: None)
    held.take()
    files = lambda: (lock_path(tmp_path, LIBRARY).exists(), lock_path(tmp_path, DISCOVERY).exists())  # noqa: E731
    seen = []
    held.wait_unlocked(60, sleep=lambda s: seen.append((s, files())))
    assert seen == [(60, (False, False))]
    assert held.held and files() == (True, True)
    held.release()


def test_a_lock_taken_during_the_wait_is_waited_for_then_given_up(tmp_path):
    from zotwise.lock import Held, lock, lock_path
    held = Held(tmp_path, BOTH, "discovery run r1", lambda m: None)
    held.take()
    other = []

    def meanwhile(seconds):
        # Another run takes the discovery lock while this one waits; it still holds it when this one wakes.
        cm = lock(tmp_path / "discovery.lock", "ingest r2", lambda m: None)
        cm.__enter__()
        other.append(cm)

    with pytest.raises(LockHeld):
        held.wait_unlocked(60, sleep=meanwhile, wait=0, poll=1, lock_sleep=lambda s: None)
    assert not held.held
    # The library lock, taken first in the same retake, is let go again when the discovery lock is not free.
    assert not lock_path(tmp_path, LIBRARY).exists()
    other[0].__exit__(None, None, None)


# An empty lock file: a process stopped between creating the lock and writing its id. Nothing can tell whose it was,
# so it would block every writer for good; once it is old enough that no live run is still writing its id, it is
# treated as a stale lock.

def _empty_lock(tmp_path, age_seconds: float):
    path = tmp_path / LIBRARY_LOCK
    path.write_text("")
    then = time.time() - age_seconds
    os.utime(path, (then, then))
    return path


def test_an_old_empty_lock_is_cleared_as_a_stale_one(tmp_path):
    path = _empty_lock(tmp_path, 120)
    said = []
    with locks(tmp_path, (LIBRARY,), "test run", said.append):
        assert path.read_text().startswith(f"pid {os.getpid()} test run")
    assert any("stale" in m for m in said) and not path.exists()


def test_a_fresh_empty_lock_is_still_held(tmp_path):
    # A run that has just created the file may be about to write its id.
    path = _empty_lock(tmp_path, 1)
    with pytest.raises(LockHeld, match="an empty lock file"):
        with locks(tmp_path, (LIBRARY,), "test run", lambda m: None):
            pass
    assert path.read_text() == ""
    assert lock_mod.held_by(path) == "an empty lock file"


def test_held_by_reads_an_old_empty_lock_as_free(tmp_path):
    path = _empty_lock(tmp_path, 120)
    assert lock_mod.held_by(path) is None
    assert path.exists()                     # left for the next run that takes the lock


def test_a_run_that_fails_to_write_its_id_removes_its_empty_lock(tmp_path, monkeypatch):
    real_write = os.write

    def disk_full(fd, data):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(lock_mod.os, "write", disk_full)
    with pytest.raises(OSError):
        with locks(tmp_path, (LIBRARY,), "test run", lambda m: None):
            pass
    monkeypatch.setattr(lock_mod.os, "write", real_write)
    assert not (tmp_path / LIBRARY_LOCK).exists()


def test_a_lock_not_its_own_is_never_removed_on_the_way_out(tmp_path):
    path = tmp_path / LIBRARY_LOCK
    with locks(tmp_path, (LIBRARY,), "test run", lambda m: None):
        os.link(path, tmp_path / "kept")     # keeps the inode in use, so the new file cannot reuse its number
        path.unlink()
        path.write_text("")                  # another process's, just created
    assert path.exists()
