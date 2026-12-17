"""The concept map's data: areas, groups and where each hub sits. Pure values, no file access."""

from dataclasses import dataclass, field, replace
from typing import Dict, Iterable, List, Mapping, Optional, Set, Tuple

MACHINE, USER = "machine", "user"
OTHER = "other"
# A placeholder area for the library's subject and one for methods, then Other for groups that fit none. Ids are
# stable; names are the user's to edit in the map file.
# Each with one line on what it covers, given to the naming skill so it places groups as triage judges papers.
DEFAULT_AREAS: Tuple[Tuple[str, str, str], ...] = (
    ("main", "Main subject",
     "The library's main subject. Rename this area and describe it in data/concept_map.yaml, and add an area per "
     "field the library covers, before `zotwise map name`."),
    ("methods", "Methods used as tools",
     "Numerical, statistical and computational methods the library uses as tools rather than studies."),
    (OTHER, "Other", "Groups that fit none of the areas above."),
)
AREA_ABOUT: Dict[str, str] = {i: about for i, _, about in DEFAULT_AREAS}


class MapError(ValueError):
    """The map file or a proposal is malformed, or a step cannot run on it; the message names the place."""


@dataclass(frozen=True)
class Area:
    id: str
    name: str


@dataclass(frozen=True)
class Group:
    """One middle-level group. `name`, `area` and `description` are empty until the naming step fills them.
    `pinned` hubs are always members, `excluded` ones never; both are the user's."""

    id: str
    name: str = ""
    area: str = ""
    description: str = ""
    decided_by: str = MACHINE
    named_by: str = ""
    pinned: Tuple[str, ...] = ()
    excluded: Tuple[str, ...] = ()
    # Set by the user to fold this group into another; applied (and the id retired) at the next save.
    merge_into: str = ""

    @property
    def named(self) -> bool:
        return bool(self.name and self.area)


@dataclass(frozen=True)
class ConceptMap:
    """The whole map. `hubs` is the machine placement (concept key -> group ids), `unplaced` the hubs it could not
    place, `retired` every group id used before and gone, so an id is never reused. `placed_by` says how a hub that
    joined the map after its grouping was placed: by shared papers or by meaning."""

    areas: Tuple[Area, ...] = ()
    groups: Tuple[Group, ...] = ()
    hubs: Mapping[str, Tuple[str, ...]] = field(default_factory=dict)
    unplaced: Tuple[str, ...] = ()
    retired: Tuple[str, ...] = ()
    placed_by: Mapping[str, str] = field(default_factory=dict)

    def group(self, group_id: str) -> Optional[Group]:
        return next((g for g in self.groups if g.id == group_id), None)

    def area(self, area_id: str) -> Optional[Area]:
        return next((a for a in self.areas if a.id == area_id), None)

    def members(self) -> Dict[str, List[str]]:
        """Group id -> its hubs as rendered: the machine placement plus pinned, less excluded, sorted."""
        out: Dict[str, Set[str]] = {g.id: set() for g in self.groups}
        for key, ids in self.hubs.items():
            for gid in ids:
                if gid in out:
                    out[gid].add(key)
        for g in self.groups:
            out[g.id] = (out[g.id] | set(g.pinned)) - set(g.excluded)
        return {gid: sorted(keys) for gid, keys in out.items()}

    def groups_of(self) -> Dict[str, List[str]]:
        """Concept key -> the ids of the groups it is rendered in, in file order."""
        out: Dict[str, List[str]] = {}
        members = self.members()
        for g in self.groups:
            for key in members[g.id]:
                out.setdefault(key, []).append(g.id)
        return out

    def used_ids(self) -> Set[str]:
        return {g.id for g in self.groups} | set(self.retired)


def default_areas() -> Tuple[Area, ...]:
    return tuple(Area(i, n) for i, n, _ in DEFAULT_AREAS)


def with_groups(cmap: ConceptMap, groups: Iterable[Group]) -> ConceptMap:
    return replace(cmap, groups=tuple(groups))
