"""`zotwise discovery backfill harvest|rank|triage|notes|status`.

- `harvest --from YYYY-MM --to YYYY-MM [--feeds F,...] [--redo-month YYYY-MM]`: past months of the five feeds,
  oldest first, resumable (network, run by hand).
- `rank [--no-enrich]`: enrich and score the backfill-only candidates (OpenAlex enrichment; local with
  --no-enrich).
- `triage --route subscription|batch_api [--from M] [--to M] [--batch N] [--limit N] [--usd-cap X]
  [--fallback batch_api]`: ranked triage of a window of publication months with the stopping rule (model sessions
  or Batch API spend: run by hand).
- `notes`: backfill read verdicts into `Backfill/<hub>.md` (local; also after each triage).
- `status`: months done per feed, backfill-only candidates, scored, triaged, windows (local, read-only).

Harvest and triage take the discovery lock, rank both (it also writes the embedding cache): they write the store the weekly run writes. A held lock stops it at once.
"""

import argparse
import re
import sqlite3
from datetime import datetime, timezone
from typing import AbstractSet, Any, Callable, Dict, List, Optional, Sequence, TextIO, Tuple

from ...config import Config
from ...console import alert, say
from ...lock import BOTH, DISCOVERY, LockHeld, locks, run_locked
from ...exit_codes import EXIT_LOCK
from ...net.services import crossref_client, europepmc_client, openalex_client
from ..backlog.command import Deps, add_boxes_command, misplaced_flags, triage_source, window_lines
from ..backlog.notes import write_backlog_notes
from ..backlog.windows import BACKFILL, spend
from ..queue import cut_ids
from ..feeds import Clients
from ..lists import ListError, lists_dir, load_lists
from ..store import backfill_only, open_store, open_store_readonly, store_path
from ..backlog.rank import rank_lines
from .rank import backfill_rank
from .harvest import BackfillError, FEEDS, choose_feeds, harvest, plan_months, redo_month, report_lines

WHATS = ("harvest", "rank", "triage", "notes", "status")
_MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
Handler = Callable[[Config, Sequence[Dict[str, Any]], argparse.Namespace, Optional[TextIO], Deps], int]
BudgetLine = Callable[[], str]


def _budget_line(cfg: Config) -> str:
    from ..command import budget_line      # the weekly run's line; imported late (command imports this module)
    return budget_line(cfg)


def _harvest(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
             deps: Deps) -> int:
    name = "discovery backfill harvest"
    for flag, value in (("--from", args.date_from), ("--to", args.date_to)):
        if not value or not _MONTH.match(value):
            alert(f"{name}: {flag} YYYY-MM is required", out)
            return 2
    if args.redo_month and not _MONTH.match(args.redo_month):
        alert(f"{name}: --redo-month takes YYYY-MM", out)
        return 2
    now = datetime.now(timezone.utc)
    try:
        feeds = choose_feeds(args.feeds)
    except BackfillError as exc:
        alert(f"{name}: {exc}", out)
        return 2
    try:
        lists = load_lists(lists_dir(cfg.data_dir))
    except ListError as exc:
        alert(f"{name}: {exc}", out)
        return 1
    try:
        with locks(cfg.data_dir, (DISCOVERY,), f"{name} {args.run_id}", lambda m: say(m, out)):
            conn = open_store(store_path(cfg.data_dir))
            try:
                try:
                    months, note = plan_months(conn, args.date_from, args.date_to, now.date())
                except BackfillError as exc:
                    alert(f"{name}: {exc}", out)
                    return 2
                say(f"{name}: {months[0]} to {months[-1]}, oldest first; feeds {', '.join(feeds)}; "
                    f"by publication date", out)
                if note:
                    say(note, out)
                if args.redo_month:
                    say(f"--redo-month {args.redo_month}: {redo_month(conn, args.redo_month, feeds)} unit(s) "
                        "cleared", out)
                clients = Clients(crossref_client(cfg.crossref_mailto), openalex_client(cfg.openalex_api_key),
                                  europepmc_client())
                report = harvest(conn, clients, lists, items, months, feeds, now, set(cfg.discovery_cuts),
                                 frozenset(cfg.topic_exclude))
            finally:
                conn.close()
    except LockHeld as exc:
        alert(str(exc), out)
        return EXIT_LOCK
    for line in report_lines(report):
        say(line, out)
    say(_budget_line(cfg), out)
    return 1 if any(u.status == "error" for u in report.units) or report.stops else 0


def status_lines(cfg: Config) -> List[str]:
    """Months done per feed, then candidates and (once any) windows."""
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        return ["discovery backfill status: no store yet"]
    try:
        lines = ["discovery backfill status"]
        try:
            # Not done with an error is a failure; not done without one is a month `--redo-month` cleared.
            rows = conn.execute("SELECT feed, COUNT(*), MIN(month), MAX(month), SUM(done_at IS NULL), "
                                "SUM(done_at IS NULL AND error IS NOT NULL) FROM backfill_months "
                                "GROUP BY feed").fetchall()
        except sqlite3.OperationalError:      # a read-only store from before schema 6
            return lines + ["  harvest: not started (store before schema 6)"]
        by_feed = {r[0]: r for r in rows}
        if not rows:
            lines.append("  harvest: not started")
        for feed in FEEDS:
            r = by_feed.get(feed)
            if r is not None:
                undone, failed = int(r[4] or 0), int(r[5] or 0)
                again = f", to fetch again {undone - failed}" if undone > failed else ""
                lines.append(f"  {feed}: months done {int(r[1]) - undone} ({r[2]} to {r[3]}), failed {failed}{again}")
        lines += candidate_lines(conn)
        lines += window_lines(conn, BACKFILL, cut_ids(cfg, conn))
        total = spend(conn, BACKFILL)
        if total:
            lines.append(f"  Batch API spend, all backfill runs: ${total:.2f}")
        return lines
    finally:
        conn.close()


def candidate_counts(conn: Any, gone: AbstractSet[int] = frozenset(), in_use: bool = False,
                     version: Optional[str] = None) -> Tuple[int, int, int]:
    """(backfill-only candidates not in the library, of those scored, of those triaged). `gone` are the
    candidates the cuts that are on remove, left out of every count. With `in_use`, scored means scored under
    `version`, the bar in use (none with no bar), as discovery status counts every line; without it, under any
    version, as backfill's own status counts the windows it ranked."""
    library = {int(r[0]) for r in conn.execute("SELECT cand_id FROM candidates WHERE in_library = 1")}
    ids = backfill_only(conn) - library - set(gone)
    scored = {int(r[0]) for r in (conn.execute("SELECT DISTINCT cand_id FROM scores WHERE model_version = ?",
                                               (version,)) if in_use else
                                  conn.execute("SELECT DISTINCT cand_id FROM scores"))}
    triaged = {int(r[0]) for r in conn.execute("SELECT DISTINCT cand_id FROM triage")} if _has(conn, "triage") \
        else set()
    return len(ids), len(ids & scored), len(ids & triaged)


def candidate_lines(conn: Any) -> List[str]:
    n, scored, triaged = candidate_counts(conn)
    return [f"  candidates backfill-only {n}, scored {scored}, triaged {triaged}"]


def _has(conn: Any, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is not None


def _rank(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
          deps: Deps) -> int:
    """Enrichment (OpenAlex, within the budget; the rest waits for the next rank) and scoring; local with
    --no-enrich. Takes both locks: it writes the store and the embedding cache; the store the weekly run writes."""
    client = None if args.no_enrich else openalex_client(cfg.openalex_api_key)
    try:
        with locks(cfg.data_dir, BOTH, f"discovery backfill rank {args.run_id}", lambda m: say(m, out)):
            conn = open_store(store_path(cfg.data_dir))
            try:
                report = backfill_rank(conn, cfg, items, client, datetime.now(timezone.utc), deps.factory)
            except ValueError as exc:
                alert(f"discovery backfill rank: {exc}", out)
                return 1
            finally:
                conn.close()
    except LockHeld as exc:
        alert(str(exc), out)
        return EXIT_LOCK
    for line in rank_lines(report):
        say(line, out)
    if client is not None:
        say(_budget_line(cfg), out)
    return 0


def _triage(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
            deps: Deps) -> int:
    """The backlog's ranked triage over a backfill window (months of publication)."""
    return triage_source(cfg, items, args, out, deps, BACKFILL)


def _notes(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
           deps: Deps) -> int:
    if args.add_boxes:
        return add_boxes_command(cfg, BACKFILL, args.dry_run, out)
    conn = open_store(store_path(cfg.data_dir))
    try:
        line = write_backlog_notes(cfg, conn, datetime.now(timezone.utc), BACKFILL)
    finally:
        conn.close()
    say(line or "discovery backfill notes: nothing new to list", out)
    return 0


HANDLERS: Dict[str, Handler] = {"harvest": _harvest, "rank": _rank, "triage": _triage, "notes": _notes}


def backfill_command(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace,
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
        alert(f"discovery backfill: the actions are {', '.join(WHATS)}", out)
        return 2
    if what == "notes" and not args.dry_run:
        # The notes write the Discovery folder; harvest, rank and triage take their locks inside.
        return run_locked(cfg.data_dir, (DISCOVERY,), "discovery backfill notes",
                          lambda: handler(cfg, items, args, out, deps), lambda m: alert(m, out))
    return handler(cfg, items, args, out, deps)


__all__ = ["HANDLERS", "WHATS", "backfill_command", "status_lines"]
