"""Reference collections: one fixture library with a Reference sub-collection, each use of the library checked.
No network, no model."""

import json
from datetime import date, datetime, timezone

import pytest

from zotwise.discovery.labels import sync_labels
from zotwise.discovery.recent_seeds import recent_seeds
from zotwise.discovery.reference import (REFERENCE, CollectionError, from_inventory, learning,
                                         snapshot_reference_keys)
from zotwise.discovery.s2 import seeds
from zotwise.discovery.store import Candidate, library_openalex_ids, open_store, store_path, upsert
from zotwise.discovery.topics import library_topic_counts
from zotwise.discovery.vectors import library_texts
from zotwise.doctor.discovery_checks import reference
from zotwise.doctor.checks import FAIL, OK, WARN

from triage_fakes import make_config

NOW = datetime(2026, 12, 13, 6, 0, tzinfo=timezone.utc)
COLLECTIONS = [{"key": "MAIN", "name": "Chromatography", "parent_key": None},
               {"key": "REF", "name": "Reference", "parent_key": None},
               {"key": "DEEP", "name": "Deep Dive Recommendations", "parent_key": "REF"},
               {"key": "EMPTY", "name": "Empty", "parent_key": None}]


def _item(key, doi, collections, added="2026-12-01"):
    return {"item_key": key, "doi": doi, "title": f"Paper {key}", "date_added": added, "collections": collections,
            "item_type": "journalArticle",
            "first_author": {"last": "Roe"}, "abstract": f"About {key}."}


ITEMS = [_item("LIB1", "10.5/lib1", ["MAIN"]),
         _item("REF1", "10.5/ref1", ["DEEP"]),                 # in a sub-collection of Reference
         _item("BOTH", "10.5/both", ["MAIN", "REF"])]          # Reference wins over other collections
INVENTORY = {"items": ITEMS, "collections": COLLECTIONS}


@pytest.fixture
def items():
    return from_inventory(["Reference"], INVENTORY)


def test_flagging_covers_sub_collections_and_wins_over_others(items):
    assert [i["item_key"] for i in items if i.get(REFERENCE)] == ["REF1", "BOTH"]
    assert [i["item_key"] for i in learning(items)] == ["LIB1"]
    assert not any(REFERENCE in i for i in ITEMS)          # the inventory's own dicts are not changed
    with pytest.raises(CollectionError, match="close matches: Reference"):
        from_inventory(["Referenc"], INVENTORY)


def test_1_never_a_seed_or_an_s2_recs_positive(items):
    assert [s.doi for s in recent_seeds(items, date(2026, 12, 13))] == ["10.5/lib1"]
    assert seeds(None, items).positive == ["10.5/lib1"]


def test_2_5_left_out_of_the_library_vectors_the_bar_and_the_examples(tmp_path, items):
    cfg = make_config(tmp_path)
    assert [t.item_key for t in library_texts(cfg, items)] == ["LIB1"]


def test_3_left_out_of_the_extraction_profiles(tmp_path):
    path = tmp_path / "inventory.json"
    path.write_text(json.dumps(INVENTORY))
    assert snapshot_reference_keys(["Reference"], path) == {"REF1", "BOTH"}
    assert snapshot_reference_keys([], path) == set()


def _store(tmp_path):
    conn = open_store(store_path(tmp_path))
    conn.executemany("INSERT INTO library_topics (doi, openalex_id, topic_id, topic_name, fetched_at) "
                     "VALUES (?, ?, ?, ?, 't')", [("10.5/lib1", "W1", "T1", "Topic"), ("10.5/ref1", "W2", "T1", "Topic"),
                                                 ("10.5/both", "W3", "T1", "Topic")])
    conn.commit()
    return conn


def test_4_6_not_counted_in_library_cites_or_the_library_topics(tmp_path, items, monkeypatch):
    conn = _store(tmp_path)
    assert library_openalex_ids(conn, items) == {"W1"}
    from zotwise.discovery import topics
    monkeypatch.setattr(topics, "TOPIC_MIN_PAPERS", 1)
    assert library_topic_counts(conn, items) == [{"id": "T1", "name": "Topic", "papers": 1}]


def test_7_8_still_in_the_library_but_never_a_save_label(tmp_path, items):
    conn = _store(tmp_path)
    saved_ref = upsert(conn, Candidate("Paper REF1", doi="10.5/ref1", authors=({"family": "Roe"},)), "journal",
                       "x", "r1", NOW)
    unshown_ref = upsert(conn, Candidate("Paper BOTH", doi="10.5/both", authors=({"family": "Roe"},)), "journal",
                         "x", "r1", NOW)
    unshown_lib = upsert(conn, Candidate("Paper LIB1", doi="10.5/lib1", authors=({"family": "Roe"},)), "journal",
                         "x", "r1", NOW)
    conn.execute("INSERT INTO shown (cand_id, note_date, section, doi, note_file) VALUES (?, '2026-11-01', 'read', "
                 "'10.5/ref1', 'n.md')", (saved_ref,))
    conn.commit()
    sync_labels(conn, items, NOW)
    in_library = {int(r[0]) for r in conn.execute("SELECT cand_id FROM candidates WHERE in_library = 1")}
    assert in_library == {saved_ref, unshown_ref, unshown_lib}           # never suggested
    labels = {int(r[0]): (r[1], r[2]) for r in conn.execute("SELECT cand_id, label, source FROM labels")}
    # Saved straight into Reference: no positive, and no unsaved negative (more than 28 days on) either.
    assert labels == {unshown_lib: ("pos", "zotero_save")}


def _cfg(tmp_path, names):
    cfg = make_config(tmp_path, discovery_reference_collections=tuple(names))
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps(INVENTORY))
    return cfg


def test_doctor_shows_the_count_and_warns_on_an_empty_collection(tmp_path):
    got = reference(_cfg(tmp_path, ["Reference", "Empty"]))
    assert [x.status for x in got] == [OK, WARN]
    assert "2 of 3 library papers" in got[0].detail and "'Empty' holds no item" in got[1].detail
    assert reference(_cfg(tmp_path / "b", ["Nope"]))[0].status == FAIL
    assert reference(_cfg(tmp_path / "c", []))[0].status == OK
