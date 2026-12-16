"""A batch is never submitted without a record: the intent is written first, so a cut-off submit can be
reconciled later.

Every Batch API route writes an intent before it submits: the kind, the run id, every request's custom_id, the
request count and the time. The submit and the `submitted` record then run with SIGINT, SIGTERM and SIGHUP deferred
(`deferred_signals`): a Ctrl-C waits for the record and is raised as `Interrupted` right after it. A power cut or a
SIGKILL cannot be deferred, so the next run of that kind reconciles each intent left without a submitted record
(`reconcile`): the account's batches created from the intent's time to 10 minutes after, with the same request
count, are its candidates. Exactly one that has ended and whose results carry the intent's custom_ids is the intent's
batch; none means the submit never happened (abandoned, its items free again); more than one holds its items with
the reason `unreconciled batch`. An intent's items are skipped by every run until it is settled.

The stores differ (ingest, summaries, equations: `<kind>_batches.jsonl`; `experiment api`: the arm's
`batches.jsonl`; triage: the discovery store's `triage_batches`), so each route keeps its own rows and calls
`reconcile` with what it recorded.
"""

import signal
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator, List, Optional, Set

from .lock import Interrupted

WINDOW_SECONDS = 600        # a batch is the intent's only if created within 10 minutes after it
SKEW_SECONDS = 120          # and not more than 2 minutes before it: this Mac's clock against the API's
LIST_LIMIT = 1000           # batches listed at most, newest first, while looking for an intent's
UNRECONCILED = "unreconciled batch"

SUBMITTED = "submitted"
ABANDONED = "abandoned"
HELD = "held"
WAITING = "waiting"


def new_intent_id() -> str:
    return uuid.uuid4().hex[:16]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value: Any) -> Optional[datetime]:
    """An SDK datetime, or an ISO string (the tests' fakes, and the stores), as an aware UTC datetime."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


class Deferred:
    """What a deferred block recorded: the batch id once its submitted record is written, for the stop line."""

    def __init__(self) -> None:
        self.recorded: Optional[str] = None


@contextmanager
def deferred_signals() -> Iterator[Deferred]:
    """SIGINT, SIGTERM and SIGHUP are remembered, not acted on, for the duration; the first one is raised as
    `Interrupted` once the block has finished, naming the batch the block recorded (`Deferred.recorded`) so the
    stop line can say the next run collects it. Off the main thread, where handlers cannot be set, this does
    nothing."""
    done = Deferred()
    if threading.current_thread() is not threading.main_thread():
        yield done
        return
    got: List[int] = []

    def remember(signum: int, frame: object) -> None:
        got.append(signum)

    previous = {s: signal.signal(s, remember) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        yield done
    finally:
        for s, h in previous.items():
            signal.signal(s, h)
    if got:
        detail = (f"batch {done.recorded} was submitted and recorded, and the next run collects it"
                  if done.recorded else "")
        raise Interrupted(got[0], detail)


def _get(obj: Any, name: str, default: Any = None) -> Any:
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def _guarded(fn: Any, *args: Any, **kwargs: Any) -> Any:
    from .discovery.triage.apikey import guarded     # here: the triage package imports the ingest driver
    return guarded(fn, *args, **kwargs)


def request_count(batch: Any) -> int:
    counts = _get(batch, "request_counts") or {}
    return sum(int(_get(counts, k, 0) or 0) for k in ("processing", "succeeded", "errored", "canceled", "expired"))


@dataclass
class Decision:
    """What reconciling one intent found: `submitted` (batch_id is its batch), `abandoned`, `held` (candidates
    lists the batches that could be it), or `waiting` (its one candidate has not ended yet)."""

    outcome: str
    batch_id: Optional[str] = None
    candidates: List[str] = field(default_factory=list)


def candidates(client: Any, intended_at: datetime, count: int, known: Set[str]) -> List[Any]:
    """The account's batches created in the intent's window with `count` requests, not already recorded anywhere
    this store knows (`known`)."""
    since, until = intended_at.timestamp() - SKEW_SECONDS, intended_at.timestamp() + WINDOW_SECONDS
    out = []
    for i, batch in enumerate(_guarded(client.messages.batches.list, limit=100)):
        created = parse_time(_get(batch, "created_at"))
        if i >= LIST_LIMIT or (created is not None and created.timestamp() < since):
            break       # newest first: everything after is older still
        if created is None or created.timestamp() > until or str(_get(batch, "id")) in known:
            continue
        if request_count(batch) == count:
            out.append(batch)
    return out


def result_ids(client: Any, batch_id: str) -> Set[str]:
    return {str(_get(item, "custom_id")) for item in _guarded(client.messages.batches.results, batch_id)}


def reconcile(client: Any, intended_at: Optional[datetime], custom_ids: Iterable[str], known: Set[str]) -> Decision:
    """Which batch, if any, an intent left without a submitted record became (module docstring)."""
    ids = set(custom_ids)
    if intended_at is None:
        return Decision(ABANDONED)
    found = candidates(client, intended_at, len(ids), known)
    if not found:
        return Decision(ABANDONED)
    if len(found) > 1:
        return Decision(HELD, candidates=[str(_get(b, "id")) for b in found])
    batch_id = str(_get(found[0], "id"))
    if _get(found[0], "processing_status") != "ended":
        return Decision(WAITING, batch_id)
    if result_ids(client, batch_id) != ids:
        return Decision(ABANDONED, candidates=[batch_id])     # same count and time, other requests: not this one
    return Decision(SUBMITTED, batch_id)


def decision_line(kind: str, intent: str, n: int, d: Decision) -> str:
    """The run report's line for one reconciled intent."""
    if d.outcome == SUBMITTED:
        return f"Batch API: {kind} intent {intent} ({n} requests) was submitted as batch {d.batch_id}: collected now"
    if d.outcome == WAITING:
        return (f"Batch API: {kind} intent {intent} ({n} requests) matches batch {d.batch_id}, not ended yet: its "
                f"items stay held until a later run")
    if d.outcome == HELD:
        return (f"Batch API: {UNRECONCILED}: {kind} intent {intent} ({n} requests) matches batches "
                f"{', '.join(d.candidates)}; its items are held until it is settled by hand.")
    return f"Batch API: {kind} intent {intent} ({n} requests) was never submitted: abandoned, its items free again"

