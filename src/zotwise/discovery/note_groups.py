"""Grouping a long discovery note section by the concept map: area headings, then group headings.

A paper takes the map group that most of its triage hubs sit in, and its first hub's group on a tie; areas and
groups follow the map's order, papers keep the section's order inside a group. Without a concept map (or when the
map file does not load) there is no grouper and the note groups under each paper's first hub, as before.
"""

import logging
from collections import Counter
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from ..config import Config
from ..conceptmap.model import MapError
from ..conceptmap.store import load
from ..conceptmap.step import alias_lookup
from ..render.concepts import normalize

logger = logging.getLogger(__name__)

NO_GROUP = "Not in the concept map"


@dataclass(frozen=True)
class Place:
    area_order: int
    area: str
    group_order: int
    group: str


Grouper = Callable[[Sequence[str]], Optional[Place]]


def map_grouper(cfg: Config) -> Optional[Grouper]:
    """Hub names -> the paper's place in the concept map; None when there is no map to group by."""
    try:
        cmap = load(cfg.map_path)
    except MapError as exc:
        logger.warning("discovery note: the concept map does not load (%s); grouped by hub instead", exc)
        return None
    if cmap is None or not cmap.groups:
        return None
    aliases = alias_lookup(cfg.index_dir)
    areas = {a.id: (i, a.name) for i, a in enumerate(cmap.areas)}
    fallback = "other" if "other" in areas else (cmap.areas[-1].id if cmap.areas else "")
    places: Dict[str, Place] = {}
    for gi, g in enumerate(cmap.groups):
        ai, aname = areas.get(g.area) or areas.get(fallback, (len(areas), ""))
        title = g.name or f"Unnamed group ({g.id})"
        places[g.id] = Place(ai, aname, gi, title)
    groups_of = cmap.groups_of()

    def key_of(name: str) -> str:
        norm = normalize(name)
        return aliases.get(norm, norm)

    def place(hubs: Sequence[str]) -> Optional[Place]:
        per_hub: List[List[str]] = [groups_of.get(key_of(h), []) for h in hubs]
        tally = Counter(gid for gids in per_hub for gid in gids)
        if not tally:
            return None
        best = max(tally.values())
        top = [gid for gid, n in tally.items() if n == best]
        if len(top) > 1:
            first = next((gids for gids in per_hub if gids), [])
            chosen = next((gid for gid in first if gid in top), min(top, key=lambda gid: places[gid].group_order))
        else:
            chosen = top[0]
        return places[chosen]

    return place


def grouped(items: Sequence, place: Grouper) -> List[Tuple[str, List[Tuple[str, List]]]]:
    """[(area heading, [(group heading, items)])], map order, the no-group bucket last."""
    buckets: Dict[Tuple[int, str, int, str], List] = {}
    for item in items:
        p = place(item.hubs)
        key = (p.area_order, p.area, p.group_order, p.group) if p else (10**6, NO_GROUP, 0, "")
        buckets.setdefault(key, []).append(item)
    out: List[Tuple[str, List[Tuple[str, List]]]] = []
    for (_, area, _, group), members in sorted(buckets.items()):
        if not out or out[-1][0] != area:
            out.append((area, []))
        out[-1][1].append((group, members))
    return out
