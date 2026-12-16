"""`--collection` and `scope_collections`: names to the set of collections they cover.

Names resolve against the inventory's collection tree. A collection covers itself and every
sub-collection. A bare name shared by two collections stops the run with both full paths; a path such
as `Chromatography/Multimodal` (its trailing components, up to the full path from the root) picks one.
An unknown name stops the run with the closest names. Pure functions; nothing is read or written here.
"""

import difflib
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

SEP = "/"


class CollectionError(ValueError):
    """A name matches no collection, or more than one."""


def _paths(tree: Dict[str, Dict[str, Any]]) -> Dict[str, Tuple[str, ...]]:
    """Collection key -> its names from the root down. A cycle (never in Zotero) stops at the repeat."""
    out: Dict[str, Tuple[str, ...]] = {}
    for key in tree:
        names: List[str] = []
        seen: Set[str] = set()
        k: Optional[str] = key
        while k in tree and k not in seen:
            seen.add(k)
            names.append(tree[k]["name"])
            k = tree[k].get("parent_key")
        out[key] = tuple(reversed(names))
    return out


def _children(tree: Dict[str, Dict[str, Any]]) -> Dict[str, List[str]]:
    kids: Dict[str, List[str]] = {}
    for key, col in tree.items():
        if col.get("parent_key"):
            kids.setdefault(col["parent_key"], []).append(key)
    return kids


def _subtree(key: str, kids: Dict[str, List[str]]) -> Set[str]:
    out, todo = set(), [key]
    while todo:
        k = todo.pop()
        if k not in out:
            out.add(k)
            todo += kids.get(k, [])
    return out


def _joined(path: str) -> str:
    """A path with the spaces around each separator dropped, for comparing."""
    return SEP.join(part.strip() for part in path.split(SEP))


def resolve(names: Sequence[str], collections: List[Dict[str, Any]]) -> Set[str]:
    """Every collection key the names cover, sub-collections included.

    Raises:
        CollectionError: For the first name that is ambiguous or unknown, saying which paths or matches.
    """
    tree = {c["key"]: c for c in collections}
    paths = _paths(tree)
    kids = _children(tree)
    keys: Set[str] = set()
    for name in names:
        # A collection's own name may hold the separator ("UF/DF"), so the whole name is tried as a bare name and
        # as a path, which a parent's name joined to it on the separator can be. When both match, they are
        # different collections with the same spelling, and the run stops rather than choose one silently.
        bare = [k for k, p in paths.items() if p[-1].strip() == name.strip()]
        wanted = _joined(name.strip().strip(SEP))
        as_path = [k for k, p in paths.items() if any(_joined(SEP.join(p[i:])) == wanted for i in range(len(p)))]
        hits = sorted(set(bare) | set(as_path) if bare and SEP in name else (bare or as_path),
                      key=lambda k: paths[k])
        if len(hits) > 1:
            shown = "; ".join(SEP.join(paths[k]) for k in hits)
            raise CollectionError(f"collection {name!r} is ambiguous, it names {len(hits)} collections: {shown}. "
                                  "Give the path, for example the parent and the name joined by '/'")
        if not hits:
            full = sorted({SEP.join(p) for p in paths.values()} | {p[-1] for p in paths.values()})
            close = difflib.get_close_matches(name.strip(), full, n=5, cutoff=0.5)
            hint = f"; close matches: {', '.join(close)}" if close else "; no close match"
            raise CollectionError(f"no collection named {name!r}{hint}")
        keys |= _subtree(hits[0], kids)
    return keys


def in_scope(item: Dict[str, Any], keys: Set[str]) -> bool:
    return any(c in keys for c in item.get("collections") or [])
