"""The backlog never leaks into the weekly run: a candidate
sighted only by backlog or backfill runs is not due, not enriched, not scored and not listed in the Sunday note."""

import json

from zotwise.discovery import note
from zotwise.discovery import prefilter as pf
from zotwise.discovery.run import BACKFILL, BACKLOG
from zotwise.discovery.store import Candidate, not_weekly_sighted, not_weekly, open_store, store_path, unsighted, upsert
from zotwise.discovery.triage import inputs
from zotwise.discovery.triage.store import ensure_tables, Provenance, Verdict, write_verdicts

from related_fakes import FakeFactory
from test_discovery_prefilter import LIBRARY, NOW, _cfg, _store
from triage_fakes import VERSION, add_candidates, make_config


def _run_row(conn, run_id, kind):
    conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 (run_id, kind, NOW.isoformat(), NOW.isoformat(), "ok", "{}"))


def _backlog(conn, cand_id, run_id="backlog-1", kind=BACKLOG):
    """Moves a candidate's sightings to a backlog run (as if only the backlog had seen it)."""
    _run_row(conn, run_id, kind)
    conn.execute("UPDATE sightings SET run_id = ? WHERE cand_id = ?", (run_id, cand_id))
    conn.commit()


def test_backlog_only_and_unsighted_sets(tmp_path):
    conn = open_store(store_path(tmp_path))
    _run_row(conn, "weekly-1", "run")
    a = upsert(conn, Candidate("Only backlog", doi="10.1/a"), "scholar_alert", "m1", "backlog-1", NOW)
    b = upsert(conn, Candidate("Only backfill", doi="10.1/b"), "scholar_alert", "m2", "backfill-1", NOW)
    c = upsert(conn, Candidate("Both", doi="10.1/c"), "scholar_alert", "m3", "backlog-1", NOW)
    upsert(conn, Candidate("Both", doi="10.1/c"), "journal", "0021-9673", "weekly-1", NOW)
    d = upsert(conn, Candidate("Weekly, run row not written yet", doi="10.1/d"), "journal", "x", "weekly-2", NOW)
    _run_row(conn, "backlog-1", BACKLOG)
    _run_row(conn, "backfill-1", BACKFILL)
    e = upsert(conn, Candidate("Lost its only sighting", doi="10.1/e"), "scholar_alert", "m9", "weekly-1", NOW)
    conn.execute("DELETE FROM sightings WHERE cand_id = ?", (e,))
    assert not_weekly_sighted(conn) == {a, b}
    assert unsighted(conn) == {e}
    assert not_weekly(conn) == {a, b, e} and c not in not_weekly(conn) and d not in not_weekly(conn)


def test_a_backlog_candidate_above_the_bar_is_not_due_until_a_weekly_feed_sees_it(tmp_path):
    cfg = make_config(tmp_path)
    ids = add_candidates(cfg, 3)
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)
    _backlog(conn, ids[0])
    phash = inputs.prompt_hash("abc")
    assert [int(r["cand_id"]) for r in inputs.due_rows(conn, VERSION, phash, set())] == ids[1:]
    upsert(conn, Candidate(title="Paper 0 on chromatography", doi="10.9/p0"), "journal", "1234-5678", "run9", NOW)
    assert [int(r["cand_id"]) for r in inputs.due_rows(conn, VERSION, phash, set())] == ids


def test_the_weekly_alert_below_bar_rule_still_holds(tmp_path):
    cfg = make_config(tmp_path)
    ids = add_candidates(cfg, 3, below=(1, 2))
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)
    _run_row(conn, "w1", "run")
    upsert(conn, Candidate(title="Paper 1 on chromatography", doi="10.9/p1"), "scholar_alert", "msg", "w1", NOW)
    # Below the bar and sighted by a backlog alert only: not due (the backlog keeps its ranked order).
    _backlog(conn, ids[2])
    upsert(conn, Candidate(title="Paper 2 on chromatography", doi="10.9/p2"), "scholar_alert", "msg2", "backlog-1",
           NOW)
    due = [int(r["cand_id"]) for r in inputs.due_rows(conn, VERSION, inputs.prompt_hash("abc"), set())]
    assert due == [ids[0], ids[1]]


def test_a_backlog_verdict_never_reaches_the_sunday_note(tmp_path):
    cfg = make_config(tmp_path)
    ids = add_candidates(cfg, 2)
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)
    _backlog(conn, ids[0])
    prov = Provenance("m", "e", "subscription", "0.1.0", "h", "r1")
    write_verdicts(conn, [Verdict(ids[0], "close", "r"), Verdict(ids[1], "close", "r")], prov, "b", {}, "t")
    listed = {int(r["cand_id"]) for r in conn.execute(note.LISTED, {"version": None, "refresh": None})}
    assert listed == {ids[1]}
    # Seen later by a weekly feed: it already has its verdict, so it is listed from then on.
    upsert(conn, Candidate(title="Paper 0 on chromatography", doi="10.9/p0"), "journal", "1234-5678", "run9", NOW)
    assert {int(r["cand_id"]) for r in conn.execute(note.LISTED, {"version": None, "refresh": None})} == {ids[0], ids[1]}


def test_weekly_scoring_skips_backlog_candidates_and_backlog_rank_scores_only_them(tmp_path):
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    weekly = upsert(conn, Candidate("Protein A capture of antibodies", doi="10.6/w", abstract="Binding capacity.",
                                    abstract_source="crossref"), "journal", "0021-9673", "r", NOW)
    back = upsert(conn, Candidate("Depth filtration of harvest", doi="10.6/b", abstract="Turbidity.",
                                  abstract_source="crossref"), "scholar_alert", "m1", "backlog-1", NOW)
    _run_row(conn, "backlog-1", BACKLOG)
    conn.commit()
    stats = pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory())
    assert stats.scored == 1 and back in stats.excluded
    assert {int(r[0]) for r in conn.execute("SELECT cand_id FROM scores")} == {weekly}
    bar = stats.bar.model_version
    ranked = pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory(), only=not_weekly_sighted(conn))
    assert ranked.scored == 1 and ranked.bar.model_version == bar and not ranked.bar_computed
    assert {int(r[0]) for r in conn.execute("SELECT cand_id FROM scores")} == {weekly, back}
    # Rerun: nothing new to score either way.
    assert pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory(), only=not_weekly_sighted(conn)).scored == 0
    assert pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory()).scored == 0


def test_weekly_enrichment_skips_backlog_candidates(tmp_path):
    from zotwise.discovery.enrich import due
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    upsert(conn, Candidate("Weekly", doi="10.6/w"), "journal", "x", "r", NOW)
    back = upsert(conn, Candidate("Backlog", doi="10.6/b"), "scholar_alert", "m", "backlog-1", NOW)
    _run_row(conn, "backlog-1", BACKLOG)
    # The weekly scorer passes not_weekly() in its skip set; enrichment's due list honours it.
    assert set(due(conn, "v", not_weekly(conn))) == {"10.6/w"}
    assert back in not_weekly(conn)


def test_a_dry_run_counts_the_same_with_backlog_candidates_in_the_store(tmp_path, monkeypatch):
    from test_discovery_alerts_feed import _main, _web
    from test_discovery_run import _setup
    counts = []
    for name, seed in (("clean", False), ("with_backlog", True)):
        cfg = _setup(tmp_path / name, monkeypatch, _web())
        if seed:
            conn = open_store(store_path(cfg.data_dir))
            for i in range(5):
                upsert(conn, Candidate(f"Backlog paper {i}", doi=f"10.77/{i}", abstract="Text.",
                                       abstract_source="crossref"), "scholar_alert", f"m{i}", "backlog-1", NOW)
            _run_row(conn, "backlog-1", BACKLOG)
            conn.commit()
            conn.close()
        code, text = _main(["run", "--collect-only", "--feeds", "journal"])
        assert code == 0, text
        conn = open_store(store_path(cfg.data_dir))
        data = json.loads(conn.execute("SELECT counts FROM runs WHERE kind = 'dry_run'").fetchone()[0])
        counts.append((data["feeds"], data["total"], data["scored"]))
        assert "Backlog paper" not in text
        conn.close()
    assert counts[0] == counts[1] and counts[0][1]["items"] > 0
