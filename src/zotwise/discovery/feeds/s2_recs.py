"""The `s2_recs` feed: Semantic Scholar recommendations from saves
and ticks.

Seeds (discovery/s2.py) go by `paperId`, so seed DOIs are looked up first (cached in `s2_ids`). Then one
`POST /recommendations/v1/papers/` with both ID lists, `limit=500`. No date window: the API chooses its pool,
and the report gives the spread of publication years. Weekly only. With no positive seed, no ID is looked up
at all; with no positive seed that has a paperId the feed is skipped with one line, not an error; a Semantic Scholar failure fails this feed only.
Rate 1 req/s, 1 in flight, with or without a key; the key goes in the `x-api-key` header.
"""

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Sequence

from ...net.http import NetworkError
from ..records import from_semanticscholar
from ..s2 import Seeds, paper_ids, seeds
from .common import Clients, FeedResult

NAME = "s2_recs"
DETAIL = "recs"
RECS_URL = "https://api.semanticscholar.org/recommendations/v1/papers/"
RECS_LIMIT = 500
RECS_FIELDS = "paperId,externalIds,title,abstract,venue,year,publicationDate,authors,publicationTypes,journal"
NO_IDS_LINE = "s2_recs: skipped, no positive seed with a Semantic Scholar ID"
NO_KEY_LINE = "s2_recs: no Semantic Scholar key: shared pool, add s2_api_key (setup 3)"


@dataclass
class S2Stats:
    """What the feed did, for its report lines and `runs.counts`."""

    seeds_pos: int = 0
    seeds_neg: int = 0
    from_saves: int = 0
    from_library: int = 0
    pos_with_id: int = 0
    neg_with_id: int = 0
    lookups: int = 0           # paper batch requests made
    looked_up: int = 0         # DOIs asked about
    returned: int = 0          # recommendations returned
    no_title: int = 0          # skipped: no title to judge them by
    years: Dict[str, int] = field(default_factory=dict)
    keyless: bool = False
    skipped: bool = False

    def lines(self, this_year: int) -> List[str]:
        if self.skipped:
            # One line for the skip, with the seed counts that explain it.
            out = [f"{NO_IDS_LINE} (positive {self.seeds_pos}, negative {self.seeds_neg})"]
            return out + ([NO_KEY_LINE] if self.keyless else [])
        out = [f"s2_recs: seeds positive {self.seeds_pos} ({self.from_saves} saves, {self.from_library} library; "
               f"{self.pos_with_id} with an ID), negative {self.seeds_neg} ({self.neg_with_id} with an ID); "
               f"ID lookups {self.looked_up} in {self.lookups} requests"]
        out.append(f"s2_recs: {self.returned} recommendations"
                   + (f", {self.no_title} without a title skipped" if self.no_title else "")
                   + f"; {year_spread(self.years, this_year)}")
        if self.keyless:
            out.append(NO_KEY_LINE)
        return out


def year_spread(years: Dict[str, int], this_year: int) -> str:
    """`years: 2026 210, 2025 160, 2024 and older 130` (and `no year N` when some have none)."""
    older = sum(n for y, n in years.items() if y.isdigit() and int(y) <= this_year - 2)
    parts = [f"{y} {years.get(str(y), 0)}" for y in (this_year, this_year - 1)]
    parts.append(f"{this_year - 2} and older {older}")
    newer = sum(n for y, n in years.items() if y.isdigit() and int(y) > this_year)
    if newer:
        parts.insert(0, f"after {this_year} {newer}")
    if years.get("none"):
        parts.append(f"no year {years['none']}")
    return "years: " + ", ".join(parts)


def _recommend(clients: Clients, result: FeedResult, pos: Sequence[str], neg: Sequence[str]) -> List[Any]:
    assert clients.s2 is not None
    result.requests += 1
    body = clients.s2.post(RECS_URL, {"limit": str(RECS_LIMIT), "fields": RECS_FIELDS},
                           {"positivePaperIds": list(pos), "negativePaperIds": list(neg)})
    if not isinstance(body, dict) or not isinstance(body.get("recommendedPapers"), list):
        raise NetworkError(f"Semantic Scholar recommendations answered without recommendedPapers: {RECS_URL}",
                           outage=False)
    return list(body["recommendedPapers"])


def s2_recs_feed(clients: Clients, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], now: datetime,
                 result: FeedResult, stats: S2Stats, keyless: bool) -> None:
    """Seeds, their IDs, then one recommendations call; each paper into `result` (types cut on arrival)."""
    if clients.s2 is None:
        raise NetworkError("no Semantic Scholar client in this run", outage=False)
    stats.keyless = keyless
    chosen: Seeds = seeds(conn, items)
    stats.seeds_pos, stats.seeds_neg = len(chosen.positive), len(chosen.negative)
    stats.from_saves, stats.from_library = chosen.from_saves, chosen.from_library
    if not chosen.positive:
        # Negatives alone cannot ask for recommendations, so looking their IDs up would be wasted requests.
        stats.skipped = True
        return
    lookup = paper_ids(clients.s2, conn, [*chosen.positive, *chosen.negative], now)
    stats.lookups, stats.looked_up = lookup.requests, lookup.asked
    result.requests += lookup.requests
    pos = [lookup.ids[d] for d in chosen.positive if d in lookup.ids]
    neg = [lookup.ids[d] for d in chosen.negative if d in lookup.ids]
    stats.pos_with_id, stats.neg_with_id = len(pos), len(neg)
    if not pos:
        stats.skipped = True
        return
    papers = _recommend(clients, result, pos, neg)
    stats.returned = len(papers)
    for paper in papers:
        cand = from_semanticscholar(paper) if isinstance(paper, dict) else None
        if cand is None:
            stats.no_title += 1
            continue
        key = str(cand.year) if cand.year is not None else "none"
        stats.years[key] = stats.years.get(key, 0) + 1
        result.add(cand, DETAIL)
