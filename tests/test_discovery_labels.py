"""`discovery labels sync`, on a store under tmp_path with direct rows. No network."""

import io
from datetime import timedelta

from zotwise.discovery import command, sunday
from zotwise.discovery.labels import sync_labels

from sunday_fakes import NOW, add, config, item, labels, show, store


def test_a_shown_candidate_whose_doi_is_in_zotero_is_positive(tmp_path):
    conn = store(config(tmp_path))
    cid = add(conn, "Paper on HIC", doi="10.9/a")
    show(conn, cid, days_ago=3)
    stats = sync_labels(conn, [item("Paper on HIC", doi="10.9/A")], NOW)
    assert labels(conn) == {cid: ("pos", 1.0, "zotero_save")}
    assert [r["cand_id"] for r in stats.new_positive] == [cid]
    assert "Labels: pos zotero_save 1" in stats.lines()[0] and "https://doi.org/10.9/a" in stats.lines()[2]


def test_title_and_first_author_match_counts_only_for_an_item_added_after_first_shown(tmp_path):
    conn = store(config(tmp_path))
    later = add(conn, "Saved after it was shown", doi=None)
    older = add(conn, "Already had one like it", doi=None)
    show(conn, later, days_ago=10)
    show(conn, older, days_ago=10)
    sync_labels(conn, [item("Saved after it was shown", added_days_ago=2),
                       item("Already had one like it", added_days_ago=30)], NOW)
    got = labels(conn)
    assert got[later] == ("pos", 1.0, "zotero_save") and older not in got


def test_every_candidate_in_the_library_when_found_is_positive(tmp_path):
    conn = store(config(tmp_path))
    cid = add(conn, "In the library already", doi="10.9/lib", verdict=None)
    sync_labels(conn, [item("In the library already", doi="10.9/lib", added_days_ago=400)], NOW)
    assert labels(conn) == {cid: ("pos", 1.0, "zotero_save")}


def test_unsaved_after_28_days_is_a_half_weight_negative(tmp_path):
    conn = store(config(tmp_path))
    old = add(conn, "Old close one", doi="10.9/o")
    young = add(conn, "Young adjacent one", doi="10.9/y", verdict="adjacent")
    pre = add(conn, "Old preprint", doi="10.9/p", preprint=True)
    stuck = add(conn, "Could not triage it", doi="10.9/c", verdict=None)
    show(conn, old, days_ago=28)
    show(conn, young, days_ago=27, section="adjacent")
    show(conn, pre, days_ago=40, section="preprint")
    show(conn, stuck, days_ago=40, section="could_not_triage")
    stats = sync_labels(conn, [], NOW)
    assert labels(conn) == {old: ("neg", 0.5, "unsaved"), pre: ("neg", 0.5, "unsaved")}
    assert stats.new_negative == 2 and stats.new_positive == []


def test_a_save_turns_an_earlier_negative_positive_and_a_positive_stays(tmp_path):
    conn = store(config(tmp_path))
    cid = add(conn, "Saved late", doi="10.9/late")
    show(conn, cid, days_ago=35)
    sync_labels(conn, [], NOW - timedelta(days=1))
    assert labels(conn)[cid] == ("neg", 0.5, "unsaved")
    stats = sync_labels(conn, [item("Saved late", doi="10.9/late")], NOW)
    assert labels(conn)[cid] == ("pos", 1.0, "zotero_save") and stats.flipped == 1
    # Removed from Zotero later: the positive stays, and no new positive is counted.
    stats = sync_labels(conn, [], NOW + timedelta(days=7))
    assert labels(conn)[cid] == ("pos", 1.0, "zotero_save") and stats.new_positive == []


def test_triaged_not_and_never_shown_are_never_labels(tmp_path):
    conn = store(config(tmp_path))
    add(conn, "Triaged not", doi="10.9/n", verdict="not")
    add(conn, "Close but never shown", doi="10.9/u")
    sync_labels(conn, [], NOW + timedelta(days=90))
    assert labels(conn) == {}


# Explore notes look back more widely than the weekly run, so a listing there is not a note save.

def test_an_explore_listing_never_dates_a_save(tmp_path):
    conn = store(config(tmp_path))
    cid = add(conn, "Listed in explore first", doi=None)
    show(conn, cid, days_ago=20, section="explore")
    show(conn, cid, days_ago=5)
    # Added between the two listings: after the explore one but before the weekly one, so another paper.
    sync_labels(conn, [item("Listed in explore first", added_days_ago=10)], NOW)
    assert labels(conn) == {}


def test_an_explore_listing_never_starts_the_unsaved_clock(tmp_path):
    conn = store(config(tmp_path))
    cid = add(conn, "Listed in explore long ago", doi="10.9/e")
    show(conn, cid, days_ago=40, section="explore")
    show(conn, cid, days_ago=10)
    sync_labels(conn, [], NOW)
    assert labels(conn) == {}


def test_a_paper_saved_from_an_explore_note_is_an_ordinary_library_positive(tmp_path):
    conn = store(config(tmp_path))
    saved = add(conn, "Saved from explore", doi="10.9/s")
    left = add(conn, "Left unticked in explore", doi="10.9/u")
    show(conn, saved, days_ago=40, section="explore")
    show(conn, left, days_ago=40, section="explore")
    # In the library by the in-library rule, like any library paper; the unticked one is never a negative.
    sync_labels(conn, [item("Saved from explore", doi="10.9/s", added_days_ago=60)], NOW)
    assert labels(conn) == {saved: ("pos", 1.0, "zotero_save")}


def test_labels_sync_command_refreshes_the_inventory_and_reports(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "Paper on HIC", doi="10.9/a")
    show(conn, cid, days_ago=3)
    conn.close()
    cfg.zotero_out_dir.mkdir(parents=True)
    (cfg.zotero_out_dir / "inventory.json").write_text('{"items": []}')
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    monkeypatch.setattr(sunday, "refresh_inventory", lambda c, fetch=None: [item("Paper on HIC", doi="10.9/a")])
    out = io.StringIO()
    assert command.discovery_main(["labels", "sync"], out) == 0
    assert "Labels: pos zotero_save 1" in out.getvalue() and "positive 1" in out.getvalue()
    out = io.StringIO()
    assert command.discovery_main(["labels"], out) == 2


def test_labels_sync_stops_with_exit_1_when_zotero_api_is_not_set(tmp_path, monkeypatch, capsys):
    cfg = config(tmp_path)
    cfg.zotero_out_dir.mkdir(parents=True)
    (cfg.zotero_out_dir / "inventory.json").write_text('{"items": []}')
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    out = io.StringIO()
    # No zotero_api in this config: nothing is read and nothing written. A missing setting is an error (1), not
    # "Zotero did not answer" (2).
    assert command.discovery_main(["labels", "sync"], out) == 1
    assert "zotero_api" in capsys.readouterr().err


def test_a_save_only_into_a_reference_collection_clears_an_unsaved_negative_and_adds_no_positive(tmp_path):
    from zotwise.discovery.reference import REFERENCE
    conn = store(config(tmp_path))
    cid = add(conn, "Kept for reference", doi="10.9/ref")
    tick = add(conn, "Ticked no, then kept", doi="10.9/tick")
    show(conn, cid, days_ago=35)
    show(conn, tick, days_ago=35)
    sync_labels(conn, [], NOW - timedelta(days=1))
    conn.execute("UPDATE labels SET weight = 1.0, source = 'tick' WHERE cand_id = ?", (tick,))
    conn.commit()
    assert labels(conn)[cid] == ("neg", 0.5, "unsaved")
    saved = [{**item("Kept for reference", doi="10.9/ref"), REFERENCE: True},
             {**item("Ticked no, then kept", doi="10.9/tick"), REFERENCE: True}]
    stats = sync_labels(conn, saved, NOW)
    got = labels(conn)
    assert cid not in got                                   # neutral: the save is not a positive, nor unsaved
    assert got[tick] == ("neg", 1.0, "tick")                # a calibration tick is his own answer and stays
    assert stats.new_positive == [] and stats.cleared == 1
    # Moved out of the Reference collection (from Pending Imports to a theme): now a positive.
    stats = sync_labels(conn, [item("Kept for reference", doi="10.9/ref")], NOW + timedelta(days=1))
    assert labels(conn)[cid] == ("pos", 1.0, "zotero_save")
