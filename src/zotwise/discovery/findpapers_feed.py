"""The findpapers feeds, `s2_similar` and `keyword`: Semantic Scholar and PubMed by seed DOI, arXiv and Semantic Scholar by query.

The only module that imports findpapers (pinned at commit 3b42b66 on main). It is imported inside the functions,
so the package still imports if findpapers is missing; then `engine` returns None and both feeds are skipped with
one line.

The Engine gets the Semantic Scholar key and nothing else: no OpenAlex key, no email, no proxy, certificate checks
on. One exception, outside the Engine: findpapers' arXiv requests carry zotwise's User-Agent with the
`crossref_mailto` contact (`arxiv_user_agent`), because arXiv refuses a bare client User-Agent with HTTP 403. findpapers reads `FINDPAPERS_*` environment variables in `Engine.__init__` only, so they are removed while
the Engine is built and restored after, and a stray variable cannot add a key, an address or a proxy, or turn the
checks off. Every call: no enrichment (its default scrapes publisher pages), `max_cited_by=1` (the smallest it
accepts; with no enrichment it is unused), one worker, no progress bar, not verbose. Its own pacing applies (1.1 s
between Semantic Scholar calls with a key); its requests do not go through zotwise's HTTP layer.

Any exception from findpapers (building the Engine, a call, or mapping what it returned) fails that feed only:
one line naming the exception class and its first line (the key scrubbed if it ever appears), and records from
earlier seeds or queries are kept. findpapers catches a failing source itself and only names it in the result's
`failed_databases`; that fails the feed too, after keeping what the call returned, and a seed whose call had a
failed source is not recorded, so the next run asks it again.
"""

import os
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Sequence

from ..net.services import contact_agent
from .feeds.common import FeedResult, Window
from .lists import Query
from .recent_seeds import Seed, record_ok
from .records import NOT_RETRACTED, _split_name, arxiv_of, language_code, pmid_of, title_text
from .store import Candidate, normalize_doi
from .worktypes import findpapers_type

if TYPE_CHECKING:
    from findpapers import Engine, Paper

SIMILAR, KEYWORD = "s2_similar", "keyword"
SIMILAR_DATABASES = ["semantic_scholar", "pubmed"]
KEYWORD_DATABASES = ["arxiv", "semantic_scholar"]
ABSTRACT_SOURCE = "findpapers"
ENV_PREFIX = "FINDPAPERS_"
MISSING_LINE = "findpapers is not installed: s2_similar and keyword skipped"
# The keyword arguments of every call; `databases`, `since` and `until` are per feed.
CALL_OPTIONS: Dict[str, Any] = {"enrichment_databases": [], "max_cited_by": 1, "num_workers": 1,
                                "show_progress": False, "verbose": False}


def arxiv_user_agent(agent: str) -> bool:
    """Every findpapers arXiv request from now on carries `agent` as its User-Agent (findpapers sends the
    requests library's default, which arXiv refuses). Process-wide, as findpapers builds its connectors itself.
    False when findpapers cannot be imported."""
    try:
        from findpapers.connectors.arxiv import ArxivConnector
    except ImportError:
        return False

    def prepare_headers(self: Any, headers: dict) -> dict:
        out = super(ArxivConnector, self)._prepare_headers(headers)
        out["User-Agent"] = agent
        return out

    ArxivConnector._prepare_headers = prepare_headers  # type: ignore[method-assign]
    return True


def engine(s2_api_key: Optional[str]) -> Optional["Engine"]:
    """A findpapers Engine with only the Semantic Scholar key, built with every `FINDPAPERS_*` variable removed
    (and restored after, on an exception too); None when findpapers cannot be imported."""
    try:
        from findpapers import Engine
    except ImportError:
        return None
    saved = {k: v for k, v in os.environ.items() if k.startswith(ENV_PREFIX)}
    for name in saved:
        del os.environ[name]
    try:
        return Engine(semantic_scholar_api_key=s2_api_key or None)
    finally:
        os.environ.update(saved)


@dataclass
class LazyEngine:
    """The run's one Engine, built on first use (so a run without these feeds never imports findpapers).
    `factory` defaults to `engine`, looked up at call time so a test can replace it."""

    key: Optional[str]
    factory: Optional[Callable[[Optional[str]], Optional["Engine"]]] = None
    contact: Optional[str] = None  # `crossref_mailto`, for arXiv's User-Agent
    noted: bool = False          # MISSING_LINE printed already
    _built: bool = False
    _eng: Optional["Engine"] = None

    def get(self) -> Optional["Engine"]:
        if not self._built:
            self._eng = (self.factory or engine)(self.key)
            self._built = True
            if self._eng is not None and self.factory is None:
                arxiv_user_agent(contact_agent(self.contact))
        return self._eng


def to_candidate(paper: "Paper") -> Optional[Candidate]:
    """A findpapers Paper as a candidate; None for one with no title or a retracted one (the caller counts)."""
    title = title_text(str(paper.title or ""))
    if not title or paper.is_retracted:
        return None
    doi = normalize_doi(paper.doi)
    abstract = " ".join(str(paper.abstract or "").split()) or None
    source = paper.source
    venue = (source.title or None) if source is not None else None
    issns = (source.issn,) if source is not None and source.issn else ()
    published = paper.publication_date
    work_type, is_preprint = findpapers_type(str(paper.paper_type) if paper.paper_type else None,
                                             set(paper.found_in or ()), doi)
    authors = tuple(_split_name(a.name) for a in paper.authors or [] if a.name and a.name.strip())
    ids = _url_ids(paper.url)
    return Candidate(title=title, doi=doi, abstract=abstract, abstract_source=ABSTRACT_SOURCE if abstract else None,
                     venue=venue, issns=issns, year=published.year if published else None,
                     pub_date=published.isoformat() if published else None, authors=authors, work_type=work_type,
                     is_preprint=is_preprint, language=language_code(paper.language),
                     retracted=NOT_RETRACTED if paper.is_retracted is False else None,
                     arxiv_id=ids.get("arxiv_id"), pmid=ids.get("pmid"))


def _url_ids(url: Optional[str]) -> Dict[str, Optional[str]]:
    """The arXiv or PubMed ID in a findpapers paper's link (its arXiv and PubMed sources give no other)."""
    text = str(url or "")
    if "arxiv.org/" in text:
        return {"arxiv_id": arxiv_of(text)}
    if "pubmed" in text:
        return {"pmid": pmid_of(text)}
    return {}


@dataclass
class FindpapersStats:
    """What one findpapers feed did, for its report lines and `runs.counts`."""

    feed: str
    run: int = 0                # seeds or queries asked
    skipped: int = 0            # seeds already asked (s2_similar), with no title, or queries with no string
    returned: int = 0
    no_title: int = 0
    retracted: int = 0
    seconds: List[float] = field(default_factory=list)
    missing: bool = False       # findpapers not importable

    def lines(self) -> List[str]:
        if self.missing:
            return []           # the run prints MISSING_LINE once for both feeds
        mean = sum(self.seconds) / len(self.seconds) if self.seconds else 0.0
        head = (f"seeds run {self.run}, {self.skipped} already asked or without a title" if self.feed == SIMILAR
                else f"queries run {self.run}, {self.skipped} without a findpapers string")
        return [f"{self.feed}: {head}; {self.returned} papers returned"
                + (f", {self.retracted} retracted dropped" if self.retracted else "")
                + (f", {self.no_title} without a title skipped" if self.no_title else "")
                + (f"; {mean:.1f} s per call (max {max(self.seconds):.1f})" if self.seconds else "")]


def error_line(exc: BaseException, secret: Optional[str]) -> str:
    """The exception class and the first line of its message, the key scrubbed."""
    first = (str(exc).strip().splitlines() or [""])[0]
    if secret:
        first = first.replace(secret, "<key>")
    return f"{type(exc).__name__}: {first}" if first else type(exc).__name__


def _take(papers: Sequence["Paper"], detail: str, result: FeedResult, stats: FindpapersStats) -> int:
    for paper in papers:
        if paper.is_retracted:
            stats.retracted += 1
            doi = normalize_doi(paper.doi)
            if doi:
                result.retracted_dois.append(doi)
            continue
        cand = to_candidate(paper)
        if cand is None:
            stats.no_title += 1
            continue
        result.add(cand, detail)
    return len(papers)


def _failed_sources(found: Any, result: FeedResult) -> bool:
    """True, with the feed's error set, when findpapers reports a source that raised (it does not re-raise)."""
    failed = [str(d) for d in getattr(found, "failed_databases", None) or []]
    if failed:
        result.error = f"findpapers source failed: {', '.join(failed)}"
    return bool(failed)


def similar_feed(eng: "Engine", conn: sqlite3.Connection, seeds: Sequence[Seed], done: Sequence[str],
                 now: datetime, result: FeedResult, stats: FindpapersStats, secret: Optional[str] = None,
                 since: Optional[date] = None) -> None:
    """`Engine.similar` once per seed not in `done`, publication from `since` (the run's window start; today when
    not given) to today; the seed DOI is the sighting detail. Each seed's row is written after its call succeeds."""
    asked = set(done)
    today = now.date()
    for seed in seeds:
        if seed.doi in asked or seed.title is None:
            stats.skipped += 1
            continue
        n = similar_one(eng, seed.doi, seed.title, since or today, today, result, stats, secret)
        if n is None:
            return      # not recorded: the seed is asked again next run
        record_ok(conn, seed.doi, SIMILAR, now, n)


def similar_one(eng: "Engine", doi: str, title: str, since: date, until: date, result: FeedResult,
                stats: FindpapersStats, secret: Optional[str] = None) -> Optional[int]:
    """`Engine.similar` for one seed, the seed DOI as the sighting detail; the papers returned, or None when the
    call or one of its sources failed (`result.error` says which). The weekly feed and explore both use it."""
    from findpapers import Paper

    started = time.monotonic()
    try:
        # Built locally from the library's title and DOI: findpapers anchors similar() on the DOI, no lookup.
        paper = Paper(title=title, abstract="", authors=[], source=None, publication_date=None, doi=doi)
        found = eng.similar(paper, databases=list(SIMILAR_DATABASES), since=since, until=until, **CALL_OPTIONS)
        stats.seconds.append(time.monotonic() - started)
        stats.run += 1
        result.requests += 1
        n = _take(found.papers, doi, result, stats)
    except Exception as exc:  # noqa: BLE001  any findpapers failure fails this feed only
        result.error = error_line(exc, secret)
        return None
    stats.returned += n
    if _failed_sources(found, result):
        return None
    return n


def keyword_feed(eng: "Engine", queries: Sequence[Query], window: Window, result: FeedResult,
                 stats: FindpapersStats, secret: Optional[str] = None) -> None:
    """`Engine.search` for each query with a `findpapers` string, over the weekly window; the query name is the
    sighting detail. Queries without one are counted as skipped."""
    for query in queries:
        if not query.findpapers:
            stats.skipped += 1
            continue
        started = time.monotonic()
        try:
            found = eng.search(query.findpapers, databases=list(KEYWORD_DATABASES), since=window.start,
                               until=window.end, **CALL_OPTIONS)
            stats.seconds.append(time.monotonic() - started)
            stats.run += 1
            result.requests += 1
            stats.returned += _take(found.papers, query.name, result, stats)
        except Exception as exc:  # noqa: BLE001  any findpapers failure fails this feed only
            result.error = error_line(exc, secret)
            return
        if _failed_sources(found, result):
            return
