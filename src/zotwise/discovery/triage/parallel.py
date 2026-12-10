"""Triage on the subscription route with several sessions at once, or with the usage check before each start.

The weekly run, the backlog and the backfill all triage through `run.triage`, so this serves all three. The rows are
cut into batches of `opts.batch` up front; a refused batch's halves and the candidates of a failed session that may
try again join the queue as new batches. Sessions run on worker threads and the parent stores each one's verdicts as
it finishes (the store is discovery's; only the parent writes it). A usage limit, or a usage threshold reached before
a start, sends what is left (the limited batches, every batch not started, the candidates refused alone) to the Batch
API when `triage_fallback` is `batch_api`, as the one-at-a-time loop does; a login stop and three consecutive failures
stop starting; a protected path changed also stops the running sessions.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, TextIO

from ...config import Config
from ...console import alert, item
from ...ingest.extract import Extractor
from ...ingest.protected import CHANGED
from ...ingest.transcript import login_stop
from ...sessions import STOP_ALL, STOP_STARTING, Settings, Stop, run_pool
from .context import Context
from .refusals import subscription_fallback
from .subscription import AUTH, OK, REFUSED, USAGE_LIMIT, run_batch

BATCH_API = "batch_api"
STOP_AFTER_FAILURES = 3


@dataclass
class _Group:
    rows: List[Any]
    number: int = 0          # the session number, set at its start
    label: str = ""
    # Built at the start, in the parent: they read the store, whose connection belongs to the parent's thread.
    built: Any = None


@dataclass
class _State:
    consecutive: int = 0
    limited: List[Any] = field(default_factory=list)       # rows of usage-limited sessions
    limit_text: str = ""
    limit_at: int = 0
    alone: List[Any] = field(default_factory=list)


def subscription_parallel(ctx: Context, cfg: Config, run_id: str, rows: Sequence[Any], batch: int,
                          extractor: Extractor, t: Any, out: Optional[TextIO], settings: Settings,
                          store: Any, fail: Any, prov: Any, codes: Dict[str, int],
                          cap_fallback: bool = True) -> List[Any]:
    """The rows left for the Batch API after a usage limit (empty otherwise). `store`, `fail` and `prov` are
    run.py's own steps and provenance, so verdicts are stored exactly as one at a time; `codes` its exit codes.
    `cap_fallback` False (the Sunday run): a stop at a usage cap sends nothing to the Batch API."""
    queue: List[_Group] = [_Group(list(rows[i:i + batch])) for i in range(0, len(rows), batch)]
    st = _State()

    def start(g: _Group) -> None:
        t.sessions += 1
        g.number, g.label = t.sessions, f"{run_id}-{t.sessions}"
        recs = ctx.records(g.rows)
        g.built = (recs, ctx.hubs_text(recs), ctx.options(recs))

    def work(g: _Group) -> Any:
        recs, hubs_text, options = g.built
        return run_batch(cfg, recs, hubs_text, options, g.label, cfg.triage_model, cfg.triage_effort, extractor,
                         ctx.skill_dir)

    def done(g: _Group, res: Any) -> Optional[Stop]:
        t.usage["subscription"].add(res.usage.as_dict())
        t.cache_for("subscription", cfg.triage_model, cfg.triage_effort).add(res.usage)
        by_id = {int(r["cand_id"]): r for r in g.rows}
        if res.outcome == OK:
            v = list(res.checked.verdicts.values())
            per = {x.cand_id: res.usage.share(len(v)) for x in v}
            t.by_route["subscription"] += store(ctx, prov, v, g.label, per)
            t.warnings += [f"batch {g.number}: {w}" for w in res.checked.warnings()]
            again = [by_id[c] for c in fail(ctx, res.checked.missing, "no valid line")]
            if again:
                queue.append(_Group(again))
            item(f"ok         batch {g.number}  {len(g.rows)} candidates: {len(v)} verdicts, "
                f"{len(res.checked.missing)} without a valid line  {res.seconds:.0f}s", out)
            st.consecutive = 0
            return None
        if res.outcome == USAGE_LIMIT:
            st.limited += g.rows
            if not st.limit_text:
                st.limit_text, st.limit_at = res.limit_text, g.number
            return Stop(STOP_STARTING, f"usage or rate limit at batch {g.number}: {res.limit_text}")
        if res.outcome == AUTH:
            t.stopped, t.code = login_stop(f"batch {g.number}", res.limit_text), codes["login"]
            alert(f"Stopped: {t.stopped}", out)
            return Stop(STOP_STARTING, t.stopped)
        if res.outcome == REFUSED:
            # Never a failed attempt, never toward the stop: halve and retry, or set aside for the fallback models.
            t.refused.append(f"batch {g.number}: {res.reason}")
            t.refusals.batches += 1
            alert(f"refused    batch {g.number}  {len(g.rows)} candidates  ({res.reason})", out)
            if len(g.rows) > 1:
                t.refusals.splits += 1
                half = len(g.rows) // 2
                queue.extend([_Group(g.rows[:half]), _Group(g.rows[half:])])
            else:
                st.alone += g.rows
            return None
        t.sessions_failed.append(f"batch {g.number}: {res.reason}")
        alert(f"{'failed':<10} batch {g.number}  {len(g.rows)} candidates  ({res.reason})", out)
        again = [by_id[c] for c in fail(ctx, [int(r["cand_id"]) for r in g.rows], f"session failed: {res.reason}")]
        if again:
            queue.append(_Group(again))
        if res.reason.startswith(CHANGED):
            t.stopped, t.code = res.reason, codes["stop"]
            return Stop(STOP_ALL, res.reason)
        st.consecutive += 1
        if st.consecutive >= STOP_AFTER_FAILURES:
            t.stopped, t.code = f"{STOP_AFTER_FAILURES} consecutive failed sessions", codes["stop"]
            alert(f"Stopped: {t.stopped}", out)
            return Stop(STOP_STARTING, t.stopped)
        return None

    pool = run_pool(queue, work, done, settings.workers, settings.usage_check(), start)
    if st.limited or pool.usage_stopped:
        left = st.limited + [r for g in pool.not_started for r in g.rows] + st.alone
        why = (f"usage limit at batch {st.limit_at} ({st.limit_text})" if st.limited else pool.stopped or "usage")
        if cfg.triage_fallback == BATCH_API and (st.limited or cap_fallback):
            alert(f"{why}; the remaining {len(left)} candidates go to the Batch API (triage_fallback)", out)
            t.fell_back = len(left)
            return left
        t.stopped = (f"usage or rate limit at batch {st.limit_at}: {st.limit_text}" if st.limited
                     else pool.stopped)
        t.code = codes["limit"]
        alert(f"Stopped: {t.stopped}; " + ("triage_fallback is none" if cfg.triage_fallback != BATCH_API
                                           else "a stop at a usage cap sends nothing to the Batch API"), out)
        return []
    if t.stopped:
        return []
    subscription_fallback(ctx, cfg, run_id, st.alone, batch, extractor, t, out)
    return []
