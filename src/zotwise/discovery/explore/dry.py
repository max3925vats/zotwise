"""`discovery explore -n` and `discovery explore triage NAME -n`: what a real run would do, from the store opened
read-only, with nothing sent and nothing written but the run log.

A dry run takes no lock: it only reads, and SQLite lets a reader in while a writer works. It creates no table
either, so a store from before explore's tables reads as one with no explore run yet.

The start's dry run cannot count citers, since a count is an OpenAlex request; it says which seeds a real run
would ask about and bounds the similar papers as the estimate does. The triage's dry run reads what is due the
way the real run does (bar in use, prompt, cuts, papers still out in a batch) without building the examples a
session needs, which only a real run pays for.
"""

import argparse
import sqlite3
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Sequence, Set, TextIO

from ...config import Config
from ...console import alert, cut, result, say
from ...experiment.plan import skill_hash
from ...run_lines import start_line
from ..bars import active_model
from ..cuts import alerts_feed_on, excluded
from ..store import open_store_readonly, store_path
from ..triage.inputs import load_hubs, prompt_hash
from ..triage.store import in_pending
from ..triage.subscription import TRIAGE_SKILL_DIR, skill_missing, skill_version
from .estimate import SIMILAR_MAX, Estimate, Options, SeedCount, store_share, window_start
from .seeds import SeedSet
from .tables import CITERS, SIMILAR, asked_through, get_run, has_tables
from .triage import CHUNK, Gate, explore_rows

BATCH_API = "batch_api"
NO_STORE = "no discovery store yet; a real run would create it, a dry run creates nothing"


def _end(text: str, out: Optional[TextIO]) -> None:
    say(text, out)
    result(text, out)


def open_readonly(cfg: Config, command: str, out: Optional[TextIO]) -> Optional[sqlite3.Connection]:
    """The store read-only, or None with one line when there is none (a dry run never creates it)."""
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        alert(f"{command}: {NO_STORE}", out)
    return conn


def _known_ids(conn: sqlite3.Connection, dois: Sequence[str]) -> Dict[str, str]:
    """Seed DOI -> OpenAlex ID, only those the store already holds: looking the others up is a request."""
    if not dois:
        return {}
    try:
        rows = conn.execute(f"SELECT doi, openalex_id FROM library_topics WHERE openalex_id IS NOT NULL AND doi IN "
                            f"({', '.join('?' * len(dois))})", list(dois)).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {str(r[0]): str(r[1]) for r in rows}


def offline_estimate(conn: sqlite3.Connection, seed_set: SeedSet, opts: Options, now: datetime,
                     version: Optional[str]) -> Estimate:
    """The estimate without its counts: each seed's window from the store, citers left uncounted (None)."""
    today = now.date()
    start = window_start(today, opts.years)
    asked = has_tables(conn)
    ids = _known_ids(conn, [s.doi for s in seed_set.seeds])
    est = Estimate(seed_set, opts, share=store_share(conn, version), today=today)
    for seed in seed_set.seeds:
        est.counts.append(SeedCount(seed, ids.get(seed.doi), _from(conn, seed.doi, CITERS, start, asked),
                                    _from(conn, seed.doi, SIMILAR, start, asked)))
    return est


def _from(conn: sqlite3.Connection, doi: str, source: str, start: date, asked: bool) -> date:
    """Where a seed's pull would start for one source: the window start, or the day an earlier run reached."""
    through = asked_through(conn, doi, source) if asked else None
    return start if through is None else max(start, date.fromisoformat(through))


def start_lines(est: Estimate, name: str, continues: bool, estimate_only: bool, max_papers: int) -> List[str]:
    """What a real `discovery explore` would ask and pull, for a dry run."""
    o, today = est.opts, est.today
    out = [f"Explore dry run: {est.seed_set.target_words}; {len(est.counts)} seeds, {len(est.seed_set.skipped)} "
           f"items skipped; citers from the last {o.years} year{'s' if o.years != 1 else ''}"
           + ("; the named collection is a Reference collection, so its papers seed on purpose"
              if est.seed_set.reference_named else ""),
           f"Run name: {name}" + (" (continues where it stopped)" if continues else "")]
    no_id = [c for c in est.counts if c.openalex_id is None]
    if no_id:
        out.append(f"{len(no_id)} seeds without a known OpenAlex ID: a real run looks them up first")
    if o.no_citers:
        out.append("Citers: not pulled (--no-citers)")
    else:
        due = sum(1 for c in est.counts if c.citers_from < today)
        out.append(f"Citers (OpenAlex): not counted, a count is a request; a real run asks the count for {due} "
                   f"seeds, then skips the citers of any seed over {o.classics_line:,}"
                   + (" unless --all-citers" if not o.all_citers else " (--all-citers pulls them too)"))
    asked = sum(1 for c in est.counts if c.similar_from < today)
    out.append(f"Similar (Semantic Scholar and PubMed): up to {SIMILAR_MAX} a seed, at most {est.similar_bound:,} "
               f"from {asked} seeds")
    if est.share is not None:
        out.append(f"About {est.share:.0%} of such papers in the store were above the bar")
    out.append("Seeds:")
    out += cut([f"  {c.seed.doi}  {c.seed.title[:90]}" for c in est.counts])
    if est.seed_set.skipped:
        out.append("Skipped items:")
        out += cut([f"  {s.skipped}: {s.title[:90] or s.item_key}" for s in est.seed_set.skipped])
    out.append("A real run would print the estimate and stop (--estimate)" if estimate_only else
               f"A real run would print the estimate, then pull and score unless it is over explore_max_papers "
               f"({max_papers:,}) without --yes, then write the note")
    return out


def dry_start(cfg: Config, args: argparse.Namespace, seed_set: SeedSet, opts: Options, now: datetime,
              out: Optional[TextIO]) -> int:
    from .command import default_name      # imported late: command imports this module
    conn = open_readonly(cfg, "discovery explore", out)
    if conn is None:
        return 1
    try:
        existing = get_run(conn, args.explore_run_name) if args.explore_run_name else None
        if existing is not None and existing.target != seed_set.target:
            alert(f"discovery explore: a run named {args.explore_run_name!r} exists for the {existing.target_words}; "
                  "pick another name", out)
            return 2
        name = args.explore_run_name or default_name(seed_set, now.date().isoformat(),
                                                     lambda n: get_run(conn, n) is not None)
        version = active_model(conn, cfg)
        est = offline_estimate(conn, seed_set, opts, now, version.model_version if version else None)
    finally:
        conn.close()
    for line in start_lines(est, name, existing is not None, bool(args.estimate), cfg.explore_max_papers):
        say(line, out)
    _end("dry run: nothing sent, nothing pulled, nothing written", out)
    return 0


def _skip(cfg: Config, conn: sqlite3.Connection) -> Set[int]:
    """What triage leaves out: the cuts that are on, and papers still out in a batch or an unsettled intent."""
    removal = excluded(conn, cfg.data_dir, set(cfg.discovery_cuts), frozenset(cfg.topic_exclude), alerts_feed_on(cfg))
    try:
        pending = in_pending(conn, "triage")
    except sqlite3.OperationalError:
        pending = set()         # a store from before the batch tables: nothing is out
    return set(removal.union(cfg.discovery_cuts)) | pending


def _due(cfg: Config, conn: sqlite3.Connection, name: str) -> Any:
    """(rows still to triage, or a reason a real run would stop)."""
    missing = skill_missing(TRIAGE_SKILL_DIR)
    if missing:
        return missing
    bar = active_model(conn, cfg)
    if bar is None:
        return "no bar yet: run `zotwise discovery score` first"
    if not load_hubs(cfg):
        return f"no hub summaries in {cfg.summaries_path}: triage names hubs from them"
    phash = prompt_hash(skill_hash(TRIAGE_SKILL_DIR), skill_version(TRIAGE_SKILL_DIR))
    skip = _skip(cfg, conn)
    if _has(conn, "triage") and _has(conn, "triage_failures"):
        return explore_rows(conn, name, bar.model_version, phash, skip)
    # The first triage creates its tables; until then nothing is triaged or failed, so every kept paper above the
    # bar is due.
    rows = conn.execute(
        "SELECT c.cand_id FROM candidates c JOIN scores s USING (cand_id) WHERE s.model_version = ? "
        "AND s.above_bar = 1 AND c.in_library = 0 "
        "AND c.cand_id IN (SELECT cand_id FROM explore_papers WHERE name = ? AND dropped IS NULL)",
        (bar.model_version, name)).fetchall()
    return [r for r in rows if int(r[0]) not in skip]


def _has(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() \
        is not None


def dry_triage(cfg: Config, args: argparse.Namespace, route: str, gate: Gate, out: Optional[TextIO]) -> int:
    name = args.explore_name
    conn = open_readonly(cfg, "discovery explore triage", out)
    if conn is None:
        return 1
    try:
        run = get_run(conn, name)
        if run is None:
            alert(f"discovery explore triage: no explore run named {name!r} (`explore list`)", out)
            return 2
        got = _due(cfg, conn, name)
    finally:
        conn.close()
    if isinstance(got, str):
        alert(f"discovery explore triage: a real run would stop: {got}", out)
        return 1
    todo = got[:args.limit] if args.limit else got
    chunks = -(-len(todo) // CHUNK)
    may_spend = route == BATCH_API or cfg.triage_fallback == BATCH_API
    say(f"discovery explore triage {name} (dry run): {len(got):,} above the bar still to triage"
        + (f", a real run takes {len(todo):,} (--limit)" if len(todo) < len(got) else "")
        + f", highest score first, in {chunks} chunk{'s' if chunks != 1 else ''} of up to {CHUNK}", out)
    say(start_line(cfg.triage_model, cfg.triage_effort, route,
                   (cfg.api_usd_cap_per_run if getattr(args, "usd_cap", None) is None else args.usd_cap)
                   if may_spend else None), out)
    why = gate.stop()
    if why:
        say(f"A real run would not start now: {why}", out)
    _end("dry run: no model session, no Batch API request, nothing written", out)
    return 0


__all__ = ["dry_start", "dry_triage", "offline_estimate", "open_readonly", "start_lines"]
