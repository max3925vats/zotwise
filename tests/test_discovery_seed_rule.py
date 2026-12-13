"""Which library items may seed citation and s2_similar: journal articles in the library, with a DOI, not
Reference papers."""

from datetime import date

import pytest

from zotwise.discovery.recent_seeds import IS_REFERENCE, NO_DOI, NOT_JOURNAL, pick_recent, recent_seeds, \
    seed_skip
from zotwise.discovery.reference import REFERENCE
from zotwise.discovery.note import footer_lines

TODAY = date(2026, 12, 13)


def _item(key, kind="journalArticle", doi=None, **extra):
    return {"item_key": key, "item_type": kind, "doi": doi if doi is not None else f"10.5/{key.lower()}",
            "title": f"Paper {key}", "date_added": "2026-12-01T00:00:00Z", **extra}


@pytest.mark.parametrize("kind", ["book", "bookSection", "thesis", "preprint", "conferencePaper", "report",
                                  "webpage", None])
def test_anything_but_a_journal_article_never_seeds(kind):
    assert seed_skip(_item("A", kind)) == NOT_JOURNAL
    assert recent_seeds([_item("A", kind)], TODAY) == []


def test_a_reference_item_seeds_only_when_allowed():
    ref = _item("R", **{REFERENCE: True})
    assert seed_skip(ref) == IS_REFERENCE
    assert seed_skip(ref, allow_reference=True) is None
    assert recent_seeds([ref], TODAY) == []


def test_no_doi_and_a_good_one():
    assert seed_skip(_item("N", doi="")) == NO_DOI
    assert seed_skip(_item("J")) is None


def test_a_removed_item_is_simply_not_in_the_inventory():
    # The inventory is the library: an item gone from Zotero is not passed, so it cannot seed.
    assert [s.doi for s in recent_seeds([_item("J")], TODAY)] == ["10.5/j"]
    assert recent_seeds([], TODAY) == []


def test_pick_counts_recent_non_journal_additions():
    items = [_item("J"), _item("B", "book"), _item("C", "conferencePaper"), _item("T", "thesis", doi=""),
             _item("R", "book", **{REFERENCE: True}), {**_item("O", "book"), "date_added": "2020-01-01"}]
    pick = pick_recent(items, TODAY)
    assert [s.doi for s in pick.seeds] == ["10.5/j"]
    assert pick.not_journal == 2       # no DOI, Reference and old additions are not counted


def test_the_note_footer_says_how_many_were_skipped():
    lines = footer_lines({"citation": {"seeds": 41, "not_journal": 3}}, 0, 0)
    assert "Seeds: 41 (3 not journal articles skipped)." in lines
    assert "Seeds: 5." in footer_lines({"citation": {"seeds": 5, "not_journal": 0}}, 0, 0)
