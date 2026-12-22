"""`zotwise discovery backlog harvest|match|link|rank|triage|calibrate|notes|status`.

- `harvest [--max-mb N] [--redo-month YYYY-MM]`: every alert account into the raw cache, newest month first;
  read-only IMAP (network, run by hand).
- `match [--limit N]`: listings to DOIs, then OpenAlex enrichment of the matched candidates (network, run by hand).
- `link`: a run of kind `backlog` sighting every listing no weekly run sighted (local; Code may run it).
- `rank`: enrich what match did not reach and score every backlog-only candidate (Code may run it).
- `triage --route R ...`: ranked triage of a date window with the stopping rule (model sessions or Batch API
  spend: run by hand).
- `calibrate`: the calibration note, 100 candidates over the score range (local).
- `notes`: backlog read verdicts into `Backlog/<hub>.md` (local).
- `status`: harvest, match and triage progress from the store (local, read-only).

Accounts are always named by tag, never by address.
"""

import argparse
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import AbstractSet, Any, Callable, Dict, List, Optional, Sequence, TextIO

from ...config import Config
from ...console import alert, is_verbose, result, say
from ...run_lines import result_line, start_line, usage_line
from ..alerts.match import MATCHED_KINDS
from ..alerts.verify import REASONS
from ..queue import cut_ids
from ..store import alert_backlog_only, open_store, open_store_readonly, store_path
from ...net.services import crossref_client, openalex_client
from ...related.embeddings import EmbedderFactory
from .calibrate import calibrate
from .harvest import DEFAULT_MAX_MB, HarvestReport, harvest, month_table
from .match import link_lines, link_step, match_lines, match_step
from ...ingest.extract import run_claude
from ...lock import BOTH, DISCOVERY, LockHeld, locks, run_locked
from ...exit_codes import EXIT_LOCK, EXIT_STOP, EXIT_UNREACHABLE
from ..triage.apikey import KeyFailure
from ..triage.apirun import CONFIG_CAP
from ..triage.batch import ApiUnavailable
from ..triage.context import TriageError, load_context
from ..triage.subscription import TRIAGE_SKILL_DIR
from ..backlog_index import refresh_indexes
from .boxes import box_pass
from .notes import KINDS, write_backlog_notes
from .rank import rank, rank_lines
from .triage import DEFAULT_BATCH as TRIAGE_BATCH
from .triage import BACKFILL_RESULT_PREFIX, RESULT_PREFIX, BacklogOptions, Outcome, Runner
from .windows import (ALERTS, BACKFILL, DONE, OPEN, Window, WindowError, batches, find_window, normalize,
                      open_window, ranked_version, spend, unscored_split, windows)

WHATS = ("harvest", "match", "link", "rank", "triage", "calibrate", "notes", "status")
_MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


@dataclass(frozen=True)
class Deps:
    """What tests replace: the embedder, the `claude` runner and the Anthropic client factory."""

    factory: Optional[EmbedderFactory] = None
    extractor: Optional[Any] = None
    client_factory: Optional[Any] = None


Handler = Callable[[Config, Sequence[Dict[str, Any]], argparse.Namespace, Optional[TextIO], Deps], int]


def _harvest(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
             deps: Deps) -> int:
    if args.max_mb is not None and args.max_mb < 1:
        alert("discovery backlog harvest: --max-mb must be at least 1", out)
        return 2
    if args.redo_month and not _MONTH.match(args.redo_month):
        alert("discovery backlog harvest: --redo-month takes YYYY-MM", out)
        return 2
    if not (cfg.scholar_imap_user or cfg.scholar_imap_backlog_users):
        alert("discovery backlog harvest: no alert account set (scholar_imap_user, scholar_imap_backlog_users)", out)
        return 1
    max_mb = args.max_mb or DEFAULT_MAX_MB
    say(f"discovery backlog harvest: newest month first, at most {max_mb} MB this run; read-only (EXAMINE, "
        "BODY.PEEK)", out)
    conn = open_store(store_path(cfg.data_dir))
    try:
        report = harvest(conn, cfg, datetime.now(timezone.utc), max_mb, args.redo_month)
    finally:
        conn.close()
    return _harvest_lines(report, max_mb, out)


def _harvest_lines(report: HarvestReport, max_mb: int, out: Optional[TextIO]) -> int:
    code = 0
    for acct in report.accounts:
        say(acct.line(), out)
        for w in acct.warnings:
            alert(f"account {acct.tag}: {w}", out)
        if acct.stopped:
            alert(f"account {acct.tag}: {acct.stopped}", out)
            code = 1
    if report.budget_stop:
        say(f"Stopped at {max_mb} MB fetched this run (Gmail allows about 2,500 MB a day per account): run "
            "`discovery backlog harvest` again tomorrow; it resumes where it stopped", out)
    p = report.parse
    if p is not None:
        say(f"Parsed {p.parsed} ({p.listings} listings), unparsed {p.unparsed}, not an alert {p.not_alert}, "
            f"rejected {p.rejected}" + (" (" + ", ".join(f"{r} {p.rejected_by[r]}" for r in REASONS
                                                        if p.rejected_by.get(r)) + ")" if p.rejected else ""), out)
    return code


def _match(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
           deps: Deps) -> int:
    if args.limit is not None and args.limit < 1:
        alert("discovery backlog match: --limit must be at least 1", out)
        return 2
    conn = open_store(store_path(cfg.data_dir))
    try:
        step = match_step(conn, cfg, items, crossref_client(cfg.crossref_mailto), openalex_client(cfg.openalex_api_key),
                          args.limit, datetime.now(timezone.utc))
    finally:
        conn.close()
    for line in match_lines(step):
        say(line, out)
    if step.gave_way:
        # A clean stop, not a failure; the same command resumes.
        say(f"Gave way to another zotwise run waiting for the discovery lock ({step.gave_way}); progress is stored, "
            "run `discovery backlog match` again to resume.", out)
        return 0
    return 1 if step.match.stopped else 0


def _link(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
          deps: Deps) -> int:
    conn = open_store(store_path(cfg.data_dir))
    try:
        report = link_step(conn, cfg, items, datetime.now(timezone.utc))
    finally:
        conn.close()
    for line in link_lines(report):
        say(line, out)
    return 0


def _rank(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
          deps: Deps) -> int:
    client = None if args.no_enrich else openalex_client(cfg.openalex_api_key)
    conn = open_store(store_path(cfg.data_dir))
    try:
        report = rank(conn, cfg, items, client, datetime.now(timezone.utc), deps.factory)
    except ValueError as exc:
        alert(f"discovery backlog rank: {exc}", out)
        return 1
    finally:
        conn.close()
    for line in rank_lines(report):
        say(line, out)
    return 0


def _error_line(source: str, route: Optional[str]) -> str:
    prefix = BACKFILL_RESULT_PREFIX if source == BACKFILL else RESULT_PREFIX
    return prefix + json.dumps({"window_id": None, "route": route, "triaged": 0, "usd_spent": 0.0,
                                "queue_left": None, "window_status": None, "exit_reason": "error"}, sort_keys=True)


def _triage(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
            deps: Deps) -> int:
    return triage_source(cfg, items, args, out, deps, ALERTS)


def triage_source(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
                  deps: Deps, source: str) -> int:
    """`backlog triage` (source `alerts`) or `backfill triage`: one window under the discovery lock; always ends with
    the machine-readable result line."""
    name = f"discovery {'backfill' if source == BACKFILL else 'backlog'} triage"
    bad = _triage_args(cfg, args, source)
    if bad:
        alert(f"{name}: {bad}", out)
        say(_error_line(source, args.route), out)
        return 2
    opts = BacklogOptions(args.route, args.batch or TRIAGE_BATCH, args.limit,
                          cfg.api_usd_cap_per_run if args.usd_cap is None else args.usd_cap, args.fallback == "batch_api",
                          cap_name=CONFIG_CAP if args.usd_cap is None else "--usd-cap")

    def body() -> int:
        conn = open_store(store_path(cfg.data_dir))
        try:
            return _triage_window(cfg, conn, items, args, opts, out, deps, source)
        finally:
            conn.close()

    try:
        with locks(cfg.data_dir, (DISCOVERY,), f"{name} {args.run_id}", lambda m: say(m, out)):
            return body()
    except LockHeld as exc:
        alert(str(exc), out)
        say(_error_line(source, args.route), out)
        return EXIT_LOCK


def _triage_args(cfg: Config, args: argparse.Namespace, source: str = ALERTS) -> str:
    if args.route not in ("subscription", "batch_api"):
        return "--route subscription or --route batch_api is required (no default)"
    if (args.batch is not None and args.batch < 1) or (args.limit is not None and args.limit < 1):
        return "--batch and --limit must be at least 1"
    if args.usd_cap is not None and args.usd_cap < 0:
        return "--usd-cap must be 0 or more"
    if args.fallback and args.route != "subscription":
        return "--fallback batch_api applies to --route subscription only"
    if source == BACKFILL and any(v and not _MONTH.match(v) for v in (args.date_from, args.date_to)):
        return "--from and --to take months of publication, YYYY-MM"
    try:
        normalize(args.date_from, args.date_to)
    except WindowError as exc:
        return str(exc)
    return ""


def _triage_window(cfg: Config, conn: Any, items: Sequence[Dict[str, Any]], args: argparse.Namespace,
                   opts: BacklogOptions, out: Optional[TextIO], deps: Deps, source: str = ALERTS) -> int:
    now = datetime.now(timezone.utc)
    lo, hi = normalize(args.date_from, args.date_to)
    # The context first: a run that cannot start leaves no new window behind. Membership, and so the version
    # the window was ranked under, needs only its dates and source, not its row.
    known = find_window(conn, lo, hi, source)
    cuts = cut_ids(cfg, conn)
    try:
        # The version the window was ranked under, so a cold refit since does not leave it with nothing scored.
        ctx = load_context(cfg, conn, items, TRIAGE_SKILL_DIR,
                           version=ranked_version(conn, known or Window(0, lo, hi, OPEN, source=source), cuts))
    except TriageError as exc:
        alert(str(exc), out)
        say(Outcome(known, opts.route, exit_reason="error", code=1).result_line() if known is not None
            else _error_line(source, opts.route), out)
        return 1
    w = open_window(conn, lo, hi, now, source)
    say(f"discovery {w.command} triage: window {w.label} ({w.status})"
        + (" with --fallback batch_api" if opts.fallback else "") + f", batches of {opts.batch}"
        + (f", at most {opts.limit} this run" if opts.limit else "") + "\n"
        + start_line(cfg.triage_model, cfg.triage_effort, opts.route,
                     opts.usd_cap if opts.route == "batch_api" or opts.fallback else None), out)
    runner = Runner(ctx, cfg, w, opts, args.run_id, out, deps.extractor or run_claude, deps.client_factory)
    try:
        outcome = runner.run()
    except (ApiUnavailable, KeyFailure) as exc:
        alert(str(exc), out)
        outcome = runner.o
        # A refused or missing key is as not signed in (2); no `anthropic` package is a plain failure (1).
        outcome.exit_reason = "error"
        outcome.code = EXIT_UNREACHABLE if isinstance(exc, KeyFailure) else EXIT_STOP
    for line in totals_lines(conn, w, outcome):
        say(line, out)
    notes = write_backlog_notes(cfg, conn, now, source, cuts)
    if notes:
        say(notes, out)
    if opts.route != "batch_api" and (usage := usage_line(cfg.data_dir)) is not None:
        say(usage, out)
    # The result line for scripts/auto_usage.py, read from the run log whatever the terminal shows.
    say(outcome.result_line(), out)
    result(result_line(f"triaged {outcome.triaged}, ${outcome.usd:.2f}; {outcome.exit_reason}"
                       + (f"; {outcome.could_not_score} could not be scored" if outcome.could_not_score else ""),
                       cfg.data_dir, opts.route), out)
    return outcome.code


def totals_lines(conn: Any, w: Any, o: Outcome) -> List[str]:
    all_usd = spend(conn, w.source)
    mine = batches(conn, w.window_id)
    close = sum(int(r["close"] or 0) for r in mine)
    adjacent = sum(int(r["adjacent"] or 0) for r in mine)
    # `close` holds read verdicts; `adjacent` only batches judged before paper-triage 0.3.0.
    lines = [f"This run: triaged {o.triaged}, ${o.usd:.2f}; window {w.label}: {len(mine)} batches, read {close}"
             + (f", adjacent {adjacent}" if adjacent else "") + f"; queue left {o.queue_left}"
             + waiting_text(w, o.waiting_rerank)
             + (f"; {o.could_not_score} could not be scored (never triaged)" if o.could_not_score else "")
             + f"; status {w.status}; all {w.command} runs ${all_usd:.2f}"]
    if w.stop_score is not None:
        lines.append(f"  stop point score {w.stop_score:.3f}; recall estimates "
                     + (", ".join(f"{r:.3f}" for r in w.recall) or "none yet"))
    return lines


def _calibrate(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
               deps: Deps) -> int:
    conn = open_store(store_path(cfg.data_dir))
    try:
        res = calibrate(conn, cfg, datetime.now(timezone.utc))
    finally:
        conn.close()
    if res.path is None:
        alert(f"discovery backlog calibrate: {res.message}", out)
        return 1
    say(f"discovery backlog calibrate: {res.count} candidates" + (" drawn now" if res.drawn_now else "")
        + f"; note {res.path.name} in {res.path.parent}" + (f" ({res.message})" if res.message else ""), out)
    return 0


def _notes(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
           deps: Deps) -> int:
    if args.add_boxes:
        return add_boxes_command(cfg, ALERTS, args.dry_run, out)
    conn = open_store(store_path(cfg.data_dir))
    try:
        line = write_backlog_notes(cfg, conn, datetime.now(timezone.utc))
    finally:
        conn.close()
    say(line or "discovery backlog notes: nothing new to list", out)
    return 0


def add_boxes_command(cfg: Config, source: str, dry_run: bool, out: Optional[TextIO]) -> int:
    """`backlog notes --add-boxes [--dry-run]`, and backfill's: the one-time pass, then the index. The dry run opens
    the store read-only and writes nothing."""
    now = datetime.now(timezone.utc)
    conn = open_store_readonly(store_path(cfg.data_dir)) if dry_run else open_store(store_path(cfg.data_dir))
    try:
        for line in box_pass(cfg, conn, source, now, dry_run).lines():
            say(line, out)
        if not dry_run and conn is not None:
            refresh_indexes(cfg, conn, now, (KINDS[source].folder,))
    finally:
        if conn is not None:
            conn.close()
    return 0


def misplaced_flags(args: argparse.Namespace) -> Optional[str]:
    """Why `--add-boxes` or `--dry-run` cannot go with this action, or None: only the box pass has a dry run, and an
    action must never do the real thing because it ignored the flag."""
    if args.add_boxes and args.what != "notes":
        return f"discovery {args.action} {args.what}: --add-boxes goes with notes"
    if args.dry_run and not args.add_boxes:
        return f"discovery {args.action} {args.what}: --dry-run goes with notes --add-boxes"
    return None


def status_lines(cfg: Config) -> List[str]:
    """`backlog status`: harvest months, match progress, then (once built) windows, batches and spend."""
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        return ["discovery backlog status: no store yet"]
    try:
        lines = ["discovery backlog status"]
        lines += month_table(conn, is_verbose()) or ["  harvest: not started"]
        lines += _extra_status(conn, cut_ids(cfg, conn))
        return lines
    finally:
        conn.close()


def _extra_status(conn: Any, skip: AbstractSet[int] = frozenset()) -> List[str]:
    """Match progress, backlog candidates, then rank and window lines (`skip`: the cuts that are on)."""
    m = conn.execute("SELECT COUNT(*), SUM(l.match IS NULL), SUM(l.match IN (?, ?, ?, ?)), "
                     "SUM(l.match = 'unmatched'), SUM(l.match = 'ignored') FROM alert_listings l "
                     "JOIN alert_messages a USING (msg_uid) WHERE a.status = 'parsed'", MATCHED_KINDS).fetchone()
    runs = conn.execute("SELECT COUNT(*) FROM runs WHERE kind = 'backlog'").fetchone()[0]
    lines = [f"  match: listings {m[0]}, matched {int(m[2] or 0)}, unmatched {int(m[3] or 0)}, ignored "
             f"{int(m[4] or 0)}, still to match {int(m[1] or 0)}",
             f"  link: {runs} backlog run(s); backlog-only candidates {len(alert_backlog_only(conn))}"]
    total = spend(conn, ALERTS)
    lines += window_lines(conn, ALERTS, skip)
    if total:
        lines.append(f"  Batch API spend, all backlog runs: ${total:.2f}")
    return lines


def waiting_text(w: Window, waiting: int) -> str:
    """The waiting count for a window's lines, on every window. An open window names the rank that scores them;
    a done window is never triaged again and no rank reopens it, so it names none."""
    if not waiting:
        return ""
    if w.status == DONE:
        return f"; {waiting} waiting for a re-rank (the window is done: never triaged)"
    return f"; {waiting} waiting for a re-rank (`zotwise discovery {w.command} rank`)"


def window_lines(conn: Any, source: str, skip: AbstractSet[int] = frozenset()) -> List[str]:
    """One line per window of this source: status, batches, verdicts, spend, stop point, recall, the members
    waiting for a re-rank (scored only under another version than the window's, or not yet) and those a rank tried
    and could not score (`skip`: the cuts that are on)."""
    lines: List[str] = []
    for w in windows(conn, source):
        mine = batches(conn, w.window_id)
        waiting, unscored = unscored_split(conn, w, ranked_version(conn, w, skip), skip)
        lines.append(f"  window {w.window_id} {w.label}: {w.status}; batches {len(mine)}, triaged "
                     f"{sum(int(r['close'] or 0) + int(r['adjacent'] or 0) + int(r['not_'] or 0) for r in mine)}, "
                     f"read {sum(int(r['close'] or 0) for r in mine)}"
                     + (f", adjacent {adj}" if (adj := sum(int(r['adjacent'] or 0) for r in mine)) else "")
                     + f", ${sum(float(r['usd'] or 0) for r in mine):.2f}"
                     + (f"; stop point {w.stop_score:.3f}" if w.stop_score is not None else "")
                     + (f"; recall {', '.join(f'{r:.3f}' for r in w.recall)}" if w.recall else "")
                     + waiting_text(w, waiting)
                     + (f"; {unscored} could not be scored" if unscored else ""))
    return lines


HANDLERS: Dict[str, Handler] = {"harvest": _harvest, "match": _match, "link": _link, "rank": _rank,
                                "triage": _triage, "calibrate": _calibrate, "notes": _notes}


def backlog_command(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace,
                    out: Optional[TextIO], deps: Deps = Deps()) -> int:
    what = args.what
    if (wrong := misplaced_flags(args)) is not None:
        alert(wrong, out)
        return 2
    if what == "status":
        for line in status_lines(cfg):
            say(line, out)
        return 0
    handler = HANDLERS.get(what or "")
    if handler is None:
        alert(f"discovery backlog: the actions are {', '.join(WHATS)}", out)
        return 2
    domains = UNLOCKED_WRITERS.get(what or "")
    if domains is None or args.dry_run:
        return handler(cfg, items, args, out, deps)
    # The writers lock what they write; triage takes its own locks inside.
    return run_locked(cfg.data_dir, domains, f"discovery backlog {what}", lambda: handler(cfg, items, args, out, deps),
                      lambda m: alert(m, out))


# Which locks the backlog actions take here. `rank` writes the embedding cache (library) too.
UNLOCKED_WRITERS = {"harvest": (DISCOVERY,), "match": (DISCOVERY,), "link": (DISCOVERY,), "calibrate": (DISCOVERY,),
                    "notes": (DISCOVERY,), "rank": BOTH}


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--max-mb", type=int, help=f"backlog harvest: stop after this many MB [{DEFAULT_MAX_MB}]")
    parser.add_argument("--add-boxes", action="store_true",
                        help="backlog or backfill notes: give the papers already listed a tick box, once; the notes "
                             "are copied first (with --dry-run: the counts per note, nothing written)")
    parser.add_argument("--redo-month", help="backlog or backfill harvest: fetch this month (YYYY-MM) again")
    parser.add_argument("--from", dest="date_from", help="backlog triage: first alert date, YYYY-MM or YYYY-MM-DD; "
                                                         "backfill: first month, YYYY-MM")
    parser.add_argument("--to", dest="date_to", help="backlog triage: last alert date, YYYY-MM or YYYY-MM-DD; "
                                                     "backfill: last month, YYYY-MM")
    parser.add_argument("--usd-cap", type=float, help="backlog, backfill or explore triage: Batch API spend at "
                                                       "most this "
                                                       "run; it is this run's own cap and may be higher than "
                                                       "api_usd_cap_per_run [api_usd_cap_per_run]")
    parser.add_argument("--fallback", choices=("batch_api",), help="backlog or backfill triage: a subscription "
                                                                   "usage limit sends the rest to the Batch API")


__all__ = ["Deps", "HANDLERS", "WHATS", "add_arguments", "add_boxes_command", "backlog_command", "misplaced_flags", "status_lines", "triage_source",
           "window_lines"]
