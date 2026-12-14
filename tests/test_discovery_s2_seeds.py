"""Seeds for the s2_recs feed and their Semantic Scholar IDs."""

from datetime import datetime, timedelta, timezone

import pytest

from zotwise.discovery import s2
from zotwise.discovery.store import Candidate, open_store, store_path, upsert

from s2_fakes import FakeS2

NOW = datetime(2026, 11, 29, 6, tzinfo=timezone.utc)


def _cand(conn, doi, label=None, source="zotero_save", weight=1.0, time="2026-11-01", shown=True, section="close"):
    cid = upsert(conn, Candidate(title=f"Work {doi}", doi=doi), "journal", "x", "r1", NOW)
    if label:
        conn.execute("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (?,?,?,?,?)",
                     (cid, label, weight, source, time))
    if shown:
        conn.execute("INSERT INTO shown (cand_id, note_date, section) VALUES (?, '2026-11-01', ?)", (cid, section))
    return cid


def _lib(doi, added):
    return {"item_key": doi, "doi": doi, "date_added": added}


@pytest.fixture
def conn(tmp_path):
    c = open_store(store_path(tmp_path))
    yield c
    c.close()


def test_positive_seeds_are_saves_newest_first_then_library_newest_added(conn):
    _cand(conn, "10.1/old", "pos", time="2026-10-01")
    _cand(conn, "10.1/new", "pos", time="2026-11-20")
    _cand(conn, "10.1/never-shown", "pos", time="2026-11-25", shown=False)   # in the library when found
    items = [_lib("10.1/libA", "2026-01-01"), _lib("10.1/libB", "2026-06-01"), _lib("10.1/new", "2026-11-21"),
             {"item_key": "nodoi", "doi": None, "date_added": "2026-12-01"}]
    got = s2.seeds(conn, items, n=4)
    assert got.positive == ["10.1/new", "10.1/old", "10.1/libb", "10.1/liba"]
    assert (got.from_saves, got.from_library) == (2, 2)


def test_a_paper_listed_only_in_an_explore_note_is_no_preferred_save_seed(conn):
    # Explore looks back more widely than the weekly run, so what is saved from it must not steer the feed.
    _cand(conn, "10.1/explored", "pos", time="2026-11-25", section="explore")
    _cand(conn, "10.1/weekly", "pos", time="2026-11-20")
    got = s2.seeds(conn, [_lib("10.1/explored", "2026-11-26")], n=4)
    # It still seeds as a library paper, after the note saves.
    assert got.positive == ["10.1/weekly", "10.1/explored"]
    assert (got.from_saves, got.from_library) == (1, 1)


def test_saves_cap_the_positives_before_the_library(conn):
    for k in range(5):
        _cand(conn, f"10.1/s{k}", "pos", time=f"2026-11-0{k + 1}")
    got = s2.seeds(conn, [_lib("10.1/lib", "2026-11-28")], n=3)
    assert got.positive == ["10.1/s4", "10.1/s3", "10.1/s2"] and got.from_library == 0


def test_negatives_are_ticks_only_never_unsaved(conn):
    _cand(conn, "10.1/tick-old", "neg", source="tick", time="2026-10-01")
    _cand(conn, "10.1/tick-new", "neg", source="tick", time="2026-11-01")
    _cand(conn, "10.1/unsaved", "neg", source="unsaved", weight=0.5, time="2026-11-20")
    _cand(conn, "10.1/tick-pos", "pos", source="tick", time="2026-11-21")   # a positive tick is no save
    got = s2.seeds(conn, [], n=100)
    assert got.negative == ["10.1/tick-new", "10.1/tick-old"]
    assert "10.1/unsaved" not in got.positive and "10.1/tick-pos" not in got.positive


def test_no_store_means_library_seeds_only():
    got = s2.seeds(None, [_lib("10.1/a", "2026-01-01")])
    assert got.positive == ["10.1/a"] and got.negative == []


def test_ids_cached_are_not_asked_again(conn):
    fake = FakeS2({"10.1/a": "P_A"})
    assert s2.paper_ids(fake, conn, ["10.1/a", "10.1/b"], NOW).ids == {"10.1/a": "P_A"}
    assert fake.batch_calls() == [["DOI:10.1/a", "DOI:10.1/b"]]
    again = s2.paper_ids(fake, conn, ["10.1/a", "10.1/b"], NOW + timedelta(days=1))
    assert again.ids == {"10.1/a": "P_A"} and again.requests == 0 and len(fake.batch_calls()) == 1
    rows = dict(conn.execute("SELECT doi, paper_id FROM s2_ids").fetchall())
    assert rows == {"10.1/a": "P_A", "10.1/b": None}


def test_a_none_is_asked_again_after_180_days_not_before(conn):
    fake = FakeS2({})
    s2.paper_ids(fake, conn, ["10.1/b"], NOW)
    s2.paper_ids(fake, conn, ["10.1/b"], NOW + timedelta(days=179))
    assert len(fake.batch_calls()) == 1
    fake.known["10.1/b"] = "P_B"
    got = s2.paper_ids(fake, conn, ["10.1/b"], NOW + timedelta(days=181))
    assert len(fake.batch_calls()) == 2 and got.ids == {"10.1/b": "P_B"}


def test_batches_of_500(conn):
    dois = [f"10.1/{k}" for k in range(1100)]
    fake = FakeS2({d: f"P{k}" for k, d in enumerate(dois)})
    got = s2.paper_ids(fake, conn, dois, NOW)
    assert [len(b) for b in fake.batch_calls()] == [500, 500, 100]
    assert got.requests == 3 and got.asked == 1100 and len(got.ids) == 1100


def test_the_request_is_the_documented_form(conn):
    fake = FakeS2({"10.1/a": "P_A"})
    s2.paper_ids(fake, conn, ["10.1/a"], NOW)
    url, params, body = fake.calls[0]
    assert url == "https://api.semanticscholar.org/graph/v1/paper/batch"
    assert params == {"fields": "paperId"} and body == {"ids": ["DOI:10.1/a"]}


def test_an_all_null_batch_of_20_fails_loudly_and_stores_nothing(conn):
    fake = FakeS2({})
    with pytest.raises(s2.S2FormatError, match="knew none of 20 seed DOIs; the DOI: id form may have changed"):
        s2.paper_ids(fake, conn, [f"10.1/{k}" for k in range(20)], NOW)
    assert conn.execute("SELECT COUNT(*) FROM s2_ids").fetchone()[0] == 0


def test_an_all_null_batch_under_20_is_an_ordinary_answer(conn):
    s2.paper_ids(FakeS2({}), conn, [f"10.1/{k}" for k in range(19)], NOW)
    assert conn.execute("SELECT COUNT(*) FROM s2_ids WHERE paper_id IS NULL").fetchone()[0] == 19


def test_aligned_nulls_are_stored_as_none(conn):
    got = s2.paper_ids(FakeS2({"10.1/b": "P_B"}), conn, ["10.1/a", "10.1/b", "10.1/c"], NOW)
    assert got.ids == {"10.1/b": "P_B"}
    assert dict(conn.execute("SELECT doi, paper_id FROM s2_ids").fetchall()) == \
        {"10.1/a": None, "10.1/b": "P_B", "10.1/c": None}


def test_a_misaligned_answer_is_a_failure(conn):
    fake = FakeS2(batch=lambda ids: [None])
    with pytest.raises(s2.NetworkError, match="list of 1 for 2"):
        s2.paper_ids(fake, conn, ["10.1/a", "10.1/b"], NOW)
    assert conn.execute("SELECT COUNT(*) FROM s2_ids").fetchone()[0] == 0
