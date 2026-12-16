"""`zotwise discovery explore`: older papers around a part of the library, apart from the weekly run.

- `explore (--collection NAME | --recent DAYS) [--name N] [--years N] [--all-citers] [--no-citers] [--estimate]
  [--yes]`: the seeds, the estimate, then (unless `--estimate`, or the estimate is over `explore_max_papers` without
  `--yes`) the pull, the score and the note. Network: OpenAlex, Semantic Scholar, PubMed. Run by hand.
- `explore list`, `explore show NAME`: read only.
- `explore triage NAME [--route subscription|batch_api] [--limit N]`: model sessions or Batch API requests.
- `explore migrate [--dry-run]`: the papers held for explore become the run "Look-back, Nov to Dec 2026"
  (migrate.py). Network: an OpenAlex ID lookup and one count per seed; `--dry-run` sends nothing.

Every subcommand takes `-n`/`--dry-run`: it reads the store read-only, says what a real run would do, and writes
nothing but its run log (dry.py): no lock, no table, no request, no session.

The pull and score take both locks (the store, and the embedding cache, a library file); triage takes the
discovery lock. A held lock stops it at once with one line.
"""

import argparse
import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO

from ...config import Config
from ...console import alert, result, say
from ...ingest.collections import CollectionError
from ...ingest.extract import Extractor, run_claude
from ...lock import BOTH, DISCOVERY, LockHeld, locks, wanted_by
from ...exit_codes import EXIT_LIMIT, EXIT_LOCK, EXIT_STOP, EXIT_UNREACHABLE
from ...net.services import openalex_client
from ...related.embeddings import EmbedderFactory
from ...run_lines import result_line, start_line, usage_line
from ..bars import active_model
from ..findpapers_feed import LazyEngine
from ..store import open_store, open_store_readonly, store_path
from ..triage.apikey import KeyFailure
from ..triage.batch import ApiUnavailable
from ..triage.context import TriageError, load_context
from ..triage.apirun import Spend
from ..triage.run import EXIT_OK, Totals, TriageOptions, below_one, report_lines, triage
from ..triage.subscription import TRIAGE_SKILL_DIR
from . import fetch
from .dry import dry_start, dry_triage
from .estimate import Estimate, Options, estimate, lines as estimate_lines
from .note import note_path, rebuild, write_note
from .report import list_lines, show_lines
from .seeds import SeedSet, from_collection, from_recent
from .tables import ExploreRun, ensure, get_run, has_tables, save_run
from .triage import Gate, add_totals, chunks, explore_rows, run_cap, run_cap_name

WHATS = ("list", "show", "triage", "note", "migrate")
BudgetLine = Callable[[], str]


def _end(text: str, out: Optional[TextIO]) -> None:
    """The last line: shown in the ordinary output, and the one line under --quiet."""
    say(text, out)
    result(text, out)


def default_name(seed_set: SeedSet, day: str, taken: Callable[[str], bool]) -> str:
    kind, _, value = seed_set.target.partition(":")
    base = f"{value} {day}" if kind == "collection" else f"Recent {value} days {day}"
    name, n = base, 2
    while taken(name):
        name, n = f"{base} {n}", n + 1
    return name


def _collections(cfg: Config) -> List[Dict[str, Any]]:
    try:
        data = json.loads((cfg.zotero_out_dir / "inventory.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return list(data.get("collections") or [])


def _seed_rows(conn: sqlite3.Connection, name: str, est: Estimate) -> None:
    conn.execute("DELETE FROM explore_seeds WHERE name = ? AND pulled = 0", (name,))
    for c in est.counts:
        conn.execute("INSERT OR IGNORE INTO explore_seeds (name, doi, title, item_key, collections, reference, classic, "
                     "citers, skipped, pulled) VALUES (?,?,?,?,?,?,?,?,NULL,0)",
                     (name, c.seed.doi, c.seed.title, c.seed.item_key, json.dumps(list(c.seed.collections)),
                      int(c.seed.reference), int(c.classic), c.citers))
        conn.execute("UPDATE explore_seeds SET classic = ?, citers = COALESCE(?, citers) WHERE name = ? AND doi = ?",
                     (int(c.classic), c.citers, name, c.seed.doi))
    for i, s in enumerate(est.seed_set.skipped):
        conn.execute("INSERT OR IGNORE INTO explore_seeds (name, doi, title, item_key, collections, reference, classic, "
                     "citers, skipped, pulled) VALUES (?,?,?,?,?,?,0,NULL,?,0)",
                     (name, s.doi or f"item:{s.item_key or i}", s.title, s.item_key, json.dumps(list(s.collections)),
                      int(s.reference), s.skipped))


def _start(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
           factory: Optional[EmbedderFactory], budget: BudgetLine) -> int:
    if bool(args.collection) == (args.recent is not None):
        alert("discovery explore: give --collection NAME or --recent DAYS (one of them)", out)
        return 2
    if (args.recent is not None and args.recent < 1) or (args.years is not None and args.years < 1):
        alert("discovery explore: --recent and --years take a number of 1 or more", out)
        return 2
    if args.all_citers and args.no_citers:
        alert("discovery explore: --all-citers and --no-citers do not go together", out)
        return 2
    now = datetime.now(timezone.utc)
    try:
        seed_set = (from_collection(items, _collections(cfg), args.collection, cfg.discovery_reference_collections)
                    if args.collection else from_recent(items, _collections(cfg), args.recent, now.date()))
    except CollectionError as exc:
        alert(f"discovery explore: {exc}", out)
        return 2
    if not seed_set.seeds:
        alert(f"discovery explore: no seed in the {seed_set.target_words} ({len(seed_set.skipped)} items skipped)",
              out)
        return 1
    opts = Options(args.years or cfg.explore_years, cfg.explore_classics_line, args.all_citers, args.no_citers)
    if getattr(args, "dry_run", False):
        return dry_start(cfg, args, seed_set, opts, now, out)
    client = openalex_client(cfg.openalex_api_key)
    try:
        with locks(cfg.data_dir, BOTH, f"discovery explore {args.run_id}", lambda m: say(m, out)):
            conn = open_store(store_path(cfg.data_dir))
            try:
                ensure(conn)
                return _estimate_then_pull(cfg, conn, items, seed_set, opts, args, now, client, out, factory,
                                           budget)
            finally:
                conn.close()
    except LockHeld as exc:
        alert(str(exc), out)
        return EXIT_LOCK


def _estimate_then_pull(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], seed_set: SeedSet,
                        opts: Options, args: argparse.Namespace, now: datetime, client: Any, out: Optional[TextIO],
                        factory: Optional[EmbedderFactory], budget: BudgetLine) -> int:
    existing = get_run(conn, args.explore_run_name) if args.explore_run_name else None
    if existing is not None and existing.target != seed_set.target:
        alert(f"discovery explore: a run named {args.explore_run_name!r} exists for the {existing.target_words}; pick another "
              "name", out)
        return 2
    name = args.explore_run_name or default_name(seed_set, now.date().isoformat(), lambda n: get_run(conn, n) is not None)
    version = (active_model(conn, cfg) or None)
    est = estimate(conn, client, seed_set, opts, now, version.model_version if version else None,
                   "types" in cfg.discovery_cuts)
    for line in estimate_lines(est, cfg.explore_max_papers):
        say(line, out)
    say(f"Run name: {name}" + (" (continues where it stopped)" if existing is not None else ""), out)
    say(budget(), out)
    if args.estimate:
        # Not a read: the ID lookups and the tables stay, so the next run need not ask again. `-n` is the read.
        _end(f"estimate only: at most {est.total_bound:,} papers from {len(est.counts)} seeds; nothing pulled "
             "(the seeds' OpenAlex IDs and the explore tables are stored)", out)
        return 0
    if est.total_bound > cfg.explore_max_papers and not args.yes:
        alert(f"discovery explore: at most {est.total_bound:,} papers is over explore_max_papers "
              f"({cfg.explore_max_papers:,}); pass --yes to pull them, or trim as above", out)
        return 1
    run = existing or ExploreRun(name, seed_set.target, now.isoformat(), opts.years,
                                 {"all_citers": opts.all_citers, "no_citers": opts.no_citers,
                                  **({"reference_collection": True} if seed_set.reference_named else {})},
                                 None, None, {})
    run = replace(run, run_id=args.run_id)
    save_run(conn, run)
    _seed_rows(conn, name, est)
    conn.commit()
    fetch.start_row(conn, args.run_id, now)
    engine = LazyEngine(cfg.s2_api_key, contact=cfg.arxiv_mailto)
    stats = fetch.pull(conn, est, name, args.run_id, client, engine, items, now, "types" in cfg.discovery_cuts,
                       cfg.s2_api_key, tick=lambda line: say(line, out))
    report = fetch.score(conn, cfg, items, name, client, now, factory)
    classics = [c.seed.doi for c in est.classics]
    fetch.end_row(conn, args.run_id, stats, {"name": name, "classics": classics, "requests_estimate": est.requests,
                                            "model_version": report.stats.bar.model_version
                                            if report.stats.bar else None})
    run = replace(run, counts={"citers": stats.citers, "similar": stats.similar, "new": stats.new,
                               "classics": classics})
    version = active_model(conn, cfg)
    rel = write_note(cfg, conn, replace(run, note_file=None), version.model_version if version else None,
                     now.astimezone().date())
    save_run(conn, replace(run, note_file=rel))
    conn.commit()
    say(f"Pulled: citers {stats.citers:,}, similar {stats.similar:,} ({stats.new:,} new to the store); "
        f"{stats.requests:,} requests", out)
    say(f"Scored: {len(report.scored_ids):,}, above the bar {len(report.above_ids):,}", out)
    for e in stats.errors:
        alert(e, out)
    if stats.stopped:
        alert(f"Stopped early: {stats.stopped}; run `zotwise discovery explore --name {name!r} ...` again to go on",
              out)
    say(f"Note: {rel}", out)
    say(budget(), out)
    _end(f"explore {name}: {len(report.above_ids):,} above the bar to triage; "
           f"`zotwise discovery explore triage {name!r}`", out)
    return 1 if stats.stopped or stats.errors else 0


def _triage(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
            extractor: Extractor, client_factory: Optional[Any]) -> int:
    name = args.explore_name
    route = args.route or "subscription"
    if below_one(getattr(args, "limit", None)):
        alert("discovery explore triage: --limit must be at least 1", out)
        return 2
    if getattr(args, "usd_cap", None) is not None and args.usd_cap < 0:
        alert("discovery explore triage: --usd-cap must be 0 or more", out)
        return 2
    gate = Gate(cfg, lambda: wanted_by(cfg.data_dir, DISCOVERY), lambda: datetime.now().astimezone())
    if getattr(args, "dry_run", False):
        return dry_triage(cfg, args, route, gate, out)
    why = gate.stop()
    if why:
        # Giving way to the weekly run is a clean stop, not a failure: 0, as in every command.
        say(f"discovery explore triage: not started: {why}; run it again later", out)
        return EXIT_OK
    try:
        with locks(cfg.data_dir, (DISCOVERY,), f"discovery explore triage {args.run_id}", lambda m: say(m, out)):
            conn = open_store(store_path(cfg.data_dir))
            try:
                ensure(conn)
                run = get_run(conn, name)
                if run is None:
                    alert(f"discovery explore triage: no explore run named {name!r} (`explore list`)", out)
                    return 2
                return _triage_run(cfg, conn, items, run, route, args, out, gate, extractor, client_factory)
            finally:
                conn.close()
    except LockHeld as exc:
        alert(str(exc), out)
        return EXIT_LOCK


def _triage_run(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], run: ExploreRun, route: str,
                args: argparse.Namespace, out: Optional[TextIO], gate: Gate, extractor: Extractor,
                client_factory: Optional[Any]) -> int:
    try:
        ctx = load_context(cfg, conn, items, TRIAGE_SKILL_DIR, learned=True)
    except TriageError as exc:
        alert(str(exc), out)
        return 1
    rows = explore_rows(conn, run.name, ctx.bar.model_version, ctx.phash, ctx.skip)
    todo = rows[:args.limit] if args.limit else rows
    # One tracker for the whole run, not one per chunk, so the cap (`--usd-cap`, else `api_usd_cap_per_run`) caps
    # the run. A subscription run spends on the Batch API only when a usage limit falls back to it.
    spend = Spend(run_cap(cfg, args), name=run_cap_name(cfg, args))
    may_spend = route == "batch_api" or cfg.triage_fallback == "batch_api"
    say(f"discovery explore triage {run.name}: {len(rows):,} above the bar still to triage"
        + (f", this run takes {len(todo):,} (--limit)" if len(todo) < len(rows) else "")
        + ", highest score first\n"
        + start_line(cfg.triage_model, cfg.triage_effort, route, spend.cap if may_spend else None), out)
    opts = TriageOptions(route=route, head_as_item=True)
    code, stopped, gave_way = EXIT_OK, "", False
    totals = Totals(due=len(todo))
    day = datetime.now().astimezone().date()
    for chunk in chunks(todo):
        why = gate.stop()
        if why:
            stopped, gave_way = why, True
            break
        try:
            t = triage(ctx, cfg, args.run_id, opts, out, extractor, client_factory, rows=chunk, spend=spend)
        except KeyFailure as exc:
            stopped, code = str(exc), EXIT_UNREACHABLE        # the key is refused or missing: as not signed in
            break
        except ApiUnavailable as exc:
            stopped, code = str(exc), EXIT_STOP               # no `anthropic` package: a plain failure
            break
        add_totals(totals, t)
        write_note(cfg, conn, run, ctx.bar.model_version, day)
        # A chunk that stopped (a cap, a refusal walk cut short, the USD cap) ends the run, with its code when it
        # has one: the next chunk would only meet the same stop.
        if t.code != EXIT_OK or t.stopped:
            stopped, code = t.stopped or f"triage stopped (exit {t.code})", t.code
            break
        # Papers left out over the cap mean the whole run's dollar cap is spent: every later chunk would be left
        # out too. The run stops before its work is done, which is a cap stop (3), as a usage cap is.
        if t.left_out:
            stopped, code = f"the run's USD cap (${spend.cap:.2f}) is reached; {t.left_out:,} still due", EXIT_LIMIT
            break
    done = sum(totals.by_route.values())
    for line in report_lines(ctx, args.run_id, totals):
        say(line, out)
    rel = write_note(cfg, conn, run, ctx.bar.model_version, day)
    left = len(explore_rows(conn, run.name, ctx.bar.model_version, ctx.phash, ctx.skip))
    say(f"Triaged {done:,} this run; still to triage {left:,}; note {rel}", out)
    if stopped:
        alert(f"Stopped: {stopped}; run it again to go on", out)
    if route != "batch_api" and (usage := usage_line(cfg.data_dir)) is not None:
        say(usage, out)
    _end(result_line(f"explore {run.name}: triaged {done:,}, {left:,} left", cfg.data_dir, route), out)
    # Giving way to the weekly run between chunks is a clean stop too (0); any other stop without a code is 1.
    return code if code != EXIT_OK else (1 if stopped and not gave_way else 0)


def _read_only(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None or not has_tables(conn):
        say("No explore runs yet", out)
        return 0 if args.what == "list" else 2
    try:
        version = active_model(conn, cfg)
        v = version.model_version if version else None
        if args.what == "list":
            for line in list_lines(cfg, conn, v):
                say(line, out)
            return 0
        lines = show_lines(cfg, conn, note_path(cfg, args.explore_name or "")[1], args.explore_name or "", v)
        if not lines:
            alert(f"discovery explore show: no explore run named {args.explore_name!r} (`explore list`)", out)
            return 2
        for line in lines:
            say(line, out)
        return 0
    finally:
        conn.close()


def _note(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    """Rewrites the run's note from what the store holds: no network, no model. It takes the discovery lock, as
    `discovery note` does, since it records the listed papers in `shown`; a dry run reads only."""
    name, dry_run = args.explore_name, bool(getattr(args, "dry_run", False))
    day = datetime.now().astimezone().date()

    def build(conn: sqlite3.Connection) -> int:
        run = get_run(conn, name) if has_tables(conn) else None
        if run is None:
            alert(f"discovery explore note: no explore run named {name!r} (`explore list`)", out)
            return 2
        version = active_model(conn, cfg)
        rel, listed = rebuild(cfg, conn, run, version.model_version if version else None, day, dry_run)
        what = f"would write {rel}" if dry_run else f"wrote {rel}"
        _end(f"explore {run.name}: {what}, {listed:,} papers listed" + (" (dry run: nothing written)" if dry_run
                                                                          else ""), out)
        return 0

    if dry_run:
        conn = open_store_readonly(store_path(cfg.data_dir))
        if conn is None:
            alert("discovery explore note: no explore runs yet", out)
            return 2
        try:
            return build(conn)
        finally:
            conn.close()
    try:
        with locks(cfg.data_dir, (DISCOVERY,), f"discovery explore note {args.run_id}", lambda m: say(m, out)):
            conn = open_store(store_path(cfg.data_dir))
            try:
                ensure(conn)
                return build(conn)
            finally:
                conn.close()
    except LockHeld as exc:
        alert(str(exc), out)
        return EXIT_LOCK


def explore_command(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
                    factory: Optional[EmbedderFactory], budget: BudgetLine, extractor: Extractor = run_claude,
                    client_factory: Optional[Any] = None) -> int:
    if args.what in ("show", "triage", "note") and not args.explore_name:
        alert(f"discovery explore {args.what}: name the run (`explore list` shows them)", out)
        return 2
    if args.what in ("list", "show"):
        return _read_only(cfg, args, out)
    if args.what == "triage":
        return _triage(cfg, items, args, out, extractor, client_factory)
    if args.what == "note":
        return _note(cfg, args, out)
    if args.what == "migrate":
        from .migrate import migrate_command
        return migrate_command(cfg, items, args, out)
    return _start(cfg, items, args, out, factory, budget)


__all__ = ["WHATS", "default_name", "explore_command"]
