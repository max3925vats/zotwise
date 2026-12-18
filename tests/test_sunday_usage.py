"""The Sunday run's triage within [usage.triage].

Fake usage logs and a fake triage step or fake sessions; nothing starts `claude` or reaches the network.
"""

import importlib.util
import argparse
import io
import json
import os
import time
from dataclasses import replace
from pathlib import Path

import pytest

from zotwise import sessions
from zotwise.config import REPO_ROOT
from zotwise.discovery import sunday_usage
from zotwise.discovery.note import footer_lines
from zotwise.discovery.store import Candidate, open_store, store_path, upsert
from zotwise.discovery.sunday_usage import sunday_triage
from zotwise.discovery.triage.command import triage_step_why
from zotwise.discovery.triage.inputs import due_rows
from zotwise.discovery.triage.run import TriageOptions
from zotwise.discovery.triage.store import ensure_tables
from zotwise.ingest import extract as extract_mod
from zotwise.usage_caps import parse_usage

from triage_fakes import NOW, VERSION, FakeClient, FakeTriage, add_candidates, give_options, make_config, skill, \
    write_hubs

_spec = importlib.util.spec_from_file_location("discovery_report", REPO_ROOT / "scripts" / "discovery_report.py")
report = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(report)


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)
    yield
    sessions.configure(sessions.Settings())


def usage_log(data_dir: Path, five: float, week: float, name: str = "usage.log", five_in: int = 3600) -> None:
    resets = int(time.time())
    (data_dir / "logs").mkdir(parents=True, exist_ok=True)
    path = data_dir / "logs" / name
    path.write_text(json.dumps({"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "unifiedWindows": {"five_hour": {"utilization": five, "resetsAt": resets + five_in},
                                                "seven_day": {"utilization": week, "resetsAt": resets + 86400}}}})
                    + "\n")


class Step:
    """A fake triage step: records calls; each call runs `effects[i]` (a usage change) and returns `results[i]`."""

    def __init__(self, results, effects=()):
        self.results, self.effects, self.calls = list(results), list(effects), []

    def __call__(self, cfg, conn, items, run_id, opts, out, extractor, client_factory, version=None):
        self.calls.append(opts)
        if self.effects:
            self.effects.pop(0)()
        return self.results.pop(0)


@pytest.fixture
def cfg(tmp_path):
    c = make_config(tmp_path)
    sessions.configure(sessions.settings_for(c, "triage"))
    return c


def _sunday(cfg, monkeypatch, step, sleeps=None):
    monkeypatch.setattr(sunday_usage, "triage_step_why", step)
    out = io.StringIO()
    res = sunday_triage(cfg, None, [], "sun1", out, sleep=(sleeps.append if sleeps is not None else None))
    return res, out.getvalue()


def test_at_the_weekly_cap_triage_is_skipped_with_the_note_line(cfg, monkeypatch):
    usage_log(cfg.data_dir, 0.2, 0.62)
    step = Step([])
    res, text = _sunday(cfg, monkeypatch, step)
    assert step.calls == [] and res.code == 0 and res.stopped == ""
    assert res.skipped == "Triage skipped: weekly usage 62% (cap 60%); the candidates wait for the next discovery run"
    assert res.skipped in text


def test_the_weekly_cap_reached_during_triage_stops_it_with_no_fallback(cfg, monkeypatch):
    usage_log(cfg.data_dir, 0.2, 0.3)
    step = Step([(3, "usage threshold: weekly cap reached (weekly 61% >= 60%)")],
                [lambda: usage_log(cfg.data_dir, 0.2, 0.61)])
    res, _ = _sunday(cfg, monkeypatch, step)
    assert len(step.calls) == 1
    assert res.code == 0 and "weekly usage 61% (cap 60%)" in res.skipped


def test_at_the_five_hour_cap_the_run_waits_then_goes_on(cfg, monkeypatch):
    usage_log(cfg.data_dir, 0.95, 0.2)
    sleeps = []
    step = Step([(0, "")])
    monkeypatch.setattr(sunday_usage, "triage_step_why", step)
    out = io.StringIO()

    def sleep(seconds):
        sleeps.append(seconds)
        usage_log(cfg.data_dir, 0.05, 0.2, name="after.log")      # the window has reset
        stamp = time.time() + 10           # newer than the first log, so it is the reading
        os.utime(cfg.data_dir / "logs" / "after.log", (stamp, stamp))
    res = sunday_triage(cfg, None, [], "sun1", out, sleep=sleep)
    assert res.code == 0 and res.skipped == "" and len(step.calls) == 1
    assert len(sleeps) == 1 and 3600 <= sleeps[0] <= 3800
    assert "5-hour 95% >= 90%, sleeping until" in out.getvalue()


def test_a_wait_over_the_max_skips_triage_with_the_reason(cfg, monkeypatch):
    cfg = replace(cfg, usage=parse_usage({"usage": {"triage": {"max_wait_hours": 0.5}}}, Path("c.toml")))
    usage_log(cfg.data_dir, 0.95, 0.2)
    step = Step([])
    res, _ = _sunday(cfg, monkeypatch, step, sleeps=[])
    assert step.calls == []
    assert res.skipped.startswith("Triage skipped: 5-hour usage 95% (cap 90%), its reset 1.0 h away, over "
                                  "max_wait_hours 0.5; the candidates wait for the next discovery run")


def test_the_batch_api_route_reads_no_usage(cfg, monkeypatch):
    usage_log(cfg.data_dir, 0.99, 0.99)
    step = Step([(0, "")])
    res, _ = _sunday(replace(cfg, triage_mode="batch_api"), monkeypatch, step)
    assert len(step.calls) == 1 and res.skipped == ""


# The triage step itself: a cap stop sends nothing to the Batch API on Sunday; a real usage limit still does.

@pytest.fixture
def env(tmp_path, monkeypatch):
    c = make_config(tmp_path)
    write_hubs(c)
    give_options(monkeypatch)
    return c, skill(tmp_path)


def triage_command_on(cfg, skill_dir, fake, client, out):
    """`zotwise discovery triage` as typed by hand: its own options, none of the Sunday run's."""
    from zotwise.discovery.triage.command import triage_command
    args = argparse.Namespace(run_id="hand1", route=None, batch=25, limit=None, usd_total=None)
    return triage_command(cfg, [], args, out, fake, lambda: client, skill_dir)


def _step(cfg, skill_dir, fake, client):
    conn = open_store(store_path(cfg.data_dir))
    try:
        out = io.StringIO()
        code, stopped = triage_step_why(cfg, conn, [], "sun1", TriageOptions(), out, fake, lambda: client, skill_dir)
        return code, stopped, out.getvalue()
    finally:
        conn.close()


def test_a_cap_stop_on_sunday_sends_nothing_to_the_batch_api(env):
    cfg, skill_dir = env
    add_candidates(cfg, 3)
    usage_log(cfg.data_dir, 0.2, 0.7)
    sessions.configure(sessions.settings_for(cfg, "triage"))
    fake, client = FakeTriage(), FakeClient(polls_before_end=0)
    code, stopped, text = _step(replace(cfg, triage_fallback="batch_api"), skill_dir, fake, client)
    assert code == 3 and fake.calls == [] and client.created == []
    assert stopped.startswith("usage threshold") and "a stop at a usage cap sends nothing to the Batch API" in text


def test_a_hand_triage_at_a_cap_exits_3_and_spends_nothing_with_the_fallback_on(env):
    # The same rule by hand: only a real usage-limit rejection may go to the Batch API.
    cfg, skill_dir = env
    add_candidates(cfg, 3)
    usage_log(cfg.data_dir, 0.95, 0.1)
    sessions.configure(sessions.settings_for(cfg, "triage"))
    fake, client = FakeTriage(), FakeClient(polls_before_end=0)
    conn = open_store(store_path(cfg.data_dir))
    try:
        out = io.StringIO()
        code = triage_command_on(replace(cfg, triage_fallback="batch_api"), skill_dir, fake, client, out)
    finally:
        conn.close()
    assert code == 3 and fake.calls == [] and client.created == []
    assert "a stop at a usage cap sends nothing to the Batch API" in out.getvalue()


def test_a_real_usage_limit_on_sunday_still_falls_back(env):
    cfg, skill_dir = env
    add_candidates(cfg, 30)
    usage_log(cfg.data_dir, 0.2, 0.3)
    sessions.configure(sessions.settings_for(cfg, "triage"))
    client = FakeClient(polls_before_end=0)
    code, _, text = _step(replace(cfg, triage_fallback="batch_api"), skill_dir, FakeTriage(modes=["ok", "limit"]),
                          client)
    assert code == 0 and len(client.created) == 1, text


# Skipped candidates stay due next Sunday.

def test_a_candidate_sighted_this_week_and_not_triaged_is_due_next_week(env):
    cfg, _ = env
    ids = add_candidates(cfg, 2)                  # sighted by run0 this week; triage skipped
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)                           # the triage tables, as a run that triaged before has them
    try:
        # Next week's run sights something else; neither of this week's is seen again.
        upsert(conn, Candidate(title="Another paper", doi="10.9/other"), "journal", "0021-9673", "run1", NOW)
        conn.execute("INSERT INTO runs (run_id, kind, start) VALUES ('run0', 'run', ?), ('run1', 'run', ?)",
                     (NOW.isoformat(), NOW.isoformat()))
        conn.commit()
        due = [int(r["cand_id"]) for r in due_rows(conn, VERSION, "phash-next-week", set())]
    finally:
        conn.close()
    assert set(ids) <= set(due)


# The note and the notification

def test_the_note_footer_and_the_notification_say_triage_was_skipped():
    line = "Triage skipped: weekly usage 62% (cap 60%); the candidates wait for the next discovery run"
    counts = {"triage": {"code": 0, "stopped": "", "skipped": line},
              "note": {"name": "Discovery 2026-12-06", "file": "Literature/Discovery/Discovery 2026-12-06.md",
                       "read": 4}}
    assert f"{line}." in footer_lines(counts, 0, 0)
    said = report.notification({"counts": counts, "outcome": "ok"}, 0)
    # The triage part of the outcome says it was skipped and why; the run's own note is named.
    assert said["outcome"] == "ok" and said["notification"].startswith(
        "Scheduled discovery: feeds ok · triage skipped (weekly usage 62% (cap 60%)) · note Discovery 2026-12-06: read 4")


# A discovery run typed by hand, or started from the app, does not wait: it stops at a cap with exit 3.

def _by_hand(cfg, monkeypatch, step, sleeps):
    monkeypatch.setattr(sunday_usage, "triage_step_why", step)
    out = io.StringIO()
    res = sunday_triage(cfg, None, [], "run1", out, sleep=sleeps.append, wait=False)
    return res, out.getvalue()


@pytest.mark.parametrize("five, week", [(0.95, 0.2), (0.2, 0.62)])
def test_by_hand_a_cap_before_triage_stops_at_once_with_exit_3(cfg, monkeypatch, five, week):
    usage_log(cfg.data_dir, five, week)
    step, sleeps = Step([]), []
    res, text = _by_hand(cfg, monkeypatch, step, sleeps)
    assert step.calls == [] and sleeps == [] and res.code == 3 and res.skipped == ""
    assert res.stopped.startswith("usage cap: ") and res.hand_stop


def test_by_hand_a_cap_reached_during_triage_stops_with_exit_3(cfg, monkeypatch):
    usage_log(cfg.data_dir, 0.2, 0.3)
    step = Step([(3, "usage threshold: 5-hour cap reached (5-hour 91% >= 90%)")],
                [lambda: usage_log(cfg.data_dir, 0.91, 0.3)])
    res, _ = _by_hand(cfg, monkeypatch, step, [])
    assert len(step.calls) == 1 and res.code == 3 and res.hand_stop
    assert "5-hour cap reached" in res.stopped


def test_a_real_usage_limit_with_the_fallback_off_stops_and_submits_nothing(env):
    cfg, skill_dir = env
    add_candidates(cfg, 30)
    usage_log(cfg.data_dir, 0.2, 0.3)
    sessions.configure(sessions.settings_for(cfg, "triage"))
    client = FakeClient(polls_before_end=0)
    code, stopped, text = _step(replace(cfg, triage_fallback="none"), skill_dir, FakeTriage(modes=["ok", "limit"]),
                                client)
    assert code == 3 and client.created == [] and stopped.startswith("usage or rate limit"), text


# The scheduled run lets go of both locks while it waits for the 5-hour window, and takes them again after.

def test_the_scheduled_runs_wait_holds_no_lock(cfg, monkeypatch):
    from zotwise.discovery import command, sunday
    from zotwise.lock import lock_path
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": [], "collections": []}))
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    monkeypatch.setattr(sunday, "refresh_inventory", lambda c: [])
    monkeypatch.setattr(command, "ticks_step", lambda *a, **k: None)
    files = lambda: [lock_path(cfg.data_dir, d).exists() for d in ("library", "discovery")]  # noqa: E731
    seen = {}

    def fake_run(cfg_, items, args, out, factory, extractor, client_factory, pause=None):
        seen["before"] = files()
        monkeypatch.setattr(time, "sleep", lambda s: seen.setdefault("during", files()))
        pause(60)
        seen["after"] = files()
        return 0

    monkeypatch.setattr(command, "_run", fake_run)
    code = command.discovery_main(["run", "--scheduled"], io.StringIO())
    assert code == 0
    assert seen == {"before": [True, True], "during": [False, False], "after": [True, True]}


def test_the_sunday_wait_sleeps_through_the_given_pause(cfg, monkeypatch):
    usage_log(cfg.data_dir, 0.95, 0.3)
    step = Step([(0, "")], [])
    monkeypatch.setattr(sunday_usage, "triage_step_why", step)
    paused = []

    def pause(seconds):
        paused.append(seconds)
        usage_log(cfg.data_dir, 0.1, 0.3)

    res = sunday_triage(cfg, None, [], "run1", io.StringIO(), sleep=pause, wait=True)
    assert len(paused) == 1 and res.code == 0 and len(step.calls) == 1


def test_an_error_in_the_tick_step_stops_nothing(cfg, monkeypatch, capsys):
    # A note that cannot be rewritten (a file error) leaves its ticks for the next run; the run itself goes on.
    from zotwise.discovery import command, sunday
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": [], "collections": []}))
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    monkeypatch.setattr(sunday, "refresh_inventory", lambda c: [])

    def broken(*a, **k):
        raise OSError("the note could not be rewritten")
    monkeypatch.setattr(command, "ticks_step", broken)
    ran = []
    monkeypatch.setattr(command, "_run", lambda *a, **k: ran.append(True) or 0)
    out = io.StringIO()
    code = command.discovery_main(["run", "--scheduled"], out)
    assert code == 0 and ran == [True]
    assert ("Ticked papers: not finished (the note could not be rewritten); the rest wait for the next run"
            in capsys.readouterr().err)


def test_the_wait_line_names_the_waiting_process_and_the_screens_read_it(cfg, monkeypatch):
    # The line the status reads to show the run waiting carries this process's id, so a run killed during its
    # wait (no end line) reads as over at once, not at the wait's end.
    from datetime import datetime
    from zotwise import waiting
    usage_log(cfg.data_dir, 0.95, 0.2)
    monkeypatch.setattr(sunday_usage, "triage_step_why", Step([(0, "")]))
    out = io.StringIO()
    seen = []

    def sleep(seconds):
        line = next(x for x in out.getvalue().splitlines() if " s (pid " in x)
        seen.append(line)
        usage_log(cfg.data_dir, 0.05, 0.2, name="after.log")
        stamp = time.time() + 10
        os.utime(cfg.data_dir / "logs" / "after.log", (stamp, stamp))
    sunday_triage(cfg, None, [], "sun1", out, sleep=sleep)
    assert seen and seen[0].startswith("wait ") and f" s (pid {os.getpid()}): 5-hour 95% >= 90%" in seen[0]
    stamped = f"{datetime.now():%Y-%m-%d %H:%M:%S},100 INFO zotwise.run: {seen[0]}"
    found = waiting.log_wait([stamped], time.time())
    assert found is not None and found["message"].startswith("5-hour 95% >= 90%")


def test_locks_not_taken_back_is_said_once_with_the_lock_wait_length(cfg, monkeypatch, capsys):
    # The run waited for usage, then another run kept a lock past the lock wait: the reason names how long the
    # lock wait is, and is said once (the stop line that follows carries it), not twice in a row.
    from zotwise.lock import LockHeld
    usage_log(cfg.data_dir, 0.95, 0.2)
    monkeypatch.setattr(sunday_usage, "triage_step_why", Step([(0, "")]))

    def sleep(seconds):
        raise LockHeld("the library lock is still held after 120 minutes")
    out = io.StringIO()
    res = sunday_triage(cfg, None, [], "sun1", out, sleep=sleep)
    assert res.code == 5 and res.hand_stop
    assert "up to 2 hours per lock, 4 for the two" in res.stopped
    assert "could not take the locks back" not in out.getvalue() + capsys.readouterr().err
