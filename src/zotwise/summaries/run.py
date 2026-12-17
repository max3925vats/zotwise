"""`zotwise summaries [--dry-run] [--limit N] [--concepts NAME ...] [--explainers] [--all] [--model M]
[--effort L] [--split-refused]`: find what is due, build each batch's inputs, run
one session per batch, check, store, then re-render. `--model` and `--effort` replace
summary_model and summary_effort for one run; config.toml is not written. `--split-refused` retries a refused
batch in halves on the same model (split.py). Takes the library lock.

A dry run lists the due concepts with what is due and their packet sizes, and writes nothing but its run log.
Stop rules and exit codes as ingest: 0 finished or nothing to do; 2 the
`claude` command unreachable; 3 stopped on a usage or rate limit; 5 the library lock held by another process; 1 any
other early stop (3 consecutive failed batches, a protected path changed during a session) and every error. A stop
keeps every batch already checked and stored.
"""

import logging
import shutil
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, TextIO, Tuple

from .. import sessions
from ..batch_api import ApiRun, BatchStore, api_run, fit, with_total
from ..discovery.triage.apikey import KeyFailure
from ..discovery.triage.batch import ApiUnavailable
from ..logs.slim import slim_after_session
from ..skill_batch import ROUTE, plan_line
from ..config import Config
from ..console import alert, current, examples, item, progress, result, run_console, run_id_for, say, verbose_now
from ..run_lines import result_line, start_line, usage_line
from ..experiment.plan import skill_hash
from ..ingest.extract import Extractor, run_claude, utc_iso, utc_stamp
from ..ingest.own_writes import holding_lazy, store
from ..ingest.protected import CHANGED, protected_paths, writing
from ..lock import LIBRARY, Held, LockHeld
from ..exit_codes import EXIT_LIMIT, EXIT_LOCK, EXIT_OK, EXIT_STOP, EXIT_UNREACHABLE
from ..refusal_fallback import Model, Tally, header_line, models_for
from ..run_options import override_lines
from .checks import Checked, OutputUnreadable, check, parse_output
from .due import Due, DueError, due_concepts
from .inputs import Built, batches, build, write_batch
from .library import Library, LibraryError, library_moves, load_library
from .session import AUTH, FAILED, OK, REFUSED, SUMMARIES_SKILL_DIR, USAGE_LIMIT, run_session, skill_missing
from ..ingest.transcript import LOGIN_LINE, login_stop
from .refused import held_back, marks_in_library
from . import fallback as summaries_fallback
from .report import render_after, report
from .split import FAILED as SPLIT_FAILED, OK as SPLIT_OK, REFUSED as SPLIT_REFUSED, STOP as SPLIT_STOP
from .split import split_refused
from .parallel import run_parallel
from . import api_route as summaries_api
from .store import (EXPLAINER, SUMMARY, Current, Provenance, clear_refused, connect, mark_refused, read_current,
                    rekey, write_part)
from ..session_tmp import session_tmp

logger = logging.getLogger(__name__)
STOP_AFTER_FAILURES = 3
DEFAULT_LIMIT = 40


@dataclass(frozen=True)
class SummaryOptions:
    dry_run: bool = False
    limit: int = DEFAULT_LIMIT
    concepts: Sequence[str] = ()
    explainers: bool = False
    every: bool = False
    model: Optional[str] = None      # --model and --effort: this run only, over summary_model and summary_effort
    effort: Optional[str] = None
    split_refused: bool = False      # split and retry: this run only, off by default
    no_render: bool = False          # skip the re-render at the end; the next render picks the text up
    # Sessions at once (over session_workers) and the usage thresholds.
    workers: Optional[int] = None
    five_hour_max: Optional[float] = None
    weekly_max: Optional[float] = None
    # --route over summary_route, and --usd-total, this run's Batch API cap when lower than config's.
    route: Optional[str] = None
    usd_total: Optional[float] = None
    # --no-fallback, this run only: refused concepts go to no model of summary_refusal_models.
    no_fallback: bool = False


@dataclass
class RunTotals:
    batches: int = 0
    ok: int = 0
    failed: List[str] = field(default_factory=list)
    refused: List[str] = field(default_factory=list)       # apart from failures, never counted with them
    summaries: int = 0
    explainers: int = 0
    dropped: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)
    held: List[str] = field(default_factory=list)          # due, skipped as refused on this model
    concepts_ok: int = 0                                   # concepts in batches stored ok (auto_run.sh --total)
    off_length: List[str] = field(default_factory=list)    # stored, but outside the length target (a warning)
    split: List[Dict[str, Any]] = field(default_factory=list)  # per refused batch split: sessions, isolated
    stopped: Optional[str] = None
    usage: Counter = field(default_factory=Counter)
    seconds: float = 0.0
    # The route, and on the Batch API route what it cost, the batches still
    # open, the concepts over the cap; `fell_back` counts concepts sent there after a usage limit.
    route: str = "subscription"
    usd_spent: float = 0.0
    batches_open: List[str] = field(default_factory=list)
    over_cap: List[str] = field(default_factory=list)
    fell_back: int = 0
    # Concepts brought in at the start of a subscription run from Batch API batches left open.
    collected: int = 0
    # The ceilings submitted to the Batch API this run (a fallback batch keeps within the rest of the cap),
    # and the refusal fallback's counts.
    api_ceiling: float = 0.0
    fallback: Tally = field(default_factory=Tally)


def _plan(cfg: Config, opts: SummaryOptions) -> tuple:
    """(library, current store, due in run order, moves, held, direct, marks). `held` is what is due but skipped as
    refused on the run's model; it is not in `due`. `direct`: concepts marked on the
    run's model that go straight to the refusal fallback, taken out of `held`. Raises LibraryError or DueError."""
    lib = load_library(cfg)
    current = read_current(cfg.summaries_path)
    moves = library_moves(current.written_from(), lib)
    if moves:
        # Read as the run will see it once the keys are moved (a rename keeps the stored text).
        for old, new in moves.items():
            current.rows[new] = current.rows.pop(old)
    due = due_concepts(lib, current, cfg, opts.concepts, opts.explainers, opts.every)
    marks = marks_in_library(cfg.summaries_path, lib, moves)
    due, held = held_back(due, marks, cfg.summary_model, bool(opts.concepts))
    direct, held = summaries_fallback.direct(held, marks, _models(cfg, opts))
    return lib, current, due, moves, held, direct, marks


def _waiting(cfg: Config, due: Sequence[Due], direct: Sequence[Due], held: Sequence[Due] = ()
             ) -> Tuple[List[Due], List[Due], List[Due], List[Due]]:
    """(in an open summaries batch, due less those, direct less those, held less those). A concept in an open batch
    waits for it on both routes, so neither a run nor its dry run sends or lists it. One the refusal fallback sent
    straight on (or one held back since) is waiting too: its reply is paid for, so the run that collects the batch
    stores it like any other."""
    waiting = summaries_api.open_keys(cfg.data_dir)
    return ([d for d in [*due, *direct, *held] if d.concept.key in waiting],
            [d for d in due if d.concept.key not in waiting],
            [d for d in direct if d.concept.key not in waiting],
            [d for d in held if d.concept.key not in waiting])


def _models(cfg: Config, opts: SummaryOptions) -> Tuple[Model, ...]:
    """The refusal fallback list this run uses (none under --no-fallback)."""
    return models_for(cfg.summary_refusal_models, opts.no_fallback)


def _direct_line(direct: Sequence[Due]) -> str:
    return (f"Marked refused on this model, going straight to the fallback: {len(direct)}" if direct else "")


def held_line(held: Sequence[Due], model: str) -> str:
    return (f"Skipped, refused on {model} before: {len(held)} (`summaries status` gives the retry command)"
            if held else "")


NAME_WIDTH = 50


def _fit(name: str, width: int) -> str:
    """A name cut to `width` with an ellipsis, so a long one never pushes the columns out of line."""
    return name if len(name) <= width else name[:width - 1] + "…"


def due_lines(built: Sequence[Built]) -> List[str]:
    width = min(max((len(b.due.concept.canonical) for b in built), default=10), NAME_WIDTH)
    # The reason column is as wide as the longest reason in this run, never cut: a reason is short and
    # bounded, and its explainer part is what tells a summary refresh from a summary plus explainer.
    reasons = [b.due.reason() for b in built]
    reason_width = max((len(r) for r in reasons), default=0)
    return [f"  {_fit(b.due.concept.canonical, width):<{width}}  {b.due.concept.count:>4} papers  "
            f"{r:<{reason_width}}  ~{b.tokens} tokens" for b, r in zip(built, reasons)]


def _counts(due: Sequence[Due]) -> str:
    c: Counter = Counter()
    for d in due:
        if d.summary:
            c[f"summary {d.summary}"] += 1
        if d.explainer:
            c[f"explainer {d.explainer} ({d.tier})"] += 1
    return ", ".join(f"{k} {v}" for k, v in sorted(c.items())) or "nothing"


def run_summaries(cfg: Config, opts: SummaryOptions, extractor: Extractor = run_claude,
                  out: Optional[TextIO] = None, skill_dir: Path = SUMMARIES_SKILL_DIR,
                  verbose: Optional[bool] = None, api: Optional[ApiRun] = None) -> int:
    """`api` None reaches the Batch API through the Keychain key; tests pass a fake."""
    out = out or sys.stdout
    # A copy of the config with this run's model and effort, so the sessions and the stored rows use them; the
    # original is kept only to say what differs from config.toml.
    run_cfg = replace(cfg, summary_model=opts.model or cfg.summary_model,
                      summary_effort=opts.effort or cfg.summary_effort)
    overrides = override_lines(run_cfg.summary_model, run_cfg.summary_effort, cfg.summary_model, cfg.summary_effort)
    sessions.configure(sessions.settings_for(cfg, "summaries", opts.workers, opts.five_hour_max, opts.weekly_max))
    # The Batch API plan reads the skill to price its requests, so its dry run refuses a skill folder without
    # SKILL.md as the run does, with the same line. A session dry run never reads it.
    if opts.dry_run and (opts.route or cfg.summary_route) == ROUTE and skill_missing(skill_dir):
        alert(skill_missing(skill_dir), out)
        return EXIT_STOP
    if opts.dry_run:
        with run_console(cfg.data_dir, run_id_for("summaries-dry-run"), out, verbose=verbose):
            return _dry_run(run_cfg, opts, out, overrides, skill_dir)
    missing = skill_missing(skill_dir)
    if missing:
        alert(missing, out)
        return EXIT_STOP
    route = opts.route or cfg.summary_route
    if route != ROUTE and extractor is run_claude and shutil.which("claude") is None:
        alert("The `claude` command is not on PATH, nothing written: install Claude Code or fix PATH", out)
        return EXIT_UNREACHABLE
    run_id = utc_stamp()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    api = with_total(api or api_run(cfg, opts.usd_total), opts.usd_total)
    with run_console(cfg.data_dir, f"{run_id}-summaries", out, verbose=verbose):
        try:
            # A handle: the Batch API route releases the lock while it polls and takes it again.
            with Held(cfg.data_dir, (LIBRARY,), f"summaries {run_id}", lambda m: say(m, out)) as lock:
                return _run(run_cfg, opts, run_id, extractor, out, skill_dir, overrides, Access(route, api, lock))
        except LockHeld as exc:
            alert(str(exc), out)
            return EXIT_LOCK


def _dry_run(cfg: Config, opts: SummaryOptions, out: TextIO, overrides: Sequence[str] = (),
             skill_dir: Path = SUMMARIES_SKILL_DIR) -> int:
    try:
        lib, stored, due, moves, held, direct, _ = _plan(cfg, opts)
    except (LibraryError, DueError) as exc:
        alert(str(exc), out)
        return EXIT_STOP
    resumable, due, direct, held = _waiting(cfg, due, direct, held)
    run = due[:opts.limit]
    built = build(run, lib, stored)
    groups = batches(built)
    qualifying = sum(1 for c in lib.concepts.values() if c.count >= cfg.summary_min_papers)
    say("DRY RUN: nothing written but this run's log.", out)
    route = opts.route or cfg.summary_route
    usd = with_total(api_run(cfg, opts.usd_total), opts.usd_total).cap if route == ROUTE else None
    say("\n".join([start_line(cfg.summary_model, cfg.summary_effort, route, usd), *overrides]), out)
    if verbose_now():
        # Where each cap comes from (config table or built in): a dry run's detail.
        say(sessions.caps_line(cfg, "summaries", route, sessions.current().thresholds), out)
    fallback = header_line(_models(cfg, opts))
    if not fallback.endswith(": off"):
        say(fallback, out)
    if resumable:
        say(f"In an open Batch API batch, collected when it ends: {len(resumable)} concepts", out)
    say(f"Concepts with {cfg.summary_min_papers} or more papers: {qualifying}; due: {len(due)} ({_counts(due)})"
        + (f"; this run takes {len(run)} (--limit {opts.limit})" if len(due) > len(run) else ""), out)
    if moves:
        say(f"Stored text to follow a renamed concept: {len(moves)}", out)
    if held:
        say(held_line(held, cfg.summary_model), out)
    sent_direct = direct[:max(0, opts.limit - len(run))]
    if sent_direct:
        say(_direct_line(sent_direct), out)
    if built and route == ROUTE:
        # The plan only; requests built in a temporary folder and priced, nothing sent.
        with tempfile.TemporaryDirectory(prefix="zotwise-summaries-plan-") as tmp:
            requests, left = summaries_api.requests_for(built, Path(tmp), cfg.summary_model, cfg.summary_effort,
                                                        skill_dir, "plan")
        cap = with_total(api_run(cfg, opts.usd_total), opts.usd_total).cap
        fits, _ = fit(requests, cap)
        say(plan_line(requests, fits, cap, "concept"), out)
        if left:
            say("  not sent (too large for one request): " + examples([f"{k} ({w})" for k, w in left.items()]), out)
    if route == ROUTE and sent_direct:
        # They are sent on the Batch route too, to a refusal model whose price differs, so they are not in any plan.
        say(f"  not in the price above: {len(sent_direct)} sent straight to a refusal model" if built
            else f"  not priced: {len(sent_direct)} would go straight to a refusal model", out)
    if built:
        sizes = [f"{len(g)} concepts ~{sum(b.tokens for b in g)} tokens" for g in groups]
        say(f"Batches: {len(groups)} (" + examples(sizes) + ")", out)
        say("\n".join(due_lines(built)), out)
    con = current()
    if len(due) > len(run) and con is not None:
        con.detail("Due beyond --limit:\n" + "\n".join(f"  {d.concept.canonical}  {d.concept.count} papers  "
                                                          f"{d.reason()}" for d in due[len(run):]))
    return EXIT_OK


def _store(cfg: Config, checked: Checked, by_key: Dict[str, Due], prov: Provenance,
           stamps: Optional[Dict[str, str]] = None) -> tuple:
    """`stamps` (Library.stamps): each cited paper's extracted_at is stored with the summary, so a later
    re-extraction makes it due."""
    if not checked.kept:
        # Nothing to store: no store is created, so the render fingerprint (which covers it) stays as it is.
        return 0, 0
    n_sum = n_ex = 0
    with store(cfg.summaries_path, connect) as conn:     # the run's held connection, if any
        for key, parts in checked.kept.items():
            c = by_key[key].concept
            for part, values in parts.items():
                if part == SUMMARY and stamps is not None:
                    values = {**values, "cited_at": {k: stamps[k] for k in values.get("cited") or [] if k in stamps}}
                write_part(conn, key, part, c.canonical, c.papers, values, prov)
                n_sum += part == SUMMARY
                n_ex += part == EXPLAINER
        clear_refused(conn, checked.kept)
        conn.commit()
    return n_sum, n_ex


def _apply_moves(cfg: Config, moves: Dict[str, str], lib: Library) -> None:
    conn = connect(cfg.summaries_path)
    try:
        rekey(conn, moves, {c.key: c.canonical for c in lib.concepts.values()})
        conn.commit()
    finally:
        conn.close()


@dataclass(frozen=True)
class Access:
    """How a real run reaches the model: the route, the Batch API handle and the lock it may release."""

    route: str = "subscription"
    api: Optional[ApiRun] = None
    lock: Optional[Held] = None


def _run(cfg: Config, opts: SummaryOptions, run_id: str, extractor: Extractor, out: TextIO,
         skill_dir: Path, overrides: Sequence[str] = (), access: Access = Access()) -> int:
    started = utc_iso()
    try:
        lib, stored, due, moves, held, direct, marks = _plan(cfg, opts)
    except (LibraryError, DueError) as exc:
        alert(str(exc), out)
        return EXIT_STOP
    if moves:
        _apply_moves(cfg, moves, lib)
        say(f"Stored text moved to the renamed concept's key: {len(moves)}", out)
    resumable, due, direct, held = _waiting(cfg, due, direct, held)
    prov = Provenance(run_id, cfg.summary_model, cfg.summary_effort, skill_hash(skill_dir))
    got = _collect_open(cfg, lib, stored, resumable, run_id, prov, extractor, out, skill_dir, access)
    if got is not None and got.batches:
        # What was brought in is stored now: plan again so it is no longer due.
        try:
            lib, stored, due, _, held, direct, marks = _plan(cfg, opts)
        except (LibraryError, DueError) as exc:
            alert(str(exc), out)
            return EXIT_STOP
        resumable, due, direct, held = _waiting(cfg, due, direct, held)
    if resumable:
        say(f"In an open Batch API batch, collected when it ends: {len(resumable)} concepts", out)
    run = due[:opts.limit]
    # The concepts sent straight to the fallback share --limit, after the run's own.
    direct = direct[:max(0, opts.limit - len(run))]
    models = _models(cfg, opts)
    fallback = header_line(models)
    say(f"Summaries run {run_id}: skill {prov.skill_hash[:8]}; {len(run)} of {len(due)} due ({_counts(run)})"
        + (", refused batches split and retried" if opts.split_refused else "") + "\n"
        + start_line(cfg.summary_model, cfg.summary_effort, access.route,
                     access.api.cap if access.api is not None and access.route == ROUTE else None)
        + "".join("\n" + line for line in overrides)
        # The refusal fallback is off by default, which says nothing new.
        + ("" if fallback.endswith(": off") else "\n" + fallback), out)
    if held:
        say(held_line(held, cfg.summary_model), out)
    if direct:
        say(_direct_line(direct), out)
    totals = RunTotals(held=[d.concept.canonical for d in held])
    if got is not None:
        _add_collected(totals, got)
    if run or direct or (resumable and access.route == ROUTE):
        prov = _batches(cfg, lib, stored, run, run_id, prov, extractor, out, skill_dir, totals, opts.split_refused,
                        access, resumable, Fallback(models, marks, direct))
    owed = bool(totals.summaries or totals.explainers or moves)
    # --no-render: the text is stored, but the render fingerprint is not recorded, so the next ingest or
    # `zotwise all` still owes the render and brings the text to the hubs.
    render = render_after(cfg) if owed and not opts.no_render else None
    report(cfg, run_id, started, prov, totals, render, out, render_skipped=owed and opts.no_render)
    if access.route != ROUTE and (usage := usage_line(cfg.data_dir)) is not None:
        say(usage, out)
    result(result_line(f"{totals.ok} of {totals.batches} batches ok, {totals.summaries} summaries and "
                       f"{totals.explainers} explainers stored" + (f"; stopped: {totals.stopped}" if totals.stopped
                                                                    else ""), cfg.data_dir, access.route), out)
    if totals.stopped and totals.stopped.startswith(LOGIN_LINE):
        return EXIT_UNREACHABLE     # not logged in
    if totals.stopped and totals.stopped.startswith("usage"):
        return EXIT_LIMIT
    if totals.stopped or (render and render.get("failed")):
        return EXIT_STOP
    return EXIT_OK


def _collect_open(cfg: Config, lib: Library, stored: Current, resumable: Sequence[Due], run_id: str,
                  prov: Provenance, extractor: Extractor, out: TextIO, skill_dir: Path,
                  access: Access) -> Optional[RunTotals]:
    """On the subscription route, the summaries batches left open (a summary_fallback batch that outlived its run's
    wait, say) that have ended are collected and stored at the start: each open batch is looked at once, nothing is
    submitted, so nothing new is spent. Their own totals, or None when there was no open batch (the Batch API is
    then never reached, so a run with no open batch needs no key) or it could not be reached; a batch not collected
    stays open for the next run."""
    if access.route == ROUTE or access.api is None or not BatchStore(cfg.data_dir, summaries_api.KIND).blocking():
        return None
    try:
        client = access.api.open_client()
    except (KeyFailure, ApiUnavailable) as exc:
        say(f"Open Batch API batches not collected ({exc}); this run goes on with its sessions", out)
        return None
    got = RunTotals()
    runner = Batches(cfg, lib, run_id, prov, extractor, out, skill_dir, got)
    # Looked at once: an ended batch is collected, a running one is left for a later run, with no wait.
    look = replace(access.api, client=client, max_wait_hours=0.0)
    summaries_api.run_api(runner, [], build(resumable, lib, stored), look, None)
    if got.stopped:
        say(f"Open Batch API batches not collected ({got.stopped}); this run goes on with its sessions", out)
        return None
    say(f"Ended Batch API batches collected, no new requests: {got.concepts_ok} concepts brought in"
        + (f", {len(got.refused)} refused" if got.refused else "")
        + (f", {len(got.failed)} failed" if got.failed else ""), out)
    return got


def _add_collected(totals: RunTotals, got: RunTotals) -> None:
    """What the collection at the start stored, in the run's totals: it is owed a render and goes in the run log.
    Its replies are not the run's batches, so the batch counts are left alone."""
    totals.collected = got.concepts_ok
    totals.concepts_ok += got.concepts_ok
    totals.summaries += got.summaries
    totals.explainers += got.explainers
    totals.usd_spent += got.usd_spent
    totals.batches_open = got.batches_open
    for name in ("failed", "refused", "dropped", "skipped", "off_length"):
        getattr(totals, name).extend(getattr(got, name))


class Batches:
    """One run's batch sessions: `run_one` (the session and its checks, safe on a worker thread) and `settle` (store,
    totals, the printed line and the consecutive-failures count; the parent only). The one-at-a-time loop calls one
    after the other."""

    def __init__(self, cfg: Config, lib: Library, run_id: str, prov: Provenance, extractor: Extractor, out: TextIO,
                 skill_dir: Path, totals: RunTotals) -> None:
        self.cfg, self.lib, self.run_id, self.prov = cfg, lib, run_id, prov
        self.extractor, self.out, self.skill_dir, self.totals = extractor, out, skill_dir, totals
        self.corpus_keys = set(lib.papers)
        self.logs = cfg.data_dir / "logs" / "summaries"
        self.consecutive = 0
        self.settled: Set[str] = set()      # concepts stored, refused or failed (not a usage limit's)
        # Original batches that ran to an outcome other than a usage limit or a login stop: after a usage fallback,
        # the batch total is these plus the requests sent, not the batches planned.
        self.ran = 0
        # The concepts marked refused by this runner, in order, and each concept's last outcome.
        self.marked: List[Built] = []
        self.outcomes: Dict[str, str] = {}

    def for_model(self, model: Model, run_id: str) -> "Batches":
        """This run's sessions on a refusal fallback model, their folders and logs under `run_id`; the rows
        and marks keep the run's id and record that model and effort."""
        return Batches(replace(self.cfg, summary_model=model[0], summary_effort=model[1]), self.lib, run_id,
                       replace(self.prov, model=model[0], effort=model[1]), self.extractor, self.out, self.skill_dir,
                       self.totals)

    @staticmethod
    def names_of(group: Sequence[Built]) -> Dict[str, str]:
        return {b.due.concept.key: b.due.concept.canonical for b in group}

    def run_one(self, group: Sequence[Built], label: str) -> tuple:
        return _one_batch(self.cfg, group, self.run_id, label, self.logs, self.extractor, self.skill_dir,
                          self.corpus_keys)

    def session(self, group: Sequence[Built], label: str, where: str, original: bool) -> tuple:
        """Runs one batch or piece: (outcome, session result). A piece of a split batch is an ordinary session."""
        res, checked = self.run_one(group, label)
        return self.settle(group, label, where, original, res, checked), res

    def settle(self, group: Sequence[Built], label: str, where: str, original: bool, res: Any, checked: Any,
               prov: Optional[Provenance] = None) -> str:
        """Stores what checks, keeps the totals and the consecutive-failures count; returns the outcome. `prov`: the
        provenance of a Batch API reply from another model (a batch left open by a refusal fallback)."""
        outcome = self._settle(group, label, where, original, res, checked, prov or self.prov)
        self.outcomes.update({b.due.concept.key: outcome for b in group})
        return outcome

    def _settle(self, group: Sequence[Built], label: str, where: str, original: bool, res: Any, checked: Any,
                prov: Provenance) -> str:
        totals, out = self.totals, self.out
        if res.outcome not in (USAGE_LIMIT, AUTH, REFUSED):
            # A refused batch is settled only for the concepts marked (mark below), not its halves still to run.
            self.settled.update(b.due.concept.key for b in group)
        if res.outcome not in (USAGE_LIMIT, AUTH):
            self.ran += original
        totals.seconds += res.seconds
        totals.usage.update({k: v for k, v in (res.usage or {}).items() if isinstance(v, (int, float))})
        names = self.names_of(group)
        if checked is not None:
            with writing(self.cfg.summaries_path):
                n_sum, n_ex = _store(self.cfg, checked, {b.due.concept.key: b.due for b in group}, prov,
                                     self.lib.stamps)
            # `batches_ok` counts original batches only, as auto_usage.py reads it; a split batch is refused.
            totals.ok += original
            totals.concepts_ok += len(group)
            totals.summaries += n_sum
            totals.explainers += n_ex
            totals.dropped += [f"{names.get(k, k)} {part}: {why}" for k, part, why in checked.dropped]
            totals.skipped += [f"{names.get(k, k)}: {why}" for k, why in checked.skipped]
            totals.off_length += [f"{names.get(k, k)} {part}: {w}" for k, part, w in checked.off_length]
            item(f"ok             {where}  {len(group)} concepts: {n_sum} summaries, "
                f"{n_ex} explainers stored, {len(checked.dropped)} dropped, {len(checked.skipped)} skipped  "
                f"{res.seconds:.0f}s", out)
            self.consecutive = 0
            return SPLIT_OK
        if res.outcome in (USAGE_LIMIT, AUTH):
            totals.stopped = (f"usage or rate limit at batch {label}: {res.limit_text}" if res.outcome == USAGE_LIMIT
                              else login_stop(f"batch {label}", res.limit_text or ""))
            alert(f"Stopped: {totals.stopped}; batches before it are stored.", out)
            return SPLIT_STOP
        if res.outcome == REFUSED:
            # Nothing stored from it; not a failure, so not counted toward the consecutive-failures stop.
            alert(f"refused        {where}  {len(group)} concepts  ({res.reason})", out)
            return SPLIT_REFUSED
        totals.failed.append(f"batch {label}: {res.reason}")
        alert(f"failed         {where}  {len(group)} concepts  ({res.reason})", out)
        if res.reason and res.reason.startswith(CHANGED):
            totals.stopped = res.reason
            return SPLIT_STOP
        self.consecutive += 1
        if self.consecutive >= STOP_AFTER_FAILURES:
            totals.stopped = f"{STOP_AFTER_FAILURES} consecutive failed batches"
            alert(f"Stopped: {totals.stopped}.", out)
            return SPLIT_STOP
        return SPLIT_FAILED

    def mark(self, group: Sequence[Built], prov: Optional[Provenance] = None) -> None:
        self.settled.update(b.due.concept.key for b in group)
        self.marked += list(group)
        with writing(self.cfg.summaries_path):
            _mark(self.cfg, self.names_of(group), prov or self.prov)


@dataclass(frozen=True)
class Fallback:
    """The refusal fallback list this run uses, the marks at its start, the concepts sent straight on."""

    models: Tuple[Model, ...] = ()
    marks: Sequence[Any] = ()
    direct: Sequence[Due] = ()


def _batches(cfg: Config, lib: Library, stored: Current, run: Sequence[Due], run_id: str, prov: Provenance,
             extractor: Extractor, out: TextIO, skill_dir: Path, totals: RunTotals, split: bool = False,
             access: Access = Access(), resumable: Sequence[Due] = (), fb: Fallback = Fallback()) -> Provenance:
    """Every batch (or Batch API request) of the run; returns the provenance its rows were stored with;
    then the refused concepts (and those sent straight on) down the refusal fallback list, when one is set."""
    built = build(run, lib, stored)
    groups = batches(built)
    totals.batches = len(groups)
    runner = Batches(cfg, lib, run_id, prov, extractor, out, skill_dir, totals)
    direct = build(fb.direct, lib, stored) if fb.direct else []
    if access.route == ROUTE and access.api is not None:
        # One request per concept on the Batch API.
        summaries_api.run_api(runner, built, build(resumable, lib, stored), access.api, access.lock)
        if fb.models and not totals.stopped:
            summaries_fallback.run_fallback(runner, runner.marked + direct, fb.models, fb.marks, totals.fallback,
                                            access.api, access.lock)
        return runner.prov
    with holding_lazy(cfg.summaries_path, connect):     # sessions compare data_version
        _sessions(runner, groups, split, out, totals)
        if fb.models and not totals.stopped:
            summaries_fallback.run_fallback(runner, runner.marked + direct, fb.models, fb.marks, totals.fallback)
    if cfg.summary_fallback == ROUTE and access.api is not None and sessions.real_limit(totals.stopped):
        # summary_fallback: what the usage limit left goes to the Batch API, one request per concept.
        rest = summaries_api.remaining(groups, runner.settled)
        say(f"Usage limit: the remaining {len(rest)} concepts go to the Batch API (summary_fallback)", out)
        totals.stopped, totals.fell_back = None, len(rest)
        # The batches that ran before the limit, then each request added, so the run's batches and ok counts cover
        # both routes and a batch planned but never started is not counted beside the request that took it over.
        totals.batches = runner.ran
        summaries_api.run_api(runner, rest, build(resumable, lib, stored), access.api, access.lock, add=True)
        totals.route = "subscription"
    return runner.prov


def _sessions(runner: "Batches", groups: Sequence[Sequence[Built]], split: bool, out: TextIO,
              totals: RunTotals) -> None:
    """The subscription route: one session per batch, one at a time or through the worker pool."""
    settings = sessions.current()
    if settings.pooled:
        run_parallel(runner, groups, split, settings)
        return

    with progress(len(groups), "batches") as bar:
        for i, group in enumerate(groups, 1):
            # The task's caps before each batch's session; a stop ends the run like a usage limit.
            why = sessions.usage_stop()
            if why is not None:
                totals.stopped = totals.stopped or why
                return
            bar.active(f"batch {i}: {', '.join(b.due.concept.canonical for b in group[:3])}"
                       + (" ..." if len(group) > 3 else ""))
            outcome, res = runner.session(group, str(i), f"batch {i}/{len(groups)}", True)
            bar.advance()
            if outcome == SPLIT_STOP:
                return
            if outcome != SPLIT_REFUSED:
                continue
            totals.refused.append(f"batch {i}: {res.reason}")
            if not split:
                runner.mark(group)      # every concept of the batch
                continue
            # Split and retry: halves on the same model until only lone refusals are marked.
            done = split_refused(group, lambda piece, label: runner.session(piece, label, f"batch {label}", False)[0],
                                 runner.mark, str(i))
            isolated = [b.due.concept.canonical for b in done.isolated]
            totals.split.append({"batch": i, "concepts": len(group), "sessions": done.sessions,
                                 "isolated": isolated, "stopped": done.stopped})
            say(f"split          batch {i}/{len(groups)}  {len(group)} concepts: {done.sessions} sessions, "
                f"{len(isolated)} isolated" + (", stopped before the end" if done.stopped else ""), out)
            if done.stopped:
                return


def _mark(cfg: Config, names: Dict[str, str], prov: Provenance) -> None:
    """Every concept of a refused batch is marked refused on the run's model."""
    with store(cfg.summaries_path, connect) as conn:     # the run's held connection, if any
        mark_refused(conn, names, prov.model, prov.run_id)
        conn.commit()


def _one_batch(cfg: Config, group: Sequence[Built], run_id: str, i: str, logs: Path, extractor: Extractor,
               skill_dir: Path, corpus_keys: set) -> tuple:
    """(session result, checked parts or None when the batch failed). `i` labels the batch ("3") or a piece of
    a split one ("3.1.2") in its folder and log names."""
    built = session_tmp(cfg.data_dir) / f"summaries-{run_id}-{i}-inputs"
    try:
        write_batch(built, group)
        log = logs / f"{run_id}-{i}.log"
        res = run_session(built, session_tmp(cfg.data_dir) / f"summaries-{run_id}-{i}", log,
                          protected_paths(cfg), cfg.summary_model, cfg.summary_effort, extractor, skill_dir)
        # The session is classified; nothing in this run reads its transcript again.
        slim_after_session(log, cfg.keep_full_transcripts)
    finally:
        shutil.rmtree(built, ignore_errors=True)
    if res.setup_warning:
        logger.warning("batch %s: the session loaded the user's own setup: %s", i, res.setup_warning)
    if res.tool_warning:
        logger.warning("batch %s: %s", i, res.tool_warning)
    if res.proposals is not None:
        # Kept beside the transcript: what the session wrote, whatever was stored.
        (logs / f"{run_id}-{i}.summaries.yaml").write_text(res.proposals, encoding="utf-8")
    if res.outcome != OK:
        return res, None
    try:
        entries = parse_output(res.proposals or "")
    except OutputUnreadable as exc:
        res.outcome, res.reason = FAILED, f"{exc}; nothing stored"
        return res, None
    return res, check(entries, [b.due for b in group], corpus_keys)
