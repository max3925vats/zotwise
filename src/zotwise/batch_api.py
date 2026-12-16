"""The shared single-request Batch API runner.

Used by ingest's `batch_api` route and by the `batch_api` routes of summaries, equations fill and consolidate. Each
kind builds its own requests (one Messages request each, no tools) and its own reply checks; this module does the
rest the same way for all: keep within the cost cap by each request's ceiling, record the intent, submit and record
the open batch in `<data_dir>/<kind>_batches.jsonl` with signals deferred (`batch_intent.py`), poll every `api_batch_poll_minutes` for up to `api_batch_max_wait_hours`, collect the results by
`custom_id`, close the batch. A batch still open when the wait ends is collected by the next run of that kind, and the
items in it are skipped by every run meanwhile. Locks are the caller's: it takes the library lock to queue and record
the batch, releases it while this polls, and takes it again to write.

The API key comes from the macOS Keychain (`discovery.triage.apikey`) into memory only; every call goes through
`apikey.guarded`, so a 401 or 403 stops the route with one line. Discovery triage keeps its own route
(`discovery/triage/batch.py`): its open batches live in the discovery store and it counts tokens over the network.
"""

import json
import time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .batch_intent import ABANDONED, SUBMITTED, decision_line, deferred_signals, new_intent_id, parse_time, reconcile

SUBMITTING = "submitting"



def utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _guarded(fn: Any, *args: Any, **kwargs: Any) -> Any:
    # Imported here, not at the top: the triage package imports the ingest driver, which imports this module.
    from .discovery.triage.apikey import guarded
    return guarded(fn, *args, **kwargs)

__all__ = ["ApiRun", "BatchStore", "api_run", "with_total", "minutes", "Reply", "Request", "collect", "fit", "get", "submit", "wait",
           "wait_all"]


def get(obj: Any, name: str, default: Any = None) -> Any:
    """A field of an SDK object or of a plain dict (the tests' fakes)."""
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


@dataclass(frozen=True)
class Request:
    """One request: its id within the batch, the Messages parameters, its expected and ceiling cost (every reply at
    max_tokens), and what collecting needs to check and record its reply (JSON data, stored with the batch)."""

    custom_id: str
    params: Dict[str, Any]
    expected_usd: float
    ceiling_usd: float
    meta: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Reply:
    """One result: the message when it succeeded, else why not (`batch result errored`, `no batch result`)."""

    custom_id: str
    meta: Dict[str, Any]
    message: Any = None
    error: Optional[str] = None


def fit(requests: Sequence[Request], cap: float) -> Tuple[List[Request], List[Request]]:
    """(the requests that fit under `cap` dollars by their ceilings, in order; the rest, which wait for a later run)."""
    total = 0.0
    kept: List[Request] = []
    for i, r in enumerate(requests):
        if total + r.ceiling_usd > cap:
            return kept, list(requests[i:])
        total += r.ceiling_usd
        kept.append(r)
    return kept, []


class BatchStore:
    """`<data_dir>/<kind>_batches.jsonl`, append-only: an intent row before each submit, one line per
    submitted batch (its id, when, its intent, and each request's meta), one line when it is collected (`closed_at`),
    and one when an intent is found never submitted (`abandoned`). Written only by the parent, under the library
    lock."""

    def __init__(self, data_dir: Path, kind: str) -> None:
        self.kind = kind
        self.path = data_dir / f"{kind}_batches.jsonl"

    def _all(self) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue            # a torn last line
            if isinstance(row, dict):
                out.append(row)
        return out

    def _rows(self) -> List[Dict[str, Any]]:
        return [r for r in self._all() if r.get("batch_id")]

    def pending(self) -> List[Dict[str, Any]]:
        """Batches submitted and not yet collected, oldest first."""
        rows = self._rows()
        closed = {r["batch_id"] for r in rows if r.get("closed_at")}
        return [r for r in rows if not r.get("closed_at") and r["batch_id"] not in closed]

    def unsettled(self) -> List[Dict[str, Any]]:
        """Intents with neither a submitted row nor an abandoned one, oldest first: a submit cut off by a power cut
        or a SIGKILL, or one still being reconciled."""
        rows = self._all()
        settled = {r["intent"] for r in rows if r.get("intent") and (r.get("batch_id") or r.get("status") == ABANDONED)}
        return [r for r in rows if r.get("status") == SUBMITTING and r.get("intent") not in settled]

    def blocking(self) -> List[Dict[str, Any]]:
        """Open batches and unsettled intents: their items are skipped by every run until they are settled."""
        return self.pending() + self.unsettled()

    def pending_ids(self) -> Set[str]:
        """Every custom id in an open batch or an unsettled intent."""
        return {cid for b in self.blocking() for cid in b.get("items", {})}

    def _append(self, row: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")

    def intend(self, requests: Sequence[Request], extra: Optional[Dict[str, Any]] = None) -> str:
        """The intent row, written before submitting; returns its id."""
        intent = new_intent_id()
        self._append({"intent": intent, "status": SUBMITTING, "kind": self.kind, "intended_at": utc_iso(),
                      "count": len(requests), **(extra or {}), "items": {r.custom_id: r.meta for r in requests},
                      "ceiling_usd": round(sum(r.ceiling_usd for r in requests), 4)})
        return intent

    def record(self, batch_id: str, requests: Sequence[Request], extra: Optional[Dict[str, Any]] = None,
               intent: Optional[str] = None) -> None:
        self._append({"batch_id": batch_id, "submitted_at": utc_iso(), **(extra or {}),
                      **({"intent": intent} if intent else {}),
                      "items": {r.custom_id: r.meta for r in requests},
                      "ceiling_usd": round(sum(r.ceiling_usd for r in requests), 4)})

    def close(self, batch_id: str) -> None:
        self._append({"batch_id": batch_id, "closed_at": utc_iso()})

    def submit(self, client: Any, requests: Sequence[Request], extra: Optional[Dict[str, Any]] = None) -> str:
        """Intent, then the submit and its record with signals deferred: a Ctrl-C waits for the record."""
        intent = self.intend(requests, extra)
        with deferred_signals() as deferred:
            try:
                batch_id = submit(client, requests)
            except Exception as exc:   # noqa: BLE001  (re-raised; only the intent's settling depends on it)
                if refused_before_create(exc):
                    self._append({"intent": intent, "status": ABANDONED, "at": utc_iso()})
                raise
            self.record(batch_id, requests, extra, intent)
            deferred.recorded = batch_id
        return batch_id

    def reconcile(self, client: Any) -> List[str]:
        """Settle every intent left without a submitted row (batch_intent.reconcile); the run report's lines."""
        lines = []
        known = {r["batch_id"] for r in self._rows()}
        for row in self.unsettled():
            items: Dict[str, Any] = row.get("items") or {}
            d = reconcile(client, parse_time(row.get("intended_at")), items, known)
            if d.outcome == SUBMITTED and d.batch_id:
                self._append({"batch_id": d.batch_id, "submitted_at": row.get("intended_at"), "reconciled": True,
                              "intent": row["intent"], "items": items, "ceiling_usd": row.get("ceiling_usd"),
                              **({"run_id": row["run_id"]} if row.get("run_id") else {})})
                known.add(d.batch_id)
            elif d.outcome == ABANDONED:
                self._append({"intent": row["intent"], "status": ABANDONED, "at": utc_iso()})
            lines.append(decision_line(self.kind, row["intent"], len(items), d))
        return lines


UNSURE_4XX = (408, 409)   # a timeout or a conflict may come after the batch was made


def refused_before_create(exc: BaseException) -> bool:
    """True only when the error proves no batch was made: the API refused the request with a 4xx (a rejected key
    included) other than a timeout or a conflict. A network error, a timeout or a 5xx may have come after the batch
    was created, so its intent is left for the reconcile, which lists the account's batches: abandoning it here could
    orphan a batch that exists, and its items could then be sent twice."""
    from .discovery.triage.apikey import KeyFailure, REJECTED
    if isinstance(exc, KeyFailure):
        # `guarded` turns a 401 or 403 into this line; the other KeyFailure lines are never raised by a submit.
        return str(exc) == REJECTED
    status = getattr(exc, "status_code", None)
    return isinstance(status, int) and 400 <= status < 500 and status not in UNSURE_4XX


def submit(client: Any, requests: Sequence[Request]) -> str:
    """One Message Batch of the requests; its id."""
    body = [{"custom_id": r.custom_id, "params": r.params} for r in requests]
    return str(get(_guarded(client.messages.batches.create, requests=body), "id"))


def wait(client: Any, batch_id: str, sleep: Callable[[float], None], clock: Callable[[], float],
         max_wait_hours: float, poll_minutes: int = 5) -> bool:
    """Polls every `poll_minutes` until the batch has ended (True) or `max_wait_hours` pass (False)."""
    from .discovery.triage.batch import wait_ended
    return wait_ended(client, batch_id, sleep, clock, max_wait_hours * 3600, poll_minutes)


def wait_all(client: Any, batches: Sequence[Dict[str, Any]], api: "ApiRun") -> List[Dict[str, Any]]:
    """The batches that end within one wait of `api.max_wait_hours` shared by all of them: N batches still running
    wait that long in all, not N times. A batch reached after the deadline is still looked at once, so one that has
    ended meanwhile is collected."""
    start: Optional[float] = None
    ended = []
    for b in batches:
        now = api.clock()
        start = now if start is None else start
        left = max(0.0, api.max_wait_hours * 3600 - (now - start)) / 3600
        if wait(client, b["batch_id"], api.sleep, api.clock, left, api.poll_minutes):
            ended.append(b)
    return ended


def minutes(n: int) -> str:
    """The poll interval as the log lines say it: "minute" or "5 minutes"."""
    return "minute" if n == 1 else f"{n} minutes"


def collect(client: Any, batch: Dict[str, Any]) -> List[Reply]:
    """Every result of an ended batch, by custom id; a request without a result is a Reply with an error."""
    items: Dict[str, Dict[str, Any]] = batch.get("items", {})
    got: Dict[str, Reply] = {}
    for item in _guarded(client.messages.batches.results, batch["batch_id"]):
        cid = str(get(item, "custom_id"))
        if cid not in items or cid in got:
            continue
        result = get(item, "result")
        kind = get(result, "type")
        if kind == "succeeded":
            got[cid] = Reply(cid, items[cid], get(result, "message"))
        else:
            error = get(get(result, "error"), "error") or get(result, "error")
            detail = get(error, "type")
            got[cid] = Reply(cid, items[cid], error=f"batch result {kind}" + (f" ({detail})" if detail else ""))
    return [got.get(cid) or Reply(cid, meta, error="no batch result") for cid, meta in items.items()]


@dataclass
class ApiRun:
    """How this run reaches the Batch API. `client` None reads the key from the Keychain; tests pass fakes."""

    cap: float
    max_wait_hours: float
    client: Any = None
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    today: Optional[date] = None
    expires: Optional[date] = None
    poll_minutes: int = 5

    def open_client(self) -> Any:
        from .discovery.triage.apikey import check_not_expired
        from .discovery.triage.batch import default_client
        check_not_expired(self.expires, self.today or date.today())
        return self.client if self.client is not None else default_client()


def api_run(cfg: Any, usd_total: Optional[float], client: Any = None, sleep: Optional[Callable[[float], None]] = None,
            clock: Optional[Callable[[], float]] = None) -> ApiRun:
    cap = cfg.api_usd_cap_per_run if usd_total is None else min(usd_total, cfg.api_usd_cap_per_run)
    return ApiRun(cap, cfg.api_batch_max_wait_hours, client, sleep or time.sleep, clock or time.monotonic,
                  expires=cfg.anthropic_key_expires, poll_minutes=cfg.api_batch_poll_minutes)


def with_total(api: ApiRun, usd_total: Optional[float]) -> ApiRun:
    """`--usd-total`, when lower than the cap already set."""
    return api if usd_total is None or usd_total >= api.cap else replace(api, cap=usd_total)
