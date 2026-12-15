"""OpenAlex reference lists for every library item with a DOI."""

import json
import logging
import sqlite3
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from ..console import tracked
from .cache import age_days
from ..net.limits import Prefetch
from .client import OPENALEX_API, BudgetExhausted, JsonClient, NetworkError, workers_of

logger = logging.getLogger(__name__)

BATCH = 50
PER_PAGE = 200
REFETCH_DAYS = 180
STOP_AFTER_FAILURES = 3     # consecutive failed requests: treat as an outage and stop this stage
_SELECT = "id,doi,referenced_works,is_retracted"


@dataclass
class FetchStats:
    fetched: int = 0
    failed: int = 0           # items in a batch whose request failed; left uncached
    stopped: Optional[str] = None


def _short(openalex_id: str) -> str:
    return openalex_id.rsplit("/", 1)[-1]


def _bare_doi(doi: Optional[str]) -> Optional[str]:
    if not doi:
        return None
    doi = doi.lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if doi.startswith(prefix):
            doi = doi[len(prefix):]
    return doi


def due_reason(item: Dict[str, Any], row: Optional[sqlite3.Row], now: datetime,
               days: int = REFETCH_DAYS) -> Optional[str]:
    """Why an item with a DOI is due for a fetch, or None. A known work cached without the
    retraction flag (fetched before the flag was read) is due once, to fill the flag in. A Zotero version
    change alone (a tag or note edit) is not a reason: the reference list hangs on the DOI, and the 180-day
    refetch catches OpenAlex's own updates."""
    if row is None:
        return "new"
    if row["doi"] != item["doi"]:
        return "doi_changed"
    if age_days(row["fetched_at"], now) >= days:
        return f"{days}_days"
    # A read-only cache from before the column has no such key; that counts as unknown too.
    flag = row["is_retracted"] if "is_retracted" in row.keys() else None
    if row["work_id"] is not None and flag is None:
        return "no_retraction_flag"
    return None


def due_by_reason(items: List[Dict[str, Any]], conn: Optional[sqlite3.Connection],
                  now: datetime, days: int = REFETCH_DAYS) -> List[Tuple[Dict[str, Any], str]]:
    """Every library item with a DOI that is due, with the reason."""
    cached: Dict[str, sqlite3.Row] = {}
    if conn is not None:
        cached = {r["item_key"]: r for r in conn.execute("SELECT * FROM works")}
    out = []
    for item in items:
        if not item.get("doi"):
            continue
        reason = due_reason(item, cached.get(item["item_key"]), now, days)
        if reason:
            out.append((item, reason))
    return out


def due_items(items: List[Dict[str, Any]], conn: Optional[sqlite3.Connection], now: datetime,
              days: int = REFETCH_DAYS) -> List[Dict[str, Any]]:
    """Items with a DOI never fetched, whose DOI changed, fetched 180+ days ago, or cached without the
    retraction flag."""
    return [item for item, _ in due_by_reason(items, conn, now, days)]


def _store(conn: sqlite3.Connection, item: Dict[str, Any], work: Optional[Dict[str, Any]], now: datetime) -> None:
    refs = [_short(w) for w in (work or {}).get("referenced_works") or []]
    # The retraction flag, stored as given. No work, or a response without the field, stays NULL (unknown),
    # never 0, so "not retracted" is only ever OpenAlex's own answer.
    flag = (work or {}).get("is_retracted")
    conn.execute(
        """INSERT INTO works (item_key, doi, work_id, referenced_works, has_list, is_retracted, zotero_version,
           fetched_at) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(item_key) DO UPDATE SET doi=excluded.doi,
           work_id=excluded.work_id, referenced_works=excluded.referenced_works, has_list=excluded.has_list,
           is_retracted=excluded.is_retracted, zotero_version=excluded.zotero_version, fetched_at=excluded.fetched_at""",
        (item["item_key"], item["doi"], _short(work["id"]) if work and work.get("id") else None,
         json.dumps(refs), int(bool(refs)), int(flag) if isinstance(flag, bool) else None,
         item.get("version"), now.isoformat()))


def _alone(doi: str) -> bool:
    """A DOI that cannot sit inside a filter: `,` separates filters and `|` separates values."""
    return "," in doi or "|" in doi


def _keep(works: Dict[str, Dict[str, Any]], results: List[Dict[str, Any]]) -> None:
    for work in results:
        doi = _bare_doi(work.get("doi"))
        # Duplicate works for one DOI: keep the one with the longer reference list.
        if doi and len(work.get("referenced_works") or []) >= len((works.get(doi) or {}).get("referenced_works") or []):
            works[doi] = work


def _fetch_batch(client: JsonClient, dois: List[str]) -> Dict[str, Dict[str, Any]]:
    """DOI -> work for one filter request, paged until OpenAlex's count is reached.

    Raises:
        NetworkError: A failed request, a 404 from the list endpoint included (a failed fetch, never
            "not in OpenAlex").
    """
    works: Dict[str, Dict[str, Any]] = {}
    seen, page = 0, 1
    while True:
        # per-page at OpenAlex's maximum: a DOI can match more than one work.
        params = {"filter": "doi:" + "|".join(dois), "select": _SELECT, "per-page": str(PER_PAGE), "page": str(page)}
        body = client.get(f"{OPENALEX_API}/works", params)
        if body is None:
            raise NetworkError(f"HTTP 404 from {OPENALEX_API}/works (list endpoint)", outage=False, status=404)
        results = body.get("results") or []
        _keep(works, results)
        seen += len(results)
        count = (body.get("meta") or {}).get("count")
        if not results or not isinstance(count, int) or seen >= count:
            return works
        page += 1


def _fetch_one(client: JsonClient, doi: str) -> Dict[str, Dict[str, Any]]:
    """One DOI through the single-work endpoint; a 404 there is OpenAlex's answer: no such work."""
    body = client.get(f"{OPENALEX_API}/works/doi:{urllib.parse.quote(doi, safe='')}", {"select": _SELECT})
    return {} if body is None else {doi: body}


def _fetch(client: JsonClient, dois: List[str]) -> Dict[str, Dict[str, Any]]:
    """A batch, split in halves on a 400 (one DOI the filter cannot take), down to lone lookups."""
    if len(dois) == 1 and _alone(dois[0]):
        return _fetch_one(client, dois[0])
    try:
        return _fetch_batch(client, dois)
    except NetworkError as exc:
        if exc.outage or exc.status != 400:
            raise
        if len(dois) == 1:
            return _fetch_one(client, dois[0])
        mid = len(dois) // 2
        return {**_fetch(client, dois[:mid]), **_fetch(client, dois[mid:])}


def _attempt(client: JsonClient, batch: List[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Dict[str, Any]]],
                                                                      Optional[NetworkError]]:
    """One batch's works, or the failure: a worker thread returns it, so the loop decides in order."""
    try:
        return _fetch(client, [i["doi"] for i in batch]), None
    except NetworkError as exc:
        return None, exc


def fetch_lists(client: JsonClient, due: List[Dict[str, Any]], conn: sqlite3.Connection, now: datetime) -> FetchStats:
    """Up to 50 DOIs per request; a DOI with `,` or `|` alone. A DOI the answer does not return is a
    real answer (OpenAlex has no such work) and is cached; a failed request caches nothing for its
    batch. Only outages (transport, 429, 5xx) count toward the stop; the daily budget running low stops
    at once.

    Batches are fetched concurrently up to the client's in-flight cap, then cached one by one in batch
    order on this thread, so the cache ends up exactly as a sequential run would leave it.
    """
    stats = FetchStats()
    consecutive = 0
    together = [i for i in due if not _alone(i["doi"])]
    batches = [together[s:s + BATCH] for s in range(0, len(together), BATCH)] + [[i] for i in due if _alone(i["doi"])]
    results = Prefetch(lambda b: _attempt(client, b), batches, workers_of(client))
    for index, batch in enumerate(tracked(batches, "references (OpenAlex)")):
        works, exc = results[index]
        if isinstance(exc, BudgetExhausted):
            stats.failed += len(batch)
            stats.stopped = str(exc)
            logger.warning("refs-openalex stopped: %s", stats.stopped)
            return stats
        if exc is not None:
            stats.failed += len(batch)
            logger.warning("refs-openalex batch of %d failed, not cached: %s", len(batch), exc)
            if not exc.outage:
                continue
            consecutive += 1
            if consecutive >= STOP_AFTER_FAILURES:
                stats.stopped = f"OpenAlex unreachable after {consecutive} failed requests: {exc}"
                logger.warning("refs-openalex stopped: %s", stats.stopped)
                return stats
            continue
        consecutive = 0
        for item in batch:
            _store(conn, item, (works or {}).get(item["doi"]), now)
            stats.fetched += 1
        conn.commit()
    return stats
