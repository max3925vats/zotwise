"""Grouping the main hubs: a graph of shared papers, community detection with a fixed seed, one more split of any
group too big to browse, consolidate's broader links respected, and small leftovers folded into their nearest group.

No model and no randomness beyond the fixed seed, so the same corpus gives the same groups.
"""

import logging
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

import networkx as nx

from ..render.concepts import slugify
from .inputs import MapInputs

logger = logging.getLogger(__name__)

SEED = 42
# A group above this many hubs is split once more: about a screen and a half of one-line entries.
SPLIT_ABOVE = 120
# A community smaller than this is not a group of its own; its hubs join their nearest group.
MIN_GROUP = 4


@dataclass(frozen=True)
class Grouping:
    groups: Tuple[Tuple[str, ...], ...]     # each sorted; largest first, then by first key
    unplaced: Tuple[str, ...]
    split: int                               # communities split once more
    moved_by_links: int                      # hubs moved into their broader hub's group


def graph(inputs: MapInputs, keys: Iterable[str]) -> "nx.Graph":
    """The weighted graph over `keys`, nodes and edges added in sorted order so the seeded run is repeatable."""
    nodes = sorted(set(keys))
    inside = set(nodes)
    g = nx.Graph()
    g.add_nodes_from(nodes)
    for (a, b) in sorted(inputs.shared):
        if a in inside and b in inside:
            g.add_edge(a, b, weight=inputs.weight(a, b))
    return g


def _communities(g: "nx.Graph") -> List[Set[str]]:
    """Louvain with the fixed seed. Run on integer labels in sorted key order: networkx iterates sets of nodes,
    and the order of a set of strings changes from one Python process to the next, integers' does not."""
    if g.number_of_nodes() == 0:
        return []
    names = sorted(g.nodes)
    numbered = nx.relabel_nodes(g, {n: i for i, n in enumerate(names)})
    h = nx.Graph()
    h.add_nodes_from(sorted(numbered.nodes))
    h.add_weighted_edges_from(sorted((min(a, b), max(a, b), d["weight"]) for a, b, d in numbered.edges(data=True)))
    found = nx.community.louvain_communities(h, weight="weight", seed=SEED)
    return [{names[i] for i in c} for c in found]


def _ordered(groups: Iterable[Iterable[str]]) -> List[Tuple[str, ...]]:
    return sorted((tuple(sorted(c)) for c in groups if c), key=lambda c: (-len(c), c[0]))


def communities(inputs: MapInputs, keys: Sequence[str]) -> Tuple[List[Set[str]], int]:
    """Louvain over the main hubs, then any community above SPLIT_ABOVE split once with the same method."""
    g = graph(inputs, keys)
    out: List[Set[str]] = []
    split = 0
    for c in _ordered(_communities(g)):
        if len(c) > SPLIT_ABOVE:
            parts = _communities(g.subgraph(c).copy())
            if len(parts) > 1:
                split += 1
                out.extend(parts)
                continue
        out.append(set(c))
    return out, split


def _apply_broader(assign: Dict[str, int], links: Sequence[Tuple[str, str]]) -> int:
    """Each narrower hub goes into its broader hub's group, following chains up to the top; returns how many moved."""
    parent = {child: up for child, up in links if child in assign and up in assign and child != up}
    moved = 0
    for child in sorted(parent):
        seen = {child}
        top = parent[child]
        while top in parent and parent[top] not in seen:
            seen.add(top)
            top = parent[top]
        if assign[child] != assign[top]:
            assign[child] = assign[top]
            moved += 1
    return moved


def nearest(key: str, members: Dict[int, Set[str]], inputs: MapInputs,
            neighbours: Dict[str, Dict[str, float]]) -> Tuple[Optional[int], float, float]:
    """(the group `key` shares most weight with, that weight, its total weight to every group); None when none."""
    best: Optional[int] = None
    best_w = 0.0
    total = 0.0
    near = neighbours.get(key, {})
    for gi in sorted(members):
        w = sum(near.get(m, 0.0) for m in members[gi] if m != key)
        total += w
        if w > best_w:
            best, best_w = gi, w
    return best, best_w, total


def group_hubs(inputs: MapInputs) -> Grouping:
    """The full grouping of the main hubs (at least `min_papers` papers)."""
    keys = inputs.main_keys()
    found, split = communities(inputs, keys)
    assign: Dict[str, int] = {k: i for i, c in enumerate(found) for k in c}
    moved = _apply_broader(assign, inputs.broader)
    members: Dict[int, Set[str]] = {}
    for k, gi in assign.items():
        members.setdefault(gi, set()).add(k)
    small = {gi for gi, m in members.items() if len(m) < MIN_GROUP}
    big = {gi: m for gi, m in members.items() if gi not in small}
    if keys and not big:
        # Otherwise the map comes out empty with every hub unplaced and nothing says why.
        logger.warning("no group: no community of the %d main hubs reaches %d hubs, so every hub is left unplaced; "
                       "lower summary_min_papers to bring more hubs onto the map", len(keys), MIN_GROUP)
    neighbours = inputs.neighbours()
    unplaced: List[str] = []
    joins: Dict[str, int] = {}
    for k in sorted(k for gi in small for k in members[gi]):
        best, _, _ = nearest(k, big, inputs, neighbours)
        if best is None:
            unplaced.append(k)
        else:
            joins[k] = best
    for k, gi in joins.items():
        big[gi].add(k)
    return Grouping(tuple(_ordered(big.values())), tuple(unplaced), split, moved)


def group_id(members: Sequence[str], inputs: MapInputs, used: Set[str]) -> str:
    """A stable id from the group's largest hub (most papers, then key), never one in `used`."""
    top = sorted(members, key=lambda k: (-inputs.hubs[k].papers if k in inputs.hubs else 0, k))[0]
    base = "g-" + (slugify(top)[:40].strip("-") or "group")
    gid, n = base, 2
    while gid in used:
        gid, n = f"{base}-{n}", n + 1
    return gid


def place_sparse(inputs: MapInputs, members: Dict[str, List[str]]) -> Dict[str, List[str]]:
    """Group id -> the sparse hubs (below `min_papers`) placed in it: each goes to the group whose hubs share the
    most papers with it (ties to the first group in map order); a sparse hub sharing none is left out of the map,
    and one already among `members` is left where it is."""
    by_hub: Dict[str, List[Tuple[str, str]]] = {}
    for gid, keys in members.items():
        for k in keys:
            by_hub.setdefault(k, []).append((gid, k))
    order = list(members)
    # Position of each group, looked up once: the tie break below runs for every group of every sparse hub.
    position = {gid: i for i, gid in enumerate(order)}
    shared_with: Dict[str, Dict[str, int]] = {}
    # A sparse hub already a member somewhere (pinned there) stays where it was put, so it is not placed again.
    sparse = {k for k, h in inputs.hubs.items() if h.papers < inputs.min_papers and k not in by_hub}
    for (a, b), n in inputs.shared.items():
        for s, other in ((a, b), (b, a)):
            if s in sparse and other in by_hub:
                tally = shared_with.setdefault(s, {})
                for gid, _ in by_hub[other]:
                    tally[gid] = tally.get(gid, 0) + n
    out: Dict[str, List[str]] = {gid: [] for gid in members}
    for s in sorted(shared_with):
        tally = shared_with[s]
        best = max(order, key=lambda gid: (tally.get(gid, 0), -position[gid]))
        if tally.get(best, 0) > 0:
            out[best].append(s)
    return out
