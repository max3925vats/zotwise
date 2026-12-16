"""The one triage queue: `due_now` counts what weekly triage would take now, and the control status shows that
same number (no "about"), whatever model scored last. Temp stores only."""

from pathlib import Path

from zotwise.control import status
from zotwise.control.text import status_lines
from zotwise.discovery import queue
from zotwise.discovery.store import open_store, open_store_readonly, store_path
from zotwise.discovery.triage import inputs
from zotwise.discovery.triage.store import Provenance, Verdict, ensure_tables, record_failures, write_verdicts
from zotwise.discovery.triage.subscription import skill_version
from zotwise.experiment.plan import skill_hash

from triage_fakes import NOW, add_candidates, make_config, skill


def _ro(cfg):
    return open_store_readonly(store_path(cfg.data_dir))


def test_due_now_is_what_triage_would_take(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    folder = skill(tmp_path)
    ids = add_candidates(cfg, 6, below=(5,))
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)
    phash = inputs.prompt_hash(skill_hash(folder), skill_version(folder))
    write_verdicts(conn, [Verdict(ids[0], "read", "r")], Provenance("m", "e", "subscription", "0.3.0", phash, "r1"),
                   "b", {}, "t")
    record_failures(conn, [ids[1]], phash, "no valid line", "t")
    record_failures(conn, [ids[1]], phash, "no valid line", "t")
    conn.commit()
    conn.close()
    ro = _ro(cfg)
    try:
        # Six scored: one triaged, one failed twice, one below the bar; three left.
        assert queue.due_now(cfg, ro, folder) == 3
        assert queue.due_now(cfg, ro, folder) == len(inputs.due_rows(ro, *_bar_and_hash(cfg, ro, folder), set()))
    finally:
        ro.close()


def _bar_and_hash(cfg, conn, folder):
    from zotwise.discovery.bars import active_model
    bar = active_model(conn, cfg)
    return bar.model_version, inputs.prompt_hash(skill_hash(folder), skill_version(folder))


def test_due_now_cannot_tell_without_a_store_or_a_bar(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    folder = skill(tmp_path)
    assert queue.due_now(cfg, None, folder) is None
    open_store(store_path(cfg.data_dir)).close()
    ro = _ro(cfg)
    try:
        assert queue.due_now(cfg, ro, folder) is None
    finally:
        ro.close()


def test_control_status_shows_the_queue_itself(tmp_path: Path, monkeypatch) -> None:
    cfg = make_config(tmp_path)
    folder = skill(tmp_path)
    add_candidates(cfg, 4)
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)
    # A later scoring under another model (a backlog rank, say) must not change what "waiting" counts.
    conn.execute("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                 "SELECT cand_id, 'other-model', '{}', 0.9, 1, ? FROM candidates", (NOW.isoformat(),))
    conn.commit()
    conn.close()
    # due_now's skill folder default is bound when it is defined, so the folder is passed through its callers.
    import zotwise.discovery.queue as q
    real = q.due_now
    monkeypatch.setattr(q, "due_now", lambda c, cn, skill_dir=folder, **kw: real(c, cn, skill_dir, **kw))
    d = status.discovery(cfg)
    assert d["waiting_for_triage"] == 4 and "waiting_for_triage_about" not in d
    text = "\n".join(status_lines(status.snapshot(cfg, ["discovery"])))
    assert "4 waiting for triage" in text and "about" not in text
