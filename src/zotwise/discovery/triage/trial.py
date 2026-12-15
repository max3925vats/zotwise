"""`zotwise discovery triage-trial`: runs the named sample once per configuration on
one route and stores the verdicts in `trial_verdicts`, apart from `triage` (trial verdicts are never labels),
with tokens, sessions and wall time in `trial_usage`, both keyed by the skill version too. Resumable: a candidate
a configuration already judged on that route with the current skill is not sent again (a new skill reruns it, and
the older rows stay), and Batch API batches a stopped trial left submitted are collected first.

On the subscription route a usage limit or login error stops the trial (no fallback: the trial measures a
route, and moving it to the API would spend credits unasked); run it again after the reset to go on. A candidate
with no valid line is tried once more in a later batch, then stored as could not triage.

On the Batch API route a rejected or missing API key, or a date past `anthropic_key_expires`, stops the trial
with one line (apikey.py), no retry; what was judged is kept and the note is still written.
"""

import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, TextIO, Tuple

from ... import sessions
from ...config import EFFORTS
from ...exit_codes import EXIT_OK, EXIT_STOP, EXIT_UNREACHABLE as EXIT_LOGIN, EXIT_LIMIT
from ...console import alert, item, say
from ...ingest.extract import Extractor
from .apikey import KeyFailure
from .apirun import Spend, api_round, now_iso, resume, spend_for
from .batch import BatchRoute
from .context import Context
from .store import BatchRecord, CacheStats, Usage, add_trial_usage, write_trial
from .subscription import AUTH, OK, USAGE_LIMIT, run_batch

# The trial's default configurations: the chosen model and the refusal fallback.
DEFAULT_CONFIGS = ("claude-opus-5:medium", "claude-sonnet-5-5:medium")


def parse_configs(text: Optional[str]) -> List[Tuple[str, str]]:
    """"M:E,M:E" -> [(model, effort)]. Raises ValueError on a malformed entry or an unknown effort."""
    out = []
    for part in (text.split(",") if text else DEFAULT_CONFIGS):
        model, _, effort = part.strip().rpartition(":")
        if not model or effort not in EFFORTS:
            raise ValueError(f"--configs: {part.strip()!r} is not MODEL:EFFORT with effort one of {', '.join(EFFORTS)}")
        out.append((model, effort))
    return list(dict.fromkeys(out))


@dataclass
class TrialTotals:
    stopped: str = ""
    code: int = EXIT_OK
    judged: Dict[Tuple[str, str], int] = field(default_factory=dict)
    sent: int = 0                  # candidates given a verdict or a final could-not-triage this run
    left: int = 0                  # still to judge after this run (an arm's run)


def _done(conn: Any, sample: str, model: str, effort: str, route: str, skill: str, variant: str = "") -> set:
    return {int(r[0]) for r in conn.execute("SELECT cand_id FROM trial_verdicts WHERE sample = ? AND model = ? AND "
                                            "effort = ? AND route = ? AND skill_version = ? AND variant = ?",
                                            (sample, model, effort, route, skill, variant))}


def _rows(conn: Any, ids: Sequence[int]) -> List[Any]:
    if not ids:
        return []
    by_id = {int(r["cand_id"]): r for r in conn.execute(
        f"SELECT * FROM candidates WHERE cand_id IN ({', '.join('?' * len(ids))})", list(ids))}
    return [by_id[i] for i in ids if i in by_id]


def _subscription(ctx: Context, sample: str, model: str, effort: str, rows: Sequence[Any], run_id: str,
                  batch: int, extractor: Extractor, t: TrialTotals, out: Optional[TextIO], variant: str = "") -> None:
    queue: Deque[Any] = deque(rows)
    tries: Dict[int, int] = {}
    n = 0
    tag = (ctx.interests.name, ctx.interests.sha256) if ctx.interests is not None else None
    while queue:
        if ctx.interests is not None and ctx.interests.changed():
            # Every verdict of an arm must come from one version of the file.
            t.stopped = f"{ctx.interests.path} changed during the run; make a new version file and start the arm again"
            t.code = EXIT_STOP
            alert(f"Stopped: {t.stopped}", out)
            return
        # Each arm's session is a triage session: it starts only under the triage caps, by hand too.
        why = sessions.usage_stop()
        if why:
            t.stopped, t.code = why, EXIT_LIMIT
            alert(f"Stopped: {why}; run the trial again to go on", out)
            return
        group = [queue.popleft() for _ in range(min(batch, len(queue)))]
        n += 1
        label = f"{run_id}-{variant + '-' if variant else ''}{model}-{effort}-{n}"
        recs = ctx.records(group)
        res = run_batch(ctx.cfg, recs, ctx.hubs_text(recs), ctx.options(recs), label, model, effort, extractor,
                        ctx.skill_dir, interests=ctx.interests_text)
        add_trial_usage(ctx.conn, sample, model, effort, "subscription", ctx.skill_version, run_id, 1, len(group),
                        res.usage, res.seconds, variant=variant, interests=tag)
        if res.outcome in (USAGE_LIMIT, AUTH):
            t.stopped = f"{'usage limit' if res.outcome == USAGE_LIMIT else 'not logged in'} at {model}:{effort} " \
                        f"batch {n}: {res.limit_text}"
            t.code = EXIT_LIMIT if res.outcome == USAGE_LIMIT else EXIT_LOGIN
            alert(f"Stopped: {t.stopped}; run the trial again to go on", out)
            return
        verdicts = list(res.checked.verdicts.values()) if res.outcome == OK else []
        missing = res.checked.missing if res.outcome == OK else [int(r["cand_id"]) for r in group]
        retry: List[int] = []
        lost: List[int] = []
        for c in missing:
            tries[c] = tries.get(c, 0) + 1
            (retry if tries[c] < 2 else lost).append(c)
        write_trial(ctx.conn, sample, model, effort, "subscription", ctx.skill_version, verdicts, lost, label,
                    now_iso(), variant=variant)
        t.sent += len(verdicts) + len(lost)
        by_id = {int(r["cand_id"]): r for r in group}
        queue.extend(by_id[c] for c in retry)
        item(f"{model}:{effort} batch {n}: {res.outcome}, {len(verdicts)} verdicts"
             + (f" ({res.reason})" if res.outcome != OK else "") + f"  {res.seconds:.0f}s", out,
             problem=res.outcome != OK)


def _api(ctx: Context, sample: str, model: str, effort: str, rows: Sequence[Any], run_id: str, route: BatchRoute,
         spend: Spend, t: TrialTotals, out: Optional[TextIO]) -> None:
    template = BatchRecord("", run_id, "trial", model, effort, ctx.phash, ctx.skill_version, sample=sample)
    started = time.monotonic()
    rnd = api_round(route, ctx.conn, template, route.system(ctx.skill_text), ctx.records(rows),
                    ctx.hubs, spend, out)
    if rnd.result is None or rnd.record is None:
        if rnd.submitted:
            t.stopped = f"batch for {model}:{effort} has not ended; run the trial again to collect it"
            t.code = EXIT_STOP
        return
    _store_api(ctx, sample, model, effort, ctx.skill_version, run_id, rnd.record.batch_id, rnd.result,
               time.monotonic() - started)


def _store_api(ctx: Context, sample: str, model: str, effort: str, skill: str, run_id: str, batch_id: str,
               res: Any, seconds: float) -> None:
    write_trial(ctx.conn, sample, model, effort, "batch_api", skill, list(res.checked.verdicts.values()),
                sorted(res.failed), batch_id, now_iso(), res.per_cand)
    add_trial_usage(ctx.conn, sample, model, effort, "batch_api", skill, run_id, 1,
                    len(res.checked.verdicts) + len(res.failed), res.usage, seconds, res.cache)


def run_trial(ctx: Context, sample: str, members: Sequence[Any], configs: Sequence[Tuple[str, str]], route: str,
              limit: Optional[int], run_id: str, extractor: Extractor, batch: int,
              api_factory: Callable[[], BatchRoute], out: Optional[TextIO], variant: str = "",
              usd_total: Optional[float] = None) -> TrialTotals:
    """`variant` (an arm of the redesign test): its verdicts are kept apart under that name, and `limit` counts
    the papers still to judge, so a run in a series of runs always moves on; otherwise `limit` takes the first N
    of the sample."""
    t = TrialTotals()
    try:
        _run(ctx, sample, members, configs, route, limit, run_id, extractor, batch, api_factory, t, out, variant,
             usd_total)
    except KeyFailure as exc:
        t.stopped, t.code = str(exc), EXIT_LOGIN
        alert(str(exc), out)
    return t


def _run(ctx: Context, sample: str, members: Sequence[Any], configs: Sequence[Tuple[str, str]], route: str,
         limit: Optional[int], run_id: str, extractor: Extractor, batch: int, api_factory: Callable[[], BatchRoute],
         t: TrialTotals, out: Optional[TextIO], variant: str = "", usd_total: Optional[float] = None) -> None:
    take = [m.cand_id for m in members][:limit] if limit and not variant else [m.cand_id for m in members]
    spend = spend_for(ctx.cfg, usd_total)
    api: Optional[BatchRoute] = None
    if route == "batch_api":
        api = api_factory()
        for rec, res in resume(api, ctx.conn, "trial", ctx.options_for, out):
            if rec.sample:
                _store_api(ctx, rec.sample, rec.model, rec.effort, rec.skill_version, rec.run_id, rec.batch_id,
                           res, 0.0)
    for model, effort in configs:
        todo = [c for c in take if c not in _done(ctx.conn, sample, model, effort, route, ctx.skill_version, variant)]
        say(f"{model}:{effort} on {route}, skill {ctx.skill_version}{f', arm {variant}' if variant else ''}: "
            f"{len(take) - len(todo)} of {len(take)} already judged, {len(todo)} to go"
            + (f", this run at most {limit}" if variant and limit and limit < len(todo) else ""), out)
        rows = _rows(ctx.conn, todo[:limit] if variant and limit else todo)
        if rows and route == "subscription":
            _subscription(ctx, sample, model, effort, rows, run_id, batch, extractor, t, out, variant)
        elif rows and api is not None:
            _api(ctx, sample, model, effort, rows, run_id, api, spend, t, out)
        done = _done(ctx.conn, sample, model, effort, route, ctx.skill_version, variant) & set(take)
        t.judged[(model, effort)] = len(done)
        t.left += len(take) - len(done)
        if t.stopped:
            break


def usage_of(conn: Any, sample: str) -> Dict[Tuple[str, str, str, str], Dict[str, Any]]:
    """A configuration trial's (an arm's rows are its own) (model, effort, route, skill version) -> summed sessions, candidates, tokens, seconds and cache counts over every run."""
    out: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    for r in conn.execute("SELECT model, effort, route, SUM(sessions), SUM(candidates), SUM(input_tokens), "
                          "SUM(cache_creation_input_tokens), SUM(cache_read_input_tokens), SUM(output_tokens), "
                          "SUM(seconds), SUM(requests), SUM(requests_cache_read), skill_version FROM trial_usage "
                          "WHERE sample = ? AND variant = '' GROUP BY model, effort, route, skill_version", (sample,)):
        u = Usage(int(r[5] or 0), int(r[6] or 0), int(r[7] or 0), int(r[8] or 0))
        out[(r[0], r[1], r[2], r[12])] = {"sessions": int(r[3] or 0), "candidates": int(r[4] or 0), "usage": u,
                                          "seconds": float(r[9] or 0.0),
                                          "cache": CacheStats(int(r[10] or 0), int(r[11] or 0), u)}
    return out
