"""`discovery enrich --refresh primary-topic | language`: the fields the staged cuts judge by.

Candidates stored before a field was kept have none, so the cut that judges by it cannot say what it would
remove from them. This pass looks the field up once: every stored candidate with a DOI, not in the library and
the field's column empty, in 50-DOI batches through the same batching as enrichment
(library_oa.fetch_batches), selecting only `id,doi,<field>`. It writes that one column and nothing else on the
candidate, so it does not stamp `enriched_at` and leaves scores alone.

- `primary-topic`: `primary_topic_id`, for the `primary_topic` cut.
- `language`: `language` (OpenAlex ISO 639-1, lower case), for the `language` cut.

Resumable without bookkeeping: each batch is committed as it lands, and a filled candidate is no longer due.
A DOI OpenAlex does not know, or a work without the field, stays empty and is asked again on the next pass
(there is no column to mark it asked, and the pass must change nothing else). A stop on `BudgetExhausted`
leaves the rest due for the next pass after the reset.
"""

import sqlite3
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional

from ..net.http import JsonClient
from .library_oa import BatchStats, fetch_batches
from .records import language_code, short_openalex_id

PRIMARY_TOPIC = "primary-topic"
LANGUAGE = "language"
REFRESHABLE = (PRIMARY_TOPIC, LANGUAGE)


@dataclass(frozen=True)
class Field:
    """One refreshable field: the store column it fills, the OpenAlex `select`, how to read it from a work,
    and how the command names it in its lines."""

    column: str
    select: str
    read: Callable[[Mapping[str, Any]], Optional[str]]
    label: str     # "primary topic", "language"


FIELDS: Dict[str, Field] = {
    PRIMARY_TOPIC: Field("primary_topic_id", "id,doi,primary_topic",
                         lambda w: short_openalex_id((w.get("primary_topic") or {}).get("id")), "primary topic"),
    LANGUAGE: Field("language", "id,doi,language", lambda w: language_code(w.get("language")), "language"),
}


@dataclass
class RefreshStats(BatchStats):
    filled: int = 0
    no_value: int = 0     # known to OpenAlex, but OpenAlex gives it no value for the field
    unknown: int = 0      # a DOI OpenAlex does not know


def due(conn: sqlite3.Connection, name: str = PRIMARY_TOPIC) -> Dict[str, int]:
    """DOI -> cand_id for every candidate the refresh of `name` should ask about."""
    column = FIELDS[name].column    # a fixed column name from FIELDS, never user text
    rows = conn.execute(
        f"SELECT cand_id, doi FROM candidates WHERE in_library = 0 AND doi IS NOT NULL "
        f"AND {column} IS NULL ORDER BY cand_id").fetchall()
    return {r[1]: int(r[0]) for r in rows}


def _apply(conn: sqlite3.Connection, spec: Field, ids: Dict[str, int], group: List[str],
           works: Dict[str, Dict[str, Any]], stats: RefreshStats) -> None:
    for doi in group:
        work = works.get(doi)
        if work is None:
            stats.unknown += 1
            continue
        value = spec.read(work)
        if not value:
            stats.no_value += 1
            continue
        conn.execute(f"UPDATE candidates SET {spec.column} = ? WHERE cand_id = ?", (value, ids[doi]))
        stats.filled += 1
    conn.commit()


def refresh(client: JsonClient, conn: sqlite3.Connection, name: str) -> RefreshStats:
    """Fill the column of `name` for every candidate due; each batch is committed as it lands."""
    spec = FIELDS[name]
    ids = due(conn, name)
    stats = RefreshStats()
    fetch_batches(client, list(ids), spec.select, f"{spec.label} refresh (OpenAlex)", stats,
                  lambda group, works: _apply(conn, spec, ids, group, works, stats))
    return stats


def summary_line(stats: RefreshStats, name: str = PRIMARY_TOPIC) -> str:
    return (f"  requests {stats.requests}, filled {stats.filled}, unknown to OpenAlex {stats.unknown}, "
            f"no {FIELDS[name].label} in OpenAlex {stats.no_value}, failed (still due) {stats.failed}")
