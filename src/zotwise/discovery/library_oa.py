"""What OpenAlex says about library papers: abstracts, primary topics and
OpenAlex IDs (for `library_cites`), and the DOI batching every OpenAlex DOI lookup shares.

One lookup serves all three: library DOIs in batches of 50 with `select=id,doi,primary_topic,
abstract_inverted_index`, stored per DOI in `library_abstracts` and `library_topics`. A DOI OpenAlex does
not return is stored with no abstract, topic or ID, and asked again after RETRY_NONE_DAYS. A failed request
stores nothing for its batch. Each batch is committed as it lands, so a stopped pass resumes where it stopped.

`fetch_batches` is the batching itself (50 DOIs a request, a DOI holding `,` or `|` fetched alone, a batch
answered 400 split in halves), used here and by candidate enrichment (enrich.py) with their own `select`.

`discovery library-abstracts` asks for every library paper with a DOI and no Zotero abstract, and every
library DOI whose OpenAlex ID is not stored yet. The topic list lives in topics.py.
"""

import logging
import sqlite3
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from ..console import tracked
from ..net.http import BudgetExhausted, JsonClient, NetworkError
from ..net.services import OPENALEX_API
from .records import short_openalex_id
from .store import RETRY_NONE_DAYS, normalize_doi
from .vectors import rebuild_abstract

logger = logging.getLogger(__name__)

BATCH = 50
SELECT = "id,doi,primary_topic,abstract_inverted_index"
STOP_AFTER_FAILURES = 3       # consecutive outages before a pass gives up (the references rule)


@dataclass
class BatchStats:
    """What a DOI lookup pass did: `done` DOIs answered (found or not), `failed` still due."""

    due: int = 0
    requests: int = 0
    done: int = 0
    failed: int = 0
    stopped: Optional[str] = None
    budget_stop: bool = False


@dataclass
class LookupStats(BatchStats):
    abstracts: int = 0
    no_abstract: int = 0


def _alone(doi: str) -> bool:
    """A DOI that cannot sit inside a filter: `,` separates filters and `|` separates values."""
    return "," in doi or "|" in doi


def _get(client: JsonClient, stats: BatchStats, url: str, params: Dict[str, str]) -> Any:
    """One request, counted when it is sent: the budget guard refuses before anything goes out, so a
    BudgetExhausted is not a request."""
    try:
        body = client.get(url, params)
    except BudgetExhausted:
        raise
    except NetworkError:
        stats.requests += 1
        raise
    stats.requests += 1
    return body


def _fetch_one(client: JsonClient, doi: str, stats: BatchStats, select: str) -> Dict[str, Dict[str, Any]]:
    """One DOI through the single-work endpoint; a 404 there is OpenAlex's answer: no such work."""
    body = _get(client, stats, f"{OPENALEX_API}/works/doi:{urllib.parse.quote(doi, safe='')}", {"select": select})
    return {} if body is None else {doi: body}


def _fetch(client: JsonClient, dois: List[str], stats: BatchStats, select: str) -> Dict[str, Dict[str, Any]]:
    """DOI -> work. A batch answered 400 (a DOI the filter cannot take) is split in halves, down to lone
    lookups through the single-work endpoint (the same rule as references' lookups)."""
    if len(dois) == 1 and _alone(dois[0]):
        return _fetch_one(client, dois[0], stats, select)
    try:
        body = _get(client, stats, f"{OPENALEX_API}/works", {"filter": "doi:" + "|".join(dois), "select": select,
                                                            "per-page": str(BATCH * 2)})
        if body is None:
            raise NetworkError(f"HTTP 404 from {OPENALEX_API}/works (list endpoint)", outage=False, status=404)
    except NetworkError as exc:
        if exc.outage or exc.status != 400:
            raise
        if len(dois) == 1:
            return _fetch_one(client, dois[0], stats, select)
        mid = len(dois) // 2
        return {**_fetch(client, dois[:mid], stats, select), **_fetch(client, dois[mid:], stats, select)}
    works: Dict[str, Dict[str, Any]] = {}
    for work in body.get("results") or []:
        doi = normalize_doi(work.get("doi"))
        if doi and doi not in works:
            works[doi] = work
    return works


def _store(conn: sqlite3.Connection, dois: Sequence[str], works: Dict[str, Dict[str, Any]], now: datetime,
           stats: LookupStats) -> None:
    """One answered batch: the abstract, primary topic and OpenAlex ID of each DOI (None for each it lacks)."""
    stamp = now.isoformat()
    for doi in dois:
        work = works.get(doi) or {}
        try:
            abstract = rebuild_abstract(work.get("abstract_inverted_index"))
        except (AttributeError, TypeError):
            abstract = None
        topic = work.get("primary_topic") or {}
        stats.abstracts += bool(abstract)
        stats.no_abstract += not abstract
        conn.execute("INSERT OR REPLACE INTO library_abstracts (doi, abstract, fetched_at) VALUES (?,?,?)",
                     (doi, abstract, stamp))
        conn.execute("INSERT OR REPLACE INTO library_topics (doi, topic_id, topic_name, fetched_at, openalex_id) "
                     "VALUES (?,?,?,?,?)", (doi, short_openalex_id(topic.get("id")), topic.get("display_name"), stamp,
                                            short_openalex_id(work.get("id"))))
    conn.commit()


def fetch_batches(client: JsonClient, dois: Sequence[str], select: str, label: str, stats: BatchStats,
                  on_batch: Callable[[List[str], Dict[str, Dict[str, Any]]], None],
                  tick: Optional[Callable[[int, int], None]] = None) -> BatchStats:
    """Look the DOIs up in batches and hand each answered batch (its DOIs, DOI -> work) to `on_batch`.
    Stops at once when the OpenAlex budget runs low, and after STOP_AFTER_FAILURES outages in a row; any
    other failure skips its batch, which stays due. The OpenAlex key travels in a header, never the URL."""
    stats.due = len(dois)
    together = [d for d in dois if not _alone(d)]
    groups = [together[i:i + BATCH] for i in range(0, len(together), BATCH)] + [[d] for d in dois if _alone(d)]
    consecutive = found = 0
    for group in tracked(groups, label):
        try:
            works = _fetch(client, group, stats, select)
        except BudgetExhausted as exc:
            stats.failed = stats.due - stats.done
            stats.stopped, stats.budget_stop = str(exc), True
            return stats
        except NetworkError as exc:
            stats.failed += len(group)
            logger.warning("OpenAlex DOI batch of %d failed, nothing stored: %s", len(group), exc)
            consecutive = consecutive + 1 if exc.outage else 0
            if consecutive >= STOP_AFTER_FAILURES:
                stats.stopped = f"OpenAlex unreachable after {consecutive} failed requests: {exc}"
                return stats
            continue
        consecutive = 0
        on_batch(group, works)
        stats.done += len(group)
        found += len(works)
        if tick is not None:
            tick(stats.done, found)
    return stats


def lookup(client: JsonClient, conn: sqlite3.Connection, dois: Sequence[str], now: datetime,
           label: str) -> LookupStats:
    """Fetch and store the given library DOIs (abstract, primary topic, OpenAlex ID)."""
    stats = LookupStats()
    fetch_batches(client, dois, SELECT, label, stats, lambda group, works: _store(conn, group, works, now, stats))
    return stats


def _due(conn: sqlite3.Connection, table: str, column: str, dois: Iterable[str], now: datetime,
         retry_days: int = RETRY_NONE_DAYS) -> List[str]:
    """DOIs with no row in `table`, or a row whose `column` is empty and older than `retry_days`
    (RETRY_NONE_DAYS, or RETRY_NONE_SEED_DAYS for citation seeds)."""
    try:
        rows = {r[0]: (r[1], r[2]) for r in conn.execute(f"SELECT doi, {column}, fetched_at FROM {table}")}
    except sqlite3.OperationalError:
        rows = {}   # a store from before the table existed, opened read-only by --plan
    cutoff = now - timedelta(days=retry_days)
    out = []
    for doi in dict.fromkeys(dois):
        row = rows.get(doi)
        if row is None:
            out.append(doi)
        elif row[0] is None:
            try:
                if datetime.fromisoformat(row[1]) < cutoff:
                    out.append(doi)
            except (TypeError, ValueError):
                out.append(doi)
    return out


def abstracts_due(conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], now: datetime) -> List[str]:
    """Library DOIs with no Zotero abstract that OpenAlex has not been asked about (or not lately)."""
    wanted = [normalize_doi(i.get("doi")) for i in items if not (i.get("abstract") or "").strip()]
    return _due(conn, "library_abstracts", "abstract", [d for d in wanted if d], now)


def library_dois(items: Sequence[Dict[str, Any]]) -> List[str]:
    return [d for d in (normalize_doi(i.get("doi")) for i in items) if d]


def topics_due(conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], now: datetime) -> List[str]:
    return _due(conn, "library_topics", "topic_id", library_dois(items), now)


def ids_due(conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], now: datetime) -> List[str]:
    """Library DOIs whose OpenAlex ID is not stored (never asked, asked before the ID was kept, or unknown
    to OpenAlex and not asked lately)."""
    return _due(conn, "library_topics", "openalex_id", library_dois(items), now)


def stored_abstracts(conn: Optional[sqlite3.Connection]) -> Dict[str, str]:
    """DOI -> abstract for every library DOI OpenAlex gave one for."""
    if conn is None:
        return {}
    try:
        return {r[0]: r[1] for r in conn.execute("SELECT doi, abstract FROM library_abstracts WHERE abstract IS NOT NULL")}
    except sqlite3.OperationalError:
        return {}
