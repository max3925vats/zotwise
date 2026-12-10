"""Neighbour selection for Related. Pure functions of vectors, reference lists,
citation pairs and concept sets; no file access.

A library item qualifies for paper P on content (extracted, in P's top 10 by cosine similarity once the
exclusions are removed, and at least the similarity threshold) or on coupling (enough shared OpenAlex references and a high enough
coupling score). P itself and anything P cites or that cites P are excluded. Order: both signals first,
then shared references, then similarity; item key breaks a remaining tie. The first 5 are kept.
"""

import math
from dataclasses import dataclass
from typing import Dict, FrozenSet, List, Optional, Set, Tuple

import numpy as np

TOP_CONTENT = 10
CAP = 5
CONTENT, COUPLING = "content", "coupling"


@dataclass(frozen=True)
class Thresholds:
    min_similarity: float
    min_shared_refs: int
    min_coupling: float
    # config.toml's `related_top_content` and `related_max`; a top 10 and a cap of 5 by default.
    top_content: int = TOP_CONTENT
    cap: int = CAP


@dataclass(frozen=True)
class Neighbour:
    key: str
    rank: int
    similarity: Optional[float]       # None when either side has no vector
    shared_refs: Optional[int]        # None when either side has no OpenAlex reference list
    coupling: Optional[float]
    shared_concepts: Tuple[str, ...]  # canonical concept keys both carry, sorted
    signals: Tuple[str, ...]          # which signals qualified it: content, coupling, or both


def similarity_table(vectors: Dict[str, np.ndarray]) -> Dict[str, Dict[str, float]]:
    """Cosine similarity between every pair of keys that has a vector."""
    keys = sorted(vectors)
    if not keys:
        return {}
    mat = np.stack([vectors[k] for k in keys])
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    unit = mat / np.where(norms == 0, 1, norms)
    sims = unit @ unit.T
    return {a: {b: float(sims[i, j]) for j, b in enumerate(keys) if j != i} for i, a in enumerate(keys)}


def top_by_similarity(sims: Dict[str, float], n: int) -> List[Tuple[str, float]]:
    return sorted(sims.items(), key=lambda kv: (-kv[1], kv[0]))[:n]


def coupling(a: FrozenSet[str], b: FrozenSet[str]) -> Tuple[int, float]:
    """Shared reference count, and shared / sqrt(len a * len b)."""
    shared = len(a & b)
    return shared, (shared / math.sqrt(len(a) * len(b)) if a and b else 0.0)


def _order(n: Neighbour) -> Tuple[int, int, float, str]:
    both = CONTENT in n.signals and COUPLING in n.signals
    return (0 if both else 1, -(n.shared_refs or 0),
            -(n.similarity if n.similarity is not None else -math.inf), n.key)


def _excluded(p: str, key: str, cited: Set[FrozenSet[str]]) -> bool:
    """P itself, or an item P cites or that cites P (either layer, either direction)."""
    return key == p or frozenset((p, key)) in cited


def postings(refs: Dict[str, FrozenSet[str]]) -> Dict[str, List[str]]:
    """Reference -> the library items whose lists carry it, for counting shared references (RD-5)."""
    out: Dict[str, List[str]] = {}
    for key, theirs in refs.items():
        for ref in theirs:
            out.setdefault(ref, []).append(key)
    return out


def _coupled(p: str, mine: FrozenSet[str], refs: Dict[str, FrozenSet[str]], th: Thresholds,
             index: Optional[Dict[str, List[str]]]) -> List[str]:
    """Items to test for coupling with P. With thresholds that need a shared reference, only items that
    share one can qualify, and the index finds those without testing every library item."""
    if index is None or (th.min_shared_refs <= 0 and th.min_coupling <= 0):
        return list(refs)
    return sorted({key for ref in mine for key in index.get(ref, ())})


def select_for(p: str, sims: Dict[str, Dict[str, float]], refs: Dict[str, FrozenSet[str]],
               cited: Set[FrozenSet[str]], concepts: Dict[str, FrozenSet[str]], th: Thresholds,
               index: Optional[Dict[str, List[str]]] = None) -> List[Neighbour]:
    """The ranked neighbours of one extracted paper. `index` (postings) narrows the coupling test to
    items sharing a reference with P; the result is the same."""
    own = sims.get(p, {})
    # Exclusions first, so a cited paper ranked high does not take one of the 10 places.
    eligible = {k: v for k, v in own.items() if not _excluded(p, k, cited)}
    qualified: Dict[str, Set[str]] = {}
    for key, value in top_by_similarity(eligible, th.top_content):
        if value >= th.min_similarity:
            qualified.setdefault(key, set()).add(CONTENT)
    mine = refs.get(p)
    if mine:
        for key in _coupled(p, mine, refs, th, index):
            theirs = refs[key]
            if not theirs or _excluded(p, key, cited):
                continue
            shared, score = coupling(mine, theirs)
            if shared >= th.min_shared_refs and score >= th.min_coupling:
                qualified.setdefault(key, set()).add(COUPLING)
    out: List[Neighbour] = []
    for key, signals in qualified.items():
        their_refs = refs.get(key)
        pair_shared, pair_score = coupling(mine, their_refs) if mine and their_refs else (None, None)
        out.append(Neighbour(key, 0, own.get(key), pair_shared, pair_score,
                             tuple(sorted(concepts.get(p, frozenset()) & concepts.get(key, frozenset()))),
                             tuple(s for s in (CONTENT, COUPLING) if s in signals)))
    out.sort(key=_order)
    return [Neighbour(n.key, i, n.similarity, n.shared_refs, n.coupling, n.shared_concepts, n.signals)
            for i, n in enumerate(out[:th.cap], 1)]


def select_all(extracted: List[str], vectors: Dict[str, np.ndarray], refs: Dict[str, FrozenSet[str]],
               cited: Set[FrozenSet[str]], concepts: Dict[str, FrozenSet[str]],
               th: Thresholds) -> Dict[str, List[Neighbour]]:
    """Neighbours for every extracted paper. Only extracted papers have vectors."""
    keep = set(extracted)
    sims = similarity_table({k: v for k, v in vectors.items() if k in keep})
    index = postings(refs)
    return {p: select_for(p, sims, refs, cited, concepts, th, index) for p in sorted(extracted)}
