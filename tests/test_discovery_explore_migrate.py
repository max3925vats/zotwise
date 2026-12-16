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


def test_a_real_migrate_counts_each_kept_seed_with_openalex_and_writes_the_run(tmp_path, monkeypatch):
    # Not the dry run: the real counter looks up each kept seed's OpenAlex ID, asks one two-year count per seed,
    # and the counts decide the classics. Rejected seeds (gone, Reference, book) are never asked about.
    import argparse
    import urllib.request
    from zotwise.config import Config
    from zotwise.discovery.explore.migrate import migrate_command
    from zotwise.net import reset_hosts
    from discovery_fakes import FakeWeb, openalex_page, openalex_work

    def answer(path, params):
        flt = params.get("filter", "")
        if flt.startswith("doi:"):
            return openalex_page([openalex_work("W1" if d == "10.1/journal" else "W2", d) for d in flt[4:].split("|")])
        if flt.startswith("cites:W1"):
            return {"meta": {"count": 5000}, "results": []}
        return {"meta": {"count": 2}, "results": []}
    reset_hosts(clock=lambda: 0.0, sleep=lambda s: None)
    web = FakeWeb({"api.openalex.org": answer})
    monkeypatch.setattr(urllib.request, "urlopen", web)
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data")
    conn, _ = _store(cfg.data_dir)
    conn.close()
    try:
        code = migrate_command(cfg, ITEMS, argparse.Namespace(dry_run=False, run_id="m1"), None)
    finally:
        reset_hosts()
    assert code == 0
    asked = web.params_of("api.openalex.org")
    looked_up = sorted(d for p in asked if p["filter"].startswith("doi:") for d in p["filter"][4:].split("|"))
    counts = sorted(p["filter"].split(",")[0] for p in asked if p["filter"].startswith("cites:"))
    assert looked_up == ["10.1/classic", "10.1/journal"] and counts == ["cites:W1", "cites:W2"], asked
    assert all(p.get("per-page") == "1" for p in asked if p["filter"].startswith("cites:"))
    conn = open_store(store_path(cfg.data_dir))
    # The line is 1000: the journal seed's 5000 makes it a classic, and OpenAlex's count, not the store's, is
    # what decides the other (2, not a classic).
    seeds = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT doi, classic, citers FROM explore_seeds WHERE name = ? AND skipped IS NULL", (LOOKBACK,))}
    assert seeds == {"10.1/journal": (1, 5000), "10.1/classic": (0, 2)}, seeds
    assert conn.execute("SELECT COUNT(*) FROM explore_runs WHERE name = ?", (LOOKBACK,)).fetchone()[0] == 1
    conn.close()
