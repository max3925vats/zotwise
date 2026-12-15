"""`discovery backfill rank`."""

import io
import json

from zotwise.discovery import command
from zotwise.discovery.backfill.rank import backfill_rank, months_of
from zotwise.discovery.backlog.rank import rank, rank_lines
from zotwise.discovery.store import Candidate, upsert

from related_fakes import FakeFactory
from test_discovery_prefilter import LIBRARY, NOW, _cfg, _store


def _run(conn, run_id, kind):
    conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 (run_id, kind, "t", "t", "ok", "{}"))


def _seed(conn):
    _run(conn, "backfill-2024-03-journal-20261126T090000Z", "backfill")
    _run(conn, "backfill-2024-04-topic-20261126T090100Z", "backfill")
    _run(conn, "backlog-1", "backlog")
    ids = {}
    for key, title, run_id in (("mar", "Protein A capture of antibodies", "backfill-2024-03-journal-20261126T090000Z"),
                               ("apr", "Depth filtration of harvest", "backfill-2024-04-topic-20261126T090100Z"),
                               ("alert", "Nanofiltration of parvovirus", "backlog-1")):
        ids[key] = upsert(conn, Candidate(title, doi=f"10.7/{key}", abstract="Yields and capacity.",
                                          abstract_source="crossref"),
                          "scholar_alert" if key == "alert" else "journal", key, run_id, NOW)
    upsert(conn, Candidate("Protein A capture of antibodies", doi="10.7/mar"), "topic", "T1",
           "backfill-2024-04-topic-20261126T090100Z", NOW)
    ids["weekly"] = upsert(conn, Candidate("Ion exchange polishing", doi="10.7/w", abstract="Polishing.",
                                           abstract_source="crossref"), "journal", "x", "weekly-1", NOW)
    conn.commit()
    return ids


def test_only_backfill_candidates_scored_rerun_scores_nothing(tmp_path):
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    ids = _seed(conn)
    report = backfill_rank(conn, cfg, LIBRARY, None, NOW, FakeFactory())
    scored = {int(r[0]) for r in conn.execute("SELECT cand_id FROM scores")}
    assert scored == {ids["mar"], ids["apr"]}
    assert report.candidates == 2 and report.scored_now == 2
    assert {m: c[:2] for m, c in report.months.items()} == {"2024-03": [1, 1], "2024-04": [2, 2]}
    text = "\n".join(rank_lines(report))
    assert "backfill rank: 2 backfill-only candidates; scored now 2" in text
    assert "2024-04: candidates 2, scored 2, above the bar" in text
    again = backfill_rank(conn, cfg, LIBRARY, None, NOW, FakeFactory())
    assert again.scored_now == 0
    assert months_of(conn)[ids["mar"]] == {"2024-03", "2024-04"}


def test_backlog_rank_unaffected(tmp_path):
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    ids = _seed(conn)
    report = rank(conn, cfg, LIBRARY, None, NOW, FakeFactory())
    assert report.candidates == 1 and report.months == {}
    assert {int(r[0]) for r in conn.execute("SELECT cand_id FROM scores")} == {ids["alert"]}
    assert "backlog rank: 1 backlog-only candidates" in "\n".join(rank_lines(report))


def test_rank_command_no_enrich(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    _seed(conn)
    conn.close()
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": LIBRARY}), encoding="utf-8")
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    out = io.StringIO()
    assert command.discovery_main(["backfill", "rank", "--no-enrich"], out, factory=FakeFactory()) == 0, out.getvalue()
    assert "Enrichment skipped (--no-enrich)" in out.getvalue() and "scored now 2" in out.getvalue()


def test_rank_and_status_count_backfill_candidates_alike_leaving_out_the_library(tmp_path):
    from zotwise.discovery.backfill.command import candidate_counts
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    ids = _seed(conn)
    # One backfill paper is in the library by DOI: neither count holds it.
    library = [*LIBRARY, {"item_key": "LIBAPR01", "title": "Depth filtration of harvest", "doi": "10.7/apr"}]
    report = backfill_rank(conn, cfg, library, None, NOW, FakeFactory())
    assert conn.execute("SELECT in_library FROM candidates WHERE cand_id = ?", (ids["apr"],)).fetchone()[0] == 1
    assert report.candidates == candidate_counts(conn)[0] == 1
    assert ids["apr"] not in report.scored_ids
    assert {m: c[0] for m, c in report.months.items()} == {"2024-03": 1, "2024-04": 1}
    assert "backfill rank: 1 backfill-only candidates" in "\n".join(rank_lines(report))
