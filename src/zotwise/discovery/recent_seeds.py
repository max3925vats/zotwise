"""Seeds of the `citation` and `s2_similar` feeds: recent library additions with a DOI.

A seed is a library item added to Zotero (`date_added`) in the last SEED_DAYS days with a DOI, newest first.
`findpapers_seeds` records each seed's last ok request per feed and the papers it found: `citation` asks every
seed each week, from FIRST_YEARS back on its first ok run and from its last ok run less the overlap after
that; `s2_similar` asks a seed once (a row means done).
"""

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence

from .store import normalize_doi

SEED_DAYS = 90
FIRST_YEARS = 2


@dataclass(frozen=True)
class Seed:
    doi: str
    title: Optional[str]
    added: date


def _day(value: Any) -> Optional[date]:
    """The date part of an ISO date or timestamp; None when absent or unreadable."""
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def recent_seeds(items: Sequence[Dict[str, Any]], today: date) -> List[Seed]:
    """Library items with a DOI added in the last SEED_DAYS days, newest first, one per DOI."""
    cutoff = today - timedelta(days=SEED_DAYS)
    found: Dict[str, Seed] = {}
    for item in items:
        doi, added = normalize_doi(item.get("doi")), _day(item.get("date_added"))
        if not doi or added is None or added < cutoff or doi in found:
            continue
        title = item.get("title")
        found[doi] = Seed(doi, title.strip() if isinstance(title, str) and title.strip() else None, added)
    return sorted(found.values(), key=lambda s: s.added, reverse=True)


def years_back(today: date, years: int = FIRST_YEARS) -> date:
    """The same day `years` years ago (28 February for 29 February)."""
    try:
        return today.replace(year=today.year - years)
    except ValueError:
        return today.replace(year=today.year - years, day=28)


def last_ok(conn: Optional[sqlite3.Connection], feed: str) -> Dict[str, str]:
    """Seed DOI -> its last ok request time for this feed. Empty for a store without the table (a plan on an
    older store opened read-only)."""
    if conn is None:
        return {}
    try:
        rows = conn.execute("SELECT doi, last_ok FROM findpapers_seeds WHERE feed = ?", (feed,)).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {str(r[0]): str(r[1]) for r in rows if r[1]}


def citation_since(previous: Optional[str], today: date, overlap_days: int) -> date:
    """FIRST_YEARS back on a seed's first ok run; its last ok run less the overlap after that."""
    if previous is None:
        return years_back(today)
    try:
        return datetime.fromisoformat(previous).date() - timedelta(days=overlap_days)
    except ValueError:
        return years_back(today)


def record_ok(conn: sqlite3.Connection, doi: str, feed: str, now: datetime, found: int) -> None:
    conn.execute("INSERT OR REPLACE INTO findpapers_seeds (doi, feed, last_ok, found) VALUES (?, ?, ?, ?)",
                 (doi, feed, now.isoformat(), found))
