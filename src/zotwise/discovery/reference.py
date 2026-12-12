"""Reference collections: library papers kept for learning, which discovery ignores.

`discovery_reference_collections` names Zotero collections, resolved like `scope_collections` (a collection
covers its sub-collections; an unknown or ambiguous name stops with the closest names). A library item in any of
them is a Reference paper, whatever other collections it is also in. Ingest, the vault and ask are unchanged.

Discovery flags each Reference item (`REFERENCE` true) when it loads the inventory. A flagged item still counts as
in the library, so it is never suggested; every use of the library as a signal of interest reads `learning()`
instead: seeds (citation, s2_similar, s2_recs), the library vectors behind the cold score and the bar, the
extraction profiles, `library_cites`, the triage examples and the hubs they bring, the topic feed's library topics,
and the `zotero_save` labels.
"""

import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence, Set, Tuple

from ..ingest.collections import CollectionError, in_scope, resolve

REFERENCE = "reference"           # the flag on an inventory item dict

__all__ = ["CollectionError", "REFERENCE", "counts", "empty_collections", "flag", "from_inventory", "learning",
           "reference_keys", "reference_line", "snapshot_reference_keys"]


def reference_keys(names: Sequence[str], collections: List[Dict[str, Any]],
                   items: Iterable[Dict[str, Any]]) -> Set[str]:
    """Item keys of the library items in the named collections (sub-collections included).

    Raises:
        CollectionError: a name is unknown or ambiguous.
    """
    if not names:
        return set()
    keys = resolve(names, collections)
    return {str(i["item_key"]) for i in items if i.get("item_key") and in_scope(i, keys)}


def flag(items: Sequence[Dict[str, Any]], keys: Set[str]) -> List[Dict[str, Any]]:
    """Copies of the items, each Reference one flagged; the items themselves are not changed."""
    return [{**i, REFERENCE: True} if i.get("item_key") in keys else i for i in items]


def from_inventory(names: Sequence[str], inventory: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The inventory's items with the Reference ones flagged.

    Raises:
        CollectionError: a name is unknown or ambiguous.
    """
    items = list(inventory.get("items") or [])
    return flag(items, reference_keys(names, list(inventory.get("collections") or []), items))


def learning(items: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The library as discovery learns from it: every item but the Reference ones."""
    return [i for i in items if not i.get(REFERENCE)]


def snapshot_reference_keys(names: Sequence[str], path: Path) -> Set[str]:
    """Reference item keys from an inventory.json; empty when it cannot be read (the caller reports that)."""
    if not names:
        return set()
    try:
        inventory = json.loads(path.read_text(encoding="utf-8"))
        items = list(inventory.get("items") or [])
        return reference_keys(names, list(inventory.get("collections") or []), items)
    except (OSError, ValueError, KeyError, CollectionError):
        return set()


def empty_collections(names: Sequence[str], collections: List[Dict[str, Any]],
                      items: Sequence[Dict[str, Any]]) -> List[str]:
    """The listed names whose collections (sub-collections included) hold no item.

    Raises:
        CollectionError: a name is unknown or ambiguous.
    """
    return [n for n in names if not reference_keys([n], collections, items)]


def counts(items: Sequence[Dict[str, Any]]) -> Tuple[int, int]:
    """(Reference papers, all library papers)."""
    return sum(1 for i in items if i.get(REFERENCE)), len(items)


def reference_line(cfg: Any, items: Sequence[Dict[str, Any]]) -> str:
    """The status line: the setting and how many library papers it covers."""
    names = tuple(getattr(cfg, "discovery_reference_collections", ()) or ())
    if not names:
        return "Reference collections: none (discovery_reference_collections is empty)"
    n, total = counts(items)
    return f"Reference collections: {', '.join(names)}: {n:,} of {total:,} library papers, ignored by discovery"
