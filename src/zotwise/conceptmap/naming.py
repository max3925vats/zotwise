"""The map's one model step: the pinned map-concepts skill names the groups that need a name.

Inputs go to a folder (areas.json, groups.json, unplaced.json); one session of the pinned skill reads them and
writes names.json; the reply is checked whole before anything is saved, so a bad reply stops with its reason and
leaves the map as it was. Groups the user decided are never sent.
"""

import json
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, List, Sequence, Set, Tuple

from ..config import REPO_ROOT
from ..skill_session import SkillSession
from .inputs import MapInputs
from .model import AREA_ABOUT, MACHINE, ConceptMap, Group, MapError

MAP_SKILL_DIR = REPO_ROOT / "skill" / "map-concepts"
SKILL_NAME = "map-concepts"
OUTPUT = "names.json"
SESSION = SkillSession(SKILL_NAME, OUTPUT, ("Read", "Write"))
MAX_NAME_WORDS = 6
MAX_DESCRIPTION_WORDS = 60
_VERSION = re.compile(r"^(map-concepts-v\d+\.\d+\.\d+)\b")


def skill_tag(skill_dir: Path) -> str:
    """`map-concepts-vX.Y.Z` from the pinned copy's PINNED file, else the folder's name, recorded as `named_by`."""
    try:
        match = _VERSION.match((skill_dir / "PINNED").read_text(encoding="utf-8").strip())
    except OSError:
        match = None
    return match.group(1) if match else f"{SKILL_NAME}-unpinned"


def skill_missing(skill_dir: Path) -> str:
    if (skill_dir / "SKILL.md").is_file():
        return ""
    return (f"{skill_dir} has no SKILL.md: the map-concepts skill is not pinned. It is made in the lab and pinned "
            "from there; until then `zotwise map build --no-name` and `zotwise map place` run without it.")


def due(cmap: ConceptMap, rename_machine: bool = False) -> List[Group]:
    """The groups a naming run sends: unnamed machine groups, or every machine group with `rename_machine`."""
    return [g for g in cmap.groups if g.decided_by == MACHINE and (rename_machine or not g.named)]


def _hub_rows(keys: Sequence[str], inputs: MapInputs) -> List[Dict[str, Any]]:
    hubs = sorted((inputs.hubs[k] for k in keys if k in inputs.hubs), key=lambda h: (-h.papers, h.key))
    return [{"name": h.canonical, "papers": h.papers, "summary": inputs.first_sentence.get(h.key, "")}
            for h in hubs]


def write_inputs(folder: Path, cmap: ConceptMap, groups: Sequence[Group], inputs: MapInputs,
                 unplaced: Sequence[str] = ()) -> Dict[str, int]:
    """Write the session's inputs into `folder`; returns their sizes in characters by file."""
    folder.mkdir(parents=True, exist_ok=True)
    members = cmap.members()
    areas = [{"id": a.id, "name": a.name, "about": AREA_ABOUT.get(a.id, "")} for a in cmap.areas]
    rows = [{"id": g.id, "hubs": _hub_rows(members.get(g.id, []), inputs)} for g in groups]
    files = {"areas.json": areas, "groups.json": rows}
    if unplaced:
        index = {i: set(members[g.id]) for i, g in enumerate(cmap.groups)}
        neighbours = inputs.neighbours()
        waiting = []
        for key in unplaced:
            if key not in inputs.hubs:
                continue
            near = neighbours.get(key, {})
            ranked = sorted(index, key=lambda i: (-sum(near.get(m, 0.0) for m in index[i]), i))
            candidates = [cmap.groups[i].id for i in ranked[:3] if sum(near.get(m, 0.0) for m in index[i]) > 0]
            h = inputs.hubs[key]
            waiting.append({"key": key, "name": h.canonical, "papers": h.papers,
                            "summary": inputs.first_sentence.get(key, ""), "candidates": candidates})
        if waiting:
            files["unplaced.json"] = waiting
    sizes = {}
    for name, data in files.items():
        text = json.dumps(data, indent=1, ensure_ascii=False) + "\n"
        (folder / name).write_text(text, encoding="utf-8")
        sizes[name] = len(text)
    return sizes


@dataclass(frozen=True)
class Named:
    groups: Dict[str, Tuple[str, str, str]]     # group id -> (name, description, area)
    placements: Dict[str, str]                  # hub key -> group id ("none" left out)


def check_reply(text: str, sent: Sequence[Group], areas: Set[str], unplaced: Sequence[str],
                group_ids: Set[str]) -> Named:
    """The session's names.json, checked whole.

    Raises:
        MapError: On the first problem, saying what it is; the caller saves nothing.
    """
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise MapError(f"names.json is not JSON: {exc}") from None
    if not isinstance(data, dict) or not isinstance(data.get("groups"), list):
        raise MapError("names.json must be an object with a groups list")
    want = [g.id for g in sent]
    got: Dict[str, Tuple[str, str, str]] = {}
    keys = ("id", "name", "description", "area")
    for row in data["groups"]:
        if not isinstance(row, dict) or set(row) - set(keys):
            raise MapError(f"names.json: a group entry must have exactly id, name, description, area: {row!r}"[:300])
        # A missing key would otherwise surface later as an empty name or an unknown area, hiding the real cause.
        lacking = [k for k in keys if k not in row]
        if lacking:
            raise MapError(f"names.json: group {row.get('id')!r}: missing {', '.join(lacking)}")
        gid = row.get("id")
        if gid not in want:
            raise MapError(f"names.json: group {gid!r} was not sent")
        if gid in got:
            raise MapError(f"names.json: group {gid} appears twice")
        name, desc, area = (" ".join(str(row.get(k) or "").split()) for k in ("name", "description", "area"))
        if not name or len(name.split()) > MAX_NAME_WORDS:
            raise MapError(f"names.json: group {gid}: name {name!r} must be 1 to {MAX_NAME_WORDS} words")
        if not desc or len(desc.split()) > MAX_DESCRIPTION_WORDS:
            raise MapError(f"names.json: group {gid}: description must be 1 to {MAX_DESCRIPTION_WORDS} words")
        if area not in areas:
            raise MapError(f"names.json: group {gid}: area {area!r} is not one of {', '.join(sorted(areas))}")
        if "—" in name + desc:
            raise MapError(f"names.json: group {gid}: em dash in the name or description")
        got[gid] = (name.rstrip("."), desc, area)
    missing = [g for g in want if g not in got]
    if missing:
        raise MapError(f"names.json: {len(missing)} group(s) not named, first {missing[0]}")
    folded = [n.casefold() for n, _, _ in got.values()]
    dupes = sorted({n for n in folded if folded.count(n) > 1})
    if dupes:
        raise MapError(f"names.json: two groups share the name {dupes[0]!r}")
    placements: Dict[str, str] = {}
    for row in data.get("placements") or []:
        if not isinstance(row, dict) or row.get("key") not in unplaced:
            raise MapError(f"names.json: placement for a hub that was not unplaced: {row!r}"[:300])
        target = row.get("group")
        if target == "none":
            continue
        if target not in group_ids:
            raise MapError(f"names.json: placement of {row.get('key')!r} into unknown group {target!r}")
        placements[str(row["key"])] = str(target)
    return Named(got, placements)


def apply_names(cmap: ConceptMap, named: Named, tag: str) -> ConceptMap:
    """The map with the checked names saved on machine groups (never a user group) and the suggested places of
    unplaced hubs taken, unless the target group excludes the hub."""
    groups = []
    for g in cmap.groups:
        new = named.groups.get(g.id)
        if new is not None and g.decided_by == MACHINE:
            g = replace(g, name=new[0], description=new[1], area=new[2], named_by=tag)
        groups.append(g)
    excluded = {g.id: set(g.excluded) for g in groups}
    hubs = dict(cmap.hubs)
    taken = []
    for key, gid in sorted(named.placements.items()):
        if key not in excluded.get(gid, set()):
            hubs[key] = tuple(dict.fromkeys([*hubs.get(key, ()), gid]))
            taken.append(key)
    unplaced = tuple(k for k in cmap.unplaced if k not in taken)
    return replace(cmap, groups=tuple(groups), hubs=hubs, unplaced=unplaced)


def first_groups(cmap: ConceptMap, n: int) -> List[Group]:
    """The first `n` machine groups in map order, for the small check before a full naming run."""
    return [g for g in cmap.groups if g.decided_by == MACHINE][:n]

