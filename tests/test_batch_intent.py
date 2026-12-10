"""A batch cannot be submitted without a record. The intent is written first, signals wait
over the submit and its record, and an orphan intent is reconciled against the account's batches."""

import os
import signal
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import pytest

from zotwise.batch_api import BatchStore, Request, collect
from zotwise.batch_intent import UNRECONCILED, deferred_signals
from zotwise.discovery.store import open_store, store_path
from zotwise.discovery.triage.apirun import now_iso, reconcile_intents
from zotwise.discovery.triage.store import (BatchRecord, ensure_tables, in_pending, intents, pending_batches,
                                             record_intent)
from zotwise.lock import Interrupted


class FakeBatches:
    """`listed`: what batches.list returns, newest first; `results`: custom ids by batch id."""

    def __init__(self, listed: Optional[List[Dict[str, Any]]] = None, on_create=None):
        self.listed = listed or []
        self.results_of: Dict[str, List[str]] = {b["id"]: b.pop("ids") for b in self.listed if "ids" in b}
        self.on_create = on_create
        self.created: List[List[Dict[str, Any]]] = []
        self.results_calls: List[str] = []

    def create(self, requests):
        self.created.append(requests)
        if self.on_create is not None:
            self.on_create()
        bid = f"msgbatch_new{len(self.created)}"
        self.results_of[bid] = [r["custom_id"] for r in requests]
        return {"id": bid}

    def list(self, limit=100):
        return iter(self.listed)

    def results(self, batch_id):
        self.results_calls.append(batch_id)
        for cid in self.results_of[batch_id]:
            yield {"custom_id": cid, "result": {"type": "succeeded", "message": {"content": []}}}


class FakeClient:
    def __init__(self, batches: FakeBatches):
        self.messages = type("M", (), {"batches": batches})()


def _requests(n: int = 3) -> List[Request]:
    return [Request(f"K{i}", {"model": "m"}, 0.1, 0.2, {"key": f"K{i}"}) for i in range(1, n + 1)]


def _batch(bid: str, at: datetime, n: int = 3, ids: Optional[List[str]] = None, status: str = "ended") -> Dict[str, Any]:
    return {"id": bid, "created_at": at.isoformat(), "processing_status": status,
            "request_counts": {"processing": 0, "succeeded": n, "errored": 0, "canceled": 0, "expired": 0},
            "ids": ids if ids is not None else [f"K{i}" for i in range(1, n + 1)]}


def _orphan(tmp_path) -> BatchStore:
    """An intent with no submitted row: the run died between batches.create and the record."""
    store = BatchStore(tmp_path, "summaries")
    store.intend(_requests(), {"run_id": "r1"})
    return store


def test_a_signal_during_submit_is_raised_after_the_record(tmp_path):
    store = BatchStore(tmp_path, "summaries")
    batches = FakeBatches(on_create=lambda: os.kill(os.getpid(), signal.SIGINT))
    with pytest.raises(Interrupted) as caught:
        store.submit(FakeClient(batches), _requests())
    assert str(caught.value) == "SIGINT"
    [row] = store.pending()
    assert row["batch_id"] == "msgbatch_new1" and set(row["items"]) == {"K1", "K2", "K3"} and row["intent"]
    assert store.unsettled() == []


def test_deferred_signals_restore_the_previous_handlers(tmp_path):
    before = signal.getsignal(signal.SIGTERM)
    with deferred_signals():
        assert signal.getsignal(signal.SIGTERM) is not before
    assert signal.getsignal(signal.SIGTERM) is before


def test_an_intents_items_are_skipped_until_it_is_settled(tmp_path):
    store = _orphan(tmp_path)
    assert store.pending() == [] and store.pending_ids() == {"K1", "K2", "K3"}


def test_an_orphan_with_one_matching_batch_is_collected_once(tmp_path):
    store = _orphan(tmp_path)
    at = datetime.now(timezone.utc)
    batches = FakeBatches([_batch("msgbatch_later", at + timedelta(minutes=30)), _batch("msgbatch_it", at),
                           _batch("msgbatch_old", at - timedelta(hours=2))])
    client = FakeClient(batches)
    [line] = store.reconcile(client)
    assert "was submitted as batch msgbatch_it" in line
    [row] = store.pending()
    assert row["batch_id"] == "msgbatch_it" and row["reconciled"] is True and row["run_id"] == "r1"
    assert store.reconcile(client) == []          # settled: a second run finds nothing to reconcile
    replies = collect(client, row)
    assert sorted(r.custom_id for r in replies) == ["K1", "K2", "K3"] and all(r.error is None for r in replies)
    store.close("msgbatch_it")
    assert store.pending() == [] and store.pending_ids() == set()


def test_an_orphan_with_no_matching_batch_is_abandoned_and_its_items_are_free(tmp_path):
    store = _orphan(tmp_path)
    at = datetime.now(timezone.utc)
    # Outside the window, another request count, and one with the same count but other requests.
    batches = FakeBatches([_batch("msgbatch_late", at + timedelta(minutes=20)), _batch("msgbatch_four", at, n=4),
                           _batch("msgbatch_other", at, ids=["X1", "X2", "X3"])])
    [line] = store.reconcile(FakeClient(batches))
    assert "never submitted: abandoned" in line
    assert store.unsettled() == [] and store.pending() == [] and store.pending_ids() == set()


def test_an_orphan_with_two_matching_batches_is_held(tmp_path):
    store = _orphan(tmp_path)
    at = datetime.now(timezone.utc)
    batches = FakeBatches([_batch("msgbatch_a", at + timedelta(seconds=5)), _batch("msgbatch_b", at)])
    [line] = store.reconcile(FakeClient(batches))
    assert line.startswith(f"Batch API: {UNRECONCILED}:") and "msgbatch_a, msgbatch_b" in line
    assert store.pending() == [] and store.pending_ids() == {"K1", "K2", "K3"}      # held until settled
    assert batches.results_calls == []


def test_an_orphan_whose_batch_has_not_ended_waits(tmp_path):
    store = _orphan(tmp_path)
    batches = FakeBatches([_batch("msgbatch_it", datetime.now(timezone.utc), status="in_progress")])
    [line] = store.reconcile(FakeClient(batches))
    assert "not ended yet" in line and store.pending_ids() == {"K1", "K2", "K3"} and store.pending() == []


def test_a_triage_intent_becomes_its_batch_in_place(tmp_path):
    """Triage keeps its batches in the discovery store: the intent row is turned into the batch's, not appended to."""
    conn = open_store(store_path(tmp_path))
    ensure_tables(conn)
    for n, purpose in enumerate(("triage", "trial")):
        record_intent(conn, BatchRecord(f"intent:{n}", "run1", purpose, "m", "medium", "h", "0.2.1", [1, 2, 3]),
                      now_iso())
    assert in_pending(conn, "triage") == {1, 2, 3} and pending_batches(conn, "triage") == []
    at = datetime.now(timezone.utc)
    route = type("R", (), {"client": FakeClient(FakeBatches([_batch("msgbatch_it", at, ids=["c1", "c2", "c3"])]))})()
    reconcile_intents(route, conn, "triage", None)
    [rec] = pending_batches(conn, "triage")
    assert rec.batch_id == "msgbatch_it" and rec.cand_ids == [1, 2, 3] and intents(conn, "triage") == []
    route = type("R", (), {"client": FakeClient(FakeBatches([]))})()
    reconcile_intents(route, conn, "trial", None)
    assert intents(conn, "trial") == [] and in_pending(conn, "trial") == set()
