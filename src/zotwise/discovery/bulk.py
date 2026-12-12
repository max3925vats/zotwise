"""Bulk imports: days on which many papers came into the library outside the Reference collections.

A large import of papers kept for learning (a reading list, a course) pulls discovery's seeds, bar and examples
toward that topic. When more than `discovery_bulk_import_warn` items were added on one day outside the Reference
collections, the weekly note's footer and the run log say so, one line per day, naming the collection most of
that day's items went into, so the user can move them to Reference if they are for learning only.

The days looked at are the seed window (the last SEED_DAYS days), not the run's own window: a weekly window is a
few days long, and an import keeps shaping the seeds for as long as it stays in the seed window.
"""

import json
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Sequence

from .recent_seeds import SEED_DAYS
from .reference import learning

__all__ = ["bulk_import_lines", "collection_names", "snapshot_collection_names"]


def collection_names(collections: Iterable[Mapping[str, Any]]) -> Dict[str, str]:
    """Collection key to name, from the inventory's collection list."""
    return {str(c["key"]): str(c.get("name") or c["key"]) for c in collections if c.get("key")}


def snapshot_collection_names(path: Path) -> Dict[str, str]:
    """Collection names from an inventory.json; empty when it cannot be read (lines then name no collection)."""
    try:
        inventory = json.loads(path.read_text(encoding="utf-8"))
        return collection_names(inventory.get("collections") or [])
    except (OSError, ValueError, AttributeError):
        return {}


def bulk_import_lines(items: Sequence[Dict[str, Any]], names: Mapping[str, str], today: date,
                      threshold: int) -> List[str]:
    """One line per day in the seed window with more than `threshold` items added outside the Reference
    collections, oldest day first; none when the threshold is 0 (the warning is off)."""
    if threshold <= 0:
        return []
    first = today - timedelta(days=SEED_DAYS)
    by_day: Dict[str, List[Dict[str, Any]]] = {}
    for item in learning(items):
        added = str(item.get("date_added") or "")[:10]
        try:
            day = date.fromisoformat(added)
        except ValueError:
            continue
        if first <= day <= today:
            by_day.setdefault(added, []).append(item)
    lines = []
    for day_text in sorted(by_day):
        day_items = by_day[day_text]
        if len(day_items) <= threshold:
            continue
        lines.append(_line(len(day_items), day_text, _top_collection(day_items, names)))
    return lines


def _top_collection(items: Sequence[Dict[str, Any]], names: Mapping[str, str]) -> str:
    """The name of the collection most of the items are in; empty when none is in a collection."""
    tally = Counter(str(key) for item in items for key in (item.get("collections") or []))
    if not tally:
        return ""
    key, _ = tally.most_common(1)[0]
    return names.get(key, key)


def _line(count: int, day: str, collection: str) -> str:
    where = f', mostly in "{collection}"' if collection else ""
    return (f"{count:,} papers were added on {day} outside your Reference collections{where}. "
            "If they're for learning only, move them to Reference.")
