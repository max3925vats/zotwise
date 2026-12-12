"""Few-shot examples for triage: for each candidate, the 8 nearest earlier papers by
centered title and abstract vector, each with its label.

Nearest among labelled candidates first: up to 4 `saved` (label pos) and up to 4 `passed` (label neg). When one
side has fewer than 4, the nearest of the other labelled papers fill in; while there are fewer than 8 labelled
papers in all, the nearest library papers fill the rest, labelled `library`. So before any label exists the 8
are library papers.

The same nearness gives each candidate its hub options: the hubs carried by its 20 nearest library papers, ranked
by how many of the 20 carry each (ties: the hub of the nearer paper first), at most 15.

Every vector is centered by the mean of its kind stored with the current bar (title and abstract, or title only),
so "nearest" means what the prefilter means by it. Vectors come from the embedding cache only:
a paper whose text was never embedded is left out, never embedded here.
"""

import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from ...config import Config
from ...related import cache
from ..bars import Bar
from ..features import candidate_text
from ..score import center, unit_rows
from ..reference import learning
from ..store import normalize_doi
from ..vectors import cached_vectors, library_texts, openalex_abstracts, separator_for

N_EXAMPLES = 8
PER_SIDE = 4
HUB_NEIGHBOURS = 20
MAX_HUB_OPTIONS = 15
ABSTRACT_WORDS = 60
SAVED, PASSED, LIBRARY = "saved", "passed", "library"


def short(abstract: Optional[str], words: int = ABSTRACT_WORDS) -> Optional[str]:
    """The first `words` words, with an ellipsis when cut; None for no abstract."""
    if not abstract or not abstract.strip():
        return None
    parts = abstract.split()
    return " ".join(parts[:words]) + (" ..." if len(parts) > words else "")


@dataclass
class Pool:
    """Papers examples can come from: their centered unit vectors and what an example shows of each."""

    vectors: np.ndarray = field(default_factory=lambda: np.zeros((0, 0)))
    shown: List[Dict[str, Any]] = field(default_factory=list)
    keys: List[str] = field(default_factory=list)       # library item keys (library pool only)

    def add(self, vec: np.ndarray, record: Dict[str, Any], key: str = "") -> None:
        row = vec.reshape(1, -1)
        self.vectors = row if self.vectors.size == 0 else np.vstack([self.vectors, row])
        self.shown.append(record)
        self.keys.append(key)

    def nearest(self, x: np.ndarray, k: int) -> List[int]:
        if self.vectors.size == 0:
            return []
        sims = self.vectors @ x
        return [int(i) for i in np.argsort(-sims, kind="stable")[:k]]


def hub_options(x: np.ndarray, library: Pool, hubs_of: Mapping[str, Sequence[str]], k: int = HUB_NEIGHBOURS,
                most: int = MAX_HUB_OPTIONS) -> List[str]:
    """The hubs of the k library papers nearest to `x`, most shared first, at most `most`."""
    count: Counter = Counter()
    first: Dict[str, int] = {}
    for rank, i in enumerate(library.nearest(x, k)):
        for name in hubs_of.get(library.keys[i], ()):
            count[name] += 1
            first.setdefault(name, rank)
    return sorted(count, key=lambda n: (-count[n], first[n]))[:most]


def _centered_unit(vec: np.ndarray, mean: Optional[np.ndarray]) -> np.ndarray:
    return unit_rows(center(vec.reshape(1, -1), mean))[0]


def pick(x: np.ndarray, saved: Pool, passed: Pool, library: Pool, k: int = N_EXAMPLES,
         per_side: int = PER_SIDE) -> List[Dict[str, Any]]:
    """The examples for one centered unit vector `x`, nearest first within each source."""
    def ranked(pool: Pool) -> List[Tuple[float, Dict[str, Any]]]:
        if pool.vectors.size == 0:
            return []
        sims = pool.vectors @ x
        order = np.argsort(-sims, kind="stable")
        return [(float(sims[i]), pool.shown[i]) for i in order]

    pos, neg = ranked(saved), ranked(passed)
    chosen = pos[:per_side] + neg[:per_side]
    rest = sorted(pos[per_side:] + neg[per_side:], key=lambda t: -t[0])
    chosen += rest[:max(0, k - len(chosen))]
    chosen += ranked(library)[:max(0, k - len(chosen))]
    return [rec for _, rec in chosen[:k]]


def _means(bar: Bar) -> Tuple[Optional[np.ndarray], Optional[np.ndarray]]:
    """The centering means stored with the bar (every bar stored since centering was added has them, centered or
    not)."""
    return bar.mean_title_abstract, bar.mean_title_only


def _label_pool(conn: sqlite3.Connection, cfg: Config, label: str, name: str, means: Tuple, separator: str,
                ids: AbstractSet[int] = frozenset(), leave_out: AbstractSet[int] = frozenset()) -> Pool:
    """Labelled candidates, plus the candidates in `ids` (reading ticks on this side), without `leave_out`."""
    rows = conn.execute("SELECT c.* FROM labels l JOIN candidates c USING (cand_id) WHERE l.label = ? "
                        "ORDER BY c.cand_id", (label,)).fetchall()
    have = {int(r["cand_id"]) for r in rows}
    extra = sorted(set(ids) - have)
    for i in range(0, len(extra), 500):
        chunk = extra[i:i + 500]
        rows += conn.execute(f"SELECT * FROM candidates WHERE cand_id IN ({', '.join('?' * len(chunk))})",
                             chunk).fetchall()
    rows = [r for r in rows if int(r["cand_id"]) not in leave_out]
    texts = {int(r["cand_id"]): candidate_text(r, separator) for r in rows}
    vectors = cached_vectors(cfg, [t for t in texts.values() if t])
    pool = Pool()
    for r in rows:
        text = texts[int(r["cand_id"])]
        vec = vectors.get(cache.profile_sha(text)) if text else None
        if vec is None:
            continue
        mean = means[1] if r["title_only"] else means[0]
        abstract = None if r["title_only"] else r["abstract"]
        pool.add(_centered_unit(vec, mean), {"title": r["title"], "abstract": short(abstract), "label": name})
    return pool


def _library_pool(cfg: Config, items: Sequence[Dict[str, Any]], means: Tuple) -> Pool:
    """Library papers with an abstract, by their title and abstract vectors; never a Reference paper
    (reference.py), so neither it nor its hubs reach a triage batch."""
    items = learning(items)
    abstracts = openalex_abstracts(cfg.data_dir, items)
    by_key = {i["item_key"]: i for i in items}
    texts = [t for t in library_texts(cfg, items) if t.title_abstract]
    vectors = cached_vectors(cfg, [t.title_abstract for t in texts if t.title_abstract])
    pool = Pool()
    for t in texts:
        vec = vectors.get(cache.profile_sha(t.title_abstract or ""))
        if vec is None:
            continue
        abstract = (by_key[t.item_key].get("abstract") or "").strip() or abstracts.get(t.item_key)
        pool.add(_centered_unit(vec, means[0]), {"title": t.title, "abstract": short(abstract), "label": LIBRARY},
                 t.item_key)
    return pool


@dataclass
class Examples:
    """Builds the examples of any candidate; the pools are read once per run."""

    cfg: Config
    means: Tuple[Optional[np.ndarray], Optional[np.ndarray]]
    saved: Pool
    passed: Pool
    library: Pool
    hubs_of: Mapping[str, Sequence[str]] = field(default_factory=dict)   # library item key -> hub names

    def for_rows(self, rows: Sequence[sqlite3.Row]) -> Dict[int, Tuple[List[Dict[str, Any]], List[str]]]:
        """cand_id -> (examples, hub options)."""
        separator = separator_for(self.cfg.embedding_model)
        texts = {int(r["cand_id"]): candidate_text(r, separator) for r in rows}
        vectors = cached_vectors(self.cfg, [t for t in texts.values() if t])
        out: Dict[int, Tuple[List[Dict[str, Any]], List[str]]] = {}
        for r in rows:
            cid, text = int(r["cand_id"]), texts[int(r["cand_id"])]
            vec = vectors.get(cache.profile_sha(text)) if text else None
            if vec is None:
                out[cid] = ([], [])      # never embedded: judged without examples or hub options
                continue
            mean = self.means[1] if r["title_only"] else self.means[0]
            x = _centered_unit(vec, mean)
            out[cid] = (pick(x, self.saved, self.passed, self.library), hub_options(x, self.library, self.hubs_of))
        return out


@dataclass(frozen=True)
class Extra:
    """For a trial arm: reading ticks as examples, read as saved and unread as passed (a tick wins over a label on
    the other side, being the newer call), and papers never shown as anyone's example, the trial's own sample."""

    saved: AbstractSet[int] = frozenset()
    passed: AbstractSet[int] = frozenset()
    leave_out: AbstractSet[int] = frozenset()
    leave_out_dois: AbstractSet[str] = frozenset()      # the same papers if they are in the library by now


def load_examples(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], bar: Bar,
                  hubs_of: Optional[Mapping[str, Sequence[str]]] = None, extra: Optional[Extra] = None) -> Examples:
    means = _means(bar)
    separator = separator_for(cfg.embedding_model)
    x = extra or Extra()
    if x.leave_out_dois:
        items = [i for i in items if normalize_doi(i.get("doi")) not in x.leave_out_dois]
    return Examples(cfg, means,
                    _label_pool(conn, cfg, "pos", SAVED, means, separator, x.saved, x.leave_out | x.passed),
                    _label_pool(conn, cfg, "neg", PASSED, means, separator, x.passed, x.leave_out | x.saved),
                    _library_pool(cfg, items, means), dict(hubs_of or {}))
