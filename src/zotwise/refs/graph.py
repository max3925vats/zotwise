"""The `citations` table and what pass B reads of it.

The library join is exact: a lowercased DOI against the Zotero snapshot, nothing fuzzy. An item
without a DOI is never a citation target. The table is rebuilt in full from the JSONs and both
caches; one row per citing and cited pair inside the library, plus one row per key citation that
resolved to a DOI outside it (for the DOI link only).
"""

import hashlib
import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple

from .cache import CROSSREF_NAME, OPENALEX_NAME, open_cache_readonly
from .crossref import MATCHED, string_hash

REBUILT = "refs_rebuilt_at"   # state meta key: set once a resolution has built the table
COLS = ("citing_key", "cited_key", "doi", "in_openalex", "key_citation", "ref_markers", "ref_hashes", "relations")

Cites = Dict[str, List[Dict[str, Any]]]   # citing item key -> its key_citations, in record order


@dataclass(frozen=True)
class Work:
    work_id: Optional[str]
    refs: Tuple[str, ...]
    has_list: bool


def load_works(conn: Optional[sqlite3.Connection]) -> Dict[str, Work]:
    if conn is None:
        return {}
    return {r["item_key"]: Work(r["work_id"], tuple(json.loads(r["referenced_works"] or "[]")), bool(r["has_list"]))
            for r in conn.execute("SELECT item_key, work_id, referenced_works, has_list FROM works")}


def openalex_digest(refs_dir: Path) -> Optional[str]:
    """Hash of the OpenAlex cache as related works read it: work id and reference list per item, for the
    render fingerprint. None while there is no cache."""
    conn = open_cache_readonly(refs_dir / OPENALEX_NAME)
    if conn is None:
        return None
    try:
        works = load_works(conn)
    finally:
        conn.close()
    rows = [[k, w.work_id, list(w.refs), w.has_list] for k, w in sorted(works.items())]
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def load_matched(conn: Optional[sqlite3.Connection]) -> Dict[str, str]:
    """String hash -> accepted DOI."""
    if conn is None:
        return {}
    return {r["ref_hash"]: r["doi"] for r in conn.execute("SELECT ref_hash, doi FROM strings WHERE status = ?",
                                                          (MATCHED,))}


def build_rows(items: List[Dict[str, Any]], cites: Cites, works: Dict[str, Work],
               matched: Dict[str, str]) -> List[Dict[str, Any]]:
    """Pure: the table's rows, sorted. A paper citing itself (same DOI) is no edge."""
    by_doi: Dict[str, List[str]] = defaultdict(list)
    doi_of: Dict[str, str] = {}
    for item in items:
        if item.get("doi"):
            by_doi[item["doi"].lower()].append(item["item_key"])
            doi_of[item["item_key"]] = item["doi"].lower()
    by_work: Dict[str, List[str]] = defaultdict(list)
    for key, work in works.items():
        if work.work_id and key in doi_of:
            by_work[work.work_id].append(key)
    pairs: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def pair(citing: str, cited: str) -> Dict[str, Any]:
        return pairs.setdefault((citing, cited), {"citing_key": citing, "cited_key": cited, "doi": doi_of.get(cited),
                                                  "in_openalex": 0, "key_citation": 0, "ref_markers": [],
                                                  "ref_hashes": [], "relations": []})

    for citing, work in works.items():
        if citing not in doi_of or not work.has_list:
            continue
        for ref in work.refs:
            for cited in by_work.get(ref, []):
                if cited != citing:
                    pair(citing, cited)["in_openalex"] = 1
    outside: List[Dict[str, Any]] = []
    for citing, cite_list in cites.items():
        for c in cite_list:
            text = c.get("reference_string")
            if not isinstance(text, str):
                continue
            h = string_hash(text)
            doi = matched.get(h)
            if not doi:
                continue
            marker, relation = c.get("ref_marker"), c.get("relation")
            if doi == doi_of.get(citing):
                continue   # the citing paper's own DOI gets no link, even when a duplicate item shares it
            targets = [k for k in by_doi.get(doi, []) if k != citing]
            if not targets and doi in by_doi:
                continue   # only the paper itself carries this DOI
            if not targets:
                outside.append({"citing_key": citing, "cited_key": None, "doi": doi, "in_openalex": 0,
                                "key_citation": 1, "ref_markers": [marker], "ref_hashes": [h], "relations": [relation]})
            for cited in targets:
                row = pair(citing, cited)
                row["key_citation"] = 1
                row["ref_markers"].append(marker)
                row["ref_hashes"].append(h)
                row["relations"].append(relation)
    rows = list(pairs.values()) + outside
    return sorted(rows, key=lambda r: (r["citing_key"], r["cited_key"] or "", r["doi"] or "", r["ref_hashes"]))


def write_rows(conn: sqlite3.Connection, rows: List[Dict[str, Any]], now: datetime) -> bool:
    """Replace the table; True when its content changed."""
    before = table_digest(conn)
    conn.execute("DELETE FROM citations")
    conn.executemany(f"INSERT INTO citations ({', '.join(COLS)}) VALUES ({', '.join('?' * len(COLS))})",
                     [[json.dumps(r[c]) if c in ("ref_markers", "ref_hashes", "relations") else r[c] for c in COLS]
                      for r in rows])
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (REBUILT, now.isoformat()))
    conn.commit()
    return table_digest(conn) != before


def table_digest(conn: sqlite3.Connection) -> str:
    rows = conn.execute(f"SELECT {', '.join(COLS)} FROM citations ORDER BY {', '.join(COLS)}").fetchall()
    return hashlib.sha256(json.dumps([list(r) for r in rows]).encode()).hexdigest()


@dataclass(frozen=True)
class Citer:
    """One library item citing a paper, for the note's Cited by section."""

    citing_key: str
    relations: Tuple[str, ...]    # its key citation relations for this paper; empty for OpenAlex only


@dataclass(frozen=True)
class RefsView:
    """Everything pass B reads from the reference layer. A pure function of the table and the OpenAlex cache."""

    links: Dict[Tuple[str, str], Tuple[Optional[str], Optional[str]]]   # (citing, string hash) -> (cited key, doi)
    cited_by: Dict[str, Tuple[Citer, ...]]
    has_list: FrozenSet[str]                                            # items OpenAlex gave a reference list
    digest: str

    def link(self, citing: str, reference_string: Any) -> Tuple[Optional[str], Optional[str]]:
        if not isinstance(reference_string, str):
            return None, None
        return self.links.get((citing, string_hash(reference_string)), (None, None))


def view_from(rows: List[Dict[str, Any]], has_list: Set[str]) -> RefsView:
    links: Dict[Tuple[str, str], Tuple[Optional[str], Optional[str]]] = {}
    cited_by: Dict[str, List[Citer]] = defaultdict(list)
    for r in rows:
        for h in r["ref_hashes"]:
            links.setdefault((r["citing_key"], h), (r["cited_key"], r["doi"]))
        if r["cited_key"]:
            relations = tuple(dict.fromkeys(x for x in r["relations"] if x))
            cited_by[r["cited_key"]].append(Citer(r["citing_key"], relations))
    digest = hashlib.sha256(json.dumps([rows, sorted(has_list)], sort_keys=True).encode()).hexdigest()
    return RefsView(links, {k: tuple(v) for k, v in cited_by.items()}, frozenset(has_list), digest)


def load_view(state_path: Path, refs_dir: Path) -> Optional[RefsView]:
    """None before any resolution has built the table (the note then says `Not resolved yet.`). Read-only."""
    if not state_path.exists():
        return None
    conn = sqlite3.connect(f"file:{state_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "citations" not in tables or "meta" not in tables:
            return None
        if conn.execute("SELECT 1 FROM meta WHERE key = ?", (REBUILT,)).fetchone() is None:
            return None
        rows = [{c: (json.loads(r[c]) if c in ("ref_markers", "ref_hashes", "relations") else r[c]) for c in COLS}
                for r in conn.execute(f"SELECT {', '.join(COLS)} FROM citations")]
    finally:
        conn.close()
    oa = open_cache_readonly(refs_dir / OPENALEX_NAME)
    try:
        has_list = {k for k, w in load_works(oa).items() if w.has_list}
    finally:
        if oa is not None:
            oa.close()
    rows.sort(key=lambda r: (r["citing_key"], r["cited_key"] or "", r["doi"] or "", r["ref_hashes"]))
    return view_from(rows, has_list)


def crossref_path(refs_dir: Path) -> Path:
    return refs_dir / CROSSREF_NAME
