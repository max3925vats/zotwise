"""Keeping the map current without a model: following consolidate's merges and renames, placing new hubs, and
folding a fresh grouping into an existing map so that the user's edits win.
"""

import logging
from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional, Set, Tuple

from .grouping import Grouping, group_id, nearest
from .inputs import MapInputs
from .meaning import MEANING, PAPERS, ByMeaning, Meaning, missing_line, place_by_meaning
from .model import MACHINE, USER, ConceptMap, Group, default_areas

logger = logging.getLogger(__name__)

# A fresh community keeps an old machine group's id, name and pins when this share of the two overlap (Jaccard).
KEEP_OVERLAP = 0.5


def follow_keys(cmap: ConceptMap, inputs: MapInputs, aliases: Dict[str, str]) -> ConceptMap:
    """Every key in the map moved to the concept it now belongs to: a key absorbed by a merge or renamed by a
    canonical change resolves through the index's spellings (`aliases`: normalized spelling -> concept key).
    Placement, unplaced, pins and exclusions all follow. A key that resolves nowhere is kept as written."""
    def to(key: str) -> str:
        if key in inputs.hubs:
            return key
        for form in (key, key + "s", key[:-1] if key.endswith("s") else ""):
            target = aliases.get(form) if form else None
            if target is not None and target in inputs.hubs:
                return target
        return key

    hubs: Dict[str, List[str]] = {}
    for key in sorted(cmap.hubs):
        ids = hubs.setdefault(to(key), [])
        ids.extend(i for i in cmap.hubs[key] if i not in ids)
    groups = tuple(replace(g, pinned=tuple(dict.fromkeys(to(k) for k in g.pinned)),
                           excluded=tuple(dict.fromkeys(to(k) for k in g.excluded))) for g in cmap.groups)
    # How a hub was placed follows it to its new key, unless several keys meet there: then the merged hub's
    # placement no longer comes from any one of them.
    sources: Dict[str, List[str]] = {}
    for key in set(cmap.hubs) | set(cmap.placed_by):
        sources.setdefault(to(key), []).append(key)
    placed_by = {to(k): how for k, how in sorted(cmap.placed_by.items()) if len(sources[to(k)]) == 1}
    moved = sorted(k for k in cmap.hubs if to(k) != k)
    if moved:
        logger.info("map: %d hub key(s) followed a merge or rename: %s", len(moved), ", ".join(moved[:5]))
    return replace(cmap, hubs={k: tuple(v) for k, v in hubs.items()}, groups=groups,
                   unplaced=tuple(sorted({to(k) for k in cmap.unplaced})),
                   placed_by=placed_by)


@dataclass(frozen=True)
class Placed:
    cmap: ConceptMap
    placed: Tuple[str, ...]          # hubs that got a group this time
    unplaced: Tuple[str, ...]        # hubs with no group after it
    dropped: Tuple[str, ...]         # placements removed: the hub went below the main threshold or is gone
    by_meaning: Tuple[ByMeaning, ...] = ()   # of `placed`, those the second pass placed, with what decided each
    no_vectors: Tuple[str, ...] = ()         # of `unplaced`, those the second pass skipped for want of vectors
    notes: Tuple[str, ...] = ()              # one line when the second pass was skipped, in whole or in part


def place_new(cmap: ConceptMap, inputs: MapInputs, min_share: float, meaning: Optional[Meaning] = None) -> Placed:
    """Place every main hub that has no group yet (new hubs and earlier unplaced ones) into the group it shares the
    most weight with, when that group holds at least `min_share` of its weight to all placed hubs. A hub that rule
    leaves out gets a second pass by meaning (`meaning`; none without it), against the map after the first pass;
    else it stays unplaced. Each pass judges every hub against the map as it stood before that pass, so the order
    never matters. Placements of hubs that are no longer main hubs are dropped (sparse hubs are placed at render
    time). Never regroups, never makes or renames a group."""
    main = set(inputs.main_keys())
    hubs = {k: v for k, v in cmap.hubs.items() if k in main and v}
    dropped = tuple(sorted(k for k in cmap.hubs if k not in hubs))
    base = replace(cmap, hubs=hubs)
    members = {gid: set(keys) & main for gid, keys in base.members().items()}
    has_group = {k for keys in members.values() for k in keys}
    index = {g.id: i for i, g in enumerate(cmap.groups)}
    excluded = {g.id: set(g.excluded) for g in cmap.groups}
    neighbours = inputs.neighbours()
    placed: List[str] = []
    unplaced: List[str] = []
    new = dict(hubs)
    placed_by = {k: how for k, how in cmap.placed_by.items() if k in hubs}
    for key in sorted(main - has_group):
        open_groups = {index[gid]: keys for gid, keys in members.items() if key not in excluded[gid] and keys}
        gi, best, total = nearest(key, open_groups, inputs, neighbours)
        if gi is not None and total > 0 and best / total >= min_share:
            new[key] = (cmap.groups[gi].id,)
            placed_by[key] = PAPERS
            placed.append(key)
        else:
            unplaced.append(key)
    by_meaning: List[ByMeaning] = []
    missing: List[str] = []
    notes: List[str] = []
    if meaning is not None and unplaced:
        vectors = meaning.load()
        if vectors.skipped:
            notes.append(vectors.skipped)
        else:
            # The map after the first pass: the hubs it placed count towards their groups' vectors.
            after = {gid: set(keys) for gid, keys in replace(base, hubs=new).members().items()}
            after = {gid: keys & main for gid, keys in after.items()}
            by_meaning, missing = place_by_meaning(after, excluded, unplaced, inputs, vectors.vectors,
                                                   meaning.min_similarity)
            for p in by_meaning:
                new[p.key] = (p.group,)
                placed_by[p.key] = MEANING
            taken = {p.key for p in by_meaning}
            placed += sorted(taken)
            unplaced = [k for k in unplaced if k not in taken]
            if missing:
                notes.append(missing_line(len(missing)))
    # A hub left unplaced (one excluded by hand from the group it was placed in, say) has no placement to describe.
    placed_by = {k: how for k, how in placed_by.items() if k not in set(unplaced)}
    return Placed(replace(cmap, hubs=new, unplaced=tuple(unplaced), placed_by=placed_by), tuple(placed),
                  tuple(unplaced), dropped, tuple(by_meaning), tuple(missing), tuple(notes))


@dataclass
class Changes:
    """What folding a fresh grouping into the map changes, for the regroup proposal."""

    appear: List[str] = field(default_factory=list)        # new group ids
    gone: List[str] = field(default_factory=list)          # machine group ids retired
    splits: Dict[str, List[str]] = field(default_factory=dict)   # old id -> new ids most of its hubs went to
    merges: Dict[str, List[str]] = field(default_factory=dict)   # new id -> old ids it gathers
    moves: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]] = field(default_factory=dict)  # hub -> (old, new)
    kept_for_pins: List[str] = field(default_factory=list)  # machine groups kept, unmatched, for their pins

    def empty(self) -> bool:
        return not (self.appear or self.gone or self.moves or self.kept_for_pins)


def _machine_members(cmap: ConceptMap, gid: str) -> Set[str]:
    return {k for k, ids in cmap.hubs.items() if gid in ids}


def _jaccard(a: Set[str], b: Set[str]) -> float:
    return len(a & b) / len(a | b) if a | b else 0.0


def fold_in(old: Optional[ConceptMap], grouping: Grouping, inputs: MapInputs) -> Tuple[ConceptMap, Changes]:
    """The map after a fresh grouping, with every user decision kept: user groups untouched (their hubs stay), pins
    always members, exclusions never re-added, and a machine group carried over (id, name, area, description, pins)
    when a new community overlaps it by KEEP_OVERLAP or more. New communities get new, never reused, ids and no name
    yet. Old machine groups matched by nothing are retired, unless they hold pins or exclusions (kept for those)."""
    changes = Changes()
    if old is None:
        used: Set[str] = set()
        groups = []
        for members in grouping.groups:
            gid = group_id(members, inputs, used)
            used.add(gid)
            groups.append(Group(gid))
        first: Dict[str, Tuple[str, ...]] = {k: (g.id,) for g, members in zip(groups, grouping.groups)
                                             for k in members}
        changes.appear = [g.id for g in groups]
        return ConceptMap(default_areas(), tuple(groups), first, grouping.unplaced, ()), changes
    used = old.used_ids()
    olds = [g for g in old.groups if g.decided_by == MACHINE]
    old_sets = {g.id: _machine_members(old, g.id) for g in olds}
    taken: Set[str] = set()
    new_groups: List[Group] = []
    community_of: Dict[str, str] = {}
    for members in grouping.groups:
        mset = set(members)
        best = max((g for g in olds if g.id not in taken), default=None,
                   key=lambda g: (_jaccard(mset, old_sets[g.id]), g.id))
        if best is not None and _jaccard(mset, old_sets[best.id]) >= KEEP_OVERLAP:
            taken.add(best.id)
            group = best
        else:
            group = Group(group_id(members, inputs, used))
            used.add(group.id)
            changes.appear.append(group.id)
        new_groups.append(group)
        for k in members:
            community_of[k] = group.id
    kept: List[Group] = []
    for g in olds:
        if g.id in taken:
            continue
        if g.pinned or g.excluded:
            kept.append(g)
            changes.kept_for_pins.append(g.id)
        else:
            changes.gone.append(g.id)
    users = [g for g in old.groups if g.decided_by == USER]
    # Map order: the old order for groups that stay, then new groups in grouping order.
    staying = {g.id for g in [*new_groups, *kept, *users]}
    ordered = [g for g in old.groups if g.id in staying]
    ordered += [g for g in new_groups if g.id not in {o.id for o in old.groups}]
    user_ids = {g.id for g in users}
    excluded = {g.id: set(g.excluded) for g in ordered}
    hubs: Dict[str, Tuple[str, ...]] = {}
    for key in sorted(set(old.hubs) | set(community_of)):
        ids = [i for i in old.hubs.get(key, ()) if i in user_ids]
        machine = community_of.get(key)
        if machine is not None and key not in excluded.get(machine, set()) and machine not in ids:
            ids.append(machine)
        if ids:
            hubs[key] = tuple(ids)
    # Every hub now sits where the grouping put it, so how earlier placements were made no longer applies.
    folded = ConceptMap(old.areas, tuple(ordered), hubs, (), tuple(sorted({*old.retired, *changes.gone})))
    placed = {k for keys in folded.members().values() for k in keys}
    folded = replace(folded, unplaced=tuple(sorted(set(inputs.main_keys()) - placed)))
    _describe(old, folded, old_sets, changes)
    return folded, changes


def _describe(old: ConceptMap, new: ConceptMap, old_sets: Dict[str, Set[str]], changes: Changes) -> None:
    """Fill splits, merges and hub moves (machine placement only, by group id)."""
    new_sets = {g.id: _machine_members(new, g.id) for g in new.groups}
    for oid, members in sorted(old_sets.items()):
        dests = [nid for nid, m in sorted(new_sets.items()) if len(m & members) >= max(2, len(members) // 4)]
        if len(dests) > 1:
            changes.splits[oid] = dests
    for nid, members in sorted(new_sets.items()):
        srcs = [oid for oid, m in sorted(old_sets.items()) if len(m & members) >= max(2, len(members) // 4)]
        if len(srcs) > 1:
            changes.merges[nid] = srcs
    for key in sorted(set(old.hubs) | set(new.hubs)):
        before, after = tuple(old.hubs.get(key, ())), tuple(new.hubs.get(key, ()))
        if set(before) != set(after):
            changes.moves[key] = (before, after)

