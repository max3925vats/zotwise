"""The last runs and their notes as the control status gives them: a discovery run's outcome in parts, read from
its own record, and each run's note from its own record, never the newest file in the folder; a run that wrote
no note says so. A weekly run with no end line is running or stopped. Temp folders only."""

import json
import os
import subprocess
import sys
from io import StringIO
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

import pytest

from zotwise.config import Config
from zotwise.control import server, status
from zotwise.control.command import control_main
from zotwise.control.text import status_lines
from zotwise.discovery.store import open_store, store_path

REAL_POPEN = subprocess.Popen


@pytest.fixture
def live_pid(monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    monkeypatch.setattr(subprocess, "Popen", REAL_POPEN)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    yield proc.pid
    proc.kill()
    proc.wait()


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "vault").mkdir()
    return Config(vault_root=tmp_path / "vault", data_dir=data)


def _run(cfg: Config, run_id: str, start: str, counts: dict, outcome: str = "ok", triaged: int = 0) -> None:
    conn = open_store(store_path(cfg.data_dir))
    try:
        conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                     (run_id, "run", start, start, outcome, json.dumps(counts)))
        from zotwise.discovery.triage.store import ensure_tables
        ensure_tables(conn)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(triage)")]
        for i in range(triaged):
            conn.execute("INSERT INTO candidates (cand_id) VALUES (?)", (1000 + i,)) \
                if "cand_id" in [r[1] for r in conn.execute("PRAGMA table_info(candidates)")] else None
            row = {c: None for c in cols}
            row.update({"cand_id": 1000 + i, "run_id": run_id})
            known = {c: v for c, v in row.items() if v is not None}
            conn.execute(f"INSERT INTO triage ({', '.join(known)}) VALUES ({', '.join('?' * len(known))})",
                         tuple(known.values()))
        conn.commit()
    finally:
        conn.close()


def _old_note(cfg: Config) -> Path:
    folder = cfg.vault_root / str(cfg.discovery_dir)
    folder.mkdir(parents=True, exist_ok=True)
    note = folder / "2026-11-25 Discovery.md"
    note.write_text("an older run's note")
    return note


def test_a_run_killed_in_triage_reads_in_parts_and_links_no_older_note(cfg: Config) -> None:
    _old_note(cfg)
    _run(cfg, "20261211T011003Z-discovery-run", "2026-12-11T01:10:10.045743+00:00", {"total": {}})
    sunday = status.last_runs(cfg)["sunday"]
    assert sunday["outcome"] == "ok"
    # Nothing holds its lock and it waits for nothing: it stopped, it is not still going.
    assert sunday["parts"]["text"] == "feeds ok · triage stopped · no note"
    assert sunday["note"] is None
    assert sunday["log"] == str(cfg.data_dir / "logs" / "runs" / "20261211T011003Z-discovery-run.log")
    notes = status.notes(cfg)
    assert notes["sunday"] is None and notes["sunday_state"] == "the last run wrote no note"
    text = "\n".join(status_lines(status.snapshot(cfg, ["last_runs", "notes"])))
    # Local time, like every other line, and the parts, never "ok" alone.
    local = datetime(2026, 12, 11, 1, 10, tzinfo=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    assert f"last scheduled discovery: {local}" in text
    assert "feeds ok · triage stopped · no note" in text and ", ok" not in text
    assert "latest discovery note: none (the last run wrote no note)" in text


def test_the_runs_own_note_is_linked_even_when_a_newer_file_sits_beside_it(cfg: Config) -> None:
    folder = cfg.vault_root / str(cfg.discovery_dir)
    folder.mkdir(parents=True)
    own = folder / "2026-12-13 Discovery.md"
    own.write_text("this run")
    trial = folder / "Triage trial 2026-11-22 6.md"
    trial.write_text("newer, not a run's note")
    os.utime(own, (1, 1))
    rel = str(own.relative_to(cfg.vault_root))
    _run(cfg, "r2", "2026-12-13T11:00:00+00:00",
         {"triage": {"code": 0, "stopped": "", "triaged": 5, "due_after": 0},
          "note": {"file": rel, "name": own.stem, "read": 2}})
    assert status.notes(cfg)["sunday"] == str(own)
    assert status.last_runs(cfg)["sunday"]["note"] == str(own)
    assert server._report(cfg, "discovery")["path"] == str(own)


def test_report_discovery_says_the_last_run_wrote_no_note(cfg: Config, capsys: pytest.CaptureFixture,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    _old_note(cfg)
    _run(cfg, "r1", "2026-12-11T01:10:10+00:00", {})
    rep = server._report(cfg, "discovery")
    assert rep["path"] is None and rep["text"] is None and rep["why"] == "the last run wrote no note"
    import zotwise.control.command as cmd
    monkeypatch.setattr(cmd, "load_config", lambda *a, **k: cfg)
    out = StringIO()
    code = control_main(["report", "discovery"], out)
    assert code == 1 and "the last run wrote no note" in (out.getvalue() + capsys.readouterr().err)


def test_a_triage_in_progress_counts_its_verdicts_so_far(cfg: Config, live_pid: int) -> None:
    _run(cfg, "r3", "2026-12-13T11:00:00+00:00", {}, triaged=3)
    # The run holds its locks while it triages: not finished.
    (cfg.data_dir / "discovery.lock").write_text(f"pid {live_pid} discovery run r3\n")
    assert status.last_runs(cfg)["sunday"]["parts"]["text"] == "feeds ok · triage not finished (3 triaged) · no note"
    # Another process holding the lock says nothing about this run.
    (cfg.data_dir / "discovery.lock").write_text(f"pid {live_pid} discovery backlog triage x\n")
    assert status.last_runs(cfg)["sunday"]["parts"]["text"] == "feeds ok · triage stopped (3 triaged) · no note"


def test_the_weekly_note_is_the_runs_own_and_an_old_block_with_no_end_line_reads_stopped(cfg: Config) -> None:
    runs = cfg.vault_root / str(cfg.runs_dir)
    runs.mkdir(parents=True)
    own = runs / "Weekly run 2026-12-01.md"
    own.write_text("a")
    (runs / "Weekly run 2026-12-08 draft.md").write_text("newer file, not a run's note")
    os.utime(own, (1, 1))
    (cfg.data_dir / "weekly_run.log").write_text(
        f"2026-12-01 18:30:02 start: weekly run\n2026-12-01 18:31:34 note: {own}\n"
        "2026-12-01 18:31:34 end: completed\n")
    assert status.notes(cfg)["weekly"] == str(own)
    with (cfg.data_dir / "weekly_run.log").open("a") as fh:
        fh.write("2026-12-08 18:30:05 start: weekly run\n")
    assert status.notes(cfg)["weekly"] is None
    text = "\n".join(status_lines(status.snapshot(cfg, ["last_runs"])))
    # More than two days old with no end line and no process named: a run killed from outside.
    assert ("last scheduled ingest: 2026-12-08 18:30:05, stopped (no end line), last line 2026-12-08 18:30:05; run "
            "scripts/weekly_run.sh --now") in text


def test_a_partial_run_reads_finished_with_its_failed_feeds_named(cfg: Config) -> None:
    counts = {"triage": {"triaged": 4, "due_after": 0}, "note": {"file": "x.md", "name": "x"}}
    _run(cfg, "20261220T060000Z-discovery-run", "2026-12-20T06:00:00+00:00", counts, outcome="partial: europepmc")
    sunday = status.last_runs(cfg)["sunday"]
    assert sunday["parts"]["text"].startswith("feeds partial (europepmc failed) · triage done")
    assert (sunday["result"], sunday["result_why"]) == ("finished", "Europe PMC failed; asked again next run")
    assert sunday["feeds_partial"] == ["europepmc"]


def test_each_dated_feed_gives_its_collected_through_day_and_amber_past_a_week(cfg: Config) -> None:
    from zotwise.discovery.store import set_state
    _run(cfg, "20261220T060000Z-discovery-run", "2026-12-20T12:00:00+00:00", {}, outcome="partial: europepmc")
    conn = open_store(store_path(cfg.data_dir))
    set_state(conn, "collected_through:journal", "2026-12-20")
    set_state(conn, "collected_through:europepmc", "2026-12-10")
    conn.commit()
    conn.close()
    through = status.discovery(cfg)["collected_through"]
    assert through["journal"] == {"name": "Journals", "day": "2026-12-20", "behind_days": 0, "late": False}
    assert through["europepmc"] == {"name": "Europe PMC", "day": "2026-12-10", "behind_days": 10, "late": True}
    assert through["topic"]["day"] is None and not through["topic"]["late"]
    # Only configured dated feeds: the seed and recommendation feeds keep no day.
    assert "citation" not in through and "s2_recs" not in through
