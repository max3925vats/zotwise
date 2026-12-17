"""Edits of a lock's `.wanted` file are taken one at a time: a waiter's append and a leaver's rewrite never
interleave, so no live line is lost and no removed line is put back. Files and threads only; nothing is locked."""

import os
import threading
import time
from pathlib import Path

import pytest

from zotwise import lock as lk

pytestmark = pytest.mark.timeout(30)


def _w(tmp_path: Path) -> Path:
    return lk.wanted_path(lk.lock_path(tmp_path, "library"))


def test_a_rewrite_waits_for_an_edit_under_way(tmp_path: Path) -> None:
    w = _w(tmp_path)
    w.write_text(f"pid {os.getpid()} me\npid {os.getppid()} other waiter\n")
    done = threading.Event()
    with lk._editing_wanted(w):
        t = threading.Thread(target=lambda: (lk._unwant(w, f"pid {os.getpid()} me"), done.set()))
        t.start()
        time.sleep(0.3)
        # The other edit is still under way: the rewrite has not read the file yet.
        assert not done.is_set()
        # That edit adds a third waiter, as an append would.
        with w.open("a") as f:
            f.write(f"pid {os.getppid()} third waiter\n")
    t.join(10)
    assert done.is_set()
    # The rewrite read the file after the append, so the appended line survives it.
    assert w.read_text().splitlines() == [f"pid {os.getppid()} other waiter", f"pid {os.getppid()} third waiter"]


def test_an_append_waits_for_a_rewrite_under_way(tmp_path: Path) -> None:
    w = _w(tmp_path)
    entered = threading.Event()
    with lk._editing_wanted(w):
        def wait_in() -> None:
            with lk._wanting(lk.lock_path(tmp_path, "library"), "late waiter"):
                entered.set()
        t = threading.Thread(target=wait_in)
        t.start()
        time.sleep(0.3)
        assert not entered.is_set() and not w.exists()
    t.join(10)
    assert entered.is_set()


def test_an_edit_left_by_a_killed_process_is_taken_over(tmp_path: Path) -> None:
    w = _w(tmp_path)
    w.write_text(f"pid {os.getpid()} me\n")
    guard = lk._wanted_guard(w)
    guard.write_text("")
    old = time.time() - 60
    os.utime(guard, (old, old))
    lk._unwant(w, f"pid {os.getpid()} me")
    assert not w.exists() and not guard.exists()
