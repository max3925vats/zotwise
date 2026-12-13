"""Seeds of the `citation` and `s2_similar` feeds: recent library additions with a DOI.

A library item can seed (weekly and explore alike, through `seed_skip`) only when it is a journal article
(Zotero's `journalArticle`: books, chapters, theses, preprints, conference papers and the rest never seed, their
citers and look-alikes being too far from what the library reads), is in the current inventory, is not a
Reference paper (unless explore names its collection on purpose) and has a DOI. A weekly seed is such an item
added to Zotero (`date_added`) in the last SEED_DAYS days, newest first. A seed that stops qualifying keeps its
`findpapers_seeds` rows; it is just not asked again.
`findpapers_seeds` records each seed's last ok request per feed and the papers it found: `citation` asks every
seed each week, from the run's window start on its first ok run and from its last ok run less the overlap after
that; `s2_similar` asks a seed once (a row means done), for papers published from the window start. The weekly run
pulls only new papers: older papers that cite or resemble a new seed are left to explore.
"""

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Set

from .reference import REFERENCE
from .store import normalize_doi

SEED_DAYS = 90
SEED_TYPE = "journalArticle"
# Why an item cannot seed, as `seed_skip` says it.
NOT_JOURNAL, IS_REFERENCE, NO_DOI = "not a journal article", "Reference", "no DOI"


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


def seed_skip(item: Dict[str, Any], allow_reference: bool = False) -> Optional[str]:
    """Why this inventory item cannot seed (NOT_JOURNAL, IS_REFERENCE, NO_DOI, checked in that order), or None
    when it can. Being in the inventory is the "in the library" rule: callers pass the current inventory."""
    if item.get("item_type") != SEED_TYPE:
        return NOT_JOURNAL
    if item.get(REFERENCE) and not allow_reference:
        return IS_REFERENCE
    if not normalize_doi(item.get("doi")):
        return NO_DOI
    return None


def as_seed(item: Dict[str, Any]) -> Seed:
    title = item.get("title")
    return Seed(str(normalize_doi(item.get("doi"))), title.strip() if isinstance(title, str) and title.strip()
                else None, _day(item.get("date_added")) or date.min)


@dataclass(frozen=True)
class SeedPick:
    seeds: List[Seed]
    not_journal: int        # recent additions with a DOI left out for not being journal articles


def pick_recent(items: Sequence[Dict[str, Any]], today: date) -> SeedPick:
    """The weekly seeds and how many recent additions the journal-only rule left out."""
    cutoff = today - timedelta(days=SEED_DAYS)
    found: Dict[str, Seed] = {}
    not_journal: Set[str] = set()
    for item in items:
        added = _day(item.get("date_added"))
        if added is None or added < cutoff:
            continue
        why = seed_skip(item)
        if why == NOT_JOURNAL and not item.get(REFERENCE) and normalize_doi(item.get("doi")):
            not_journal.add(str(normalize_doi(item.get("doi"))))
        if why is not None:
            continue
        seed = as_seed(item)
        if seed.doi not in found:
            found[seed.doi] = seed
    return SeedPick(sorted(found.values(), key=lambda s: s.added, reverse=True), len(not_journal - set(found)))


def recent_seeds(items: Sequence[Dict[str, Any]], today: date) -> List[Seed]:
    """Library items that may seed (`seed_skip`) added in the last SEED_DAYS days, newest first, one per DOI."""
    return pick_recent(items, today).seeds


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


def citation_since(previous: Optional[str], window_start: date, overlap_days: int) -> date:
    """The run's window start on a seed's first ok run; its last ok run less the overlap after that."""
    if previous is None:
        return window_start
    try:
        return datetime.fromisoformat(previous).date() - timedelta(days=overlap_days)
    except ValueError:
        return window_start


def record_ok(conn: sqlite3.Connection, doi: str, feed: str, now: datetime, found: int) -> None:
    conn.execute("INSERT OR REPLACE INTO findpapers_seeds (doi, feed, last_ok, found) VALUES (?, ?, ?, ?)",
                 (doi, feed, now.isoformat(), found))
