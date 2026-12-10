"""concepts_merges.yaml as a pass A input.

concepts.yaml stays a pure function of (JSONs, merges): merges are re-applied
on every rebuild, so they survive it, and deleting a merge line plus a
rebuild reverses it.
"""

import functools
import logging
from pathlib import Path
from typing import Callable, Dict, FrozenSet, List, Optional, Set, Tuple

from ruamel.yaml import YAML

from .concepts import BUCKETS, ConceptEntry, normalize
from .errors import RenderError

logger = logging.getLogger(__name__)

_EXTRA_KEYS = {"reason", "evidence", "decided_by", "confidence"}
_ABSORB_KEYS = {"absorb_into", "absorb"} | _EXTRA_KEYS
_BROADER_KEYS = {"broader", "narrower"} | _EXTRA_KEYS
_RELATE_KEYS = {"relate"} | _EXTRA_KEYS
VERBS = ("absorb_into", "broader", "relate")
LINK_LISTS = ("broader", "narrower", "related")


def load_merges(path: Path) -> List[dict]:
    """Read and validate the merges file; an absent file means no merges."""
    if not path.exists():
        return []
    try:
        rows = YAML(typ="safe", pure=True).load(path.read_text(encoding="utf-8")) or []
    except Exception as exc:  # ruamel raises several unrelated error types; the pass must name the file
        raise RenderError(f"{path.name} does not parse: {str(exc).splitlines()[0] if str(exc) else type(exc).__name__}") from None
    if not isinstance(rows, list):
        raise RenderError(f"{path.name}: top level must be a list")
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            raise RenderError(f"{path.name} entry {i}: not a mapping")
        why = entry_problem(row)
        if why:
            raise RenderError(f"{path.name} entry {i}: {why}")
    return rows


def entry_problem(row: dict) -> str:
    """Validation of one entry; '' when it passes. Pass A and the consolidate checks share it."""
    verbs = [v for v in VERBS if v in row]
    if len(verbs) != 1:
        return "needs exactly one of absorb_into / broader / relate"
    verb = verbs[0]
    allowed = {"absorb_into": _ABSORB_KEYS, "broader": _BROADER_KEYS, "relate": _RELATE_KEYS}[verb]
    unknown = set(row) - allowed
    if unknown:
        return f"unknown key(s) {sorted(unknown)}"
    if verb in ("absorb_into", "broader") and not (isinstance(row[verb], str) and row[verb].strip()):
        return f"{verb} must be one name"
    if verb == "broader" and "narrower" not in row:
        return "broader needs a narrower list of at least one name"
    names = {"absorb_into": row.get("absorb"), "broader": row.get("narrower"), "relate": row.get("relate")}[verb]
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        return "name list must be a list of strings"
    if verb == "relate" and len(names) < 2:
        return "relate needs at least two names"
    if verb == "broader" and not names:
        return "broader needs a narrower list of at least one name"
    return ""


def _find(entries: Dict[str, ConceptEntry], name: str, norm_of: Callable[[str], str] = normalize) -> str:
    """Return the entry key whose key, canonical or any raw spelling matches name, else ''.
    `norm_of` is normalize, memoized by apply_absorbs so no spelling is normalized twice (H11)."""
    norm = norm_of(name)
    if norm in entries:
        return norm
    for key, entry in entries.items():
        if norm == norm_of(entry.canonical) or norm in (norm_of(r) for r in entry.raws):
            return key
    return ""


def apply_absorbs(entries: Dict[str, ConceptEntry], merges: List[dict]) -> Dict[str, List[str]]:
    """Fold absorbed entries into their target, in file order. Mutates entries.

    Returns extra aliases per entry key: absorbed names that match no current
    concept still become aliases, so a later JSON using them resolves.

    Raises:
        RenderError: When one name is absorbed into two different targets.
    """
    extra: Dict[str, List[str]] = {}
    claimed: Dict[str, str] = {}
    norm_of = functools.lru_cache(maxsize=None)(normalize)
    for row in (m for m in merges if "absorb_into" in m):
        target_name = row["absorb_into"]
        for name in row["absorb"]:
            owner = claimed.setdefault(normalize(name), normalize(target_name))
            if owner != normalize(target_name):
                raise RenderError(f"concepts_merges.yaml: {name!r} absorbed into two targets")
        target_key = _find(entries, target_name, norm_of)
        if not target_key:
            # Pass 2 chose the name, so it becomes a concept even if no paper spells it that way.
            target_key = normalize(target_name)
            entries[target_key] = ConceptEntry(key=target_key, canonical=target_name)
            logger.info("merge: absorb_into %r matches no concept, created", target_name)
        target = entries[target_key]
        target.canonical = target_name
        for name in row["absorb"]:
            key = _find(entries, name, norm_of)
            if not key:
                logger.warning("merge: %r matches no concept in this corpus, kept as alias only", name)
                extra.setdefault(target_key, []).append(name)
                continue
            if key == target_key:
                continue
            source = entries.pop(key)
            target.raws += [r for r in source.raws if r not in target.raws]
            target.kinds = sorted(set(target.kinds) | set(source.kinds), key=BUCKETS.index)
            target.stems = sorted(set(target.stems) | set(source.stems))
            extra.setdefault(target_key, []).extend(extra.pop(key, []))
            if name not in target.raws:
                extra[target_key].append(name)
    for key in [k for k, e in entries.items() if not e.stems]:
        logger.warning("merge: target %r has no contributing paper", entries[key].canonical)
    return extra


def related_pairs(merges: List[dict]) -> Set[FrozenSet[str]]:
    """Normalized name pairs that pass 2 decided not to merge."""
    pairs: Set[FrozenSet[str]] = set()
    for row in (m for m in merges if "relate" in m):
        names = [normalize(n) for n in row["relate"]]
        pairs |= {frozenset((a, b)) for i, a in enumerate(names) for b in names[i + 1:]}
    return pairs


def is_suppressed(left: ConceptEntry, right: ConceptEntry, pairs: Set[FrozenSet[str]]) -> bool:
    """True when any spelling of left and any spelling of right form a relate pair."""
    def spellings(e: ConceptEntry) -> Tuple[str, ...]:
        return tuple({e.key, normalize(e.canonical), *(normalize(r) for r in e.raws)})
    return any(frozenset((a, b)) in pairs for a in spellings(left) for b in spellings(right))


def spelling_lookup(entries: Dict[str, ConceptEntry], extra: Dict[str, List[str]]) -> Dict[str, str]:
    """Every normalized spelling of every entry (key, canonical, raw spellings, aliases absorbed without a
    match) to its entry key, after the absorbs: so an absorbed name resolves to its target."""
    lookup: Dict[str, str] = {}
    for key, entry in entries.items():
        for name in (key, entry.canonical, *entry.raws, *extra.get(key, [])):
            lookup.setdefault(normalize(name), key)
    return lookup


def find_cycle(edges: Set[Tuple[str, str]]) -> Optional[List[str]]:
    """A cycle in narrower -> broader edges, as the keys along it, or None."""
    up: Dict[str, List[str]] = {}
    for low, high in sorted(edges):
        up.setdefault(low, []).append(high)
    state: Dict[str, int] = {}          # 1 on the current path, 2 done

    def visit(node: str, path: List[str]) -> Optional[List[str]]:
        state[node] = 1
        for nxt in up.get(node, []):
            if state.get(nxt) == 1:
                return path[path.index(nxt):] + [nxt] if nxt in path else [node, nxt]
            if nxt not in state:
                found = visit(nxt, path + [nxt])
                if found:
                    return found
        state[node] = 2
        return None

    for start in sorted(up):
        if start not in state:
            found = visit(start, [start])
            if found:
                return found
    return None


def apply_links(entries: Dict[str, ConceptEntry], extra: Dict[str, List[str]],
                merges: List[dict]) -> Dict[str, Dict[str, List[str]]]:
    """`broader` (after every absorb) and `relate`: per entry key, its `broader`, `narrower` and
    `related` canonical names, sorted. Names resolve through any spelling, absorbed names to their target;
    a name matching no entry is logged and skipped.

    Raises:
        RenderError: When the broader relations form a cycle (a name broader than itself included).
    """
    lookup = spelling_lookup(entries, extra)

    def resolve(name: str) -> str:
        key = lookup.get(normalize(name), "")
        if not key:
            logger.warning("merge: %r matches no concept in this corpus, link skipped", name)
        return key

    links: Dict[str, Dict[str, Set[str]]] = {}

    def add(key: str, kind: str, other: str) -> None:
        links.setdefault(key, {k: set() for k in LINK_LISTS})[kind].add(entries[other].canonical)

    edges: Set[Tuple[str, str]] = set()
    for row in (m for m in merges if "broader" in m):
        high = resolve(row["broader"])
        for name in row["narrower"]:
            low = resolve(name)
            if high and low:
                edges.add((low, high))
    cycle = find_cycle(edges)
    if cycle:
        names = " -> ".join(entries[k].canonical for k in cycle)
        raise RenderError(f"concepts_merges.yaml: broader relations form a cycle: {names}")
    for low, high in edges:
        add(low, "broader", high)
        add(high, "narrower", low)
    for row in (m for m in merges if "relate" in m):
        keys = list(dict.fromkeys(k for k in (resolve(n) for n in row["relate"]) if k))
        for a in keys:
            for b in keys:
                if a != b:
                    add(a, "related", b)
    return {key: {kind: sorted(names, key=lambda s: (s.casefold(), s)) for kind, names in lists.items()}
            for key, lists in links.items()}
