"""A listing in a backlog or backfill note never makes a paper an unsaved negative: thousands are listed at once."""

from datetime import timedelta

import pytest

from zotwise.discovery.labels import sync_labels
from zotwise.discovery.reference import REFERENCE

from sunday_fakes import NOW, add, config, item, labels, show, store

BULK = pytest.mark.parametrize("section", ["backlog", "backfill"])
UNSAVED = ("neg", 0.5, "unsaved")


def _label(conn, cid, source="unsaved", weight=0.5):
    conn.execute("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (?, 'neg', ?, ?, 't')",
                 (cid, weight, source))
    conn.commit()


@BULK
def test_a_paper_listed_only_there_gets_no_label_however_old(tmp_path, section):
    conn = store(config(tmp_path))
    show(conn, add(conn, "Listed in bulk", doi="10.9/b"), days_ago=28, section=section)
    show(conn, add(conn, "Long ago", doi="10.9/l"), days_ago=400, section=section)
    assert sync_labels(conn, [], NOW).new_negative == 0 and labels(conn) == {}


@BULK
def test_an_unsaved_negative_it_already_has_is_deleted_and_counted_apart(tmp_path, section):
    conn = store(config(tmp_path))
    cid = add(conn, "Listed in bulk", doi="10.9/b")
    show(conn, cid, days_ago=40, section=section)
    _label(conn, cid)
    stats = sync_labels(conn, [], NOW)
    assert labels(conn) == {} and (stats.dropped, stats.cleared) == (1, 0)
    assert "listed only in backlog or backfill notes deleted 1" in "\n".join(stats.lines())
    assert sync_labels(conn, [], NOW).dropped == 0


@BULK
def test_a_paper_also_in_a_weekly_note_is_judged_from_the_weekly_date(tmp_path, section):
    conn = store(config(tmp_path))
    young, old, early = (add(conn, t, doi=f"10.9/{t}") for t in ("young", "old", "early"))
    show(conn, young, days_ago=60, section=section)
    show(conn, young, days_ago=27)
    show(conn, old, days_ago=60, section=section)
    show(conn, old, days_ago=28)
    show(conn, early, days_ago=60, section=section)
    show(conn, early, days_ago=5)
    _label(conn, early)                     # from the bulk listing's date: not due by the weekly one yet
    sync_labels(conn, [], NOW)
    assert labels(conn) == {old: UNSAVED}
    sync_labels(conn, [], NOW + timedelta(days=1))
    assert labels(conn) == {old: UNSAVED, young: UNSAVED}


@BULK
def test_a_save_is_still_a_positive_and_a_reference_save_stays_neutral(tmp_path, section):
    conn = store(config(tmp_path))
    saved, by_title, kept = add(conn, "Saved", doi="10.9/s"), add(conn, "No DOI here"), add(conn, "Kept", doi="10.9/k")
    for cid in (saved, by_title, kept):
        show(conn, cid, days_ago=40, section=section)
        _label(conn, cid)
    stats = sync_labels(conn, [item("Saved", doi="10.9/s"), item("No DOI here", added_days_ago=3),
                               {**item("Kept", doi="10.9/k"), REFERENCE: True}], NOW)
    assert labels(conn) == {saved: ("pos", 1.0, "zotero_save"), by_title: ("pos", 1.0, "zotero_save")}
    assert (stats.flipped, stats.cleared, stats.dropped) == (2, 1, 0)


@BULK
def test_a_calibration_tick_stays(tmp_path, section):
    conn = store(config(tmp_path))
    cid = add(conn, "Ticked not", doi="10.9/t")
    show(conn, cid, days_ago=40, section=section)
    _label(conn, cid, source="tick", weight=1.0)
    sync_labels(conn, [], NOW)
    assert labels(conn) == {cid: ("neg", 1.0, "tick")}


def test_a_weekly_paper_with_an_old_negative_is_left_alone(tmp_path):
    conn = store(config(tmp_path))
    cid = add(conn, "Weekly", doi="10.9/w")
    show(conn, cid, days_ago=40)
    _label(conn, cid)
    assert sync_labels(conn, [], NOW).dropped == 0 and labels(conn) == {cid: UNSAVED}
