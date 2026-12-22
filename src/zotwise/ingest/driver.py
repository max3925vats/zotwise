"""One ingest run, in order:

lock, Zotero check (exit 2), inventory refresh, state update, queue, extract, references,
embeddings, render, report and run log. A dry run reads Zotero and prints the queue; it writes nothing but
its own log file (every run keeps its full log): no lock, no inventory, no state, no moved JSON, no run log.
What is printed: little by default, detail behind --verbose (summary.py, console.py).
"""

import logging
import shutil
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, TextIO, Tuple

from .. import sessions
from ..config import Config
from ..console import Console, alert, item, progress, run_console
from ..lock import LIBRARY, Held, Interrupted, LockHeld, signals_raise
from ..exit_codes import EXIT_LIMIT, EXIT_LOCK, EXIT_OK, EXIT_STOP, EXIT_UNREACHABLE
from ..render.corpus import newest_per_key
from ..run_lines import result_line, usage_line
from ..render.errors import RenderError
from ..render.paths import check_paths
from ..render.zotero_meta import mismatch
from ..refs.graph import load_view
from ..refs.run import Clients, make_clients, plan, resolve, retracted_for, signal_for
from ..related.embeddings import EmbedderFactory, load_embedder
from ..related import step as embed_step
from ..db.build import build_database, skipped_records
from ..eligibility import PDF_CHANGED, latest_from_state, split, why_out
from ..zotero.api import PAGE_SIZE, Fetch, InventoryUnstable, ZoteroUnreachable, http_fetch
from ..zotero.command import _write_json
from ..zotero.inventory import build_inventory, previous_attachments
from . import state as st
from .collections import CollectionError, in_scope, resolve as resolve_collections
from .extract import AUTH, FAILED, MODEL_MISMATCH, OK, REFUSED, SKIPPED, USAGE_LIMIT, WRONG_PDF, Context, Extractor, \
    Outcome, extract_one, run_claude, set_aside, utc_iso, utc_stamp
from .gate import GATE_SKIPPED, make_gate
from .own_writes import forget_writes, holding
from .protected import CHANGED, protected_paths, shown
from .queue import WRONG_PDF as WRONG_PDF_REASON
from .queue import EXTRACTED, HELD, Candidate, decide, extracted_elsewhere, extracted_keys, order, read_record, \
    shared_hashes
from . import selection as sel
from . import api_route
from . import fallback as fb_mod
from ..refusal_fallback import models_for
from . import extract as extract_mod
from .parallel import extract_parallel
from .render_step import fingerprint_for, render_corpus
from . import summary
from .report import RunReport, append_log
from . import input_items
from . import orphans
from .skill import check_link, skill_version
from .transcript import login_stop
from ..session_tmp import session_tmp

logger = logging.getLogger(__name__)
# Exit codes, read by scripts/auto_run.sh to decide what to do next: 0 the run finished or had
# nothing to do, 1 any other early stop or error, 2 Zotero or `claude` unreachable or `claude` not logged in,
# 3 stopped on a usage limit.
STOP_AFTER_FAILURES = extract_mod.STOP_AFTER_FAILURES
RENDERED = "rendered_fingerprint"


@dataclass
class Options:
    limit: Optional[int] = None              # None: ingest_limit from config.toml
    items: Optional[List[str]] = None
    dry_run: bool = False
    rerun: List[str] = field(default_factory=list)
    # This run only, over config.toml's model and effort; `collections` replaces scope_collections.
    model: Optional[str] = None
    effort: Optional[str] = None
    collections: Optional[List[str]] = None
    # `ingest rerun --older-only` reruns only papers whose newest JSON is older than the pinned skill.
    older_only: bool = False
    # `ingest --refused` runs the refused papers not extracted, skipping those
    # held for refusals on this run's model unless named with --items.
    refused: bool = False
    # Set by run_ingest, never typed: a --refused run without --model, down extract_refusal_models.
    refused_over_list: bool = False
    # `ingest rerun --extracted-with MODEL` reruns every paper MODEL wrote.
    extracted_with: Optional[str] = None
    # --verbose; None takes the flag cli.main read (console.is_verbose).
    verbose: Optional[bool] = None
    # --workers over session_workers, and the usage thresholds auto_run.sh passes down.
    workers: Optional[int] = None
    five_hour_max: Optional[float] = None
    weekly_max: Optional[float] = None
    # --route over extract_route, and --usd-total, this run's Batch API cap when lower than config's.
    route: Optional[str] = None
    usd_total: Optional[float] = None
    # --no-fallback, this run only: refused papers go to no model of extract_refusal_models.
    no_fallback: bool = False


@dataclass(frozen=True)
class Scope:
    """The collection restriction for this run: the names, the collection keys they cover,
    and whether it came from --collection (intersects --items) or from scope_collections (ignored by them)."""

    names: List[str]
    keys: Set[str]
    from_option: bool


def _zotero_check(fetch: Fetch, base: str) -> None:
    """A one-record read before the full inventory, so an unreachable Zotero costs nothing."""
    fetch(f"{base.rstrip('/')}/items/top?format=json&limit=1")


def _supersede(out_dir: Path, key: str) -> Optional[Path]:
    """`ingest rerun`, just before this paper's own extraction: the existing JSON moves to
    _superseded/<key>.<first 8 of pdf_sha256>.json. Returns where it went (None when there was none)."""
    path = out_dir / f"{key}.json"
    if not path.exists():
        return None
    source = (read_record(path) or {}).get("source")
    sha = source.get("pdf_sha256") if isinstance(source, dict) else None
    sha = sha if isinstance(sha, str) else None
    # Records before 0.6.0 carry no pdf_sha256; the suffix then says so instead of inventing one.
    return set_aside(path, "_superseded", sha[:8] if sha else "no-pdf-sha256")


def _restore(superseded: Optional[Path], out_dir: Path, key: str, o: Optional[Outcome],
             pdf_changed: bool = False) -> bool:
    """A rerun that did not end ok puts the superseded JSON back. A new JSON kept
    for a model mismatch steps aside to _invalid/ first, so the previous record stays the corpus's, also when
    there was nothing to supersede (`superseded` None: the paper's newest JSON is at an older skill version and
    stays where it is). Not when the paper was queued because its PDF changed: the old JSON was read from another
    PDF (putting it back would queue the paper again on every run), so it stays aside and the mismatched new one is
    kept, as a first extraction's would be. Returns whether the old JSON stayed superseded."""
    path = out_dir / f"{key}.json"
    if pdf_changed and path.exists() and o is not None and o.outcome == MODEL_MISMATCH:
        return True
    if path.exists() and o is not None and o.outcome == MODEL_MISMATCH:
        moved = set_aside(path, "_invalid", utc_stamp())
        o.json_path = str(moved)
        o.reason = f"{o.reason}; rerun kept the previous JSON, this one moved to _invalid/{moved.name}"
    if superseded is not None and not path.exists():
        superseded.rename(path)
    return False


def changed_pdfs(cfg: Config, items: List[Dict[str, Any]], decided: Dict[str, Candidate]) -> List[str]:
    """Extracted papers whose newest JSON was read from another PDF than the current one (eligibility.PDF_CHANGED)."""
    snapshot = {i["item_key"]: i for i in items}
    latest = latest_from_state(cfg.state_path)
    out = []
    for path in newest_per_key(cfg.out_dir):
        if decided.get(path.stem) is None or decided[path.stem].reason != EXTRACTED:
            continue
        record = read_record(path)
        if record is not None and why_out(snapshot.get(path.stem), record, latest.get(path.stem)) == PDF_CHANGED:
            out.append(path.stem)
    return sorted(out)


def _corpus_mismatches(data_dir: Path, snapshot: Dict[str, Dict[str, Any]]) -> Dict[str, tuple]:
    out = {}
    for path in newest_per_key(data_dir / "out"):
        record = read_record(path)
        # An unreadable record (an old version folder, a held paper) has no fields to compare.
        if path.stem in snapshot and record is not None:
            out[path.stem] = mismatch(record, snapshot[path.stem])
    return out


def run_ingest(cfg: Config, opts: Options, fetch: Fetch = http_fetch, extractor: Extractor = run_claude,
               out: Optional[TextIO] = None, refs_clients: Optional[Clients] = None,
               embedder: EmbedderFactory = load_embedder, api: Optional[api_route.ApiRun] = None) -> int:
    """`refs_clients` defaults to the real Crossref and OpenAlex clients, `embedder` to the real
    model loader, `api` to the Batch API through the Keychain key; tests pass fakes."""
    out = out or sys.stdout
    listed = models_for(cfg.extract_refusal_models, opts.no_fallback)
    if opts.refused and opts.model is None and listed:
        # A --refused run over the list has no model of its own: each paper starts on the first listed model that has
        # not refused it (selection.refused_start). The first listed one stands for the run in its header and log line.
        cfg = replace(cfg, extract_refusal_models=tuple((m, opts.effort or e) for m, e in listed))
        opts = replace(opts, model=listed[0][0], effort=opts.effort or listed[0][1], refused_over_list=True)
    if not cfg.zotero_api or not cfg.zotero_data_dir or not cfg.model:
        alert("config.toml needs zotero_api, zotero_data_dir and model (see config.example.toml)", out)
        return 1
    if cfg.effort_missing and opts.effort is None:
        # The effort is pinned in config.toml, so a change in Claude Code's default never changes production;
        # until that line exists, the default is said once.
        out.write(f"config.toml has no `effort` line: using {cfg.effort}. Add `effort = \"{cfg.effort}\"` to pin it.\n")
    try:
        # A folder setting changed without moving the folder stops the run before any extraction.
        check_paths(cfg.vault_root, cfg.layout)
    except RenderError as exc:
        alert(str(exc), out)
        return 1
    if (bad := input_items.config_error(cfg)) is not None:
        # A Markdown input mode without its skill stops before anything runs.
        alert(bad, out)
        return 1
    run_id = utc_stamp()
    try:
        version = skill_version()
        check_link()
    except Exception as exc:  # SkillError, kept broad so a bad pin never starts a run
        alert(str(exc), out)
        return 1
    # A dry run's log is named apart, so its id never reads as a real run in run_log.jsonl's terms.
    with run_console(cfg.data_dir, f"{run_id}-dry-run" if opts.dry_run else run_id, out,
                     verbose=opts.verbose) as con:
        return _locked(cfg, opts, fetch, extractor, con, run_id, version, refs_clients, embedder, api)


def _locked(cfg: Config, opts: Options, fetch: Fetch, extractor: Extractor, con: Console, run_id: str,
            version: str, refs_clients: Optional[Clients], embedder: EmbedderFactory,
            api: Optional[api_route.ApiRun] = None) -> int:
    if opts.dry_run:
        _orphans(cfg, con, dry_run=True)
        return _run(cfg, opts, fetch, extractor, con, run_id, version, refs_clients, embedder, None, api)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    try:
        # SIGTERM and SIGHUP raise like Ctrl-C, so the temp folder goes, a rerun's JSON moves back, the
        # run line says interrupted and the lock is released. The Batch API route releases
        # the lock while it polls and takes it again, so the lock is a handle.
        with signals_raise(), Held(cfg.data_dir, (LIBRARY,), f"ingest run {run_id}", con.line) as held:
            # Temp folders left by earlier runs: no other library run can be using them while we hold the lock.
            # Triage's (`triage-*`) belong to discovery, which may be running under its own lock.
            _clear_tmp(session_tmp(cfg.data_dir))
            _orphans(cfg, con, dry_run=False)
            return _run(cfg, opts, fetch, extractor, con, run_id, version, refs_clients, embedder, held, api)
    except LockHeld as exc:
        con.error(str(exc))
        return EXIT_LOCK
    except KeyboardInterrupt:
        con.error("Interrupted (Ctrl-C); temp folder deleted, lock released.")
        return 130
    except Interrupted as exc:
        con.error(f"Interrupted ({exc}); temp folder deleted, lock released.")
        return 128 + exc.signum


def _orphans(cfg: Config, con: Console, dry_run: bool) -> None:
    """Rerun JSONs a stopped run left in _superseded/ go back before anything else (a dry run names
    them only)."""
    for line in orphans.repair(cfg.out_dir, cfg.data_dir / "state.sqlite", dry_run):
        con.line(line)


TRIAGE_TMP = "triage-"


def _clear_tmp(tmp: Path) -> None:
    """Remove what earlier library runs left in tmp/, keeping discovery triage's folders."""
    if not tmp.is_dir():
        return
    for child in tmp.iterdir():
        if child.name.startswith(TRIAGE_TMP):
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


def _run(cfg: Config, opts: Options, fetch: Fetch, extractor: Extractor, con: Console,
         run_id: str, version: str, refs_clients: Optional[Clients] = None,
         embedder: EmbedderFactory = load_embedder, held: Optional[Held] = None,
         api: Optional[api_route.ApiRun] = None) -> int:
    started = utc_iso()
    report = RunReport(run_id=run_id, version=version, model=opts.model or cfg.model, dry_run=opts.dry_run,
                       effort=opts.effort or cfg.effort, configured_model=cfg.model, configured_effort=cfg.effort)
    try:
        return _steps(cfg, opts, fetch, extractor, con, report, started, refs_clients, embedder, held, api)
    except (KeyboardInterrupt, Interrupted) as exc:
        # A stop before the extraction step's own line (the inventory read, working out the queue) is still an
        # interrupted run, so the run log says so; a dry run keeps no run line.
        if not opts.dry_run and not report.logged:
            report.interrupted = "Ctrl-C" if isinstance(exc, KeyboardInterrupt) else str(exc)
            append_log(cfg.data_dir / "run_log.jsonl", report.run_line(started, utc_iso()))
            report.logged = True
        raise


def _steps(cfg: Config, opts: Options, fetch: Fetch, extractor: Extractor, con: Console, report: RunReport,
           started: str, refs_clients: Optional[Clients], embedder: EmbedderFactory, held: Optional[Held],
           api: Optional[api_route.ApiRun]) -> int:
    # run_ingest returns before _run when either is unset, so neither is None here.
    assert cfg.zotero_api is not None and cfg.zotero_data_dir is not None
    try:
        _zotero_check(fetch, cfg.zotero_api)
    except ZoteroUnreachable as exc:
        con.error(f"Zotero local API unreachable, nothing written: {exc}")
        return EXIT_UNREACHABLE
    route = opts.route or cfg.extract_route
    sessions_needed = route != api_route.ROUTE
    if not opts.dry_run and sessions_needed and extractor is run_claude and shutil.which("claude") is None:
        # A stop before the queue, so no paper is counted as failed.
        con.error("The `claude` command is not on PATH, nothing written: install Claude Code or fix PATH")
        return EXIT_UNREACHABLE
    try:
        con.detail("Reading the Zotero library")
        inventory = build_inventory(fetch, cfg.zotero_api, cfg.zotero_data_dir, PAGE_SIZE,
                                    previous_attachments(cfg.zotero_out_dir / "inventory.json"))
    except InventoryUnstable as exc:
        # Zotero answered, so this is not "unreachable": an error, exit 1.
        con.error(f"Zotero library read refused, nothing written: {exc}; run again")
        return EXIT_STOP
    except ZoteroUnreachable as exc:
        con.error(f"Zotero local API unreachable, nothing written: {exc}")
        return EXIT_UNREACHABLE
    try:
        scope = _scope(cfg, opts, inventory["collections"])
    except CollectionError as exc:
        con.error(f"{exc}; nothing written")
        return 1
    inv_path = cfg.zotero_out_dir / "inventory.json"
    out_dir = cfg.out_dir / report.version
    if not opts.dry_run:
        cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
        _write_json(inv_path, inventory)
    db_path = cfg.data_dir / "state.sqlite"
    conn = st.open_readonly(db_path) if opts.dry_run else st.connect(db_path)
    try:
        if opts.dry_run or conn is None:
            return _queue_and_extract(cfg, opts, extractor, con, conn, inventory, report, out_dir, started,
                                      refs_clients, embedder, scope, held, api)
        # Sessions judge state.sqlite by data_version on this connection, which the run's own commits
        # never move.
        with holding(db_path, conn):
            return _queue_and_extract(cfg, opts, extractor, con, conn, inventory, report, out_dir, started,
                                      refs_clients, embedder, scope, held, api)
    finally:
        if conn is not None:
            conn.close()


def _scope(cfg: Config, opts: Options, collections: List[Dict[str, Any]]) -> Optional[Scope]:
    """--collection, else scope_collections, resolved against the inventory's tree. A rerun names its papers
    as --items does, so only --collection would restrict it, and rerun takes none.

    Raises:
        CollectionError: An ambiguous or unknown name; the run stops before anything is written.
    """
    if opts.collections:
        return Scope(list(opts.collections), resolve_collections(opts.collections, collections), True)
    if cfg.scope_collections:
        return Scope(list(cfg.scope_collections), resolve_collections(cfg.scope_collections, collections), False)
    return None


def _apply_scope(scope: Optional[Scope], explicit: Optional[List[str]], eligible: List[Candidate],
                 by_key: Dict[str, Dict[str, Any]], report: RunReport) -> List[Candidate]:
    """The scope limits only new extraction: it filters the queue, nothing else."""
    if scope is None:
        return eligible
    held = [k for k, item in by_key.items() if in_scope(item, scope.keys)]
    report.scope = scope.names
    report.scope_from_option = scope.from_option
    report.scope_items = len(held)
    inside = [c for c in eligible if in_scope(by_key[c.item_key], scope.keys)]
    report.scope_eligible = len(inside)
    if explicit is not None and not scope.from_option:
        # --items ignores scope_collections; the report names the listed papers outside it.
        report.outside_scope = [k for k in dict.fromkeys(explicit) if k in by_key and not in_scope(by_key[k], scope.keys)]
        return eligible
    return inside


def _queue_and_extract(cfg, opts, extractor, con: Console, conn, inventory, report: RunReport,
                       out_dir: Path, started: str, refs_clients: Optional[Clients] = None,
                       embedder: EmbedderFactory = load_embedder, scope: Optional[Scope] = None,
                       lock: Optional[Held] = None, api: Optional[api_route.ApiRun] = None) -> int:
    items = inventory["items"]
    shared = shared_hashes(items)
    version = report.version
    # How sessions run (workers, timeout, usage thresholds), for this process.
    settings = sessions.settings_for(cfg, "ingest", opts.workers, opts.five_hour_max, opts.weekly_max)
    sessions.configure(settings)
    report.workers = settings.workers
    verified = st.verified_keys(conn, version)
    failure_held, holds = st.failure_held_keys(conn, version), st.refusal_holds(conn, version)
    # Holds matter only for papers not extracted, so the report lists holds only for those.
    done = extracted_keys(cfg.out_dir, version, verified)
    report.held = sorted(failure_held - done)
    report.refusal_held = {k: m for k, m in holds.items() if k not in done}
    held = failure_held | set(holds)
    refused_run: List[str] = []
    start: Dict[str, Tuple[str, str]] = {}
    report.fallback = models_for(cfg.extract_refusal_models, opts.no_fallback)
    if opts.refused:
        refused_run = sel.refused_run(st.refused_keys(conn, version), opts.items, done)
        if opts.refused_over_list:
            start = sel.refused_start(refused_run, st.refused_models(conn, version), report.fallback)
        # Only a refusal hold on the model a paper starts on applies, and not to a paper named with --items; a
        # failure hold always does. State is not changed.
        held = failure_held | sel.refused_holds(holds, report.model or "", opts.items, start)
    # With extract_refusal_models set, a paper held for refusals on this run's model is not held
    # back but queued, its first session on the first listed model it is not held on. Empty list: held back.
    # Under --refused a paper held on the model it would start on stays held back, listed or not.
    redirect = start if opts.refused else {
        k: m for k, m in fb_mod.redirects(holds, report.model or "", report.fallback, failure_held).items()
        if k in held and k not in done}
    if not opts.refused:
        held = held - set(redirect)
    # A valid JSON at any skill version counts as extracted, so a new skill version re-queues nothing; moving
    # a paper to the current version is always explicit (rerun, adopt).
    elsewhere = extracted_elsewhere(cfg.out_dir, version)
    wrong = st.wrong_pdf_holds(conn)
    decided: Dict[str, Candidate] = {i["item_key"]: decide(i, shared, held, out_dir, verified, cfg.item_types,
                                                              cfg.extract_tag, elsewhere, wrong) for i in items}
    rerun: List[str] = []
    explicit = opts.items if opts.items is not None else (opts.rerun or None)
    if opts.refused:
        explicit = refused_run
    # A failure hold blocks every rerun; a refusal hold only --extracted-with, on the run's model, so a paper that
    # model keeps refusing is not retried again and again.
    blocked = sel.rerun_blocks(decided, failure_held, holds, report.model if opts.extracted_with else None) \
        if opts.rerun or opts.older_only or opts.extracted_with else {}
    if opts.older_only or opts.extracted_with:
        blocked = {**sel.mismatch_blocks(decided, set(st.rerun_mismatches(conn))), **blocked}
    skipped_blocked: Dict[str, str] = {}
    if opts.extracted_with:
        # Computed for a dry run too, as --older-only is.
        picked = sel.extracted_with(cfg, opts.extracted_with, decided, inventory)
        rerun = [k for k in picked if k not in blocked]
        skipped_blocked = {k: blocked[k] for k in picked if k in blocked}
        explicit = rerun
    elif opts.older_only:
        # Computed for a dry run too: --dry-run lists what would run and what would be skipped.
        rerun, report.current_skipped = sel.older_only(cfg, opts.rerun, decided, inventory, version, blocked)
        # A listed key never extracted is refused and named, never queued as a first extraction.
        refused_new = sel.never_extracted(opts.rerun, decided)
        explicit = [k for k in opts.rerun if k not in refused_new] if opts.rerun else rerun
        skipped_blocked = {**{k: blocked[k] for k in explicit if k in blocked}, **refused_new}
    elif opts.rerun:
        # Only a paper whose one obstacle is its existing JSON is re-extracted; a paper held after failures or
        # ineligible keeps its JSON in the corpus (a refusal hold does not block it). Its JSON
        # moves aside just before its own extraction (_extract_all), not here, so a dry run computes the same
        # list and moves nothing.
        rerun = [k for k in opts.rerun if k in decided and decided[k].reason == EXTRACTED and k not in blocked]
        # A listed key never extracted is refused and named, as with --older-only: a first extraction is
        # `ingest --items`, which applies the scope and holds a new paper goes through.
        refused_new = sel.never_extracted(opts.rerun, decided)
        explicit = [k for k in opts.rerun if k not in refused_new]
        skipped_blocked = {**{k: blocked[k] for k in opts.rerun if k in blocked}, **refused_new}
    for key in rerun:
        decided[key] = replace(decided[key], reason=None)
    # An extracted paper whose current PDF is not the one its newest
    # JSON was read from is queued again, like a new paper; its JSON stays until the new one is kept (as a rerun).
    requeued = changed_pdfs(cfg, items, decided)
    for key in requeued:
        c = decided[key]
        on_this_pdf = wrong.get(key) is not None and wrong.get(key) in {c.sha256_read, c.sha256_zotero}
        decided[key] = replace(c, reason=HELD if key in held else WRONG_PDF_REASON if on_this_pdf else None)
    requeued = [k for k in requeued if decided[k].reason is None]
    report.ineligible = {k: c.reason for k, c in decided.items() if c.reason}
    report.invalid_json = sorted(k for k, c in decided.items() if c.invalid_json)
    if not opts.dry_run:
        for key in report.invalid_json:
            set_aside(out_dir / f"{key}.json", "_invalid", utc_stamp())
        report.gone = st.update_items(conn, items, decided)
    # Papers in an open ingest batch wait for it to be collected, on both routes.
    for key in api_route.open_keys(cfg.data_dir):
        if key in decided and decided[key].reason is None:
            decided[key] = replace(decided[key], reason=api_route.IN_BATCH)
            report.ineligible[key] = api_route.IN_BATCH
    eligible = [c for c in decided.values() if c.reason is None]
    by_key = {i["item_key"]: i for i in items}
    eligible = _apply_scope(scope, explicit, eligible, by_key, report)
    ordered = order(eligible, by_key, cfg.priority_collections, inventory["collections"], explicit)
    if opts.refused and not opts.items:
        # Without --items the refused papers go in queue order, as a plain run would take them.
        ordered = order(ordered, by_key, cfg.priority_collections, inventory["collections"])
    report.eligible_total = len(eligible)
    if explicit is not None:
        queued = {c.item_key for c in ordered}
        # Eligible but not queued can only mean outside --collection (--items intersects it).
        outside = f"outside --collection {', '.join(scope.names)}" if scope is not None else ""
        report.items_skipped = {k: report.ineligible.get(k, outside if k in by_key else "not in Zotero")
                                for k in explicit if k not in queued}
        if opts.refused and opts.items:
            # --refused --items: a listed paper that is not refused is named, never run.
            report.items_skipped.update({k: "not refused" for k in opts.items if k not in refused_run})
        for k in report.current_skipped:
            report.items_skipped[k] = f"already at skill {report.version}"
        if opts.refused:
            # A refused paper skipped for a refusal hold on this run's model says so.
            report.items_skipped.update({k: sel.refusal_hold(start[k][0] if k in start else report.model or "")
                                         for k, v in
                                         report.items_skipped.items() if v == HELD and k not in failure_held})
    # Rerun keys held or, under --extracted-with, held for refusals on the run's model: skipped and listed.
    report.items_skipped.update(skipped_blocked)
    # --older-only and --extracted-with without --limit run every paper they picked; a plain run takes
    # ingest_limit. --refused likewise runs every refused paper unless --limit says otherwise.
    default_limit = len(ordered) if opts.older_only or opts.refused or opts.extracted_with else cfg.ingest_limit
    queue = ordered[:opts.limit if opts.limit is not None else default_limit]
    report.queue = queue
    # Only the changed-PDF papers this run takes: one past --limit, outside the scope or in an open batch waits,
    # and is named when a run queues it.
    in_queue = {c.item_key for c in queue}
    report.pdf_requeued = [k for k in requeued if k in in_queue]
    report.ordered = ordered
    report.refused_over_list = opts.refused_over_list
    report.fallback_direct = {c.item_key: f"{redirect[c.item_key][0]}:{redirect[c.item_key][1]}" for c in queue
                              if c.item_key in redirect}
    inputs = input_items.context_fields(cfg, [c.item_key for c in queue], by_key)
    if (line := input_items.plan_line(cfg, inputs, [c.item_key for c in queue])) is not None:
        con.line(line)
    report.route = opts.route or cfg.extract_route
    # The cap a Batch API run spends within: --usd-total when lower than the per-run cap.
    report.usd_total = cfg.api_usd_cap_per_run if opts.usd_total is None else min(opts.usd_total,
                                                                                    cfg.api_usd_cap_per_run)
    report.caps_line = sessions.caps_line(cfg, "ingest", report.route, sessions.current().thresholds)
    if opts.dry_run:
        if report.route == api_route.ROUTE:
            # The run's own gate (read-only), so the plan's count and cost leave out the papers it would hold.
            ctx_plan = Context(run_id=report.run_id, data_dir=cfg.data_dir, version=report.version,
                               model=report.model or "", effort=report.effort or cfg.effort,
                               gate=make_gate(cfg, by_key, st.attachment_releases(conn)), **inputs)
            for line in api_route.dry_plan(cfg, queue, ctx_plan, opts.usd_total):
                con.line(line)
        # The references step as a plan only: counted from the caches read-only, no network, nothing written.
        report.refs_plan = plan(cfg, items, newest_per_key(cfg.out_dir))
        report.refs_retracted = retracted_for(cfg, items)
        report.embeddings_plan = (embed_step.SKIPPED if not cfg.embedding_model else
                                  f"{embed_step.missing_count(cfg, newest_per_key(cfg.out_dir), by_key)} profiles "
                                  f"to embed with {cfg.embedding_model}")
        for line in summary.dry_run(report, con.verbose):
            con.line(line)
        return 0
    # A header, no queue listing in a real run (the log keeps it).
    for line in summary.header(report):
        con.line(line)
    gate = make_gate(cfg, by_key, st.attachment_releases(conn))
    if gate is None:
        # Said once per run while the title threshold is not calibrated.
        con.line(GATE_SKIPPED)
    for line in summary.queue_lines(report):
        con.file_log.info("%s", line)
    t0 = time.monotonic()
    ctx = Context(run_id=report.run_id, data_dir=cfg.data_dir, version=report.version, model=report.model or "",
                  extractor=extractor, effort=report.effort or cfg.effort, protected=protected_paths(cfg), gate=gate,
                  keep_full_transcripts=cfg.keep_full_transcripts, **inputs)
    # A --refused run over the list has no main model: every session is a fallback session, counted as one.
    fb = fb_mod.IngestFallback(report.fallback, ("", "") if opts.refused_over_list else (ctx.model, ctx.effort),
                               {k: redirect[k] for k in report.fallback_direct}, report.fallback_tally,
                               report.fallback_extracted, opts.refused_over_list)
    try:
        api = api_route.with_total(api or api_route.api_run(cfg, opts.usd_total), opts.usd_total)
        again = set(rerun) | set(requeued)
        if report.route == api_route.ROUTE:
            fb_mod.extract_api(conn, queue, ctx, report, con, cfg, lock, api, _record, _supersede, _restore,
                               again, set(requeued), fb)
        elif settings.pooled:
            extract_parallel(conn, queue, ctx, report, con, settings, again, set(requeued),
                             _supersede, _restore, _record, STOP_AFTER_FAILURES, fb)
        else:
            _extract_all(conn, queue, ctx, report, con, again, set(requeued), fb)
        if report.route != api_route.ROUTE and cfg.extract_fallback == api_route.ROUTE and _usage_stopped(report):
            # extract_fallback: the rest of the queue and the usage-limited papers go to one batch.
            left = api_route.remaining(queue, report)
            report.outcomes = [o for o in report.outcomes if o.outcome != USAGE_LIMIT]
            report.fell_back, report.usage_threshold = len(left), False
            # Not a stop any more: the rest went to the Batch API. The run line keeps the count in `fell_back`.
            report.stopped = None
            con.line(f"Usage limit: the remaining {len(left)} papers go to the Batch API (extract_fallback)")
            fb_mod.extract_api(conn, left, ctx, report, con, cfg, lock, api, _record, _supersede, _restore,
                               again, set(requeued), fb)
            report.route = "subscription"
        _finish(cfg, conn, inventory, report, refs_clients or make_clients(cfg), embedder, con)
    except KeyboardInterrupt:
        report.interrupted = "Ctrl-C"
        raise
    except Interrupted as exc:
        report.interrupted = str(exc)
        raise
    except Exception as exc:  # the run line must still be written; the error is reported, then raised
        report.error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        # Written whatever ended the run. After a Ctrl-C while the Batch API route polls, the library lock is
        # released and not taken again, so this one append happens without it: the run log is append-only, one
        # line per write, and the weekly note and the usage line read it, so a run left out of it would be lost.
        append_log(cfg.data_dir / "run_log.jsonl", report.run_line(started, utc_iso()))
        report.logged = True
    lines = summary.summary(report, time.monotonic() - t0, con.verbose)
    for line in lines:
        con.line(line)
    con.result(result_line(lines[0].removeprefix("Summary: "), cfg.data_dir, report.route))
    # A run that fell back ends on the subscription route, but its fallback papers went to the Batch API and cost
    # money, so it says what they spent as well as the usage.
    if report.route == api_route.ROUTE or report.fell_back:
        con.line(f"Spent: ${report.api_usd:.2f} of the ${report.usd_total:g} cap")
    if report.route != api_route.ROUTE and (usage := usage_line(cfg.data_dir)) is not None:
        con.line(usage)
    return exit_code(report)


def _usage_stopped(report: RunReport) -> bool:
    """The subscription run stopped on a real usage-limit rejection, and for nothing else: a stop at the task's
    cap, a protected-path change or three failures in the same run keep their stop and send nothing to the Batch
    API."""
    return sessions.real_limit(report.stopped)


def exit_code(report: RunReport) -> int:
    """A run that went through its queue is 0 even when some papers failed: their failures are counted
    and reported, and the next run retries them. Render failures likewise: listed in the summary, never an exit
    code (one bad note would stop the auto run); the render stays owed."""
    if any(o.outcome == AUTH for o in report.outcomes):
        return EXIT_UNREACHABLE
    if any(o.outcome == USAGE_LIMIT for o in report.outcomes) or report.usage_threshold:
        return EXIT_LIMIT
    if report.stopped:
        return EXIT_STOP
    return EXIT_OK


def _finish(cfg: Config, conn, inventory: Dict[str, Any], report: RunReport, refs_clients: Clients,
            embedder: EmbedderFactory = load_embedder, con: Optional[Console] = None) -> None:
    """The steps after extraction: references, embeddings, then render if what a render reads changed
    since the last good one (or the corpus database is missing), then the report's state-derived sections."""
    snapshot = {i["item_key"]: i for i in inventory["items"]}
    paths = newest_per_key(cfg.out_dir)
    # References. This run's papers first, then the backlog; an outage is logged inside and the
    # render goes ahead with whatever resolved.
    this_run = [o.item_key for o in report.outcomes if o.outcome in (OK, MODEL_MISMATCH)]
    try:
        report.refs = resolve(cfg, inventory["items"], paths, refs_clients, first=this_run).lines()
    except Exception as exc:  # an outage logs and continues to the render
        logger.error("references step failed, render continues with what is cached: %s", exc)
        report.refs = [f"FAILED: {type(exc).__name__}: {exc}"]
    _say(con, summary.refs_line(report))
    # Embeddings. Skipped while no model is configured; a failure is logged inside and the render goes on.
    corpus, held = split(paths, snapshot, cfg.state_path)
    report.embeddings = embed_step.run_step(cfg, corpus, snapshot, embedder)
    _say(con, summary.embeddings_line(report))
    view = load_view(cfg.state_path, cfg.refs_dir)
    fingerprint = fingerprint_for(cfg, inventory, view)
    if fingerprint != st.get_meta(conn, RENDERED):
        with progress(None, "render"):
            report.render = render_corpus(cfg, snapshot, view, fingerprint)
        # A failed embeddings step rendered related lists without some vectors; the fingerprint does not cover the
        # cache, so the render stays owed until a run whose embeddings succeed.
        if not report.render.get("failed") and not embed_step.failed(report.embeddings):
            st.set_meta(conn, RENDERED, fingerprint)
    elif not cfg.corpus_db_path.exists() or skipped_records(cfg.corpus_db_path):
        # The database is also built when the file is missing, or when the last build skipped a record: that build
        # stored no fingerprint, so it is tried again on every run, not only once the JSON changes. Notes are
        # current, so the build alone.
        report.database_why = ("file was missing" if not cfg.corpus_db_path.exists()
                               else "the last build skipped records")
        with progress(None, "corpus database"):
            report.database = build_database(cfg, snapshot, corpus, cfg.index_dir, view, fingerprint, held).line()
    _say(con, summary.render_line(report.render))
    db_line = summary.database_line(report)
    if db_line:
        _say(con, db_line)
    report.mismatch_changes = st.update_mismatches(conn, _corpus_mismatches(cfg.data_dir, snapshot))
    report.pdf_changed = st.pdf_changed(conn)
    # Holds and refusals as they stand at the end, papers not extracted only.
    done = extracted_keys(cfg.out_dir, report.version, st.verified_keys(conn, report.version))
    state = st.status(conn, report.version, done)
    report.model_mismatches = state["model_mismatches"]
    report.shared = sorted(k for k, r in report.ineligible.items() if r == "shared_pdf")
    report.wrong_pdf = sorted(k for k, r in report.ineligible.items() if r == "wrong_pdf")
    report.held = [r["item_key"] for r in state["held"]]
    report.refusal_held = dict(state["refusal_held"])
    report.refused_state = [r for r in state["refused"] if not r["extracted"]]
    report.refs_signal = signal_for(cfg, paths)
    report.refs_signal_rule = (cfg.unmatched_signal_share, cfg.unmatched_signal_min)
    report.refs_retracted = retracted_for(cfg, inventory["items"])


def _say(con: Optional[Console], text: str) -> None:
    if con is not None:
        con.line(text)


def _record(conn, ctx: Context, report: RunReport, o: Outcome) -> None:
    """State first, in one transaction, then the run log line: a kill between the two leaves a state
    row without its log line, never a logged paper whose JSON reads as unverified. The session's warnings
    are logged here first, so the pool and the one-at-a-time loop write the same lines."""
    if o.setup_warning:
        logger.warning("%s: the session loaded the user's own setup: %s", o.item_key, o.setup_warning)
    if o.tool_warning:
        logger.warning("%s: %s", o.item_key, o.tool_warning)
    if o.outcome == WRONG_PDF:
        # Held on this PDF, no session spent, no extraction row and no failure counted.
        st.record_wrong_pdf(conn, o.item_key, o.sha256_read, o.gate or "", o.gate_score, utc_iso(), commit=False)
        report.newly_wrong_pdf.append(o.item_key)
    elif o.outcome not in (USAGE_LIMIT, SKIPPED, AUTH):
        st.record_extraction(conn, {
            "run_id": ctx.run_id, "item_key": o.item_key, "skill_version": ctx.version,
            "json_path": o.json_path, "model_requested": ctx.model, "effort": ctx.effort, "models_served": o.served,
            "model_mismatch": int(o.outcome == MODEL_MISMATCH), "sha256_zotero": o.sha256_zotero,
            "sha256_read": o.sha256_read, "extracted_at": o.extracted_at, "outcome": o.outcome,
            "reason": o.reason}, commit=False)
    if o.outcome == FAILED:
        count, held = st.record_failure(conn, o.item_key, ctx.version, o.reason or "", commit=False)
        if held:
            report.newly_held.append(o.item_key)
    elif o.outcome == REFUSED:
        # Counted apart from failures, per skill version and model requested.
        count, held = st.record_refusal(conn, o.item_key, ctx.version, ctx.model, o.reason or "", commit=False)
        if held:
            report.newly_refusal_held.append(o.item_key)
    conn.commit()
    # A refusal fallback session records its own model and effort; every other line the run's.
    own = (ctx.model, ctx.effort) in report.fallback and (ctx.model, ctx.effort) != (report.model, report.effort)
    append_log(ctx.data_dir / "run_log.jsonl",
               report.paper_line(o, ctx.model, ctx.effort) if own else report.paper_line(o))


def _extract_all(conn, queue: List[Candidate], ctx: Context, report: RunReport, con: Console,
                 rerun: Optional[set] = None, pdf_changed: Optional[set] = None,
                 fb: Optional[fb_mod.IngestFallback] = None) -> None:
    """Extract each queued paper, with the stop rules: a usage limit, 3 consecutive failures, or a session
    that changed out/.
    A `rerun` key's JSON is superseded just before its own extraction and moved back unless it ends ok (or,
    for a `pdf_changed` key, in a model mismatch). A paper's refusal fallback sessions follow its own
    session at once (`fb.walk`); each counts for the stop rules as any session does."""
    consecutive = 0
    out_dir = ctx.data_dir / "out" / ctx.version
    fb = fb or fb_mod.IngestFallback()
    with progress(len(queue), "papers") as bar:
        for c in queue:
            # The task's caps before each paper's session, as the pool checks them.
            why = sessions.usage_stop()
            if why is not None:
                report.stopped, report.usage_threshold = why, True
                return
            bar.active(f"{c.item_key}  {c.title[:summary.TITLE]}")
            # One session at a time: the run's writes before this one are in its starting snapshot, so the record
            # of them is cleared and none from an earlier paper or run can excuse what this session writes.
            forget_writes()
            start = len(report.outcomes)
            stop = fb.walk(conn, c.item_key, ctx, lambda used: _extract_paper(
                conn, c, used, report, con, rerun, out_dir, pdf_changed or set()), lambda: report.outcomes[-1])
            bar.advance()
            if stop is not None:
                report.stopped = stop
                return
            for o in report.outcomes[start:]:
                if o.outcome == FAILED:
                    consecutive += 1
                    if consecutive >= STOP_AFTER_FAILURES:
                        report.stopped = f"{STOP_AFTER_FAILURES} consecutive failures"
                        return
                elif o.outcome not in (SKIPPED, REFUSED, WRONG_PDF):
                    # A refusal is about one paper, not the pipeline: it neither counts toward the
                    # stop nor breaks a run of failures.
                    consecutive = 0


def _extract_paper(conn, c: Candidate, ctx: Context, report: RunReport, con: Console, rerun: Optional[set],
                   out_dir: Path, pdf_changed: Optional[set] = None) -> Optional[str]:
    """One paper: extract, record, print its line. Returns why the run stops after it, or None."""
    is_rerun = c.item_key in (rerun or set())
    superseded = _supersede(out_dir, c.item_key) if is_rerun else None
    o: Optional[Outcome] = None
    try:
        o = extract_one(c, ctx)
    finally:
        if superseded is None and is_rerun and o is not None and o.outcome == MODEL_MISMATCH:
            # Nothing was set aside (the newest JSON is at an older skill version), yet the mismatch steps aside.
            _restore(None, out_dir, c.item_key, o, c.item_key in (pdf_changed or set()))
        if superseded is not None:
            stays = o is not None and o.outcome == OK
            if not stays:
                stays = _restore(superseded, out_dir, c.item_key, o, c.item_key in (pdf_changed or set()))
            if stays:
                report.superseded.append(f"{c.item_key} -> {superseded.parent.name}/{superseded.name}")
            elif o is None and not superseded.exists():
                # Listed as the pool lists it when a stop cuts the session off.
                report.put_back.append(f"{c.item_key} <- {superseded.parent.name}/{superseded.name}")
    report.outcomes.append(o)
    # One line per finished paper, the outcome colored on a terminal; the run log line follows in _record.
    item(summary.paper_line(o, c.title, con.paint), problem=o.outcome != OK)
    _record(conn, ctx, report, o)
    if o.outcome == USAGE_LIMIT:
        return f"usage or rate limit at {o.item_key}: {o.limit_text}"
    if o.outcome == AUTH:
        return login_stop(o.item_key, o.limit_text or "")
    if o.protected_changed:
        return f"{CHANGED} of {o.item_key}; check {shown(o.protected_changed)}"
    return None
