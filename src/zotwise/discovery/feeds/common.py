"""What every feed shares: the window, the clients, the result it fills, and cursor paging.

A feed fills a FeedResult as it goes, so when a request fails part way the records fetched before the
failure are still stored; the runner catches the failure, reports it in one line and goes on to the next feed.
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Set, Tuple

from ...net.http import JsonClient, NetworkError
from ..store import Candidate
from ..worktypes import kept_type

CROSSREF_ROWS = 1000      # Crossref's largest page
OPENALEX_PER_PAGE = 100   # OpenAlex's largest page
EUROPEPMC_PAGE = 1000     # Europe PMC's largest page


@dataclass(frozen=True)
class Window:
    """Works from `start` to `end` (both dates, inclusive)."""

    start: date
    end: date


@dataclass(frozen=True)
class Clients:
    """The shared clients, one per service; each is a `JsonClient` (net.HttpClient in a real run)."""

    crossref: JsonClient
    openalex: JsonClient
    europepmc: JsonClient
    # Semantic Scholar, for the s2_recs feed only (weekly); None where no run needs it (backfill, plans).
    s2: Optional[JsonClient] = None


@dataclass
class FeedResult:
    """One feed's harvest: (candidate, sighting detail) records, deduplicated by DOI within the feed.

    With `drop_types` (the `types` cut on) a record of a type discovery does not keep is dropped
    on arrival and counted in `dropped_type`.
    """

    feed: str
    records: List[Tuple[Candidate, str]] = field(default_factory=list)
    requests: int = 0
    error: Optional[str] = None
    # Why the feed's service refuses further calls this run: "blocked" (Crossref 403) or "budget" (OpenAlex's
    # daily floor); None otherwise. The backfill stops that service's feeds on it.
    stop: Optional[str] = None
    drop_types: bool = False
    dropped_type: int = 0
    # DOIs the feed dropped as retracted (findpapers drops them itself): not sighted, but a stored candidate with
    # one of them gets its `retracted` flag raised.
    retracted_dois: List[str] = field(default_factory=list)
    _dois: Set[str] = field(default_factory=set, repr=False)
    _pairs: Set[Tuple[str, str]] = field(default_factory=set, repr=False)

    def add(self, cand: Optional[Candidate], detail: str, per_detail: bool = False) -> None:
        """`per_detail` (the citation feed): one sighting per (DOI, detail), so a work citing two seeds is
        sighted under each; otherwise one per DOI."""
        if cand is None:
            return
        if self.drop_types and not kept_type(cand.work_type):
            self.dropped_type += 1
            return
        if cand.doi and per_detail:
            if (cand.doi, detail) in self._pairs:
                return
            self._pairs.add((cand.doi, detail))
        elif cand.doi:
            if cand.doi in self._dois:
                return   # the same work under a second ISSN, topic batch or query: one sighting is enough
            self._dois.add(cand.doi)
        self.records.append((cand, detail))


def _get(client: JsonClient, result: FeedResult, url: str, params: Mapping[str, str]) -> Dict[str, Any]:
    result.requests += 1
    body = client.get(url, params)
    if body is None:
        # A list endpoint answering 404 is a failed request, never "no works".
        raise NetworkError(f"HTTP 404 from {url} (list endpoint)", outage=False, status=404)
    return body


def crossref_pages(client: JsonClient, result: FeedResult, url: str,
                   params: Mapping[str, str]) -> Iterator[Dict[str, Any]]:
    """Every item of a Crossref list query, by deep paging (`cursor`, `rows=1000`)."""
    cursor = "*"
    while True:
        body = _get(client, result, url, {**params, "rows": str(CROSSREF_ROWS), "cursor": cursor})
        message = body.get("message") or {}
        items = message.get("items") or []
        yield from items
        next_cursor = message.get("next-cursor")
        if len(items) < CROSSREF_ROWS or not next_cursor:
            return
        cursor = next_cursor


def openalex_pages(client: JsonClient, result: FeedResult, url: str,
                   params: Mapping[str, str]) -> Iterator[Dict[str, Any]]:
    """Every work of an OpenAlex list query, by cursor paging (`per-page=100`)."""
    cursor = "*"
    while True:
        body = _get(client, result, url, {**params, "per-page": str(OPENALEX_PER_PAGE), "cursor": cursor})
        works = body.get("results") or []
        yield from works
        next_cursor = (body.get("meta") or {}).get("next_cursor")
        if not works or not next_cursor:
            return
        cursor = next_cursor


def europepmc_pages(client: JsonClient, result: FeedResult, url: str,
                    params: Mapping[str, str]) -> Iterator[Dict[str, Any]]:
    """Every result of a Europe PMC search, by `cursorMark` paging; the last page repeats its cursor."""
    cursor = "*"
    while True:
        body = _get(client, result, url, {**params, "pageSize": str(EUROPEPMC_PAGE), "cursorMark": cursor})
        found = (body.get("resultList") or {}).get("result") or []
        yield from found
        following = body.get("nextCursorMark")
        if not found or not following or following == cursor:
            return
        cursor = following


def openalex_dates(window: Window, bounded: bool) -> str:
    """The OpenAlex publication-date filter: the start only (weekly), or both ends (the backfill, 12.1)."""
    dates = f"from_publication_date:{window.start.isoformat()}"
    return dates + (f",to_publication_date:{window.end.isoformat()}" if bounded else "")


def batches(values: List[str], size: int) -> List[List[str]]:
    return [values[i:i + size] for i in range(0, len(values), size)]


Feed = Callable[..., None]
