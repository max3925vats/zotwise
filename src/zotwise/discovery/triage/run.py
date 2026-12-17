"""`zotwise discovery triage` and the triage step of `discovery run`.

Triages what is due (inputs.due_rows), highest score first, in batches of `--batch` (default 25) candidates:
- route `subscription` (triage_mode, or --route): one session per batch. A candidate with no valid line goes to a
  later batch of the same run; after its second failed attempt it is listed as could not triage. A refused
  session is halved and retried on the main model down to single candidates; those refused alone go down
  `triage_refusal_models` (refusals.py). A refusal never counts toward a stop. A login error stops the
  run (exit 2); a usage limit stops it (exit 3) unless `triage_fallback = "batch_api"`, when the run's remaining
  candidates, the stopped batch's included, go to the Batch API within the run's cap (`api_usd_cap_per_run`, or
  a lower `--usd-total`).
- route `batch_api`: one Message Batch for all due candidates within the cap; a refused request goes down
  `triage_refusal_models`, one request per model (refusals.py).
Claude Code's own model switch after a refusal stays off, as in ingest: a session that would switch (a
`model_refusal_fallback` event) is stopped and counts as refused, so the split and the fallback list decide
which model judges.
Batches a stopped run left submitted are collected first. Every verdict is stored in `triage` with the model,
effort, route, batch id, skill version, prompt hash, the four usage counts and time. The report says how many
candidates went each way, gives per route and configuration the requests, cache hit rate and cost split
(cachereport.py), and splits the share above the bar and the verdict mix by title only or not.

The API key (apikey.py): a 401 or 403, a missing Keychain entry or a date past
`anthropic_key_expires` stops the Batch API route at once with one line, no retry. Verdicts already stored (a
fallback's subscription results among them) are kept, and the report lists the candidates not triaged. From 7
days before `anthropic_key_expires` the run prints a warning line, and the report repeats it.

Exit codes as summaries: 0 done, 1 stopped or error, 2 not logged in, `claude` unreachable or the API key
failed, 3 usage limit.
"""

import shutil
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, TextIO, Tuple

from ... import sessions
from ...exit_codes import EXIT_OK, EXIT_STOP, EXIT_UNREACHABLE as EXIT_LOGIN, EXIT_LIMIT
from ...config import Config
from ...console import alert, cut, item, progress, say
from ...run_lines import start_line
from ...ingest.extract import Extractor, run_claude
from ...ingest.protected import CHANGED
from ...ingest.transcript import login_stop
from .apikey import KeyFailure, check_not_expired, expiry_warning
from .apirun import Spend, api_round, now_iso, resume, spend_for
from .batch import ApiResult, ApiUnavailable, BatchRoute
from .cachereport import cache_lines
from .context import Context
from .inputs import due_rows, verdicts_for
from .monitor import title_only_lines
from .parallel import subscription_parallel
from .prices import write_multiplier_for
from .refusals import REFUSAL, RefusalTally, api_fallback, refused_in, rows_for, subscription_fallback
from .store import (FAILS_TO_GIVE_UP, BatchRecord, CacheStats, Provenance, Usage, gave_up, intents, pending_batches,
                    record_failures, write_verdicts)
from .subscription import AUTH, OK, REFUSED, USAGE_LIMIT, run_batch

SUBSCRIPTION, BATCH_API = "subscription", "batch_api"
DEFAULT_BATCH = 25
STOP_AFTER_FAILURES = 3
ClientFactory = Callable[[], Any]
CacheKey = Tuple[str, str, str]          # (route, model, effort)


def below_one(*counts: Optional[int]) -> bool:
    """A count given below 1: `--limit 0` would run everything and a negative limit count from the end, and
    `--batch 0` never ends; None (not given) is fine."""
    return any(c is not None and c < 1 for c in counts)


@dataclass(frozen=True)
class TriageOptions:
    route: Optional[str] = None      # --route; None: triage_mode
    batch: int = DEFAULT_BATCH
    limit: Optional[int] = None      # at most this many due candidates this run
    # A caller that runs triage once per batch (backlog, backfill) prints the start line itself, once; each
    # batch's own head line is then an item line (the log keeps it).
    head_as_item: bool = False
    # --usd-total: this run's Batch API spend, held to api_usd_cap_per_run as every one-off run's total is.
    usd_total: Optional[float] = None


@dataclass
class Totals:
    due: int = 0
    by_route: Counter = field(default_factory=Counter)          # candidates given a verdict, per route
    sessions: int = 0
    sessions_failed: List[str] = field(default_factory=list)
    refused: List[str] = field(default_factory=list)
    usage: Dict[str, Usage] = field(default_factory=lambda: {SUBSCRIPTION: Usage(), BATCH_API: Usage()})
    warnings: List[str] = field(default_factory=list)
    left_out: int = 0
    fell_back: int = 0
    stopped: str = ""
    code: int = EXIT_OK
    cache: Dict[CacheKey, CacheStats] = field(default_factory=dict)
    not_triaged: List[Any] = field(default_factory=list)      # rows the Batch API never got to (key failure)
    key_warning: str = ""
    refusals: RefusalTally = field(default_factory=RefusalTally)
    alert_below_bar: int = 0      # weekly Scholar Alert items due though below the bar

    def cache_for(self, route: str, model: str, effort: str) -> CacheStats:
        return self.cache.setdefault((route, model, effort), CacheStats())


def _store(ctx: Context, prov: Provenance, verdicts: Sequence[Any], batch_id: str,
           per_cand: Dict[int, Usage]) -> int:
    return write_verdicts(ctx.conn, verdicts, prov, batch_id, per_cand, now_iso())


def _fail(ctx: Context, ids: Sequence[int], reason: str) -> List[int]:
    """Records a failed attempt for each; returns those that may still be retried."""
    counts = record_failures(ctx.conn, ids, ctx.phash, reason, now_iso())
    return [c for c in ids if counts[c] < FAILS_TO_GIVE_UP]


def _store_api(ctx: Context, prov: Provenance, batch_id: str, res: ApiResult, t: Totals) -> None:
    t.by_route[BATCH_API] += _store(ctx, prov, list(res.checked.verdicts.values()), batch_id, res.per_cand)
    t.usage[BATCH_API].add(res.usage.as_dict())
    t.cache_for(BATCH_API, prov.model, prov.effort).merge(res.cache)
    t.warnings += res.checked.warnings()
    for reason in sorted(set(res.failed.values()) - {REFUSAL}):      # refusals go down the fallback list
        _fail(ctx, [c for c, r in res.failed.items() if r == reason], reason)


def _api(ctx: Context, cfg: Config, run_id: str, rows: Sequence[Any], route: BatchRoute, spend: Spend,
         t: Totals, out: Optional[TextIO]) -> None:
    prov = Provenance(cfg.triage_model, cfg.triage_effort, BATCH_API, ctx.skill_version, ctx.phash, run_id)
    template = BatchRecord("", run_id, "triage", cfg.triage_model, cfg.triage_effort, ctx.phash, ctx.skill_version)
    rnd = api_round(route, ctx.conn, template, route.system(ctx.skill_text), ctx.records(rows),
                    ctx.hubs, spend, out)
    t.left_out += rnd.left_out
    if rnd.short_prefix:
        t.warnings.append(rnd.short_prefix)
    if rnd.result is not None and rnd.record is not None:
        _store_api(ctx, prov, rnd.record.batch_id, rnd.result, t)
        _api_refusals(ctx, cfg, run_id, rnd.result, prov, route, spend, t, out)
    elif rnd.submitted and not rnd.ended:
        t.stopped = "a Batch API batch has not ended; the next run resumes it"


def _api_refusals(ctx: Context, cfg: Config, run_id: str, res: ApiResult, prov: Provenance, route: BatchRoute,
                  spend: Spend, t: Totals, out: Optional[TextIO]) -> None:
    refused = refused_in(res)
    if refused:
        api_fallback(ctx, cfg, run_id, refused, prov.model, prov.effort, route, spend, t,
                     lambda p, bid, r: _store_api(ctx, p, bid, r, t), out)


def _subscription(ctx: Context, cfg: Config, run_id: str, rows: Sequence[Any], opts: TriageOptions,
                  extractor: Extractor, t: Totals, out: Optional[TextIO]) -> List[Any]:
    """Runs the sessions; returns the rows left for the Batch API after a usage limit (empty otherwise)."""
    prov = Provenance(cfg.triage_model, cfg.triage_effort, SUBSCRIPTION, ctx.skill_version, ctx.phash, run_id)
    settings = sessions.current()
    if settings.pooled:
        # Several sessions at once, or the usage check before each start.
        return subscription_parallel(ctx, cfg, run_id, rows, opts.batch, extractor, t, out, settings, _store, _fail,
                                     prov, {"login": EXIT_LOGIN, "stop": EXIT_STOP, "limit": EXIT_LIMIT})
    queue: Deque[Any] = deque(rows)
    halves: Deque[List[Any]] = deque()     # halves of refused batches, retried first on the main model
    alone: List[Any] = []                  # refused on their own by the main model
    consecutive = 0
    while queue or halves:
        # The task's caps before each session; at one, the run ends like a usage limit (exit 3) and sends nothing
        # to the Batch API: only a real usage-limit rejection may, under triage_fallback.
        why = sessions.usage_stop()
        if why is not None:
            t.stopped, t.code = why, EXIT_LIMIT
            alert(f"Stopped: {t.stopped}; " + ("triage_fallback is none" if cfg.triage_fallback != BATCH_API
                                               else "a stop at a usage cap sends nothing to the Batch API"), out)
            return []
        group = halves.popleft() if halves else [queue.popleft() for _ in range(min(opts.batch, len(queue)))]
        t.sessions += 1
        label = f"{run_id}-{t.sessions}"
        recs = ctx.records(group)
        res = run_batch(cfg, recs, ctx.hubs_text(recs), ctx.options(recs), label, cfg.triage_model,
                        cfg.triage_effort, extractor, ctx.skill_dir)
        t.usage[SUBSCRIPTION].add(res.usage.as_dict())
        t.cache_for(SUBSCRIPTION, cfg.triage_model, cfg.triage_effort).add(res.usage)
        ids = [int(r["cand_id"]) for r in group]
        by_id = {int(r["cand_id"]): r for r in group}
        if res.outcome == OK:
            v = list(res.checked.verdicts.values())
            per = {x.cand_id: res.usage.share(len(v)) for x in v}
            t.by_route[SUBSCRIPTION] += _store(ctx, prov, v, label, per)
            t.warnings += [f"batch {t.sessions}: {w}" for w in res.checked.warnings()]
            queue.extend(by_id[c] for c in _fail(ctx, res.checked.missing, "no valid line"))
            item(f"ok         batch {t.sessions}  {len(group)} candidates: {len(v)} verdicts, "
                f"{len(res.checked.missing)} without a valid line  {res.seconds:.0f}s", out)
            consecutive = 0
            continue
        if res.outcome == USAGE_LIMIT:
            left = group + [r for half in halves for r in half] + list(queue) + alone
            if cfg.triage_fallback == BATCH_API:
                alert(f"usage limit at batch {t.sessions} ({res.limit_text}); the remaining {len(left)} candidates "
                      "go to the Batch API (triage_fallback)", out)
                t.fell_back = len(left)
                return left
            t.stopped, t.code = f"usage or rate limit at batch {t.sessions}: {res.limit_text}", EXIT_LIMIT
            alert(f"Stopped: {t.stopped}; triage_fallback is none", out)
            return []
        if res.outcome == AUTH:
            t.stopped, t.code = login_stop(f"batch {t.sessions}", res.limit_text), EXIT_LOGIN
            alert(f"Stopped: {t.stopped}", out)
            return []
        if res.outcome == REFUSED:
            # Never a failed attempt, never toward the stop: halve and retry, or set aside for the fallback models.
            t.refused.append(f"batch {t.sessions}: {res.reason}")
            t.refusals.batches += 1
            alert(f"refused    batch {t.sessions}  {len(group)} candidates  ({res.reason})", out)
            if len(group) > 1:
                t.refusals.splits += 1
                half = len(group) // 2
                halves.extendleft([group[half:], group[:half]])
            else:
                alone.extend(group)
            continue
        t.sessions_failed.append(f"batch {t.sessions}: {res.reason}")
        alert(f"{'failed':<10} batch {t.sessions}  {len(group)} candidates  ({res.reason})", out)
        queue.extend(by_id[c] for c in _fail(ctx, ids, f"session failed: {res.reason}"))
        if res.reason.startswith(CHANGED):
            t.stopped, t.code = res.reason, EXIT_STOP
            return []
        consecutive += 1
        if consecutive >= STOP_AFTER_FAILURES:
            t.stopped, t.code = f"{STOP_AFTER_FAILURES} consecutive failed sessions", EXIT_STOP
            alert(f"Stopped: {t.stopped}", out)
            return []
    subscription_fallback(ctx, cfg, run_id, alone, opts.batch, extractor, t, out)
    return []


def _today() -> date:
    """Today's date; a function so tests can set it."""
    return date.today()


def _key_failed(t: Totals, exc: KeyFailure, rows: Sequence[Any], out: Optional[TextIO]) -> None:
    """The Batch API route stops: one line, no retry; `rows` are listed as not triaged."""
    t.stopped, t.code = str(exc), EXIT_LOGIN
    t.not_triaged = list(rows)
    alert(str(exc), out)


def triage(ctx: Context, cfg: Config, run_id: str, opts: TriageOptions, out: Optional[TextIO],
           extractor: Extractor = run_claude, client_factory: Optional[ClientFactory] = None,
           route_factory: Callable[[Any], BatchRoute] = BatchRoute, today: Optional[date] = None,
           rows: Optional[Sequence[Any]] = None, spend: Optional[Spend] = None) -> Totals:
    """Triages what is due on an open store; the caller holds the lock.

    The backlog passes its own `rows` (one ranked or check batch, in its order) instead of what is
    due, and one `spend` shared by every batch of its invocation; the weekly path passes neither. Whether a usage
    limit falls back to the Batch API is `cfg.triage_fallback`, which the backlog sets per invocation."""
    t = Totals()
    route_name = opts.route or cfg.triage_mode
    if spend is None:
        spend = spend_for(cfg, opts.usd_total)
    api: Optional[BatchRoute] = None
    today = today or _today()
    t.key_warning = expiry_warning(cfg.anthropic_key_expires, today) or ""
    if t.key_warning:
        alert(t.key_warning, out)

    def api_route() -> BatchRoute:
        nonlocal api
        if api is None:
            check_not_expired(cfg.anthropic_key_expires, today)
            from .batch import default_client   # noqa: PLC0415
            api = route_factory((client_factory or default_client)())
            api.poll_minutes = cfg.api_batch_poll_minutes
            api.max_wait_hours = cfg.api_batch_max_wait_hours
        return api

    fallback_stopped = False
    if pending_batches(ctx.conn, "triage") or intents(ctx.conn, "triage"):
        try:
            for rec, res in resume(api_route(), ctx.conn, "triage", ctx.options_for, out):
                prov = Provenance(rec.model, rec.effort, BATCH_API, rec.skill_version, rec.prompt_hash, rec.run_id)
                _store_api(ctx, prov, rec.batch_id, res, t)
                # The batch was paid when it was sent; what it refused goes down the refusal models on this
                # run's route, so a subscription run spends nothing new on the API.
                if route_name == SUBSCRIPTION:
                    refused = refused_in(res)
                    # Refused requests are counted for every resumed batch, also those after a stop below.
                    t.refusals.requests += len(refused)
                    if refused and not fallback_stopped:
                        subscription_fallback(ctx, cfg, run_id, rows_for(ctx.conn, refused), opts.batch, extractor,
                                              t, out, after=(rec.model, rec.effort))
                        # A usage limit, cap or login failure there would meet every later session too.
                        fallback_stopped = bool(t.code)
                else:
                    _api_refusals(ctx, cfg, rec.run_id, res, prov, api_route(), spend, t, out)
        except KeyFailure as exc:
            # Only this route stops: on the subscription route the sessions still run, without a fallback.
            _key_failed(t, exc, [], out)
            if route_name == BATCH_API:
                return t
    if rows is None:
        rows = due_rows(ctx.conn, ctx.bar.model_version, ctx.phash, ctx.skip)
        t.alert_below_bar = sum(1 for r in rows if not r["above_bar"])
    else:
        rows = list(rows)
    # Counted before any stop, so a report of a run stopped below still says how many were due.
    t.due = len(rows)
    if not fallback_stopped:
        rows = rows[:opts.limit] if opts.limit is not None else rows      # 0 is a limit too; only None is none
    head = (f"Triage: {t.due} due" + (f", this run takes {len(rows)} (--limit)" if len(rows) < t.due else "")
            + (", none this run (the refusal fallback stopped)" if fallback_stopped else "")
            + f"; skill {ctx.skill_version}, prompt {ctx.phash}; hubs {len(ctx.hubs)}")
    if opts.head_as_item:
        item(head, out)
    else:
        # The cap this run enforces on the Batch API, its own route or the fallback after a usage limit.
        may_spend = route_name == BATCH_API or cfg.triage_fallback == BATCH_API
        say(head + "\n" + start_line(cfg.triage_model, cfg.triage_effort, route_name,
                                     spend.cap if may_spend else None), out)
    if fallback_stopped:
        # The head and start line are written all the same, since the refusal walk ran sessions on this route.
        # The refused papers, and those due now, stay due for the next run.
        return t
    if not rows:
        return t
    if route_name == SUBSCRIPTION:
        if extractor is run_claude and shutil.which("claude") is None:
            t.stopped, t.code = "the `claude` command is not on PATH", EXIT_LOGIN
            alert(t.stopped, out)
            return t
        # The ok lines go to the log on a terminal, so the spinner shows the run is working.
        with progress(None, f"triage sessions ({len(rows)} candidates)"):
            rows = _subscription(ctx, cfg, run_id, rows, opts, extractor, t, out)
    if rows and t.code == EXIT_LOGIN:          # the key already failed this run: no Batch API
        t.not_triaged = list(rows)
    elif rows:
        try:
            _api(ctx, cfg, run_id, rows, api_route(), spend, t, out)
        except KeyFailure as exc:
            _key_failed(t, exc, rows, out)
        except ApiUnavailable as exc:
            # No `anthropic` package: a plain failure (1). Returned rather than raised, so the totals of the
            # sessions that ran before the fallback reach the report and the result line.
            t.stopped, t.code = str(exc), EXIT_STOP
            t.not_triaged = list(rows)
            alert(t.stopped, out)
    return t


def report_lines(ctx: Context, run_id: str, t: Totals) -> List[str]:
    lines = [f"Triaged: {sum(t.by_route.values())} of {t.due} due (subscription {t.by_route[SUBSCRIPTION]}, "
             f"Batch API {t.by_route[BATCH_API]})"
             + (f"; {t.fell_back} sent to the Batch API after a usage limit" if t.fell_back else "")]
    if t.alert_below_bar:
        lines.append(f"  alert items below the bar sent to triage: {t.alert_below_bar}")
    if t.sessions:
        u = t.usage[SUBSCRIPTION]
        lines.append(f"  sessions {t.sessions}: failed {len(t.sessions_failed)}, refused {len(t.refused)}; tokens in "
                     f"{u.tokens_in}, out {u.output_tokens}")
    for (route, model, effort), stats in sorted(t.cache.items()):
        name = "Subscription" if route == SUBSCRIPTION else "Batch API"
        lines += [f"  {x}" for x in cache_lines(f"{name} {model}:{effort}", model, stats, write_multiplier_for(route))]
    if t.left_out:
        lines.append(f"  over the Batch API cap, still due: {t.left_out}")
    lines += t.refusals.lines()
    lines += cut([f"  {w}" for w in t.warnings])
    lost = gave_up(ctx.conn, ctx.phash)
    if lost:
        # Kept for the prompt across runs, so the count grows: the titles are examples, all with --verbose.
        lines.append(f"Could not triage, under this prompt in all ({len(lost)}, failed twice or refused by every model):")
        lines += cut([f"  {r['title']} ({'https://doi.org/' + r['doi'] if r['doi'] else 'no DOI'}): {r['reason']}"
                      for r in lost])
    if t.not_triaged:
        lines.append(f"Not triaged ({len(t.not_triaged)}, the Batch API route stopped; still due):")
        lines += cut([f"  {r['title']} ({'https://doi.org/' + r['doi'] if r['doi'] else 'no DOI'})"
                      for r in t.not_triaged])
    lines += title_only_lines(ctx.conn, ctx.bar.model_version, ctx.skip, run_id, verdicts_for(ctx.skill_version))
    if t.key_warning:
        lines.append(t.key_warning)
    if t.stopped:
        lines.append(f"Stopped: {t.stopped}")
    return lines
