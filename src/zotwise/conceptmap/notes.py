"""The map's index notes as text: the start note, one note per area, one per group, and the line each hub note
carries. Pure functions of the map and the corpus inputs; no file access, no model."""

from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Dict, List, Optional, Sequence, Set, Tuple

from ..render.concepts import UNSAFE_CHARS
from ..render.identity import fold
from ..render.md import esc
from .grouping import place_sparse
from .inputs import MapInputs
from .model import ConceptMap, Group

START = "Map"
START_ID = "map"
EDIT_LINE = ("To change the map, edit `data/concept_map.yaml`: rename a group or move it to another area, fold one "
             "group into another with `merge_into`, `pinned` a hub into a group or `excluded` it from one. Then run "
             "`zotwise all`, or wait for the weekly run.")
RELATED_MAX = 5


@dataclass(frozen=True)
class MapNote:
    note_id: str        # map, area/<id> or group/<id>: what finds the note again after a rename
    stem: str           # the filename without .md
    title: str
    block: str          # the machine block's content


@dataclass
class MapView:
    """Everything the notes show, worked out once."""

    cmap: ConceptMap
    inputs: MapInputs
    map_dir: PurePosixPath
    members: Dict[str, List[str]] = field(default_factory=dict)      # group id -> main hubs shown
    sparse: Dict[str, List[str]] = field(default_factory=dict)       # group id -> sparse hubs placed there
    stems: Dict[str, str] = field(default_factory=dict)              # note id -> filename stem
    unplaced: List[str] = field(default_factory=list)


def _safe(name: str) -> str:
    text = "".join("-" if c in UNSAFE_CHARS else c for c in name).strip(" .")
    return text or "Untitled"


def group_title(g: Group, inputs: MapInputs, members: Sequence[str]) -> str:
    if g.name:
        return g.name
    top = sorted((inputs.hubs[k] for k in members if k in inputs.hubs), key=lambda h: (-h.papers, h.key))
    return f"Unnamed group ({top[0].canonical})" if top else f"Unnamed group ({g.id})"


def view(cmap: ConceptMap, inputs: MapInputs, map_dir: PurePosixPath) -> MapView:
    """The rendered map: members limited to hubs the corpus still has, sparse hubs placed, filenames unique.
    A pinned hub stays a member while the corpus has it, however few papers it has."""
    main = set(inputs.main_keys())
    pinned = {g.id: set(g.pinned) for g in cmap.groups}
    v = MapView(cmap, inputs, map_dir)
    v.members = {gid: [k for k in keys if k in main or (k in pinned.get(gid, set()) and k in inputs.hubs)]
                 for gid, keys in cmap.members().items()}
    v.sparse = place_sparse(inputs, v.members)
    placed = {k for keys in v.members.values() for k in keys}
    v.unplaced = sorted(main - placed, key=lambda k: (-inputs.hubs[k].papers, k))
    taken: Set[str] = {fold(START)}

    def claim(note_id: str, title: str) -> None:
        stem, n = _safe(title), 2
        while fold(stem) in taken:
            stem, n = f"{_safe(title)} ({n})", n + 1
        taken.add(fold(stem))
        v.stems[note_id] = stem

    v.stems[START_ID] = START
    for a in cmap.areas:
        claim(f"area/{a.id}", a.name)
    for g in cmap.groups:
        claim(f"group/{g.id}", group_title(g, inputs, v.members[g.id]))
    return v


def _label(text: str) -> str:
    """A wikilink label: not escaped (Obsidian shows a backslash there), but without the characters that would end
    the link early."""
    return " ".join(text.replace("|", "/").replace("[", "(").replace("]", ")").split())


def _link(v: MapView, note_id: str, label: str) -> str:
    return f"[[{v.map_dir.as_posix()}/{v.stems[note_id]}|{_label(label)}]]"


def hub_link(inputs: MapInputs, key: str) -> str:
    h = inputs.hubs[key]
    target = h.hub_path[:-3] if h.hub_path.endswith(".md") else h.hub_path
    return f"[[{target}|{_label(h.canonical)}]]" if target else esc(h.canonical)


def _papers(v: MapView, keys: Sequence[str]) -> int:
    seen: Set[str] = set()
    for k in keys:
        seen |= v.inputs.papers_of.get(k, frozenset())
    return len(seen)


def _counts(v: MapView, gid: str) -> str:
    keys = v.members[gid]
    return f"{len(keys)} hubs, {_papers(v, keys)} papers"


def groups_in(v: MapView, area_id: str) -> List[Group]:
    """An area's groups in map order; a group with no area yet sits under Other."""
    known = {a.id for a in v.cmap.areas}
    fallback = "other" if "other" in known else (v.cmap.areas[-1].id if v.cmap.areas else "")
    return [g for g in v.cmap.groups if (g.area if g.area in known else fallback) == area_id]


def start_note(v: MapView) -> MapNote:
    lines = ["# Concept map", ""]
    all_keys = sorted({k for keys in v.members.values() for k in keys})
    lines.append(f"{len(v.cmap.groups)} groups in {len(v.cmap.areas)} areas; {len(all_keys)} hubs placed, "
                 f"covering {_papers(v, all_keys)} papers.")
    for a in v.cmap.areas:
        groups = groups_in(v, a.id)
        if not groups:
            continue
        lines += ["", f"## {_link(v, f'area/{a.id}', a.name)}", ""]
        for g in groups:
            lines.append(f"- {_link(v, f'group/{g.id}', v.stems[f'group/{g.id}'])}: {_counts(v, g.id)}")
    lines += ["", f"## New and unplaced hubs ({len(v.unplaced)})", ""]
    if v.unplaced:
        lines += [f"- {hub_link(v.inputs, k)} ({v.inputs.hubs[k].papers} papers)" for k in v.unplaced]
        lines += ["", "File these with `pinned` on a group in `data/concept_map.yaml`."]
    else:
        lines.append("None: every hub with enough papers sits in a group.")
    lines += ["", EDIT_LINE]
    return MapNote(START_ID, START, "Concept map", "\n".join(lines))


def area_note(v: MapView, area_id: str) -> MapNote:
    area = v.cmap.area(area_id)
    assert area is not None
    groups = groups_in(v, area_id)
    lines = [f"# {esc(area.name)}", "", f"Part of the {_link(v, START_ID, 'Concept map')}. "
             f"{len(groups)} groups."]
    for g in groups:
        lines += ["", f"## {_link(v, f'group/{g.id}', v.stems[f'group/{g.id}'])}", ""]
        if g.description:
            lines += [esc(g.description), ""]
        lines.append(_counts(v, g.id) + ".")
    if not groups:
        lines += ["", "No groups in this area yet."]
    return MapNote(f"area/{area_id}", v.stems[f"area/{area_id}"], area.name, "\n".join(lines))


def related_groups(v: MapView, gid: str) -> List[Tuple[str, int]]:
    """The groups sharing most papers with `gid`, at most RELATED_MAX, most shared first, then map order."""
    mine = set().union(*(v.inputs.papers_of.get(k, frozenset()) for k in v.members[gid])) if v.members[gid] else set()
    out = []
    for i, g in enumerate(v.cmap.groups):
        if g.id == gid or not mine:
            continue
        theirs = set().union(*(v.inputs.papers_of.get(k, frozenset()) for k in v.members[g.id])) \
            if v.members[g.id] else set()
        n = len(mine & theirs)
        if n:
            out.append((n, i, g.id))
    out.sort(key=lambda t: (-t[0], t[1]))
    return [(g, n) for n, _, g in out[:RELATED_MAX]]


def group_note(v: MapView, g: Group) -> MapNote:
    note_id = f"group/{g.id}"
    title = v.stems[note_id]
    known = {a.id for a in v.cmap.areas}
    area_id = g.area if g.area in known else ("other" if "other" in known else "")
    area = v.cmap.area(area_id)
    inputs = v.inputs
    keys = sorted(v.members[g.id], key=lambda k: (-inputs.hubs[k].papers, k))
    head = f"Area: {_link(v, f'area/{area_id}', area.name)}" if area else "Area: none yet"
    lines = [f"# {esc(title)}", "", f"{head} · {_counts(v, g.id)} · {_link(v, START_ID, 'Concept map')}"]
    if g.description:
        lines += ["", esc(g.description)]
    elif not g.name:
        lines += ["", "Not named yet: `zotwise map name` names it."]
    lines += ["", f"## Hubs ({len(keys)})", ""]
    for k in keys:
        sentence = inputs.first_sentence.get(k, "")
        lines.append(f"- {hub_link(inputs, k)} ({inputs.hubs[k].papers} papers)" + (f": {esc(sentence)}" if sentence
                                                                                     else ""))
    if not keys:
        lines.append("No hubs.")
    sparse = sorted(v.sparse.get(g.id, []), key=lambda k: (-inputs.hubs[k].papers, k))
    if sparse:
        lines += ["", f"> [!note]- Smaller hubs ({len(sparse)})"]
        lines += [f"> - {hub_link(inputs, k)} ({inputs.hubs[k].papers})" for k in sparse]
    related = related_groups(v, g.id)
    if related:
        lines += ["", "## Related groups", ""]
        lines += [f"- {_link(v, f'group/{o}', v.stems[f'group/{o}'])} ({n} shared papers)" for o, n in related]
    return MapNote(note_id, title, title, "\n".join(lines))


def all_notes(v: MapView) -> List[MapNote]:
    return [start_note(v), *(area_note(v, a.id) for a in v.cmap.areas), *(group_note(v, g) for g in v.cmap.groups)]


def hub_map_lines(v: Optional[MapView]) -> Dict[str, str]:
    """Concept key -> the `Map:` line its hub note shows, one link pair per group it sits in (main and sparse)."""
    if v is None:
        return {}
    out: Dict[str, List[str]] = {}
    known = {a.id for a in v.cmap.areas}
    for g in v.cmap.groups:
        area_id = g.area if g.area in known else ("other" if "other" in known else "")
        area = v.cmap.area(area_id)
        trail = (f"{_link(v, f'area/{area_id}', area.name)} › " if area else "") + \
            _link(v, f"group/{g.id}", v.stems[f"group/{g.id}"])
        for k in [*v.members[g.id], *v.sparse.get(g.id, [])]:
            out.setdefault(k, []).append(trail)
    return {k: "**Map:** " + "; ".join(trails) for k, trails in out.items()}
