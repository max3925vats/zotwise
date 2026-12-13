"""`zotwise map regroup`: group again from scratch and write a proposal; nothing changes until it is accepted.

The proposal is two files in the data folder: concept_map_proposal.md to read, and concept_map_proposal.json, the
fresh grouping itself. Accepting folds that grouping into the map as it stands at that moment, so an edit made to
the map file after the proposal still wins. New groups get their names from `zotwise map name` once accepted.
"""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .grouping import Grouping, group_hubs
from .inputs import MapInputs
from .model import ConceptMap, MapError
from .place import Changes, fold_in

MOVES_SHOWN = 60


def grouping_path(proposal_md: Path) -> Path:
    return proposal_md.with_suffix(".json")


def _name(cmap: ConceptMap, gid: str, inputs: MapInputs) -> str:
    g = cmap.group(gid)
    if g is not None and g.name:
        return f"{g.name} ({gid})"
    keys = cmap.members().get(gid, [])
    top = sorted((k for k in keys if k in inputs.hubs), key=lambda k: (-inputs.hubs[k].papers, k))[:3]
    return f"{gid}: " + ", ".join(inputs.hubs[k].canonical for k in top) if top else gid


def proposal_text(old: ConceptMap, new: ConceptMap, changes: Changes, inputs: MapInputs, when: str) -> str:
    """The proposal to read: what would appear, split, merge, retire or move. The user's own groups never change."""
    def names(m: ConceptMap, ids: List[str]) -> str:
        return "; ".join(_name(m, i, inputs) for i in ids)

    lines = [f"# Concept map regroup proposal ({when})", "",
             "Nothing has changed yet. Accept with `zotwise map regroup --accept` (or in the app), reject with "
             "`zotwise map regroup --reject`. Groups you decided, pins and exclusions are kept either way; new "
             "groups get names from `zotwise map name` once accepted.", "",
             f"Groups now: {len(old.groups)}; after: {len(new.groups)}. Unplaced now: {len(old.unplaced)}; "
             f"after: {len(new.unplaced)}.", ""]
    if changes.empty():
        lines.append("No change: the fresh grouping matches the map.")
        return "\n".join(lines) + "\n"
    lines += [f"## New groups ({len(changes.appear)})", ""]
    lines += [f"- {_name(new, gid, inputs)}" for gid in changes.appear] or ["None."]
    lines += ["", f"## Groups that would be retired ({len(changes.gone)})", ""]
    lines += [f"- {_name(old, gid, inputs)}" for gid in changes.gone] or ["None."]
    lines += ["", f"## Splits ({len(changes.splits)})", ""]
    lines += [f"- {_name(old, o, inputs)} -> {names(new, ids)}" for o, ids in changes.splits.items()] or ["None."]
    lines += ["", f"## Merges ({len(changes.merges)})", ""]
    lines += [f"- {names(old, ids)} -> {_name(new, n, inputs)}" for n, ids in changes.merges.items()] or ["None."]
    if changes.kept_for_pins:
        lines += ["", "## Kept for your pins or exclusions", ""]
        lines += [f"- {_name(old, gid, inputs)}" for gid in changes.kept_for_pins]
    moves = sorted(changes.moves.items(), key=lambda kv: (-(inputs.hubs[kv[0]].papers if kv[0] in inputs.hubs
                                                             else 0), kv[0]))
    lines += ["", f"## Hubs that would move ({len(moves)})", ""]
    for key, (before, after) in moves[:MOVES_SHOWN]:
        name = inputs.hubs[key].canonical if key in inputs.hubs else key
        lines.append(f"- {name}: {', '.join(before) or 'unplaced'} -> {', '.join(after) or 'unplaced'}")
    if len(moves) > MOVES_SHOWN:
        lines.append(f"- and {len(moves) - MOVES_SHOWN} more")
    return "\n".join(lines) + "\n"


def propose(old: ConceptMap, inputs: MapInputs, proposal_md: Path) -> Tuple[ConceptMap, Changes]:
    """Write the proposal files; return the map it proposes and its changes."""
    g = group_hubs(inputs)
    new, changes = fold_in(old, g, inputs)
    when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    proposal_md.write_text(proposal_text(old, new, changes, inputs, when), encoding="utf-8")
    grouping_path(proposal_md).write_text(json.dumps(
        {"made": when, "groups": [list(x) for x in g.groups], "unplaced": list(g.unplaced),
         "split": g.split, "moved_by_links": g.moved_by_links}, indent=1, ensure_ascii=False) + "\n",
        encoding="utf-8")
    return new, changes


def read_grouping(proposal_md: Path) -> Optional[Grouping]:
    path = grouping_path(proposal_md)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return Grouping(tuple(tuple(g) for g in data["groups"]), tuple(data["unplaced"]), int(data["split"]),
                        int(data["moved_by_links"]))
    except (ValueError, KeyError, TypeError) as exc:
        raise MapError(f"{path.name} unreadable ({exc}); run `zotwise map regroup` again") from None


def accept(old: ConceptMap, inputs: MapInputs, proposal_md: Path) -> Tuple[ConceptMap, Changes]:
    """The map with the proposed grouping folded in, against the map as it is now (edits since win). Hubs the
    corpus no longer has are dropped from the stored grouping first.

    Raises:
        MapError: When there is no proposal.
    """
    g = read_grouping(proposal_md)
    if g is None:
        raise MapError("no regroup proposal: run `zotwise map regroup` first")
    live = set(inputs.main_keys())
    trimmed = Grouping(tuple(t for t in (tuple(k for k in grp if k in live) for grp in g.groups) if t),
                       tuple(k for k in g.unplaced if k in live), g.split, g.moved_by_links)
    return fold_in(old, trimmed, inputs)


def clear(proposal_md: Path) -> List[str]:
    """Remove the proposal files; their names."""
    gone = []
    for path in (proposal_md, grouping_path(proposal_md)):
        if path.exists():
            path.unlink()
            gone.append(path.name)
    return gone


def counts(changes: Changes) -> Dict[str, int]:
    return {"new": len(changes.appear), "retired": len(changes.gone), "splits": len(changes.splits),
            "merges": len(changes.merges), "moves": len(changes.moves), "kept_for_pins": len(changes.kept_for_pins)}
