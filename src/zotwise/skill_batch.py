"""The Batch API round of a skill kind (summaries, equations fill), on the shared runner.

Under the library lock the caller builds its requests (one per concept, or per paper) and calls `send_and_collect`:
it keeps within the cap by the ceilings, submits, records the batch in `<data_dir>/<kind>_batches.jsonl`, releases
the lock while it polls every `api_batch_poll_minutes` for up to `api_batch_max_wait_hours`, takes it again (waiting), then returns
each reply classified as a session's result (`skill_api.classify`). The caller stores what checks, then calls
`Round.close`, so a batch is closed only once its replies are written. A batch still open is collected by the next
run, and its items are skipped meanwhile (`open_items`). Each submit writes its intent first, with signals deferred
over the submit and its record, and each round first reconciles intents a cut-off submit left.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .batch_api import ApiRun, BatchStore, Reply, Request, collect, fit, minutes, wait_all
from .consolidate.session import SessionResult
from .discovery.triage.apikey import KeyFailure
from .discovery.triage.batch import ApiUnavailable
from .lock import LOCK_WAIT_SECONDS, Held
from .skill_api import classify

ROUTE = "batch_api"


def open_items(data_dir: Path, kind: str) -> Set[str]:
    """The custom ids in an open batch of this kind."""
    return BatchStore(data_dir, kind).pending_ids()


@dataclass
class Round:
    """What one call did: the replies to store, what waited over the cap, what is still open, why it stopped."""

    kind: str
    data_dir: Path
    replies: List[Tuple[Reply, SessionResult]] = field(default_factory=list)
    over_cap: List[str] = field(default_factory=list)
    submitted: Optional[str] = None
    submitted_usd: float = 0.0          # the ceilings of the requests submitted, so a fallback keeps within the cap
    still_open: List[str] = field(default_factory=list)
    stopped: Optional[str] = None
    key_failed: bool = False            # stopped by the API key (missing, expired or rejected), not the package
    lines: List[str] = field(default_factory=list)
    _to_close: List[str] = field(default_factory=list)

    def close(self) -> None:
        store = BatchStore(self.data_dir, self.kind)
        for batch_id in self._to_close:
            store.close(batch_id)
        self._to_close = []


def plan_line(requests: List[Request], fits: List[Request], cap: float, noun: str) -> str:
    return (f"Route: batch_api; {len(requests)} requests (one per {noun}): expected "
            f"${sum(r.expected_usd for r in requests):.2f}, at most ${sum(r.ceiling_usd for r in requests):.2f} "
            f"(Batch prices, every reply at max_tokens); cap ${cap:.2f}; {len(fits)} fit, "
            f"{len(requests) - len(fits)} wait for the next run")


def send_and_collect(kind: str, data_dir: Path, requests: List[Request], held: Optional[Held], api: ApiRun,
                     noun: str, log_dir: Path, say: Callable[[str], None]) -> Round:
    """Submit what fits, wait (the lock released), collect every ended batch of this kind (module docstring)."""
    rnd = Round(kind, data_dir)
    store = BatchStore(data_dir, kind)
    fits, rest = fit(requests, api.cap)
    rnd.over_cap = [r.custom_id for r in rest]
    if requests:
        rnd.lines.append(plan_line(requests, fits, api.cap, noun))
        say(rnd.lines[-1])
    if not fits and not store.blocking():
        return rnd
    # A rejected key or a missing package ends the round with its reason, before or after the lock is released.
    try:
        client = api.open_client()
        for line in store.reconcile(client):     # intents a cut-off submit left
            rnd.lines.append(line)
            say(line)
        if fits:
            rnd.submitted = store.submit(client, fits)
            rnd.submitted_usd = sum(r.ceiling_usd for r in fits)
            say(f"Batch API: submitted {len(fits)} requests, batch {rnd.submitted}; polling every "
                f"{minutes(api.poll_minutes)} for up to "
                f"{api.max_wait_hours:g} hours, the library lock released meanwhile")
    except (KeyFailure, ApiUnavailable) as exc:
        rnd.stopped, rnd.key_failed = str(exc), isinstance(exc, KeyFailure)
        return rnd
    pending = store.pending()
    if not fits and pending and api.max_wait_hours > 0:
        # Only batches left open by an earlier run: this run still releases the lock and waits for them, so it says
        # how, as a submit does. A look with no wait (a subscription run collecting at its start) says nothing here.
        say(f"Batch API: resuming {len(pending)} open batch{'es' if len(pending) != 1 else ''}; polling every "
            f"{minutes(api.poll_minutes)} for up to {api.max_wait_hours:g} hours, the library lock released meanwhile")
    if held is not None:
        held.release()
    # No `finally`: a Ctrl-C or a signal while polling ends the run at once, without waiting for the lock again.
    ended: List[Dict[str, Any]] = []
    try:
        ended = wait_all(client, pending, api)
    except (KeyFailure, ApiUnavailable) as exc:
        rnd.stopped, rnd.key_failed = str(exc), isinstance(exc, KeyFailure)
    if held is not None:
        say("Batch API: taking the library lock again to write")
        held.take(wait=LOCK_WAIT_SECONDS)
    # Another run may have collected and closed a batch while the lock was free: only those still open are ours.
    still = {b["batch_id"] for b in store.pending()}
    pending = [b for b in pending if b["batch_id"] in still]
    ended = [b for b in ended if b["batch_id"] in still]
    try:
        for b in [] if rnd.stopped else ended:
            for reply in collect(client, b):
                res = classify(reply.message, reply.error, str(reply.meta.get("model") or ""))
                _keep(log_dir, reply, res)
                rnd.replies.append((reply, res))
            rnd._to_close.append(b["batch_id"])
    except (KeyFailure, ApiUnavailable) as exc:
        # Nothing is stored on a stopped round, so every batch stays open for the next run to collect whole.
        rnd.stopped, rnd.key_failed = str(exc), isinstance(exc, KeyFailure)
    if rnd.stopped:
        rnd.replies, rnd._to_close = [], []
    rnd.still_open = [b["batch_id"] for b in pending if b["batch_id"] not in rnd._to_close]
    if rnd.still_open:
        say(f"Batch API: still open, collected by the next run: {', '.join(rnd.still_open)}")
    return rnd


def _keep(log_dir: Path, reply: Reply, res: SessionResult) -> None:
    """The reply as the transcript, and the output file beside it, as a session's are kept."""
    from .experiment.api_reply import as_dict    # here: experiment imports the ingest driver
    log_dir.mkdir(parents=True, exist_ok=True)
    label = str(reply.meta.get("label") or reply.custom_id)
    payload: Any = as_dict(reply.message) if reply.message is not None else {"error": reply.error}
    (log_dir / f"{label}.log").write_text(json.dumps(payload, ensure_ascii=False, default=str) + "\n",
                                         encoding="utf-8")
    if res.proposals is not None:
        (log_dir / f"{label}.{reply.meta.get('output', 'output.yaml')}").write_text(res.proposals, encoding="utf-8")


__all__ = ["ROUTE", "Round", "open_items", "plan_line", "send_and_collect"]
