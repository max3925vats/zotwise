"""Seeds for the `s2_recs` feed and their Semantic Scholar IDs.

Positive seeds: the SEEDS most recent saves from discovery notes (positives of source `zotero_save` with a
`shown` row, newest label first), topped up to SEEDS with the library papers most recently added to Zotero
(`date_added`) that have a DOI. Most positives were in the library when found, so "most recent" by label time
would only say when a sync wrote them; a save from a note is the signal, the library the fallback.
Negative seeds: the SEEDS most recent negatives of weight 1 (calibration ticks). Unsaved negatives (weight 0.5)
are never seeds.

The recommendations endpoint takes Semantic Scholar `paperId`s. A seed DOI with no `s2_ids` row, or a none
older than RETRY_NONE_DAYS, is looked up through `POST /graph/v1/paper/batch` (`DOI:<doi>`, BATCH a call); the
answer, or none, is stored with the time. A batch of FORMAT_CHECK_MIN or more DOIs that comes back all null
means the ID form is wrong, not that every paper is unknown: it raises S2FormatError and stores nothing for it.
"""

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from ..net.http import JsonClient, NetworkError
from .labels import EXPLORE, NEG, POS, POS_WEIGHT, SAVE
from .library_oa import _due
from .reference import learning
from .store import normalize_doi

S2_GRAPH = "https://api.semanticscholar.org/graph/v1"
BATCH_URL = f"{S2_GRAPH}/paper/batch"
SEEDS = 100
BATCH = 500                 # Semantic Scholar's cap on IDs per batch call
FORMAT_CHECK_MIN = 20


class S2FormatError(NetworkError):
    """Semantic Scholar knew none of a large batch of seed DOIs: the `DOI:` ID form has likely changed."""

    def __init__(self, n: int) -> None:
        super().__init__(f"Semantic Scholar knew none of {n} seed DOIs; the DOI: id form may have changed",
                         outage=False)


@dataclass(frozen=True)
class Seeds:
    """Seed DOIs, newest first, and where the positives came from."""

    positive: List[str]
    negative: List[str]
    from_saves: int
    from_library: int


@dataclass
class IdLookup:
    """DOI -> paperId for every seed Semantic Scholar knows (cached or just asked), and the asking done."""

    ids: Dict[str, str] = field(default_factory=dict)
    requests: int = 0
    asked: int = 0


def seeds(conn: Optional[sqlite3.Connection], items: Sequence[Dict[str, Any]], n: int = SEEDS) -> Seeds:
    """The positive and negative seed DOIs. `conn` None (a plan with no store yet): library papers only."""
    saves: List[str] = []
    negative: List[str] = []
    if conn is not None:
        saves = [str(r[0]) for r in conn.execute(
            "SELECT c.doi FROM labels l JOIN candidates c ON c.cand_id = l.cand_id "
            "WHERE l.label = ? AND l.source = ? AND c.doi IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM shown s WHERE s.cand_id = l.cand_id AND s.section IS NOT ?) "
            "ORDER BY l.time DESC, l.cand_id DESC", (POS, SAVE, EXPLORE))]
        negative = [str(r[0]) for r in conn.execute(
            "SELECT c.doi FROM labels l JOIN candidates c ON c.cand_id = l.cand_id "
            "WHERE l.label = ? AND l.weight >= ? AND c.doi IS NOT NULL ORDER BY l.time DESC, l.cand_id DESC",
            (NEG, POS_WEIGHT))]
    positive = list(dict.fromkeys(d for d in (normalize_doi(s) for s in saves) if d))[:n]
    from_saves = len(positive)
    # Newest added first; an item with no date sorts last. Ties keep the inventory order.
    # A Reference paper (reference.py) is never a positive.
    library = sorted(learning(items), key=lambda i: str(i.get("date_added") or ""), reverse=True)
    for item in library:
        if len(positive) >= n:
            break
        doi = normalize_doi(item.get("doi"))
        if doi and doi not in positive:
            positive.append(doi)
    taken = set(positive)
    neg = [d for d in dict.fromkeys(normalize_doi(s) for s in negative) if d and d not in taken][:n]
    return Seeds(positive, neg, from_saves, len(positive) - from_saves)


def ids_due(conn: Optional[sqlite3.Connection], dois: Sequence[str], now: datetime) -> List[str]:
    """Seed DOIs to ask about: no `s2_ids` row, or a none older than RETRY_NONE_DAYS."""
    if conn is None:
        return list(dict.fromkeys(dois))
    return _due(conn, "s2_ids", "paper_id", dois, now)


def _batch(client: JsonClient, chunk: Sequence[str]) -> List[Optional[str]]:
    body = client.post(BATCH_URL, {"fields": "paperId"}, {"ids": [f"DOI:{d}" for d in chunk]})
    if not isinstance(body, list) or len(body) != len(chunk):
        got = f"a list of {len(body)}" if isinstance(body, list) else type(body).__name__
        raise NetworkError(f"Semantic Scholar paper batch answered {got} for {len(chunk)} IDs", outage=False)
    out: List[Optional[str]] = []
    for paper in body:
        pid = paper.get("paperId") if isinstance(paper, dict) else None
        out.append(pid if isinstance(pid, str) and pid else None)
    if len(chunk) >= FORMAT_CHECK_MIN and not any(out):
        raise S2FormatError(len(chunk))
    return out


def paper_ids(client: JsonClient, conn: sqlite3.Connection, dois: Sequence[str], now: datetime) -> IdLookup:
    """The paperId of each seed DOI Semantic Scholar knows. Due DOIs are asked in batches of BATCH and every
    answer stored (a null as none); a failed batch raises after the earlier batches are stored."""
    out = IdLookup()
    due = ids_due(conn, dois, now)
    stamp = now.isoformat()
    for start in range(0, len(due), BATCH):
        chunk = due[start:start + BATCH]
        out.requests += 1
        answers = _batch(client, chunk)
        out.asked += len(chunk)
        conn.executemany("INSERT OR REPLACE INTO s2_ids (doi, paper_id, fetched_at) VALUES (?, ?, ?)",
                         [(d, pid, stamp) for d, pid in zip(chunk, answers)])
    wanted = list(dict.fromkeys(dois))
    for begin in range(0, len(wanted), 500):
        part = wanted[begin:begin + 500]
        for doi, pid in conn.execute(f"SELECT doi, paper_id FROM s2_ids WHERE paper_id IS NOT NULL AND doi IN "
                                     f"({', '.join('?' * len(part))})", part):
            out.ids[str(doi)] = str(pid)
    return out
