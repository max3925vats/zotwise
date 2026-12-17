"""How a `discovery run` that stops before its note says so: a scheduled run whose locks another run kept after its
usage wait, and a stop after a feed failed (the weekly window then did not move).

Fake web, fake triage and fake usage logs; nothing starts `claude` or reaches the network.
"""

import io
import json
import os
import time
from datetime import datetime, timezone

import pytest

from zotwise.discovery import sunday
from zotwise.discovery.labels import LabelStats
from zotwise.discovery.pastnotes import MoveStats
from zotwise.discovery.store import open_store, store_path
from zotwise.lock import lock_path

from triage_fakes import FakeTriage, write_hubs


def test_a_scheduled_run_that_cannot_take_its_locks_back_records_triage_and_says_what_to_run(
        tmp_path, monkeypatch, capsys):
    import test_discovery_score_command as sc
    from test_sunday_usage import usage_log
    from zotwise.discovery import command
    from zotwise.net import reset_hosts
    from discovery_fakes import FakeWeb
    from related_fakes import FakeFactory
    reset_hosts(clock=lambda: 0.0, sleep=lambda s: None)
    try:
        web = FakeWeb({"api.crossref.org": sc._crossref, "api.openalex.org": sc._openalex},
                      headers={"api.openalex.org": sc.BUDGET})
        cfg = sc._setup(tmp_path, monkeypatch, web)
        write_hubs(cfg)
        usage_log(cfg.data_dir, 0.95, 0.3)                    # over the 5-hour cap: the scheduled run waits
        library = json.loads((cfg.zotero_out_dir / "inventory.json").read_text())["items"]
        monkeypatch.setattr(sunday, "refresh_inventory", lambda c, fetch=None: library)
        monkeypatch.setattr(command, "ticks_step", lambda *a, **k: None)

        def another_run_takes_the_library_lock(seconds: float) -> None:
            # During the usage wait a hand run (a live process, not this one) takes the library lock and keeps it
            # past the lock wait, so the locks never come back.
            lock_path(cfg.data_dir, "library").write_text(f"pid {os.getppid()} zotwise ingest by hand\n")

        monkeypatch.setattr(time, "sleep", another_run_takes_the_library_lock)
        fake = FakeTriage(model="claude-opus-5")
        out = io.StringIO()
        code = command.discovery_main(["run", "--feeds", "journal", "--scheduled"], out, FakeFactory(), fake)
    finally:
        reset_hosts()
    text = out.getvalue()
    err = capsys.readouterr().err
    assert code == 5 and fake.calls == [], text
    assert not list(cfg.vault_root.rglob("*Discovery*.md"))                       # no note without the locks
    stop = [line for line in err.splitlines() if "could not take the locks back" in line]
    # Said once, as the stop line, with how long the lock wait is: an error line, on stderr, never stdout.
    assert len(stop) == 1, err
    assert stop[0].startswith("Stopped: could not take the locks back after the usage wait (") and "no note written" in stop[0]
    assert "up to 2 hours per lock, 4 for the two" in stop[0]
    assert not any(line.startswith("could not take the locks back after the usage wait") for line in text.splitlines())
    assert "zotwise discovery triage" in stop[-1] and "zotwise discovery note" in stop[-1]
    conn = open_store(store_path(cfg.data_dir))
    try:
        tri = json.loads(conn.execute("SELECT counts FROM runs").fetchone()[0])["triage"]
    finally:
        conn.close()
    assert tri["code"] == 5 and "could not take the locks back" in tri["stopped"]
    assert tri["triaged"] == 0
    lines = [line for line in text.splitlines() if not line.startswith("Log: ")]
    assert lines[-1].startswith("Outcome: feeds ok · triage stopped at 0 of "), lines[-1]
    assert "could not take the locks back" in lines[-1] and lines[-1].endswith(" · no note")


def _run_row(tmp_path, outcome: str):
    from zotwise.config import Config
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data")
    cfg.data_dir.mkdir(parents=True)
    conn = open_store(store_path(cfg.data_dir))
    conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 ("r1", "run", datetime.now(timezone.utc).isoformat(), None, outcome, json.dumps({"total": {}})))
    conn.commit()
    return cfg, conn


def test_a_hand_stop_after_a_failed_feed_says_the_window_did_not_move(tmp_path, capsys):
    cfg, conn = _run_row(tmp_path, "failed: topic (OpenAlex 500)")
    try:
        code = sunday.hand_stop(cfg, conn, "r1", sunday.Before(LabelStats(), MoveStats()), 3, "usage cap: x", None)
    finally:
        conn.close()
    line = capsys.readouterr().err.splitlines()[-1]
    assert code == 3
    assert "window moved" not in line and "window did not move" in line, line
    assert "failed: topic (OpenAlex 500)" in line and "zotwise discovery triage" in line


def test_a_hand_stop_after_every_feed_finished_says_the_window_moved(tmp_path, capsys):
    cfg, conn = _run_row(tmp_path, "ok")
    try:
        sunday.hand_stop(cfg, conn, "r1", sunday.Before(LabelStats(), MoveStats()), 3, "usage cap: x", None)
    finally:
        conn.close()
    line = capsys.readouterr().err.splitlines()[-1]
    assert "the window moved" in line and "did not move" not in line, line


def _discovery_report():
    import importlib.util
    import sys
    from zotwise.config import REPO_ROOT
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("discovery_report", REPO_ROOT / "scripts" / "discovery_report.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("how", ["raise", "signal"])
def test_a_run_that_dies_before_its_feeds_end_reads_stopped_before_the_feeds_finished(tmp_path, monkeypatch, how):
    import signal
    import test_discovery_score_command as sc
    from discovery_fakes import FakeWeb
    from related_fakes import FakeFactory
    from zotwise.control.status import _sunday_run
    from zotwise.discovery import command
    from zotwise.discovery.status import last_run_line
    from zotwise.discovery.store import open_store_readonly
    from zotwise.lock import Interrupted, signals_raise
    from zotwise.net import reset_hosts
    reset_hosts(clock=lambda: 0.0, sleep=lambda s: None)
    web = FakeWeb({"api.crossref.org": sc._crossref, "api.openalex.org": sc._openalex},
                  headers={"api.openalex.org": sc.BUDGET})
    cfg = sc._setup(tmp_path, monkeypatch, web)
    write_hubs(cfg)
    # The run before, finished: the screens must not show it as the last run once a newer one started.
    conn = open_store(store_path(cfg.data_dir))
    conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 ("20261207T110000Z-discovery-run", "run", "2026-12-07T11:00:00+00:00", "2026-12-07T11:30:00+00:00",
                  "ok", json.dumps({"triage": {"triaged": 5, "due_after": 0}, "note": {"file": "D/2026-12-07.md"}})))
    conn.commit()
    conn.close()
    library = json.loads((cfg.zotero_out_dir / "inventory.json").read_text())["items"]
    monkeypatch.setattr(sunday, "refresh_inventory", lambda c, fetch=None: library)
    monkeypatch.setattr(command, "ticks_step", lambda *a, **k: None)

    def dies(*a, **k):
        # Between the run's start and the end of its feeds: a crash, or a stop from the app or launchd, which
        # every zotwise command turns into Interrupted (cli.main's signals_raise).
        if how == "signal":
            os.kill(os.getpid(), signal.SIGTERM)
        raise RuntimeError("an unexpected error before the feeds")

    monkeypatch.setattr(sunday, "before_feeds", dies)
    since = datetime.now(timezone.utc).isoformat()
    try:
        with pytest.raises(Interrupted if how == "signal" else RuntimeError):
            with signals_raise():
                command.discovery_main(["run", "--feeds", "journal"], io.StringIO(), FakeFactory(), FakeTriage())
    finally:
        reset_hosts()
    conn = open_store_readonly(store_path(cfg.data_dir))
    try:
        line = last_run_line(conn, cfg.data_dir)
    finally:
        conn.close()
    assert "2026-12-07" not in line, line
    assert line.endswith(": stopped before the feeds finished · triage not started · no note"), line
    assert _sunday_run(cfg)["parts"]["text"] == "stopped before the feeds finished · triage not started · no note"
    dr = _discovery_report()
    run = dr.latest_run(cfg.data_dir, since)
    assert run is not None
    text = dr.notification(run, 1)["notification"]
    assert "stopped before the feeds finished" in text, text


def test_a_run_still_in_its_feeds_is_not_the_latest_finished_run(tmp_path):
    # A run that has written its row at start and holds its locks: the screens show it as running, and the window,
    # the learned fit's week and every other reader of the last finished run still see the run before.
    from zotwise.discovery.fit.week import last_run
    from zotwise.discovery.run import last_ok_start, start_row
    from zotwise.discovery.status import last_run_line
    cfg, conn = _run_row(tmp_path, "ok")
    try:
        before = conn.execute("SELECT start FROM runs WHERE run_id = 'r1'").fetchone()[0]
        start_row(conn, "20991216T060000Z-discovery-run", datetime(2099, 12, 16, 6, tzinfo=timezone.utc))
        lock_path(cfg.data_dir, "discovery").write_text(
            f"pid {os.getppid()} discovery run 20991216T060000Z-discovery-run\n")
        assert last_ok_start(conn) == datetime.fromisoformat(before)
        assert last_run(conn)["run_id"] == "r1"
        assert last_run_line(conn, cfg.data_dir).endswith(": feeds running · triage not started · no note")
        # Once its process is gone the same row reads as stopped, never as running for days.
        lock_path(cfg.data_dir, "discovery").unlink()
        assert last_run_line(conn, cfg.data_dir).endswith(
            ": stopped before the feeds finished · triage not started · no note")
    finally:
        conn.close()
