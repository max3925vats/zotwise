"""`discovery score --report`: the numbers for setting the bar and the lists by hand.

The bars; the library's leave-one-out percentiles (5, 25, 50) for each kind; the 10 library papers with the
lowest leave-one-out `a` (title and abstract kind); per feed, candidates stored (not in the library) and the
share above the bar; then the same per sighting detail for the topic feed (every topic, by name) and the
journal feed (every journal, by name), most candidates first.

With cuts on, the per feed table gains one column per cut that is on: candidates of that feed
the cut removes. Scored and above count only the candidates no cut that is on removes (a candidate scored
before its cut went on keeps its row in `scores`, but is not counted).
"""

import sqlite3
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

import numpy as np

from .bars import Bar
from .score import leave_one_out, percentile
from .vectors import LibraryVectors

PERCENTILES = (5, 25, 50)
LOWEST = 10


def _pct(values: np.ndarray) -> str:
    cells = [percentile(values, q) for q in PERCENTILES]
    return ", ".join(f"p{q} {'-' if v is None else f'{v:.4f}'}" for q, v in zip(PERCENTILES, cells))


def _share(above: int, scored: int) -> str:
    return "-" if not scored else f"{100.0 * above / scored:.1f}%"


Row = Tuple[str, int, int, int, Tuple[int, ...]]   # (detail or feed, stored, scored, above, removed per cut)


def _by_detail(conn: sqlite3.Connection, version: str, feed: Optional[str],
               removed: Optional[Mapping[str, AbstractSet[int]]] = None,
               gone: AbstractSet[int] = frozenset()) -> List[Row]:
    """Per feed (`feed` None) or per sighting detail of one feed, for candidates not in the library: stored,
    scored and above among those not in `gone` (what the cuts that are on keep from scoring), and removed per
    cut (in `removed` order)."""
    removed = removed or {}
    scores = {int(r[0]): int(r[1]) for r in conn.execute("SELECT cand_id, above_bar FROM scores WHERE model_version = ?",
                                                         (version,))}
    sql = ("SELECT s.feed, s.detail, s.cand_id FROM sightings s JOIN candidates c ON c.cand_id = s.cand_id "
           "WHERE c.in_library = 0" + ("" if feed is None else " AND s.feed = ?"))
    groups: Dict[str, Set[int]] = {}
    for f, detail, cand_id in conn.execute(sql, [] if feed is None else [feed]):
        groups.setdefault(f if feed is None else detail, set()).add(int(cand_id))
    rows: List[Row] = []
    for key, ids in groups.items():
        kept = [c for c in ids if c not in gone and c in scores]
        rows.append((key, len(ids), len(kept), sum(scores[c] for c in kept),
                     tuple(len(ids & set(r)) for r in removed.values())))
    return sorted(rows, key=lambda r: (-r[1], r[0]))


def _table(rows: Sequence[Row], names: Mapping[str, str], width: int, cuts: Sequence[str] = ()) -> List[str]:
    heads = "".join(f" {c:>{max(len(c), 6)}}" for c in cuts)
    lines = [f"  {'':<{width}} {'stored':>7}{heads} {'scored':>7} {'above':>6} {'share':>6}"]
    for detail, stored, scored, above, gone in rows:
        label = names.get(detail, detail)
        label = label if len(label) <= width else label[:width - 3] + "..."
        cells = "".join(f" {n:>{max(len(c), 6)}}" for c, n in zip(cuts, gone))
        lines.append(f"  {label:<{width}} {stored:>7}{cells} {scored:>7} {above:>6} {_share(above, scored):>6}")
    return lines


def report_lines(conn: sqlite3.Connection, lib: LibraryVectors, bar: Bar, items: Sequence[Dict[str, Any]],
                 topic_names: Mapping[str, str], journal_names: Mapping[str, str],
                 removed: Optional[Mapping[str, AbstractSet[int]]] = None,
                 gone: AbstractSet[int] = frozenset()) -> List[str]:
    """`removed`: per cut that is on, in config order, the candidates it removes (for `centered`, those above
    the raw bar it puts below its own); `gone`: the candidates not scored because a cut removes them."""
    removed = dict(removed or {})
    means = bar.means
    loo_ta = leave_one_out(lib.title_abstract, mean=means[0] if means else None)
    loo_t = leave_one_out(lib.title_only, mean=means[1] if means else None)
    lines = ["", f"Report ({bar.model_version})",
             f"Bars: title and abstract {_num(bar.title_abstract)}, title only {_num(bar.title_only)}",
             f"Library leave-one-out a, title and abstract ({len(lib.title_abstract_keys)}): {_pct(loo_ta)}",
             f"Library leave-one-out a, title only ({len(lib.title_only_keys)}): {_pct(loo_t)}",
             f"The {LOWEST} library papers with the lowest a (title and abstract):"]
    titles = {i["item_key"]: (i.get("title") or "").strip() for i in items}
    finite = [(float(v), k) for v, k in zip(loo_ta, lib.title_abstract_keys) if np.isfinite(v)]
    for value, key in sorted(finite)[:LOWEST]:
        lines.append(f"  {value:.4f}  {key}  {titles.get(key, '')}")
    lines.append("By feed (candidates not in the library" + ("; cut columns: removed by each cut that is on)"
                                                              if removed else "):"))
    lines.extend(_table(_by_detail(conn, bar.model_version, None, removed, gone), {}, 12, list(removed)))
    lines.append("Topic feed, by topic:")
    lines.extend(_table(_by_detail(conn, bar.model_version, "topic", None, gone),
                        {"": "(none of its batch's topics listed)", **{k: f"{k} {v}" for k, v in topic_names.items()}},
                        60))
    lines.append("Journal feed, by journal:")
    lines.extend(_table(_by_detail(conn, bar.model_version, "journal", None, gone), journal_names, 60))
    return lines


def _num(value: Optional[float]) -> str:
    return "-" if value is None else f"{value:.4f}"


def topic_names(conn: sqlite3.Connection) -> Dict[str, str]:
    """Topic ID -> name, from the library lookups (every topic a library paper has as primary)."""
    try:
        return {r[0]: r[1] or "" for r in conn.execute(
            "SELECT DISTINCT topic_id, topic_name FROM library_topics WHERE topic_id IS NOT NULL")}
    except sqlite3.OperationalError:
        return {}
