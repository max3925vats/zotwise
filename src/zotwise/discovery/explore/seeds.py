"""The seeds of an explore run: the papers of a Zotero collection (its sub-collections included) or the library
additions of the last N days.

Each item goes through the same seed rule as the weekly feeds (`recent_seeds.seed_skip`): a journal article, in
the current inventory, not a Reference paper, with a DOI. Naming a collection that lies inside a Reference
collection lifts the Reference part on purpose (the run says so); the other parts still apply. Items that cannot
seed are kept with the reason, for the estimate and the run's record. Two items with one DOI seed once.
"""

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ...ingest.collections import SEP, _paths, in_scope, resolve
from ..recent_seeds import _day, seed_skip
from ..reference import REFERENCE
from ..store import normalize_doi

COLLECTION, RECENT = "collection", "recent"


@dataclass(frozen=True)
class ExploreSeed:
    doi: str                          # "" for an item without one
    title: str
    item_key: str
    collections: Tuple[str, ...]      # full paths, as Zotero shows them
    reference: bool
    skipped: Optional[str] = None     # why it cannot seed; None for a seed


@dataclass(frozen=True)
class SeedSet:
    target: str                       # "collection:<name>" or "recent:<days>"
    seeds: List[ExploreSeed]
    skipped: List[ExploreSeed]
    reference_named: bool             # the named collection lies inside a Reference collection

    @property
    def target_words(self) -> str:
        kind, _, value = self.target.partition(":")
        return f"collection {value}" if kind == COLLECTION else f"library additions of the last {value} days"


def _names(item: Dict[str, Any], paths: Dict[str, Tuple[str, ...]]) -> Tuple[str, ...]:
    return tuple(sorted(SEP.join(paths[k]) for k in item.get("collections") or [] if k in paths))


def _pick(items: Sequence[Dict[str, Any]], paths: Dict[str, Tuple[str, ...]], target: str,
          allow_reference: bool, reference_named: bool) -> SeedSet:
    seeds: List[ExploreSeed] = []
    skipped: List[ExploreSeed] = []
    seen: Set[str] = set()
    for item in items:
        doi = normalize_doi(item.get("doi")) or ""
        title = str(item.get("title") or "").strip()
        why = seed_skip(item, allow_reference=allow_reference)
        entry = ExploreSeed(doi, title, str(item.get("item_key") or ""), _names(item, paths),
                            bool(item.get(REFERENCE)), why)
        if why is None and doi in seen:
            continue                  # the same paper twice in the library seeds once
        if why is None:
            seen.add(doi)
            seeds.append(entry)
        else:
            skipped.append(entry)
    return SeedSet(target, seeds, skipped, reference_named)


def from_collection(items: Sequence[Dict[str, Any]], collections: List[Dict[str, Any]], name: str,
                    reference_names: Sequence[str]) -> SeedSet:
    """The items of the named collection and its sub-collections.

    Raises:
        CollectionError: the name is unknown or ambiguous.
    """
    keys = resolve([name], collections)
    reference_keys = resolve(list(reference_names), collections) if reference_names else set()
    named_reference = bool(keys) and keys <= reference_keys
    paths = _paths({c["key"]: c for c in collections})
    members = [i for i in items if in_scope(i, keys)]
    return _pick(members, paths, f"{COLLECTION}:{name}", named_reference, named_reference)


def from_recent(items: Sequence[Dict[str, Any]], collections: List[Dict[str, Any]], days: int,
                today: date) -> SeedSet:
    """The items added to Zotero in the last `days` days, newest first."""
    since = today - timedelta(days=days)
    recent = [i for i in items if (_day(i.get("date_added")) or date.min) >= since]
    recent.sort(key=lambda i: str(i.get("date_added") or ""), reverse=True)
    paths = _paths({c["key"]: c for c in collections})
    return _pick(recent, paths, f"{RECENT}:{days}", False, False)


def skip_counts(seed_set: SeedSet) -> Dict[str, int]:
    """Skipped items by reason."""
    out: Dict[str, int] = {}
    for s in seed_set.skipped:
        out[str(s.skipped)] = out.get(str(s.skipped), 0) + 1
    return out


__all__ = ["COLLECTION", "ExploreSeed", "RECENT", "SeedSet", "from_collection", "from_recent", "skip_counts"]
