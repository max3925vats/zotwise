"""`zotwise discovery run --plan`: the requests a run would make, listed without sending any.

Each feed runs against a recording client that answers every request with an empty page, so the listing
shows each query's first request (a full page leads to further cursor pages). Nothing is written: the store
is opened read-only, if it exists, for the window and the topic list. Shown without secrets: Crossref
requests also carry `mailto` and a User-Agent with the contact address, OpenAlex requests the key in an
Authorization header; neither is printed.
"""

import sqlite3
from datetime import date, datetime
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Sequence, TextIO, Tuple

from ..console import say, verbose_now
from .collect import collected_through, feed_window
from .feeds import Clients, FeedResult, Window, author_feed, europepmc_feed, journal_feed, preprint_feed, topic_feed
from .library_oa import BATCH, SELECT, library_dois, topics_due
from .feeds.s2_recs import RECS_FIELDS, RECS_LIMIT, RECS_URL
from .lists import Lists
from .s2 import BATCH as S2_BATCH, BATCH_URL as S2_BATCH_URL, ids_due, seeds
from .feeds.citation import IDS_PER_REQUEST as CITES_PER_REQUEST
from .findpapers_feed import KEYWORD_DATABASES, SIMILAR, SIMILAR_DATABASES
from .library_oa import _due
from .recent_seeds import SEED_DAYS, citation_since, last_ok, recent_seeds
from .reference import learning
from .records import OPENALEX_SELECT
from .worktypes import OPENALEX_TYPE_FILTER
from .topics import TOPIC_MIN_PAPERS, TOPICS_PER_CALL, followed_ids, latest_topic_list, topic_list_due


class PlanClient:
    """Records each request and answers with an empty page."""

    def __init__(self) -> None:
        self.requests: List[Tuple[str, Dict[str, str]]] = []

    def get(self, url: str, params: Mapping[str, str]) -> Optional[Dict[str, Any]]:
        self.requests.append((url, dict(params)))
        return {}

    def post(self, url: str, params: Mapping[str, str], body: Any) -> Optional[Any]:
        self.requests.append((url, dict(params)))
        return {}


def show(url: str, params: Mapping[str, str]) -> str:
    """The request as a readable URL (values unencoded, so filters stay legible)."""
    return f"GET {url}?" + "&".join(f"{k}={v}" for k, v in params.items())


def _topic_plan(conn: Optional[sqlite3.Connection], items: Sequence[Dict[str, Any]],
                now: datetime, exclude: AbstractSet[str] = frozenset()) -> Tuple[List[str], List[str]]:
    """(lines about the topic list, topic IDs to query): the stored list, or the lookups a recomputation needs."""
    if conn is not None and not topic_list_due(conn, len(learning(items))):
        latest = latest_topic_list(conn)
        assert latest is not None
        ids = followed_ids(latest.topics, exclude)
        return ([f"  topic list of {latest.computed_at[:10]}: {len(ids)} topics"
                 + (f" ({len(latest.kept) - len(ids)} excluded by topic_exclude)" if len(ids) < len(latest.kept)
                    else "")], ids)
    due = list(dict.fromkeys(library_dois(items))) if conn is None else topics_due(conn, items, now)
    lines = [f"  the topic list is due: {len(due)} library DOIs to look up first, in "
             f"{-(-len(due) // BATCH)} requests like",
             f"  GET https://api.openalex.org/works?filter=doi:<up to {BATCH} DOIs>&select={SELECT}",
             f"  then one yearly count request (group_by=primary_topic.id) per {TOPICS_PER_CALL} topics held by "
             f"{TOPIC_MIN_PAPERS} or more library papers, and one feed request per {TOPICS_PER_CALL} kept topics "
             "(the counts are known only then)"]
    return lines, []


def _s2_plan(conn: Optional[sqlite3.Connection], items: Sequence[Dict[str, Any]],
             now: datetime) -> Tuple[List[str], int]:
    """(lines, requests) of the s2_recs feed: the seed ID lookups due, then one recommendations call. Cached IDs
    are not known here when the store predates `s2_ids`, so every seed DOI then counts as due."""
    chosen = seeds(conn, items)
    # With no positive seed the feed looks nothing up (feeds/s2_recs.py).
    asked = [*chosen.positive, *chosen.negative] if chosen.positive else []
    try:
        due = ids_due(conn, asked, now)
    except sqlite3.OperationalError:
        due = list(dict.fromkeys(asked))
    lookups = -(-len(due) // S2_BATCH)
    lines = [f"  seeds: positive {len(chosen.positive)} ({chosen.from_saves} saves, {chosen.from_library} library), "
             f"negative {len(chosen.negative)}; {len(due)} seed DOIs to look up first",
             *([f"  POST {S2_BATCH_URL}?fields=paperId (ids: up to {S2_BATCH} DOI:<doi>) x {lookups}"] if lookups else []),
             f"  POST {RECS_URL}?limit={RECS_LIMIT}&fields={RECS_FIELDS} (positivePaperIds, negativePaperIds), "
             "unless no positive seed has an ID"]
    return lines, lookups + (1 if chosen.positive else 0)


def _known_ids(conn: Optional[sqlite3.Connection], dois: Sequence[str]) -> Dict[str, str]:
    """Seed DOI -> stored OpenAlex ID; empty without a store or before the column existed."""
    if conn is None or not dois:
        return {}
    try:
        rows = conn.execute(f"SELECT doi, openalex_id FROM library_topics WHERE openalex_id IS NOT NULL AND doi IN "
                            f"({', '.join('?' * len(dois))})", list(dois)).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {str(r[0]): str(r[1]) for r in rows}


def _citation_plan(conn: Optional[sqlite3.Connection], items: Sequence[Dict[str, Any]], now: datetime,
                   overlap_days: int, types_cut: bool, window_start: date) -> Tuple[List[str], int]:
    """(lines, first requests) of the citation feed: the seed ID lookups due, then one cites: request per
    CITES_PER_REQUEST seeds sharing a `since` (seeds whose ID is still to be looked up are counted, not shown)."""
    found = recent_seeds(items, now.date())
    dois = [s.doi for s in found]
    known = _known_ids(conn, dois)
    due = list(dict.fromkeys(dois)) if conn is None else _due(conn, "library_topics", "openalex_id", dois, now)
    previous = last_ok(conn, "citation")
    groups: Dict[str, List[str]] = {}
    for seed in found:
        if seed.doi in known:
            groups.setdefault(citation_since(previous.get(seed.doi), window_start, overlap_days).isoformat(),
                              []).append(known[seed.doi])
    lookups = -(-len(due) // BATCH)
    types = f",{OPENALEX_TYPE_FILTER}" if types_cut else ""
    lines = [f"  seeds: {len(found)} library items with a DOI added in the last {SEED_DAYS} days; "
             f"{len(known)} with a stored OpenAlex ID, {len(due)} to look up first"
             + (f" ({lookups} requests like GET https://api.openalex.org/works?filter=doi:<up to {BATCH} DOIs>)"
                if lookups else "")]
    requests = lookups
    for since in sorted(groups):
        ids = groups[since]
        for start in range(0, len(ids), CITES_PER_REQUEST):
            chunk = ids[start:start + CITES_PER_REQUEST]
            requests += 1
            lines.append(f"  GET https://api.openalex.org/works?filter=cites:{'|'.join(chunk)},"
                         f"from_publication_date:{since}{types}&select={OPENALEX_SELECT}&per-page=100&cursor=*")
    return lines, requests


def _findpapers_plan(name: str, conn: Optional[sqlite3.Connection], lists: Lists,
                     items: Sequence[Dict[str, Any]], window: Window, now: datetime) -> Tuple[List[str], int]:
    """(lines, findpapers calls) of s2_similar or keyword; findpapers is not imported for a plan."""
    if name == SIMILAR:
        found = recent_seeds(items, now.date())
        asked = last_ok(conn, SIMILAR)
        due = [s for s in found if s.doi not in asked and s.title]
        return ([f"  seeds: {len(found)} recent library items, {len(found) - len(due)} already asked or without "
                 f"a title; {len(due)} calls to findpapers Engine.similar ({', '.join(SIMILAR_DATABASES)}, "
                 f"published {window.start.isoformat()} to {now.date().isoformat()}, Semantic Scholar key only, "
                 "no enrichment)"], len(due))
    with_string = [q for q in lists.queries if q.findpapers]
    return ([f"  queries: {len(with_string)} with a findpapers string, {len(lists.queries) - len(with_string)} "
             f"without; {len(with_string)} calls to findpapers Engine.search ({', '.join(KEYWORD_DATABASES)}, "
             f"{window.start.isoformat()} to {window.end.isoformat()}, no enrichment)",
             *(f"  {q.name}: {q.findpapers}" for q in with_string)], len(with_string))



def _detail(lines: List[str], out: Optional[TextIO]) -> None:
    """A feed's requests and notes: one line per request, so they print with --verbose only."""
    if verbose_now():
        for line in lines:
            say(line, out)

def plan(conn: Optional[sqlite3.Connection], lists: Lists, feeds: Sequence[str], items: Sequence[Dict[str, Any]],
         window: Window, now: datetime, out: Optional[TextIO] = None, cuts: Sequence[str] = (),
         exclude: AbstractSet[str] = frozenset(), overlap_days: int = 7, since_given: bool = False) -> int:
    """Lists each feed's first requests. A dated feed collected nightly is asked from its own collected-through day
    less the overlap, as the run asks it, so the plan shows the requests the run would really send."""
    types_cut = "types" in cuts
    say(f"discovery run plan: window {window.start.isoformat()} to {window.end.isoformat()}; "
        f"feeds {', '.join(feeds)}; nothing is sent", out)
    say(f"Lists: {len(lists.journals)} journals, {len(lists.authors)} authors, {len(lists.queries)} queries "
        f"({lists.skipped_line()})", out)
    total = 0
    for name in feeds:
        client = PlanClient()
        clients = Clients(client, client, client, client)
        result = FeedResult(name)
        extra: List[str] = []
        asked = feed_window(conn, name, window, overlap_days, since_given)
        if asked != window:
            say(f"{name}: from {asked.start.isoformat()} (collected through "
                f"{collected_through(conn, name)})", out)
        if name == "journal":
            journal_feed(asked, clients, lists.journals, result, types_cut)
        elif name == "author":
            author_feed(asked, clients, lists.authors, result, types_cut)
        elif name == "europepmc":
            europepmc_feed(asked, clients, lists.queries, result)
        elif name == "preprint":
            preprint_feed(asked, clients, result)
        elif name == "topic":
            extra, topic_ids = _topic_plan(conn, items, now, exclude)
            topic_feed(asked, clients, topic_ids, result, types_cut, "primary_topic" in cuts)
        elif name == "scholar_alert":
            extra = ["  reads the alerts account over read-only IMAP (the cache first), then matches new listings "
                     "through OpenAlex DOI batches and Crossref title queries"]
        elif name == "s2_recs":
            extra, n = _s2_plan(conn, items, now)
            total += n
            say(f"{name}: {n} requests (Semantic Scholar, no paging)", out)
            _detail(extra, out)
            continue
        elif name == "citation":
            extra, n = _citation_plan(conn, items, now, overlap_days, types_cut, window.start)
            total += n
            say(f"{name}: {n} first requests (OpenAlex; more pages follow while a page comes back full)", out)
            _detail(extra, out)
            continue
        elif name in ("s2_similar", "keyword"):
            extra, n = _findpapers_plan(name, conn, lists, items, asked, now)
            say(f"{name}: {n} findpapers calls (its own requests and pacing, not counted below)", out)
            _detail(extra, out)
            continue
        total += len(client.requests)
        say(f"{name}: {len(client.requests)} first requests (more pages follow while a page comes back full)", out)
        _detail(extra + [f"  {show(url, params)}" for url, params in client.requests], out)
    if not verbose_now():
        say("Requests per feed: --verbose lists them", out)
    say(f"Total: {total} first requests. Crossref requests also carry mailto=<crossref_mailto> and a User-Agent "
        "with it; OpenAlex requests carry the key in an Authorization header"
        + (", Semantic Scholar requests the key (when set) in an x-api-key header." if "s2_recs" in feeds else "."),
        out)
    return 0
