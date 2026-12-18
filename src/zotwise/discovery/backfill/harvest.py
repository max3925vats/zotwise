"""`discovery backfill harvest`: past months of the journal, author, topic,
Europe PMC and preprint feeds, oldest month first, into the candidates store.

The unit of work is (month, feed). Each unit gets its own `runs` row of kind `backfill`, named
`backfill-<YYYY-MM>-<feed>-<UTC stamp>`, so a candidate's backfill months can be read from its sightings, and a
`backfill_months` row with its counts. A done unit is never fetched again (`--redo-month` clears a month); a unit
that failed keeps its error and is tried again next time. Each month's window is its first to its last day, asked
for by publication date at both ends (`bounded`), and uses the lists as they are today, with the cuts that are on
and `topic_exclude` applied as weekly.

The weekly run owns recent time: a month ending on or after the first weekly window's start is refused. The
runs row is written before any sighting, since a sighting whose run row is missing counts as weekly
(store.WEEKLY_SIGHTING). A paper already sighted weekly gains a backfill sighting and stays weekly; one in the
library is marked so and is never a candidate.

OpenAlex's daily budget stops the OpenAlex feeds (topic, author) for the rest of the invocation; a Crossref block
stops the Crossref feeds (journal, preprint); the others go on.
"""

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import AbstractSet, Any, Dict, List, Optional, Sequence, Set, Tuple
import sqlite3

from ..backlog.harvest import month_bounds, month_key
from ..outcome import GOOD_RUN
from ..feeds import BUILT, Clients, Window
from ..lists import Lists
from ..run import BACKFILL, FIRST_WINDOW_DAYS, RUN, _harvest
from ..records import RETRACTED
from ..store import BACKFILL_RUN_PREFIX, library_openalex_ids, mark_in_library, raise_retracted, upsert

# Cheap and certain first, as weekly. scholar_alert's past is the backlog; s2_recs has no dates;
# citation, s2_similar and keyword are weekly only.
WEEKLY_ONLY = ("scholar_alert", "s2_recs", "citation", "s2_similar", "keyword")
SEED_FEEDS = ("citation", "s2_similar", "keyword")
FEEDS = tuple(f for f in BUILT if f not in WEEKLY_ONLY)
SERVICE_FEEDS = {"budget": ("topic", "author"), "blocked": ("journal", "preprint")}
STOP_LINES = {"budget": "OpenAlex daily budget reached: topic and author stop for this run; run again after the "
                        "reset (midnight UTC)",
              "blocked": "Crossref has blocked zotwise: journal and preprint stop for this run"}
RUN_PREFIX = BACKFILL_RUN_PREFIX


class BackfillError(ValueError):
    """An argument the backfill cannot use: a bad month, feed or range."""


def months_between(first: str, last: str) -> List[str]:
    """YYYY-MM from `first` to `last`, inclusive, oldest first."""
    out: List[str] = []
    y, m = int(first[:4]), int(first[5:7])
    while f"{y:04d}-{m:02d}" <= last:
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def previous_month(month: str) -> str:
    first, _ = month_bounds(month)
    return month_key(first - timedelta(days=1))


def first_weekly_start(conn: sqlite3.Connection) -> Optional[datetime]:
    """The start of the oldest good run of kind `run`, ok or partial: its window is the weekly feeds' first."""
    row = conn.execute(f"SELECT start FROM runs WHERE kind = ? AND {GOOD_RUN} ORDER BY start LIMIT 1",
                       (RUN,)).fetchone()
    return datetime.fromisoformat(row[0]) if row else None


def last_allowed_month(conn: sqlite3.Connection, today: date) -> str:
    """The newest month the backfill may fetch: the one before the month holding the first weekly window's start
    (first good weekly run less FIRST_WINDOW_DAYS), or before today's month when no weekly run is good yet."""
    start = first_weekly_start(conn)
    cut = (start.date() - timedelta(days=FIRST_WINDOW_DAYS)) if start is not None else today
    return previous_month(month_key(cut))


def choose_feeds(asked: Optional[str]) -> List[str]:
    """`--feeds` (default the five), in run order. Raises BackfillError on scholar_alert or an unknown name."""
    if not asked:
        return list(FEEDS)
    names = [f.strip() for f in asked.split(",") if f.strip()]
    if "scholar_alert" in names:
        raise BackfillError("--feeds: scholar_alert has no backfill; its past is the backlog")
    if "s2_recs" in names:
        raise BackfillError("--feeds: s2_recs has no backfill; Semantic Scholar recommendations have no dates, "
                            "so the feed runs weekly only")
    weekly = [f for f in names if f in SEED_FEEDS]
    if weekly:
        raise BackfillError(f"--feeds: {weekly[0]} has no backfill; it runs weekly only")
    bad = [f for f in names if f not in FEEDS]
    if bad:
        raise BackfillError(f"--feeds: {bad[0]!r} is not a backfill feed; they are {', '.join(FEEDS)}")
    return [f for f in FEEDS if f in names]


def plan_months(conn: sqlite3.Connection, first: str, last: str, today: date) -> Tuple[List[str], Optional[str]]:
    """(months to fetch, a one-line note when `last` was trimmed). Raises BackfillError when `first` is after
    `last` or the whole range is the weekly run's."""
    if first > last:
        raise BackfillError(f"--from {first} is after --to {last}")
    allowed = last_allowed_month(conn, today)
    if first > allowed:
        raise BackfillError(f"{first} to {last} is the weekly run's time: the backfill ends at {allowed}")
    note = None
    if last > allowed:
        note = f"--to {last} trimmed to {allowed}: the weekly run owns the months after it"
        last = allowed
    return months_between(first, last), note


@dataclass
class Unit:
    """One (month, feed) of this invocation."""

    month: str
    feed: str
    status: str = "done"           # done, skipped (done before), error, stopped (service refused)
    requests: int = 0
    items: int = 0
    new: int = 0
    in_library: int = 0
    error: Optional[str] = None

    def row(self) -> str:
        state = self.status if self.status != "error" else f"error: {self.error}"
        return (f"  {self.feed:<10} {self.requests:>8} {self.items:>6} {self.new:>5} {self.in_library:>10}  "
                f"{state}")


@dataclass
class HarvestReport:
    units: List[Unit] = field(default_factory=list)
    stops: List[str] = field(default_factory=list)       # one line per service that stopped
    notes: List[str] = field(default_factory=list)
    months_left: List[str] = field(default_factory=list)  # months of the range with a unit not done


def redo_month(conn: sqlite3.Connection, month: str, feeds: Sequence[str]) -> int:
    """Clears `done_at` of this month for these feeds; returns how many units were cleared."""
    cur = conn.execute(f"UPDATE backfill_months SET done_at = NULL WHERE month = ? AND feed IN "
                       f"({', '.join('?' * len(feeds))}) AND done_at IS NOT NULL", (month, *feeds))
    conn.commit()
    return int(cur.rowcount)


def done_units(conn: sqlite3.Connection) -> Set[Tuple[str, str]]:
    return {(r[0], r[1]) for r in conn.execute("SELECT month, feed FROM backfill_months WHERE done_at IS NOT NULL")}


def run_id_for_unit(month: str, feed: str, now: datetime) -> str:
    return f"{RUN_PREFIX}{month}-{feed}-{now.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"


def _unit(conn: sqlite3.Connection, clients: Clients, lists: Lists, items: Sequence[Dict[str, Any]], unit: Unit,
          now: datetime, cuts: AbstractSet[str], exclude: AbstractSet[str], notes: List[str]) -> Optional[str]:
    """Fetches and stores one unit; returns the service stop it hit ("budget", "blocked") or None."""
    run_id = run_id_for_unit(unit.month, unit.feed, now)
    first, last = month_bounds(unit.month)
    # The run row first: a sighting without one would count as weekly.
    conn.execute('INSERT OR REPLACE INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 (run_id, BACKFILL, now.isoformat(), None, "running", "{}"))
    conn.commit()
    result = _harvest(unit.feed, Window(first, last), clients, lists, conn, items, now, notes, cuts, exclude,
                      bounded=True)
    library_ids = library_openalex_ids(conn, items)
    before = int(conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0])
    got = list(dict.fromkeys(upsert(conn, cand, unit.feed, detail, run_id, now, library_ids)
                             for cand, detail in result.records))
    raise_retracted(conn, result.retracted_dois, RETRACTED)
    unit.new = int(conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]) - before
    mark_in_library(conn, items)
    for start in range(0, len(got), 500):
        chunk = got[start:start + 500]
        unit.in_library += int(conn.execute(f"SELECT COUNT(*) FROM candidates WHERE in_library = 1 AND cand_id IN "
                                            f"({', '.join('?' * len(chunk))})", chunk).fetchone()[0])
    unit.requests, unit.items, unit.error = result.requests, len(result.records), result.error
    unit.status = "error" if result.error else "done"
    end = datetime.now(timezone.utc).isoformat()
    counts = {"month": unit.month, "feed": unit.feed, "window": [first.isoformat(), last.isoformat()],
              "requests": unit.requests, "items": unit.items, "new": unit.new, "in_library": unit.in_library,
              "error": unit.error}
    conn.execute('UPDATE runs SET "end" = ?, outcome = ?, counts = ? WHERE run_id = ?',
                 (end, "ok" if not result.error else f"failed: {unit.feed}", json.dumps(counts), run_id))
    conn.execute("INSERT OR REPLACE INTO backfill_months (month, feed, run_id, requests, items, new, in_library, "
                 "error, done_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (unit.month, unit.feed, run_id, unit.requests, unit.items, unit.new, unit.in_library, unit.error,
                  None if result.error else end))
    conn.commit()
    return result.stop


def harvest(conn: sqlite3.Connection, clients: Clients, lists: Lists, items: Sequence[Dict[str, Any]],
            months: Sequence[str], feeds: Sequence[str], now: datetime, cuts: AbstractSet[str] = frozenset(),
            exclude: AbstractSet[str] = frozenset()) -> HarvestReport:
    """Every unit of `months` x `feeds` not done yet, oldest month first, feeds in run order."""
    report = HarvestReport()
    stopped: Set[str] = set()
    done = done_units(conn)
    notes: List[str] = []
    for month in months:
        for feed in feeds:
            unit = Unit(month, feed)
            report.units.append(unit)
            if (month, feed) in done:
                unit.status = "skipped"
                continue
            if feed in stopped:
                unit.status = "stopped"
                continue
            stop = _unit(conn, clients, lists, items, unit, now, cuts, exclude, notes)
            if stop in SERVICE_FEEDS and not stopped.issuperset(SERVICE_FEEDS[stop]):
                stopped.update(SERVICE_FEEDS[stop])
                report.stops.append(STOP_LINES[stop])
    report.notes = list(dict.fromkeys(notes))     # the topic list line, once
    done = done_units(conn)
    report.months_left = [m for m in months if any((m, f) not in done for f in feeds)]
    return report


def report_lines(report: HarvestReport) -> List[str]:
    """A table per month, then totals and the months left."""
    lines = list(report.notes)
    header = f"  {'feed':<10} {'requests':>8} {'items':>6} {'new':>5} {'in library':>10}  status"
    for month in dict.fromkeys(u.month for u in report.units):
        lines += [month, header] + [u.row() for u in report.units if u.month == month]
    ran = [u for u in report.units if u.status in ("done", "error")]
    lines.append(f"Total: {sum(u.requests for u in ran)} requests, {sum(u.items for u in ran)} items, "
                 f"{sum(u.new for u in ran)} new, {sum(u.in_library for u in ran)} in library; units done "
                 f"{sum(u.status == 'done' for u in ran)}, failed {sum(u.status == 'error' for u in ran)}, "
                 f"skipped (done before) {sum(u.status == 'skipped' for u in report.units)}")
    lines += report.stops
    lines.append("Months left in the range: " + (", ".join(report.months_left) if report.months_left else "none"))
    return lines


__all__ = ["BackfillError", "FEEDS", "HarvestReport", "RUN_PREFIX", "Unit", "choose_feeds", "harvest",
           "last_allowed_month", "months_between", "plan_months", "redo_month", "report_lines"]
