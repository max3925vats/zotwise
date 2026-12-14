"""Refusals in `discovery triage` (not the trial).

Subscription route: a batch the safety check refuses is halved and each half retried on `triage_model`, halving
again until only candidates refused on their own remain (run.py does the halving). Those go together, once, to
the first model of `triage_refusal_models` on the same route, with no split and retry; a fallback session that
is refused sends all of its candidates on, together, to the next model. Fallback sessions hold at most `--batch`
candidates each, so more refused candidates than that make several sessions per model.

Batch API route: a refusal comes back per request, so a refused candidate goes straight down the list, one
request per model, each model's requests in one Message Batch.

Every verdict is stored with the model that gave it. A candidate refused by every model in the list (or by the
main model when the list is empty) is given up under this prompt hash and listed under Could not triage. A
refusal never counts as a failed session for any stop rule.
"""

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, List, Optional, Sequence, TextIO, Tuple

from ... import sessions
from ...config import Config
from ...console import alert, say
from ...ingest.extract import Extractor
from .apirun import Spend, api_round, now_iso
from .batch import ApiResult, BatchRoute
from .context import Context
from .store import BatchRecord, Provenance, give_up, record_failures, write_verdicts
from .subscription import AUTH, OK, REFUSED, USAGE_LIMIT, run_batch

SUBSCRIPTION, BATCH_API = "subscription", "batch_api"
REFUSAL = "refusal"
# The exit codes of a stop, the same as the triage run's own (run.py imports this module, so they are not imported).
STOP_LOGIN, STOP_LIMIT = 2, 3
ALL_REFUSED = "refused by every model"


@dataclass
class RefusalTally:
    """What the run report says about refusals."""

    batches: int = 0                         # main-model sessions refused (subscription)
    splits: int = 0                          # refused sessions halved
    requests: int = 0                        # main-model requests refused (Batch API)
    sent: Counter = field(default_factory=Counter)      # "model:effort" -> candidates sent to it
    still: List[int] = field(default_factory=list)      # refused by every model

    def lines(self) -> List[str]:
        if not (self.batches or self.requests or self.sent or self.still):
            return []
        sent = ", ".join(f"{k} {n}" for k, n in self.sent.items()) or "none"
        return [f"Refusals: refused batches {self.batches}, splits {self.splits}, refused Batch API requests "
                f"{self.requests}; sent to fallback models: {sent}; still refused {len(self.still)}"]


def rows_for(conn: Any, ids: Sequence[int]) -> List[Any]:
    if not ids:
        return []
    by_id = {int(r["cand_id"]): r for r in conn.execute(
        f"SELECT * FROM candidates WHERE cand_id IN ({', '.join('?' * len(ids))})", list(ids))}
    return [by_id[i] for i in ids if i in by_id]


def _ids(rows: Sequence[Any]) -> List[int]:
    return [int(r["cand_id"]) for r in rows]


def _all_refused(ctx: Context, ids: Sequence[int], tally: RefusalTally, out: Optional[TextIO]) -> None:
    if not ids:
        return
    give_up(ctx.conn, ids, ctx.phash, ALL_REFUSED, now_iso())
    tally.still.extend(ids)
    alert(f"refused by every model: {len(ids)} candidates, listed as could not triage", out)


def subscription_fallback(ctx: Context, cfg: Config, run_id: str, rows: Sequence[Any], batch: int,
                          extractor: Extractor, t: Any, out: Optional[TextIO],
                          after: Optional[Tuple[str, str]] = None) -> None:
    """The candidates the main model refused alone, down `triage_refusal_models` on the subscription route.
    `t` is run.Totals. A usage limit or login error stops the walk: the candidates not judged stay due. `after`
    (model, effort) that refused them, for a resumed batch: the walk starts at the model after it."""
    pending = list(rows)
    for model, effort in (_next_models(cfg, *after) if after else cfg.triage_refusal_models):
        if not pending:
            return
        t.refusals.sent[f"{model}:{effort}"] += len(pending)
        say(f"fallback   {len(pending)} refused candidates go to {model}:{effort}", out)
        refused: List[Any] = []
        for start in range(0, len(pending), batch):
            group = pending[start:start + batch]
            # A fallback session is a session like any other: it starts only under the triage caps.
            why = sessions.usage_stop()
            if why:
                t.stopped, t.code = why, STOP_LIMIT
                alert(f"Stopped: {why}; the refused candidates not judged stay due", out)
                return
            t.sessions += 1
            label = f"{run_id}-{t.sessions}"
            recs = ctx.records(group)
            res = run_batch(cfg, recs, ctx.hubs_text(recs), ctx.options(recs), label, model, effort, extractor,
                            ctx.skill_dir)
            t.usage[SUBSCRIPTION].add(res.usage.as_dict())
            t.cache_for(SUBSCRIPTION, model, effort).add(res.usage)
            if res.outcome == OK:
                v = list(res.checked.verdicts.values())
                prov = Provenance(model, effort, SUBSCRIPTION, ctx.skill_version, ctx.phash, run_id)
                per = {x.cand_id: res.usage.share(len(v)) for x in v}
                t.by_route[SUBSCRIPTION] += write_verdicts(ctx.conn, v, prov, label, per, now_iso())
                record_failures(ctx.conn, res.checked.missing, ctx.phash, "no valid line", now_iso())
                say(f"ok         batch {t.sessions}  {len(group)} candidates on {model}:{effort}: {len(v)} verdicts",
                    out)
            elif res.outcome == REFUSED:
                refused += group
                alert(f"refused    batch {t.sessions}  {len(group)} candidates on {model}:{effort} ({res.reason})",
                      out)
            elif res.outcome in (USAGE_LIMIT, AUTH):
                what = "usage limit" if res.outcome == USAGE_LIMIT else "not logged in"
                t.stopped = f"{what} in a refusal fallback session on {model}:{effort}: {res.limit_text}"
                # The run's exit says why it stopped, as a stop in a main session does (3 usage, 2 login), so a
                # caller never takes it for a finished run.
                t.code = STOP_LIMIT if res.outcome == USAGE_LIMIT else STOP_LOGIN
                alert(f"Stopped: {t.stopped}; the refused candidates not judged stay due", out)
                return
            else:
                t.sessions_failed.append(f"batch {t.sessions} ({model}:{effort}): {res.reason}")
                record_failures(ctx.conn, _ids(group), ctx.phash, f"session failed: {res.reason}", now_iso())
                alert(f"failed     batch {t.sessions}  {len(group)} candidates on {model}:{effort} ({res.reason})",
                      out)
        pending = refused
    _all_refused(ctx, _ids(pending), t.refusals, out)


def _next_models(cfg: Config, model: str, effort: str) -> List[Tuple[str, str]]:
    """The fallback models after (model, effort): the whole list after the main model."""
    order = list(cfg.triage_refusal_models)
    if (model, effort) in order:
        return order[order.index((model, effort)) + 1:]
    return order


def refused_in(res: ApiResult) -> List[int]:
    return sorted(c for c, why in res.failed.items() if why == REFUSAL)


def api_fallback(ctx: Context, cfg: Config, run_id: str, ids: Sequence[int], model: str, effort: str,
                 route: BatchRoute, spend: Spend, t: Any, store: Any, out: Optional[TextIO]) -> None:
    """Batch API requests refused on (model, effort): each candidate down the rest of the list, one request per
    model. `store(prov, batch_id, result)` stores a result as run.py does; `t` is run.Totals."""
    if model == cfg.triage_model and effort == cfg.triage_effort:
        t.refusals.requests += len(ids)
    pending = list(ids)
    for m, e in _next_models(cfg, model, effort):
        if not pending:
            return
        t.refusals.sent[f"{m}:{e}"] += len(pending)
        say(f"Batch API: {len(pending)} refused requests go to {m}:{e}", out)
        template = BatchRecord("", run_id, "triage", m, e, ctx.phash, ctx.skill_version)
        rnd = api_round(route, ctx.conn, template, route.system(ctx.skill_text), ctx.records(rows_for(ctx.conn,
                        pending)), ctx.hubs, spend, out)
        t.left_out += rnd.left_out
        if rnd.result is None or rnd.record is None:
            if rnd.submitted and not rnd.ended:
                t.stopped = "a Batch API batch has not ended; the next run resumes it"
            return
        store(Provenance(m, e, BATCH_API, ctx.skill_version, ctx.phash, run_id), rnd.record.batch_id, rnd.result)
        pending = refused_in(rnd.result)
    _all_refused(ctx, pending, t.refusals, out)
