"""`experiment api`'s record of its batches: `<arm>/batches.jsonl`, append-only.

One intent row before each submit (`papers`: each request's meta by its custom id, the paper key), one row per
submitted batch, one when it is collected (`closed_at`), one when an intent is found never submitted (`abandoned`).
The submit and its row run with signals deferred; an intent left without a batch row is reconciled at the next run
(`batch_intent.reconcile`). Unlike the shared runner's store, this one keeps `papers` rather than `items` and has no
kind, but the rows and the reconciliation are the same.
"""

import json
from pathlib import Path
from typing import Any, Callable, Dict, List

from ..batch_intent import ABANDONED, SUBMITTED, decision_line, deferred_signals, new_intent_id, parse_time, \
    reconcile
from ..discovery.triage.apikey import guarded
from ..ingest.extract import utc_iso

BATCHES = "batches.jsonl"
SUBMITTING = "submitting"


def _rows(folder: Path) -> List[Dict[str, Any]]:
    path = folder / BATCHES
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue        # a torn last line
        if isinstance(row, dict):
            out.append(row)
    return out


def pending(folder: Path) -> List[Dict[str, Any]]:
    """Batches submitted and not yet collected, oldest first."""
    rows = [r for r in _rows(folder) if r.get("batch_id")]
    closed = {r["batch_id"] for r in rows if r.get("closed_at")}
    return [r for r in rows if not r.get("closed_at") and r["batch_id"] not in closed]


def unsettled(folder: Path) -> List[Dict[str, Any]]:
    """Intents with neither a batch row nor an abandoned one."""
    rows = _rows(folder)
    settled = {r["intent"] for r in rows if r.get("intent") and (r.get("batch_id") or r.get("status") == ABANDONED)}
    return [r for r in rows if r.get("status") == SUBMITTING and r.get("intent") not in settled]


def waiting_keys(folder: Path) -> set:
    """The papers in an open batch or an unsettled intent: not sent again meanwhile."""
    return {k for b in pending(folder) + unsettled(folder) for k in b.get("papers", {})}


def append(path: Path, row: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def submit(folder: Path, client: Any, requests: List[Dict[str, Any]], papers: Dict[str, Any]) -> Dict[str, Any]:
    """The intent row, then the submit and the batch row with signals deferred; returns the batch row."""
    intent = new_intent_id()
    append(folder / BATCHES, {"intent": intent, "status": SUBMITTING, "intended_at": utc_iso(),
                              "count": len(requests), "papers": papers})
    with deferred_signals() as deferred:
        batch_id = str(_get(guarded(client.messages.batches.create, requests=requests), "id"))
        row = {"batch_id": batch_id, "submitted_at": utc_iso(), "intent": intent, "papers": papers}
        append(folder / BATCHES, row)
        deferred.recorded = batch_id
    return row


def reconcile_all(folder: Path, client: Any, say: Callable[[str], None]) -> None:
    """Settle every intent left without a batch row; a reconciled batch is then resumed as any open one."""
    known = {r["batch_id"] for r in _rows(folder) if r.get("batch_id")}
    for row in unsettled(folder):
        papers: Dict[str, Any] = row.get("papers") or {}
        d = reconcile(client, parse_time(row.get("intended_at")), papers, known)
        if d.outcome == SUBMITTED and d.batch_id:
            append(folder / BATCHES, {"batch_id": d.batch_id, "submitted_at": row.get("intended_at"),
                                      "intent": row["intent"], "reconciled": True, "papers": papers})
            known.add(d.batch_id)
        elif d.outcome == ABANDONED:
            append(folder / BATCHES, {"intent": row["intent"], "status": ABANDONED, "at": utc_iso()})
        say(decision_line("experiment api", row["intent"], len(papers), d))


def _get(obj: Any, name: str, default: Any = None) -> Any:
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)
