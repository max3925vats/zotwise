"""Published versions for the preprints every feed brings in, not only the alerts.

Which candidates: preprints (a preprint DOI prefix, `posted-content`, OpenAlex `preprint`, findpapers' preprint
flag) with a DOI, not removed by a cut that is on. Library preprints are looked up too: their published version
is what the "Published version of a preprint in your library" section lists. Only preprints above the bar under the
score in use, or in the library, are looked up: most preprints a run brings are below the bar and never shown, and
the lookups (Crossref title searches above all) are slow. A preprint with no score yet counts as below the bar. One
left out keeps `published_checked_at` empty, so if a later score or bar lifts it above the bar, the next run,
recheck or catch-up takes it. Three callers choose among them:

- every discovery run, after scoring: the preprints sighted by this run that were never looked up (`new_due`);
  what the lookup creates or merges into is then scored again;
- the Sunday run: preprints last looked up more than `preprint_recheck_days` ago, oldest first, at most
  `preprint_recheck_per_run`, none posted more than `preprint_recheck_years` ago (`recheck_due`);
- `discovery preprints published`: every preprint never looked up, the one-time catch-up (`catchup_due`).

The lookup is the alert resolver's (published.py), its sources asked in CANDIDATE_ORDER. When a published version
is found it is stored and merged, never swapped in place: when its DOI is already a candidate the preprint is
merged into it (merge.py: sightings, `shown` rows, labels and verdicts move; a verdict only when the published one
has none; a preprint in a Batch API request still out waits); otherwise the published candidate is created from
its registry record, with `preprint_doi` set and no sighting of its own, and storing it merges the preprint in.
`published_checked_at` is set on the preprint when nothing is found, and on the published candidate when one is,
with `published_source`. `mark_in_library` then runs, so a published version whose preprint is in the library
gets `library_has_preprint`.

A service that is down leaves its preprint unlooked-up for a later run; an OpenAlex budget stop, a Crossref block,
or repeated failures stop the pass (Registry's Stop) with what is done kept, committed chunk by chunk.
"""

import json
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import AbstractSet, Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..net.http import NetworkError
from ..net.services import crossref_client, openalex_client
from .alerts.match import TitleRule
from .alerts.matching import build_resolver, more_clients
from .alerts.registry import Record, Stop
from .merge import merge_candidates
from .published import CANDIDATE_ORDER, PREPRINT_PREFIXES, PreprintFinder
from .store import NOT_SLIMMED, Candidate, library_openalex_ids, mark_in_library, upsert

CHUNK = 50                    # preprints per OpenAlex prefetch and per commit
WAITING = "merges waiting for a batch"

_PREPRINT = ("(c.is_preprint = 1 OR lower(c.work_type) IN ('posted-content', 'preprint') OR "
             + " OR ".join("c.doi LIKE ?" for _ in PREPRINT_PREFIXES) + ")")
_PREFIXES = tuple(f"{p}%" for p in PREPRINT_PREFIXES)
_COLUMNS = "c.cand_id, c.doi, c.title, c.authors, c.year, c.pub_date, c.work_type, c.is_preprint, c.in_library"
# Never a seen record: it is below the bar and never shown, so its published version would serve nothing.
_BASE = f"SELECT {_COLUMNS} FROM candidates c WHERE c.doi IS NOT NULL AND {NOT_SLIMMED} AND {_PREPRINT}"
# In the library, or above the bar under the version given (the score in use).
_WORTH = (" AND (c.in_library = 1 OR EXISTS (SELECT 1 FROM scores s WHERE s.cand_id = c.cand_id "
          "AND s.model_version = ? AND s.above_bar = 1))")


def _worth(version: Optional[str]) -> Tuple[str, Tuple[str, ...]]:
    """The above-the-bar-or-library filter and its parameter; with no version, library preprints only."""
    return _WORTH, (version or "",)


def _filtered(rows: Sequence[sqlite3.Row], skip: AbstractSet[int]) -> List[sqlite3.Row]:
    return [r for r in rows if int(r["cand_id"]) not in skip]


def _new(conn: sqlite3.Connection, run_id: str, skip: AbstractSet[int], worth: str,
         extra: Tuple[str, ...]) -> List[sqlite3.Row]:
    sql = (_BASE + " AND c.published_checked_at IS NULL AND EXISTS (SELECT 1 FROM sightings g WHERE "
           "g.cand_id = c.cand_id AND g.run_id = ?)" + worth + " ORDER BY c.cand_id")
    return _filtered(conn.execute(sql, (*_PREFIXES, run_id, *extra)).fetchall(), skip)


def new_due(conn: sqlite3.Connection, run_id: str, skip: AbstractSet[int] = frozenset(),
            version: Optional[str] = None) -> List[sqlite3.Row]:
    """Preprints sighted by this run, never looked up, above the bar under `version` or in the library."""
    return _new(conn, run_id, skip, *_worth(version))


def new_below_bar(conn: sqlite3.Connection, run_id: str, skip: AbstractSet[int] = frozenset(),
                  version: Optional[str] = None) -> int:
    """How many preprints this run sighted that `new_due` leaves out for being below the bar."""
    return len(_new(conn, run_id, skip, "", ())) - len(new_due(conn, run_id, skip, version))


def recheck_due(conn: sqlite3.Connection, now: datetime, days: int, years: int, cap: int,
                skip: AbstractSet[int] = frozenset(), version: Optional[str] = None) -> List[sqlite3.Row]:
    """Preprints last looked up more than `days` ago, oldest first, at most `cap`; one posted more than `years`
    ago (by its date, else its year) is no longer rechecked."""
    if cap <= 0:
        return []
    before = (now - timedelta(days=days)).isoformat()
    oldest = now.date() - timedelta(days=round(365.25 * years))
    worth, extra = _worth(version)
    sql = (_BASE + " AND c.published_checked_at IS NOT NULL AND c.published_checked_at < ? "
           "AND (CASE WHEN c.pub_date IS NOT NULL AND c.pub_date != '' THEN c.pub_date >= ? "
           "ELSE c.year IS NULL OR c.year >= ? END)" + worth + " ORDER BY c.published_checked_at, c.cand_id")
    rows = _filtered(conn.execute(sql, (*_PREFIXES, before, oldest.isoformat(), oldest.year, *extra)).fetchall(),
                     skip)
    return rows[:cap]


def all_preprints(conn: sqlite3.Connection, skip: AbstractSet[int] = frozenset(),
                  version: Optional[str] = None) -> int:
    """How many preprints the lookup would ever take, looked up or not: above the bar or in the library."""
    worth, extra = _worth(version)
    return len(_filtered(conn.execute(_BASE + worth, (*_PREFIXES, *extra)).fetchall(), skip))


def catchup_due(conn: sqlite3.Connection, skip: AbstractSet[int] = frozenset(),
                version: Optional[str] = None) -> List[sqlite3.Row]:
    """Every preprint never looked up that is above the bar under `version` or in the library, in the order
    stored."""
    worth, extra = _worth(version)
    sql = _BASE + " AND c.published_checked_at IS NULL" + worth + " ORDER BY c.cand_id"
    return _filtered(conn.execute(sql, (*_PREFIXES, *extra)).fetchall(), skip)


@dataclass
class PublishedStats:
    """What one pass did, for its lines and the run's counts."""

    checked: int = 0
    found: Counter = field(default_factory=Counter)        # per source
    merged: int = 0               # into a published version already stored
    created: int = 0              # published candidates created
    waiting: int = 0              # merges deferred: the preprint is in a Batch API request still out
    library_flagged: int = 0      # published versions whose preprint is in the library
    left: int = 0                 # a service was down: looked up again later
    stopped: str = ""
    requests: Counter = field(default_factory=Counter)
    seconds: float = 0.0
    below_bar: Optional[int] = None   # left out for being below the bar (a run's new preprints); None: not counted
    published: List[int] = field(default_factory=list)    # candidates created or merged into, to score again

    def counts(self) -> Dict[str, Any]:
        return {"checked": self.checked, "found": dict(self.found), "merged": self.merged, "created": self.created,
                "waiting": self.waiting, "library_flagged": self.library_flagged, "left": self.left,
                "stopped": self.stopped, "requests": dict(self.requests),
                **({"below_bar": self.below_bar} if self.below_bar is not None else {})}

    def lines(self, label: str) -> List[str]:
        found = sum(self.found.values())
        by = ", ".join(f"{k} {v}" for k, v in sorted(self.found.items()))
        looked = (f"{self.checked} above the bar or in the library looked up ({self.below_bar} below the bar "
                  f"skipped)" if self.below_bar is not None else f"{self.checked} looked up for a published version")
        line = (f"{label}: {looked}; found {found}"
                + (f" ({by})" if by else "") + f"; merged into a stored candidate {self.merged}, new published "
                f"candidates {self.created}, library preprints flagged {self.library_flagged}")
        if self.waiting:
            line += (f", {self.waiting} merge{'' if self.waiting == 1 else 's'} deferred (the preprint is in a "
                     "Batch API request still out)")
        if self.left:
            line += f"; {self.left} left for a later run (a service did not answer)"
        out = [line]
        if self.stopped:
            out.append(f"  stopped early: {self.stopped}")
        return out


def finder_for(cfg: Any) -> PreprintFinder:
    """The live lookup: OpenAlex, Crossref, DataCite, Europe PMC, arXiv and bioRxiv, no article pages."""
    resolver = build_resolver(crossref_client(cfg.crossref_mailto), openalex_client(cfg.openalex_api_key),
                              TitleRule.from_config(cfg), more_clients((), cfg.arxiv_mailto))
    return resolver.preprints


def _stored_record(row: sqlite3.Row) -> Record:
    """A record from the stored candidate, for a preprint no registry answers for (its arXiv and title steps can
    still run)."""
    authors = tuple(json.loads(row["authors"] or "[]"))
    cand = Candidate(title=row["title"] or "", doi=row["doi"], authors=authors, year=row["year"],
                     work_type=row["work_type"], is_preprint=True)
    return Record(cand, "store", str(row["work_type"] or "").lower())


class _Pass:
    """One pass over chosen preprints; see the module notes."""

    def __init__(self, conn: sqlite3.Connection, finder: PreprintFinder, items: Sequence[Dict[str, Any]],
                 now: Callable[[], datetime], stats: PublishedStats) -> None:
        self.conn, self.finder, self.items, self.now, self.stats = conn, finder, items, now, stats
        self.library_ids = library_openalex_ids(conn, items)
        self.published: List[int] = []
        self.tick: Optional[Callable[[int, int], None]] = None     # the live progress line, when given

    def _checked(self, cand_id: int, source: Optional[str] = None) -> None:
        self.conn.execute("UPDATE candidates SET published_checked_at = ?, published_source = "
                          "COALESCE(?, published_source) WHERE cand_id = ?", (self.now().isoformat(), source, cand_id))

    def one(self, row: sqlite3.Row) -> None:
        src, doi = int(row["cand_id"]), row["doi"]
        self.stats.checked += 1
        rec = self.finder.reg.lookup(doi) or _stored_record(row)
        found, source = self.finder.published(rec, CANDIDATE_ORDER)
        target = found.cand.doi if found is not None else None
        if found is None or not target or target == doi:
            self._checked(src)
            return
        self.stats.found[source] += 1
        moved: Counter = Counter()
        existing = self.conn.execute("SELECT cand_id FROM candidates WHERE doi = ?", (target,)).fetchone()
        if existing is not None:
            dst = int(existing[0])
            self.conn.execute("UPDATE candidates SET preprint_doi = COALESCE(preprint_doi, ?) WHERE cand_id = ?",
                              (doi, dst))
            merge_candidates(self.conn, src, dst, moved)
            # A merge held back by a batch still out is counted as deferred below, not as merged.
            if not moved[WAITING]:
                self.stats.merged += 1
        else:
            dst = upsert(self.conn, replace(found.cand, preprint_doi=doi), "", "", "", self.now(), self.library_ids,
                         moved=moved, commit=False, sighting=False)
            self.stats.created += 1
        if moved[WAITING]:
            # The preprint stays until its batch is in; the published version carries its DOI, so the next store
            # of either merges them.
            self.stats.waiting += 1
            self._checked(src)
        self._checked(dst, source)
        self.published.append(dst)

    def run(self, rows: Sequence[sqlite3.Row], after_chunk: Optional[Callable[[], None]] = None,
            clock: Callable[[], float] = time.monotonic) -> None:
        t0 = clock()
        try:
            for start in range(0, len(rows), CHUNK):
                chunk = rows[start:start + CHUNK]
                dois = [r["doi"] for r in chunk]
                # The batched sources first: OpenAlex records (with their locations) and arXiv, 50 IDs a request.
                self.finder.reg.prefetch(dois)
                self.finder.prefetch_arxiv(dois)
                for row in chunk:
                    try:
                        self.one(row)
                    except NetworkError as exc:
                        if not exc.outage:
                            raise
                        self.stats.left += 1
                    if self.tick is not None:
                        self.tick(self.stats.checked, sum(self.stats.found.values()))
                self.conn.commit()
                if after_chunk is not None:
                    after_chunk()
        except Stop as exc:
            self.stats.stopped = str(exc)
            self.conn.commit()
        finally:
            self.stats.requests.update(self.finder.reg.counts)
            self.stats.seconds += clock() - t0
            self._flag()

    def _flag(self) -> None:
        if not self.published:
            return
        mark_in_library(self.conn, self.items)
        ids = sorted(set(self.published))
        marks = ", ".join("?" * len(ids))
        self.stats.library_flagged += int(self.conn.execute(
            f"SELECT COUNT(*) FROM candidates WHERE library_has_preprint = 1 AND cand_id IN ({marks})", ids)
            .fetchone()[0])


def look_up(conn: sqlite3.Connection, finder: PreprintFinder, rows: Sequence[sqlite3.Row],
            items: Sequence[Dict[str, Any]], now: Callable[[], datetime],
            after_chunk: Optional[Callable[[], None]] = None, stats: Optional[PublishedStats] = None,
            clock: Callable[[], float] = time.monotonic,
            tick: Optional[Callable[[int, int], None]] = None) -> PublishedStats:
    """Looks each row's preprint up and stores what is found (module notes). `after_chunk` runs after each
    chunk's commit; an exception it raises ends the pass there (the catch-up giving way)."""
    stats = stats or PublishedStats()
    one = _Pass(conn, finder, items, now, stats)
    one.tick = tick
    one.run(rows, after_chunk, clock)
    stats.published.extend(one.published)
    return stats


__all__ = ["CHUNK", "PublishedStats", "all_preprints", "catchup_due", "finder_for", "look_up", "new_below_bar",
           "new_due", "recheck_due"]
