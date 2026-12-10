"""A session's write can no longer pass as the run's own. Content, data_version and the
transcript replace the stat timing; none of the three depends on when things happen."""

import json
import os
import sqlite3
from pathlib import Path

import pytest

from zotwise.ingest.own_writes import holding, sha256_of, store
from zotwise.ingest.protected import Watch, data_paths, forget_writes, writing, wrote
from zotwise.ingest.tools import WROTE_OUTSIDE, wrote_outside


@pytest.fixture(autouse=True)
def clean_record():
    forget_writes()
    yield
    forget_writes()


@pytest.fixture()
def data(tmp_path: Path) -> Path:
    d = tmp_path / "data"
    (d / "out" / "0.6.1").mkdir(parents=True)
    return d


def _settle(tmp_json: Path, final: Path) -> None:
    """What extract.settle does: the bytes hashed in the temp folder, then moved into out/."""
    wrote(final, sha256_of(tmp_json))
    os.rename(tmp_json, final)


def test_the_runs_own_move_into_out_is_excused(data, tmp_path):
    watch = Watch.start(data_paths(data))
    src = tmp_path / "X.json"
    src.write_text('{"run": 1}')
    with writing(data / "out" / "0.6.1"):
        _settle(src, data / "out" / "0.6.1" / "X.json")
    assert watch.finish().changed == []


def test_a_session_writing_out_inside_the_runs_own_window_is_caught_by_content(data, tmp_path):
    """The case the earlier stat record let through: the session's write lands while the parent's own write to the
    same folder is still open, so the window's closing stat would have been recorded as the run's."""
    watch = Watch.start(data_paths(data))
    src = tmp_path / "X.json"
    src.write_text('{"run": 1}')
    final = data / "out" / "0.6.1" / "X.json"
    with writing(data / "out" / "0.6.1"):
        _settle(src, final)
        final.write_text('{"session": "overwrote it"}')       # the session, mid-window
    assert watch.finish().changed == ["out/0.6.1/X.json"]


def test_a_run_log_append_is_recorded_by_the_files_content_after_it(data):
    log = data / "run_log.jsonl"
    log.write_text('{"type": "run"}\n')
    watch = Watch.start(data_paths(data))
    with writing(log):
        with log.open("a") as fh:
            fh.write(json.dumps({"type": "paper"}) + "\n")
    assert watch.finish().changed == []
    with log.open("a") as fh:      # a session appends after the run's own line
        fh.write('{"stray": true}\n')
    assert watch.finish().changed == ["run_log.jsonl"]


def _state(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute("CREATE TABLE IF NOT EXISTS t (x)")
    conn.commit()
    return conn


def test_the_runs_own_commits_never_move_data_version(data):
    path = data / "state.sqlite"
    conn = _state(path)
    with holding(path, conn):
        watch = Watch.start(data_paths(data))
        with writing(path):
            conn.execute("INSERT INTO t VALUES (1)")
            conn.commit()
        assert watch.finish().changed == []
    conn.close()


def test_a_session_committing_to_state_sqlite_is_caught_by_data_version(data):
    path = data / "state.sqlite"
    conn = _state(path)
    with holding(path, conn):
        watch = Watch.start(data_paths(data))
        with writing(path):                 # the run writes too, in the same window
            conn.execute("INSERT INTO t VALUES (1)")
            conn.commit()
        other = sqlite3.connect(path)       # the session's own connection
        other.execute("INSERT INTO t VALUES (2)")
        other.commit()
        other.close()
        verdict = watch.finish()
    conn.close()
    assert verdict.changed == ["another process wrote state.sqlite"]


def test_a_held_store_written_through_store_uses_the_held_connection(data):
    path = data / "summaries.sqlite"
    conn = _state(path)
    with holding(path, conn):
        with store(path, _state) as got:
            assert got is conn
    with store(path, _state) as got:        # not held: one of its own, closed after
        assert got is not conn


def _transcript(log: Path, *targets: str) -> None:
    blocks = [{"type": "tool_use", "id": f"t{i}", "name": "Write", "input": {"file_path": t, "content": "x"}}
              for i, t in enumerate(targets)]
    events = [{"type": "system", "subtype": "init", "model": "m"},
              {"type": "assistant", "message": {"model": "m", "content": blocks}},
              {"type": "result", "subtype": "success", "is_error": False, "result": "done"}]
    log.write_text("\n".join(json.dumps(e) for e in events) + "\n")


def test_a_write_inside_the_folder_passes(tmp_path):
    folder, log = tmp_path / "tmp" / "K1", tmp_path / "K1.log"
    folder.mkdir(parents=True)
    _transcript(log, str(folder / "K1.json"), "relative/out.yaml")
    assert wrote_outside(log, folder) is None


def test_a_write_outside_the_folder_fails_even_when_no_file_changed(tmp_path):
    folder, log = tmp_path / "tmp" / "K1", tmp_path / "K1.log"
    folder.mkdir(parents=True)
    elsewhere = tmp_path / "data" / "out" / "K2.json"       # never created: the stat check sees nothing
    _transcript(log, str(folder / "K1.json"), str(elsewhere), "../K3.json")
    reason = wrote_outside(log, folder)
    assert reason is not None and reason.startswith(f"{WROTE_OUTSIDE}: ")
    assert str(elsewhere) in reason and "../K3.json" in reason and "K1.json," not in reason
    assert not elsewhere.exists()
