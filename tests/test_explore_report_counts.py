"""`explore list` and `show`, the control status's explore runs and the discovery status line count "still to
triage" with the rows triage itself would take, so a paper in the library, failed twice or in a batch still out
is not shown as waiting."""

from zotwise.discovery.explore.report import list_lines, run_line, runs_summary, show_lines, waiting_line
from zotwise.discovery.explore.tables import get_run
from zotwise.discovery.store import Candidate, upsert
from zotwise.discovery.triage.inputs import prompt_hash
from zotwise.discovery.triage.store import FAILS_TO_GIVE_UP
from zotwise.discovery.triage.subscription import TRIAGE_SKILL_DIR, skill_version
from zotwise.experiment.plan import skill_hash

from test_discovery_explore import NOW, _cfg, _run_with_papers


def _store(tmp_path):
    cfg = _cfg(tmp_path)
    conn, ids = _run_with_papers(cfg)
    more = []
    for i in (3, 4):
        cid = upsert(conn, Candidate(f"Paper {i}", doi=f"10.7/{i}", authors=({"family": "Lee"},)), "citation",
                     "10.5/lib0", "explore-1", NOW)
        conn.execute("INSERT INTO explore_papers (name, cand_id, seed_doi, source, dropped) VALUES "
                     "('R', ?, '10.5/lib0', 'citers', NULL)", (cid,))
        conn.execute("INSERT INTO scores (cand_id, model_version, score, above_bar, scored_at) VALUES (?,?,?,?,?)",
                     (cid, "v1", 0.8, 1, NOW.isoformat()))
        more.append(cid)
    # Of the four kept papers above the bar, paper 1 is in the library, paper 3 failed twice under this prompt
    # and paper 4 is in a batch still out: only paper 0 is still to triage.
    conn.execute("UPDATE candidates SET in_library = 1 WHERE cand_id = ?", (ids[1],))
    phash = prompt_hash(skill_hash(TRIAGE_SKILL_DIR), skill_version(TRIAGE_SKILL_DIR))
    conn.execute("INSERT INTO triage_failures (cand_id, prompt_hash, fails) VALUES (?, ?, ?)",
                 (more[0], phash, FAILS_TO_GIVE_UP))
    conn.execute("INSERT INTO triage_batches (batch_id, purpose, cand_ids, status) VALUES ('b1', 'triage', ?, "
                 "'submitted')", (f"[{more[1]}]",))
    conn.commit()
    return cfg, conn


def test_every_reader_counts_what_triage_would_take(tmp_path):
    cfg, conn = _store(tmp_path)
    run = get_run(conn, "R")
    assert run is not None
    assert run_line(cfg, conn, run, "v1").endswith("still to triage 1")
    assert list_lines(cfg, conn, "v1")[1].endswith("still to triage 1")
    assert show_lines(cfg, conn, "note.md", "R", "v1")[0].endswith("still to triage 1")
    assert [r["to_triage"] for r in runs_summary(cfg, conn, "v1")] == [1]
    assert waiting_line(cfg, conn, "v1") == "Explore runs waiting for triage: R (1)"


def test_no_bar_in_use_leaves_nothing_to_triage(tmp_path):
    cfg, conn = _store(tmp_path)
    assert waiting_line(cfg, conn, None) is None
    assert [r["to_triage"] for r in runs_summary(cfg, conn, None)] == [0]
