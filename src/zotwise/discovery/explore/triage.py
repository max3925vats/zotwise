"""`zotwise discovery explore triage NAME`: the run's papers above the bar in use, highest score first, through
paper-triage, in chunks, resumable.

A paper already triaged (by the weekly run, the backlog, another explore run) is never triaged again, nor one
in the library, cut, or failed twice under this prompt. It runs on the subscription under the triage task's
[usage] caps (a cap stops it, exit 3, and spends nothing), or on the Batch API with `--route batch_api` (off by
default, as for the other triage). The subscription route can spend too: after a real usage-limit rejection, when
`triage_fallback = "batch_api"`, the rest goes to the Batch API within the run's cap, as weekly triage does. It never competes with the weekly run: it does not start, nor start another chunk, inside the
window kept free for it (from 30 minutes before the weekly run's start to 12 hours after), and it gives way between
chunks to a scheduled run waiting for the discovery lock. Stopped, it continues where it stopped when started
again. The note is rewritten after every chunk.
"""

import argparse
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import AbstractSet, Callable, List, Optional, Sequence, Set

from ...config import Config
from ...experiment.plan import skill_hash
from ..cuts import Removal, alerts_feed_on, excluded
from ..triage.inputs import prompt_hash
from ..triage.run import Totals
from ..store import NOT_SLIMMED
from ..triage.store import FAILS_TO_GIVE_UP, CacheStats, Usage, in_pending
from ..triage.subscription import TRIAGE_SKILL_DIR, skill_missing, skill_version


def run_cap(cfg: Config, args: argparse.Namespace) -> float:
    """This run's Batch API cap: `--usd-cap` when given, else `api_usd_cap_per_run`; a lower `--usd-total` (the
    app's dollar field) lowers it."""
    given = getattr(args, "usd_cap", None)
    cap = cfg.api_usd_cap_per_run if given is None else float(given)
    total = getattr(args, "usd_total", None)
    return cap if total is None else min(cap, float(total))


def run_cap_name(cfg: Config, args: argparse.Namespace) -> str:
    """Which cap `run_cap` gives, for the lines that name it."""
    given = getattr(args, "usd_cap", None)
    total = getattr(args, "usd_total", None)
    cap = cfg.api_usd_cap_per_run if given is None else float(given)
    if total is not None and float(total) < cap:
        return "--usd-total"
    return "api_usd_cap_per_run" if given is None else "--usd-cap"


CHUNK = 100
BEFORE_WEEKLY = timedelta(minutes=30)
AFTER_WEEKLY = timedelta(hours=12)


def explore_rows(conn: sqlite3.Connection, name: str, version: str, phash: str,
                 skip: AbstractSet[int]) -> List[sqlite3.Row]:
    """The run's kept papers still to triage, above the bar under `version`, highest score first."""
    rows = conn.execute(
        "SELECT c.*, s.score, s.above_bar FROM candidates c JOIN scores s USING (cand_id) WHERE s.model_version = ? "
        f"AND s.above_bar = 1 AND c.in_library = 0 AND {NOT_SLIMMED} "
        "AND c.cand_id IN (SELECT cand_id FROM explore_papers WHERE name = ? AND dropped IS NULL) "
        "AND NOT EXISTS (SELECT 1 FROM triage t WHERE t.cand_id = c.cand_id) "
        "AND NOT EXISTS (SELECT 1 FROM triage_failures f WHERE f.cand_id = c.cand_id AND f.prompt_hash = ? "
        "AND f.fails >= ?) ORDER BY s.score DESC, c.cand_id", (version, name, phash, FAILS_TO_GIVE_UP)).fetchall()
    return [r for r in rows if int(r["cand_id"]) not in skip]


def triage_skip(cfg: Config, conn: sqlite3.Connection, removal: Optional[Removal] = None) -> Set[int]:
    """What triage leaves out: the cuts that are on, and papers still out in a batch or an unsettled intent.
    `removal`: the cut set when the caller already worked it out (it reads the whole store)."""
    if removal is None:
        removal = excluded(conn, cfg.data_dir, set(cfg.discovery_cuts), frozenset(cfg.topic_exclude),
                           alerts_feed_on(cfg))
    try:
        pending = in_pending(conn, "triage")
    except sqlite3.OperationalError:
        pending = set()         # a store from before the batch tables: nothing is out
    return set(removal.union(cfg.discovery_cuts)) | pending


def still_to_triage(cfg: Config, conn: sqlite3.Connection, name: str, version: Optional[str],
                    skip: Optional[Set[int]] = None) -> int:
    """How many of the run's papers triage would take now under `version`: the same rows `explore triage` reads,
    so papers in the library, cut, in a batch still out or failed twice under this prompt are not counted.
    `skip`: triage_skip when the caller already has it, so a screen over several runs works the cut set out once."""
    if version is None:
        return 0
    phash = "" if skill_missing(TRIAGE_SKILL_DIR) else prompt_hash(skill_hash(TRIAGE_SKILL_DIR),
                                                                    skill_version(TRIAGE_SKILL_DIR))
    if skip is None:
        skip = triage_skip(cfg, conn)
    try:
        return len(explore_rows(conn, name, version, phash, skip))
    except sqlite3.OperationalError:
        # Before the first triage creates its tables nothing is triaged or failed: every kept paper above the
        # bar, outside the library and not left out, is still to triage.
        rows = conn.execute(
            "SELECT c.cand_id FROM candidates c JOIN scores s USING (cand_id) WHERE s.model_version = ? "
            f"AND s.above_bar = 1 AND c.in_library = 0 AND {NOT_SLIMMED} "
            "AND c.cand_id IN (SELECT cand_id FROM explore_papers WHERE name = ? AND dropped IS NULL)",
            (version, name)).fetchall()
        return sum(1 for r in rows if int(r[0]) not in skip)


def weekly_window(cfg: Config, now: datetime) -> Optional[str]:
    """The window kept free for the weekly run, in words, when `now` (aware, local) falls inside it; else None."""
    run = cfg.weekly_run
    local = now.astimezone()
    days = (local.weekday() - run.weekday_number % 7 + 1) % 7      # weekday_number counts from Sunday = 0
    start = local.replace(hour=run.hour, minute=run.minute, second=0, microsecond=0) - timedelta(days=days)
    for begin in (start - timedelta(days=7), start, start + timedelta(days=7)):
        lo, hi = begin - BEFORE_WEEKLY, begin + AFTER_WEEKLY
        if lo <= local < hi:
            return (f"the weekly run's window ({run.weekday} {run.time}, kept free from 30 minutes before to 12 "
                    f"hours after; ends {hi.strftime('%a %H:%M')})")
    return None


@dataclass
class Gate:
    """Why the next chunk may not start; checked before each one."""

    cfg: Config
    waiter: Callable[[], Optional[str]]          # who waits for the discovery lock, if anyone
    clock: Callable[[], datetime]

    def stop(self) -> Optional[str]:
        window = weekly_window(self.cfg, self.clock())
        if window:
            return f"inside {window}"
        who = self.waiter()
        return f"gave way to {who.strip()}, waiting for the discovery lock" if who else None


def add_totals(into: Totals, t: Totals) -> None:
    """One chunk's totals added to the run's, so the run reports once for all its chunks. `due` and `stopped`
    are the run's own: the caller sets them."""
    into.by_route.update(t.by_route)
    into.sessions += t.sessions
    into.sessions_failed += t.sessions_failed
    into.refused += t.refused
    for route, usage in t.usage.items():
        into.usage.setdefault(route, Usage()).add(usage.as_dict())
    into.warnings += t.warnings
    into.left_out += t.left_out
    into.fell_back += t.fell_back
    for key, stats in t.cache.items():
        into.cache.setdefault(key, CacheStats()).merge(stats)
    into.not_triaged += t.not_triaged
    into.key_warning = into.key_warning or t.key_warning
    r, mine = t.refusals, into.refusals
    mine.batches, mine.splits, mine.requests = mine.batches + r.batches, mine.splits + r.splits, \
        mine.requests + r.requests
    mine.sent.update(r.sent)
    mine.still += r.still
    into.alert_below_bar += t.alert_below_bar


def chunks(rows: Sequence[sqlite3.Row], size: int = CHUNK) -> List[List[sqlite3.Row]]:
    return [list(rows[i:i + size]) for i in range(0, len(rows), size)]


__all__ = ["CHUNK", "Gate", "add_totals", "chunks", "explore_rows", "run_cap", "run_cap_name", "still_to_triage",
           "triage_skip", "weekly_window"]
