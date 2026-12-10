"""`discovery backlog rank`."""

import dataclasses
import io
import json

from zotwise.discovery import command
from zotwise.discovery.backlog.rank import rank, rank_lines
from zotwise.discovery.store import Candidate, upsert

from related_fakes import FakeFactory
from test_discovery_prefilter import LIBRARY, NOW, _cfg, _store


def _seed(conn):
    conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES '
                 "('backlog-1', 'backlog', 't', 't', 'ok', '{}')")
    ids = {}
    for i, (title, abstract) in enumerate((("Protein A capture of antibodies", "Binding capacity and yields."),
                                           ("Depth filtration of harvest", None),
                                           ("Nanofiltration of parvovirus", "Retention under pressure."))):
        ids[title] = upsert(conn, Candidate(title, doi=f"10.6/b{i}", abstract=abstract,
                                            abstract_source="crossref" if abstract else None,
                                            authors=({"family": "Lee"},)), "scholar_alert", f"m{i}", "backlog-1", NOW)
    ids["dataset"] = upsert(conn, Candidate("A dataset of resins", doi="10.6/ds", abstract="Data.",
                                            abstract_source="crossref", work_type="dataset"),
                            "scholar_alert", "m9", "backlog-1", NOW)
    ids["weekly"] = upsert(conn, Candidate("Ion exchange polishing", doi="10.6/w", abstract="Polishing.",
                                           abstract_source="crossref"), "journal", "0021-9673", "r", NOW)
    conn.commit()
    return ids


def test_rank_scores_only_backlog_candidates_not_cut_ones_and_rerun_scores_nothing(tmp_path):
    cfg = dataclasses.replace(_cfg(tmp_path), discovery_cuts=("types",))
    conn = _store(cfg)
    ids = _seed(conn)
    report = rank(conn, cfg, LIBRARY, None, NOW, FakeFactory())
    scored = {int(r[0]) for r in conn.execute("SELECT cand_id FROM scores")}
    assert scored == {ids["Protein A capture of antibodies"], ids["Depth filtration of harvest"],
                      ids["Nanofiltration of parvovirus"]}
    assert report.candidates == 4 and report.scored_now == 3 and report.title_only == 1
    assert report.left == 3 and len(report.deciles) == 9
    text = "\n".join(rank_lines(report))
    assert "backlog rank: 4 backlog-only candidates; scored now 3" in text and "Left to triage: 3" in text
    assert "types (removes 1)" in text
    again = rank(conn, cfg, LIBRARY, None, NOW, FakeFactory())
    assert again.scored_now == 0 and again.left == 3


def test_rank_command_runs_without_the_network_under_no_enrich(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    _seed(conn)
    conn.close()
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": LIBRARY}), encoding="utf-8")
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    out = io.StringIO()
    code = command.discovery_main(["backlog", "rank", "--no-enrich"], out, factory=FakeFactory())
    assert code == 0, out.getvalue()
    assert "Enrichment skipped (--no-enrich)" in out.getvalue() and "scored now 4" in out.getvalue()
