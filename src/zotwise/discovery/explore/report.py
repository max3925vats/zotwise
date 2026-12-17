"""`explore list` and `explore show NAME`: what each run holds, read only.

Per seed: DOI, title, collections, whether it is a Reference paper or a classic, the papers it brought, and of
those how many are above the bar in use, triaged and read. A seed that could not seed is listed with its reason.
"""

import json
import sqlite3
from typing import Dict, List, Optional

from ...config import Config
from ..labels import READ_LIKE_SQL
from .note import _counts, note_path
from .tables import ExploreRun, all_runs, get_run
from ..cuts import Removal
from .triage import still_to_triage, triage_skip


def _per_seed(conn: sqlite3.Connection, name: str, version: Optional[str]) -> Dict[str, Dict[str, int]]:
    rows = conn.execute(
        "SELECT p.seed_doi, COUNT(DISTINCT p.cand_id) AS n, "
        "COUNT(DISTINCT CASE WHEN s.above_bar = 1 THEN p.cand_id END) AS above, "
        "COUNT(DISTINCT t.cand_id) AS triaged, "
        f"COUNT(DISTINCT CASE WHEN t.verdict IN {READ_LIKE_SQL} THEN t.cand_id END) AS read "
        "FROM explore_papers p LEFT JOIN scores s ON s.cand_id = p.cand_id AND s.model_version = ? "
        "LEFT JOIN triage t ON t.cand_id = p.cand_id WHERE p.name = ? AND p.dropped IS NULL GROUP BY p.seed_doi",
        (version, name)).fetchall()
    return {str(r["seed_doi"]): {"n": r["n"], "above": r["above"], "triaged": r["triaged"], "read": r["read"]}
            for r in rows}


# "Still to triage" everywhere is what `explore triage` would take now (the run's note counts it the same way): a
# paper above the bar that is in the library, cut, in a batch still out or failed twice is not waiting.

def run_line(cfg: Config, conn: sqlite3.Connection, run: ExploreRun, version: Optional[str]) -> str:
    c = _counts(conn, run.name, version)
    left = still_to_triage(cfg, conn, run.name, version)
    return (f"{run.name}: {run.target_words}; {run.created_at[:10]}; papers {c['papers']:,}, above the bar "
            f"{c['above']:,}, triaged {c['triaged']:,}, read {c['read']:,}, still to triage {left:,}")


def list_lines(cfg: Config, conn: sqlite3.Connection, version: Optional[str]) -> List[str]:
    runs = all_runs(conn)
    if not runs:
        return ["No explore runs yet: `zotwise discovery explore --collection NAME --estimate` to start one"]
    return [f"Explore runs ({len(runs)}):"] + [f"  {run_line(cfg, conn, r, version)}" for r in runs]


def runs_summary(cfg: Config, conn: sqlite3.Connection, version: Optional[str],
                 removal: Optional[Removal] = None) -> List[Dict[str, object]]:
    """Each run's counts and note, for the control status (the app lists them). The cut set is worked out once
    for every run, or taken from `removal` when the screen already has it."""
    out: List[Dict[str, object]] = []
    runs = all_runs(conn)
    skip = triage_skip(cfg, conn, removal) if runs and version is not None else None
    for run in runs:
        c = _counts(conn, run.name, version)
        out.append({"name": run.name, "target": run.target_words, "created": run.created_at[:10],
                    "papers": c["papers"], "above_bar": c["above"], "triaged": c["triaged"], "read": c["read"],
                    "to_triage": still_to_triage(cfg, conn, run.name, version, skip), "note": run.note_file})
    return out


def waiting_line(cfg: Config, conn: sqlite3.Connection, version: Optional[str],
                 removal: Optional[Removal] = None) -> Optional[str]:
    """For `discovery status`: explore runs with papers still to triage. The cut set is worked out once for every
    run, or taken from `removal` when the screen already has it."""
    waiting = []
    runs = all_runs(conn)
    skip = triage_skip(cfg, conn, removal) if runs and version is not None else None
    for run in runs:
        left = still_to_triage(cfg, conn, run.name, version, skip)
        if left:
            waiting.append(f"{run.name} ({left:,})")
    return ("Explore runs waiting for triage: " + ", ".join(waiting)) if waiting else None


def show_lines(cfg: Config, conn: sqlite3.Connection, cfg_note: str, name: str, version: Optional[str]) -> List[str]:
    run = get_run(conn, name)
    if run is None:
        return []
    lines = [run_line(cfg, conn, run, version), f"  note: {cfg_note}"]
    if run.options:
        lines.append("  options: " + ", ".join(f"{k} {v}" for k, v in sorted(run.options.items())))
    per = _per_seed(conn, name, version)
    seeds = conn.execute("SELECT * FROM explore_seeds WHERE name = ? ORDER BY skipped IS NOT NULL, pulled DESC, doi",
                         (name,)).fetchall()
    lines.append(f"  seeds ({sum(1 for s in seeds if s['skipped'] is None)}): pulled, above the bar, triaged, read")
    for s in seeds:
        flags = [f for f, on in (("Reference", s["reference"]), ("classic", s["classic"])) if on]
        cols = json.loads(s["collections"] or "[]")
        title = (s["title"] or "")[:80]
        if s["skipped"] is not None:
            lines.append(f"    skipped ({s['skipped']}): {title} {s['doi'] or ''}".rstrip())
            continue
        n = per.get(s["doi"], {"n": 0, "above": 0, "triaged": 0, "read": 0})
        lines.append(f"    {n['n']:>5} {n['above']:>5} {n['triaged']:>5} {n['read']:>5}  {title} ({s['doi']})"
                     + (f" [{', '.join(flags)}]" if flags else "") + (f"; {', '.join(cols)}" if cols else ""))
    return lines


__all__ = ["list_lines", "note_path", "run_line", "runs_summary", "show_lines", "waiting_line"]
