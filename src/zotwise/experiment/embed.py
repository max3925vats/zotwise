"""The report's embedding part, with each candidate model already in the Hugging Face cache.

The report is an offline step: it never downloads a model. A candidate missing from the cache is skipped and the
report says so (`related compare` or any related works run fetches it).

Each run's profile (the text related works embeds) is embedded; so are the current corpus papers, the neighbours
a run is ranked against. Every vector goes to <experiment>/embeddings.sqlite, never to the production
embedding cache, which is not opened at all.
"""

import itertools
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from ..related import cache
from ..related import embeddings
from ..related.embeddings import CANDIDATES, Candidate, Download, Embedder, NotCached, cache_revision
from ..related.profile import profile_text
from ..related.step import embed_profiles
from ..render.zotero_meta import Snapshot
from .metrics import Runs, Stat, jaccard, stat

CACHE_NAME = "embeddings.sqlite"
TOP = 5
# (candidate, hf_token) -> (embedder, download, load seconds), as `related compare`. Tests pass a fake.
Loader = Callable[[Candidate, Optional[str]], Tuple[Embedder, Download, float]]
RunId = Tuple[str, str, int]      # (arm, item key, repeat)


def cached_candidate(c: Candidate, token: Optional[str]) -> Tuple[Embedder, Download, float]:
    """load_candidate from the cache only; raises NotCached for a model not completely there."""
    return embeddings.load_candidate(c, token, local_only=True)


@dataclass
class ModelResult:
    model: str
    within: Dict[str, Dict[str, Stat]] = field(default_factory=dict)        # arm -> key -> cosine between repeats
    across: Dict[Tuple[str, str], Dict[str, Stat]] = field(default_factory=dict)  # (arm, arm) -> key -> cosine
    top: Dict[RunId, List[str]] = field(default_factory=dict)               # each run's 5 nearest corpus papers
    top_within: Dict[str, Dict[str, Tuple[Stat, Stat]]] = field(default_factory=dict)   # (overlap, shared)
    top_across: Dict[Tuple[str, str], Dict[str, Tuple[Stat, Stat]]] = field(default_factory=dict)
    embedded: int = 0
    cached: int = 0
    skipped: str = ""      # why the model was not used (not in the cache); empty when it was


def _unit(v: np.ndarray) -> np.ndarray:
    norm = float(np.linalg.norm(v))
    return v / norm if norm else v


def _vectors(texts: Dict[str, str], c: Candidate, cache_path: Path, token: Optional[str],
             loader: Loader) -> Tuple[Dict[str, np.ndarray], int, int]:
    """Name -> unit vector, embedding what the experiment cache lacks."""
    def factory(model: str, revision: str, tok: Optional[str]) -> Embedder:
        return loader(c, tok)[0]

    stats = embed_profiles(texts, c.model, c.revision, cache_path, token, factory)
    shas = {k: cache.profile_sha(t) for k, t in texts.items()}
    conn = cache.open_readonly(cache_path)
    try:
        by_sha = cache.get_many(conn, c.model, cache_revision(c.model, c.revision), shas.values())
    finally:
        if conn is not None:
            conn.close()
    return {k: _unit(np.asarray(by_sha[s], dtype=float)) for k, s in shas.items() if s in by_sha}, \
        stats.embedded, stats.cached


def _pairs(a: Sequence[RunId], b: Optional[Sequence[RunId]] = None):
    return itertools.combinations(a, 2) if b is None else itertools.product(a, b)


def _top_overlap(top: Dict[RunId, List[str]], a: Sequence[RunId], b: Optional[Sequence[RunId]]) -> Tuple[Stat, Stat]:
    """Mean overlap (shared over union) of the top-5 sets, and the mean number shared."""
    pairs = list(_pairs(a, b))
    return (stat(jaccard(frozenset(top[x]), frozenset(top[y])) for x, y in pairs),
            stat(float(len(set(top[x]) & set(top[y]))) for x, y in pairs))


def model_result(c: Candidate, runs: Runs, corpus: Dict[str, str], snapshot: Snapshot, cache_path: Path,
                 token: Optional[str], loader: Loader) -> ModelResult:
    run_texts = {f"run:{arm}:{key}:{n}": profile_text(key, rec, snapshot)
                 for arm, papers in runs.items() for key, reps in papers.items() for n, rec in reps.items()}
    texts = {**run_texts, **{f"corpus:{k}": t for k, t in corpus.items()}}
    vecs, embedded, cached = _vectors(texts, c, cache_path, token, loader)
    result = ModelResult(c.model, embedded=embedded, cached=cached)
    corpus_vecs = {k: vecs[f"corpus:{k}"] for k in corpus if f"corpus:{k}" in vecs}
    ids: Dict[str, Dict[str, List[RunId]]] = {}
    for arm, papers in runs.items():
        for key, reps in papers.items():
            for n in sorted(reps):
                rid = (arm, key, n)
                if f"run:{arm}:{key}:{n}" not in vecs:
                    continue
                ids.setdefault(arm, {}).setdefault(key, []).append(rid)
                v = vecs[f"run:{arm}:{key}:{n}"]
                # Against every other paper's current vector; the paper's own corpus vector is not a neighbour.
                sims = sorted(((float(v @ w), k) for k, w in corpus_vecs.items() if k != key), key=lambda x: (-x[0], x[1]))
                result.top[rid] = [k for _, k in sims[:TOP]]

    def cos(x: RunId, y: RunId) -> float:
        return float(vecs[f"run:{x[0]}:{x[1]}:{x[2]}"] @ vecs[f"run:{y[0]}:{y[1]}:{y[2]}"])

    for arm, by_key in ids.items():
        for key, rids in by_key.items():
            result.within.setdefault(arm, {})[key] = stat(cos(x, y) for x, y in _pairs(rids))
            result.top_within.setdefault(arm, {})[key] = _top_overlap(result.top, rids, None)
    for a, b in itertools.combinations(sorted(ids), 2):
        for key in sorted(set(ids[a]) & set(ids[b])):
            result.across.setdefault((a, b), {})[key] = stat(cos(x, y) for x, y in _pairs(ids[a][key], ids[b][key]))
            result.top_across.setdefault((a, b), {})[key] = _top_overlap(result.top, ids[a][key], ids[b][key])
    return result


def embedding_results(runs: Runs, corpus: Dict[str, str], snapshot: Snapshot, root: Path, token: Optional[str],
                      loader: Loader = cached_candidate) -> List[ModelResult]:
    results = []
    for c in CANDIDATES.values():
        try:
            results.append(model_result(c, runs, corpus, snapshot, root / CACHE_NAME, token, loader))
        except NotCached as exc:
            results.append(ModelResult(c.model, skipped=str(exc)))
    return results
