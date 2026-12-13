"""The citation feed: new papers citing recent library additions.

zotwise's own OpenAlex call, not findpapers: `filter=cites:<W1>|<W2>|...,from_publication_date:<d>`, up to
IDS_PER_REQUEST seed IDs a request, cursor paging, `select` with `referenced_works` (so records need no
enrichment), the kept types asked for when the `types` cut is on, as the topic feed does. Seeds
(recent_seeds.py): library items added in the last 90 days with a DOI, each by its OpenAlex ID from the library
lookup. A seed whose ID is due is looked up first through that same lookup, so a paper added this
week is not skipped only because no `discovery library-abstracts` ran since; a seed still without one is skipped
and counted, and asked again after RETRY_NONE_SEED_DAYS rather than RETRY_NONE_DAYS while it is a seed. Seeds are grouped by their
`since` (the run's window start on a seed's first ok run, its last ok run less the overlap after that). The sighting detail is the seed DOI each record cites, read from its `referenced_works`,
one sighting per seed it cites; a work that lists none of its request's seeds (a merged or renumbered seed
record, a cut-short reference list) gets the detail UNATTRIBUTED and is counted. A seed's `findpapers_seeds` row is written once its chunk's pages all
succeeded. BudgetExhausted stops the feed for the run, as for the topic feed.
"""

import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Sequence

from ...net.http import BudgetExhausted
from ...net.services import OPENALEX_API
from ..library_oa import _due, lookup
from ..recent_seeds import Seed, citation_since, last_ok, pick_recent, record_ok
from ..records import OPENALEX_SELECT, from_openalex
from ..store import RETRY_NONE_SEED_DAYS
from ..worktypes import OPENALEX_TYPE_FILTER, kept_type
from .common import Clients, FeedResult, openalex_pages

NAME = "citation"
IDS_PER_REQUEST = 50
UNATTRIBUTED = "unattributed"   # sighting detail of a citing work whose referenced_works lists no seed


@dataclass
class CitationStats:
    """What the feed did, for its report lines and `runs.counts`."""

    seeds: int = 0
    not_journal: int = 0        # recent additions left out for not being journal articles
    first_run: int = 0          # seeds on their first ok run (from the window start)
    no_id: int = 0              # seeds OpenAlex has no ID for: skipped
    looked_up: int = 0          # seed DOIs asked of the library lookup this run
    returned: int = 0           # citing works returned
    unattributed: int = 0       # citing works listing none of their request's seeds, each once
    sightings: Dict[str, int] = field(default_factory=dict)

    def lines(self) -> List[str]:
        if not self.seeds:
            return ["citation: skipped, no journal article with a DOI added in the last 90 days"
                    + (f" ({self.not_journal} not journal articles skipped)" if self.not_journal else "")]
        skipped = f"{self.not_journal} not journal articles skipped, " if self.not_journal else ""
        return [f"citation: seeds {self.seeds} ({skipped}{self.first_run} first run, {self.no_id} without an OpenAlex ID "
                f"skipped; {self.looked_up} IDs looked up); {self.returned} citing works, {self.unattributed} "
                f"unattributed"]


def seed_ids(clients: Clients, conn: sqlite3.Connection, seeds: Sequence[Seed], now: datetime,
             result: FeedResult, stats: CitationStats) -> Dict[str, str]:
    """Seed DOI -> short OpenAlex ID, after looking up the seeds whose ID is due."""
    due = _due(conn, "library_topics", "openalex_id", [s.doi for s in seeds], now, RETRY_NONE_SEED_DAYS)
    if due:
        found = lookup(clients.openalex, conn, due, now, "citation seeds (OpenAlex)")
        result.requests += found.requests
        stats.looked_up = found.done
        if found.budget_stop:
            raise BudgetExhausted(found.stopped or "OpenAlex budget low", None)
    wanted = [s.doi for s in seeds]
    rows = conn.execute(f"SELECT doi, openalex_id FROM library_topics WHERE openalex_id IS NOT NULL AND doi IN "
                        f"({', '.join('?' * len(wanted))})", wanted).fetchall()
    return {str(r[0]): str(r[1]) for r in rows}


def citation_feed(clients: Clients, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], now: datetime,
                  overlap_days: int, result: FeedResult, stats: CitationStats, types_cut: bool = False,
                  window_start: Optional[date] = None) -> None:
    """`window_start`: the run's; a seed's first request starts there (today when not given)."""
    today = now.date()
    pick = pick_recent(items, today)
    seeds = pick.seeds
    stats.seeds, stats.not_journal = len(seeds), pick.not_journal
    if not seeds:
        return
    ids = seed_ids(clients, conn, seeds, now, result, stats)
    previous = last_ok(conn, NAME)
    groups: Dict[date, List[Seed]] = {}
    for seed in seeds:
        if seed.doi not in ids:
            stats.no_id += 1
            continue
        stats.first_run += seed.doi not in previous
        groups.setdefault(citation_since(previous.get(seed.doi), window_start or today, overlap_days),
                          []).append(seed)
    types = f",{OPENALEX_TYPE_FILTER}" if types_cut else ""
    for since in sorted(groups):
        group = groups[since]
        for chunk in (group[i:i + IDS_PER_REQUEST] for i in range(0, len(group), IDS_PER_REQUEST)):
            by_id = {ids[s.doi]: s.doi for s in chunk}
            found = {s.doi: 0 for s in chunk}
            params = {"filter": f"cites:{'|'.join(by_id)},from_publication_date:{since.isoformat()}{types}",
                      "select": OPENALEX_SELECT}
            for work in openalex_pages(clients.openalex, result, f"{OPENALEX_API}/works", params):
                _take(work, by_id, found, result, stats)
            for doi, n in found.items():
                record_ok(conn, doi, NAME, now, n)


def _take(work: Dict[str, Any], by_id: Dict[str, str], found: Dict[str, int], result: FeedResult,
          stats: CitationStats) -> None:
    """One citing work, sighted once per seed of this chunk it cites, or once as UNATTRIBUTED when its
    referenced_works lists none of them (never credited to an arbitrary seed)."""
    stats.returned += 1
    cand = from_openalex(work)
    if cand is None:
        return
    if result.drop_types and not kept_type(cand.work_type):
        result.dropped_type += 1     # counted once, however many seeds it cites
        return
    cited = [by_id[w] for w in cand.referenced_works or () if w in by_id]
    if not cited:
        before = len(result.records)
        result.add(cand, UNATTRIBUTED, per_detail=True)
        stats.unattributed += len(result.records) > before   # counted once, like its one sighting
        return
    for doi in dict.fromkeys(cited):
        found[doi] += 1
        stats.sightings[doi] = stats.sightings.get(doi, 0) + 1
        result.add(cand, doi, per_detail=True)
