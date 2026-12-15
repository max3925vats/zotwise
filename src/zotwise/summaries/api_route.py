"""Summaries on the Batch API route: one Message Batch request per due concept, stored as a session's would be.

`summary_route = "batch_api"` or `--route batch_api`; `summary_fallback = "batch_api"` sends what a usage limit left
to the Batch API. Off by default. One request per concept, not per session batch: nothing in one
concept's entry depends on another's packet, and the reason for session batches (spreading a session's fixed cost)
goes when the skill is a cached system prompt. Each request's inputs keep a session's layout as a batch of one
(`concepts.tsv` with its one row, its packet, its previous summary), so the skill text is unchanged; the reply goes
through the session's own checks and is stored by the session's own code (`run.Batches.settle`). A refusal marks only
its own concept, so `--split-refused` has nothing to do here. Stored rows carry `route = batch_api`.
"""

import hashlib
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Sequence, Set

from ..batch_api import ApiRun, BatchStore, Request
from ..console import alert, say
from ..skill_api import MAX_TOKENS, content_blocks, params, prompt_hash, size, system_blocks
from ..skill_batch import ROUTE, send_and_collect
from .checks import OutputUnreadable, check, parse_output
from .inputs import Built, write_batch
from .session import FAILED, OK, OUTPUT, REFUSED, SKILL_NAME
from ..session_tmp import session_tmp

KIND = "summaries"
EXPECTED_OUTPUT = 4000        # tokens a concept's entry takes, for the expected cost only


def custom_id(key: str) -> str:
    """Concept keys hold spaces; a Batch API custom id may not."""
    return "c" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:20]


def open_keys(data_dir: Path) -> Set[str]:
    """Concepts in an open summaries batch: skipped by every run until it is collected, on both routes."""
    return {str(m.get("key")) for b in BatchStore(data_dir, KIND).blocking() for m in b.get("items", {}).values()}


def invocation() -> str:
    return f'/{SKILL_NAME} "inputs" out="{OUTPUT}"'


def requests_for(items: Sequence[Built], tmp_root: Path, model: str, effort: str, skill_dir: Path,
                 run_id: str) -> tuple:
    """(requests, {concept: why it cannot go as one request})."""
    system = system_blocks(KIND, skill_dir)
    out: List[Request] = []
    left: Dict[str, str] = {}
    for b in items:
        key = b.due.concept.key
        folder = tmp_root / custom_id(key)
        try:
            write_batch(folder, [b])
            content = content_blocks(folder, invocation())
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        sz = size(system, content)
        why = sz.too_large()
        if why is not None:
            left[b.due.concept.canonical] = why
            continue
        out.append(Request(custom_id(key), params(model, effort, system, content), sz.usd(model, EXPECTED_OUTPUT),
                           sz.usd(model, MAX_TOKENS),
                           {"key": key, "concept": b.due.concept.canonical, "model": model, "effort": effort,
                            "label": f"{run_id}-{custom_id(key)}", "output": OUTPUT}))
    return out, left


def run_api(runner: Any, items: Sequence[Built], resumable: Sequence[Built], api: ApiRun, held: Any,
            more: bool = False, add: bool = False) -> None:
    """Request every item, collect every ended summaries batch (this run's and any left open), store through the
    session's own code. `resumable` are the concepts of open batches, built so their replies can be stored. `more`:
    a refusal fallback round after the run's own, which adds to the totals instead of setting them and leaves its
    refusals to the fallback's own report. `add`: a round after the run's own sessions (what a usage limit left),
    whose batches and over-cap items add to the totals; its refusals are listed as the run's own."""
    cfg, totals, out = runner.cfg, runner.totals, runner.out
    add = add or more
    totals.route = ROUTE
    runner.prov = replace(runner.prov, route=ROUTE, skill_hash=prompt_hash(KIND, runner.skill_dir))
    tmp_root = session_tmp(cfg.data_dir) / f"summaries-api-{runner.run_id}"
    try:
        requests, left = requests_for(items, tmp_root, cfg.summary_model, cfg.summary_effort, runner.skill_dir,
                                      runner.run_id)
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    totals.over_cap = totals.over_cap + list(left) if add else list(left)
    rnd = send_and_collect(KIND, cfg.data_dir, requests, held, api, "concept", runner.logs,
                           lambda m: say(m, out))
    totals.api_ceiling += rnd.submitted_usd
    totals.over_cap += [r.meta["concept"] for r in requests if r.custom_id in set(rnd.over_cap)]
    totals.batches_open = rnd.still_open
    if rnd.stopped:
        totals.stopped = rnd.stopped
        alert(f"Stopped: {rnd.stopped}", out)
        return
    by_key = {b.due.concept.key: b for b in [*items, *resumable]}
    totals.batches = totals.batches + len(rnd.replies) if add else len(rnd.replies)
    for reply, res in rnd.replies:
        b = by_key.get(str(reply.meta.get("key")))
        if b is None:
            say(f"skipped        {reply.meta.get('concept')}  no longer due; its reply is kept in the log only", out)
            continue
        totals.usd_spent += float((res.usage or {}).get("total_cost_usd") or 0)
        checked = None
        if res.outcome == OK:
            try:
                checked = check(parse_output(res.proposals or ""), [b.due], runner.corpus_keys)
            except OutputUnreadable as exc:
                res.outcome, res.reason = FAILED, f"{exc}; nothing stored"
        runner.consecutive = 0          # every reply is stored or listed: no stop between them
        # A reply from a batch on another model (a refusal fallback's, left open) is stored and marked
        # with that model and effort.
        prov = _reply_prov(runner.prov, reply.meta)
        runner.settle([b], b.due.concept.canonical, f"concept {b.due.concept.canonical}", True, res,
                      checked, prov)
        if res.outcome == REFUSED:
            if not more:
                totals.refused.append(f"concept {b.due.concept.canonical}: {res.reason}")
            runner.mark([b], prov)
    rnd.close()
    if totals.stopped and totals.stopped.startswith("3 consecutive"):
        totals.stopped = None


def _reply_prov(prov: Any, meta: Dict[str, Any]) -> Any:
    """The run's provenance, or a copy naming the model and effort the request was sent with when they differ."""
    model, effort = meta.get("model") or prov.model, meta.get("effort") or prov.effort
    return prov if (model, effort) == (prov.model, prov.effort) else replace(prov, model=model, effort=effort)


def remaining(groups: Sequence[Sequence[Built]], settled: Set[str]) -> List[Built]:
    """After a usage limit on the subscription route: every concept of the run not yet stored, refused or failed."""
    return [b for g in groups for b in g if b.due.concept.key not in settled]


__all__ = ["KIND", "custom_id", "open_keys", "remaining", "run_api"]
