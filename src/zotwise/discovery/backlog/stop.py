"""The backlog's stopping rule and recall check, as pure functions.

After each ranked batch of a window, the share triaged close or adjacent is taken over the window's last two
ranked batches pooled, with its Wilson 95 percent upper bound (z = 1.96). When that bound is below 1 percent,
ranked triage of the window stops; its last triaged candidate is the stop point, kept as its place in the window's
ranking (a share), since scores of two cold versions are not on one scale.

Why two batches pooled: 0 relevant of 200 still has an upper bound of about 0.0188, so a
per-batch test at 200 could never fire; 0 of 400 gives about 0.0095.

The check: a uniform random sample of 300 (seed fixed and stored) from the window's queue below the stop point is
triaged. Estimated recall = R / (R + p * N): R relevant found by ranked batches, p the relevant share in the
sample, N the count below the stop point. At 0.90 or more the window is done; under it, ranked triage resumes from
the stop point and the rule and check repeat with a new sample.
"""

import math
import random
from typing import List, Optional, Sequence, Tuple

Z = 1.96
STOP_BELOW = 0.01
POOLED = 2              # ranked batches pooled for the rule
CHECK_SIZE = 300
RECALL_TARGET = 0.90


def wilson_upper(hits: int, n: int, z: float = Z) -> float:
    """The Wilson score interval's upper bound for `hits` of `n`; 1.0 when nothing was judged."""
    if n <= 0:
        return 1.0
    p = hits / n
    z2 = z * z
    centre = p + z2 / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n))
    return min(1.0, (centre + margin) / (1 + z2 / n))


def pooled(batches: Sequence[Tuple[int, int]], last: int = POOLED) -> Tuple[int, int, float, float]:
    """(hits, judged, share, upper bound) over the last `last` (hits, judged) pairs."""
    tail = list(batches)[-last:]
    hits = sum(h for h, _ in tail)
    judged = sum(n for _, n in tail)
    share = hits / judged if judged else 0.0
    return hits, judged, share, wilson_upper(hits, judged)


def rule_fires(batches: Sequence[Tuple[int, int]]) -> bool:
    """The stopping rule on the window's ranked batches in order: needs the full pool of POOLED batches."""
    if len(batches) < POOLED:
        return False
    return pooled(batches)[3] < STOP_BELOW


def recall(found: int, sample_hits: int, sample_judged: int, below: int) -> Optional[float]:
    """R / (R + p * N); None when the sample judged nothing. With nothing relevant found or expected, 1.0."""
    if sample_judged <= 0:
        return None
    p = sample_hits / sample_judged
    missing = p * below
    if found + missing == 0:
        return 1.0
    return found / (found + missing)


def draw_sample(cand_ids: Sequence[int], seed: int, size: int = CHECK_SIZE) -> List[int]:
    """A uniform random sample (fixed seed), returned in a stable order."""
    pool = sorted(set(cand_ids))
    if len(pool) <= size:
        return pool
    return sorted(random.Random(seed).sample(pool, size))


__all__ = ["CHECK_SIZE", "POOLED", "RECALL_TARGET", "STOP_BELOW", "draw_sample", "pooled", "recall", "rule_fires",
           "wilson_upper"]
