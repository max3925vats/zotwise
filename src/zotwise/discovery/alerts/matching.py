"""Matching alert listings to their papers: the resolver (resolve.py) over the listings with `match` NULL.

Listings go newest alert first, CHUNK at a time: the DOIs their links could give are asked of OpenAlex in
batches first, then each listing is resolved from its own link. A listing whose link gives no paper takes the
title search; a title is searched once per run, and a title the resolver searched in an earlier run (a listing
with `match_note`, matched `crossref` or `unmatched`) is copied, not asked again. A listing whose own link
resolves is never given another listing's title match.

The record kept (OpenAlex, Crossref or DataCite, as a Candidate) is stored as JSON on the listing, so the feed
can store it without asking again. Resumable: a stop (the OpenAlex budget, a Crossref block, repeated outages)
leaves the rest NULL for next time, and a failed request leaves its listing NULL. `resolve_rows` writes through
a sink, so the rematch can put the same results in its own cache instead (rematch.py).
"""

import logging
import sqlite3
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any, Callable, Dict, List, Optional, Tuple

from ...net.http import JsonClient, NetworkError, TextClient
from ...net.services import arxiv_client, biorxiv_client, datacite_client, europepmc_client, page_client
from ..store import normalize_doi
from .cache import RESOLVE_RECORD
from .confidence import DOUBTFUL, SUSPECT, Listing, confidence, rank_of
from .match import (CROSSREF, DOI_IN_URL, ID_CONVERTED, IGNORED, MATCHED_KINDS, PAGE, UNMATCHED, TitleRule,
                    _title_id, candidate_from_json, candidate_json)
from .page import DEFAULT_PAGE_HOSTS, Pages
from .parse import split_author_line
from ..published import PreprintFinder
from .registry import Registry, Stop
from .resolve import Resolution, Resolver
from .urlforms import leads

logger = logging.getLogger(__name__)

CHUNK = 50
KINDS = (DOI_IN_URL, ID_CONVERTED, PAGE, CROSSREF, IGNORED, UNMATCHED)


@dataclass(frozen=True)
class MoreClients:
    """The services beyond OpenAlex and Crossref; None turns its step off (tests, a dry run)."""

    datacite: Optional[JsonClient] = None
    europepmc: Optional[JsonClient] = None
    arxiv: Optional[TextClient] = None
    biorxiv: Optional[JsonClient] = None
    page_hosts: Tuple[str, ...] = ()
    page_client: Optional[Callable[[str], TextClient]] = None


def more_clients(page_hosts: Optional[Tuple[str, ...]] = None, contact: Optional[str] = None) -> MoreClients:
    """The live clients, with the configured page hosts (`alert_page_hosts`; the defaults when unset) and the
    contact arXiv's User-Agent carries (`arxiv_mailto`)."""
    return MoreClients(datacite_client(), europepmc_client(), arxiv_client(contact), biorxiv_client(),
                       DEFAULT_PAGE_HOSTS if page_hosts is None else page_hosts, page_client)


@dataclass
class MatchReport:
    doi_in_url: int = 0
    id_converted: int = 0
    page: int = 0
    crossref: int = 0
    ignored: int = 0
    unmatched: int = 0
    copied: int = 0         # a title search outcome copied from another listing with the same title
    left: int = 0           # still NULL: a stop, or a failed request
    requests: int = 0
    stopped: Optional[str] = None
    listings: int = 0       # the listings this call took up
    ranks: Counter = field(default_factory=Counter)        # title matches by rank band (1-3, 4-10)
    notes: Counter = field(default_factory=Counter)        # match_note values
    services: Counter = field(default_factory=Counter)     # requests per service
    seconds: Dict[str, float] = field(default_factory=dict)   # time spent waiting on each service
    swapped: int = 0        # preprints replaced by their published version
    tiers: Counter = field(default_factory=Counter)        # matches per confidence tier, suspects included
    pages_answered: Counter = field(default_factory=Counter)
    pages_blocked: Counter = field(default_factory=Counter)

    @property
    def resolved(self) -> int:
        return sum(getattr(self, k) for k in KINDS)


def row_title_id(row: sqlite3.Row) -> str:
    return _title_id(row["raw_title"] or "", split_author_line(row["raw_authors_venue"] or "").first_surname)


# A sink stores one listing's result: (msg_uid, idx), its Resolution.
Sink = Callable[[Tuple[str, int], Resolution], None]


def listing_sink(conn: sqlite3.Connection) -> Sink:
    def write(key: Tuple[str, int], res: Resolution) -> None:
        conn.execute("UPDATE alert_listings SET match = ?, match_score = ?, doi = ?, record = ?, match_note = ?, "
                     "resolved_from = ?, confidence = ? WHERE msg_uid = ? AND idx = ?",
                     (res.match, res.score, normalize_doi(res.cand.doi) if res.cand else None,
                      candidate_json(res.cand) if res.cand else None, res.note or res.match, res.resolved_from,
                      res.confidence, *key))
    return write


TITLE_SEARCH_NOTES = ("title rank ", "no title match", DOUBTFUL)


def _from_title_search(note: Optional[str]) -> bool:
    return (note or "").startswith(TITLE_SEARCH_NOTES)


def earlier_titles(conn: sqlite3.Connection, table: str = "alert_listings") -> Dict[str, Resolution]:
    """Title id -> a title search outcome the resolver stored in an earlier run. Only a note the title search
    wrote counts (`title rank N`, `no title match`, `doubtful match`): a refused or failed link lookup says nothing
    about the title, and copying it would leave every later listing of that title unmatched unasked."""
    out: Dict[str, Resolution] = {}
    # The rematch cache's record, or the listing's where the tidy cleared the cache's equal copy.
    sql = (f"SELECT r.match, r.match_note, r.resolved_from, r.match_score, {RESOLVE_RECORD} AS record, l.raw_title, "
           f"l.raw_authors_venue FROM {table} r JOIN alert_listings l USING (msg_uid, idx) "
           "WHERE r.match IN (?, ?) AND r.match_note IS NOT NULL ORDER BY msg_uid, idx") if table != "alert_listings" \
        else "SELECT * FROM alert_listings WHERE match IN (?, ?) AND match_note IS NOT NULL ORDER BY msg_uid, idx"
    for r in conn.execute(sql, (CROSSREF, UNMATCHED)):
        if not _from_title_search(r["match_note"]):
            continue
        cand = candidate_from_json(r["record"]) if r["record"] else None
        out.setdefault(row_title_id(r), Resolution(r["match"], cand, r["match_note"] or "", r["resolved_from"],
                                                   r["match_score"]))
    return out


def build_resolver(crossref: JsonClient, openalex: JsonClient, rule: TitleRule,
                   more: Optional[MoreClients]) -> Resolver:
    more = more or MoreClients()
    reg = Registry(openalex, crossref, more.datacite, more.europepmc)
    pages = Pages(more.page_hosts, more.page_client) if more.page_client and more.page_hosts else None
    return Resolver(reg, rule, pages, PreprintFinder(reg, rule, more.arxiv, more.biorxiv))


def _count(report: MatchReport, res: Resolution) -> None:
    setattr(report, res.match, getattr(report, res.match) + 1)
    report.notes[res.note or res.match] += 1
    if res.rank is not None:
        report.ranks["1-3" if res.rank <= 3 else "4-10"] += 1
    if res.preprint_doi:
        report.swapped += 1


def resolve_rows(rows: List[sqlite3.Row], resolver: Resolver, sink: Sink, report: MatchReport,
                 earlier: Dict[str, Resolution], commit: Callable[[], Any],
                 progress: Optional[Callable[[MatchReport], None]] = None) -> None:
    """Every row resolved and written through `sink`, CHUNK at a time, committing after each chunk."""
    titles: Dict[str, Resolution] = {}
    try:
        for start in range(0, len(rows), CHUNK):
            chunk = rows[start:start + CHUNK]
            resolver.prefetch([r["resolved_url"] for r in chunk])
            # arXiv chunk by chunk (one small request when the chunk has arXiv links), so its requests spread over
            # the pass: asked for the whole pass at once, about 80 full requests in 7 minutes drew arXiv's 429s.
            resolver.preprints.prefetch_arxiv([d for r in chunk for d in _arxiv_dois(r["resolved_url"])])
            for row in chunk:
                res = _one(row, resolver, titles, earlier, report)
                if res is None:
                    continue
                res = rated(row, res)
                if res.confidence:
                    report.tiers[res.confidence] += 1
                sink((row["msg_uid"], row["idx"]), res)
                _count(report, res)
            commit()
            if progress is not None:
                progress(report)
    except Stop as exc:
        report.stopped = str(exc)
        commit()
    finally:
        report.services.update(resolver.reg.counts)
        for k, v in resolver.reg.seconds.items():
            report.seconds[k] = report.seconds.get(k, 0.0) + v
        report.requests = sum(report.services.values())
        if resolver.pages is not None:
            report.pages_answered.update(resolver.pages.answered)
            report.pages_blocked.update(resolver.pages.blocked)


def _arxiv_dois(url: Optional[str]) -> List[str]:
    return [t for lead in leads(url) for t in lead.tries if t.startswith("10.48550/")]


def tier_of(row: Listing, res: Resolution) -> Optional[str]:
    """The confidence tier of a matched result, None for any other."""
    if res.match not in MATCHED_KINDS or res.cand is None:
        return None
    return confidence(row, res.cand, res.match, res.rank if res.rank is not None else rank_of(res.note))


def rated(row: Listing, res: Resolution) -> Resolution:
    """The resolution with its confidence tier; a suspect match becomes `unmatched`, its DOI kept in
    `resolved_from` and named in the note, so it is never a candidate and a reviewer can restore it."""
    tier = tier_of(row, res)
    if tier is None:
        return res
    if tier != SUSPECT or res.cand is None:
        return replace(res, confidence=tier)
    doi = normalize_doi(res.cand.doi)
    return Resolution(UNMATCHED, note=f"{DOUBTFUL}: {doi}", resolved_from=doi, score=res.score, rank=res.rank,
                      confidence=SUSPECT)


def _one(row: sqlite3.Row, resolver: Resolver, titles: Dict[str, Resolution], earlier: Dict[str, Resolution],
         report: MatchReport) -> Optional[Resolution]:
    """One listing; None when a service was down (it stays unresolved for next time). Stop propagates. A request a
    service refused (a 4xx) or an unexpected error is final for the listing: `unmatched` with the reason in its
    note, so an unattended pass never stops on it, nor asks it again on every pass."""
    try:
        res = resolver.by_link(row["resolved_url"])
        if res is None:
            tid = row_title_id(row)
            copied = titles.get(tid) or earlier.get(tid)
            if copied is not None:
                report.copied += 1
                return copied
            line = split_author_line(row["raw_authors_venue"] or "")
            res = resolver.finish(resolver.by_title(row["raw_title"] or "", line.first_surname, line.year))
            titles[tid] = res
            return res
        return resolver.finish(res)
    except Stop:
        raise
    except NetworkError as exc:
        if exc.outage:
            logger.warning("alert listing %s #%s left for next time: %s", row["msg_uid"], row["idx"], exc)
            return None
        logger.warning("alert listing %s #%s: a lookup was refused, left unmatched: %s", row["msg_uid"], row["idx"], exc)
        return Resolution(UNMATCHED, note=f"lookup refused: HTTP {exc.status}" if exc.status else "lookup not sent")
    except Exception as exc:  # noqa: BLE001 - one odd record must not end a pass of hours
        logger.exception("alert listing %s #%s: unexpected error, left unmatched", row["msg_uid"], row["idx"])
        return Resolution(UNMATCHED, note=f"error: {type(exc).__name__}")


def match_listings(conn: sqlite3.Connection, crossref: JsonClient, openalex: JsonClient,
                   limit: Optional[int] = None, account: Optional[str] = None,
                   since: Optional[date] = None, rule: TitleRule = TitleRule(), offset: int = 0,
                   more: Optional[MoreClients] = None) -> MatchReport:
    """Resolves every listing with `match` NULL (newest alerts first; at most `limit`). The weekly feed passes its
    account tag and a first date, so a cached backlog is never matched inside a Sunday run. `offset` skips that
    many of the listings still NULL first: the backlog match's batches pass the count an earlier batch left
    NULL, so a failed lookup is not asked again within one run. `more` gives the DataCite, Europe PMC, arXiv,
    bioRxiv and page steps their clients; without it those steps are off."""
    report = MatchReport()
    # One filter for the listings taken and the count left, so a weekly pass never reports the backlog as its own.
    where = ("FROM alert_listings l LEFT JOIN alert_messages m USING (msg_uid) WHERE l.match IS NULL "
             "AND (? IS NULL OR m.account = ?) AND (? IS NULL OR substr(l.alert_date, 1, 10) >= ?)")
    params = (account, account, since and since.isoformat(), since and since.isoformat())
    rows = conn.execute(f"SELECT l.* {where} ORDER BY l.alert_date DESC, l.msg_uid, l.idx", params).fetchall()
    rows = rows[offset:] if limit is None else rows[offset:offset + limit]
    report.listings = len(rows)
    if rows:
        resolver = build_resolver(crossref, openalex, rule, more)
        resolve_rows(rows, resolver, listing_sink(conn), report, earlier_titles(conn), conn.commit)
    report.left = int(conn.execute(f"SELECT COUNT(*) {where}", params).fetchone()[0])
    conn.commit()
    return report


__all__ = ["CHUNK", "KINDS", "MatchReport", "MoreClients", "Sink", "build_resolver", "earlier_titles",
           "listing_sink", "match_listings", "more_clients", "rated", "resolve_rows", "row_title_id",
           "tier_of"]
