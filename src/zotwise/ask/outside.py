"""`outside_citations(item_keys)`: works the given papers cite that the library lacks.

The reference lists are the OpenAlex cache refs resolve already keeps,
read only. Titles, years and DOIs of the cited works are fetched from OpenAlex the first time a work is
shown and kept in <data_dir>/refs/openalex_works.sqlite; a work OpenAlex does not return is kept as not
found, so it is never asked for again. A failed request caches nothing and the answer says so.
"""

import json
import logging
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from ..config import Config
from ..refs.cache import OPENALEX_NAME
from ..refs.client import OPENALEX_API, JsonClient, NetworkError, openalex_client
from ..refs.openalex import _bare_doi, _short
from .common import Refusal, connect_ro, item_key, snapshot

logger = logging.getLogger(__name__)

WORKS_NAME = "openalex_works.sqlite"
OUTSIDE_MAX = 25
# Candidates looked up per call: a cited work whose DOI turns out to be in the library (an item whose
# OpenAlex id was not known) drops out, so a few more than the cap are fetched.
CANDIDATES = 50
FILTER_BATCH = 50           # ids per filter request, as for the DOI filter
_SELECT = "id,doi,display_name,publication_year"

WORKS_SCHEMA = """
CREATE TABLE IF NOT EXISTS works (
    work_id TEXT PRIMARY KEY,     -- OpenAlex short id (W...)
    found INTEGER,                -- 0 when OpenAlex returned nothing for the id (kept, never asked again)
    title TEXT,
    year INTEGER,
    doi TEXT,                     -- bare, lowercased
    fetched_at TEXT
);
"""


def _open_works(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(WORKS_SCHEMA)
    return conn


def _fetch(client: JsonClient, ids: List[str]) -> Dict[str, Dict[str, Any]]:
    """Short id -> work for one filter request.

    Raises:
        NetworkError: A failed request; a 404 from the list endpoint counts as one.
    """
    body = client.get(f"{OPENALEX_API}/works", {"filter": "openalex:" + "|".join(ids), "select": _SELECT,
                                                "per-page": str(len(ids))})
    if body is None:
        raise NetworkError(f"HTTP 404 from {OPENALEX_API}/works (list endpoint)", outage=False, status=404)
    return {_short(w["id"]): w for w in body.get("results") or [] if w.get("id")}


def fill_works(conn: sqlite3.Connection, client: JsonClient, ids: Sequence[str], now: datetime) -> Optional[str]:
    """Fetch and cache the ids not cached yet; the failure, when a request fails, or None."""
    have = {r["work_id"] for r in conn.execute(
        f"SELECT work_id FROM works WHERE work_id IN ({','.join('?' * len(ids))})", list(ids))} if ids else set()
    missing = [i for i in ids if i not in have]
    for start in range(0, len(missing), FILTER_BATCH):
        batch = missing[start:start + FILTER_BATCH]
        try:
            works = _fetch(client, batch)
        except NetworkError as exc:
            logger.warning("ask-openalex batch of %d failed, not cached: %s", len(batch), exc)
            return str(exc)
        for wid in batch:
            w = works.get(wid)
            conn.execute("INSERT OR REPLACE INTO works VALUES (?,?,?,?,?,?)",
                         (wid, int(w is not None), (w or {}).get("display_name"), (w or {}).get("publication_year"),
                          _bare_doi((w or {}).get("doi")), now.isoformat()))
        conn.commit()
    return None


def outside_citations(cfg: Config, keys: Sequence[str],
                      client_factory: Callable[[Optional[str]], JsonClient] = openalex_client) -> Dict[str, Any]:
    wanted = list(dict.fromkeys(item_key(k) for k in keys or []))
    if not wanted:
        raise Refusal("give at least one item key")
    refs_path = cfg.refs_dir / OPENALEX_NAME
    if not refs_path.is_file():
        raise Refusal("no OpenAlex reference lists cached yet: run `zotwise refs resolve` first")
    cache = connect_ro(refs_path)
    try:
        library_ids = {r[0] for r in cache.execute("SELECT work_id FROM works WHERE work_id IS NOT NULL")}
        lists = {r["item_key"]: r for r in cache.execute(
            f"SELECT item_key, has_list, referenced_works FROM works WHERE item_key IN ({','.join('?' * len(wanted))})",
            wanted)}
    finally:
        cache.close()
    snap = snapshot(cfg)
    library_dois = {_bare_doi(i.get("doi")) for i in snap.values() if i.get("doi")}
    citing: Dict[str, List[str]] = defaultdict(list)
    without = [k for k in wanted if k not in lists or not lists[k]["has_list"]]
    for key in wanted:
        if key in lists:
            for wid in dict.fromkeys(json.loads(lists[key]["referenced_works"] or "[]")):
                if wid not in library_ids:
                    citing[wid].append(key)
    counts = Counter({wid: len(ks) for wid, ks in citing.items()})
    # Most-cited first; ties by id, so the same call gives the same list.
    ranked = sorted(counts, key=lambda w: (-counts[w], w))
    candidates = ranked[:CANDIDATES]
    conn = _open_works(cfg.refs_dir / WORKS_NAME)
    try:
        failure = fill_works(conn, client_factory(cfg.openalex_api_key), candidates, datetime.now(timezone.utc))
        meta = {r["work_id"]: r for r in conn.execute(
            f"SELECT * FROM works WHERE work_id IN ({','.join('?' * len(candidates))})", candidates)} \
            if candidates else {}
    finally:
        conn.close()
    works: List[Dict[str, Any]] = []
    in_library = 0
    # Every candidate is looked at, not only the first OUTSIDE_MAX kept, so the total below drops all DOI matches
    # the cached titles can show. Works past the candidates have no DOI here and stay counted.
    for wid in candidates:
        m = meta.get(wid)
        if m is not None and m["doi"] and m["doi"] in library_dois:
            in_library += 1   # in the library after all: an item whose OpenAlex id refs resolve does not know
            continue
        if len(works) < OUTSIDE_MAX:
            works.append({"openalex_id": wid, "title": m["title"] if m else None, "year": m["year"] if m else None,
                          "doi": m["doi"] if m else None, "cited_by_count": counts[wid], "cited_by": citing[wid],
                          "found_in_openalex": bool(m["found"]) if m else None})
    total = len(ranked) - in_library
    notes = []
    if without:
        notes.append(f"no OpenAlex reference list for: {', '.join(without)}")
    if failure:
        notes.append(f"OpenAlex could not be reached for some titles ({failure}); they are retried on the next call")
    return {"item_keys": wanted, "works": works, "outside_works_total": total,
            "truncated": total > len(works), "notes": notes,
            "label": "works cited by these library papers, not in the library"}
