"""Key citation strings to DOIs through Crossref, and the Crossref cache rules.

A matched string is never re-queried; an unmatched one after 90 days, or at once when its verdict
was made under an older RULE_VERSION of the matching rules. A network failure
leaves the string uncached, never cached as unmatched.
"""

import hashlib
import json
import logging
import sqlite3
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Union

from ..console import tracked
from .cache import age_days
from ..net.limits import Prefetch
from .client import CROSSREF_API, Blocked, JsonClient, NetworkError, workers_of
from .match import BIBLIOGRAPHIC, PRINTED_DOI, RULE_VERSION, CrossrefWork, check, extract_doi, work_from_message

logger = logging.getLogger(__name__)

RETRY_DAYS = 90
STOP_AFTER_FAILURES = 3
MATCHED, UNMATCHED = "matched", "unmatched"
_SELECT = ("DOI,title,author,issued,published-print,published-online,volume,page,article-number,score,"
           "type,update-to")


@dataclass
class ResolveStats:
    queried: int = 0
    matched: int = 0
    unmatched: int = 0
    failed: int = 0           # failed lookups; those strings stay uncached
    stopped: Optional[str] = None


def string_hash(reference_string: str) -> str:
    return hashlib.sha256(reference_string.encode("utf-8")).hexdigest()


def _failed_before(conn: Optional[sqlite3.Connection]) -> set:
    """Hashes of strings whose last lookup failed for a reason other than an outage."""
    if conn is None:
        return set()
    try:
        return {r[0] for r in conn.execute("SELECT ref_hash FROM failed")}
    except sqlite3.OperationalError:
        return set()   # a read-only cache from before the table


def pending(strings: Iterable[str], conn: Optional[sqlite3.Connection], now: datetime,
            retry_days: int = RETRY_DAYS) -> List[str]:
    """Distinct strings, first occurrence order, that are uncached, unmatched for 90+ days, or
    unmatched under an older rule version (NULL is the first run's rules). Strings whose last lookup
    failed for a reason other than an outage come after all the others."""
    cached: Dict[str, sqlite3.Row] = {}
    failed = _failed_before(conn)
    if conn is not None:
        # A read-only cache from before rule versions has no such column: every verdict there is version 1.
        has_version = any(r[1] == "rule_version" for r in conn.execute("PRAGMA table_info(strings)"))
        version = "rule_version" if has_version else "NULL AS rule_version"
        cached = {r["ref_hash"]: r for r in
                  conn.execute(f"SELECT ref_hash, status, queried_at, {version} FROM strings")}
    out: List[str] = []
    seen = set()
    for text in strings:
        h = string_hash(text)
        if h in seen:
            continue
        seen.add(h)
        row = cached.get(h)
        if row is None or (row["status"] == UNMATCHED and (age_days(row["queried_at"], now) >= retry_days
                                                            or (row["rule_version"] or 1) < RULE_VERSION)):
            out.append(text)
    return [t for t in out if string_hash(t) not in failed] + [t for t in out if string_hash(t) in failed]


def _row(text: str, status: str, rule: str, work: Optional[CrossrefWork], reason: Optional[str],
         checks: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return {"ref_hash": string_hash(text), "reference_string": text, "status": status,
            "doi": work.doi if status == MATCHED and work else None, "rule": rule,
            "score": work.score if work else None, "reason": reason,
            "checks": json.dumps(checks, ensure_ascii=False) if checks is not None else None,
            "cr_doi": work.doi if work else None, "cr_title": work.title if work else None,
            "cr_family": work.family if work else None, "cr_year": work.year if work else None,
            "cr_volume": work.volume if work else None, "cr_page": work.first_page if work else None,
            "cr_article": work.article_number if work else None, "rule_version": RULE_VERSION,
            "cr_type": work.kind if work else None, "cr_update": int(work.update_to) if work else None}


def resolve_one(client: JsonClient, text: str) -> Dict[str, Any]:
    """One string to a cache row. Raises NetworkError, so a failure is never cached."""
    doi = extract_doi(text)
    if doi:
        # Rule 1: a printed DOI is looked up, then checked; a failed check is unmatched, no search.
        body = client.get(f"{CROSSREF_API}/works/{urllib.parse.quote(doi, safe='')}", {})
        if body is None or not body.get("message"):
            return _row(text, UNMATCHED, PRINTED_DOI, None, "printed_doi_not_in_crossref", None)
        work = work_from_message(body["message"])
        rule = PRINTED_DOI
    else:
        body = client.get(f"{CROSSREF_API}/works",
                          {"query.bibliographic": text, "rows": "1", "select": _SELECT})
        items = ((body or {}).get("message") or {}).get("items") or []
        if not items:
            return _row(text, UNMATCHED, BIBLIOGRAPHIC, None, "no_hit", None)
        work = work_from_message(items[0])
        rule = BIBLIOGRAPHIC
    verdict = check(text, work, rule)
    return _row(text, MATCHED if verdict.accepted else UNMATCHED, rule, work, verdict.reason, verdict.checks)


def _store(conn: sqlite3.Connection, row: Dict[str, Any], now: datetime) -> None:
    row = {**row, "queried_at": now.isoformat()}
    cols = list(row)
    conn.execute(f"INSERT INTO strings ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
                 f"ON CONFLICT(ref_hash) DO UPDATE SET "
                 + ", ".join(f"{c}=excluded.{c}" for c in cols if c != "ref_hash"), [row[c] for c in cols])
    conn.execute("DELETE FROM failed WHERE ref_hash = ?", (row["ref_hash"],))
    conn.commit()


def _mark_failed(conn: sqlite3.Connection, text: str, reason: str, now: datetime) -> None:
    conn.execute("INSERT INTO failed (ref_hash, failed_at, reason) VALUES (?, ?, ?) ON CONFLICT(ref_hash) "
                 "DO UPDATE SET failed_at=excluded.failed_at, reason=excluded.reason",
                 (string_hash(text), now.isoformat(), reason))
    conn.commit()


def _attempt(client: JsonClient, text: str) -> Union[Dict[str, Any], NetworkError]:
    """One string's row, or the failure: a worker thread returns it, so the loop decides in order."""
    try:
        return resolve_one(client, text)
    except NetworkError as exc:
        return exc


def resolve_strings(client: JsonClient, strings: List[str], conn: sqlite3.Connection, now: datetime) -> ResolveStats:
    """Resolve each string; lookups run concurrently up to the client's in-flight cap, and rows are
    stored one by one in string order on this thread, so the cache is what a sequential run would leave.
    Only outages (transport, 429, 5xx) in a row count toward the stop, and any answer in between resets the
    count; a Crossref block (403) stops at once; any other failure is noted so the string waits for the end
    of the next run's queue."""
    stats = ResolveStats()
    consecutive = 0
    results = Prefetch(lambda t: _attempt(client, t), strings, workers_of(client))
    for index, text in enumerate(tracked(strings, "references (Crossref)")):
        row = results[index]
        if isinstance(row, Blocked):
            stats.failed += 1
            stats.stopped = str(row)
            logger.warning("refs-crossref stopped: %s", stats.stopped)
            return stats
        if isinstance(row, NetworkError):
            exc = row
            stats.failed += 1
            logger.warning("refs-crossref failed, left uncached: %s", exc)
            if not exc.outage:
                # Crossref answered, so the outages either side of this one are not back to back.
                consecutive = 0
                _mark_failed(conn, text, str(exc), now)
                continue
            consecutive += 1
            if consecutive >= STOP_AFTER_FAILURES:
                stats.stopped = f"Crossref unreachable after {consecutive} failed requests: {exc}"
                logger.warning("refs-crossref stopped: %s", stats.stopped)
                return stats
            continue
        consecutive = 0
        _store(conn, row, now)
        stats.queried += 1
        if row["status"] == MATCHED:
            stats.matched += 1
        else:
            stats.unmatched += 1
    return stats
