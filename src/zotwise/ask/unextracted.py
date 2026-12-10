"""`unextracted(text)`: library papers not yet extracted, by metadata only.

Reading a paper is ingest's job, so nothing here opens a PDF. The candidates are the inventory items
ingest would queue now (the same `decide` rules) that have no kept extraction in
the state database. They are searched by title, abstract and tags through a small FTS5 index built in
memory per call: the inventory is a few thousand items at most, so building it costs milliseconds, and
it gives the same query syntax, ranking and snippets as `search`.
"""

import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

from ..config import Config
from ..ingest import state as st
from ..ingest.queue import decide, extracted_elsewhere, shared_hashes
from ..ingest.skill import SkillError, skill_version
from .common import Refusal, snapshot

MAX_HITS = 20
INGEST_COMMAND = "uv run zotwise ingest --items"
_WORD = re.compile(r"\w+", re.UNICODE)


def extracted_keys(state_path: Path) -> Set[str]:
    """Item keys with a kept extraction (ok or model mismatch) at any skill version; empty without a state
    database. Opened read-only, so a running ingest is never disturbed."""
    conn = st.open_readonly(state_path)
    if conn is None:
        return set()
    try:
        return {r["item_key"] for r in conn.execute(
            "SELECT DISTINCT item_key FROM extractions WHERE outcome IN ('ok', 'model_mismatch')")}
    finally:
        conn.close()


def _candidates(cfg: Config) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """The whole inventory, and the inventory items ingest would queue that have never been extracted."""
    items = list(snapshot(cfg).values())
    if not items:
        raise Refusal("the Zotero inventory is missing or unreadable: run `uv run zotwise zotero inventory`")
    try:
        version = skill_version()
    except SkillError as exc:
        raise Refusal(f"cannot tell the current skill version: {exc}") from None
    conn = st.open_readonly(cfg.state_path)
    try:
        held, verified = st.held_keys(conn, version), st.verified_keys(conn, version)
    finally:
        if conn is not None:
            conn.close()
    shared = shared_hashes(items)
    elsewhere = extracted_elsewhere(cfg.out_dir, version)
    done = extracted_keys(cfg.state_path)
    out_dir = cfg.out_dir / version
    return items, [i for i in items if i["item_key"] not in done and decide(
        i, shared, held, out_dir, verified, cfg.item_types, cfg.extract_tag, elsewhere).reason is None]


def _match(conn: sqlite3.Connection, text: str) -> List[sqlite3.Row]:
    """As `search` does: the text as FTS5 syntax, else its words as quoted terms, all required."""
    sql = ("SELECT item_key, snippet(meta, -1, '[', ']', '...', 16) AS snippet FROM meta "
           "WHERE meta MATCH ? ORDER BY bm25(meta, 0, 3.0, 1.0, 2.0) LIMIT ?")
    try:
        return conn.execute(sql, (text, MAX_HITS + 1)).fetchall()
    except sqlite3.OperationalError:
        words = _WORD.findall(text)
        if not words:
            return []
        return conn.execute(sql, (" ".join(f'"{w}"' for w in words), MAX_HITS + 1)).fetchall()


def unextracted(cfg: Config, text: str) -> Dict[str, Any]:
    if not (text or "").strip():
        raise Refusal("empty search text")
    inventory, items = _candidates(cfg)
    by_key = {i["item_key"]: i for i in items}
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        # Title weighs most, then tags, then the abstract (the bm25 weights above); porter folds plurals.
        conn.execute("CREATE VIRTUAL TABLE meta USING fts5(item_key UNINDEXED, title, abstract, tags, "
                     "tokenize = 'porter unicode61')")
        conn.executemany("INSERT INTO meta VALUES (?, ?, ?, ?)",
                         [(i["item_key"], i.get("title") or "", i.get("abstract") or "",
                           "; ".join(i.get("tags") or [])) for i in items])
        rows = _match(conn, text)
    finally:
        conn.close()
    cut = len(rows) > MAX_HITS
    hits = []
    for r in rows[:MAX_HITS]:
        item = by_key[r["item_key"]]
        first = item.get("first_author") or {}
        hits.append({"item_key": r["item_key"], "title": item.get("title"), "year": item.get("year"),
                     "first_author": first.get("last") or None, "snippet": r["snippet"]})
    notes = ["not extracted: name these as in the library but not yet read, never as a source of claims"]
    if not items:
        notes.append("no library item is waiting to be extracted")
    # The inventory as a whole decides: with no candidates, `any` over them would be false and claim no abstracts.
    if not any("abstract" in i for i in inventory):
        notes.append("the inventory has no abstracts yet (the next ingest or `zotwise zotero inventory` adds "
                     "them): searched by title and tags only")
    if cut:
        notes.append(f"cut at {MAX_HITS} hits: use more specific terms")
    keys = [h["item_key"] for h in hits]
    return {"hits": hits, "hit_count": len(hits), "truncated": cut, "candidates": len(items),
            "command": f"{INGEST_COMMAND} {' '.join(keys)}" if keys else None, "notes": notes}
