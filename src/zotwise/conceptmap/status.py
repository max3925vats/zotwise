"""The map's counts, from the map file alone (no database), for `zotwise map status`, the control status and the
app."""

from typing import Any, Dict, List

from ..config import Config
from .meaning import MEANING
from .model import USER
from .store import load


def counts(cfg: Config) -> Dict[str, Any]:
    """{exists, areas, groups, named, user, hubs_placed, by_meaning, unplaced, proposal}; only `exists` and `proposal`
    without a map file.

    Raises:
        MapError: When the map file has a bad edit.
    """
    cmap = load(cfg.map_path)
    proposal = cfg.map_proposal_path.exists()
    if cmap is None:
        return {"exists": False, "proposal": proposal}
    placed = {k for keys in cmap.members().values() for k in keys}
    return {"exists": True, "areas": len(cmap.areas), "groups": len(cmap.groups),
            "named": sum(1 for g in cmap.groups if g.named), "user": sum(1 for g in cmap.groups if g.decided_by == USER),
            "hubs_placed": len(placed), "by_meaning": sum(1 for how in cmap.placed_by.values() if how == MEANING),
            "unplaced": len(cmap.unplaced), "proposal": proposal}


def status_lines(cfg: Config) -> List[str]:
    c = counts(cfg)
    if not c["exists"]:
        return ["No concept map yet: `zotwise map build` makes one."]
    lines = [f"Concept map: {c['areas']} areas, {c['groups']} groups ({c['named']} named, {c['user']} decided by "
             f"you), {c['hubs_placed']} hubs placed ({c['by_meaning']} by meaning), {c['unplaced']} unplaced",
             f"File: {cfg.map_path}; notes: {cfg.map_dir}"]
    if c["named"] < c["groups"]:
        lines.append(f"{c['groups'] - c['named']} groups have no name yet: `zotwise map name`.")
    if c["proposal"]:
        lines.append(f"A regroup proposal waits: {cfg.map_proposal_path} (`zotwise map regroup --accept` or "
                     "`--reject`).")
    return lines
