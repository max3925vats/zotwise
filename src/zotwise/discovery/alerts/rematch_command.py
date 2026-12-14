"""`zotwise discovery alerts rematch|review-sheet`: the rematch's handlers, apart from the other alert actions.

- `rematch [--limit N]`: a pass into the rematch cache (network; rematch.py); when the pass is complete it writes
  `rematch_report.md` and the review sheet.
- `rematch --status`: how far the pass is, read-only.
- `rematch --redo arxiv|errors`: the cached listings that step took part in removed, so the next pass asks again.
- `rematch --override FILE`: the cached result of the listings a reviewer judged, set from a CSV.
- `rematch --apply [--partial]`: the cache applied to the listings (local).
- `review-sheet [--sample N]`: `alert_resolve_review.xlsx` from the cache, read-only (review.py).
"""

import argparse
import csv
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, TextIO

from ...config import Config
from ...console import alert, is_verbose, say
from ...net.services import crossref_client, openalex_client
from ..store import open_store, open_store_readonly, store_path
from .confidence import tiers_text
from .match import TitleRule
from .matching import KINDS, MatchReport, build_resolver, more_clients
from .rematch import (DONE, GAVE_WAY, INCOMPLETE, OVERRIDE_COLUMNS, STOPPED, apply as apply_cache,
                      counts as resolve_counts, forget, override, progress_line, run_pass)
from .review import write_report, write_sheet


def kinds_text(report: MatchReport) -> str:
    """The match kinds and their counts, in the resolver's order, then the matches per confidence tier."""
    return ", ".join(f"{k} {getattr(report, k)}" for k in KINDS) + "; " + tiers_text(report.tiers)


def _inventory(cfg: Config) -> Optional[List[Dict[str, object]]]:
    """The Zotero snapshot's items (`zotwise zotero inventory`), for marking what the library holds."""
    try:
        items = json.loads((cfg.zotero_out_dir / "inventory.json").read_text(encoding="utf-8"))["items"]
    except (OSError, KeyError, json.JSONDecodeError):
        return None
    return items if isinstance(items, list) else None


def rematch_status(cfg: Config, out: Optional[TextIO]) -> int:
    """Read-only: how far the pass is, the arXiv part's time, and the rate of the passes so far."""
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        alert("discovery alerts rematch: no discovery store yet", out)
        return 1
    arxiv_sql = ("SELECT COUNT(*) FROM alert_listings l {join} WHERE (l.resolved_url LIKE '%arxiv.org/%' "
                 "OR l.resolved_url LIKE '%arXiv%')")
    try:
        try:
            done, total = resolve_counts(conn)
            runs = conn.execute("SELECT started, ended, listings FROM alert_resolve_runs").fetchall()
            arxiv = int(conn.execute(arxiv_sql.format(
                join="LEFT JOIN alert_resolve r USING (msg_uid, idx)") + " AND r.msg_uid IS NULL").fetchone()[0])
        except sqlite3.OperationalError:
            # A store from before the rematch cache (the first write adds it): nothing resolved yet.
            total = int(conn.execute("SELECT COUNT(*) FROM alert_listings").fetchone()[0])
            done, runs = 0, []
            arxiv = int(conn.execute(arxiv_sql.format(join="")).fetchone()[0])
    finally:
        conn.close()
    seconds = sum((datetime.fromisoformat(r["ended"]) - datetime.fromisoformat(r["started"])).total_seconds()
                  for r in runs if r["ended"])
    asked = sum(int(r["listings"] or 0) for r in runs)
    say(progress_line(done, total, asked, seconds) + f"; passes {len(runs)}", out)
    # arXiv asks for one request every 3 seconds; its IDs go 50 to a request.
    say(f"  arXiv links still to resolve: {arxiv:,}, about {-(-arxiv // 50) * 3 / 60:.0f} min of arXiv requests", out)
    if not runs:
        say("  no pass yet: a trial (--limit 300) gives the rate for the whole pass", out)
    return 0


def rematch(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    if getattr(args, "apply", False):
        return _rematch_apply(cfg, args, out)
    sheet = getattr(args, "override", None)
    if sheet:
        return _rematch_override(cfg, Path(sheet), out)
    step = getattr(args, "redo", None)
    if step:
        conn = open_store(store_path(cfg.data_dir))
        try:
            n = forget(conn, step)
        finally:
            conn.close()
        say(f"discovery alerts rematch --redo {step}: {n:,} cached listings removed; the next pass resolves them "
            "again", out)
        return 0
    conn = open_store(store_path(cfg.data_dir))
    try:
        result = run_pass(conn, crossref_client(cfg.crossref_mailto), openalex_client(cfg.openalex_api_key),
                          TitleRule.from_config(cfg), more_clients(cfg.alert_page_hosts, cfg.arxiv_mailto), cfg.data_dir, args.limit,
                          lambda line: say(line, out))
        r = result.report
        say(f"discovery alerts rematch: {r.listings:,} listings this pass in {result.seconds / 60:.1f} min: "
            f"{kinds_text(r)}, title copied {r.copied}, preprints swapped {r.swapped}; requests "
            + ", ".join(f"{k} {v}" for k, v in sorted(r.services.items())), out)
        say("  time waiting per service: " + ", ".join(f"{k} {v / 60:.1f} min" for k, v in sorted(r.seconds.items())),
            out)
        say(progress_line(result.done, result.total, r.resolved, result.seconds), out)
        if result.outcome == DONE:
            report = write_report(conn, cfg.data_dir)
            sheet, rows = write_sheet(conn, cfg.data_dir)
            say(f"The pass is complete: {report} and {sheet} ({rows:,} titles) written; review them, then "
                "`zotwise discovery alerts rematch --apply`", out)
    finally:
        conn.close()
    if result.outcome == STOPPED:
        alert(f"Stopped: {result.report.stopped}; run again to carry on", out)
        return 1
    if result.outcome == INCOMPLETE:
        alert("Some listings were left for the next pass (a service did not answer); run again to carry on", out)
        return 1
    if result.outcome == GAVE_WAY:
        # Giving way to a scheduled run is not a failure: 0, as in every command. scripts/rematch_run.sh tells it
        # from a complete pass by this line.
        alert("Gave way to a scheduled run waiting for the discovery lock; run again to carry on", out)
        return 0
    return 0


def _rematch_override(cfg: Config, path: Path, out: Optional[TextIO]) -> int:
    name = "discovery alerts rematch --override"
    try:
        with path.open(newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            missing = [c for c in OVERRIDE_COLUMNS if c not in (reader.fieldnames or [])]
            rows = list(reader)
    except OSError as exc:
        alert(f"{name}: cannot read {path}: {exc}", out)
        return 2
    if missing:
        alert(f"{name}: {path} has no column {', '.join(missing)}; it needs {', '.join(OVERRIDE_COLUMNS)}", out)
        return 2
    resolver = build_resolver(crossref_client(cfg.crossref_mailto), openalex_client(cfg.openalex_api_key),
                              TitleRule.from_config(cfg), more_clients(cfg.alert_page_hosts, cfg.arxiv_mailto))
    conn = open_store(store_path(cfg.data_dir))
    try:
        report = override(conn, rows, resolver, lambda: datetime.now(timezone.utc))
        sheet, n = write_sheet(conn, cfg.data_dir)
        written = write_report(conn, cfg.data_dir)
    finally:
        conn.close()
    say(f"{name}: {len(rows):,} rows; listings set: "
        + (", ".join(f"{k} {v:,}" for k, v in sorted(report.set.items())) or "none")
        + f"; {written} and {sheet} ({n:,} titles) written again", out)
    for line in report.problems:
        alert(f"  {line}", out)
    return 1 if report.problems else 0


def _rematch_apply(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    items = _inventory(cfg)
    if items is None:
        alert("discovery alerts rematch --apply: the Zotero snapshot is unreadable; run `zotwise zotero inventory` "
              "first", out)
        return 1
    conn = open_store(store_path(cfg.data_dir))
    try:
        report = apply_cache(conn, items, datetime.now(timezone.utc), getattr(args, "partial", False))
    finally:
        conn.close()
    if report.refused:
        alert(f"discovery alerts rematch --apply: nothing applied: {report.refused}", out)
        return 2
    say(f"discovery alerts rematch --apply: listings updated {report.updated:,}, sightings moved {report.moved:,}, "
        f"sightings dropped {report.dropped:,}, candidates deleted {len(report.deleted):,}, kept with no sighting "
        f"(triaged, shown or labelled) {len(report.kept):,}, listings linked {report.linked:,}", out)
    if report.merges:
        say("  preprints merged into their published version: "
            + ", ".join(f"{k} {v}" for k, v in sorted(report.merges.items())), out)
    if report.kept:
        say("  kept: " + (", ".join(str(c) for c in report.kept) if is_verbose() else
                          f"{len(report.kept)} candidate ids (listed with --verbose)"), out)
    return 0


def review_sheet(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        alert("discovery alerts review-sheet: no discovery store yet", out)
        return 1
    # `--sample` is shared with triage-trial, where it names a sample; here it is a number of listings.
    raw = str(getattr(args, "sample", "") or "")
    sample = int(raw) if raw.isdigit() else None
    try:
        path, rows = write_sheet(conn, cfg.data_dir, sample)
    except sqlite3.OperationalError:
        alert("discovery alerts review-sheet: no rematch cache yet; run `discovery alerts rematch` first", out)
        return 1
    finally:
        conn.close()
    say(f"discovery alerts review-sheet: {rows:,} titles written to {path}", out)
    return 0


__all__ = ["kinds_text", "rematch", "rematch_status", "review_sheet"]
