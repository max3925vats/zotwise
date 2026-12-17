"""The second placement pass: a main hub the paper-share rule leaves unplaced joins the group closest to it in
meaning, judged on Related's cached paper profile vectors.

A hub's vector is the mean of its papers' cached vectors; a group's is the mean of its placed main hubs' vectors.
The hub joins its most similar group when the cosine similarity reaches the bar and beats the runner-up by MARGIN,
else it stays unplaced. Pure functions here, plus one read-only loader of the cache: no model is ever loaded,
downloaded or run, so a render pays only for reading vectors already embedded.
"""

import logging
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import numpy as np

from .inputs import MapInputs

logger = logging.getLogger(__name__)

# The best group must beat the next one by this much: a hub sitting between two groups is a poor fit for either,
# and staying unplaced (listed on Map.md for the user to file) beats a coin toss.
MARGIN = 0.02
PAPERS, MEANING = "papers", "meaning"

# What a render is told when the pass cannot run. With no model configured there is nothing to fix; with vectors
# missing, the embedding step of `zotwise all` (and of every ingest) fills the cache.
NO_MODEL = "map: second placement pass by meaning skipped: no Related model configured (embedding_model)"


@dataclass(frozen=True)
class PaperVectors:
    """Item key -> its cached profile vector, or why there are none (`skipped`, '' when the cache was read)."""

    vectors: Mapping[str, np.ndarray] = field(default_factory=dict)
    skipped: str = ""


@dataclass(frozen=True)
class Meaning:
    """What the second pass needs: the bar, and a loader called only when the first pass leaves a hub unplaced,
    so a render that places everything by shared papers reads no vectors at all."""

    min_similarity: float
    load: Callable[[], PaperVectors]


@dataclass(frozen=True)
class ByMeaning:
    """One hub placed by meaning, with what decided it."""

    key: str
    group: str
    similarity: float
    runner_up: Optional[str]
    runner_up_similarity: Optional[float]


@dataclass(frozen=True)
class Judged:
    """The best open group for one hub and the runner-up; groups None when no open group has a vector."""

    best: Optional[str]
    similarity: float
    runner_up: Optional[str]
    runner_up_similarity: Optional[float]

    def passes(self, bar: float) -> bool:
        """At or over the bar and clear of the runner-up by MARGIN. A lone candidate has no runner-up to beat."""
        if self.best is None or self.similarity < bar:
            return False
        # Rounded, so a gap of exactly MARGIN in decimal does not fail on the float below it.
        return self.runner_up_similarity is None or round(self.similarity - self.runner_up_similarity, 9) >= MARGIN


def _mean(rows: Sequence[np.ndarray]) -> Optional[np.ndarray]:
    # Vectors of another size (a cache row from a different model) are left out rather than failing the stack.
    if not rows:
        return None
    dim = rows[0].shape
    return np.mean(np.stack([r for r in rows if r.shape == dim]), axis=0)


def hub_vector(key: str, inputs: MapInputs, papers: Mapping[str, np.ndarray]) -> Optional[np.ndarray]:
    """The mean of the hub's papers' cached vectors; None when none of its papers has one. A paper without a vector
    (not embedded yet) is left out of the mean rather than costing the hub its pass."""
    return _mean([papers[i] for i in sorted(inputs.papers_of.get(key, ())) if i in papers])


def group_vectors(members: Mapping[str, Iterable[str]], hubs: Mapping[str, np.ndarray]) -> Dict[str, np.ndarray]:
    """Group id -> the mean of its member hubs' vectors (each hub counts once, however many papers it has); a group
    none of whose hubs has a vector is left out."""
    out: Dict[str, np.ndarray] = {}
    for gid, keys in members.items():
        v = _mean([hubs[k] for k in sorted(keys) if k in hubs])
        if v is not None:
            out[gid] = v
    return out


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    na, nb = float(np.linalg.norm(a)), float(np.linalg.norm(b))
    return float(a @ b) / (na * nb) if na and nb else 0.0


def judge(vector: np.ndarray, groups: Mapping[str, np.ndarray], open_ids: Iterable[str]) -> Judged:
    """The most similar of the open groups and the runner-up; a tie goes to the smaller group id, so the result
    never depends on the order groups arrive in."""
    sims = sorted(((-_cosine(vector, groups[g]), g) for g in set(open_ids) if g in groups))
    if not sims:
        return Judged(None, 0.0, None, None)
    best = sims[0]
    second = sims[1] if len(sims) > 1 else None
    return Judged(best[1], -best[0], second[1] if second else None, -second[0] if second else None)


def place_by_meaning(members: Mapping[str, Iterable[str]], excluded: Mapping[str, Set[str]], keys: Sequence[str],
                     inputs: MapInputs, papers: Mapping[str, np.ndarray],
                     bar: float) -> Tuple[List[ByMeaning], List[str]]:
    """(the hubs of `keys` placed by meaning, the hubs of `keys` with no cached vector). Every hub is judged against
    `members` (group id -> its main hubs, the map before this pass), so the order of `keys` never matters and a hub
    placed here never pulls the next one. A group that excludes a hub is never its target."""
    wanted = {k for ks in members.values() for k in ks} | set(keys)
    hubs = {k: v for k in sorted(wanted) if (v := hub_vector(k, inputs, papers)) is not None}
    groups = group_vectors(members, hubs)
    placed: List[ByMeaning] = []
    missing: List[str] = []
    for key in sorted(keys):
        vec = hubs.get(key)
        if vec is None:
            missing.append(key)
            continue
        j = judge(vec, groups, (g for g in members if key not in excluded.get(g, set())))
        if j.passes(bar):
            assert j.best is not None
            placed.append(ByMeaning(key, j.best, j.similarity, j.runner_up, j.runner_up_similarity))
    return placed, missing


def missing_line(n: int) -> str:
    return (f"map: {n} unplaced hub(s) have no cached Related vectors, so the pass by meaning skipped them; "
            "`zotwise all` embeds the missing profiles")


def dry_run_lines(placed: Sequence[ByMeaning], canonical: Mapping[str, str], names: Mapping[str, str]) -> List[str]:
    """One line per hub placed by meaning: hub, group, similarity, and the runner-up with its similarity."""
    def group(gid: Optional[str]) -> str:
        return f"{names.get(gid) or gid}" if gid else "none"

    lines = []
    for p in placed:
        runner = (f"{group(p.runner_up)} {p.runner_up_similarity:.3f}" if p.runner_up is not None
                  and p.runner_up_similarity is not None else "none")
        lines.append(f"  {canonical.get(p.key, p.key)} -> {group(p.group)} (similarity {p.similarity:.3f}; "
                     f"runner-up {runner})")
    return lines


# Calibration: leave one placed hub out at a time and ask whether the rule would put it back where it is.

@dataclass(frozen=True)
class LeftOut:
    key: str
    own: Tuple[str, ...]      # the groups it sits in
    judged: Judged


def leave_one_out(members: Mapping[str, Iterable[str]], inputs: MapInputs,
                  papers: Mapping[str, np.ndarray]) -> List[LeftOut]:
    """Every placed main hub with a vector, judged against the groups with it taken out of each of its own (a
    group it was the only vectored member of then has no vector and is no candidate). Exclusions do not apply:
    a placed hub is not excluded from the group it sits in, and the others' exclusions name other hubs."""
    sets = {g: set(ks) for g, ks in members.items()}
    placed = sorted({k for ks in sets.values() for k in ks})
    hubs = {k: v for k in placed if (v := hub_vector(k, inputs, papers)) is not None}
    full = group_vectors(sets, hubs)
    out: List[LeftOut] = []
    for key in sorted(hubs):
        own = tuple(sorted(g for g, ks in sets.items() if key in ks))
        groups = dict(full)
        for g in own:
            groups.pop(g, None)
            v = _mean([hubs[k] for k in sorted(sets[g] - {key}) if k in hubs])
            if v is not None:
                groups[g] = v
        out.append(LeftOut(key, own, judge(hubs[key], groups, sets)))
    return out


@dataclass(frozen=True)
class CurvePoint:
    bar: float
    back: int          # placed in a group it sits in
    elsewhere: int     # placed in another group
    unplaced: int

    @property
    def total(self) -> int:
        return self.back + self.elsewhere + self.unplaced

    @property
    def precision(self) -> Optional[float]:
        """Of those placed, the share that came back to their own group; None when none was placed."""
        n = self.back + self.elsewhere
        return self.back / n if n else None


def curve(judged: Sequence[LeftOut], bars: Iterable[float]) -> List[CurvePoint]:
    points = []
    for bar in bars:
        back = elsewhere = unplaced = 0
        for lo in judged:
            if not lo.judged.passes(bar):
                unplaced += 1
            elif lo.judged.best in lo.own:
                back += 1
            else:
                elsewhere += 1
        points.append(CurvePoint(round(bar, 2), back, elsewhere, unplaced))
    return points


def calibration_bars(low: float = 0.30, high: float = 0.95) -> List[float]:
    """Steps of 0.01 from `low` to `high`, both included, computed from integers so no step drifts."""
    return [round(i / 100, 2) for i in range(round(low * 100), round(high * 100) + 1)]


def calibrated(points: Sequence[CurvePoint], target: float = 0.95) -> Optional[float]:
    """The lowest bar at which at least `target` of the hubs placed come back to their own group; None when no
    bar reaches it."""
    for p in sorted(points, key=lambda p: p.bar):
        if p.precision is not None and p.precision >= target:
            return round(p.bar, 2)
    return None
