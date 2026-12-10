"""The `MACHINE id=related` block, read from corpus.sqlite table `related`.

Pass B gets a RelatedContext only when a model and the thresholds are configured;
with None, no block is written and an existing one is left as it is. The database is
opened read-only.
"""

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Tuple

from .citations import CitationContext, paper_label, paper_link
from .md import callout, esc
from .paths import PAPER_DIR
from .zotero_meta import Snapshot

HEADING = "## Related in this library"
NONE_ABOVE = "No related paper above the threshold."
MAX_CONCEPTS = 3


@dataclass(frozen=True)
class RelatedRow:
    neighbour: str
    shared_refs: Optional[int]
    shared_concepts: Tuple[str, ...]
    signals: Tuple[str, ...]


@dataclass(frozen=True)
class RelatedContext:
    rows: Dict[str, Tuple[RelatedRow, ...]]     # item key -> neighbours in rank order
    concept_names: Dict[str, str]               # concept key -> canonical name
    links: CitationContext = field(default_factory=CitationContext)


def _list(value: Optional[str]) -> Tuple[str, ...]:
    """A JSON list column; NULL or anything that is not a list reads as empty."""
    try:
        parsed = json.loads(value) if value else []
    except ValueError:
        return ()
    return tuple(str(x) for x in parsed) if isinstance(parsed, list) else ()


def load_related(db_path: Path, notenames: Dict[str, str], snapshot: Snapshot,
                 bibs: Optional[Dict[str, Dict[str, Any]]] = None,
                 paper_dir: PurePosixPath = PAPER_DIR) -> Optional[RelatedContext]:
    """None when there is no database yet. A database without the `related` or `concepts` table (one
    built before them) reads as no neighbours (H7)."""
    if not db_path.exists():
        return None
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        names = dict(conn.execute("SELECT concept_key, canonical FROM concepts").fetchall()) \
            if "concepts" in have else {}
        rows: Dict[str, List[RelatedRow]] = {}
        query = ("SELECT item_key, neighbour_key, shared_refs, shared_concepts, signals FROM related "
                 "ORDER BY item_key, rank") if "related" in have else None
        for key, neighbour, shared, concepts, signals in conn.execute(query) if query else []:
            rows.setdefault(key, []).append(RelatedRow(neighbour, shared, _list(concepts), _list(signals)))
    finally:
        conn.close()
    return RelatedContext({k: tuple(v) for k, v in rows.items()}, names,
                          CitationContext(None, notenames, snapshot, bibs or {}, paper_dir))


def _reasons(ctx: RelatedContext, row: RelatedRow) -> str:
    """Reasons in a fixed order, only those that apply. `similar content` is the content signal having qualified it."""
    out: List[str] = []
    if row.shared_refs:
        out.append(f"shares {row.shared_refs} reference{'s' if row.shared_refs != 1 else ''}")
    if "content" in row.signals:
        out.append("similar content")
    names = sorted((ctx.concept_names.get(k, k) for k in row.shared_concepts), key=lambda s: (s.casefold(), s))
    if names:
        out.append("shared concepts: " + ", ".join(esc(n) or "" for n in names[:MAX_CONCEPTS]))
    return "; ".join(out)


def render_related(ctx: RelatedContext, key: str) -> str:
    rows = ctx.rows.get(key, ())
    if not rows:
        return f"{HEADING}\n\n{NONE_ABOVE}"
    lines = [f"- {paper_link(ctx.links, r.neighbour, paper_label(ctx.links, r.neighbour))}: {_reasons(ctx, r)}"
             for r in rows]
    # No footer: a library count would change with every paper added and rewrite every note.
    return f"{HEADING}\n\n{callout('note', f'Related ({len(rows)})', lines, collapsed=True)}"
