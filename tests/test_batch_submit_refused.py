"""A Batch submit that fails. When the API refused the request before making any batch (a 4xx other than a
timeout or a conflict), no batch can exist, so the intent is abandoned at once and its items are free for the next
run. A network error, a timeout or a 5xx may have come after the batch was created, so the intent stays for the
reconcile, which looks the batch up in the account's list and never sends the items twice."""

from typing import Any, Dict, List, Optional

import pytest

from zotwise.batch_api import BatchStore, Request
from zotwise.discovery.triage.apikey import KeyFailure


class StatusError(Exception):
    def __init__(self, status_code: Optional[int]) -> None:
        super().__init__(f"status {status_code}")
        if status_code is not None:
            self.status_code = status_code


class FailingBatches:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def create(self, requests: List[Dict[str, Any]]) -> Dict[str, Any]:
        raise self.exc


class FakeClient:
    def __init__(self, exc: Exception) -> None:
        self.messages = type("M", (), {"batches": FailingBatches(exc)})()


def _requests() -> List[Request]:
    return [Request(f"K{i}", {"model": "m"}, 0.1, 0.2, {"key": f"K{i}"}) for i in (1, 2)]


@pytest.mark.parametrize("status", [400, 413, 422, 429])
def test_a_4xx_refusal_abandons_the_intent_at_once(tmp_path, status):
    store = BatchStore(tmp_path, "ingest")
    with pytest.raises(StatusError):
        store.submit(FakeClient(StatusError(status)), _requests())
    assert store.unsettled() == [] and store.pending_ids() == set()


def test_a_rejected_key_abandons_the_intent_at_once(tmp_path):
    store = BatchStore(tmp_path, "ingest")
    with pytest.raises(KeyFailure):
        store.submit(FakeClient(StatusError(401)), _requests())
    assert store.unsettled() == [] and store.pending_ids() == set()


@pytest.mark.parametrize("exc", [StatusError(408), StatusError(409), StatusError(500), StatusError(529),
                                 StatusError(None), TimeoutError("read timed out"), ConnectionError("reset")])
def test_an_error_that_may_follow_the_create_leaves_the_intent_for_the_reconcile(tmp_path, exc):
    store = BatchStore(tmp_path, "ingest")
    with pytest.raises(type(exc)):
        store.submit(FakeClient(exc), _requests())
    [row] = store.unsettled()
    assert set(row["items"]) == {"K1", "K2"} and store.pending_ids() == {"K1", "K2"}
