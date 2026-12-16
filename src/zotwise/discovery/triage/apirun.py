"""One Batch API round for triage or the trial: count and price, keep within the run's cap, submit, store the
batch id, poll, collect. And the resume of batches a stopped run left submitted.

When the counted system prompt (the skill text) is below the model's minimum cacheable length, the round says so
once: it will not be cached, and it is not padded to make it cache.
"""

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO, Tuple

from ...console import alert, say
from ...batch_api import minutes
from .batch import ApiResult, BatchRoute, Estimate
from .inputs import Hub, aliased, aliases, api_message, output_schema, verdicts_for
from .prices import min_cacheable
from ...batch_intent import ABANDONED, HELD, SUBMITTED, decision_line, deferred_signals, new_intent_id, \
    parse_time, reconcile
from .batch import custom_id
from .store import INTENT_PREFIX, BatchRecord, close_batch, intended_at, intents, known_batch_ids, \
    pending_batches, record_intent, settle_intent
from .validate import Options


CONFIG_CAP = "api_usd_cap_per_run"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class Spend:
    """The run's cap and what its submitted batches may cost at most (their ceilings). `name` is where the cap
    came from, for the lines that name it: the config key, or the run's `--usd-cap` or a lower `--usd-total`."""

    cap: float
    committed: float = 0.0
    name: str = CONFIG_CAP

    @property
    def left(self) -> float:
        return max(0.0, self.cap - self.committed)


def spend_for(cfg: Any, usd_total: Optional[float]) -> Spend:
    """The weekly path's cap: api_usd_cap_per_run, or a lower `--usd-total`, named as the one that applies."""
    cap = cfg.api_usd_cap_per_run
    if usd_total is not None and usd_total < cap:
        return Spend(usd_total, name="--usd-total")
    return Spend(cap)


@dataclass
class Round:
    record: Optional[BatchRecord] = None
    result: Optional[ApiResult] = None
    estimate: Optional[Estimate] = None
    submitted: int = 0
    left_out: int = 0           # counted, but over the cap: not submitted, still due
    ended: bool = False
    short_prefix: str = ""      # set when the system prompt is too short to be cached


def short_prefix_line(model: str, system_tokens: int) -> str:
    """One line when the system prompt is below the model's minimum cacheable length; empty otherwise."""
    least = min_cacheable(model)
    if least is None or system_tokens >= least:
        return ""
    return (f"Batch API: the system prompt (the skill text) is {system_tokens} tokens, below the {least} that "
            f"{model} caches at least; it is not cached and not padded")


def api_round(route: BatchRoute, conn: Any, template: BatchRecord, system: List[Dict[str, Any]],
              records: Sequence[Dict[str, Any]], hubs: Sequence[Hub], spend: Spend,
              out: Optional[TextIO]) -> Round:
    """Submits as many of `records` (best first) as the cap allows and waits for them. Each request carries its
    candidate's hub options with their sentences."""
    rnd = Round()
    if not records:
        return rnd
    # Each request carries its candidate under an alias unique within the batch. The Message Batch id
    # is known only after submitting, so the seed is the round's own identity; the stored map serves a resume.
    ids = [int(r["cand_id"]) for r in records]
    seed = f"{template.purpose}:{template.run_id}:{template.sample or ''}:{template.model}:{template.effort}:" \
           + ",".join(map(str, ids))
    alias_of = aliases(seed, ids)
    messages = [(cid, api_message(r, hubs)) for cid, r in zip(ids, aliased(records, alias_of))]
    options = {int(r["cand_id"]): frozenset(r.get("hub_options", ())) for r in records}
    est = route.estimate(template.model, system, messages)
    say(est.line(template.model), out)
    rnd.short_prefix = short_prefix_line(template.model, est.system_tokens)
    if rnd.short_prefix:
        alert(rnd.short_prefix, out)
    k = route.fit(spend.left, len(records))
    rnd.left_out = len(records) - k
    if k == 0:
        alert(f"Batch API: not submitted, even one request could cost more than the ${spend.left:.2f} left of "
              f"this run's cap, {spend.name} (${spend.cap:.2f})", out)
        return rnd
    if k < len(records):
        alert(f"Batch API: {k} of {len(records)} requests fit within this run's cap, {spend.name} "
              f"(${spend.cap:.2f}), by the ceiling; the other {len(records) - k} stay due", out)
    rnd.estimate = route.prefix(k)
    sent = ids[:k]
    # The intent first, so a submit cut off midway is found again; the submit and the batch's record with signals deferred.
    intent = replace(template, batch_id=INTENT_PREFIX + new_intent_id(), cand_ids=sent,
                     aliases={alias_of[c]: c for c in sent})
    record_intent(conn, intent, now_iso())
    with deferred_signals() as deferred:
        batch_id = route.submit(template.model, template.effort, system, messages[:k],
                                output_schema(verdicts_for(template.skill_version)))
        rnd.record = replace(intent, batch_id=batch_id)
        settle_intent(conn, intent.batch_id, batch_id, now_iso())
        deferred.recorded = batch_id
    spend.committed += rnd.estimate.ceiling_usd
    rnd.submitted = k
    say(f"Batch API: submitted {k} requests, batch {batch_id}; polling every {minutes(route.poll_minutes)} for up "
        f"to {route.max_wait_hours:g} hours", out)
    rnd.ended = route.wait(batch_id)
    if not rnd.ended:
        alert(f"Batch API: batch {batch_id} has not ended; the next run resumes it by id", out)
        return rnd
    rnd.result = route.collect(batch_id, rnd.record.cand_ids, options, rnd.record.aliases,
                               verdicts=verdicts_for(rnd.record.skill_version))
    close_batch(conn, batch_id, now_iso())
    return rnd


def resume(route: BatchRoute, conn: Any, purpose: str, options_for: Callable[[Sequence[int]], Options],
           out: Optional[TextIO]) -> List[Tuple[BatchRecord, ApiResult]]:
    """Collects every batch of `purpose` a stopped run left submitted, once it has ended. `options_for` gives the
    candidates' hub options again, to check the replies against."""
    reconcile_intents(route, conn, purpose, out)
    done = []
    for rec in pending_batches(conn, purpose):
        say(f"Batch API: resuming batch {rec.batch_id} ({len(rec.cand_ids)} requests, run {rec.run_id}); polling "
            f"every {minutes(route.poll_minutes)} for up to {route.max_wait_hours:g} hours", out)
        if not route.wait(rec.batch_id):
            alert(f"Batch API: batch {rec.batch_id} has still not ended; left for the next run", out)
            continue
        # Each batch is checked against the verdicts of the skill it was sent under, which may be older.
        done.append((rec, route.collect(rec.batch_id, rec.cand_ids, options_for(rec.cand_ids), rec.aliases,
                                        verdicts=verdicts_for(rec.skill_version))))
        close_batch(conn, rec.batch_id, now_iso())
    return done


def reconcile_intents(route: BatchRoute, conn: Any, purpose: str, out: Optional[TextIO]) -> None:
    """Each intent a cut-off submit left becomes its batch (then resumed as any open one), is abandoned,
    or stays held (batch_intent.reconcile)."""
    for rec in intents(conn, purpose):
        d = reconcile(route.client, parse_time(intended_at(conn, rec.batch_id)),
                      [custom_id(c) for c in rec.cand_ids], known_batch_ids(conn))
        if d.outcome == SUBMITTED:
            settle_intent(conn, rec.batch_id, d.batch_id, now_iso())
        elif d.outcome == ABANDONED:
            settle_intent(conn, rec.batch_id, None, now_iso())
        line = decision_line(purpose, rec.batch_id[len(INTENT_PREFIX):], len(rec.cand_ids), d)
        (alert if d.outcome == HELD else say)(line, out)
