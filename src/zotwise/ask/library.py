"""`search`, `paper`, `concept`, `related` and `citing_lineage`."""

import json
import re
import sqlite3
from typing import Any, Dict, List, Optional

from ruamel.yaml import YAML, YAMLError

from ..config import Config
from ..render.concepts import ConceptIndex, normalize
from ..render.errors import RenderError
from ..render.passes import INDEX_NAME
from .common import (Refusal, cites, corpus, has_table, item_key, obsidian_link, read_vault_file, snapshot,
                     title_year)

SEARCH_MAX_HITS = 30
# Scope `all`: paper and concept hits come from two FTS indexes whose bm25 scores are on different scales (other
# document lengths and term statistics), so one merged cut could drop a kind wholesale. Each kind gets its own share.
SEARCH_SHARE_PAPERS = 20
SEARCH_SHARE_CONCEPTS = 10
# A guard on the read only: `db build` already keeps at most `related_max` (default 5) rows per paper.
RELATED_MAX = 10
LINEAGE_MAX = 50
SCOPES = ("papers", "concepts", "all")
DIRECTIONS = ("cites", "cited_by")
_WORD = re.compile(r"\w+", re.UNICODE)
# What FTS5 says about query text it cannot read: bad syntax, an open quote, a `word:` read as a column filter,
# a leading `*`. Any other OperationalError (a missing table, a locked database) is not about the text.
_FTS_QUERY_ERRORS = ("fts5:", "unterminated string", "no such column", "unknown special query")


def _match(conn: sqlite3.Connection, sql: str, text: str, limit: int) -> List[sqlite3.Row]:
    """FTS5 MATCH with the text as given (phrases, OR, NEAR work); text FTS5 cannot parse falls back
    to its words as quoted terms, all required, so stray punctuation never fails a search. One row past
    `limit`, so the caller knows whether it cut."""
    try:
        return conn.execute(sql, (text, limit + 1)).fetchall()
    except sqlite3.OperationalError as e:
        if not str(e).startswith(_FTS_QUERY_ERRORS):
            raise
        words = _WORD.findall(text)
        if not words:
            return []
        return conn.execute(sql, (" ".join(f'"{w}"' for w in words), limit + 1)).fetchall()


def search(cfg: Config, text: str, scope: str = "all") -> Dict[str, Any]:
    if scope not in SCOPES:
        raise Refusal(f"scope must be one of {', '.join(SCOPES)}")
    if not (text or "").strip():
        raise Refusal("empty search text")
    paper_max = SEARCH_SHARE_PAPERS if scope == "all" else SEARCH_MAX_HITS
    concept_max = SEARCH_SHARE_CONCEPTS if scope == "all" else SEARCH_MAX_HITS
    papers: List[Dict[str, Any]] = []
    concepts: List[Dict[str, Any]] = []
    notes: List[str] = []
    with corpus(cfg) as conn:
        if scope in ("papers", "all") and not has_table(conn, "fts"):
            notes.append("paper text search is not in this database build yet (rebuild with `zotwise db build`)")
        elif scope in ("papers", "all"):
            for r in _match(conn, "SELECT f.item_key, f.field, snippet(fts, 2, '[', ']', '...', 16) AS snippet, "
                                  "bm25(fts) AS score, p.title, p.year FROM fts f JOIN papers p USING (item_key) "
                                  "WHERE fts MATCH ? ORDER BY score LIMIT ?", text, paper_max):
                papers.append({"kind": "paper", "item_key": r["item_key"], "field": r["field"], "title": r["title"],
                             "year": r["year"], "snippet": r["snippet"], "score": r["score"]})
        if scope in ("concepts", "all"):
            if not has_table(conn, "concept_fts"):
                notes.append("concept summaries are not in this database build yet (rebuild with `zotwise db build`)")
            else:
                for r in _match(conn, "SELECT f.concept_key, f.part AS field, c.canonical, "
                                      "snippet(concept_fts, 2, '[', ']', '...', 16) AS snippet, "
                                      "bm25(concept_fts) AS score FROM concept_fts f "
                                      "LEFT JOIN concepts c USING (concept_key) "
                                      "WHERE concept_fts MATCH ? ORDER BY score LIMIT ?", text, concept_max):
                    concepts.append({"kind": "concept", "concept_key": r["concept_key"], "canonical": r["canonical"],
                                 "field": r["field"], "snippet": r["snippet"], "score": r["score"]})
        cut = len(papers) > paper_max or len(concepts) > concept_max
        # Each kind in its own bm25 order (lower is better), papers first; scores compare only within a kind.
        hits = papers[:paper_max] + concepts[:concept_max]
        paper_cites = cites(conn, cfg.vault_root, [h["item_key"] for h in hits if h["kind"] == "paper"])
    for h in hits:
        if h["kind"] == "paper":
            h["cite"] = paper_cites.get(h["item_key"])
        h["score"] = round(h["score"], 3)
    if cut:
        notes.append(f"cut at {paper_max} papers and {concept_max} concepts: use more specific terms" if scope == "all"
                     else f"cut at {SEARCH_MAX_HITS} hits: use more specific terms")
    return {"hits": hits, "hit_count": len(hits), "truncated": cut, "notes": notes}


def paper(cfg: Config, key: str) -> Dict[str, Any]:
    key = item_key(key)
    with corpus(cfg) as conn:
        row = conn.execute("SELECT note_path, title, year FROM papers WHERE item_key = ?", (key,)).fetchone()
        paper_cite = cites(conn, cfg.vault_root, [key]).get(key)
    if row is None:
        raise Refusal(f"{key} is not an extracted paper in the corpus database")
    text = read_vault_file(cfg, row["note_path"])
    if text is None:
        raise Refusal(f"{key}: note {row['note_path']} is not in the vault (render it first)")
    return {"item_key": key, "note_path": row["note_path"], "obsidian_link": obsidian_link(cfg.vault_root,
            row["note_path"]), "cite": paper_cite, "markdown": text}


def _index(cfg: Config) -> Optional[ConceptIndex]:
    """Pass A's concepts.yaml, which carries every alias, merged-away names included; None when unreadable."""
    try:
        rows = YAML(typ="safe").load((cfg.index_dir / INDEX_NAME).read_text(encoding="utf-8"))
        return ConceptIndex(rows or [], cfg.layout)
    except (OSError, YAMLError, RenderError, TypeError, KeyError):
        return None


def resolve_concept(cfg: Config, conn: sqlite3.Connection, name_or_key: str) -> Optional[sqlite3.Row]:
    """The concepts row for a key, a canonical name or any alias, in that order; None when nothing matches.

    Aliases come from concepts.yaml (pass A applies merges there, so an absorbed name resolves to what
    absorbed it); a name a paper used that the index does not carry is looked up in paper_concepts.
    """
    raw = (name_or_key or "").strip()
    one = "SELECT * FROM concepts WHERE {} = ? LIMIT 1"
    for column, value in (("concept_key", raw), ("concept_key", normalize(raw)), ("canonical", raw)):
        row = conn.execute(one.format(column), (value,)).fetchone()
        if row is not None:
            return row
    index = _index(cfg)
    canonical = index.resolve(raw) if index is not None else None
    # canonical is set only when index is, so the second test only informs the type checker.
    if canonical is not None and index is not None:
        row = conn.execute(one.format("concept_key"), (index.concept_key(canonical),)).fetchone()
        row = row or conn.execute(one.format("canonical"), (canonical,)).fetchone()
        if row is not None:
            return row
    target = normalize(raw)
    for name, key in conn.execute("SELECT DISTINCT name, concept_key FROM paper_concepts"):
        if name and normalize(name) == target:
            return conn.execute(one.format("concept_key"), (key,)).fetchone()
    return None


def concept(cfg: Config, name_or_key: str) -> Dict[str, Any]:
    if not (name_or_key or "").strip():
        raise Refusal("empty concept name")
    with corpus(cfg) as conn:
        row = resolve_concept(cfg, conn, name_or_key)
        papers = _concept_papers(cfg, conn, row["concept_key"]) if row is not None else []
    if row is None:
        raise Refusal(f"no concept named {name_or_key!r} (by key, name or alias); try search(text, 'concepts') "
                      "or sql on concepts")
    text = read_vault_file(cfg, row["hub_path"]) if row["hub_path"] else None
    if text is None:
        raise Refusal(f"{row['canonical']}: hub {row['hub_path']} is not in the vault (run pass C first)")
    return {"concept_key": row["concept_key"], "canonical": row["canonical"], "papers": row["papers"],
            "hub_path": row["hub_path"], "obsidian_link": obsidian_link(cfg.vault_root, row["hub_path"]),
            "paper_cites": papers, "markdown": text}


def _concept_papers(cfg: Config, conn: sqlite3.Connection, concept_key: str) -> List[Dict[str, Any]]:
    """The concept's papers with their cite strings, oldest first, as the hub's papers table orders them."""
    keys = [r[0] for r in conn.execute("SELECT DISTINCT item_key FROM paper_concepts WHERE concept_key = ?",
                                       (concept_key,))]
    if not keys:
        return []
    found = cites(conn, cfg.vault_root, keys)
    years = {r["item_key"]: r["year"] for r in conn.execute(
        f"SELECT item_key, year FROM papers WHERE item_key IN ({', '.join('?' * len(keys))})", keys)}
    out = [{"item_key": k, "cite": found[k]} for k in keys if k in found]
    out.sort(key=lambda p: (not isinstance(years.get(p["item_key"]), int), years.get(p["item_key"]) or 0,
                            p["cite"], p["item_key"]))
    return out


def related(cfg: Config, key: str) -> Dict[str, Any]:
    key = item_key(key)
    snap = snapshot(cfg)
    with corpus(cfg) as conn:
        if conn.execute("SELECT 1 FROM papers WHERE item_key = ?", (key,)).fetchone() is None:
            raise Refusal(f"{key} is not an extracted paper in the corpus database")
        rows = conn.execute("SELECT * FROM related WHERE item_key = ? ORDER BY rank LIMIT ?",
                            (key, RELATED_MAX)).fetchall()
        names = {r["concept_key"]: r["canonical"] for r in conn.execute("SELECT concept_key, canonical FROM concepts")}
        out = []
        for r in rows:
            signals = json.loads(r["signals"] or "[]")
            why = []
            if "content" in signals:
                why.append(f"content similarity {r['similarity']:.3f}")
            if "coupling" in signals:
                why.append(f"{r['shared_refs']} shared references (coupling {r['coupling']:.2f})")
            out.append({"rank": r["rank"], "item_key": r["neighbour_key"],
                        **title_year(conn, snap, r["neighbour_key"], cfg.vault_root), "qualified_by": signals, "why": "; ".join(why),
                        "similarity": r["similarity"], "shared_refs": r["shared_refs"], "coupling": r["coupling"],
                        "shared_concepts": [names.get(k, k) for k in json.loads(r["shared_concepts"] or "[]")]})
    return {"item_key": key, "related": out,
            "note": f"content: in the top {cfg.related_top_content} by embedding similarity and above the threshold; coupling: enough "
                    "shared references in the OpenAlex lists. Papers it cites or that "
                    "cite it are left out here; see citing_lineage."}


def citing_lineage(cfg: Config, key: str, direction: str = "cites") -> Dict[str, Any]:
    key = item_key(key)
    if direction not in DIRECTIONS:
        raise Refusal(f"direction must be one of {', '.join(DIRECTIONS)}")
    mine, other = ("citing_key", "cited_key") if direction == "cites" else ("cited_key", "citing_key")
    snap = snapshot(cfg)
    with corpus(cfg) as conn:
        rows = conn.execute(f"SELECT * FROM citations WHERE {mine} = ? AND {other} IS NOT NULL", (key,)).fetchall()
        out = [{"item_key": r[other], **title_year(conn, snap, r[other], cfg.vault_root), "in_openalex": bool(r["in_openalex"]),
                "key_citation": bool(r["key_citation"]), "relations": json.loads(r["relations"] or "[]")}
               for r in rows]
    out.sort(key=lambda x: (x["year"] is None, x["year"] or 0, x["item_key"]))
    cut = len(out) > LINEAGE_MAX
    return {"item_key": key, "direction": direction, "papers": out[:LINEAGE_MAX], "count": len(out),
            "truncated": cut, "note": f"cut at {LINEAGE_MAX} of {len(out)}, oldest first" if cut else None}
