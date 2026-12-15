"""The shared Batch API round of the skill kinds: one wait deadline for every open batch, and key or package errors
after the lock is released end the round with a reason, never a traceback. No network: a fake client and clock."""

from pathlib import Path
from typing import Any, Dict, List

from zotwise.batch_api import ApiRun, BatchStore, Request
from zotwise.discovery.triage.apikey import REJECTED, KeyFailure
from zotwise.lock import Held
from zotwise.skill_batch import send_and_collect


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class Batches:
    def __init__(self, ended: bool = False, fail_on: str = "") -> None:
        self.ended, self.fail_on = ended, fail_on
        self.created: List[Any] = []
        self.retrieved: List[str] = []

    def create(self, requests: Any) -> Dict[str, str]:
        self.created.append(requests)
        return {"id": f"msgbatch_new{len(self.created)}"}

    def retrieve(self, batch_id: str) -> Dict[str, str]:
        self.retrieved.append(batch_id)
        if self.fail_on == "retrieve":
            raise KeyFailure(REJECTED)
        return {"processing_status": "ended" if self.ended else "in_progress"}

    def results(self, batch_id: str) -> List[Any]:
        return []

    def list(self, **kw: Any) -> List[Any]:
        return []


class Client:
    def __init__(self, batches: Batches) -> None:
        self.messages = type("M", (), {})()
        self.messages.batches = batches


def _open_batches(data_dir: Path, n: int) -> None:
    store = BatchStore(data_dir, "summaries")
    for i in range(n):
        store.record(f"msgbatch_old{i}", [Request(f"c{i}", {}, 0.1, 0.2, {"key": f"k{i}"})])


def test_open_batches_share_one_deadline(tmp_path: Path) -> None:
    _open_batches(tmp_path, 3)
    clock = Clock()
    api = ApiRun(cap=1.0, max_wait_hours=1.0, client=Client(Batches()), sleep=clock.sleep, clock=clock,
                 poll_minutes=5)
    rnd = send_and_collect("summaries", tmp_path, [], None, api, "concept", tmp_path / "logs", lambda m: None)
    # Three batches never ending wait one hour in all, not an hour each.
    assert clock.now <= 3600 + 5 * 60
    assert len(rnd.still_open) == 3


def test_key_rejected_while_polling_stops_the_round_and_retakes_the_lock(tmp_path: Path) -> None:
    _open_batches(tmp_path, 1)
    clock = Clock()
    api = ApiRun(cap=1.0, max_wait_hours=1.0, client=Client(Batches(fail_on="retrieve")), sleep=clock.sleep,
                 clock=clock)
    with Held(tmp_path, ["library"], "test", notify=lambda m: None) as held:
        rnd = send_and_collect("summaries", tmp_path, [], held, api, "concept", tmp_path / "logs", lambda m: None)
        assert held.held
    assert rnd.stopped == REJECTED
    assert rnd.replies == []
    assert rnd.still_open == ["msgbatch_old0"]
