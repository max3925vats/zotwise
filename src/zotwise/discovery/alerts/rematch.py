"""`discovery alerts rematch`: every listing re-resolved with the resolver, into a cache, then applied.

A pass that ends short of the whole without --limit (a listing whose service was down) is `incomplete` and exits
1, so the script runs it again.

The pass writes nothing the rest of zotwise reads: each result goes into `alert_resolve` (one row per listing:
the new match, DOI, record, note and when it was asked), so it is resumable (run again, it carries on with the
listings not in the cache; a stop on the OpenAlex budget, a Crossref block, Ctrl-C or a sleep loses at most the
chunk in hand) and `--limit N` does a part. It gives way to a scheduled run waiting for the discovery lock, as the
backlog match does. Each pass leaves a row in `alert_resolve_runs` with its requests per service and the page
hosts that answered or blocked, for the report.

`--redo arxiv` removes from the cache every listing that touched arXiv (an arXiv link or ID, or an arXiv DOI as
the result, the preprint replaced or the DOI first read), and nothing else, so the next pass asks them again: for
listings resolved while arXiv's API refused zotwise, so the arXiv step was off.

`--override FILE` sets the cached result of listings a reviewer judged: a CSV with the columns `link`, `raw alert
title` (both as the review sheet gives them; every listing with that link and title is set), `action` and `reason`.
The action is `keep` (nothing changes), `unmatched` (the match was wrong; the listing ends unmatched), `doi:<DOI>`
(the listing takes that DOI, resolved as a link to it would be) or `title:<title>` (a title search for that title
and the listing's first author). The note says `manual: <reason>`. A row that names no listing, or an action that
gives no paper, is reported and changes nothing.

`--apply` reads only the cache (no network) and refuses while a listing is still unresolved, unless `--partial`.
For each listing whose result differs from what it holds, the listing takes the new result; when its paper
changed, its alert sighting moves to the right candidate (the old sighting's run kept, so a weekly or backlog
sighting stays one) and `link_listings` points the rest. A candidate left with no sighting from any feed is
deleted only when it has no triage verdict, `shown` row or label; those are kept and listed. A second `--apply`
changes nothing. It is one transaction: stopped halfway, nothing of it is kept, and running it again starts over.
"""

import json
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ...lock import DISCOVERY, wanted_by
from ...net.http import JsonClient
from ..feeds.scholar_alert import NAME as ALERT_FEED
from ..feeds.scholar_alert import link_listings, listing_candidate
from ..store import mark_in_library, normalize_doi, upsert
from .cache import RESOLVE_RECORD
from .match import IGNORED, UNMATCHED, TitleRule, candidate_json
from .matching import CHUNK, MatchReport, MoreClients, build_resolver, earlier_titles, resolve_rows, tier_of
from .parse import split_author_line
from .resolve import Resolution, Resolver

PROGRESS_EVERY = 10          # chunks between progress lines
DONE, STOPPED, GAVE_WAY, LIMIT, INCOMPLETE = "done", "stopped", "gave_way", "limit", "incomplete"

_PENDING = ("SELECT l.* FROM alert_listings l LEFT JOIN alert_resolve r USING (msg_uid, idx) WHERE r.msg_uid IS NULL "
            "ORDER BY l.alert_date DESC, l.msg_uid, l.idx")


def counts(conn: sqlite3.Connection) -> Tuple[int, int]:
    """(listings resolved in the cache, listings in all)."""
    total = int(conn.execute("SELECT COUNT(*) FROM alert_listings").fetchone()[0])
    done = int(conn.execute("SELECT COUNT(*) FROM alert_resolve r JOIN alert_listings l USING (msg_uid, idx)")
               .fetchone()[0])
    return done, total


def cache_sink(conn: sqlite3.Connection, now: Callable[[], datetime]) -> Callable[[Tuple[str, int], Resolution], None]:
    def write(key: Tuple[str, int], res: Resolution) -> None:
        conn.execute("INSERT OR REPLACE INTO alert_resolve (msg_uid, idx, match, match_score, doi, record, match_note, "
                     "resolved_from, rank, preprint_doi, asked_at, confidence) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     (*key, res.match, res.score, normalize_doi(res.cand.doi) if res.cand else None,
                      candidate_json(res.cand) if res.cand else None, res.note or res.match, res.resolved_from,
                      res.rank, res.preprint_doi, now().isoformat(), res.confidence))
    return write


@dataclass
class PassResult:
    outcome: str
    report: MatchReport
    done: int = 0
    total: int = 0
    seconds: float = 0.0


def _hours(seconds: float) -> str:
    return f"{seconds / 3600:.1f} h" if seconds >= 3600 else f"{seconds / 60:.0f} min"


def progress_line(done: int, total: int, this_run: int, elapsed: float) -> str:
    """`rematch: N of M (P%)`, with the time left at this pass's rate once it has a rate."""
    share = 100.0 * done / total if total else 100.0
    line = f"rematch: {done:,} of {total:,} listings ({share:.1f}%)"
    if this_run and elapsed > 0:
        line += f", about {_hours((total - done) * elapsed / this_run)} left at this rate"
    return line


def run_pass(conn: sqlite3.Connection, crossref: JsonClient, openalex: JsonClient, rule: TitleRule,
             more: Optional[MoreClients], data_dir: Path, limit: Optional[int] = None,
             say: Callable[[str], None] = lambda s: None, clock: Callable[[], float] = time.monotonic) -> PassResult:
    """Resolves the listings not in the cache yet (newest first; at most `limit`) into it."""
    started = datetime.now(timezone.utc)
    rows = conn.execute(_PENDING).fetchall()
    rows = rows if limit is None else rows[:limit]
    report = MatchReport(listings=len(rows))
    t0, before = clock(), counts(conn)[0]
    gave_way: List[str] = []
    chunks = [0]

    def commit() -> None:
        conn.commit()
        chunks[0] += 1
        done, total = counts(conn)
        if chunks[0] % PROGRESS_EVERY == 0:
            say(progress_line(done, total, done - before, clock() - t0))
        holder = wanted_by(data_dir, DISCOVERY)
        if holder:
            gave_way.append(holder)
            raise _GiveWay(holder)

    resolver = build_resolver(crossref, openalex, rule, more)
    try:
        resolve_rows(rows, resolver, cache_sink(conn, lambda: datetime.now(timezone.utc)), report,
                     earlier_titles(conn, "alert_resolve"), commit)
    except _GiveWay:
        pass
    done, total = counts(conn)
    # Without --limit a pass that ends short of the whole (a listing whose service was down) is incomplete, so the
    # script runs it again; with --limit, stopping short is what was asked.
    outcome = (GAVE_WAY if gave_way else STOPPED if report.stopped else
               DONE if done >= total else LIMIT if limit is not None else INCOMPLETE)
    _log(conn, started, report, outcome, len(rows))
    return PassResult(outcome, report, done, total, clock() - t0)


REDO_STEPS = ("arxiv", "errors")
# The cached rows each step took part in: arXiv's (after arXiv refused its API), and the listings an unexpected
# error left unmatched (`error: <kind>` notes), once the error is fixed.
_ROWS = {"arxiv": ("FROM alert_resolve WHERE match_note LIKE '%arxiv%' OR doi LIKE '10.48550/%' "
                   "OR preprint_doi LIKE '10.48550/%' OR resolved_from LIKE '10.48550/%'"),
         "errors": "FROM alert_resolve WHERE match_note LIKE 'error: %'"}


def forget(conn: sqlite3.Connection, step: str) -> int:
    """Removes the cached results that `step` took part in (`--redo`), so the next pass resolves them again.
    Returns how many were removed."""
    if step not in REDO_STEPS:
        raise ValueError(f"unknown step {step!r}; one of {', '.join(REDO_STEPS)}")
    rows = _ROWS[step]
    n = int(conn.execute("SELECT COUNT(*) " + rows).fetchone()[0])
    conn.execute("DELETE " + rows)
    conn.commit()
    return n


OVERRIDE_COLUMNS = ("link", "raw alert title", "action", "reason")


@dataclass
class OverrideReport:
    set: Counter = field(default_factory=Counter)        # listings set, per action kind
    problems: List[str] = field(default_factory=list)    # rows that changed nothing, and why


def _manual(res: Resolution, reason: str) -> Resolution:
    note = f"manual: {reason}" if reason else "manual"
    return Resolution(res.match, res.cand, f"{note}; {res.note}" if res.note else note, res.resolved_from,
                      res.score, res.rank, res.preprint_doi, res.rec)


def override(conn: sqlite3.Connection, rows: Sequence[Dict[str, str]], resolver: Resolver,
             now: Callable[[], datetime]) -> OverrideReport:
    """Sets the cached result of the listings each row names (`--override`); see the module notes."""
    report = OverrideReport()
    sink = cache_sink(conn, now)
    for n, row in enumerate(rows, start=2):
        link, title = row.get("link") or "", row.get("raw alert title") or ""
        action, reason = (row.get("action") or "").strip(), (row.get("reason") or "").strip()
        # A listing with no link has NULL or an empty string there, and the sheet shows either as an empty cell.
        keys = conn.execute("SELECT msg_uid, idx, raw_title, raw_authors_venue FROM alert_listings "
                            "WHERE COALESCE(resolved_url, '') = ? AND raw_title = ?", (link, title)).fetchall()
        if not keys:
            report.problems.append(f"row {n}: no listing has this link and title")
            continue
        kind = action.split(":", 1)[0].lower()
        if kind == "keep":
            report.set["keep"] += len(keys)
            continue
        if kind == "unmatched":
            res: Optional[Resolution] = Resolution(UNMATCHED)
        elif kind == "doi":
            doi = normalize_doi(action.split(":", 1)[1])
            found = resolver.by_link(f"https://doi.org/{doi}") if doi else None
            res = resolver.finish(found) if found is not None and found.cand is not None else None
        elif kind == "title":
            line = split_author_line(keys[0]["raw_authors_venue"] or "")
            found = resolver.by_title(action.split(":", 1)[1].strip(), line.first_surname, None)
            res = resolver.finish(found) if found.cand is not None else None
        else:
            report.problems.append(f"row {n}: unknown action {action!r} (keep, unmatched, doi:..., title:...)")
            continue
        if res is None:
            report.problems.append(f"row {n}: {action} gives no paper; nothing changed")
            continue
        for key in keys:
            # Rated but never demoted: a reviewer's judgement stands, even on a match the flag doubts.
            manual = _manual(res, reason)
            sink((key["msg_uid"], key["idx"]), replace(manual, confidence=tier_of(key, manual)))
        report.set[kind] += len(keys)
    conn.commit()
    return report


class _GiveWay(Exception):
    """A scheduled run is waiting for the discovery lock: stop after the chunk in hand."""


def _log(conn: sqlite3.Connection, started: datetime, report: MatchReport, outcome: str, listings: int) -> None:
    data = {"services": dict(report.services), "seconds": {k: round(v, 1) for k, v in report.seconds.items()},
            "pages_answered": dict(report.pages_answered),
            "pages_blocked": dict(report.pages_blocked), "stopped": report.stopped}
    conn.execute("INSERT OR REPLACE INTO alert_resolve_runs (started, ended, listings, outcome, counts) "
                 "VALUES (?,?,?,?,?)", (started.isoformat(), datetime.now(timezone.utc).isoformat(), listings, outcome,
                                        json.dumps(data)))
    conn.commit()


@dataclass
class ApplyReport:
    updated: int = 0                   # listings that took a new result
    moved: int = 0                     # alert sightings moved to another candidate
    dropped: int = 0                   # alert sightings removed (the listing is ignored now, or had no run)
    deleted: List[int] = field(default_factory=list)      # candidates deleted, left with no sighting
    kept: List[int] = field(default_factory=list)         # left with no sighting but judged, shown or labelled
    linked: int = 0
    merges: Counter = field(default_factory=Counter)
    refused: Optional[str] = None


_COLS = ("match", "match_score", "doi", "record", "match_note", "resolved_from", "confidence")


def _cached(column: str) -> str:
    """The cache's value of a column; its record is the listing's where the tidy cleared the cache's equal copy,
    so a cleared record neither reads as a change nor is written over the listing's."""
    return RESOLVE_RECORD if column == "record" else f"r.{column}"


def _changed_rows(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    sql = ("SELECT l.*, m.msg_uid AS message, " + ", ".join(f"{_cached(c)} AS r_{c}" for c in _COLS) +
           " FROM alert_listings l JOIN alert_resolve r USING (msg_uid, idx) LEFT JOIN alert_messages m USING (msg_uid) "
           "WHERE " + " OR ".join(f"l.{c} IS NOT {_cached(c)}" for c in _COLS) + " ORDER BY l.msg_uid, l.idx")
    return conn.execute(sql).fetchall()


def _judged(conn: sqlite3.Connection, cid: int) -> bool:
    """Triaged, shown or labelled, or in a Batch API request still out (its verdict would come back to nothing).
    A store from before one of these tables existed has nothing judged in it."""
    for table in ("triage", "shown", "labels"):
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone() is None:
            continue
        if conn.execute(f"SELECT 1 FROM {table} WHERE cand_id = ? LIMIT 1", (cid,)).fetchone():
            return True
    return cid in pending_batch_ids(conn)


def pending_batch_ids(conn: sqlite3.Connection) -> set:
    """Candidates in a triage batch submitted or being submitted, whose answers are still to come."""
    try:
        rows = conn.execute("SELECT cand_ids FROM triage_batches WHERE status IN ('submitted', 'submitting')").fetchall()
    except sqlite3.OperationalError:
        return set()            # no triage tables yet
    return {int(c) for r in rows for c in json.loads(r[0] or "[]")}


def apply(conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], now: datetime, partial: bool = False) -> ApplyReport:
    """The cache applied to the listings (module docstring)."""
    report = ApplyReport()
    done, total = counts(conn)
    if done < total and not partial:
        report.refused = (f"{total - done:,} listings are not resolved yet; run the pass to the end, or --partial to "
                          "apply what is resolved")
        return report
    touched: set = set()
    for row in _changed_rows(conn):
        key = (row["msg_uid"], row["idx"])
        # Read afresh: a merge earlier in this loop may have moved the listing to its published version.
        current = conn.execute("SELECT cand_id FROM alert_listings WHERE msg_uid = ? AND idx = ?", key).fetchone()
        new = {c: row[f"r_{c}"] for c in _COLS}
        paper_changed = row["doi"] != new["doi"] or (row["match"] == IGNORED) != (new["match"] == IGNORED) \
            or row["match"] is None
        conn.execute("UPDATE alert_listings SET " + ", ".join(f"{c} = ?" for c in _COLS) + " WHERE msg_uid = ? AND idx = ?",
                     (*new.values(), *key))
        report.updated += 1
        old = current["cand_id"] if current is not None else None
        if not paper_changed or old is None:
            continue
        conn.execute("UPDATE alert_listings SET cand_id = NULL WHERE msg_uid = ? AND idx = ?", key)
        touched.add(int(old))
        sighting = conn.execute("SELECT run_id FROM sightings WHERE cand_id = ? AND feed = ? AND detail = ?",
                                (old, ALERT_FEED, row["msg_uid"])).fetchone()
        still = conn.execute("SELECT 1 FROM alert_listings WHERE msg_uid = ? AND cand_id = ?", (row["msg_uid"], old)).fetchone()
        if sighting is not None and still is None:
            conn.execute("DELETE FROM sightings WHERE cand_id = ? AND feed = ? AND detail = ?", (old, ALERT_FEED,
                                                                                                 row["msg_uid"]))
        if new["match"] == IGNORED or sighting is None or not sighting["run_id"]:
            report.dropped += sighting is not None and still is None
            continue
        fresh = conn.execute("SELECT * FROM alert_listings WHERE msg_uid = ? AND idx = ?", key).fetchone()
        cid = upsert(conn, listing_candidate(fresh), ALERT_FEED, row["msg_uid"], sighting["run_id"], now,
                     moved=report.merges, commit=False)
        conn.execute("UPDATE alert_listings SET cand_id = ? WHERE msg_uid = ? AND idx = ?", (cid, *key))
        report.moved += 1
    for cid in sorted(touched):
        if conn.execute("SELECT 1 FROM candidates WHERE cand_id = ?", (cid,)).fetchone() is None:
            continue                   # merged into its published version already
        if conn.execute("SELECT 1 FROM sightings WHERE cand_id = ? LIMIT 1", (cid,)).fetchone():
            continue
        if _judged(conn, cid):
            report.kept.append(cid)
            continue
        for table in ("scores", "backlog_members", "triage_failures", "trial_samples", "trial_verdicts",
                      "reading_ticks"):
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone():
                conn.execute(f"DELETE FROM {table} WHERE cand_id = ?", (cid,))
        conn.execute("DELETE FROM candidates WHERE cand_id = ?", (cid,))
        report.deleted.append(cid)
    # Committed once, after the links and the library flags: a stop anywhere above keeps nothing.
    report.linked = link_listings(conn, commit=False)
    mark_in_library(conn, items, commit=False)
    conn.commit()
    return report


__all__ = ["ApplyReport", "CHUNK", "DONE", "GAVE_WAY", "LIMIT", "PassResult", "STOPPED", "apply", "cache_sink",
           "counts", "progress_line", "run_pass"]
