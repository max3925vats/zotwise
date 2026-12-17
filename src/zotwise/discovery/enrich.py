"""Candidate enrichment before scoring: OpenAlex fields for candidates found elsewhere.

Candidates found by Crossref or Europe PMC lack OpenAlex's fields. Every candidate not in the library, not
scored under the current model version, with a DOI and no `enriched_at`, is looked up in OpenAlex in 50-DOI
batches (library_oa.fetch_batches, so the batching, the lone `,` or `|` DOI and the 400 split are the
library lookup's). Each answered candidate gets `openalex_id` when it had none, an abstract when it had none
(or only an alert snippet) (`abstract_source` openalex, `title_only` cleared), its primary topic and `language` when OpenAlex gives
them, `library_cites` (its referenced works that are library
papers) and `enriched_at`. A DOI OpenAlex does not know gets `enriched_at` and keeps what it had. A stop on
`BudgetExhausted` leaves the rest unenriched: they score with what they have and are enriched next time.
A seen record is never asked about.

`restore_seen` gives a seen record its full record back (a new weekly Scholar Alert sighted it): the same 50-DOI
lookup with the fields a feed's OpenAlex record carries, so it gains its abstract, authors, venue and ISSNs as well
as what enrichment fills. It is then a full record again (`slimmed_at` cleared) with no score rows, so the scoring
step that follows scores it afresh. One OpenAlex does not know, or with no DOI to ask by, comes back with what it
kept; one whose lookup failed or was stopped stays a seen record and is asked again next run.
"""

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import AbstractSet, Any, Callable, Dict, List, Optional, Sequence

from ..console import say
from ..net.http import JsonClient
from .library_oa import BatchStats, fetch_batches
from .progress import Ticker
from .records import OPENALEX, OPENALEX_SELECT, from_openalex, language_code, openalex_retracted, short_openalex_id
from .store import ALERT_SNIPPET, NOT_SLIMMED
from .vectors import rebuild_abstract

SELECT = "id,doi,abstract_inverted_index,referenced_works,primary_topic,language,is_retracted"


@dataclass
class EnrichStats(BatchStats):
    enriched: int = 0
    abstracts_gained: int = 0
    unknown: int = 0


def due(conn: sqlite3.Connection, model_version: str, skip: AbstractSet[int] = frozenset()) -> Dict[str, int]:
    """DOI -> cand_id for every candidate enrichment should ask about; `skip` holds candidates a cut removes."""
    rows = conn.execute(
        "SELECT cand_id, doi FROM candidates c WHERE in_library = 0 AND doi IS NOT NULL AND enriched_at IS NULL "
        f"AND {NOT_SLIMMED} AND NOT EXISTS (SELECT 1 FROM scores s WHERE s.cand_id = c.cand_id AND s.model_version = ?) "
        "ORDER BY cand_id", (model_version,)).fetchall()
    return {r[1]: int(r[0]) for r in rows if int(r[0]) not in skip}


def _abstract(work: Dict[str, Any]) -> Any:
    try:
        return rebuild_abstract(work.get("abstract_inverted_index"))
    except (AttributeError, TypeError):
        return None


def _apply(conn: sqlite3.Connection, ids: Dict[str, int], group: List[str], works: Dict[str, Dict[str, Any]],
           library_ids: AbstractSet[str], stamp: str, stats: EnrichStats) -> None:
    for doi in group:
        cand_id = ids[doi]
        work = works.get(doi)
        if work is None:
            stats.unknown += 1
            conn.execute("UPDATE candidates SET enriched_at = ? WHERE cand_id = ?", (stamp, cand_id))
            continue
        refs = {short_openalex_id(w) for w in work.get("referenced_works") or [] if isinstance(w, str)}
        # `cites` never counts the paper itself, so a feature never sees its own label.
        refs.discard(short_openalex_id(work.get("id")))
        row = conn.execute("SELECT openalex_id, abstract, abstract_source, retracted FROM candidates WHERE cand_id = ?",
                           (cand_id,)).fetchone()
        fill: Dict[str, Any] = {"library_cites": len(refs & set(library_ids)), "enriched_at": stamp}
        topic = short_openalex_id((work.get("primary_topic") or {}).get("id"))
        if topic:
            fill["primary_topic_id"] = topic
        language = language_code(work.get("language"))
        if language:
            fill["language"] = language
        flag = openalex_retracted(work)
        if flag is not None and (row[3] is None or flag > row[3]):
            fill["retracted"] = flag             # only ever raised: a later 0 never clears a retraction
        if row[0] is None and work.get("id"):
            fill["openalex_id"] = short_openalex_id(work["id"])
        # An alert snippet is no abstract: OpenAlex's replaces it.
        abstract = None if row[1] and row[2] != ALERT_SNIPPET else _abstract(work)
        if abstract:
            fill.update(abstract=abstract, abstract_source=OPENALEX, title_only=0)
            stats.abstracts_gained += 1
        stats.enriched += 1
        conn.execute(f"UPDATE candidates SET {', '.join(f'{c} = ?' for c in fill)} WHERE cand_id = ?",
                     [*fill.values(), cand_id])
    conn.commit()


def enrich(client: JsonClient, conn: sqlite3.Connection, model_version: str, library_ids: AbstractSet[str],
           now: datetime, skip: AbstractSet[int] = frozenset(), live: bool = False) -> EnrichStats:
    """Look up and fill every candidate due; each batch is committed as it lands. `live` (the discovery run)
    prints a progress line every 100 candidates or 5 minutes, and the step's requests at its end."""
    ids = due(conn, model_version, skip)
    if not live:
        return enrich_ids(client, conn, ids, library_ids, now)
    ticker = Ticker("enrichment", "looked up", len(ids))
    stats = enrich_ids(client, conn, ids, library_ids, now, ticker.tick)
    say(ticker.done_line())
    return stats


def enrich_ids(client: JsonClient, conn: sqlite3.Connection, ids: Dict[str, int], library_ids: AbstractSet[str],
               now: datetime, tick: Optional[Callable[[int, int], None]] = None) -> EnrichStats:
    """Look up and fill exactly these candidates (DOI -> cand_id): the learned fit's labelled ones."""
    stats = EnrichStats()
    stamp = now.isoformat()
    fetch_batches(client, list(ids), SELECT, "candidate enrichment (OpenAlex)", stats,
                  lambda group, works: _apply(conn, ids, group, works, library_ids, stamp, stats), tick)
    return stats


def restore_seen(client: JsonClient, conn: sqlite3.Connection, ids: Sequence[int], library_ids: AbstractSet[str],
                 now: datetime) -> EnrichStats:
    """Bring these seen records back as full records (module docstring); `stats.enriched` counts those whose record
    OpenAlex gave, `stats.unknown` those it did not know or that had no DOI."""
    stats = EnrichStats()
    stamp = now.isoformat()
    by_doi: Dict[str, int] = {}
    for cand_id in ids:
        row = conn.execute("SELECT doi FROM candidates WHERE cand_id = ? AND slimmed_at IS NOT NULL",
                           (int(cand_id),)).fetchone()
        if row is None:
            continue
        if row[0]:
            by_doi[row[0]] = int(cand_id)
        else:
            # Nothing to ask OpenAlex by: it comes back with its title, as the alert's own listing would give it.
            _unslim(conn, int(cand_id), {"title_only": 1})
            stats.unknown += 1
    if by_doi:
        fetch_batches(client, list(by_doi), OPENALEX_SELECT, "seen records back (OpenAlex)", stats,
                      lambda group, works: _restore(conn, by_doi, group, works, library_ids, stamp, stats))
    conn.commit()
    return stats


def _unslim(conn: sqlite3.Connection, cand_id: int, fill: Dict[str, Any]) -> None:
    """A full record again: the fields given, `slimmed_at` cleared and its score rows dropped, so the scoring step
    scores it under the bar in use rather than keeping the verdict it was slimmed under."""
    fill = {**fill, "slimmed_at": None}
    conn.execute(f"UPDATE candidates SET {', '.join(f'{c} = ?' for c in fill)} WHERE cand_id = ?",
                 [*fill.values(), cand_id])
    conn.execute("DELETE FROM scores WHERE cand_id = ?", (cand_id,))


def _restore(conn: sqlite3.Connection, ids: Dict[str, int], group: List[str], works: Dict[str, Dict[str, Any]],
             library_ids: AbstractSet[str], stamp: str, stats: EnrichStats) -> None:
    for doi in group:
        cand_id = ids[doi]
        work = works.get(doi)
        cand = from_openalex(work) if work is not None else None
        if cand is None:
            stats.unknown += 1
            _unslim(conn, cand_id, {"enriched_at": stamp, "title_only": 1})
            continue
        row = conn.execute("SELECT openalex_id, retracted FROM candidates WHERE cand_id = ?", (cand_id,)).fetchone()
        refs = set(cand.referenced_works or ())
        refs.discard(cand.openalex_id)       # as enrichment: a paper never cites itself into its own feature
        fill: Dict[str, Any] = {
            "abstract": cand.abstract, "abstract_source": OPENALEX if cand.abstract else None,
            "title_only": 0 if cand.abstract else 1,
            "authors": json.dumps(list(cand.authors)) if cand.authors else None, "venue": cand.venue,
            "issns": json.dumps(list(cand.issns)) if cand.issns else None,
            "library_cites": len(refs & set(library_ids)), "enriched_at": stamp}
        if cand.primary_topic:
            fill["primary_topic_id"] = cand.primary_topic
        if cand.language:
            fill["language"] = cand.language
        if cand.retracted is not None and (row[1] is None or cand.retracted > row[1]):
            fill["retracted"] = cand.retracted       # only ever raised
        if row[0] is None and cand.openalex_id:
            fill["openalex_id"] = cand.openalex_id
        stats.enriched += 1
        stats.abstracts_gained += bool(cand.abstract)
        _unslim(conn, cand_id, fill)
    conn.commit()
