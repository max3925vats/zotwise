"""`discovery explore migrate`: the held look-back papers become one explore run, rule by rule."""

from datetime import datetime, timezone

from zotwise.discovery.explore.migrate import (CLASSIC, GONE, LOOKBACK, NO_SEED, NOT_JOURNAL_SEED, REFERENCE_SEED,
                                               apply, lines, plan)
from zotwise.discovery.store import Candidate, open_store, store_path, upsert

NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)
ITEMS = [{"item_key": "J", "doi": "10.1/journal", "title": "A journal seed", "item_type": "journalArticle",
          "collections": ["C"]},
         {"item_key": "K", "doi": "10.1/classic", "title": "A classic", "item_type": "journalArticle"},
         {"item_key": "R", "doi": "10.1/ref", "title": "Reference seed", "item_type": "journalArticle",
          "reference": True},
         {"item_key": "B", "doi": "10.1/book", "title": "A book", "item_type": "book"}]


def _held(conn, n, feed, seed):
    cid = upsert(conn, Candidate(f"Paper {n}", doi=f"10.9/{n}", authors=({"family": "Lee"},), pub_date="2026-01-10"),
                 feed, seed, "w1", NOW)
    conn.execute("INSERT OR IGNORE INTO held_for_explore (cand_id, reason, held_at) VALUES (?, 'lookback', 't')",
                 (cid,))
    return cid


def _store(tmp_path):
    conn = open_store(store_path(tmp_path))
    ids = {"journal": _held(conn, 1, "citation", "10.1/journal"),
           "journal_sim": _held(conn, 2, "s2_similar", "10.1/journal"),
           "classic": _held(conn, 3, "citation", "10.1/classic"),
           "classic_sim": _held(conn, 4, "s2_similar", "10.1/classic"),
           "ref": _held(conn, 5, "citation", "10.1/ref"),
           "gone": _held(conn, 6, "citation", "10.1/gone"),
           "book": _held(conn, 7, "citation", "10.1/book"),
           "none": _held(conn, 8, "citation", "unattributed")}
    # Paper 5 also came from the journal seed: a kept row keeps it whatever the other row's rule.
    upsert(conn, Candidate("Paper 5", doi="10.9/5"), "citation", "10.1/journal", "w1", NOW)
    for i in range(3):          # three more citers of the classic, not held, push it over a line of 3
        upsert(conn, Candidate(f"Other {i}", doi=f"10.8/{i}", pub_date="2026-06-01"), "citation", "10.1/classic",
               "w0", NOW)
    conn.commit()
    return conn, ids


def test_rules_apply_in_order_and_dropped_papers_are_kept_and_marked(tmp_path):
    conn, ids = _store(tmp_path)
    p = plan(conn, ITEMS, 3)
    assert p.held == 8
    assert {s.doi: s.rule for s in p.seeds.values()} == {
        "10.1/journal": None, "10.1/classic": None, "10.1/ref": REFERENCE_SEED, "10.1/gone": GONE,
        "10.1/book": NOT_JOURNAL_SEED}
    assert [s.doi for s in p.seeds.values() if s.classic] == ["10.1/classic"]
    assert p.papers_by_rule() == {GONE: 1, NOT_JOURNAL_SEED: 1, CLASSIC: 1, NO_SEED: 1}
    assert p.kept_papers() == 4 and p.kept_seeds() == 2       # journal x2, classic's similar, paper 5
    text = "\n".join(lines(p))
    assert "Classics: 1" in text and "Kept: 4 papers from 2 seeds" in text
    apply(conn, p, NOW)
    rows = conn.execute("SELECT COUNT(*), SUM(dropped IS NULL) FROM explore_papers WHERE name = ?",
                        (LOOKBACK,)).fetchone()
    assert tuple(rows) == (len(p.rows), 4)
    assert conn.execute("SELECT COUNT(*) FROM held_for_explore").fetchone()[0] == 8     # nothing deleted
    apply(conn, plan(conn, ITEMS, 3), NOW)                                               # again: replaced
    assert conn.execute("SELECT COUNT(*) FROM explore_papers").fetchone()[0] == len(p.rows)


def test_openalex_counts_decide_classics_when_given(tmp_path):
    conn, _ = _store(tmp_path)
    p = plan(conn, ITEMS, 3, count=lambda doi: 10 if doi == "10.1/journal" else None)
    assert {s.doi for s in p.seeds.values() if s.classic} == {"10.1/journal", "10.1/classic"}
    assert p.seeds["10.1/journal"].counted_by == "OpenAlex"


def test_the_store_counts_only_citers_published_in_the_two_year_window(tmp_path):
    # The store's count stands in for OpenAlex's two-year count, so it must never exceed it.
    conn, _ = _store(tmp_path)
    conn.execute("UPDATE candidates SET pub_date = '2020-03-01' WHERE doi IN ('10.8/0', '10.8/1')")
    conn.commit()
    p = plan(conn, ITEMS, 3, now=NOW)
    assert p.seeds["10.1/classic"].citers == 2 and not p.seeds["10.1/classic"].classic
