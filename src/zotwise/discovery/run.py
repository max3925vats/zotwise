"""`zotwise discovery run --collect-only`, and the feeds step of a real run.

Fetches the enabled feeds, stores what they find, marks candidates already in the library, enriches and
scores the unscored candidates (prefilter.py), and prints per feed: requests made, items returned, new
candidates, already in the library, with an abstract, title only, above the bar; then totals and the
OpenAlex budget left. It writes the candidates store and one `runs` row of kind `dry_run` (the stored name
from when this was the dry run); it triages nothing and writes no note. Scoring that cannot run (no embedding model) is one line, and the above-bar
column shows "-". A feed that fails (network, Crossref's
block, the OpenAlex budget) is reported in one line and the others go on; the feeds outcome names it.

Staged cuts: with `types` on, the feeds ask for the kept work types where the source can filter,
drop any other type on arrival, and the dry run prints how many each feed dropped; with `primary_topic` on,
the topic feed asks by primary topic. Above the bar counts leave out candidates a cut that is on removes.

Window: from the start of the last good run of kind `run` (ok or partial), less `discovery_overlap_days`, to
today; with no such run, the last FIRST_WINDOW_DAYS days. `--since` overrides the start. Dry runs do not
move the window: they triage nothing, so the next real run must still cover what they saw.

A real run ends with the tidy (tidy.py) after its note (`tidy_after_run`); a collect-only night and a dry run never
tidy.
"""

import json
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import AbstractSet, Any, Callable, Dict, List, Optional, Sequence, TextIO, Tuple

from ..config import Config
from ..console import alert, say
from ..net.hosts import crossref_429s, format_crossref_429s, requests_by_service
from ..net.http import Blocked, BudgetExhausted, NetworkError
from .alerts.imap import AlertAccessError
from .feeds import BUILT, AlertSource, AlertStats, CitationStats, Clients, FeedResult, S2Stats, Window, \
    author_feed, citation_feed, europepmc_feed, journal_feed, link_listings, preprint_feed, s2_recs_feed, \
    scholar_alert_feed, topic_feed
from .feeds.s2_recs import NO_KEY_LINE
from .feeds.scholar_alert import OFF_LINE
from .collect import COLLECT, adopt_nights, failing_line, feed_failed, feed_finished, feed_window
from .lookback import release_held
from .outcome import GOOD_RUN, feeds_outcome, feeds_words
from .findpapers_feed import KEYWORD, MISSING_LINE, SIMILAR, FindpapersStats, LazyEngine, error_line, \
    keyword_feed, similar_feed
from .lists import Lists
from .topics import ensure_topic_list
from .prefilter import above_counts
from .recent_seeds import last_ok, recent_seeds
from .records import RETRACTED
from .progress import feed_line, since, step_line
from .store import library_openalex_ids, mark_in_library, raise_retracted, upsert

FIRST_WINDOW_DAYS = 14
DEFAULT_OVERLAP_DAYS = 7
DRY_RUN, RUN = "dry_run", "run"
# The backlog's and the backfill's runs; their sightings never make a candidate weekly
# (store.BACKLOG_KINDS, WEEKLY_SIGHTING).
BACKLOG, BACKFILL = "backlog", "backfill"


def last_ok_start(conn: Optional[sqlite3.Connection]) -> Optional[datetime]:
    """The start of the newest good run of kind `run`: its feeds all finished (ok) or some did (partial)."""
    if conn is None:
        return None
    row = conn.execute(f"SELECT start FROM runs WHERE kind = ? AND {GOOD_RUN} ORDER BY start DESC LIMIT 1",
                       (RUN,)).fetchone()
    return datetime.fromisoformat(row[0]) if row else None


def start_row(conn: sqlite3.Connection, run_id: str, now: datetime) -> None:
    """A real run's `runs` row as it starts: kind `run`, outcome empty until the feeds end and fill it in.

    Written at once, so a run that dies before its feeds end (a crash, a stop, a restart) leaves a row the screens
    read as stopped before the feeds finished, not the run before as the last run. The empty outcome is never good,
    so the window, the learned fit's week and every other reader of the last finished run pass it by."""
    conn.execute('INSERT OR IGNORE INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 (run_id, RUN, now.isoformat(), None, "", "{}"))
    conn.commit()


def drop_start_row(conn: sqlite3.Connection, run_id: str) -> None:
    """Removes a real run's start row while its feeds have not begun: for a run that stopped before anything ran."""
    conn.execute("DELETE FROM runs WHERE run_id = ? AND kind = ? AND COALESCE(outcome, '') = ''", (run_id, RUN))
    conn.commit()


def window_for(conn: Optional[sqlite3.Connection], today: date, overlap_days: int,
               since: Optional[date] = None) -> Window:
    if since is not None:
        return Window(since, today)
    last = last_ok_start(conn)
    if last is None:
        return Window(today - timedelta(days=FIRST_WINDOW_DAYS), today)
    return Window(last.date() - timedelta(days=overlap_days), today)


@dataclass
class SeedFeeds:
    """What the citation and findpapers feeds need beyond the others: the overlap for citation's
    `since`, the run's one lazily built Engine, and each feed's stats."""

    overlap_days: int = DEFAULT_OVERLAP_DAYS
    engine: LazyEngine = field(default_factory=lambda: LazyEngine(None))
    citation: CitationStats = field(default_factory=CitationStats)
    similar: FindpapersStats = field(default_factory=lambda: FindpapersStats(SIMILAR))
    keyword: FindpapersStats = field(default_factory=lambda: FindpapersStats(KEYWORD))


def _findpapers(name: str, window: Window, lists: Lists, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]],
                now: datetime, notes: List[str], seed: SeedFeeds, result: FeedResult) -> None:
    """s2_similar or keyword; with findpapers missing, both are skipped under one line."""
    stats = seed.similar if name == SIMILAR else seed.keyword
    try:
        eng = seed.engine.get()
    except Exception as exc:  # noqa: BLE001  an Engine that cannot be built fails these feeds, not the run
        result.error = error_line(exc, seed.engine.key)
        return
    if eng is None:
        stats.missing = True
        if not seed.engine.noted:
            notes.append(MISSING_LINE)
            seed.engine.noted = True
        return
    if name == SIMILAR:
        similar_feed(eng, conn, recent_seeds(items, now.date()), list(last_ok(conn, SIMILAR)), now, result, stats,
                     seed.engine.key, since=window.start)
    else:
        keyword_feed(eng, lists.queries, window, result, stats, seed.engine.key)


@dataclass
class FeedCounts:
    requests: int = 0
    items: int = 0
    new: int = 0
    in_library: int = 0
    with_abstract: int = 0
    title_only: int = 0
    above_bar: Optional[int] = None    # None while nothing could be scored

    def row(self, name: str) -> str:
        above = "-" if self.above_bar is None else self.above_bar
        return (f"{name:<10} {self.requests:>8} {self.items:>6} {self.new:>5} {self.in_library:>10} "
                f"{self.with_abstract:>13} {self.title_only:>10} {above:>9}")


HEADER = f"{'feed':<10} {'requests':>8} {'items':>6} {'new':>5} {'in library':>10} {'with abstract':>13} " \
         f"{'title only':>10} {'above bar':>9}"
# Scores what is unscored; returns (model version or None when scoring could not run, lines to print,
# candidates the cuts that are on remove).
Scorer = Callable[[sqlite3.Connection], Tuple[Optional[str], List[str], AbstractSet[int]]]


def _harvest(name: str, window: Window, clients: Clients, lists: Lists, conn: Optional[sqlite3.Connection],
             items: Sequence[Dict[str, Any]], now: datetime, notes: List[str],
             cuts: AbstractSet[str] = frozenset(), exclude: AbstractSet[str] = frozenset(),
             alerts: Optional[AlertSource] = None, alert_stats: Optional[AlertStats] = None,
             bounded: bool = False, s2_stats: Optional[S2Stats] = None, s2_key: bool = True,
             seed: Optional[SeedFeeds] = None) -> FeedResult:
    """One feed, its failure caught: whatever it fetched before failing is kept. The scholar_alert feed with no
    account set is skipped with one line, not an error. `bounded` (the backfill): both ends of the
    window by publication date; the weekly run leaves it off, so its requests are unchanged."""
    types_cut = "types" in cuts
    result = FeedResult(name, drop_types=types_cut)
    try:
        if name == "journal":
            journal_feed(window, clients, lists.journals, result, types_cut, bounded)
        elif name == "author":
            author_feed(window, clients, lists.authors, result, types_cut, bounded)
        elif name == "europepmc":
            europepmc_feed(window, clients, lists.queries, result)
        elif name == "preprint":
            preprint_feed(window, clients, result, bounded)
        elif name == "topic":
            assert conn is not None
            topics = ensure_topic_list(clients.openalex, conn, items, now, exclude)
            result.requests += topics.requests
            notes.append(f"Topic list: {len(topics.ids)} topics"
                         + (" (recomputed)" if topics.recomputed else f" (of {(topics.computed_at or '')[:10]})"))
            if topics.note:
                notes.append(f"  {topics.note}")
            topic_feed(window, clients, topics.ids, result, types_cut, "primary_topic" in cuts, bounded)
        elif name == "scholar_alert":
            if alerts is None or not alerts.user:
                notes.append(OFF_LINE)
                return result
            assert conn is not None and alert_stats is not None
            scholar_alert_feed(window, clients, conn, alerts, now, result, alert_stats)
        elif name == "s2_recs":
            assert conn is not None and s2_stats is not None and not bounded
            s2_recs_feed(clients, conn, items, now, result, s2_stats, keyless=not s2_key)
        elif name == "citation":
            assert conn is not None and seed is not None and not bounded
            citation_feed(clients, conn, items, now, seed.overlap_days, result, seed.citation, types_cut,
                          window.start)
        elif name in (SIMILAR, KEYWORD):
            assert conn is not None and seed is not None and not bounded
            _findpapers(name, window, lists, conn, items, now, notes, seed, result)
    except (NetworkError, AlertAccessError) as exc:
        result.error = str(exc)
        result.stop = "blocked" if isinstance(exc, Blocked) else "budget" if isinstance(exc, BudgetExhausted) else None
    return result


def _count(conn: sqlite3.Connection, ids: Sequence[int]) -> Dict[str, int]:
    out = {"in_library": 0, "with_abstract": 0, "title_only": 0}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        for row in conn.execute(f"SELECT in_library, title_only FROM candidates WHERE cand_id IN "
                                f"({', '.join('?' * len(chunk))})", chunk):
            out["in_library"] += bool(row[0])
            out["title_only"] += bool(row[1])
            out["with_abstract"] += not row[1]
    return out


def _scored(conn: sqlite3.Connection, version: str, ids: Sequence[int]) -> int:
    """How many of these candidates have a score under this model version (the Sunday note's footer)."""
    n = 0
    for start in range(0, len(ids), 500):
        chunk = list(ids[start:start + 500])
        n += int(conn.execute(f"SELECT COUNT(*) FROM scores WHERE model_version = ? AND cand_id IN "
                              f"({', '.join('?' * len(chunk))})", [version, *chunk]).fetchone()[0])
    return n


def dry_run(conn: sqlite3.Connection, clients: Clients, lists: Lists, feeds: Sequence[str],
            items: Sequence[Dict[str, Any]], window: Window, run_id: str, now: datetime,
            budget: Callable[[], str], out: Optional[TextIO] = None, scorer: Optional[Scorer] = None,
            cuts: Sequence[str] = (), kind: str = DRY_RUN, exclude: AbstractSet[str] = frozenset(),
            alerts: Optional[AlertSource] = None, s2_key: bool = True, seed: Optional[SeedFeeds] = None,
            bulk: Sequence[str] = (), since_given: bool = False) -> int:
    """The dry run proper, on an open store. Returns 0 when every feed was ok, 1 when any failed. With `kind`
    RUN (`discovery run` without --dry-run) the row is of kind `run`, so an ok one moves the window, and triage
    follows (the caller's). `bulk` holds the bulk-import lines (bulk.py): said in the log and kept for the
    note's footer."""
    say(f"discovery run{' (collect only)' if kind == DRY_RUN else ''}: window {window.start.isoformat()} to {window.end.isoformat()}; "
        f"feeds {', '.join(feeds)}", out)
    say(f"Lists: {len(lists.journals)} journals, {len(lists.authors)} authors, {len(lists.queries)} queries "
        f"({lists.skipped_line()})", out)
    notes: List[str] = []
    counts: Dict[str, FeedCounts] = {}
    ids: Dict[str, List[int]] = {}
    errors: Dict[str, str] = {}
    failing: List[Dict[str, str]] = []      # feeds that failed for the second run in a row
    dropped: Dict[str, int] = {}
    alert_stats = AlertStats()
    s2_stats = S2Stats()
    seed = seed if seed is not None else SeedFeeds()
    collected: Dict[str, Any] = {}
    if kind == RUN:
        # What the nights collected since the last real run becomes this run's (collect.py).
        collected = adopt_nights(conn, run_id, last_ok_start(conn))
        if collected.get("nights"):
            say(f"Collected over {collected['nights']} nights since the last run: {collected['sightings']:,} "
                "sightings taken up", out)
    feeds_before, feeds_start = requests_by_service(), time.monotonic()
    for name in feeds:
        started = time.monotonic()
        asked = feed_window(conn, name, window, seed.overlap_days, since_given)
        result = _harvest(name, asked, clients, lists, conn, items, now, notes, set(cuts), exclude, alerts,
                          alert_stats, s2_stats=s2_stats, s2_key=s2_key, seed=seed)
        dropped[name] = result.dropped_type
        # Read after the harvest: the topic feed's library lookup may just have stored the IDs.
        library_ids = library_openalex_ids(conn, items)
        before = int(conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0])
        got = [upsert(conn, cand, name, detail, run_id, now, library_ids, weekly=True)
               for cand, detail in result.records]
        raise_retracted(conn, result.retracted_dois, RETRACTED)
        after = int(conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0])
        counts[name] = FeedCounts(result.requests, len(result.records), after - before)
        ids[name] = list(dict.fromkeys(got))
        if result.error:
            errors[name] = result.error
            twice = feed_failed(conn, name, asked.start)
            if twice is not None:
                failing.append(twice)
        else:
            feed_finished(conn, name, window.end)
        # As each feed finishes, so a long run shows where it is.
        say(feed_line(name, len(result.records), after - before, result.requests, time.monotonic() - started)
            + (" (failed)" if result.error else ""), out)
    say(step_line("feeds", since(feeds_before), time.monotonic() - feeds_start) + f"; {format_crossref_429s()}", out)
    if "scholar_alert" in feeds:
        link_listings(conn, alert_stats.sighted)     # each sighted listing points at its stored candidate
        notes.extend(alert_stats.notes)
    if "s2_recs" in feeds:
        # A failed feed is named in its own alert line; the key advice still applies (a 429 is likelier keyless).
        notes.extend(s2_stats.lines(now.year) if "s2_recs" not in errors
                     else [NO_KEY_LINE] if s2_stats.keyless else [])
    if "citation" in feeds and "citation" not in errors:
        notes.extend(seed.citation.lines())
    for name, stats in ((SIMILAR, seed.similar), (KEYWORD, seed.keyword)):
        if name in feeds and name not in errors:
            notes.extend(stats.lines())
    mark_in_library(conn, items)
    # Scored before counting, so "with abstract" includes abstracts enrichment just found.
    version, score_lines, gone = scorer(conn) if scorer is not None else (None, ["Scoring skipped"], frozenset())
    every: List[int] = list(dict.fromkeys(i for name in feeds for i in ids[name]))
    if kind == RUN:
        released = release_held(conn, run_id, window.start)
        if released:
            say(f"Held for explore: {released} released (sighted in this run's window)", out)
    for name in feeds:
        for key, value in _count(conn, ids[name]).items():
            setattr(counts[name], key, value)
    total = FeedCounts(sum(c.requests for c in counts.values()), sum(c.items for c in counts.values()),
                       sum(c.new for c in counts.values()), **_count(conn, every))
    scored = 0
    if version is not None:
        for name in feeds:
            counts[name].above_bar = above_counts(conn, version, [i for i in ids[name] if i not in gone])
        total.above_bar = above_counts(conn, version, [i for i in every if i not in gone])
        scored = _scored(conn, version, [i for i in every if i not in gone])
    for line in notes:
        say(line, out)
    for line in score_lines:
        say(line, out)
    say(HEADER, out)
    for name in feeds:
        say(counts[name].row(name), out)
    say(total.row("total"), out)
    if "types" in cuts:
        say("Dropped by type: " + ", ".join(f"{n} {dropped[n]}" for n in feeds) + f"; total {sum(dropped.values())}",
            out)
    if "scholar_alert" in feeds and alerts is not None and alerts.user:
        say(alert_stats.line(), out)
    for name, error in errors.items():
        alert(f"{name} failed: {error}", out)
    for entry in failing:
        alert(failing_line(entry), out)
    for line in bulk:
        alert(line, out)
    say(budget(), out)
    # Crossref refuses well below its stated limits; the count per lane is the evidence for the rates.
    say(format_crossref_429s(), out)
    # Some feeds failing is a partial run, a good one: the window moves and each failed feed keeps its own day.
    # Only every feed failing leaves the window where it was.
    outcome = feeds_outcome(list(errors), feeds)
    conn.execute('INSERT OR REPLACE INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 (run_id, kind, now.isoformat(), datetime.now(timezone.utc).isoformat(), outcome,
                  json.dumps({"window": [window.start.isoformat(), window.end.isoformat()],
                              "feeds": {n: vars(c) for n, c in counts.items()}, "total": vars(total),
                              "errors": errors, "model_version": version, "cuts": list(cuts), "scored": scored,
                              "dropped_by_type": dropped, "crossref_429s": crossref_429s(),
                              "scholar_alerts": {k: v for k, v in vars(alert_stats).items() if k != "notes"},
                              **({"s2_recs": vars(s2_stats)} if "s2_recs" in feeds else {}),
                              **({"citation": vars(seed.citation)} if "citation" in feeds else {}),
                              **({SIMILAR: vars(seed.similar)} if SIMILAR in feeds else {}),
                              **({KEYWORD: vars(seed.keyword)} if KEYWORD in feeds else {}),
                              **({"bulk_imports": list(bulk)} if bulk else {}),
                              **({"failing_twice": failing} if failing else {}),
                              **({COLLECT: True} if kind == DRY_RUN else {}),
                              **({"collected": collected} if kind == RUN else {})})))
    conn.commit()
    tail = "nothing triaged, no note written (collect only)" if kind == DRY_RUN else "triage and the note follow"
    # Only the feeds are done here: a real run's outcome in parts (triage, the note) is its own last line.
    say(f"Stored {len(every)} candidates from this run; {tail}. Feeds: {feeds_words(outcome)}", out)
    return 1 if outcome.startswith("failed: ") else 0


def choose_feeds(configured: Sequence[str], asked: Optional[str]) -> List[str]:
    """The feeds this run uses: `--feeds` when given, else the configured ones; only those built so far.

    Raises:
        ValueError: `--feeds` names a feed that is unknown or not built yet.
    """
    if asked:
        names = [f.strip() for f in asked.split(",") if f.strip()]
        bad = [f for f in names if f not in BUILT]
        if bad:
            raise ValueError(f"--feeds: {bad[0]!r} is not a built feed; built so far: {', '.join(BUILT)}")
        return [f for f in BUILT if f in names]
    return [f for f in BUILT if f in configured]


def tidy_after_run(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], run_id: str,
                   out: Optional[TextIO]) -> None:
    """The tidy at the end of a real run, on its open store under its locks. Upkeep is no part of what the run is
    for, so a tidy that fails is one line in the run's output and in its `runs` row and never fails the run; what
    it finished stays done, and the next run tries again."""
    from .sunday import record_counts       # imported late: sunday imports the run's steps
    from .tidy import tidy
    try:
        report = tidy(cfg, conn, items, datetime.now(timezone.utc))
    except Exception as exc:        # noqa: BLE001 - any failure is reported, never raised into the finished run
        alert(f"Tidy: not finished ({type(exc).__name__}: {exc}); the run is not affected, the next run tries again",
              out)
        try:
            conn.rollback()
            record_counts(conn, run_id, {"tidy": {"error": f"{type(exc).__name__}: {exc}"}})
        except sqlite3.Error:
            pass        # the line above already says it; the run's row keeps what the run itself wrote
        return
    say(f"Tidy: {'; '.join(p.name.lower() + ' ' + p.line for p in report.parts)}. {report.summary()}", out)
    record_counts(conn, run_id, {"tidy": {**report.counts(), "free_bytes": report.free}})
