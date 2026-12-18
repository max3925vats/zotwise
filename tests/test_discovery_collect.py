"""The nightly collect: per-feed collected-through dates, the real run taking up the nights, and the lock rules."""

import io
import json
import os
from datetime import date, datetime, timedelta, timezone

from zotwise.discovery import command
from zotwise.discovery.collect import adopt_nights, collected_through, feed_window, nights_line, week_start
from zotwise.discovery.feeds import Window
from zotwise.discovery.run import window_for
from zotwise.discovery.store import Candidate, open_store, set_state, store_path, upsert
from zotwise.lock import LockHeld, lock_path, wanted_path

from discovery_fakes import FakeWeb
from test_discovery_run import BUDGET, _crossref, _main, _openalex, _setup
from test_discovery_store import T0

WINDOW = Window(date(2026, 11, 29), date(2026, 12, 13))


def test_a_dated_feed_starts_from_its_collected_through_day_less_the_overlap(tmp_path):
    conn = open_store(store_path(tmp_path))
    assert feed_window(conn, "journal", WINDOW, 7, False) == WINDOW          # nothing collected yet
    set_state(conn, "collected_through:journal", "2026-12-12")
    assert feed_window(conn, "journal", WINDOW, 7, False).start == date(2026, 12, 5)
    assert feed_window(conn, "journal", WINDOW, 7, True) == WINDOW           # --since asks for what it says
    assert feed_window(conn, "citation", WINDOW, 7, False) == WINDOW         # seed feeds keep their own records
    set_state(conn, "collected_through:journal", "2026-11-20")
    assert feed_window(conn, "journal", WINDOW, 7, False) == WINDOW          # never before the window's start


def test_collect_only_moves_each_feed_but_never_the_weekly_window(tmp_path, monkeypatch):
    web = FakeWeb({"api.crossref.org": _crossref, "api.openalex.org": _openalex}, headers={"api.openalex.org": BUDGET})
    cfg = _setup(tmp_path, monkeypatch, web)
    today = datetime.now(timezone.utc).date()
    assert _main(["run", "--collect-only", "--feeds", "journal"])[0] == 0
    conn = open_store(store_path(cfg.data_dir))
    assert collected_through(conn, "journal") == today
    assert window_for(conn, today, 7).start == today - timedelta(days=14)   # still the first window
    assert json.loads(conn.execute("SELECT counts FROM runs").fetchone()[0])["collect"] is True
    conn.close()
    # The next collect asks journal from its collected-through day less the overlap.
    web.requests.clear()
    assert _main(["run", "--collect-only", "--feeds", "journal"])[0] == 0
    froms = {p.get("filter", "") for p in web.params_of("api.crossref.org")}
    assert any(f"from-created-date:{(today - timedelta(days=7)).isoformat()}" in f for f in froms), froms


def _run_row(conn, run_id, kind, start, counts):
    conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 (run_id, kind, start, start, "ok", json.dumps(counts)))


def test_the_real_run_takes_up_what_the_nights_collected(tmp_path):
    conn = open_store(store_path(tmp_path))
    _run_row(conn, "real-1", "run", "2026-12-08T18:00:00+00:00", {})
    _run_row(conn, "night-0", "dry_run", "2026-12-07T02:30:00+00:00", {"collect": True})    # before the last run
    _run_row(conn, "night-1", "dry_run", "2026-12-10T02:30:00+00:00", {"collect": True})
    _run_row(conn, "night-2", "dry_run", "2026-12-11T02:30:00+00:00", {"collect": True})
    _run_row(conn, "test-dry", "dry_run", "2026-12-11T09:00:00+00:00", {})                   # an old-style dry run
    for i, run in enumerate(("night-0", "night-1", "night-2", "test-dry")):
        upsert(conn, Candidate(f"Paper {i}", doi=f"10.1/{i}", authors=({"family": "Lee"},)), "journal", "x", run, T0)
    got = adopt_nights(conn, "real-2", datetime.fromisoformat("2026-12-08T18:00:00+00:00"))
    assert got["nights"] == 2 and got["sightings"] == 2 and got["from"] == "2026-12-10T02:30:00+00:00"
    runs = dict(conn.execute("SELECT c.doi, g.run_id FROM sightings g JOIN candidates c USING (cand_id)").fetchall())
    assert runs == {"10.1/0": "night-0", "10.1/1": "real-2", "10.1/2": "real-2", "10.1/3": "test-dry"}
    assert nights_line(got) == ["Collected over 2 nights before this run (2 sightings taken up)."]
    _run_row(conn, "real-2", "run", "2026-12-15T18:00:00+00:00", {"collected": got})
    assert week_start(conn, "real-2", "2026-12-15T18:00:00+00:00") == "2026-12-10T02:30:00+00:00"


def test_a_held_lock_is_waited_for_not_skipped(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, FakeWeb({}))
    waits = []

    class Held:
        def __init__(self, data_dir, domains, holder, notify, wait=None):
            waits.append(wait)

        def __enter__(self):
            raise LockHeld("library lock held by the weekly ingest; still held after 720 minutes")

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(command, "locks", Held)
    out = io.StringIO()
    assert command.discovery_main(["run", "--collect-only"], out) == 0
    assert waits == [12 * 3600] and "collect only: gave up for now" in out.getvalue()


def test_a_second_collect_does_not_start_while_one_waits(tmp_path, monkeypatch):
    cfg = _setup(tmp_path, monkeypatch, FakeWeb({}))
    path = wanted_path(lock_path(cfg.data_dir, "library"))
    path.write_text(f"pid {os.getppid()} discovery run --collect-only discovery-collect-x\n", encoding="utf-8")
    monkeypatch.setattr(command, "locks", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no lock taken")))
    out = io.StringIO()
    assert command.discovery_main(["run", "--collect-only"], out) == 0
    assert "another collect-only run is waiting or running" in out.getvalue()


def test_doctor_and_status_report_the_nightly_agent(tmp_path, monkeypatch):
    import plistlib
    from zotwise.control.status import nightly_schedule
    from zotwise.doctor.checks import OK, WARN, nightly
    from zotwise.launch_agents import STOP_GRACE_SECONDS, agent_path
    from datetime import datetime as dt
    cfg = _setup(tmp_path, monkeypatch, FakeWeb({}))
    home = tmp_path / "home"
    monkeypatch.setattr("pathlib.Path.home", lambda: home)
    checks = nightly(cfg, home)
    assert checks[0].status == WARN and "--install-nightly" in checks[0].detail
    plist = agent_path(home, "com.zotwise.collect")
    plist.parent.mkdir(parents=True)
    plist.write_bytes(plistlib.dumps({"StartCalendarInterval": {"Hour": 2, "Minute": 30},
                                      "ExitTimeOut": STOP_GRACE_SECONDS}))      # as the install writes it
    assert [c.status for c in nightly(cfg, home)] == [OK]
    state = cfg.data_dir / "discovery" / "collect_nightly.txt"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text("last=2026-12-13T02:31:00+00:00\ncode=1\nfailures=2\nresult=crossref 503\n")
    checks = nightly(cfg, home)
    assert [c.status for c in checks] == [OK, WARN] and "2 nights in a row; last: crossref 503" in checks[1].detail
    now = dt(2026, 12, 13, 3, 0).astimezone()
    got = nightly_schedule(cfg, now)
    assert got["installed"] and got["on"] and got["next"].startswith("2026-12-14T02:30")
    assert got["last"] == {"last": "2026-12-13T02:31:00+00:00", "code": 1, "failures": 2, "partial": [],
                           "result": "crossref 503", "state": "error", "result_why": "exit 1"}
    # A partial night is finished, with the failed feed as its why.
    state.write_text("last=2026-12-14T02:31:00+00:00\ncode=0\nfailures=0\npartial=europepmc\nresult=Stored 9 "
                     "candidates. Feeds: partial (europepmc failed)\n")
    last = nightly_schedule(cfg, now)["last"]
    assert (last["state"], last["partial"], last["result_why"]) == \
        ("finished", ["europepmc"], "Europe PMC failed; asked again next run")


def test_a_collect_only_sighting_makes_a_paper_due_for_the_hand_triage(tmp_path, monkeypatch):
    # The hand flow is collect-only, then triage: a paper only a collect-only run has seen must be due, even with the
    # store's dry-run cutover before that run.
    from zotwise.discovery.triage.inputs import due_rows
    from zotwise.discovery.triage.store import ensure_tables
    web = FakeWeb({"api.crossref.org": _crossref, "api.openalex.org": _openalex}, headers={"api.openalex.org": BUDGET})
    cfg = _setup(tmp_path, monkeypatch, web)
    conn = open_store(store_path(cfg.data_dir))
    set_state(conn, "dry_run_cutover", "2026-01-01T00:00:00+00:00")
    conn.close()
    assert _main(["run", "--collect-only", "--feeds", "journal"])[0] == 0
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)
    new = [int(r[0]) for r in conn.execute("SELECT cand_id FROM candidates WHERE in_library = 0").fetchall()]
    assert new
    for cid in new:
        conn.execute("INSERT OR REPLACE INTO scores (cand_id, model_version, score, above_bar, scored_at) "
                     "VALUES (?, 'v', 0.9, 1, 't')", (cid,))
    conn.commit()
    assert {int(r["cand_id"]) for r in due_rows(conn, "v", "p", set())} == set(new)


def test_plan_asks_each_dated_feed_from_its_own_collected_through_day(tmp_path, verbose):
    """The plan shows the requests the run would send, so a feed collected nightly is asked from its own day."""
    from zotwise.discovery.lists import Lists
    from zotwise.discovery.plan import plan
    from test_discovery_lists import WATCHLIST, AUTHORS, QUERIES
    from zotwise.discovery.lists import load_lists
    folder = tmp_path / "lists"
    folder.mkdir()
    for name, text in (("watchlist.toml", WATCHLIST), ("authors.toml", AUTHORS), ("queries.toml", QUERIES)):
        (folder / name).write_text(text, encoding="utf-8")
    lists: Lists = load_lists(folder)
    conn = open_store(store_path(tmp_path))
    set_state(conn, "collected_through:journal", "2026-12-12")
    conn.commit()
    now = datetime(2026, 12, 13, tzinfo=timezone.utc)
    out = io.StringIO()
    assert plan(conn, lists, ["journal", "preprint"], [], WINDOW, now, out) == 0
    text = out.getvalue()
    gets = [ln for ln in text.splitlines() if ln.strip().startswith("GET ")]
    journal = [g for g in gets if "issn:" in g]
    assert journal and all("from-created-date:2026-12-05" in g for g in journal)
    assert "journal: from 2026-12-05 (collected through 2026-12-12)" in text
    # A feed never collected keeps the run's window.
    assert any("2026-11-29" in g for g in gets if "issn:" not in g)
    out = io.StringIO()
    plan(conn, lists, ["journal"], [], WINDOW, now, out, since_given=True)
    assert "from-created-date:2026-11-29" in out.getvalue()
    conn.close()
