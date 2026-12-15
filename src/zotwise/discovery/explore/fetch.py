"""Pulling an explore run's papers, then scoring them as the weekly run scores its own.

One `runs` row of kind `explore` per pull. Per seed: its citers from OpenAlex (zotwise's own call, as the citation
feed makes it, one seed at a time), unless the run skips citers or the seed is a classic; and its similar papers
from Semantic Scholar and PubMed (findpapers, as the s2_similar feed asks them). Each paper is stored like a weekly
feed's (`upsert`, feed `citation` or `s2_similar`, the seed DOI as the detail, so the score reads the same feed
flags), but under the explore run: a run of kind `explore` never makes a paper due for weekly triage or puts it
in a weekly note (store.BACKLOG_KINDS). Its membership in the run is `explore_papers`. After each seed and source,
`explore_asked` records the day reached and the source's papers are committed, so a failed source loses only its
own papers (and is named), the counts are what was stored, and a pull stopped halfway (the OpenAlex budget, a failed call) continues
where it stopped when started again, and a later run over the same seed asks only for newer papers.

Scoring: the cuts, enrichment and cold score of `backlog rank` restricted to the run's papers, then the learned
score when one is in use.
"""

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence

from ...config import Config
from ...net.http import BudgetExhausted, JsonClient, NetworkError
from ...net.services import OPENALEX_API
from ...related.embeddings import EmbedderFactory
from ..bars import learned_in_use
from ..feeds.common import FeedResult, openalex_pages
from ..findpapers_feed import SIMILAR as SIMILAR_FEED, FindpapersStats, LazyEngine, similar_one
from ..records import OPENALEX_SELECT, from_openalex
from ..store import library_openalex_ids, mark_in_library, raise_retracted, upsert
from ..worktypes import OPENALEX_TYPE_FILTER
from ..backlog.rank import RankReport, rank
from ..fit.weekly import score_learned
from .estimate import Estimate, SeedCount
from .tables import CITERS, EXPLORE_KIND, SIMILAR, kept_ids, mark_asked

CITATION_FEED = "citation"
RETRACTED = 1


@dataclass
class PullStats:
    seeds: int = 0
    citers: int = 0               # papers stored from citers
    similar: int = 0              # papers stored from similar
    new: int = 0                  # candidates the store did not have
    requests: int = 0
    errors: List[str] = field(default_factory=list)
    stopped: str = ""             # why the pull stopped before every seed (the OpenAlex budget)


def _member(conn: sqlite3.Connection, name: str, cand_id: int, seed: str, source: str) -> None:
    conn.execute("INSERT OR IGNORE INTO explore_papers (name, cand_id, seed_doi, source, dropped) "
                 "VALUES (?,?,?,?,NULL)", (name, cand_id, seed, source))


def _store(conn: sqlite3.Connection, name: str, result: FeedResult, feed: str, source: str, run_id: str,
           now: datetime, library_ids: Any) -> int:
    for cand, detail in result.records:
        cid = upsert(conn, cand, feed, detail, run_id, now, library_ids, commit=False)
        _member(conn, name, cid, detail, source)
    raise_retracted(conn, result.retracted_dois, RETRACTED, commit=False)
    return len(result.records)


def _citers(conn: sqlite3.Connection, client: JsonClient, name: str, c: SeedCount, run_id: str, now: datetime,
            types_cut: bool, library_ids: Any, stats: PullStats) -> int:
    """The seed's citers stored (no commit); how many."""
    result = FeedResult(CITATION_FEED, drop_types=types_cut)
    types = f",{OPENALEX_TYPE_FILTER}" if types_cut else ""
    params = {"filter": f"cites:{c.openalex_id},from_publication_date:{c.citers_from.isoformat()}{types}",
              "select": OPENALEX_SELECT}
    for work in openalex_pages(client, result, f"{OPENALEX_API}/works", params):
        result.add(from_openalex(work), c.seed.doi)
    stats.requests += result.requests
    n = _store(conn, name, result, CITATION_FEED, CITERS, run_id, now, library_ids)
    mark_asked(conn, c.seed.doi, CITERS, now.date().isoformat())
    return n


def _similar(conn: sqlite3.Connection, engine: LazyEngine, name: str, c: SeedCount, run_id: str, now: datetime,
             library_ids: Any, stats: PullStats, secret: Optional[str]) -> int:
    """The seed's similar papers stored (no commit); how many."""
    eng = engine.get()
    if eng is None:
        if "findpapers is not installed" not in stats.errors:
            stats.errors.append("findpapers is not installed")
        return 0
    result = FeedResult(SIMILAR_FEED)
    n = similar_one(eng, c.seed.doi, c.seed.title, c.similar_from, now.date(), result,
                    FindpapersStats(SIMILAR_FEED), secret)
    stats.requests += result.requests
    if n is None:
        stats.errors.append(f"similar for {c.seed.doi}: {result.error}")
        return 0
    stored = _store(conn, name, result, SIMILAR_FEED, SIMILAR, run_id, now, library_ids)
    mark_asked(conn, c.seed.doi, SIMILAR, now.date().isoformat())
    return stored


def pull(conn: sqlite3.Connection, est: Estimate, name: str, run_id: str, client: JsonClient, engine: LazyEngine,
         items: Sequence[Dict[str, Any]], now: datetime, types_cut: bool, secret: Optional[str],
         tick: Callable[[str], None] = lambda _line: None) -> PullStats:
    """Every seed's citers and similar papers, committed source by source: a source's papers are counted only once
    they are committed, and a failed source is named and loses only its own."""
    stats = PullStats(seeds=len(est.counts))
    today = now.date()
    before = int(conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0])
    library_ids = library_openalex_ids(conn, items)
    for i, c in enumerate(est.counts, 1):
        sources = ((CITERS, c.citers_pulled(est.opts) and bool(c.openalex_id) and c.citers_from < today,
                    lambda: _citers(conn, client, name, c, run_id, now, types_cut, library_ids, stats)),
                   (SIMILAR, bool(c.seed.title) and c.similar_from < today,
                    lambda: _similar(conn, engine, name, c, run_id, now, library_ids, stats, secret)))
        for source, wanted, call in sources:
            if not wanted:
                continue
            try:
                n = call()
            except BudgetExhausted as exc:
                conn.rollback()
                stats.stopped = f"the OpenAlex budget ran low at seed {i} of {len(est.counts)} ({exc})"
                break
            except NetworkError as exc:
                conn.rollback()
                stats.errors.append(f"{source} for {c.seed.doi}: {exc}")
                continue
            conn.execute("UPDATE explore_seeds SET pulled = pulled + ? WHERE name = ? AND doi = ?",
                         (n, name, c.seed.doi))
            conn.commit()
            if source == CITERS:
                stats.citers += n
            else:
                stats.similar += n
        if stats.stopped:
            break
        tick(f"seed {i} of {len(est.counts)}: {stats.citers + stats.similar:,} papers so far")
    mark_in_library(conn, items)
    stats.new = int(conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]) - before
    return stats


def start_row(conn: sqlite3.Connection, run_id: str, now: datetime) -> None:
    conn.execute('INSERT OR REPLACE INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 (run_id, EXPLORE_KIND, now.isoformat(), None, "running", "{}"))
    conn.commit()


def end_row(conn: sqlite3.Connection, run_id: str, stats: PullStats, extra: Dict[str, Any]) -> None:
    outcome = ("stopped: " + stats.stopped) if stats.stopped else \
        ("ok" if not stats.errors else f"failed: {len(stats.errors)} errors")
    conn.execute('UPDATE runs SET "end" = ?, outcome = ?, counts = ? WHERE run_id = ?',
                 (datetime.now(timezone.utc).isoformat(), outcome,
                  json.dumps({"seeds": stats.seeds, "citers": stats.citers, "similar": stats.similar,
                              "new": stats.new, "requests": stats.requests, "errors": stats.errors, **extra}),
                  run_id))
    conn.commit()


def score(conn: sqlite3.Connection, cfg: Config, items: Sequence[Dict[str, Any]], name: str,
          client: Optional[JsonClient], now: datetime, factory: Optional[EmbedderFactory]) -> RankReport:
    """The run's papers under the weekly cuts, enrichment and cold score, then the learned score in use."""
    ours = set(kept_ids(conn, name))
    report = rank(conn, cfg, items, client, now, factory, ours=ours, name="explore")
    learned = learned_in_use(conn, cfg)
    if learned is not None and report.stats.bar is not None:
        others = {int(r[0]) for r in conn.execute("SELECT cand_id FROM candidates")} - ours
        score_learned(cfg, conn, items, learned, None, others, now, factory, report.stats.bar.model_version)
    return report


__all__ = ["PullStats", "end_row", "pull", "score", "start_row"]
