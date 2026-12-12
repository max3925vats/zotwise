"""Bulk-import warning: a day with many papers added outside the Reference collections."""

from datetime import date
from typing import Any, Dict, List

from zotwise.discovery.bulk import bulk_import_lines, collection_names
from zotwise.discovery.note import footer_lines
from zotwise.discovery.reference import REFERENCE

TODAY = date(2026, 12, 12)
NAMES = collection_names([{"key": "DEEP", "name": "Deep Dive Recommendations"}, {"key": "WORK", "name": "Work"}])


def _items(n: int, day: str, collection: str = "DEEP", reference: bool = False) -> List[Dict[str, Any]]:
    return [{"item_key": f"{day}-{collection}-{i}", "date_added": f"{day}T10:00:00Z", "collections": [collection],
             **({REFERENCE: True} if reference else {})} for i in range(n)]


def test_a_day_over_the_threshold_gets_one_line_naming_the_top_collection() -> None:
    items = _items(51, "2026-10-27") + _items(3, "2026-10-27", "WORK")
    assert bulk_import_lines(items, NAMES, TODAY, 50) == [
        '54 papers were added on 2026-10-27 outside your Reference collections, mostly in '
        '"Deep Dive Recommendations". If they\'re for learning only, move them to Reference.']


def test_a_day_at_the_threshold_says_nothing() -> None:
    assert bulk_import_lines(_items(50, "2026-10-27"), NAMES, TODAY, 50) == []


def test_reference_items_do_not_count() -> None:
    items = _items(40, "2026-10-27") + _items(40, "2026-10-27", reference=True)
    assert bulk_import_lines(items, NAMES, TODAY, 50) == []


def test_zero_turns_the_warning_off() -> None:
    assert bulk_import_lines(_items(500, "2026-10-27"), NAMES, TODAY, 0) == []


def test_days_outside_the_seed_window_are_not_looked_at() -> None:
    assert bulk_import_lines(_items(60, "2026-01-05"), NAMES, TODAY, 50) == []


def test_large_counts_use_a_thousands_separator_and_days_run_oldest_first() -> None:
    lines = bulk_import_lines(_items(1200, "2026-11-02", "WORK") + _items(60, "2026-10-27"), NAMES, TODAY, 50)
    assert [line[:40] for line in lines] == ["60 papers were added on 2026-10-27 outsi",
                                             "1,200 papers were added on 2026-11-02 ou"]


def test_the_footer_carries_the_lines() -> None:
    counts = {"window": ["2026-12-05", "2026-12-12"], "bulk_imports": ["A line."]}
    assert "A line." in footer_lines(counts, 0, 0)
    assert not any("Reference" in line for line in footer_lines({"window": ["a", "b"]}, 0, 0))
