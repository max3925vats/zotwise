"""The estimate an explore run prints before it pulls anything.

Citers: one OpenAlex count request per seed (`filter=cites:<id>,from_publication_date:<start>`, `per-page=1`,
the work count read from `meta.count`), the kept types asked for when the `types` cut is on, as the citation feed
does. A seed with more citers in the window than `explore_classics_line` is a classic: its citers are not pulled
unless `--all-citers`, its similar papers still are. Similar papers cannot be counted before they are asked:
Semantic Scholar returns up to SIMILAR_MAX a seed, so that is the bound. The share expected to go to triage is read
from the store: of the papers the citation and s2_similar feeds ever brought, the share above the bar in use.
A seed asked before starts where the last run reached, so a repeat counts only what is new.
"""

import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Sequence

from ...net.http import JsonClient
from ...net.services import OPENALEX_API
from ..library_oa import _due, lookup
from ..store import RETRY_NONE_SEED_DAYS
from ..worktypes import OPENALEX_TYPE_FILTER
from .seeds import ExploreSeed, SeedSet
from .tables import CITERS, SIMILAR, asked_through

SIMILAR_MAX = 500
TOP_SEEDS = 10
NO_ID = "no OpenAlex ID"


@dataclass(frozen=True)
class Options:
    years: int
    classics_line: int
    all_citers: bool = False
    no_citers: bool = False


@dataclass
class SeedCount:
    seed: ExploreSeed
    openalex_id: Optional[str]
    citers_from: date
    similar_from: date
    citers: Optional[int] = None      # OpenAlex's count; None when not asked (no ID, or --no-citers)
    classic: bool = False

    def citers_pulled(self, opts: Options) -> int:
        if opts.no_citers or self.citers is None or (self.classic and not opts.all_citers):
            return 0
        return self.citers


@dataclass
class Estimate:
    seed_set: SeedSet
    opts: Options
    counts: List[SeedCount] = field(default_factory=list)
    share: Optional[float] = None     # of citation and s2_similar papers in the store, the share above the bar
    requests: int = 0
    today: date = field(default_factory=date.today)

    @property
    def citers(self) -> int:
        return sum(c.citers_pulled(self.opts) for c in self.counts)

    @property
    def similar_bound(self) -> int:
        return SIMILAR_MAX * sum(1 for c in self.counts if c.similar_from < self.today)

    @property
    def total_bound(self) -> int:
        return self.citers + self.similar_bound

    @property
    def classics(self) -> List[SeedCount]:
        return sorted((c for c in self.counts if c.classic), key=lambda c: -(c.citers or 0))


def window_start(today: date, years: int) -> date:
    return today - timedelta(days=round(365.25 * years))


def _from(conn: sqlite3.Connection, doi: str, source: str, start: date) -> date:
    """Where a seed's pull starts for one source: the window start, or the day an earlier run reached."""
    through = asked_through(conn, doi, source)
    if through is None:
        return start
    return max(start, date.fromisoformat(through))


def openalex_ids(client: Optional[JsonClient], conn: sqlite3.Connection, dois: Sequence[str],
                 now: datetime) -> Dict[str, str]:
    """Seed DOI -> OpenAlex ID, looking up (through the library lookup the citation feed uses) the ones not
    known yet; with no client only the known ones."""
    if client is not None:
        due = _due(conn, "library_topics", "openalex_id", list(dois), now, RETRY_NONE_SEED_DAYS)
        if due:
            lookup(client, conn, due, now, "explore seeds (OpenAlex)")
    if not dois:
        return {}
    rows = conn.execute(f"SELECT doi, openalex_id FROM library_topics WHERE openalex_id IS NOT NULL AND doi IN "
                        f"({', '.join('?' * len(dois))})", list(dois)).fetchall()
    return {str(r[0]): str(r[1]) for r in rows}


def count_citers(client: JsonClient, openalex_id: str, since: date, types_cut: bool) -> int:
    types = f",{OPENALEX_TYPE_FILTER}" if types_cut else ""
    body = client.get(f"{OPENALEX_API}/works", {"filter": f"cites:{openalex_id},from_publication_date:"
                                                          f"{since.isoformat()}{types}", "per-page": "1"})
    return int(((body or {}).get("meta") or {}).get("count") or 0)


def store_share(conn: sqlite3.Connection, version: Optional[str]) -> Optional[float]:
    """Of the scored papers the citation and s2_similar feeds brought, the share above the bar under `version`."""
    if version is None:
        return None
    row = conn.execute(
        "SELECT COUNT(*), SUM(s.above_bar) FROM scores s WHERE s.model_version = ? AND s.cand_id IN "
        "(SELECT cand_id FROM sightings WHERE feed IN ('citation', 's2_similar'))", (version,)).fetchone()
    n, above = int(row[0] or 0), int(row[1] or 0)
    return above / n if n else None


def estimate(conn: sqlite3.Connection, client: JsonClient, seed_set: SeedSet, opts: Options, now: datetime,
             version: Optional[str], types_cut: bool) -> Estimate:
    """One count request per seed with an OpenAlex ID (none with --no-citers)."""
    today = now.date()
    start = window_start(today, opts.years)
    ids = openalex_ids(client, conn, [s.doi for s in seed_set.seeds], now)
    est = Estimate(seed_set, opts, share=store_share(conn, version), today=today)
    for seed in seed_set.seeds:
        c = SeedCount(seed, ids.get(seed.doi), _from(conn, seed.doi, CITERS, start),
                      _from(conn, seed.doi, SIMILAR, start))
        if c.openalex_id is not None and not opts.no_citers and c.citers_from < today:
            c.citers = count_citers(client, c.openalex_id, c.citers_from, types_cut)
            est.requests += 1
            c.classic = c.citers > opts.classics_line
        est.counts.append(c)
    return est


def _n(x: int) -> str:
    return f"{x:,}"


def lines(est: Estimate, max_papers: int) -> List[str]:
    """The printout: totals by source, the top seeds, totals by collection, classics, skipped seeds, trims."""
    o = est.opts
    seeds = len(est.counts)
    out = [f"Explore estimate: {est.seed_set.target_words}; {seeds} seeds, {len(est.seed_set.skipped)} items "
           f"skipped; citers from the last {o.years} year{'s' if o.years != 1 else ''}"
           + ("; the named collection is a Reference collection, so its papers seed on purpose"
              if est.seed_set.reference_named else "")]
    no_id = sum(1 for c in est.counts if c.openalex_id is None)
    citers_line = ("Citers: not pulled (--no-citers)" if o.no_citers else
                   f"Citers (OpenAlex): {_n(est.citers)}" + (f"; {no_id} seeds without an OpenAlex ID" if no_id else "")
                   + (f"; classics' citers {'included (--all-citers)' if o.all_citers else 'skipped'}"
                      if est.classics else ""))
    out.append(citers_line)
    asked = sum(1 for c in est.counts if c.similar_from < est.today)
    out.append(f"Similar (Semantic Scholar and PubMed): up to {SIMILAR_MAX} a seed, at most {_n(est.similar_bound)} "
               f"from {asked} seeds")
    out.append(f"At most {_n(est.total_bound)} papers"
               + (f"; about {est.share:.0%} of such papers in the store were above the bar, so about "
                  f"{_n(round(est.total_bound * est.share))} would go to triage at most" if est.share is not None
                  else ""))
    top = sorted(est.counts, key=lambda c: -c.citers_pulled(o))[:TOP_SEEDS]
    if any(c.citers_pulled(o) for c in top):
        out.append("Top seeds by citers pulled:")
        out += [f"  {_n(c.citers_pulled(o))}  {c.seed.title[:90]} ({c.seed.doi})" for c in top if c.citers_pulled(o)]
    by_col: Dict[str, List[int]] = {}
    for c in est.counts:
        for name in c.seed.collections or ("(no collection)",):
            row = by_col.setdefault(name, [0, 0])
            row[0] += 1
            row[1] += c.citers_pulled(o)
    if len(by_col) > 1:
        out.append("By collection (seeds, citers):")
        out += [f"  {name}: {n}, {_n(cit)}" for name, (n, cit) in sorted(by_col.items(), key=lambda kv: -kv[1][1])]
    if est.classics:
        out.append(f"Classics (more than {_n(o.classics_line)} citers in the window; "
                   + ("citers pulled):" if o.all_citers else "citers skipped, similar papers still pulled):"))
        out += [f"  {_n(c.citers or 0)}  {c.seed.title[:90]} ({c.seed.doi})" for c in est.classics]
    if est.seed_set.skipped:
        out.append("Skipped items:")
        out += [f"  {s.skipped}: {s.title[:90] or s.item_key}" for s in est.seed_set.skipped]
    out += trims(est, max_papers)
    return out


def trims(est: Estimate, max_papers: int) -> List[str]:
    """Ways to make the run smaller, each with what it saves."""
    o = est.opts
    out: List[str] = []
    if o.all_citers and est.classics:
        saved = sum(c.citers or 0 for c in est.classics)
        out.append(f"  without --all-citers: {_n(saved)} fewer (the classics' citers)")
    if not o.no_citers and est.citers:
        if o.years > 1:
            out.append(f"  --years 1: citers from the last year only (roughly {_n(est.citers // o.years)} instead of "
                       f"{_n(est.citers)})")
        out.append(f"  --no-citers: similar papers only, at most {_n(est.similar_bound)}")
        top = sorted(est.counts, key=lambda c: -c.citers_pulled(o))[:3]
        share = sum(c.citers_pulled(o) for c in top)
        if share:
            out.append(f"  the top 3 seeds bring {_n(share)} of the {_n(est.citers)} citers: a smaller collection "
                       "without them, or --years 1, would leave those out")
    if not out:
        return []
    head = (f"Over explore_max_papers ({_n(max_papers)}): pass --yes to run it as it is, or trim:"
            if est.total_bound > max_papers else "To make it smaller:")
    return [head, *out]


__all__ = ["Estimate", "NO_ID", "Options", "SIMILAR_MAX", "SeedCount", "count_citers", "estimate", "lines",
           "openalex_ids", "store_share", "trims", "window_start"]
