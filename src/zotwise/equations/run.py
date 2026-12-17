"""`zotwise equations fill [--dry-run] [--limit N] [--keys KEY ...] [--model M] [--effort L] [--redo]
[--no-render]`: find the due null equations, render their pages, run one
session per batch, check, store, then re-render unless `--no-render`. Takes the library lock.

A dry run lists what is due with page counts, and the no page and no PDF counts, and writes nothing but its run
log. Stop rules and exit codes as summaries: 0 finished or nothing to do; 2 the
`claude` command unreachable or not logged in; 3 stopped on a usage or rate limit; 5 the library lock held by
another process; 1 any other early stop (3 consecutive failed sessions, a protected path changed, skill not pinned,
pdftoppm missing) and every error. A stop keeps every session already checked and stored.
"""

import logging
import shutil
import sys
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, TextIO, Tuple

from .. import sessions
from ..batch_api import ApiRun, BatchStore, api_run, with_total
from ..discovery.triage.apikey import KeyFailure
from ..discovery.triage.batch import ApiUnavailable
from ..logs.slim import slim_after_session
from ..skill_batch import ROUTE
from ..config import Config
from ..console import alert, cut, examples, item, progress, result, run_console, run_id_for, say, verbose_now
from ..run_lines import result_line, start_line, usage_line
from ..experiment.plan import skill_hash
from ..ingest.extract import Extractor, run_claude, utc_iso, utc_stamp
from ..ingest.own_writes import holding_lazy, store
from ..ingest.protected import CHANGED, protected_paths, writing
from ..ingest.transcript import LOGIN_LINE, login_stop
from ..lock import LIBRARY, Held, LockHeld
from ..exit_codes import EXIT_LIMIT, EXIT_LOCK, EXIT_OK, EXIT_STOP, EXIT_UNREACHABLE
from ..refusal_fallback import Model, Tally, header_line, models_for
from ..run_options import override_lines
from ..sessions import STOP_ALL, STOP_STARTING, Stop, run_pool
from .checks import Checked, OutputUnreadable, check, parse_output
from .due import Due, DueError, Plan, no_snapshot_line, pages_of, plan
from .inputs import batches, write_batch
from . import api_route as equations_api
from .pages import PageRenderer, ToolMissing, find_pdftoppm, pdftoppm_renderer
from .report import report
from .session import AUTH, EQUATIONS_SKILL_DIR, FAILED, OK, REFUSED, USAGE_LIMIT, run_session, skill_missing
from .store import DPI, Fill, Provenance, clear_refused, connect, mark_refused, read_refused, write_fill
from . import fallback as equations_fallback
from ..session_tmp import session_tmp

logger = logging.getLogger(__name__)
STOP_AFTER_FAILURES = 3
DEFAULT_LIMIT = 80


@dataclass(frozen=True)
class FillOptions:
    dry_run: bool = False
    limit: int = DEFAULT_LIMIT
    keys: Sequence[str] = ()
    model: Optional[str] = None      # --model and --effort: this run only, over equations_model and equations_effort
    effort: Optional[str] = None
    redo: bool = False               # with keys: their stored answers other than transcribed are due again
    no_render: bool = False
    # Sessions at once (over session_workers) and the usage thresholds.
    workers: Optional[int] = None
    five_hour_max: Optional[float] = None
    weekly_max: Optional[float] = None
    # --route over equations_route, and --usd-total, this run's Batch API cap when lower.
    route: Optional[str] = None
    usd_total: Optional[float] = None
    # --no-fallback, this run only: refused equations go to no model of equations_refusal_models.
    no_fallback: bool = False


@dataclass
class RunTotals:
    batches: int = 0
    ok: int = 0
    failed: List[str] = field(default_factory=list)
    refused: List[str] = field(default_factory=list)
    equations_ok: int = 0                                  # equations stored (auto_run.sh --total counts these)
    by_status: Counter = field(default_factory=Counter)
    by_confidence: Counter = field(default_factory=Counter)
    dropped: List[str] = field(default_factory=list)
    missing: List[str] = field(default_factory=list)
    page_failed: List[str] = field(default_factory=list)
    held: List[str] = field(default_factory=list)
    stopped: Optional[str] = None
    usage: Counter = field(default_factory=Counter)
    seconds: float = 0.0
    # The route, and on the Batch API route its cost, the batches still open,
    # the pieces over the cap, the papers split over requests; `fell_back` counts equations sent after a usage limit.
    route: str = "subscription"
    usd_spent: float = 0.0
    batches_open: List[str] = field(default_factory=list)
    over_cap: List[str] = field(default_factory=list)
    split_papers: List[str] = field(default_factory=list)
    fell_back: int = 0
    # Equations brought in at the start of a subscription run from Batch API batches left open.
    collected: int = 0
    # The ceilings submitted to the Batch API this run (a fallback batch keeps within the rest of the cap),
    # and the refusal fallback's counts.
    api_ceiling: float = 0.0
    fallback: Tally = field(default_factory=Tally)


def plan_lines(p: Plan, due: Sequence[Due], run: Sequence[Due], limit: int) -> List[str]:
    """The counts a dry run and a run start with. `due`: the plan's due equations less those waiting in an open
    batch, so the --limit note appears only when --limit cut something."""
    lines = [f"Null equations in the corpus: {len(p.nulls)}; due: {len(due)}"
             + (f"; this run takes {len(run)} (--limit {limit})" if len(due) > len(run) else ""),
             f"Already answered for this extraction: {len(p.stored)}; no page: {len(p.no_page)}; "
             f"no PDF: {len(p.no_pdf)}", *no_snapshot_line(p)]
    if p.held:
        lines.append(f"Skipped, refused on this model before: {len(p.held)} (`equations status` lists them)")
    return lines


def _models(cfg: Config, opts: FillOptions) -> Tuple[Model, ...]:
    """The refusal fallback list this run uses (none under --no-fallback)."""
    return models_for(cfg.equations_refusal_models, opts.no_fallback)


def split_direct(cfg: Config, p: Plan, models: Sequence[Model]) -> Tuple[List[Due], List[Any]]:
    """Takes the equations going straight to the refusal fallback out of `p.held`; returns them and
    the store's marks. Nothing changes while the list is empty."""
    if not models or not p.held:
        return [], []
    marks = read_refused(cfg.equations_path)
    go, p.held = equations_fallback.direct(p.held, marks, models)
    return go, marks


def _direct_line(direct: Sequence[Due]) -> str:
    return f"Marked refused on this model, going straight to the fallback: {len(direct)}"


def _waiting(p: Plan, waiting: Set[str]) -> List[Due]:
    """The equations in an open equations batch, which wait for it on both routes; taken out of `p.held` too. One the
    refusal fallback sent straight on (or one held back since) is among them: its reply is paid for, so the run
    that collects the batch stores it like any other."""
    resumable = [d for d in [*p.due, *p.held] if d.eq.id in waiting]
    p.held = [d for d in p.held if d.eq.id not in waiting]
    return resumable


def _n(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")


def due_lines(run: Sequence[Due]) -> List[str]:
    by_item: Dict[str, List[Due]] = {}
    for d in run:
        by_item.setdefault(d.eq.item_key, []).append(d)
    return [f"  {key}  {_n(len(ds), 'equation')}  {_n(len(pages_of(ds)), 'page')} ("
            + ", ".join(f"p. {p}" for _, p in pages_of(ds)) + ")" for key, ds in by_item.items()]


def run_fill(cfg: Config, opts: FillOptions, extractor: Extractor = run_claude, out: Optional[TextIO] = None,
             skill_dir: Path = EQUATIONS_SKILL_DIR, verbose: Optional[bool] = None,
             renderer: Optional[PageRenderer] = None, api: Optional[ApiRun] = None) -> int:
    """`api` None reaches the Batch API through the Keychain key; tests pass a fake."""
    out = out or sys.stdout
    run_cfg = replace(cfg, equations_model=opts.model or cfg.equations_model,
                      equations_effort=opts.effort or cfg.equations_effort)
    overrides = override_lines(run_cfg.equations_model, run_cfg.equations_effort, cfg.equations_model,
                               cfg.equations_effort)
    sessions.configure(sessions.settings_for(cfg, "equations", opts.workers, opts.five_hour_max, opts.weekly_max))
    # The Batch API plan reads the skill to price its requests, so its dry run refuses a skill folder without
    # SKILL.md as the run does, with the same line. A session dry run never reads it.
    if opts.dry_run and (opts.route or cfg.equations_route) == ROUTE and skill_missing(skill_dir):
        alert(skill_missing(skill_dir), out)
        return EXIT_STOP
    if opts.dry_run:
        with run_console(cfg.data_dir, run_id_for("equations-dry-run"), out, verbose=verbose):
            return _dry_run(run_cfg, opts, out, overrides, skill_dir)
    missing = skill_missing(skill_dir)
    if missing:
        alert(missing, out)
        return EXIT_STOP
    route = opts.route or cfg.equations_route
    if route != ROUTE and extractor is run_claude and shutil.which("claude") is None:
        alert("The `claude` command is not on PATH, nothing written: install Claude Code or fix PATH", out)
        return EXIT_UNREACHABLE
    try:
        render = renderer or pdftoppm_renderer()
    except ToolMissing as exc:
        alert(str(exc), out)
        return EXIT_STOP
    run_id = utc_stamp()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    with run_console(cfg.data_dir, f"{run_id}-equations", out, verbose=verbose):
        try:
            # A handle: the Batch API route releases the lock while it polls and takes it again.
            with Held(cfg.data_dir, (LIBRARY,), f"equations fill {run_id}", lambda m: say(m, out)) as lock:
                access = Access(route, with_total(api or api_run(cfg, opts.usd_total), opts.usd_total), lock)
                return _run(run_cfg, opts, run_id, extractor, out, skill_dir, render, overrides, access)
        except LockHeld as exc:
            alert(str(exc), out)
            return EXIT_LOCK


def _dry_run(cfg: Config, opts: FillOptions, out: TextIO, overrides: Sequence[str],
             skill_dir: Path = EQUATIONS_SKILL_DIR) -> int:
    try:
        p = plan(cfg, cfg.equations_model, opts.keys, opts.redo)
    except DueError as exc:
        alert(str(exc), out)
        return EXIT_STOP
    # The same split as the run: equations in an open batch wait for it and are not sent.
    waiting = equations_api.open_ids(cfg.data_dir)
    resumable = _waiting(p, waiting)
    due = [d for d in p.due if d.eq.id not in waiting]
    run = due[:opts.limit]
    direct, _ = split_direct(cfg, p, _models(cfg, opts))
    direct = [d for d in direct if d.eq.id not in waiting][:max(0, opts.limit - len(run))]
    groups = batches(run)
    say("DRY RUN: nothing written but this run's log.", out)
    route = opts.route or cfg.equations_route
    usd = with_total(api_run(cfg, opts.usd_total), opts.usd_total).cap if route == ROUTE else None
    say("\n".join([start_line(cfg.equations_model, cfg.equations_effort, route, usd), *overrides]), out)
    if verbose_now():
        # Where each cap comes from (config table or built in): a dry run's detail.
        say(sessions.caps_line(cfg, "equations", route, sessions.current().thresholds), out)
    fallback = header_line(_models(cfg, opts))
    if not fallback.endswith(": off"):
        say(fallback, out)
    if resumable:
        say(f"In an open Batch API batch, collected when it ends: {len(resumable)} equations", out)
    say("\n".join(plan_lines(p, due, run, opts.limit)), out)
    if direct:
        say(_direct_line(direct), out)
    if run and route == ROUTE:
        # The plan only; one request per paper, priced from its page count, nothing rendered or sent.
        say("\n".join(equations_api.dry_plan(cfg, run, skill_dir, opts.usd_total)), out)
    if direct and route == ROUTE:
        # They are sent on the Batch route too, to a refusal model whose price differs, so they are not in any plan.
        say(f"  not in the price above: {len(direct)} sent straight to a refusal model" if run
            else f"  not priced: {len(direct)} would go straight to a refusal model", out)
    if run or direct:
        # The real run stops without pdftoppm before any work, on either route.
        try:
            find_pdftoppm()
        except ToolMissing as exc:
            say(f"A real run would stop: {exc}", out)
    if groups:
        say(f"Sessions: {len(groups)} (" + examples([f"{len(g)} equations {len(pages_of(g))} pages" for g in groups])
            + ")", out)
        say("\n".join(cut(due_lines(run))), out)
    if p.no_page:
        say("No page: " + examples([f"{e.id} ({e.label})" for e in p.no_page]), out)
    return EXIT_OK


def _store(cfg: Config, checked: Checked, by_id: Dict[str, Due], prov: Provenance, totals: RunTotals) -> None:
    if not checked.kept:
        return      # no store is created, so the render fingerprint (which covers it) stays as it is
    with store(cfg.equations_path, connect) as conn:     # the run's held connection, if any
        for eid, v in checked.kept.items():
            eq = by_id[eid].eq
            write_fill(conn, Fill(eq.item_key, eq.position, eq.extracted_at, v["status"], "", eq.label, eq.page, DPI,
                                  v.get("expression"), v.get("confidence"), tuple(v.get("unlisted_symbols") or ()),
                                  v.get("note")), prov)
            totals.by_status[v["status"]] += 1
            if v.get("confidence"):
                totals.by_confidence[v["confidence"]] += 1
        clear_refused(conn, [(by_id[i].eq.item_key, by_id[i].eq.position) for i in checked.kept])
        conn.commit()
    totals.equations_ok += len(checked.kept)


def _mark(cfg: Config, group: Sequence[Due], prov: Provenance) -> None:
    """Every equation of a refused session is marked refused on the run's model."""
    with store(cfg.equations_path, connect) as conn:     # the run's held connection, if any
        mark_refused(conn, [(d.eq.item_key, d.eq.position, d.eq.extracted_at, d.eq.label) for d in group],
                     prov.model, prov.run_id)
        conn.commit()


@dataclass(frozen=True)
class Access:
    """How a real run reaches the model: the route, the Batch API handle and the lock it may release."""

    route: str = "subscription"
    api: Optional[ApiRun] = None
    lock: Optional[Held] = None


def _run(cfg: Config, opts: FillOptions, run_id: str, extractor: Extractor, out: TextIO, skill_dir: Path,
         render: PageRenderer, overrides: Sequence[str], access: Access = Access()) -> int:
    started = utc_iso()
    try:
        p = plan(cfg, cfg.equations_model, opts.keys, opts.redo)
    except DueError as exc:
        alert(str(exc), out)
        return EXIT_STOP
    # Equations in an open equations batch wait for it, on both routes.
    waiting = equations_api.open_ids(cfg.data_dir)
    resumable = _waiting(p, waiting)
    prov = Provenance(run_id, cfg.equations_model, cfg.equations_effort, skill_hash(skill_dir))
    got = _collect_open(cfg, resumable, run_id, prov, extractor, out, skill_dir, render, access)
    if got is not None and got.batches:
        # What was brought in is stored now: plan again so it is no longer due.
        try:
            p = plan(cfg, cfg.equations_model, opts.keys, opts.redo)
        except DueError as exc:
            alert(str(exc), out)
            return EXIT_STOP
        waiting = equations_api.open_ids(cfg.data_dir)
        resumable = _waiting(p, waiting)
    due = [d for d in p.due if d.eq.id not in waiting]
    run = due[:opts.limit]
    models = _models(cfg, opts)
    direct, marks = split_direct(cfg, p, models)
    # The equations sent straight to the fallback share --limit, after the run's own.
    direct = [d for d in direct if d.eq.id not in waiting][:max(0, opts.limit - len(run))]
    if resumable:
        say(f"In an open Batch API batch, collected when it ends: {len(resumable)} equations", out)
    fallback = header_line(models)
    say(f"Equations fill run {run_id}: skill {prov.skill_hash[:8]}\n"
        + start_line(cfg.equations_model, cfg.equations_effort, access.route,
                     access.api.cap if access.api is not None and access.route == ROUTE else None)
        + "".join("\n" + line for line in overrides)
        + ("" if fallback.endswith(": off") else "\n" + fallback), out)
    say("\n".join(plan_lines(p, due, run, opts.limit)), out)
    if direct:
        say(_direct_line(direct), out)
    totals = RunTotals(held=[d.eq.id for d in p.held])
    if got is not None:
        _add_collected(totals, got)
    if run or direct or (resumable and access.route == ROUTE):
        prov = _sessions(cfg, run, run_id, prov, extractor, out, skill_dir, render, totals, access, resumable,
                         (models, marks, direct))
    owed = totals.equations_ok > 0
    rendered = None
    if owed and not opts.no_render:
        from ..summaries.report import render_after     # the same re-render and fingerprint record
        rendered = render_after(cfg)
    report(cfg, run_id, started, prov, totals, rendered, out, render_skipped=owed and opts.no_render)
    if access.route != ROUTE and (usage := usage_line(cfg.data_dir)) is not None:
        say(usage, out)
    result(result_line(f"{totals.ok} of {totals.batches} sessions ok, {totals.equations_ok} equations stored"
                       + (f"; stopped: {totals.stopped}" if totals.stopped else ""), cfg.data_dir, access.route), out)
    if totals.stopped and totals.stopped.startswith(LOGIN_LINE):
        return EXIT_UNREACHABLE
    if totals.stopped and totals.stopped.startswith("usage"):
        return EXIT_LIMIT
    if totals.stopped or (rendered and rendered.get("failed")):
        return EXIT_STOP
    return EXIT_OK


def _collect_open(cfg: Config, resumable: Sequence[Due], run_id: str, prov: Provenance, extractor: Extractor,
                  out: TextIO, skill_dir: Path, render: PageRenderer, access: Access) -> Optional[RunTotals]:
    """On the subscription route, the equations batches left open (an equations_fallback batch that outlived its
    run's wait, say) that have ended are collected and stored at the start: each open batch is looked at once,
    nothing is submitted, so nothing new is spent. Their own totals, or None when there was no open batch (the
    Batch API is then never reached, so a run with no open batch needs no key) or it could not be reached; a batch
    not collected stays open for the next run."""
    if access.route == ROUTE or access.api is None or not BatchStore(cfg.data_dir, equations_api.KIND).blocking():
        return None
    try:
        client = access.api.open_client()
    except (KeyFailure, ApiUnavailable) as exc:
        say(f"Open Batch API batches not collected ({exc}); this run goes on with its sessions", out)
        return None
    got = RunTotals()
    runner = _Sessions(cfg, run_id, prov, extractor, out, skill_dir, render, got, 0)
    # Looked at once: an ended batch is collected, a running one is left for a later run, with no wait.
    look = replace(access.api, client=client, max_wait_hours=0.0)
    equations_api.run_api(runner, [], resumable, look, None)
    if got.stopped:
        say(f"Open Batch API batches not collected ({got.stopped}); this run goes on with its sessions", out)
        return None
    say(f"Ended Batch API batches collected, no new requests: {got.equations_ok} equations brought in"
        + (f", {len(got.refused)} refused" if got.refused else "")
        + (f", {len(got.failed)} failed" if got.failed else ""), out)
    return got


def _add_collected(totals: RunTotals, got: RunTotals) -> None:
    """What the collection at the start stored, in the run's totals: it is owed a render and goes in the run log.
    Its replies are not the run's sessions, so the session counts are left alone."""
    totals.collected = got.equations_ok
    totals.equations_ok += got.equations_ok
    totals.by_status.update(got.by_status)
    totals.by_confidence.update(got.by_confidence)
    totals.usd_spent += got.usd_spent
    totals.batches_open = got.batches_open
    for name in ("failed", "refused", "dropped", "missing", "page_failed"):
        getattr(totals, name).extend(getattr(got, name))


@dataclass
class _Done:
    """One session's result, from the worker part: what was given, the session, what checks (None: nothing)."""

    written: Any
    res: Any = None
    checked: Optional[Checked] = None


class _Sessions:
    """`run_one` (pages, the session, the checks; safe on a worker thread) and `settle` (store, totals, the printed
    line and the consecutive-failures count; the parent only). One at a time, one after the other."""

    def __init__(self, cfg: Config, run_id: str, prov: Provenance, extractor: Extractor, out: TextIO,
                 skill_dir: Path, render: PageRenderer, totals: RunTotals, count: int) -> None:
        self.cfg, self.run_id, self.prov, self.extractor, self.out = cfg, run_id, prov, extractor, out
        self.skill_dir, self.render, self.totals, self.count = skill_dir, render, totals, count
        self.logs = cfg.data_dir / "logs" / "equations"
        self.consecutive = 0
        self.settled: Set[str] = set()      # equations stored, refused or failed (not a usage limit's)
        # Sessions that ran to an outcome other than a usage limit or a login stop: after a usage fallback, the
        # session total is these plus the requests sent, not the sessions planned.
        self.ran = 0
        self.done_type = _Done
        # The equations marked refused by this runner, in order; each equation's last outcome; whether
        # this runner is a refusal fallback's (its sessions are not the run's own in the counts).
        self.marked: List[Due] = []
        self.outcomes: Dict[str, str] = {}
        self.fallback = False

    def for_model(self, model: Model, run_id: str, count: int) -> "_Sessions":
        """This run's sessions on a refusal fallback model, their folders and logs under `run_id`; the
        rows and marks keep the run's id and record that model and effort."""
        fb = _Sessions(replace(self.cfg, equations_model=model[0], equations_effort=model[1]), run_id,
                       replace(self.prov, model=model[0], effort=model[1]), self.extractor, self.out, self.skill_dir,
                       self.render, self.totals, count)
        fb.fallback = True
        return fb

    def run_one(self, i: int, group: Sequence[Due]) -> _Done:
        cfg, run_id = self.cfg, self.run_id
        built = session_tmp(cfg.data_dir) / f"equations-{run_id}-{i}-inputs"
        try:
            done = _Done(write_batch(built, group, self.render))
            if not done.written.given:
                return done
            log = self.logs / f"{run_id}-{i}.log"
            done.res = run_session(built, session_tmp(cfg.data_dir) / f"equations-{run_id}-{i}",
                                   log, protected_paths(cfg), cfg.equations_model,
                                   cfg.equations_effort, self.extractor, self.skill_dir)
            # The session is classified; nothing in this run reads its transcript again.
            slim_after_session(log, cfg.keep_full_transcripts)
        finally:
            shutil.rmtree(built, ignore_errors=True)
        res = done.res
        if res.setup_warning:
            logger.warning("session %d: the session loaded the user's own setup: %s", i, res.setup_warning)
        if res.tool_warning:
            logger.warning("session %d: %s", i, res.tool_warning)
        if res.proposals is not None:
            # Kept beside the transcript: what the session wrote, whatever was stored.
            (self.logs / f"{run_id}-{i}.equations.yaml").write_text(res.proposals, encoding="utf-8")
        if res.outcome == OK:
            try:
                done.checked = check(parse_output(res.proposals or ""), [d.eq.id for d in done.written.given])
            except OutputUnreadable as exc:
                res.outcome, res.reason = FAILED, f"{exc}; nothing stored"
        return done

    def settle(self, i: int, done: _Done, prov: Optional[Provenance] = None) -> Optional[str]:
        """Stores what checks; returns why the run stops after this session (CHANGED first for a protected path),
        or None. `prov`: the provenance of a Batch API reply from another model (a refusal fallback's batch)."""
        why = self._settle(i, done, prov or self.prov)
        res = done.res
        if done.written.given and res is not None and res.outcome not in (USAGE_LIMIT, AUTH):
            outcome = (equations_fallback.OK if done.checked is not None else equations_fallback.REFUSED
                       if res.outcome == REFUSED else equations_fallback.FAILED)
            self.outcomes.update({d.eq.id: outcome for d in done.written.given})
        return why

    def _settle(self, i: int, done: _Done, prov: Provenance) -> Optional[str]:
        totals, out = self.totals, self.out
        where = f"fallback session {i}/{self.count}" if self.fallback else f"session {i}/{self.count}"
        totals.page_failed += [f"{d.eq.id} (PDF p. {d.eq.page}): {why}" for d, why in done.written.page_failed]
        # A page that would not render is settled for this run: a usage fallback would only fail it again.
        self.settled.update(d.eq.id for d, _ in done.written.page_failed)
        if not done.written.given:
            alert(f"skipped        {where}  no page could be rendered", out)
            return None
        res, given, checked = done.res, done.written.given, done.checked
        if res.outcome not in (USAGE_LIMIT, AUTH):
            self.settled.update(d.eq.id for d in given)
            self.ran += not self.fallback
        totals.seconds += res.seconds
        totals.usage.update({k: v for k, v in (res.usage or {}).items() if isinstance(v, (int, float))})
        if checked is not None:
            with writing(self.cfg.equations_path):
                _store(self.cfg, checked, {d.eq.id: d for d in given}, prov, totals)
            totals.ok += not self.fallback
            totals.dropped += [f"{eid}: {why}" for eid, why in checked.dropped]
            totals.missing += checked.missing
            item(f"ok             {where}  {len(given)} equations: {len(checked.kept)} stored, "
                f"{len(checked.dropped)} dropped, {len(checked.missing)} missing  {res.seconds:.0f}s", out)
            self.consecutive = 0
            return None
        if res.outcome in (USAGE_LIMIT, AUTH):
            totals.stopped = (f"usage or rate limit at session {i}: {res.limit_text}" if res.outcome == USAGE_LIMIT
                              else login_stop(f"session {i}", res.limit_text or ""))
            alert(f"Stopped: {totals.stopped}; sessions before it are stored.", out)
            return totals.stopped
        if res.outcome == REFUSED:
            # Nothing stored; not a failure, so not counted toward the consecutive-failures stop.
            if not self.fallback:
                totals.refused.append(f"session {i}: {res.reason}")
            alert(f"refused        {where}  {len(given)} equations  ({res.reason})", out)
            with writing(self.cfg.equations_path):
                _mark(self.cfg, given, prov)
            self.marked += list(given)
            return None
        totals.failed.append(f"session {i}: {res.reason}")
        alert(f"failed         {where}  {len(given)} equations  ({res.reason})", out)
        if res.reason and res.reason.startswith(CHANGED):
            totals.stopped = res.reason
            return totals.stopped
        self.consecutive += 1
        if self.consecutive >= STOP_AFTER_FAILURES:
            totals.stopped = f"{STOP_AFTER_FAILURES} consecutive failed sessions"
            alert(f"Stopped: {totals.stopped}.", out)
            return totals.stopped
        return None


def _sessions(cfg: Config, run: Sequence[Due], run_id: str, prov: Provenance, extractor: Extractor, out: TextIO,
              skill_dir: Path, render: PageRenderer, totals: RunTotals, access: Access = Access(),
              resumable: Sequence[Due] = (), fb: Tuple[Sequence[Model], Sequence[Any], Sequence[Due]] = ((), (), ())
              ) -> Provenance:
    """Every session (or Batch API request) of the run; returns the provenance its rows were stored with;
    then the refused equations (and those sent straight on) down the refusal fallback list `fb` (models, the store's
    marks, the equations sent straight on), when one is set."""
    models, marks, direct = fb
    groups = batches(run)
    totals.batches = len(groups)
    runner = _Sessions(cfg, run_id, prov, extractor, out, skill_dir, render, totals, len(groups))
    if access.route == ROUTE and access.api is not None:
        # One request per paper on the Batch API.
        equations_api.run_api(runner, run, resumable, access.api, access.lock)
        if models and not totals.stopped:
            equations_fallback.run_fallback(runner, runner.marked + list(direct), models, marks, totals.fallback,
                                            access.api, access.lock)
        return runner.prov
    with holding_lazy(cfg.equations_path, connect):     # sessions compare data_version
        _subscription(runner, groups, out, totals)
        if models and not totals.stopped:
            equations_fallback.run_fallback(runner, runner.marked + list(direct), models, marks, totals.fallback)
    if cfg.equations_fallback == ROUTE and access.api is not None and sessions.real_limit(totals.stopped):
        # equations_fallback: what the usage limit left goes to the Batch API, one request per paper.
        rest = [d for g in groups for d in g if d.eq.id not in runner.settled]
        say(f"Usage limit: the remaining {len(rest)} equations go to the Batch API (equations_fallback)", out)
        totals.stopped, totals.fell_back = None, len(rest)
        # The sessions that ran before the limit, then each request added, so the run's batches and ok counts cover
        # both routes and a session planned but never started is not counted beside the request that took it over.
        totals.batches = runner.ran
        equations_api.run_api(runner, rest, resumable, access.api, access.lock, more=True)
        totals.route = "subscription"
    return runner.prov


def _subscription(runner: "_Sessions", groups: Sequence[Sequence[Due]], out: TextIO, totals: RunTotals) -> None:
    """The subscription route: one session per batch, one at a time or through the worker pool."""
    settings = sessions.current()
    with progress(len(groups), "sessions") as bar:
        if settings.pooled:
            # Sessions on worker threads, stored here as each finishes.
            def done(item: tuple, result: _Done) -> Optional[Stop]:
                bar.advance()
                why = runner.settle(item[0], result)
                if why is None:
                    return None
                return Stop(STOP_ALL if why.startswith(CHANGED) else STOP_STARTING, why)

            pool = run_pool(list(enumerate(groups, 1)), lambda item: runner.run_one(*item), done, settings.workers,
                            settings.usage_check(),
                            lambda item: bar.active(f"session {item[0]}/{len(groups)}: "
                                                    f"{', '.join(sorted({d.eq.item_key for d in item[1]}))}"))
            if pool.usage_stopped and totals.stopped is None:
                totals.stopped = pool.stopped      # starts "usage threshold": exit 3, like a usage limit
            return
        for i, group in enumerate(groups, 1):
            # The task's caps before each session; a stop ends the run like a usage limit (exit 3).
            why = sessions.usage_stop()
            if why is not None:
                totals.stopped = totals.stopped or why
                return
            bar.active(f"session {i}/{len(groups)}: {', '.join(sorted({d.eq.item_key for d in group}))}")
            result = runner.run_one(i, group)
            bar.advance()
            if runner.settle(i, result) is not None:
                return
