"""`discovery ticks import -n` and `discovery triage-trial --score` read the store and write nothing: no row, no
table, no lock; only the ticks import's run log is new."""

import contextlib
import io
import re

import pytest

from zotwise.discovery import command
from zotwise.discovery.store import store_path

from test_explore_dry_runs import snapshot
from test_reading_ticks import CLOSE, _file
from test_triage_trial import THREE, PerModel, _trial, env  # noqa: F401
from triage_fakes import add_candidates, make_config


def _tables(path):
    import sqlite3
    conn = sqlite3.connect(path)
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    finally:
        conn.close()


def _ticks(monkeypatch, cfg, *argv):
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = command.discovery_main(["ticks", "import", *argv], out)
    return code, out.getvalue() + err.getvalue()   # as a terminal shows them, 2>&1


def test_ticks_import_dry_run_leaves_the_store_as_it_was(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    ids = add_candidates(cfg, 5)
    path = _file(tmp_path, CLOSE, ids)
    tables = _tables(store_path(cfg.data_dir))
    before = snapshot(tmp_path)
    code, text = _ticks(monkeypatch, cfg, str(path), "--list", "close-2026-12", "-n")
    assert code == 0, text
    assert "would import close-2026-12 (3 papers, 2 read)" in text
    assert snapshot(tmp_path) == before
    assert _tables(store_path(cfg.data_dir)) == tables and "reading_ticks" not in tables


def test_ticks_import_dry_run_without_a_store_says_so(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    path = _file(tmp_path, CLOSE, [1, 2, 3, 4, 5])
    code, text = _ticks(monkeypatch, cfg, str(path), "--list", "x", "-n")
    assert code == 1 and "no discovery store yet" in text
    assert not store_path(cfg.data_dir).exists()


def test_trial_score_leaves_the_store_and_note_as_they_were(env, monkeypatch):  # noqa: F811
    cfg, skill_dir, ids = env
    _trial(cfg, skill_dir, "--configs", THREE, extractor=PerModel())
    note = cfg.vault_root / cfg.discovery_dir / "Triage trial 2026-11-23.md"
    note.write_text(re.sub(r"- \[ \] read ", "- [x] read ", note.read_text(), count=3))
    root = cfg.data_dir.parent
    before = snapshot(root)
    code, text = _trial(cfg, skill_dir, "--score")
    assert code == 0, text
    assert "Calls ticked: 3" in text
    assert snapshot(root) == before


@pytest.mark.parametrize("fresh", [True, False])
def test_trial_score_creates_no_table(tmp_path, fresh):
    from triage_fakes import skill
    cfg = make_config(tmp_path)
    if not fresh:
        add_candidates(cfg, 3)
    tables = _tables(store_path(cfg.data_dir)) if not fresh else set()
    before = snapshot(tmp_path)
    code, text = _trial(cfg, skill(tmp_path), "--score")
    assert code == 1, text
    assert "no discovery store yet" in text if fresh else "no trial sample named 'main'" in text
    if fresh:
        assert not store_path(cfg.data_dir).exists()
    else:
        assert _tables(store_path(cfg.data_dir)) == tables and "trial_samples" not in tables
    assert {k: v for k, v in snapshot(tmp_path).items() if "skill" not in k} == \
        {k: v for k, v in before.items() if "skill" not in k}
