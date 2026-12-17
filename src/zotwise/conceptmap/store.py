"""data/concept_map.yaml: read, validate and write the map file.

The file is the user's to edit: names, areas, descriptions, pins and exclusions. zotwise rewrites it whole when it
places hubs or names groups, so YAML comments in it are not kept; every value is.

A machine group the user renamed, moved to another area or redescribed becomes a user group, so zotwise never
touches it again. To see the edit, zotwise keeps what it last wrote for each machine group (name, area,
description) in a small sidecar, concept_map.written.json, beside the map file.
"""

import json
import logging
import os
import re
from dataclasses import replace
from io import StringIO
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from ruamel.yaml import YAML

from .model import MACHINE, USER, Area, ConceptMap, Group, MapError

logger = logging.getLogger(__name__)

TOP_KEYS = ("areas", "groups", "hubs", "unplaced", "retired", "placed_by")
# How a hub placed after the grouping got its group; written by zotwise, never needed for a hand edit.
PLACED_BY = ("papers", "meaning")
GROUP_KEYS = ("id", "name", "area", "description", "decided_by", "named_by", "pinned", "excluded", "merge_into")
_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_GROUP_ID = re.compile(r"^g-[a-z0-9][a-z0-9-]*$")
HEADER = """\
# The concept map: areas on top, groups in the middle, concept hubs as the leaves.
# Edit names, areas, descriptions, `pinned` (hubs always in a group) and `excluded` (hubs never put back).
# Renaming a group, moving it to another area or changing its description makes it yours (decided_by: user):
# zotwise leaves it alone.
# To fold one group into another, give it `merge_into: <group id>`. `hubs` and `unplaced` are zotwise's.
# Comments here are not kept: zotwise rewrites this file when it places hubs or names groups.
"""


def sidecar(path: Path) -> Path:
    return path.with_name(path.stem + ".written.json")


def _line(node: Any) -> str:
    """`line N` of a ruamel round-trip node, or '' when it carries none."""
    lc = getattr(node, "lc", None)
    return f"line {lc.line + 1}" if lc is not None and getattr(lc, "line", None) is not None else ""


def _where(path: Path, node: Any, key: Any = None) -> str:
    """`concept_map.yaml line N` for a node, or for one key of a mapping node."""
    if key is not None:
        lc = getattr(node, "lc", None)
        try:
            return f"{path.name} line {lc.key(key)[0] + 1}" if lc is not None else path.name
        except (KeyError, TypeError):
            pass
    line = _line(node)
    return f"{path.name} {line}" if line else path.name


def _strings(path: Path, node: Any, value: Any, what: str) -> Tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(x, str) and x.strip() for x in value):
        raise MapError(f"{_where(path, node)}: {what} must be a list of hub keys")
    return tuple(x.strip() for x in value)


def _text(path: Path, node: Any, key: str) -> str:
    value = node.get(key, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise MapError(f"{_where(path, node, key)}: {key} must be text")
    return " ".join(value.split())


def _areas(path: Path, node: Any) -> Tuple[Area, ...]:
    if not isinstance(node, list) or not node:
        raise MapError(f"{_where(path, node)}: areas must be a list of {{id, name}}")
    areas: List[Area] = []
    for row in node:
        if not isinstance(row, dict) or set(row) - {"id", "name"}:
            raise MapError(f"{_where(path, row)}: an area has exactly the keys id and name")
        aid, name = row.get("id"), row.get("name")
        if not isinstance(aid, str) or not _ID.match(aid):
            raise MapError(f"{_where(path, row, 'id')}: area id {aid!r} must be lower case letters, digits and -")
        if not isinstance(name, str) or not name.strip():
            raise MapError(f"{_where(path, row, 'name')}: area {aid} needs a name")
        if any(a.id == aid for a in areas):
            raise MapError(f"{_where(path, row, 'id')}: area id {aid} appears twice")
        areas.append(Area(aid, " ".join(name.split())))
    return tuple(areas)


def _group(path: Path, row: Any, areas: Tuple[Area, ...]) -> Group:
    if not isinstance(row, dict):
        raise MapError(f"{_where(path, row)}: a group must be a mapping")
    unknown = sorted(set(row) - set(GROUP_KEYS))
    if unknown:
        raise MapError(f"{_where(path, row, unknown[0])}: unknown key {unknown[0]!r} in a group; "
                       f"the keys are {', '.join(GROUP_KEYS)}")
    gid = row.get("id")
    if not isinstance(gid, str) or not _GROUP_ID.match(gid):
        raise MapError(f"{_where(path, row, 'id')}: group id {gid!r} must start with g- and use lower case "
                       "letters, digits and -")
    area = _text(path, row, "area")
    if area and not any(a.id == area for a in areas):
        raise MapError(f"{_where(path, row, 'area')}: group {gid}: area {area!r} is not one of "
                       f"{', '.join(a.id for a in areas)}")
    decided = row.get("decided_by", MACHINE)
    if decided not in (MACHINE, USER):
        raise MapError(f"{_where(path, row, 'decided_by')}: group {gid}: decided_by must be machine or user")
    pinned = _strings(path, row, row.get("pinned"), f"group {gid}: pinned")
    excluded = _strings(path, row, row.get("excluded"), f"group {gid}: excluded")
    both = sorted(set(pinned) & set(excluded))
    if both:
        raise MapError(f"{_where(path, row, 'pinned')}: group {gid}: {both[0]!r} is both pinned and excluded")
    return Group(gid, _text(path, row, "name"), area, _text(path, row, "description"), decided,
                 _text(path, row, "named_by"), pinned, excluded, _text(path, row, "merge_into"))


def parse(text: str, path: Path) -> ConceptMap:
    """The map from the file's text, every rule checked.

    Raises:
        MapError: On the first rule that fails, naming the file's line where it can.
    """
    try:
        data = YAML().load(text)
    except Exception as exc:  # ruamel raises several unrelated error types; the message must name the file
        first = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        mark = getattr(exc, "problem_mark", None)
        where = f" line {mark.line + 1}" if mark is not None else ""
        raise MapError(f"{path.name}{where} does not parse: {first}") from None
    if not isinstance(data, dict):
        raise MapError(f"{path.name}: the top level must be a mapping with {', '.join(TOP_KEYS)}")
    unknown = sorted(set(data) - set(TOP_KEYS))
    if unknown:
        raise MapError(f"{_where(path, data, unknown[0])}: unknown top-level key {unknown[0]!r}")
    areas = _areas(path, data.get("areas"))
    rows = data.get("groups") or []
    if not isinstance(rows, list):
        raise MapError(f"{_where(path, data, 'groups')}: groups must be a list")
    groups: List[Group] = []
    for row in rows:
        group = _group(path, row, areas)
        if any(g.id == group.id for g in groups):
            raise MapError(f"{_where(path, row, 'id')}: group id {group.id} appears twice")
        groups.append(group)
    ids = {g.id for g in groups}
    for row, g in zip(rows, groups):
        if g.merge_into and (g.merge_into not in ids or g.merge_into == g.id):
            raise MapError(f"{_where(path, row, 'merge_into')}: group {g.id}: merge_into {g.merge_into!r} "
                           "must name another group")
    hubs = data.get("hubs") or {}
    if not isinstance(hubs, dict):
        raise MapError(f"{_where(path, data, 'hubs')}: hubs must map a hub key to a list of group ids")
    placed: Dict[str, Tuple[str, ...]] = {}
    for key, value in hubs.items():
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise MapError(f"{_where(path, hubs, key)}: hub {key!r}: a list of group ids")
        missing = [v for v in value if v not in ids]
        if missing:
            raise MapError(f"{_where(path, hubs, key)}: hub {key!r}: no group {missing[0]!r}")
        placed[str(key)] = tuple(dict.fromkeys(value))
    retired = _strings(path, data, data.get("retired"), "retired")
    again = sorted(ids & set(retired))
    if again:
        raise MapError(f"{_where(path, data, 'retired')}: group id {again[0]} is retired and may not be used again")
    return ConceptMap(areas, tuple(groups), placed, _strings(path, data, data.get("unplaced"), "unplaced"), retired,
                      _placed_by(path, data, placed))


def _placed_by(path: Path, data: Any, placed: Mapping[str, Tuple[str, ...]]) -> Dict[str, str]:
    """`placed_by`, absent in a map written before it existed (then empty). An entry for a hub no longer placed is
    dropped: it says how a placement was made, and there is none."""
    node = data.get("placed_by") or {}
    if not isinstance(node, dict):
        raise MapError(f"{_where(path, data, 'placed_by')}: placed_by must map a hub key to papers or meaning")
    out: Dict[str, str] = {}
    for key, how in node.items():
        if how not in PLACED_BY:
            raise MapError(f"{_where(path, node, key)}: placed_by {key!r}: {how!r} is not one of "
                           f"{', '.join(PLACED_BY)}")
        if str(key) in placed:
            out[str(key)] = how
    return out


def _flip_edited(cmap: ConceptMap, written: Mapping[str, List[str]]) -> ConceptMap:
    """A machine group whose name, area or description differs from what zotwise last wrote was edited: it
    becomes the user's. An entry written before descriptions were kept has two values; its description counts as
    unchanged."""
    groups = []
    for g in cmap.groups:
        last = written.get(g.id)
        if g.decided_by == MACHINE and last is not None and _edited(g, last):
            logger.info("map: group %s was renamed, moved or redescribed by hand; it is now decided_by user", g.id)
            g = replace(g, decided_by=USER)
        groups.append(g)
    return replace(cmap, groups=tuple(groups))


def _edited(g: Group, last: List[str]) -> bool:
    if (g.name, g.area) != (last[0], last[1]):
        return True
    return len(last) > 2 and g.description != last[2]


def load(path: Path) -> Optional[ConceptMap]:
    """The map file, validated, hand edits applied (renamed, moved or redescribed groups become the user's, merges
    folded in); None when there is no file yet.

    Raises:
        MapError: On a bad edit, naming the line and the reason.
    """
    if not path.exists():
        return None
    cmap = parse(path.read_text(encoding="utf-8"), path)
    written: Dict[str, List[str]] = {}
    side = sidecar(path)
    if side.exists():
        try:
            loaded = json.loads(side.read_text(encoding="utf-8"))
            written = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            logger.warning("map: %s unreadable; hand renames are not detected this run", side.name)
    return apply_merges(_flip_edited(cmap, written))


def apply_merges(cmap: ConceptMap) -> ConceptMap:
    """Fold every group with `merge_into` into its target (following chains): its hubs and pins move there and
    come off the target's exclusions, its own exclusions go, and its id is retired."""
    target = {g.id: g.merge_into for g in cmap.groups if g.merge_into}
    if not target:
        return cmap

    def final(gid: str) -> str:
        seen = {gid}
        while gid in target:
            gid = target[gid]
            if gid in seen:
                raise MapError(f"merge_into forms a loop through group {gid}")
            seen.add(gid)
        return gid

    gone = set(target)
    members = cmap.members()
    pins: Dict[str, List[str]] = {}
    brought: Dict[str, Set[str]] = {}
    for g in cmap.groups:
        if g.id in gone:
            pins.setdefault(final(g.id), []).extend(g.pinned)
            # Everything the group shows (machine placement and pins) arrives in the target, so the target
            # stops excluding it: a hub both pinned and excluded would make the saved file refuse to load.
            brought.setdefault(final(g.id), set()).update(members[g.id])
    groups = [replace(g, pinned=tuple(dict.fromkeys([*g.pinned, *pins.get(g.id, [])])),
                      excluded=tuple(k for k in g.excluded if k not in brought.get(g.id, set())))
              for g in cmap.groups if g.id not in gone]
    hubs = {k: tuple(dict.fromkeys(final(i) for i in ids)) for k, ids in cmap.hubs.items()}
    return replace(cmap, groups=tuple(groups), hubs=hubs, retired=tuple(sorted({*cmap.retired, *gone})))


def dump(cmap: ConceptMap) -> str:
    """The file's text: fixed key order, groups in map order, hubs sorted, so equal maps give equal bytes."""
    def group(g: Group) -> Dict[str, Any]:
        row: Dict[str, Any] = {"id": g.id, "name": g.name, "area": g.area, "description": g.description,
                               "decided_by": g.decided_by}
        if g.named_by:
            row["named_by"] = g.named_by
        row["pinned"] = list(g.pinned)
        row["excluded"] = list(g.excluded)
        return row

    data: Dict[str, Any] = {"areas": [{"id": a.id, "name": a.name} for a in cmap.areas],
                            "groups": [group(g) for g in cmap.groups],
                            "hubs": {k: list(cmap.hubs[k]) for k in sorted(cmap.hubs) if cmap.hubs[k]},
                            "unplaced": sorted(cmap.unplaced),
                            "retired": sorted(cmap.retired)}
    placed_by = _kept_placed_by(cmap)
    # Only once a hub was placed after the grouping, so a map without such hubs keeps the bytes it had before.
    if placed_by:
        data["placed_by"] = placed_by
    yaml = YAML(typ="safe", pure=True)
    # Leaf lists (a hub's groups, pins) inline, as the index files are written; ruamel quotes what needs it.
    yaml.default_flow_style = None
    yaml.width = 100_000
    yaml.allow_unicode = True
    yaml.sort_base_mapping_type_on_output = False  # type: ignore[assignment]
    buf = StringIO()
    yaml.dump(data, buf)
    return HEADER + buf.getvalue()


def _kept_placed_by(cmap: ConceptMap) -> Dict[str, str]:
    return {k: cmap.placed_by[k] for k in sorted(cmap.placed_by) if cmap.hubs.get(k)}


def save(path: Path, cmap: ConceptMap) -> bool:
    """Write the map (and the sidecar of what was written for each machine group) when it changed; True if it did.
    The text is loaded back before it replaces the file, so a writer bug never leaves a file that fails to load.
    `merge_into` is a hand edit that `load` folds in; the file never stores it, so a map still carrying it is
    saved without it."""
    cmap = replace(cmap, groups=tuple(replace(g, merge_into="") if g.merge_into else g for g in cmap.groups))
    text = dump(cmap)
    if parse(text, path) != replace(cmap, hubs={k: v for k, v in cmap.hubs.items() if v},
                                    unplaced=tuple(sorted(cmap.unplaced)), retired=tuple(sorted(cmap.retired)),
                                    placed_by=_kept_placed_by(cmap)):
        raise MapError("internal: the map file written would not load back to the same map; nothing written")
    written = {g.id: [g.name, g.area, g.description] for g in cmap.groups if g.decided_by == MACHINE}
    side = sidecar(path)
    side_text = json.dumps(written, indent=1, sort_keys=True, ensure_ascii=False) + "\n"
    changed = not path.exists() or path.read_text(encoding="utf-8") != text
    path.parent.mkdir(parents=True, exist_ok=True)
    if changed:
        _atomic(path, text)
    if not side.exists() or side.read_text(encoding="utf-8") != side_text:
        _atomic(side, side_text)
    return changed


def _atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
